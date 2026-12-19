import http.client
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import __main__ as cli  # noqa: E402
from srvmon import audit, auth, config, web  # noqa: E402

PASSWORD = "good"


def fake_authenticate(cfg, user, password, known=False, otp=None, external=False):
    fake_authenticate.known.append(known)
    if user == "outage":
        raise auth.HelperError("helper down")
    if password != PASSWORD or user not in ("ann", "boss"):
        return None
    if auth.otp_needed(cfg, external):
        if user == "ann":
            raise auth.OtpNeeded("otp_not_set_up")
        if not otp:
            raise auth.OtpNeeded("otp_required")
        if otp != "123456":
            raise auth.WrongCode(fake_authenticate.alarm)
    return auth.User(user, 1000, [user] + ["wheel"] * (user == "boss"), user == "boss" and not fake_authenticate.demoted)


fake_authenticate.known = []
fake_authenticate.alarm = False


class FakeCollector(object):
    def snapshot(self):
        return [{"name": "main", "cpu": None}]

    def processes(self, name):
        return [{"pid": 5}]

    def refresh(self, name):
        pass


class FakeHistory(object):
    def series(self, name, span):
        return [{"t": 1, "cpu": 2}]

    oldest = 0

    def first(self):
        return self.oldest

    def report(self, span, now):
        return [{"node": "main"}]

    def users(self, span, now):
        return [{"user": "ann", "core_hours": 1}]


class WebCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.cert, cls.key = os.path.join(cls.dir, "cert.pem"), os.path.join(cls.dir, "key.pem")
        openssl = shutil.which("openssl")
        if not openssl:
            shutil.rmtree(cls.dir)
            raise unittest.SkipTest("openssl command not available")
        subprocess.check_call([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "90", "-subj",
                               "/CN=test", "-keyout", cls.key, "-out", cls.cert],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.chmod(cls.key, 0o600)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.data)
        static = os.path.join(self.data, "static")
        os.mkdir(static)
        for name, text in (("index.html", "<!DOCTYPE html>page"), ("app.js", "js"), (".hidden.js", "no"),
                           ("notes.txt", "no")):
            with open(os.path.join(static, name), "w") as f:
                f.write(text)
        os.symlink("/etc/passwd", os.path.join(static, "link.js"))
        fake_authenticate.demoted = fake_authenticate.alarm = False
        self.cfg = config.Config()
        self.cfg.data_dir, self.cfg.listen, self.cfg.port = self.data, "127.0.0.1", 0
        self.cfg.tls_cert, self.cfg.tls_key = self.cert, self.key
        self.cfg.helper_socket = os.path.join(self.data, "none.sock")
        self.cfg.nodes = [config.Node("main", role="main", address="127.0.0.1"),
                          config.Node("n01", address="192.0.2.11"), config.Node("n02", address="192.0.2.12")]
        self.executed, self.killed = [], []

        def execute_many(cfg, nodes, action):
            self.executed.append((action, [n.name for n in nodes]))
            return [{"node": n.name, "ok": True, "message": "accepted"} for n in nodes]

        def kill(cfg, node, pid, start, signame):
            self.killed.append((node.name, pid, start, signame))
            return True, "sent"
        self.app = web.App(self.cfg, FakeCollector(), FakeHistory(),
                           lambda cfg: {"scheduler": None, "jobs": [], "error": None},
                           fake_authenticate, execute_many, kill, static)
        logs = mock.patch.object(web, "log", lambda text: self.logged.append(text))
        self.logged = []
        logs.start()
        self.addCleanup(logs.stop)
        self.server = web.Server(self.cfg, self.app)
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.stop)
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.cookie = self.csrf = None

    def call(self, method, path, body=None, headers=None, raw=None):
        c = http.client.HTTPSConnection("127.0.0.1", self.server.port, context=self.ctx, timeout=15)
        h = {}
        if self.cookie:
            h["Cookie"] = self.cookie
        if method == "POST":
            h["Content-Type"] = "application/json"
            if self.csrf:
                h["X-CSRF-Token"] = self.csrf
            raw = raw if raw is not None else json.dumps(body or {}).encode()
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        try:
            c.request(method, path, raw, h)
            r = c.getresponse()
            data = r.read()
        finally:
            c.close()
        self.last = r
        if r.getheader("Content-Type") == "application/json" and data:
            return r.status, json.loads(data.decode())
        return r.status, data

    def login(self, user):
        self.cookie = self.csrf = None
        status, data = self.call("POST", "/api/login", {"username": user, "password": PASSWORD})
        self.assertEqual(status, 200)
        self.cookie = self.last.getheader("Set-Cookie").split(";")[0]
        self.csrf = data["csrf"]
        return data

    def tls(self):
        s = self.ctx.wrap_socket(socket.create_connection(("127.0.0.1", self.server.port), timeout=10))
        self.addCleanup(s.close)
        return s

    def results(self):
        return [(e["action"], e["target"], e["result"]) for e in audit.read(self.cfg)]

    # -- static files and headers

    def test_static_and_headers(self):
        status, body = self.call("GET", "/")
        self.assertEqual((status, body), (200, b"<!DOCTYPE html>page"))
        csp = self.last.getheader("Content-Security-Policy")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe", csp)
        self.assertEqual(self.last.getheader("X-Content-Type-Options"), "nosniff")
        self.assertNotIn("Python", self.last.getheader("Server"))
        self.assertEqual(self.call("GET", "/app.js?v=1")[0], 200)
        self.assertEqual(self.call("HEAD", "/")[1], b"")
        for path in ("/../config.py", "/..%2fconfig.py", "/%2e%2e/config.py", "//etc/passwd", "/link.js",
                     "/.hidden.js", "/notes.txt", "/static/../../config.py", "/app.js/", "/app.js%00"):
            self.assertEqual(self.call("GET", path)[0], 404, path)

    def test_api_not_cached(self):
        status, data = self.call("GET", "/api/me")
        self.assertEqual((status, data["error"], data["site"]), (401, "unauthorized", "Server Monitor"))
        self.assertEqual(self.last.getheader("Cache-Control"), "no-store")

    # -- sessions

    def test_login_flow(self):
        for path in ("/api/me", "/api/nodes", "/api/nodes/n01/processes", "/api/history?node=n01&range=1h",
                     "/api/report?range=1h", "/api/jobs", "/api/audit", "/api/none"):
            self.assertEqual(self.call("GET", path)[0], 401, path)
        for path in ("/api/logout", "/api/power", "/api/nodes/n01/kill"):
            self.assertEqual(self.call("POST", path)[0], 401, path)
        data = self.login("ann")
        self.assertEqual((data["user"], data["admin"]), ("ann", False))
        flags = self.last.getheader("Set-Cookie")
        for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, flags)
        self.assertEqual(self.call("GET", "/api/me")[1]["csrf"], self.csrf)
        for path in ("/api/nodes", "/api/nodes/n01/processes", "/api/history?node=n01&range=1h",
                     "/api/report?range=7d", "/api/jobs"):
            self.assertEqual(self.call("GET", path)[0], 200, path)
        self.assertEqual(self.call("GET", "/api/audit")[0], 403)
        self.assertEqual(self.call("GET", "/api/history?node=zz&range=1h")[0], 404)
        self.assertEqual(self.call("GET", "/api/history?node=n01&range=9y")[0], 400)
        self.assertEqual(self.call("GET", "/api/nodes/%2e%2e/processes")[0], 404)
        self.assertEqual(self.call("POST", "/api/logout")[0], 200)
        self.assertEqual(self.call("GET", "/api/me")[0], 401)

    def test_me_contact_and_main_address(self):
        status, data = self.call("GET", "/api/me")
        self.assertEqual(set(data), {"error", "message", "site"})           # nothing more before login
        self.login("ann")

        def me(host="127.0.0.1"):
            data = self.call("GET", "/api/me", headers={"Host": host})[1]
            return data["contact"], data["main_name"], data["main_address"]
        self.assertEqual(me(), ("", "main", "127.0.0.1"))
        self.cfg.contact = "Helpdesk, 내선 1234"
        for host, want in (("192.0.2.5:8443", "192.0.2.5"), ("mon.example.org", "mon.example.org"),
                           ("[2001:db8::5]:8443", "2001:db8::5"), ("a b", ""), ("<script>", "")):
            self.assertEqual(me(host), ("Helpdesk, 내선 1234", "main", want))
        for address, want in (("192.0.2.1", "192.0.2.1"), ("head.example.org", "head.example.org"),
                              ("127.0.1.1", "192.0.2.5"), ("localhost", "192.0.2.5")):
            self.cfg.main.address = address
            self.assertEqual(me("192.0.2.5:8443")[2], want)

    def test_report_span(self):
        self.login("ann")
        status, data = self.call("GET", "/api/report?range=24h")
        self.assertEqual((status, data["to"] - data["from"]), (200, 86400))
        self.assertNotIn("data_from", data)
        for name in ("this_month", "last_month"):
            status, data = self.call("GET", "/api/report?range=" + name)
            self.assertEqual((status, time.localtime(data["from"])[2:5]), (200, (1, 0, 0)))
            self.assertEqual(self.call("GET", "/api/history?node=n01&range=" + name)[0], 400)
        start = data["from"]
        for oldest, want in ((start - 1, False), (start + 59, False), (start + 60, True), (None, True)):
            self.app.history.oldest = oldest
            data = self.call("GET", "/api/report?range=last_month")[1]
            self.assertEqual("data_from" in data, want)
            self.assertEqual(data.get("data_from"), oldest if want else None)

    def test_new_session_at_login(self):
        self.cookie = "srvmon_session=chosen-by-attacker"
        self.call("POST", "/api/login", {"username": "ann", "password": PASSWORD})
        self.assertNotIn("chosen", self.last.getheader("Set-Cookie"))
        self.login("ann")
        old = self.cookie
        self.call("POST", "/api/login", {"username": "ann", "password": PASSWORD})
        self.cookie = old
        self.assertEqual(self.call("GET", "/api/me")[0], 401)

    def test_refused_logins_look_the_same_and_lock(self):
        answers = [self.call("POST", "/api/login", {"username": u, "password": "bad"})
                   for u in ("ann", "nobody-here", "x y")]
        self.assertEqual(answers[0], (401, answers[0][1]))
        self.assertTrue(all(a == answers[0] for a in answers))
        for _ in range(4):
            self.call("POST", "/api/login", {"username": "ann", "password": "bad"})
        status, data = self.call("POST", "/api/login", {"username": "ann", "password": PASSWORD})
        self.assertEqual((status, data["error"]), (429, "locked"))
        self.assertTrue(int(self.last.getheader("Retry-After")) > 0)
        self.login("boss")

    def test_outage_is_503_and_not_counted(self):
        for _ in range(8):
            self.assertEqual(self.call("POST", "/api/login", {"username": "outage", "password": "x"})[0], 503)

    def test_secrets_are_not_written(self):
        self.call("POST", "/api/login", {"username": "MyTypedPassw0rd", "password": "hunter2hunter2"})
        self.login("boss")
        self.call("POST", "/api/power", {"action": "off", "nodes": ["n01"], "password": "hunter2hunter2"})
        self.call("GET", "/nothing?token=hunter2hunter2")
        text = "\n".join(self.logged)
        for name in ("audit.log", "audit-refused.log"):
            with open(os.path.join(self.data, name)) as f:
                text += f.read()
        for secret in ("hunter2", "MyTypedPassw0rd", self.csrf, self.cookie.split("=")[1]):
            self.assertNotIn(secret, text)

    # -- POST protection

    def test_post_protection(self):
        self.login("boss")
        body = {"action": "status", "nodes": ["n01"]}
        good = "https://127.0.0.1:%d" % self.server.port
        self.assertEqual(self.call("POST", "/api/power", body, {"Origin": good})[0], 200)
        for headers, want in (({"X-CSRF-Token": None}, 403), ({"X-CSRF-Token": "x"}, 403),
                              ({"Origin": "https://evil.example"}, 403), ({"Origin": "null"}, 403),
                              ({"Origin": good.replace("https", "http")}, 403), ({"Sec-Fetch-Site": "cross-site"}, 403),
                              ({"Host": "a b"}, 400), ({"Content-Type": "text/plain"}, 415)):
            self.assertEqual(self.call("POST", "/api/power", body, headers)[0], want, headers)
        self.assertEqual(self.call("POST", "/api/login", {"username": "ann", "password": PASSWORD},
                                   {"Origin": "https://evil.example"})[0], 403)
        for raw in (b"{", b"[]", b"\xff", b"[" * 60000):
            self.assertEqual(self.call("POST", "/api/power", raw=raw)[0], 400)
        self.assertEqual(self.call("PUT", "/api/power")[0], 405)
        self.assertEqual(len(self.executed), 1)

    def test_body_limit_before_reading(self):
        self.login("boss")
        s = self.tls()
        s.sendall(("POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                   "Content-Length: 99999999\r\n\r\n").encode())
        self.assertIn(b" 413 ", s.recv(4096).split(b"\r\n")[0])
        s = self.tls()
        s.sendall(b"POST /api/login HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
        self.assertIn(b" 411 ", s.recv(4096).split(b"\r\n")[0])

    # -- power and kill

    def test_power_rules(self):
        self.login("ann")
        self.assertEqual(self.call("POST", "/api/power", {"action": "off", "nodes": ["n01"],
                                                          "password": PASSWORD})[0], 403)
        self.login("boss")
        for body, want, code in (
                ({"action": "off", "nodes": ["n01"]}, 401, "bad_password"),
                ({"action": "off", "nodes": ["n01"], "password": "bad"}, 401, "bad_password"),
                ({"action": "halt", "nodes": ["n01"], "password": PASSWORD}, 400, "bad_request"),
                ({"action": ["off"], "nodes": ["n01"], "password": PASSWORD}, 400, "bad_request"),
                ({"action": "off", "nodes": [], "password": PASSWORD}, 400, "bad_request"),
                ({"action": "off", "nodes": "n01", "password": PASSWORD}, 400, "bad_request"),
                ({"action": "off", "nodes": ["n01", "zz"], "password": PASSWORD}, 404, "unknown_node"),
                ({"action": "shutdown", "nodes": ["n01", "main"], "password": PASSWORD}, 400, "confirm_required"),
                ({"action": "status", "nodes": ["main"]}, 400, "confirm_required"),
                ({"action": "shutdown", "nodes": ["main"], "confirm": "n01", "password": PASSWORD}, 400,
                 "confirm_required")):
            status, data = self.call("POST", "/api/power", body)
            self.assertEqual((status, data["error"]), (want, code), body)
        self.assertEqual(self.executed, [])
        self.assertEqual(sum(r[2].startswith("refused") for r in self.results()), 11)
        status, data = self.call("POST", "/api/power", {"action": "off", "nodes": ["n02", "n01", "n02"],
                                                        "password": PASSWORD})
        self.assertEqual([r["node"] for r in data["results"]], ["n02", "n01"])
        self.assertEqual(self.call("POST", "/api/power", {"action": "shutdown", "nodes": ["main"], "confirm": "main",
                                                          "password": PASSWORD})[0], 200)
        self.assertEqual(self.results()[:2], [("shutdown", "main", "ok: accepted"), ("shutdown", "main", "requested")])

    def test_lost_admin_rights_apply_at_once(self):
        self.login("boss")
        fake_authenticate.demoted = True
        self.assertEqual(self.call("POST", "/api/power", {"action": "off", "nodes": ["n01"],
                                                          "password": PASSWORD})[0], 403)
        self.assertEqual(self.call("GET", "/api/audit")[0], 403)
        self.assertEqual(self.executed, [])

    def test_reauth_survives_an_attack_on_the_account(self):
        self.login("boss")
        self.assertEqual(fake_authenticate.known[-1], False)
        self.app.throttle._known.clear()                    # e.g. the laptop moved to a new address
        for i in range(60):                                 # strangers use up the limit for this name
            self.app.throttle.begin("boss", "198.51.100.%d" % i)
        for i in range(20):                                 # and the one for our own address
            self.app.throttle.begin("u%d" % i, "127.0.0.1")
        order = {"action": "off", "nodes": ["n01"], "password": PASSWORD}
        self.assertEqual(self.call("POST", "/api/power", order)[0], 200)
        self.assertEqual(fake_authenticate.known[-1], True)
        for _ in range(5):                                  # a stolen session still cannot guess freely
            self.assertEqual(self.call("POST", "/api/power", dict(order, password="bad"))[0], 401)
        self.assertEqual(self.call("POST", "/api/power", order)[0], 429)

    def test_kill(self):
        path, body = "/api/nodes/n01/kill", {"pid": 42, "start": 7, "signal": "TERM"}
        self.login("ann")
        self.assertEqual(self.call("POST", path, body)[0], 403)
        self.login("boss")
        for bad in ({"pid": "42"}, {"pid": True}, {"pid": -1}, {"start": None}, {"signal": "HUP"}, {"signal": ["TERM"]}):
            self.assertEqual(self.call("POST", path, dict(body, **bad))[0], 400, bad)
        self.assertEqual(self.killed, [])
        self.assertTrue(self.call("POST", path, body)[1]["ok"])
        self.assertEqual(self.killed, [("n01", 42, 7, "TERM")])

    def test_internal_error_is_plain(self):
        self.login("ann")
        self.app.get_routes["/api/jobs"] = lambda s, q: 1 / 0
        status, data = self.call("GET", "/api/jobs")
        self.assertEqual((status, data["error"]), (500, "internal"))

    # -- connections

    def test_silent_clients_do_not_block(self):
        idle = [socket.create_connection(("127.0.0.1", self.server.port)) for _ in range(40)]
        t = time.time()
        self.assertEqual(self.call("GET", "/")[0], 200)
        self.assertLess(time.time() - t, 2)
        for s in idle:
            s.close()

    def test_cap_per_source(self):
        with mock.patch.object(web, "MAX_PER_SOURCE", 3):
            idle = [socket.create_connection(("127.0.0.1", self.server.port)) for _ in range(3)]
            time.sleep(0.3)
            with self.assertRaises((OSError, http.client.HTTPException)):
                self.call("GET", "/")
            for s in idle:
                s.close()
            time.sleep(0.5)
            self.assertEqual(self.call("GET", "/")[0], 200)

    def test_total_deadline_beats_slow_drip(self):
        with mock.patch.object(web, "REQUEST_SECONDS", 2):
            s = self.tls()
            t = time.time()
            s.sendall(b"GET / HTTP/1.1\r\n")
            with self.assertRaises(OSError):
                while time.time() - t < 10:
                    s.sendall(b"X")
                    time.sleep(0.2)
            self.assertLess(time.time() - t, 6)

    def test_keep_alive(self):
        s = self.tls()
        for _ in range(3):
            s.sendall(b"GET /app.js HTTP/1.1\r\nHost: x\r\n\r\n")
            data = b""
            while not data.endswith(b"\r\n\r\njs"):
                chunk = s.recv(4096)
                self.assertTrue(chunk)
                data += chunk

    def plain(self, data):
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as s:
            s.sendall(data)
            out = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    return out.decode()
                out += chunk

    def test_plain_http(self):
        reply = self.plain(b"GET /x HTTP/1.1\r\nHost: 192.0.2.1:8443\r\n\r\n")
        self.assertIn("307", reply.splitlines()[0])
        self.assertIn("Location: https://192.0.2.1:8443/\r\n", reply)
        self.assertNotIn("Location", self.plain(b"GET / HTTP/1.1\r\nHost: a/b\r\n\r\n"))
        self.assertIn(" 400 ", self.plain(b"POST /api/login HTTP/1.1\r\nHost: x\r\n\r\n").splitlines()[0])

    def test_old_tls_refused(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ctx.options |= ssl.OP_NO_TLSv1_2 | getattr(ssl, "OP_NO_TLSv1_3", 0)
        with self.assertRaises(OSError):
            ctx.wrap_socket(socket.create_connection(("127.0.0.1", self.server.port), timeout=10))

    def test_malformed_request(self):
        for data in (b"\r\n\r\n", b"NONSENSE\r\n\r\n", b"GET / HTTP/9.9\r\n\r\n", b"BREW / HTTP/1.1\r\nHost: x\r\n\r\n",
                     b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n"):
            s = self.tls()
            try:
                s.sendall(data)
                reply = s.recv(4096)
            except OSError:
                reply = b""
            self.assertNotIn(b"200", reply.split(b"\r\n")[0])
            self.assertNotIn(b"<html", reply.lower())
        self.assertEqual(self.call("GET", "/")[0], 200)

    # -- check command

    def test_check_command(self):
        path = os.path.join(self.data, "t.conf")
        with open(path, "w") as f:
            f.write("[server]\ntls_cert=%s\ntls_key=%s\ndata_dir=%s\nhelper_socket=%s\n[node:n01]\n"
                    "address=192.0.2.11\n" % (self.cert, self.key, self.data, self.cfg.helper_socket))
        os.chmod(path, 0o640)
        from srvmon import power
        out = io.StringIO()
        fake = mock.Mock(return_value=(255, "", "ssh: connect to host: Connection refused"))
        with mock.patch.dict(sys.modules, {"srvmon.remote": mock.Mock(run=fake)}), \
                mock.patch.object(__import__("srvmon"), "remote", mock.Mock(run=fake), create=True), \
                mock.patch.object(os, "geteuid", lambda: 1000), redirect_stdout(out):
            self.assertEqual(cli.main(["check", "--config", path]), 1)
        text = out.getvalue()
        self.assertIn("certificate and key match", text)
        self.assertIn("srvmon-helper.service running?", text)
        self.assertIn("SSH is not running on that port", text)
        self.assertTrue(power)


if __name__ == "__main__":
    unittest.main()
