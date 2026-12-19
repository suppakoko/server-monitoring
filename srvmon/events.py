"""Turns the alerts of every round into events that open, get worse and end, and survive a restart.

Alerts flicker; events do not. An event opens after OPEN_AFTER bad rounds in a row and ends after
CLOSE_AFTER good ones. Not knowing is neither: while a node is silent, or a value could not be read,
the event stays as it is. A thing that has vanished from the data of a node that answers (a dead disk,
an unmounted file system) did not get better either: after a day its event ends as "lost", and for a
disk or array in a critical state only an administrator can end it.
"""
import os
import sqlite3
import sys
import threading
import time

OPEN_AFTER = 2
CLOSE_AFTER = 3
REOPEN_QUIET = 600          # an event coming back sooner than this is the same event and not announced at once
CALM = 3600                 # after this long at the lower level, getting worse is news again
FORGET = 86400              # something gone from the data for this long ends its event as lost
LOST_TEXT = " (no longer reported)"
TEXT_EVERY = 300            # the numbers in a text change all the time; write them at most this often
MAX_OPEN = 50               # per target
MAX_CLOSED = 2000           # per target
MAX_LIST = 1000
MAX_TEXT, MAX_NOTE = 300, 500
_RANK = {"warn": 1, "crit": 2}
_COLUMNS = ("id", "target", "kind", "key", "level", "text", "started", "ended", "ack_user", "ack_time",
            "ack_note", "told", "told_at", "calm_since", "outcome", "ack_level")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, target TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, level TEXT NOT NULL,
  text TEXT NOT NULL, started REAL NOT NULL, ended REAL, ack_user TEXT, ack_time REAL, ack_note TEXT,
  told INTEGER NOT NULL, told_at REAL, calm_since REAL, outcome TEXT, ack_level INTEGER);
CREATE INDEX IF NOT EXISTS events_target ON events(kind, target, ended);
CREATE INDEX IF NOT EXISTS events_ended ON events(ended);
CREATE TABLE IF NOT EXISTS maintenance(target TEXT PRIMARY KEY, until REAL NOT NULL, user TEXT, reason TEXT);
"""


def _log(text):
    sys.stderr.write("events: %s\n" % text)
    sys.stderr.flush()


def _clip(text, limit):
    return "".join(c if c.isprintable() else " " for c in str(text or ""))[:limit]


def _known(kind, target, key):
    """What this round says about `key` when there is no alert for it: "good" (measured and fine),
    "gone" (the node answers, but has no such thing any more) or "unknown" (not read this time)."""
    if target.get("state") != "up":
        return "unknown"
    name, _, item = key.partition(":")
    if kind == "check":
        return "good" if name == "down" or target.get("cert_days") is not None else "gone"
    if name in ("cpu", "mem"):
        return "good" if (target.get(name) or {}).get("pct") is not None else "unknown"
    if name == "temp":
        return "good" if target.get("temp") is not None else "gone"
    if name == "gpu_temp":
        found = [g["temp"] for g in target.get("gpus") or [] if str(g["index"]) == item]
    elif name in ("disk", "disk_forecast"):
        found = [f["pct"] for f in target.get("fs") or [] if f["mount"] == item]
        if not target.get("fs"):
            return "unknown"                    # df gave nothing at all
    elif name == "raid":
        found = [r["state"] for r in target.get("raid") or [] if r["name"] == item]
    elif name == "smart":
        if target.get("disks") is None:
            return "unknown"                    # no reading, which is not the same as no disk
        found = [None if d["health"] == "unknown" else d["health"] for d in target["disks"] if d["name"] == item]
        if not found and target.get("disks_cut"):
            return "unknown"                    # the node had no time for all of its disks
    else:
        return "good"
    return "gone" if not found else "unknown" if found[0] is None else "good"


class Events(object):
    """Thread-safe. If the database cannot be written (full disk), events go on in memory and are
    written once it works again."""

    def __init__(self, path, cfg, on_change=None):
        self.on_change = on_change          # called as (event dict, kind), never under the lock
        self._lock = threading.RLock()
        self._counts = {}                   # (kind, target, key) -> [bad rounds, first bad time]
        self._good = {}                     # event id -> [good rounds, first good time]
        self._missing = {}                  # event id -> [rounds, first time, "gone" or "unknown"]
        self._told_before = {}              # event id -> level told before it ended and came back
        self._seen = {}                     # (kind, target) -> time stamp of the sample judged last
        self._dirty = {}                    # event id -> row still to be written
        self._saved_text = {}               # event id -> when its text was written
        self._broken = False
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, timeout=5, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        have = {r[1] for r in self._db.execute("PRAGMA table_info(events)")}
        with self._db:
            if "ack_level" not in have:
                self._db.execute("ALTER TABLE events ADD COLUMN ack_level INTEGER")
            if "outcome" not in have:
                self._db.execute("ALTER TABLE events ADD COLUMN outcome TEXT")
            self._db.execute("UPDATE events SET outcome = CASE WHEN text LIKE '%' || ? THEN 'lost' ELSE 'solved' END"
                             " WHERE ended IS NOT NULL AND outcome IS NULL", (LOST_TEXT,))
        self._next_id = (self._db.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0) + 1
        self._open = {}                     # (kind, target, key) -> row dict
        for row in self._db.execute("SELECT %s FROM events WHERE ended IS NULL" % ", ".join(_COLUMNS)):
            e = dict(zip(_COLUMNS, row))
            self._open[(e["kind"], e["target"], e["key"])] = e
        self._maintenance = {t: {"until": u, "user": w, "reason": r} for t, u, w, r in
                             self._db.execute("SELECT target, until, user, reason FROM maintenance")}
        self.reload(cfg)

    def close(self):
        with self._lock:
            if self._db is not None:
                for e in self._open.values():
                    self._dirty[e["id"]] = e
                self._save()
                self._db.close()
                self._db = None

    def reload(self, cfg):
        """Use a new configuration. Events of targets that are gone end without a message."""
        with self._lock:
            self._repeat = max(0, getattr(cfg, "notify_repeat_hours", 24)) * 3600.0
            exist = {("node", n.name) for n in cfg.nodes}
            exist |= {("check", c.name) for c in getattr(cfg, "checks", None) or []}
            for key, e in list(self._open.items()):
                if key[:2] not in exist:
                    self._end(e, time.time(), "lost")
            for store in (self._counts, self._seen):
                for key in [k for k in store if k[:2] not in exist]:
                    del store[key]
            for name in [n for n in self._maintenance if n not in {t for _, t in exist}]:
                self._drop_maintenance(name)
            self._save()

    # ------------------------------------------------------------ rounds

    def update(self, nodes, checks, now):
        """Judge one round: Node JSON and check JSON lists, as from the snapshots."""
        news = []
        with self._lock:
            for name in [n for n, m in self._maintenance.items() if m["until"] <= now]:
                self._drop_maintenance(name)
            for kind, targets in (("node", nodes), ("check", checks)):
                for target in targets:
                    self._judge(kind, target, now, news)
            for e in list(self._open.values()):
                self._announce(e, now, news)
            self._save()
        self._tell(news)

    def _tell(self, news):
        for event, what in news:
            if self.on_change is not None:
                try:
                    self.on_change(event, what)
                except Exception as e:
                    _log("notification failed: %s" % type(e).__name__)

    def _judge(self, kind, target, now, news):
        name, state = target["name"], target.get("state")
        if state not in ("up", "down"):
            return
        stamp = target.get("last_seen" if kind == "node" else "checked")
        if state == "up" or kind == "check":
            # The same sample must not count twice (slow node, check with a long interval).
            if stamp is not None and self._seen.get((kind, name)) == (state, stamp):
                return
            self._seen[(kind, name)] = (state, stamp)
        alerts = {}
        for a in target.get("alerts") or []:
            key = _clip(a.get("key"), 1100)
            if key and a.get("level") in _RANK and key not in alerts:
                alerts[key] = a
        for key, a in alerts.items():
            self._bad((kind, name, key), a, now)
        for ident in [i for i in self._counts if i[:2] == (kind, name) and i[2] not in alerts]:
            del self._counts[ident]
        for ident, e in [(i, e) for i, e in self._open.items() if i[:2] == (kind, name) and i[2] not in alerts]:
            about = _known(kind, target, ident[2])
            if about == "good":
                self._missing.pop(e["id"], None)
                good = self._good.setdefault(e["id"], [0, now])
                good[0] += 1
                if good[0] >= CLOSE_AFTER:
                    self._finish(e, good[1], now, news, "solved")
            elif state == "up":
                self._good.pop(e["id"], None)
                missing = self._missing.get(e["id"])
                if missing is None or missing[2] != about or missing[1] > now:
                    missing = self._missing[e["id"]] = [0, now, about]
                missing[0] += 1
                if about == "gone" and now - missing[1] >= FORGET and not self._stays(e):
                    self._finish(e, now, now, news, "lost")

    @staticmethod
    def _stays(e):
        """Is this too serious to end just because the disk or array has vanished?"""
        return e["level"] == "crit" and e["key"].startswith(("smart:", "raid:"))

    def _unreported(self, e, now):
        """Has the thing been missing long enough to say so, and to let an administrator end the event?
        A value that could not be read counts only after a day."""
        rounds, since, about = self._missing.get(e["id"], (0, now, None))
        return rounds >= CLOSE_AFTER if about == "gone" else about is not None and now - since >= FORGET

    def _bad(self, ident, alert, now):
        e = self._open.get(ident)
        text = _clip(alert.get("text"), MAX_TEXT)
        if e is None:
            count = self._counts.setdefault(ident, [0, now])
            count[0] += 1
            if count[0] >= OPEN_AFTER and len([1 for i in self._open if i[:2] == ident[:2]]) < MAX_OPEN:
                del self._counts[ident]
                self._start(ident, alert["level"], text, count[1], now)
            return
        self._good.pop(e["id"], None)
        self._missing.pop(e["id"], None)
        if alert["level"] == e["level"]:
            self._counts.pop(ident, None)
        else:
            count = self._counts.setdefault(ident, [0, now])
            count[0] += 1
            if count[0] >= (OPEN_AFTER if _RANK[alert["level"]] > _RANK[e["level"]] else CLOSE_AFTER):
                del self._counts[ident]
                e["level"] = alert["level"]
                e["calm_since"] = now if alert["level"] == "warn" else None
                self._dirty[e["id"]] = e
        if text != e["text"]:
            e["text"] = text
            if not 0 <= now - self._saved_text.get(e["id"], 0) < TEXT_EVERY:
                self._dirty[e["id"]] = e

    def _start(self, ident, level, text, started, now):
        """A new event, or the previous one again if it ended only moments ago."""
        e = None
        try:
            row = self._db.execute("SELECT %s FROM events WHERE kind=? AND target=? AND key=? AND ended IS NOT NULL"
                                   " ORDER BY ended DESC LIMIT 1" % ", ".join(_COLUMNS), ident).fetchone()
            if row and 0 <= now - row[_COLUMNS.index("ended")] < REOPEN_QUIET:
                e = dict(zip(_COLUMNS, row), level=level, text=text, ended=None, outcome=None)
        except sqlite3.Error as error:
            self._complain(error)
        if e is None:
            e = dict.fromkeys(_COLUMNS)
            e.update(id=self._next_id, kind=ident[0], target=ident[1], key=ident[2], level=level, text=text,
                     started=started, told=0)
            self._next_id += 1
        else:
            # told_at stays: it delays the next message, see _announce
            self._told_before[e["id"]], e["told"] = e["told"], 0
        self._open[ident] = e
        self._dirty[e["id"]] = e

    def _finish(self, e, ended, now, news, outcome):
        self._end(e, ended, outcome)
        if e["told"] and not self._quiet(e, now):
            news.append((self._public(e), "resolved" if outcome == "solved" else "lost"))

    def _end(self, e, ended, outcome):
        e["ended"], e["outcome"] = ended, outcome
        if outcome == "lost" and not e["text"].endswith(LOST_TEXT):
            e["text"] = e["text"][:MAX_TEXT - len(LOST_TEXT)] + LOST_TEXT
        self._open.pop((e["kind"], e["target"], e["key"]), None)
        for store in (self._good, self._missing, self._saved_text, self._told_before):
            store.pop(e["id"], None)
        self._counts.pop((e["kind"], e["target"], e["key"]), None)
        self._dirty[e["id"]] = e

    # ------------------------------------------------------------ messages

    def _quiet(self, e, now):
        m = self._maintenance.get(e["target"])
        return bool(m and m["until"] > now)

    def _announce(self, e, now, news):
        """Decide whether this open event needs a message now. What is held back during maintenance
        comes afterwards, if the problem is still there."""
        if self._quiet(e, now):
            return
        rank, acked = _RANK[e["level"]], e["ack_time"] is not None
        if e["told_at"] is not None and e["told_at"] > now:
            e["told_at"] = now                              # the clock was set back
        what = None
        if e["told"] == 0 and acked:
            if rank > (e["ack_level"] or 0):                # worse than what somebody took on
                what = "worse"
        elif e["told"] == 0:
            if e["told_at"] is not None and now - e["told_at"] < REOPEN_QUIET \
                    and rank <= self._told_before.get(e["id"], 0):
                return
            what = "opened"
        elif rank > e["told"]:
            what = "worse"
        elif rank < e["told"]:
            if e["calm_since"] is not None and now - e["calm_since"] >= CALM:
                e["told"] = rank
                self._dirty[e["id"]] = e
            return
        elif self._repeat and not acked and now - e["told_at"] >= self._repeat:
            what = "reminder"
        if what:
            e["told"], e["told_at"] = rank, now
            self._dirty[e["id"]] = e
            news.append((self._public(e), what))

    # ------------------------------------------------------------ storage

    def _complain(self, error):
        if not self._broken:
            _log("database not usable, keeping events in memory: %s" % error)
        self._broken = True

    def _save(self):
        if not self._dirty or self._db is None:
            return
        try:
            with self._db:
                for e in self._dirty.values():
                    self._db.execute("INSERT OR REPLACE INTO events(%s) VALUES(%s)" % (
                        ", ".join(_COLUMNS), ", ".join("?" * len(_COLUMNS))), [e[c] for c in _COLUMNS])
                for kind, target in {(e["kind"], e["target"]) for e in self._dirty.values() if e["ended"]}:
                    self._db.execute("DELETE FROM events WHERE kind=? AND target=? AND ended IS NOT NULL AND id NOT IN"
                                     " (SELECT id FROM events WHERE kind=? AND target=? AND ended IS NOT NULL"
                                     " ORDER BY ended DESC LIMIT ?)", (kind, target, kind, target, MAX_CLOSED))
        except sqlite3.Error as error:
            self._complain(error)
            if len(self._dirty) > 5000:     # bounded, even if the disk stays full for weeks
                self._dirty = {i: e for i, e in self._dirty.items() if e["ended"] is None}
            return
        now = time.time()
        self._saved_text.update((i, now) for i, e in self._dirty.items() if e["ended"] is None)
        self._dirty, self._broken = {}, False

    # ------------------------------------------------------------ queries and commands

    def _public(self, e, now=None):
        out = {k: e[k] for k in ("id", "target", "kind", "key", "level", "text", "started", "ended", "outcome")}
        out["closable"] = e["ended"] is None and self._unreported(e, time.time() if now is None else now)
        if out["closable"]:
            out["text"] = e["text"][:MAX_TEXT - len(LOST_TEXT)] + LOST_TEXT
        out["ack"] = None if e["ack_time"] is None else \
            {"user": e["ack_user"], "time": e["ack_time"], "note": e["ack_note"]}
        return out

    def list(self, state="open", days=30, now=None):
        """Newest first, at most 1000. "open": all open ones; "all": also those that ended in the last `days`."""
        now = time.time() if now is None else now
        with self._lock:
            found = {e["id"]: self._public(e, now) for e in self._open.values()}
            if state != "open" and self._db is not None:
                try:
                    rows = self._db.execute("SELECT %s FROM events WHERE ended >= ? ORDER BY ended DESC LIMIT ?"
                                            % ", ".join(_COLUMNS), (now - days * 86400.0, MAX_LIST)).fetchall()
                except sqlite3.Error as error:
                    self._complain(error)
                    rows = []
                for e in [dict(zip(_COLUMNS, r)) for r in rows] + [e for e in self._dirty.values() if e["ended"]]:
                    found.setdefault(e["id"], self._public(e))
        return sorted(found.values(), key=lambda e: (-e["started"], -e["id"]))[:MAX_LIST]

    def ack(self, event_id, user, note="", now=None):
        """Someone takes care of it: no more reminders. Returns the event, or None if it is not open."""
        with self._lock:
            for e in self._open.values():
                if e["id"] == event_id:
                    now = time.time() if now is None else now
                    e.update(ack_user=_clip(user, 64), ack_time=now, ack_note=_clip(note, MAX_NOTE))
                    e["ack_level"] = _RANK[e["level"]]
                    if _RANK[e["level"]] > e["told"]:       # whoever acknowledges it knows about it
                        e.update(told=_RANK[e["level"]], told_at=now)
                    self._dirty[e["id"]] = e
                    self._save()
                    return self._public(e, now)
        return None

    def close_event(self, event_id, user, note="", now=None):
        """End an event about something that is no longer reported (`closable`), e.g. after a dead disk
        was taken out. Returns the event with outcome "lost", or None if it is not open or not closable."""
        news = []
        with self._lock:
            now = time.time() if now is None else now
            e = next((e for e in self._open.values() if e["id"] == event_id), None)
            if e is None or not self._unreported(e, now):
                return None
            e.update(ack_user=_clip(user, 64), ack_time=now, ack_note=_clip(note, MAX_NOTE),
                     ack_level=_RANK[e["level"]])
            self._finish(e, now, now, news, "lost")
            self._save()
            closed = self._public(e, now)
        self._tell(news)
        return closed

    def set_maintenance(self, names, until, user, reason=""):
        """No messages about these targets (nodes and checks) before `until` (epoch). 0 or None ends it."""
        with self._lock:
            for name in names:
                if not until:
                    self._drop_maintenance(name)
                    continue
                m = {"until": float(until), "user": _clip(user, 64), "reason": _clip(reason, 200)}
                self._maintenance[name] = m
                self._sql("INSERT OR REPLACE INTO maintenance VALUES(?,?,?,?)",
                          (name, m["until"], m["user"], m["reason"]))

    def maintenance(self, now=None):
        """{target: {until, user, reason}}"""
        now = time.time() if now is None else now
        with self._lock:
            return {n: dict(m) for n, m in self._maintenance.items() if m["until"] > now}

    def _drop_maintenance(self, name):
        if self._maintenance.pop(name, None) is not None:
            self._sql("DELETE FROM maintenance WHERE target=?", (name,))

    def _sql(self, statement, args):
        try:
            with self._db:
                self._db.execute(statement, args)
        except sqlite3.Error as error:
            self._complain(error)
