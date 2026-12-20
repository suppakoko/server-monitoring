"""Commands of srvmonctl for running srvmon over the years: doctor, backup, restore, update, notify-test,
totp, add-check, terminal, main-power. `ctl` is the srvmonctl program itself; it sets this on import."""
import codecs
import fcntl
import filecmp
import glob
import grp
import gzip
import hashlib
import io
import ipaddress
import json
import os
import pwd
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

from srvmon import config

ctl = None
ETC = "/etc/srvmon"
BACKUPS = "/var/backups/srvmon"
UPDATE_LOG = "/var/log/srvmon-update.log"
RESTORE_LOG = "/var/log/srvmon-restore.log"
UNITS = "/etc/systemd/system"
DROPIN = os.path.join(UNITS, "srvmon.service.d", "permissions.conf")
UNIT_NAMES = ("srvmon.service", "srvmon-helper.service", "srvmon-smart.service", "srvmon-smart.timer")
PROGRAM_ITEMS = ("srvmon", "deploy", "docs", "install.sh", "uninstall.sh", "README.md", "README.en.md", "CHANGELOG.md", "LICENSE")


def T(en, ko):
    return ctl.T(en, ko)


def say(en, ko):
    print(T(en, ko))
    sys.stdout.flush()


def run(argv, timeout=20):
    """-> (rc, output). Never raises for a program that fails or is missing."""
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, env=dict(os.environ, LC_ALL="C"))
        return r.returncode, r.stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def confirm(en, ko, yes):
    if yes:
        return
    if not sys.stdin.isatty():
        raise ctl.Failure(T("no terminal to ask on; add --yes. Nothing was changed.",
                            "물어볼 터미널이 없습니다. --yes 를 붙이세요. 바뀐 것은 없습니다."))
    if not ctl.ask_yes(T(en, ko), False):
        raise ctl.Failure(T("nothing was changed", "바뀐 것은 없습니다"))


def in_folder(path, folder):
    return os.path.normpath(path).startswith(folder + "/")


# ---------------------------------------------------------------- permissions of the web service

def needed_capabilities(cfg):
    """Extra permissions the unprivileged web service needs for this conf."""
    caps = []
    if cfg.port < 1024:
        caps.append("CAP_NET_BIND_SERVICE")
    if any(c.kind == "ping" for c in getattr(cfg, "checks", ())):
        try:
            gid = pwd.getpwnam(cfg.service_user).pw_gid
            with open("/proc/sys/net/ipv4/ping_group_range") as f:
                low, high = (int(v) for v in f.read().split())
            if not low <= gid <= high:
                caps.append("CAP_NET_RAW")
        except (KeyError, OSError, ValueError):
            caps.append("CAP_NET_RAW")
    return caps


def write_permissions(cfg):
    """-> True if the unit changed and a restart (not only a reload) is needed."""
    caps = needed_capabilities(cfg)
    folder = os.path.dirname(DROPIN)
    old = ""
    if os.path.exists(DROPIN):
        with open(DROPIN) as f:
            old = f.read()
    leftover = os.path.join(folder, "port.conf")        # its name up to srvmon 1.1
    text = ""
    if caps:
        text = ("# Written by srvmonctl for a port below 1024 or for ping checks.\n[Service]\n"
                "CapabilityBoundingSet=%s\nAmbientCapabilities=%s\n" % (" ".join(caps), " ".join(caps)))
    if text == old and not os.path.exists(leftover):
        return False
    if text:
        os.makedirs(folder, exist_ok=True)
        with open(DROPIN + ".new", "w") as f:
            f.write(text)
        os.chmod(DROPIN + ".new", 0o644)
        os.rename(DROPIN + ".new", DROPIN)
    for path in [leftover] + ([] if text else [DROPIN]):
        if os.path.exists(path):
            os.unlink(path)
    if not text:
        try:
            os.rmdir(folder)
        except OSError:
            pass
    run(["systemctl", "daemon-reload"])
    return True


def cmd_permissions(args):
    ctl.need_root()
    write_permissions(ctl.load())


# ---------------------------------------------------------------- health of the running service

def own_addresses(cfg):
    """Addresses to reach the service from here. Not through a [proxy] address if there is a choice:
    requests from there are judged as requests from outside."""
    if cfg.listen not in ("0.0.0.0", "::", ""):
        return [cfg.listen]
    found = ["127.0.0.1"]
    rc, text = run(["hostname", "-I"])
    if rc == 0:
        found += text.split()
    trusted = getattr(cfg, "proxy_trusted", [])

    def through_proxy(address):
        try:
            return any(ipaddress.ip_address(address) in net for net in trusted)
        except ValueError:
            return True
    return sorted(found, key=through_proxy)


def health(cfg, seconds=30):
    """-> None if the service answers as it should, otherwise the reason."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
    address = own_addresses(cfg)[0]
    url = "https://%s:%d/api/me" % ("[%s]" % address if ":" in address else address, cfg.port)
    end = time.time() + seconds
    while True:
        try:
            if not stat.S_ISSOCK(os.stat(cfg.helper_socket).st_mode):
                raise OSError("the helper socket is missing")
            opener.open(url, timeout=5)
            problem = "the page answers without a login"
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return None
            # All our own addresses may count as the proxy; then a request in its name is refused.
            if e.code in (400, 403) and getattr(cfg, "proxy_trusted", []):
                return None
            problem = "unexpected answer %d" % e.code
        except Exception as e:
            problem = str(getattr(e, "reason", e))
        if time.time() > end:
            return problem
        time.sleep(0.5)


def cmd_health(args):
    ctl.need_root()
    problem = health(ctl.load())
    if problem:
        raise ctl.Failure(T("health check failed: %s", "작동 확인 실패: %s") % problem)


# ---------------------------------------------------------------- doctor

class Doctor(object):
    def __init__(self):
        self.problems = self.hints = 0

    def ok(self, what, text):
        self.line(T("ok", "정상"), what, text)

    def hint(self, what, text, todo=None):
        self.hints += 1
        self.line(T("note", "참고"), what, text, todo)

    def bad(self, what, text, todo=None):
        self.problems += 1
        self.line(T("PROBLEM", "문제"), what, text, todo)

    def line(self, level, what, text, todo=None):
        print("[%s%s] %s: %s" % (level, " " * (7 - ctl.width(level)), what, text))
        if todo:
            print("          -> " + todo)
        sys.stdout.flush()


def days_left(path):
    info = ssl._ssl._test_decode_cert(path)         # the only certificate reader in the standard library
    return int((ssl.cert_time_to_seconds(info["notAfter"]) - time.time()) // 86400)


def newest_backup():
    try:
        files = [os.path.join(BACKUPS, n) for n in os.listdir(BACKUPS) if n.endswith(".tar.gz")]
        return max(os.path.getmtime(f) for f in files) if files else None
    except OSError:
        return None


def version_in(folder):
    try:
        with open(os.path.join(folder, "srvmon", "__init__.py"), encoding="utf-8") as f:
            found = re.search(r'__version__ = "([0-9A-Za-z.+-]{1,40})"', f.read())
            return found.group(1) if found else None
    except OSError:
        return None


def known_source():
    """The folder install.sh was last run from, or None."""
    try:
        with open(os.path.join(ctl.APP, "SOURCE"), encoding="utf-8") as f:
            path = f.read().strip()
        return path if os.path.isfile(os.path.join(path, "install.sh")) else None
    except OSError:
        return None


def cmd_doctor(args):
    ctl.need_root()
    d = Doctor()
    logs = "sudo journalctl -u srvmon -u srvmon-helper -n 50"
    ctl_cmd = "sudo %s " % ctl.SELF

    what = T("settings", "설정 파일")
    try:
        cfg = ctl.load()
    except ctl.Failure as e:
        d.bad(what, str(e), T("correct this line in %s, then run doctor again", "%s 에서 이 부분을 고친 뒤 다시 점검하세요") % ctl.CONF)
        return 1
    mode = stat.S_IMODE(os.stat(ctl.CONF).st_mode)
    if mode & 0o027:
        d.bad(what, T("other accounts can read or change it", "다른 계정이 읽거나 바꿀 수 있습니다"),
              "sudo chown root:%s %s && sudo chmod 640 %s" % (cfg.service_user, ctl.CONF, ctl.CONF))
    else:
        d.ok(what, T("no mistakes found", "잘못된 곳이 없습니다"))

    what = T("program", "프로그램 실행")
    stopped = [u for u in UNIT_NAMES[:2] if run(["systemctl", "is-active", u])[0] != 0]
    if stopped:
        d.bad(what, T("not running: %s", "멈춰 있습니다: %s") % ", ".join(stopped),
              T("start it with: %srestart   Reason: %s", "다시 시작: %srestart   이유 보기: %s") % (ctl_cmd, logs))
    else:
        problem = health(cfg, 5)
        if problem:
            d.bad(what, T("running, but the web page does not answer correctly: %s", "실행 중이지만 웹 화면이 제대로 응답하지 않습니다: %s")
                  % problem, T("try: %srestart   Reason: %s", "다시 시작: %srestart   이유 보기: %s") % (ctl_cmd, logs))
        else:
            d.ok(what, T("running, the web page answers on port %d", "실행 중이고 웹 화면이 %d번 포트에서 응답합니다") % cfg.port)
    if any(run(["systemctl", "is-enabled", u])[0] != 0 for u in UNIT_NAMES[:2]):
        d.bad(T("after a reboot", "재부팅 뒤"), T("srvmon will not start by itself", "srvmon이 저절로 켜지지 않습니다"),
              "sudo systemctl enable srvmon-helper srvmon")

    what = T("certificate", "인증서")
    try:
        days = days_left(cfg.tls_cert)
        if days < 30:
            (d.bad if days < 0 else d.hint)(
                what, T("the HTTPS certificate has expired", "HTTPS 인증서 기간이 지났습니다") if days < 0 else
                T("the HTTPS certificate ends in %d days", "HTTPS 인증서가 %d일 뒤에 끝납니다") % days,
                T("self-made certificate: sudo rm %s %s, then run install.sh again. Others: put the new files there",
                  "자체 서명 인증서라면 sudo rm %s %s 뒤 install.sh를 다시 실행. 발급받은 것이라면 새 파일로 바꾸세요")
                % (cfg.tls_cert, cfg.tls_key))
        else:
            d.ok(what, T("valid for %d more days", "%d일 남았습니다") % days)
    except Exception as e:
        d.bad(what, T("cannot be read: %s", "읽을 수 없습니다: %s") % e, ctl_cmd + "check")

    what = T("disk space", "저장 공간")
    try:
        space = os.statvfs(cfg.data_dir)
        free, share = space.f_bavail * space.f_frsize, 100.0 * space.f_bavail / max(1, space.f_blocks)
        text = T("%.1f GB (%.0f%%) free where the history is kept (%s)", "기록을 저장하는 곳에 %.1f GB (%.0f%%) 남았습니다 (%s)") \
            % (free / 1e9, share, cfg.data_dir)
        if free < 5e8:
            d.bad(what, text, T("make room: sudo du -xh --max-depth=2 /var | sort -h | tail",
                                "큰 폴더를 찾아 정리하세요: sudo du -xh --max-depth=2 /var | sort -h | tail"))
        elif free < 2e9:
            d.hint(what, text, T("it is getting tight", "곧 모자랄 수 있습니다"))
        else:
            d.ok(what, text)
    except OSError as e:
        d.bad(what, "%s: %s" % (cfg.data_dir, e.strerror))

    what = T("clock", "시계")
    rc, text = run(["timedatectl", "status"])
    if rc == 0 and re.search(r"synchronized: yes", text):
        d.ok(what, T("set automatically over the network", "인터넷 시각에 자동으로 맞춰지고 있습니다"))
    elif rc == 0 and re.search(r"synchronized: no", text):
        d.hint(what, T("not set automatically: history times drift and codes from the phone app may be refused",
                       "자동으로 맞춰지지 않습니다. 기록 시각이 틀어지고 휴대폰 인증 코드가 거부될 수 있습니다"),
               T("install chrony, then: sudo systemctl enable --now chronyd (Ubuntu: chrony)",
                 "chrony 설치 뒤: sudo systemctl enable --now chronyd (Ubuntu는 chrony)"))
    else:
        d.hint(what, T("cannot tell whether it is set automatically", "자동으로 맞춰지는지 알 수 없습니다"), "date")

    firewall(d, cfg)
    doctor_nodes(d, cfg)

    what = T("notifications", "알림")
    channels = [n for n, on in ((T("mail", "메일"), cfg.notify_smtp_host), (cfg.notify_webhook_kind, cfg.notify_webhook_url),
                                ("Telegram", cfg.notify_telegram_token)) if on]
    if channels:
        d.ok(what, T("set up: %s. Try it: %snotify-test", "설정됨: %s. 시험: %snotify-test") % (", ".join(channels), ctl_cmd))
    else:
        d.hint(what, T("nobody is told when a server fails; the page has to be watched",
                       "서버에 문제가 생겨도 아무에게도 알리지 않습니다. 화면을 직접 봐야 합니다"),
               T("fill in [notify] in %s", "%s 의 [notify] 를 채우세요") % ctl.CONF)
    outside(d, cfg)
    terminal_doctor(d, cfg)
    d.ok(T("main server power", "메인 서버 전원"), T("can be switched off from the page; it cannot be switched on again there",
                                             "웹 화면에서 끌 수 있습니다. 끄면 웹 화면으로는 다시 켤 수 없습니다") if cfg.allow_main_power else
         T("cannot be switched off from the page", "웹 화면에서 끌 수 없게 막혀 있습니다"))

    what = T("disk health", "디스크 건강")
    if not shutil.which("smartctl", path="/usr/sbin:/usr/bin:/sbin:/bin"):
        d.hint(what, T("not read on this machine: smartctl is missing", "이 서버에서는 읽지 못합니다: smartctl 프로그램이 없습니다"),
               "sudo dnf install smartmontools   /   sudo apt install smartmontools")
    elif run(["systemctl", "is-active", "srvmon-smart.timer"])[0] != 0:
        d.hint(what, T("the timer that reads it is off", "읽어 오는 타이머가 꺼져 있습니다"), "sudo systemctl enable --now srvmon-smart.timer")
    else:
        d.ok(what, T("read every 6 hours", "6시간마다 읽습니다"))

    what = T("backup", "백업")
    last = newest_backup()
    if last is None or time.time() - last > 35 * 86400:
        d.hint(what, T("no backup yet", "아직 백업이 없습니다") if last is None else
               T("the last one is %d days old", "마지막 백업이 %d일 전입니다") % ((time.time() - last) // 86400), ctl_cmd + "backup")
    else:
        d.ok(what, T("last one: %s", "마지막: %s") % time.strftime("%Y-%m-%d %H:%M", time.localtime(last)))

    cut_off = update_state()
    if cut_off:
        d.bad(T("update", "업데이트"), T("an update (%s -> %s) was cut off before its end", "업데이트(%s -> %s)가 끝나기 전에 중단됐습니다")
              % (cut_off.get("old"), cut_off.get("new")), ctl_cmd + "update")
    what = T("version", "버전")
    here, source = version_in(ctl.APP), known_source()
    there = version_in(source) if source else None
    if there and there != here:
        d.hint(what, T("installed %s, source folder has %s", "설치된 것 %s, 소스 폴더 %s") % (here, there), ctl_cmd + "update")
    else:
        d.ok(what, "%s" % here)

    print("")
    if d.problems:
        print(T("%d problem(s), %d note(s). Start with the first PROBLEM.", "문제 %d개, 참고 %d개. 맨 위의 '문제'부터 해결하세요.")
              % (d.problems, d.hints))
        return 1
    print(T("No problems. %d note(s).", "문제가 없습니다. 참고 %d개.") % d.hints)
    return 0


def port_listed(port, text):
    """Is PORT/tcp in the output of firewall-cmd --list-ports, where 5016-5020/tcp is a range?"""
    for item in text.split():
        m = re.match(r"^(\d+)(?:-(\d+))?/tcp$", item)
        if m and int(m.group(1)) <= port <= int(m.group(2) or m.group(1)):
            return True
    return False


def firewall(d, cfg):
    what = T("firewall", "방화벽")
    port = "%d/tcp" % cfg.port
    if run(["systemctl", "is-active", "firewalld"])[0] == 0:
        rc, ports = run(["firewall-cmd", "--list-ports"])
        _, services = run(["firewall-cmd", "--list-services"])
        if port_listed(cfg.port, ports) or (cfg.port == 443 and "https" in services.split()):
            d.ok(what, T("firewalld lets port %s in", "firewalld가 %s 포트를 열어 두었습니다") % port)
        else:
            d.hint(what, T("firewalld does not list port %s as open; other computers may not reach the page",
                           "firewalld의 열린 목록에 %s 포트가 없습니다. 다른 컴퓨터에서 화면이 안 열릴 수 있습니다") % port,
                   "sudo firewall-cmd --permanent --add-port=%s && sudo firewall-cmd --reload" % port)
        return
    rc, text = run(["ufw", "status"])
    if rc == 0 and "Status: active" in text:
        if re.search(r"^%d(/tcp)?\s+ALLOW" % cfg.port, text, re.M):
            d.ok(what, T("ufw lets port %s in", "ufw가 %s 포트를 열어 두었습니다") % port)
        else:
            d.hint(what, T("ufw does not list port %s as open", "ufw의 열린 목록에 %s 포트가 없습니다") % port, "sudo ufw allow " + port)
    else:
        d.ok(what, T("no firewalld or ufw is active here (a firewall elsewhere on the network cannot be seen from here)",
                     "이 서버에는 켜진 firewalld·ufw가 없습니다 (네트워크 쪽 방화벽은 여기서 알 수 없습니다)"))


def doctor_nodes(d, cfg):
    subs = cfg.nodes[1:]
    if not subs:
        d.hint(T("servers", "서버"), T("only this main server is watched", "메인 서버만 보고 있습니다"),
               "sudo %s add-node" % ctl.SELF)
        return
    with ThreadPoolExecutor(min(16, len(subs))) as pool:
        for node, (good, text, code) in zip(subs, pool.map(lambda n: ctl.test_connection(cfg, n), subs)):
            what = T("server %s", "서버 %s") % node.name
            if good:
                d.ok(what, T("connected (%s)", "연결됨 (%s)") % text)
            elif code in ("unprepared", "unknown-key", "changed"):
                d.bad(what, text, T("finish it with: sudo %s add-node", "이어서 연결: sudo %s add-node") % ctl.SELF)
            else:
                d.bad(what, text, T("look at the machine itself, then: ping %s", "서버 전원과 네트워크를 확인하세요: ping %s") % node.address)


def outside(d, cfg):
    what = T("access from outside", "외부 접속")
    if not cfg.proxy_public_host:
        d.ok(what, T("not set up: only your own network reaches the page", "설정 안 함: 내부 네트워크에서만 쓰는 상태입니다"))
        return
    if cfg.totp == "off":
        d.bad(what, T("open to the outside with the Linux password alone", "외부에서 Linux 비밀번호만으로 들어올 수 있습니다"),
              T("set totp = external under [auth] and give every user a code: sudo %s totp add USER",
                "[auth] 에 totp = external 을 쓰고 사용자마다 코드를 만드세요: sudo %s totp add 계정") % ctl.SELF)
    elif not totp_users(cfg):
        d.hint(what, T("nobody has a phone code yet, so nobody can log in from outside", "휴대폰 코드를 만든 사람이 없어 외부에서는 아무도 로그인할 수 없습니다"),
               "sudo %s totp add USER" % ctl.SELF)
    else:
        d.ok(what, T("needs password and phone code; ready for: %s", "비밀번호와 휴대폰 코드가 모두 필요합니다. 준비된 사람: %s") % ", ".join(totp_users(cfg)))
    if not cfg.proxy_read_only:
        d.hint(what, T("servers can be switched off from outside as well (read_only = no)", "외부에서도 서버를 끌 수 있습니다 (read_only = no)"),
               T("set read_only = yes under [proxy] unless you need this", "꼭 필요하지 않으면 [proxy] 에 read_only = yes 를 쓰세요"))


# ---------------------------------------------------------------- backup

# Runs as the service user, because the data folder belongs to it: root would follow links placed there.
# Writes a tar to stdout: the files that belong to srvmon (_DATA_NAME), databases as consistent copies.
_PACK = r'''
import os, re, shutil, sqlite3, stat, sys, tarfile, tempfile
root, anyway = sys.argv[1], sys.argv[3:] == ["anyway"]      # anyway: take damaged databases as they are


def database(path, copy):
    db = sqlite3.connect(path, timeout=60, isolation_level=None)
    if hasattr(db, "backup"):
        target = sqlite3.connect(copy)
        db.backup(target)
        target.close()
    else:                       # Python 3.6: no writer can be active between BEGIN IMMEDIATE and ROLLBACK
        db.execute("BEGIN IMMEDIATE")
        for end in ("", "-wal"):
            if os.path.exists(path + end):
                shutil.copyfile(path + end, copy + end)
        db.execute("ROLLBACK")
    db.close()
    target = sqlite3.connect(copy, isolation_level=None)
    target.execute("PRAGMA journal_mode=DELETE")
    if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise sqlite3.DatabaseError()
    target.close()
    return copy


out = tarfile.open(fileobj=sys.stdout.buffer, mode="w|")
work = tempfile.mkdtemp(prefix=".backup-", dir=root)
try:
    for folder in ("", ".ssh"):
        for name in sorted(os.listdir(os.path.join(root, folder))):
            path = os.path.join(root, folder, name)
            # The name first: files that are not ours to save may come and go at any moment.
            if not re.match(sys.argv[2], os.path.join(folder, name)) or not stat.S_ISREG(os.lstat(path).st_mode):
                continue
            if name.endswith(".db"):
                try:
                    path = database(path, os.path.join(work, name))
                except (sqlite3.Error, OSError):
                    if not anyway:
                        sys.exit("the database %s is damaged" % name)
            out.add(path, arcname=os.path.join(folder, name), recursive=False)
finally:
    shutil.rmtree(work, ignore_errors=True)
out.close()
'''

# Also as the service user. Reads the checked tar from stdin; replaces those same files and no others.
_UNPACK = r'''
import os, re, shutil, sys, tarfile
root = sys.argv[1]
os.umask(0o077)
new = os.path.join(root, ".restore")
shutil.rmtree(new, ignore_errors=True)
os.makedirs(os.path.join(new, ".ssh"))
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
    for member in tar:
        if not re.match(sys.argv[2], member.name):
            continue
        with open(os.path.join(new, member.name), "wb") as f:
            shutil.copyfileobj(tar.extractfile(member), f)
        os.utime(os.path.join(new, member.name), (member.mtime, member.mtime))
for folder in ("", ".ssh"):
    here = os.path.join(root, folder)
    os.makedirs(here, exist_ok=True)
    for name in os.listdir(here):
        if re.match(sys.argv[2], os.path.join(folder, re.sub(r"-(wal|shm|journal)\Z", "", name))):
            os.unlink(os.path.join(here, name))
    for name in os.listdir(os.path.join(new, folder)):
        if name != ".ssh":
            os.rename(os.path.join(new, folder, name), os.path.join(here, name))
shutil.rmtree(new)
'''
# Nothing else is ever saved or put back. Not .ssh/config above all: ssh would run programs named in it.
_DATA_NAME = re.compile(r"(\.ssh/(id_ed25519(\.pub)?|known_hosts)|[a-z][a-z0-9-]{0,40}\.db|audit(-refused)?\.log(\.[0-9])?)\Z")
_DATABASE = re.compile(r"[a-z][a-z0-9-]{0,40}\.db\Z")
_TOTP_NAME = re.compile(r"totp/[A-Za-z_][A-Za-z0-9_.-]{0,31}\Z")
_FIXED = ("manifest.json", "srvmon.conf", "cert.pem", "key.pem", "data.tar")
AUTOMATIC = ("before-update", "before-restore")
KEEP_AUTOMATIC = 3


def service_python(cfg, code, arguments, stdin=None, stdout=None):
    """Like ctl.as_service, for binary streams. -> error text, or None if it worked"""
    with tempfile.TemporaryFile() as errors:
        r = subprocess.run(["/usr/bin/python3", "-I", "-c", code] + arguments, stdin=stdin or subprocess.DEVNULL,
                           stdout=stdout or subprocess.DEVNULL, stderr=errors, preexec_fn=ctl.drop_to_service(cfg),
                           start_new_session=True, cwd="/", env={"PATH": "/usr/bin:/bin", "HOME": cfg.data_dir})
        if r.returncode == 0:
            return None
        errors.seek(0)
        lines = errors.read(20000).decode("utf-8", "replace").strip().splitlines() or ["exit %d" % r.returncode]
        return lines[-1]


def size_text(count):
    return "%.1f GB" % (count / 1e9) if count >= 1e8 else "%.1f MB" % (count / 1e6)


def check_space(folder, needed):
    free = shutil.disk_usage(folder).free
    if free < needed + (100 << 20):
        raise ctl.Failure(T("not enough free space in %s: about %s is needed, %s is free",
                            "%s 에 빈 공간이 모자랍니다. 약 %s 필요한데 %s 남았습니다")
                          % (folder, size_text(needed + (100 << 20)), size_text(free)))


def data_size(cfg):
    total = 0
    for folder, _, names in os.walk(cfg.data_dir):
        for name in names:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def digest_of(f):
    f.seek(0)
    h = hashlib.sha256()
    for block in iter(lambda: f.read(1 << 20), b""):
        h.update(block)
    f.seek(0)
    return h.hexdigest()


def make_backup(cfg, path, anyway=False):
    """Writes the archive (0600, must not exist yet) and reads it back. anyway: also from a damaged installation."""
    folder = os.path.dirname(path)
    size = data_size(cfg)
    check_space(folder, 2 * size)           # an uncompressed copy on the way, then the archive
    if size:
        check_space(cfg.data_dir, size)     # the databases are copied there first
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, tempfile.TemporaryFile(dir=folder) as data:
            problem = service_python(cfg, _PACK, [cfg.data_dir, _DATA_NAME.pattern] + ["anyway"] * anyway, stdout=data)
            if problem:
                raise ctl.Failure(T("the data folder cannot be saved: %s", "기록 폴더를 저장할 수 없습니다: %s") % problem)
            files = [("srvmon.conf", ctl.CONF)]
            # Certificates kept elsewhere (for example by certbot) are not ours to save.
            files += [(n, p) for n, p in (("cert.pem", cfg.tls_cert), ("key.pem", cfg.tls_key)) if in_folder(p, ETC)]
            files += [("totp/" + n, os.path.join(cfg.totp_dir, n)) for n in totp_users(cfg)]
            contents = {}
            for name, source in files:
                try:
                    with open(source, "rb") as f:
                        contents[name] = f.read()
                except FileNotFoundError:           # a damaged installation can still be saved
                    print(T("Note: %s is missing and so not in the backup.", "참고: %s 파일이 없어 백업에 넣지 못했습니다.") % source)
            if ("cert.pem" in contents) != ("key.pem" in contents):     # half a pair is of no use
                contents.pop("cert.pem", None)
                contents.pop("key.pem", None)
            digests = {n: hashlib.sha256(c).hexdigest() for n, c in contents.items()}
            digests["data.tar"] = digest_of(data)
            contents["manifest.json"] = json.dumps({
                "srvmon_backup": 1, "version": version_in(ctl.APP), "time": int(time.time()),
                "host": socket.gethostname(), "sha256": digests}, indent=1).encode()
            with tarfile.open(fileobj=out, mode="w:gz") as tar:
                for name, content in [(n, io.BytesIO(c)) for n, c in sorted(contents.items())] + [("data.tar", data)]:
                    info = tarfile.TarInfo(name)
                    info.size, info.mode, info.mtime = content.seek(0, 2), 0o600, int(time.time())
                    content.seek(0)
                    tar.addfile(info, content)
            out.flush()
            os.fsync(out.fileno())
        Archive(path)                       # a backup that cannot be read is worse than none: find out now
    except BaseException:
        os.unlink(path)
        raise


def backup_path(prefix="srvmon"):
    os.makedirs(os.path.dirname(BACKUPS), exist_ok=True)
    if not os.path.isdir(BACKUPS):
        os.mkdir(BACKUPS, 0o700)
    base = os.path.join(BACKUPS, "%s-%s" % (prefix, time.strftime("%Y%m%d-%H%M%S")))
    names = [base + ".tar.gz"] + ["%s-%d.tar.gz" % (base, i) for i in range(2, 100)]
    return next(n for n in names if not os.path.lexists(n))


def automatic_backup(cfg, prefix, anyway=False):
    """Before something risky. Only the newest KEEP_AUTOMATIC of these are kept; those made by hand all stay."""
    path = backup_path(prefix)
    make_backup(cfg, path, anyway)
    # The one an unfinished update may still need does not count.
    needed = (update_state() or {}).get("backup")
    own = re.compile(r"(%s)-[0-9]{8}-[0-9]{6}(-[0-9]+)?\.tar\.gz\Z" % "|".join(AUTOMATIC))
    found = [os.path.join(BACKUPS, n) for n in os.listdir(BACKUPS) if own.match(n)]
    found = [f for f in found if f != needed]
    found.sort(key=lambda f: (f == path, os.path.getmtime(f)))
    for old in found[:-KEEP_AUTOMATIC]:
        os.unlink(old)
    return path


def cmd_backup(args):
    ctl.need_root()
    cfg = ctl.load()
    path = os.path.abspath(args.file) if args.file else backup_path()
    if os.path.lexists(path):
        raise ctl.Failure(T("%s exists already; choose another name", "%s 파일이 이미 있습니다. 다른 이름을 쓰세요") % path)
    say("Saving settings, certificate, SSH key, phone codes and history ...", "설정, 인증서, SSH 열쇠, 휴대폰 코드, 기록을 저장합니다 ...")
    make_backup(cfg, path)
    print(T("Backup written and checked: %s (%s)", "백업을 만들고 읽히는지도 확인했습니다: %s (%s)")
          % (path, size_text(os.path.getsize(path))))
    print(T("It contains secrets: whoever has this file can log in to your servers and read your passwords for IPMI and\n"
            "mail. Only root can read it here; keep copies just as safe, and keep one on another machine.",
            "주의: 이 파일에는 비밀 정보가 들어 있습니다. 이 파일을 가진 사람은 연결된 서버에 접속하고 IPMI·메일 비밀번호를\n"
            "볼 수 있습니다. 여기서는 root만 읽을 수 있습니다. 다른 컴퓨터에도 한 벌 두되, 똑같이 안전하게 보관하세요."))


# ---------------------------------------------------------------- restore

class Archive(object):
    """A backup, read to its end and checked. With `folder` its data part is also unpacked there (self.data)."""

    def __init__(self, path, folder=None):
        self.parts, self.files, self.ssh = {}, set(), {}
        self.data = os.path.join(folder, "data.tar") if folder else None
        digests = {}
        try:
            with gzip.open(path, "rb") as packed, tarfile.open(fileobj=packed, mode="r:") as tar:
                for m in tar:
                    if not (m.name in _FIXED or _TOTP_NAME.match(m.name)) or not m.isfile() or m.name in digests:
                        self.refuse("it contains something that does not belong there", "들어 있으면 안 되는 것이 있습니다")
                    if m.name == "data.tar":
                        digests[m.name] = self.read_data(tar.extractfile(m), m.size, folder)
                    elif m.size > 1 << 20:
                        self.refuse("a part is too large", "일부가 너무 큽니다")
                    else:
                        self.parts[m.name] = tar.extractfile(m).read()
                        digests[m.name] = hashlib.sha256(self.parts[m.name]).hexdigest()
                while packed.read(1 << 20):     # only the very end holds the checksum of the whole file
                    pass
            manifest = json.loads(self.parts["manifest.json"].decode("utf-8"))
            del digests["manifest.json"]
            if manifest.get("srvmon_backup") != 1 or manifest["sha256"] != digests or "data.tar" not in digests:
                raise KeyError
            self.manifest = manifest
        except (OSError, EOFError, zlib.error, tarfile.TarError, ValueError, KeyError, AttributeError, TypeError):
            self.refuse("it is damaged, or not made by srvmonctl backup", "깨졌거나 srvmonctl backup 으로 만든 파일이 아닙니다")

    @staticmethod
    def refuse(en, ko):
        raise ctl.Failure(T("this backup is not used: ", "이 백업은 쓸 수 없습니다: ") + T(en, ko))

    def read_data(self, stream, size, folder):
        """Checks the data part, copies it if wanted. -> its sha256"""
        out = None
        if folder:
            check_space(folder, size)
            out = open(self.data, "wb")
        tee = _Tee(stream, out)
        try:
            with tarfile.open(fileobj=tee, mode="r|") as tar:
                for m in tar:
                    if not _DATA_NAME.match(m.name) or not m.isfile() or m.name in self.files:
                        self.refuse("its data part contains something that does not belong there",
                                    "기록 부분에 들어 있으면 안 되는 것이 있습니다")
                    self.files.add(m.name)
                    if m.name.startswith(".ssh/") and m.size < 1 << 20:
                        self.ssh[m.name[5:]] = tar.extractfile(m).read()
            while tee.read(1 << 20):
                pass
        finally:
            if out:
                out.close()
        return tee.digest.hexdigest()

    def check_settings(self, folder):
        """Loads the conf in it (self.cfg) and checks the certificate."""
        conf = os.path.join(folder, "srvmon.conf")
        if "srvmon.conf" not in self.parts:
            self.refuse("there are no settings in it", "설정이 들어 있지 않습니다")
        with open(conf, "wb") as f:
            f.write(self.parts["srvmon.conf"])
        try:
            self.cfg = config.load(conf)
        except config.ConfigError as e:
            self.refuse("its settings are not valid: %s" % e, "설정에 잘못된 곳이 있습니다: %s" % e)
        if ("cert.pem" in self.parts) != ("key.pem" in self.parts):
            self.refuse("certificate or key is missing", "인증서나 열쇠가 빠져 있습니다")
        if "cert.pem" in self.parts:
            for name in ("cert.pem", "key.pem"):
                with open(os.path.join(folder, name), "wb") as f:
                    f.write(self.parts[name])
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(os.path.join(folder, "cert.pem"),
                                                                        os.path.join(folder, "key.pem"))
            except (OSError, ValueError):
                self.refuse("certificate and key do not belong together", "인증서와 열쇠가 서로 맞지 않습니다")


class _Tee(object):
    """Reads a stream once, for a digest, a copy and tarfile at the same time."""

    def __init__(self, stream, out):
        self.stream, self.out, self.digest = stream, out, hashlib.sha256()

    def read(self, size):
        block = self.stream.read(size)
        self.digest.update(block)
        if self.out:
            self.out.write(block)
        return block


def security_view(cfg, key, users):
    """What decides who gets in, who is in charge and where data goes: {name: text}. No secret as such."""
    def yes(value):
        return T("yes", "예") if value else T("no", "아니오")

    def mark(secret):       # enough to see a difference
        return "#" + hashlib.sha256(secret.encode()).hexdigest()[:8] if secret else "-"

    view = {}
    for name in ("pam_service", "allow_groups", "admin_groups", "allow_root", "totp", "max_failures", "lockout_minutes",
                 "session_minutes"):
        value = getattr(cfg, name)
        view["[auth] " + name] = yes(value) if isinstance(value, bool) else " ".join(value) if isinstance(value, list) else str(value)
    view["[power] allow_main_power"] = yes(cfg.allow_main_power)
    view["[terminal] enabled"] = yes(cfg.terminal_enabled)
    view["[terminal] external"] = yes(cfg.terminal_external)
    if cfg.nodes:               # none if the present conf cannot be read
        view["[main] ssh_port"] = str(cfg.main.ssh_port)
    view["[server] listen, port"] = "%s, %d" % (cfg.listen, cfg.port)
    view["[proxy] trusted"] = " ".join(str(n) for n in cfg.proxy_trusted)
    view["[proxy] public_host"] = " ".join(cfg.proxy_public_host)
    view["[proxy] client_ip_header"] = cfg.proxy_client_ip_header
    view["[proxy] read_only"] = yes(cfg.proxy_read_only)
    view["[notify] mail"] = ("%s -> %s" % (cfg.notify_smtp_host, " ".join(cfg.notify_mail_to))) if cfg.notify_smtp_host else ""
    host = re.sub(r"^https?://([^/?#]*).*$", r"\1", cfg.notify_webhook_url)
    view["[notify] webhook"] = "%s %s %s" % (cfg.notify_webhook_kind, host, mark(cfg.notify_webhook_url)) if host else ""
    view["[notify] telegram"] = "%s %s" % (cfg.notify_telegram_chat, mark(cfg.notify_telegram_token)) if cfg.notify_telegram_token else ""
    view["[metrics] token"] = mark(cfg.metrics_token)
    for c in cfg.checks:
        view["[check:%s]" % c.name] = "%s %s" % (c.kind, c.target)
    for n in cfg.nodes[1:]:
        text = "%s@%s:%d" % (n.ssh_user, n.address, n.ssh_port)
        view["[node:%s]" % n.name] = text + (" IPMI %s@%s" % (n.bmc_user, n.bmc_address) if n.bmc_address else "")
    view[T("SSH key", "SSH 열쇠")] = key
    view[T("phone codes", "휴대폰 코드")] = " ".join(users)
    return view


def key_name(content):
    """A short name for an SSH private key."""
    return "#" + hashlib.sha256(content.strip()).hexdigest()[:16] if content else "-"


def show_differences(current, new):
    changed = [k for k in list(new) + [k for k in current if k not in new] if current.get(k, "") != new.get(k, "")]
    if not changed:
        say("Who may log in, who is in charge, the servers and where messages go: all as it is now.",
            "로그인할 수 있는 사람, 관리자, 서버, 알림 받는 곳: 모두 지금과 같습니다.")
        return
    say("These settings that matter for security will CHANGE. Read them line by line:",
        "보안과 관련된 설정이 이렇게 바뀝니다. 한 줄씩 확인하세요:")
    none = T("(none)", "(없음)")

    def clean(text):        # it comes from a file that may be somebody else's
        return "".join(c if c.isprintable() else "?" for c in text)[:300] or none
    for name in changed:
        print("  %s\n      %s %s\n      %s %s" % (clean(name), T("now:   ", "지금:  "), clean(current.get(name, "")),
                                               T("backup:", "백업:  "), clean(new.get(name, ""))))


# ---------------------------------------------------------------- work that must not stop half way

class Interrupted(BaseException):
    pass


def detached(work, log, interruptible):
    """Runs work() in a process of its own, away from this terminal: a closed window or a lost SSH connection
    does not touch it. Its output goes to the file `log` and is shown here. -> exit status

    Ctrl-C here reaches work() as Interrupted, if it is interruptible."""
    sys.stdout.flush()
    sys.stderr.flush()
    fd = os.open(log, os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            os.setsid()
            for sig in (signal.SIGHUP, signal.SIGPIPE, signal.SIGTTOU):
                signal.signal(sig, signal.SIG_IGN)
            interruptions(interruptible)
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.dup2(fd, 1)
            os.dup2(fd, 2)
            status = work() or 0
        except ctl.Failure as e:
            print(T("ERROR: %s", "오류: %s") % e)
        except BaseException as e:
            print(T("ERROR: %s", "오류: %s") % (str(e) or type(e).__name__))
        finally:
            try:
                sys.stdout.flush()
            finally:
                os._exit(status)

    def forward(*_):
        raise KeyboardInterrupt
    old = signal.signal(signal.SIGTERM, forward)
    done, position, asked, decoder = None, 0, False, codecs.getincrementaldecoder("utf-8")("replace")
    try:
        while True:
            try:
                if done is None:
                    ended, status = os.waitpid(pid, os.WNOHANG)
                    done = (os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1) if ended else None
                data = os.pread(fd, 65536, position)
                if data:
                    position += len(data)
                    sys.stdout.write(decoder.decode(data))
                    sys.stdout.flush()
                elif done is not None:
                    return done
                else:
                    time.sleep(0.1)
            except KeyboardInterrupt:
                if not interruptible:
                    say("\nThis step cannot be stopped; it ends by itself in a moment.", "\n이 단계는 중간에 멈출 수 없습니다. 곧 끝납니다.")
                elif not asked:
                    asked = True
                    say("\nStopping. Please wait until everything is back as it was ...", "\n멈추는 중입니다. 원래대로 되돌릴 때까지 기다려 주세요 ...")
                    try:
                        os.kill(pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
    finally:
        signal.signal(signal.SIGTERM, old)
        os.close(fd)


def interruptions(allowed):
    def stop(*_):
        raise Interrupted(T("stopped", "멈췄습니다"))
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop if allowed else signal.SIG_IGN)


def put(path, content, gid, mode):
    """Replaces a file in a folder that belongs to root."""
    fd, tmp = tempfile.mkstemp(prefix=".restore.", dir=os.path.dirname(path))
    with os.fdopen(fd, "wb") as f:
        f.write(content)
        os.fchown(f.fileno(), 0, gid)
        os.fchmod(f.fileno(), mode)
    os.rename(tmp, path)


def cmd_restore(args):
    ctl.need_root()
    try:
        current = ctl.load()
    except ctl.Failure:             # a broken or lost conf may be just why somebody restores
        current = config.Config()
    backup_path()                   # makes the folder
    folder = tempfile.mkdtemp(prefix=".restore-", dir=BACKUPS)          # 0700, root; /tmp may be small
    try:
        archive = Archive(args.file, folder)
        archive.check_settings(folder)
        new = archive.cfg
        for key in ("data_dir", "service_user", "helper_socket", "totp_dir", "helper_state"):
            if getattr(new, key) != getattr(current, key):
                raise ctl.Failure(T("the backup uses another %s (%s) than this machine (%s)", "백업의 %s(%s)가 이 서버(%s)와 다릅니다")
                                  % (key, getattr(new, key), getattr(current, key)))
        if "cert.pem" in archive.parts and not (in_folder(new.tls_cert, ETC) and in_folder(new.tls_key, ETC)):
            raise ctl.Failure(T("the certificate would be written outside %s", "인증서 위치가 %s 밖입니다") % ETC)
        check_space(new.data_dir, os.path.getsize(archive.data))
        m = archive.manifest
        print(T("Backup of %s, made %s with srvmon %s, %d server(s).", "%s 서버의 백업입니다. 만든 때 %s, srvmon %s, 서버 %d대.")
              % (repr(str(m.get("host"))[:100]), time.strftime("%Y-%m-%d %H:%M", time.localtime(int(m.get("time", 0)))),
                 repr(str(m.get("version"))[:40]), len(new.nodes)))
        say("Restore only backups that you made yourself. Whoever made this file decides who can log in here, who may\n"
            "switch servers off, and which servers this one talks to.",
            "직접 만든 백업만 복원하세요. 이 파일을 만든 사람이 누가 로그인할 수 있는지, 누가 서버를 끌 수 있는지,\n"
            "어느 서버와 연결하는지를 정하게 됩니다.")
        own_key = ctl.as_service(current, ["cat", os.path.join(current.data_dir, ".ssh", "id_ed25519")]).stdout.encode()
        codes = sorted(n[5:] for n in archive.parts if n.startswith("totp/"))
        show_differences(security_view(current, key_name(own_key), totp_users(current)),
                         security_view(new, key_name(archive.ssh.get("id_ed25519")), codes))
        say("Settings, certificate, SSH key, phone codes and history here are replaced by those of the backup.\n"
            "What is here now is saved first.",
            "이 서버의 설정, 인증서, SSH 열쇠, 휴대폰 코드, 기록을 백업의 것으로 바꿉니다.\n지금 있는 것은 먼저 따로 저장합니다.")
        confirm("Continue?", "계속할까요?", args.yes)
        before = automatic_backup(current, "before-restore", anyway=True)
        print(T("Saved the present state: %s", "지금 상태를 저장했습니다: %s") % before)
        return detached(lambda: put_restored(archive, before), RESTORE_LOG, False)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def put_restored(archive, before):
    new = archive.cfg
    run(["systemctl", "stop", "srvmon.service", "srvmon-helper.service"], 120)
    try:
        with open(archive.data, "rb") as f:
            problem = service_python(new, _UNPACK, [new.data_dir, _DATA_NAME.pattern], stdin=f)
        if problem:
            raise ctl.Failure(T("the data could not be put back: %s", "기록을 되돌리지 못했습니다: %s") % problem)
        gid = pwd.getpwnam(new.service_user).pw_gid
        if "cert.pem" in archive.parts:
            put(new.tls_key, archive.parts["key.pem"], gid, 0o640)
            put(new.tls_cert, archive.parts["cert.pem"], gid, 0o644)
        for name in totp_users(new):
            os.unlink(os.path.join(new.totp_dir, name))
        for name, content in archive.parts.items():
            if name.startswith("totp/"):
                os.makedirs(new.totp_dir, 0o700, exist_ok=True)
                put(os.path.join(new.totp_dir, name[5:]), content, 0, 0o600)
        put(ctl.CONF, archive.parts["srvmon.conf"], gid, 0o640)
    except BaseException:
        print(T("It stopped half way. To go back to the state before: sudo %s restore %s",
                "중간에 멈췄습니다. 이전 상태로 되돌리기: sudo %s restore %s") % (ctl.SELF, before))
        raise
    cfg = ctl.load()
    write_permissions(cfg)
    ctl.write_bundle(cfg, ctl.BUNDLE)
    run(["systemctl", "start", "srvmon-helper.service", "srvmon.service"], 60)
    problem = health(cfg)
    if problem:
        raise ctl.Failure(T("restored, but the service does not answer: %s\nTo go back: sudo %s restore %s",
                            "복원했지만 프로그램이 응답하지 않습니다: %s\n이전으로 되돌리기: sudo %s restore %s")
                          % (problem, ctl.SELF, before))
    print(T("Restored and running. Port %d. Everybody has to log in again. Check the servers: sudo %s doctor",
            "복원이 끝났고 정상 실행 중입니다. 포트 %d. 모두 다시 로그인해야 합니다. 서버 연결 확인: sudo %s doctor")
          % (cfg.port, ctl.SELF))


# ---------------------------------------------------------------- update

def differences(old, new):
    """-> (changed, added, removed) relative paths of program files"""
    def files(root):
        found = set()
        for item in PROGRAM_ITEMS:
            path = os.path.join(root, item)
            if os.path.isfile(path):
                found.add(item)
            for folder, dirs, names in os.walk(path):
                dirs[:] = [x for x in dirs if x != "__pycache__"]
                found.update(os.path.relpath(os.path.join(folder, n), root) for n in names if not n.endswith(".pyc"))
        return found

    a, b = files(old), files(new)
    changed = sorted(f for f in a & b if not filecmp.cmp(os.path.join(old, f), os.path.join(new, f), shallow=False))
    return changed, sorted(b - a), sorted(a - b)


def git_pull(source):
    """As the owner of the folder, never as root: a repository can make git run programs."""
    owner = pwd.getpwuid(os.stat(source).st_uid)
    say("Fetching the newest version (git pull) ...", "최신 버전을 받아 옵니다 (git pull) ...")
    argv = ["git", "-C", source, "pull", "--ff-only"]
    r = ctl.run_as(owner, argv) if owner.pw_uid else subprocess.run(argv)
    if r.returncode:
        raise ctl.Failure(T("the download failed (see above). Nothing was changed.", "받아 오지 못했습니다(위 내용 참고). 바뀐 것은 없습니다."))


def previous():
    """The complete copy of the program before an update. It exists only while an update is not finished."""
    return ctl.APP + ".previous"


def update_state():
    """-> {"old", "new", "backup"} of an update that was cut off, or None."""
    try:
        with open(os.path.join(previous(), "state.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"old": version_in(os.path.join(previous(), "app")), "new": None, "backup": None} \
            if os.path.isdir(os.path.join(previous(), "app")) else None


def lock_update():
    """One update at a time. The lock is passed on to install.sh: if only srvmonctl was killed, the installer
    may still be at work, and nothing may touch the program before it has ended. -> open file"""
    f = open("/run/srvmon-update.lock", "w")
    for attempt in range(120):
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if attempt == 4:
                say("Another update is still at work. Waiting for it ...", "다른 업데이트가 아직 진행 중입니다. 기다립니다 ...")
            time.sleep(0.5)
    raise ctl.Failure(T("another update is still running; see %s", "다른 업데이트가 아직 실행 중입니다. %s 를 보세요") % UPDATE_LOG)


def finish_interrupted(yes):
    """An earlier update was cut off (power failure, killed). Bring things to one of the two versions."""
    state = update_state()
    if state is None:
        return
    print(T("An earlier update (%s -> %s) was cut off before its end.", "이전 업데이트(%s -> %s)가 끝나기 전에 중단됐습니다.")
          % (state.get("old"), state.get("new")))
    if version_in(ctl.APP) == state.get("new"):
        # What answers now may still be the old program in memory.
        run(["systemctl", "restart", "srvmon-helper.service", "srvmon.service"], 120)
    if version_in(ctl.APP) == state.get("new") and not health(ctl.load()):
        say("The new version is completely installed and answers. Only tidying up is left.",
            "새 버전이 다 설치됐고 정상 응답합니다. 뒷정리만 합니다.")
        drop_previous()
        return
    confirm("Put the version before it back now?", "그 전 버전으로 되돌릴까요?", yes)
    if detached(lambda: roll_back(state, T("cut off", "중단됨")), UPDATE_LOG, False) != BACK:
        raise ctl.Failure(T("that did not work; see above", "되돌리지 못했습니다. 위 내용을 보세요"))
    print("")


BACK = 4        # exit status: the version before is back and answers


def drop_previous():
    """First out of the way in one step, so that a half-deleted copy is never taken for a whole one."""
    trash = tempfile.mkdtemp(prefix="srvmon.trash.", dir=os.path.dirname(ctl.APP))
    if os.path.isdir(previous()):
        os.rename(previous(), os.path.join(trash, "x"))
    for path in [trash] + glob.glob(ctl.APP + ".trash.*") + glob.glob(ctl.APP + ".new.*") + glob.glob(ctl.APP + ".old.*"):
        shutil.rmtree(path, ignore_errors=True)


def keep_previous(state):
    """Copies program, units and srvmonctl. The final name appears only when everything is safely on the disk."""
    for path in glob.glob(ctl.APP + ".trash.*"):
        shutil.rmtree(path, ignore_errors=True)
    keep = tempfile.mkdtemp(prefix="srvmon.trash.", dir=os.path.dirname(ctl.APP))
    shutil.copytree(ctl.APP, os.path.join(keep, "app"), symlinks=True)
    for folder, names, source in (("units", UNIT_NAMES, UNITS), ("dropin", ("permissions.conf", "port.conf"), os.path.dirname(DROPIN))):
        os.mkdir(os.path.join(keep, folder))
        for name in names:
            if os.path.exists(os.path.join(source, name)):
                shutil.copy2(os.path.join(source, name), os.path.join(keep, folder, name))
    shutil.copy2(ctl.SELF, os.path.join(keep, "srvmonctl"))
    with open(os.path.join(keep, "state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.sync()
    os.rename(keep, previous())


def cmd_update(args):
    ctl.need_root()
    lock = lock_update()
    finish_interrupted(args.yes)
    cfg = ctl.load()
    source = os.path.realpath(args.folder) if args.folder else known_source()
    if not source or not os.path.isfile(os.path.join(source, "install.sh")):
        raise ctl.Failure(T("name the folder with the srvmon source, for example: sudo %s update ~/srvmon",
                            "srvmon 소스 폴더를 적어 주세요. 예: sudo %s update ~/srvmon") % ctl.SELF)
    if source == os.path.realpath(ctl.APP):
        raise ctl.Failure(T("that is the installed program itself", "그 폴더는 설치된 프로그램 자체입니다"))
    if args.pull:
        git_pull(source)
    old, new = version_in(ctl.APP), version_in(source)
    changed, added, removed = differences(ctl.APP, source)
    print(T("Source folder: %s", "소스 폴더: %s") % source)
    print(T("Installed version: %s, new version: %s", "설치된 버전: %s, 새 버전: %s") % (old, new))
    if not (changed or added or removed):
        say("The installed program is already the same.", "이미 같은 프로그램이 설치되어 있습니다.")
        if os.path.isdir(os.path.join(source, ".git")) and not args.pull:
            print(T("To fetch the newest version from the internet first: sudo %s update --pull",
                    "인터넷에서 최신 버전부터 받으려면: sudo %s update --pull") % ctl.SELF)
        return 0
    for title, names in ((T("changed", "바뀜"), changed), (T("new", "추가"), added), (T("gone", "없어짐"), removed)):
        if names:
            print("  %s %d: %s%s" % (title, len(names), ", ".join(names[:8]), " ..." if len(names) > 8 else ""))
    say("Settings, history, keys and certificate stay. The page is away for a few seconds and everybody has to\n"
        "log in again. If the new version does not work, the present one is put back.",
        "설정, 기록, 열쇠, 인증서는 그대로입니다. 몇 초 동안 화면이 끊기고 모두 다시 로그인해야 합니다.\n"
        "새 버전이 제대로 돌지 않으면 지금 버전으로 자동으로 되돌립니다.")
    confirm("Update now?", "지금 업데이트할까요?", args.yes)

    saved = automatic_backup(cfg, "before-update")
    print(T("Backup: %s", "백업: %s") % saved)
    state = {"old": old, "new": new, "backup": saved}
    status = detached(lambda: install_update(source, state, lock), UPDATE_LOG, True)
    return 1 if status == BACK else status


def install_update(source, state, lock):
    """In its own process. Ends with the new version, or with the old one again; the copy goes last."""
    installer = None
    try:
        keep_previous(state)
        # A session of its own, so that we decide when it ends.
        installer = subprocess.Popen(["/bin/sh", os.path.join(source, "install.sh"), "--yes"], start_new_session=True,
                                     pass_fds=(lock.fileno(),))
        rc = installer.wait()
        problem = health(ctl.load()) if rc == 0 else "install.sh: exit %d" % rc
        if not problem:
            interruptions(False)
            drop_previous()
            print(T("\nUpdated: %s -> %s. Everything answers.", "\n업데이트 완료: %s -> %s. 정상 응답합니다.") % (state["old"], state["new"]))
            return 0
    except BaseException as e:
        interruptions(False)
        problem = str(e) or type(e).__name__
        if installer is not None and installer.poll() is None:
            try:
                os.killpg(installer.pid, signal.SIGTERM)
                installer.wait(20)
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                os.killpg(installer.pid, signal.SIGKILL)
            except OSError:
                pass
    interruptions(False)
    if not os.path.isdir(previous()):           # nothing had been touched yet
        drop_previous()
        raise ctl.Failure(T("not updated (%s); nothing was changed", "업데이트하지 않았습니다(%s). 바뀐 것은 없습니다") % problem)
    return roll_back(state, problem)


def roll_back(state, problem):
    """Puts the kept version back. May be repeated as often as necessary: the copy stays until the end."""
    print(T("\nThe new version is not used (%s). Putting version %s back ...",
            "\n새 버전을 쓰지 않습니다(%s). %s 버전으로 되돌립니다 ...") % (problem, state["old"]))
    sys.stdout.flush()
    put_back(previous(), state)
    problem = health(ctl.load())
    if problem:
        raise ctl.Failure(T("version %s is back, but does not answer either: %s. A copy of it stays in %s, the backup is %s",
                            "%s 버전으로 되돌렸지만 역시 응답하지 않습니다: %s. 사본은 %s, 백업 파일은 %s")
                          % (state["old"], problem, previous(), state["backup"]))
    drop_previous()
    print(T("Not updated: version %s is back and running. The messages above say why (also in %s).",
            "업데이트하지 못해 %s 버전으로 되돌렸고, 정상 실행 중입니다. 이유는 위 내용에 있습니다(%s 에도 저장됨).")
          % (state["old"], UPDATE_LOG))
    return BACK


def put_databases_back(state):
    """The new version may have changed the databases in ways the old one does not know. So the old one gets
    them as it left them. Called while the services are stopped."""
    cfg, path = ctl.load(), state.get("backup")
    if not path or not os.path.exists(path):
        say("There is no backup from before the update, so the history stays as the new version left it.",
            "업데이트 전 백업이 없어서 기록은 새 버전이 남긴 그대로 둡니다.")
        return
    since = time.time() - os.path.getmtime(path)
    if since > 900:             # cut off long ago: the new version may have recorded a lot
        print(T("What was recorded since is kept in %s", "그 뒤의 기록은 여기에 따로 보관합니다: %s")
              % automatic_backup(cfg, "before-restore", anyway=True))
    folder = tempfile.mkdtemp(prefix=".restore-", dir=BACKUPS)
    try:
        with open(Archive(path, folder).data, "rb") as f:
            problem = service_python(cfg, _UNPACK, [cfg.data_dir, _DATABASE.pattern], stdin=f)
        if problem:
            raise ctl.Failure(T("the history could not be put back: %s", "기록을 되돌리지 못했습니다: %s") % problem)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print(T("The history is as it was before the update; the last %d minute(s) are missing.",
            "기록은 업데이트 직전 상태로 되돌렸습니다. 마지막 %d분의 기록은 빠집니다.") % max(1, round(since / 60 + 0.5)))


def put_back(keep, state):
    run(["systemctl", "stop", "srvmon.service", "srvmon-helper.service"], 120)
    put_databases_back(state)
    copy = tempfile.mkdtemp(prefix="srvmon.trash.", dir=os.path.dirname(ctl.APP))
    shutil.copytree(os.path.join(keep, "app"), os.path.join(copy, "app"), symlinks=True)
    if os.path.isdir(ctl.APP):
        os.rename(ctl.APP, os.path.join(copy, "failed"))
    os.rename(os.path.join(copy, "app"), ctl.APP)
    for name in UNIT_NAMES:
        old, here = os.path.join(keep, "units", name), os.path.join(UNITS, name)
        if os.path.exists(old):
            shutil.copy2(old, here)
        elif os.path.exists(here):              # came with the new version
            run(["systemctl", "disable", "--now", name], 60)
            os.unlink(here)
    folder = os.path.dirname(DROPIN)
    for name in ("permissions.conf", "port.conf"):
        if os.path.exists(os.path.join(keep, "dropin", name)):
            os.makedirs(folder, exist_ok=True)
            shutil.copy2(os.path.join(keep, "dropin", name), os.path.join(folder, name))
        elif os.path.exists(os.path.join(folder, name)):
            os.unlink(os.path.join(folder, name))
    shutil.copy2(os.path.join(keep, "srvmonctl"), ctl.SELF + ".new")
    os.rename(ctl.SELF + ".new", ctl.SELF)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "restart", "srvmon-helper.service", "srvmon.service"], 120)


# ---------------------------------------------------------------- notify-test

_NOTIFY = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from srvmon import config, notify
print("RESULT " + json.dumps(notify.Notifier(config.load(sys.argv[2])).test()))
'''


def cmd_notify_test(args):
    ctl.need_root()
    cfg = ctl.load()
    if not (cfg.notify_smtp_host or cfg.notify_webhook_url or cfg.notify_telegram_token):
        raise ctl.Failure(T("no way to send is set up. Fill in [notify] in %s; the file explains each line.",
                            "보낼 방법이 설정되지 않았습니다. %s 의 [notify] 를 채우세요. 줄마다 설명이 있습니다.") % ctl.CONF)
    say("Sending a test message ...", "시험 메시지를 보내는 중입니다 ...")
    try:
        r = ctl.as_service(cfg, ["/usr/bin/python3", "-I", "-c", _NOTIFY, ctl.APP, ctl.CONF], timeout=180)
        found = re.search(r"^RESULT (.*)$", r.stdout, re.M)
        results = json.loads(found.group(1))
    except (subprocess.TimeoutExpired, AttributeError, ValueError):
        raise ctl.Failure(T("the test did not run to the end", "시험이 끝까지 진행되지 않았습니다"))
    for item in results:
        print("[%s] %s: %s" % (T("ok", "성공") if item["ok"] else T("FAILED", "실패"), item["channel"], item["message"]))
    if all(item["ok"] for item in results):
        say("Accepted by the other side. Now look whether it really arrived (for mail, also in the spam folder).",
            "상대 서비스가 받았습니다. 실제로 도착했는지 확인하세요(메일은 스팸함도).")
        return 0
    print(T("Correct [notify] in %s and try again.", "%s 의 [notify] 를 고친 뒤 다시 하세요.") % ctl.CONF)
    return 1


# ---------------------------------------------------------------- totp

def totp_users(cfg):
    try:
        return sorted(n for n in os.listdir(cfg.totp_dir) if _TOTP_NAME.match("totp/" + n))
    except OSError:
        return []


def cmd_totp(args):
    from srvmon import totp
    ctl.need_root()
    cfg = ctl.load()
    if args.action == "list":
        users = totp_users(cfg)
        for name in users:
            try:
                pwd.getpwnam(name)
                print(name)
            except KeyError:
                print(T("%s (no such account any more)", "%s (계정이 없어졌습니다)") % name)
        if not users:
            say("Nobody has a phone code yet.", "아직 휴대폰 코드를 만든 사람이 없습니다.")
        if cfg.totp == "off":
            print(T("Codes are not asked for at the moment (totp = off under [auth] in %s).",
                    "지금은 코드를 묻지 않습니다(%s 의 [auth] 에서 totp = off).") % ctl.CONF)
        return
    if not args.user:
        raise ctl.Failure(T("name the account: totp %s USER", "계정 이름을 적으세요: totp %s 계정") % args.action)
    try:
        user = pwd.getpwnam(args.user).pw_name
    except KeyError:
        if args.action == "add":
            raise ctl.Failure(T("there is no Linux account %s here", "이 서버에 %s 라는 Linux 계정이 없습니다") % args.user)
        user = args.user
    try:
        if args.action == "remove":
            if not totp.remove_secret(cfg.totp_dir, user):
                raise ctl.Failure(T("%s has no phone code", "%s 계정에는 휴대폰 코드가 없습니다") % user)
            print(T("Removed the phone code of %s.", "%s 계정의 휴대폰 코드를 지웠습니다.") % user)
            if cfg.totp != "off":
                say("Until a new one is made, this person cannot log in where a code is asked for.",
                    "새로 만들 때까지 이 사람은 코드가 필요한 곳에서 로그인할 수 없습니다.")
            return
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ctl.Failure(T("this has to be run on a terminal, because it shows a secret and asks for a code",
                                "비밀 키를 보여 주고 코드를 물어봐야 하므로 터미널에서 직접 실행해야 합니다"))
        if totp.load_secret(cfg.totp_dir, user) and not ctl.ask_yes(
                T("%s has a phone code already. Make a new one? The old one stops working.",
                  "%s 계정에는 이미 휴대폰 코드가 있습니다. 새로 만들까요? 예전 것은 못 쓰게 됩니다.") % user, False):
            raise ctl.Failure(T("nothing was changed", "바뀐 것은 없습니다"))
        secret = totp.generate()
        show_secret(secret, user, totp.uri(secret, user, "srvmon"))
        step = None
        while step is None:
            code = ctl.ask(T("Code shown by the app (6 digits, Ctrl-C = cancel)", "앱에 나온 숫자 6자리 (Ctrl-C = 취소)"))
            step = totp.verify(secret, code)
            if step is None:
                say("  ! That code does not fit. Wait for the next one and try again. If it never fits, the clock of this\n"
                    "    server or of the phone is wrong (now here: %s)." % time.strftime("%H:%M:%S"),
                    "  ! 맞지 않습니다. 다음 숫자로 바뀌면 다시 해 보세요. 계속 안 맞으면 이 서버나 휴대폰의 시계가\n"
                    "    틀린 것입니다 (이 서버의 지금 시각: %s)." % time.strftime("%H:%M:%S"))
        totp.save_secret(cfg.totp_dir, user, secret)
    except totp.TotpError as e:
        raise ctl.Failure(str(e))
    print(T("Done. %s now logs in with the password and the code from the phone.",
            "끝났습니다. 이제 %s 계정은 비밀번호와 휴대폰 코드로 로그인합니다.") % user)
    if cfg.totp == "off":
        print(T("Codes are not asked for yet. To switch that on, set totp = external under [auth] in %s, then: sudo %s restart",
                "아직은 코드를 묻지 않습니다. 켜려면 %s 의 [auth] 에 totp = external 을 쓰고: sudo %s restart") % (ctl.CONF, ctl.SELF))


def show_secret(secret, user, address):
    import qr
    print(T("Phone code for %s\n"
            "   Install an authenticator app on the phone (Google Authenticator, Microsoft Authenticator, Aegis ...),\n"
            "   choose \"add\" there and scan this picture. Nobody else should see this screen.",
            "%s 계정의 휴대폰 코드 만들기\n"
            "   휴대폰에 인증 앱(Google Authenticator, Microsoft Authenticator, Aegis 등)을 설치하고\n"
            "   앱에서 '추가'를 눌러 아래 그림을 찍으세요. 다른 사람이 이 화면을 보지 않게 하세요.") % user)
    short = address.split("&algorithm=")[0]         # the rest are the defaults of every app
    columns, rows = shutil.get_terminal_size((80, 24))
    encoding = (sys.stdout.encoding or "").lower().replace("-", "")
    if len(short) <= qr.LIMIT and (columns or 80) >= 44 and encoding == "utf8":
        print("")
        print("\n".join("   " + line for line in qr.terminal(short)))
    print(T("\n   Without the camera: choose \"enter a setup key\" in the app, time based, and type\n       %s\n"
            "   Address for other programs:\n       %s\n",
            "\n   그림을 찍을 수 없으면 앱에서 '설정 키 입력'(시간 기준)을 골라 이것을 입력하세요\n       %s\n"
            "   다른 프로그램에 넣을 주소:\n       %s\n")
          % (" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)), address))


# ---------------------------------------------------------------- add-check, remove-check

_TRY = r'''
import json, os, shutil, sys, tempfile, time
sys.path.insert(0, sys.argv[1])
from srvmon import checks, config
folder = tempfile.mkdtemp(prefix="srvmon-check-")
try:
    path = os.path.join(folder, "conf")
    with open(path, "w", encoding="utf-8") as f:
        f.write("[server]\ndata_dir = %s\n" % folder + sys.stdin.buffer.read().decode("utf-8"))
    one = checks.Checks(config.load(path))
    one.start()
    end = time.time() + 75
    while time.time() < end:
        time.sleep(0.2)
        now = one.snapshot()[0]
        if now["checked"] is not None:
            break
    print("RESULT " + json.dumps(now))
    sys.stdout.flush()
    one.stop()
finally:
    shutil.rmtree(folder, ignore_errors=True)
'''


def try_check(cfg, section):
    try:
        r = ctl.as_service(cfg, ["/usr/bin/python3", "-I", "-c", _TRY, ctl.APP], input=section, timeout=120)
        return json.loads(re.search(r"^RESULT (.*)$", r.stdout, re.M).group(1))
    except (subprocess.TimeoutExpired, AttributeError, ValueError):
        return {"state": "unknown", "error": T("the test did not run", "시험을 실행하지 못했습니다"), "ms": None}


def cmd_add_check(args):
    ctl.need_root()
    cfg = ctl.load()
    guided = not args.target
    if guided:
        if args.yes or not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ctl.Failure(T("add-check needs NAME KIND TARGET (it asks for them only on a terminal)",
                                "add-check 뒤에 이름, 종류, 대상을 적으세요(터미널에서만 하나씩 물어봅니다)"))
        ask_check(cfg, args)
    if any(c.name == args.name for c in cfg.checks):
        raise ctl.Failure(T("there is a check named %s already", "%s(이)라는 점검이 이미 있습니다") % args.name)
    section = "\n[check:%s]\nkind = %s\ntarget = %s\n" % (args.name, args.kind, args.target)
    for key in ("label", "interval"):
        if getattr(args, key):
            section += "%s = %s\n" % (key, getattr(args, key))
    if any(ord(c) < 32 for c in section.replace("\n", "")) or section.count("\n") != len(section.strip().splitlines()) + 1:
        raise ctl.Failure(T("control characters are not possible", "쓸 수 없는 글자가 있습니다"))
    with ctl.ConfLock():
        text = ctl.read_conf().rstrip("\n") + "\n" + section
        ctl.write_conf(text, dry=True)              # complains about a wrong value before anything is tried
    say("Trying it once ...", "한 번 시험해 봅니다 ...")
    result = try_check(cfg, section)
    if args.kind == "ping" and result["state"] == "unknown" and "CAP_NET_RAW" in needed_capabilities(config_of(section)):
        # An older system: the service gets the permission to ping further down. Root has it already.
        start = time.time()
        rc, _ = run(["ping", "-n", "-c", "1", "-W", "5", args.target], 10)
        result = {"state": "down" if rc else "up", "ms": int((time.time() - start) * 1000), "error": T("no answer", "응답이 없습니다")}
    if result["state"] == "up":
        print(T("It works (%s ms).", "정상입니다 (%s ms).") % result["ms"])
    else:
        print(T("It does not work at the moment: %s", "지금은 안 됩니다: %s") % result["error"])
        if not args.yes:
            confirm("Add it anyway?", "그래도 추가할까요?", False)
    with ctl.ConfLock():
        ctl.write_conf(ctl.read_conf().rstrip("\n") + "\n" + section)
    print(T("Added the check %s.", "%s 점검을 추가했습니다.") % args.name)
    apply_conf()


def config_of(section):
    """The conf object for some lines of conf; raises ConfigError."""
    fd, path = tempfile.mkstemp(prefix="srvmon-check-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(section)
        return config.load(path)
    finally:
        os.unlink(path)


def ask_check(cfg, args):
    say("Watch a service (web page, database, network device)\n"
        "   A value in [ ] is used when you just press Enter. Ctrl-C stops; nothing is changed before the end.\n"
        "\n1. What kind?\n"
        "   1 = web page: does it open, is its certificate still valid\n"
        "   2 = port: does a program answer there (database, mail, SSH ...)\n"
        "   3 = ping: is the device on the network at all (router, printer ...)",
        "서비스 점검 추가 (웹 페이지, 데이터베이스, 네트워크 장비)\n"
        "   [ ] 안의 값은 그냥 Enter를 누르면 쓰입니다. Ctrl-C를 누르면 멈추고, 끝나기 전에는 아무것도 바뀌지 않습니다.\n"
        "\n1. 무엇을 점검할까요?\n"
        "   1 = 웹 페이지: 열리는지, 인증서 기간이 남았는지\n"
        "   2 = 포트: 프로그램이 응답하는지 (데이터베이스, 메일, SSH 등)\n"
        "   3 = ping: 장비가 네트워크에 살아 있는지 (공유기, 프린터 등)")
    kinds = {"1": "http", "2": "tcp", "3": "ping"}
    args.kind = kinds[ctl.ask(T("   1, 2 or 3", "   1, 2, 3 중 하나"), "1", lambda v: None if v in kinds else
                              T("Type 1, 2 or 3.", "1, 2, 3 중 하나를 입력하세요."))]
    example = {"http": "https://www.example.org/", "tcp": "192.0.2.20:5432", "ping": "192.0.2.1"}[args.kind]

    def valid(**kw):
        """The program's own rules for the conf decide what is right."""
        values = dict({"name": "x", "kind": args.kind, "target": example}, **kw)
        try:
            config_of("[check:%s]\n" % values.pop("name") + "".join("%s = %s\n" % kv for kv in values.items()))
            return None
        except (config.ConfigError, UnicodeEncodeError):
            return T("That is not possible here. Look at the example.", "여기에 쓸 수 없는 값입니다. 예시를 보고 다시 입력하세요.")

    print(T("\n2. Address.  Example: %s", "\n2. 주소.  예: %s") % example)
    args.target = ctl.ask(T("   Address", "   주소"), "", lambda v: valid(target=v))
    names = {c.name for c in cfg.checks}
    host = re.sub(r"^[a-z]+://|[/:?].*$", "", args.target)
    default = re.sub(r"^www\.", "", host) if re.search(r"[a-z]", host) else args.kind
    default = next(n for n in [default] + ["%s-%d" % (default, i) for i in range(2, 1000)]
                   if n not in names and config.NAME_RE.match(n))
    say("\n3. Name\n   Letters, digits, . - and _.", "\n3. 이름\n   영문, 숫자, ., -, _ 만 쓸 수 있습니다.")
    args.name = ctl.ask(T("   Name", "   이름"), default, lambda v: T("That name is taken.", "이미 쓰는 이름입니다.") if v in names
                        else valid(name=v))
    say("\n4. Description shown on the page (optional)", "\n4. 화면에 보일 설명 (없어도 됨)")
    args.label = ctl.ask(T("   Description (Enter = none)", "   설명 (없으면 Enter)"), "", lambda v: valid(label=v) if v else None)
    print("")


def apply_conf():
    """Use the new conf without signing anybody out, if that is enough."""
    if write_permissions(ctl.load()):
        ctl.restart()
    else:
        ctl.reload_services()


def cmd_remove_check(args):
    ctl.need_root()
    if not any(c.name == args.name for c in ctl.load().checks):
        raise ctl.Failure(T("there is no check %s", "%s(이)라는 점검은 없습니다") % args.name)
    with ctl.ConfLock():
        ctl.write_conf(ctl.without_section(ctl.read_conf(), "check", args.name))
    print(T("Removed the check %s.", "%s 점검을 뺐습니다.") % args.name)
    apply_conf()


# ---------------------------------------------------------------- terminal, main-power

def set_value(text, section, key, value):
    """text of the conf with "key = value" in [section]: changed where it stands, else put below its
    commented example or the section title. Everything else stays as it is."""
    lines = text.splitlines(True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    new, inside, title, example, examples = "%s = %s\n" % (key, value), False, None, None, False
    for i, line in enumerate(lines):
        header = re.match(r"\[(.+)\]", line)
        if header:
            inside = header.group(1) == section
            if inside:
                title, examples = i, True
        elif re.match(r"#\s*\[", line):
            examples = False                # what follows belongs to an example of another section
        elif inside:
            if re.match(r"%s\s*[=:]" % re.escape(key), line, re.I):
                lines[i] = new
                return "".join(lines)
            if examples and example is None and re.match(r"#\s*%s\s*=" % re.escape(key), line):
                example = i
    if title is None:
        return "".join(lines) + "\n[%s]\n%s" % (section, new)
    lines.insert((title if example is None else example) + 1, new)
    return "".join(lines)


def sshd_settings():
    """{name: [values]} of this machine's SSH server as "sshd -T" prints them; {} if that does not work."""
    program = shutil.which("sshd", path="/usr/sbin:/usr/local/sbin:/sbin:/usr/bin")
    if not program:
        return {}
    for extra in ([], ["-C", "user=root,host=localhost,addr=127.0.0.1"]):   # needed by old versions with "Match"
        rc, text = run([program, "-T"] + extra)
        if rc == 0:
            found = {}
            for line in text.splitlines():
                name, _, value = line.partition(" ")
                found.setdefault(name.lower(), []).append(value.strip())
            return found
    return {}


def listening(port, address="127.0.0.1"):
    """Does something listen on this port here? Read from the kernel, without connecting: since OpenSSH 9.8 a server
    shuts out addresses that connect a few times without logging in, and then nobody gets in from here."""
    wanted = {"%08X" % int.from_bytes(socket.inet_aton(address), sys.byteorder), "00000000", "0" * 32}
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                for line in f.readlines()[1:]:
                    fields = line.split()
                    here, _, number = fields[1].partition(":")
                    if fields[3] == "0A" and int(number, 16) == port and here in wanted:
                        return True
        except OSError:
            pass
    return False


def own_ssh_port(cfg):
    """-> (port of this machine's SSH server on 127.0.0.1, does anything listen there)"""
    ports = [int(p) for p in sshd_settings().get("port", []) if p.isdigit()]
    for port in sorted(set(ports), key=ports.index) + [cfg.main.ssh_port, 22]:
        if listening(port):
            return port, True
    return (ports or [cfg.main.ssh_port])[0], False


def admin_accounts(cfg):
    """Who is administrator on the page, as far as /etc/group tells. root only if it may log in at all."""
    names = {"root"}
    for group in cfg.admin_groups:
        try:
            entry = grp.getgrnam(group)
        except KeyError:
            continue
        names.update(entry.gr_mem)
        names.update(p.pw_name for p in pwd.getpwall() if p.pw_gid == entry.gr_gid)
    return sorted(names if cfg.allow_root else names - {"root"})


def switch(args, section, key, now, texts):
    """Common part of "terminal" and "main-power". texts(cfg): {on/off: (en, ko)}"""
    ctl.need_root()
    cfg = ctl.load()
    on = args.state == "on"
    port, answers = own_ssh_port(cfg)
    if now(cfg) == on and (port == cfg.main.ssh_port or not answers):
        say("It is %s already. Nothing was changed." % args.state,
            "이미 %s 있습니다. 바뀐 것은 없습니다." % ("켜져" if on else "꺼져"))
        return 0
    en, ko = texts(cfg)[args.state]
    people = ", ".join(admin_accounts(cfg)) or "-"
    say(en.replace("@PEOPLE@", people), ko.replace("@PEOPLE@", people))
    print("")
    confirm("Switch it %s?" % args.state, "%s까요?" % ("켤" if on else "끌"), args.yes)
    with ctl.ConfLock():
        text = set_value(ctl.read_conf(), section, key, "yes" if on else "no")
        if answers and port != cfg.main.ssh_port:
            text = set_value(text, "main", "ssh_port", port)
            print(T("This server's SSH uses port %d; written to [main] ssh_port.",
                    "이 서버의 SSH는 %d번 포트를 씁니다. [main] ssh_port 에 적었습니다.") % port)
        ctl.write_conf(text)
    ctl.reload_services()
    say("Switched %s." % args.state, "%s습니다." % ("켰" if on else "껐"))
    return 0


def terminal_texts(cfg):
    if not cfg.proxy_public_host:
        outside = ("No access from outside is set up. People who come in through a VPN count as inside.",
                   "외부 접속은 설정돼 있지 않습니다. VPN으로 들어온 사람은 내부 사용자로 봅니다.")
    elif not cfg.terminal_external:
        outside = ("From outside ([proxy]) it stays closed. People who come in through a VPN count as inside.",
                   "외부 접속([proxy])에서는 막혀 있습니다. VPN으로 들어온 사람은 내부 사용자로 봅니다.")
    elif cfg.proxy_read_only:
        outside = ("From outside it stays closed as long as [proxy] read_only = yes, although [terminal] external = yes.",
                   "외부 접속에서는 [proxy] read_only = yes 인 동안 막혀 있습니다([terminal] external = yes 는 이미 켜져 있음).")
    else:
        outside = ("IT WILL ALSO BE OPEN FROM OUTSIDE for administrators with a phone code: [terminal] external = yes is set.",
                   "★ 외부 접속에서도 열립니다(휴대폰 코드로 로그인한 관리자). 설정에 [terminal] external = yes 가 있습니다.")
    return {
        "on": ("Browser terminal: administrators get a command line of the main server and every sub node on the page.\n"
               "  Who: srvmon administrators (now: @PEOPLE@). Each signs in there with their own account and password\n"
               "       of that machine, and can do there what that account may do. srvmon adds no rights.\n"
               "  Recorded: who opened a terminal, where, as which account, when and how long. Not what was typed.\n"
               "  Risk: anybody at an administrator's unlocked screen can use an open terminal. It closes by itself after\n"
               "        %d minutes without a key press.\n"
               "  Outside: %s" % (cfg.terminal_idle_minutes, outside[0]),
               "브라우저 터미널: 관리자가 웹 화면에서 메인 서버와 하부 서버의 명령 창(터미널)을 열 수 있게 됩니다.\n"
               "  쓸 수 있는 사람: srvmon 관리자 (지금: @PEOPLE@). 그 서버의 자기 계정과 비밀번호로 한 번 더 로그인하고,\n"
               "       그 계정이 원래 할 수 있는 일만 할 수 있습니다. srvmon이 권한을 더 주지는 않습니다.\n"
               "  남는 기록: 누가, 언제, 어느 서버를, 어떤 계정으로, 얼마 동안 열었는지. 입력한 내용은 남기지 않습니다.\n"
               "  위험: 관리자가 화면을 잠그지 않고 자리를 비우면 다른 사람이 열린 터미널을 쓸 수 있습니다.\n"
               "       %d분 동안 입력이 없으면 저절로 닫힙니다.\n"
               "  밖에서: %s" % (cfg.terminal_idle_minutes, outside[1])),
        "off": ("Terminals that are open now are closed at once. Programs running in them may stop.",
                "지금 열려 있는 터미널도 바로 닫힙니다. 그 안에서 돌던 프로그램은 멈출 수 있습니다.")}


def cmd_terminal(args):
    rc = switch(args, "terminal", "enabled", lambda cfg: cfg.terminal_enabled, terminal_texts)
    if args.state == "on":
        cfg = ctl.load()
        d = Doctor()
        terminal_doctor(d, cfg)
        if d.problems:
            return 1
    return rc


def cmd_main_power(args):
    return switch(args, "power", "allow_main_power", lambda cfg: cfg.allow_main_power, lambda cfg: {
        "on": ("Shutdown and restart of this main server from the page.\n"
               "  Who: srvmon administrators (now: @PEOPLE@), after typing their password again.\n"
               "  SHUTDOWN CANNOT BE UNDONE FROM THE PAGE: the page goes off together with this server. Somebody then has to\n"
               "  press the power button, or use its remote management (iDRAC, iLO, IPMI).\n"
               "  Everything else that runs here stops too, for everybody.",
               "이 메인 서버를 웹 화면에서 끄거나 다시 시작할 수 있게 됩니다.\n"
               "  쓸 수 있는 사람: srvmon 관리자 (지금: @PEOPLE@). 누를 때 비밀번호를 한 번 더 입력합니다.\n"
               "  ★ 한번 끄면 웹 화면으로는 다시 켤 수 없습니다. 이 화면도 서버와 함께 꺼지기 때문입니다. 누군가 전원 버튼을\n"
               "    직접 누르거나 원격 전원 장치(iDRAC, iLO, IPMI)를 써야 합니다.\n"
               "  이 서버에서 돌고 있는 다른 사람들의 작업과 서비스도 모두 멈춥니다."),
        "off": ("This main server can then no longer be shut down or restarted from the page. The sub nodes stay as they are.",
                "이 메인 서버는 웹 화면에서 끄거나 다시 시작할 수 없게 됩니다. 하부 서버는 그대로입니다.")})


def knock(cfg, address, port, hosts_file, alias):
    """One connection that tries no login, but tells everything the terminal depends on.
    -> (ways to log in, None) or (None, what went wrong). One only: see listening()."""
    person = os.environ.get("SUDO_USER", "")
    try:
        r = ctl.as_service(cfg, ["ssh", "-F", "/dev/null", "-T", "-p", str(port),
                                 "-l", person if config.USER_RE.match(person) else "root",
                                 "-o", "BatchMode=yes", "-o", "PreferredAuthentications=none", "-o", "PubkeyAuthentication=no",
                                 "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + hosts_file,
                                 "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no"]
                           + (["-o", "HostKeyAlias=" + alias] if alias else [])
                           + ["-o", "ConnectTimeout=%d" % cfg.ssh_timeout, "--", address, "true"], timeout=cfg.ssh_timeout + 10)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    found = re.search(r"Permission denied \(([a-z0-9,@.-]+)\)", r.stderr)
    if found:
        return set(found.group(1).split(",")), None
    if "host key" in r.stderr.lower():
        return None, "host key"
    lines = [l for l in r.stderr.splitlines() if l.strip()] or ["?"]
    return None, "".join(c for c in lines[-1] if c.isprintable())[:200]


def knock_here(cfg, port):
    """knock() at this machine's own SSH server. It must show one of the keys in /etc/ssh that the service can read."""
    fd, path = tempfile.mkstemp(prefix="srvmon-keys-")
    try:
        with os.fdopen(fd, "w") as out:
            for name in glob.glob("/etc/ssh/ssh_host_*_key.pub"):
                r = ctl.as_service(cfg, ["cat", name])
                if r.returncode == 0 and len(r.stdout.split()) > 1:
                    out.write("srvmon-main %s %s\n" % tuple(r.stdout.split()[:2]))
        os.chmod(path, 0o644)
        return knock(cfg, "127.0.0.1", port, path, "srvmon-main")
    finally:
        os.unlink(path)


def terminal_doctor(d, cfg):
    """Is the terminal on, and can it reach this machine and ask for a password everywhere?"""
    what = T("terminal", "터미널")
    if not cfg.terminal_enabled:
        d.ok(what, T("off. Switch on: sudo %s terminal on", "꺼짐. 켜기: sudo %s terminal on") % ctl.SELF)
        return
    port, answers = own_ssh_port(cfg)
    if not answers:
        d.bad(what, T("on, but this server's own SSH does not answer on 127.0.0.1 port %d",
                      "켜져 있지만 이 서버의 SSH가 127.0.0.1 포트 %d에서 응답하지 않습니다") % port,
              "sudo systemctl enable --now sshd   (Ubuntu: ssh)")
        return
    if port != cfg.main.ssh_port:
        d.bad(what, T("on, but SSH here uses port %d and the settings say %d", "켜져 있지만 이 서버의 SSH는 %d번 포트인데 설정에는 %d번입니다")
              % (port, cfg.main.ssh_port), "sudo %s terminal on" % ctl.SELF)
        return
    ways, problem = knock_here(cfg, port)
    if problem == "host key":
        d.bad(what, T("on, but this server's SSH shows none of the keys in /etc/ssh/ssh_host_*_key.pub that srvmon can read",
                      "켜져 있지만 이 서버의 SSH가 보여 주는 열쇠가 /etc/ssh/ssh_host_*_key.pub (srvmon이 읽을 수 있는 것)에 없습니다"),
              "ls -l /etc/ssh/ssh_host_*_key.pub; sudo sshd -T | grep -i hostkey")
        return
    if problem:
        d.bad(what, T("on, but this server's SSH does not accept the connection: %s", "켜져 있지만 이 서버의 SSH가 연결을 받지 않습니다: %s") % problem,
              T("after failed logins it may refuse for some minutes. Otherwise: sudo journalctl -t sshd -n 20",
                "로그인에 여러 번 실패한 뒤라면 몇 분 동안 거절할 수 있습니다. 아니라면: sudo journalctl -t sshd -n 20"))
        return
    hosts_file = os.path.join(cfg.data_dir, ".ssh", "known_hosts")
    subs = cfg.nodes[1:]
    offered = [ways]
    if subs:
        with ThreadPoolExecutor(min(16, len(subs))) as pool:
            offered += [w for w, _ in pool.map(lambda n: knock(cfg, n.address, n.ssh_port, hosts_file, None), subs)]
    no_password = [n.name for n, w in zip(cfg.nodes, offered) if w is not None and not w & {"password", "keyboard-interactive"}]
    if no_password:
        d.hint(what, T("on, but these servers accept SSH keys only, so nobody can sign in there: %s",
                       "켜져 있지만 다음 서버는 SSH 열쇠로만 로그인을 받아 터미널을 쓸 수 없습니다: %s") % ", ".join(no_password),
               T("PasswordAuthentication yes in the SSH settings there, if your rules allow it",
                 "보안 규칙에 어긋나지 않으면 그 서버의 SSH 설정에서 PasswordAuthentication yes"))
    if cfg.terminal_external:
        d.hint(what, T("also open from outside (with a phone code, and only if [proxy] read_only = no)",
                       "외부 접속에서도 열 수 있습니다(휴대폰 코드 필요, [proxy] read_only = no 일 때만)"),
               T("close it unless it is really needed: external = no under [terminal]", "꼭 필요하지 않으면 [terminal] 의 external = no 로 막으세요"))
    if not no_password:
        d.ok(what, T("on for administrators (%s); SSH here answers on port %d", "켜짐. 관리자(%s)만 씁니다. 이 서버의 SSH는 %d번 포트에서 응답합니다")
             % (", ".join(admin_accounts(cfg)) or "-", port))


# ---------------------------------------------------------------- command line

def add_commands(sub, language):
    def command(name, text, func, **kw):
        a = sub.add_parser(name, parents=[language], help=text, **kw)
        a.set_defaults(func=func)
        return a

    command("doctor", "look at everything at once and say what to do", cmd_doctor)
    a = command("backup", "save settings, keys, phone codes and history in one file", cmd_backup)
    a.add_argument("file", nargs="?", metavar="FILE", help="default: a dated file in %s" % BACKUPS)
    a = command("restore", "put a backup back", cmd_restore)
    a.add_argument("file", metavar="FILE")
    a.add_argument("--yes", action="store_true")
    a = command("update", "install a newer version; goes back by itself if that fails", cmd_update)
    a.add_argument("folder", nargs="?", metavar="FOLDER", help="srvmon source (default: the one installed from last)")
    a.add_argument("--pull", action="store_true", help="first fetch the newest version with git pull")
    a.add_argument("--yes", action="store_true")
    command("notify-test", "send a test message through every channel of [notify]", cmd_notify_test)
    a = command("totp", "phone codes for logging in", cmd_totp)
    a.add_argument("action", choices=("add", "remove", "list"))
    a.add_argument("user", nargs="?", metavar="USER")
    a = command("add-check", "watch a web page, port or device; without arguments it asks step by step", cmd_add_check)
    a.add_argument("name", nargs="?", metavar="NAME")
    a.add_argument("kind", nargs="?", choices=("http", "tcp", "ping"), metavar="KIND", help="http, tcp or ping")
    a.add_argument("target", nargs="?", metavar="TARGET", help="https://..., host:port or host")
    a.add_argument("--label")
    a.add_argument("--interval", type=int, metavar="SECONDS")
    a.add_argument("--yes", action="store_true", help="add it even if it does not work at the moment")
    a = command("remove-check", "stop watching a service", cmd_remove_check)
    a.add_argument("name", metavar="NAME")
    a = command("terminal", "command line of the servers on the page, for administrators", cmd_terminal)
    a.add_argument("state", choices=("on", "off"))
    a.add_argument("--yes", action="store_true")
    a = command("main-power", "allow shutdown and restart of this main server from the page", cmd_main_power)
    a.add_argument("state", choices=("on", "off"))
    a.add_argument("--yes", action="store_true")
    command("permissions", "used by install.sh: permissions of the web service for this conf", cmd_permissions)
    command("health", "used by install.sh: does the service answer", cmd_health)
