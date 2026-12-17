#!/usr/bin/env python3
"""Mock API for looking at and testing the web pages. Standard library only, made-up data, never used in production.

    python3 tests/mock_server.py [--port 18080] [--hostile] [--no-scheduler] [--subs 24]

Accounts: admin/admin (administrator), user1/user1 (read only). Plain HTTP on 127.0.0.1 only.
"""
import argparse
import json
import math
import os
import random
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, unquote, urlsplit

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "srvmon", "static")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
ACCOUNTS = {"admin": ("admin", True), "user1": ("user1", False)}
RANGES = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}
USERS = ["user1", "user2", "user3", "user4", "user5"]
GIB = 1024 ** 3
START = time.time()

args = None
lock = threading.Lock()
sessions = {}
failures = {}
audit = []
power = {}       # name -> on|off
killed = set()   # (node, pid)


def clock(s):
    """As squeue writes it: 1-02:03:04, 2:03:04 or 3:04."""
    d, h, m, s = s // 86400, s // 3600 % 24, s // 60 % 60, s % 60
    return "%d-%02d:%02d:%02d" % (d, h, m, s) if d else "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def wave(seed, t, period, lo, hi):
    rnd = random.Random(seed)
    a, b = rnd.random() * 6.28, rnd.random() * 6.28
    v = 0.5 + 0.35 * math.sin(6.28 * t / period + a) + 0.15 * math.sin(6.28 * t / (period / 7.3) + b)
    return lo + (hi - lo) * max(0.0, min(1.0, v))


def log(user, ip, action, target, result, t=None):
    audit.insert(0, {"time": t or time.time(), "user": user, "ip": ip, "action": action, "target": target, "result": result})
    del audit[200:]


def names():
    return ["main"] + ["n%02d" % i for i in range(1, args.subs + 1)]


def kind(i):
    return "main" if i == 0 else "gpu" if i > args.subs - 6 else "bigmem" if i > args.subs - 8 else "cpu"


def make_node(i, name, now):
    grp = kind(i)
    main = i == 0
    down = power.get(name) == "off" or i in (9, 17)
    unknown = i == 14
    ipmi = not main and i not in (5, 6)
    node = {
        "name": name, "label": name, "role": "main" if main else "sub", "group": grp,
        "address": "192.0.2.%d" % (10 + i), "state": "down" if down else "unknown" if unknown else "up",
        "error": None, "last_seen": now - 2,
        "power": {"status": "on" if main or not down else "off", "on": ipmi or i == 5, "shutdown": True, "reboot": True, "off": ipmi, "reset": ipmi},
        "system": {"os": None, "kernel": None, "cpu_model": None, "ncpu": None, "uptime": None}, "load": None,
        "cpu": {"pct": None, "iowait": None, "cores": []},
        "mem": {"pct": None, "total": None, "used": None, "swap_total": None, "swap_used": None},
        "net": {"pct": None, "rx": None, "tx": None, "ifaces": []}, "io": {"read": None, "write": None}, "fs": [], "gpus": [],
        "temp": None, "temps": [], "raid": [], "users": [], "failed_units": [], "jobs": None, "alerts": [],
    }
    if i == 6:
        node["power"]["status"] = "unknown"
    if down:
        node["last_seen"] = now - 5400
        node["error"] = "No answer from the node (timeout)"
        node["alerts"] = [{"level": "crit", "text": "Node is down: " + node["error"]}]
        return node
    if unknown:
        node["last_seen"] = None
        node["power"]["status"] = "unknown"
        node["error"] = "SSH login was refused; the monitoring key is not installed on the node"
        return node
    ncpu = {"main": 16, "gpu": 64, "bigmem": 96}.get(grp, 32)
    busy = random.Random(name).random()
    lo, hi = (85, 100) if busy > .6 else (0, 6) if busy < .25 else (20, 75)
    cpu = wave(name + "c", now, 900, lo, hi)
    total = {"main": 64, "gpu": 512, "bigmem": 1024}.get(grp, 192) * GIB
    mem = 96.4 if i == 3 else wave(name + "m", now, 1800, 8, 80)
    speed = 10000 if grp in ("main", "gpu") else 1000
    rx, tx = wave(name + "r", now, 300, 2e4, speed * 4e4), wave(name + "t", now, 400, 1e4, speed * 2e4)
    home = 78.3 + (now - START) / 36000.0
    fs = [{"mount": "/", "device": "/dev/sda2", "type": "xfs", "total": 447 * GIB, "used": int(447 * GIB * (.91 if i == 12 else .12 + busy * .4)), "pct": 91.0 if i == 12 else round(12 + busy * 40, 1)},
          {"mount": "/home", "device": "/dev/md0" if main else "main:/home", "type": "xfs" if main else "nfs4", "total": 43 * 1024 * GIB, "used": int(43 * 1024 * GIB * home / 100), "pct": round(home, 1)}]
    if grp == "gpu":
        fs.append({"mount": "/scratch", "device": "/dev/nvme0n1p1", "type": "xfs", "total": 3500 * GIB, "used": int(3500 * GIB * (.97 if i == args.subs else .33)), "pct": 97.0 if i == args.subs else 33.0})
        node["gpus"] = [{"index": g, "name": "GPU Model A 24GB", "util": None if (i == args.subs - 1 and g == 2) else round(wave("%s g%d" % (name, g), now, 600, 0 if g else 60, 100)),
                         "mem_used": int(wave("%s v%d" % (name, g), now, 900, 1, 23) * GIB), "mem_total": 24 * GIB, "temp": round(wave("%s h%d" % (name, g), now, 900, 41, 79)),
                         "power": round(wave("%s p%d" % (name, g), now, 600, 40, 300), 1)} for g in range(4)]
    temp = None if i == 8 else 91.0 if i == 3 else round(38 + cpu * .35, 1)
    cores = [round(max(0, min(100, cpu + random.Random("%s%d%d" % (name, c, now // 5)).uniform(-22, 22))), 1) for c in range(ncpu)]
    node.update({
        "system": {"os": "Rocky Linux 9.5", "kernel": "5.14.0-503.el9.x86_64", "cpu_model": "Example CPU 8352 @ 2.60GHz", "ncpu": ncpu, "uptime": 3600 * 24 * (3 + i) + 4000},
        "load": [round(cpu * ncpu / 100, 2), round(cpu * ncpu / 108, 2), round(cpu * ncpu / 115, 2)],
        "cpu": {"pct": round(cpu, 1), "iowait": round(wave(name + "w", now, 500, 0, 4), 1), "cores": cores},
        "mem": {"pct": round(mem, 1), "total": total, "used": int(total * mem / 100), "swap_total": 0 if grp == "bigmem" else 16 * GIB, "swap_used": 0 if grp == "bigmem" else int((12 if i == 3 else .2) * GIB)},
        "net": {"pct": None if i == 8 else round((rx + tx) / (speed * 125000.0) * 100, 1), "rx": rx, "tx": tx,
                "ifaces": [{"name": "eno1", "rx": rx, "tx": tx, "speed": None if i == 8 else speed}, {"name": "ib0", "rx": 0, "tx": 0, "speed": 100000}]},
        "io": {"read": wave(name + "i", now, 200, 0, 2e8), "write": wave(name + "o", now, 260, 0, 9e7)}, "fs": fs,
        "temp": temp, "temps": [] if temp is None else [{"label": "CPU 0", "c": temp}, {"label": "CPU 1", "c": temp - 3}, {"label": "NVMe", "c": 39.0}],
        "raid": [{"name": "md0", "state": "degraded"}, {"name": "md1", "state": "ok"}] if main else [{"name": "md0", "state": "rebuilding" if i == 12 else "ok"}] if i % 4 == 0 else [],
        "users": [USERS[0], USERS[1], USERS[0]] if main else [USERS[i % 5]] if i % 7 == 0 else [],
        "failed_units": ["example-backup.service"] if i in (3, 11) else [],
        "jobs": None if args.no_scheduler else 0 if main else sum(1 for j in jobs(now)["jobs"] if j["nodes"] and name in j["nodes"].split(",")),
    })
    al = node["alerts"]
    if main:
        al.append({"level": "crit", "text": "RAID md0 is degraded"})
    if i == 3:
        al += [{"level": "crit", "text": "Temperature 91 C"}, {"level": "warn", "text": "Memory use 96%"}]
    if i == 12:
        al.append({"level": "warn", "text": "RAID md0 is rebuilding"})
        al.append({"level": "warn", "text": "Disk / 91% full"})
    if i == args.subs:
        al.append({"level": "crit", "text": "Disk /scratch 97% full"})
    if args.hostile and i == 1:
        node["users"] = ["<img src=x onerror=alert(1)>"]
        al.append({"level": "warn", "text": "<script>alert(2)</script>" + "긴글" * 60})
        node["label"] = "a-very-long-node-label-that-has-no-spaces-at-all"
    return node


def snapshot():
    now = time.time()
    return {"time": now, "interval": args.interval, "nodes": [make_node(i, n, now) for i, n in enumerate(names())]}


def processes(name):
    now = time.time()
    rnd = random.Random(name)
    out = []
    cmds = ["python3", "lmp_mpi", "gmx_mpi", "vasp_std", "java", "bash", "sshd", "systemd-journal", "R", "node_exporter"]
    if args.hostile:
        cmds = ["<b onmouseover=alert(1)>x</b>", "=cmd|' /C calc'!A0"] + cmds
    for k in range(340):
        pid = 1 if k == 0 else 800 + k * 37
        if (name, pid) in killed:
            continue
        big = 0 < k < 9
        mem = rnd.uniform(.5, 9) if big else rnd.uniform(0, .2)
        out.append({"pid": pid, "user": "root" if k == 0 or not big and k % 3 else rnd.choice(USERS), "start": 1000 + k,
                    "cpu": None if k == 20 else round(wave("%s%d" % (name, k), now, 120, 60, 1600) if big else rnd.uniform(0, 1), 1),
                    "mem": round(mem, 1), "rss": int(mem * 1.9 * GIB), "state": "R" if big else "S", "comm": "systemd" if k == 0 else cmds[k % len(cmds)]})
    return {"time": now, "processes": out}


def jobs(now):
    if args.no_scheduler:
        return {"scheduler": None, "error": None, "jobs": []}
    out = []
    for k in range(18):
        run = k < 13
        nodes = ["n%02d" % ((k * 2) % args.subs + 1 + d) for d in range(2 if k % 4 == 0 else 1)]
        out.append({"id": str(4100 + k), "name": ["md_run_a", "train-model", "relax_cell", "align_reads"][k % 4], "user": USERS[k % 5], "state": "RUNNING" if run else "PENDING",
                    "queue": "gpu" if k % 4 == 1 else "normal", "nodes": ",".join(nodes) if run else "", "cores": 32 * len(nodes), "elapsed": clock(int(9000 * k + 300 + now - START)) if run else "0:00"})
    return {"scheduler": "slurm", "error": None, "jobs": out}


def history(name, rng):
    now, span = time.time(), RANGES[rng]
    n = 60 if rng == "1h" else 360
    gpu = kind(names().index(name)) == "gpu"
    pts = []
    for k in range(n):
        t = now - span + span * (k + 1) / n
        if .55 < k / float(n) < .62:
            continue  # recording gap
        hole = .3 < k / float(n) < .33
        p = span / 5.0
        pts.append({"t": int(t), "cpu": None if hole else round(wave(name + "c", t, p, 5, 98), 1), "mem": round(wave(name + "m", t, p * 2, 20, 70), 1), "rx": wave(name + "r", t, p, 1e5, 9e7),
                    "tx": wave(name + "t", t, p, 1e5, 4e7), "gpu": round(wave(name + "g", t, p, 0, 100), 1) if gpu else None, "temp": round(wave(name + "h", t, p, 41, 72), 1)})
    return {"points": pts}


def report(rng):
    span, rows = RANGES[rng], []
    for i, n in enumerate(names()):
        r = random.Random(n + rng)
        dead = i == 14
        rows.append({"node": n, "cpu_avg": None if dead else round(r.uniform(2, 88), 1), "cpu_max": None if dead else round(r.uniform(89, 100), 1), "mem_avg": None if dead else round(r.uniform(10, 60), 1),
                     "mem_max": None if dead else round(r.uniform(61, 97), 1), "rx_bytes": None if dead else int(r.uniform(1e6, 2e7) * span), "tx_bytes": None if dead else int(r.uniform(1e6, 1e7) * span),
                     "up_pct": 0.0 if dead else 71.5 if i == 9 else 100.0, "samples": 0 if dead else span // 60})
    users = [{"user": u, "core_hours": round(random.Random(u + rng).uniform(3, 400) * span / 3600, 2)} for u in USERS]
    if args.hostile:
        users.append({"user": "=1+1", "core_hours": 1.5})
    return {"nodes": rows, "users": users}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        if args.verbose:
            BaseHTTPRequestHandler.log_message(self, fmt, *a)

    def send(self, code, body, ctype="application/json", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def fail(self, code, err, message=""):
        body = {"error": err, "message": message}
        if code == 401:
            body["site"] = "Example Cluster"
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
            f = os.path.basename(path) or "index.html"
            full = os.path.join(STATIC, f)
            if not os.path.isfile(full):
                return self.fail(404, "not_found")
            with open(full, "rb") as fh:
                return self.send(200, fh.read(), TYPES.get(os.path.splitext(f)[1], "application/octet-stream"))
        s = self.session()
        if not s:
            return self.fail(401, "unauthorized")
        if path == "/api/me":
            return self.send(200, dict(s, site="Example Cluster", version="mock"))
        if path == "/api/nodes":
            return self.send(200, snapshot())
        if path.startswith("/api/nodes/") and path.endswith("/processes"):
            name = unquote(path[len("/api/nodes/"):-len("/processes")])
            return self.send(200, processes(name)) if name in names() else self.fail(404, "not_found")
        if path == "/api/jobs":
            return self.send(200, jobs(time.time()))
        if path in ("/api/history", "/api/report") and q.get("range") in RANGES:
            if path == "/api/report":
                return self.send(200, report(q["range"]))
            if q.get("node") in names():
                return self.send(200, history(q["node"], q["range"]))
        if path == "/api/audit":
            return self.send(200, {"entries": audit}) if s["admin"] else self.fail(403, "forbidden")
        self.fail(404, "not_found")

    def do_POST(self):
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode() or "{}")
        except ValueError:
            return self.fail(400, "bad_json")
        ip = "198.51.100.7"
        if self.path == "/api/login":
            user = data.get("username")
            with lock:
                if failures.get(user, 0) >= 5:
                    return self.fail(429, "locked", "Too many failed attempts. Try again in 10 minute(s).")
                if user not in ACCOUNTS or ACCOUNTS[user][0] != data.get("password"):
                    failures[user] = failures.get(user, 0) + 1
                    log(str(user), ip, "login", "", "failed")
                    return self.fail(401, "bad_credentials")
                failures.pop(user, None)
                token = secrets.token_hex(16)
                sessions[token] = {"user": user, "admin": ACCOUNTS[user][1], "csrf": secrets.token_hex(16)}
                log(user, ip, "login", "", "ok")
            return self.send(200, sessions[token], extra=[("Set-Cookie", "srvmon_session=%s; HttpOnly; SameSite=Strict; Path=/" % token)])
        s = self.session()
        if not s:
            return self.fail(401, "unauthorized")
        if self.headers.get("X-CSRF-Token") != s["csrf"]:
            return self.fail(403, "bad_csrf")
        if self.path == "/api/logout":
            for k in [k for k, v in sessions.items() if v is s]:
                del sessions[k]
            return self.send(200, {"ok": True})
        if not s["admin"]:
            return self.fail(403, "forbidden")
        if self.path.endswith("/kill"):
            name = unquote(self.path[len("/api/nodes/"):-len("/kill")])
            killed.add((name, data.get("pid")))
            log(s["user"], ip, "kill", "%s pid=%s %s" % (name, data.get("pid"), data.get("signal")), "ok")
            return self.send(200, {"ok": True, "message": "sent"})
        if self.path == "/api/power":
            act, targets = data.get("action"), data.get("nodes") or []
            if act != "status" and data.get("password") != ACCOUNTS[s["user"]][0]:
                return self.fail(401, "bad_password")
            if "main" in targets and data.get("confirm") != "main":
                return self.fail(400, "confirm_required")
            time.sleep(.6)
            out = []
            for n in targets:
                ok, msg = n != "n04", {"on": "power-on accepted by the BMC; booting takes a few minutes", "off": "hard power off accepted by the BMC",
                                         "reset": "hard power reset accepted by the BMC"}.get(act, "%s accepted by the node; it starts in a few seconds" % act)
                if act == "status":
                    ok, msg = True, "power is %s (reported by the BMC)" % ("off" if power.get(n) == "off" or n in ("n09", "n17") else "on")
                elif not ok:
                    msg = "the BMC did not answer in time"
                elif n != "main":
                    power[n] = "off" if act in ("shutdown", "off") else "on"
                out.append({"node": n, "ok": ok, "message": msg})
            log(s["user"], ip, "power " + str(act), ",".join(targets), "ok" if all(r["ok"] for r in out) else "partial")
            return self.send(200, {"results": out})
        self.fail(404, "not_found")


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--subs", type=int, default=24)
    ap.add_argument("--interval", type=int, default=5)
    ap.add_argument("--hostile", action="store_true", help="names containing HTML, formulas and very long words")
    ap.add_argument("--no-scheduler", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    now = time.time()
    log("admin", "198.51.100.7", "power reboot", "n02,n03", "ok", now - 86400)
    log("user1", "198.51.100.9", "login", "", "ok", now - 7200)
    print("mock on http://127.0.0.1:%d  (admin/admin, user1/user1)" % args.port, flush=True)
    Server(("127.0.0.1", args.port), Handler).serve_forever()
