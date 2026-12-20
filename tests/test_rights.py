"""People who lose their rights while they are signed in."""
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_auth  # noqa: E402
from srvmon import auth, config, helper, rights  # noqa: E402


class RightsCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.cfg = config.Config()
        self.cfg.admin_groups = ["wheel"]
        self.sessions = auth.SessionStore(60)
        self.told = []
        self.r = rights.Rights(self.sessions, threading.RLock(), lambda: self.cfg, lambda *a: self.told.append(a),
                               clock=lambda: self.now)
        self.addCleanup(self.r.stop)
        self.found = {"user": "boss", "uid": 1000, "groups": ["boss", "wheel"]}
        self.open, self.known_groups, self.passwd = True, {"boss", "wheel"}, True
        self.r.find = lambda name: self.found
        self.r.open = lambda cfg, name: self.open
        self.r.local = lambda name: self.passwd
        self.r.group_exists = lambda name: name in self.known_groups
        self.s = self.sign_in()

    def sign_in(self):
        s = self.sessions.create("boss", True, uid=1000, groups=["boss", "wheel"])
        self.r.signed_in("boss")
        return s

    def check(self, later=61):
        self.now += later
        self.r.tick()
        self.r.refresh("boss", wait=5)
        return self.sessions.peek(self.s.sid) is not None, self.s.admin

    def test_nothing_changed(self):
        for _ in range(30):
            self.assertEqual(self.check(), (True, True))
        self.assertEqual(self.told, [])

    def test_group_lost(self):
        self.found["groups"] = ["boss"]
        self.assertEqual(self.check(), (True, False))
        self.found["groups"] = ["boss", "wheel"]
        self.assertEqual(self.check(), (True, False))           # more rights only with the next sign-in
        self.assertEqual(len(self.told), 1)
        self.cfg.allow_groups = ["wheel"]
        self.found["groups"] = ["boss"]
        self.assertEqual(self.check()[0], False)

    def test_closed_account(self):
        self.open = False
        self.assertFalse(self.check()[0])
        self.assertEqual(self.told, [("boss", "signed out: the account is locked or expired")])

    def test_deleted_account(self):
        self.found, self.passwd = None, False
        self.assertFalse(self.check()[0])

    def test_name_given_to_somebody_else(self):
        self.found["uid"] = 1001
        self.assertFalse(self.check()[0])

    def test_outage_of_the_directory(self):
        """The group comes from LDAP and is unknown for a while: the last answer counts, for a limited time."""
        self.found["groups"], self.known_groups = ["boss"], {"boss"}
        for _ in range(14):
            self.assertEqual(self.check(), (True, True))
        self.found["groups"], self.known_groups = ["boss", "wheel"], {"boss", "wheel"}
        self.assertEqual(self.check(), (True, True))
        self.found["groups"], self.known_groups = ["boss"], {"boss"}
        for _ in range(14):
            self.assertEqual(self.check(), (True, True))
        self.check()
        self.assertEqual(self.check(), (True, False))

    def test_directory_does_not_know_the_user(self):
        self.r._people.clear()
        self.passwd = False                 # not a local account
        self.r.signed_in("boss")
        self.found = None
        for _ in range(14):
            self.assertEqual(self.check(), (True, True))
        self.check(), self.check(), self.check()
        self.assertFalse(self.check()[0])

    def test_helper_does_not_answer(self):
        self.open = None
        for _ in range(14):
            self.assertEqual(self.check(), (True, True))
        self.check()
        self.assertEqual(self.check(), (True, False))           # still may look: that needs no confirmation

    def test_lookup_that_hangs(self):
        go = threading.Event()
        self.addCleanup(go.set)
        self.r.find = lambda name: go.wait(60) and self.found
        start = time.monotonic()
        self.r.refresh("boss", wait=0.2)
        self.now += 800
        self.r.tick()
        self.assertTrue(self.s.admin)
        self.now += 200
        self.r.tick()
        self.assertFalse(self.s.admin)
        self.assertLess(time.monotonic() - start, 3)

    def test_people_are_forgotten(self):
        self.sessions.drop(self.s.sid)
        self.r.tick()
        self.assertEqual(self.r._people, {})


class AccountRequest(test_auth.HelperCase):
    """What the helper tells about accounts."""

    def setUp(self):
        super(AccountRequest, self).setUp()
        self.shadow = os.path.join(self.dir, "shadow")
        patch = mock.patch.object(helper, "SHADOW", self.shadow)
        patch.start()
        self.addCleanup(patch.stop)
        self.pam = os.path.join(self.dir, "pam.d")
        os.mkdir(self.pam)
        patch = mock.patch.object(helper, "PAM_FOLDER", self.pam)
        patch.start()
        self.addCleanup(patch.stop)
        self.entry("$6$x")
        self.service("account required pam_unix.so\n")

    def entry(self, password, rest="20000:0:99999:7:::", user="boss"):
        with open(self.shadow, "w") as f:
            f.write("root:*:1::::::\nbossy:!x:1::::::\n%s:%s:%s\n" % (user, password, rest))

    def service(self, text, name="srvmon"):
        with open(os.path.join(self.pam, name), "w") as f:
            f.write(text)

    def sign_in(self):
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss")["ok"])

    def test_only_who_signed_in(self):
        answers = {json.dumps(self.ask(op="account", user=u)) for u in ("boss", "root", "bossy", "no-such-user")}
        self.assertEqual(len(answers), 1)
        self.assertIn("not_signed_in", answers.pop())
        self.ask(op="auth", user="boss", password="bad")
        self.assertEqual(self.ask(op="account", user="boss")["error"], "not_signed_in")
        self.sign_in()
        self.assertEqual(self.ask(op="account", user="boss"), {"ok": True, "open": True})
        for bad in (None, 5, "-x", "a\n", "a/b"):
            self.assertEqual(self.ask(op="account", user=bad)["error"], "bad_request")
        self.assertEqual(helper.Helper(self.cfg, test_auth.fake_pam).seen["boss"][1], False)     # after a restart
        self.assertEqual(os.stat(os.path.join(self.dir, "signed-in.json")).st_mode & 0o777, 0o600)
        self.helper.seen["boss"][0] -= 13 * 3600
        self.assertEqual(self.ask(op="account", user="boss")["error"], "not_signed_in")

    def test_local_accounts(self):
        self.sign_in()
        today = int(time.time() // 86400)
        for password, rest, is_open in (
                ("!$6$x", "20000:0:99999:7:::", False), ("!!", "20000:0:99999:7:::", False), ("*", "20000::::::", False),
                ("$6$x", "20000:0:99999:7::%d:" % today, False), ("$6$x", "20000:0:99999:7::%d:" % (today + 1), True),
                ("$6$x", "0:0:99999:7:::", False), ("$6$x", "%d:0:5:7:::" % (today - 6), False),
                ("$6$x", "%d:0:5:7:::" % (today - 5), True), ("$6$x", "::::::", True), ("$6$x", "x:y:-1:::-1:", True)):
            self.entry(password, rest)
            self.assertEqual(self.ask(op="account", user="boss"), {"ok": True, "open": is_open}, (password, rest))
        os.unlink(self.shadow)
        self.assertEqual(self.ask(op="account", user="boss")["error"], "unavailable")

    def test_local_account_with_a_password_elsewhere(self):
        """Kerberos: locked in /etc/shadow from the start, and still the person could sign in."""
        self.entry("!!")
        self.sign_in()
        self.assertTrue(self.ask(op="account", user="boss")["open"])
        self.entry("!!", "20000:0:99999:7::1:")
        self.assertFalse(self.ask(op="account", user="boss")["open"])

    def test_accounts_from_ldap(self):
        self.entry("x", user="other")
        self.sign_in()
        calls = []
        for res, want in (({"ok": True}, True), ({"ok": False, "stage": "account", "code": 13}, False),
                          ({"ok": False, "stage": "account", "code": 9}, None), ({"ok": False, "stage": "nss", "code": 0}, None)):
            self.helper.authenticator = lambda service, user, password: calls.append(password) or res
            self.assertEqual(self.ask(op="account", user="boss").get("open"), want)
        self.assertEqual(calls, [None] * 4)
        # Asking would set the count of failed sign-ins back to zero there, every minute.
        self.helper.authenticator = None
        self.service("auth include password-auth\naccount include password-auth\n")
        self.service("account required pam_faillock.so\n", "password-auth")
        self.assertEqual(self.ask(op="account", user="boss"), {"ok": True, "open": True})

    def test_counts_failures(self):
        self.assertFalse(helper.counts_failures("srvmon"))
        self.service("@include common\n")
        self.assertTrue(helper.counts_failures("srvmon"))               # no such file: cannot be told
        self.service("# pam_faillock.so\naccount include srvmon\n", "common")
        self.assertFalse(helper.counts_failures("srvmon"))              # a circle
        self.service("account [success=1 default=ignore] \\\n /usr/lib/security/pam_tally2.so\n", "common")
        self.assertTrue(helper.counts_failures("srvmon"))


for name in dir(test_auth.HelperCase):
    if name.startswith("test_") and name not in AccountRequest.__dict__:
        setattr(AccountRequest, name, None)

if __name__ == "__main__":
    unittest.main()
