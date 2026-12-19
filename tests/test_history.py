import calendar
import contextlib
import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import history  # noqa: E402
from srvmon.history import History, span  # noqa: E402

T0 = 1700000000 // 3600 * 3600


def metrics(cpu=50.0, mem=40.0, rx=100.0, tx=10.0, gpus=(), temp=None, users=None, dt=10.0):
    return {"dt": dt, "cpu": {"pct": cpu}, "mem": {"pct": mem}, "net": {"rx": rx, "tx": tx},
            "gpus": [{"util": u} for u in gpus], "temp": temp, "user_cpu": users or {}}


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "history.db")
        self.h = History(self.path, 90)
        self.addCleanup(lambda: self.h.close())

    def test_downsampled_to_one_minute(self):
        for i in range(12):
            self.h.add(T0 + i * 10, "n01", metrics(cpu=i, gpus=(10, None, 30)))
        self.h.close()
        points = self.h.series("n01", "1h", now=T0 + 120)
        self.assertEqual([(p["t"], p["cpu"], p["gpu"], p["temp"]) for p in points],
                         [(T0, 2.5, 20.0, None), (T0 + 60, 8.5, 20.0, None)])

    def test_unknown_stays_null(self):
        self.h.add(T0, "n01", metrics(cpu=None, rx=None))
        self.h.add(T0 + 10, "n01", metrics(cpu=80.0, rx=None))
        self.h.close()
        point = self.h.series("n01", "1h", now=T0 + 60)[0]
        self.assertEqual((point["cpu"], point["rx"]), (80.0, None))
        self.assertIsNone(self.h.report("1h", now=T0 + 60)[0]["rx_bytes"])

    def test_at_most_720_points_in_every_range(self):
        rows = [("n01", T0 - i * 60, 6, 6, 1, 1, 1, 1, None, 1, 1, 1) for i in range(31 * 1440)]
        with self.h._db as db:
            db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        for name, low in (("1h", 60), ("24h", 700), ("7d", 700), ("30d", 700)):
            for now in (T0, T0 + 59):
                points = self.h.series("n01", name, now=now)
                self.assertTrue(low <= len(points) <= 720, (name, len(points)))
                self.assertEqual([p for p in points if p["cpu"] is None], [])

    def test_gap_is_marked(self):
        self.h.add(T0, "n01", metrics())
        self.h.add(T0 + 600, "n01", metrics())
        self.h.close()
        self.assertEqual([(p["t"] - T0, p["cpu"]) for p in self.h.series("n01", "1h", now=T0 + 700)],
                         [(0, 50.0), (60, None), (600, 50.0)])

    def test_report_and_users(self):
        for i in range(6):
            self.h.add(T0 + i * 10, "n01", metrics(cpu=10.0 * i, users={"amy": 360.0, "bob": 36.0}))
            self.h.add(T0 + i * 10, "n02", None if i % 2 else metrics(users={"amy": 360.0}))
        self.h.close()
        n1, n2 = self.h.report("1h", now=T0 + 60)
        self.assertEqual((n1["cpu_avg"], n1["rx_bytes"], n1["tx_bytes"], n1["up_pct"], n1["samples"]),
                         (25.0, 6000.0, 600.0, 100.0, 6))
        self.assertEqual((n2["node"], n2["up_pct"]), ("n02", 50.0))
        self.assertEqual(self.h.users("1h", now=T0 + 60),
                         [{"user": "amy", "core_hours": 0.9, "gpu_hours": None},
                          {"user": "bob", "core_hours": 0.06, "gpu_hours": None}])

    def test_gpu_hours(self):
        self.h.add(T0, "n01", dict(metrics(users={"amy": 36.0}), user_gpu={"amy": 1800.0, "eve": 3600.0}))
        self.h.add(T0 + 10, "n02", dict(metrics(), user_gpu={"amy": 1800.0, "bad": float("inf")}))
        self.h.close()
        self.assertEqual(self.h.users("1h", now=T0 + 60),
                         [{"user": "amy", "core_hours": 0.01, "gpu_hours": 1.0},
                          {"user": "eve", "core_hours": 0.0, "gpu_hours": 1.0}])

    def count(self, table="samples", where="1"):
        return self.h._query("SELECT COUNT(*) FROM %s WHERE %s" % (table, where), ())[0][0]

    def reopen(self):
        """History with a monotonic clock the test moves by hand."""
        self.h.close()
        self.mono = [1000.0]
        self.h = History(self.path, 90, monotonic=lambda: self.mono[0])

    def run_hours(self, start, hours):
        """Samples every 10 minutes while both clocks run normally."""
        for i in range(hours * 6 + 1):
            self.h.add(start + i * 600, "n01", metrics())
            self.mono[0] += 600
        return start + hours * 3600

    def fill(self, days):
        with self.h._db as db:
            db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           [("old", T0 - i * 3600, 6, 6, 1, 1, 1, 1, 1, 1, 1, 1) for i in range(days * 24)])
            self.h._add_usage([(T0 - days * 86400, "old", "amy", 1000, None)])

    def test_old_rows_are_pruned_a_day_at_a_time(self):
        self.reopen()
        self.fill(100)
        cutoff = "t < %d" % (T0 - 90 * 86400)
        before = self.count(where=cutoff)
        t = self.run_hours(T0, 2)
        self.assertTrue(0 < before - self.count(where=cutoff) <= 2 * 25)
        self.run_hours(t, 12)
        self.assertEqual(self.count(where=cutoff), 0)
        self.assertEqual(self.count("usage"), 0)
        self.assertGreater(self.count(where="node = 'old'"), 89 * 24)

    def test_clock_jump_forward_deletes_nothing(self):
        self.reopen()
        self.fill(30)
        t = self.run_hours(T0, 2)
        before = self.count(where="node = 'old'")
        for i in range(10):
            self.h.add(t + 10 * 365 * 86400 + i * 60, "n01", metrics())
            self.mono[0] += 60
        self.assertEqual(self.count(where="node = 'old'"), before)
        # Even if the wrong time stays, only a day of data goes per hour.
        self.run_hours(t + 10 * 365 * 86400 + 600, 3)
        self.assertGreater(self.count(where="node = 'old'"), before - 4 * 25)

    def test_samples_are_written_after_the_clock_was_ahead(self):
        self.h.add(T0 + 365 * 86400, "n01", metrics())
        for i in range(60):
            self.h.add(T0 + i * 10, "n01", metrics(cpu=10.0))
        self.assertEqual(self.count(where="t < %d" % (T0 + 3600)), 9)
        self.assertEqual(len(self.h._pending), 1)

    def test_minutes_seen_twice_are_merged(self):
        for cpu in (10.0, 30.0):                    # the clock is set back an hour in between
            for i in range(6):
                self.h.add(T0 + i * 10, "n01", metrics(cpu=cpu))
            self.h.add(T0 + 3600, "n01", None)
        self.h.close()
        self.assertEqual(self.h.series("n01", "1h", now=T0 + 60)[-1]["cpu"], 20.0)
        self.assertEqual(self.h.report("1h", now=T0 + 60)[0]["rx_bytes"], 12000.0)

    def test_late_sample_joins_the_open_minute(self):
        self.h.add(T0 + 60.01, "n01", metrics(cpu=10.0))
        self.h.add(T0 + 59.99, "n02", metrics(cpu=10.0))
        self.h.add(T0 + 70, "n01", metrics(cpu=30.0))
        self.h.close()
        self.assertEqual(self.h._query("SELECT node, t, cpu FROM samples ORDER BY node", ()),
                         [("n01", T0 + 60, 20.0), ("n02", T0 + 60, 10.0)])

    def check_json(self, now=T0 + 120):
        text = json.dumps([self.h.series("n01", "1h", now=now), self.h.report("1h", now=now),
                           self.h.users("1h", now=now)], allow_nan=False)
        return json.loads(text)

    def test_infinite_values_are_not_written(self):
        inf, nan = float("inf"), float("nan")
        self.h.add(T0, "n01", metrics(cpu=inf, mem=nan, rx=inf, tx=1e30, gpus=(inf, 50.0), temp=-inf,
                                      users={"amy": inf, "bob": nan, "eve": 36.0}))
        self.h.add(T0 + 10, "n01", metrics(cpu=20.0))
        self.h.close()
        points, report, users = self.check_json()
        self.assertEqual((points[0]["cpu"], points[0]["gpu"], report[0]["tx_bytes"]), (20.0, 50.0, 100.0))
        self.assertEqual(users, [{"user": "eve", "core_hours": 0.01, "gpu_hours": None}])

    def test_poisoned_database_recovers(self):
        inf = float("inf")
        with self.h._db as db:
            db.execute("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("n01", T0, 6, 6, inf, inf, -inf, inf, inf, inf, inf, -inf))
            db.execute("CREATE TABLE user_cpu(t INTEGER, node TEXT, user TEXT, core_seconds REAL)")
            db.execute("INSERT INTO user_cpu VALUES(?,?,?,?)", (T0, "n01", "amy", inf))
        self.h.add(T0 + 60, "n01", metrics(cpu=20.0, users={"amy": 360.0}))
        self.h.add(T0, "n01", metrics(cpu=40.0))    # joins minute T0 + 60
        self.h.close()
        points, report, users = self.check_json()
        self.assertEqual([p["cpu"] for p in points], [None, 30.0])
        self.assertEqual((report[0]["cpu_max"], report[0]["rx_bytes"]), (30.0, 2000.0))
        self.assertEqual(users, [{"user": "amy", "core_hours": 0.1, "gpu_hours": None}])

    def test_number_of_users_is_bounded(self):
        self.h.add(T0, "n01", metrics(users={"u%05d" % i: 1.0 for i in range(5000)}))
        self.h.close()
        self.assertLessEqual(self.count("usage"), 301)
        self.assertEqual(self.h._query("SELECT SUM(cpu) FROM usage", ())[0][0], 5000000)

    def test_restart_within_a_minute(self):
        self.h.add(T0, "n01", metrics(users={"amy": 5.0}))
        self.h.close()
        self.h = History(self.path, 90)
        self.h.add(T0 + 30, "n01", metrics(users={"amy": 7.0}))
        self.h.close()
        self.assertEqual(self.h._query("SELECT cpu FROM usage", ()), [(12000,)])

    def test_first_and_month_edges(self):
        self.assertIsNone(self.h.first())
        start, end = span("last_month", T0)
        for t in (start - 60, start, end - 60, end):
            self.h.add(t, "n01", metrics(users={"amy": 3600.0}))
        self.h.close()
        self.assertEqual(self.h.first(), start - 60)
        self.assertEqual(self.h.report("last_month", now=T0)[0]["samples"], 2)
        self.assertEqual(self.h.users("last_month", now=T0)[0]["core_hours"], 2.0)
        self.assertEqual(self.h.report("this_month", now=T0)[0]["samples"], 1)

    def test_bad_range(self):
        for call in (lambda: self.h.series("n01", "2h"), lambda: self.h.report("x"), lambda: self.h.users("x")):
            self.assertRaises(ValueError, call)

    def test_private_file(self):
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_threads_and_a_second_reader(self):
        other = History(self.path, 90)
        self.addCleanup(other.close)
        errors = []

        def work(name):
            try:
                for i in range(120):
                    self.h.add(T0 + i * 30, name, metrics(users={"amy": 1.0}))
                    if i % 20 == 0:
                        other.series(name, "1h", now=T0 + 3600)
                        other.report("1h", now=T0 + 3600)
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=work, args=("n%02d" % i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.h.close()
        self.assertEqual(errors, [])
        total = other.users("24h", now=T0 + 3600)[0]["core_hours"]
        self.assertEqual(total, round(8 * 120 / 3600.0, 2))


class SpanTest(unittest.TestCase):
    """POSIX zone rules, so that the result does not depend on the installed time zone files."""

    def zone(self, tz):
        os.environ["TZ"] = tz
        time.tzset()

    def setUp(self):
        old = os.environ.get("TZ")

        def restore():
            os.environ.pop("TZ", None)
            if old is not None:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)

    @staticmethod
    def utc(*when):
        return calendar.timegm(when + (0,) * (6 - len(when)))

    def check(self, name, now, start, end):
        self.assertEqual(span(name, now), (start, end))

    def test_rolling(self):
        self.check("24h", 1000000.7, 1000000 - 86400, 1000000)
        self.assertRaises(ValueError, span, "next_month", 0)

    def test_year_end_is_local(self):
        self.zone("KST-9")
        new_year = self.utc(2026, 12, 31, 15)           # 2027-01-01 00:00 there
        self.check("last_month", new_year, self.utc(2026, 11, 30, 15), new_year)
        self.check("this_month", new_year, new_year, new_year)
        self.check("this_month", new_year - 1, self.utc(2026, 11, 30, 15), new_year - 1)
        self.check("last_month", new_year - 1, self.utc(2026, 10, 31, 15), self.utc(2026, 11, 30, 15))

    def test_leap_february(self):
        self.zone("UTC0")
        self.check("last_month", self.utc(2028, 3, 31, 12), self.utc(2028, 2, 1), self.utc(2028, 3, 1))

    def test_month_with_a_clock_change(self):
        self.zone("EST5EDT,M3.2.0,M11.1.0")
        start, end = self.utc(2026, 3, 1, 5), self.utc(2026, 4, 1, 4)
        self.assertEqual(end - start, 31 * 86400 - 3600)
        self.check("last_month", self.utc(2026, 4, 10), start, end)
        self.check("this_month", self.utc(2026, 3, 20), start, self.utc(2026, 3, 20))
        self.check("last_month", self.utc(2026, 12, 5), self.utc(2026, 11, 1, 4), self.utc(2026, 12, 1, 5))

    def test_clock_change_at_midnight_of_the_first(self):
        now = self.utc(2026, 3, 9)                      # 1 March and 1 November 2026 are Sundays
        self.zone("AAA3BBB,M3.1.0/0,M11.1.0/0")         # 00:00 does not exist on 1 March
        self.check("this_month", now, self.utc(2026, 3, 1, 3), now)
        now = self.utc(2026, 11, 9)                     # 00:00 goes back to 23:00 on 31 October
        self.check("this_month", now, self.utc(2026, 11, 1, 3), now)
        self.zone("AAA5BBB,M3.1.0/0,M11.1.0/1")         # 00:00 comes twice on 1 November: the first counts
        self.check("this_month", now, self.utc(2026, 11, 1, 4), now)


OLD_SCHEMA = """CREATE TABLE user_cpu(t INTEGER NOT NULL, node TEXT NOT NULL, user TEXT NOT NULL,
  core_seconds REAL NOT NULL, PRIMARY KEY(t, node, user));
CREATE TABLE user_gpu(t INTEGER NOT NULL, node TEXT NOT NULL, user TEXT NOT NULL,
  gpu_seconds REAL NOT NULL, PRIMARY KEY(t, node, user));"""


class UsageTest(unittest.TestCase):
    """Storage of processor and GPU time per user."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "history.db")
        self.now = int(time.time()) // 3600 * 3600

    def open(self, **kw):
        h = History(self.path, 90, **kw)
        self.addCleanup(h.close)
        return h

    def old_data(self, hours=200):
        """A database as 1.1 left it: 4 users on 3 nodes, a row every 10 minutes, ending now."""
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(OLD_SCHEMA)
            rows = [(self.now - i * 600, "n0%d" % n, "u%d" % u, 36.0 * (u + 1))
                    for i in range(1, hours * 6 + 1) for n in range(3) for u in range(4)]
            db.executemany("INSERT INTO user_cpu VALUES(?,?,?,?)", rows)
            db.execute("INSERT INTO user_gpu VALUES(?,?,?,?)", (self.now - 600, "n00", "u0", 7200.0))
        return {"u%d" % u: round(hours * 6 * 3 * 36.0 * (u + 1) / 3600, 2) for u in range(4)}

    def hours(self, h, span="30d"):
        return {r["user"]: r["core_hours"] for r in h.users(span, now=self.now)}

    def test_old_tables_are_moved_and_reports_never_change(self):
        want = self.old_data()
        with mock.patch.object(history, "CHUNK", 100):
            h = self.open()
            seen = 0
            while h._mover.is_alive():
                self.assertEqual(self.hours(h), want)
                seen += 1
                h.add(self.now + seen, "n09", metrics())        # writing goes on meanwhile
            self.assertGreater(seen, 2)
        self.assertEqual(self.hours(h), want)
        self.assertEqual(h.users("30d", now=self.now)[-1], {"user": "u0", "core_hours": 36.0, "gpu_hours": 2.0})
        self.assertEqual(h._legacy(h._db), [])
        self.assertEqual(self.hours(h, "24h"), {u: round(v * 24 / 200, 2) for u, v in want.items()})

    def test_interrupted_move_loses_and_doubles_nothing(self):
        want = self.old_data()
        steps = []
        real = History._move_chunk

        def failing(h, table, column):
            steps.append(1)
            if len(steps) % 3 == 0:                             # dies in the middle of a chunk
                db = h._db

                class Dying(object):
                    def __getattr__(self, name):
                        return getattr(db, name)

                    def executemany(self, *args):
                        raise sqlite3.OperationalError("disk is full")
                h._db = Dying()
                try:
                    return real(h, table, column)
                finally:
                    h._db = db
            return real(h, table, column)
        with mock.patch.object(history, "CHUNK", 2000), mock.patch.object(History, "_move_chunk", failing), \
                mock.patch.object(history, "_log"):
            for _ in range(20):
                h = self.open()
                if h._mover is None:
                    break
                h._mover.join(20)
                self.assertEqual(self.hours(h), want)
                h.close()
            else:
                self.fail("never finished")
        self.assertGreater(len(steps), 6)
        self.assertEqual(self.hours(self.open()), want)

    def test_close_stops_the_move_quickly(self):
        want = self.old_data()
        with mock.patch.object(history, "CHUNK", 10):
            h = self.open()
            start = time.monotonic()
            h.close()
        self.assertLess(time.monotonic() - start, 1)
        h = self.open()
        h._mover.join(30)
        self.assertEqual(self.hours(h), want)

    def test_hourly_roll_up(self):
        mono = [0.0]
        h = self.open(monotonic=lambda: mono[0])
        start = self.now - 4 * 86400
        for i in range(4 * 24 * 60 // 5):                       # one sample every 5 minutes for 4 days
            mono[0] = i * 300.0
            h.add(start + i * 300, "n01", dict(metrics(users={"amy": 30.0, "bob": 0.5}), user_gpu={"bob": 1.0}))
        before = h.users("7d", now=self.now)
        self.assertEqual([(r["user"], r["core_hours"], r["gpu_hours"]) for r in before], [("amy", 9.59, 0.0), ("bob", 0.16, 0.32)])
        old = h._query("SELECT COUNT(*) FROM usage WHERE k < ?", (history._key(self.now - 3 * 86400 - 7200),))[0][0]
        recent = h._query("SELECT COUNT(*) FROM usage WHERE k >= ?", (history._key(self.now - 3 * 86400),))[0][0]
        self.assertEqual((old, recent), (22 * 2, (3 * 288 - 1) * 2))
        h._roll_up(self.now)
        h._db.execute("DELETE FROM progress")
        h._roll_up(self.now)                                    # again from the start
        self.assertEqual(h.users("7d", now=self.now), before)

    def test_size(self):
        h = self.open()
        with h._lock, h._db:
            for i in range(600):
                h._add_usage([(self.now + i * 60, "node-%02d.cluster.example" % n, "student%03d" % u, 12345 + i, None)
                              for n in range(10) for u in range(10)])
        h.close()
        self.assertLess(os.path.getsize(self.path) / 60000.0, 25)

    def test_flood_of_user_names_is_bounded(self):
        h = self.open()
        for i in range(30):
            h.add(self.now + i * 60, "bad", metrics(users={"x%d_%d" % (i, j): 1.0 for j in range(250)}))
            h.add(self.now + i * 60, "n01", metrics(users={"amy": 1.0}))
        h.close()
        self.assertLessEqual(h._query("SELECT COUNT(*) FROM names", ())[0][0], history.MAX_NEW_NAMES + 4)
        self.now += 3600
        self.assertIn("amy", self.hours(h, "24h"))
        self.assertEqual(h._query("SELECT SUM(cpu) FROM usage", ())[0][0], 7530000)

    def test_failed_write_does_not_mix_up_names(self):
        h = self.open()
        with h._lock:
            real = h._limit_names
            with mock.patch.object(h, "_limit_names", side_effect=[None, sqlite3.OperationalError("full")]):
                with self.assertRaises(sqlite3.Error):
                    a, b = history._Minute(), history._Minute()
                    a.add(metrics(users={"amy": 3600.0}))
                    h._write(self.now - 600, {"n01": a, "n02": b})
            self.assertTrue(real)
        h.add(self.now - 300, "n01", metrics(users={"bob": 3600.0}))
        h.add(self.now - 240, "n01", metrics(users={"amy": 7200.0}))
        h.close()
        self.assertEqual(self.hours(h), {"bob": 1.0, "amy": 2.0})


GB = 10 ** 9
DAY = 24                    # hourly rows


class ForecastTest(unittest.TestCase):
    """A 1000 GB file system; `use` gives GB in use by hour."""

    def days(self, use, hours=14 * DAY, size=lambda h: 1000):
        rows = [(T0 + h * 3600, int(use(h) * GB), int((size(h) - use(h)) * GB)) for h in range(hours)]
        return history.full_in_days(rows, T0 + hours * 3600)

    def test_steady_rise(self):
        self.assertAlmostEqual(self.days(lambda h: 500 + 10 * h / 24.0), 36.0, delta=1)
        self.assertAlmostEqual(self.days(lambda h: 900 + 10 * h / 24.0, hours=3 * DAY + 1), 7.0, delta=0.5)

    def test_noise_and_daily_rhythm(self):
        rnd = random.Random(1)
        noisy = [500 + 10 * h / 24.0 + rnd.gauss(0, 4) for h in range(14 * DAY)]
        self.assertAlmostEqual(self.days(noisy.__getitem__), 36, delta=6)
        self.assertAlmostEqual(self.days(lambda h: 500 + 10 * (h // 24)), 37, delta=4)     # nightly backup
        self.assertAlmostEqual(self.days(lambda h: 500 + 10 * h / 24.0 + (20 if h % 24 == 3 else 0)), 36, delta=2)

    def test_one_spike_changes_nothing(self):
        self.assertAlmostEqual(self.days(lambda h: 950 if h in (100, 101) else 500 + 10 * h / 24.0,), 36, delta=12)

    def test_deletion_starts_afresh(self):
        saw = lambda h: 500 + 10 * h / 24.0 if h < 8 * DAY else 300 + 10 * (h - 8 * DAY) / 24.0
        self.assertAlmostEqual(self.days(saw), 64, delta=3)
        recent = lambda h: 500 + 10 * h / 24.0 if h < 12 * DAY else 300 + 10 * (h - 12 * DAY) / 24.0
        self.assertIsNone(self.days(recent))

    def test_no_guess(self):
        rnd = random.Random(2)
        walk = [rnd.gauss(600, 5) for _ in range(14 * DAY)]
        for name, use in (("flat", lambda h: 600), ("noise", walk.__getitem__),
                          ("falling", lambda h: 600 - h / 24.0), ("one big copy", lambda h: 400 if h < 170 else 700),
                          ("stopped", lambda h: min(700, 400 + h * 2)), ("just started", lambda h: max(400, 400 + (h - 300) * 5)),
                          ("too slow", lambda h: 500 + h / 24.0), ("weekly clean-up", lambda h: 500 + (h % 168) / 4.0)):
            self.assertIsNone(self.days(use), name)
        self.assertIsNone(self.days(lambda h: 500 + 10 * h / 24.0, hours=3 * DAY - 2))
        self.assertIsNone(history.full_in_days([], T0))

    def test_size_change_holes_and_old_data(self):
        grown = lambda h: 1000 if h < 13 * DAY else 2000
        self.assertIsNone(self.days(lambda h: 500 + 10 * h / 24.0, size=grown))
        rows = [(T0 + h * 3600, int((500 + h) * GB), int((500 - h) * GB)) for h in range(0, 14 * DAY, 13)]
        self.assertIsNone(history.full_in_days(rows, rows[-1][0] + 60))
        rows = [(T0 + h * 3600, int((500 + h) * GB), int((500 - h) * GB)) for h in range(14 * DAY)]
        self.assertIsNone(history.full_in_days(rows, rows[-1][0] + 5 * 3600))

    def test_stored_hourly_per_node(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        h = History(os.path.join(folder, "h.db"), 90)
        self.addCleanup(h.close)
        for i in range(5 * DAY * 2):                                                    # twice an hour
            t = T0 + i * 1800
            used = int((500 + 20 * i / 48.0) * GB)
            wrote = h.add_fs(t, "n01", [{"mount": "/a", "used": used, "avail": 1000 * GB - used},
                                        {"mount": "/b", "used": GB, "avail": GB}])
            self.assertEqual(wrote, i % 2 == 0)
        self.assertEqual(list(h.forecasts("n01", t)), ["/a"])
        self.assertAlmostEqual(h.forecasts("n01", t)["/a"], 20, delta=0.5)
        self.assertEqual(h.forecasts("n02", t), {})
        many = [{"mount": "/%d" % i, "used": 1 << 70 if i else 1, "avail": 1} for i in range(500)]
        self.assertTrue(h.add_fs(T0, "n03", many))
        self.assertEqual(len(h._query("SELECT * FROM fs_usage WHERE node='n03'", ())), 1)


if __name__ == "__main__":
    unittest.main()
