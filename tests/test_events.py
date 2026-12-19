import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import config, events  # noqa: E402
from srvmon.events import Events  # noqa: E402

T0 = 1700000000.0
STEP = 10


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "events.db")
        self.cfg = config.Config()
        self.cfg.nodes = [config.Node("main1", role="main"), config.Node("n01"), config.Node("n02")]
        self.cfg.notify_repeat_hours = 24
        self.cfg.checks = [mock.Mock()]
        self.cfg.checks[0].name = "web"
        self.sent = []
        self.now = T0
        self.open()
        self.addCleanup(lambda: self.ev.close())

    def open(self):
        self.ev = Events(self.path, self.cfg)
        self.ev.on_change = lambda e, kind: self.sent.append((e["target"], e["key"], kind, e["level"]))

    def node(self, *alerts, **kw):
        out = {"name": "n01", "state": "up", "last_seen": self.now, "cpu": {"pct": 1.0}, "mem": {"pct": 1.0}, "temp": 30,
               "fs": [{"mount": "/home", "pct": 50.0}], "gpus": [], "raid": [], "disks": None, "alerts": []}
        for key, level in alerts:
            out["alerts"].append({"key": key, "level": level, "text": "%s at %d" % (key, self.now - T0)})
        out.update(kw)
        return out

    def rounds(self, count, *alerts, **kw):
        checks = kw.pop("checks", lambda: [])
        for _ in range(count):
            self.now += STEP
            self.ev.update([self.node(*alerts, **kw)], checks(), self.now)

    def kinds(self):
        out, self.sent[:] = [s[2] for s in self.sent], []
        return out

    FULL = ("disk:/home", "crit")
    OTHER = [{"mount": "/", "pct": 10.0}]

    def test_disk_list_without_the_disk_is_gone_only_if_complete(self):
        """Also right after a restart, when nothing is known about the disks the node did not reach."""
        other = [{"name": "sda", "health": "ok"}]
        node = self.node(disks=other, disks_cut=True)
        self.assertEqual(events._known("node", node, "smart:sdc"), "unknown")
        self.assertEqual(events._known("node", node, "smart:sda"), "good")
        self.assertEqual(events._known("node", self.node(disks=other, disks_cut=False), "smart:sdc"), "gone")
        self.assertEqual(events._known("node", self.node(disks=other), "smart:sdc"), "gone")

    def test_opens_after_two_and_closes_after_three(self):
        self.rounds(1, self.FULL)
        self.assertEqual(self.ev.list("open"), [])
        self.rounds(1, self.FULL)
        e, = self.ev.list("open")
        self.assertEqual((e["target"], e["kind"], e["key"], e["level"], e["started"], e["ended"], e["ack"]),
                         ("n01", "node", "disk:/home", "crit", T0 + STEP, None, None))
        self.rounds(2)
        self.rounds(1, self.FULL)
        self.rounds(2)
        self.assertEqual(len(self.ev.list("open")), 1)
        self.rounds(1)
        self.assertEqual(self.ev.list("open"), [])
        e, = self.ev.list("all", 1, now=self.now)
        self.assertEqual(e["ended"], T0 + 6 * STEP)
        self.assertEqual(self.sent, [("n01", "disk:/home", "opened", "crit"), ("n01", "disk:/home", "resolved", "crit")])

    def test_flicker_never_opens(self):
        for _ in range(20):
            self.rounds(1, self.FULL)
            self.rounds(1)
        self.assertEqual((self.ev.list("all", now=self.now), self.sent), ([], []))

    def test_same_sample_counts_once(self):
        self.rounds(5, self.FULL, last_seen=T0)
        self.assertEqual(self.ev.list("open"), [])

    def test_not_knowing_is_not_good(self):
        self.rounds(2, self.FULL)
        self.rounds(10, state="unknown")
        self.rounds(10, ("down", "crit"), state="down", cpu=None, fs=[])
        self.rounds(10, fs=[])                              # up again, but df gave nothing
        self.assertFalse(self.ev.list("open", now=self.now)[0]["closable"])
        self.rounds(10, fs=self.OTHER)                      # /home is not in the data
        self.assertEqual([e["key"] for e in self.ev.list("open")], ["disk:/home"])
        self.assertEqual(self.kinds(), ["opened", "opened", "resolved"])
        self.now += 86400
        self.rounds(1, fs=self.OTHER)
        self.assertEqual(self.ev.list("open"), [])
        e = self.ev.list("all", now=self.now)[-1]
        self.assertEqual((e["outcome"], e["text"].endswith(" (no longer reported)")), ("lost", True))
        self.assertEqual(self.kinds(), ["lost"])

    def test_vanished_critical_disk_is_never_solved_by_itself(self):
        bad, others = ("smart:sdb", "crit"), [{"name": "sda", "health": "ok"}]
        here = others + [{"name": "sdb", "health": "failing"}]
        self.rounds(2, bad, disks=here)
        ident = self.ev.list("open")[0]["id"]
        self.assertIsNone(self.ev.close_event(ident, "amy", "", now=self.now))      # still reported
        self.rounds(1, disks=others)
        self.assertFalse(self.ev.list("open", now=self.now)[0]["closable"])
        for _ in range(5):
            self.rounds(3, disks=others)
            self.now += 86400
        e, = self.ev.list("open", now=self.now)
        self.assertEqual((e["closable"], e["outcome"], e["text"][-21:]), (True, None, " (no longer reported)"))
        self.assertEqual(set(self.kinds()), {"opened", "reminder"})
        e = self.ev.close_event(ident, "amy", "replaced", now=self.now)
        self.assertEqual((e["outcome"], e["closable"], e["ack"]["note"], e["ended"]), ("lost", False, "replaced", self.now))
        self.assertEqual((self.kinds(), self.ev.list("open")), (["lost"], []))
        self.assertIsNone(self.ev.close_event(ident, "amy", "", now=self.now))

    def test_vanished_array_that_comes_back_healthy_is_solved(self):
        self.rounds(2, ("raid:md0", "crit"), raid=[{"name": "md0", "state": "degraded"}])
        self.now += 3 * 86400
        self.rounds(5)
        self.now += 3 * 86400
        self.rounds(5)
        self.assertTrue(self.ev.list("open", now=self.now)[0]["closable"])
        self.kinds()
        self.rounds(3, raid=[{"name": "md0", "state": "ok"}])
        self.assertEqual((self.kinds(), self.ev.list("all", now=self.now)[0]["outcome"]), (["resolved"], "solved"))

    def test_missing_reading_is_not_gone(self):
        self.rounds(2, ("smart:sdb", "warn"), ("gpu_temp:0", "warn"))
        self.ev.ack(self.ev.list("open")[0]["id"], "amy", "", now=self.now)
        self.now += 2 * 86400
        self.rounds(5, disks=None, gpus=[{"index": 0, "temp": None}])
        self.now += 40000
        self.rounds(2, disks=None, gpus=[{"index": 0, "temp": None}])
        self.assertEqual([e["closable"] for e in self.ev.list("open", now=self.now)], [False, False])
        self.kinds()
        self.rounds(1, disks=[], gpus=[])
        self.now += 86400
        self.rounds(1, disks=[], gpus=[])                   # a warning does end, as lost, acknowledged or not
        self.assertEqual((self.kinds(), {e["outcome"] for e in self.ev.list("all", now=self.now)}), (["lost"] * 2, {"lost"}))

    def test_silent_node_is_not_closable(self):
        self.rounds(2, ("smart:sdb", "crit"))
        self.now += 5 * 86400
        self.rounds(5, ("down", "crit"), state="down", fs=[])
        self.assertEqual([e["closable"] for e in self.ev.list("open", now=self.now)], [False, False])

    def test_worse_than_acknowledged_is_always_told(self):
        warn = ("disk:/home", "warn")
        self.rounds(2, warn)
        self.ev.ack(self.ev.list("open")[0]["id"], "amy", "", now=self.now)
        self.rounds(3)
        self.rounds(2, warn)                                # back within ten minutes, still acknowledged
        self.assertEqual(self.kinds(), ["opened", "resolved"])
        self.rounds(2, self.FULL)
        self.assertEqual(self.kinds(), ["worse"])
        self.rounds(5, self.FULL)
        self.assertEqual(self.kinds(), [])

    def test_coming_back_worse_is_told_at_once(self):
        self.rounds(2, ("disk:/home", "warn"))
        self.rounds(3)
        self.rounds(2, self.FULL)
        self.assertEqual(self.kinds(), ["opened", "resolved", "opened"])

    def test_database_of_the_first_1_2(self):
        self.ev.close()
        os.unlink(self.path)
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, target TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,"
                   " level TEXT NOT NULL, text TEXT NOT NULL, started REAL NOT NULL, ended REAL, ack_user TEXT, ack_time REAL,"
                   " ack_note TEXT, told INTEGER NOT NULL, told_at REAL, calm_since REAL)")
        for i, (text, ended) in enumerate((("a", T0), ("b (no longer reported)", T0), ("c", None))):
            db.execute("INSERT INTO events VALUES(?,'n01','node',?,'crit',?,?,?,NULL,NULL,NULL,2,?,NULL)",
                       (i + 1, "disk:/%d" % i, text, T0 - 100, ended, T0 - 100))
        db.commit()
        db.close()
        self.open()
        self.assertEqual([e["outcome"] for e in self.ev.list("all", now=T0 + 1)], [None, "lost", "solved"])

    def test_worse_once_per_hour_of_calm(self):
        warn = ("disk:/home", "warn")
        self.rounds(3, warn)
        self.rounds(3, self.FULL)
        self.assertEqual(self.kinds(), ["opened", "worse"])
        self.rounds(5, warn)
        self.assertEqual(self.ev.list("open")[0]["level"], "warn")
        self.rounds(5, self.FULL)
        self.assertEqual((self.kinds(), self.ev.list("open")[0]["level"]), ([], "crit"))
        self.rounds(400, warn)
        self.rounds(3, self.FULL)
        self.assertEqual(self.kinds(), ["worse"])

    def test_coming_back_soon_is_the_same_event(self):
        self.rounds(2, self.FULL)
        self.rounds(3)
        self.rounds(3, self.FULL)
        self.assertEqual(len(self.ev.list("all", now=self.now)), 1)
        self.assertEqual(self.kinds(), ["opened", "resolved"])
        self.rounds(60, self.FULL)                          # it stays this time: told, but only ten minutes later
        self.assertEqual(self.kinds(), ["opened"])
        self.rounds(3)
        self.now += 3600
        self.rounds(2, self.FULL)
        self.assertEqual(len(self.ev.list("all", now=self.now)), 2)

    def test_reminder(self):
        self.rounds(2, self.FULL)
        self.now += 86400 - 2 * STEP
        self.rounds(1, self.FULL)
        self.assertEqual(self.kinds(), ["opened"])
        self.rounds(2, self.FULL)
        self.assertEqual(self.kinds(), ["reminder"])
        self.cfg.notify_repeat_hours = 0
        self.ev.reload(self.cfg)
        self.now += 10 * 86400
        self.rounds(1, self.FULL)
        self.assertEqual(self.kinds(), [])

    def test_ack(self):
        self.rounds(2, ("disk:/home", "warn"))
        ident = self.ev.list("open")[0]["id"]
        e = self.ev.ack(ident, "amy", "ordered\na disk" + "x" * 2000, now=self.now)
        self.assertEqual((e["ack"]["user"], e["ack"]["time"], len(e["ack"]["note"])), ("amy", self.now, 500))
        self.assertNotIn("\n", e["ack"]["note"])
        self.assertIsNone(self.ev.ack(ident + 1, "amy", ""))
        self.now += 3 * 86400
        self.rounds(2, ("disk:/home", "warn"))
        self.assertEqual(self.kinds(), ["opened"])
        self.rounds(2, self.FULL)
        self.rounds(3)
        self.assertEqual(self.kinds(), ["worse", "resolved"])
        self.assertIsNone(self.ev.ack(ident, "amy", ""))

    def test_maintenance(self):
        self.ev.set_maintenance(["n01"], self.now + 600, "amy", "new disk")
        self.assertEqual(self.ev.maintenance(self.now), {"n01": {"until": T0 + 600, "user": "amy", "reason": "new disk"}})
        self.rounds(2, self.FULL)
        self.rounds(3)
        self.rounds(3, self.FULL)
        self.assertEqual((self.kinds(), len(self.ev.list("open"))), ([], 1))
        self.ev.close()
        self.open()
        self.assertEqual(list(self.ev.maintenance(self.now)), ["n01"])
        self.rounds(60, self.FULL)                          # over, and the problem is still there
        self.assertEqual((self.kinds(), self.ev.maintenance(self.now)), (["opened"], {}))
        self.ev.set_maintenance(["n01"], self.now + 600, "amy", "")
        self.ev.set_maintenance(["n01"], 0, "amy", "")
        self.assertEqual(self.ev.maintenance(self.now), {})

    def test_restart(self):
        self.rounds(2, self.FULL, ("cpu", "warn"))
        ident = [e["id"] for e in self.ev.list("open") if e["key"] == "cpu"][0]
        self.ev.ack(ident, "amy", "")
        before = self.ev.list("open")
        self.ev.close()
        self.open()
        self.assertEqual(self.ev.list("open"), before)
        self.rounds(3, self.FULL, ("cpu", "warn"))
        self.assertEqual(self.kinds(), ["opened", "opened"])
        self.rounds(2, self.FULL, ("mem", "warn"))
        self.assertEqual(len({e["id"] for e in self.ev.list("open")}), 3)

    def test_checks_and_equal_names(self):
        self.cfg.checks[0].name = "n01"
        self.ev.reload(self.cfg)
        down = lambda: [{"name": "n01", "state": "down", "checked": self.now, "cert_days": None,
                         "alerts": [{"key": "down", "level": "crit", "text": "Check failed: x"}]}]
        up = lambda: [{"name": "n01", "state": "up", "checked": self.now, "cert_days": None, "alerts": []}]
        self.rounds(2, ("down", "crit"), state="down", checks=down)
        self.assertEqual(sorted(e["kind"] for e in self.ev.list("open")), ["check", "node"])
        self.rounds(3, ("down", "crit"), state="down", checks=up)
        self.assertEqual([e["kind"] for e in self.ev.list("open")], ["node"])

    def test_slow_check_counts_results_not_rounds(self):
        stamp = [1]
        down = lambda: [{"name": "web", "state": "down", "checked": stamp[0], "alerts":
                         [{"key": "down", "level": "crit", "text": "x"}]}]
        self.rounds(6, checks=down)
        self.assertEqual(self.ev.list("open"), [])
        stamp[0] = 2
        self.rounds(1, checks=down)
        self.assertEqual(len(self.ev.list("open")), 1)

    def test_reload_drops_removed_targets_silently(self):
        self.rounds(2, self.FULL)
        self.ev.set_maintenance(["n01", "n02"], self.now + 600, "amy", "")
        self.kinds()
        self.cfg.nodes = self.cfg.nodes[:1] + self.cfg.nodes[2:]
        self.ev.reload(self.cfg)
        self.assertEqual((self.ev.list("open"), self.kinds(), list(self.ev.maintenance(self.now))), ([], [], ["n02"]))

    def test_listener_errors_are_contained(self):
        def boom(event, kind):
            raise RuntimeError("secret")
        self.ev.on_change = boom
        with mock.patch.object(events, "_log") as log:
            self.rounds(2, self.FULL)
        self.assertNotIn("secret", str(log.call_args))
        self.assertEqual(len(self.ev.list("open")), 1)

    def test_listener_may_call_back(self):
        self.ev.on_change = lambda e, kind: self.ev.ack(e["id"], "bot", "")
        self.rounds(2, self.FULL)
        self.assertEqual(self.ev.list("open")[0]["ack"]["user"], "bot")

    def test_goes_on_without_a_writable_database(self):
        real = self.ev._db

        class Full(object):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, *args):
                raise sqlite3.OperationalError("database or disk is full")
        self.ev._db = Full()
        with mock.patch.object(events, "_log") as log:
            self.rounds(4, self.FULL)
            self.rounds(3)
            self.rounds(4, ("cpu", "warn"))
        self.assertEqual(log.call_count, 1)
        self.assertEqual(self.kinds(), ["opened", "resolved", "opened"])
        self.ev._db = real
        self.rounds(1, ("cpu", "warn"))
        self.ev.close()
        self.open()
        self.assertEqual(len(self.ev.list("all", now=self.now)), 2)

    def test_quiet_rounds_do_not_write(self):
        self.rounds(3, self.FULL)
        before = self.ev._db.total_changes
        with mock.patch.object(events.time, "time", lambda: self.now):
            self.rounds(1, self.FULL)
            before = self.ev._db.total_changes
            self.rounds(20, self.FULL)                      # the text changes every round
        self.assertEqual(self.ev._db.total_changes, before)
        self.assertEqual(self.ev.list("open")[0]["text"], "disk:/home at %d" % (self.now - T0))

    def test_hostile_alerts_are_bounded(self):
        self.rounds(3, *[("disk:/%d" % i, "crit") for i in range(500)])
        self.assertEqual(len(self.ev.list("open")), events.MAX_OPEN)
        self.rounds(2, ("x" * 5000, "warn"), ("y", "nonsense"), alerts=[{"key": "cpu", "level": "warn", "text": "a\n" * 5000},
                                                                       {"key": None, "level": "warn"}, {}])
        self.assertTrue(all(len(e["text"]) <= 300 and "\n" not in e["text"] for e in self.ev.list("open")))

    def test_closed_events_are_bounded(self):
        with mock.patch.object(events, "MAX_CLOSED", 5):
            for i in range(12):
                self.rounds(2, ("k%d" % i, "warn"))
                self.rounds(3)
        self.assertEqual(len(self.ev.list("all", now=self.now)), 5)

    def test_clock_set_back(self):
        self.rounds(2, self.FULL)
        self.now -= 10 * 86400
        self.rounds(3, self.FULL)
        self.now += 86400
        self.rounds(1, self.FULL)
        self.assertEqual(self.kinds(), ["opened", "reminder"])


if __name__ == "__main__":
    unittest.main()
