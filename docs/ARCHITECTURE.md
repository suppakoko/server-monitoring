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

# Contract additions in 1.2
Every new feature is off or harmless without configuration; a 1.1 conf must work unchanged. Standard library only, as before.

## Configuration
```
[notify]   min_level = warn|crit (crit) · repeat_hours (24, 0 = never) · language = ko|en (ko) · link = URL shown in messages
           smtp_host smtp_port smtp_security = starttls|tls|none smtp_user smtp_password mail_from mail_to (list)
           webhook_kind = slack|teams|discord|generic  webhook_url · telegram_token telegram_chat
[check:NAME] kind = http|tcp|ping · target · label · interval (60) · timeout (10) · expect_status (200-399) · verify_tls = yes · cert_warn_days (21)
[proxy]    trusted (list of IP/CIDR; empty = no proxy) · client_ip_header = X-Forwarded-For|X-Real-IP|CF-Connecting-IP
           public_host (list) · read_only = yes
[auth]     totp = off|external|always (off)
[metrics]  token (empty = /metrics is 404; at least 24 characters)
[node:X], [main]: warn_cpu warn_mem warn_disk crit_disk warn_temp override [monitor]
```
Secrets (smtp_password, webhook_url, telegram_token, metrics token) never appear in logs, API replies, argv or error texts.
`systemctl reload srvmon` (SIGHUP) re-reads the conf without ending sessions; an invalid conf is logged and the old one stays.

## Modules (owner in brackets)
- `events.py` [collect]: `Events(path, cfg)`: `.update(nodes, checks, now)` after each round: opens an event after 2 consecutive bad rounds, closes it after 3 good ones;
  one event per (node or check, key); survives a restart. `.list(state, days)`, `.ack(id, user, note)`, `.set_maintenance(names, until, user, reason)`, `.maintenance()`.
  Calls `on_change(event, kind)` with kind `opened|worse|reminder|resolved`. Nothing is sent for a target under maintenance or, except `worse`/`resolved`, once acknowledged.
- `checks.py` [collect]: `Checks(cfg)`: `.start() .stop() .snapshot()`; own small pool; redirects are followed at most 3 times; never sends credentials.
- `promtext.py` [collect]: `render(nodes, checks) -> str` (Prometheus text format 0.0.4, names `srvmon_*`, labels escaped).
- `notify.py` [web]: `Notifier(cfg)`: `.send(event, kind)` only queues (bounded); one worker, retry with back-off, groups everything within 30 s into one message,
  rate limit; `.test() -> [{channel, ok, message}]`; `.status()`. A dead mail server must never delay polling or the web pages.
- `totp.py` [web]: RFC 6238 (SHA-1, 6 digits, 30 s, +-1 step, each code once). Secrets in `/etc/srvmon/totp/USER` root 0600, read only by the helper.
- `srvmon-node-action smart` [web owns the script]: prints `smartctl` health per disk; read-only. On the main node `srvmon-smart.timer` (root, oneshot, every 6 h)
  writes `/run/srvmon-smart/smart.txt`; on sub nodes the collector calls it through sudo every 6 h. Missing = null, never an error.

## Node JSON additions
`fs[].full_in_days`: number|null (needs >= 3 days of history, a steady rise, <= 90 days) · `gpus[].procs: [{pid,user,mem}]`|null ·
`disks: [{name,model,health:"ok|warn|failing|unknown",temp,wear_pct,hours}]`|null · `maintenance: {until,user,reason}`|null

## API additions
- `GET /api/events?state=open|all&days=N` -> `{events:[{id,target,kind:"node|check",key,level,text,started,ended,ack:{user,time,note}|null}]}`
- `POST /api/events/ID/ack {note}` · `POST /api/maintenance {targets:[..], minutes (0 = end, max 43200), reason}` admin
- `GET /api/checks` -> `{checks:[{name,label,kind,target,state:"up|down|unknown",since,ms,status,cert_days,error,up_pct_30d}]}` (target without user info or query)
- `GET /api/settings` admin, no secrets: which channels are configured, last delivery result per channel, proxy, totp, metrics on/off, versions
- `POST /api/notify/test` admin
- `GET /api/report` users[] += `gpu_hours`; nodes[] += nothing
- `GET /api/me` += `external: bool`, `read_only: bool`
- `GET /healthz` no login: `ok` 200, or `stale` 503 when no poll round finished within 3 intervals. No other detail.
- `GET /metrics` `Authorization: Bearer TOKEN`; never through the proxy.

## Access through a reverse proxy
A request whose TCP peer is in `trusted` came through the proxy, whatever its headers say. Then: the client address is the right-most untrusted
entry of `client_ip_header` (missing or malformed = 400); Host and Origin must match `public_host`; login throttling uses that client address;
`external` = true. From any other peer these headers are ignored and `public_host` is not accepted.
With `read_only = yes` (default) external sessions get 403 `read_only` for power, kill, maintenance, ack and notify test, also for administrators.
A session is bound to the side (external or not) on which it was created.
TOTP: with `external`, external logins need `otp`. The right password without a code gives 401 `otp_required`; a user without a secret gets 401 `otp_not_set_up`.
Both are counted by the throttle. The helper checks password and code together and enforces `totp = always` itself.
The site must never be reachable from the internet with the Linux password alone: `check` fails loudly when `public_host` is set while `totp = off`.

## Interfaces between the 1.2 modules
- SMART text (`srvmon-node-action smart` and `/run/srvmon-smart/smart.txt`): per whole disk a line `@@disk NAME`, then the unmodified output of
  `smartctl -n standby -i -H -A /dev/NAME` (any exit code); last line `@@end`. If there was no time for all disks (45 s in total; 64 disks at most), `@@cut` comes
  before `@@end`: disks not listed are then unread, not gone. The collector keeps what it knew of them and sets Node JSON `disks_cut: true`. Without smartctl only `@@end`. smart.txt is world-readable and replaced by rename.
  The script contains the case label `smart)`; the collector looks for it before it calls sudo, so older nodes never see a refused sudo call.
- Wiring in `web.main`: `events = Events(data_dir/events.db, cfg)`, `checks = Checks(cfg)`, `events.on_change = notifier.send` (event, kind; called outside locks),
  `poller.attach(events, checks)`. Start checks, then poller; stop poller, checks, events (`close`), history (`close`). Reload: `poller`, `checks`, `events` `.reload(cfg)`.
- `poller.last_round()` -> epoch|None. `events.set_maintenance(names, until, user, reason)`: until = epoch, 0/None ends. `events.ack(id, user, note)` -> event|None.
- Settings: `cfg.checks` (objects with the [check] keys as attributes; `expect_status` is a string such as `200-399,401`), `cfg.notify_repeat_hours`,
  `node.warn_cpu|warn_mem|warn_disk|crit_disk|warn_temp` = int|None. Events passes every level on; `min_level` is the notifier's job.
- `gpu_hours` = hours a GPU was **held**: a compute process of the user was on it in two polls in a row, whether the GPU was busy or idle.
  Users on the same GPU share its time in proportion to their GPU memory (equally if that is unknown), so one GPU never gives more than one hour
  per hour. It is not utilisation, leaves out graphics processes, and misses the interval in which a process starts or ends. null = no GPU time recorded in the range.
- collect.sh `gpu` rows end with the GPU's UUID; then `apps ok` (the process list was readable) and one `app UUID, pid, MiB` line per compute process.
  `gpus[].procs` is null without `apps ok`, and [] if nothing runs.
- `alerts[]` += `key`, stable and without changing numbers: `down cpu mem temp gpu_temp:INDEX disk:MOUNT disk_forecast:MOUNT raid:NAME smart:DISK procs_cut`;
  checks: `down cert`. `fs[]` += `avail` (bytes). Checks JSON += `checked` (epoch of the last result) and `alerts`. `disk_forecast` warns at 7 days or less.
- `full_in_days`: median slope over the last 14 days (hourly values) since the last large deletion (5 %) or change of size; null unless every third of that time rises at a similar rate.
- Events: a silent node or a value that could not be read leaves its events as they are. An item gone from the data of a node that answers ends its
  event after 24 h as `lost` (not a `crit` smart/raid one, see below). Event JSON += `closable`: gone for 3 rounds, or not readable for 24 h; the text then
  ends with " (no longer reported)". `close_event` returns the event, or null if it is not open or not closable; it sends `lost`.
  Events of targets removed from the conf end as `lost` without a message.
  Ended less than 10 minutes ago and back = the same event. `worse` is repeated only after an hour at the lower level.
- SMART is asked again after 7 days only if the node has no `smart` command or sudo refuses; after any other failure in an hour. A failed or missing reading
  changes nothing for 24 h, then `disks` is null. A disk that gives no answer keeps its bad news without limit, good news for 24 h.
- `history.db` keeps processor and GPU time per user in `usage` (numbered names, milliseconds; per minute for 3 days, then per hour, so ranges reaching
  further back start at a full hour). `user_cpu`/`user_gpu` of older versions are moved there in the background; reports read both until that is done.
- `poller.stop()` takes at most 4 s, `checks.stop()` 2 s, `history.close()` normally well under 1 s. Commands still running are killed.
- Databases in `data_dir`: `history.db`, `events.db`, `checks.db`. Availability counts only results, not times when srvmon was off or could not check.
- Redirects of http checks may lead to public addresses or to the same kind of network as the configured address, never from outside into an internal one.

## As built (1.2 web side)
- Conf: `[auth] totp_dir` (/etc/srvmon/totp), `helper_state` (/var/lib/srvmon-helper, root 0700: used codes). `[proxy] trusted` and `public_host` must be set together.
- Helper `auth` += `otp`, `external`, `require_otp`; errors `otp_required`, `otp_not_set_up`. Power re-authentication takes `otp` too.
- Error codes: 403 `bad_host`, 400 `bad_proxy`, 404 `unknown_event`, 429 `busy`. A wrong code is `bad_credentials` at login, `bad_password` for power.
- Acknowledging is admin-only. Replies: ack `{ok, event}`, maintenance `{ok, until}`, notify test `{results}`.
- The helper rereads its conf on SIGHUP: after a change in `[auth]` or `[power]` reload both units.
- With `trusted = 127.0.0.1`, everything from that address counts as outside: `https://localhost` and SSH tunnels to it are refused (`/healthz` still answers),
  and local accounts can claim any visitor address, so per-address login limits do not hold for them (password and code are still needed).
- Event end: kind `lost` (not `resolved`) when the item vanished from the data instead of getting better: "no longer reported, not confirmed as solved", sent even when
  acknowledged. Event JSON += `outcome`: `solved|lost|null`. A `crit` smart or raid event never ends by itself as `lost`: it stays open until an administrator
  closes it (`POST /api/events/ID/close {note}`, admin, not outside; `Events.close_event(id, user, note)`, only for items no longer reported) or it is measured healthy.
- `Notifier` keeps undelivered messages in `data_dir/notify-queue.json` (0600, atomic, bounded; no secrets) and continues after a restart.
- `GET /api/me` += `password_warning`: epoch of the latest finding that somebody seems to know this user's password (right password, at least
  3 wrong one-time codes in a row), else null. Always null in outside sessions. It ends when the password is changed or after 30 days. Kept in
  `data_dir/password-warnings.json` (0600) with the shadow change day at the time of the finding; only a later day counts as changed, so a second
  change on one day, and accounts not in /etc/shadow (LDAP), keep the warning for the 30 days.
- Helper op `{"op":"password_day","user"}` -> `{ok, day|null}` (last password change in days since 1970). Wrong-code replies carry `user` and `password_day`.
- Files in `data_dir` also: `known-addresses.json` (0600, from where each user has signed in before).
- Notification kinds += `lost`; `pam_service` must be `srvmon` or start with `srvmon`.
- Login failures from outside and from inside are counted separately, in the web process and in the helper: outside failures never block inside sign-ins.

# Contract additions in 1.3: terminal for administrators
Off without configuration. `[terminal] enabled = yes|no (no) · idle_minutes (15) · max_hours (8) · external = yes|no (no)`; `[main] ssh_port (22)`.
**Principle: no new rights.** The web process (user srvmon) runs the plain `ssh` client on a pty; the person signs in to the target with their own account
and password at ssh's own prompt. srvmon's monitoring key is never offered, the password is never stored, logged or parsed.

- `terminal.py` [web]: ssh argv = list, `-F /dev/null`, `-e none` (EscapeChar none: `~!`/`~C` would be a shell as srvmon), PermitLocalCommand no, ProxyCommand none,
  ClearAllForwardings yes, ForwardAgent no, ForwardX11 no, IdentitiesOnly yes + IdentityFile none, IdentityAgent none, PubkeyAuthentication no, ControlMaster/ControlPath none,
  GSSAPI no, NumberOfPasswordPrompts 3, StrictHostKeyChecking yes, ServerAliveInterval 30, minimal environment, `--` before the host. Known hosts: data_dir/.ssh/known_hosts;
  for the main node a private file made from /etc/ssh/ssh_host_*_key.pub, target 127.0.0.1 port `[main] ssh_port`.
- `POST /api/terminal {node, login}` admin -> `{ticket}`: random, single use, 30 s, bound to the session and node. `login` defaults to the signed-in user (USER_RE).
  Errors: 404 `terminal_off`, 403 `forbidden|read_only`, 429 `busy` (3 per person, 12 in all; opening is rate-limited).
- `GET /api/terminal/ws`: WebSocket (RFC 6455) after Host, Origin and session checks like a POST. The ticket is the first message, never in the URL.
  Client -> server: binary = input for ssh; text JSON `{"type":"resize","cols","rows"}`, `{"type":"active"}` = a person is there (see "As built"). Server -> client: binary = output; text JSON `{"type":"end","reason"}`.
  Reasons: `exit idle max_time signed_out off error`. Frame <= 64 KB, masked frames required, no extensions; slow reader = back-pressure on the pty, not memory.
- The ssh process group is ended when the socket closes, the session ends, the person loses admin rights or the terminal is switched off (reload), or srvmon stops.
- Outside sessions: only with `external = yes` and `read_only = no` and TOTP used; otherwise refused.
- Audit: `terminal open|close` with node, login, duration, reason. Never the content.
- `GET /api/me` += `terminal: bool` (this session may open one). Node JSON power flags for the main node follow `allow_main_power` as before.
- Front end: `/terminal.html#NODE`, a page of its own in a new tab. xterm.js is vendored under `static/vendor/` with its licence, version and checksum.
  If it needs inline styles, only this page gets a wider `style-src`; scripts stay `'self'`. Pages with data keep the strict policy.
- As built, server side:
  - `POST /api/terminal` also answers 429 `locked` (with `Retry-After`): as many terminals as `max_failures` within `lockout_minutes` in which ssh asked for a password and
    nobody got in. Otherwise three tries per ssh would be a way to guess the passwords of others. It is read from the mode of the pty (echo off = asks, raw = signed in), never from the text.
    Tickets and terminals in which nobody has signed in yet count as failures to come (`busy`). Opening: 10 per minute and person (`busy`). A ticket counts as a terminal until it is
    used or 30 s old. 403 `forbidden` also if `external = no` or no code was used. 401 if the account has been locked meanwhile.
  - The ticket is the plain text of the first message, within 10 s. A message may come in several frames, 64 KB in all. Unknown JSON `type`s are ignored; broken ones end it.
  - Ends are noticed within a second. Lost admin rights, a target that left the conf or changed its address, and a service stop are `off`. Only `{"type":"active"}` counts against
    `idle_minutes` and as activity of the session. The page sends it for real key, paste and pointer events, at most every few seconds. Input bytes do not count: the page also answers
    questions in the output (`ESC[6n`), so a hostile server could keep an abandoned terminal open. A browser that answers no ping for 75 s is gone.
  - Audit: `terminal open` target `NODE (not signed in)`, then `terminal sign-in` target `NODE LOGIN`, then `terminal close` with the name, or `(not signed in)` again: a name nobody got in with
    may be a password typed in the wrong field. Main node: the login must be an existing account (else 400 and target `NODE (unknown account)`, ssh is not started), so the name is there from
    the start and there is no `sign-in` line. Result of `close`: `ok: REASON after N s`, plus `, nobody signed in`; REASON may also be `closed` (tab closed) or `lost`.
  - Output is at most 4 MB/s per terminal, so that a flood does not slow down the pages. Open terminals are in none of the connection and request limits of the pages (own limit: 12).
  - Every WebSocket request needs an `Origin` header, from inside too. `terminal.html` gets the same strict policy as the other pages.
- `rights.py` [web]: every minute, at a reload and before a ticket, each name with a live session is looked up again. Lost `admin_groups` membership demotes the session, for every route;
  a locked, expired or deleted account, another uid or lost `allow_groups` membership ends it. Rights never grow. Audit: action `rights`, result `ok: signed out: ...` or
  `ok: not an administrator any more: ...`. "Not found" may be an outage of LDAP: a group nobody knows any more, a user who is not local, NSS that hangs and a helper without an answer keep the
  last answer for 15 minutes. After that the session loses its administrator rights; a user not found for that long is signed out.
- Helper: `{"op":"account","user"}` -> `{"ok":true,"open":bool}`. Answers only for names that signed in through it within the life of a session (kept in `helper_state/signed-in.json`, root 0600);
  every other name gets the same `not_signed_in`. Local accounts: lock, expiry and password age straight from `/etc/shadow` (PAM's account step does not see `usermod -L`). Others: PAM's
  account step, but not if the service uses pam_faillock or pam_tally: on RHEL 8 that step sets the count of failed sign-ins to zero. For those only deletion and groups are noticed.
