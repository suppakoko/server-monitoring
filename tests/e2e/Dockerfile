# One image for both roles: main node (systemd as PID 1) and sub node (sshd as PID 1).
ARG BASE=rockylinux:9
FROM ${BASE}
RUN set -e; \
    if command -v dnf >/dev/null; then \
        dnf -y -q install systemd python3 openssl openssh-server openssh-clients sudo gawk \
            procps-ng iproute hostname util-linux passwd shadow-utils findutils diffutils iputils; \
        dnf clean all; \
        [ -x /usr/bin/python3 ]; \
    else \
        export DEBIAN_FRONTEND=noninteractive; \
        apt-get update -q; \
        apt-get install -y -q --no-install-recommends systemd systemd-sysv dbus python3 openssl \
            openssh-server openssh-client sudo gawk procps iproute2 iputils-ping hostname util-linux passwd; \
        rm -rf /var/lib/apt/lists/*; \
    fi; \
    mkdir -p /run/sshd; \
    rm -f /etc/ssh/ssh_host_*; \
# Only what srvmon needs is started; nothing that touches kernel settings or devices of the host.
    for u in systemd-sysctl systemd-modules-load systemd-udevd systemd-udev-trigger systemd-udev-settle \
             systemd-hwdb-update systemd-binfmt systemd-random-seed systemd-remount-fs systemd-firstboot \
             systemd-logind getty@tty1 console-getty ssh sshd dnf-makecache e2scrub_reap systemd-resolved \
             systemd-networkd systemd-timesyncd; do \
        ln -sf /dev/null /etc/systemd/system/$u.service; \
    done; \
    for u in systemd-udevd-control.socket systemd-udevd-kernel.socket sys-kernel-config.mount \
             sys-kernel-debug.mount sys-kernel-tracing.mount sys-fs-fuse-connections.mount dev-hugepages.mount \
             dev-mqueue.mount proc-sys-fs-binfmt_misc.automount dnf-makecache.timer apt-daily.timer \
             apt-daily-upgrade.timer; do \
        ln -sf /dev/null /etc/systemd/system/$u; \
    done; \
    ln -sf /usr/lib/systemd/system/multi-user.target /etc/systemd/system/default.target
COPY start-node.sh /
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
