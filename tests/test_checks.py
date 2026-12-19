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
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import checks, config, promtext  # noqa: E402

OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"


class Conf(object):
    def __init__(self, kind, target, **kw):
        self.name, self.kind, self.target, self.timeout, self.interval = "web", kind, target, 2, 60
        self.__dict__.update(kw)


class Server(object):
    """Answers every connection with handler(socket, request bytes)."""

    def __init__(self, handler, context=None, host="127.0.0.1"):
        self.handler, self.context, self.requests = handler, context, []
        self.sock = socket.socket()
        self.sock.bind((host, 0))
        self.sock.listen(20)
        self.port = self.sock.getsockname()[1]
        t = threading.Thread(target=self.loop)
        t.daemon = True
        t.start()

    def loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            t = threading.Thread(target=self.serve, args=(conn,))
            t.daemon = True
            t.start()

    def serve(self, conn):
        try:
            conn.settimeout(5)
            if self.context:
                conn = self.context.wrap_socket(conn, server_side=True)
            data = conn.recv(65536)
            if data:
                self.requests.append(data)
                self.handler(conn, data)
        except OSError:
            pass
        finally:
            conn.close()


class HttpTest(unittest.TestCase):
    def serve(self, handler, **kw):
        if isinstance(handler, bytes):
            answer = handler
            handler = lambda conn, data: conn.sendall(answer)
        s = Server(handler, **kw)
        self.addCleanup(s.sock.close)
        return s

    def run_check(self, target, **kw):
        c = checks._Check(Conf(kw.pop("kind", "http"), target, **kw))
        start = time.monotonic()
        try:
            return checks._KINDS[c.kind](c), None
        except checks.Failed as e:
            return (e.status, e.cert_days), str(e)
        finally:
            self.took = time.monotonic() - start

    def url(self, s, path="/"):
        return "http://127.0.0.1:%d%s" % (s.port, path)

    def test_ok_and_request(self):
        s = self.serve(OK)
        target = "http://amy:secret@127.0.0.1:%d/a b/\u00e9?q=1&r=%%20#frag" % s.port
        self.assertEqual(self.run_check(target), ((200, None), None))
        head = s.requests[0].decode("ascii")
        self.assertTrue(head.startswith("GET /a%20b/%C3%A9?q=1&r=%20 HTTP/1.1\r\nHost: 127.0.0.1:"))
        for word in ("secret", "amy", "Authorization", "Cookie", "frag"):
            self.assertNotIn(word, head)

    def test_status(self):
        s = self.serve(b"HTTP/1.1 503 evil \x1b text\r\n\r\n")
        self.assertEqual(self.run_check(self.url(s)), ((503, None), "Unexpected HTTP status 503"))
        self.assertIsNone(self.run_check(self.url(s), expect_status="200-299,503")[1])
        s = self.serve(b"HTTP/1.1 103 Early Hints\r\nLink: x\r\n\r\n" + OK)
        self.assertEqual(self.run_check(self.url(s))[0][0], 200)

    def test_redirects(self):
        def handler(conn, data):
            n = int(data.split()[1].strip(b"/") or 0)
            conn.sendall(b"HTTP/1.1 302 F\r\nlocation: /%d\r\n\r\n" % (n - 1) if n else OK)
        s = self.serve(handler)
        self.assertEqual(self.run_check(self.url(s, "/3")), ((200, None), None))
        self.assertEqual(self.run_check(self.url(s, "/4"))[1], "Too many redirects")
        del s.requests[:]
        self.assertEqual(self.run_check(self.url(s, "/9"), expect_status="302")[0][0], 302)
        self.assertEqual(len(s.requests), 1)
        for where in (b"file:///etc/passwd", b"gopher://127.0.0.1/", b"http://[", b"http://a b/", b"//:99999999"):
            s = self.serve(b"HTTP/1.1 301 M\r\nLocation: " + where + b"\r\n\r\n")
            self.assertIsNotNone(self.run_check(self.url(s))[1], where)

    def test_redirect_into_a_more_private_network_is_refused(self):
        inner = self.serve(OK, host="127.0.0.2")
        s = self.serve(b"HTTP/1.1 302 F\r\nLocation: http://127.0.0.2:%d/admin\r\n\r\n" % inner.port)
        real = checks._privacy
        self.assertEqual(self.run_check(self.url(s))[1], None)      # loopback to loopback
        del inner.requests[:]
        for outer in (0, 1):
            with mock.patch.object(checks, "_privacy", lambda a: outer if a == "127.0.0.1" else real(a)):
                self.assertEqual(self.run_check(self.url(s))[1], "A redirect to an internal address was refused")
        self.assertEqual(inner.requests, [])

    def test_the_address_connected_to_counts(self):
        """Even if the name service says one thing and the connection ends up elsewhere."""
        s = self.serve(OK)
        real, seen = checks._privacy, []

        def privacy(address):
            seen.append(address)
            return 0 if len(seen) == 1 else real(address)
        with mock.patch.object(checks, "_privacy", privacy):
            with self.assertRaises(checks.Failed) as e:
                checks._connect("127.0.0.1", s.port, time.monotonic() + 2, 2, most=0)
        self.assertEqual(str(e.exception), "A redirect to an internal address was refused")

    def test_privacy(self):
        for address, level in (("8.8.8.8", 0), ("10.1.2.3", 1), ("fd00::1", 1), ("169.254.169.254", 2), ("fe80::1%eth0", 2),
                               ("127.0.0.1", 3), ("::1", 3), ("100.64.1.1", 1), ("fec0::1", 1), ("2606:4700::1", 0),
                               ("198.18.0.1", 1), ("240.0.0.1", 1), ("::ffff:10.0.0.1", 1), ("2002:7f00:1::", 3),
                               ("2002:a01:203::1", 1), ("64:ff9b::7f00:1", 3), ("64:ff9b::a9fe:a9fe", 2),
                               ("64:ff9b::808:808", 0), ("64:ff9b:1::1", 1), ("::127.0.0.1", 1), ("::ffff:127.0.0.1", 3), ("0.0.0.0", 3), ("224.0.0.1", None)):
            self.assertEqual(checks._privacy(address), level, address)

    def test_hostile_answers_end_in_time(self):
        def drip(conn, data):
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            while True:
                conn.sendall(b"X: y\r\n")
                time.sleep(0.05)

        def flood(conn, data):
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            while True:
                conn.sendall(b"X: yyyyyyyyyyyyyyyyyyyyyyyyyyyy\r\n" * 1000)

        def body(conn, data):
            while True:
                conn.sendall(OK * 1000)

        def hints(conn, data):
            while True:
                conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        for handler, error in ((drip, "No answer within 1 seconds"), (lambda c, d: time.sleep(3), "No answer within 1 seconds"),
                               (flood, "The answer is not HTTP"), (body, None), (hints, "No answer within 1 seconds"),
                               (b"SSH-2.0-x\r\n", "The answer is not HTTP"), (b"", "The connection was cut")):
            self.assertEqual(self.run_check(self.url(self.serve(handler)), timeout=1)[1], error)
            self.assertLess(self.took, 1.5)

    def test_connection_errors(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertEqual(self.run_check("http://127.0.0.1:%d/" % port)[1], "The connection was refused")
        self.assertEqual(self.run_check("127.0.0.1:%d" % port, kind="tcp")[1], "The connection was refused")
        with mock.patch.object(checks.socket, "getaddrinfo", side_effect=socket.gaierror(-2, "x")):
            self.assertEqual(self.run_check("http://nowhere.example/")[1], "The host name could not be resolved")
        for target in ("ftp://x/", "http:///x", "http://-x/", "http://x:99999/", "http://a\r\nb/"):
            self.assertIsNotNone(self.run_check(target)[1], target)

    def test_tcp(self):
        s = self.serve(OK)
        self.assertEqual(self.run_check("127.0.0.1:%d" % s.port, kind="tcp"), ((None, None), None))
        for target in ("127.0.0.1", "127.0.0.1:0", "127.0.0.1:99999", ":22", "a b:22"):
            self.assertEqual(self.run_check(target, kind="tcp")[1], "The address is not valid")

    def test_ping(self):
        answers = {"rc": (0, "", "")}
        with mock.patch.object(checks.remote, "run_argv", side_effect=lambda argv, **k: answers.update(argv=argv) or answers["rc"]):
            self.assertIsNone(self.run_check("192.0.2.1", kind="ping")[1])
            self.assertEqual(answers["argv"][-2:], ["--", "192.0.2.1"])
            for line in ("rtt min/avg/max/mdev = 0.020/1.260/2.5/0.1 ms", "round-trip min/avg/max = 0.1/1.3/2.5 ms"):
                answers["rc"] = (0, "2 packets\n\n%s\n" % line, "")
                self.assertEqual(self.run_check("192.0.2.1", kind="ping")[0], (None, None, 1.3))
            for rc, error in (((1, "", ""), "No answer within 2 seconds"),
                              ((2, "", "ping: x: Name or service not known"), "The host name could not be resolved"),
                              ((2, "", "connect: Network is unreachable"), "The host cannot be reached")):
                answers["rc"] = rc
                self.assertEqual(self.run_check("192.0.2.1", kind="ping")[1], error)
            answers["rc"] = (2, "", "ping: socket: Operation not permitted")
            with self.assertRaises(checks.CannotCheck):
                self.run_check("192.0.2.1", kind="ping")
            self.assertEqual(self.run_check("-f", kind="ping")[1], "The address is not valid")

    @unittest.skipUnless(shutil.which("openssl"), "openssl command not available")
    def test_tls(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        path = os.path.join(folder, "pem")
        subprocess.check_call(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj", "/CN=localhost",
                               "-addext", "subjectAltName=DNS:localhost", "-keyout", path + ".key", "-out", path],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(path, path + ".key")
        s = self.serve(OK, context=context)
        url = "https://localhost:%d/" % s.port
        self.assertEqual(self.run_check(url, verify_tls=False), ((200, 29), None))
        (status, days), error = self.run_check(url)
        self.assertEqual((status, days, error), (None, 29, "The certificate is not valid for this address or not trusted"))
        self.assertEqual(len(s.requests), 1)                # nothing was sent over the untrusted connection
        with mock.patch.object(checks.time, "time", lambda now=time.time(): now + 40 * 86400):
            self.assertEqual(self.run_check(url), ((None, -11), "The certificate has expired"))
        real = ssl.create_default_context
        with mock.patch.object(checks.ssl, "create_default_context", lambda: real(cafile=path)):
            self.assertEqual(self.run_check(url), ((200, 29), None))
        plain = self.serve(OK)
        self.assertEqual(self.run_check("https://127.0.0.1:%d/" % plain.port)[1], "The encrypted connection (TLS) failed")

    def test_certificate_end(self):
        def der(tag, *parts):
            data = b"".join(parts)
            size = len(data)
            return bytes([tag]) + (bytes([size]) if size < 128 else bytes([0x82]) + size.to_bytes(2, "big")) + data

        def cert(tag, end, version=True):
            return der(0x30, der(0x30, der(0xa0, der(2, b"\2")) if version else b"", der(2, b"\1"), der(0x30, b"x" * 200), der(0x30),
                                 der(0x30, der(0x17, b"200101000000Z"), der(tag, end)), der(0x30)))
        self.assertEqual(checks.cert_end(cert(0x17, b"300101000000Z")), 1893456000)
        self.assertEqual(checks.cert_end(cert(0x18, b"20500101000000Z", False)), 2524608000)
        good = cert(0x17, b"300101000000Z")
        for bad in [good[:n] for n in range(len(good))] + [b"", cert(0x17, b"999999999999Z"), cert(0x18, b"x"), b"\x30\x84\xff\xff\xff\xff"]:
            self.assertIsNone(checks.cert_end(bad))


class ChecksTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.cfg = config.Config()
        self.cfg.data_dir = self.dir
        self.results = {}
        self.calls = []

        def fake(c):
            self.calls.append(c.name)
            result = self.results.get(c.name, (200, 100))
            if isinstance(result, Exception):
                raise result
            return result
        patcher = mock.patch.dict(checks._KINDS, http=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, *names, **kw):
        self.cfg.checks = [Conf("http", "https://amy:pw@host.example:8443/x?token=1#f", name=n, label="L " + n, interval=0.1, **kw)
                           for n in names]
        c = checks.Checks(self.cfg)
        self.addCleanup(c.stop)
        return c

    def wait(self, condition):
        end = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.01)

    def test_snapshot(self):
        self.results["b"] = checks.Failed("The connection was refused")
        self.results["c"] = checks.CannotCheck("ping does not work on the main node")
        self.results["d"] = RuntimeError("secret")
        c = self.make("a", "b", "c", "d")
        self.assertEqual([x["state"] for x in c.snapshot()], ["unknown"] * 4)
        with mock.patch.object(checks, "_log"):
            c.start()
            self.wait(lambda: all(x["checked"] for x in c.snapshot()))
        a, b, cc, d = c.snapshot()
        self.assertEqual((a["state"], a["status"], a["cert_days"], a["up_pct_30d"], a["error"], a["alerts"], a["label"]),
                         ("up", 200, 100, 100.0, None, [], "L a"))
        self.assertEqual(a["target"], "https://host.example:8443/x")
        self.assertEqual((b["state"], b["up_pct_30d"], b["ms"]), ("down", 0.0, None))
        self.assertEqual(b["alerts"], [{"level": "crit", "key": "down", "text": "Check failed: The connection was refused"}])
        self.assertEqual((cc["state"], cc["up_pct_30d"], cc["alerts"]), ("unknown", None, []))
        self.assertEqual((d["state"], d["error"]), ("unknown", "Internal error while checking"))

    def test_certificate_alerts(self):
        c = self.make("a")
        for days, level in ((22, None), (21, "warn"), (8, "warn"), (7, "crit"), (-1, "crit")):
            c._checks["a"].cert_days = days
            self.assertEqual([x["level"] for x in c.snapshot()[0]["alerts"]], [level] if level else [])

    def test_slow_check_does_not_overlap_or_delay(self):
        real = checks._KINDS["http"]

        def slow(c):
            real(c)
            if c.name == "slow":
                time.sleep(0.6)
            return 200, None
        with mock.patch.dict(checks._KINDS, http=slow):
            c = self.make("slow", "quick")
            c.start()
            time.sleep(0.55)
            self.assertEqual(self.calls.count("slow"), 1)
            self.assertGreaterEqual(self.calls.count("quick"), 4)

    def test_restart_keeps_availability_and_since(self):
        c = self.make("a")
        c.start()
        self.wait(lambda: len(self.calls) >= 2)
        c.stop()
        first = c.snapshot()[0]
        self.results["a"] = checks.Failed("x")
        c = self.make("a")
        self.assertEqual(c.snapshot()[0]["up_pct_30d"], 100.0)
        c.start()
        self.wait(lambda: c.snapshot()[0]["state"] == "down")
        c.stop()
        down = c.snapshot()[0]
        self.assertTrue(0 < down["up_pct_30d"] < 100 and down["since"] > first["since"])
        c = self.make("a")
        c.start()
        self.wait(lambda: c.snapshot()[0]["state"] == "down")
        self.assertEqual(c.snapshot()[0]["since"], down["since"])

    def test_reload(self):
        c = self.make("a", "b")
        c.start()
        self.wait(lambda: all(x["state"] == "up" for x in c.snapshot()))
        self.cfg.checks = [Conf("http", "http://other.example/", name="b", interval=0.1), self.cfg.checks[0]]
        with mock.patch.dict(checks._KINDS, http=lambda c: time.sleep(0.3) or (200, None)):
            c.reload(self.cfg)
            b, a = c.snapshot()
            self.assertEqual((b["name"], b["state"], b["up_pct_30d"], a["state"]), ("b", "unknown", None, "up"))
        self.cfg.checks = []
        c.reload(self.cfg)
        self.assertEqual(c.snapshot(), [])

    def test_stop_is_quick(self):
        with mock.patch.dict(checks._KINDS, http=lambda c: time.sleep(30)), mock.patch.object(checks, "STOP_SECONDS", 0.3):
            c = self.make("a")
            c.start()
            time.sleep(0.2)
            t = time.monotonic()
            c.stop()
        self.assertLess(time.monotonic() - t, 1)
        self.assertIsNone(c.snapshot()[0]["checked"])

    def test_old_hours_do_not_count(self):
        c = self.make("a")
        hour = int(time.time() // 3600)
        c._checks["a"].hours = {hour: [1, 2], hour - 29 * 24: [1, 2], hour - 31 * 24: [0, 1000]}
        self.assertEqual(c.snapshot()[0]["up_pct_30d"], 50.0)


class PromTest(unittest.TestCase):
    NODE = {"name": 'n"1\\', "state": "up", "last_seen": 1700000000.5, "alerts": [{"level": "crit"}], "jobs": None,
            "system": {"uptime": 5.0, "ncpu": 2}, "cpu": {"pct": None, "iowait": float("nan")}, "load": None,
            "mem": {"total": 1 << 40, "used": 0, "swap_total": None, "swap_used": None},
            "net": {"rx": 1.5, "tx": None}, "io": {"read": None, "write": None}, "temp": None, "failed_units": [],
            "fs": [{"mount": "/a\nb", "total": 5, "used": 1, "pct": 20.0}] * 2,
            "gpus": [{"index": 0, "name": "G", "util": 5.0, "mem_used": 1, "mem_total": 2, "temp": 30, "power": None, "procs": []}],
            "raid": [{"name": "md0", "state": "degraded"}],
            "disks": [{"name": "sda", "health": "warn", "temp": 30, "wear_pct": None, "hours": 5}]}

    def test_render(self):
        text = promtext.render([self.NODE], [{"name": "web", "state": "down", "ms": None, "status": 503, "cert_days": -1,
                                              "up_pct_30d": 99.5}])
        for line in ('srvmon_node_up{node="n\\"1\\\\"} 1', 'srvmon_filesystem_used_percent{mount="/a\\nb",node="n\\"1\\\\"} 20.0',
                     'srvmon_check_up{check="web"} 0', 'srvmon_disk_health{disk="sda",node="n\\"1\\\\"} 1',
                     'srvmon_check_certificate_days{check="web"} -1', 'srvmon_gpu_processes{gpu="0",model="G",node="n\\"1\\\\"} 0',
                     'srvmon_node_alerts{level="crit",node="n\\"1\\\\"} 1', 'srvmon_node_memory_used_bytes{node="n\\"1\\\\"} 0'):
            self.assertEqual(text.split("\n").count(line), 1, line)
        self.assertTrue(text.endswith("\n"))
        for absent in ("cpu_percent", "iowait", "load1", "jobs", " nan", "None", "check_duration"):
            self.assertNotIn(absent, text)
        names = [l.split()[2] for l in text.split("\n") if l.startswith("# TYPE")]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(promtext.render([], []), "")


if __name__ == "__main__":
    unittest.main()
