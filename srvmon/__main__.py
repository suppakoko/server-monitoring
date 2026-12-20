"""python3 -m srvmon {web|helper|check} --config PATH"""
import argparse
import grp
import os
import pwd
import shutil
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
    secret = bool(cfg.secrets)
    if mode & 0o004 and secret:
        rep.line("FAIL", "config file", "readable by everyone but holds passwords or tokens: chmod 640 %s" % cfg.path)
    elif mode & 0o022:
        rep.line("FAIL", "config file", "writable by group or others: chmod 640 %s" % cfg.path)
    else:
        rep.line("OK", "config file", "%s, %d node(s) including the main node" % (cfg.path, len(cfg.nodes)))
    pam = os.path.join("/etc/pam.d", cfg.pam_service)
    if os.path.exists(pam):
        rep.line("OK", "PAM", pam)
    else:
        rep.line("FAIL", "PAM", "%s is missing: every sign-in will be refused" % pam)
    if os.geteuid() == 0:
        _check_totp_files(cfg, rep)


def _check_totp_files(cfg, rep):
    from . import totp
    if cfg.totp == "off":
        return
    users = []
    for name in sorted(os.listdir(cfg.totp_dir)) if os.path.isdir(cfg.totp_dir) else []:
        if name.startswith("."):
            continue
        try:
            totp.code_at(totp.load_secret(cfg.totp_dir, name) or "", 0)
            users.append(name)
        except totp.TotpError as e:
            rep.line("FAIL", "one-time codes", "the secret of %s cannot be used: %s" % (name, e))
    if users:
        rep.line("OK", "one-time codes", "set up for: %s" % ", ".join(users))
    else:
        rep.line("FAIL", "one-time codes", "totp = %s, but nobody has a secret yet, so nobody can sign in%s: "
                 "srvmonctl totp" % (cfg.totp, " from outside" if cfg.totp == "external" else ""))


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


def _check_outside(cfg, rep):
    """Reverse proxy and second step. The worst mistakes here are invisible on the page."""
    if not cfg.proxy_trusted:
        if cfg.totp == "external":
            rep.line("WARN", "one-time codes", "totp = external has no effect without [proxy]")
        return
    hosts = ", ".join(cfg.proxy_public_host)
    if cfg.totp == "off":
        rep.line("FAIL", "ACCESS FROM OUTSIDE", "%s is open to the outside with the Linux password alone. Whoever "
                 "guesses or steals one password is in. Set \"totp = external\" in [auth], run \"srvmonctl totp\" "
                 "for each person, then restart" % hosts)
    else:
        rep.line("OK", "outside access", "%s, with password and one-time code%s"
                 % (hosts, ", view only" if cfg.proxy_read_only else ""))
    if not cfg.proxy_read_only:
        rep.line("WARN", "outside access", "read_only = no: administrators can switch servers off from the internet")
    for net in cfg.proxy_trusted:
        if net.is_loopback:
            rep.line("WARN", "proxy", "trusted = %s: everybody with an account on this machine can also connect from "
                     "there and claim to be any visitor. They still need password and code, but login limits per "
                     "address do not hold for them. A page opened here as https://localhost no longer works" % net)
        elif net.num_addresses > 256:
            rep.line("WARN", "proxy", "trusted = %s covers %d addresses. Name only the proxy itself"
                     % (net, net.num_addresses))
    if cfg.proxy_client_ip_header == "X-Forwarded-For":
        rep.line("OK", "proxy", "visitor address from X-Forwarded-For (the proxy must append to it)")
    else:
        rep.line("OK", "proxy", "visitor address from %s. The proxy must overwrite it: make sure visitors cannot reach "
                 "the proxy in another way and send this header themselves" % cfg.proxy_client_ip_header)


def _check_extras(cfg, rep):
    from . import notify
    names = notify.channels(cfg)
    if names:
        rep.line("OK", "notifications", "by %s for %s problems. Nothing was sent now; try it on the page under Settings"
                 % (", ".join(names), "urgent" if cfg.notify_min_level == "crit" else "all"))
        if not cfg.notify_link:
            rep.line("WARN", "notifications", "[notify] link is empty: messages cannot lead to the page")
        if cfg.notify_webhook_url.startswith("http:"):
            rep.line("WARN", "notifications", "webhook_url is not https: others on the network can read the messages")
        if cfg.notify_smtp_host and cfg.notify_smtp_security == "none":
            rep.line("WARN", "notifications", "smtp_security = none: mail travels unencrypted to the mail server")
    else:
        rep.line("OK", "notifications", "off: problems are shown on the page only, nobody is told")
    if cfg.checks:
        rep.line("OK", "services", "%d watched: %s" % (len(cfg.checks), ", ".join(c.name for c in cfg.checks)))
        if any(c.kind == "http" and not c.verify_tls for c in cfg.checks):
            rep.line("WARN", "services", "verify_tls = no for: %s. A false certificate there goes unnoticed"
                     % ", ".join(c.name for c in cfg.checks if c.kind == "http" and not c.verify_tls))
        if any(c.kind == "ping" for c in cfg.checks) and not shutil.which("ping"):
            rep.line("FAIL", "services", "a check uses ping, but the ping program is not installed")
    if cfg.metrics_token:
        rep.line("OK", "metrics", "/metrics answers with the token, not through the proxy")
    if not shutil.which("smartctl", path="/usr/sbin:/usr/bin:/sbin:/bin"):
        rep.line("WARN", "disk health", "smartctl is not installed here (package smartmontools): failing disks of the "
                 "main node are not noticed early")


def _check_terminal(cfg, rep):
    import socket
    from . import terminal
    if not cfg.terminal_enabled:
        return rep.line("OK", "terminal", "off")
    if not terminal.ssh_program():
        rep.line("FAIL", "terminal", "the ssh program is not installed (package openssh-clients or openssh-client)")
    elif not terminal.own_host_keys():
        rep.line("FAIL", "terminal", "this user cannot read %s, so nobody can sign in on the main node"
                 % terminal.HOST_KEYS)
    else:
        rep.line("OK", "terminal", "on for administrators, who sign in on each server with their own account there. "
                 "Closes after %d minute(s) without a key press" % cfg.terminal_idle_minutes)
        try:
            with socket.create_connection(("127.0.0.1", cfg.main.ssh_port), 5):
                pass
        except OSError:
            rep.line("WARN", "terminal", "the SSH server of this main node does not answer on 127.0.0.1 port %d: see "
                     "ssh_port in [main]" % cfg.main.ssh_port)
    if cfg.terminal_external:
        if not cfg.proxy_trusted or cfg.proxy_read_only or cfg.totp == "off":
            rep.line("WARN", "terminal", "external = yes has no effect: it also needs [proxy] with read_only = no, and "
                     "one-time codes (totp in [auth])")
        else:
            rep.line("WARN", "terminal", "open to the outside: whoever takes over an administrator's browser out there "
                     "gets as far as the login of every server. external = no in [terminal] closes it")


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
    _check_outside(cfg, rep)
    _check_extras(cfg, rep)
    _check_terminal(cfg, rep)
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
