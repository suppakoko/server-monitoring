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
  --lang ko|en      language of the messages (default: from the locale)
EOF
}
case ${LC_ALL:-${LC_MESSAGES:-${LANG:-}}} in ko*) KO=1 ;; *) KO=0 ;; esac
t() { if [ "$KO" -eq 1 ]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi; }      # t ENGLISH KOREAN
# Exit status 3: refused or failed here, with the reason printed. 1 is then left to sudo itself.
die() { printf '%s: %s\n' "$(t ERROR 오류)" "$(t "$1" "$2")" >&2; exit 3; }

TMP=""
on_exit() {
    rc=$?
    [ -z "$TMP" ] || rm -rf "$TMP"
    case $rc in 0|3|130) ;; *) t "ERROR: stopped by the problem above" "오류: 바로 위의 문제 때문에 멈췄습니다" >&2; exit 3 ;; esac
}
trap on_exit EXIT
trap 'exit 130' INT TERM

MONITOR_ONLY=0 REMOVE=0 FROM="" SHOW_KEYS=1
while [ $# -gt 0 ]; do
    case $1 in
        --monitor-only) MONITOR_ONLY=1 ;;
        --from) [ $# -ge 2 ] || die "--from needs an address" "--from 뒤에 주소를 쓰세요"; FROM=$2; shift ;;
        --from=*) FROM=${1#*=} ;;
        --remove) REMOVE=1 ;;
        --no-fingerprints) SHOW_KEYS=0 ;;       # used by "srvmonctl add-node", which compared them already
        --lang) case ${2:-} in ko) KO=1 ;; en) KO=0 ;; *) die "--lang needs ko or en" "--lang 뒤에는 ko 나 en 을 쓰세요" ;; esac; shift ;;
        --help|-h) usage; exit 0 ;;
        -*) usage >&2; die "unknown option: $1" "모르는 옵션입니다: $1" ;;
        *) PUBKEY="$*"; break ;;
    esac
    shift
done

[ "$(id -u)" -eq 0 ] || die "run this as root (sudo)" "관리자 권한이 필요합니다. 앞에 sudo를 붙여 실행하세요"
[ ! -e /etc/srvmon/srvmon.conf ] || die "this machine is a srvmon main node; this script is for sub nodes only" \
        "이 컴퓨터는 srvmon 메인 서버입니다. 이 파일은 연결할 다른 서버에서 실행하세요"

home_of() { getent passwd "$1" | cut -d: -f6; }

if [ "$REMOVE" -eq 1 ]; then
    rm -f "$SUDOERS" "$ACTION"
    if id "$USERNAME" >/dev/null 2>&1; then
        [ "$(home_of "$USERNAME")" = "$NODE_HOME" ] || die "the user $USERNAME was not created by this script; it was left alone" \
        "$USERNAME 계정은 이 프로그램이 만든 것이 아니어서 그대로 두었습니다"
        rm -f "$NODE_HOME/.ssh/authorized_keys"
        pkill -KILL -u "$USERNAME" 2>/dev/null || true
        # The kernel may need a moment before the user counts as logged out.
        n=0
        until userdel "$USERNAME" 2>/dev/null; do
            n=$((n + 1)); [ "$n" -lt 10 ] || { userdel "$USERNAME"; die "could not delete the user $USERNAME" "$USERNAME 계정을 지우지 못했습니다"; }
            sleep 1
        done
        if getent group "$USERNAME" >/dev/null; then groupdel "$USERNAME" || true; fi
    fi
    rm -rf "$NODE_HOME"
    t "Removed: user $USERNAME, its SSH key, the sudo rule and $ACTION." \
      "모두 지웠습니다: $USERNAME 계정, 접속용 열쇠, sudo 규칙, $ACTION"
    exit 0
fi

# ---------------------------------------------------------------- checks: nothing is changed here
printf '%s\n' "$PUBKEY" | grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$' ||
    die "a public key of the main node is needed. Print it there with: srvmonctl pubkey" \
        "메인 서버의 공개키가 필요합니다. 메인 서버에서 보기: sudo /usr/local/bin/srvmonctl pubkey"
case $FROM in *[!A-Za-z0-9.:,/*?_-]*) die "--from contains characters that are not allowed" \
        "--from 주소에 쓸 수 없는 글자가 있습니다" ;; esac
command -v sshd >/dev/null 2>&1 || die "the SSH server is missing. Install the package openssh-server." \
        "SSH 서버(원격 접속을 받는 프로그램)가 없습니다. openssh-server 를 설치하세요"
command -v awk >/dev/null 2>&1 || die "awk is missing. Install the package gawk." \
        "awk 프로그램이 없습니다. gawk 를 설치하세요"

TMP=$(mktemp -d)
if [ "$MONITOR_ONLY" -eq 0 ]; then
    command -v sudo >/dev/null 2>&1 && command -v visudo >/dev/null 2>&1 ||
        die "sudo is missing. Install the package sudo, or use --monitor-only (no power control)." \
        "sudo 프로그램이 없습니다. sudo를 설치하거나, 보기만 하려면 --monitor-only 를 붙이세요"
    if ! embedded_action > "$TMP/action"; then
        sibling=$(dirname "$0")/srvmon-node-action
        [ -f "$sibling" ] || die "srvmon-node-action was not found next to this script. Use the file made by: srvmonctl bundle" \
        "srvmon-node-action 파일이 없습니다. 메인 서버의 srvmonctl bundle 로 만든 파일을 쓰세요"
        cat "$sibling" > "$TMP/action"
    fi
    sh -n "$TMP/action" || die "srvmon-node-action is damaged; copy the file again" \
        "파일이 깨졌습니다. 다시 복사하세요"
    cat > "$TMP/sudoers" <<EOF
# Written by srvmon prepare-node.sh: this one command and nothing else.
Defaults:$USERNAME !requiretty
$USERNAME ALL=(root) NOPASSWD: $ACTION
EOF
    visudo -cqf "$TMP/sudoers" || die "visudo rejected the sudo rule; nothing was changed" \
        "sudo 규칙 검사에서 문제가 나왔습니다. 바뀐 것은 없습니다"
fi

# ---------------------------------------------------------------- changes
if id "$USERNAME" >/dev/null 2>&1; then
    [ "$(home_of "$USERNAME")" = "$NODE_HOME" ] ||
        die "a user named $USERNAME already exists and was not created by this script; nothing was changed" \
        "$USERNAME 이라는 다른 계정이 이미 있습니다. 바뀐 것은 없습니다"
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
    chcon -R -t ssh_home_t "$NODE_HOME/.ssh" ||
        t "WARNING: could not set the SELinux label on $NODE_HOME/.ssh" \
          "주의: SELinux(추가 보안 기능) 표시를 $NODE_HOME/.ssh 에 붙이지 못해 접속이 막힐 수 있습니다" >&2
fi

if [ "$MONITOR_ONLY" -eq 0 ]; then
    install -o root -g root -m 755 "$TMP/action" "$ACTION"
    install -o root -g root -m 440 "$TMP/sudoers" "$SUDOERS"
    if ! visudo -cq; then
        rm -f "$SUDOERS"
        die "the sudo configuration of this machine has an error (run visudo -c). The srvmon rule was taken out again." \
        "이 서버의 sudo 설정에 원래 오류가 있습니다(sudo visudo -c 로 확인). srvmon 규칙은 다시 뺐습니다"
    fi
else
    rm -f "$SUDOERS" "$ACTION"
fi

# ---------------------------------------------------------------- hints
conf=$(sshd -T 2>/dev/null || true)
if printf '%s\n' "$conf" | grep -Eqi '^(allowusers|allowgroups|denyusers|denygroups) '; then
    t "NOTE: sshd on this machine limits who may log in (AllowUsers/AllowGroups/Deny...). Make sure $USERNAME is allowed." \
      "참고: 이 서버는 원격 접속(SSH)할 수 있는 계정을 제한합니다. /etc/ssh/sshd_config 의 AllowUsers 나 AllowGroups 에 $USERNAME 도 넣으세요."
fi
if printf '%s\n' "$conf" | grep -qi '^pubkeyauthentication no'; then
    t "WARNING: sshd on this machine refuses public keys (PubkeyAuthentication no); srvmon cannot connect." \
      "주의: 이 서버의 SSH 설정이 열쇠 접속을 막고 있어(PubkeyAuthentication no) srvmon이 접속할 수 없습니다." >&2
fi
if [ "$MONITOR_ONLY" -eq 1 ]; then
    t "This node is ready (reading only, no power control)." "이 서버의 준비가 끝났습니다 (상태 보기만 허용)."
else
    t "This node is ready (monitoring, shutdown, reboot, stopping processes)." \
      "이 서버의 준비가 끝났습니다 (상태 보기, 종료, 재시작, 프로그램 끝내기 허용)."
fi
[ "$SHOW_KEYS" -eq 1 ] || exit 0
t "Compare these host key fingerprints with what srvmonctl add-node shows on the main node:" \
  "아래 지문(이 서버의 고유 번호)이 메인 서버의 srvmonctl add-node 화면에 나온 값과 같은지 비교하세요:"
for key in /etc/ssh/ssh_host_*_key.pub; do
    [ ! -f "$key" ] || ssh-keygen -lf "$key"
done
