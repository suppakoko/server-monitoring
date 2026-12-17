#!/bin/sh
# Prepares a sub node for srvmon. Run as root ON THE SUB NODE.
# On the main node, "srvmonctl bundle" writes a ready-made copy (node-setup.sh) that already
# contains the main node's public key and the srvmon-node-action program.
set -eu
umask 022
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH

USERNAME=srvmon
NODE_HOME=/var/lib/srvmon-node
ACTION=/usr/local/sbin/srvmon-node-action
SUDOERS=/etc/sudoers.d/srvmon
PUBKEY=""
embedded_action() { return 1; }
#@@BUNDLE@@

usage() {
    cat <<'EOF'
Usage: sudo sh node-setup.sh [options]                     (copy made by srvmonctl bundle)
       sudo sh prepare-node.sh [options] 'ssh-ed25519 AAAA... srvmon'
  --monitor-only    reading only: no right to shut down, reboot or stop processes
  --from ADDRESS    accept the key only from this address (the main node's IP); commas allowed
  --remove          undo everything this script did
EOF
}
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

MONITOR_ONLY=0 REMOVE=0 FROM=""
while [ $# -gt 0 ]; do
    case $1 in
        --monitor-only) MONITOR_ONLY=1 ;;
        --from) [ $# -ge 2 ] || die "--from needs an address"; FROM=$2; shift ;;
        --from=*) FROM=${1#*=} ;;
        --remove) REMOVE=1 ;;
        --help|-h) usage; exit 0 ;;
        -*) usage >&2; die "unknown option: $1" ;;
        *) PUBKEY="$*"; break ;;
    esac
    shift
done

[ "$(id -u)" -eq 0 ] || die "run this as root (sudo)"
[ ! -e /etc/srvmon/srvmon.conf ] || die "this machine is a srvmon main node; this script is for sub nodes only"

home_of() { getent passwd "$1" | cut -d: -f6; }

if [ "$REMOVE" -eq 1 ]; then
    rm -f "$SUDOERS" "$ACTION"
    if id "$USERNAME" >/dev/null 2>&1; then
        [ "$(home_of "$USERNAME")" = "$NODE_HOME" ] || die "the user $USERNAME was not created by this script; it was left alone"
        rm -f "$NODE_HOME/.ssh/authorized_keys"
        pkill -KILL -u "$USERNAME" 2>/dev/null || true
        # The kernel may need a moment before the user counts as logged out.
        n=0
        until userdel "$USERNAME" 2>/dev/null; do
            n=$((n + 1)); [ "$n" -lt 10 ] || { userdel "$USERNAME"; die "could not delete the user $USERNAME"; }
            sleep 1
        done
        if getent group "$USERNAME" >/dev/null; then groupdel "$USERNAME" || true; fi
    fi
    rm -rf "$NODE_HOME"
    echo "Removed: user $USERNAME, its SSH key, the sudo rule and $ACTION."
    exit 0
fi

# ---------------------------------------------------------------- checks: nothing is changed here
printf '%s\n' "$PUBKEY" | grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$' ||
    die "a public key of the main node is needed. Print it there with: srvmonctl pubkey"
case $FROM in *[!A-Za-z0-9.:,/*?_-]*) die "--from contains characters that are not allowed" ;; esac
command -v sshd >/dev/null 2>&1 || die "the SSH server is missing. Install the package openssh-server."
command -v awk >/dev/null 2>&1 || die "awk is missing. Install the package gawk."

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
trap 'exit 130' INT TERM
if [ "$MONITOR_ONLY" -eq 0 ]; then
    command -v sudo >/dev/null 2>&1 && command -v visudo >/dev/null 2>&1 ||
        die "sudo is missing. Install the package sudo, or use --monitor-only (no power control)."
    if ! embedded_action > "$TMP/action"; then
        sibling=$(dirname "$0")/srvmon-node-action
        [ -f "$sibling" ] || die "srvmon-node-action was not found next to this script. Use the file made by: srvmonctl bundle"
        cat "$sibling" > "$TMP/action"
    fi
    sh -n "$TMP/action" || die "srvmon-node-action is damaged; copy the file again"
    cat > "$TMP/sudoers" <<EOF
# Written by srvmon prepare-node.sh: this one command and nothing else.
Defaults:$USERNAME !requiretty
$USERNAME ALL=(root) NOPASSWD: $ACTION
EOF
    visudo -cqf "$TMP/sudoers" || die "visudo rejected the sudo rule; nothing was changed"
fi

# ---------------------------------------------------------------- changes
if id "$USERNAME" >/dev/null 2>&1; then
    [ "$(home_of "$USERNAME")" = "$NODE_HOME" ] ||
        die "a user named $USERNAME already exists and was not created by this script; nothing was changed"
else
    getent group "$USERNAME" >/dev/null || groupadd -r "$USERNAME"
    # Not below /home: clusters often mount /home from another server.
    useradd -r -g "$USERNAME" -d "$NODE_HOME" -M -s /bin/sh -c "srvmon monitoring" "$USERNAME"
fi
# "*" = no password can match, but sshd does not treat the account as locked.
usermod -p '*' "$USERNAME"

# Owned by root and only readable for the user, so the key cannot be changed from that account.
install -d -o root -g "$USERNAME" -m 750 "$NODE_HOME" "$NODE_HOME/.ssh"
opts="no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,no-user-rc"
[ -z "$FROM" ] || opts="from=\"$FROM\",$opts"
printf '%s %s\n' "$opts" "$PUBKEY" > "$TMP/keys"
install -o root -g "$USERNAME" -m 640 "$TMP/keys" "$NODE_HOME/.ssh/authorized_keys"
if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled; then
    if command -v semanage >/dev/null 2>&1; then
        semanage fcontext -a -t ssh_home_t "$NODE_HOME/\.ssh(/.*)?" 2>/dev/null || true
    fi
    chcon -R -t ssh_home_t "$NODE_HOME/.ssh" || echo "WARNING: could not set the SELinux label on $NODE_HOME/.ssh" >&2
fi

if [ "$MONITOR_ONLY" -eq 0 ]; then
    install -o root -g root -m 755 "$TMP/action" "$ACTION"
    install -o root -g root -m 440 "$TMP/sudoers" "$SUDOERS"
    if ! visudo -cq; then
        rm -f "$SUDOERS"
        die "the sudo configuration of this machine has an error (run visudo -c). The srvmon rule was taken out again."
    fi
else
    rm -f "$SUDOERS" "$ACTION"
fi

# ---------------------------------------------------------------- hints
conf=$(sshd -T 2>/dev/null || true)
if printf '%s\n' "$conf" | grep -Eqi '^(allowusers|allowgroups|denyusers|denygroups) '; then
    echo "NOTE: sshd on this machine limits who may log in (AllowUsers/AllowGroups/Deny...). Make sure $USERNAME is allowed."
fi
if printf '%s\n' "$conf" | grep -qi '^pubkeyauthentication no'; then
    echo "WARNING: sshd on this machine refuses public keys (PubkeyAuthentication no); srvmon cannot connect." >&2
fi
if [ "$MONITOR_ONLY" -eq 1 ]; then
    echo "This node is ready (reading only, no power control)."
else
    echo "This node is ready (monitoring, shutdown, reboot, stopping processes)."
fi
echo "Compare these host key fingerprints with what srvmonctl add-node shows on the main node:"
for key in /etc/ssh/ssh_host_*_key.pub; do
    [ ! -f "$key" ] || ssh-keygen -lf "$key"
done
