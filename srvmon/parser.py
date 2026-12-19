"""Turn collect.sh output into numbers. parse() reads one sample, derive() compares two.

Anything missing or implausible becomes None ("unknown"), never 0.

The text may come from a node that is broken or hostile, so every number, string, line and list
is bounded here, and lines are measured before any regular expression sees them.
"""
import io
import re

SECTOR = 512
TEMP_MIN_C, TEMP_MAX_C = 1, 120      # outside this a hwmon reading is a board quirk, not a temperature
# Motherboard monitoring chips report wild values on pins nothing is connected to (an idle board
# showed AUXTIN1 = 118 C with the CPU at 33 C), and nothing tells such pins apart. CPU, disk, memory
# and GPU temperatures come from their own drivers.
SUPERIO_RE = re.compile(r"^(nct\d|it8\d|w83|f7\d|f8\d|smsc|sch5|dme1737|lm78|asus)", re.I)
VIRTUAL_NIC_RE = re.compile(r"^(lo|docker|veth|br-|virbr|bond|team|br\d|tun|tap|wg|cni|flannel|cali|dummy|vnet)|[.@]")
_INT_RE = re.compile(r"^-?[0-9]{1,20}$")
_FLOAT_RE = re.compile(r"^-?[0-9]{1,20}(\.[0-9]{1,20})?$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9:_.\\@-]+\.[a-z]+$")

MAX_LINES = 200000                  # of the whole sample
MAX_LINE = 5000                     # longer lines are dropped; a mount point may have 4096 bytes
MAX_PROCS = 20000
# Sections in the order collect.sh prints them, with the most rows kept of each.
_ROWS = (("meta", 50), ("stat", 8193), ("loadavg", 1), ("meminfo", 200), ("net", 4096), ("disk", 1024),
         ("df", 1024), ("gpu", 2200), ("temp", 512), ("md", 1024), ("users", 4096), ("failed", 500),
         ("proc", MAX_PROCS + 1), ("end", 1))
_ORDER = {name: i for i, (name, _) in enumerate(_ROWS)}
MAX_IFACES, MAX_FS, MAX_USERS = 256, 256, 500
MAX_GPUS, MAX_GPU_PROCS = 64, 256   # processes: per GPU
MAX_DISKS, MAX_SMART_LINES = 128, 400   # lines: per disk


class ParseError(ValueError):
    pass


def _num(text, kind=float):
    """Number, or None for '', '[N/A]', '[Not Supported]', nan, and anything longer than 20 digits."""
    if not isinstance(text, str) or not (_INT_RE if kind is int else _FLOAT_RE).match(text):
        return None
    return kind(text)


def _between(value, low, high, default=None):
    return value if value is not None and low <= value <= high else default


def _clean(text, limit=255):
    return "".join(c if c.isprintable() else "?" for c in text[:limit])


def scrub(value):
    """Copy of a JSON-like value with NaN and infinity replaced by None."""
    if isinstance(value, float):
        return value if -1e300 < value < 1e300 else None
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def _pct(part, whole):
    if part is None or not whole or whole < 0:
        return None
    return round(min(100.0, max(0.0, 100.0 * part / whole)), 1)


# ---------------------------------------------------------------- one sample

def _sections(text):
    """({section: lines}, number of proc lines). Headers count only in their proper order, so a stray
    "@@name" line cannot reopen or replace a section."""
    out, pos, body, limit, procs = {}, -1, None, 0, 0
    for count, line in enumerate(io.StringIO(text, newline="\n")):     # splits at \n and nothing else
        if count >= MAX_LINES:
            raise ParseError("too much data from the node")
        if line.startswith("@@"):
            name = line[2:].rstrip("\n")
            if _ORDER.get(name, -1) > pos:
                pos = _ORDER[name]
                body, limit = out.setdefault(name, []), _ROWS[pos][1]
            continue
        if body is None or not line.strip():
            continue
        if pos == _ORDER["end"]:
            raise ParseError("data after the end mark")
        procs += pos == _ORDER["proc"]
        if len(line) <= MAX_LINE and len(body) < limit:
            body.append(line.rstrip("\n"))
    return out, procs


def parse(text):
    """Raw dict of one sample. Raises ParseError if it is truncated or not collect.sh output."""
    sec, proc_lines = _sections(text)
    if "meta" not in sec or "end" not in sec:
        raise ParseError("incomplete data from the node")
    meta = {}
    for line in sec["meta"]:
        key, _, value = line.partition("=")
        meta[key.strip()] = _clean(value.strip())
    get = lambda name: sec.get(name, [])
    procs, announced = _parse_proc(get("proc"))
    return {
        "host": meta.get("host") or None,
        "kernel": meta.get("kernel") or None,
        "os": meta.get("os") or None,
        "boot_id": meta.get("boot_id") or None,
        "cpu_model": " ".join(meta.get("cpu_model", "").split()) or None,
        "uptime": _between(_num(meta.get("uptime")), 0, 1e10),
        "ncpu": _between(_num(meta.get("ncpu"), int), 1, 8192),
        "clk_tck": _between(_num(meta.get("clk_tck"), int), 1, 100000, 100),
        "pagesize": _between(_num(meta.get("pagesize"), int), 512, 1 << 24, 4096),
        "cpu": _parse_stat(get("stat")),
        "load": _parse_load(get("loadavg")),
        "meminfo": _parse_meminfo(get("meminfo")),
        "net": _parse_net(get("net")),
        "disk": _parse_disk(get("disk")),
        "fs": _parse_df(get("df")),
        "gpus": _parse_gpu(get("gpu"), procs),
        "temps": _parse_temp(get("temp")),
        "raid": _parse_md(get("md")),
        "users": sorted({_clean(l.split()[0], 64) for l in get("users")})[:MAX_USERS],
        "failed_units": _parse_failed(get("failed")),
        "procs": procs,
        # How many there really were, if not all of them are listed.
        "procs_total": max(announced, proc_lines) if max(announced, proc_lines) > MAX_PROCS else None,
    }


def _parse_stat(lines):
    """{"cpu": [8 tick counters], 0: [...], 1: [...]}: user nice system idle iowait irq softirq steal."""
    out = {}
    for line in lines:
        f = line.split()
        m = re.match(r"^cpu([0-9]{0,5})$", f[0])
        ticks = [_num(x, int) for x in f[1:9]]
        if not m or len(ticks) < 4 or None in ticks:
            continue
        out[int(m.group(1)) if m.group(1) else "cpu"] = ticks + [0] * (8 - len(ticks))
    return out


def _parse_load(lines):
    load = [_between(_num(x), 0, 1e9) for x in lines[0].split()[:3]] if lines else []
    return load if len(load) == 3 and None not in load else None


def _parse_meminfo(lines):
    out = {}
    for line in lines:
        key, _, rest = line.partition(":")
        value = _num((rest.split() or [""])[0], int)
        if value is not None:
            out[_clean(key.strip())] = value * 1024
    return out


def _parse_net(lines):
    ifaces, phys, speed = {}, set(), {}
    for line in lines:
        f = line.split()
        if f[0] == "phys" and len(f) == 2:
            phys.add(f[1])
        elif f[0] == "speed" and len(f) == 3:
            value = _num(f[2], int)
            if value and 0 < value < 10000000:      # -1 or 65535-style junk means "no link"
                speed[f[1]] = value if value not in (65535, 4294967295) else None
        elif ":" in line:
            name, _, rest = line.rpartition(":")
            c = [_num(x, int) for x in rest.split()]
            if len(c) >= 9 and c[0] is not None and c[8] is not None:
                ifaces[_clean(name.strip(), 32)] = (c[0], c[8])
    # Hardware NICs only. Bonds, bridges and VLANs repeat the traffic of their members.
    keep = [n for n in ifaces if n in phys] if phys else [n for n in ifaces if not VIRTUAL_NIC_RE.search(n)]
    keep = sorted(keep)[:MAX_IFACES]
    return {n: {"rx": ifaces[n][0], "tx": ifaces[n][1], "speed": speed.get(n)} for n in keep}


def _parse_disk(lines):
    out = {}
    for line in lines:
        f = line.split()
        if len(f) >= 10:
            rd, wr = _num(f[5], int), _num(f[9], int)
            if rd is not None and wr is not None:
                out[_clean(f[2], 64)] = (rd * SECTOR, wr * SECTOR)
    return out


def _df_fields(line):
    """(device, type, total, used, available, mount) of one `df -PkT` line, or None. Device and mount
    may contain blanks: the first "number number number percent /path" decides."""
    f = line.split()
    for i in range(2, len(f) - 4):
        if f[i + 4].startswith("/") and (f[i + 3] == "-" or f[i + 3].endswith("%")):
            sizes = [_num(x, int) for x in f[i:i + 3]]
            if None not in sizes:
                return " ".join(f[:i - 1]), f[i - 1], sizes[0], sizes[1], sizes[2], line.split(None, i + 4)[-1]
    return None


def _parse_df(lines):
    out, seen = [], set()
    for line in lines:
        row = _df_fields(line)
        if not row or row[5] in seen or len(out) >= MAX_FS:
            continue
        device, kind, total, used, avail, mount = row
        avail = max(0, avail)
        if total <= 0 or used < 0:
            continue
        seen.add(mount)
        # Same definition as df: blocks reserved for root count as neither used nor free.
        out.append({"mount": _clean(mount, 1024), "device": _clean(device), "type": _clean(kind, 64),
                    "total": total * 1024, "used": used * 1024, "avail": avail * 1024, "pct": _pct(used, used + avail)})
    return out


def _parse_gpu(lines, procs):
    """GPU rows `index, name, 5 numbers[, uuid]`, then `apps ok` and `app UUID, pid, MiB` rows.

    `procs` of a GPU: compute processes, or None if the list was not available."""
    out, by_uuid, apps, known = [], {}, [], False
    owner = {p["pid"]: p["user"] for p in procs.values()}
    mib = lambda v: None if _between(v, 0, 1e12) is None else int(v * 1048576)
    for line in lines:
        if line.strip() == "apps ok":
            known = True
            continue
        f = [x.strip() for x in line.split(",")]
        if line.startswith("app "):
            if len(f) == 3:
                apps.append((f[0][4:].strip(), _num(f[1], int), mib(_num(f[2]))))
            continue
        uuid = f.pop() if f[-1].startswith(("GPU-", "MIG-")) else None
        index = _between(_num(f[0], int), 0, 9999)
        if len(f) < 7 or index is None or len(out) >= MAX_GPUS:
            continue                                # "No devices were found", driver errors
        util, used, total, temp, power = [_num(x) for x in f[-5:]]
        util, temp, power = _between(util, 0, 100), _between(temp, -50, 200), _between(power, 0, 100000)
        gpu = {"index": index, "name": _clean(", ".join(f[1:-5])), "util": util, "mem_used": mib(used),
               "mem_total": mib(total), "temp": temp, "power": power, "procs": None}
        by_uuid[uuid] = gpu
        out.append(gpu)
    if known:
        for gpu in out:
            gpu["procs"] = []
        for uuid, pid, mem in apps:
            gpu = by_uuid.get(uuid)
            if uuid and gpu and pid and pid > 0 and len(gpu["procs"]) < MAX_GPU_PROCS \
                    and pid not in [p["pid"] for p in gpu["procs"]]:
                gpu["procs"].append({"pid": pid, "user": owner.get(pid), "mem": mem})
    return out


def _parse_temp(lines):
    out = []
    for line in lines:
        label, _, value = line.rpartition(" ")
        value = _num(value, int)
        if value is not None and not SUPERIO_RE.match(label) and TEMP_MIN_C <= value / 1000.0 <= TEMP_MAX_C:
            out.append({"label": _clean(label), "c": round(value / 1000.0, 1)})
    return out


def _parse_md(lines):
    out = []
    for line in lines:
        name, colon, rest = line.partition(":")
        if colon and re.match(r"^md\S*\s*$", name):
            bad = rest.strip().startswith("inactive") or "(F)" in rest
            out.append({"name": _clean(name.strip(), 64), "state": "degraded" if bad else "ok"})
        elif out and line[:1].isspace():
            m = re.search(r"\[([0-9]{1,6})/([0-9]{1,6})\]", line)
            if m and int(m.group(2)) < int(m.group(1)) and out[-1]["state"] == "ok":
                out[-1]["state"] = "degraded"
            # A periodic "check" is healthy; "resync=PENDING" is an idle read-only array.
            if re.search(r"\b(recovery|reshape|resync)\s*=", line) and "PENDING" not in line:
                out[-1]["state"] = "rebuilding"
    return out


def _parse_failed(lines):
    out = []
    for line in lines:
        f = line.replace("\u25cf", " ").replace("*", " ", 1).split()
        if f and len(f[0]) <= 255 and _UNIT_RE.match(f[0]):
            out.append(f[0])
    return out


def _parse_proc(lines):
    """({(pid, starttime): {...}}, total announced by "total N" or 0).

    The key identifies a process even when PIDs are reused."""
    out, total = {}, 0
    for line in lines:
        f = line.split(" ", 7)
        if len(f) == 2 and f[0] == "total":
            total = _num(f[1], int) or 0
        if len(f) < 8 or len(out) >= MAX_PROCS:
            continue
        pid, start, ticks, rss = [_num(x, int) for x in (f[0], f[3], f[4], f[5])]
        if None in (pid, start, ticks, rss):
            continue
        uid, user = _num(f[1], int), _clean(f[2], 64)
        # Below 1000 = made by the system or a package; 65534 = nobody; a bare number = no such
        # account here, usually a service inside a container.
        system = None if uid is None else uid < 1000 or uid == 65534 or user.isdigit()
        out[(pid, start)] = {"pid": pid, "user": user, "system": system, "start": start, "ticks": ticks,
                             "rss_pages": max(0, rss), "state": _clean(f[6], 1), "comm": _clean(f[7], 64)}
    return out, total


# ---------------------------------------------------------------- two samples

def _elapsed(prev, cur):
    """Seconds between samples by the node's own uptime (immune to clock changes); None if not comparable."""
    if not prev or not cur["boot_id"] or prev["boot_id"] != cur["boot_id"]:
        return None
    if prev["uptime"] is None or cur["uptime"] is None:
        return None
    dt = cur["uptime"] - prev["uptime"]
    return dt if dt >= 0.5 else None


def _cpu_pct(a, b):
    """(busy %, iowait %) from two tick rows."""
    if not a or not b:
        return None, None
    d = [y - x for x, y in zip(a, b)]
    # idle and iowait may step back slightly on healthy kernels; any other decrease is a reset.
    if min(d[i] for i in (0, 1, 2, 5, 6, 7)) < 0:
        return None, None
    d[3], d[4] = max(0, d[3]), max(0, d[4])
    total = sum(d)
    if total <= 0:
        return None, None
    return _pct(total - d[3] - d[4], total), _pct(d[4], total)


def _rate(a, b, dt):
    if a is None or b is None or not dt or b < a:
        return None
    return round((b - a) / dt, 1)


def _total(values):
    known = [v for v in values if v is not None]
    return round(sum(known), 1) if known else None


def _memory(mi):
    total, avail = mi.get("MemTotal"), mi.get("MemAvailable")
    if avail is None and "MemFree" in mi:           # kernels before 3.14
        avail = (mi["MemFree"] + mi.get("Buffers", 0) + mi.get("Cached", 0)
                 + mi.get("SReclaimable", 0) - mi.get("Shmem", 0))
    used = None if total is None or avail is None else min(total, max(0, total - avail))
    swap, swap_free = mi.get("SwapTotal"), mi.get("SwapFree")
    return {"pct": _pct(used, total), "total": total, "used": used, "swap_total": swap,
            "swap_used": None if swap is None or swap_free is None else max(0, swap - swap_free)}


def _network(prev, cur, dt):
    ifaces, loads = [], []
    for name in sorted(cur):
        c, p = cur[name], (prev or {}).get(name, {})
        rx, tx = _rate(p.get("rx"), c["rx"], dt), _rate(p.get("tx"), c["tx"], dt)
        ifaces.append({"name": name, "rx": rx, "tx": tx, "speed": c["speed"]})
        if c["speed"] and rx is not None and tx is not None:
            loads.append(_pct(max(rx, tx) * 8, c["speed"] * 1e6))
    return {"pct": max(loads) if loads else None,   # busiest link, busier direction
            "rx": _total(i["rx"] for i in ifaces), "tx": _total(i["tx"] for i in ifaces), "ifaces": ifaces}


def _processes(prev, cur, dt):
    """(process list, {user: core-seconds used since prev})."""
    mem_total, tck = cur["meminfo"].get("MemTotal"), float(cur["clk_tck"])
    # No process can use more than all cores for the whole time (with slack for sampling offsets).
    most = (dt or 0) * tck * max(1, len(cur["cpu"]) - 1) * 1.5 + tck
    procs, users = [], {}
    for key, p in cur["procs"].items():
        used = None
        if dt:
            old = prev["procs"].get(key)
            if old:
                used = p["ticks"] - old["ticks"]
            elif p["start"] / tck >= prev["uptime"]:
                used = p["ticks"]                   # born between the samples
            if used is not None and not 0 <= used <= most:
                used = None
        if used:
            users[p["user"]] = users.get(p["user"], 0.0) + used / tck
        rss = p["rss_pages"] * cur["pagesize"]
        procs.append({"pid": p["pid"], "user": p["user"], "system": p["system"], "start": p["start"],
                      "cpu": None if used is None else round(100.0 * used / tck / dt, 1),
                      "mem": _pct(rss, mem_total), "rss": rss, "state": p["state"], "comm": p["comm"]})
    procs.sort(key=lambda p: (-(p["cpu"] or 0), -p["rss"], p["pid"]))
    return procs, users


def _gpu_hold(prev, cur, dt):
    """{user: GPU-seconds held since prev}. A GPU is held while a compute process is on it, busy or
    idle. Only processes seen there in both samples count. Several users on one GPU share its time in
    proportion to their GPU memory (equally if that is unknown), so a GPU never gives more than dt."""
    out = {}
    if not dt:
        return out
    starts = {p["pid"]: p["start"] for p in cur["procs"].values()}
    before = {g["index"]: {p["pid"] for p in g["procs"] or []} for g in prev["gpus"]}
    for gpu in cur["gpus"]:
        there = [p for p in gpu["procs"] or [] if p["user"] and p["pid"] in before.get(gpu["index"], ())
                 and (p["pid"], starts.get(p["pid"])) in prev["procs"]]
        weights = [p["mem"] for p in there]
        if None in weights or not sum(weights):
            weights = [1] * len(there)
        for p, weight in zip(there, weights):
            out[p["user"]] = out.get(p["user"], 0.0) + dt * weight / float(sum(weights))
    return out


def derive(prev, cur):
    """Metrics of `cur`. The keys system..failed_units are Node JSON fields; also returned:
    `processes`, `procs_total` (None unless the list was cut), `user_cpu` {user: core-seconds},
    `user_gpu` {user: GPU-seconds held} and `dt` seconds, the latter three since `prev`.
    Rates are None without a usable previous sample (first one, reboot, counter reset)."""
    dt = _elapsed(prev, cur)
    old = prev if dt else {}
    pct, iowait = _cpu_pct(old.get("cpu", {}).get("cpu"), cur["cpu"].get("cpu"))
    cores = [_cpu_pct(old.get("cpu", {}).get(i), cur["cpu"][i])[0]
             for i in sorted(k for k in cur["cpu"] if k != "cpu")]
    disks = [(old.get("disk", {}).get(n, (None, None)), c) for n, c in cur["disk"].items()]
    procs, user_cpu = _processes(prev, cur, dt)
    return {
        "dt": dt,
        "system": {k: cur[k] for k in ("os", "kernel", "cpu_model", "ncpu", "uptime")},
        "load": cur["load"],
        "cpu": {"pct": pct, "iowait": iowait, "cores": cores},
        "mem": _memory(cur["meminfo"]),
        "net": _network(old.get("net"), cur["net"], dt),
        "io": {"read": _total(_rate(p[0], c[0], dt) for p, c in disks),
               "write": _total(_rate(p[1], c[1], dt) for p, c in disks)},
        "fs": cur["fs"],
        "gpus": cur["gpus"],
        "temp": max(t["c"] for t in cur["temps"]) if cur["temps"] else None,
        "temps": cur["temps"],
        "raid": cur["raid"],
        "users": cur["users"],
        "failed_units": cur["failed_units"],
        "processes": procs,
        "procs_total": cur["procs_total"],
        "user_cpu": user_cpu,
        "user_gpu": _gpu_hold(prev, cur, dt),
    }


# ---------------------------------------------------------------- SMART

class Disks(list):
    """Disk list. cut: the node had no time for all of its disks, so a missing one may well be there."""
    cut = False


def parse_smart(text):
    """Disk list from `@@disk NAME` + `smartctl -i -H -A` text per disk (ATA, SAS, NVMe), closed by
    `@@end`, or by `@@cut` and `@@end` if not every disk was read. None if there is no such text or no disk gave a usable answer. A disk that is listed but
    gave none has health "unknown" and nothing else."""
    disks, lines, ended, cut = [], None, False, False
    for count, line in enumerate(io.StringIO(text, newline="\n")):
        line = line.rstrip()
        if count >= MAX_LINES or ended:
            break
        if line.startswith("@@"):
            lines, ended = None, line == "@@end"
            f = line.split()
            if line == "@@cut" or (f[0] == "@@disk" and len(disks) >= MAX_DISKS):
                cut = True
            elif len(f) == 2 and f[0] == "@@disk":
                lines = []
                disks.append((_clean(f[1].replace("/dev/", ""), 64), lines))
        elif lines is not None and len(line) <= 500 and len(lines) < MAX_SMART_LINES:
            lines.append(line)
    if not ended:
        return None
    out, seen = Disks(), set()
    out.cut = cut
    for name, lines in disks:
        disk = _smart_disk(name, lines)
        if name not in seen:
            seen.add(name)
            out.append(disk)
    return out if any(d[k] is not None for d in out for k in ("model", "temp", "wear_pct", "hours")) else None


def _lead(text):
    """Leading integer of "1,234 (Min/Max 1/2)", "35 Celsius", "4%", "20011h+12m"; None otherwise."""
    m = re.match(r"^[0-9][0-9,]{0,18}", text.strip())
    return int(m.group(0).replace(",", "")) if m else None


def _smart_disk(name, lines):
    fields, attrs = {}, {}
    for line in lines:
        f = line.split(None, 9)
        if len(f) == 10 and _num(f[0], int) is not None and f[2].startswith("0x"):
            attr, new = _clean(f[1], 64), (_num(f[3], int), f[8], _lead(f[9]))  # value, when failed, raw
            old = attrs.get(attr)
            # Some disks list a name twice (temperature: 194 real, 231 an unused 0). The first is the
            # standard one; a failure counts wherever it is.
            attrs[attr] = new if old is None else old if new[1] != "FAILING_NOW" else (old[0], new[1], old[2])
            continue
        key, colon, value = line.partition(":")
        if value.startswith("minutes "):            # SAS: "Accumulated power on time, hours:minutes 123:45"
            value = value[8:]
        if colon:
            fields.setdefault(key.strip().lower(), value.strip())

    def raw(*names):
        for n in names:
            if n in attrs and attrs[n][2] is not None:
                return attrs[n][2]
        return None

    def field(*names):
        for n in names:
            if n in fields and _lead(fields[n]) is not None:
                return _lead(fields[n])
        return None

    verdict = fields.get("smart overall-health self-assessment test result", fields.get("smart health status"))
    health = "unknown"
    if verdict:
        health = "ok" if verdict.upper().startswith(("PASSED", "OK")) else "failing"
    wear = field("percentage used", "percentage used endurance indicator")
    for n in ("Media_Wearout_Indicator", "Wear_Leveling_Count", "SSD_Life_Left", "Percent_Lifetime_Remain"):
        if wear is None and n in attrs and _between(attrs[n][0], 0, 100) is not None:
            wear = 100 - attrs[n][0]                                # normalised: 100 = new
    flag = re.match(r"^0x([0-9a-fA-F]{1,2})$", fields.get("critical warning", ""))
    flag = int(flag.group(1), 16) if flag else 0
    if flag & 0x0d or any(a[1] == "FAILING_NOW" for a in attrs.values()):
        health = "failing"                          # NVMe: spare used up, unreliable, or read-only
    if health != "failing" and (
            flag or (raw("Current_Pending_Sector") or 0) > 0 or (raw("Offline_Uncorrectable") or 0) > 0
            or (raw("Reallocated_Sector_Ct") or 0) >= 10 or (wear or 0) >= 90
            or (field("media and data integrity errors") or 0) > 0
            or (field("elements in grown defect list") or 0) >= 10):
        health = "warn"
    model = fields.get("device model") or fields.get("model number") or fields.get("product")
    return {"name": name, "model": _clean(model, 100) if model else None, "health": health,
            "temp": _between(field("temperature", "current drive temperature") if not attrs else
                             raw("Temperature_Celsius", "Airflow_Temperature_Cel"), TEMP_MIN_C, TEMP_MAX_C),
            "wear_pct": _between(wear, 0, 255),
            "hours": _between(raw("Power_On_Hours", "Power_On_Hours_and_Msec") if attrs else
                              field("power on hours", "accumulated power on time, hours"), 0, 1000000)}
