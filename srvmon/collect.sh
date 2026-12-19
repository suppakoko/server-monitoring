#!/bin/sh
# srvmon collector. Read-only, no root, no temp files. Runs locally and as `ssh node sh -s`.
# Output format: docs/ARCHITECTURE.md. Slow commands run concurrently, each behind a timeout,
# and their pipes are read with a deadline: a process stuck in the kernel (dead NFS, hung GPU
# driver) cannot be killed, so it must never be waited for.

LC_ALL=C
PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:${PATH:-}
export LC_ALL PATH

if command -v timeout >/dev/null 2>&1; then
    limit() { timeout -k 1 "$@"; }
else
    limit() { shift; "$@"; }
fi

# Pass stdin through until EOF or until 5 s after the start (at least 1 s).
drain() {
    left=$((T0 + 5 - $(date +%s)))
    [ "$left" -ge 1 ] || left=1
    limit "$left" cat
}

meta() {
    read -r up _ </proc/uptime
    os=
    if [ -r /etc/os-release ]; then
        os=$(. /etc/os-release; printf '%s' "${PRETTY_NAME:-}")
    elif [ -r /etc/redhat-release ]; then
        read -r os </etc/redhat-release
    fi
    echo "host=$(uname -n)"
    echo "kernel=$(uname -r)"
    echo "os=$os"
    echo "boot_id=$(cat /proc/sys/kernel/random/boot_id)"
    echo "uptime=$up"
    echo "ncpu=$(grep -c '^cpu[0-9]' /proc/stat)"
    echo "cpu_model=$(awk -F: '/^(model name|Model|cpu)[ \t]*:/ {sub(/^[ \t]+/, "", $2); print $2; exit}' /proc/cpuinfo)"
    echo "clk_tck=$(getconf CLK_TCK)"
    echo "pagesize=$(getconf PAGESIZE)"
    echo "now=$T0"
}

net() {
    sed 1,2d /proc/net/dev
    for d in /sys/class/net/*; do
        [ -e "$d/device" ] || continue
        i=${d##*/}
        echo "phys $i"
        v=
        read -r v <"$d/speed"
        [ -n "$v" ] && echo "speed $i $v"
    done
}

disk() {
    names=
    for d in /sys/block/*; do
        [ -e "$d/device" ] && names="$names ${d##*/}"
    done
    awk -v names="$names" '
        BEGIN { n = split(names, a, " "); for (i = 1; i <= n; i++) { gsub(/!/, "/", a[i]); ok[a[i]] = 1 } }
        ($3 in ok) && $3 !~ /^(sr|fd|loop|ram|zram)/' /proc/diskstats
}

# Mount points to measure, one per file system (shortest path wins, so bind mounts are not repeated).
# Any user can make FUSE mounts with a source, path and number of their choice. So they never count
# as local disks, never replace another mount, come last under the limit, and are skipped if the
# source holds blanks (it could imitate df columns). Names with a newline are always skipped.
mounts() {
    awk -v want="$1" '
        function unesc(s) { gsub(/\\040/, " ", s); gsub(/\\011/, "\t", s); gsub(/\\134/, "\\", s); return s }
        $3 ~ /^(tmpfs|devtmpfs|overlay|squashfs|iso9660|udf|erofs|autofs)$/ { next }
        $1 ~ /\\012/ || $2 ~ /\\012/ || $2 !~ /^\// { next }
        {
            fuse = ($3 ~ /^fuse\./)
            if (fuse && $1 ~ /\\/) next
            k = ""
            if ($3 ~ /^(nfs|nfs4|cifs|smb3|smbfs|lustre|gpfs|mmfs|beegfs|ceph|glusterfs|panfs|wekafs|pvfs2|orangefs|afs|9p|ocfs2|gfs2)$/ ||
                $3 ~ /^fuse\.(glusterfs|sshfs|ceph|ceph-fuse|s3fs|rclone|juicefs|beegfs|moosefs|mfs|lizardfs)$/) k = "net"
            else if (!fuse && ($1 ~ /^\// || $3 == "zfs")) k = "local"
            if (k != want) next
            id = $3 " " $1
            if (fuse) { late[++l] = $2; next }
            if (!(id in m)) { order[++n] = id; m[id] = $2 }
            else if (length($2) < length(m[id])) m[id] = $2
        }
        END {
            max = (want == "net") ? 64 : 256
            for (i = 1; i <= n && c < max; i++) { c++; print unesc(m[order[i]]) }
            for (i = 1; i <= l && c < max; i++) { c++; print unesc(late[i]) }
        }' /proc/mounts
}

df_local() {
    list=$(mounts local)
    [ -n "$list" ] || return 0
    (
        set -f
        IFS='
'
        # shellcheck disable=SC2086
        limit 3 df -PkT $list </dev/null
    )
}

# One df per network mount, so one dead server does not hide the others.
df_net() {
    [ "$STUCK_DF" -lt 3 ] || return 0
    mounts net | while IFS= read -r m; do
        limit 3 df -PkT "$m" </dev/null &
    done
}

gpu() {
    [ "$STUCK_SMI" -lt 3 ] || return 0
    command -v nvidia-smi >/dev/null || return 0
    # Both at once: with a slow driver they must fit into the same 4 s. "apps ok" tells "no GPU
    # process" from "not known".
    {
        apps=$(limit 4 nvidia-smi --format=csv,noheader,nounits \
            --query-compute-apps=gpu_uuid,pid,used_memory) &&
            printf 'apps ok\n%s\n' "$apps" | sed 's/^GPU-/app GPU-/'
    } | {
        limit 4 nvidia-smi --format=csv,noheader,nounits </dev/null \
            --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,uuid
        cat
    }
}

temps() {
    for f in /sys/class/hwmon/hwmon*/temp*_input /sys/class/hwmon/hwmon*/device/temp*_input; do
        [ -r "$f" ] || continue
        v= name= label=
        read -r v <"$f"
        [ -n "$v" ] || continue
        read -r name <"${f%/*}/name"
        read -r label <"${f%_input}_label"
        if [ -z "$label" ]; then label=${f##*/}; label=${label%_input}; fi
        echo "${name:-hwmon} $label $v"
    done
}

failed() {
    command -v systemctl >/dev/null || return 0
    limit 3 systemctl list-units --state=failed --no-legend --no-pager --plain
}

# ps supplies owner names (NSS: LDAP, NIS); everything else comes from /proc/PID/stat.
# A process may put ")" and newlines in its name, and the kernel prints them as they are. grep -H
# starts every line with the file it came from, so such a name cannot pose as another process: the
# PID is taken from the path, and all lines of one file are one record.
# A fixed number of processes reads everything. Output is held until the end so that a full pipe
# cannot delay reading the counters.
procs() {
    bin=
    echo x | grep -a x >/dev/null && bin=-a
    {
        limit 3 ps -eo pid=,uid=,user:32= || {
            { cat /etc/passwd; echo @; cat /proc/[0-9]*/status; } | awk '
                !s { if ($0 == "@") s = 1; else { split($0, a, ":"); n[a[3]] = a[1] } next }
                $1 == "Pid:" { p = $2 }
                $1 == "Uid:" { print p, $3, (($3 in n) ? n[$3] : $3) }'
        }
        grep -H $bin '' /proc/[0-9]*/stat
    } </dev/null | awk -v max=20000 '
        function record(   b, e, f, line) {
            if (pid == "" || !(pid in uid)) return
            b = index(text, "(")
            e = 0
            if (b && match(text, /.*\)/)) e = RLENGTH
            if (!e || split(substr(text, e + 1), f, " ") < 22) return
            line = sprintf("%s %s %s %s %.0f %s %s %s", pid, uid[pid], name[pid], f[20], \
                f[12] + f[13], f[22], f[1], substr(text, b + 1, e - b - 1))
            total++
            if (f[22] > 0) out[++c] = line; else idle[++z] = line
        }
        !/^\/proc\// { uid[$1] = $2; name[$1] = $3; next }
        {
            i = index($0, ":")
            p = substr($0, 7, i - 12)
            if (p == pid) { text = text "?" substr($0, i + 1); next }
            record()
            pid = p
            text = substr($0, i + 1)
        }
        END {
            record()
            if (total > max) print "total", total
            for (i = 1; i <= c && k < max; i++) { k++; print out[i] }
            for (i = 1; i <= z && k < max; i++) { k++; print idle[i] }
        }'
}

main() {
    exec 2>/dev/null
    T0=$(date +%s)
    # Earlier runs of ours that are still stuck in the kernel: do not pile up more of them.
    # Only this account's processes count, or any user could switch the checks off.
    # shellcheck disable=SC2046
    set -- $(limit 3 ps -u "$(id -u)" -o state=,comm= </dev/null |
        awk '$1 == "D" && $2 == "df" {d++} $1 == "D" && $2 == "nvidia-smi" {g++} END {print d + 0, g + 0}')
    STUCK_DF=${1:-0} STUCK_SMI=${2:-0}

    echo @@meta; meta
    echo @@stat; grep '^cpu' /proc/stat
    echo @@loadavg; cat /proc/loadavg
    echo @@meminfo; cat /proc/meminfo
    echo @@net; net
    echo @@disk; disk
    { procs & } | {
        { failed & } | {
            { gpu & } | {
                { df_net & } | { echo @@df; df_local; drain; }
                echo @@gpu; drain
            }
            echo @@temp; temps
            echo @@md; [ -r /proc/mdstat ] && cat /proc/mdstat
            echo @@users; limit 2 who </dev/null | awk 'NF >= 3 && $1 !~ /^@/ && !seen[$1]++ {print $1}'
            echo @@failed; drain
        }
        echo @@proc; drain
    }
    echo @@end
}

# Everything above is parsed before anything runs; children must not eat the script on stdin.
main </dev/null
