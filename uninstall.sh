#!/bin/sh
# Removes srvmon from the main node. Configuration and data stay unless --purge is given.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
PURGE=0 YES=0
for arg in "$@"; do
    case $arg in
        --purge) PURGE=1 ;;
        --yes|-y) YES=1 ;;
        *) printf 'Usage: sudo ./uninstall.sh [--purge] [--yes]\n  --purge  also delete /etc/srvmon (settings, certificate), /var/lib/srvmon (history, SSH key), phone codes and the user srvmon\n'
           case $arg in --help|-h) exit 0 ;; *) exit 2 ;; esac ;;
    esac
done
[ "$(id -u)" -eq 0 ] || { echo "ERROR: run this as root:  sudo ./uninstall.sh" >&2; exit 1; }

echo "This removes the srvmon services and program from this machine."
if [ "$PURGE" -eq 1 ]; then
    echo "--purge: settings, certificate, SSH key, history and audit log are deleted too. This cannot be undone."
fi
if [ "$YES" -eq 0 ]; then
    [ -t 0 ] || { echo "ERROR: no terminal to ask on; add --yes" >&2; exit 1; }
    printf 'Continue? [y/N] '
    read -r answer || answer=""
    case $answer in y|Y|yes|YES) ;; *) echo "Nothing was changed."; exit 1 ;; esac
fi

PORT=$(sed -n 's/^[[:space:]]*port[[:space:]]*[=:][[:space:]]*\([0-9]*\).*/\1/p' /etc/srvmon/srvmon.conf 2>/dev/null | head -n 1)
for unit in srvmon-smart.timer srvmon-smart.service srvmon.service srvmon-helper.service; do
    if [ -f "/etc/systemd/system/$unit" ]; then
        systemctl disable --now "$unit" || { echo "ERROR: could not stop $unit; nothing was deleted" >&2; exit 1; }
    fi
done
rm -f /etc/systemd/system/srvmon.service /etc/systemd/system/srvmon-helper.service \
    /etc/systemd/system/srvmon-smart.service /etc/systemd/system/srvmon-smart.timer
rm -rf /etc/systemd/system/srvmon.service.d /etc/systemd/system/srvmon-helper.service.d
systemctl daemon-reload
systemctl reset-failed srvmon.service srvmon-helper.service 2>/dev/null || true
rm -f /etc/pam.d/srvmon /usr/local/bin/srvmonctl
rm -rf /opt/srvmon /run/srvmon-smart

if [ "$PURGE" -eq 1 ]; then
    rm -rf /etc/srvmon /var/lib/srvmon /var/lib/srvmon-helper
    if id srvmon >/dev/null 2>&1; then userdel srvmon; fi
    if getent group srvmon >/dev/null; then groupdel srvmon; fi
    echo "Removed, including settings and data."
else
    echo "Removed. Kept: /etc/srvmon (settings), /var/lib/srvmon (history, SSH key) and the user srvmon."
fi
echo "Not touched:"
echo "  - sub nodes: run there   sudo sh ./node-setup.sh --remove"
if [ -d /var/backups/srvmon ]; then
    echo "  - backups: /var/backups/srvmon holds secrets; delete it yourself if you no longer need them"
fi
echo "  - firewall: if you opened port ${PORT:-8443}/tcp, close it yourself"
