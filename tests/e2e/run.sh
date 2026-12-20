#!/bin/bash
# End-to-end test in throw-away containers: one main node (systemd) and three sub nodes (sshd).
#   tests/e2e/run.sh [rockylinux:9 | almalinux:8 | ubuntu:22.04 ...]      KEEP=1 leaves them running
#   TRANSCRIPT=1 also prints the screen of every guided add-node run (the source of docs/ADD_SERVER.ko.md)
# Needs docker >= 28 with cgroup v2. Nothing is installed on the host, no port is published, no container is
# privileged. Only containers, networks and volumes named srvmon-e2e-<this run> are created and removed.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
REPO=$(cd "$HERE/../.." && pwd -P)
BASE=${1:-rockylinux:9}
if [ $# -gt 1 ]; then
    rc=0
    for b in "$@"; do "$0" "$b" || rc=1; done
    exit $rc
fi
RUN=srvmon-e2e-$$
IMAGE=srvmon-e2e-image:$(printf %s "$BASE" | tr -c 'A-Za-z0-9\n' '-')
MAIN=$RUN-main N1=$RUN-n1 N2=$RUN-n2 N3=$RUN-n3 PROXY=$RUN-proxy NET=$RUN-net VOL=$RUN-home
LOG=$(mktemp)
CTL=/usr/local/bin/srvmonctl

cleanup() {
    if [ -n "${KEEP:-}" ]; then
        echo "KEEP set: docker rm -f $MAIN $N1 $N2 $N3 $PROXY; docker network rm $NET; docker volume rm $VOL"
    else
        docker rm -f "$MAIN" "$N1" "$N2" "$N3" "$PROXY" >/dev/null 2>&1
        docker network rm "$NET" >/dev/null 2>&1
        docker volume rm "$VOL" >/dev/null 2>&1
    fi
    rm -f "$LOG"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

ok()   { echo "ok - $1" | tee -a "$LOG"; }
bad()  { echo "FAIL - $1" | tee -a "$LOG"; }
# check DESCRIPTION COMMAND...: the command must succeed. Its output is shown only on failure.
check() {
    local what=$1 out; shift
    if out=$("$@" 2>&1); then ok "$what"; else bad "$what"; printf '%s\n' "$out" | tail -n 30 | sed 's/^/      /'; fi
}
m()  { docker exec "$MAIN" "$@"; }
ms() { docker exec -i "$MAIN" sh -c "$1"; }
refused() { ! "$@"; }
has() { # has TEXT COMMAND...
    local text=$1 out; shift
    out=$("$@" 2>&1); printf '%s\n' "$out"; case $out in *"$text"*) return 0 ;; esac; return 1
}
api() {
    docker exec "$MAIN" python3 /root/src/tests/e2e/api.py "$1" 2>&1 | tee -a "$LOG"
    case ${PIPESTATUS[0]} in 0|3) ;; *) bad "phase $1 did not end normally" ;; esac
}
ops() {
    docker exec "$MAIN" python3 /root/src/tests/e2e/ops.py "$@" 2>&1 | tee -a "$LOG"
    case ${PIPESTATUS[0]} in 0|3) ;; *) bad "ops $1 did not end normally" ;; esac
}
term() {
    docker exec "$MAIN" python3 /root/src/tests/e2e/terminal.py "$@" 2>&1 | tee -a "$LOG"
    case ${PIPESTATUS[0]} in 0|3) ;; *) bad "terminal $1 did not end normally" ;; esac
}
# until SECONDS COMMAND...: repeats the command until it succeeds
until_ok() { local end=$(($(date +%s) + $1)); shift; until "$@"; do [ "$(date +%s)" -lt $end ] || return 1; sleep 2; done; }
guided() { # SCENARIO [VALUE...]; as the admin alice, or as root for as_root
    local who=alice; [ "$1" != as_root ] || who=root
    docker exec -u "$who" -e TRANSCRIPT="${TRANSCRIPT:-}" "$MAIN" python3 /opt/guided.py "$@" 2>&1 | tee -a "$LOG"
    case ${PIPESTATUS[0]} in 0|3) ;; *) bad "guided $1 did not end normally" ;; esac
}
step() { printf '\n# %s\n' "$*"; }

step "image for $BASE"
docker build -q --build-arg "BASE=$BASE" -t "$IMAGE" "$HERE" || exit 1
docker network create --internal "$NET" >/dev/null || exit 1
docker volume create "$VOL" >/dev/null || exit 1

# Older systems do not let everybody ping; docker would hide that.
PING=(); case $BASE in almalinux:8) PING=(--sysctl "net.ipv4.ping_group_range=1 0") ;; esac
# SYS_ADMIN (not --privileged) lets systemd build the file system sandboxes of the units.
docker run -d --name "$MAIN" --hostname e2e-main --network "$NET" --cgroupns private --cap-add SYS_ADMIN \
    --security-opt writable-cgroups=true "${PING[@]}" --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
    -v "$VOL:/home" "$IMAGE" >/dev/null || exit 1
docker run -d --name "$N1" --hostname n01 --network "$NET" "$IMAGE" /start-node.sh >/dev/null || exit 1
docker run -d --name "$N2" --hostname n02 --network "$NET" --network-alias n02.e2e "$IMAGE" /start-node.sh >/dev/null || exit 1
docker run -d --name "$N3" --hostname n03 --network "$NET" --network-alias n03.e2e -e SSHD_PORT=2222 "$IMAGE" /start-node.sh >/dev/null || exit 1
for _ in $(seq 60); do
    state=$(m systemctl is-system-running 2>/dev/null)
    case $state in running|degraded) break ;; esac
    sleep 0.5
done
echo "systemd in the main container: $state, $(m systemctl --version | head -n 1), $(m python3 -V)"
m systemctl list-units --state=failed --no-legend --no-pager --plain

tar -C "$REPO" --exclude=.git --exclude=__pycache__ --exclude=local -cf - . | docker exec -i "$MAIN" sh -c 'mkdir -p /root/src && tar -C /root/src --no-same-owner -xf -'
ADMIN=wheel; m getent group wheel >/dev/null || ADMIN=sudo
ms "set -e
for u in alice bob carol dave erin; do useradd -m -s /bin/bash \$u; done
usermod -aG $ADMIN alice
printf '%s\n' 'alice:Alice-pw 1' 'bob:Bob-pw 1' 'carol:Carol-pw 1' 'dave:Dave-pw 1' 'erin:Erin-pw 1' 'root:Root-pw 1' | chpasswd
usermod -L carol; chage -E 1 dave; usermod -s /usr/sbin/nologin erin" || exit 1

step "install.sh: refusals change nothing"
untouched() { ms '! ls /etc/systemd/system/srvmon* 2>/dev/null && [ ! -e /var/lib/srvmon-helper ] && [ ! -e /opt/srvmon ] && [ ! -e /etc/srvmon ] && [ ! -e /var/lib/srvmon ] && ! id srvmon 2>/dev/null'; }
check "not as root" refused docker exec -u bob "$MAIN" sh /root/src/install.sh --yes
docker exec -d "$MAIN" python3 -c 'import socket,time; s=socket.socket(); s.bind(("0.0.0.0",8443)); s.listen(1); time.sleep(600)'
sleep 1
check "used port is reported" has "port 8443 on 0.0.0.0 cannot be used" m /root/src/install.sh --yes
check "without a terminal and --yes it stops" has "Add --yes" m /root/src/install.sh --port 9443
check "bad --port is refused" refused m /root/src/install.sh --yes --port 70000
check "missing program is named with the command" has "openssl" ms 'mv /usr/bin/openssl /usr/bin/openssl.off; /root/src/install.sh --yes --port 9443; mv /usr/bin/openssl.off /usr/bin/openssl'
check "nothing was changed so far" untouched
m pkill -f 's.bind' ; sleep 0.5

step "install.sh"
check "installation succeeds" m /root/src/install.sh --yes
check "both services are active" m systemctl is-active srvmon srvmon-helper
check "the disk-health timer runs" m systemctl is-active srvmon-smart.timer
check "without smartctl the reading still succeeds" ms 'systemctl start srvmon-smart && [ "$(cat /run/srvmon-smart/smart.txt)" = "@@end" ]'
check "both services are enabled" m systemctl is-enabled srvmon srvmon-helper
# Older systemd does not know every directive and warns; that must not stop the services (checked above).
[ "$(m systemctl --version | sed -n '1s/^systemd \([0-9]*\).*/\1/p')" -lt 247 ] ||
    check "no unknown directive or sandbox warning in the units" refused ms 'systemd-analyze verify /etc/systemd/system/srvmon*.service /etc/systemd/system/srvmon-smart.timer 2>&1 | grep srvmon'
check "web runs as srvmon without any capability" ms 'p=$(systemctl show -p MainPID srvmon | cut -d= -f2); [ "$(ps -o user= -p $p)" = srvmon ] && grep -q "^CapBnd:.*0000000000000000" /proc/$p/status && grep -q "^NoNewPrivs:.1" /proc/$p/status'
check "conf and key: root:srvmon 640" ms '[ "$(stat -c "%U:%G %a" /etc/srvmon/srvmon.conf /etc/srvmon/tls/key.pem | sort -u)" = "root:srvmon 640" ]'
check "data folder: srvmon 700, SSH key 600" ms '[ "$(stat -c "%U %a" /var/lib/srvmon /var/lib/srvmon/.ssh/id_ed25519 | tr "\n" " ")" = "srvmon 700 srvmon 600 " ]'
check "helper socket: root:srvmon 660 in a 750 folder" ms '[ "$(stat -c "%U:%G %a" /run/srvmon/helper.sock /run/srvmon | tr "\n" " ")" = "root:srvmon 660 root:srvmon 750 " ]'
check "other users cannot open the helper socket" refused docker exec -u bob "$MAIN" python3 -c 'import socket; socket.socket(socket.AF_UNIX).connect("/run/srvmon/helper.sock")'
check "program belongs to root, not writable for others" ms '[ -z "$(find /opt/srvmon \( ! -user root -o -perm /022 \) ! -type l)" ]'
check "certificate names the host and its IP" ms 'openssl x509 -in /etc/srvmon/tls/cert.pem -noout -text | grep -A1 "Subject Alternative" | grep "DNS:e2e-main" | grep -q "IP Address:$(hostname -I | cut -d" " -f1)"'
check "srvmonctl check passes" m $CTL check
api login

step "sub nodes"
# Fake BMC. The service can only write to its data folder.
ms 'cat > /usr/bin/ipmitool && chmod 755 /usr/bin/ipmitool' <<'EOF'
#!/bin/sh
S=/var/lib/srvmon/e2e-bmc
echo "$*" >> $S.log
[ "${IPMI_PASSWORD:-}" = "bmc-secret pw" ] || { echo "Error: Unable to establish IPMI v2 / RMCP+ session" >&2; exit 1; }
last=; for a in "$@"; do last=$a; done
case $last in
    status) echo "Chassis Power is $(cat $S 2>/dev/null || echo on)" ;;
    on|off) echo "$last" > $S; echo "Chassis Power Control: $last" ;;
    soft|reset) echo "Chassis Power Control: $last" ;;
    *) exit 1 ;;
esac
EOF
check "nonsense node name is refused" refused m $CTL add-node '-x y' 192.0.2.1 --yes
check "unreachable address: clear message" has "no SSH answer" m $CTL add-node dead 127.0.0.1 --yes
IP1=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$N1")
BROADCAST=$(m python3 -c 'import fcntl,socket,struct,os
s=socket.socket(); name=[i[1] for i in socket.if_nameindex() if i[1]!="lo"][0]
print(socket.inet_ntoa(fcntl.ioctl(s.fileno(),0x8919,struct.pack("256s",name.encode()))[20:24]))')
keep() { ms 'cd / && sha256sum /etc/srvmon/srvmon.conf /etc/srvmon/tls/*.pem /var/lib/srvmon/.ssh/id_ed25519 /var/lib/srvmon/.ssh/known_hosts'; }
kept() { # kept DESCRIPTION: nothing of keep() differs from $before
    local now; now=$(keep)
    if [ "$now" = "$before" ]; then ok "$1"; else bad "$1"; diff <(echo "$before") <(echo "$now") | sed 's/^/      /'; m tail -n 5 /var/lib/srvmon/.ssh/known_hosts | cut -c1-90 | sed 's/^/      /'; fi
}
sum() { m md5sum /etc/srvmon/srvmon.conf; }
before=$(sum)
check "answer no: node is not added" refused ms "echo no | $CTL add-node n01 $IP1"
[ "$(sum)" = "$before" ] && ok "conf is unchanged after no" || bad "conf is unchanged after no"
FP=$(docker exec "$N1" ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | cut -d' ' -f2)
check "fingerprint shown is the node's own" has "$FP" ms "echo no | $CTL add-node n01 $IP1"
check "add n01 (asks, Wake-on-LAN)" has "Added n01" ms "echo yes | $CTL add-node n01 $IP1 --group compute --label 'Compute 01' --mac 00:11:22:33:44:55 --wol-broadcast $BROADCAST"
check "add n02 (host name, BMC password from stdin)" has "Added n02" ms "printf '%s\n' 'bmc-secret pw' | $CTL add-node n02 n02.e2e --bmc-address 192.0.2.102 --bmc-user admin --yes"
check "the same name twice is refused" has "already in" ms "$CTL add-node n01 $IP1 --yes"
check "conf keeps owner and mode" ms '[ "$(stat -c "%U:%G %a" /etc/srvmon/srvmon.conf)" = "root:srvmon 640" ]'
check "known_hosts belongs to srvmon" ms '[ "$(stat -c %U /var/lib/srvmon/.ssh/known_hosts)" = srvmon ]'
check "list" has "Compute 01" m $CTL list
check "check names a node that is not prepared yet" has "NO:" m $CTL check
for n in "$N1" "$N2"; do
    m cat /opt/srvmon/node-setup.sh | docker exec -i "$n" sh -c 'cat > /root/node-setup.sh'
    docker exec "$n" useradd -m bob
done
IPM=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$MAIN")
check "bundle holds exactly the installed action script" ms "sed -n '/^embedded_action() { cat/,/^SRVMON_NODE_ACTION_END/p' /opt/srvmon/node-setup.sh | sed '1d;\$d' | cmp - /opt/srvmon/deploy/srvmon-node-action"
docker exec "$N2" mkdir -p /run/systemd/system     # n02 takes the systemd-run path of srvmon-node-action
check "prepare n01 with --from" docker exec "$N1" sh /root/node-setup.sh --from "$IPM"
check "prepare n02" docker exec "$N2" sh /root/node-setup.sh
check "prepare again (idempotent)" docker exec "$N2" sh /root/node-setup.sh
check "prepare without a key is refused" refused docker exec "$N2" sh -c 'sed /^PUBKEY=.ssh/d /root/node-setup.sh > /tmp/x; sh /tmp/x'
check "authorized_keys has the restrictions" docker exec "$N1" grep -q "^from=\"$IPM\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty" /var/lib/srvmon-node/.ssh/authorized_keys
check "srvmon may run this one command with sudo" docker exec -u srvmon "$N1" sudo -n -l /usr/local/sbin/srvmon-node-action shutdown
check "srvmon may run nothing else with sudo" refused docker exec -u srvmon "$N1" sudo -n /bin/true
check "a key login from another address is refused" refused ms "cp /var/lib/srvmon/.ssh/id_ed25519 /tmp/k && ssh -i /tmp/k -b 127.0.0.1 -o BatchMode=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null srvmon@$IP1 true"
ms "sed -i '0,/^#interval = .*/s//interval = 2/; s/^#ssh_timeout = .*/ssh_timeout = 4/' /etc/srvmon/srvmon.conf; rm -f /tmp/k"
check "srvmonctl restart" m $CTL restart
check "srvmonctl check: everything is ready" has "Everything is ready" m $CTL check
for c in "$N1" "$MAIN"; do
    docker exec "$c" cp /usr/bin/sleep /usr/local/bin/e2e-victim
    docker exec -d -u bob "$c" /usr/local/bin/e2e-victim 9999
done
api nodes
api kill
check "n01: the process is gone" refused docker exec "$N1" pgrep -x e2e-victim
check "main: the process is gone" refused m pgrep -x e2e-victim

step "power"
docker exec -d "$N1" python3 -c 'import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(("",9)); open("/tmp/wol","wb").write(s.recv(200))'
api power
sleep 3
check "n01: shutdown reached the machine (stub)" docker exec "$N1" grep -qx 'shutdown -h now' /var/log/power.calls
check "n02: reboot reached the machine (stub, systemd-run)" docker exec "$N2" grep -q 'systemd-run .*systemctl reboot' /var/log/power.calls
check "n01: magic packet arrived and is correct" docker exec "$N1" python3 -c 'd=open("/tmp/wol","rb").read(); assert d == b"\xff"*6 + bytes.fromhex("001122334455")*16, d'
check "BMC password never on a command line" ms '[ -s /var/lib/srvmon/e2e-bmc.log ] && ! grep -q secret /var/lib/srvmon/e2e-bmc.log'

step "node goes away and returns"
docker stop -t 2 "$N1" >/dev/null
api down
docker start "$N1" >/dev/null
api up
check "switch n01 to --monitor-only" docker exec "$N1" sh /root/node-setup.sh --monitor-only
check "then the sudo rule is gone" docker exec "$N1" sh -c '[ ! -e /etc/sudoers.d/srvmon ] && [ ! -e /usr/local/sbin/srvmon-node-action ]'
api monitor_only

step "main node power with stubbed systemctl"
# The helper looks in /usr/sbin first. The stub records poweroff/reboot and passes everything else on.
ms 'cat > /usr/sbin/systemctl && chmod 755 /usr/sbin/systemctl' <<'EOF'
#!/bin/sh
case ${1:-} in poweroff|reboot|halt) echo "systemctl $*" >> /var/log/power.calls ;; *) exec /usr/bin/systemctl "$@" ;; esac
EOF
if ms '[ "$(PATH=/usr/sbin:/usr/bin command -v systemctl)" = /usr/sbin/systemctl ] && [ ! /usr/sbin -ef /usr/bin ]'; then
    check "main-power on explains and asks" has "CANNOT BE UNDONE" m $CTL main-power on
    check "... and has changed nothing" m grep -qx 'allow_main_power = no' /etc/srvmon/srvmon.conf
    check "main-power on" has "Switched on" m $CTL main-power on --yes
    check "doctor says so" has "can be switched off from the page" m $CTL doctor
    sleep 2
    api main_power
    sleep 5
    check "helper's sandbox lets systemd schedule it (stub)" m grep -qx 'systemctl poweroff' /var/log/power.calls
    check "main-power off, in Korean" has "껐습니다" m $CTL --lang ko main-power off --yes
    api main_power_off
fi
m rm -f /usr/sbin/systemctl

step "remove-node, upgrade, port 443, uninstall"
check "remove-node" has "Removed n01" m $CTL remove-node n01
check "its host key is forgotten" refused ms "ssh-keygen -F $IP1 -f /var/lib/srvmon/.ssh/known_hosts"
check "n02 is untouched in the conf" ms 'grep -q "^\[node:n02\]" /etc/srvmon/srvmon.conf && ! grep -q "^label = Compute 01" /etc/srvmon/srvmon.conf'
check "main node cannot be removed" refused m $CTL remove-node e2e-main
sleep 2
api removed
check "node-setup.sh --remove" docker exec "$N1" sh /root/node-setup.sh --remove
check "no trace of it on the node" docker exec "$N1" sh -c '! id srvmon 2>/dev/null && [ ! -e /var/lib/srvmon-node ] && [ ! -e /etc/sudoers.d/srvmon ]'

step "guided add-node on a pseudo-terminal"
ms "cp /root/src/tests/e2e/guided.py /opt/guided.py; chmod 644 /opt/guided.py"
# Found first by what add-node runs for the person, not by the service: records who calls ssh.
ms 'touch /tmp/ssh.calls; chmod 666 /tmp/ssh.calls; cat > /usr/local/bin/ssh && chmod 755 /usr/local/bin/ssh' <<'EOF'
#!/bin/sh
echo "$(id -un) $HOME" >> /tmp/ssh.calls
exec /usr/bin/ssh "$@"
EOF
for n in "$N1" "$N3"; do
    docker exec "$n" sh -c "id bob >/dev/null 2>&1 || useradd -m bob; useradd -m -s /bin/bash alice; usermod -aG $ADMIN alice
        printf '%s\n' 'alice:Node-pw 1' 'bob:Node-pw 1' | chpasswd"
done
check "without a terminal it still needs NAME and ADDRESS" has "needs NAME and ADDRESS" m $CTL add-node
FP=$(docker exec "$N1" ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | cut -d' ' -f2)
ms "sed -i 's/^interval = .*/interval = 10/' /etc/srvmon/srvmon.conf"       # the default; applied by the next restart
before=$(keep)
guided declined "$IP1" "$IPM" "${IP1%.*}.250" "$FP"
guided interrupted "$IP1"
kept "conf and known_hosts are unchanged by both"
guided failing "$IP1"
check "n01 is registered, with its Korean description" ms 'grep -A3 "^\[node:n01\]" /etc/srvmon/srvmon.conf | grep -q "^label = 301호 서버"'
check "the node itself is untouched" refused docker exec "$N1" id srvmon
guided as_root
guided resumed "$IP1"
guided other_port "$IP1"
check "n03: port and Wake-on-LAN are in the conf" ms 'grep -A5 "^\[node:n03\]" /etc/srvmon/srvmon.conf | tr "\n" " " | grep -q "ssh_port = 2222 mac = 00:11:22:33:44:66"'
check "n03: no power rights" docker exec "$N3" sh -c '[ ! -e /etc/sudoers.d/srvmon ]'
check "only the compared key is trusted" ms '[ "$(grep -c "^\[n03.e2e\]:2222 " /var/lib/srvmon/.ssh/known_hosts)" = 1 ]'
for n in "$N1" "$N3"; do
    check "no copied file is left on the node" docker exec "$n" sh -c '! ls -A /home/alice /home/bob /root | grep srvmon-setup'
done
check "no temporary folder or ssh of it is left here" ms '! ls -d /tmp/srvmon-add-* 2>/dev/null && ! pgrep -u alice ssh'
check "ssh to the node ran as alice with her home, never as root" ms '[ "$(sort -u /tmp/ssh.calls)" = "alice /home/alice" ]'
check "no password in the conf, the data folder or the journal" ms '! grep -rqs "Node-pw" /etc/srvmon /var/lib/srvmon && ! journalctl --no-pager | grep -q "Node-pw"'
check "Korean list" has "(메인 서버)" docker exec -e LANG=ko_KR.UTF-8 "$MAIN" $CTL list
api guided
check "remove-node n01 in Korean, with the way to clean the node" has "node-setup.sh --remove" m $CTL --lang ko remove-node n01
check "remove-node n03" m $CTL remove-node n03 --lang en
docker exec "$N1" sh /root/node-setup.sh --remove >/dev/null
docker exec "$N1" rm -f /root/node-setup.sh
guided plain "$IP1"
m $CTL remove-node n01 >/dev/null
m rm -f /usr/local/bin/ssh
step "checks, reload"
docker cp -q "$HERE/sink.py" "$N3:/sink.py"
docker exec -d "$N3" python3 /sink.py
ms "sed -i 's/^interval = .*/interval = 2/' /etc/srvmon/srvmon.conf; $CTL restart >/dev/null"
sleep 3
ops checks
guided new_check

step "notifications"
# n02 was down at the beginning, before it was prepared. The same problem again within ten minutes is held back
# on purpose (a flapping server must not send a stream of messages), so this part starts with an empty list.
ms 'systemctl stop srvmon; rm -f /var/lib/srvmon/events.db*; systemctl start srvmon'
m $CTL health
ops conf notify "smtp_host = n03.e2e" "smtp_port = 2525" "smtp_security = none" "mail_from = srvmon@example.org" \
    "mail_to = admin@example.org" "webhook_kind = generic" "webhook_url = http://n03.e2e:8080/hook/very-secret-part"
m $CTL reload >/dev/null
check "notify-test: both channels" has "Accepted by the other side" m $CTL notify-test
check "the test mail arrived" docker exec "$N3" grep -q '^To: admin@example.org' /var/log/sink.mail
check "the test webhook arrived" docker exec "$N3" grep -q '"type": "test"' /var/log/sink.hook
docker stop -t 2 "$N2" >/dev/null
hook() { docker exec "$N3" grep -q "$1" /var/log/sink.hook; }
mails() { [ "$(docker exec "$N3" grep -c '^=====' /var/log/sink.mail)" -ge "$1" ]; }
check "node down: webhook" until_ok 120 hook '"n02"'
check "node down: mail" until_ok 60 mails 2
lines=$(docker exec "$N3" sh -c 'wc -l < /var/log/sink.hook')
docker start "$N2" >/dev/null
back() { docker exec "$N3" sh -c "tail -n +$((lines + 1)) /var/log/sink.hook" | grep -q '"n02"'; }
check "node is back: webhook" until_ok 150 back
check "node is back: mail" until_ok 60 mails 3
check "the secret webhook address is in no log" ms '! journalctl --no-pager | grep -q very-secret-part && ! grep -rqs very-secret-part /var/lib/srvmon'

step "disk health"
for c in "$MAIN" "$N2"; do
    # A device node without permission to use it: the fake smartctl never opens it.
    docker exec -i "$c" sh -c 'mknod /dev/sdy b 8 384; mknod /dev/sdz b 8 400; cat > /usr/sbin/smartctl; printf "#!/bin/sh\ncat /etc/e2e-disks\n" > /usr/local/bin/lsblk
        printf "sdy disk\nsdz disk\n" > /etc/e2e-disks; echo PASSED > /etc/e2e-smart
        cp /usr/local/bin/lsblk /usr/bin/lsblk; chmod 755 /usr/sbin/smartctl /usr/bin/lsblk' <<'EOF'
#!/bin/sh
[ ! -e /etc/e2e-slow ] || { trap "" TERM; sleep 40; }
cat <<END
=== START OF INFORMATION SECTION ===
Device Model:     E2E DISK
Serial Number:    0
Rotation Rate:    7200 rpm

=== START OF READ SMART DATA SECTION ===
SMART overall-health self-assessment test result: $(cat /etc/e2e-smart)

ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       0
  9 Power_On_Hours          0x0032   095   095   000    Old_age   Always       -       1234
194 Temperature_Celsius     0x0022   031   040   000    Old_age   Always       -       31
END
EOF
done
check "srvmon-smart.service reads the disk" ms 'systemctl start srvmon-smart && grep -q "E2E DISK" /run/srvmon-smart/smart.txt'
check "smart.txt: root's, readable for everybody" ms '[ "$(stat -c "%U %a" /run/srvmon-smart/smart.txt)" = "root 644" ]'
m $CTL restart >/dev/null
ops smart
ops lostdisk
# Stopping while disks are being read, here and on a sub node, must not end in a kill.
for c in "$MAIN" "$N2"; do docker exec "$c" touch /etc/e2e-slow; done
m systemctl restart srvmon
check "a slow reading is going on on n02" until_ok 30 docker exec "$N2" pgrep -x smartctl
m systemctl start --no-block srvmon-smart
check "a slow reading is going on here" until_ok 10 m pgrep -x smartctl
t0=$(date +%s)
m systemctl stop srvmon-smart srvmon srvmon-helper
t1=$(($(date +%s) - t0))
limit=$(m systemctl show -p TimeoutStopUSec srvmon | awk -F= '{n = split($2, f, " "); for (i = 1; i <= n; i++) t += f[i] ~ /min$/ ? f[i] * 60 : f[i] + 0; print t}')
[ $t1 -lt "$limit" ] && ok "stopped in $t1 s, limit $limit s" || bad "stopped in $t1 s, limit $limit s"
check "none of the services counts as failed" ms 'for u in srvmon srvmon-helper srvmon-smart; do echo "$u $(systemctl show -p Result $u)"; [ "$(systemctl show -p Result $u)" = Result=success ] || exit 1; done'
check "nothing had to be killed" refused ms 'journalctl -u srvmon -u srvmon-helper -u srvmon-smart --no-pager | grep -iE "SIGKILL|timed out|status=9"'
for c in "$MAIN" "$N2"; do docker exec "$c" rm /etc/e2e-slow; done
m $CTL restart >/dev/null

step "access from outside: nginx in front, phone codes"
guided totp_cancelled
guided totp
check "totp list" [ "$(m $CTL totp list | head -n 1)" = alice ]
check "codes: folder and file are root's alone" ms '[ "$(stat -c "%U %a" /etc/srvmon/totp /etc/srvmon/totp/alice | tr "\n" " ")" = "root 700 root 600 " ]'
NG=$(mktemp -d)
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=monitor.example.org -keyout "$NG/privkey.pem" -out "$NG/fullchain.pem" 2>/dev/null
m cat /etc/srvmon/tls/cert.pem > "$NG/srvmon-cert.pem"
sed "s/192\.0\.2\.10:8443/$IPM:8443/" "$REPO/deploy/nginx-srvmon.conf.example" > "$NG/srvmon.conf"
docker create --name "$PROXY" --network "$NET" nginx:1.27-alpine >/dev/null
docker cp -q "$NG/srvmon.conf" "$PROXY:/etc/nginx/conf.d/default.conf"
docker cp -q "$NG/srvmon-cert.pem" "$PROXY:/etc/nginx/srvmon-cert.pem"
mkdir -p "$NG/le/live/monitor.example.org"; mv "$NG/privkey.pem" "$NG/fullchain.pem" "$NG/le/live/monitor.example.org/"
docker cp -q "$NG/le" "$PROXY:/etc/letsencrypt"
docker start "$PROXY" >/dev/null
rm -rf "$NG"
IPP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$PROXY")
ops conf proxy "trusted = $IPP" "public_host = monitor.example.org"
m $CTL reload >/dev/null
check "doctor: outside access without phone codes is a problem" has "Linux password alone" m $CTL doctor
check "check: fails loudly for the same reason" refused m $CTL check
ops conf auth "totp = external"
m $CTL restart >/dev/null
sleep 3
ops outside "$IPP" "$IPM" "$IPM"

step "terminal"
# Here the main server has an SSH server too, on a port of its own.
m ssh-keygen -A >/dev/null
ms 'mkdir -p /run/sshd; sed -i "1iPort 2200" /etc/ssh/sshd_config; for u in t1 t2 t3 t4; do useradd -m -s /bin/bash -G '$ADMIN' $u; done
    for u in t1 t2 t3 t4; do echo "$u:Admin-pw 1"; done | chpasswd'
docker exec "$N2" sh -c 'id term >/dev/null 2>&1 || useradd -m -s /bin/bash term; echo "term:Term-pw 1" | chpasswd'
term off
check "terminal on without an SSH server here: says what is wrong" has "does not answer on 127.0.0.1" m $CTL terminal on --yes
m $CTL terminal off --yes >/dev/null
docker exec -d "$MAIN" /usr/sbin/sshd -D
until_ok 10 ms 'ss -ltn | grep -q ":2200 "'
term switch 2200
term gentle
# From here on people mistype passwords on purpose. What the guide says against being shut out for that:
for c in "$MAIN" "$N2"; do
    ip=$IPM; [ "$c" = "$N2" ] || ip=127.0.0.1
    docker exec "$c" sh -c '/usr/sbin/sshd -T 2>/dev/null | grep -qi "^persourcepenaltyexemptlist" || exit 0
        sed -i "1iPerSourcePenaltyExemptList $1" /etc/ssh/sshd_config; pkill -HUP -o -x sshd' sh "$ip"
done
sleep 2
term use
term cycles
term limit
ops conf terminal "idle_minutes = 1"
m $CTL reload >/dev/null
term idle
ms 'sed -i "/^idle_minutes = 1$/d" /etc/srvmon/srvmon.conf'
m $CTL reload >/dev/null
term rights
term stop
term outside "$IPP" closed
# Now the way it would be opened on purpose: the commented block of the nginx example, and the settings.
ws=$(mktemp)
docker exec "$PROXY" cat /etc/nginx/conf.d/default.conf | sed '/^    #location = .api.terminal.ws {/,/^    #}/s/^    #/    /' > "$ws"
docker cp -q "$ws" "$PROXY:/etc/nginx/conf.d/default.conf"; rm -f "$ws"
check "nginx accepts the example with the terminal block" docker exec "$PROXY" nginx -t
docker exec "$PROXY" nginx -s reload 2>/dev/null
ops conf terminal "external = yes"
m $CTL reload >/dev/null
term outside "$IPP" "still read only"
ops conf proxy "read_only = no"
m $CTL reload >/dev/null
term outside "$IPP" open
check "doctor mentions it" has "also open from outside" m $CTL doctor
ms 'sed -i "/^external = yes$/d; /^read_only = no$/d" /etc/srvmon/srvmon.conf'
m $CTL reload >/dev/null
term private

step "doctor, backup, restore"
m $CTL doctor > /tmp/$RUN.doctor; rc=$?
sed 's/^/      /' /tmp/$RUN.doctor; rm -f /tmp/$RUN.doctor
[ $rc = 0 ] && ok "doctor finds no problem" || bad "doctor finds no problem"
check "doctor in Korean" has "서버 n02: 연결됨" m $CTL --lang ko doctor
check "backup" has "It contains secrets" m $CTL backup /root/b.tar.gz
ops evil
check "backup: root's alone" ms '[ "$(stat -c "%U %a" /root/b.tar.gz)" = "root 600" ]'
check "backup does not overwrite" has "exists already" m $CTL backup /root/b.tar.gz
before=$(keep)
rows() { m python3 -c 'import sqlite3; print(sqlite3.connect("file:/var/lib/srvmon/history.db?mode=ro", uri=True).execute("select count(*) from samples").fetchone()[0])'; }
old_rows=$(rows)
ms "$CTL remove-node n02; $CTL totp remove alice; systemctl stop srvmon; rm -f /var/lib/srvmon/history.db* /etc/srvmon/tls/*.pem; echo rubbish > /var/lib/srvmon/events.db; echo rubbish >> /etc/srvmon/srvmon.conf" >/dev/null 2>&1
check "restore asks first" has "add --yes" m $CTL restore /root/b.tar.gz
ms 'cp /root/src/LICENSE /root/not-a-backup.tar.gz'
check "restore refuses another file" has "not made by srvmonctl backup" m $CTL restore /root/not-a-backup.tar.gz --yes
check "restore" has "Restored and running" m $CTL restore /root/b.tar.gz --yes
kept "conf, certificate and keys are back"
[ "$(rows)" -ge "$old_rows" ] && [ "$old_rows" -gt 0 ] && ok "history is back ($old_rows minutes)" || bad "history is back"
check "phone code is back" ms '[ "$(stat -c "%U %a" /etc/srvmon/totp/alice)" = "root 600" ]'
check "data folder belongs to srvmon alone" ms '[ -z "$(find /var/lib/srvmon ! -user srvmon)" ] && [ "$(stat -c %a /var/lib/srvmon/.ssh/id_ed25519)" = 600 ]'
check "the state before was saved" ms 'ls /var/backups/srvmon/before-restore-*.tar.gz && [ "$(stat -c %a /var/backups/srvmon)" = 700 ]'
check "servers are connected again" has "server n02: connected" m $CTL doctor

step "update"
ms 'rm -rf /root/new /root/bad; cp -R /root/src /root/new; sed -i "s/^__version__.*/__version__ = \"9.0.0\"/" /root/new/srvmon/__init__.py
    cp -R /root/new /root/bad; sed -i "s/9.0.0/9.0.1/" /root/bad/srvmon/__init__.py; printf "\nraise SystemExit(\"broken on purpose\")\n" >> /root/bad/srvmon/web.py
    echo "# changed" >> /root/bad/deploy/srvmon.service; rm /root/bad/deploy/srvmon-smart.timer.x 2>/dev/null; true'
before=$(keep)
check "update asks first" has "add --yes" m $CTL update /root/new
check "update" has "Updated: " m $CTL update /root/new --yes
check "the same again: nothing to do" has "already the same" m $CTL update
check "a broken version is taken back" has "version 9.0.0 is back and running" m $CTL update /root/bad --yes
check "program and units are the old ones" ms 'grep -q 9.0.0 /opt/srvmon/srvmon/__init__.py && ! grep -q "# changed" /etc/systemd/system/srvmon.service && ! ls -d /opt/srvmon.* 2>/dev/null'
# /root/hang starts but never answers.
ms 'cp -R /root/new /root/hang; sed -i "s/9.0.0/9.0.2/" /root/hang/srvmon/__init__.py; printf "\nimport time\ntime.sleep(900)\n" >> /root/hang/srvmon/web.py'
old_one() { ms 'grep -q 9.0.0 /opt/srvmon/srvmon/__init__.py && ! ls -d /opt/srvmon.* 2>/dev/null && systemctl is-active srvmon srvmon-helper'; }
log_has() { m grep -q "$1" /var/log/srvmon-update.log; }
ms 'cp /root/src/tests/e2e/guided.py /opt/guided.py; chmod 644 /opt/guided.py'
guided update_stopped /root/hang
check "after Ctrl-C: the old version, nothing left over" old_one
m rm -f /var/log/srvmon-update.log
docker exec -d "$MAIN" $CTL update /root/bad --yes
check "(update is running)" until_ok 60 log_has "starting the services"
m pkill -KILL -o -f "srvmonctl update"      # what is shown on the terminal dies, as with a lost connection
check "lost connection: it ends by itself" until_ok 120 log_has "is back and running"
check "after the lost connection: the old version, nothing left over" old_one
kill_update() { m pkill -KILL -f "srvmonctl update"; [ "${1:-}" = "installer lives on" ] || m pkill -KILL -f "hang/install.sh"; }
for how in "power cut" "power cut between two steps" "installer lives on"; do
    m rm -f /var/log/srvmon-update.log
    docker exec -d "$MAIN" $CTL update /root/hang --yes
    check "(update is running)" until_ok 60 log_has "starting the services"
    kill_update "$how"
    [ "$how" != "power cut between two steps" ] || m rm -rf /opt/srvmon  # old folder away, new one not there yet
    check "$how: the next run notices and puts the old version back" has "is back and running" m $CTL update /root/new --yes
    check "$how: the old version, nothing left over" old_one
done
m rm -f /var/log/srvmon-update.log
docker exec -d "$MAIN" $CTL update /root/hang --yes
until_ok 60 log_has "starting the services"
kill_update
check "doctor reports an update that was cut off" has "was cut off" m $CTL doctor
m $CTL update /root/new --yes >/dev/null
check "only three automatic backups are kept" ms '[ "$(ls /var/backups/srvmon/before-* | wc -l)" = 3 ]'
check "both services run" m systemctl is-active srvmon srvmon-helper srvmon-smart.timer
kept "update and rollback left conf and keys alone"
check "stopped services are a problem for doctor" has "not running" ms "systemctl stop srvmon; $CTL doctor; systemctl start srvmon"
m $CTL health
api lockout
before=$(keep)
check "upgrade (run install.sh again)" has "keeping the existing /etc/srvmon/srvmon.conf" m /root/src/install.sh --yes
kept "conf, certificate and keys are unchanged"
check "a different --port on an upgrade is refused" refused m /root/src/install.sh --yes --port 9999
ms "sed -i 's/^port = .*/port = 443/' /etc/srvmon/srvmon.conf"
check "port 443 after running install.sh again" has "answer correctly" m /root/src/install.sh --yes
# The port needs NET_BIND_SERVICE; the ping check needs NET_RAW too, where not everybody may ping.
CAPS=0000000000000400; [ ${#PING[@]} = 0 ] || CAPS=0000000000002400
check "with the permissions it needs and no more ($CAPS)" has "$CAPS" ms 'p=$(systemctl show -p MainPID srvmon | cut -d= -f2); grep "^CapBnd:" /proc/$p/status'
check "uninstall.sh" m /opt/srvmon/uninstall.sh --yes
check "services and program are gone, settings and data stay" ms '[ ! -e /opt/srvmon ] && [ ! -e /usr/local/bin/srvmonctl ] && [ ! -e /etc/systemd/system/srvmon.service ] && [ -f /etc/srvmon/srvmon.conf ] && [ -f /var/lib/srvmon/history.db ] && ! pgrep -u srvmon'
check "install again on the kept settings" m /root/src/install.sh --yes
check "uninstall.sh --purge" m /opt/srvmon/uninstall.sh --purge --yes
check "nothing is left" untouched

step "upgrade from 1.1"
OLD=ffc15b3      # srvmon 1.1.0
m rm -rf /var/backups/srvmon     # they outlive even --purge
if git -C "$REPO" cat-file -e "$OLD^{commit}" 2>/dev/null; then
    git -C "$REPO" archive "$OLD" | docker exec -i "$MAIN" sh -c 'mkdir -p /root/old && tar -C /root/old -xf -'
    check "install 1.1 on port 443" m /root/old/install.sh --yes --port 443
    ms "$CTL add-node n02 n02.e2e --yes" >/dev/null
    old_rows=0
    until_ok 100 sh -c "docker exec $MAIN python3 -c 'import sqlite3,sys; sys.exit(sqlite3.connect(\"/var/lib/srvmon/history.db\").execute(\"select count(*) from samples\").fetchone()[0] == 0)'"
    old_rows=$(rows); before=$(keep)
    ms 'cp -p /etc/srvmon/srvmon.conf /root/conf.good; sed -i "0,/^\\[auth\\]/s//[auth]\\npam_service = sshd/" /etc/srvmon/srvmon.conf'
    for how in "/root/src/install.sh --yes" "/root/src/deploy/srvmonctl update /root/src --yes"; do
        check "1.1 conf with pam_service = sshd: ${how##*/} says what to do" has "pam_service: must be srvmon" m $how
        check "... and has changed nothing" ms 'grep -q "\"1.1" /opt/srvmon/srvmon/__init__.py && [ ! -e /etc/systemd/system/srvmon-smart.timer ] && ! ls /opt/srvmon.* /var/backups/srvmon/before-update* 2>/dev/null && systemctl is-active srvmon'
    done
    ms 'cp -p /root/conf.good /etc/srvmon/srvmon.conf'
    # A new version that converts the databases and only then turns out not to work.
    ms 'systemctl stop srvmon; runuser -u srvmon -- python3 -' <<'EOF'
import sqlite3, time
db = sqlite3.connect("/var/lib/srvmon/history.db")
now = int(time.time()) // 60 * 60
columns = [r[1] for r in db.execute("PRAGMA table_info(user_cpu)")]
for i in range(2000):
    row = {"t": now - 60 * (i + 5), "node": "n02", "user": "olduser", "core_seconds": 30.0}
    db.execute("INSERT INTO user_cpu(%s) VALUES(%s)" % (", ".join(columns), ", ".join("?" * len(columns))),
               [row[c] for c in columns])
db.commit()
EOF
    m systemctl start srvmon; m $CTL restart >/dev/null
    used() { m python3 /root/src/tests/e2e/ops.py usage olduser | tail -n 1; }
    until_ok 60 sh -c "docker exec $MAIN python3 /root/src/tests/e2e/ops.py usage olduser >/dev/null 2>&1"     # 1.1 does not wait for its start
    before_usage=$(used)
    ms 'rm -rf /root/late; cp -R /root/src /root/late; sed -i "s/^__version__.*/__version__ = \"9.1.0\"/" /root/late/srvmon/__init__.py
        printf "\ndef _broken(self):\n    raise ApiError(418, \"x\", \"x\")\n\n\nHandler.session = _broken\n" >> /root/late/srvmon/web.py'
    check "failed update from 1.1: 1.1 is back, the lost minutes are named" has "are missing" m /root/late/deploy/srvmonctl update /root/late --yes
    check "it really is 1.1, and runs" ms 'grep -q "\"1.1" /opt/srvmon/srvmon/__init__.py && systemctl is-active srvmon srvmon-helper && ! ls /opt/srvmon.* 2>/dev/null'
    after_usage=$(used)
    [ "$before_usage" = "$after_usage" ] && [ "${before_usage%% *}" != 0 ] && ok "use per person is the same as before: $after_usage" || bad "use per person: before $before_usage, after $after_usage"
    check "no database of the newer version is left for 1.1" ms '[ "$(ls /var/lib/srvmon/*.db)" = /var/lib/srvmon/history.db ]'
    before=$(keep)
    check "update from 1.1 with the new srvmonctl" has "Updated: 1.1" m /root/src/deploy/srvmonctl update /root/src --yes
    [ "$(used)" = "$before_usage" ] && ok "this version shows the same use per person" || bad "this version shows the same use per person: $(used) instead of $before_usage"
    check "and install.sh once more" has "answer correctly" m /root/src/install.sh --yes
    kept "conf, certificate and keys of 1.1 are unchanged"
    [ "$(rows)" -ge "$old_rows" ] && [ "$old_rows" -gt 0 ] && ok "history of 1.1 is kept ($old_rows)" || bad "history of 1.1 is kept ($old_rows)"
    check "one permission file, the old one is gone" ms '[ "$(ls /etc/systemd/system/srvmon.service.d)" = permissions.conf ]'
    check "new timer runs, new folders exist" ms 'systemctl is-active srvmon-smart.timer && [ "$(stat -c "%U %a" /etc/srvmon/totp)" = "root 700" ]'
    check "doctor understands a 1.1 conf" has "server n02" m $CTL doctor
    check "uninstall.sh --purge" m /opt/srvmon/uninstall.sh --purge --yes
    check "nothing is left" untouched
else
    echo "commit $OLD is not in this copy of the repository: skipped"
fi

step "upgrade from 1.2"
OLD=0ac92a0      # srvmon 1.2.0
if git -C "$REPO" cat-file -e "$OLD^{commit}" 2>/dev/null; then
    m rm -rf /root/old /var/backups/srvmon
    git -C "$REPO" archive "$OLD" | docker exec -i "$MAIN" sh -c 'mkdir -p /root/old && tar -C /root/old -xf -'
    check "install 1.2" m /root/old/install.sh --yes
    ms "$CTL add-node n02 n02.e2e --yes" >/dev/null
    sleep 20            # 1.2 with an old ssh adds the address of n02 to known_hosts by itself
    before=$(keep)
    # The backup of 1.2 stops, before anything is changed, if the service removes a temporary file at that very
    # moment. Running the command again is what a person would do.
    up12() { m $CTL update /root/src --yes > /tmp/$RUN.up 2>&1 || { grep -q "No such file" /tmp/$RUN.up && m $CTL update /root/src --yes >> /tmp/$RUN.up 2>&1; }
        cat /tmp/$RUN.up; rm -f /tmp/$RUN.up; }
    check "update with the command of 1.2 itself" has "Updated: 1.2" up12
    kept "conf, certificate and keys of 1.2 are unchanged"
    term off
    check "a conf of 1.2 without [terminal]: terminal on" has "port 2200" m $CTL terminal on --yes
    check "main-power on and off" ms "$CTL main-power on --yes && $CTL main-power off --yes"
    check "doctor" has "on for administrators" m $CTL doctor
    check "uninstall.sh --purge" m /opt/srvmon/uninstall.sh --purge --yes
    check "nothing is left" untouched
else
    echo "commit $OLD is not in this copy of the repository: skipped"
fi

echo
passed=$(grep -c '^ok - ' "$LOG"); failures=$(grep -c '^FAIL - ' "$LOG")
echo "RESULT $BASE: $passed passed, $failures failed"
if [ "$failures" -gt 0 ]; then
    grep '^FAIL - ' "$LOG"
    m journalctl -u srvmon -u srvmon-helper -n 60 --no-pager 2>/dev/null
    exit 1
fi
