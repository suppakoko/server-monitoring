"""The browser terminal under the real unit; runs as root in the main-node container. Usage: terminal.py PHASE [VALUE...]
A small WebSocket client (RFC 6455) plays the browser."""
import base64
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
PHASE, ARGS = sys.argv[1], sys.argv[2:]
sys.argv = ["ops.py", "none"]
import api  # noqa: E402
import ops  # noqa: E402
from api import MAIN, PW, check, signed_in  # noqa: E402
from ops import Outside, ctl, fresh_code, wait_for  # noqa: E402

MARK = "typed-marker-7351"
NODE_PW = "Term-pw 1"
CONF = "/etc/srvmon/srvmon.conf"
ADMINS = ("t1", "t2", "t3", "t4")
PW.update({a: "Admin-pw 1" for a in ADMINS})


class Closed(Exception):
    pass


class Term(object):
    """One terminal tab."""

    def __init__(self, client, node, login=None, ticket=None, origin=None, address="127.0.0.1", port=None, host=None):
        self.buf, self.out, self.reason, self.sock = b"", b"", None, None
        self.status, self.data = 200, {"ticket": ticket}
        if ticket is None:
            body = {"node": node}
            if login:
                body["login"] = login
            self.status, self.data = client.call("POST", "/api/terminal", body)
            if self.status != 200:
                return
        port = port or api.PORT
        host = host or "%s:%d" % (address, port)
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        self.sock = ctx.wrap_socket(socket.create_connection((address, port), 15))
        self.sock.sendall(("GET /api/terminal/ws HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nCookie: %s\r\nUpgrade: websocket\r\n"
                           "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: %s\r\n\r\n"
                           % (host, origin or "https://" + host, client.cookie or "x=y",
                              base64.b64encode(os.urandom(16)).decode())).encode())
        while b"\r\n\r\n" not in self.buf:
            data = self.sock.recv(4096)
            if not data:
                break
            self.buf += data
        head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        self.http = int((head.split() + [b"0", b"0"])[1])
        if self.http == 101:
            self.send(self.data["ticket"], text=True)
            self.resize(100, 30)

    def send(self, data, text=False, opcode=None):
        data = data.encode() if isinstance(data, str) else data
        mask = os.urandom(4)
        n = len(data)
        size = struct.pack("!B", 128 | n) if n < 126 else struct.pack("!BH", 128 | 126, n)
        head = struct.pack("!B", 128 | (opcode or (1 if text else 2)))
        self.sock.sendall(head + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def resize(self, cols, rows):
        self.send(json.dumps({"type": "resize", "cols": cols, "rows": rows}), text=True)

    def need(self, n):
        while len(self.buf) < n:
            data = self.sock.recv(65536)
            if not data:
                raise Closed()
            self.buf += data
        part, self.buf = self.buf[:n], self.buf[n:]
        self.taken += part
        return part

    def frame(self, timeout):
        """Reads one frame into out or reason. If it is not there in time, nothing of it is lost."""
        self.taken = b""
        try:
            self.one(timeout)
        except socket.timeout:
            self.buf = self.taken + self.buf
            raise

    def one(self, timeout):
        self.sock.settimeout(timeout)
        first, second = bytearray(self.need(2))
        n = second & 127
        if n == 126:
            n = struct.unpack("!H", self.need(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self.need(8))[0]
        data = self.need(n)
        opcode = first & 15
        if opcode == 9:
            self.send(data, opcode=10)
        elif opcode == 8:
            raise Closed()
        elif opcode == 1:
            message = json.loads(data.decode())
            if message.get("type") == "end":
                self.reason = message.get("reason")
        elif opcode in (0, 2):
            self.out += data

    def until(self, pattern, seconds=20):
        """Reads until the output matches; -> is it there? What came before is forgotten."""
        end = time.time() + seconds
        while not re.search(pattern.encode(), self.out):
            left = end - time.time()
            if left <= 0:
                return False
            try:
                self.frame(left)
            except (Closed, OSError):
                return bool(re.search(pattern.encode(), self.out))
        return True

    def ended(self, seconds=15):
        """-> the reason the server gave when it closed, "no reason" or None = still open"""
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.frame(max(0.1, end - time.time()))
            except Closed:
                return self.reason or "no reason"
            except socket.timeout:
                break
            except OSError:
                return self.reason or "no reason"
        return self.reason

    def sign_in(self, password):
        if not self.sock or self.http != 101 or not self.until("assword:"):
            return False
        self.out = b""
        self.send(password + "\r")
        # What is typed before the prompt appears is thrown away.
        return self.until(r"[$] ") and self.run("echo in-$((40+2))", "in-42")

    def run(self, command, pattern, seconds=20):
        self.out = b""
        self.send(command + "\r")
        return self.until(pattern, seconds)

    def pump(self):
        """Reads what is there, as a browser does: it answers pings, or the server would take us for gone."""
        try:
            while True:
                self.frame(0.01)
        except (Closed, OSError):
            pass

    def close(self):
        if self.sock:
            self.sock.close()


def clients():
    """Processes of the web user on a pseudo-terminal: the ssh clients of terminals, not those that monitor."""
    r = subprocess.run(["ps", "-u", "srvmon", "-o", "pid=,tty=,args="], stdout=subprocess.PIPE)
    return [l for l in r.stdout.decode().splitlines() if l.split()[1] != "?"]


def none_left(seconds=10):
    return wait_for(lambda: not clients(), seconds)


def usage():
    pid = subprocess.check_output(["systemctl", "show", "-p", "MainPID", "srvmon"]).decode().strip().split("=")[1]
    with open("/proc/%s/status" % pid) as f:
        rss = int(re.search(r"VmRSS:\s+(\d+)", f.read()).group(1))
    # Only the number: what the entries point to may not be read in a container.
    return {"fds": len(os.listdir("/proc/%s/fd" % pid)), "rss": rss, "pid": pid,
            "pts": len([n for n in os.listdir("/dev/pts") if n.isdigit()])}


def opened(client, node, login=None, password=None):
    """Opens and signs in; waits while opening is rate-limited."""
    end = time.time() + 150
    while True:
        t = Term(client, node, login)
        if t.status != 429 or time.time() > end:
            break
        time.sleep(3)
    t.good = t.status == 200 and t.sign_in(password)
    return t


def phase_off():
    c = signed_in()
    check("terminal off: not offered", not c.call("GET", "/api/me")[1].get("terminal"))
    status, data = c.call("POST", "/api/terminal", {"node": MAIN})
    check("terminal off: opening one gives 404", status == 404, (status, data))
    t = Term(c, MAIN, ticket="x" * 40)
    check("terminal off: no WebSocket either", t.http == 404, t.http)
    t.close()


def phase_switch(port):
    c = signed_in()
    rc, text = ctl("terminal", "on")
    check("terminal on explains and asks", rc == 1 and "alice" in text and "--yes" in text, text)
    check("... and has changed nothing", c.call("GET", "/api/me")[1].get("terminal") is not True)
    rc, text = ctl("terminal", "on", "--yes")
    check("terminal on, with the port of this server's SSH", rc == 0 and "port %s" % port in text, text)
    with open(CONF) as f:
        conf = f.read()
    check("both are in the conf, once", len(re.findall(r"(?m)^ssh_port = %s$" % port, conf)) == 1
          and len(re.findall(r"(?m)^enabled = yes$", conf)) == 1, "")
    ok = wait_for(lambda: c.call("GET", "/api/me")[1].get("terminal") is True, 10)
    check("in use at once, nobody signed out", ok, c.call("GET", "/api/me"))
    rc, text = ctl("terminal", "on", "--yes")
    check("a second time: nothing to do", rc == 0 and "Nothing was changed" in text, text)
    rc, text = ctl("doctor")
    check("doctor: terminal works here", re.search(r"terminal.*on for administrators", text), text)


def phase_gentle():
    """New SSH servers shut out an address that connects again and again without logging in. doctor must not cause that."""
    for _ in range(4):
        rc, text = ctl("doctor")
    check("doctor again and again: still fine", re.search(r"terminal.*on for administrators", text) and "server n02: connected" in text, text)
    c = signed_in()
    for node, login, password in ((MAIN, None, PW["alice"]), ("n02", "term", NODE_PW)):
        t = Term(c, node, login)
        check("%s: and it still lets people sign in" % node, t.status == 200 and t.sign_in(password), (t.data, t.out))
        t.close()


def phase_use():
    c = signed_in()
    page = c.call("GET", "/terminal.html")
    check("the page of the terminal is served", page[0] == 200, page[0])
    t = opened(c, MAIN, None, PW["alice"])
    if not check("main server: sign in with one's own password", t.good, (t.status, t.data, t.out)):
        return
    check("main server: it is the person's own account", t.run("id -un", r"[\r\n]alice\r"), t.out)
    t.resize(132, 43)
    time.sleep(0.5)
    check("main server: the window size arrives", t.run("stty size", "43 132"), t.out)
    check("no srvmon key, no forwarding", t.run("echo agent=$SSH_AUTH_SOCK= display=$DISPLAY=", r"agent== display==\r"), t.out)
    t.run("echo %s" % MARK, MARK)
    t.out = b""
    for text in ("\r~!id -un\r", "\r~!\r", "\r~C\r", "\r~C-L 9999:127.0.0.1:22\r", "\r~.\r"):
        t.send(text)
        time.sleep(0.5)
    good = t.run("echo still-$((40+2)) $(id -un)", r"still-42 alice\r")
    check("~! and ~C and ~. are ordinary text, no shell as srvmon", good and not re.search(rb"(?m)^srvmon\r?$|ssh> ", t.out),
          t.out)
    n02 = opened(c, "n02", "term", NODE_PW)
    check("sub node: sign in with another account there", n02.good and n02.run("echo $(id -un)@$(hostname)", "term@n02"),
          (n02.status, n02.data, n02.out))
    check("each is one ssh of the service user", len(clients()) == 2, clients())
    check("the password is on no command line", NODE_PW not in "".join(clients()))
    n02.send("exit\r")
    check("exit closes it with its reason", n02.ended() == "exit", n02.reason)
    n02.close()
    wrong = Term(c, "n02", "term")
    wrong.until("assword:")
    wrong.out = b""
    wrong.send("wrong\r")
    check("a wrong password is refused by the server itself", wrong.until("denied|assword:"), wrong.out)
    wrong.close()

    ticket = c.call("POST", "/api/terminal", {"node": "n02", "login": "term"})[1].get("ticket")
    first = Term(c, "n02", ticket=ticket)
    check("a ticket works once", first.until("assword:"), first.out)
    second = Term(c, "n02", ticket=ticket)
    check("and not twice", second.ended(10) and b"assword" not in second.out, (second.reason, second.out))
    first.close()
    for what, kw in (("another site", {"origin": "https://evil.example.org"}),):
        ticket = c.call("POST", "/api/terminal", {"node": "n02", "login": "term"})[1].get("ticket")
        bad = Term(c, "n02", ticket=ticket, **kw)
        check("%s cannot open it" % what, bad.http == 403, bad.http)
        bad.close()
    status, data = c.call("POST", "/api/terminal", {"node": "n02", "login": "-oProxyCommand=id"})
    check("an account name that looks like an option is refused", status in (400, 422), (status, data))

    bob = signed_in("bob")
    check("not an administrator: not offered", not bob.call("GET", "/api/me")[1].get("terminal"))
    status, data = bob.call("POST", "/api/terminal", {"node": MAIN})
    check("not an administrator: refused", status == 403, (status, data))

    c.call("POST", "/api/logout", {})
    check("signing out ends the terminal", t.ended() == "signed_out", t.reason)
    check("and its ssh", none_left(), clients())
    t.close()
    text = json.dumps(signed_in().call("GET", "/api/audit")[1])
    check("the activity record names open and close", "terminal open" in text and "n02 term" in text and "signed_out" in text
          and "not signed in" in text, text[:500])


def phase_cycles():
    c = signed_in()
    none_left()
    warm = opened(c, "n02", "term", NODE_PW)
    warm.close()
    none_left()
    time.sleep(3)
    before = usage()
    warm = opened(c, "n02", "term", NODE_PW)
    now = usage()
    check("open files and pseudo-terminals can be counted (%d, then %d with one open)" % (before["fds"], now["fds"]),
          before["fds"] > 5 and now["fds"] > before["fds"] and now["pts"] == before["pts"] + 1, (before, now))
    warm.close()
    good = 0
    for i in range(20):
        t = opened(c, (MAIN, "n02")[i % 2], (None, "term")[i % 2], (PW["alice"], NODE_PW)[i % 2])
        good += t.good
        if i % 4 == 0:
            t.send("exit\r")
            t.ended()
        t.close()               # otherwise like a closed tab, without a word
    check("20 times open and close", good == 20, good)
    none_left()
    after = wait_for(lambda: (lambda u: u if u["fds"] <= before["fds"] + 2 else None)(usage()), 20) or usage()
    check("no ssh is left", not clients(), clients())
    check("no pseudo-terminal is left", after["pts"] <= before["pts"], (before, after))
    check("no open file is left (%d before, %d after)" % (before["fds"], after["fds"]), after["fds"] <= before["fds"] + 2, (before, after))
    check("it is still the same process", after["pid"] == before["pid"])


def phase_limit():
    people = [signed_in(a) for a in ADMINS]
    looking = signed_in()
    start = usage()
    terms = []
    for person, name in zip(people, ADMINS):
        for _ in range(3):
            terms.append(opened(person, MAIN, None, PW[name]))
            for t in terms:
                t.pump()
    check("12 terminals of 4 people", sum(t.good for t in terms) == 12, [t.status for t in terms])
    status, data = people[0].call("POST", "/api/terminal", {"node": MAIN})
    check("a 4th for one person is refused", status == 429, (status, data))
    status, data = looking.call("POST", "/api/terminal", {"node": MAIN})
    check("a 13th in all is refused", status == 429, (status, data))
    for t in terms[:6]:
        t.send("yes flood-flood-flood-flood-flood-flood\r")     # and nobody reads the output
    time.sleep(5)
    slowest, stamps = 0, set()
    for _ in range(20):
        t0 = time.time()
        status, data = looking.call("GET", "/api/nodes")
        slowest = max(slowest, time.time() - t0)
        stamps.add(json.dumps([n.get("updated", n.get("cpu")) for n in data["nodes"]], sort_keys=True))
        time.sleep(0.5)
    now = usage()
    check("the overview stays quick meanwhile (slowest answer %.2f s)" % slowest, slowest < 2, slowest)
    check("and its figures go on", len(stamps) > 2, len(stamps))
    check("output nobody reads does not pile up in memory (+%d MB)" % ((now["rss"] - start["rss"]) // 1024),
          now["rss"] - start["rss"] < 80 * 1024, (start, now))
    check("a quiet terminal still answers", terms[11].run("echo ok-$((40+2))", "ok-42"), terms[11].out)
    rc, text = ctl("terminal", "off", "--yes")
    check("terminal off", rc == 0, text)
    check("closes the open ones with the reason", terms[11].ended() == "off", terms[11].reason)
    check("no ssh is left, flooded or not", none_left(15), clients())
    check("after that: 404", looking.call("POST", "/api/terminal", {"node": MAIN})[0] == 404)
    for t in terms:
        t.close()
    rc, text = ctl("terminal", "on", "--yes")
    check("and on again", rc == 0, text)


def phase_idle():
    """With idle_minutes = 1."""
    c = signed_in()
    t = opened(c, "n02", "term", NODE_PW)
    t0 = time.time()
    # A second one, where a program keeps asking for the position of the cursor. The browser answers by itself.
    asking = opened(signed_in("t4"), MAIN, None, PW["t4"])
    asking.out = b""
    asking.send("while :; do printf '\\033[6n'; sleep 3; done\r")
    t1 = time.time()
    answers = 0
    while time.time() - t1 < 120 and not asking.reason:
        try:
            asking.frame(1)
        except socket.timeout:
            pass
        except (Closed, OSError):
            break
        while b"\x1b[6n" in asking.out:
            asking.out = asking.out.partition(b"\x1b[6n")[2]
            try:
                asking.send("\x1b[24;80R")
                answers += 1
            except OSError:
                break
    took = time.time() - t1
    check("the terminal's own answers do not count as typing (%d answers, closed after %d s)" % (answers, took),
          asking.reason == "idle" and answers > 5 and 45 < took < 100, (asking.reason, answers, took))
    reason = t.ended(10)
    check("an unused terminal closes by itself", reason == "idle" and time.time() - t0 > 45, reason)
    check("with its ssh", none_left(), clients())


def phase_rights():
    """People who are no longer administrators, or whose account is locked, lose their terminal."""
    group = "wheel" if os.path.exists("/etc/redhat-release") else "sudo"
    for name, argv, undo in (("t1", ["gpasswd", "-d", "t1", group], ["usermod", "-aG", group, "t1"]),
                             ("t2", ["usermod", "-L", "t2"], ["usermod", "-U", "t2"])):
        c = signed_in(name)
        t = opened(c, MAIN, None, PW[name])
        check("%s has a terminal" % name, t.good, (t.status, t.data, t.out))
        subprocess.check_call(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.time()
        reason = t.ended(100)
        took = time.time() - t0
        check("%s: the open terminal ends (after %d s, %s)" % (" ".join(argv), took, reason),
              reason in ("off", "signed_out") and took < 90, reason)
        check("... with its ssh", none_left(), clients())
        status, data = c.call("POST", "/api/terminal", {"node": MAIN})
        check("... and no new one", status in (401, 403), (status, data))
        subprocess.check_call(undo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t.close()


def phase_stop():
    """Stopping the service with terminals open."""
    c = signed_in()
    terms = [opened(c, MAIN, None, PW["alice"]), opened(c, "n02", "term", NODE_PW)]
    check("two terminals are open", all(t.good for t in terms))
    terms[0].send("trap '' HUP TERM; sleep 300\r")
    t0 = time.time()
    subprocess.call(["systemctl", "stop", "srvmon"])
    took = time.time() - t0
    result = subprocess.check_output(["systemctl", "show", "-p", "Result", "srvmon"]).decode().strip()
    check("the service stops in time with terminals open (%.0f s)" % took, took < 15 and result == "Result=success", (took, result))
    check("and leaves no ssh", not clients(), clients())
    subprocess.call(["pkill", "-KILL", "-x", "sleep", "-u", "alice"])
    subprocess.call(["systemctl", "start", "srvmon"])
    ctl("health")


def phase_outside(proxy, wanted):
    """wanted: closed = the defaults; open = everything switched on for it; half = all but the phone code's part."""
    visitor = Outside(proxy)
    status, data = visitor.login_with("alice", fresh_code())
    if not check("outside: login", status == 200, (status, data)):
        return
    offered = visitor.call("GET", "/api/me")[1].get("terminal")
    t = Term(visitor, "n02", "term", address=proxy, port=443, host=ops.NAME)
    if wanted == "open":
        check("outside, with everything allowed: it works through nginx", offered is True and t.status == 200
              and t.sign_in(NODE_PW) and t.run("hostname", "n02"), (offered, t.status, t.data, t.out))
    else:
        check("outside: the terminal is refused (%s)" % wanted, not offered and t.status == 403, (offered, t.status, t.data))
        t = Term(visitor, "n02", ticket="x" * 40, address=proxy, port=443, host=ops.NAME)
        check("outside: nginx passes no WebSocket on (%s)" % wanted, t.http != 101, t.http)
    t.close()


def phase_private():
    """Nothing that was typed may be kept anywhere."""
    journal = subprocess.check_output(["journalctl", "--no-pager", "-u", "srvmon", "-u", "srvmon-helper"]).decode("utf-8", "replace")
    found = [w for w in (MARK, NODE_PW, PW["alice"]) if w in journal]
    for folder, _, files in os.walk("/var/lib/srvmon"):
        for name in files:
            if not os.path.isfile(os.path.join(folder, name)):
                continue                # a socket
            with open(os.path.join(folder, name), "rb") as f:
                data = f.read()
            found += [name for w in (MARK, NODE_PW, PW["alice"]) if w.encode() in data]
    check("nothing typed is in the journal or the data folder", not found, found)


if __name__ == "__main__":
    globals()["phase_" + PHASE](*ARGS)
    sys.exit(3 if api.failed else 0)
