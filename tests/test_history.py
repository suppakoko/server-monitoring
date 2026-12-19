import calendar
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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
                         [{"user": "amy", "core_hours": 0.9}, {"user": "bob", "core_hours": 0.06}])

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
            db.execute("INSERT INTO user_cpu VALUES(?,?,?,?)", (T0 - days * 86400, "old", "amy", 1.0))

    def test_old_rows_are_pruned_a_day_at_a_time(self):
        self.reopen()
        self.fill(100)
        cutoff = "t < %d" % (T0 - 90 * 86400)
        before = self.count(where=cutoff)
        t = self.run_hours(T0, 2)
        self.assertTrue(0 < before - self.count(where=cutoff) <= 2 * 25)
        self.run_hours(t, 12)
        self.assertEqual(self.count(where=cutoff), 0)
        self.assertEqual(self.count("user_cpu"), 0)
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
        self.assertEqual(users, [{"user": "eve", "core_hours": 0.01}])

    def test_poisoned_database_recovers(self):
        inf = float("inf")
        with self.h._db as db:
            db.execute("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("n01", T0, 6, 6, inf, inf, -inf, inf, inf, inf, inf, -inf))
            db.execute("INSERT INTO user_cpu VALUES(?,?,?,?)", (T0, "n01", "amy", inf))
        self.h.add(T0 + 60, "n01", metrics(cpu=20.0, users={"amy": 360.0}))
        self.h.add(T0, "n01", metrics(cpu=40.0))    # joins minute T0 + 60
        self.h.close()
        points, report, users = self.check_json()
        self.assertEqual([p["cpu"] for p in points], [None, 30.0])
        self.assertEqual((report[0]["cpu_max"], report[0]["rx_bytes"]), (30.0, 2000.0))
        self.assertEqual(users, [{"user": "amy", "core_hours": 0.1}])

    def test_number_of_users_is_bounded(self):
        self.h.add(T0, "n01", metrics(users={"u%05d" % i: 1.0 for i in range(5000)}))
        self.h.close()
        self.assertLessEqual(self.count("user_cpu"), 301)
        self.assertEqual(self.h._query("SELECT SUM(core_seconds) FROM user_cpu", ())[0][0], 5000.0)

    def test_restart_within_a_minute(self):
        self.h.add(T0, "n01", metrics(users={"amy": 5.0}))
        self.h.close()
        self.h = History(self.path, 90)
        self.h.add(T0 + 30, "n01", metrics(users={"amy": 7.0}))
        self.h.close()
        self.assertEqual(self.h._query("SELECT core_seconds FROM user_cpu", ()), [(12.0,)])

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


if __name__ == "__main__":
    unittest.main()
