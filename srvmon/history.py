"""SQLite history: one row per node and minute, plus core-seconds per user, node and minute."""
import calendar
import contextlib
import os
import sqlite3
import threading
import time

RANGES = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
MONTHS = ("this_month", "last_month")           # report() and users() only
MAX_POINTS = 720
MINUTE = 60
GAUGES = ("cpu", "mem", "rx", "tx", "gpu", "temp")
LATE = 120                  # a sample this many seconds behind the open minute is counted into it
CLOCK_JUMP = 60             # wall clock and monotonic clock drifting apart by more is a jump
STEADY = 3600               # old rows are deleted only after the clock ran steadily for this long,
PRUNE_SPAN = 86400          # ... and then at most the oldest day per pass (one pass per hour)
MAX_USERS = 300             # per node and minute; the rest is summed up as OTHERS
OTHERS = "(others)"
LIMIT = 1e18                # larger numbers are garbage. Enforced when writing and when reading

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples(
  node TEXT NOT NULL, t INTEGER NOT NULL, n INTEGER NOT NULL, up INTEGER NOT NULL,
  cpu REAL, mem REAL, rx REAL, tx REAL, gpu REAL, temp REAL, rx_bytes REAL, tx_bytes REAL,
  PRIMARY KEY(node, t));
CREATE INDEX IF NOT EXISTS samples_t ON samples(t);
CREATE TABLE IF NOT EXISTS user_cpu(
  t INTEGER NOT NULL, node TEXT NOT NULL, user TEXT NOT NULL, core_seconds REAL NOT NULL,
  PRIMARY KEY(t, node, user));
"""


def _sane(value):
    """The number, or None if it is not one or is absurdly large (also inf and nan)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if -LIMIT <= value <= LIMIT else None


def _sql(column):
    """The same rule for rows that are already in the database."""
    return "CASE WHEN {0} BETWEEN -1e18 AND 1e18 THEN {0} END".format(column)


def _seconds(range_name):
    try:
        return RANGES[range_name]
    except KeyError:
        raise ValueError("range must be one of: " + ", ".join(sorted(RANGES) + list(MONTHS)))


def _month_start(year, month):
    """First moment of a month in the server's local time. Searched, not computed: where the clocks
    change at midnight, 00:00 on the 1st may not exist or may come twice."""
    guess = calendar.timegm((year, month, 1, 0, 0, 0))
    low, high = guess - 2 * 86400, guess + 2 * 86400
    while high - low > 1:
        middle = (low + high) // 2
        if time.localtime(middle)[:2] >= (year, month):
            high = middle
        else:
            low = middle
    return high


def span(range_name, now):
    """(from, to) as epochs; `to` itself is not part of the range."""
    now = int(now)
    if range_name not in MONTHS:
        return now - _seconds(range_name), now
    year, month = time.localtime(now)[:2]
    start = _month_start(year, month)
    if range_name == "this_month":
        return start, now
    return _month_start(*((year, month - 1) if month > 1 else (year - 1, 12))), start


class _Minute(object):
    """Running averages of one node within one minute."""

    def __init__(self):
        self.n = self.up = 0
        self.sums = {}
        self.bytes = {}
        self.users = {}

    def add(self, m):
        self.n += 1
        if m is None:
            return
        self.up += 1
        gpus = [g["util"] for g in m.get("gpus") or [] if _sane(g.get("util")) is not None]
        net = m.get("net") or {}
        values = {"cpu": (m.get("cpu") or {}).get("pct"), "mem": (m.get("mem") or {}).get("pct"),
                  "rx": net.get("rx"), "tx": net.get("tx"),
                  "gpu": sum(gpus) / float(len(gpus)) if gpus else None, "temp": m.get("temp")}
        for key, value in list(values.items()):
            value = values[key] = _sane(value)
            if value is not None:
                total, count = self.sums.get(key, (0.0, 0))
                self.sums[key] = (total + value, count + 1)
        for key in ("rx", "tx"):
            if values[key] is not None and _sane(m.get("dt")):
                self.bytes[key] = self.bytes.get(key, 0.0) + values[key] * m["dt"]
        for user, seconds in (m.get("user_cpu") or {}).items():
            if _sane(seconds) is None or seconds < 0:
                continue
            if user not in self.users and len(self.users) >= MAX_USERS:
                user = OTHERS
            self.users[user] = self.users.get(user, 0.0) + seconds

    def row(self, node, t):
        avg = [self.sums[k][0] / self.sums[k][1] if k in self.sums else None for k in GAUGES]
        return [node, t, self.n, self.up] + avg + [_sane(self.bytes.get("rx")), _sane(self.bytes.get("tx"))]


def _merged(old, new):
    """Two rows of the same node and minute (restart, or a clock that was set back) as one."""
    row = list(new[:2]) + [old[2] + new[2], old[3] + new[3]]
    for a, b in zip(old[4:10], new[4:10]):
        a = _sane(a)
        if a is None or b is None:
            row.append(b if a is None else a)
        else:
            row.append((a * old[3] + b * new[3]) / float(max(1, old[3] + new[3])))
    for a, b in zip(old[10:], new[10:]):
        a = _sane(a)
        row.append(_sane(a + b) if a is not None and b is not None else (b if a is None else a))
    return row


class History(object):
    """Thread-safe. The current minute lives in memory and is written when it is over, or by close()."""

    def __init__(self, path, retention_days=90, monotonic=time.monotonic):
        self.path = path
        self.retention = retention_days * 86400
        self._lock = threading.Lock()
        self._pending = {}              # node -> _Minute, all of them for self._minute
        self._minute = None
        self._monotonic = monotonic
        self._offset = None             # wall clock minus monotonic clock at the last sample
        self._next_prune = 0            # monotonic
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)

    def add(self, t, name, metrics):
        """`metrics` from parser.derive(), or None for a failed poll (counts against up_pct)."""
        minute = int(t) // MINUTE * MINUTE
        with self._lock:
            if self._minute is not None and 0 < self._minute - minute <= LATE:
                minute = self._minute
            if minute != self._minute:          # also after the clock was set back
                pending, done = self._pending, self._minute
                self._pending, self._minute = {}, minute
                try:
                    self._write(done, pending)
                finally:
                    self._pending.setdefault(name, _Minute()).add(metrics)
                self._maybe_prune(t)
            else:
                self._pending.setdefault(name, _Minute()).add(metrics)

    def close(self):
        with self._lock:
            if self._db is not None:
                self._write(self._minute, self._pending)
                self._pending = {}
                self._db.close()
                self._db = None

    def _write(self, t, pending):
        if not pending or self._db is None:
            return
        with self._db:
            for node, m in pending.items():
                row = m.row(node, t)
                old = self._db.execute("SELECT * FROM samples WHERE node=? AND t=?", (node, t)).fetchone()
                self._db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                 _merged(old, row) if old else row)
                for user, seconds in m.users.items():
                    cur = self._db.execute("UPDATE user_cpu SET core_seconds = core_seconds + ?"
                                           " WHERE t=? AND node=? AND user=?", (seconds, t, node, user))
                    if not cur.rowcount:
                        self._db.execute("INSERT INTO user_cpu VALUES(?,?,?,?)", (t, node, user, seconds))

    def _maybe_prune(self, t):
        """Delete expired rows, but never because of a clock that has just jumped."""
        mono = self._monotonic()
        before, self._offset = self._offset, t - mono
        if before is None or abs(self._offset - before) > CLOCK_JUMP:
            self._next_prune = mono + STEADY
        elif mono >= self._next_prune and self._db is not None:
            self._next_prune = mono + 3600
            with self._db:
                for table in ("samples", "user_cpu"):
                    oldest = self._db.execute("SELECT MIN(t) FROM %s" % table).fetchone()[0]
                    if oldest is not None:
                        self._db.execute("DELETE FROM %s WHERE t < ?" % table,
                                         (min(t - self.retention, oldest + PRUNE_SPAN),))

    def _query(self, sql, args):
        # Own connection: WAL lets a long report run while samples are being written.
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db:
            return db.execute(sql, args).fetchall()

    def series(self, name, range="1h", now=None):
        """Evenly spaced points, oldest first, at most 720. A null point marks the start of a gap."""
        seconds = _seconds(range)
        step = max(MINUTE, -(-seconds // MAX_POINTS // MINUTE) * MINUTE)
        while seconds // step > MAX_POINTS:
            step += MINUTE
        now = int(time.time() if now is None else now)
        start = (now // step - seconds // step + 1) * step
        cols = ", ".join("AVG(%s)" % _sql(g) for g in GAUGES)
        rows = self._query("SELECT t / ? * ?, %s FROM samples WHERE node=? AND t>=? AND t<=?"
                           " GROUP BY 1 ORDER BY 1" % cols, (step, step, name, start, now))
        points = []
        for row in rows:
            if points and row[0] - points[-1]["t"] > step:
                points.append(dict({g: None for g in GAUGES}, t=points[-1]["t"] + step))
            point = {"t": row[0]}
            for gauge, value in zip(GAUGES, row[1:]):
                point[gauge] = None if value is None else round(value, 1)
            points.append(point)
        return points

    def first(self):
        """Epoch of the oldest minute on record, or None."""
        return self._query("SELECT MIN(t) FROM samples", ())[0][0]

    def report(self, range="24h", now=None):
        """`range`: see span(). One summary per node; averages are over one-minute averages. See also users()."""
        now = time.time() if now is None else now
        rows = self._query(
            "SELECT node, AVG({cpu}), MAX({cpu}), AVG({mem}), MAX({mem}), SUM({rx_bytes}), SUM({tx_bytes}),"
            " 100.0 * SUM(up) / SUM(n), SUM(n) FROM samples WHERE t>=? AND t<? GROUP BY node ORDER BY node"
            .format(**{c: _sql(c) for c in ("cpu", "mem", "rx_bytes", "tx_bytes")}),
            span(range, now))
        keys = ("cpu_avg", "cpu_max", "mem_avg", "mem_max", "rx_bytes", "tx_bytes", "up_pct")
        nodes = []
        for row in rows:
            item = {k: None if v is None else round(v, 1) for k, v in zip(keys, row[1:8])}
            item.update(node=row[0], samples=row[8])
            nodes.append(item)
        return nodes

    def users(self, range="24h", now=None):
        """Core-hours per user over all nodes, largest first. Processes shorter than one polling
        interval are partly missed, so these are lower bounds."""
        now = time.time() if now is None else now
        rows = self._query("SELECT user, SUM(core_seconds) / 3600.0 FROM user_cpu WHERE t>=? AND t<?"
                           " AND core_seconds BETWEEN 0 AND 1e18 GROUP BY user ORDER BY 2 DESC, 1",
                           span(range, now))
        return [{"user": u, "core_hours": round(h, 2)} for u, h in rows]
