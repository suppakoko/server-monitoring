"""Power control and process signals. See "Power mapping" in docs/ARCHITECTURE.md.

Messages are shown to the administrator as they are, so they say only what is known:
"accepted" is not "done", and a Wake-on-LAN packet is "sent", nothing more.
"""
import binascii
import os
import re
import shutil
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import auth

ACTIONS = ("status", "on", "shutdown", "reboot", "off", "reset")
NODE_ACTION = "/usr/local/sbin/srvmon-node-action"     # absolute: sudo's secure_path often lacks /usr/local
ACCEPTED = "srvmon: accepted"                           # printed by that script
IPMI_TIMEOUT = 20
MAX_PARALLEL = 32
_PATH = "/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/sbin:/usr/local/bin"


def _ssh(cfg, node, command, timeout=20):
    from . import remote
    return remote.run(cfg, node, command, timeout=timeout)


def _text(value):
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")


def _last_line(*texts):
    for text in texts:
        lines = [l.strip() for l in _text(text).splitlines() if l.strip()]
        if lines:
            return lines[-1][:200]
    return "no details given"


_NOT_CONNECTED = (      # messages ssh prints before any command could have been sent
    ("could not resolve hostname", "the host name cannot be resolved"),
    ("host identification has changed", "the SSH host key has changed (known_hosts)"),
    ("host key is known", "the SSH host key is not registered yet (known_hosts)"),
    ("host key verification failed", "the SSH host key is unknown or has changed (known_hosts)"),
    ("permission denied", "SSH refused the monitoring key (is it in authorized_keys?)"),
    ("too many authentication failures", "SSH refused the monitoring key"),
    ("connection refused", "the machine answers, but SSH is not running on that port"),
    ("no route to host", "no route to the machine (switched off, or a network problem)"),
    ("network is unreachable", "the network is unreachable"),
    ("connection timed out", "no answer (switched off, or blocked by a firewall)"),
    ("operation timed out", "no answer (switched off, or blocked by a firewall)"),
    ("exchange_identification", "SSH closed the connection before sign-in"),
    ("banner exchange", "SSH did not answer in time"),
)
# Whole-line forms that ssh prints only before a session exists, so the command was certainly not sent.
# A message missing here costs certainty ("not confirmed"); it can never turn a failure into a success.
_NOT_SENT = re.compile(r"^(ssh: connect to host |ssh: could not resolve hostname |host key verification failed"
                       r"|(kex|ssh)_exchange_identification: |\S+: permission denied \()", re.I | re.M)


def _ssh_itself_failed(rc):
    """ssh returns 255 for its own errors; a negative rc, None or 124 is our timeout."""
    return rc is None or rc < 0 or rc in (124, 255)


def _confirmed(out, action):
    """The only proof of success: the line srvmon-node-action prints once the request is taken."""
    return any(re.match(re.escape("%s %s" % (ACCEPTED, action)) + r"\b", line.strip())
               for line in _text(out).splitlines())


def _failure(rc, out, err):
    """(certain, text) for an unconfirmed command. certain = it was not carried out."""
    low = _text(err).lower()
    if rc == 127 and low.startswith("cannot run"):
        return True, "nothing was sent: %s" % explain_ssh(rc, err)
    if _ssh_itself_failed(rc):
        if rc == 255 and _NOT_SENT.search(low):
            return True, "could not connect, nothing was sent: %s" % explain_ssh(rc, err)
        return False, "not confirmed (%s): the command may or may not have arrived" % explain_ssh(rc, err)
    if rc == 0 or rc >= 128:            # 128+n: killed by a signal, perhaps by the shutdown itself
        return False, "not confirmed: the node answered, but did not say that it accepted the command"
    if "password is required" in low or "not allowed" in low or "not in the sudoers" in low \
            or "terminal is required" in low:
        return True, "the node refused: the sudo rule for srvmon-node-action is missing"
    if rc == 127 or "command not found" in low:
        return True, "srvmon-node-action is not installed on the node"
    last = _last_line(err, out)
    if last.startswith("srvmon: "):         # srvmon-node-action explains itself
        return True, last[len("srvmon: "):]
    return True, "the node refused: %s" % last


def explain_ssh(rc, err):
    """Plain words for an ssh failure, or None if ssh itself worked."""
    if rc == 127 and _text(err).startswith("cannot run"):       # from remote.run_argv
        return "the ssh client is not installed on the main node"
    if not _ssh_itself_failed(rc):
        return None
    low = _text(err).lower()
    for needle, words in _NOT_CONNECTED:
        if needle in low:
            return words
    return "SSH failed: %s" % _last_line(err) if rc == 255 else "no answer in time"


# ---------------------------------------------------------------- IPMI and Wake-on-LAN

def ipmitool_path():
    return shutil.which("ipmitool", path=os.environ.get("PATH", "") + ":" + _PATH)


def ipmi(cfg, node, *command):
    """Run one ipmitool command. (ok, text)"""
    tool = ipmitool_path()
    if not tool:
        return False, "ipmitool is not installed on the main node"
    argv = [tool, "-I", node.bmc_interface, "-H", node.bmc_address]
    if node.bmc_user:
        argv += ["-U", node.bmc_user]
    argv += ["-E", "-N", "3", "-R", "2"] + list(command)
    # A fresh environment: ipmitool prefers IPMITOOL_PASSWORD, so nothing inherited may interfere.
    env = {"PATH": _PATH, "LC_ALL": "C", "IPMI_PASSWORD": node.bmc_password}
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, start_new_session=True)
    except OSError as e:
        return False, "cannot run ipmitool: %s" % e.strerror
    try:
        out, err = proc.communicate(timeout=IPMI_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return False, "the BMC did not answer in time" + (
            "" if command[-1] == "status" else "; it is not known whether it carried out the command")
    if proc.returncode != 0:
        return False, "the BMC refused or did not answer: %s" % _last_line(err, out)
    return True, _text(out).strip()


def send_wol(mac, broadcast):
    packet = b"\xff" * 6 + binascii.unhexlify(mac.replace(":", "")) * 16
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for port in (9, 7, 9):
            sock.sendto(packet, (broadcast, port))
    finally:
        sock.close()


# ---------------------------------------------------------------- public functions

def capabilities(cfg, node):
    """Which actions are configured. Cheap: no network."""
    if node.role == "main":
        own = bool(cfg.allow_main_power)
        return {"status": True, "on": False, "shutdown": own, "reboot": own, "off": False, "reset": False}
    bmc = bool(node.bmc_address) and ipmitool_path() is not None
    return {"status": True, "on": bmc or bool(node.mac), "shutdown": True, "reboot": True,
            "off": bmc, "reset": bmc}


def status(cfg, node):
    """("on" | "off" | "unknown", message). An unreachable node is unknown, never "off"."""
    if node.role == "main":
        return "on", "power is on"
    problem = ""
    if node.bmc_address:
        ok, text = ipmi(cfg, node, "chassis", "power", "status")
        low = text.lower()
        if ok and low.endswith("is on"):
            return "on", "power is on (reported by the BMC)"
        if ok and low.endswith("is off"):
            return "off", "power is off (reported by the BMC)"
        problem = (text if not ok else "unexpected BMC answer: %s" % _last_line(text)) + "; "
    rc, _, err = _ssh(cfg, node, "true", timeout=cfg.ssh_timeout + 4)
    reason = explain_ssh(rc, err)
    if reason is None:
        return "on", problem + "power is on (the node answers over SSH)"
    return "unknown", problem + "power state unknown: %s" % reason


def _power_on(cfg, node):
    said = ""
    if node.bmc_address:
        ok, text = ipmi(cfg, node, "chassis", "power", "on")
        if ok:
            return True, "power-on accepted by the BMC; booting takes a few minutes"
        said = text
        if not node.mac:
            return False, said
        said += "; "
    if not node.mac:
        return False, "not configured: power-on needs a BMC address or a MAC address for Wake-on-LAN"
    try:
        send_wol(node.mac, node.wol_broadcast)
    except OSError as e:
        return False, said + "Wake-on-LAN packet could not be sent: %s" % (e.strerror or e)
    return True, said + "Wake-on-LAN packet sent; there is no confirmation, so watch whether the node comes up"


def _soft(cfg, node, action):
    """Clean shutdown or reboot over SSH."""
    rc, out, err = _ssh(cfg, node, "sudo -n %s %s" % (NODE_ACTION, action))
    if _confirmed(out, action):         # whatever happened to the connection afterwards
        return True, "%s accepted by the node; it starts in a few seconds" % action
    certain, problem = _failure(rc, out, err)
    if action == "shutdown" and node.bmc_address:
        # Harmless if the first request did arrive: the machine is then already going down.
        ok, text = ipmi(cfg, node, "chassis", "power", "soft")
        if ok:
            return True, "over SSH: %s; a soft shutdown through the BMC was %s" \
                % (problem, "accepted instead" if certain else "requested as well and accepted")
        problem += "; BMC fallback failed too: " + text
    return False, problem


def _helper_problem(e):
    return "%s; it is not known whether the command was carried out" % e if e.sent else str(e)


def execute(cfg, node, action):
    """(ok, message). Never raises for an operational failure."""
    if action not in ACTIONS:
        return False, "unknown action"
    if node.role == "main":
        if action == "status":
            return True, status(cfg, node)[1]
        if action not in ("shutdown", "reboot"):
            return False, "not possible for the main node: it runs this web page"
        if not cfg.allow_main_power:
            return False, "power control of the main node is disabled (allow_main_power = no)"
        try:
            reply = auth.helper_request(cfg, {"op": "action", "action": action}, timeout=20)
        except auth.HelperError as e:
            return False, _helper_problem(e)
        return bool(reply.get("ok")), reply.get("message") or "srvmon-helper gave no reason"
    if action == "status":
        state, message = status(cfg, node)
        return state != "unknown", message
    if action == "on":
        return _power_on(cfg, node)
    if action in ("shutdown", "reboot"):
        return _soft(cfg, node, action)
    if not node.bmc_address:
        return False, "not configured: this action needs a BMC (bmc_address)"
    ok, text = ipmi(cfg, node, "chassis", "power", action)
    if ok:
        return True, "hard power %s accepted by the BMC" % action
    return False, text


def execute_many(cfg, nodes, action):
    """[{"node", "ok", "message"}] in the order given. Sub nodes run in parallel; the main node
    goes last, so that its own shutdown cannot cut off commands still on their way."""
    def one(node):
        try:
            ok, message = execute(cfg, node, action)
        except Exception as e:
            ok, message = False, "internal error: %s" % type(e).__name__
        return {"node": node.name, "ok": bool(ok), "message": message}

    subs = [n for n in nodes if n.role != "main"]
    done = {}
    if subs:
        with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(subs))) as pool:
            for result in pool.map(one, subs):
                done[result["node"]] = result
    for node in nodes:
        if node.role == "main":
            done[node.name] = one(node)
    return [done[n.name] for n in nodes]


def kill(cfg, node, pid, start, signame):
    """Signal one process; `start` (clock ticks) proves it is still the same one. (ok, message)"""
    if signame not in ("TERM", "KILL"):
        return False, "signal must be TERM or KILL"
    pid, start = int(pid), int(start)
    if pid <= 1 or start < 0:
        return False, "this process is protected"
    if node.local:
        try:
            reply = auth.helper_request(cfg, {"op": "kill", "pid": pid, "start": start, "signal": signame},
                                        timeout=20)
        except auth.HelperError as e:
            return False, _helper_problem(e)
        return bool(reply.get("ok")), reply.get("message") or "srvmon-helper gave no reason"
    rc, out, err = _ssh(cfg, node, "sudo -n %s kill %d %d %s" % (NODE_ACTION, pid, start, signame))
    if _confirmed(out, "kill"):
        return True, "SIG%s sent to process %d" % (signame, pid)
    return False, _failure(rc, out, err)[1]
