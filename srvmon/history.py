"""SQLite history: one row per node and minute, processor and GPU time per user, node and minute (per
hour after a few days), and one row per node, file system and hour for the disk-full forecast.

`usage` is by far the largest table, so a row is one 64-bit key (minute, node number, user number)
and milliseconds as integers: about 17 bytes instead of 130. Tables of older versions are moved over
in small steps in the background; until that is done, reports read both."""
import calendar
import contextlib
import os
import sqlite3
import sys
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
CREATE TABLE IF NOT EXISTS usage(k INTEGER PRIMARY KEY, cpu INTEGER NOT NULL, gpu INTEGER);
CREATE TABLE IF NOT EXISTS names(
  kind TEXT NOT NULL, id INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY(kind, id), UNIQUE(kind, name));
CREATE TABLE IF NOT EXISTS progress(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fs_usage(
  node TEXT NOT NULL, mount TEXT NOT NULL, t INTEGER NOT NULL, used INTEGER NOT NULL, avail INTEGER NOT NULL,
  PRIMARY KEY(node, mount, t));
CREATE INDEX IF NOT EXISTS fs_usage_t ON fs_usage(t);
"""

# usage.k: 26 bits minutes since 1970, 14 bits node, 22 bits user
USER_BITS, NODE_BITS = 22, 14
_USERS, _NODES = 1 << USER_BITS, 1 << NODE_BITS
_T = USER_BITS + NODE_BITS
MAX_SECONDS = 1e9           # more than this per user and minute is garbage
MAX_NEW_NAMES = 1000        # user names per node and day; a broken node must not fill the table
MINUTES_KEPT = 3 * 86400    # older usage is summed up per hour
PASS_SECONDS = 0.1          # work done at a time while others wait for the lock
CHUNK = 3000
_LEGACY = (("user_cpu", "core_seconds"), ("user_gpu", "gpu_seconds"))     # until 1.2
MAX_VACUUM = 200 * 1024 * 1024

HOUR = 3600
MAX_FS = 64                 # file systems per node that get a forecast
FORECAST_WINDOW = 14 * 86400
FORECAST_MIN_SPAN = 3 * 86400
FORECAST_MAX_DAYS = 90
_BLOCK = 6 * HOUR           # one median per block hides daily ups and downs of a few hours


def _sane(value):
    """The number, or None if it is not one or is absurdly large (also inf and nan)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if -LIMIT <= value <= LIMIT else None


def _sql(column):
    """The same rule for rows that are already in the database."""
    return "CASE WHEN {0} BETWEEN -1e18 AND 1e18 THEN {0} END".format(column)


def _log(text):
    sys.stderr.write("history: %s\n" % text)
    sys.stderr.flush()


def _ms(seconds):
    """Seconds as whole milliseconds; None if that is not a sensible number."""
    seconds = _sane(seconds)
    return int(round(seconds * 1000)) if seconds is not None and 0 <= seconds <= MAX_SECONDS else None


def _key(t, node=0, user=0):
    return int(t) // MINUTE << _T | node << USER_BITS | user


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


def _median(values):
    values = sorted(values)
    half = len(values) // 2
    return values[half] if len(values) % 2 else (values[half - 1] + values[half]) / 2.0


def _slope(points):
    """Theil-Sen: the median slope over all pairs, which single outliers cannot move."""
    return _median([(y2 - y1) / float(x2 - x1) for i, (x1, y1) in enumerate(points) for x2, y2 in points[i + 1:]])


def full_in_days(rows, now):
    """Days until a file system is full, from hourly (t, used, available) rows; None unless the last
    days show a steady rise. A wrong date is worse than none, so every doubt means None."""
    if not rows or now - rows[-1][0] > 3 * HOUR:
        return None
    size = rows[-1][1] + rows[-1][2]
    # Start after the latest change of size or large deletion: what was before says nothing about now.
    start, peak = 0, rows[0][1]
    for i in range(1, len(rows)):
        if abs(rows[i][1] + rows[i][2] - size) > 0.02 * size:
            start, peak = i + 1, 0
        elif peak - rows[i][1] > 0.05 * size:
            start, peak = i, rows[i][1]
        peak = max(peak, rows[i][1])
    rows = rows[start:]
    if size <= 0 or not rows or rows[-1][0] - rows[0][0] < FORECAST_MIN_SPAN:
        return None
    blocks = {}
    for t, used, _ in rows:
        blocks.setdefault(t // _BLOCK, []).append(used)
    points = [(float(b * _BLOCK), _median(v)) for b, v in sorted(blocks.items())]
    if len(points) < 0.7 * (points[-1][0] - points[0][0]) / _BLOCK:
        return None                                             # too many holes
    slope = _slope(points)                                      # bytes per second
    if slope <= 0 or slope * (points[-1][0] - points[0][0]) < 0.005 * size:
        return None
    # Steady means: every third of the time tells about the same story as the whole. One big copy
    # (a step), a rise that has stopped and a weekly clean-up all fail here.
    third = len(points) // 3
    for part in (points[:third + 1], points[third:2 * third + 1], points[2 * third:]):
        if not slope / 2.5 <= _slope(part) <= slope * 2.5:
            return None
    days = rows[-1][2] / slope / 86400.0
    return round(days, 1) if days <= FORECAST_MAX_DAYS else None


class _Minute(object):
    """Running averages of one node within one minute."""

    def __init__(self):
        self.n = self.up = 0
        self.sums = {}
        self.bytes = {}
        self.users = {}
        self.gpu_users = {}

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
        for target, key in ((self.users, "user_cpu"), (self.gpu_users, "user_gpu")):
            for user, seconds in (m.get(key) or {}).items():
                if _sane(seconds) is None or seconds < 0:
                    continue
                if user not in target and len(target) >= MAX_USERS:
                    user = OTHERS
                target[user] = target.get(user, 0.0) + seconds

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
        self._fs_hour = {}              # node -> hour of its latest fs_usage rows
        self._ids = {}                  # (kind, name) -> number
        self._fresh = {}                # node -> user names seen today
        self._fresh_day = None
        self._closing = threading.Event()
        self._mover = None
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        if self._legacy(self._db):
            self._mover = threading.Thread(target=self._move_legacy, name="srvmon_history")
            self._mover.daemon = True
            self._mover.start()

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
        self._closing.set()
        if self._mover is not None:
            self._mover.join(10)
        with self._lock:
            if self._db is not None:
                self._write(self._minute, self._pending)
                self._pending = {}
                self._db.close()
                self._db = None

    def _write(self, t, pending):
        if not pending or self._db is None:
            return
        try:
            self._write_rows(t, pending)
        except sqlite3.Error:
            self._ids.clear()                       # numbers given out in the failed transaction are void
            raise

    def _write_rows(self, t, pending):
        with self._db:
            usage = []
            for node, m in pending.items():
                self._limit_names(t, node, m)
                row = m.row(node, t)
                old = self._db.execute("SELECT * FROM samples WHERE node=? AND t=?", (node, t)).fetchone()
                self._db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                 _merged(old, row) if old else row)
                usage += [(t, node, user, _ms(m.users.get(user, 0.0)), _ms(m.gpu_users.get(user)))
                          for user in set(m.users) | set(m.gpu_users)]
            self._add_usage(usage)

    # ------------------------------------------------------------ usage per user

    def _number(self, kind, name, most):
        """Number of a name; None if there are too many. Inside a transaction."""
        ident = self._ids.get((kind, name))
        if ident is None:
            row = self._db.execute("SELECT id FROM names WHERE kind=? AND name=?", (kind, name)).fetchone()
            if row is None:
                row = self._db.execute("SELECT IFNULL(MAX(id), 0) + 1 FROM names WHERE kind=?", (kind,)).fetchone()
                if row[0] >= most:
                    return None
                self._db.execute("INSERT INTO names VALUES(?,?,?)", (kind, row[0], name))
            ident = row[0]
            if len(self._ids) > 100000:
                self._ids.clear()
            self._ids[(kind, name)] = ident
        return ident

    def _add_usage(self, rows):
        """Add (t, node, user, cpu ms, gpu ms or None) rows. Inside a transaction."""
        keyed = []
        for t, node, user, cpu, gpu in rows:
            if (cpu or gpu) and 0 <= t // MINUTE < 1 << 26:
                node_id = self._number("node", node, _NODES)
                user_id = self._number("user", user, _USERS) or self._number("user", OTHERS, _USERS)
                if node_id is not None and user_id is not None:
                    keyed.append((_key(t, node_id, user_id), cpu or 0, gpu))
        for key, cpu, gpu in sorted(keyed, key=lambda r: r[0]):     # in key order SQLite fills its pages
            done = self._db.execute("UPDATE usage SET cpu = cpu + ?, gpu = CASE WHEN ? IS NULL THEN gpu"
                                    " ELSE IFNULL(gpu, 0) + ? END WHERE k=?", (cpu, gpu, gpu, key))
            if not done.rowcount:
                self._db.execute("INSERT INTO usage VALUES(?,?,?)", (key, cpu, gpu))

    def _limit_names(self, t, node, m):
        """Count a node's new user names; beyond the limit they are summed up as OTHERS."""
        if self._fresh_day != t // 86400:
            self._fresh_day, self._fresh = t // 86400, {}
        seen = self._fresh.setdefault(node, set())
        for users in (m.users, m.gpu_users):
            for user in list(users):
                if user not in seen and len(seen) >= MAX_NEW_NAMES and user != OTHERS:
                    users[OTHERS] = users.get(OTHERS, 0.0) + users.pop(user)
                else:
                    seen.add(user)

    def _roll_up(self, now):
        """Sum up old minutes per hour, oldest first, for at most PASS_SECONDS. The sum sits in the
        row of the hour's first minute, so doing an hour twice changes nothing."""
        stop, end = self._monotonic() + PASS_SECONDS, int(now - MINUTES_KEPT) // HOUR * HOUR
        row = self._db.execute("SELECT value FROM progress WHERE name='hours'").fetchone()
        done = row[0] if row and row[0] <= end else 0
        while not self._closing.is_set():
            first = self._db.execute("SELECT MIN(k) FROM usage WHERE k >= ?", (_key(done),)).fetchone()[0]
            hour = end if first is None else (first >> _T) * MINUTE // HOUR * HOUR
            if hour >= end:
                done = end
                break
            with self._db:
                sums = {}
                span_ = (_key(hour), _key(hour + HOUR))
                for k, cpu, gpu in self._db.execute("SELECT k, cpu, gpu FROM usage WHERE k >= ? AND k < ?", span_):
                    total = sums.setdefault(k & (1 << _T) - 1, [0, None])
                    total[0] += cpu
                    if gpu is not None:
                        total[1] = (total[1] or 0) + gpu
                self._db.execute("DELETE FROM usage WHERE k >= ? AND k < ?", span_)
                self._db.executemany("INSERT INTO usage VALUES(?,?,?)",
                                     [(span_[0] | who, cpu, gpu) for who, (cpu, gpu) in sums.items()])
            done = hour + HOUR
            if self._monotonic() >= stop:
                break
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO progress VALUES('hours', ?)", (done,))

    @staticmethod
    def _legacy(db):
        found = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return [(t, c) for t, c in _LEGACY if t in found]

    def _move_legacy(self):
        """Move the tables of older versions into `usage`, a chunk per transaction: whatever happens,
        every row is in exactly one of the two. Sleeps twice as long as it works."""
        try:
            for table, column in self._legacy(self._db):
                while True:
                    start = time.monotonic()
                    with self._lock:
                        if self._db is None or self._closing.is_set() or not self._move_chunk(table, column):
                            break
                    if self._closing.wait(2 * (time.monotonic() - start)):
                        return
            with self._lock:
                if self._db is not None and not self._closing.is_set():
                    self._shrink()
        except Exception as e:                      # e.g. a full disk: goes on after the next start
            _log("old data not moved yet: %s" % e)

    def _move_chunk(self, table, column):
        old = time.time() - MINUTES_KEPT
        self._db.execute("BEGIN IMMEDIATE")
        try:
            rows = self._db.execute("SELECT rowid, t, node, user, %s FROM %s ORDER BY t LIMIT ?" % (column, table),
                                    (CHUNK,)).fetchall()
            sums = {}
            for _, t, node, user, seconds in rows:
                ms = _ms(seconds)
                if ms:
                    key = (t // HOUR * HOUR if t < old else t, node, user)
                    sums[key] = sums.get(key, 0) + ms
            self._add_usage([who + ((ms, None) if table == "user_cpu" else (0, ms)) for who, ms in sums.items()])
            self._db.executemany("DELETE FROM %s WHERE rowid=?" % table, [(r[0],) for r in rows])
            if not rows:
                self._db.execute("DROP TABLE " + table)
            self._db.commit()
        except BaseException:
            self._db.rollback()
            self._ids.clear()
            raise
        return bool(rows)

    def _shrink(self):
        """Give the space of the old tables back if that is quick. Otherwise SQLite fills it again."""
        pages, free, size = [self._db.execute("PRAGMA " + p).fetchone()[0]
                             for p in ("page_count", "freelist_count", "page_size")]
        disk = os.statvfs(os.path.dirname(os.path.abspath(self.path)))
        if free * 4 > pages and pages * size <= MAX_VACUUM and disk.f_bavail * disk.f_frsize > 3 * pages * size:
            self._db.execute("VACUUM")

    def _maybe_prune(self, t):
        """Delete expired rows, but never because of a clock that has just jumped."""
        if self._db is None:
            return
        mono = self._monotonic()
        before, self._offset = self._offset, t - mono
        if before is None or abs(self._offset - before) > CLOCK_JUMP:
            self._next_prune = mono + STEADY
            return
        self._roll_up(t)
        if mono >= self._next_prune:
            self._next_prune = mono + 3600
            with self._db:
                oldest = self._db.execute("SELECT MIN(k) FROM usage").fetchone()[0]
                if oldest is not None:
                    limit = min(t - self.retention, (oldest >> _T) * MINUTE + PRUNE_SPAN)
                    self._db.execute("DELETE FROM usage WHERE k < ?", (_key(max(0, limit)),))
                for table in ["samples", "fs_usage"] + [t_ for t_, _ in self._legacy(self._db)]:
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
        """Core-hours and GPU-hours per user over all nodes, most core-hours first.

        Processes shorter than one polling interval are partly missed, so these are lower bounds.
        gpu_hours = time a GPU was held by the user's compute processes, busy or idle; users sharing
        a GPU share its time by GPU memory (parser._gpu_hold). None if no GPU was held in the range
        at all, which is also the case if it was not recorded.

        Usage older than MINUTES_KEPT is stored per hour, so such a range starts at a full hour."""
        now = time.time() if now is None else now
        start, end = span(range, now)
        cpu, gpu = {}, {}
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("BEGIN")                     # one view of both old and new tables
            names = {}
            for ident, c, g, held in db.execute(
                    "SELECT k & ?, TOTAL(cpu), TOTAL(gpu), COUNT(gpu) FROM usage WHERE k >= ? AND k < ? GROUP BY 1",
                    (_USERS - 1, _key(start + MINUTE - 1), _key(end + MINUTE - 1))):
                names[ident] = None
                cpu[ident] = c / 1000.0
                if held:
                    gpu[ident] = g / 1000.0
            for ident, name in db.execute("SELECT id, name FROM names WHERE kind='user'"):
                if ident in names:
                    names[ident] = name
            cpu, gpu = [{names[i] or OTHERS: v for i, v in d.items()} for d in (cpu, gpu)]
            for table, column in self._legacy(db):
                into = cpu if table == "user_cpu" else gpu
                for user, seconds in db.execute(
                        "SELECT user, TOTAL({0}) FROM {1} WHERE t>=? AND t<? AND {0} BETWEEN 0 AND ? GROUP BY user"
                        .format(column, table), (start, end, MAX_SECONDS)):
                    into[user] = into.get(user, 0.0) + seconds
        rows = [{"user": u, "core_hours": round(cpu.get(u, 0.0) / 3600, 2),
                 "gpu_hours": round(gpu.get(u, 0.0) / 3600, 2) if gpu else None} for u in set(cpu) | set(gpu)]
        return sorted(rows, key=lambda r: (-r["core_hours"], r["user"]))

    # ------------------------------------------------------------ disk-full forecast

    def add_fs(self, t, name, filesystems):
        """Remember how full the file systems are, once per hour. True if a row was written."""
        hour = int(t) // HOUR * HOUR
        with self._lock:
            if self._db is None or self._fs_hour.get(name) == hour or not filesystems:
                return False
            rows = [(name, fs["mount"], hour, fs["used"], fs["avail"]) for fs in filesystems[:MAX_FS]
                    if max(fs["used"], fs["avail"]) < 1 << 62]
            with self._db:
                self._db.executemany("INSERT OR REPLACE INTO fs_usage VALUES(?,?,?,?,?)", rows)
            self._fs_hour[name] = hour
            return True

    def forecasts(self, name, now=None):
        """{mount: days until full}; file systems without a trustworthy trend are left out."""
        now = time.time() if now is None else now
        points = {}
        for mount, t, used, avail in self._query(
                "SELECT mount, t, used, avail FROM fs_usage WHERE node=? AND t>? AND t<=? ORDER BY t",
                (name, now - FORECAST_WINDOW, now)):
            points.setdefault(mount, []).append((t, used, avail))
        out = {}
        for mount, rows in points.items():
            days = full_in_days(rows, now)
            if days is not None:
                out[mount] = days
        return out
