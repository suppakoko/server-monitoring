"""Polls every node once per interval and keeps the latest state in memory."""
import os
import random
import stat
import sys
import threading
import time
import traceback

from . import history as history_mod
from . import jobs, parser, remote

DOWN_AFTER = 3              # consecutive failed polls
POWER_SECONDS = 60
JOBS_SECONDS = 15
POWER_WORKERS = 8
SMART_SECONDS = 6 * 3600
SMART_AGAIN = 7 * 86400     # after "this node cannot do it"
SMART_RETRY = 3600          # after any other failure
SMART_KEEP = 24 * 3600      # older disk health is not shown
SMART_TIMEOUT = 180
SMART_WORKERS = 2
SMART_FILE = "/run/srvmon-smart/smart.txt"      # main node, written by srvmon-smart.timer
MAX_SMART_FILE = 4 * 1024 * 1024
# Nodes set up before 1.2 have a script without "smart". Look first, so that sudo is not called in
# vain and fills their log.
_ACTION = "/usr/local/sbin/srvmon-node-action"
SMART_COMMAND = "grep -q '^[[:space:]]*smart)' {0} 2>/dev/null || exit 90; exec sudo -n {0} smart".format(_ACTION)
_SUDO_REFUSED = ("password is required", "is not allowed to", "may not run sudo", "not in the sudoers",
                 "terminal is required", "must have a tty", "sudo: not found", "sudo: command not found")
FORECAST_WARN_DAYS = 7
STOP_SECONDS = 4

# Same shape as real metrics, so that readers need no special case for a silent node.
_NO_METRICS = {
    "system": {"os": None, "kernel": None, "cpu_model": None, "ncpu": None, "uptime": None},
    "load": None, "cpu": {"pct": None, "iowait": None, "cores": []},
    "mem": {"pct": None, "total": None, "used": None, "swap_total": None, "swap_used": None},
    "net": {"pct": None, "rx": None, "tx": None, "ifaces": []}, "io": {"read": None, "write": None},
    "fs": [], "gpus": [], "temp": None, "temps": [], "raid": [], "users": [], "failed_units": [],
}


def _same_machine(a, b):
    """Do two Node objects reach the same machine in the same way?"""
    keys = ("local", "address", "ssh_user", "ssh_port")
    return [getattr(a, k) for k in keys] == [getattr(b, k) for k in keys]


def _log(text):
    sys.stderr.write("collector: %s\n" % text)
    sys.stderr.flush()


class _NodeState(object):
    def __init__(self, node):
        self.node = node
        self.due = 0.0              # monotonic time of the next poll
        self.polling = False
        self.fails = 0
        self.error = None
        self.last_seen = None
        self.raw = None
        self.metrics = None
        self.system = _NO_METRICS["system"]
        self.processes = []
        self.power = "unknown"      # last BMC answer
        self.power_due = 0.0
        self.power_busy = False
        self.polls = 0              # finished polls
        self.round_polls = 0        # `polls` when the current round began
        self.forecast = {}          # mount -> days
        self.disks = None           # SMART
        self.disks_cut = False      # the last answer did not cover every disk
        self.disks_time = None      # monotonic time of that answer
        self.disk_times = {}        # disk -> monotonic time its health was last read
        self.smart_due = 0.0
        self.smart_busy = False
        self.smart_stamp = None     # main node: (mtime, size) of the file read last


class Collector(object):
    """Thread-safe. `history` defaults to <data_dir>/history.db, opened by start()."""

    def __init__(self, cfg, history=None):
        self.cfg = cfg
        self.history = history
        self._own_history = history is None
        self._states = {n.name: _NodeState(n) for n in cfg.nodes}
        self._cond = threading.Condition()
        self._stopping = False
        self._threads = []
        self._pools = []
        self._job_counts = None     # {host: n}, or None if there is no scheduler
        self._events = self._checks = None
        self._last_round = None     # monotonic
        self._cancel = threading.Event()        # ends running commands
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "collect.sh"), encoding="utf-8") as f:
            self._script = f.read()

    # ------------------------------------------------------------ public

    def start(self):
        if self.history is None:
            self.history = history_mod.History(os.path.join(self.cfg.data_dir, "history.db"),
                                               self.cfg.retention_days)
        self._healthy, self._failing = self._lanes()
        self._power_pool = remote.Workers(POWER_WORKERS)
        self._smart_pool = remote.Workers(SMART_WORKERS)
        self._pools += [self._power_pool, self._smart_pool]
        for target in (self._schedule, self._watch_jobs, self._watch_rounds):
            t = threading.Thread(target=target, name="srvmon" + target.__name__)
            t.daemon = True
            t.start()
            self._threads.append(t)

    def _lanes(self):
        """Two pools: failing nodes sit in timeouts, so they must not use up the workers of healthy ones."""
        pools = [remote.Workers(self.cfg.workers), remote.Workers(self.cfg.workers)]
        self._pools += pools
        return pools

    def stop(self):
        """Ends running commands and returns within STOP_SECONDS. What cannot be ended (ipmitool, a
        scheduler query) is left behind in threads that write nothing any more."""
        deadline = time.monotonic() + STOP_SECONDS
        self._cancel.set()
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        for pool in self._pools:
            pool.close()
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
        for pool in self._pools:
            pool.join(deadline)
        if self._own_history and self.history is not None:
            self.history.close()

    def attach(self, events, checks=None):
        """Feed `events` (events.Events) after every round, with the results of `checks` (checks.Checks)."""
        self._events, self._checks = events, checks

    def last_round(self):
        """Epoch when the last round of polls finished, or None. Not disturbed by clock changes."""
        with self._cond:
            if self._last_round is None:
                return None
            return time.time() - (time.monotonic() - self._last_round)

    def reload(self, cfg):
        """Use a new configuration: new nodes are polled at once, removed ones forgotten, and nodes
        that are still the same machine keep their state."""
        with self._cond:
            workers, self.cfg = self.cfg.workers, cfg
            states = {}
            for node in cfg.nodes:
                old = self._states.get(node.name)
                if old is not None and _same_machine(old.node, node):
                    if (old.node.bmc_address, old.node.bmc_user) != (node.bmc_address, node.bmc_user):
                        old.power, old.power_due = "unknown", 0.0
                    old.node = node
                    old.due = min(old.due, time.monotonic() + cfg.interval)
                    states[node.name] = old
                else:
                    states[node.name] = _NodeState(node)
            self._states = states
            if self.history is not None:
                self.history.retention = cfg.retention_days * 86400
            if cfg.workers != workers and self._threads and not self._stopping:
                for pool in (self._healthy, self._failing):
                    pool.close()                            # what it has taken on still gets done
                self._healthy, self._failing = self._lanes()
            self._cond.notify_all()

    def refresh(self, name):
        """Poll this node as soon as possible. False if there is no such node."""
        with self._cond:
            state = self._states.get(name)
            if state is None:
                return False
            state.due = state.power_due = 0.0
            self._cond.notify_all()
            return True

    def processes(self, name):
        with self._cond:
            state = self._states.get(name)
            return list(state.processes) if state else []

    def snapshot(self):
        """Node JSON of every node, in configuration order."""
        maintenance = self._maintenance()
        with self._cond:
            nodes = [self._safe_json(self._states[n.name]) for n in self.cfg.nodes]
        for n in nodes:
            n["maintenance"] = maintenance.get(n["name"])
        return nodes

    def _maintenance(self):
        try:
            return self._events.maintenance() if self._events is not None else {}
        except Exception as e:
            _log("maintenance not known: %s" % e)
            return {}

    # ------------------------------------------------------------ Node JSON

    def _safe_json(self, s):
        """One node's bad data must not take the whole page down."""
        try:
            return parser.scrub(self._node_json(s))
        except Exception:
            _log("%s: unusable data\n%s" % (s.node.name, traceback.format_exc()))
            broken = _NodeState(s.node)
            broken.error = "The node sent data that could not be used"
            return self._node_json(broken)

    def _node_json(self, s):
        node = s.node
        if s.fails >= DOWN_AFTER:
            state = "down"
        else:
            state = "up" if s.metrics else "unknown"
        out = {"name": node.name, "label": node.label, "role": node.role, "group": node.group,
               "address": node.address, "state": state, "error": None if state == "up" else s.error,
               "last_seen": s.last_seen}
        if s.metrics and state == "up":
            out.update((k, s.metrics[k]) for k in _NO_METRICS)
            out["fs"] = [dict(f, full_in_days=s.forecast.get(f["mount"])) for f in s.metrics["fs"]]
            fresh = s.disks_time is not None and time.monotonic() - s.disks_time < SMART_KEEP
            out["disks"] = s.disks if fresh else None
            out["disks_cut"] = fresh and s.disks_cut
        else:
            out.update(_NO_METRICS, system=dict(s.system, uptime=None), disks=None, disks_cut=False)
        out["power"] = self._power_json(s, state)
        out["jobs"] = self._jobs_on(node)
        out["alerts"] = alerts(self.cfg, out, node)
        if state == "up" and s.metrics.get("procs_total"):
            out["alerts"].append({"level": "warn", "key": "procs_cut", "text": "Process list cut: %d of %d shown"
                                  % (len(s.processes), s.metrics["procs_total"])})
        return out

    def _power_json(self, s, state):
        try:
            from . import power
            can = power.capabilities(self.cfg, s.node)
        except Exception:
            can = {}
        out = {k: bool(can.get(k)) for k in ("on", "shutdown", "reboot", "off", "reset")}
        # A node that answers is on, whatever an older BMC answer said. Silence proves nothing.
        out["status"] = "on" if state == "up" else s.power
        return out

    def _jobs_on(self, node):
        if self._job_counts is None:
            return None
        names = {node.name.split(".")[0]}
        if not node.local and not node.address.replace(".", "").isdigit():
            names.add(node.address.split(".")[0])
        return max(self._job_counts.get(n, 0) for n in names)

    # ------------------------------------------------------------ scheduling

    def _schedule(self):
        with self._cond:
            while not self._stopping:
                now = time.monotonic()
                wake = now + 1.0
                for s in self._states.values():
                    if not s.polling:
                        if s.due <= now:
                            s.polling = True
                            s.due = s.due + self.cfg.interval if s.due + self.cfg.interval > now \
                                else now + self.cfg.interval
                            (self._failing if s.fails else self._healthy).submit(self._guard, self._poll, s)
                        else:
                            wake = min(wake, s.due)
                    if s.node.bmc_address and not s.power_busy and s.power_due <= now:
                        s.power_busy = True
                        s.power_due = now + POWER_SECONDS
                        self._power_pool.submit(self._guard, self._poll_power, s)
                    if s.metrics and not s.fails and not s.smart_busy and s.smart_due <= now:
                        s.smart_busy = True
                        # Spread over half an hour, so that all nodes do not read their disks at once.
                        s.smart_due = now + (60 if s.node.local else SMART_SECONDS - random.uniform(0, 1800))
                        self._smart_pool.submit(self._guard, self._poll_smart, s)
                self._cond.wait(max(0.01, wake - now))

    @staticmethod
    def _guard(func, state):
        try:
            func(state)
        except Exception:
            _log("%s: internal error\n%s" % (state.node.name, traceback.format_exc()))

    def _poll(self, s):
        if self._stopping:
            return
        node = s.node
        metrics = raw = None
        try:
            raw, error = self._sample(node)
            if raw is not None:
                metrics = parser.scrub(parser.derive(s.raw, raw))   # s.raw is only touched by this node's poll
            elif self._stopping:
                return                                  # cut off by stop(), not a failure
        except Exception:
            error = "The node's data could not be processed"
            _log("%s: internal error\n%s" % (s.node.name, traceback.format_exc()))
        with self._cond:
            s.polling = False
            s.polls += 1
            if self._states.get(node.name) is not s:
                return                                  # removed or replaced by reload()
            if metrics is not None:
                s.raw, s.fails, s.error, s.last_seen = raw, 0, None, time.time()
                s.processes = metrics.pop("processes")
                s.metrics, s.system = metrics, metrics["system"]
            else:
                s.fails += 1
                s.error = error
                if s.fails >= DOWN_AFTER:
                    s.metrics, s.processes = None, []
                if s.fails == DOWN_AFTER:
                    _log("%s is down: %s" % (s.node.name, error))
            self._cond.notify_all()
        if self._stopping:
            return                                      # the database may be closed by now
        try:
            now = time.time()
            self.history.add(now, node.name, metrics)
            if metrics is not None and (self.history.add_fs(now, node.name, metrics["fs"]) or s.polls == 1):
                s.forecast = self.history.forecasts(node.name, now)
        except Exception as e:                          # a full disk must not stop monitoring
            _log("history not written: %s" % e)

    def _sample(self, node):
        """(raw sample, None) or (None, reason in plain words)."""
        timeout = self.cfg.ssh_timeout
        if node.local:
            rc, out, err = remote.run_argv(["/bin/sh", "-s"], input=self._script, timeout=timeout,
                                           cancel=self._cancel)
        else:
            rc, out, err = remote.run(self.cfg, node, "sh -s", input=self._script, timeout=timeout,
                                      cancel=self._cancel)
        if rc != 0:
            return None, remote.explain(rc, err)
        try:
            return parser.parse(out), None
        except parser.ParseError as e:
            return None, "The node answered, but its data was not usable: %s" % e

    def _poll_power(self, s):
        status = "unknown"
        try:
            from . import power
            status = power.status(self.cfg, s.node)[0]
        finally:
            with self._cond:
                s.power = status if status in ("on", "off") else "unknown"
                s.power_busy = False

    def _poll_smart(self, s):
        disks, again = None, None
        try:
            disks, again = self._smart_local(s) if s.node.local else self._smart_remote(s.node)
        finally:
            with self._cond:
                s.smart_busy = False
                if again:
                    s.smart_due = time.monotonic() + again
                if disks is not None:
                    # A sleeping disk is not woken up, and one may fail to answer in time. Both say
                    # nothing about its health: keep what is known.
                    before = {d["name"]: d for d in s.disks or []}
                    s.disks_cut = getattr(disks, "cut", False)
                    if s.disks_cut:             # disks it did not get to are there, only not read
                        for name in set(before) - {d["name"] for d in disks}:
                            disks.append(dict(before[name], health="unknown", temp=None, wear_pct=None, hours=None))
                    # Only bad news is kept without limit.
                    now, times = time.monotonic(), {}
                    for i, d in enumerate(disks):
                        old, then = before.get(d["name"]), s.disk_times.get(d["name"])
                        if d["health"] != "unknown":
                            times[d["name"]] = now
                        elif old and then is not None and d["model"] in (None, old["model"]) \
                                and (old["health"] != "ok" or now - then < SMART_KEEP):
                            disks[i] = dict(old, temp=d["temp"])
                            times[d["name"]] = then
                    s.disks, s.disks_time, s.disk_times = disks, now, times

    def _smart_remote(self, node):
        """(disks or None, seconds to the next try or None for the usual time)."""
        rc, out, err = remote.run(self.cfg, node, SMART_COMMAND, timeout=SMART_TIMEOUT, cancel=self._cancel)
        if rc == 90 or (rc != 0 and any(text in err.lower() for text in _SUDO_REFUSED)):
            return None, SMART_AGAIN
        if rc != 0 or out.rstrip()[-5:] != "@@end":
            return None, SMART_RETRY
        return parser.parse_smart(out), None

    @staticmethod
    def _smart_local(s):
        """The main node's disks from the file that a root timer leaves; read only when it has changed."""
        try:
            fd = os.open(SMART_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        except OSError:
            return None, None
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            stamp = (info.st_mtime, info.st_size)
            if not stat.S_ISREG(info.st_mode) or stamp == s.smart_stamp \
                    or time.time() - info.st_mtime > SMART_KEEP:
                return None, None
            s.smart_stamp = stamp
            return parser.parse_smart(f.read(MAX_SMART_FILE).decode("utf-8", "replace")), None

    def _watch_rounds(self):
        """A round is over when every node was polled once more, or after one interval if at least one
        was: a few nodes stuck in timeouts must not hold up the events of all others."""
        with self._cond:
            begun = time.monotonic()
            while not self._stopping:
                done = [s.polls > s.round_polls for s in self._states.values()]
                left = begun + self.cfg.interval - time.monotonic()
                if not all(done) and (left > 0 or not any(done)):
                    self._cond.wait(left if left > 0 else 1.0)
                    continue
                self._last_round = time.monotonic()
                begun = self._last_round
                for s in self._states.values():
                    s.round_polls = s.polls
                self._cond.release()
                try:
                    self._feed_events()
                finally:
                    self._cond.acquire()

    def _feed_events(self):
        if self._events is None:
            return
        try:
            found = self._checks.snapshot() if self._checks is not None else []
            self._events.update(self.snapshot(), found, time.time())
        except Exception:
            _log("events: internal error\n%s" % traceback.format_exc())

    def _watch_jobs(self):
        while True:
            try:
                result = jobs.list_jobs(self.cfg)
                counts = jobs.count_by_host(result["jobs"]) if result["scheduler"] and not result["error"] else None
            except Exception as e:
                _log("job list failed: %s" % e)
                counts = None
            with self._cond:
                self._job_counts = counts
                end = time.monotonic() + JOBS_SECONDS
                while not self._stopping and time.monotonic() < end:
                    self._cond.wait(end - time.monotonic())
                if self._stopping:
                    return


def alerts(cfg, n, node=None):
    """Alerts of one Node JSON, critical ones first. Unknown values never raise an alert.

    `key` names the problem and never contains a changing number; `node` may have its own limits."""
    out = []

    def limit(key):
        value = getattr(node, key, None)
        return getattr(cfg, key) if value is None else value

    def add(level, key, text):
        out.append({"level": level, "key": key, "text": text})

    if n["state"] == "down":
        add("crit", "down", "Node is down: %s" % n["error"])
    for key, value, warn, text in (("cpu", n["cpu"]["pct"], "warn_cpu", "CPU use %.0f%%"),
                                   ("mem", n["mem"]["pct"], "warn_mem", "Memory use %.0f%%"),
                                   ("temp", n["temp"], "warn_temp", "Temperature %.0f C")):
        if value is not None and value >= limit(warn):
            add("warn", key, text % value)
    for gpu in n["gpus"]:
        if gpu["temp"] is not None and gpu["temp"] >= limit("warn_temp"):
            add("warn", "gpu_temp:%d" % gpu["index"], "GPU %d temperature %.0f C" % (gpu["index"], gpu["temp"]))
    for fs in n["fs"]:
        if fs["pct"] is not None and fs["pct"] >= min(limit("warn_disk"), limit("crit_disk")):
            add("crit" if fs["pct"] >= limit("crit_disk") else "warn", "disk:" + fs["mount"],
                "Disk %s %.0f%% full" % (fs["mount"], fs["pct"]))
        days = fs.get("full_in_days")
        if days is not None and days <= FORECAST_WARN_DAYS:
            add("warn", "disk_forecast:" + fs["mount"],
                "Disk %s will be full in about %d days at the present rate" % (fs["mount"], round(days)))
    for md in n["raid"]:
        if md["state"] == "degraded":
            add("crit", "raid:" + md["name"], "RAID %s is degraded" % md["name"])
        elif md["state"] == "rebuilding":
            add("warn", "raid:" + md["name"], "RAID %s is rebuilding" % md["name"])
    for d in n.get("disks") or []:
        if d["health"] == "failing":
            add("crit", "smart:" + d["name"], "Disk %s reports that it is failing (SMART)" % d["name"])
        elif d["health"] == "warn":
            add("warn", "smart:" + d["name"], "Disk %s shows signs of wear or errors (SMART)" % d["name"])
    out.sort(key=lambda a: a["level"] != "crit")
    return out
