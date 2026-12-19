#!/bin/sh
# Sub node: sshd only. Every command that could power a machine off is replaced by a recorder
# before anything else runs, and /run/systemd/system does not exist here.
set -e
for c in systemctl systemd-run shutdown poweroff reboot halt init telinit; do
    for d in /usr/bin /usr/sbin; do
        rm -f "$d/$c"
        printf '#!/bin/sh\necho "%s $*" >> /var/log/power.calls\n' "$c" > "$d/$c"
        chmod 755 "$d/$c"
    done
done
: > /var/log/power.calls
mkdir -p /run/sshd
ssh-keygen -A
rm -f /run/nologin
exec /usr/sbin/sshd -D -e -p "${SSHD_PORT:-22}"
