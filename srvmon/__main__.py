"""python3 -m srvmon {web|helper|check} --config PATH"""
import argparse
import grp
import os
import pwd
import ssl
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from . import __version__, config


class Report(object):
    def __init__(self):
        self.failed = 0

    def line(self, level, what, text):
        if level == "FAIL":
            self.failed += 1
        print("[%-4s] %-14s %s" % (level, what, text))


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _check_root_only_files(cfg, rep):
    """Done before privileges are dropped: the service user may not be able to see these."""
    mode = _mode(cfg.path)
    secret = any(n.bmc_password for n in cfg.nodes)
    if mode & 0o004 and secret:
        rep.line("FAIL", "config file", "readable by everyone but holds BMC passwords: chmod 640 %s" % cfg.path)
    elif mode & 0o022:
        rep.line("FAIL", "config file", "writable by group or others: chmod 640 %s" % cfg.path)
    else:
        rep.line("OK", "config file", "%s, %d node(s) including the main node" % (cfg.path, len(cfg.nodes)))
    pam = os.path.join("/etc/pam.d", cfg.pam_service)
    if os.path.exists(pam):
        rep.line("OK", "PAM", pam)
    else:
        rep.line("FAIL", "PAM", "%s is missing: every sign-in will be refused" % pam)


def _check_groups(cfg, rep):
    def exists(name):
        try:
            grp.getgrnam(name)
            return True
        except KeyError:
            return False
    present = [g for g in cfg.admin_groups if exists(g)]
    if present:
        rep.line("OK", "admin groups", ", ".join(present))
    else:
        rep.line("WARN", "admin groups", "none of these groups exists, so nobody is an administrator: %s"
                 % (", ".join(cfg.admin_groups) or "(empty)"))
    missing = [g for g in cfg.allow_groups if not exists(g)]
    if missing:
        rep.line("WARN", "allow_groups", "these groups do not exist: %s" % ", ".join(missing))


def _check_tls(cfg, rep):
    for path in (cfg.tls_cert, cfg.tls_key):
        if not os.path.exists(path):
            return rep.line("FAIL", "TLS", "%s does not exist or cannot be seen by this user" % path)
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cfg.tls_cert, cfg.tls_key)
    except (OSError, ValueError) as e:
        return rep.line("FAIL", "TLS", "certificate and key cannot be used together: %s" % e)
    if _mode(cfg.tls_key) & 0o007:
        rep.line("FAIL", "TLS", "the private key is open to everyone: chmod 640 %s" % cfg.tls_key)
    until = ""
    try:
        info = ssl._ssl._test_decode_cert(cfg.tls_cert)     # the only certificate reader in the stdlib
        days = int((ssl.cert_time_to_seconds(info["notAfter"]) - time.time()) // 86400)
        if days < 0:
            return rep.line("FAIL", "TLS", "the certificate expired %d day(s) ago" % -days)
        if days < 30:
            return rep.line("WARN", "TLS", "the certificate expires in %d day(s)" % days)
        until = ", valid for %d more days" % days
    except Exception:
        until = ", expiry date could not be read"
    rep.line("OK", "TLS", "certificate and key match%s" % until)


def _check_helper(cfg, rep):
    from . import auth
    try:
        reply = auth.helper_request(cfg, {"op": "ping"}, timeout=5)
    except auth.HelperError as e:
        return rep.line("FAIL", "helper", "%s (is srvmon-helper.service running?)" % e)
    if reply.get("ok"):
        rep.line("OK", "helper", "answers on %s" % cfg.helper_socket)
    else:
        rep.line("FAIL", "helper", "unexpected answer")


def _check_data(cfg, rep):
    if not os.path.isdir(cfg.data_dir):
        return rep.line("FAIL", "data folder", "%s does not exist" % cfg.data_dir)
    if not os.access(cfg.data_dir, os.W_OK | os.X_OK):
        return rep.line("FAIL", "data folder", "%s is not writable by this user" % cfg.data_dir)
    if _mode(cfg.data_dir) & 0o007:
        rep.line("WARN", "data folder", "open to other users: chmod 700 %s" % cfg.data_dir)
    else:
        rep.line("OK", "data folder", cfg.data_dir)
    if len(cfg.nodes) == 1:
        return
    key = os.path.join(cfg.data_dir, ".ssh", "id_ed25519")
    if not os.path.exists(key):
        rep.line("FAIL", "SSH key", "%s is missing: no sub node can be read" % key)
    elif _mode(key) & 0o077:
        rep.line("FAIL", "SSH key", "ssh refuses a key others can read: chmod 600 %s" % key)
    elif not os.access(key, os.R_OK):
        rep.line("FAIL", "SSH key", "%s is not readable by this user" % key)
    else:
        rep.line("OK", "SSH key", key)


def _check_node(cfg, node):
    """(name, ssh, stop/power rights, switching on). Changes nothing on the node."""
    from . import power, remote
    if node.role == "main":
        return (node.name, "local", "shutdown/reboot " + ("allowed" if cfg.allow_main_power else "disabled"),
                "never", True)
    rc, _, err = remote.run(cfg, node, "true", timeout=cfg.ssh_timeout + 5)
    reason = power.explain_ssh(rc, err)
    if reason is None and rc != 0:
        reason = "signed in, but commands do not run (exit %s)" % rc
    rights = "not checked"
    if reason is None:
        # sudo -l only asks whether the command would be allowed; it does not run it.
        rc, _, err = remote.run(cfg, node, "sudo -n -l %s shutdown >/dev/null && test -x %s"
                                % (power.NODE_ACTION, power.NODE_ACTION), timeout=cfg.ssh_timeout + 5)
        rights = "OK" if rc == 0 else "none (monitoring only, or the sudo rule is missing)"
    if node.bmc_address:
        ok, text = power.ipmi(cfg, node, "chassis", "power", "status")
        bmc = "BMC OK" if ok else "BMC: " + text
        ready = ok
    else:
        bmc = "Wake-on-LAN (cannot be tested)" if node.mac else "not configured"
        ready = True
    return node.name, "OK" if reason is None else "NO: " + reason, rights, bmc, \
        reason is None and ready


def check(path):
    rep = Report()
    print("srvmon %s check" % __version__)
    try:
        cfg = config.load(path)
    except config.ConfigError as e:
        rep.line("FAIL", "config file", str(e))
        return 1
    _check_root_only_files(cfg, rep)
    if os.geteuid() == 0:
        # See everything exactly as the service does, and leave no root-owned files in its folder.
        try:
            entry = pwd.getpwnam(cfg.service_user)
        except KeyError:
            rep.line("FAIL", "service user", "%s does not exist" % cfg.service_user)
            return 1
        sys.stdout.flush()
        os.initgroups(entry.pw_name, entry.pw_gid)
        os.setgid(entry.pw_gid)
        os.setuid(entry.pw_uid)
        os.environ.update(HOME=entry.pw_dir, USER=entry.pw_name, LOGNAME=entry.pw_name)
    _check_groups(cfg, rep)
    _check_tls(cfg, rep)
    _check_helper(cfg, rep)
    _check_data(cfg, rep)
    if any(n.bmc_address for n in cfg.nodes):
        from . import power
        tool = power.ipmitool_path()
        rep.line("OK" if tool else "FAIL", "ipmitool",
                 tool or "not installed, but at least one node has a bmc_address")
    with ThreadPoolExecutor(max_workers=min(32, len(cfg.nodes))) as pool:
        rows = list(pool.map(lambda n: _check_node(cfg, n), cfg.nodes))
    table = [("NODE", "SSH", "STOP / REBOOT RIGHTS", "SWITCH ON")] + [r[:4] for r in rows]
    widths = [max(len(r[i]) for r in table) for i in range(3)]
    print("")
    for row in table:
        print("  ".join([row[i].ljust(widths[i]) for i in range(3)] + [row[3]]))
    bad = [r[0] for r in rows if not r[4]]
    print("")
    if not rep.failed and not bad:
        print("Everything is ready.")
        return 0
    parts = []
    if rep.failed:
        parts.append("%d problem(s) marked FAIL above" % rep.failed)
    if bad:
        parts.append("not fully usable: %s" % ", ".join(bad))
    print("Result: " + "; ".join(parts))
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="srvmon")
    ap.add_argument("command", choices=("web", "helper", "check"))
    ap.add_argument("--config", default="/etc/srvmon/srvmon.conf", metavar="PATH")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)
    if args.command == "check":
        return check(args.config)
    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        sys.stderr.write("srvmon: configuration error: %s\n" % e)
        return 2
    if args.command == "helper":
        from . import helper
        return helper.main(cfg)
    if os.geteuid() == 0:
        sys.stderr.write("srvmon: the web process must not run as root\n")
        return 2
    from . import web
    return web.main(cfg)


if __name__ == "__main__":
    sys.exit(main())
