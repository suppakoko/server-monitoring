#!/bin/sh
# Installs or upgrades srvmon on the main node. Run as root; safe to run again.
# An existing configuration, SSH key and certificate are never overwritten.
set -eu
umask 022
PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/sbin:/usr/local/bin
export PATH

APP=/opt/srvmon
ETC=/etc/srvmon
CONF=$ETC/srvmon.conf
DATA=/var/lib/srvmon
USERNAME=srvmon
UNITS=/etc/systemd/system
CTL=/usr/local/bin/srvmonctl

usage() {
    cat <<'EOF'
Usage: sudo ./install.sh [options]
  --port N          HTTPS port for a new installation (default 8443)
  --open-firewall   open that port in firewalld or ufw (otherwise only a hint is printed)
  --no-start        install only; do not enable or start the services
  --yes             do not ask for confirmation
  --help
EOF
}

say()  { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf '\nERROR: %s\n' "$*" >&2; DONE=1; exit 1; }

DONE=0
STEP=""
STAGE=""
on_exit() {
    rc=$?
    [ -z "$STAGE" ] || rm -rf "$STAGE"
    if [ "$rc" -ne 0 ] && [ "$DONE" -eq 0 ]; then
        printf '\nERROR: installation stopped during: %s (the message above is the reason).\n' "$STEP" >&2
        printf 'It is safe to run install.sh again once that is fixed.\n' >&2
    fi
}
trap on_exit EXIT
trap 'exit 130' INT TERM

PORT_ARG="" OPEN_FW=0 START=1 YES=0
while [ $# -gt 0 ]; do
    case $1 in
        --port) [ $# -ge 2 ] || die "--port needs a number"; PORT_ARG=$2; shift ;;
        --port=*) PORT_ARG=${1#*=} ;;
        --open-firewall) OPEN_FW=1 ;;
        --no-start) START=0 ;;
        --yes|-y) YES=1 ;;
        --help|-h) usage; DONE=1; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
    shift
done
case $PORT_ARG in
    "") ;;
    *[!0-9]*|??????*) die "--port must be a number from 1 to 65535" ;;
    *) { [ "$PORT_ARG" -ge 1 ] && [ "$PORT_ARG" -le 65535 ]; } || die "--port must be a number from 1 to 65535" ;;
esac

SRC=$(cd "$(dirname "$0")" && pwd -P)

# ---------------------------------------------------------------- checks: nothing is changed here
STEP="checks"
[ "$(id -u)" -eq 0 ] || die "run this as root:  sudo ./install.sh"
[ "$SRC" != "$APP" ] || die "run install.sh from a downloaded copy of the source, not from $APP"
for f in srvmon/__main__.py srvmon/web.py srvmon/helper.py srvmon/collect.sh deploy/srvmon.service \
         deploy/srvmon-helper.service deploy/srvmonctl deploy/prepare-node.sh deploy/srvmon-node-action; do
    [ -f "$SRC/$f" ] || die "the source folder is incomplete: $f is missing. Download it again."
done
[ -d /run/systemd/system ] || die "this system was not started with systemd, which srvmon needs"

if command -v dnf >/dev/null 2>&1; then PKG="dnf install"; FAMILY=el
elif command -v apt-get >/dev/null 2>&1; then PKG="apt install"; FAMILY=debian
elif command -v yum >/dev/null 2>&1; then PKG="yum install"; FAMILY=el
else PKG=""; FAMILY=other; fi
MISSING=""
need() { # command, EL package, Debian package
    command -v "$1" >/dev/null 2>&1 && return 0
    if [ "$FAMILY" = debian ]; then MISSING="$MISSING $3"; else MISSING="$MISSING $2"; fi
}
[ -x /usr/bin/python3 ] || need /usr/bin/python3 python3 python3
need openssl openssl openssl
need ssh openssh-clients openssh-client
need ssh-keygen openssh-clients openssh-client
need runuser util-linux util-linux
need useradd shadow-utils passwd
if [ -n "$MISSING" ]; then
    MISSING=$(printf '%s\n' $MISSING | sort -u | tr '\n' ' ')
    die "these programs are missing: $MISSING
Install them, then run install.sh again:
    ${PKG:-(your package manager)} $MISSING"
fi
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 6))' ||
    die "/usr/bin/python3 is $(/usr/bin/python3 -V 2>&1); srvmon needs 3.6 or later"
/usr/bin/python3 -c 'import ctypes, sqlite3, ssl' ||
    die "/usr/bin/python3 lacks a standard module (see the message above). Reinstall the python3 package."

if [ -f /etc/pam.d/password-auth ]; then PAM_SRC=srvmon.pam.el
elif [ -f /etc/pam.d/common-auth ] && grep -q '^@include' /etc/pam.d/login 2>/dev/null; then PAM_SRC=srvmon.pam.debian
elif [ -f /etc/pam.d/srvmon ]; then PAM_SRC=""
else die "cannot tell which PAM (Linux login) rules this system uses: neither password-auth (RHEL family)
nor common-auth (Debian family) was found in /etc/pam.d. Write /etc/pam.d/srvmon yourself, then run again."
fi

# Reads "PORT LISTEN TLS_CERT TLS_KEY DATA_DIR" of an existing conf with the new code.
conf_values() {
    (cd "$SRC" && PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -s -c '
import sys
from srvmon import config
try:
    c = config.load(sys.argv[1])
except config.ConfigError as e:
    sys.exit("%s" % e)
print(c.port, c.listen, c.tls_cert, c.tls_key, c.data_dir)' "$1")
}
PORT=${PORT_ARG:-8443}
LISTEN=0.0.0.0
if [ -f "$CONF" ]; then
    MODE=upgrade
    values=$(conf_values "$CONF") || die "the existing $CONF has an error (above). Correct it, then run again."
    # shellcheck disable=SC2086
    set -- $values
    if [ -n "$PORT_ARG" ] && [ "$PORT_ARG" != "$1" ]; then
        die "$CONF already exists and says port $1. install.sh does not edit it:
change the port there, then run install.sh without --port."
    fi
    PORT=$1 LISTEN=$2
    [ "$5" = "$DATA" ] || warn "data_dir is $5: also add it to ReadWritePaths (systemctl edit srvmon)"
else
    MODE="new installation"
fi

unit_active() { systemctl is-active --quiet "$1" 2>/dev/null; }
# A running srvmon already holds its own port. Anything else there stops the installation.
OWN_PORT=0
if unit_active srvmon.service && /usr/bin/python3 - "$(id -u "$USERNAME")" "$PORT" <<'EOF'
import sys
uid, port = sys.argv[1], int(sys.argv[2])
for table in ("tcp", "tcp6"):
    try:
        lines = open("/proc/net/" + table).read().splitlines()[1:]
    except OSError:
        continue
    for line in lines:
        f = line.split()    # 1 = local address, 3 = state (0A = listening), 7 = owner
        if f[3] == "0A" and f[7] == uid and int(f[1].rsplit(":", 1)[1], 16) == port:
            sys.exit(0)
sys.exit(1)
EOF
then OWN_PORT=1; fi
if [ "$OWN_PORT" -eq 0 ]; then
    reason=$(/usr/bin/python3 - "$LISTEN" "$PORT" <<'EOF'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    info = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM, 0, socket.AI_PASSIVE)[0]
    s = socket.socket(info[0], socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(info[4])
    s.listen(1)
except OSError as e:
    print(e.strerror or e)
EOF
)
    [ -z "$reason" ] || die "port $PORT on $LISTEN cannot be used: $reason.
See what uses it with:  ss -ltnp 'sport = :$PORT'
Choose another one:     sudo ./install.sh --port 9443
Nothing was changed."
fi

SYSTEMD_VER=$(systemctl --version | sed -n '1s/^systemd \([0-9][0-9]*\).*/\1/p')
if [ "$PORT" -lt 1024 ] && [ "${SYSTEMD_VER:-0}" -lt 229 ]; then
    die "port $PORT is below 1024, which needs systemd 229 or later (here: ${SYSTEMD_VER:-unknown}).
Use a port of 1024 or above, e.g. --port 8443."
fi

say "srvmon will be installed ($MODE):"
say "  program        $APP"
say "  configuration  $CONF"
say "  data           $DATA"
say "  web address    https port $PORT"
say "  services       srvmon, srvmon-helper"
if [ "$YES" -eq 0 ]; then
    [ -t 0 ] || die "no terminal to ask on. Add --yes to continue without a question. Nothing was changed."
    printf 'Continue? [y/N] '
    read -r answer || answer=""
    case $answer in y|Y|yes|YES) ;; *) say "Nothing was changed."; DONE=1; exit 1 ;; esac
fi

# ---------------------------------------------------------------- user
STEP="creating the user $USERNAME"; step "$STEP"
NOLOGIN=/usr/sbin/nologin
[ -x "$NOLOGIN" ] || NOLOGIN=/sbin/nologin
if id "$USERNAME" >/dev/null 2>&1; then
    uid=$(id -u "$USERNAME")
    [ "$uid" -ne 0 ] || die "the user $USERNAME exists with uid 0"
    # A person's account of that name must not silently get the service's rights.
    [ -d "$DATA" ] || [ "$uid" -lt 1000 ] ||
        die "a normal account named $USERNAME (uid $uid) already exists. srvmon needs that name for its service."
    say "exists already"
else
    getent group "$USERNAME" >/dev/null || groupadd -r "$USERNAME"
    useradd -r -g "$USERNAME" -d "$DATA" -M -s "$NOLOGIN" -c "srvmon service" "$USERNAME"
fi
as_service() { runuser -u "$USERNAME" -- "$@"; }

# ---------------------------------------------------------------- program
STEP="copying the program to $APP"; step "$STEP"
STAGE=$(mktemp -d "$APP.new.XXXXXX")
for item in srvmon static deploy docs install.sh uninstall.sh README.md README.en.md LICENSE VERSION; do
    [ -e "$SRC/$item" ] || continue
    cp -R "$SRC/$item" "$STAGE/"
done
find "$STAGE" -name __pycache__ -type d -prune -exec rm -rf {} +
chown -R root:root "$STAGE"
find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f -exec chmod 644 {} +
chmod 755 "$STAGE/install.sh" "$STAGE/deploy/srvmonctl" "$STAGE/deploy/prepare-node.sh" "$STAGE/deploy/srvmon-node-action"
[ ! -f "$STAGE/uninstall.sh" ] || chmod 755 "$STAGE/uninstall.sh"
/usr/bin/python3 -m compileall -q "$STAGE/srvmon" || die "the program does not compile with this Python (see above). The installed version was not touched."
OLD=""
if [ -e "$APP" ]; then
    OLD=$APP.old.$$
    mv "$APP" "$OLD"
fi
mv "$STAGE" "$APP"
STAGE=""
[ -z "$OLD" ] || rm -rf "$OLD"
install -o root -g root -m 755 "$APP/deploy/srvmonctl" "$CTL"

# ---------------------------------------------------------------- configuration, certificate, key
STEP="configuration"; step "$STEP"
install -d -o root -g "$USERNAME" -m 750 "$ETC" "$ETC/tls"
if [ -f "$CONF" ]; then
    say "keeping the existing $CONF"
else
    tmp=$(mktemp "$ETC/.srvmon.conf.XXXXXX")
    sed "s/^port = .*/port = $PORT/" "$APP/deploy/srvmon.conf.example" > "$tmp"
    chown "root:$USERNAME" "$tmp"
    chmod 640 "$tmp"
    mv "$tmp" "$CONF"
    say "created $CONF"
fi
chown "root:$USERNAME" "$CONF"
chmod 640 "$CONF"
values=$(conf_values "$CONF") || die "$CONF has an error (above)"
# shellcheck disable=SC2086
set -- $values
CERT=$3 KEY=$4

STEP="data folder and SSH key"; step "$STEP"
install -d -o "$USERNAME" -g "$USERNAME" -m 700 "$DATA"
# Done as the service user: root does not write into a folder another user controls.
as_service sh -c '
    set -eu; umask 077; cd "$1"
    mkdir -p .ssh; chmod 700 .ssh
    [ -f .ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -C srvmon -f .ssh/id_ed25519
    [ -f .ssh/known_hosts ] || : > .ssh/known_hosts' sh "$DATA"
say "public key: $DATA/.ssh/id_ed25519.pub"

STEP="HTTPS certificate"; step "$STEP"
if [ -f "$CERT" ] && [ -f "$KEY" ]; then
    say "keeping the existing certificate $CERT"
elif [ -e "$CERT" ] || [ -e "$KEY" ]; then
    die "only one of $CERT and $KEY exists. Put the missing one back, or remove the other to get a new pair."
else
    HOST=$(hostname 2>/dev/null || uname -n)
    FQDN=$(hostname -f 2>/dev/null || true)
    tmp=$(mktemp -d "$ETC/tls/.new.XXXXXX")
    {
        # A configuration file instead of -addext: OpenSSL before 1.1.1 has no -addext.
        printf '[req]\nprompt = no\ndistinguished_name = dn\nx509_extensions = ext\n'
        printf '[dn]\nCN = %.64s\n' "$HOST"
        printf '[ext]\nbasicConstraints = critical, CA:FALSE\nkeyUsage = critical, digitalSignature, keyEncipherment\n'
        printf 'extendedKeyUsage = serverAuth\nsubjectAltName = @san\n[san]\n'
        { printf '%s\n' "$HOST" "$FQDN" localhost; } | grep -E '^[A-Za-z0-9.-]+$' | sort -u | awk '{print "DNS." NR " = " $0}'
        { printf '127.0.0.1\n'; hostname -I 2>/dev/null | tr ' ' '\n'; } | grep -E '^[0-9a-fA-F.:]+$' | sort -u | awk '{print "IP." NR " = " $0}'
    } > "$tmp/req.cnf"
    (umask 077; openssl req -new -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
        -config "$tmp/req.cnf" -keyout "$tmp/key.pem" -out "$tmp/cert.pem" 2> "$tmp/log") || {
        cat "$tmp/log" >&2; rm -rf "$tmp"; die "openssl could not create the certificate"; }
    chown "root:$USERNAME" "$tmp/key.pem" "$tmp/cert.pem"
    chmod 640 "$tmp/key.pem"
    chmod 644 "$tmp/cert.pem"
    mv "$tmp/key.pem" "$KEY"
    mv "$tmp/cert.pem" "$CERT"
    rm -rf "$tmp"
    say "created a self-signed certificate for $HOST (10 years)"
fi

STEP="file for adding sub nodes"; step "$STEP"
"$CTL" bundle

# ---------------------------------------------------------------- login rules and services
STEP="login rules (PAM) and services"; step "$STEP"
if [ -f /etc/pam.d/srvmon ]; then
    say "keeping the existing /etc/pam.d/srvmon"
else
    install -o root -g root -m 644 "$APP/deploy/$PAM_SRC" /etc/pam.d/srvmon
fi
for unit in srvmon.service srvmon-helper.service; do
    install -o root -g root -m 644 "$APP/deploy/$unit" "$UNITS/$unit"
done
DROPIN=$UNITS/srvmon.service.d/port.conf
if [ "$PORT" -lt 1024 ]; then
    mkdir -p "$UNITS/srvmon.service.d"
    printf '# Written by install.sh: port %s is below 1024.\n[Service]\nCapabilityBoundingSet=CAP_NET_BIND_SERVICE\nAmbientCapabilities=CAP_NET_BIND_SERVICE\n' "$PORT" > "$DROPIN"
    chmod 644 "$DROPIN"
else
    rm -f "$DROPIN"
    rmdir "$UNITS/srvmon.service.d" 2>/dev/null || true
fi
if command -v restorecon >/dev/null 2>&1; then
    restorecon -R "$APP" "$ETC" "$DATA" "$CTL" /etc/pam.d/srvmon "$UNITS/srvmon.service" "$UNITS/srvmon-helper.service" 2>/dev/null || true
fi
systemctl daemon-reload

# ---------------------------------------------------------------- firewall
FW=""
if command -v firewall-cmd >/dev/null 2>&1 && unit_active firewalld.service; then FW=firewalld
elif command -v ufw >/dev/null 2>&1 && LC_ALL=C ufw status 2>/dev/null | grep -q '^Status: active'; then FW=ufw; fi
if [ "$OPEN_FW" -eq 1 ]; then
    STEP="firewall"; step "$STEP"
    case $FW in
        firewalld) firewall-cmd --quiet --add-port="$PORT/tcp"
                   firewall-cmd --quiet --permanent --add-port="$PORT/tcp"
                   say "firewalld: opened $PORT/tcp" ;;
        ufw) ufw allow "$PORT/tcp" ;;
        *) warn "neither firewalld nor ufw is active; nothing was opened" ;;
    esac
fi

# ---------------------------------------------------------------- start and check
show_logs() {
    printf '\n--- last log lines ---\n' >&2
    journalctl -u srvmon-helper -u srvmon -n 25 --no-pager >&2 2>/dev/null || true
}
if [ "$START" -eq 1 ]; then
    STEP="starting the services"; step "$STEP"
    systemctl enable srvmon-helper.service srvmon.service
    systemctl restart srvmon-helper.service || { show_logs; die "srvmon-helper did not start"; }
    systemctl restart srvmon.service || { show_logs; die "srvmon did not start"; }
    if ! /usr/bin/python3 - "$LISTEN" "$PORT" <<'EOF'
import os, ssl, stat, sys, time, urllib.error, urllib.request
host, port = sys.argv[1], sys.argv[2]
host = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(host, host)
if ":" in host:
    host = "[%s]" % host
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
problem = ""
end = time.time() + 30
while time.time() < end:
    time.sleep(0.5)
    try:
        if not stat.S_ISSOCK(os.stat("/run/srvmon/helper.sock").st_mode):
            raise OSError("helper socket is missing")
        opener.open("https://%s:%s/" % (host, port), timeout=5).read(1)
        try:
            opener.open("https://%s:%s/api/me" % (host, port), timeout=5)
            problem = "/api/me answered without a login"
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit(0)
            problem = "/api/me answered %d instead of 401" % e.code
    except Exception as e:
        problem = str(e)
print("health check failed: " + problem, file=sys.stderr)
sys.exit(1)
EOF
    then
        show_logs
        die "the services were installed but do not answer correctly (reason above)"
    fi
    say "both services are running and answer correctly"
fi

DONE=1
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
say ""
say "Installation finished."
if [ "$START" -eq 1 ]; then
    say "  Open            https://${IP:-$(hostname)}:$PORT/"
    say "                  (the browser warns about the self-signed certificate; see README)"
    say "  Log in with     a Linux account of this machine"
else
    say "  Start it with   systemctl enable --now srvmon-helper srvmon"
fi
say "  Add a sub node  sudo $CTL add-node NAME ADDRESS"
if [ -n "$FW" ] && [ "$OPEN_FW" -eq 0 ]; then
    say ""
    say "The firewall ($FW) is active. If other computers cannot open the page, run:"
    if [ "$FW" = ufw ]; then say "    sudo ufw allow $PORT/tcp"
    else say "    sudo firewall-cmd --permanent --add-port=$PORT/tcp && sudo firewall-cmd --reload"; fi
fi
