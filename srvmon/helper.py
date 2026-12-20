"""Privileged helper (root). The only part of srvmon that runs as root.

It answers six fixed requests on a Unix socket, one JSON line per connection:
  {"op":"auth","user":U,"password":P,"known":bool,"otp":C,"external":bool,"require_otp":bool}
                                                 -> {"ok",bool,"user","uid","groups"}
  {"op":"action","action":"shutdown"|"reboot"}   -> {"ok",bool,"message"}
  {"op":"kill","pid":N,"start":TICKS,"signal":S} -> {"ok",bool,"message"}
  {"op":"password_day","user":U}                 -> {"ok",true,"day":days since 1970 of the last change|null}
  {"op":"account","user":U}                      -> {"ok",true,"open":bool}: may this account still sign in?
                                                    Only for who signed in here lately, else "not_signed_in"
  {"op":"ping"}                                  -> {"ok",true}
A refusal carries "error": denied | otp_required | otp_not_set_up | busy | throttled | bad_request |
forbidden | unavailable | not_signed_in.

The web process is treated as possibly compromised: every value is checked again here, nothing
from a request ever becomes part of a command line, and policy comes from this process's own read
of the root-owned configuration.

PAM runs in a short-lived child (`helper.py --pam-child`), because a PAM module can block for a
long time (LDAP, SSSD) or crash. A child can be killed at the deadline; a thread cannot.
The child runs with `python3 -I` as a plain script, so nothing at module level may import the package.
"""
import ctypes
import grp
import json
import os
import pwd
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict

MAX_REQUEST = 8192
MAX_PASSWORD = 1024
READ_TIMEOUT = 5.0
PAM_TIMEOUT = 25.0
DENY_SECONDS = 2.6      # pam_unix itself waits 1.5 to 2.5 s after a wrong password
MAX_CONNECTIONS = 72     # more than all lanes with their queues, so kill, power and ping always fit
# (through the reverse proxy, known) -> passwords judged at once, requests waiting
LANES = {(False, False): (6, 14), (False, True): (3, 8), (True, False): (4, 10), (True, True): (3, 6)}
LANE_WAIT = 10.0
ACCOUNT_LANE = (2, 8)
REMEMBER_HOURS = 12     # how long "account" answers after a sign-in: as long as a session can live
MAX_REMEMBERED = 2000
OTP_FREE = 5            # wrong codes in a row before pauses begin: 1, 2, 4 ... minutes, per account and lane
OTP_PAUSE = {False: 3600, True: 86400}      # longest pause inside, outside (then about one guess a day)
OTP_ALARM = 3           # so many wrong codes in a row: whoever enters them knows the password
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
SIGNALS = {"TERM": signal.SIGTERM, "KILL": signal.SIGKILL}
_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}\Z")     # same as config.USER_RE, strict end


def log(text):
    sys.stderr.write("srvmon-helper: %s\n" % text)
    sys.stderr.flush()


# ---------------------------------------------------------------- PAM

PAM_SUCCESS, PAM_BUF_ERR, PAM_CONV_ERR = 0, 5, 19
PAM_PROMPT_ECHO_OFF, PAM_PROMPT_ECHO_ON, PAM_ERROR_MSG, PAM_TEXT_INFO = 1, 2, 3, 4
PAM_DISALLOW_NULL_AUTHTOK = 0x1
PAM_CLOSED = (6, 7, 12, 13, 27)     # permission denied, auth error, password must change, account or password expired


class _Message(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class _Response(ctypes.Structure):
    _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]


_CONV = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.POINTER(_Message)),
                         ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)


class _Conv(ctypes.Structure):
    _fields_ = [("conv", _CONV), ("appdata_ptr", ctypes.c_void_p)]


def pam_check(service, user, password):
    """Return (ok, stage, pam_code). Both authenticate and acct_mgmt must succeed.
    password None: only acct_mgmt. Do not do that where pam_faillock takes part, see counts_failures().

    acct_mgmt is what refuses expired and locked accounts, so it is never optional.
    """
    pam = ctypes.CDLL("libpam.so.0")
    libc = ctypes.CDLL(None)
    libc.calloc.restype = ctypes.c_void_p
    libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
    libc.strdup.restype = ctypes.c_void_p
    libc.strdup.argtypes = [ctypes.c_char_p]
    libc.free.restype = None
    libc.free.argtypes = [ctypes.c_void_p]
    pam.pam_start.restype = ctypes.c_int
    pam.pam_start.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(_Conv),
                              ctypes.POINTER(ctypes.c_void_p)]
    for name in ("pam_authenticate", "pam_acct_mgmt", "pam_end"):
        func = getattr(pam, name)
        func.restype = ctypes.c_int
        func.argtypes = [ctypes.c_void_p, ctypes.c_int]

    user_b, password_b = user.encode("utf-8"), (password or "").encode("utf-8")
    if b"\0" in user_b or b"\0" in password_b:
        return False, "input", -1

    def converse(count, messages, out, _appdata):
        # The array and every string are released by PAM with free(), so they must come from libc.
        if count <= 0 or count > 32:
            return PAM_CONV_ERR
        block = libc.calloc(count, ctypes.sizeof(_Response))
        if not block:
            return PAM_BUF_ERR
        replies = ctypes.cast(block, ctypes.POINTER(_Response))
        status = PAM_SUCCESS
        for i in range(count):
            style = messages[i].contents.msg_style
            if style == PAM_PROMPT_ECHO_OFF:
                replies[i].resp = libc.strdup(password_b)
            elif style == PAM_PROMPT_ECHO_ON:
                replies[i].resp = libc.strdup(user_b)
            elif style not in (PAM_ERROR_MSG, PAM_TEXT_INFO):
                status = PAM_CONV_ERR
        if status != PAM_SUCCESS:
            for i in range(count):
                if replies[i].resp:
                    libc.free(replies[i].resp)
            libc.free(block)
            return status
        out[0] = block
        return PAM_SUCCESS

    callback = _CONV(converse)          # both stay referenced until after pam_end
    conv = _Conv(callback, None)
    handle = ctypes.c_void_p()
    code = pam.pam_start(service.encode("utf-8"), user_b, ctypes.byref(conv), ctypes.byref(handle))
    if code != PAM_SUCCESS:
        return False, "start", code
    stage = "authenticate"
    code = PAM_SUCCESS if password is None else pam.pam_authenticate(handle, PAM_DISALLOW_NULL_AUTHTOK)
    if code == PAM_SUCCESS:
        stage = "account"
        code = pam.pam_acct_mgmt(handle, PAM_DISALLOW_NULL_AUTHTOK)
    pam.pam_end(handle, code)
    return code == PAM_SUCCESS, stage, code


def account(user):
    """Canonical name, uid and group names through NSS (local, LDAP, SSSD), or None."""
    try:
        entry = pwd.getpwnam(user)
    except KeyError:
        return None
    names = []
    for gid in os.getgrouplist(entry.pw_name, entry.pw_gid):
        try:
            name = grp.getgrgid(gid).gr_name
        except KeyError:
            continue
        if name not in names:
            names.append(name)
    return {"user": entry.pw_name, "uid": entry.pw_uid, "groups": names}


def _pam_child():
    req = json.loads(sys.stdin.buffer.read(MAX_REQUEST * 2).decode("utf-8"))
    ok, stage, code = pam_check(req["service"], req["user"], req["password"])
    out = {"ok": ok, "stage": stage, "code": code, "known": False}
    info = account(req["user"])
    if info:
        out["known"] = True
        if ok:
            out.update(info)
    elif ok:
        out.update(ok=False, stage="nss")
    sys.stdout.write(json.dumps(out))
    return 0


SHADOW = "/etc/shadow"
PAM_FOLDER = "/etc/pam.d"


def shadow_entry(user):
    """The fields of this account in /etc/shadow, or None (an account from LDAP). OSError if unreadable.
    Read directly: Python 3.13 has no spwd module any more."""
    with open(SHADOW, "rb") as f:
        for line in f:
            fields = line.rstrip(b"\n").split(b":")
            if fields[0] == user.encode("utf-8"):
                return fields + [b""] * (9 - len(fields))
    return None


def password_day(user):
    """Day of the last password change as in /etc/shadow, or None (unknown, or an account from LDAP)."""
    try:
        fields = shadow_entry(user)
    except (OSError, UnicodeError):
        return None
    return int(fields[2]) if fields and fields[2].isdigit() else None


def password_locked(fields):
    return fields[1][:1] in (b"!", b"*")


def shadow_open(fields, locked_before, today):
    """False if pam_unix would refuse this account now. The lock (usermod -L, passwd -l) is looked at here,
    because PAM's account step does not see it. It says nothing about who could sign in in spite of it
    (locked_before: local accounts with a Kerberos or LDAP password)."""
    def number(i):
        return int(fields[i]) if fields[i].isdigit() else None

    changed, longest, expires = number(2), number(4), number(7)
    if expires is not None and today >= expires:
        return False
    if locked_before:
        return True
    if password_locked(fields) or changed == 0:
        return False
    return changed is None or longest is None or today - changed <= longest


def counts_failures(service, seen=()):
    """Does this PAM service use pam_faillock or pam_tally? Their account step sets the count of failed
    sign-ins back to zero on some systems (seen on RHEL 8). Asking every minute would switch the protection
    against guessing off. True also if that cannot be told."""
    if len(seen) > 20:
        return True
    try:
        with open(os.path.join(PAM_FOLDER, service), encoding="utf-8", errors="replace") as f:
            lines = [line.partition("#")[0].split() for line in f.read().replace("\\\n", " ").split("\n")]
    except OSError:
        return True
    for words in lines:
        if any(w.rpartition("/")[2].startswith(("pam_faillock", "pam_tally")) for w in words):
            return True
        if len(words) > 1 and (words[0] == "@include" or words[1] in ("include", "substack")) \
                and words[-1] not in seen and counts_failures(words[-1], tuple(seen) + (service,)):
            return True
    return False


class AuthUnavailable(Exception):
    """PAM could not give an answer (timeout, crash). Not the same as a wrong password."""


def pam_authenticate(service, user, password, timeout=PAM_TIMEOUT):
    """Run the PAM check in a child. Returns the child's dict."""
    proc = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "--pam-child"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={"PATH": SYSTEM_PATH, "LC_ALL": "C.UTF-8"}, cwd="/",
                            start_new_session=True)
    data = json.dumps({"service": service, "user": user, "password": password}).encode("ascii")
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise AuthUnavailable("PAM gave no answer in %d s" % timeout)
    try:
        return json.loads(out.decode("utf-8"))
    except ValueError:
        last = err.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
        raise AuthUnavailable("PAM child failed (exit %s): %s" % (proc.returncode, last[0][:200]))


# ---------------------------------------------------------------- limits

class Budget(object):
    """Token bucket per key: `capacity` attempts at once, refilled fully over `window` seconds.
    Success gives the token back."""

    def __init__(self, capacity, window, max_keys=4096):
        self.capacity = float(capacity)
        self.rate = float(capacity) / window
        self.max_keys = max_keys
        self._keys = OrderedDict()
        self._lock = threading.Lock()

    def take(self, key):
        now = time.monotonic()
        with self._lock:
            tokens, last = self._keys.pop(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            allowed = tokens >= 1
            self._keys[key] = (tokens - 1 if allowed else tokens, now)
            while len(self._keys) > self.max_keys:
                self._keys.popitem(last=False)
            return allowed

    def give_back(self, key):
        with self._lock:
            if key in self._keys:
                tokens, last = self._keys[key]
                self._keys[key] = (min(self.capacity, tokens + 1), last)


class Pauses(object):
    """Growing pauses after wrong one-time codes. Only who knows the password gets here at all."""

    def __init__(self, clock=time.monotonic, max_keys=4096):
        self.clock, self.max_keys = clock, max_keys
        self._keys = OrderedDict()      # key -> [wrong codes in a row, monotonic time of the next try]
        self._lock = threading.Lock()

    def begin(self, key, longest):
        """Seconds to wait, or 0. The try counts as wrong until good() is called."""
        now = self.clock()
        with self._lock:
            wrong, until = self._keys.pop(key, (0, 0.0))
            if until > now:
                self._keys[key] = [wrong, until]
                return int(until - now) + 1
            wrong += 1
            pause = min(longest, 60 * 2 ** min(20, wrong - OTP_FREE)) if wrong >= OTP_FREE else 0
            self._keys[key] = [wrong, now + pause]
            while len(self._keys) > self.max_keys:
                self._keys.popitem(last=False)
            return 0

    def good(self, key):
        with self._lock:
            self._keys.pop(key, None)

    def wrong(self, key):
        with self._lock:
            return self._keys.get(key, (0, 0))[0]


class Lane(object):
    """Bounded concurrency with a bounded queue."""

    def __init__(self, slots, waiting):
        self.slots = threading.BoundedSemaphore(slots)
        self.places = threading.BoundedSemaphore(slots + waiting)

    def enter(self, timeout):
        if not self.places.acquire(blocking=False):
            return False
        if self.slots.acquire(timeout=timeout):
            return True
        self.places.release()
        return False

    def leave(self):
        self.slots.release()
        self.places.release()


# ---------------------------------------------------------------- actions

def schedule_power(action):
    """Schedule poweroff/reboot a moment ahead, so the answer still reaches the browser."""
    verb = {"shutdown": "poweroff", "reboot": "reboot"}[action]
    env = {"PATH": SYSTEM_PATH, "LC_ALL": "C"}
    run = shutil.which("systemd-run", path=SYSTEM_PATH)
    ctl = shutil.which("systemctl", path=SYSTEM_PATH)
    if not run or not ctl:
        return False, "systemd is not available on this machine"
    proc = subprocess.Popen([run, "--on-active=3", "--timer-property=AccuracySec=100ms", ctl, verb],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return False, "systemd did not answer"
    if proc.returncode != 0:
        return False, "systemd refused: %s" % out.decode("utf-8", "replace").strip()[:200]
    return True, "%s accepted; it starts in a few seconds" % action


def start_ticks(pid):
    """Process start time from /proc/PID/stat, or None. The command name may contain ')' and spaces."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            return int(f.read().rpartition(b")")[2].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def kill_process(pid, start, signame):
    if pid <= 1 or pid == os.getpid():
        return False, "this process is protected"
    fd = None
    if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        try:
            fd = os.pidfd_open(pid)         # pins the process: the PID cannot be reused under us
        except OSError:
            fd = None
    try:
        found = start_ticks(pid)
        if found is None:
            return False, "process %d no longer exists" % pid
        if found != start:
            return False, "PID %d now belongs to another process; nothing was killed" % pid
        if fd is not None:
            signal.pidfd_send_signal(fd, SIGNALS[signame])
        else:
            os.kill(pid, SIGNALS[signame])
    except ProcessLookupError:
        return False, "process %d no longer exists" % pid
    except OSError as e:
        return False, "cannot signal process %d: %s" % (pid, e.strerror)
    finally:
        if fd is not None:
            os.close(fd)
    return True, "SIG%s sent to process %d" % (signame, pid)


# ---------------------------------------------------------------- server

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class Helper(object):
    """`authenticator(service, user, password) -> dict` and `power(action)` are injectable for tests."""

    def __init__(self, cfg, authenticator=None, power=None):
        self.cfg = cfg
        self.authenticator = authenticator or pam_authenticate
        self.power = power or schedule_power
        self.allowed_uids = {0, os.geteuid()}
        try:
            self.allowed_uids.add(pwd.getpwnam(cfg.service_user).pw_uid)
        except KeyError:
            log("warning: service user %s does not exist" % cfg.service_user)
        # Guessing is limited twice, also against a compromised web process: per account and lane by
        # a budget, and over all accounts by time: a refused password keeps its slot for
        # deny_seconds, a correct one frees it at once. There is deliberately no shared budget over
        # all accounts: strangers would keep it empty and so lock everybody out. Outside and inside
        # share nothing, so that nobody out there can keep people in here from signing in.
        self.user_budget = Budget(cfg.max_failures * 20, cfg.lockout_minutes * 60)
        self.otp_pauses = Pauses()
        self.otp_lock = threading.Lock()
        self.lanes = {name: Lane(*size) for name, size in LANES.items()}
        self.connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.deny_seconds = DENY_SECONDS
        self.account_lane = Lane(*ACCOUNT_LANE)
        self.seen_lock = threading.Lock()
        self.seen = self.load_seen()        # user -> [time of the last sign-in, was its password locked then]
        self.sock = None
        self._stop = threading.Event()

    # -- requests

    def handle(self, req):
        op = req.get("op") if isinstance(req, dict) else None
        if op == "auth":
            return self.op_auth(req)
        if op == "action":
            return self.op_action(req)
        if op == "kill":
            return self.op_kill(req)
        if op == "password_day":
            user = req.get("user")
            if not isinstance(user, str) or not _USER_RE.match(user):
                return {"ok": False, "error": "bad_request", "message": "invalid user"}
            return {"ok": True, "day": password_day(user)}
        if op == "account":
            return self.op_account(req)
        if op == "ping":
            return {"ok": True}
        return {"ok": False, "error": "bad_request", "message": "unknown request"}

    # -- is the account still good?

    def seen_path(self):
        return os.path.join(self.cfg.helper_state, "signed-in.json")

    def load_seen(self):
        """Kept in a file, so that a restart of this service does not make every session doubtful."""
        try:
            with open(self.seen_path(), encoding="utf-8") as f:
                return {u: [float(t), bool(locked)] for u, (t, locked) in json.load(f).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def remember(self, user):
        """Somebody has signed in: "account" may answer about this name for a while."""
        try:
            fields = shadow_entry(user)
        except (OSError, UnicodeError):
            fields = None
        now = time.time()
        with self.seen_lock:
            self.seen[user] = [now, bool(fields and password_locked(fields))]
            for name in [u for u, (t, _) in self.seen.items() if now - t > self.memory()]:
                del self.seen[name]
            while len(self.seen) > MAX_REMEMBERED:
                del self.seen[min(self.seen, key=lambda u: self.seen[u][0])]
            data = json.dumps(self.seen).encode("ascii")
            if not os.path.isdir(self.cfg.helper_state):
                return
            try:
                from srvmon import auth
                auth.replace_file(self.seen_path(), data)
            except OSError as e:
                log("cannot write %s: %s" % (self.seen_path(), e.strerror))

    def memory(self):
        return max(REMEMBER_HOURS * 3600, self.cfg.session_minutes * 60) + 600

    def op_account(self, req):
        """May it still sign in? The web process learns this only about people who have just signed in through
        it. All other names get one and the same answer, whether they exist or not."""
        user = req.get("user")
        if not isinstance(user, str) or not _USER_RE.match(user):
            return {"ok": False, "error": "bad_request", "message": "invalid user"}
        with self.seen_lock:
            when, locked_before = self.seen.get(user, (0, False))
        if time.time() - when > self.memory():
            return {"ok": False, "error": "not_signed_in", "message": "nobody with this name has signed in lately"}
        unavailable = {"ok": False, "error": "unavailable", "message": "the account cannot be checked now"}
        try:
            fields = shadow_entry(user)
        except OSError:
            return unavailable
        if fields:
            return {"ok": True, "open": shadow_open(fields, locked_before, int(time.time() // 86400))}
        service = self.cfg.pam_service
        if counts_failures(service):
            return {"ok": True, "open": True}           # whether the account still exists shows elsewhere
        if not self.account_lane.enter(LANE_WAIT):
            return {"ok": False, "error": "busy", "message": "too many requests at the same time"}
        try:
            res = self.authenticator(service, user, None)
        except AuthUnavailable as e:
            log("account check unavailable: %s" % e)
            return unavailable
        finally:
            self.account_lane.leave()
        if res.get("ok"):
            return {"ok": True, "open": True}
        if res.get("stage") == "account" and res.get("code") in PAM_CLOSED:
            return {"ok": True, "open": False}
        return unavailable                              # LDAP is down, for example: no reason to throw anybody out

    def op_auth(self, req):
        # Both are only the web process's word. A lie gains the other lanes, not more than that.
        name = (req.get("external") is True, req.get("known") is True)
        lane = self.lanes[name]
        if not lane.enter(LANE_WAIT):
            return {"ok": False, "error": "busy", "message": "too many sign-ins at the same time"}
        try:
            started = time.monotonic()
            reply = self.check_auth(req, name)
            if reply.get("error") == "denied":
                # Every refusal takes the same time. Otherwise a quick "no" for an expired or excluded
                # account would tell a stranger that the password was right.
                time.sleep(max(0.0, self.deny_seconds - (time.monotonic() - started)))
            return reply
        finally:
            lane.leave()

    def check_auth(self, req, lane):
        denied = {"ok": False, "error": "denied", "groups": [], "uid": None}
        user, password = req.get("user"), req.get("password")
        if not isinstance(user, str) or not isinstance(password, str) or not _USER_RE.match(user):
            return denied
        try:
            raw = password.encode("utf-8")
        except UnicodeEncodeError:
            return denied
        if not raw or b"\0" in raw or len(raw) > MAX_PASSWORD:
            return denied
        if user == "root" and not self.cfg.allow_root:
            return denied
        if not self.user_budget.take((lane, user)):
            log("sign-in limit for one account reached (%s, %s)" % (
                "outside" if lane[0] else "inside", "known address" if lane[1] else "new address"))
            return {"ok": False, "error": "throttled", "message": "too many failed sign-ins for this account"}
        try:
            res = self.authenticator(self.cfg.pam_service, user, password)
        except AuthUnavailable as e:
            self.user_budget.give_back((lane, user))
            log("authentication unavailable: %s" % e)
            return {"ok": False, "error": "unavailable", "message": "the sign-in service did not answer"}
        why = None
        if not res.get("ok"):
            why = "%s (PAM code %s)" % (res.get("stage"), res.get("code"))
        elif res["uid"] == 0 and not self.cfg.allow_root:
            why = "root sign-in is disabled"
        elif self.cfg.allow_groups and not set(self.cfg.allow_groups) & set(res["groups"]):
            why = "not in allow_groups"
        if why:
            # An unknown name may be a password typed in the wrong box: do not write it down.
            log("refused %s: %s" % (user if res.get("known", True) else "(unknown account)", why))
            return denied
        name = res.get("user", user)
        # The web process can ask for a code in more cases than this conf does, never in fewer.
        if self.cfg.totp == "always" or req.get("require_otp") is True \
                or (self.cfg.totp == "external" and req.get("external") is True):
            refusal = self.check_otp(lane, name, req.get("otp"))
            if refusal:
                return refusal
        self.user_budget.give_back((lane, user))
        self.remember(name)
        return {"ok": True, "user": name, "uid": res["uid"], "groups": res["groups"]}

    def check_otp(self, lane, user, code):
        """None if the code is right, else the reply. The password was right."""
        key = (lane, user)
        from srvmon import totp
        unavailable = {"ok": False, "error": "unavailable", "message": "the one-time codes cannot be checked now"}
        try:
            secret = totp.load_secret(self.cfg.totp_dir, user)
            if secret is None:
                log("refused %s: right password, but no one-time code is set up (srvmonctl totp)" % user)
                return {"ok": False, "error": "otp_not_set_up", "message": "no one-time code is set up"}
            if code is None or code == "":
                return {"ok": False, "error": "otp_required", "message": "a one-time code is needed"}
            wait = self.otp_pauses.begin(key, OTP_PAUSE[lane[0]])
            if wait:
                return {"ok": False, "error": "throttled", "message": "too many wrong codes for this account",
                        "wait": wait, "user": user, "password_day": password_day(user)}
            with self.otp_lock:
                good = totp.check_and_use(secret, code, self.cfg.helper_state, user)
        except totp.TotpError as e:
            log("one-time codes: %s" % e)
            return unavailable
        if not good:
            alarm = self.otp_pauses.wrong(key) >= OTP_ALARM
            log("refused %s: right password, wrong or used one-time code%s"
                % (user, ". AGAIN: somebody may know this password" if alarm else ""))
            return {"ok": False, "error": "denied", "groups": [], "uid": None, "wrong_code": True, "alarm": alarm,
                    "user": user, "password_day": password_day(user) if alarm else None}
        self.otp_pauses.good(key)
        return None

    def op_action(self, req):
        action = req.get("action")
        if action not in ("shutdown", "reboot"):
            return {"ok": False, "error": "bad_request", "message": "unknown action"}
        if not self.cfg.allow_main_power:
            return {"ok": False, "error": "forbidden",
                    "message": "power control of the main node is disabled (allow_main_power = no)"}
        log("main node %s requested" % action)
        ok, message = self.power(action)
        log("main node %s: %s" % (action, message))
        return {"ok": ok, "message": message}

    def op_kill(self, req):
        pid, start, signame = req.get("pid"), req.get("start"), req.get("signal")
        if not _is_int(pid) or not _is_int(start) or signame not in ("TERM", "KILL") \
                or not 0 < pid < 2 ** 31 or start < 0:
            return {"ok": False, "error": "bad_request", "message": "invalid pid, start or signal"}
        ok, message = kill_process(pid, start, signame)
        log("kill: %s" % message)
        return {"ok": ok, "message": message}

    # -- connections

    def _serve_one(self, conn):
        try:
            with conn:
                cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                uid = struct.unpack("3i", cred)[1]
                if uid not in self.allowed_uids:
                    log("refused a connection from uid %d" % uid)
                    return
                data = self._read_line(conn)
                if data is None:
                    return
                try:
                    reply = self.handle(json.loads(data.decode("utf-8")))
                except (ValueError, RecursionError):
                    reply = {"ok": False, "error": "bad_request", "message": "malformed request"}
                conn.settimeout(READ_TIMEOUT)
                conn.sendall(json.dumps(reply).encode("ascii") + b"\n")
        except OSError:
            pass
        except Exception as e:              # never print the request: it may hold a password
            log("internal error: %s" % type(e).__name__)
        finally:
            self.connections.release()

    @staticmethod
    def _read_line(conn):
        deadline = time.monotonic() + READ_TIMEOUT      # for the whole request, not per byte
        data = b""
        while b"\n" not in data:
            left = deadline - time.monotonic()
            if left <= 0 or len(data) > MAX_REQUEST:
                return None
            conn.settimeout(left)
            chunk = conn.recv(4096)
            if not chunk:
                return None
            data += chunk
        line = data.partition(b"\n")[0]
        return line if len(line) <= MAX_REQUEST else None

    def bind(self):
        path = self.cfg.helper_socket
        directory = os.path.dirname(path)
        root = os.geteuid() == 0
        gid = None
        if root:
            try:
                gid = pwd.getpwnam(self.cfg.service_user).pw_gid
            except KeyError:
                pass
        if not os.path.isdir(directory):
            os.makedirs(directory, 0o750)
            if gid is not None:
                os.chown(directory, 0, gid)
        if os.path.exists(path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(path)
            except OSError:
                os.unlink(path)             # left over from a crash
            else:
                raise OSError("another helper is already listening on %s" % path)
            finally:
                probe.close()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            sock.bind(path)
        finally:
            os.umask(old)
        if gid is not None:
            os.chown(path, 0, gid)
        os.chmod(path, 0o660)
        sock.listen(64)
        self.sock = sock

    def serve(self):
        if self.sock is None:
            self.bind()
        self.sock.settimeout(1.0)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                time.sleep(0.2)             # e.g. out of file descriptors
                continue
            if not self.connections.acquire(blocking=False):
                conn.close()
                continue
            try:
                threading.Thread(target=self._serve_one, args=(conn,), daemon=True).start()
            except RuntimeError:
                self.connections.release()
                conn.close()
        self.sock.close()
        try:
            os.unlink(self.cfg.helper_socket)
        except OSError:
            pass

    def stop(self):
        self._stop.set()

    def reload(self, cfg):
        """Policy only; a new socket path or service user needs a restart."""
        self.user_budget = Budget(cfg.max_failures * 20, cfg.lockout_minutes * 60)
        cfg.helper_socket, cfg.service_user = self.cfg.helper_socket, self.cfg.service_user
        self.cfg = cfg


def main(cfg):
    helper = Helper(cfg)
    if os.geteuid() != 0:
        log("warning: not running as root; PAM and power actions will mostly fail")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: helper.stop())

    def reload(*_):
        from srvmon import config
        try:
            helper.reload(config.load(cfg.path))
            log("configuration read again")
        except config.ConfigError as e:
            log("the new configuration is not used: %s" % e)
    signal.signal(signal.SIGHUP, reload)
    helper.bind()
    log("listening on %s" % cfg.helper_socket)
    helper.serve()
    return 0


if __name__ == "__main__":
    sys.exit(_pam_child() if sys.argv[1:] == ["--pam-child"] else 2)
