"""Delivery only to servers started here, on 127.0.0.1."""
import base64
import email
import email.policy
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import config, notify  # noqa: E402

SECRET = "s3cret-part"


def event(number=1, target="n01", key="down", level="crit", text="Node is down: no answer", kind="node", ended=None):
    return {"id": number, "target": target, "kind": kind, "key": key, "level": level, "text": text,
            "started": 1700000000.0, "ended": ended, "ack": None}


def make_cfg(language="en"):
    cfg = config.Config()
    cfg.site = "Lab"
    cfg.notify_language = language
    cfg.notify_link = "https://mon.example.org/"
    cfg.nodes = [config.Node("main", role="main"), config.Node("n01", label="Compute 01"), config.Node("n02")]
    cfg.checks = [config.Check("web", "http", "https://www.example.org/", "Home page")]
    return cfg


class Web(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, dict(self.headers), json.loads(body.decode("utf-8"))))
        status, headers, reply = self.server.answers.pop(0) if self.server.answers else (200, {}, b'{"ok": true}')
        self.send_response(status)
        for item in headers.items():
            self.send_header(*item)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


class Mail(threading.Thread):
    """A tiny SMTP server: STARTTLS, AUTH, one recipient that it refuses."""

    def __init__(self, tls=None, implicit=False, offer=("STARTTLS", "AUTH PLAIN LOGIN"), password="pw"):
        super(Mail, self).__init__(daemon=True)
        self.tls, self.implicit, self.offer, self.password = tls, implicit, offer, password
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.mails, self.log, self.secure = [], [], []
        self.start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self.talk(conn)
            except (OSError, ValueError):
                pass
            conn.close()

    def talk(self, conn):
        secure = self.implicit
        if self.implicit:
            conn = self.tls.wrap_socket(conn, server_side=True)
        f = conn.makefile("rwb")

        def say(text):
            f.write(text.encode() + b"\r\n")
            f.flush()
        say("220 test")
        rcpt = []
        while True:
            line = f.readline().decode().rstrip("\r\n")
            if not line:
                return
            self.log.append(line)
            word = line.split()[0].upper()
            if word == "EHLO":
                offer = [o for o in self.offer if not (secure and o == "STARTTLS")]
                for i, o in enumerate(["test"] + offer):
                    say("250%s%s" % ("-" if i < len(offer) else " ", o))
            elif word == "STARTTLS":
                say("220 go")
                conn = self.tls.wrap_socket(conn, server_side=True)
                f, secure = conn.makefile("rwb"), True
            elif word == "AUTH":
                good = base64.b64encode(("\0user\0" + self.password).encode()).decode() in line
                say("235 ok" if good else "535 no, not %s" % SECRET)
            elif word == "RCPT":
                if "refused@" in line:
                    say("550 unknown")
                else:
                    rcpt.append(line)
                    say("250 ok")
            elif word == "DATA":
                say("354 go")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    data += f.readline()
                self.mails.append((rcpt, data[:-3].replace(b"\r\n..", b"\r\n.")))
                self.secure.append(secure)
                say("250 ok")
            elif word == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


class TextCase(unittest.TestCase):
    def test_all_known_troubles_in_both_languages(self):
        keys = [("node", k, l, t) for k, l, t in (
            ("down", "crit", "Node is down: no answer"), ("cpu", "warn", "CPU use 97%"), ("mem", "warn", "Memory use 96%"),
            ("temp", "warn", "Temperature 91 C"), ("gpu_temp:1", "warn", "GPU 1 temperature 92 C"),
            ("disk:/home", "crit", "Disk /home 97% full"), ("disk:/data {0}", "warn", "Disk /data 88% full"),
            ("disk_forecast:/data", "warn", "Disk /data full in 9 days"), ("raid:md0", "crit", "RAID md0 is degraded"),
            ("raid:md0", "warn", "RAID md0 is rebuilding"), ("smart:sda", "crit", "x"), ("smart:sda", "warn", "x"),
            ("new_thing", "crit", "Something new {t}"))] + [("check", "down", "crit", "Check failed: HTTP 500"),
                                                            ("check", "cert", "warn", "Certificate expires in 9 days")]
        for language, words in (("ko", ("할 일: ", "얼마나 급한가: ")), ("en", ("What to do: ", "How urgent: "))):
            for kind, key, level, text in keys:
                message = notify.compose(make_cfg(language), [(event(1, "web" if kind == "check" else "n01", key, level, text, kind), "opened")])
                self.assertEqual(len(message.blocks), 1)
                for word in words:
                    self.assertIn(word, message.blocks[0])
                self.assertIn("Home page (web)" if kind == "check" else "Compute 01 (n01)", message.subject)
                number = [w for w in text.split() if w[0].isdigit() and "%" in w]
                if number:
                    self.assertIn(number[0], message.blocks[0])
                if language == "ko" and key != "new_thing":
                    self.assertRegex(message.subject, "[가-힣]")

    def test_merging(self):
        cfg = make_cfg()
        e = event()
        self.assertIn("already solved", notify.compose(cfg, [(e, "opened"), (dict(e, ended=1700000060.0), "resolved")]).blocks[0])
        self.assertIn("Solved", notify.compose(cfg, [(e, "worse"), (dict(e, ended=1700003600.0), "resolved")]).blocks[0])
        self.assertIn("1 h 0 min", notify.compose(cfg, [(dict(e, ended=1700003600.0), "resolved")]).blocks[0])
        many = [(event(i, "n%02d" % i), "opened") for i in range(30)]
        message = notify.compose(cfg, many)
        self.assertEqual(len(message.blocks), 2)                # all names, then one block for all
        self.assertIn("and 20 more", message.blocks[1])
        self.assertIn("and 29 more", message.subject)
        message = notify.compose(cfg, [(event(i, key="x%d" % i), "opened") for i in range(50)], dropped={"n01": 5})
        self.assertEqual((len(message.blocks), message.blocks[-1]), (4, "n01: 52 more"))

    def test_one_machine_cannot_hide_another(self):
        items = [(event(i, "n01", "raid:md%d" % i), "opened") for i in range(40)]
        items.append((event(99, "n02"), "opened"))
        message = notify.compose(make_cfg(), items, {"n77": 3})
        self.assertEqual(len([b for b in message.blocks if "problem: Compute 01" in b]), 3)
        self.assertEqual(len([b for b in message.blocks if "problem: n02" in b]), 1)
        self.assertIn("n01: 37 more", message.blocks[-1])
        for target in ("n01 (40)", "n02", "n77 (3)"):
            self.assertIn(target, message.blocks[0])
        for kind in ("slack", "discord", "teams"):
            self.assertIn("n02", json.dumps(notify.webhook_body(kind, message)["blocks" if kind == "slack" else "content" if kind == "discord" else "attachments"]))

    def test_hundreds_of_machines_still_fit_a_chat(self):
        items = [(event(i, "compute-node-%03d" % i, "x%d" % i), "opened") for i in range(400)]
        message = notify.compose(make_cfg(), items)
        self.assertEqual(len([n for n in range(400) if "compute-node-%03d" % n in message.blocks[0]]), 400)
        text = notify.webhook_body("slack", message)["blocks"][0]["text"]["text"]
        self.assertRegex(text, r"compute-node-\d+ \(\+\d+\)")
        self.assertIn("New problem", text)
        self.assertLessEqual(len(text), notify.CHAT_LIMIT)

    def test_lost_is_never_called_solved(self):
        for language, good, bad in (("en", "failed completely", "Solved"), ("ko", "해결된 것이 아닙니다", "✅")):
            cfg = make_cfg(language)
            e = event(key="smart:sda")
            for items in ([(e, "lost")], [(e, "opened"), (e, "lost")], [(e, "reminder"), (e, "lost")]):
                message = notify.compose(cfg, items)
                text = message.subject + "\n".join(message.blocks)
                self.assertIn(good, text)
                self.assertNotIn(bad, text)
            self.assertIn(bad, "".join(notify.compose(cfg, [(e, "lost"), (e, "resolved")]).blocks))

    def test_closed_by_hand_asks_nobody_to_look_again(self):
        e = dict(event(key="smart:sda"), ended=1700009000.0, ack={"user": "boss", "time": 1700009000.0, "note": "disk {taken} out"})
        block = notify.compose(make_cfg(), [(e, "lost")]).blocks[0]
        self.assertIn("Closed by: boss: disk {taken} out", block)
        self.assertNotIn("What to do", block)
        e["ack"]["time"] -= 500                                 # only acknowledged before it vanished
        self.assertIn("failed completely", notify.compose(make_cfg(), [(e, "lost")]).blocks[0])

    def test_password_alarm_text(self):
        for language, word in (("en", "change the password"), ("ko", "비밀번호를 바꾸세요")):
            message = notify.compose(make_cfg(language), [(event("password:ann:1", "ann", "password", text="Address 203.0.113.9",
                                                                 kind="account"), "opened")])
            self.assertIn(word, message.blocks[0])
            self.assertIn("203.0.113.9", message.blocks[0])

    def test_most_urgent_first(self):
        items = [(event(1, key="disk:/a", level="warn"), "opened"), (event(2, "n02", key="down", ended=1.0), "resolved"),
                 (event(3, key="raid:md0"), "opened"), (event(4, key="temp"), "reminder")]
        message = notify.compose(make_cfg(), items)
        self.assertEqual([b[0] for b in message.blocks[1:]], ["\U0001f534", "\U0001f534", "\U0001f7e0", "\u2705"])
        self.assertTrue(message.subject.startswith("[Needs somebody now]"))


EVIL = "x\r\nBcc: evil@example.org\r\n\r\n<!channel> @everyone <@123> [click](https://evil.example/) *b* \u202e `c` www.evil.example"


class InjectionCase(unittest.TestCase):
    def message(self):
        cfg = make_cfg()
        cfg.nodes[1].label = EVIL
        return cfg, notify.compose(cfg, [(event(key="disk:" + EVIL), "opened"), (event(2, EVIL, "new", text=EVIL), "opened")])

    def test_plain(self):
        text = notify.plain(EVIL, 1000)
        for bad in ("\n", "\r", "://", "www.evil", "\u202e"):
            self.assertNotIn(bad, text)

    def test_mail(self):
        cfg, message = self.message()
        cfg.notify_mail_from, cfg.notify_mail_to = "a@example.org", ["b@example.org"]
        cfg.site = message.footer = notify.plain(EVIL)
        raw = notify.mail(cfg, message).as_bytes()
        parsed = email.message_from_bytes(raw, policy=email.policy.default)
        self.assertEqual(sorted(parsed.keys()), sorted(["From", "To", "Subject", "Date", "Message-ID", "Auto-Submitted",
                                                        "Content-Type", "Content-Transfer-Encoding", "MIME-Version"]))
        self.assertEqual(str(parsed["To"]), "b@example.org")
        self.assertEqual(parsed["From"].addresses[0].addr_spec, "a@example.org")
        self.assertIn("Bcc", parsed.get_content())                  # there as visible text, harmless

    def test_chats(self):
        _, message = self.message()
        slack = notify.webhook_body("slack", message)
        self.assertEqual(slack["blocks"][0]["text"]["type"], "plain_text")
        self.assertNotIn("<", slack["text"])
        self.assertEqual(slack["blocks"][1]["text"]["text"], "<https://mon.example.org/>")
        discord = notify.webhook_body("discord", message)
        self.assertEqual(discord["allowed_mentions"], {"parse": []})
        self.assertNotRegex(discord["content"], r"(?<!\\)[\[*`]")
        self.assertLessEqual(len(discord["content"]), 2000)
        teams = json.dumps(notify.webhook_body("teams", message))
        self.assertNotIn('"TextBlock"', teams)
        card = notify.webhook_body("teams", message)["attachments"][0]
        self.assertEqual((card["contentType"], card["content"]["type"]),
                         ("application/vnd.microsoft.card.adaptive", "AdaptiveCard"))

    def test_size_limits(self):
        cfg = make_cfg("ko")
        cfg.notify_link = "https://mon.example.org/" + "a" * 270
        message = notify.compose(cfg, [(event(i, "*" * 60, "x%d:%s" % (i, "_" * 200), text="[" * 300), "opened") for i in range(200)])
        self.assertLessEqual(len(notify.webhook_body("discord", message)["content"]), 2000)
        self.assertLessEqual(len(notify.webhook_body("slack", message)["blocks"][0]["text"]["text"]), 3000)
        self.assertLess(len(json.dumps(notify.webhook_body("teams", message))), 25000)


class DeliveryCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        openssl = shutil.which("openssl")
        if not openssl:
            shutil.rmtree(cls.dir)
            raise unittest.SkipTest("openssl command not available")
        conf = os.path.join(cls.dir, "c")
        with open(conf, "w") as f:
            f.write("[req]\ndistinguished_name=d\nx509_extensions=e\n[d]\n[e]\nsubjectAltName=DNS:localhost\nbasicConstraints=CA:TRUE\n")
        cls.cert = os.path.join(cls.dir, "both.pem")
        subprocess.check_call([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "9", "-subj", "/CN=localhost",
                               "-config", conf, "-keyout", cls.dir + "/k", "-out", cls.dir + "/p"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(cls.cert, "w") as out:
            for name in ("k", "p"):
                with open(os.path.join(cls.dir, name)) as f:
                    out.write(f.read())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    def setUp(self):
        self.cfg = make_cfg()
        self.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_tls.load_cert_chain(self.cert)
        self.trusting = mock.patch.object(notify, "_tls", lambda: ssl.create_default_context(cafile=self.cert))
        self.trusting.start()
        self.addCleanup(mock.patch.stopall)
        self.logged = []
        mock.patch.object(notify, "_log", self.logged.append).start()
        self.message = notify.compose(self.cfg, [(event(), "opened")])

    def web(self, *answers):
        server = HTTPServer(("127.0.0.1", 0), Web)
        server.socket = self.server_tls.wrap_socket(server.socket, server_side=True)
        server.seen, server.answers = [], list(answers)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def mail(self, **kw):
        server = Mail(self.server_tls, **kw)
        self.addCleanup(server.sock.close)
        cfg = self.cfg
        cfg.notify_smtp_host, cfg.notify_smtp_port = "localhost", server.port
        cfg.notify_smtp_security = "tls" if kw.get("implicit") else "starttls"
        cfg.notify_mail_from, cfg.notify_mail_to = "mon@example.org", ["b@example.org", "c@example.org"]
        cfg.notify_smtp_user, cfg.notify_smtp_password = "user", "pw"
        return server

    def send(self, channel, timeout=5):
        result = notify.deliver(self.cfg, channel, self.message, timeout)
        self.assertNotIn(SECRET, result[1])
        return result

    def test_webhooks_over_https(self):
        server = self.web()
        for kind in ("slack", "teams", "discord", "generic"):
            self.cfg.notify_webhook_kind = kind
            self.cfg.notify_webhook_url = "https://localhost:%d/hook/%s?a=b" % (server.server_port, SECRET)
            self.assertEqual(self.send("webhook"), (True, "delivered", 0))
        paths = [s[0] for s in server.seen]
        self.assertEqual(paths, ["/hook/%s?a=b" % SECRET] * 2 + ["/hook/%s?a=b&wait=true" % SECRET, "/hook/%s?a=b" % SECRET])
        self.assertEqual(server.seen[3][2]["events"][0]["change"], "opened")
        self.assertTrue(all(s[1]["Content-Type"].startswith("application/json") for s in server.seen))

    def test_webhook_errors(self):
        server = self.web((429, {"Retry-After": "77"}, b""), (404, {}, SECRET.encode()), (500, {}, b"x"),
                          (302, {"Location": "https://localhost:1/" + SECRET}, b""))
        self.cfg.notify_webhook_url = "https://localhost:%d/%s" % (server.server_port, SECRET)
        for words, wait in (("less often", 77), ("HTTP 404", 0), ("HTTP 500", 0), ("redirect", 0)):
            ok, text, seconds = self.send("webhook")
            self.assertEqual((ok, words in text, seconds), (False, True, wait))
        self.assertEqual(len(server.seen), 4)                       # the redirect was not followed
        self.cfg.notify_webhook_url = "https://127.0.0.1:%d/%s" % (server.server_port, SECRET)
        self.assertIn("certificate", self.send("webhook")[1])       # issued for localhost, not for this
        self.trusting.stop()
        self.cfg.notify_webhook_url = "https://localhost:%d/%s" % (server.server_port, SECRET)
        self.assertIn("certificate", self.send("webhook")[1])
        self.trusting.start()
        self.assertEqual(len(server.seen), 4)
        self.cfg.notify_webhook_url = "https://localhost:1/" + SECRET
        self.assertIn("refused the connection", self.send("webhook")[1])

    def test_environment_proxy_is_ignored(self):
        server = self.web()
        self.cfg.notify_webhook_url = "https://localhost:%d/x" % server.server_port
        with mock.patch.dict(os.environ, https_proxy="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1"):
            self.assertTrue(self.send("webhook")[0])

    def test_telegram(self):
        server = self.web((200, {}, b'{"ok": true}'), (429, {}, b'{"ok": false, "parameters": {"retry_after": 35}}'),
                          (400, {}, b'{"ok": false, "description": "chat not found"}'), (401, {}, b'{"ok": false}'),
                          (200, {}, b'[]'))
        self.cfg.notify_telegram_token, self.cfg.notify_telegram_chat = "123:" + SECRET, "-100"
        with mock.patch.object(notify, "TELEGRAM_HOST", "localhost:%d" % server.server_port):
            self.assertEqual(self.send("telegram"), (True, "delivered", 0))
            self.assertEqual(self.send("telegram")[2], 35)
            for words in ("telegram_chat", "HTTP 401", "did not confirm"):
                self.assertIn(words, self.send("telegram")[1])
        path, _, body = server.seen[0]
        self.assertEqual(path, "/bot123:%s/sendMessage" % SECRET)
        self.assertEqual((body["chat_id"], body["link_preview_options"]), ("-100", {"is_disabled": True}))
        self.assertNotIn("parse_mode", body)
        self.assertIn("https://mon.example.org/", body["text"])

    def test_mail_starttls_and_tls(self):
        self.cfg.notify_language = "ko"
        self.message = notify.compose(self.cfg, [(event(), "opened")])
        for kw in ({}, {"implicit": True}):
            server = self.mail(**kw)
            self.assertEqual(self.send("mail"), (True, "delivered", 0))
            self.assertEqual((server.secure, len(server.mails[0][0])), ([True], 2))
            parsed = email.message_from_bytes(server.mails[0][1], policy=email.policy.default)
            self.assertIn("Compute 01 (n01)", parsed["Subject"])
            self.assertIn("할 일: ", parsed.get_content())
            self.assertIn("https://mon.example.org/", parsed.get_content())

    def test_mail_never_falls_back_to_plain(self):
        server = self.mail(offer=("AUTH PLAIN",))
        self.assertIn("does not offer", self.send("mail")[1])
        self.assertFalse([l for l in server.log if l.startswith(("AUTH", "MAIL"))])
        server = self.mail()
        self.cfg.notify_smtp_host = "127.0.0.1"                     # the certificate says localhost
        self.assertIn("certificate", self.send("mail")[1])
        self.assertFalse([l for l in server.log if l.startswith(("AUTH", "MAIL"))])

    def test_mail_errors(self):
        self.mail(password="other")
        self.assertIn("smtp_password", self.send("mail")[1])
        server = self.mail()
        self.cfg.notify_mail_to.append("refused@example.org")
        self.assertIn("refused 1 of 3", self.send("mail")[1])
        self.assertEqual(len(server.mails), 1)
        self.cfg.notify_mail_to = ["refused@example.org"]
        self.assertIn("every address", self.send("mail")[1])

    def test_trickling_server_is_cut_off(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(5)
        self.addCleanup(sock.close)

        def drip():
            conn, _ = sock.accept()
            try:
                while True:
                    conn.sendall(b"2")
                    time.sleep(0.1)
            except OSError:
                conn.close()
        threading.Thread(target=drip, daemon=True).start()
        self.mail()
        self.cfg.notify_smtp_port = sock.getsockname()[1]
        start = time.time()
        with mock.patch.object(notify, "DEADLINE", 1):
            self.assertFalse(self.send("mail")[0])
        self.assertLess(time.time() - start, 4)


class QueueCase(unittest.TestCase):
    """The worker with a fake clockwork of short times and a recorded delivery."""

    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        for name, value in (("GROUP_SECONDS", 0.2), ("FIRST_PAUSE", 0.2), ("_log", lambda text: self.logged.append(text))):
            mock.patch.object(notify, name, value).start()
        self.logged, self.sent, self.answer = [], [], {}
        mock.patch.object(notify, "deliver", self.deliver).start()
        self.cfg = make_cfg()
        self.cfg.notify_webhook_url, self.cfg.notify_smtp_host = "https://h.example/x", "mail.example.org"

    def deliver(self, cfg, channel, message, timeout=0):
        answer = self.answer.get(channel, (True, "delivered", 0))
        if callable(answer):
            answer = answer()
        self.sent.append((channel, len(message.events), answer[0]))
        return answer

    def start(self):
        n = notify.Notifier(self.cfg)
        n.start()
        self.addCleanup(n.stop)
        return n

    def until(self, condition, seconds=5):
        end = time.time() + seconds
        while not condition() and time.time() < end:
            time.sleep(0.02)
        self.assertTrue(condition(), self.sent)

    def test_grouped_per_channel(self):
        n = self.start()
        for i in range(5):
            n.send(event(i), "opened")
        self.until(lambda: len(self.sent) == 2)
        self.assertEqual(sorted(self.sent), [("mail", 5, True), ("webhook", 5, True)])
        self.assertEqual([(s["channel"], s["waiting"], s["last"]["ok"]) for s in n.status()],
                         [("mail", 0, True), ("webhook", 0, True)])

    def test_min_level(self):
        n = notify.Notifier(self.cfg)
        n.send(event(1, level="warn"), "opened")
        n.send(event(1, level="warn"), "resolved")              # never announced, so not news
        self.assertEqual(n.status()[0]["waiting"], 0)
        n.send(event(2), "opened")
        n.send(event(2, level="warn"), "resolved")              # announced as crit: its end is news
        n.send(event(3), "nonsense")
        self.assertEqual(n.status()[0]["waiting"], 2)
        self.cfg.notify_min_level = "warn"
        n.send(event(4, level="warn"), "opened")
        self.assertEqual(n.status()[0]["waiting"], 3)

    def test_send_never_waits_for_a_dead_server(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.answer["mail"] = lambda: (gate.wait(10), "x", 0)
        n = self.start()
        n.send(event(1), "opened")
        self.until(lambda: self.sent or n._channels["webhook"].last or True)
        time.sleep(0.4)
        start = time.time()
        for i in range(3000):
            n.send(event(i), "opened")
        self.assertLess(time.time() - start, 2)
        self.assertTrue(notify.MAX_QUEUE - 50 < n.status()[0]["waiting"] <= notify.MAX_QUEUE)
        self.assertEqual(sum(n._channels["mail"].dropped.values()) + n.status()[0]["waiting"], 3001)
        gate.set()

    def test_retry_keeps_everything_and_other_channels_go_on(self):
        self.answer["mail"] = (False, "no answer in time", 0)
        n = self.start()
        n.send(event(1), "opened")
        self.until(lambda: len([s for s in self.sent if s[0] == "mail"]) >= 2)
        self.assertEqual([s for s in self.sent if s[0] == "webhook"], [("webhook", 1, True)])
        n.send(event(2), "opened")
        self.answer["mail"] = (True, "delivered", 0)
        self.until(lambda: ("mail", 2, True) in self.sent)
        self.assertEqual(self.logged.count("mail: no answer in time"), 1)       # not once per try

    def test_pause_grows_and_respects_the_service(self):
        n = notify.Notifier(self.cfg)
        ch = n._channels["mail"]
        pauses = []
        n.send(event(1), "opened")
        for wait in (0, 0, 0, 50):
            self.answer["mail"] = (False, "x", wait)
            n._attempt("mail", ch, 1)
            pauses.append(round(ch.due - time.monotonic(), 1))
        self.assertEqual(pauses, [0.2, 0.4, 0.8, 50.0])
        with mock.patch.object(notify, "KEEP_SECONDS", -1):
            n._attempt("mail", ch, 1)
        self.assertEqual((ch.items, ch.dropped, ch.due), ([], {"n01": 1}, None))

    def test_rate_limit_merges_instead_of_dropping(self):
        with mock.patch.object(notify, "GROUP_SECONDS", 0), mock.patch.object(notify, "BURST", 2), \
                mock.patch.object(notify, "REFILL_SECONDS", 1.5):
            n = self.start()
            for i in range(12):
                n.send(event(i), "opened")
                time.sleep(0.05)
            self.until(lambda: sum(s[1] for s in self.sent if s[0] == "mail") == 12, 8)
            self.assertLessEqual(len([s for s in self.sent if s[0] == "mail"]), 4)

    def test_stop_sends_what_is_waiting(self):
        with mock.patch.object(notify, "GROUP_SECONDS", 60):
            n = self.start()
            n.send(event(1), "opened")
            n.stop()
        self.assertEqual(len(self.sent), 2)

    def test_flood_of_one_machine_drops_only_its_own(self):
        n = notify.Notifier(self.cfg)
        n.send(event(1, "n02"), "opened")
        for i in range(2500):
            n.send(event(i + 10, "n01", "x%d" % i), "opened")
        ch = n._channels["mail"]
        self.assertEqual(list(ch.dropped), ["n01"])
        self.assertEqual([i for i in ch.items if i[2]["target"] == "n02"][0][2]["id"], 1)

    def queue_file(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        return os.path.join(folder, "notify-queue.json")

    def test_undelivered_messages_survive_a_crash(self):
        """No stop(): the process is simply gone."""
        path = self.queue_file()
        self.answer["mail"] = (False, "no answer in time", 0)
        n = notify.Notifier(self.cfg, path)
        n.start()
        n.send(event(1), "opened")
        n.send(event(2, level="warn"), "opened")                # below min_level
        self.until(lambda: ("webhook", 1, True) in self.sent and ("mail", 1, False) in self.sent)
        time.sleep(0.5)                                         # the writer thread
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            text = f.read()
        self.assertNotIn(self.cfg.notify_webhook_url, text)
        with mock.patch.object(n, "_save"), mock.patch.object(n, "_attempt"):
            n._stopping = True                                  # the old one does nothing any more
            with n._cond:
                n._cond.notify_all()
            n._thread.join()
            n._saver.join()
        del self.sent[:]
        self.answer.clear()
        again = notify.Notifier(self.cfg, path)
        self.assertEqual([(s["channel"], s["waiting"]) for s in again.status()], [("mail", 1), ("webhook", 0)])
        again.start()
        self.addCleanup(again.stop)
        self.until(lambda: self.sent == [("mail", 1, True)])
        again.send(event(1, level="warn"), "resolved")          # it still knows that this one was announced
        self.until(lambda: len(self.sent) == 3)
        again.stop()
        self.assertEqual([s["waiting"] for s in notify.Notifier(self.cfg, path).status()], [0, 0])

    def test_changes_after_stop_are_kept(self):
        path = self.queue_file()
        n = notify.Notifier(self.cfg, path)
        n.start()
        n.stop()
        n.send(event(5), "opened")                              # the poller is still finishing its round
        self.assertEqual([s["waiting"] for s in notify.Notifier(self.cfg, path).status()], [1, 1])

    def test_stop_is_quick_and_safe_with_a_dead_server(self):
        path, gate = self.queue_file(), threading.Event()
        self.addCleanup(gate.set)
        self.answer["mail"] = self.answer["webhook"] = lambda: (gate.wait(30), "x", 0)
        n = notify.Notifier(self.cfg, path)
        n.start()
        n.send(event(1), "opened")
        time.sleep(0.6)
        start = time.time()
        n.stop(1)
        self.assertLess(time.time() - start, 4)
        self.assertEqual([s["waiting"] for s in notify.Notifier(self.cfg, path).status()], [1, 1])

    def test_broken_or_foreign_queue_file(self):
        path = self.queue_file()
        for text in ("", "{", "[]", '{"events": [[1]], "told": [], "channels": {}}', '{"events": 5, "told": 1, "channels": 2}',
                     '{"events": [[1, 2, {"id": 1, "target": "x"}, "evil"]], "told": [], "channels": {"mail": {"items": [1, 9], "dropped": {}}}}'):
            with open(path, "w") as f:
                f.write(text)
            self.assertEqual([s["waiting"] for s in notify.Notifier(self.cfg, path).status()], [0, 0], text)
        n = notify.Notifier(self.cfg, "/nonexistent/x")
        n.start()
        n.send(event(1), "opened")
        self.until(lambda: len(self.sent) == 2)
        n.stop()

    def test_lost_passes_like_resolved(self):
        n = notify.Notifier(self.cfg)
        n.send(event(1, level="warn"), "lost")
        self.assertEqual(n.status()[0]["waiting"], 0)
        n.send(event(2, level="crit"), "lost")
        self.assertEqual(n.status()[0]["waiting"], 1)

    def test_reload_and_test(self):
        n = self.start()
        cfg = make_cfg()
        cfg.notify_telegram_token, cfg.notify_telegram_chat = "1:x", "5"
        n.reload(cfg)
        self.answer["telegram"] = (False, "wrong", 0)
        self.assertEqual(n.test(), [{"channel": "telegram", "ok": False, "message": "wrong"}])
        self.assertEqual(n.status()[0]["last"]["message"], "wrong")
        n.reload(make_cfg())
        self.assertEqual((n.test(), n.status()), ([], []))
        n.send(event(1), "opened")


if __name__ == "__main__":
    unittest.main()
