"""Append-only audit trail: one JSON object per line. Never passwords.

<data_dir>/audit.log holds what was done; <data_dir>/audit-refused.log holds refused attempts.
Two files, because anybody can produce refusals without limit, and rotation must never let those
push out the record of a real action.
"""
import collections
import json
import os
import sys
import threading
import time

MAX_BYTES = 10 * 1024 * 1024        # then rotated, so that the disk cannot fill up
KEEP = 5
MAX_REFUSED = 50                    # at most this many of the 200 entries shown
SAME_PER_MINUTE = 10                # identical refusals written per minute; the rest is only counted
MAX_KEYS = 1000
_lock = threading.Lock()
_repeats = collections.OrderedDict()    # (path, user, ip, action, result) -> [window start, count]


def _path(cfg, refused=False):
    return os.path.join(cfg.data_dir, "audit-refused.log" if refused else "audit.log")


def _clean(value):
    return "".join(c if c.isprintable() else "?" for c in str(value if value is not None else ""))[:300]


def log(cfg, user, ip, action, target, result):
    """Never raises: a full disk must not block a shutdown. The line then goes to stderr (journal)."""
    entry = {"time": int(time.time()), "user": _clean(user), "ip": _clean(ip), "action": _clean(action),
             "target": _clean(target), "result": _clean(result)}
    refused = entry["result"].startswith("refused")
    path = _path(cfg, refused)
    with _lock:
        if refused:
            _summarise(entry["time"])
            key = (path, entry["user"], entry["ip"], entry["action"], entry["result"])
            seen = _repeats.setdefault(key, [entry["time"], 0])
            seen[1] += 1
            if seen[1] > SAME_PER_MINUTE:
                return
        _write(path, entry)


def _summarise(now):
    """Close finished one-minute windows; write one line for the repeats that were only counted."""
    while _repeats:
        key, (start, count) = next(iter(_repeats.items()))
        if 0 <= now - start < 60 and len(_repeats) < MAX_KEYS:
            return
        del _repeats[key]
        if count > SAME_PER_MINUTE:
            path, user, ip, action, result = key
            _write(path, {"time": now, "user": user, "ip": ip, "action": action, "target": "",
                          "result": "%s (%d more like this)" % (result, count - SAME_PER_MINUTE)})


def _write(path, entry):
    line = json.dumps(entry, sort_keys=True) + "\n"
    try:
        if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
            for i in range(KEEP - 1, 0, -1):
                if os.path.exists("%s.%d" % (path, i)):
                    os.replace("%s.%d" % (path, i), "%s.%d" % (path, i + 1))
            os.replace(path, path + ".1")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("ascii"))
        finally:
            os.close(fd)
    except OSError as e:
        sys.stderr.write("srvmon: audit log not writable (%s): %s" % (e, line))


def read(cfg, limit=200):
    """Newest first. Refused attempts get a limited share, so they cannot hide the actions."""
    with _lock:
        _summarise(int(time.time()))
    refused = _tail(_path(cfg, True), min(MAX_REFUSED, limit))
    done = _tail(_path(cfg), limit - len(refused))
    return sorted(done + refused, key=lambda e: e.get("time", 0), reverse=True)


def _tail(path, limit):
    entries = []
    for path in (path, path + ".1"):
        try:
            with open(path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - limit * 2048))     # a line is at most about 2 KB here
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                entry = json.loads(line.decode("ascii"))
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            if len(entries) >= limit:
                return entries
    return entries
