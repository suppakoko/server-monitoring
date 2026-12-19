import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import auth, config, helper, totp  # noqa: E402

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"     # "12345678901234567890", RFC 6238 appendix B


class CodeCase(unittest.TestCase):
    def test_rfc_vectors(self):
        for when, code in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"), (1234567890, "005924"),
                           (2000000000, "279037"), (20000000000, "353130")):
            self.assertEqual(totp.code_at(RFC_SECRET, when // 30), code)
            self.assertEqual(totp.verify(RFC_SECRET, code, None, when), when // 30)

    def test_skew_and_format(self):
        code = totp.code_at(RFC_SECRET, 100)
        self.assertEqual([totp.verify(RFC_SECRET, code, None, 3000 + d) for d in (-31, -30, 0, 59, 60)],
                         [None, 100, 100, 100, None])
        self.assertEqual(totp.verify(RFC_SECRET, " %s %s " % (code[:3], code[3:]), None, 3000), 100)
        for bad in (None, "", "12345", "1234567", "abcdef", 123456, ["1"], "\u0661\u0662\u0663\u0664\u0665\u0666"):
            self.assertIsNone(totp.verify(RFC_SECRET, bad, None, 3000))

    def test_each_code_once_and_none_older(self):
        codes = {s: totp.code_at(RFC_SECRET, s) for s in (99, 100, 101)}
        self.assertIsNone(totp.verify(RFC_SECRET, codes[100], 100, 3000))
        self.assertIsNone(totp.verify(RFC_SECRET, codes[99], 100, 3000))
        self.assertEqual(totp.verify(RFC_SECRET, codes[101], 100, 3000), 101)
        # A clock that had been years ahead does not lock people out for years.
        self.assertEqual(totp.verify(RFC_SECRET, codes[100], 10 ** 7, 3000), 100)

    def test_secret_and_uri(self):
        a, b = totp.generate(), totp.generate()
        self.assertNotEqual(a, b)
        self.assertEqual(len(a), 32)
        self.assertEqual(totp.code_at(a.lower()[:16] + " " + a.lower()[16:], 5), totp.code_at(a, 5))
        self.assertEqual(totp.uri("ABC", "ann", "Lab: A&B/\u00fc"),
                         "otpauth://totp/Lab%20%20A%26B%2F%C3%BC:ann?secret=ABC&issuer=Lab%20%20A%26B%2F%C3%BC"
                         "&algorithm=SHA1&digits=6&period=30")
        for bad in ("", "AAAA", "not base32!"):
            self.assertRaises(totp.TotpError, totp.code_at, bad, 1)


class FileCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.secrets, self.state = os.path.join(self.dir, "totp"), os.path.join(self.dir, "state")

    def test_files(self):
        self.assertIsNone(totp.load_secret(self.secrets, "ann"))
        totp.save_secret(self.secrets, "ann", RFC_SECRET)
        path = os.path.join(self.secrets, "ann")
        self.assertEqual((os.stat(path).st_mode & 0o777, os.stat(self.secrets).st_mode & 0o777), (0o600, 0o700))
        self.assertEqual(totp.load_secret(self.secrets, "ann"), RFC_SECRET)
        os.chmod(path, 0o640)
        self.assertRaises(totp.TotpError, totp.load_secret, self.secrets, "ann")
        os.unlink(path)
        os.symlink("/etc/hostname", path)
        self.assertRaises(totp.TotpError, totp.load_secret, self.secrets, "ann")
        self.assertTrue(totp.remove_secret(self.secrets, "ann"))
        self.assertFalse(totp.remove_secret(self.secrets, "ann"))
        for name in ("../x", ".hidden", "a/b", "", "a\n"):
            self.assertRaises(totp.TotpError, totp.load_secret, self.secrets, name)

    def test_used_code_survives_a_restart(self):
        code = totp.code_at(RFC_SECRET, 100)
        self.assertTrue(totp.check_and_use(RFC_SECRET, code, self.state, "ann", 3000))
        self.assertFalse(totp.check_and_use(RFC_SECRET, code, self.state, "ann", 3000))
        self.assertTrue(totp.check_and_use(RFC_SECRET, code, self.state, "bob", 3000))

    def test_no_entry_if_use_cannot_be_recorded(self):
        open(self.state, "w").close()       # a file where the folder should be
        with self.assertRaises(totp.TotpError):
            totp.check_and_use(RFC_SECRET, totp.code_at(RFC_SECRET, 100), self.state, "ann", 3000)


class HelperCase(unittest.TestCase):
    """Policy in the helper, with a fake PAM and real files."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.cfg = config.Config()
        self.cfg.service_user = "root"
        self.cfg.totp = "external"
        self.cfg.totp_dir, self.cfg.helper_state = self.dir + "/totp", self.dir + "/state"
        totp.save_secret(self.cfg.totp_dir, "ann", RFC_SECRET)
        self.make()
        log = helper.log
        helper.log = lambda text: self.logged.append(text)
        self.addCleanup(setattr, helper, "log", log)
        self.logged = []
        clock = mock.patch.object(totp.time, "time", return_value=30010.0)      # in the middle of step 1000
        clock.start()
        self.addCleanup(clock.stop)

    def make(self):
        self.helper = helper.Helper(self.cfg, lambda s, u, p: {
            "ok": p == "good", "user": u, "uid": 1000, "groups": [u], "known": True, "stage": "x", "code": 7})
        self.helper.deny_seconds = 0

    def ask(self, user="ann", password="good", **more):
        reply = self.helper.handle(dict({"op": "auth", "user": user, "password": password}, **more))
        return "ok" if reply["ok"] else reply["error"]

    @staticmethod
    def code(offset=0):
        return totp.code_at(RFC_SECRET, 1000 + offset)

    def test_external(self):
        self.assertEqual(self.ask(), "ok")
        self.assertEqual(self.ask(external=True), "otp_required")
        self.assertEqual(self.ask(external=True, otp=""), "otp_required")
        self.assertEqual(self.ask(external=True, otp="000000"), "denied")
        self.assertEqual(self.ask(external=True, otp=self.code(), password="bad"), "denied")
        self.assertEqual(self.ask(external=True, password="bad"), "denied")     # no hint before the password is right
        self.assertEqual(self.ask("bob", external=True), "otp_not_set_up")
        self.assertEqual(self.ask("bob", external=True, password="bad"), "denied")
        self.assertEqual(self.ask(external=True, otp=self.code()), "ok")
        self.assertEqual(self.ask(external=True, otp=self.code()), "denied")
        self.make()                                                             # restart
        self.assertEqual(self.ask(external=True, otp=self.code()), "denied")
        self.assertFalse([t for t in self.logged if RFC_SECRET in t or self.code() in t])

    def test_always_does_not_believe_the_web_process(self):
        self.cfg.totp = "always"
        for claim in ({}, {"external": False, "require_otp": False}, {"known": True}):
            self.assertEqual(self.ask(**claim), "otp_required")

    def test_stricter_side_counts_during_a_reload(self):
        self.cfg.totp = "off"
        self.assertEqual(self.ask(external=True), "ok")
        self.assertEqual(self.ask(require_otp=True), "otp_required")

    def test_guessing_codes_with_the_right_password(self):
        answers = [self.ask(external=True, otp="%06d" % i) for i in range(helper.OTP_FREE + 3)]
        self.assertEqual(answers, ["denied"] * helper.OTP_FREE + ["throttled"] * 3)
        self.assertEqual(self.ask(external=True, otp=self.code()), "throttled")
        self.assertEqual(self.ask(external=True, otp=self.code(), known=True), "ok")    # the owner, from a known place
        self.assertTrue([t for t in self.logged if "may know this password" in t])

    def test_password_day(self):
        path = os.path.join(self.dir, "shadow")
        with open(path, "w") as f:
            f.write("root:x:1:0\nannie:x:5:0\nann:$6$hash:20000:0:99999:7:::\nldap:x::0\nbob:x\n")
        with mock.patch.object(helper, "SHADOW", path):
            days = [self.helper.handle({"op": "password_day", "user": u}).get("day") for u in ("ann", "ldap", "bob", "nobody")]
            self.assertEqual(days, [20000, None, None, None])
            for bad in ("a:b", "", None, "../x", ["ann"]):
                self.assertEqual(self.helper.handle({"op": "password_day", "user": bad})["error"], "bad_request")
            for _ in range(3):
                reply = self.helper.handle({"op": "auth", "user": "ann", "password": "good", "external": True, "otp": "1"})
            self.assertEqual((reply["user"], reply["password_day"]), ("ann", 20000))
            self.assertNotIn("hash", repr(reply))
        with mock.patch.object(helper, "SHADOW", "/nonexistent"):
            self.assertIsNone(helper.password_day("ann"))

    def test_codes_cannot_be_guessed_for_a_year(self):
        """A stolen password, from outside, trying whenever allowed."""
        clock = [0.0]
        pauses = helper.Pauses(lambda: clock[0])
        for outside, most in ((True, 450), (False, 9000)):
            clock[0], tries = 0.0, 0
            while clock[0] < 365 * 86400:
                wait = pauses.begin(outside, helper.OTP_PAUSE[outside])
                tries += not wait
                clock[0] += wait
            self.assertLess(tries, most)            # times 3 valid codes in a million
        pauses.good(True)
        self.assertEqual(pauses.begin(True, 60), 0)

    def test_outside_guesses_never_pause_inside(self):
        self.cfg.totp = "always"
        for i in range(helper.OTP_FREE + 2):
            self.ask(external=True, otp="%06d" % i)
        self.assertEqual(self.ask(external=True, otp=self.code()), "throttled")
        self.assertEqual(self.ask(otp=self.code()), "ok")

    def test_alarm_after_several_wrong_codes(self):
        def wrong():
            return self.helper.handle({"op": "auth", "user": "ann", "password": "good", "external": True, "otp": "1"})
        self.assertEqual([wrong()["alarm"] for _ in range(4)], [False, False, True, True])
        self.assertNotIn("wrong_code", self.helper.handle({"op": "auth", "user": "ann", "password": "bad", "external": True}))

    def test_same_code_at_the_same_time(self):
        answers, code = [], self.code()
        threads = [threading.Thread(target=lambda: answers.append(self.ask(external=True, otp=code))) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(answers.count("ok"), 1)

    def test_broken_files_refuse_everybody_but_say_so(self):
        os.chmod(self.cfg.totp_dir + "/ann", 0o644)
        self.assertEqual(self.ask(external=True, otp=self.code()), "unavailable")

    def test_setup_is_not_an_op(self):
        for op in ("totp", "totp_set", "totp_setup"):
            self.assertEqual(self.helper.handle({"op": op, "user": "ann"})["error"], "bad_request")

    def test_client_side(self):
        replies = {}
        real = auth.helper_request
        self.addCleanup(setattr, auth, "helper_request", real)

        def fake(cfg, request, timeout=0):
            replies.update(request)
            return {"ok": False, "error": "otp_required"}
        auth.helper_request = fake
        with self.assertRaises(auth.OtpNeeded):
            auth.authenticate(self.cfg, "ann", "p", False, otp=["x"], external=True)
        self.assertEqual((replies["otp"], replies["external"], replies["require_otp"]), (None, True, True))


if __name__ == "__main__":
    unittest.main()
