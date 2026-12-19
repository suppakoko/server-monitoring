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
MAIN=$RUN-main N1=$RUN-n1 N2=$RUN-n2 N3=$RUN-n3 NET=$RUN-net VOL=$RUN-home
LOG=$(mktemp)
CTL=/usr/local/bin/srvmonctl

cleanup() {
    if [ -n "${KEEP:-}" ]; then
        echo "KEEP set: docker rm -f $MAIN $N1 $N2 $N3; docker network rm $NET; docker volume rm $VOL"
    else
        docker rm -f "$MAIN" "$N1" "$N2" "$N3" >/dev/null 2>&1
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

# SYS_ADMIN (not --privileged) lets systemd build the file system sandboxes of the units.
docker run -d --name "$MAIN" --hostname e2e-main --network "$NET" --cgroupns private --cap-add SYS_ADMIN \
    --security-opt writable-cgroups=true --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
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
untouched() { ms '[ ! -e /opt/srvmon ] && [ ! -e /etc/srvmon ] && [ ! -e /var/lib/srvmon ] && ! id srvmon 2>/dev/null'; }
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
check "both services are enabled" m systemctl is-enabled srvmon srvmon-helper
# Older systemd does not know every directive and warns; that must not stop the services (checked above).
[ "$(m systemctl --version | sed -n '1s/^systemd \([0-9]*\).*/\1/p')" -lt 247 ] ||
    check "no unknown directive or sandbox warning in the units" refused ms 'systemd-analyze verify /etc/systemd/system/srvmon.service 2>&1 | grep srvmon'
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
ms "sed -i 's/^#interval = .*/interval = 2/; s/^#ssh_timeout = .*/ssh_timeout = 4/' /etc/srvmon/srvmon.conf; rm -f /tmp/k"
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
    ms "sed -i 's/^allow_main_power = no/allow_main_power = yes/' /etc/srvmon/srvmon.conf; $CTL restart >/dev/null"
    sleep 2
    api main_power
    sleep 5
    check "helper's sandbox lets systemd schedule it (stub)" m grep -qx 'systemctl poweroff' /var/log/power.calls
    ms "sed -i 's/^allow_main_power = yes/allow_main_power = no/' /etc/srvmon/srvmon.conf; $CTL restart >/dev/null"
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
[ "$(keep)" = "$before" ] && ok "conf and known_hosts are unchanged by both" || bad "conf and known_hosts are unchanged by both"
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
api lockout
before=$(keep)
check "upgrade (run install.sh again)" has "keeping the existing /etc/srvmon/srvmon.conf" m /root/src/install.sh --yes
[ "$(keep)" = "$before" ] && ok "conf, certificate and keys are unchanged" || bad "conf, certificate and keys are unchanged"
check "a different --port on an upgrade is refused" refused m /root/src/install.sh --yes --port 9999
ms "sed -i 's/^port = .*/port = 443/' /etc/srvmon/srvmon.conf"
check "port 443 after running install.sh again" has "answer correctly" m /root/src/install.sh --yes
check "with one capability only" ms 'p=$(systemctl show -p MainPID srvmon | cut -d= -f2); grep -q "^CapBnd:.*0000000000000400" /proc/$p/status'
check "uninstall.sh" m /opt/srvmon/uninstall.sh --yes
check "services and program are gone, settings and data stay" ms '[ ! -e /opt/srvmon ] && [ ! -e /usr/local/bin/srvmonctl ] && [ ! -e /etc/systemd/system/srvmon.service ] && [ -f /etc/srvmon/srvmon.conf ] && [ -f /var/lib/srvmon/history.db ] && ! pgrep -u srvmon'
check "install again on the kept settings" m /root/src/install.sh --yes
check "uninstall.sh --purge" m /opt/srvmon/uninstall.sh --purge --yes
check "nothing is left" untouched

echo
passed=$(grep -c '^ok - ' "$LOG"); failures=$(grep -c '^FAIL - ' "$LOG")
echo "RESULT $BASE: $passed passed, $failures failed"
if [ "$failures" -gt 0 ]; then
    grep '^FAIL - ' "$LOG"
    m journalctl -u srvmon -u srvmon-helper -n 60 --no-pager 2>/dev/null
    exit 1
fi
