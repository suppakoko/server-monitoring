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


if __name__ == "__main__":
    unittest.main()
