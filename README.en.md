# srvmon — watch and power-control a group of servers from a browser

[한국어](README.md) · [Architecture](docs/ARCHITECTURE.md) · guides in Korean: [access from outside](docs/REMOTE_ACCESS.ko.md), [maintenance](docs/MAINTENANCE.ko.md), [terminal](docs/TERMINAL.ko.md) · [Changelog](CHANGELOG.md)

One **main node** runs a small HTTPS page that shows itself and any number of **sub nodes**.

- Sign in with a **Linux account of the main node** (checked through PAM).
- CPU, memory, network, disks, GPU (NVIDIA), temperatures, RAID, processes, history (90 days by default), usage report.
- Administrators can switch nodes on, shut down, restart, force off, and stop processes. Optional terminal in the browser for administrators (off by default).
- Tells you by mail, Slack, Teams, Discord, Telegram or a webhook when something fails and when it is over; maintenance mode and acknowledgement stop the messages.
- Watches web pages (with certificate expiry), TCP ports and devices by ping; reads disk health (SMART) and estimates when a disk will be full.
- Optional access from outside through a reverse proxy: password plus phone code, read-only by default.
- Optional `/metrics` for Prometheus.
- Lists Slurm or PBS jobs when a scheduler is present. Korean and English.
- Python 3.6+ standard library only. Sub nodes need sshd, awk and sudo; no agent runs there.

![Monitor](docs/images/monitor.png)

*Names and figures in the screenshots are made up.*

## Install on the main node

```sh
git clone https://github.com/suppakoko/server-monitoring.git srvmon
cd srvmon
sudo ./install.sh              # --port N, --open-firewall, --no-start, --yes
```

It prints the address, e.g. `https://192.0.2.10:8443/`. It stops before changing anything if a program is missing or the port is in use. Running it again upgrades the program and keeps the configuration, keys, certificate and data.

The browser warns because the certificate is self-signed: traffic is encrypted, but the browser cannot prove which server it talks to. Compare the SHA-256 fingerprint with `openssl x509 -in /etc/srvmon/tls/cert.pem -noout -fingerprint -sha256`, or replace `cert.pem` and `key.pem` in `/etc/srvmon/tls` with your own (root:srvmon, key mode 640) and restart.

Every account that can log in with a password may look; members of `wheel` or `sudo` are administrators. Change this with `allow_groups` and `admin_groups` in `/etc/srvmon/srvmon.conf`. root, locked, expired and `nologin` accounts are refused.

## Add a sub node

One command asks for everything, one question at a time, and connects the server:

```sh
sudo /usr/local/bin/srvmonctl add-node
```

Have ready: the server's address, and an account of yours on that server that may use sudo. The steps are: address, name, description (optional), what srvmon may do there (shut down and restart, or only watch), power-on (optional), comparing the server's SSH fingerprint, and then your password on that server, typed straight into ssh and sudo: srvmon does not see it. At the end the connection is tested. If something fails half way, run the same command again; it offers to finish the server.

Messages are Korean or English according to the locale; `--lang ko|en` overrides it.

For scripts, or by hand:

```sh
sudo /usr/local/bin/srvmonctl add-node n01 192.0.2.11      # shows the fingerprint, asks for approval
scp /opt/srvmon/node-setup.sh 192.0.2.11:node-setup.sh
ssh -t 192.0.2.11 sudo sh ./node-setup.sh      # --monitor-only, --from MAIN_IP, --remove
sudo /usr/local/bin/srvmonctl check
```

## Running it

```sh
sudo /usr/local/bin/srvmonctl doctor         # everything at a glance, with the next step for each problem
sudo /usr/local/bin/srvmonctl backup         # settings, keys, phone codes, history; the file holds secrets
sudo /usr/local/bin/srvmonctl restore FILE
sudo /usr/local/bin/srvmonctl update --pull  # goes back to the present version by itself if the new one fails
sudo /usr/local/bin/srvmonctl notify-test
sudo /usr/local/bin/srvmonctl add-check      # web page, port or ping; asks step by step
sudo /usr/local/bin/srvmonctl totp add USER  # phone code for logging in
```

Others: `terminal on|off`, `main-power on|off`, `list`, `remove-node`, `remove-check`, `reload` (keeps everybody signed in), `restart`, `pubkey`, `bundle`. Notifications are set up in `[notify]` of `/etc/srvmon/srvmon.conf`, where each line is explained.

## Power control

| Action | Needs |
|---|---|
| Shut down, restart | Allowed when the node was added (not with "only watch" or `--monitor-only`) |
| Switch on | IPMI (`--bmc-address`, `--bmc-user`; password is prompted) or Wake-on-LAN (`--mac`, `--wol-broadcast`) |
| Force off, force restart | IPMI, and `ipmitool` on the main node |

For IPMI enable *IPMI over LAN* in the BMC. For Wake-on-LAN enable it in the BIOS, turn off ErP/deep sleep, check `ethtool IFACE` for `Wake-on: g`, and use a wired card in the same network segment. A Wake-on-LAN packet is never acknowledged, so "sent" does not mean "on".

Shutdown and restart of the main node itself are off by default: `sudo /usr/local/bin/srvmonctl main-power on` allows them. **A shutdown cannot be undone from the page**, because the page goes down with the machine; somebody needs the power button or the machine's own BMC.

## Terminal in the browser

```sh
sudo /usr/local/bin/srvmonctl terminal on        # or off, which also closes open terminals
```

Administrators then get a terminal for the main node and every sub node. It adds no rights: srvmon runs a plain `ssh`, and the person signs in to that machine with their own account and password. srvmon's key is never offered; forwarding and ssh escape commands are disabled. The audit log records who opened which node, as which account, and for how long, never what was typed. What is typed, passwords included, does pass through the web service on the main node. Terminals close after 15 idle minutes, after 8 hours, on sign-out and when switched off. From outside they are refused unless `[terminal] external = yes`, `[proxy] read_only = no` and a phone code was used; a VPN is the better way. People who come through a VPN count as inside, so administrators have the terminal and power there: set `totp = always` in that case. The sub node sees the main node as the source of every terminal, so fail2ban or `PerSourcePenalties` (OpenSSH 9.8+) there may shut out srvmon's monitoring too after mistyped passwords; exempt the main node's address if that happens (`ignoreip`, `PerSourcePenaltyExemptList`).

## Security

- The web service runs unprivileged in a systemd sandbox. A separate small root helper checks passwords, stops processes on the main node and, if allowed, shuts it down.
- Passwords are never stored. Power actions ask for the password again and are written to an audit log.
- On sub nodes the key may run one validated command through sudo and has no terminal or forwarding. It can still run ordinary unprivileged commands.
- Every signed-in user sees the process list and user names of all nodes.
- BMC passwords are stored in plain text in `/etc/srvmon/srvmon.conf` (root:srvmon 640).
- Never open its port to the internet. From outside use, in this order: an SSH tunnel (`ssh -L 8443:127.0.0.1:8443 you@main`, then `https://localhost:8443`) or a VPN; Cloudflare Tunnel with an Access policy; your own nginx with a real certificate. Examples: `deploy/cloudflared-example.yml`, `deploy/nginx-srvmon.conf.example`. With a proxy set `totp = external` in `[auth]` and fill in `[proxy]`.
- LDAP/SSSD accounts should work because the system's normal PAM rules are used, but this is untested. FreeIPA or Active Directory access rules may need the service name `srvmon`.

## Tested

`tests/e2e/run.sh` covers installation, login, monitoring, delivery of power commands, node failure, notifications (to a fake mail server and webhook), access through nginx with phone codes, the browser terminal, backup and restore, upgrade from 1.1 and 1.2, roll-back of a failed update and removal in containers: Rocky Linux 9, AlmaLinux 8, Ubuntu 22.04. On CentOS 7 only node preparation, SSH access and data collection were tried, not the services.

Not tested: real power-off or power-on (commands were recorded by stubs, the BMC was simulated), SELinux in enforcing mode on sub nodes, `--open-firewall`, LDAP, dozens of nodes, the real chat and mail services, a real Cloudflare tunnel, SMART of real disks. Try it on a node you can afford to lose first.

## Not included, and when to use something else

User and group management, VNC, file explorer, solver and licence management, firewall settings, job submission, custom dashboards, log collection, Windows, SNMP, high availability. If the main node stops, so do monitoring and messages: let something elsewhere watch its `/healthz`.

- **Zabbix**: hundreds of hosts, SNMP devices, Windows, escalations, discovery. Needs a database and usually agents.
- **Prometheus + Grafana**: metrics of your own applications, free queries and dashboards. Several programs to set up.
- **Netdata**: per-second detail and many ready-made alerts; an agent on every host.
- **Uptime Kuma**: only whether sites and services are up, with more than 90 notification services. Needs Docker or Node.js.
- **Nagios**: when you already have many plugins for it.

## Update, remove

```sh
sudo /usr/local/bin/srvmonctl update --pull      # from 1.1 or older: git pull && sudo ./deploy/srvmonctl update .
sudo ./uninstall.sh            # keeps settings and data; --purge deletes them
```

[MIT licence](LICENSE)
