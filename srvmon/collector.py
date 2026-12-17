"""Polls every node once per interval and keeps the latest state in memory."""
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import history as history_mod
from . import jobs, parser, remote

DOWN_AFTER = 3              # consecutive failed polls
POWER_SECONDS = 60
JOBS_SECONDS = 15
POWER_WORKERS = 8

# Same shape as real metrics, so that readers need no special case for a silent node.
_NO_METRICS = {
    "system": {"os": None, "kernel": None, "cpu_model": None, "ncpu": None, "uptime": None},
    "load": None, "cpu": {"pct": None, "iowait": None, "cores": []},
    "mem": {"pct": None, "total": None, "used": None, "swap_total": None, "swap_used": None},
    "net": {"pct": None, "rx": None, "tx": None, "ifaces": []}, "io": {"read": None, "write": None},
    "fs": [], "gpus": [], "temp": None, "temps": [], "raid": [], "users": [], "failed_units": [],
}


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
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "collect.sh"), encoding="utf-8") as f:
            self._script = f.read()

    # ------------------------------------------------------------ public

    def start(self):
        if self.history is None:
            self.history = history_mod.History(os.path.join(self.cfg.data_dir, "history.db"),
                                               self.cfg.retention_days)
        size = min(self.cfg.workers, len(self._states))
        # Two lanes: failing nodes sit in timeouts, so they must not use up the workers of healthy ones.
        self._healthy = ThreadPoolExecutor(size)
        self._failing = ThreadPoolExecutor(size)
        self._power_pool = ThreadPoolExecutor(POWER_WORKERS)
        self._pools = [self._healthy, self._failing, self._power_pool]
        for target in (self._schedule, self._watch_jobs):
            t = threading.Thread(target=target, name="srvmon" + target.__name__)
            t.daemon = True
            t.start()
            self._threads.append(t)

    def stop(self):
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        for t in self._threads:
            t.join(15)
        for pool in self._pools:
            pool.shutdown(wait=True)        # bounded: every command has a timeout
        if self._own_history and self.history is not None:
            self.history.close()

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
        with self._cond:
            return [self._safe_json(self._states[n.name]) for n in self.cfg.nodes]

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
        else:
            out.update(_NO_METRICS, system=dict(s.system, uptime=None))
        out["power"] = self._power_json(s, state)
        out["jobs"] = self._jobs_on(node)
        out["alerts"] = alerts(self.cfg, out)
        if state == "up" and s.metrics.get("procs_total"):
            out["alerts"].append({"level": "warn", "text": "Process list cut: %d of %d shown"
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
        metrics = raw = None
        try:
            raw, error = self._sample(s.node)
            if raw is not None:
                metrics = parser.scrub(parser.derive(s.raw, raw))   # s.raw is only touched by this node's poll
        except Exception:
            error = "The node's data could not be processed"
            _log("%s: internal error\n%s" % (s.node.name, traceback.format_exc()))
        with self._cond:
            s.polling = False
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
        try:
            self.history.add(time.time(), s.node.name, metrics)
        except Exception as e:                          # a full disk must not stop monitoring
            _log("history not written: %s" % e)

    def _sample(self, node):
        """(raw sample, None) or (None, reason in plain words)."""
        timeout = self.cfg.ssh_timeout
        if node.local:
            rc, out, err = remote.run_argv(["/bin/sh", "-s"], input=self._script, timeout=timeout)
        else:
            rc, out, err = remote.run(self.cfg, node, "sh -s", input=self._script, timeout=timeout)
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


def alerts(cfg, n):
    """Alerts of one Node JSON, critical ones first. Unknown values never raise an alert."""
    out = []

    def check(value, limit, text, level="warn"):
        if value is not None and value >= limit:
            out.append({"level": level, "text": text % value})

    if n["state"] == "down":
        out.append({"level": "crit", "text": "Node is down: %s" % n["error"]})
    check(n["cpu"]["pct"], cfg.warn_cpu, "CPU use %.0f%%")
    check(n["mem"]["pct"], cfg.warn_mem, "Memory use %.0f%%")
    check(n["temp"], cfg.warn_temp, "Temperature %.0f C")
    for gpu in n["gpus"]:
        check(gpu["temp"], cfg.warn_temp, "GPU " + str(gpu["index"]) + " temperature %.0f C")
    for fs in n["fs"]:
        crit = fs["pct"] is not None and fs["pct"] >= cfg.crit_disk
        check(fs["pct"], cfg.warn_disk, "Disk " + fs["mount"].replace("%", "%%") + " %.0f%% full",
              "crit" if crit else "warn")
    for md in n["raid"]:
        if md["state"] == "degraded":
            out.append({"level": "crit", "text": "RAID %s is degraded" % md["name"]})
        elif md["state"] == "rebuilding":
            out.append({"level": "warn", "text": "RAID %s is rebuilding" % md["name"]})
    out.sort(key=lambda a: a["level"] != "crit")
    return out
