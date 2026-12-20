#!/usr/bin/env python3
"""Mock API for looking at and testing the web pages. Standard library only, made-up data, never used in production.

    python3 tests/mock_server.py [--scene cluster|healthy|one|one-warn|rebuild] [--no-scheduler] [--port 18080] ...
    python3 tests/mock_server.py --outside --otp        # through the proxy: view only, code 123456 at login

Scenes: cluster = 25 servers with all kinds of trouble, healthy = 25 without, one = a single server,
one-warn = a single server whose disk is 86 % full, rebuild = 3 servers, one rebuilding its RAID.
Accounts: admin/admin (administrator), user1/user1 (ordinary user, has no code with --otp). Plain HTTP on 127.0.0.1 only.
Power commands change the servers' state after a few seconds. `kill -USR1 PID` acts like `srvmonctl add-node`:
one more server, and everybody is signed out.
`kill -USR2 PID` takes the administrator rights away from everybody who is signed in.
"""
import argparse
import base64
import hashlib
import json
import math
import os
import random
import secrets
import signal
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, unquote, urlsplit

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "srvmon", "static")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
CSP = "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
ACCOUNTS = {"admin": ("admin", True), "user1": ("user1", False)}
RANGES = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}
GIB = 1024 ** 3
START = time.time()
FORECAST, SMART = "Disk %s will be full in about %.0f days at the present rate", {"failing": "Disk %s reports that it is failing (SMART)", "warn": "Disk %s shows signs of wear or errors (SMART)"}
NOTIFY_TEST = [{"channel": "mail", "ok": True, "message": "sent"}, {"channel": "webhook", "ok": False, "message": "the webhook refused (HTTP 403): the address or token is wrong or was withdrawn"}]
BOOT_SECONDS = 12          # a simulated server needs this long to start

args = None
lock = threading.Lock()
sessions, failures, audit, killed = {}, {}, [], set()
events, maintenance, tickets = {}, {}, {}
servers = []


class Server(object):
    """One made-up server. `work` is the single source of its CPU, memory, GPU, process and job numbers:
    (user, program, cores, memory GiB, number of GPUs, job name or None)."""

    def __init__(self, name, group, ncpu, mem, gpus=0, work=(), **trouble):
        self.name, self.group, self.ncpu, self.mem, self.gpus = name, group, ncpu, mem, gpus
        self.work, self.trouble = list(work), trouble
        self.main = not servers
        self.boot = START - 86400 * (3 + len(servers))
        self.address = "192.0.2.%d" % (10 + len(servers))
        self.off_at = START - 9000 if trouble.get("off") else None      # when it stopped answering
        self.on_at = None                                               # when it will answer (again)
        self.ipmi = not self.main and not trouble.get("no_ipmi")

    def state(self, now):
        if self.trouble.get("setup"):
            return "down"
        if self.trouble.get("silent") and self.off_at is None:
            self.off_at = START - 1500
        if self.on_at is not None and now >= self.on_at:
            self.boot, self.off_at, self.on_at, self.work = self.on_at - 5, None, None, []
            self.trouble.pop("off", None), self.trouble.pop("silent", None)
        return "up" if self.off_at is None or now < self.off_at else "down"

    def power_on(self, now):
        return self.state(now) == "up" or bool(self.trouble.get("silent")) or self.on_at is not None

    def act(self, action, now):
        if action in ("shutdown", "off"):
            self.off_at, self.on_at = now + (4 if action == "shutdown" else 1), None
            self.trouble.pop("silent", None)
        elif action in ("reboot", "reset"):
            self.off_at, self.on_at = now + 3, now + 3 + BOOT_SECONDS
        elif action == "on":
            self.on_at = now + BOOT_SECONDS


def build():
    servers[:] = []
    add = lambda *a, **k: servers.append(Server(*a, **k))
    if args.scene in ("one", "one-warn"):
        add("main", "", 64, 503, 4, [("user2", "python3", 13.2, 61, 1, None), ("user1", "jupyter-lab", .4, 6, 0, None), ("user3", "bash", 0, .1, 0, None)], disk=86 if args.scene == "one-warn" else 41)
        return
    if args.scene == "rebuild":
        add("main", "", 16, 64, 0, [("user1", "bash", 0, .2, 0, None)])
        add("n01", "cpu", 32, 192, 0, [("user2", "gmx_mpi", 24, 40, 0, "md_run_a"), ("user3", "Rscript", 3, 18, 0, None)], raid="rebuilding")
        add("n02", "cpu", 32, 192)
        return
    bad = args.scene == "cluster"
    add("main", "", 16, 64, 0, [("user1", "bash", .1, .3, 0, None), ("user2", "vim", 0, .1, 0, None)], **({"raid": "degraded"} if bad else {}))
    plan = [("user2", "gmx_mpi", 31, 22, 0, "md_run_a"), ("user4", "vasp_std", 30, 95, 0, "relax_cell"), ("user3", "Rscript", 6, 150, 0, None), None, ("user5", "bwa", 14, 28, 0, "align_reads"), None, ("user1", "python3", 9, 30, 0, "my_analysis")]
    for i in range(1, args.subs + 1):
        gpu, big = i > args.subs - 6, args.subs - 8 < i <= args.subs - 6
        if gpu:
            used = (i * 3) % 5
            work = [("user%d" % (1 + i % 5), "python3", 4.0 * used, 20 * used, used, "train-model")] if used else []
        else:
            p = plan[(i - 1) % 7]
            work = [p] if p else []
        trouble = {}
        if bad:
            trouble = {3: {"hot": 91, "service": True}, 5: {"no_ipmi": True}, 6: {"no_ipmi": True, "mac": True}, 9: {"off": True}, 7: {"smart": "failing"}, 10: {"smart": "warn"}, 11: {"service": True}, 12: {"raid": "rebuilding", "disk": 91}, 14: {"setup": True}, 17: {"silent": True}, args.subs: {"scratch": 97}}.get(i, {})
        add("n%02d" % i, "gpu" if gpu else "bigmem" if big else "cpu", 64 if gpu else 96 if big else 32, 512 if gpu else 1024 if big else 192, 4 if gpu else 0, work, **trouble)


def find(name):
    return next((s for s in servers if s.name == name), None)


def wobble(seed, now, amount):
    r = random.Random(str(seed))
    return 1 + amount * math.sin(now / (20 + r.random() * 30) + r.random() * 6.28)


def log(user, ip, action, target, result, t=None):
    audit.insert(0, {"time": int(t or time.time()), "user": user, "ip": ip, "action": action, "target": target, "result": result})
    del audit[200:]


def processes(s, now):
    out, add = [], lambda pid, user, comm, cores, mem: (s.name, pid) in killed or out.append(
        {"pid": pid, "user": user, "system": user in ("root", "dbus", "chrony", "srvmon"), "start": 1000 + pid, "cpu": round(100 * cores, 1), "mem": round(100 * mem / s.mem, 1), "rss": int(mem * GIB), "state": "R" if cores > .5 else "S", "comm": comm})
    if s.state(now) != "up":
        return []
    for pid, (user, comm, cores, mem) in enumerate([("root", "systemd", 0, .01), ("root", "sshd", 0, .01), ("root", "kworker/0:1", .02, 0), ("dbus", "dbus-broker", 0, .01), ("chrony", "chronyd", 0, .01), ("root", "systemd-journald", .01, .2), ("srvmon", "python3", .03, .04) if s.main else ("root", "crond", 0, .01)]):
        add([1, 812, 33, 840, 851, 702, 1204][pid], user, comm, cores, mem)
    pid = 5000
    for user, comm, cores, mem, gpus, job in s.work:
        parts = 4 if cores >= 4 else 1
        for k in range(parts):
            pid += 37
            add(pid, user, comm, cores / parts * wobble((s.name, pid), now, .04), mem / parts)
        for extra in ("sshd", "bash"):
            pid += 11
            add(pid, user, extra, 0, .01)
    if args.hostile and s.main:
        add(7001, "<b onmouseover=alert(1)>x</b>", "=cmd|' /C calc'!A0", .5, 1)
    return out


def node_json(s, now):
    state, main = s.state(now), s.main
    seen = None if s.trouble.get("setup") else now - 2 if state == "up" else s.off_at
    status = "on" if state == "up" else "unknown" if not s.ipmi or s.trouble.get("setup") else "on" if s.power_on(now) else "off"
    node = {"name": s.name, "label": s.name, "role": "main" if main else "sub", "group": s.group, "address": s.address, "state": state, "error": None, "last_seen": seen,
            "power": {"status": status, "on": s.ipmi or bool(s.trouble.get("mac")), "shutdown": not main or args.main_power, "reboot": not main or args.main_power, "off": s.ipmi, "reset": s.ipmi},
            "system": {"os": None, "kernel": None, "cpu_model": None, "ncpu": None, "uptime": None}, "load": None, "cpu": {"pct": None, "iowait": None, "cores": []},
            "mem": {"pct": None, "total": None, "used": None, "swap_total": None, "swap_used": None}, "net": {"pct": None, "rx": None, "tx": None, "ifaces": []}, "io": {"read": None, "write": None},
            "fs": [], "gpus": [], "disks": None, "maintenance": None, "temp": None, "temps": [], "raid": [], "users": [], "failed_units": [], "jobs": None if args.no_scheduler else sum(1 for w in s.work if w[5]), "alerts": []}
    al = node["alerts"]
    m = maintenance.get(s.name)
    if m and m["until"] > now:
        node["maintenance"] = m
    if state != "up":
        node["error"] = "SSH login was refused; the monitoring key is not installed on the node" if s.trouble.get("setup") else "No answer from the node (timeout)"
        al.append({"level": "crit", "key": "down", "text": "Node is down: " + node["error"]})
        return node
    ps = processes(s, now)
    used = sum(p["cpu"] for p in ps) / 100
    mem = 4 + sum(p["rss"] for p in ps) / GIB
    pct = min(100.0, 100 * used / s.ncpu)
    rnd = random.Random("%s%d" % (s.name, now // 5))
    full, cores = int(used), []
    for c in range(s.ncpu):
        cores.append(round(rnd.uniform(93, 100) if c < full else rnd.uniform(0, 4), 1))
    temp = s.trouble.get("hot") or round(36 + pct * .3)
    home = 78.3 if args.scene != "healthy" else 52.0
    net = 2e7 * wobble(s.name + "n", now, .8)
    disk = s.trouble.get("disk", 31)
    fs = lambda mount, dev, kind, gib, p: {"mount": mount, "device": dev, "type": kind, "total": int(gib * GIB), "used": int(gib * GIB * p / 100), "pct": float(p), "full_in_days": None}
    node["fs"] = [fs("/", "/dev/sda2", "xfs", 447, disk if len(servers) > 1 else 56), fs("/boot", "/dev/sda1", "xfs", 1, 44)]
    if len(servers) == 1:
        node["fs"] += [fs("/home", "/dev/mapper/vg-home", "xfs", 22300, 72), fs("/data", "/dev/sdb1", "ext4", 7000, disk)]
    else:
        node["fs"].append(fs("/home", "/dev/md0" if main else "main:/home", "xfs" if main else "nfs4", 43 * 1024, home))
        node["fs"][-1]["full_in_days"] = 11.8 if args.scene == "cluster" else None
    if s.trouble.get("disk"):
        node["fs"][-1 if len(servers) == 1 else 0]["full_in_days"] = 6.2 if s.trouble["disk"] > 60 else None
    if s.gpus and len(servers) > 1:
        node["fs"].append(fs("/scratch", "/dev/nvme0n1p1", "xfs", 3500, s.trouble.get("scratch", 33)))
    busy = sum(w[4] for w in s.work)
    for g in range(s.gpus):
        on = g < busy
        owner = next((w[0] for k, w in enumerate(s.work) if sum(x[4] for x in s.work[:k]) <= g < sum(x[4] for x in s.work[:k + 1])), None)
        node["gpus"].append({"procs": [{"pid": 5037 + 37 * g, "user": owner, "mem": 19 * GIB}] if on else [{"pid": 5900, "user": "user3", "mem": 400 * 1024 ** 2}] if g == s.gpus - 1 and not busy else [], "index": g, "name": "GPU Model A 24GB", "util": round(88 * wobble((s.name, g), now, .1)) if on else 0, "mem_used": int((19 if on else .01) * GIB), "mem_total": 24 * GIB, "temp": 71 if on else 34, "power": 251.0 if on else 18.0})
    swap = 0 if s.group == "bigmem" else 16 * GIB
    node.update({
        "system": {"os": "Rocky Linux 9.5", "kernel": "5.14.0-503.el9.x86_64", "cpu_model": "Example CPU 8352 @ 2.60GHz", "ncpu": s.ncpu, "uptime": int(now - 2 - s.boot)},
        "load": [round(used, 2), round(used * .98, 2), round(used * .95, 2)], "cpu": {"pct": round(pct, 1), "iowait": .4, "cores": cores},
        "mem": {"pct": round(100 * mem / s.mem, 1), "total": s.mem * GIB, "used": int(mem * GIB), "swap_total": swap, "swap_used": int(swap * .02)},
        "net": {"pct": round(net / 1.25e8 * 100, 1), "rx": net * .7, "tx": net * .3, "ifaces": [{"name": "eno1", "rx": net * .7, "tx": net * .3, "speed": 1000}]},
        "io": {"read": 3e6 * wobble(s.name + "i", now, .9), "write": 1e6}, "temp": float(temp), "temps": [{"label": "CPU 0", "c": float(temp)}, {"label": "CPU 1", "c": temp - 3.0}, {"label": "NVMe", "c": 39.0}],
        "raid": [{"name": "md0", "state": s.trouble.get("raid", "ok")}] if main or "raid" in s.trouble else [], "users": sorted({w[0] for w in s.work if not w[5]}),
        "disks": [{"name": "sda", "model": "Example SSD 480", "health": s.trouble.get("smart", "ok"), "temp": 33, "wear_pct": 93 if s.trouble.get("smart") == "warn" else 12, "hours": 21000},
                  {"name": "sdb", "model": "Example HDD 8T", "health": "ok" if s.main else "unknown", "temp": 38, "wear_pct": None, "hours": 4100}],
        "failed_units": ["example-backup.service"] if s.trouble.get("service") else []})
    if pct >= 95:
        al.append({"level": "warn", "key": "cpu", "text": "CPU use %.0f%%" % pct})
    if temp >= 85:
        al.append({"level": "warn", "key": "temp", "text": "Temperature %d C" % temp})
    for f in node["fs"]:
        if f["pct"] >= 85:
            al.append({"level": "crit" if f["pct"] >= 95 else "warn", "key": "disk:" + f["mount"], "text": "Disk %s %.0f%% full" % (f["mount"], f["pct"])})
    for r in node["raid"]:
        if r["state"] != "ok":
            al.append({"level": "crit" if r["state"] == "degraded" else "warn", "key": "raid:" + r["name"], "text": "RAID %s is %s" % (r["name"], r["state"])})
    for f in node["fs"]:
        if f["full_in_days"] is not None and f["full_in_days"] <= 7:
            al.append({"level": "warn", "key": "disk_forecast:" + f["mount"], "text": FORECAST % (f["mount"], f["full_in_days"])})
    for d in node["disks"]:
        if d["health"] in SMART:
            al.append({"level": "crit" if d["health"] == "failing" else "warn", "key": "smart:" + d["name"], "text": SMART[d["health"]] % d["name"]})
    if args.hostile and main:
        al.append({"level": "warn", "key": "x", "text": "<script>alert(2)</script> " + "verylongword" * 12})
        node["label"] = "a-very-long-server-label-that-has-no-spaces-at-all"
    al.sort(key=lambda a: a["level"] != "crit")
    if args.api == "1.1":
        for f in node["fs"]:
            del f["full_in_days"]
        for g in node["gpus"]:
            del g["procs"]
        del node["disks"], node["maintenance"]
        for a in al:
            del a["key"]
    return node


def checks(now):
    if args.no_checks or len(servers) < 4:
        return []
    bad = args.scene == "cluster"
    one = lambda name, label, kind, target, state, age, ms, **more: dict({"name": name, "label": label, "kind": kind, "target": target, "state": state, "since": now - age, "checked": now - 20, "ms": ms, "status": 200 if kind == "http" and state == "up" else None, "cert_days": None, "error": None, "up_pct_30d": 100.0, "alerts": []}, **more)
    out = [one("homepage", "Lab website", "http", "https://www.example.org/", "up", 86400 * 41, 84.2, cert_days=12 if bad else 64, up_pct_30d=99.97),
           one("db", "Sample database", "tcp", "192.0.2.20:5432", "down" if bad else "up", 2700 + now - START if bad else 86400 * 3, None if bad else 3.1, error="The connection was refused" if bad else None, up_pct_30d=98.6),
           one("wiki", "Wiki", "http", "http://192.0.2.21/", "up", 86400 * 9, 1530.0)]
    for c in out:
        if c["state"] == "down":
            c["alerts"].append({"level": "crit", "key": "down", "text": "Check failed: " + c["error"]})
        if c["cert_days"] is not None and c["cert_days"] <= 21:
            c["alerts"].append({"level": "warn", "key": "cert", "text": "Certificate expires in %d days" % c["cert_days"]})
    return out


def event_list(now, days):
    """Open events follow the alerts; a few made-up past ones are added at the start."""
    live, start_of = {}, {}
    for kind, targets in (("node", [node_json(s, now) for s in servers]), ("check", checks(now))):
        for x in targets:
            for a in x["alerts"]:
                live[(kind, x["name"], a.get("key", a["text"]))] = a
                start_of[(kind, x["name"], "down")] = x.get("since") or x.get("last_seen") or START - 90000
    for k, a in live.items():
        e = events.get(k)
        if not e or e["ended"]:
            age = random.Random(str(k)).randint(1200, 200000) if now - START < 60 and "/home" not in k[2] else 90000 if "/home" in k[2] else 10
            if k[2] == "down":
                age = now - start_of[k]
            events[k] = e = {"id": len(events) + 1 + 1000 * bool(e), "kind": k[0], "target": k[1], "key": k[2], "started": now - age, "ended": None, "outcome": None, "closable": False, "ack": None}
        e.update(level=a["level"], text=a["text"])
    for k, e in events.items():
        if not e["ended"] and k not in live and not e.get("closable"):
            e.update(ended=now, outcome="solved")
    return sorted((e for e in events.values() if not e["ended"] or e["ended"] > now - days * 86400), key=lambda e: -e["started"])


def settings(now):
    on = args.scene == "cluster"
    return {"notify": {"min_level": "crit", "repeat_hours": 24, "mail_to": ["admin@example.org"] if on else [], "channels": [
                {"channel": "mail", "kind": "mail", "last": {"time": now - 7300, "ok": True, "message": "sent"}, "waiting": 0},
                {"channel": "webhook", "kind": "slack", "last": {"time": now - 900, "ok": False, "message": "the webhook refused (HTTP 403): the address or token is wrong or was withdrawn"}, "waiting": 2}] if on else []},
            "proxy": {"on": on, "client_ip_header": "X-Forwarded-For", "trusted": ["127.0.0.1/32"] if on else [], "public_host": ["monitor.example.org"] if on else [], "read_only": True},
            "totp": "external" if on else "off", "metrics": False, "checks": len(checks(now)), "allow_main_power": args.main_power, "session_minutes": 60, "terminal": {"enabled": args.terminal, "idle_minutes": args.idle, "max_hours": 8, "external": False}, "version": "mock", "python": "3.9.21"}


def past_events(now):
    def add(target, key, level, text, ago, lasted, ack=None, kind="node", outcome="solved"):
        e = {"id": 500 + len(events), "kind": kind, "target": target, "key": key, "level": level, "text": text, "started": now - ago, "ended": now - ago + lasted if lasted else None, "outcome": outcome if lasted else None, "closable": not lasted, "ack": ack and {"user": ack[0], "time": now - ago + 600, "note": ack[1]}}
        events[(kind, target, key, ago)] = e
    if args.scene != "cluster":
        return
    add("n02", "down", "crit", "Node is down: No answer from the node (timeout)", 86400 * 2, 4100, ("admin", "power cable was loose"))
    add("n04", "temp", "warn", "Temperature 88 C", 86400 * 5, 1900)
    add("n08", "cpu", "warn", "CPU use 99%", 86400 * 5, 9000)
    add("homepage", "down", "crit", "Check failed: Unexpected HTTP status 502", 86400 * 6, 700, ("admin", ""), "check")
    add("n21", "gpu_temp:2", "warn", "GPU 2 temperature 91 C", 86400 * 8, 3600, ("admin", "fan replaced"))
    add("n16", "smart:sdb", "crit", "Disk sdb reports that it is failing (SMART) (no longer reported)", 86400 * 3, 0)
    add("n04", "disk:/mnt/usb", "warn", "Disk /mnt/usb 92% full (no longer reported)", 86400 * 2, 0)
    add("n13", "disk:/data", "warn", "Disk /data 88% full (no longer reported)", 86400 * 4, 90000, outcome="lost")
    for s in servers[:20]:
        add(s.name, "disk:/home", "warn", "Disk /home 91% full", 86400 * 12, 172800, ("admin", "asked everybody to clean up") if s.main else None)
    for k in range(6):
        add("n%02d" % (12 + k), "mem", "warn", "Memory use 97%", 86400 * (13 + k), 1200 + 600 * k)


def clock(s):
    """As squeue writes it: 1-02:03:04, 2:03:04 or 3:04."""
    d, h, m, s = s // 86400, s // 3600 % 24, s // 60 % 60, s % 60
    return "%d-%02d:%02d:%02d" % (d, h, m, s) if d else "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def jobs(now):
    if args.no_scheduler:
        return {"scheduler": None, "error": None, "jobs": []}
    out = []
    for s in servers:
        for w in s.work:
            if w[5] and s.state(now) == "up":
                k = len(out)
                out.append({"id": str(4100 + k), "name": w[5], "user": w[0], "state": "RUNNING", "queue": s.group or "normal", "nodes": s.name, "cores": int(w[2]) or 1, "elapsed": clock(int(5000 * (k + 1) + now - START))})
    if len(servers) > 3:
        out += [{"id": str(4200 + k), "name": n, "user": u, "state": "PENDING", "queue": "normal", "nodes": "", "cores": 32, "elapsed": "0:00"} for k, (u, n) in enumerate([("user1", "my_next_run"), ("user4", "relax_cell_2")])]
    return {"scheduler": "slurm", "error": None, "jobs": out}


def day(s, t):
    """The daily rhythm of a server's use, around 1."""
    return 1 + .4 * math.sin(6.28 * t / 86400 + len(s.work) + s.ncpu) + .05 * math.sin(t / 700)


def past(s, t, now):
    """(cpu %, memory %, GPU %) at time t. At `now` it equals what /api/nodes shows, so graph and cards agree."""
    f = day(s, t) / day(s, now)
    mem = 100 * (4 + sum(w[3] for w in s.work)) / s.mem
    return (min(100, 100 * (sum(w[2] for w in s.work) + .06) / s.ncpu * f), min(98, mem * (.8 + .2 * f)),
            min(100, 88 * sum(w[4] for w in s.work) / float(s.gpus) * f) if s.gpus else None)


def history(s, rng):
    now, span = time.time(), RANGES[rng]
    n, pts = 60 if rng == "1h" else 360, []
    if s.trouble.get("setup"):
        return {"points": []}
    for k in range(n):
        t = now - span + span * (k + 1) / n
        if s.off_at and t > s.off_at and (not s.boot > s.off_at or t < s.boot):
            pts.append({"t": int(t), "cpu": None, "mem": None, "rx": None, "tx": None, "gpu": None, "temp": None})
            continue
        cpu, mem, gpu = past(s, t, now)
        pts.append({"t": int(t), "cpu": round(cpu, 1), "mem": round(mem, 1), "rx": 1.4e7 * day(s, t), "tx": 6e6 * day(s, t), "gpu": None if gpu is None else round(gpu, 1),
                    "temp": round(s.trouble.get("hot") or 36 + cpu * .3, 1)})
    return {"points": pts}


def report(rng):
    now, loc = time.time(), time.localtime()
    month = lambda k: time.mktime((loc.tm_year, loc.tm_mon + k, 1, 0, 0, 0, 0, 0, -1))
    lo, hi = {"this_month": (month(0), now), "last_month": (month(-1), month(0))}.get(rng) or (now - RANGES[rng], now)
    out = {"from": lo, "to": hi, "nodes": [], "users": []}
    begin = now - 86400 * args.days
    if begin > lo + 60:
        out["data_from"] = begin
    lo = max(lo, begin)
    span, users, gpu = max(0, hi - lo), {}, {}
    if not span:
        return out
    for s in servers:
        dead = bool(s.trouble.get("setup"))
        seen = [past(s, lo + span * k / 300, now) for k in range(301)]
        mean, top = lambda i: round(sum(x[i] for x in seen) / len(seen), 1), lambda i: round(max(x[i] for x in seen), 1)
        out["nodes"].append({"node": s.name, "cpu_avg": None if dead else mean(0), "cpu_max": None if dead else top(0), "mem_avg": None if dead else mean(1), "mem_max": None if dead else top(1),
                             "rx_bytes": None if dead else int(1.4e7 * span), "tx_bytes": None if dead else int(6e6 * span),
                             "up_pct": 0.0 if dead else 99.0 if s.trouble.get("off") or s.trouble.get("silent") else 100.0, "samples": int(span / args.interval)})
        held = span / 3600 * mean(2) / 88 if s.gpus and not dead else 0
        hours, total = span / 3600 * s.ncpu * mean(0) / 100, sum(w[2] for w in s.work) + .06
        for w in [] if dead else s.work + [("root", "", .06)]:
            users[w[0]] = users.get(w[0], 0) + hours * w[2] / total
            gpu[w[0]] = gpu.get(w[0], 0) + (held * s.gpus * w[4] / max(1, sum(x[4] for x in s.work)) if len(w) > 4 else 0)
    out["users"] = sorted(({"user": u, "core_hours": round(h, 2)} for u, h in users.items()), key=lambda x: -x["core_hours"])
    if args.api == "1.2":
        for u in out["users"]:
            u["gpu_hours"] = round(gpu[u["user"]], 2) if any(gpu.values()) else None
    if args.hostile:
        out["users"].append({"user": "=1+1", "core_hours": 1.5})
    return out


class Shell(object):
    """A pretend ssh and shell over WebSocket. The password is "pw"; nothing is ever executed."""

    def __init__(self, handler):
        self.h, self.size, self.node, self.rest, self.name, self.signed_in = handler, (80, 24), "", "", "", False

    def run(self):
        h = self.h
        accept = base64.b64encode(hashlib.sha1((h.headers.get("Sec-WebSocket-Key", "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        h.send_response(101)
        for k, v in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", accept)):
            h.send_header(k, v)
        h.end_headers()
        h.close_connection = True
        try:
            kind, data = self.read()
            self.node, login, user = tickets.pop(data.decode(), ("", "", ""))
            if not self.node:
                return self.end("error")
            log(user, "198.51.100.7", "terminal open", "%s %s" % (self.node, login if self.node == "main" else "(not signed in)"), "ok")
            self.name = login if self.node == "main" else "(not signed in)"
            reason = self.session(login, user)
            log(user, "198.51.100.7", "terminal close", "%s %s" % (self.node, self.name), "ok: %s after 60 s%s" % (reason, "" if self.signed_in else ", nobody signed in"))
            self.end(reason)
        except (OSError, ValueError, struct.error):
            pass

    def read(self):
        while True:
            a, b = self.h.rfile.read(2)
            n = b & 127
            n = struct.unpack(">H", self.h.rfile.read(2))[0] if n == 126 else struct.unpack(">Q", self.h.rfile.read(8))[0] if n == 127 else n
            mask = self.h.rfile.read(4)
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(self.h.rfile.read(n)))
            if a & 15 == 8:
                raise ValueError("closed")
            if a & 15 == 1 and data.startswith(b"{"):
                m = json.loads(data.decode())
                if m.get("type") == "resize":
                    self.size = (m["cols"], m["rows"])
                elif m.get("type") == "active" and args.verbose:
                    print("active", flush=True)
                continue
            return a & 15, data

    def frame(self, op, data):
        head = bytes([128 | op]) + (bytes([len(data)]) if len(data) < 126 else b"\x7e" + struct.pack(">H", len(data)) if len(data) < 65536 else b"\x7f" + struct.pack(">Q", len(data)))
        self.h.wfile.write(head + data)
        self.h.wfile.flush()

    def out(self, text):
        self.frame(2, text.encode())

    def end(self, reason):
        self.frame(1, json.dumps({"type": "end", "reason": reason}).encode())
        self.frame(8, struct.pack(">H", 1000))

    def line(self, prompt, echo=True):
        self.out(prompt)
        text = ""
        while True:
            data = self.rest or self.read()[1].decode("utf-8", "replace").replace("\x1b[200~", "").replace("\x1b[201~", "")
            self.rest = ""
            for k, c in enumerate(data):
                if c == "\r":
                    self.out("\r\n")
                    self.rest = data[k + 1:]
                    return text
                if c == "\x03":
                    self.out("^C\r\n")
                    return ""
                if c == "\x04":
                    return None
                if c == "\x7f":
                    if text and echo:
                        wide = ord(text[-1]) > 0x1100
                        self.out("\b \b" * (2 if wide else 1))
                    text = text[:-1]
                elif c >= " ":
                    text += c
                    if echo:
                        self.out(c)

    def session(self, login, user):
        s = find(self.node)
        if s.state(time.time()) != "up":
            time.sleep(1)
            self.out("ssh: connect to host %s port 22: No route to host\r\n" % s.address)
            return "exit"
        for k in range(3):
            if self.line("%s@%s's password: " % (login, s.address), False) == "pw":
                break
            self.out("Permission denied, please try again.\r\n")
        else:
            return "exit"
        self.signed_in, self.name = True, login
        if self.node != "main":
            log(user, "198.51.100.7", "terminal sign-in", "%s %s" % (self.node, login), "ok")
        self.out("Last login: Sat Dec 19 09:12:44 from 198.51.100.7\r\nThis is a pretend shell. Try: ls, 한글, size, colors, evil, flood, idle, exit\r\n")
        while True:
            c = self.line("\x1b[1;32m%s@%s\x1b[0m:\x1b[1;34m~\x1b[0m$ " % (login, self.node))
            if c in (None, "exit"):
                return "exit"
            if c in ("idle", "max_time", "signed_out", "off", "error"):
                return c
            if c == "drop":
                raise ValueError
            if c == "ls":
                self.out("\x1b[1;34mprojects\x1b[0m  \x1b[1;32mrun.sh\x1b[0m  notes.txt  결과_보고서.txt\r\n")
            elif c == "size":
                self.out("%d columns, %d rows\r\n" % self.size)
            elif c == "한글":
                self.out("| 이름     | 값   |\r\n| 서버하나 | 12   |\r\n| server01 | 1234 |\r\n")
            elif c == "colors":
                self.out("".join("\x1b[%dm color%d \x1b[0m" % (k, k) for k in list(range(30, 38)) + list(range(90, 98))) + "\r\n\x1b[38;2;255;120;0mtrue colour\x1b[0m \x1b[4mline\x1b[0m \x1b[1mbold\x1b[0m\r\n")
            elif c == "evil":
                self.out("\x1b]0;n01 - harmless\x07\x1b]2;n01\x07\x1b]52;c;cm0gLXJmIH4K\x07\x1b]8;;https://evil.example.org/\x07click me\x1b]8;;\x07 <img src=x onerror=alert(1)> \x1b[21t\r\n")
            elif c == "flood":
                for k in range(800):
                    self.out("x" * 65000 + "\r\n")
            elif c:
                self.out("%s: command not found\r\n" % c)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        if args.verbose:
            BaseHTTPRequestHandler.log_message(self, fmt, *a)

    def send(self, code, body, ctype="application/json", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))), ("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"), ("Cache-Control", "no-store")) + tuple(extra):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def fail(self, code, err, message=""):
        body = {"error": err, "message": message}
        if code == 401:
            body["site"] = args.site
        self.send(code, body)

    def session(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "srvmon_session" and v in sessions:
                return sessions[v]
        return None

    def do_GET(self):
        url = urlsplit(self.path)
        path, q = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
        if not path.startswith("/api/"):
            f = path.lstrip("/") or "index.html"
            full = os.path.join(STATIC, f)
            if ".." in f or not os.path.isfile(full):
                return self.fail(404, "not_found")
            with open(full, "rb") as fh:
                return self.send(200, fh.read(), TYPES.get(os.path.splitext(f)[1], "application/octet-stream"))
        s, now = self.session(), time.time()
        if path == "/api/terminal/ws" and s:
            return Shell(self).run()
        if not s:
            return self.fail(401, "unauthorized")
        if path == "/api/me":
            me = dict(s, site=args.site, version="mock")
            if not args.old_api:
                if args.api == "1.2":
                    me.update(external=args.outside, read_only=args.outside and not args.outside_write)
                if args.alarm and not args.outside and s["user"] == "user1":
                    me.update(password_warning=int(START) - 600)
                if args.api == "1.2":
                    me["terminal"] = bool(s["admin"] and args.terminal and not args.outside)
                me.update(contact=args.contact, main_name="main", main_address="192.0.2.10")
            return self.send(200, me)
        if path == "/api/nodes":
            return self.send(200, {"time": now, "interval": args.interval, "nodes": [node_json(x, now) for x in servers]})
        if path.startswith("/api/nodes/") and path.endswith("/processes"):
            x = find(unquote(path[len("/api/nodes/"):-len("/processes")]))
            return self.send(200, {"time": now, "processes": processes(x, now)}) if x else self.fail(404, "unknown_node")
        if path == "/api/jobs":
            return self.send(200, jobs(now))
        if path == "/api/report":
            if q.get("range") in RANGES or (not args.old_api and q.get("range") in ("this_month", "last_month")):
                return self.send(200, report(q["range"]))
            return self.fail(400, "bad_request", "range must be one of ...")
        if path == "/api/history":
            if q.get("range") not in RANGES:
                return self.fail(400, "bad_request", "range must be one of ...")
            x = find(q.get("node"))
            return self.send(200, history(x, q["range"])) if x else self.fail(404, "unknown_node")
        if path == "/api/audit":
            return self.send(200, {"entries": audit}) if s["admin"] else self.fail(403, "forbidden")
        if args.api == "1.2":
            if path == "/api/events":
                return self.send(200, {"events": [e for e in event_list(now, float(q.get("days", 30))) if q.get("state") == "all" or not e["ended"]]})
            if path == "/api/checks":
                return self.send(200, {"checks": checks(now)})
            if path == "/api/settings":
                return self.send(200, settings(now)) if s["admin"] else self.fail(403, "forbidden")
        self.fail(404, "not_found")

    def do_POST(self):
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode() or "{}")
        except ValueError:
            return self.fail(400, "bad_request")
        ip = "198.51.100.7"
        if self.path == "/api/login":
            user = data.get("username")
            with lock:
                if failures.get(user, 0) >= 5:
                    return self.fail(429, "locked", "Too many failed attempts. Try again in 10 minute(s).")
                if user not in ACCOUNTS or ACCOUNTS[user][0] != data.get("password"):
                    failures[user] = failures.get(user, 0) + 1
                    log("(unknown account)" if user not in ACCOUNTS else user, ip, "login", "", "refused: bad_credentials")
                    return self.fail(401, "bad_credentials")
                if args.otp and user == "user1":
                    return self.fail(401, "otp_not_set_up")
                if args.otp and not data.get("otp"):
                    return self.fail(401, "otp_required")
                if args.otp and data["otp"] != "123456":
                    failures[user] = failures.get(user, 0) + 1
                    return self.fail(401, "bad_credentials")
                failures.pop(user, None)
                token = secrets.token_hex(16)
                sessions[token] = {"user": user, "admin": ACCOUNTS[user][1], "csrf": secrets.token_hex(16)}
                log(user, ip, "login", "", "ok (admin)" if ACCOUNTS[user][1] else "ok")
            return self.send(200, sessions[token], extra=[("Set-Cookie", "srvmon_session=%s; HttpOnly; SameSite=Strict; Path=/" % token)])
        s = self.session()
        if not s:
            return self.fail(401, "unauthorized")
        if self.headers.get("X-CSRF-Token") != s["csrf"]:
            return self.fail(403, "csrf")
        if self.path == "/api/logout":
            for k in [k for k, v in sessions.items() if v is s]:
                del sessions[k]
            return self.send(200, {"ok": True})
        if not s["admin"]:
            return self.fail(403, "forbidden")
        if args.outside and not args.outside_write:
            return self.fail(403, "read_only")
        if args.api == "1.2" and self.path.startswith("/api/events/") and self.path.endswith("/ack"):
            e = next((x for x in events.values() if str(x["id"]) == self.path.split("/")[3] and not x["ended"]), None)
            if not e:
                return self.fail(404, "unknown_event")
            e["ack"] = {"user": s["user"], "time": time.time(), "note": data.get("note", "")}
            log(s["user"], ip, "ack", "%s %s" % (e["target"], e["key"]), "ok")
            return self.send(200, {"event": e})
        if args.api == "1.2" and self.path.startswith("/api/events/") and self.path.endswith("/close"):
            e = next((x for x in events.values() if str(x["id"]) == self.path.split("/")[3] and not x["ended"] and x.get("closable")), None)
            if not e:
                return self.fail(404, "unknown_event")
            if not data.get("note"):
                return self.fail(400, "bad_request", "a note is required")
            e.update(ended=time.time(), outcome="lost", closable=False, ack={"user": s["user"], "time": time.time(), "note": data["note"]})
            log(s["user"], ip, "close", "%s %s" % (e["target"], e["key"]), "ok: " + data["note"])
            return self.send(200, {"ok": True, "event": e})
        if self.path == "/api/terminal":
            if not args.terminal:
                return self.fail(404, "terminal_off")
            if not find(data.get("node")):
                return self.fail(404, "unknown_node")
            if data.get("login") == "busy":
                return self.fail(429, "busy")
            if data.get("login") == "locked":
                return self.fail(429, "locked", "Too many failed sign-ins in terminals. Try again in 7 minute(s).")
            ticket = secrets.token_urlsafe(24)
            tickets[ticket] = (data["node"], data.get("login") or s["user"], s["user"])
            return self.send(200, {"ticket": ticket})
        if args.api == "1.2" and self.path == "/api/maintenance":
            for n in data["targets"]:
                maintenance.pop(n, None)
                if data["minutes"]:
                    maintenance[n] = {"until": time.time() + 60 * data["minutes"], "user": s["user"], "reason": data.get("reason", "")}
            log(s["user"], ip, "maintenance", ",".join(data["targets"]), "ok: %d minutes" % data["minutes"] if data["minutes"] else "ok: ended")
            return self.send(200, {"ok": True})
        if args.api == "1.2" and self.path == "/api/notify/test":
            time.sleep(1)
            log(s["user"], ip, "notify test", "", "ok: mail delivered, webhook failed")
            return self.send(200, {"results": NOTIFY_TEST})
        if self.path.endswith("/kill"):
            name = unquote(self.path[len("/api/nodes/"):-len("/kill")])
            killed.add((name, data.get("pid")))
            message = "SIG%s sent to process %s" % (data.get("signal"), data.get("pid"))
            log(s["user"], ip, "kill -%s" % data.get("signal"), "%s pid %s" % (name, data.get("pid")), "ok: " + message)
            return self.send(200, {"ok": True, "message": message})
        if self.path == "/api/power":
            return self.power(s, data, ip)
        self.fail(404, "not_found")

    def power(self, s, data, ip):
        act, names, now = data.get("action"), data.get("nodes") or [], time.time()
        if "main" in names and data.get("confirm") != "main":
            return self.fail(400, "confirm_required")
        if act != "status" and args.otp and not data.get("otp"):
            return self.fail(401, "otp_required")
        if act != "status" and (data.get("password") != ACCOUNTS[s["user"]][0] or args.otp and data["otp"] != "123456"):
            log(s["user"], ip, act, ",".join(names), "refused: bad_password")
            return self.fail(401, "bad_password", "Wrong password. Nothing was done.")
        if act != "status":
            for n in names:
                log(s["user"], ip, act, n, "requested")
        time.sleep(.6)
        out = []
        for n in names:
            x = find(n)
            if act == "status":
                ok = x.ipmi or x.state(now) == "up"
                msg = "power is %s (reported by the BMC)" % ("on" if x.power_on(now) else "off") if x.ipmi else "power is on (the node answers over SSH)" if ok else "power state unknown: no answer (switched off, or blocked by a firewall)"
            elif n == args.fail:
                ok, msg = False, "not confirmed (no answer in time): the command may or may not have arrived"
            elif act in ("shutdown", "reboot") and x.state(now) != "up":
                ok, msg = False, "could not connect, nothing was sent: no answer (switched off, or blocked by a firewall)"
            else:
                ok, msg = True, {"on": "power-on accepted by the BMC; booting takes a few minutes", "off": "hard power off accepted by the BMC", "reset": "hard power reset accepted by the BMC"}.get(act, "%s accepted by the node; it starts in a few seconds" % act)
                x.act(act, now)
            out.append({"node": n, "ok": ok, "message": msg})
            log(s["user"], ip, act, n, ("ok: " if ok else "failed: ") + msg)
        return self.send(200, {"results": out})


class HTTP(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def demote(*_):
    """kill -USR2: the administrators who are signed in lose their rights, as after a change of the conf."""
    for s in sessions.values():
        if s["admin"]:
            s["admin"] = False
            log(s["user"], "", "rights", "", "ok: not an administrator any more: not in admin_groups")


def add_node(*_):
    servers.append(Server("n%02d" % len(servers), "cpu", 32, 192))
    sessions.clear()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--scene", choices=("cluster", "healthy", "one", "one-warn", "rebuild"), default="cluster")
    ap.add_argument("--subs", type=int, default=24, help="number of servers besides the main one (cluster, healthy)")
    ap.add_argument("--interval", type=int, default=5)
    ap.add_argument("--days", type=float, default=200, help="how many days ago the records begin")
    ap.add_argument("--site", default="Example Lab")
    ap.add_argument("--contact", default="")
    ap.add_argument("--fail", default="n04", help="this server never confirms a power command")
    ap.add_argument("--main-power", action="store_true", help="allow shutdown and restart of the main server")
    ap.add_argument("--old-api", action="store_true", help="leave out contact, main_address and the monthly reports")
    ap.add_argument("--api", choices=("1.1", "1.2"), default="1.2", help="1.1 = without events, checks, maintenance, disk health and settings")
    ap.add_argument("--otp", action="store_true", help="ask for a code at login (123456)")
    ap.add_argument("--outside", action="store_true", help="sessions come from outside and may only look")
    ap.add_argument("--outside-write", action="store_true", help="with --outside: not read-only")
    ap.add_argument("--terminal", action="store_true", help="browser terminal with a pretend shell, password pw")
    ap.add_argument("--idle", type=int, default=15, help="idle minutes shown for the terminal")
    ap.add_argument("--alarm", action="store_true", help="somebody entered user1's password with wrong codes")
    ap.add_argument("--no-checks", action="store_true")
    ap.add_argument("--hostile", action="store_true", help="names containing HTML, formulas and very long words")
    ap.add_argument("--no-scheduler", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    build()
    if args.api == "1.2":
        past_events(time.time())
        if args.scene == "cluster":
            maintenance["n15"] = {"until": time.time() + 2400, "user": "admin", "reason": "adding memory"}
    ago = time.time() - 86400
    if len(servers) > 4:
        for j, node in enumerate(("n02", "n03")):
            log("admin", "198.51.100.7", "reboot", node, "requested", ago)
        for j, node in enumerate(("n02", "n03")):
            log("admin", "198.51.100.7", "reboot", node, "ok: reboot accepted by the node; it starts in a few seconds", ago + 2 + j)
    log("user1", "198.51.100.9", "login", "", "ok", time.time() - 7200)
    if args.terminal:
        for k, why in enumerate(("closed after 95 s", "lost after 12 s, nobody signed in")):
            log("admin", "198.51.100.7", "terminal close", "main admin", "ok: " + why, time.time() - 3000 + k)
        t = time.time() - 2900
        for k, (action, target, result) in enumerate((
                ("terminal open", "n01 (not signed in)", "ok"), ("terminal sign-in", "n01 root1", "ok"), ("terminal close", "n01 root1", "ok: idle after 900 s"),
                ("terminal open", "n02 (not signed in)", "ok"), ("terminal close", "n02 (not signed in)", "ok: exit after 20 s, nobody signed in"),
                ("terminal open", "main (unknown account)", "refused: bad_request"))):
            log("admin", "198.51.100.7", action, target, result, t + k)
    log("(unknown account)", "198.51.100.9", "login", "", "refused: bad_credentials", time.time() - 2800)
    for k, why in enumerate(("signed out: the account does not exist any more", "signed out: the account is locked or expired", "signed out: another account has this name now", "signed out: not in allow_groups any more",
                             "not an administrator any more: not in admin_groups", "not an administrator any more: the account could not be checked for 15 minutes")):
        log("user%d" % (k + 2), "", "rights", "", "ok: " + why, time.time() - 2700 + k)
    if args.alarm:
        log("user1", "203.0.113.50", "password alarm", "from outside", "warning: right password, but wrong one-time codes again and again. Somebody may know this password", time.time() - 600)
    signal.signal(signal.SIGUSR1, add_node)
    signal.signal(signal.SIGUSR2, demote)
    print("mock on http://127.0.0.1:%d  (admin/admin, user1/user1)" % args.port, flush=True)
    HTTP(("127.0.0.1", args.port), Handler).serve_forever()
