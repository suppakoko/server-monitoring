"""Sign-in through the helper, sessions, and throttling of failed sign-ins."""
import collections
import hmac
import ipaddress
import json
import os
import secrets
import socket
import threading
import time

from .config import USER_RE

HELPER_TIMEOUT = 45
MAX_KNOWN, KNOWN_DAYS = 2000, 180     # addresses remembered from good sign-ins
SESSION_MAX_HOURS = 12      # the dashboard polls, so the idle timeout alone would never end a session


class HelperError(Exception):
    """The helper gave no usable answer. Never to be shown as "wrong password".
    sent = the request had gone out, so it may have been carried out."""

    def __init__(self, text, sent=False):
        super(HelperError, self).__init__(text)
        self.sent = sent


class OtpNeeded(Exception):
    """The password was right, the one-time code is missing. code: otp_required | otp_not_set_up"""

    def __init__(self, code):
        super(OtpNeeded, self).__init__(code)
        self.code = code


class WrongCode(Exception):
    """The password was right, the one-time code wrong. The visitor is told no more than "refused".
    alarm: it happened several times in a row, so somebody may know the password.
    user: the account's real name; day: when its password was last changed (see password_day)."""

    def __init__(self, alarm, user=None, day=None):
        super(WrongCode, self).__init__("wrong one-time code")
        self.alarm, self.user, self.day = alarm, user, day


class Paused(HelperError):
    """Too many wrong one-time codes. wait: seconds."""

    def __init__(self, wait, user=None, day=None):
        super(Paused, self).__init__("too many wrong one-time codes")
        self.wait, self.user, self.day = wait, user, day


class User(object):
    def __init__(self, name, uid, groups, admin):
        self.name, self.uid, self.groups, self.admin = name, uid, groups, admin


def helper_request(cfg, request, timeout=HELPER_TIMEOUT):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sent = False
    try:
        sock.connect(cfg.helper_socket)
        sent = True
        sock.sendall(json.dumps(request).encode("ascii") + b"\n")
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                raise HelperError("srvmon-helper closed the connection without an answer", sent)
            data += chunk
            if len(data) > 1 << 20:
                raise HelperError("srvmon-helper sent too much data", sent)
        reply = json.loads(data.decode("utf-8"))
    except socket.timeout:
        raise HelperError("srvmon-helper did not answer in time", sent)
    except OSError as e:
        raise HelperError("cannot reach srvmon-helper: %s" % (e.strerror or e), sent)
    except ValueError:
        raise HelperError("srvmon-helper sent an invalid answer", sent)
    finally:
        sock.close()
    if not isinstance(reply, dict):
        raise HelperError("srvmon-helper sent an invalid answer", sent)
    return reply


def authenticate(cfg, user, password, known=False, otp=None, external=False):
    """User on success, None when refused (the caller must not learn why). HelperError otherwise.

    known = a signed-in user, or an address from which this user has signed in before. The helper
    keeps separate capacity for those, so that strangers' guesses cannot crowd them out.
    external = through the reverse proxy. The helper decides by its own conf whether a code is needed;
    require_otp repeats our view, so that the stricter of the two counts while one is being reloaded."""
    if not isinstance(user, str) or not isinstance(password, str) or not USER_RE.match(user) \
            or user.endswith("\n") or not password or "\0" in password:
        return None
    reply = helper_request(cfg, {"op": "auth", "user": user, "password": password, "known": bool(known),
                                 "otp": otp if isinstance(otp, str) else None, "external": bool(external),
                                 "require_otp": otp_needed(cfg, external)})
    if not reply.get("ok"):
        if reply.get("error") in ("otp_required", "otp_not_set_up"):
            raise OtpNeeded(reply["error"])
        if reply.get("error") in ("busy", "throttled", "unavailable"):
            if isinstance(reply.get("wait"), int):
                raise Paused(reply["wait"], reply.get("user"), reply.get("password_day"))
            raise HelperError(reply.get("message") or "the sign-in service is not available")
        if reply.get("wrong_code") is True:
            raise WrongCode(reply.get("alarm") is True, reply.get("user"), reply.get("password_day"))
        return None
    groups = [g for g in reply.get("groups", []) if isinstance(g, str)]
    return judge(cfg, reply.get("user") or user, reply.get("uid"), groups)


def otp_needed(cfg, external):
    return cfg.totp == "always" or (cfg.totp == "external" and bool(external))


def judge(cfg, name, uid, groups):
    """The User with the rights this conf gives, or None if the account may not sign in."""
    if uid == 0 and not cfg.allow_root:
        return None
    if cfg.allow_groups and not set(groups) & set(cfg.allow_groups):
        return None
    return User(name, uid, groups, uid == 0 or bool(set(groups) & set(cfg.admin_groups)))


# ---------------------------------------------------------------- "somebody knows your password"

def password_day(cfg, user):
    """Day of the last password change, or None if that cannot be told."""
    try:
        day = helper_request(cfg, {"op": "password_day", "user": user}, timeout=5).get("day")
    except HelperError:
        return None
    return day if isinstance(day, int) else None


class PasswordWarnings(object):
    """Accounts whose right password was entered with wrong one-time codes again and again, for 30 days
    or until the password is changed. Kept in a file, so that a restart does not forget them.

    /etc/shadow knows only the day of a change. Comparing it with the day of the finding could not tell
    a change just before from one just after. So the day that was valid at the time of the finding is kept:
    a later one proves a change since. (A second change on the very same day stays unnoticed: the
    warning then remains, which is the safe side.)"""

    DAYS, MOST = 30, 1000

    def __init__(self, path, current_day):
        self.path, self.current_day = path, current_day
        self._lock = threading.Lock()
        self._items = {}            # user -> [latest finding, password day then or None, last message]
        try:
            with open(path, encoding="utf-8") as f:
                for user, (found, day, told) in json.load(f).items():
                    self._items[user] = [float(found), day if isinstance(day, int) else None, float(told)]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError):
            self._items = {}

    def add(self, user, day):
        """Note a finding. True if a message is due (one per account and day)."""
        now = time.time()
        with self._lock:
            told = self._items.get(user, (0, 0, 0))[2]
            due = not 0 <= now - told < 86400
            self._items[user] = [now, day if isinstance(day, int) else None, now if due else told]
            while len(self._items) > self.MOST:
                del self._items[min(self._items, key=lambda u: self._items[u][0])]
            self._save()
            return due

    def get(self, user):
        """Epoch of the latest finding that still matters, or None."""
        with self._lock:
            item = self._items.get(user)
        if item is None:
            return None
        day = self.current_day(user) if item[1] is not None else None       # asks the helper: not under the lock
        over = time.time() - item[0] >= self.DAYS * 86400 or (day is not None and day > item[1])
        if not over:
            return int(item[0])
        with self._lock:
            if self._items.get(user) is item:       # else there is a new finding meanwhile
                del self._items[user]
                self._save()
        return None

    def _save(self):
        try:
            replace_file(self.path, json.dumps(self._items).encode("ascii"))
        except OSError:
            pass


# ---------------------------------------------------------------- throttling

def ip_key(ip):
    """One IPv6 customer owns a whole /64, so count that as one source."""
    try:
        addr = ipaddress.ip_address(ip.partition("%")[0])
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network("%s/64" % addr, strict=False))
    return ip


class Throttle(object):
    """Limits failed sign-ins inside a sliding window of `lockout_minutes`.

    - (user, address): `max_failures`. The normal lockout.
    - address:         4 x `max_failures`, for one source trying many names.
    - wide:            16 x `max_failures` for an IPv6 /48, which may hold 65536 "addresses" (/64).
    - user:            10 x `max_failures`, for many sources trying one name.
    - session:         `max_failures`, and nothing else, for a signed-in user repeating the password.
    Attempts through the reverse proxy and from inside are counted apart: nobody outside can keep
    people inside from signing in. For an address from which that user has signed in before, only the
    first limit applies: otherwise any stranger could lock an administrator out by failing on purpose.
    These addresses are kept in `path`, so that a restart during an attack does not forget them.
    The helper adds a slower limit of its own that the web process cannot bypass.

    An attempt is counted before the password is checked, so parallel requests cannot slip through.
    """

    def __init__(self, max_failures, lockout_minutes, max_keys=10000, clock=time.monotonic, path=None):
        self.configure(max_failures, lockout_minutes)
        self.max_keys = max_keys
        self.clock = clock
        self.path = path
        self._fail = collections.OrderedDict()      # key -> list of times, newest last
        self._known = collections.OrderedDict()     # (side, user, source) -> epoch of the last success
        self._lock = threading.Lock()
        self._load()

    def configure(self, max_failures, lockout_minutes):
        """New limits; what was counted so far stays."""
        self.window = lockout_minutes * 60.0
        self.limits = {"pair": max_failures, "ip": max_failures * 4, "wide": max_failures * 16,
                       "user": max_failures * 10, "session": max_failures}

    @staticmethod
    def _keys(user, ip, sid=None, external=False):
        if sid:
            return {"session": ("session", sid)}
        source = ip_key(ip)
        keys = {"pair": ("pair", external, user, source), "ip": ("ip", external, source),
                "user": ("user", external, user)}
        if ":" in source:
            keys["wide"] = ("wide", external, str(ipaddress.ip_network(source).supernet(new_prefix=48)))
        return keys

    def known(self, user, ip, external=False):
        with self._lock:
            return (external, user[:64], ip_key(ip)) in self._known

    def begin(self, user, ip, sid=None, external=False):
        """0 = go ahead (attempt counted), otherwise the seconds to wait."""
        user = user[:64]
        now = self.clock()
        keys = self._keys(user, ip, sid, external)
        with self._lock:
            known = (external, user, ip_key(ip)) in self._known
            wait = 0
            for kind, key in keys.items():
                times = [t for t in self._fail.get(key, ()) if now - t < self.window]
                if len(times) >= self.limits[kind] and not (known and kind in ("ip", "wide", "user")):
                    wait = max(wait, times[-self.limits[kind]] + self.window - now)
            if wait > 0:
                return int(wait) + 1
            for kind, key in keys.items():
                times = [t for t in self._fail.pop(key, ()) if now - t < self.window]
                times.append(now)
                self._fail[key] = times[-self.limits[kind]:]
            while len(self._fail) > self.max_keys:
                self._fail.popitem(last=False)
            return 0

    def _refund(self, key, count=1):
        times = self._fail.get(key)
        if times:
            del times[-count:]
            if not times:
                del self._fail[key]

    def success(self, user, ip, sid=None, external=False):
        """Takes back everything this user did from this address: typing errors, and the first half of
        a login in two steps. Others' failures from the same address stay, so owning one valid account
        does not buy unlimited guesses on the rest."""
        user, source = user[:64], ip_key(ip)
        keys = self._keys(user, ip, sid, external)
        with self._lock:
            own = len(self._fail.get(keys.get("pair"), ()))
            for kind, key in keys.items():
                if kind in ("pair", "session"):
                    self._fail.pop(key, None)
                else:
                    self._refund(key, max(1, own))
            now, key = time.time(), (external, user, source)
            before = self._known.pop(key, None)
            self._known[key] = now
            while len(self._known) > min(self.max_keys, MAX_KNOWN):
                self._known.popitem(last=False)
            if before is None or not 0 <= now - before < 86400:
                self._save(now)

    def cancel(self, user, ip, sid=None, external=False):
        """The password was never judged (helper down): do not count it."""
        with self._lock:
            for key in self._keys(user[:64], ip, sid, external).values():
                self._refund(key)

    def _load(self):
        if self.path is None:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                rows = json.load(f)
            for external, user, source, when in rows[-MAX_KNOWN:]:
                if isinstance(external, bool) and isinstance(user, str) and isinstance(source, str) \
                        and time.time() - when < KNOWN_DAYS * 86400:
                    self._known[(external, user, source)] = when
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, LookupError):
            self._known.clear()             # only a convenience: people are "new" once more

    def _save(self, now):
        if self.path is None:
            return
        rows = [list(key) + [when] for key, when in self._known.items() if now - when < KNOWN_DAYS * 86400]
        try:
            replace_file(self.path, json.dumps(rows).encode("ascii"))
        except OSError:
            pass                            # a full disk must not stop a sign-in


def replace_file(path, data):
    """Write a private file in one step: after a crash there is the old or the new one, never half."""
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- sessions

class Session(object):
    def __init__(self, sid, user, admin, now, external=False, otp=False, uid=None, groups=()):
        self.sid = sid
        self.user = user
        self.admin = admin
        self.external = external            # created through the reverse proxy; never valid on the other side
        self.otp = otp                      # a one-time code was needed, so it was right
        self.uid, self.groups = uid, list(groups)
        self.csrf = secrets.token_urlsafe(32)
        self.created = self.seen = now

    def csrf_ok(self, token):
        return isinstance(token, str) and hmac.compare_digest(self.csrf.encode("ascii"),
                                                              token.encode("utf-8", "replace"))


class SessionStore(object):
    """In memory only: a restart signs everybody out."""

    def __init__(self, idle_minutes, per_user=20, total=2000, clock=time.monotonic):
        self.configure(idle_minutes)
        self.per_user, self.total, self.clock = per_user, total, clock
        self._items = {}
        self._lock = threading.Lock()

    def configure(self, idle_minutes):
        self.idle = idle_minutes * 60.0
        self.lifetime = max(SESSION_MAX_HOURS * 3600.0, self.idle)

    def review(self, cfg):
        """After a reload: take the new rights over, end sessions that could not be opened any more.
        Returns the users signed out."""
        self.configure(cfg.session_minutes)
        ended = []
        with self._lock:
            for sid, s in list(self._items.items()):
                user = judge(cfg, s.user, s.uid, s.groups)
                if user is None or (s.external and not cfg.proxy_trusted) or \
                        (otp_needed(cfg, s.external) and not s.otp):
                    del self._items[sid]
                    ended.append(s.user)
                else:
                    s.admin = s.admin and user.admin    # more rights only with the next sign-in
        return ended

    def _expired(self, s, now):
        return now - s.seen > self.idle or now - s.created > self.lifetime

    def create(self, user, admin, **details):
        now = self.clock()
        session = Session(secrets.token_urlsafe(32), user, admin, now, **details)
        with self._lock:
            for sid in [k for k, s in self._items.items() if self._expired(s, now)]:
                del self._items[sid]
            mine = sorted((s for s in self._items.values() if s.user == user), key=lambda s: s.seen)
            for s in mine[:max(0, len(mine) - self.per_user + 1)]:
                del self._items[s.sid]
            if len(self._items) >= self.total:
                del self._items[min(self._items.values(), key=lambda s: s.seen).sid]
            self._items[session.sid] = session
        return session

    def get(self, sid, external=False):
        """The session, or None. One that turns up on the other side of the proxy was copied: it ends."""
        now = self.clock()
        with self._lock:
            session = self._items.get(sid)
            if session is None:
                return None
            if self._expired(session, now) or session.external != external:
                del self._items[sid]
                return None
            session.seen = now
            return session

    def peek(self, sid, external=False):
        """Like get(), for a terminal that only wants to know whether it may go on: it is no activity."""
        with self._lock:
            session = self._items.get(sid)
            if session is None or session.external != external or self._expired(session, self.clock()):
                return None
            return session

    def users(self):
        """Names with a live session."""
        now = self.clock()
        with self._lock:
            return {s.user for s in self._items.values() if not self._expired(s, now)}

    def of(self, user):
        with self._lock:
            return [s for s in self._items.values() if s.user == user]

    def drop(self, sid):
        with self._lock:
            self._items.pop(sid, None)
