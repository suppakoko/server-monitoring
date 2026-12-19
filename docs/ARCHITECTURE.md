# srvmon — architecture and interface contract

Web monitoring and power control for one main node plus any number of sub nodes.
This file is the contract between modules. Code must match it; if one is wrong, fix both.

## Constraints
- Python >= 3.6 **standard library only** (CentOS 7/8, Rocky 8/9, Ubuntu 20.04+). No pip, no CDN, no build.
  No walrus, dataclasses, `capture_output=`, `text=`, `ThreadingHTTPServer`, or `from __future__ import annotations`.
- Sub nodes need only sshd, /bin/sh, awk, sudo. No daemon and no Python there.
- Nothing site-specific (IP, host name, user, e-mail) in the repository. Examples use 192.0.2.0/24 and n01, n02.
- Functional inspiration: cluster managers such as HPC Korea TMv4. Never copy their code, text or images.

## Processes
| unit | user | role |
|---|---|---|
| `srvmon-helper.service` | root | Unix socket `/run/srvmon/helper.sock` (root:srvmon 0660). PAM check and main-node privileged actions only |
| `srvmon.service` | srvmon | HTTPS server, SSH polling, IPMI/WOL, SQLite. Never root |

## Paths
`/opt/srvmon` code (root-owned) · `/etc/srvmon/srvmon.conf` (root:srvmon 0640) · `/etc/srvmon/tls/{cert,key}.pem`
· `/var/lib/srvmon` (srvmon 0700: `history.db`, `audit.log`, `audit-refused.log`, `.ssh/id_ed25519`, `.ssh/known_hosts`)
· `/etc/pam.d/srvmon` · `/usr/local/bin/srvmonctl`
Every path is overridable in the conf (see `srvmon/config.py`) so tests run unprivileged.

## Modules and public functions
- `config.py`: `load(path) -> Config` (attributes documented in the file). Node objects: `cfg.nodes` (ordered; main first), `cfg.node(name)`.
- `collect.sh`: POSIX sh, read-only, < 2 s, prints the sections below. Runs locally and through `ssh node sh -s`.
- `parser.py`: `parse(text) -> raw dict`; `derive(prev_raw, cur_raw) -> metrics dict` (rates from counter deltas).
- `collector.py`: `Collector(cfg, history=None)` (web passes its one `History`, and closes it after `.stop()`): `.start()`, `.stop()`, `.snapshot() -> list[Node JSON]`, `.processes(name) -> list`, `.refresh(name)`.
- `history.py`: `History(path, retention_days)`: `.add(t, name, metrics)`, `.series(name, range)`, `.report(range)` (node list only), `.users(range)`, `.first()` (oldest minute or None), `.close()` (flushes the last minute). Raw samples downsampled to 1 minute on write.
- `jobs.py`: `list_jobs(cfg) -> {"scheduler": "slurm"|"pbs"|null, "jobs": [...], "error": str|null}` (15 s cache; a missing scheduler is not an error).
- `remote.py`: `ssh_argv(cfg, node) -> list`, `run(cfg, node, remote_cmd, input=None, timeout=15) -> (rc, out, err)`. BatchMode, ConnectTimeout, StrictHostKeyChecking=yes, ControlMaster, never a shell on the main side. Shared by collector and power.
- `power.py`: `capabilities(cfg, node) -> {action: bool}`, `execute(cfg, node, action) -> (ok, message)`, `status(cfg, node) -> (state, message)`.
- `helper.py`: root daemon. One JSON line per connection: `{"op":"auth","user","password","known":bool (optional)}` -> `{"ok",bool,"groups":[..],"uid"}`; `{"op":"action","action":"shutdown|reboot"}`, `{"op":"kill","pid","start","signal"}` -> `{"ok","message"}`; `{"op":"ping"}`. Auth replies also carry the canonical `user`; refusals carry `error`. Checks SO_PEERCRED (srvmon uid or root). Enforces `allow_main_power` itself, from its own conf read.
- `auth.py`: `authenticate(cfg, user, password, known=False) -> User|None`, session store, login throttling.
- `audit.py`: `log(cfg, user, ip, action, target, result)` append-only JSON lines. Never passwords. Refused attempts go to `audit-refused.log`, so noise cannot rotate real entries out.
- `web.py`: HTTP server, routing, static files. `__main__.py`: `python3 -m srvmon {web|helper|check} --config PATH`.
- `deploy/srvmon-node-action`: installed root-owned as `/usr/local/sbin/srvmon-node-action` on sub nodes (always called by absolute path), the only command in the sudoers rule:
  `srvmon-node-action shutdown|reboot` · `srvmon-node-action kill PID STARTTICKS TERM|KILL`. Validates every argument; refuses PID <= 1; kills only if /proc/PID/stat starttime matches.

## collect.sh output
Lines `@@name`, then body, in this order; an unavailable section is present but empty:
`meta` (key=value: host, kernel, os, boot_id, uptime, ncpu, cpu_model, clk_tck, pagesize, now) · `stat` (/proc/stat cpu* lines) ·
`loadavg` · `meminfo` · `net` (/proc/net/dev without header + `speed IFACE MBIT` lines + `phys IFACE` lines for hardware NICs, so bonds, bridges and VLANs stay out of the totals) · `disk` (/proc/diskstats whole disks) ·
`df` (df -PkT, local and network filesystems, no tmpfs/overlay/squashfs; must not hang on a dead NFS: `timeout`) ·
`gpu` (nvidia-smi csv,noheader,nounits: index,name,util,mem used MiB,mem total MiB,temp,power W; `timeout`) ·
`temp` (`label millideg` from /sys/class/hwmon) · `md` (/proc/mdstat) · `users` (who, names only) ·
`failed` (failed systemd units) · `proc` (pid uid user starttime utime+stime rss_pages state comm, for every process; at most 20000, then first a `total N` line) · `end`.
Sub-node output is untrusted: sizes, numbers and section order are checked in `parser.py`.
Missing `end` = truncated = failed sample.

## HTTP API (JSON; HTTPS only)
Errors: `{"error": "<code>", "message": "<text>"}`. Everything but login and static files needs a session (401).
Every POST but login needs `X-CSRF-Token` (403) and `Content-Type: application/json`. Admin-only = 403 `forbidden`.
Other codes: 401 `unauthorized` (also carries `site` for the login page), 403 `csrf` `bad_origin`, 404 `unknown_node` `not_found`,
400 `bad_request`, 413 `too_large`, 503 `auth_unavailable` (helper down or busy; not counted as a failed login).
Cookie `srvmon_session`: HttpOnly; Secure; SameSite=Strict. Idle timeout from conf; an open dashboard keeps polling and so stays
signed in, up to a hard limit of 12 hours. Behind a reverse proxy all users count as one address for login throttling.

- `POST /api/login {username,password}` -> `{user, admin, csrf}`; 401 `bad_credentials` (same for unknown user, wrong password, not allowed); 429 `locked`
- `POST /api/logout` · `GET /api/me` -> `{user, admin, csrf, site, version, contact, main_name, main_address}`.
  `contact`: `[server] contact`, "" if unset. `main_address`: `[main] address` unless it is loopback (the default), else the host the
  browser used (Host header without port and IPv6 brackets; through a tunnel this can be `localhost`), else "". None of them without a session.
- `GET /api/nodes` -> `{time, interval, nodes:[Node]}`
- `GET /api/nodes/NAME/processes` -> `{time, processes:[{pid,user,system,start,cpu,mem,rss,state,comm}]}` cpu in % of one core, mem in %;
  `system` = the account belongs to the system or a service (uid below 1000, nobody, or no name), not to a person
- `POST /api/nodes/NAME/kill {pid,start,signal}` admin -> `{ok, message}`, HTTP 200 even when the node refuses
- `POST /api/power {action, nodes:[NAME], password}` admin; `password` is re-verified with PAM for the logged-in user (401 `bad_password`)
  -> `{results:[{node, ok, message}]}`. Actions: `status on shutdown reboot off reset`. `status` needs no password.
  Any request including the main node also needs `confirm` equal to the main node's name (400 `confirm_required`).
- `GET /api/history?node=NAME&range=1h|24h|7d|30d` -> `{points:[{t,cpu,mem,rx,tx,gpu,temp}]}` (<= 720 points)
- `GET /api/report?range=1h|24h|7d|30d|this_month|last_month` -> `{from, to, nodes:[{node,cpu_avg,cpu_max,mem_avg,mem_max,rx_bytes,tx_bytes,up_pct,samples}], users:[{user,core_hours}]}`.
  Epochs; `to` is not included. Months follow the server's local time, daylight saving included. If history starts after `from`
  (at least a minute) the reply also has `data_from`: where it starts, possibly after `to`, or null if nothing is recorded yet.
- `GET /api/jobs` -> `{scheduler, error, jobs:[{id,name,user,state,queue,nodes,cores,elapsed}]}`
  (`nodes` is the scheduler's own string, e.g. `n[01-02]`; `state` is an uppercase word: RUNNING, PENDING, HELD...)
- `GET /api/audit` admin -> `{entries:[{time,user,ip,action,target,result}]}` newest first, 200. A power action (not `status`) writes a `requested` line first, then its result

### Node JSON (null = unknown; never 0 for unknown)
```
{ "name","label","role":"main|sub","group","address","state":"up|down|unknown","error":str|null,"last_seen":epoch|null,
  "power":{"status":"on|off|unknown","on":bool,"shutdown":bool,"reboot":bool,"off":bool,"reset":bool},
  "system":{"os","kernel","cpu_model","ncpu","uptime"}, "load":[1,5,15],
  "cpu":{"pct","iowait","cores":[pct..]}, "mem":{"pct","total","used","swap_total","swap_used"} (bytes),
  "net":{"pct","rx","tx" (bytes/s),"ifaces":[{"name","rx","tx","speed"}]}, "io":{"read","write"},
  "fs":[{"mount","device","type","total","used","pct"}], "gpus":[{"index","name","util","mem_used","mem_total","temp","power"}],
  "temp":max_c|null, "temps":[{"label","c"}], "raid":[{"name","state":"ok|degraded|rebuilding"}],
  "users":[str], "failed_units":[str], "jobs":int|null, "alerts":[{"level":"warn|crit","text"}] }
```
`down` = 3 consecutive failed polls; stale metrics are then null, not frozen: leaves are null, lists are empty, `load` itself is null, static `system` fields stay. `error` carries the reason in plain words.

## Power mapping
| action | sub node | main node |
|---|---|---|
| status | ipmitool chassis power status, else reachability | on |
| on | ipmitool power on, else Wake-on-LAN magic packet if `mac` | never |
| shutdown, reboot | `sudo -n srvmon-node-action` over SSH; shutdown falls back to `ipmitool power soft` | helper, only if `allow_main_power = yes` |
| off, reset | ipmitool power off / reset (hard) | never |
IPMI password goes through env `IPMI_PASSWORD` with `-E`, never argv. 
Shutdown and reboot succeed only if the node printed `srvmon: accepted <action>`; a dropped connection without it is ok=false, "not confirmed".
WOL success text must say "sent", not "powered on".

## Accepted limits
- The web process handles passwords at login, so a full compromise of it is serious. With `allow_main_power = yes` it could also shut
  down the main node, and it can always ask the helper to end a main-node process. It cannot run arbitrary commands as root.
