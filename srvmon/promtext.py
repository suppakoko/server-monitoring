"""Prometheus text format 0.0.4. Unknown values are left out, never written as 0."""

_CHECK_STATES = {"up": 1, "down": 0}
_DISK_HEALTH = {"ok": 0, "warn": 1, "failing": 2}


def _escape(text):
    return str(text).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class _Page(object):
    def __init__(self):
        self.families = {}                  # name -> (help, kind, {labels: value}), in order of first use

    def add(self, name, text, value, kind="gauge", **labels):
        if value is None or isinstance(value, str) or value != value or value in (float("inf"), float("-inf")):
            return
        key = ",".join('%s="%s"' % (k, _escape(v)) for k, v in sorted(labels.items()))
        family = self.families.setdefault("srvmon_" + name, (text, kind, {}))
        family[2].setdefault(key, value)    # a repeated label set would make the whole page invalid

    def text(self):
        out = []
        for name, (text, kind, rows) in self.families.items():
            out.append("# HELP %s %s\n# TYPE %s %s" % (name, text, name, kind))
            for labels, value in rows.items():
                number = repr(value) if isinstance(value, float) else "%d" % value
                out.append("%s{%s} %s" % (name, labels, number))
        return "\n".join(out) + "\n" if out else ""


def render(nodes, checks):
    """Page for GET /metrics from Node JSON and check JSON."""
    p = _Page()
    for n in nodes:
        name = n["name"]
        p.add("node_up", "1 if the node answers, 0 if it is down; missing while unknown.",
              _CHECK_STATES.get(n["state"]), node=name)
        p.add("node_last_seen_timestamp_seconds", "Time of the last good sample.", n["last_seen"], node=name)
        p.add("node_maintenance", "1 while the node is under maintenance.", int(bool(n.get("maintenance"))), node=name)
        for level in ("warn", "crit"):
            p.add("node_alerts", "Current alerts by level.",
                  len([1 for a in n["alerts"] if a["level"] == level]), node=name, level=level)
        p.add("node_uptime_seconds", "Time since boot.", n["system"]["uptime"], node=name)
        p.add("node_cpus", "Number of logical CPUs.", n["system"]["ncpu"], node=name)
        p.add("node_cpu_percent", "CPU busy, all cores together.", n["cpu"]["pct"], node=name)
        p.add("node_cpu_iowait_percent", "CPU idle while waiting for disks.", n["cpu"]["iowait"], node=name)
        for key, value in zip(("load1", "load5", "load15"), n["load"] or ()):
            p.add("node_" + key, "Load average.", value, node=name)
        for key, text in (("total", "Installed memory."), ("used", "Memory in use (total minus available)."),
                          ("swap_total", "Swap space."), ("swap_used", "Swap in use.")):
            p.add("node_memory_%s_bytes" % key, text, n["mem"][key], node=name)
        p.add("node_network_receive_bytes_per_second", "Received by the hardware NICs.", n["net"]["rx"], node=name)
        p.add("node_network_transmit_bytes_per_second", "Sent by the hardware NICs.", n["net"]["tx"], node=name)
        p.add("node_disk_read_bytes_per_second", "Read from all disks.", n["io"]["read"], node=name)
        p.add("node_disk_write_bytes_per_second", "Written to all disks.", n["io"]["write"], node=name)
        p.add("node_temperature_celsius", "Hottest sensor.", n["temp"], node=name)
        p.add("node_jobs", "Batch jobs on the node.", n["jobs"], node=name)
        p.add("node_failed_units", "Failed systemd units; missing while the node is not up.",
              len(n["failed_units"]) if n["state"] == "up" else None, node=name)
        for f in n["fs"]:
            p.add("filesystem_size_bytes", "Size of the file system.", f["total"], node=name, mount=f["mount"])
            p.add("filesystem_used_bytes", "Space in use.", f["used"], node=name, mount=f["mount"])
            p.add("filesystem_used_percent", "Space in use as shown by df.", f["pct"], node=name, mount=f["mount"])
            p.add("filesystem_full_in_days", "Forecast; missing without a steady trend.", f.get("full_in_days"),
                  node=name, mount=f["mount"])
        for g in n["gpus"]:
            labels = {"node": name, "gpu": g["index"], "model": g["name"]}
            p.add("gpu_utilization_percent", "GPU utilisation.", g["util"], **labels)
            p.add("gpu_memory_used_bytes", "GPU memory in use.", g["mem_used"], **labels)
            p.add("gpu_memory_total_bytes", "GPU memory.", g["mem_total"], **labels)
            p.add("gpu_temperature_celsius", "GPU temperature.", g["temp"], **labels)
            p.add("gpu_power_watts", "GPU power draw.", g["power"], **labels)
            p.add("gpu_processes", "Compute processes on the GPU.",
                  None if g.get("procs") is None else len(g["procs"]), **labels)
        for r in n["raid"]:
            p.add("raid_ok", "1 if the array is complete and not rebuilding.", int(r["state"] == "ok"),
                  node=name, array=r["name"])
        for d in n.get("disks") or []:
            labels = {"node": name, "disk": d["name"]}
            p.add("disk_health", "SMART: 0 ok, 1 signs of wear or errors, 2 failing; missing if unknown.",
                  _DISK_HEALTH.get(d["health"]), **labels)
            p.add("disk_temperature_celsius", "Disk temperature.", d["temp"], **labels)
            p.add("disk_wear_percent", "Used share of the rated write endurance.", d["wear_pct"], **labels)
            p.add("disk_power_on_hours", "Hours in operation.", d["hours"], **labels)
    for c in checks:
        name = c["name"]
        p.add("check_up", "1 if the check passes, 0 if it fails; missing while unknown.",
              _CHECK_STATES.get(c["state"]), check=name)
        p.add("check_duration_seconds", "Time the last good check took.",
              None if c["ms"] is None else c["ms"] / 1000.0, check=name)
        p.add("check_http_status", "HTTP status of the last answer.", c["status"], check=name)
        p.add("check_certificate_days", "Days until the certificate expires.", c["cert_days"], check=name)
        p.add("check_up_30d_percent", "Share of good checks in the last 30 days.", c["up_pct_30d"], check=name)
    return p.text()
