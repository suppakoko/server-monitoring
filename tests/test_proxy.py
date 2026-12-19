"""Access through a reverse proxy. Here "the proxy" connects from 127.0.0.2, people inside from 127.0.0.1."""
import copy
import http.client
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_web  # noqa: E402
from srvmon import audit, auth, config, web  # noqa: E402

HOST = "out.example.org"
ORIGIN = "https://" + HOST


class FakeEvents(object):
    def __init__(self):
        self.calls = []

    def list(self, state, days):
        return [{"id": 7, "state": state, "days": days}]

    def ack(self, number, user, note):
        self.calls.append(("ack", number, user, note))
        return {"id": number, "target": "n01", "key": "down"} if number == 7 else None

    def close_event(self, number, user, note):
        self.calls.append(("close", number, user, note))
        return {"id": number, "target": "n01", "key": "smart:sda"} if number == 7 else None

    def set_maintenance(self, names, until, user, reason):
        self.calls.append(("maintenance", names, until, user, reason))


class FakeChecks(object):
    def snapshot(self):
        return [{"name": "web", "label": "Web", "kind": "http", "state": "up"}]


class FakeNotifier(object):
    def send(self, event, kind):
        pass

    def status(self):
        return [{"channel": "mail", "kind": "mail", "last": None, "waiting": 0}]

    def test(self):
        return [{"channel": "mail", "ok": True, "message": "delivered"}]


class ProxyCase(test_web.WebCase):
    """Inherits the whole web suite: with a proxy set up, nothing may change for people inside."""

    def setUp(self):
        super(ProxyCase, self).setUp()
        self.collector = self.app.collector
        self.collector.last_round = lambda: time.time()
        self.app.events, self.app.checks, self.app.notifier = FakeEvents(), FakeChecks(), FakeNotifier()
        cfg = self.cfg
        cfg.proxy_trusted = config.ipaddress.ip_network("127.0.0.2/32"), config.ipaddress.ip_network("192.0.2.0/24")
        cfg.proxy_public_host = [HOST]
        cfg.admin_groups = ["wheel"]

    def out(self, method, path, body=None, source="127.0.0.2", raw=None, **headers):
        """One request from the proxy. headers: X_Forwarded_For="..." ; None removes a default."""
        c = http.client.HTTPSConnection("127.0.0.1", self.server.port, context=self.ctx, timeout=15,
                                        source_address=(source, 0))
        h = {"Host": HOST, "X-Forwarded-For": "203.0.113.9"}
        if method == "POST":
            h.update({"Origin": ORIGIN, "Content-Type": "application/json"})
            raw = raw if raw is not None else json.dumps(body or {}).encode()
        if self.cookie:
            h.update({"Cookie": self.cookie, "X-CSRF-Token": self.csrf or ""})
        h.update({k.replace("_", "-"): v for k, v in headers.items()})
        try:
            c.putrequest(method, path, skip_host=True)
            for name, value in h.items():
                for v in value if isinstance(value, list) else [value]:
                    if v is not None:
                        c.putheader(name, v)
            if raw is not None:
                c.putheader("Content-Length", str(len(raw)))
            c.endheaders(raw)
            self.last = r = c.getresponse()
            data = r.read()
        finally:
            c.close()
        return r.status, json.loads(data.decode()) if r.getheader("Content-Type") == "application/json" else data

    def out_login(self, user="boss", **more):
        self.cookie = self.csrf = None
        status, data = self.out("POST", "/api/login", dict({"username": user, "password": "good"}, **more))
        self.assertEqual(status, 200, data)
        self.cookie, self.csrf = self.last.getheader("Set-Cookie").split(";")[0], data["csrf"]

    def ips(self):
        return [e["ip"] for e in audit.read(self.cfg)]

    # -- who is asking

    def test_visitor_address(self):
        for value, want in (("203.0.113.9", "203.0.113.9"), ("6.6.6.6, 203.0.113.9", "203.0.113.9"),
                            ("203.0.113.9, 192.0.2.7", "203.0.113.9"), ("6.6.6.6, 203.0.113.9 , 192.0.2.7,127.0.0.2", "203.0.113.9"),
                            (["6.6.6.6", "203.0.113.9"], "203.0.113.9"), (["203.0.113.9", "192.0.2.7"], "203.0.113.9"),
                            ("2001:db8::7", "2001:db8::7"), ("::ffff:203.0.113.9", "203.0.113.9"),
                            ("junk, 203.0.113.9", "203.0.113.9"), ("127.0.0.2", "127.0.0.2")):
            self.app.throttle._fail.clear()
            self.out("POST", "/api/login", {"username": "boss", "password": "bad"}, X_Forwarded_For=value)
            self.assertEqual((self.last.status, self.ips()[0]), (401, want), value)
        for value in (None, "", "unknown", "203.0.113.9,", "203.0.113.9:1234", "[2001:db8::7]", "junk, 192.0.2.7",
                      "fe80::1%eth0 x", "203.0.113.9 6.6.6.6", ",".join(["192.0.2.7"] * 51)):
            self.assertEqual(self.out("GET", "/", X_Forwarded_For=value)[0], 400, value)

    def test_single_value_headers(self):
        for name in ("CF-Connecting-IP", "X-Real-IP"):
            self.cfg.proxy_client_ip_header = name
            key = name.replace("-", "_")
            self.assertEqual(self.out("GET", "/")[0], 400)                  # X-Forwarded-For does not count then
            self.assertEqual(self.out("GET", "/", **{key: "203.0.113.9"})[0], 200)
            for bad in (["203.0.113.9", "6.6.6.6"], "203.0.113.9, 6.6.6.6", "x"):
                self.assertEqual(self.out("GET", "/", **{key: bad})[0], 400)

    def test_headers_from_inside_mean_nothing(self):
        self.login("ann")
        for headers in ({"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-For": "junk"}, {"CF-Connecting-IP": "x"},
                        {"X-Forwarded-Host": HOST}, {"Forwarded": "for=1.2.3.4;host=" + HOST}):
            status, me = self.call("GET", "/api/me", headers=headers)
            self.assertEqual((status, me["external"], me["read_only"]), (200, False, False))
        self.assertEqual(self.ips()[0], "127.0.0.1")
        for host in (HOST, HOST.upper(), HOST + ":443", HOST + ":8443", HOST + "."):
            for path in ("/", "/api/me", "/metrics"):
                self.assertEqual(self.call("GET", path, headers={"Host": host})[0], 403, host)

    def test_host_from_the_proxy(self):
        for host, want in ((HOST, 200), (HOST + ":443", 200), (HOST + ":8443", 200), (HOST.upper(), 200),
                           ("127.0.0.1", 403), ("evil.example", 403), (HOST + ".evil.example", 403), ("", 403),
                           (None, 403), ([HOST, HOST], 400), ([HOST, "evil.example"], 400), (HOST + "@evil", 403)):
            self.assertEqual(self.out("GET", "/", Host=host)[0], want, host)
        self.assertEqual(self.out("GET", "https://evil.example/")[0], 400)

    def test_mapped_and_v6_peers(self):
        for peer, want in (("127.0.0.2", True), ("::ffff:127.0.0.2", True), ("::ffff:7f00:2", True), ("127.0.0.1", False),
                           ("2001:db8::1", False), ("192.0.2.200", True), ("not an ip", False)):
            self.assertEqual(self.app.is_proxy(peer), want, peer)

    # -- requests of many people over one connection

    def stream(self, source="127.0.0.2"):
        raw = socket.create_connection(("127.0.0.1", self.server.port), 10, (source, 0))
        s = self.ctx.wrap_socket(raw)
        self.addCleanup(s.close)
        return s

    @staticmethod
    def answer(s):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                return 0, b"", data
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        size = int([l.split(b":")[1] for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")][0])
        while len(body) < size:
            body += s.recv(65536)
        return int(head.split()[1]), body, head

    def test_identity_is_per_request(self):
        self.out_login("boss")
        boss = self.cookie
        self.out_login("ann")
        ann = self.cookie
        s = self.stream()
        for cookie, who, ip in ((boss, "boss", "203.0.113.1"), (None, None, "203.0.113.2"), (ann, "ann", "203.0.113.3"),
                                (None, None, None), (boss, "boss", "203.0.113.1")):
            s.sendall(("GET /api/me HTTP/1.1\r\nHost: %s\r\n%s%s\r\n" % (
                HOST, "X-Forwarded-For: %s\r\n" % ip if ip else "", "Cookie: %s\r\n" % cookie if cookie else "")).encode())
            status, body, _ = self.answer(s)
            if ip is None:
                self.assertEqual(status, 400)           # nothing is left over from the request before
                s = self.stream()
                continue
            self.assertEqual((status, json.loads(body.decode()).get("user")), (200, who) if who else (401, None))

    def test_framing_must_be_unambiguous(self):
        base = "Host: %s\r\nX-Forwarded-For: 203.0.113.9\r\n" % HOST
        smuggled = "GET /api/me HTTP/1.1\r\n" + base + "\r\n"
        for head, body in (
                ("POST /api/login HTTP/1.1\r\n" + base + "Transfer-Encoding: chunked\r\nContent-Length: 4\r\n", "0\r\n\r\n" + smuggled),
                ("POST /api/login HTTP/1.1\r\n" + base + "Transfer-Encoding: x, chunked\r\n", "0\r\n\r\n" + smuggled),
                ("POST /api/login HTTP/1.1\r\n" + base + "Content-Length: 0\r\nContent-Length: 5\r\n", smuggled),
                ("POST /api/login HTTP/1.1\r\n" + base + "Content-Length: 0, 5\r\n", smuggled),
                ("POST /api/login HTTP/1.1\r\n" + base + "Content-Length: +0\r\n", smuggled),
                ("POST /api/login HTTP/1.1\r\n" + base + "Content-Length : 0\r\n", smuggled),
                ("POST /api/login HTTP/1.1\r\n" + base + "Content-Length:\r\n 0\r\n", smuggled),
                ("GET / HTTP/1.1\r\n" + base + "Content-Length: %d\r\n" % len(smuggled), smuggled),
                ("GET / HTTP/1.1\r\n" + base + "Transfer-Encoding: chunked\r\n", smuggled),
                ("GET / HTTP/1.1\r\n" + base + "X: a\rX-Real-IP: 6.6.6.6\r\n", smuggled),
                ("GET / HTTP/1.1\r\n" + base + "X: a\nX-Real-IP: 6.6.6.6\r\n", smuggled),
                ("GET / HTTP/1.1\r\n" + base + "X: a\0b\r\n", smuggled),
                ("GET / HTTP/1.1\r\n" + base + "no colon here\r\n", smuggled),
                ("GET / HTTP/1.1\r\n" + base + "X: a\r\n folded: b\r\n", smuggled)):
            s = self.stream()
            s.sendall((head + "\r\n" + body).encode("latin-1"))
            status, _, first = self.answer(s)
            self.assertIn(status, (400, 411), head)
            self.assertIn(b"connection: close", first.lower())
            try:
                self.assertEqual(s.recv(100), b"", head)       # the second request got no answer
            except OSError:
                pass

    def test_cr_cannot_fake_the_proxy_header(self):
        """One header for the proxy, two for Python's parser."""
        self.cfg.proxy_client_ip_header = "CF-Connecting-IP"
        s = self.stream()
        s.sendall(("GET / HTTP/1.1\r\nHost: %s\r\nX: a\rCF-Connecting-IP: 6.6.6.6\r\n\r\n" % HOST).encode())
        self.assertEqual(self.answer(s)[0], 400)

    def test_connection_cap_does_not_choke_the_proxy(self):
        with mock.patch.object(web, "MAX_PER_SOURCE", 3), mock.patch.object(web, "MAX_CONNECTIONS", 20), \
                mock.patch.object(web, "PROXY_RESERVE", 5):
            many = [self.stream() for _ in range(14)]
            self.assertEqual(self.out("GET", "/")[0], 200)
            many += [socket.create_connection(("127.0.0.1", self.server.port), 10, ("127.0.0.2", 0)) for _ in range(4)]
            time.sleep(0.3)
            self.assertEqual(self.call("GET", "/")[0], 200)     # people inside still get in
            for s in many:
                s.close()

    def test_one_visitor_cannot_take_all_threads(self):
        gate, entered = threading.Event(), []
        self.out_login("ann")
        self.app.list_jobs = lambda cfg: entered.append(1) or gate.wait(10) or {}
        with mock.patch.object(web, "MAX_PER_VISITOR", 3):
            threads = [threading.Thread(target=self.out, args=("GET", "/api/jobs")) for _ in range(3)]
            [t.start() for t in threads]
            while len(entered) < 3:
                time.sleep(0.02)
            self.assertEqual(self.out("GET", "/")[0], 429)
            self.assertEqual(self.out("GET", "/", X_Forwarded_For="203.0.113.10")[0], 200)
            gate.set()
            [t.join() for t in threads]
            self.assertEqual(self.out("GET", "/")[0], 200)
        self.assertEqual(self.app._busy, {})

    def test_idle_proxy_connection_outlives_ours(self):
        with mock.patch.object(web, "REQUEST_SECONDS", 1):
            s, own = self.stream(), self.stream("127.0.0.1")
            time.sleep(3.5)
            s.sendall(("GET / HTTP/1.1\r\nHost: %s\r\nX-Forwarded-For: 203.0.113.9\r\n\r\n" % HOST).encode())
            self.assertEqual(self.answer(s)[0], 200)
            self.assertEqual(own.recv(10), b"")

    def test_plain_http_from_the_proxy_is_no_redirect_loop(self):
        with socket.create_connection(("127.0.0.1", self.server.port), 10, ("127.0.0.2", 0)) as s:
            s.sendall(b"GET / HTTP/1.1\r\nHost: out.example.org\r\n\r\n")
            self.assertIn(b" 400 ", s.recv(4096).split(b"\r\n")[0])

    # -- login, sessions, CSRF

    def test_origin_behind_tls_terminating_proxy(self):
        body = {"username": "ann", "password": "good"}
        for origin, want in ((ORIGIN, 200), (ORIGIN + ":443", 200), (None, 403), ("null", 403), ("http://" + HOST, 403),
                             ("https://evil.example", 403), (ORIGIN + ".evil.example", 403), ([ORIGIN, "https://x"], 403),
                             (ORIGIN + ":8443", 403)):
            self.assertEqual(self.out("POST", "/api/login", body, Origin=origin)[0], want, origin)
        self.assertEqual(self.out("POST", "/api/login", body, Sec_Fetch_Site="cross-site")[0], 403)
        self.cfg.proxy_public_host = [HOST + ":8443"]
        self.assertEqual(self.out("POST", "/api/login", body, Origin=ORIGIN + ":8443")[0], 200)
        self.assertEqual(self.out("POST", "/api/login", body)[0], 403)
        self.cfg.proxy_public_host = [HOST]
        self.out_login("ann")
        flags = self.last.getheader("Set-Cookie")
        self.assertTrue("Secure" in flags and "HttpOnly" in flags and "SameSite=Strict" in flags)
        self.assertEqual(self.out("POST", "/api/logout", X_CSRF_Token="x")[0], 403)
        self.assertEqual(self.out("POST", "/api/logout")[0], 200)

    def test_session_ends_when_it_changes_sides(self):
        self.out_login("boss")
        self.assertEqual(self.out("GET", "/api/me")[1]["external"], True)
        self.assertEqual(self.call("GET", "/api/me")[0], 401)
        self.assertEqual(self.out("GET", "/api/me")[0], 401)        # it is over, not only refused there
        self.login("boss")
        self.assertEqual(self.out("GET", "/api/me")[0], 401)
        self.assertEqual(self.call("GET", "/api/me")[0], 401)

    def test_throttle_counts_the_visitor_not_the_proxy(self):
        bad = {"username": "ann", "password": "bad"}
        for i in range(5):
            self.out("POST", "/api/login", bad, X_Forwarded_For="10.%d.0.1, 203.0.113.50" % i)   # the left part is invented
        self.assertEqual(self.out("POST", "/api/login", bad, X_Forwarded_For="203.0.113.50")[0], 429)
        self.assertEqual(self.out("POST", "/api/login", bad, X_Forwarded_For="203.0.113.51")[0], 401)
        self.login("ann")

    def test_me_tells_no_address_to_the_outside(self):
        self.out_login("ann")
        me = self.out("GET", "/api/me")[1]
        self.assertEqual((me["external"], me["read_only"], me["main_address"]), (True, True, ""))

    # -- one-time codes

    def test_closing_by_hand_only_inside(self):
        self.cfg.proxy_read_only = False
        self.out_login("boss")
        self.assertEqual(self.out("POST", "/api/events/7/close", {})[1]["error"], "read_only")
        self.login("ann")
        self.assertEqual(self.call("POST", "/api/events/7/close", {})[0], 403)
        self.assertEqual(self.app.events.calls, [])

    def test_totp_external(self):
        self.cfg.totp = "external"
        body = {"username": "boss", "password": "good"}
        status, data = self.out("POST", "/api/login", body)
        self.assertEqual((status, data["error"]), (401, "otp_required"))
        self.assertEqual(self.out("POST", "/api/login", dict(body, password="bad"))[1]["error"], "bad_credentials")
        self.assertEqual(self.out("POST", "/api/login", dict(body, otp="999999"))[1]["error"], "bad_credentials")
        self.assertEqual(self.out("POST", "/api/login", {"username": "ann", "password": "good"})[1]["error"],
                         "otp_not_set_up")
        self.out_login("boss", otp="123456")
        self.login("boss")                                          # inside the password is enough
        order = {"action": "off", "nodes": ["n01"], "password": "good"}
        self.assertEqual(self.call("POST", "/api/power", order)[0], 200)
        results = [e["result"] for e in audit.read(self.cfg)]
        self.assertIn("refused: otp_required", results)

    def test_asking_for_the_code_is_throttled(self):
        self.cfg.totp = "external"
        body = {"username": "boss", "password": "good"}
        codes = [self.out("POST", "/api/login", body)[0] for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])

    def test_power_from_outside_needs_the_code_again(self):
        self.cfg.totp, self.cfg.proxy_read_only = "external", False
        self.out_login("boss", otp="123456")
        order = {"action": "off", "nodes": ["n01"], "password": "good"}
        self.assertEqual(self.out("POST", "/api/power", order)[1]["error"], "otp_required")
        self.assertEqual(self.out("POST", "/api/power", dict(order, otp="000000"))[1]["error"], "bad_password")
        self.assertEqual(self.executed, [])
        self.assertEqual(self.out("POST", "/api/power", dict(order, otp="123456"))[0], 200)
        self.cfg.totp = "always"
        self.login_always()
        self.assertEqual(self.call("POST", "/api/power", order)[1]["error"], "otp_required")

    def login_always(self):
        status, data = self.call("POST", "/api/login", {"username": "boss", "password": "good", "otp": "123456"})
        self.assertEqual(status, 200)
        self.cookie, self.csrf = self.last.getheader("Set-Cookie").split(";")[0], data["csrf"]

    def test_alarm_when_the_password_is_known(self):
        self.cfg.totp, self.app.notifier = "external", mock.Mock()
        body = {"username": "boss", "password": "good", "otp": "000000"}
        self.out("POST", "/api/login", body)
        self.assertEqual(self.app.notifier.send.call_count, 0)
        test_web.fake_authenticate.alarm = True
        for i in range(3):
            self.assertEqual(self.out("POST", "/api/login", body)[1]["error"], "bad_credentials")    # no hint for the visitor
        self.assertEqual(self.app.notifier.send.call_count, 1)                                      # once a day
        event, kind = self.app.notifier.send.call_args[0]
        self.assertEqual((event["target"], event["kind"], event["level"], kind), ("boss", "account", "crit", "opened"))
        self.assertIn("203.0.113.9", event["text"])
        self.assertTrue([e for e in audit.read(self.cfg) if e["action"] == "password alarm"])

    def test_owner_is_told_inside_only(self):
        self.cfg.totp, day = "external", [19000]
        self.app.warnings.current_day = lambda user: day[0]
        with mock.patch.object(self.app, "authenticate", side_effect=auth.WrongCode(True, "boss", 19000)):
            self.out("POST", "/api/login", {"username": "BOSS", "password": "good", "otp": "1"})
        self.out_login("boss", otp="123456")
        me = self.out("GET", "/api/me")[1]
        self.assertEqual((me["user"], "password_warning" in me, me["password_warning"]), ("boss", True, None))
        self.login("ann")
        self.assertIsNone(self.call("GET", "/api/me")[1]["password_warning"])
        self.login("boss")
        self.assertLess(abs(self.call("GET", "/api/me")[1]["password_warning"] - time.time()), 10)
        day[0] = 20500
        self.assertIsNone(self.call("GET", "/api/me")[1]["password_warning"])

    def test_pause_after_wrong_codes_is_a_lock(self):
        with mock.patch.object(self.app, "authenticate", side_effect=auth.Paused(120)):
            self.assertEqual(self.out("POST", "/api/login", {"username": "boss", "password": "good", "otp": "1"})[1]["error"],
                             "locked")
            self.assertEqual(self.last.getheader("Retry-After"), "120")

    def test_attack_from_outside_leaves_inside_alone(self):
        bad = {"username": "ann", "password": "bad"}
        for i in range(52):
            self.out("POST", "/api/login", bad, X_Forwarded_For="203.0.113.%d" % i)
        self.assertEqual(self.last.status, 429)
        self.login("ann")

    def test_twenty_people_in_two_steps_behind_one_address(self):
        self.cfg.totp = "external"
        for i in range(25):
            self.app.throttle._known.clear()
            self.assertEqual(self.out("POST", "/api/login", {"username": "boss", "password": "good"})[1]["error"],
                             "otp_required", i)
            self.out_login("boss", otp="123456")

    def test_login_during_a_reload_is_judged_by_the_new_rules(self):
        real = self.app.authenticate
        for what in ("totp", "groups", "admins", "proxy"):
            new = copy.copy(self.cfg)
            if what == "totp":
                new.totp = "external"
            elif what == "groups":
                new.allow_groups = ["others"]
            elif what == "admins":
                new.admin_groups = ["others"]
            else:
                new.proxy_trusted = []
            old = self.app.cfg

            def slow(*args, **kw):
                found = real(*args, **kw)
                self.app.reload(new)                        # the conf changes while PAM is thinking
                return found
            self.app.authenticate = slow
            self.cookie = self.csrf = None
            status, data = self.out("POST", "/api/login", {"username": "boss", "password": "good"})
            self.app.authenticate = real
            if what == "admins":
                self.assertEqual((status, data["admin"]), (200, False))
            else:
                self.assertEqual((status, data["error"]), (401, "otp_required" if what == "totp" else "bad_credentials"), what)
                self.assertEqual(self.app.sessions._items, {})
            self.app.reload(old)
            self.app.sessions._items.clear()

    def test_power_during_a_reload(self):
        self.login("boss")
        real, new = self.app.authenticate, copy.copy(self.cfg)
        new.admin_groups = ["others"]

        def slow(*args, **kw):
            found = real(*args, **kw)
            self.app.reload(new)
            return found
        self.app.authenticate = slow
        self.assertEqual(self.call("POST", "/api/power", {"action": "off", "nodes": ["n01"], "password": "good"})[0], 403)
        self.assertEqual(self.executed, [])

    # -- view only

    def test_read_only_outside_even_for_administrators(self):
        posts = (("/api/power", {"action": "status", "nodes": ["n01"]}),
                 ("/api/power", {"action": "off", "nodes": ["n01"], "password": "good"}),
                 ("/api/nodes/n01/kill", {"pid": 5, "start": 1, "signal": "TERM"}),
                 ("/api/maintenance", {"targets": ["n01"], "minutes": 5}), ("/api/events/7/ack", {"note": "x"}),
                 ("/api/notify/test", {}), ("/api/events/7/close", {}), ("/api/something/new", {}))
        self.out_login("boss")
        for path, body in posts:
            status, data = self.out("POST", path, body)
            self.assertEqual((status, data["error"]), (403, "read_only"), path)
        self.assertEqual((self.executed, self.killed, self.app.events.calls), ([], [], []))
        for path in ("/api/nodes", "/api/events", "/api/checks", "/api/settings", "/api/audit"):
            self.assertEqual(self.out("GET", path)[0], 200, path)
        self.login("boss")
        for path, body in posts[:-1]:
            self.assertEqual(self.call("POST", path, body)[0], 200, path)

    # -- new routes

    def test_events_maintenance_settings(self):
        self.login("ann")
        self.assertEqual(self.call("GET", "/api/events?state=all&days=5")[1]["events"][0]["days"], 5)
        for query in ("state=x", "days=0", "days=-1", "days=99999", "days=x"):
            self.assertEqual(self.call("GET", "/api/events?" + query)[0], 400)
        self.assertEqual(self.call("GET", "/api/checks")[1]["checks"][0]["name"], "web")
        for path, body in (("/api/events/7/ack", {}), ("/api/maintenance", {"targets": ["n01"], "minutes": 1}),
                           ("/api/notify/test", {})):
            self.assertEqual(self.call("POST", path, body)[0], 403)
        self.assertEqual(self.call("GET", "/api/settings")[0], 403)
        self.login("boss")
        self.assertEqual(self.call("POST", "/api/events/8/ack", {})[1]["error"], "unknown_event")
        self.assertEqual(self.call("POST", "/api/events/7%20/ack", {})[0], 404)
        self.assertEqual(self.call("POST", "/api/events/7/ack", {"note": "disk\nordered\x1b"})[0], 200)
        self.assertEqual(self.app.events.calls[-1], ("ack", 7, "boss", "disk ordered"))
        for body in ({}, {"targets": [], "minutes": 5}, {"targets": "n01", "minutes": 5}, {"targets": ["n01"], "minutes": -1},
                     {"targets": ["n01"], "minutes": 43201}, {"targets": ["n01"], "minutes": True},
                     {"targets": ["n01"], "minutes": 5, "reason": "x" * 201}, {"targets": [["n01"]], "minutes": 5}):
            self.assertEqual(self.call("POST", "/api/maintenance", body)[0], 400, body)
        self.assertEqual(self.call("POST", "/api/maintenance", {"targets": ["zz"], "minutes": 5})[0], 404)
        status, data = self.call("POST", "/api/maintenance", {"targets": ["n02", "n01"], "minutes": 60, "reason": "new disk"})
        self.assertEqual(self.app.events.calls[-1], ("maintenance", ["n01", "n02"], data["until"], "boss", "new disk"))
        self.assertTrue(3590 < data["until"] - time.time() <= 3600)
        self.assertEqual(self.call("POST", "/api/events/7/close", {"note": "taken out"})[0], 200)
        self.assertEqual(self.app.events.calls[-1], ("close", 7, "boss", "taken out"))
        self.assertEqual(self.call("POST", "/api/events/8/close", {})[1]["error"], "unknown_event")
        self.assertIn(("close", "n01 smart:sda", "ok: taken out"), self.results())
        self.call("POST", "/api/maintenance", {"targets": ["n01"], "minutes": 0})
        self.assertIsNone(self.app.events.calls[-1][2])
        self.assertEqual(self.call("POST", "/api/notify/test", {})[1]["results"][0]["ok"], True)
        self.cfg.notify_smtp_password, self.cfg.notify_webhook_url = "s3cretA", "https://hooks.example.org/s3cretB"
        self.cfg.notify_telegram_token, self.cfg.metrics_token = "1:s3cretC", "s3cretD" * 4
        data = self.call("GET", "/api/settings")[1]
        self.assertNotIn("s3cret", json.dumps(data))
        self.assertEqual((data["metrics"], data["proxy"]["on"], data["totp"]), (True, True, "off"))

    def test_healthz(self):
        for call in (lambda: self.call("GET", "/healthz"), lambda: self.call("GET", "/healthz", headers={"Host": HOST}),
                     lambda: self.out("GET", "/healthz", X_Forwarded_For=None, Host="127.0.0.1")):
            self.assertEqual(call(), (200, b"ok\n"))
        now = time.time()
        self.collector.last_round = lambda: now - 3 * self.cfg.interval - 1
        self.assertEqual(self.call("GET", "/healthz"), (503, b"stale\n"))
        self.collector.last_round = lambda: None
        self.assertEqual(self.call("GET", "/healthz")[0], 200)      # just started
        self.app.started -= 3600
        self.assertEqual(self.call("GET", "/healthz")[0], 503)
        self.assertEqual(self.call("POST", "/healthz")[0], 401)

    def test_metrics(self):
        token = "t" * 24
        good = {"Authorization": "Bearer " + token}
        self.assertEqual(self.call("GET", "/metrics", headers=good)[0], 404)
        self.cfg.metrics_token = token
        with mock.patch("srvmon.promtext.render", lambda nodes, checks: "srvmon_x 1\n"):
            self.assertEqual(self.call("GET", "/metrics", headers=good), (200, b"srvmon_x 1\n"))
            self.assertEqual(self.last.getheader("Content-Type"), "text/plain; version=0.0.4; charset=utf-8")
            for bad in (None, "", "Bearer ", "Bearer " + token + "x", "Basic " + token, token):
                self.assertEqual(self.call("GET", "/metrics", headers={"Authorization": bad})[0], 401)
            self.assertEqual(self.out("GET", "/metrics", Authorization="Bearer " + token)[0], 404)

    # -- reload

    def reloader(self, text):
        path = os.path.join(self.data, "r.conf")

        def write(more):
            with open(path, "w") as f:
                f.write("[server]\ntls_cert=%s\ntls_key=%s\ndata_dir=%s\n" % (self.cert, self.key, self.data)
                        + text + more)
        write("")
        self.cfg.path = path
        self.parts = [mock.Mock(), mock.Mock()]
        return web.Reloader(self.cfg, self.server, self.parts), write

    BASE = "[auth]\nadmin_groups = wheel\ntotp = %s\n[node:n01]\n[proxy]\ntrusted = 127.0.0.2\npublic_host = " + HOST + "\n"

    def test_reload_keeps_sessions(self):
        self.login("boss")
        reloader, write = self.reloader(self.BASE % "off" + "read_only = no\n")
        write("[node:n09]\n")
        self.assertTrue(reloader.reload())
        self.assertEqual(self.call("GET", "/api/me")[1]["admin"], True)
        self.assertEqual(self.call("GET", "/api/nodes/n09/processes")[0], 200)
        self.assertIs(self.parts[0].reload.call_args[0][0], self.app.cfg)
        self.assertEqual(self.app.cfg.port, self.cfg.port)          # fixed until a restart
        self.assertTrue([t for t in self.logged if "port changes only with a restart" in t])
        self.assertTrue([t for t in self.logged if "WARNING" in t and "totp = off" in t])

    def test_bad_conf_changes_nothing(self):
        self.login("boss")
        reloader, write = self.reloader(self.BASE % "off")
        before = self.app.cfg
        for bad in ("[metrics]\ntoken = hunter2\n", "nonsense hunter2\n", "[proxi]\n"):
            write(bad)
            self.assertFalse(reloader.reload())
            self.assertIs(self.app.cfg, before)
        self.assertEqual(self.parts[0].reload.call_count, 0)
        self.assertFalse([t for t in self.logged if "hunter2" in t])
        self.assertEqual(self.call("GET", "/api/me")[0], 200)

    def test_stricter_conf_ends_what_it_no_longer_allows(self):
        self.out_login("boss")
        outside = self.cookie
        self.login("boss")
        inside = self.cookie
        self.reloader(self.BASE % "external")[0].reload()
        self.cookie = outside
        self.assertEqual(self.out("GET", "/api/me")[0], 401)        # it was opened without a code
        self.cookie = inside
        self.assertEqual(self.call("GET", "/api/me")[0], 200)
        self.reloader(self.BASE.replace("wheel", "nobodys") % "external")[0].reload()
        self.assertEqual(self.call("GET", "/api/me")[1]["admin"], False)
        self.reloader("[auth]\nallow_groups = others\n")[0].reload()
        self.assertEqual(self.call("GET", "/api/me")[0], 401)


if __name__ == "__main__":
    unittest.main()
