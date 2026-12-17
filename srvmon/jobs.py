"""Queue of the batch scheduler on the main node: Slurm, or PBS / Torque / OpenPBS."""
import os
import re
import secrets
import shutil
import threading
import time

from . import remote

CACHE_SECONDS = 15
TIMEOUT = 10
_EXTRA_PATH = ("/usr/local/bin:/usr/bin:/bin:/opt/slurm/bin:/usr/local/slurm/bin:"
               "/opt/pbs/bin:/usr/local/pbs/bin:/opt/torque/bin:/usr/local/torque/bin")
MAX_JOBS = 20000
MAX_TEXT = 255
# The job name is free text: it comes last because it may contain the separator, and every row
# starts with a random mark, so that a newline in a name cannot start a row of its own.
SQUEUE_FORMAT = "%i|%u|%T|%P|%C|%M|%N|%j"
_PBS_STATES = {"R": "RUNNING", "Q": "PENDING", "H": "HELD", "W": "WAITING", "E": "COMPLETING", "T": "MOVING",
               "S": "SUSPENDED", "U": "SUSPENDED", "B": "RUNNING"}      # C, F, X = finished: not listed

_lock = threading.Lock()
_fetching = threading.Lock()
_cache = {"time": None, "value": None}


def _path():
    return os.environ.get("PATH", "") + ":" + _EXTRA_PATH


def list_jobs(cfg):
    """{"scheduler": "slurm"|"pbs"|None, "jobs": [...], "error": str|None}; cached for 15 s.

    Treat the result as read-only. `nodes` is the node list as the scheduler writes it."""
    with _lock:
        value, fresh = _cache["value"], _cache["time"] is not None and \
            time.monotonic() - _cache["time"] < CACHE_SECONDS
    if fresh:
        return value
    # One query at a time; meanwhile others get the previous answer if there is one.
    if not _fetching.acquire(value is None):
        return value
    try:
        with _lock:
            if _cache["time"] is not None and time.monotonic() - _cache["time"] < CACHE_SECONDS:
                return _cache["value"]
        value = _fetch()
        with _lock:
            _cache.update(time=time.monotonic(), value=value)
        return value
    finally:
        _fetching.release()


def _fetch():
    mark = secrets.token_hex(8)
    env = dict(os.environ, PATH=_path(), LC_ALL="C")
    for scheduler, tool, args, parse in (
            ("slurm", "squeue", ["-h", "-a", "-o", mark + "|" + SQUEUE_FORMAT],
             lambda text: parse_squeue(text, mark)),
            ("pbs", "qstat", ["-f"], parse_qstat)):
        exe = shutil.which(tool, path=_path())
        if not exe:
            continue
        rc, out, err = remote.run_argv([exe] + args, timeout=TIMEOUT, env=env)
        if rc != 0:
            why = "no answer within %d s" % TIMEOUT if rc == remote.TIMED_OUT else \
                (err.strip().splitlines() or ["exit code %d" % rc])[-1][:200]
            return {"scheduler": scheduler, "jobs": [], "error": "%s failed: %s" % (tool, why)}
        jobs = parse(out)
        if not jobs and out.strip() and scheduler == "pbs" and "Job Id:" not in out:
            return {"scheduler": scheduler, "jobs": [], "error": "qstat output was not understood"}
        return {"scheduler": scheduler, "jobs": jobs, "error": None}
    return {"scheduler": None, "jobs": [], "error": None}


def _int(text):
    return int(text) if re.match(r"^[0-9]{1,9}$", text or "") else None


def _clean(text, limit=MAX_TEXT):
    return "".join(c if c.isprintable() else "?" for c in text[:limit])


def parse_squeue(text, mark):
    """Rows of `squeue -o MARK|SQUEUE_FORMAT`; lines without the mark are the rest of a job name."""
    jobs = []
    for line in text.split("\n"):
        f = line.strip().split("|", 8)
        if len(f) == 9 and f[0] == mark and len(jobs) < MAX_JOBS:
            f = [f[0]] + [_clean(x) for x in f[1:7]] + [_clean(f[7], 65536), _clean(f[8])]
            jobs.append({"id": f[1], "user": f[2], "state": f[3], "queue": f[4], "cores": _int(f[5]),
                         "elapsed": f[6], "nodes": f[7], "name": f[8]})
    return jobs


_PBS_KEYS = {"Job_Name", "Job_Owner", "job_state", "queue", "exec_host", "resources_used.walltime",
             "Resource_List.ncpus", "Resource_List.procs", "Resource_List.nodes"}
_PBS_ID_RE = re.compile(r"^[0-9]{1,18}(\[[0-9]*\])?(\.[\w.-]{1,200})?$")


def parse_qstat(text):
    """`qstat -f`: "Job Id: X", then "    key = value" lines, long values continued after a tab.

    The first value of a key and the first record of an id win, so that text smuggled in through a
    later multi-line value (Variable_List) cannot change what came before."""
    records, parts = {}, None
    record = None
    for line in text.split("\n"):
        if line.startswith("Job Id:"):
            ident, record, parts = line[7:].strip(), None, None
            if _PBS_ID_RE.match(ident) and ident not in records and len(records) < MAX_JOBS:
                record = records[ident] = {}
        elif record is None:
            continue
        elif line.startswith("\t"):
            if parts is not None:
                parts.append(line.strip())
        else:
            key, eq, value = line[:200].strip().partition(" = ")
            parts = None
            if eq and line[:1].isspace() and key in _PBS_KEYS and key not in record:
                parts = record[key] = [line.partition(" = ")[2].strip()]
    records = [dict({k: _clean("".join(v), 1 << 20) for k, v in r.items()}, id=i) for i, r in records.items()]
    jobs = []
    for r in records:
        state = _PBS_STATES.get(r.get("job_state"))
        if not state:
            continue
        hosts, slots = _exec_host(r.get("exec_host", ""))
        jobs.append({
            "id": r["id"], "name": r.get("Job_Name", "")[:MAX_TEXT],
            "user": r.get("Job_Owner", "").split("@")[0][:MAX_TEXT],
            "state": state, "queue": r.get("queue", "")[:MAX_TEXT], "nodes": ",".join(hosts),
            "cores": _pbs_cores(r, slots), "elapsed": r.get("resources_used.walltime", "")[:MAX_TEXT]})
    return jobs


def _exec_host(value):
    """Torque "n01/0+n01/1", "n02/0-3,8"; PBS Pro "n01/0*8" -> (unique hosts, slot count)."""
    hosts, slots = {}, 0                # dict as an ordered set (PBS has one entry per core)
    for part in value.split("+") if value else []:
        host, _, slot = part.partition("/")
        host = host.strip("() ")
        if host:
            hosts[host] = True
        m = re.match(r"^\d{1,9}\*(\d{1,9})$", slot)
        if m:
            slots += int(m.group(1))
            continue
        for item in slot.split(","):
            m = re.match(r"^(\d{1,9})-(\d{1,9})$", item)
            slots += int(m.group(2)) - int(m.group(1)) + 1 if m else 1
    return list(hosts), slots


def _pbs_cores(r, slots):
    ncpus = _int(r.get("Resource_List.ncpus")) or _int(r.get("Resource_List.procs"))
    if ncpus or slots:
        return ncpus or slots
    total = 0                           # Torque request: "2:ppn=8+1:ppn=4" or "n01:ppn=8"
    for part in r.get("Resource_List.nodes", "").split("+"):
        f = part.split(":")
        ppn = [_int(x[4:]) or 1 for x in f if x.startswith("ppn=")]
        if f[0]:
            total += (_int(f[0]) or 1) * (ppn[0] if ppn else 1)
    return total or None


def expand_hosts(text, limit=65536):
    """"n[01-03,7],gpu1" -> ["n01", "n02", "n03", "n7", "gpu1"]."""
    out = []
    for item in re.findall(r"(?:[^,\[]|\[[^\[\]]*\])+", text or ""):
        names = [""]
        for piece in re.split(r"(\[[^\[\]]*\])", item.strip()):
            if not piece.startswith("["):
                choices = [piece]
            else:
                choices = []
                for r in piece[1:-1].split(","):
                    m = re.match(r"^(\d{1,9})-(\d{1,9})$", r)
                    if len(choices) > limit:
                        return out
                    if m and int(m.group(2)) - int(m.group(1)) < limit:
                        choices += [str(i).zfill(len(m.group(1)))
                                    for i in range(int(m.group(1)), int(m.group(2)) + 1)]
                    else:
                        choices.append(r)
            if len(out) + len(names) * len(choices) > limit:
                return out
            names = [n + c for n in names for c in choices]
        out += [n for n in names if n]
    return out


def count_by_host(jobs):
    """{short host name: number of jobs that occupy it}."""
    counts = {}
    for job in jobs:
        if job["state"] in ("RUNNING", "COMPLETING", "SUSPENDED"):
            for host in {h.split(".")[0] for h in expand_hosts(job["nodes"])}:
                counts[host] = counts.get(host, 0) + 1
    return counts
