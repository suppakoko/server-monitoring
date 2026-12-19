import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from srvmon import config  # noqa: E402


class ConfigCase(unittest.TestCase):
    def load(self, text):
        fd, path = tempfile.mkstemp()
        self.addCleanup(os.unlink, path)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return config.load(path)

    def test_old_conf_without_new_keys(self):
        cfg = self.load("[server]\nsite = X\nport = 8443\n[main]\nname = head\n[node:n01]\naddress = 192.0.2.11\n")
        self.assertEqual((cfg.contact, cfg.main.name, cfg.main.address), ("", "head", "127.0.0.1"))
        self.assertEqual(self.load("").contact, "")
        self.assertEqual(self.load("[main]\nname = head\naddress =\n").main.address, "127.0.0.1")

    def test_contact(self):
        for text in ("Helpdesk, +00 0000 (9-18h) #2; help@example.org", "전산실 내선 1234", "100% <b>", "x" * 200):
            self.assertEqual(self.load("[server]\ncontact =  %s \n" % text).contact, text)
        for text in ("x" * 201, "two\n  lines", "a\tb", "a\x1b[31m", "a\u202eb", "a\x00b"):
            with self.assertRaises(config.ConfigError) as e:
                self.load("[server]\ncontact = %s\n" % text)
            self.assertIn("contact", str(e.exception))

    def test_example_conf(self):
        """It loads, and so does every commented-out setting once it is switched on."""
        with open(os.path.join(ROOT, "deploy", "srvmon.conf.example"), encoding="utf-8") as f:
            text = f.read()
        cfg = self.load(text)
        self.assertEqual((cfg.contact, len(cfg.nodes)), ("", 1))
        cfg = self.load(re.sub(r"(?m)^#(?=[a-z_]+ =|\[)", "", text))
        self.assertEqual((cfg.contact, cfg.node("n01").address), ("", "192.0.2.11"))
        self.assertEqual([(c.name, c.host, c.port) for c in cfg.checks],
                         [("homepage", "www.example.org", 443), ("database", "192.0.2.20", 5432),
                          ("gateway", "192.0.2.1", None)])
        self.assertEqual((cfg.limit(cfg.node("n01"), "warn_temp"), cfg.limit(cfg.main, "warn_temp")), (75, 85))

    def bad(self, text, word):
        with self.assertRaises(config.ConfigError) as e:
            self.load(text)
        self.assertIn(word, str(e.exception))
        return str(e.exception)

    def test_new_sections_default_to_off(self):
        cfg = self.load("[monitor]\nwarn_cpu = 101\n")      # 1.1 allowed this; it switches a warning off
        self.assertEqual((cfg.totp, cfg.proxy_trusted, cfg.proxy_public_host, cfg.proxy_read_only, cfg.metrics_token,
                          cfg.checks, cfg.notify_smtp_host, cfg.notify_webhook_url, cfg.secrets),
                         ("off", [], [], True, "", [], "", "", []))

    def test_limits_per_node(self):
        cfg = self.load("[monitor]\nwarn_disk = 80\n[main]\nname = m\nwarn_disk = 70\n[node:a]\n[node:b]\ncrit_disk = 99\n")
        self.assertEqual([cfg.limit(n, "warn_disk") for n in cfg.nodes], [70, 80, 80])
        self.assertEqual([cfg.limit(n, "crit_disk") for n in cfg.nodes], [95, 95, 99])

    def test_proxy(self):
        cfg = self.load("[proxy]\ntrusted = 192.0.2.5, 2001:db8::/64 ::ffff:198.51.100.7\n"
                        "public_host = Mon.Example.org:443\nclient_ip_header = cf-connecting-ip\n")
        self.assertEqual([str(n) for n in cfg.proxy_trusted], ["192.0.2.5/32", "2001:db8::/64", "198.51.100.7/32"])
        self.assertEqual((cfg.proxy_public_host, cfg.proxy_client_ip_header), (["mon.example.org"], "CF-Connecting-IP"))
        for lines, word in (("trusted = 192.0.2.5", "belong together"), ("public_host = a.example", "belong together"),
                            ("trusted = 0.0.0.0/0\npublic_host = a", "too wide"), ("trusted = ::/0\npublic_host = a", "too wide"),
                            ("trusted = ::ffff:0:0/96\npublic_host = a", "too wide"),
                            ("trusted = 192.0.2.5/24\npublic_host = a", "not an IP"), ("trusted = proxy\npublic_host = a", "not an IP"),
                            ("trusted = 192.0.2.5\npublic_host = https://a", "only the name"),
                            ("trusted = 192.0.2.5\npublic_host = *.example.org", "only the name"),
                            ("client_ip_header = Forwarded", "one of")):
            self.bad("[proxy]\n" + lines + "\n", word)

    def test_notify(self):
        mail = "[notify]\nsmtp_host = mail.example.org\nmail_from = a@example.org\nmail_to = b@example.org c@example.org\n"
        self.assertEqual((self.load(mail).notify_smtp_port, self.load(mail + "smtp_security = TLS\n").notify_smtp_port),
                         (587, 465))
        for lines, word in (("smtp_host = x", "mail_from"), ("mail_to = b@example.org", "smtp_host"),
                            ("webhook_kind = slack\nwebhook_url = http://hooks.example.org/x", "https"),
                            ("webhook_url = https://u:p@example.org/", "https"), ("telegram_token = 1:a", "belong"),
                            ("link = javascript:alert(1)", "link"), ("link = https://x/<b>\x07", "link")):
            self.bad("[notify]\n" + lines + "\n", word)
        self.bad(mail + "smtp_user = u\nsmtp_password = p\nsmtp_security = none\n", "unencrypted")
        self.bad(mail.replace("c@example.org", "c@example.org>\x0b"), "plain addresses")

    def test_checks(self):
        cfg = self.load("[check:a]\nkind = tcp\ntarget = [2001:db8::1]:22\n[check:b]\nkind = http\n"
                        "target = http://h.example:8080/x?y=1\nexpect_status = 200, 300-302\n")
        self.assertEqual([(c.host, c.port) for c in cfg.checks], [("2001:db8::1", 22), ("h.example", 8080)])
        self.assertEqual(cfg.checks[1].expect_status, "200,300-302")
        for lines, word in (("kind = http", "target is missing"), ("target = x", "kind is missing"),
                            ("kind = http\ntarget = file:///etc/passwd", "web address"),
                            ("kind = http\ntarget = https://u:p@h/", "web address"),
                            ("kind = ping\ntarget = -f", "invalid host"), ("kind = ping\ntarget = a b", "invalid host"),
                            ("kind = tcp\ntarget = h:0", "host:port"), ("kind = tcp\ntarget = h", "host:port"),
                            ("kind = ping\ntarget = h\ninterval = 1", "interval"),
                            ("kind = http\ntarget = http://h/\nexpect_status = 400-200", "expect_status")):
            self.bad("[check:x]\n" + lines + "\n", word)

    def test_pam_service_cannot_skip_passwords(self):
        for name in ("su", "su-l", "runuser", "sudo", "other", "login", "", "srvmon/../su", "../srvmon", "srvmon.x", "srvmon\n x"):
            self.bad("[auth]\npam_service = %s\n" % name, "pam_service")
        for name in ("srvmon", "srvmon-ldap"):
            self.assertEqual(self.load("[auth]\npam_service = %s\n" % name).pam_service, name)

    def test_errors_never_quote_a_secret(self):
        for text in ("[metrics]\ntoken = hunter2\n", "[notify]\nwebhook_url = ftp://hunter2\n",
                     "[notify]\ntelegram_token = hunter2\ntelegram_chat = 5\n", "[notify]\nsmtp_port = hunter2\n",
                     "[notify]\nsmtp_security = hunter2\n", "[notify]\nsmtp_password hunter2\n",
                     "smtp_password = hunter2\n", "[proxy]\nread_only = hunter2\n"):
            self.assertNotIn("hunter2", self.bad(text, ""))


if __name__ == "__main__":
    unittest.main()
