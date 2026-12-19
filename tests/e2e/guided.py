"""Drives "srvmonctl add-node" (guided mode) like a person at a terminal; runs inside the main-node container
as the admin alice. Usage: guided.py SCENARIO [VALUE...]. Standard library only.
TRANSCRIPT=1 prints everything that appeared on the screen."""
import base64
import hashlib
import hmac
import os
import pty
import re
import select
import signal
import struct
import sys
import time

CTL = "/usr/local/bin/srvmonctl"
LOCAL, NODE = "Alice-pw 1", "Node-pw 1"     # alice's password on the main node and on the sub nodes
failed = 0


def check(what, good, detail=""):
    global failed
    print("%s - guided: %s%s" % ("ok" if good else "FAIL", what, "" if good else ": " + str(detail)[-1500:]))
    sys.stdout.flush()
    failed += not good


class Lost(Exception):
    pass


class Screen(object):
    def __init__(self, lang=None, user=True, args=("add-node",)):
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "xterm", "HOME": os.path.expanduser("~")}
        if lang:
            env["LANG"] = lang
        argv = [CTL] + list(args)
        if user:
            argv = ["sudo", "-k"] + argv
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvpe(argv[0], argv, env)
        self.text, self.mark = "", 0
        self.raw = b""
        if user:
            self.reply("assword", LOCAL)

    def read(self, seconds):
        if not select.select([self.fd], [], [], seconds)[0]:
            return True
        try:
            data = os.read(self.fd, 65536)
        except OSError:                 # the program has ended
            data = b""
        self.raw += data
        self.text = self.raw.decode("utf-8", "replace").replace("\r", "")
        return bool(data)

    def expect(self, wanted, seconds=60):
        """Waits for text that has not been seen yet."""
        end = time.time() + seconds
        while True:
            found = self.text.find(wanted, self.mark)
            if found >= 0:
                self.mark = found + len(wanted)
                return
            if time.time() > end or not self.read(1):
                if self.text.find(wanted, self.mark) >= 0:
                    continue
                raise Lost("waited for %r after: %s" % (wanted, self.text[-1200:]))

    def login(self, account, yes):
        """Account, then the first password prompt. Recent SSH servers turn an address away for a while
        after failed logins; then the program must say so, and waiting must help."""
        self.reply("]: ", account)
        for _ in range(8):
            end = time.time() + 60
            while "assword" not in self.text[self.mark:] and "    " not in self.text[self.mark:] and time.time() < end:
                self.read(1)
            if "assword" in self.text[self.mark:]:
                return
            print("# turned away for a while; waiting as told")
            self.expect("2~3분" if yes else "two or three minutes")
            self.expect("[Y/n]: ")
            time.sleep(20)
            self.type("")
            self.reply("]: ", account)
        raise Lost("turned away for good: " + self.text[-600:])

    def type(self, line):
        time.sleep(0.15)                # a person is not faster; password prompts switch the echo off first
        os.write(self.fd, line.encode("utf-8") + b"\n")

    def reply(self, prompt, line, seconds=60):
        self.expect(prompt, seconds)
        self.type(line)

    def interrupt(self):
        time.sleep(0.15)
        os.write(self.fd, b"\x03")

    def end(self):
        """-> exit status"""
        stop = time.time() + 60
        while self.read(1) and time.time() < stop:
            pass
        if time.time() >= stop:
            os.kill(self.pid, signal.SIGKILL)
            raise Lost("the program did not end: " + self.text[-1200:])
        if os.environ.get("TRANSCRIPT"):
            print(self.text)
        status = os.waitpid(self.pid, 0)[1]
        return os.WEXITSTATUS(status) if os.WIFEXITED(status) else -1


KO = "ko_KR.UTF-8"


def questions_ko(s, address, name="", label=""):
    s.reply("   주소: ", address)
    s.reply("   이름 [", name)
    s.reply("   설명 (", label)
    s.reply("   1 또는 2 [1]: ", "")
    s.reply("지금 설정할까요? [y/N]: ", "")


def declined(address, main, unused, fingerprint):
    s = Screen(KO)
    s.reply("   주소: ", "my server!")
    s.reply("주소 모양이 아닙니다", "")
    s.reply("주소를 입력해야 합니다", "nosuch.invalid")
    s.reply("이름의 컴퓨터를 찾을 수 없습니다", main)
    s.reply("지금 쓰고 있는 메인 서버의 주소입니다", unused)
    s.expect("응답이 없습니다")
    s.reply("   주소 [%s]: " % unused, address)
    s.expect("서버를 찾았습니다")
    s.reply("   이름 [n01]: ", "my node")
    s.reply("영문, 숫자", "n02")
    s.reply("이미 쓰는 이름입니다", "")
    s.reply("   설명 (", "")
    s.reply("   1 또는 2 [1]: ", "3")
    s.reply("1 이나 2 를 입력하세요", "1")
    s.reply("지금 설정할까요? [y/N]: ", "")
    s.expect(fingerprint)
    s.reply("똑같은가요? (yes/no): ", "")
    s.reply("yes 또는 no 로 답하세요", "no")
    s.expect("바뀐 것은 없습니다")
    check("wrong answers are asked again; a declined fingerprint ends it", s.end() == 1, s.text)


def interrupted(address):
    s = Screen(KO)
    s.reply("   주소: ", address)
    s.expect("   이름 [")
    s.interrupt()
    s.expect("멈췄습니다. 바뀐 것은 없습니다.")
    check("Ctrl-C before the approval", s.end() == 130, s.text)


def failing(address):
    s = Screen(KO)
    questions_ko(s, address, "", "301호 서버")
    s.reply("똑같은가요?", "yes")
    s.expect("n01 서버를 등록했습니다")
    s.reply("지금 준비할까요? [Y/n]: ", "")
    s.expect("본인 계정 (sudo를 쓸 수 있어야 함)")
    s.login("", True)
    for _ in range(3):
        s.reply("assword: ", "wrong")
    s.expect("로그인하지 못했습니다")
    s.reply("다시 해 볼까요? [Y/n]: ", "n")
    s.expect("scp /opt/srvmon/node-setup.sh %s:node-setup.sh" % address)
    s.expect("여기서부터 이어집니다")
    check("wrong password three times: manual commands and how to go on", s.end() == 1, s.text)


def as_root():
    """Direct root login: there is no person whose account could be used."""
    s = Screen("C", user=False, args=("--lang", "en", "add-node"))
    s.reply("Finish this one? [Y/n]: ", "")
    s.reply("   1 or 2 [1]: ", "")
    s.expect("logged in as root directly")
    s.expect("ssh -t ")
    check("direct root login gets the manual commands", s.end() == 0, s.text)


def resumed(address):
    s = Screen(KO)
    s.expect("n01 서버(%s)는 등록됐지만 아직 연결되지 않았습니다" % address)
    s.reply("마저 할까요? [Y/n]: ", "")
    s.reply("   1 또는 2 [1]: ", "")
    s.reply("지금 준비할까요? [Y/n]: ", "")
    s.expect("본인 계정 (sudo를 쓸 수 있어야 함)")
    s.login("", True)
    s.reply("assword: ", "wrong")
    s.reply("assword: ", NODE)
    s.expect("로그인했습니다")
    s.reply("assword for alice: ", "wrong")
    s.reply("assword for alice: ", NODE)
    s.expect("이 서버의 준비가 끝났습니다 (상태 보기, 종료")
    s.expect("연결 성공: n01, ")
    check("resumed; one wrong password each, then connected", s.end() == 0, s.text)
    check("the fingerprint is not asked for again", "똑같은가요" not in s.text, s.text)


def other_port(connected):
    s = Screen("C")
    s.reply("   Address: ", connected)
    s.reply("already connected as n01", "alice@n03.e2e")
    s.reply("SSH port number there", "x")
    s.reply("A number from 1 to 65535", "2222")
    s.expect("Found it.")
    s.reply("   Name [n03]: ", "")
    s.reply("   Description", "")
    s.reply("   1 or 2 [1]: ", "2")
    s.reply("Set it up now? [y/N]: ", "y")
    s.reply("1 or 2 (Enter = later): ", "2")
    s.reply("MAC", "001122")
    s.reply("Six pairs", "00:11:22:33:44:66")
    s.reply("Are they the same? (yes/no): ", "yes")
    s.reply("Prepare it now? [Y/n]: ", "")
    s.expect("Your account on that server")
    s.login("bob", False)
    s.reply("assword: ", NODE)
    s.reply("assword for bob: ", NODE)
    s.expect("bob may not use sudo")
    s.reply("Try again? [Y/n]: ", "")
    s.expect("Your account on that server")
    s.login("alice", False)
    s.reply("assword: ", NODE)
    s.reply("assword for alice: ", NODE)
    s.expect("This node is ready (reading only")
    s.expect("CONNECTED: n03, ")
    check("other port, account without sudo, watch only, Wake-on-LAN", s.end() == 0, s.text)


def plain(address):
    """The straight way, for the documentation."""
    s = Screen(KO)
    questions_ko(s, address, "n01", "301호 GPU 서버")
    s.reply("똑같은가요?", "yes")
    s.reply("지금 준비할까요? [Y/n]: ", "")
    s.expect("본인 계정 (sudo를 쓸 수 있어야 함)")
    s.login("", True)
    s.reply("assword: ", NODE)
    s.reply("assword for alice: ", NODE)
    s.expect("연결 성공: ")
    check("the straight way", s.end() == 0, s.text)


def phone(secret, when=None):
    """What an authenticator app shows; written here from RFC 6238, not with srvmon's own code."""
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", int(when or time.time()) // 30), hashlib.sha1).digest()
    at = digest[-1] & 15
    return "%06d" % ((struct.unpack(">I", digest[at:at + 4])[0] & 0x7fffffff) % 1000000)


def totp():
    s = Screen(KO, args=("totp", "add", "alice"))
    s.expect("설정 키 입력")
    s.expect("otpauth://totp/srvmon:alice?secret=")
    s.read(1)
    secret = re.search(r"secret=([A-Z2-7]{32})&", s.text).group(1)
    check("the key is also shown for typing", " ".join(secret[i:i + 4] for i in range(0, 32, 4)) in s.text, s.text)
    check("QR code drawn", s.text.count("\x1b[30;107m") == 22, s.text.count("\x1b[30;107m"))
    s.reply("숫자 6자리", "12345x")
    s.reply("맞지 않습니다", "000000" if phone(secret) != "000000" else "111111")
    s.expect("맞지 않습니다")
    s.reply("숫자 6자리", phone(secret))
    s.expect("끝났습니다")
    check("totp add: two wrong codes, then the right one", s.end() == 0, s.text)


def totp_cancelled():
    s = Screen("C", args=("totp", "add", "bob"))
    s.expect("Code shown by the app")
    s.interrupt()
    check("totp add: Ctrl-C saves nothing", s.end() == 130, s.text)


def new_check():
    s = Screen(KO, args=("add-check",))
    s.reply("1, 2, 3 중 하나 [1]: ", "2")
    s.reply("   주소: ", "n02.e2e")
    s.reply("여기에 쓸 수 없는 값입니다", "n02.e2e:22")
    s.reply("   이름 [n02.e2e]: ", "ssh")
    s.reply("이미 쓰는 이름입니다", "")
    s.reply("   설명 (없으면 Enter): ", "원격 접속")
    s.expect("정상입니다")
    s.expect("n02.e2e 점검을 추가했습니다")
    s.expect("바뀐 설정을 적용했습니다")
    check("guided add-check", s.end() == 0, s.text)


def update_stopped(folder):
    """Ctrl-C while the new version, which never answers, is being tried."""
    s = Screen("C", args=("update", folder))
    s.reply("Update now? [y/N]: ", "y")
    s.expect("==> starting the services", 120)
    time.sleep(3)
    s.interrupt()
    s.expect("Please wait until everything is back")
    s.interrupt()                   # an impatient person
    s.expect("is back and running", 120)
    check("update: Ctrl-C brings the version before back", s.end() == 1, s.text)


try:
    globals()[sys.argv[1]](*sys.argv[2:])
except Lost as e:
    check(sys.argv[1], False, e)
sys.exit(3 if failed else 0)
