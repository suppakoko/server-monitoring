"""The terminal in the browser, with a small program in the place of ssh. The real ssh: tests/e2e."""
import base64
import copy
import glob
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_proxy  # noqa: E402
import test_web  # noqa: E402
from srvmon import __main__ as cli  # noqa: E402
from srvmon import config, terminal, web  # noqa: E402

# Behaves like ssh: password without echo, then a raw pty. What "the other side" does depends on the login name.
FAKE_SSH = r'''#!%s
import json, os, signal, sys, termios, time, tty
with open(%r, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "pid": os.getpid(), "sid": os.getsid(0),
                        "fds": sorted(os.listdir("/proc/self/fd")), "umask": 0}) + "\n")
login = sys.argv[sys.argv.index("-l") + 1]
if login == "unreachable":
    print("ssh: connect to host: No route to host")
    sys.exit(255)
fd = os.open("/dev/tty", os.O_RDWR)
for n in range(3):
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSAFLUSH, new)
    os.write(fd, b"password: ")
    word = b""
    while not word.endswith(b"\n"):
        word += os.read(fd, 100)
    termios.tcsetattr(fd, termios.TCSAFLUSH, old)
    if word == b"pw\n":
        break
    os.write(fd, b"Permission denied\r\n")
else:
    sys.exit(255)
tty.setraw(0)
os.write(1, b"WELCOME")
if login == "flood":
    while True:
        os.write(1, b"x" * 65536)
if login == "ten":
    for n in range(160):
        os.write(1, bytes([n]) * 65536)
    sys.exit(0)
if login == "stubborn":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    os.write(1, b"READY")
    time.sleep(60)              # not for ever: the tests themselves may be killed
    sys.exit(0)
if login == "deaf":
    time.sleep(600)
if login == "size":
    def show(*_):
        os.write(1, ("%%dx%%d;" %% os.get_terminal_size(0)).encode())
    signal.signal(signal.SIGWINCH, show)
    show()
    while True:
        time.sleep(0.05)
while True:
    data = os.read(0, 65536)
    if data == b"exit\r" or not data:
        break
    os.write(1, data)
'''
KEY = base64.b64encode(b"0123456789abcdef").decode()


class Ws(object):
    """Just enough of a browser, and some things a browser would never do."""

    def __init__(self, sock, head):
        self.sock, self.buf = sock, b""
        sock.sendall(head)
        while b"\r\n\r\n" not in self.buf:
            data = sock.recv(4096)
            if not data:
                break
            self.buf += data
        self.head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        self.status = int(self.head.split()[1]) if self.head else 0
        self.output, self.end, self.code, self.pongs = b"", None, None, []

    def send(self, kind, data, first=None, mask=b"abcd", size=None):
        n = len(data) if size is None else size
        head = bytes([0x80 | kind if first is None else first])
        bit = 0x80 if mask else 0
        head += bytes([bit | n]) if n < 126 else bytes([bit | 126]) + struct.pack("!H", n) if n < 65536 \
            else bytes([bit | 127]) + struct.pack("!Q", n)
        self.sock.sendall(head + (mask + terminal.unmask(data, mask) if mask else data))

    def keys(self, text):
        self.send(2, text if isinstance(text, bytes) else text.encode())

    def _need(self, n):
        while len(self.buf) < n:
            data = self.sock.recv(262144)
            if not data:
                raise EOFError
            self.buf += data

    def frame(self):
        self._need(2)
        first, n, at = self.buf[0], self.buf[1], 2
        assert not n & 0x80, "the server must not mask"
        if n >= 126:
            at = 4 if n == 126 else 10
            self._need(at)
            n = int.from_bytes(self.buf[2:at], "big")
        self._need(at + n)
        data, self.buf = self.buf[at:at + n], self.buf[at + n:]
        kind = first & 15
        if kind == 2:
            self.output += data
        elif kind == 1:
            self.end = json.loads(data.decode())
        elif kind == 8:
            self.code = struct.unpack("!H", data[:2])[0]
        elif kind == 9:
            self.send(10, data)
        elif kind == 10:
            self.pongs.append(data)
        return kind, data

    def until(self, text, seconds=15):
        text = text if isinstance(text, bytes) else text.encode()
        self.sock.settimeout(seconds)
        while text not in self.output:
            self.frame()
        before, _, self.output = self.output.partition(text)
        return before

    def over(self, seconds=15):
        """Read to the end; the reason that was given."""
        end = time.monotonic() + seconds
        try:
            while self.code is None and time.monotonic() < end:
                self.sock.settimeout(max(0.1, end - time.monotonic()))
                self.frame()
        except (EOFError, OSError):
            pass
        return self.end["reason"] if self.end else None


class TerminalMixin(object):
    def prepare(self):
        self.record = os.path.join(self.data, "ssh.log")
        program = os.path.join(self.data, "ssh")
        with open(program, "w") as f:
            f.write(FAKE_SSH % (sys.executable, self.record))
        os.chmod(program, 0o755)
        patch = mock.patch.object(terminal, "ssh_program", lambda: program)
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg.terminal_enabled = True
        self.cfg.admin_groups = ["wheel"]
        self.addCleanup(self.all_gone)

    def all_gone(self):
        """Whatever a test did: no process, no pty, no thread and no place in a limit stays behind."""
        self.app.terminals.stop()
        self.app.terminals.wait(10)
        self.assertEqual((self.app.terminals._open, self.app.terminals._running), ([], 0))
        for call in self.calls():
            self.assertFalse(os.path.exists("/proc/%d" % call["pid"]), "still there: %s" % call)

    def calls(self):
        if not os.path.exists(self.record):
            return []
        with open(self.record) as f:
            return [json.loads(line) for line in f]

    def ticket(self, node="n01", login="cat", want=200):
        status, data = self.call("POST", "/api/terminal", {"node": node, "login": login})
        self.assertEqual(status, want, data)
        return data["ticket"] if want == 200 else data["error"]

    def head(self, path="/api/terminal/ws", **change):
        host = "127.0.0.1:%d" % self.server.port
        h = {"Host": host, "Origin": "https://" + host, "Upgrade": "websocket", "Connection": "keep-alive, Upgrade",
             "Sec-WebSocket-Key": KEY, "Sec-WebSocket-Version": "13", "Cookie": self.cookie}
        h.update({k.replace("_", "-"): v for k, v in change.items()})
        return ("GET %s HTTP/1.1\r\n" % path + "".join("%s: %s\r\n" % (k, v) for k, v in h.items() if v is not None)
                + "\r\n").encode()

    def ws(self, **change):
        return Ws(self.tls(), self.head(**change))

    def open(self, node="n01", login="cat", sign_in=True):
        w = self.ws()
        self.assertEqual(w.status, 101)
        w.send(1, self.ticket(node, login).encode())
        if sign_in:
            self.sign_in(w)
        return w

    def sign_in(self, w):
        w.until("password: ")
        w.keys("pw\r")
        w.until("WELCOME")

    def wait_for(self, condition, seconds=10):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "waited in vain")
            time.sleep(0.02)

    def alive(self, w):
        w.send(1, b'{"type":"active"}')

    def closes(self):
        return [r for r in self.results() if r[0] == "terminal close"]


class TerminalTest(TerminalMixin, test_web.WebCase):
    def setUp(self):
        super(TerminalTest, self).setUp()
        self.prepare()
        self.login("boss")

    # -- who may

    def test_refused(self):
        self.assertEqual(self.ticket("nope", want=404), "unknown_node")
        self.assertEqual(self.ticket(None, want=404), "unknown_node")
        for login in ("-oProxyCommand=x", "a b", "a;b", "a\n", "a@b", "$(x)", "x" * 33, "루트", ["x"], 5, "%h"):
            self.assertEqual(self.ticket(login=login, want=400), "bad_request", login)
        self.assertNotIn("ProxyCommand", str(self.results()))           # might be a password
        status, _ = self.call("POST", "/api/terminal", {"node": "n01"}, headers={"X-CSRF-Token": "x"})
        self.assertEqual(status, 403)
        self.assertTrue(self.call("GET", "/api/me")[1]["terminal"])
        self.cfg.terminal_enabled = False
        self.assertFalse(self.call("GET", "/api/me")[1]["terminal"])
        self.assertEqual(self.ticket(want=404), "terminal_off")
        self.assertEqual(self.ws().status, 404)
        self.cfg.terminal_enabled = True
        self.login("ann")
        self.assertFalse(self.call("GET", "/api/me")[1]["terminal"])
        self.assertEqual(self.ticket(want=403), "forbidden")
        self.assertEqual(self.ws().status, 403)
        self.cookie = "srvmon_session=x"
        self.assertEqual(self.ws().status, 401)
        self.assertEqual(self.calls(), [])
        self.assertIn(("terminal open", "n01", "refused: forbidden"), self.results())

    def test_other_sites_and_odd_handshakes(self):
        host = "127.0.0.1:%d" % self.server.port
        for status, change in (
                (403, {"Origin": None}), (403, {"Origin": "https://evil.example.org"}), (403, {"Origin": "null"}),
                (403, {"Origin": "https://%s.evil.example.org" % host}), (403, {"Origin": "http://" + host}),
                (403, {"Origin": "https://%s\r\nOrigin: https://evil.example.org" % host}),
                (403, {"Origin": "https://127.0.0.1:1"}), (400, {"Host": "a b"}),
                (400, {"Upgrade": None}), (400, {"Upgrade": "h2c"}), (400, {"Connection": "close"}),
                (400, {"Sec_WebSocket_Key": None}), (400, {"Sec_WebSocket_Key": "short"}),
                (400, {"Sec_WebSocket_Key": KEY + "\r\nSec-WebSocket-Key: " + KEY}),
                (426, {"Sec_WebSocket_Version": "8"}), (426, {"Sec_WebSocket_Version": None}),
                (400, {"Content_Length": "5"}), (411, {"Transfer_Encoding": "chunked"})):
            self.assertEqual(self.ws(**change).status, status, change)
        for head in (self.head().replace(b"HTTP/1.1", b"HTTP/1.0"), self.head().replace(b"GET", b"HEAD")):
            self.assertEqual(Ws(self.tls(), head).status, 400)
        w = self.ws(Sec_WebSocket_Extensions="permessage-deflate", Sec_WebSocket_Protocol="x")
        self.assertEqual(w.status, 101)
        self.assertIn(b"Sec-WebSocket-Accept: BACScCJPNqyz+UBoqMH89VmURoA=", w.head)
        self.assertNotIn(b"Extensions", w.head)
        self.assertNotIn(b"WebSocket-Protocol", w.head)

    def test_ticket(self):
        def tried(token):
            w = self.ws()
            w.send(1, token.encode())
            return w.over(), w.code
        self.assertEqual(tried("wrong"), ("error", 1008))
        self.assertEqual(tried("\u1234"), ("error", 1008))
        token = self.ticket()
        w = self.ws()
        w.send(1, token.encode())
        self.sign_in(w)
        self.assertEqual(tried(token), ("error", 1008))                 # used once
        token = self.ticket()
        with mock.patch.object(terminal, "TICKET_SECONDS", -1):
            self.assertEqual(tried(self.ticket()), ("error", 1008))     # too old
        self.login("boss")                                              # another session of the same person
        self.assertEqual(tried(token), ("error", 1008))
        w = self.ws()
        w.send(2, self.ticket().encode())                               # keys before the ticket
        self.assertEqual((w.over(), w.code), ("error", 1008))
        self.assertEqual(len(self.calls()), 1)

    def test_no_ticket_in_time(self):
        with mock.patch.object(terminal, "FIRST_MESSAGE_SECONDS", 1):
            w = self.ws()
            start = time.monotonic()
            self.assertEqual((w.over(), w.code), ("error", 1008))
            self.assertLess(time.monotonic() - start, 5)

    # -- the command

    def test_what_ssh_is_started_with(self):
        self.cfg.nodes[1].ssh_port = 2222
        with mock.patch.dict(os.environ, {"DISPLAY": ":0", "SSH_ASKPASS": "/bin/x", "SSH_AUTH_SOCK": "/x", "LD_X": "1"}):
            self.open("n01", "cat").sock.close()
        call = self.calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[:4], ["-F", "/dev/null", "-e", "none"])
        self.assertEqual(argv[-6:], ["-p", "2222", "-l", "cat", "--", "192.0.2.11"])
        for option in ("EscapeChar=none", "PermitLocalCommand=no", "ProxyCommand=none", "ClearAllForwardings=yes",
                       "ForwardAgent=no", "PubkeyAuthentication=no", "IdentityAgent=none", "ControlPath=none",
                       "StrictHostKeyChecking=yes", "UserKnownHostsFile=%s/.ssh/known_hosts" % self.data):
            self.assertIn(option, argv)
        self.assertNotIn("id_ed25519", str(argv))
        self.assertEqual({k: v for k, v in call["env"].items() if k != "LC_CTYPE"}, terminal.ENV)
        self.assertEqual(call["pid"], call["sid"])
        self.assertEqual(len(call["fds"]), 5, call["fds"])      # 0 1 2, its own log file and the listing itself

    def test_main_node_has_its_own_host_keys(self):
        folder = os.path.join(self.data, "keys")
        os.mkdir(folder)
        for name, text in (("ssh_host_a_key.pub", "ssh-ed25519 " + "A" * 68 + " root@x\n"),
                           ("ssh_host_b_key.pub", "evil\nmain ssh-rsa AAAA\n"), ("ssh_host_c_key.pub", "\xff")):
            with open(os.path.join(folder, name), "w", encoding="latin-1") as f:
                f.write(text)
        self.cfg.nodes[0].name, self.cfg.nodes[0].address, self.cfg.nodes[0].ssh_port = "Main", "192.0.2.1", 2200
        with mock.patch.object(terminal, "HOST_KEYS", folder + "/ssh_host_*_key.pub"), \
                mock.patch.object(web, "_account_exists", lambda name: name == "cat"):
            self.open("Main", "cat").sock.close()
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[-6:], ["-p", "2200", "-l", "cat", "--", "127.0.0.1"])
        self.assertIn("HostKeyAlias=main", argv)
        path = os.path.join(self.data, ".ssh", "known_hosts.main")
        self.assertIn("UserKnownHostsFile=" + path, argv)
        with open(path) as f:
            self.assertEqual(f.read(), "main ssh-ed25519 " + "A" * 68 + "\n")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_login_defaults_to_oneself(self):
        for body in ({"node": "n01"}, {"node": "n01", "login": ""}, {"node": "n01", "login": None}):
            status, data = self.call("POST", "/api/terminal", body)
            self.assertEqual(status, 200)
        w = self.ws()
        w.send(1, data["ticket"].encode())
        w.until("password: ")
        self.assertIn("boss", self.calls()[0]["argv"])

    # -- use

    def test_typing_and_end(self):
        w = self.open()
        text = "한글 ~! ~C ~. \x1b[A\x00\xff".encode("utf-8") + b"\xff\xfe"
        w.keys(text)
        self.assertEqual(w.until(text), b"")
        w.keys("exit\r")
        self.assertEqual((w.over(), w.code), ("exit", 1000))
        self.wait_for(self.closes)
        (_, target, result), = self.closes()
        self.assertEqual(target, "n01 cat")
        self.assertRegex(result, r"^ok: exit after \d+ s$")
        self.assertIn(("terminal sign-in", "n01 cat", "ok"), self.results())
        kept = "".join(open(p, errors="replace").read() for p in glob.glob(self.data + "/*.log") if "ssh.log" not in p)
        self.assertNotIn("pw", kept + "".join(self.logged))

    def test_ticket_and_size_in_one_go(self):
        token = self.ticket(login="size").encode()
        sock = self.tls()
        mask = b"\0\0\0\0"
        size = b'{"type":"resize","cols":132,"rows":43}'
        w = Ws(sock, self.head() + bytes([0x81, 0x80 | len(token)]) + mask + token
               + bytes([0x81, 0x80 | len(size)]) + mask + size)
        self.sign_in(w)
        w.until("132x43;")
        for cols in (90, 91, 92):
            w.send(1, json.dumps({"type": "resize", "cols": cols, "rows": 20}).encode())
        w.until("92x20;")
        w.send(1, b'{"type":"later"}')
        w.send(1, b'{"type":"resize","cols":100,"rows":20}')
        w.until("100x20;")

    def test_frames(self):
        w = self.open()
        w.send(2, b"ab", first=0x02)            # in three frames, with a ping between
        w.send(9, b"hello")
        w.send(0, b"c", first=0x00)
        w.send(0, b"", first=0x80)
        w.until("abc")
        self.assertEqual(w.pongs, [b"hello"])
        big = os.urandom(65536).replace(b"e", b"f")
        for n in (125, 126, 65535, 65536):
            w.keys(big[:n])
            w.until(big[:n])
        for n in range(200):
            w.send(9, b"%d" % n)
        w.keys("after")
        w.until("after")
        for first, data, size, mask, code in (
                (0x82, b"x", None, None, 1002), (0xC2, b"x", None, b"abcd", 1002), (0x83, b"x", None, b"abcd", 1002),
                (0x80, b"x", None, b"abcd", 1002), (0x09, b"x", None, b"abcd", 1002), (0x89, b"x" * 126, None, b"abcd", 1002),
                (0x82, b"", 65537, b"abcd", 1009), (0x82, b"", 2 ** 63, b"abcd", 1009), (0x81, b"\xff", None, b"abcd", 1007),
                (0x81, b"{", None, b"abcd", 1008), (0x81, b"[" * 60000, None, b"abcd", 1008),
                (0x81, b'{"type":"resize","cols":0,"rows":5}', None, b"abcd", 1008),
                (0x81, b'{"type":"resize","cols":true,"rows":5}', None, b"abcd", 1008),
                (0x81, b'{"type":"resize","cols":1e9,"rows":5}', None, b"abcd", 1008)):
            self.app.terminals._asked.clear()
            w = self.open(login="deaf")
            w.send(0, data, first=first, size=size, mask=mask)
            self.assertEqual((w.over(), w.code), ("error", code), (first, data[:40], size))
        self.app.terminals._asked.clear()
        w = self.open()
        w.send(2, b"x" * 40000, first=0x02)
        w.send(0, b"x" * 40000, first=0x00)
        w.over()
        self.assertEqual(w.code, 1009)

    def test_ten_megabytes(self):
        w = self.open(login="ten")
        self.assertEqual(w.over(60), "exit")
        self.assertEqual(len(w.output), 160 * 65536)
        self.assertEqual(w.output, b"".join(bytes([n]) * 65536 for n in range(160)))

    def test_flood_to_a_reader_that_stops(self):
        """Output waits in the pty, not in memory, and the pages of others stay quick."""
        for _ in range(3):
            self.open(login="flood")
        time.sleep(1)
        with open("/proc/self/statm") as f:
            before = int(f.read().split()[1])
        slowest = 0
        for _ in range(20):
            start = time.monotonic()
            self.assertEqual(self.call("GET", "/api/me")[0], 200)
            slowest = max(slowest, time.monotonic() - start)
        time.sleep(1)
        with open("/proc/self/statm") as f:
            self.assertLess(int(f.read().split()[1]) - before, 2048)    # pages, 8 MB
        self.assertLess(slowest, 2)

    def test_flood_to_a_reader_that_reads(self):
        done = []
        w = self.open(login="flood")

        def read():
            while not done:
                w.frame()
                w.output = b""
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        times = []
        for _ in range(20):
            start = time.monotonic()
            self.call("GET", "/api/me")
            times.append(time.monotonic() - start)
        done.append(1)
        reader.join(10)
        self.assertLess(sorted(times)[10], 1, times)

    def test_input_nobody_reads(self):
        """A huge paste into a program that does not read: bounded. The hangup is stuck behind it in the
        network, so it is the silence that ends this one."""
        w = self.open(login="deaf")
        w.sock.settimeout(1)
        sent = 0
        try:
            while sent < 50e6:
                w.keys(b"x" * 60000)
                sent += 60000
        except OSError:
            pass
        self.assertLess(sent, 50e6)
        w.sock.close()
        with mock.patch.object(terminal, "SILENCE_SECONDS", 1):
            self.wait_for(self.closes)
        self.assertRegex(self.closes()[0][2], "closed|lost")

    # -- the end

    def gone(self, w, reason, seconds=4):
        start = time.monotonic()
        self.assertEqual(w.over(), reason)
        self.assertLess(time.monotonic() - start, seconds)
        self.wait_for(lambda: not self.app.terminals._open)
        self.assertIn(reason, self.closes()[0][2])
        self.assertFalse(os.path.exists("/proc/%d" % self.calls()[-1]["pid"]))

    def test_sign_out_ends_it(self):
        w = self.open(login="stubborn")
        w.until("READY")
        self.call("POST", "/api/logout", {})
        self.gone(w, "signed_out")

    def test_losing_rights_ends_it(self):
        w = self.open()
        cfg = copy.copy(self.cfg)
        cfg.admin_groups = ["other"]
        self.app.reload(cfg)
        self.gone(w, "off")

    def test_switching_off_ends_it(self):
        w = self.open()
        token = self.ticket()
        cfg = copy.copy(self.cfg)
        cfg.terminal_enabled = False
        self.app.reload(cfg)
        self.gone(w, "off")
        self.assertEqual(self.ws().status, 404)
        self.app.reload(self.cfg)
        self.assertTrue(token)

    def test_answers_to_the_output_are_no_activity(self):
        """A hostile server can make the page send bytes for ever, e.g. with ESC[6n."""
        self.cfg.terminal_idle_minutes = 0.05
        w = self.open()
        stop = threading.Event()

        def answer():
            while not stop.wait(0.2):
                try:
                    w.keys("\x1b[1;1R")
                except OSError:
                    return
        thread = threading.Thread(target=answer)
        thread.start()
        try:
            self.gone(w, "idle", 8)
        finally:
            stop.set()
            thread.join()

    def test_rights_are_looked_up_again(self):
        """Removal from the group and a locked account count for a terminal that is open and for the next one."""
        found = {"user": "boss", "uid": 1000, "groups": ["boss", "wheel"]}
        rights = self.app.rights
        state = {"open": True}
        rights.find, rights.open = lambda name: dict(found), lambda cfg, name: state["open"]
        w = self.open()
        rights.recheck()
        self.ticket()
        found["groups"] = ["boss"]
        with mock.patch.object(rights, "group_exists", lambda g: True):
            self.assertEqual(self.ticket(want=403), "forbidden")
        self.gone(w, "off")
        self.assertFalse(self.call("GET", "/api/me")[1]["admin"])
        self.login("boss")
        found["groups"] = ["boss", "wheel"]
        w = self.open()
        state["open"] = False
        self.assertEqual(self.ticket(want=401), "unauthorized")
        self.gone(w, "signed_out")
        self.assertIn(("rights", "", "ok: signed out: the account is locked or expired"), self.results())

    def test_login_names_in_the_records(self):
        """They may be passwords typed in the wrong field."""
        with mock.patch.object(web, "_account_exists", lambda name: name == "cat"):
            self.assertEqual(self.ticket("main", "Hunter2", want=400), "bad_request")
            unknown = self.call("POST", "/api/terminal", {"node": "main", "login": "Hunter2"})[1]
            self.assertEqual(unknown, self.call("POST", "/api/terminal", {"node": "main", "login": "a b"})[1])
            self.assertEqual(self.calls(), [])
            self.open("main", "cat").sock.close()
            self.wait_for(self.closes)
        w = self.open("n01", "Hunter2", sign_in=False)
        w.until("password: ")
        w.sock.close()
        self.wait_for(lambda: len(self.closes()) == 2)
        self.assertNotIn("Hunter2", str(self.results()) + str(self.logged))
        self.assertIn(("terminal open", "main (unknown account)", "refused: bad_request"), self.results())
        self.assertIn(("terminal open", "main cat", "ok"), self.results())
        self.assertIn(("terminal open", "n01 (not signed in)", "ok"), self.results())
        self.assertEqual(self.closes()[0][1], "n01 (not signed in)")
        self.open("n01", "cat")
        self.wait_for(lambda: ("terminal sign-in", "n01 cat", "ok") in self.results())

    def test_another_target_ends_it(self):
        w = self.open()
        cfg = copy.copy(self.cfg)
        cfg.nodes = [cfg.nodes[0], config.Node("n01", address="192.0.2.99")]
        self.app.reload(cfg)
        self.gone(w, "off")

    def test_stop_ends_it(self):
        w = self.open()
        self.app.terminals.stop()
        self.gone(w, "off")
        self.app.terminals.wait(3)
        self.assertEqual(self.app.terminals._running, 0)

    def test_idle_and_longest_time(self):
        self.cfg.terminal_idle_minutes = 0.04
        w = self.open(login="flood")            # output is no activity
        self.gone(w, "idle", 10)
        w = self.open()
        for _ in range(8):
            time.sleep(0.5)
            self.alive(w)
        self.assertEqual(len(self.app.terminals._open), 1)
        self.cfg.terminal_idle_minutes, self.cfg.terminal_max_hours = 15, 0.0001
        self.gone(w, "max_time")

    def test_session_clock(self):
        """An open terminal does not keep a session alive; a person at it does."""
        w = self.open()
        time.sleep(1.5)
        session, = self.app.sessions._items.values()
        seen = session.seen
        time.sleep(1.5)
        self.assertEqual(session.seen, seen)
        w.keys("x")                         # perhaps the page answering a question in the output
        time.sleep(1.5)
        self.assertEqual(session.seen, seen)
        self.alive(w)
        self.wait_for(lambda: session.seen > seen)
        session.seen -= self.app.sessions.idle + 1
        self.gone(w, "signed_out")

    def test_closed_tab_and_silence(self):
        w = self.open()
        w.sock.close()
        self.wait_for(self.closes)
        self.assertIn("closed", self.closes()[0][2])
        w = self.open()
        w.send(8, struct.pack("!H", 1001))
        self.wait_for(lambda: len(self.closes()) == 2)
        with mock.patch.object(terminal, "PING_SECONDS", 0.5), mock.patch.object(terminal, "SILENCE_SECONDS", 2):
            w = self.open()
            start = time.monotonic()
            while time.monotonic() - start < 4:     # answers pings
                w.frame()
            self.assertEqual(len(self.app.terminals._open), 1)
            self.wait_for(lambda: len(self.closes()) == 3)      # no answer: a cable was pulled
        self.assertIn("lost", self.closes()[0][2])

    def test_nothing_piles_up(self):
        def count():
            return len(os.listdir("/proc/self/fd")), threading.active_count()
        self.open().sock.close()
        self.wait_for(lambda: not self.app.terminals._running)
        time.sleep(0.5)
        before = count()
        for n in range(6):
            self.app.terminals._asked.clear()
            w = self.open(login=("cat", "stubborn")[n % 2])
            w.sock.close()
        self.wait_for(lambda: not self.app.terminals._running)
        self.wait_for(lambda: count()[0] <= before[0] and count()[1] <= before[1])
        self.assertEqual(self.server._detached, set())
        children = subprocess.run(["ps", "-o", "stat=", "--ppid", str(os.getpid())], stdout=subprocess.PIPE).stdout
        self.assertNotIn(b"Z", children)

    def test_ssh_is_missing(self):
        with mock.patch.object(terminal, "ssh_program", lambda: None):
            w = self.open(sign_in=False)
            self.assertEqual(w.over(), "error")
        with mock.patch.object(terminal, "ssh_program", lambda: "/nonexistent/ssh"):
            w = self.open(sign_in=False)
            self.assertEqual(w.over(), "exit")

    # -- limits

    def test_how_many(self):
        ws = [self.open() for _ in range(2)]
        token = self.ticket()
        self.assertEqual(self.ticket(want=429), "busy")
        w = self.ws()
        w.send(1, token.encode())
        self.sign_in(w)
        self.assertEqual(self.ticket(want=429), "busy")
        ws[0].sock.close()
        self.wait_for(lambda: len(self.app.terminals._open) == 2)
        self.ticket()
        with mock.patch.object(terminal, "PER_USER", 99), mock.patch.object(terminal, "IN_ALL", 4):
            self.ticket()
            self.assertEqual(self.ticket(want=429), "busy")

    def test_how_often(self):
        self.cfg.max_failures = 99          # else the unused tickets are too many first
        with mock.patch.object(terminal, "PER_USER", 99), mock.patch.object(terminal, "IN_ALL", 99):
            for _ in range(terminal.OPENED_PER_MINUTE):
                self.ticket()
            self.assertEqual(self.ticket(want=429), "busy")
            self.assertTrue(int(self.last.getheader("Retry-After")) > 0)

    def test_no_way_to_guess_passwords(self):
        self.cfg.max_failures = 3
        w = self.open("n01", "root1", sign_in=False)
        for _ in range(3):
            w.until("password: ")
            w.keys("guess\r")
        self.assertEqual(w.over(), "exit")
        self.wait_for(self.closes)
        self.assertIn("nobody signed in", self.closes()[0][2])
        w = self.open("n01", "root1", sign_in=False)        # hanging up before ssh does changes nothing
        w.until("password: ")
        w.keys("guess\r")
        w.until("password: ")
        w.sock.close()
        self.wait_for(lambda: len(self.closes()) == 2)
        self.open("n01", "unreachable", sign_in=False).over()       # not asked for a password: does not count
        self.open().sock.close()                                    # signed in: does not count, and forgives nothing
        self.wait_for(lambda: len(self.closes()) == 4)
        w = self.open("n02", "root1", sign_in=False)
        w.until("password: ")
        self.assertEqual(self.ticket("n02", want=429), "busy")      # one that is being tried counts already
        w.sock.close()
        self.wait_for(lambda: len(self.closes()) == 5)
        self.assertEqual(self.ticket("n02", want=429), "locked")
        self.assertGreater(int(self.last.getheader("Retry-After")), 500)

    def test_whatever_can_still_fail_counts(self):
        """Tickets and terminals before the password prompt, too: else 18 guesses fit in where 15 may."""
        self.cfg.max_failures = 3
        self.app.terminals._failed["boss"] = [time.monotonic()]
        self.ticket()
        self.ticket()
        self.assertEqual(self.ticket(want=429), "busy")
        self.app.terminals._tickets.clear()
        ws = [self.open(sign_in=False) for _ in range(2)]
        self.assertEqual(self.ticket(want=429), "busy")
        self.sign_in(ws[0])
        self.ticket()

    def test_terminals_take_no_place_from_pages(self):
        with mock.patch.object(web, "MAX_PER_SOURCE", 3):
            for _ in range(3):
                self.open()
            self.wait_for(lambda: self.server._active == 0)
            self.assertEqual(self.call("GET", "/api/me")[0], 200)
        self.wait_for(lambda: self.server._sources == {})


class ProxyTerminalTest(TerminalMixin, test_proxy.ProxyCase):
    """From outside: closed unless three things are allowed."""

    def setUp(self):
        super(ProxyTerminalTest, self).setUp()
        self.prepare()

    def call(self, *args, **kw):
        return self.out(*args, **kw) if self.outside else super(ProxyTerminalTest, self).call(*args, **kw)

    outside = False

    def tls(self):
        if not self.outside:
            return super(ProxyTerminalTest, self).tls()
        s = self.ctx.wrap_socket(socket.create_connection(("127.0.0.1", self.server.port), 10, ("127.0.0.2", 0)))
        self.addCleanup(s.close)
        return s

    def ws(self, **change):
        if self.outside:
            change = dict({"Host": test_proxy.HOST, "Origin": test_proxy.ORIGIN, "X_Forwarded_For": "203.0.113.9"}, **change)
        return super(ProxyTerminalTest, self).ws(**change)

    def test_settings(self):
        self.login("boss")
        self.assertEqual(self.call("GET", "/api/settings")[1]["terminal"],
                         {"enabled": True, "idle_minutes": 15, "max_hours": 8, "external": False})

    def test_terminal_from_outside(self):
        self.outside = True
        cfg = self.cfg
        cfg.totp, cfg.proxy_read_only, cfg.terminal_external = "external", False, True
        self.out_login(otp="123456")
        session, = self.app.sessions._items.values()
        self.assertTrue(self.call("GET", "/api/me")[1]["terminal"])
        with mock.patch.object(web, "MAX_PER_VISITOR", 3):
            ws = [self.open() for _ in range(3)]
            ws[0].keys("hello")
            ws[0].until("hello")
            self.assertEqual(self.call("GET", "/api/me")[0], 200)       # not counted as requests
        self.assertEqual(self.ips()[0], "203.0.113.9")
        self.assertEqual(self.ws(Origin=None).status, 403)
        self.assertEqual(self.ws(Origin="https://evil.example.org").status, 403)
        self.assertEqual(self.ws(X_Forwarded_For=None).status, 400)
        for w in ws[1:]:
            w.sock.close()
        self.wait_for(lambda: len(self.app.terminals._open) == 1)
        for key, value, code in (("terminal_external", False, "forbidden"), ("proxy_read_only", True, "read_only")):
            old = getattr(cfg, key)
            setattr(cfg, key, value)
            self.assertFalse(self.call("GET", "/api/me")[1]["terminal"])
            self.assertEqual(self.ticket(want=403), code)
            self.assertEqual(self.ws().status, 403)
            setattr(cfg, key, old)
        session.otp = False
        self.assertEqual(self.ticket(want=403), "forbidden")
        self.assertEqual(ws[0].over(), "off")
        self.outside = False                                            # a cookie from outside is worth nothing inside
        self.assertEqual(self.ws().status, 401)


# The suites behind the two fixtures run in their own files.
for case, base in ((TerminalTest, test_web.WebCase), (ProxyTerminalTest, test_proxy.ProxyCase)):
    for name in dir(base):
        if name.startswith("test_") and name not in case.__dict__:
            setattr(case, name, None)


class SmallThings(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".conf") as f:
            f.write(text)
            f.flush()
            return config.load(f.name)

    def test_configuration(self):
        cfg = self.load("[server]\nport = 8443\n[main]\nname = m\n")
        self.assertEqual((cfg.terminal_enabled, cfg.terminal_external, cfg.terminal_idle_minutes, cfg.terminal_max_hours,
                          cfg.main.ssh_port), (False, False, 15, 8, 22))
        cfg = self.load("[terminal]\nenabled = yes\nidle_minutes = 5\nmax_hours = 2\nexternal = yes\n[main]\nssh_port = 2200\n")
        self.assertEqual((cfg.terminal_enabled, cfg.terminal_external, cfg.terminal_idle_minutes, cfg.terminal_max_hours,
                          cfg.main.ssh_port), (True, True, 5, 2, 2200))
        for bad in ("[terminal]\nenabled = maybe", "[terminal]\nidle_minutes = 0", "[terminal]\nidle_minutes = 1441",
                    "[terminal]\nmax_hours = 25", "[terminal]\nshell = x", "[main]\nssh_port = 70000", "[main]\nssh_port = x"):
            self.assertRaises(config.ConfigError, self.load, bad + "\n")

    def test_check(self):
        def lines(text, keys=(("ssh-rsa", "A"),), program="/usr/bin/ssh"):
            rep = mock.Mock()
            with mock.patch.object(terminal, "own_host_keys", lambda: keys), \
                    mock.patch.object(terminal, "ssh_program", lambda: program):
                cli._check_terminal(self.load(text), rep)
            return [c[0][0] for c in rep.line.call_args_list]
        on = "[terminal]\nenabled = yes\n"
        server = socket.socket()
        self.addCleanup(server.close)
        server.bind(("127.0.0.1", 0))
        port = "[main]\nssh_port = %d\n" % server.getsockname()[1]
        self.assertEqual(lines(""), ["OK"])
        self.assertEqual(lines(on + port), ["OK", "WARN"])          # nobody listens there
        server.listen(5)
        self.assertEqual(lines(on + port), ["OK"])
        self.assertEqual(lines(on + "external = yes\n" + port), ["OK", "WARN"])
        self.assertEqual(lines(on + port, keys=()), ["FAIL"])
        self.assertEqual(lines(on + port, program=None), ["FAIL"])

    def test_unmask(self):
        for n in (0, 1, 3, 4, 5, 1000):
            data = os.urandom(n)
            self.assertEqual(terminal.unmask(data, b"\1\2\3\4"), bytes(c ^ b"\1\2\3\4"[i % 4] for i, c in enumerate(data)))

    def test_options_are_understood_by_the_ssh_installed_here(self):
        program = terminal.ssh_program()
        if not program:
            self.skipTest("no ssh")
        for node in (config.Node("m", role="main"), config.Node("n", address="192.0.2.1")):
            argv = terminal.ssh_argv(program, "/nonexistent", node, "ann")
            done = subprocess.run([program, "-G"] + argv[1:], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual((done.returncode, done.stderr), (0, b""))
            text = done.stdout.decode().lower()
            for line in ("escapechar none", "identityfile none", "identityagent none", "permitlocalcommand no",
                         "pubkeyauthentication (no|false)", "clearallforwardings yes", "stricthostkeychecking (yes|true)",
                         "user ann", "requesttty force", "controlmaster (no|false)", "forwardagent no", "tunnel (no|false)"):
                self.assertTrue(re.search("^%s$" % line, text, re.M), line)
            self.assertNotRegex(text, r"(?m)^(proxycommand|localcommand|controlpath|knownhostscommand|proxyjump) (?!none)")


if __name__ == "__main__":
    unittest.main()
