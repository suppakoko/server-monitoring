import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import audit, auth, config, helper  # noqa: E402


def make_cfg(folder):
    cfg = config.Config()
    cfg.data_dir = folder
    cfg.helper_state = folder
    cfg.helper_socket = os.path.join(folder, "run", "helper.sock")
    cfg.service_user = "root"           # exists everywhere; our own uid is allowed as well
    cfg.nodes = [config.Node("main", role="main", address="127.0.0.1")]
    return cfg


def fake_pam(service, user, password):
    if user == "slow":
        time.sleep(1.5)
    if user == "hang":
        raise helper.AuthUnavailable("no answer")
    if password != "good-" + user:
        return {"ok": False, "stage": "authenticate", "code": 7, "known": True}
    uid, groups = {"root": (0, ["root"]), "toor": (0, ["root"]), "boss": (1001, ["boss", "wheel"])}.get(
        user, (1002, [user, "users"]))
    return {"ok": True, "user": user, "uid": uid, "groups": groups, "known": True}


class HelperCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.cfg = make_cfg(self.dir)
        self.power_calls = []
        self.helper = helper.Helper(self.cfg, fake_pam,
                                    lambda a: (self.power_calls.append(a) or True, a + " accepted"))
        self.helper.deny_seconds = 0
        self.helper.bind()
        thread = threading.Thread(target=self.helper.serve)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.helper.stop)

    def ask(self, **req):
        return auth.helper_request(self.cfg, req, timeout=10)

    def try_to_ask(self, **req):
        try:
            self.ask(**req)
        except auth.HelperError:
            pass

    def raw(self, data):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        s.connect(self.cfg.helper_socket)
        with s:
            try:
                s.sendall(data)
                return s.recv(65536)
            except OSError:
                return b""

    def test_socket_mode_and_second_instance(self):
        self.assertEqual(os.stat(self.cfg.helper_socket).st_mode & 0o777, 0o660)
        with self.assertRaises(OSError):
            helper.Helper(self.cfg, fake_pam).bind()

    def test_auth(self):
        boss = auth.authenticate(self.cfg, "boss", "good-boss")
        self.assertTrue(boss.admin)
        self.assertFalse(auth.authenticate(self.cfg, "ann", "good-ann").admin)
        self.assertIsNone(auth.authenticate(self.cfg, "ann", "bad"))

    def test_root_refused_by_uid_not_by_name(self):
        for name in ("root", "toor"):
            self.assertFalse(self.ask(op="auth", user=name, password="good-" + name)["ok"])
        self.cfg.allow_root = True
        self.assertTrue(auth.authenticate(self.cfg, "root", "good-root").admin)

    def test_allow_groups_enforced_in_helper(self):
        self.cfg.allow_groups = ["wheel"]
        self.assertFalse(self.ask(op="auth", user="ann", password="good-ann")["ok"])
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss")["ok"])

    def test_every_refusal_takes_the_same_time(self):
        self.helper.deny_seconds = 0.6
        self.cfg.allow_groups = ["wheel"]
        for user, password in (("ann", "bad"), ("ann", "good-ann"), ("toor", "good-toor"), ("root", "x"), ("-", "x")):
            t = time.time()
            self.assertFalse(self.ask(op="auth", user=user, password=password)["ok"])
            self.assertTrue(0.55 < time.time() - t < 1.2, user)

    def test_distributed_guessing_does_not_starve_good_users(self):
        """300 failures spread over many names used to empty one shared budget for everybody."""
        threads = [threading.Thread(target=lambda k: [self.ask(op="auth", user="u%d" % (k * 25 + i), password="bad")
                                                      for i in range(25)], args=(k,)) for k in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss")["ok"])           # never seen before
        self.assertTrue(self.ask(op="auth", user="ann", password="good-ann", known=True)["ok"])

    def test_known_users_have_their_own_lane(self):
        """Strangers fill their lane with slow refusals; known users and kill/ping do not wait."""
        self.helper.deny_seconds = 3
        flood = [threading.Thread(target=self.try_to_ask, kwargs={"op": "auth", "user": "boss", "password": "bad"})
                 for _ in range(40)]
        for t in flood:
            t.start()
        time.sleep(0.5)
        t0 = time.time()
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss", known=True)["ok"])
        self.assertTrue(self.ask(op="ping")["ok"])
        self.assertLess(time.time() - t0, 1)
        for t in flood:
            t.join()

    def test_guess_rate_is_bounded_even_with_a_lying_web_process(self):
        self.helper.deny_seconds = 0.5
        self.helper.lanes = {(False, False): helper.Lane(2, 50), (False, True): helper.Lane(1, 50)}
        t0 = time.time()
        threads = [threading.Thread(target=self.ask, kwargs={"op": "auth", "user": "u%d" % i, "password": "bad",
                                                             "known": i % 3 == 0}) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertGreater(time.time() - t0, 1.9)           # 4 rounds of 3 guesses
        self.helper.user_budget = helper.Budget(3, 600)
        self.helper.deny_seconds = 0
        errors = [self.ask(op="auth", user="ann", password="bad", known=True)["error"] for _ in range(4)]
        self.assertEqual(errors, ["denied"] * 3 + ["throttled"])

    def test_outside_flood_does_not_touch_inside(self):
        """Not the slots, and not the budget of the account under attack."""
        self.helper.deny_seconds = 3
        self.helper.user_budget = helper.Budget(3, 600)
        flood = [threading.Thread(target=self.try_to_ask, kwargs={"op": "auth", "user": "boss", "password": "bad", "external": True,
                                                           "known": i % 2 == 0}) for i in range(40)]
        for t in flood:
            t.start()
        time.sleep(0.5)
        t0 = time.time()
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss")["ok"])
        self.assertLess(time.time() - t0, 1)
        for t in flood:
            t.join()
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss")["ok"])

    def test_all_lanes_leave_room_for_other_requests(self):
        self.assertLessEqual(sum(a + b for a, b in helper.LANES.values()), helper.MAX_CONNECTIONS - 8)

    def test_outage_does_not_use_up_the_budget(self):
        self.helper.user_budget = helper.Budget(2, 600)
        for _ in range(5):
            self.assertEqual(self.ask(op="auth", user="hang", password="x")["error"], "unavailable")

    def test_hostile_auth_values(self):
        for user, password in (("-x", "p"), ("a b", "p"), ("ann\n", "good-ann"), ("", "p"), ("ann", ""),
                               ("ann", "a\0b"), ("ann", "x" * 2000), ("ann", "\ud800"), (["ann"], "p"),
                               ("ann", None), ("a" * 40, "p")):
            reply = self.ask(op="auth", user=user, password=password)
            self.assertEqual((reply["ok"], reply["error"]), (False, "denied"), (user, password))

    def test_outage_is_not_a_wrong_password(self):
        with self.assertRaises(auth.HelperError):
            auth.authenticate(self.cfg, "hang", "x")
        self.cfg.helper_socket += ".none"
        with self.assertRaises(auth.HelperError):
            auth.authenticate(self.cfg, "ann", "x")

    def test_slow_client_and_slow_pam_do_not_block_others(self):
        silent = socket.socket(socket.AF_UNIX)
        silent.connect(self.cfg.helper_socket)
        slow = threading.Thread(target=self.ask, kwargs={"op": "auth", "user": "slow", "password": "x"})
        slow.start()
        t = time.time()
        self.assertTrue(self.ask(op="ping")["ok"])
        self.assertLess(time.time() - t, 1)
        slow.join()
        silent.close()

    def test_malformed_requests(self):
        for data in (b"{\n", b"[]\n", b"null\n", b"\xff\n", b"[" * 5000 + b"\n", b'{"op":"exec","cmd":"id"}\n'):
            self.assertEqual(json.loads(self.raw(data).decode())["error"], "bad_request", data[:20])
        self.assertEqual(self.raw(b"x" * 20000 + b"\n"), b"")       # too large: dropped
        self.assertTrue(self.ask(op="ping")["ok"])

    def test_foreign_uid_refused(self):
        self.helper.allowed_uids = {0}
        if os.geteuid() != 0:
            self.assertEqual(self.raw(b'{"op":"ping"}\n'), b"")

    def test_main_power_needs_permission_from_conf(self):
        self.assertEqual(self.ask(op="action", action="reboot")["error"], "forbidden")
        self.assertEqual(self.power_calls, [])
        self.cfg.allow_main_power = True
        for bad in ("halt", "reboot; id", None, ["reboot"]):
            self.assertEqual(self.ask(op="action", action=bad)["error"], "bad_request")
        self.assertTrue(self.ask(op="action", action="reboot")["ok"])
        self.assertEqual(self.power_calls, ["reboot"])

    def test_kill(self):
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        start = helper.start_ticks(child.pid)
        self.assertFalse(self.ask(op="kill", pid=child.pid, start=start + 1, signal="TERM")["ok"])
        self.assertIsNone(child.poll())
        for req in ({"pid": 0}, {"pid": -1}, {"pid": True}, {"pid": "5"}, {"signal": "HUP"}, {"signal": 9},
                    {"start": None}, {"start": -1}):
            args = dict({"pid": child.pid, "start": start, "signal": "TERM"}, **req)
            self.assertEqual(self.ask(op="kill", **args)["error"], "bad_request", req)
        self.assertFalse(self.ask(op="kill", pid=1, start=helper.start_ticks(1), signal="KILL")["ok"])
        self.assertTrue(self.ask(op="kill", pid=child.pid, start=start, signal="TERM")["ok"])
        self.assertEqual(child.wait(5), -signal.SIGTERM)

    def test_helper_limit_slows_guessing(self):
        self.helper.user_budget = helper.Budget(3, 600)
        replies = [self.ask(op="auth", user="ann", password="bad")["error"] for _ in range(5)]
        self.assertEqual(replies, ["denied"] * 3 + ["throttled"] * 2)
        self.assertTrue(self.ask(op="auth", user="boss", password="good-boss")["ok"])


class PamCase(unittest.TestCase):
    """Real libpam, with an account that does not exist. Never with a real account."""

    def test_unknown_user_refused(self):
        res = helper.pam_authenticate("login", "srvmon-no-such-user", "wrong")
        self.assertFalse(res["ok"])
        self.assertFalse(res["known"])

    def test_account_lookup(self):
        self.assertEqual(helper.account("root")["uid"], 0)
        self.assertIn("root", helper.account("root")["groups"])
        self.assertIsNone(helper.account("srvmon-no-such-user"))

    def test_stuck_child_is_killed(self):
        old = sys.executable
        self.addCleanup(setattr, sys, "executable", old)
        fd, path = tempfile.mkstemp()
        os.write(fd, b"#!/bin/sh\nsleep 30\n")
        os.close(fd)
        os.chmod(path, 0o700)
        self.addCleanup(os.unlink, path)
        sys.executable = path
        t = time.time()
        with self.assertRaises(helper.AuthUnavailable):
            helper.pam_authenticate("login", "x", "y", timeout=0.5)
        self.assertLess(time.time() - t, 5)


class ThrottleCase(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.t = auth.Throttle(5, 10, clock=lambda: self.now)

    def attempts(self, user, ip, n):
        return [self.t.begin(user, ip) for _ in range(n)]

    def test_pair_lockout_expires(self):
        self.assertEqual(self.attempts("ann", "192.0.2.1", 5), [0] * 5)
        self.assertGreater(self.t.begin("ann", "192.0.2.1"), 0)
        self.assertEqual(self.t.begin("bob", "192.0.2.1"), 0)
        self.now = 601
        self.assertEqual(self.t.begin("ann", "192.0.2.1"), 0)

    def test_one_address_many_names(self):
        waits = [self.t.begin("u%d" % i, "192.0.2.1") for i in range(21)]
        self.assertEqual(waits[:20], [0] * 20)
        self.assertGreater(waits[20], 0)

    def test_stranger_cannot_lock_out_admin(self):
        self.t.begin("boss", "192.0.2.9")
        self.t.success("boss", "192.0.2.9")
        for i in range(60):
            self.t.begin("boss", "198.51.100.%d" % i)
        self.assertGreater(self.t.begin("boss", "198.51.100.200"), 0)     # spread-out guessing stops
        self.assertEqual(self.t.begin("boss", "192.0.2.9"), 0)            # the administrator gets in

    def test_known_user_survives_neighbours_failures(self):
        self.t.begin("boss", "192.0.2.1")
        self.t.success("boss", "192.0.2.1")
        for i in range(30):                         # same address: office NAT or a reverse proxy
            self.t.begin("u%d" % i, "192.0.2.1")
        self.assertEqual(self.attempts("boss", "192.0.2.1", 5), [0] * 5)
        self.assertGreater(self.t.begin("boss", "192.0.2.1"), 0)

    def test_own_success_does_not_reset_address(self):
        for i in range(19):
            self.t.begin("u%d" % i, "192.0.2.1")
        self.t.begin("me", "192.0.2.1")
        self.t.success("me", "192.0.2.1")
        self.assertEqual(self.t.begin("v", "192.0.2.1"), 0)
        self.assertGreater(self.t.begin("w", "192.0.2.1"), 0)

    def test_outside_attack_does_not_block_inside(self):
        for i in range(60):
            self.t.begin("alice", "203.0.113.%d" % i, external=True)
        self.assertGreater(self.t.begin("alice", "203.0.113.200", external=True), 0)
        self.assertEqual(self.t.begin("alice", "192.0.2.1"), 0)
        for i in range(6):                              # not even if the address is the same on both sides
            self.t.begin("bob", "192.0.2.2", external=True)
        self.assertEqual(self.t.begin("bob", "192.0.2.2"), 0)

    def test_many_networks_of_one_ipv6_customer(self):
        waits = [self.t.begin("u%d" % i, "2001:db8:1:%x::1" % i) for i in range(81)]
        self.assertEqual((waits[:80], waits[80] > 0), ([0] * 80, True))
        self.assertEqual(self.t.begin("x", "2001:db8:2::1"), 0)

    def test_logins_in_two_steps_are_no_failures(self):
        for i in range(50):
            user = "u%d" % i
            self.assertEqual((self.t.begin(user, "192.0.2.1"), self.t.begin(user, "192.0.2.1")), (0, 0), user)
            self.t.success(user, "192.0.2.1")
        self.assertEqual(self.t._fail, {})
        self.t.begin("bad", "192.0.2.1")
        self.t.begin("me", "192.0.2.1")
        self.t.success("me", "192.0.2.1")
        self.assertEqual(len(self.t._fail[("ip", False, "192.0.2.1")]), 1)      # others' failures stay

    def test_known_addresses_survive_a_restart(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        path = os.path.join(folder, "known")
        auth.Throttle(5, 10, path=path).success("boss", "198.51.100.9", external=True)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        t = auth.Throttle(5, 10, path=path)
        for i in range(60):
            t.begin("boss", "203.0.113.%d" % i, external=True)
        self.assertEqual(t.begin("boss", "198.51.100.9", external=True), 0)
        self.assertFalse(t.known("boss", "198.51.100.9"))                       # inside is another matter
        with mock.patch.object(auth, "MAX_KNOWN", 10):
            for i in range(30):
                t.success("u%d" % i, "192.0.2.1")
            self.assertLessEqual(len(auth.Throttle(5, 10, path=path)._known), 10)
        for text in ("", "{}", "[1]", '[[true,"a"]]', "\x00", '[[true,"a","b",null]]'):
            with open(path, "w") as f:
                f.write(text)
            self.assertFalse(auth.Throttle(5, 10, path=path).known("a", "b", True))
        with open(path, "w") as f:
            json.dump([[True, "boss", "198.51.100.9", time.time() - 200 * 86400]], f)
        self.assertEqual(len(auth.Throttle(5, 10, path=path)._known), 0)
        auth.Throttle(5, 10, path=folder + "/no/such/place").success("a", "192.0.2.1")      # no error

    def test_cancel(self):
        for _ in range(20):
            self.assertEqual(self.t.begin("ann", "192.0.2.1"), 0)
            self.t.cancel("ann", "192.0.2.1")

    def test_ipv6_64_is_one_source(self):
        self.assertEqual(auth.ip_key("2001:db8::1"), auth.ip_key("2001:db8::ffff:2"))
        self.assertNotEqual(auth.ip_key("2001:db8::1"), auth.ip_key("2001:db8:0:1::1"))
        self.assertEqual(auth.ip_key("::ffff:192.0.2.1"), "192.0.2.1")

    def test_memory_is_bounded(self):
        t = auth.Throttle(5, 10, max_keys=50)
        for i in range(500):
            t.begin("x" * 100000 + str(i), "203.0.113.%d" % i)
            t.success("y%d" % i, "203.0.113.%d" % i)
        self.assertLessEqual(len(t._fail), 50)
        self.assertLessEqual(len(t._known), 50)
        self.assertLessEqual(max(len(str(k)) for k in t._fail), 200)
        b = helper.Budget(2, 10, max_keys=50)
        for i in range(500):
            b.take(str(i))
        self.assertLessEqual(len(b._keys), 50)


class PasswordWarningCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.path = os.path.join(folder, "w.json")
        self.day = 20000
        self.now = 20000 * 86400 + 40000.0
        clock = mock.patch.object(auth.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.w = self.make()

    def make(self):
        return auth.PasswordWarnings(self.path, lambda user: self.day)

    def test_until_the_password_is_changed(self):
        self.day = 19000
        self.assertIsNone(self.w.get("ann"))
        self.w.add("ann", 19000)
        self.assertEqual(self.w.get("ann"), int(self.now))
        self.day = 20000                                    # changed a moment later on the day of the finding
        self.assertIsNone(self.w.get("ann"))
        self.day = 19000
        self.assertIsNone(self.make().get("ann"))           # and it stays over

    def test_same_day_change_before_the_finding_does_not_count(self):
        self.w.add("ann", 20000)                            # changed this morning, found this afternoon
        self.assertIsNotNone(self.w.get("ann"))
        self.day = 20001
        self.assertIsNone(self.w.get("ann"))

    def test_expired_by_chage_is_not_a_change(self):
        self.w.add("ann", 19000)
        for self.day in (0, 18000, None):                   # "must change at next login", clock mistakes, helper down
            self.assertIsNotNone(self.w.get("ann"))

    def test_thirty_days_restart_and_latest(self):
        first = self.now
        self.assertTrue(self.w.add("ldap", None))
        self.now += 3600
        self.assertFalse(self.w.add("ldap", None))          # no second message today ...
        self.assertEqual(self.w.get("ldap"), int(first + 3600))     # ... but the latest finding counts
        self.w = self.make()
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertFalse(self.w.add("ldap", None))
        self.now += 30 * 86400 - 1
        self.assertIsNotNone(self.w.get("ldap"))
        self.now += 1
        self.assertIsNone(self.w.get("ldap"))

    def test_bounded_and_tolerant(self):
        with mock.patch.object(auth.PasswordWarnings, "MOST", 5):
            for i in range(20):
                self.now += 1
                self.w.add("u%d" % i, None)
            self.assertEqual(sorted(self.w._items), ["u15", "u16", "u17", "u18", "u19"])
        for text in ("", "[]", '{"a": 1}', '{"a": [1]}', '{"a": ["x", 1, 2]}'):
            with open(self.path, "w") as f:
                f.write(text)
            self.assertIsNone(self.make().get("a"))


class SessionCase(unittest.TestCase):
    def test_lifecycle(self):
        now = [0.0]
        store = auth.SessionStore(60, per_user=3, total=5, clock=lambda: now[0])
        a = store.create("ann", False)
        self.assertGreaterEqual(len(a.sid), 43)         # 256 bits
        self.assertTrue(a.csrf_ok(a.csrf))
        for bad in (None, "", "x", a.csrf + "x", "\xff"):
            self.assertFalse(a.csrf_ok(bad))
        for _ in range(13):                              # polled all the time, still ends
            now[0] += 3000
            store.get(a.sid)
        now[0] = 12 * 3600 + 1
        self.assertIsNone(store.get(a.sid))
        b = store.create("ann", False)
        now[0] += 3601
        self.assertIsNone(store.get(b.sid))
        for i in range(10):
            store.create("u%d" % (i % 2), False)
        self.assertLessEqual(len(store._items), 5)


class AuditCase(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config()
        self.cfg.data_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cfg.data_dir)

    def test_order_injection_mode(self):
        for i in range(250):
            audit.log(self.cfg, "ann", "192.0.2.1", "login", "n%d" % i, "bad\n{\"user\":\"root\"}" + "x" * 9999)
        got = audit.read(self.cfg, 200)
        self.assertEqual(len(got), 200)
        self.assertEqual(got[0]["target"], "n249")
        self.assertNotIn("\n", got[0]["result"])
        self.assertEqual(os.stat(os.path.join(self.cfg.data_dir, "audit.log")).st_mode & 0o777, 0o600)

    def test_rotation_keeps_history_readable(self):
        old, audit.MAX_BYTES = audit.MAX_BYTES, 2000
        self.addCleanup(setattr, audit, "MAX_BYTES", old)
        for i in range(200):
            audit.log(self.cfg, "ann", "", "login", str(i), "ok")
        self.assertLessEqual(len(os.listdir(self.cfg.data_dir)), audit.KEEP + 1)
        self.assertEqual(audit.read(self.cfg, 3)[0]["target"], "199")

    def test_login_noise_cannot_push_out_actions(self):
        old, audit.MAX_BYTES = audit.MAX_BYTES, 3000
        self.addCleanup(setattr, audit, "MAX_BYTES", old)
        audit.log(self.cfg, "boss", "192.0.2.1", "shutdown", "n01", "ok: accepted")
        audit.log(self.cfg, "boss", "192.0.2.1", "login", "", "ok (admin)")
        for i in range(2000):
            audit.log(self.cfg, "(unknown account)", "198.51.100.%d" % (i % 250), "login", "", "refused: locked")
        got = audit.read(self.cfg)
        self.assertEqual([e["action"] for e in got if not e["result"].startswith("refused")], ["login", "shutdown"])
        self.assertLessEqual(len(got), 52)

    def test_repeated_refusals_are_counted_not_written(self):
        with mock.patch.object(audit.time, "time", return_value=1000):
            for _ in range(500):
                audit.log(self.cfg, "ann", "192.0.2.7", "login", "", "refused: locked")
            self.assertEqual(len(audit.read(self.cfg)), audit.SAME_PER_MINUTE)
        with mock.patch.object(audit.time, "time", return_value=1061):
            self.assertIn("490 more", audit.read(self.cfg)[0]["result"])

    def test_unwritable_never_raises(self):
        self.cfg.data_dir = "/nonexistent"
        old, sys.stderr = sys.stderr, open(os.devnull, "w")
        try:
            audit.log(self.cfg, "a", "b", "c", "d", "e")
        finally:
            sys.stderr.close()
            sys.stderr = old
        self.assertEqual(audit.read(self.cfg), [])


if __name__ == "__main__":
    unittest.main()
