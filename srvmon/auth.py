"""Sign-in through the helper, sessions, and throttling of failed sign-ins."""
import collections
import hmac
import ipaddress
import json
import secrets
import socket
import threading
import time

from .config import USER_RE

HELPER_TIMEOUT = 45
SESSION_MAX_HOURS = 12      # the dashboard polls, so the idle timeout alone would never end a session


class HelperError(Exception):
    """The helper gave no usable answer. Never to be shown as "wrong password".
    sent = the request had gone out, so it may have been carried out."""

    def __init__(self, text, sent=False):
        super(HelperError, self).__init__(text)
        self.sent = sent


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


def authenticate(cfg, user, password, known=False):
    """User on success, None when refused (the caller must not learn why). HelperError otherwise.

    known = a signed-in user, or an address from which this user has signed in before. The helper
    keeps separate capacity for those, so that strangers' guesses cannot crowd them out."""
    if not isinstance(user, str) or not isinstance(password, str) or not USER_RE.match(user) \
            or user.endswith("\n") or not password or "\0" in password:
        return None
    reply = helper_request(cfg, {"op": "auth", "user": user, "password": password, "known": bool(known)})
    if not reply.get("ok"):
        if reply.get("error") in ("busy", "throttled", "unavailable"):
            raise HelperError(reply.get("message") or "the sign-in service is not available")
        return None
    groups = [g for g in reply.get("groups", []) if isinstance(g, str)]
    uid = reply.get("uid")
    if uid == 0 and not cfg.allow_root:
        return None
    if cfg.allow_groups and not set(groups) & set(cfg.allow_groups):
        return None
    admin = uid == 0 or bool(set(groups) & set(cfg.admin_groups))
    return User(reply.get("user") or user, uid, groups, admin)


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
    - user:            10 x `max_failures`, for many sources trying one name.
    - session:         `max_failures`, and nothing else, for a signed-in user repeating the password.
    For an address from which that user has signed in before, only the first one applies: otherwise
    any stranger could lock an administrator out by failing on purpose.
    The helper adds a slower limit of its own that the web process cannot bypass.

    An attempt is counted before the password is checked, so parallel requests cannot slip through.
    """

    def __init__(self, max_failures, lockout_minutes, max_keys=10000, clock=time.monotonic):
        self.window = lockout_minutes * 60.0
        self.limits = {"pair": max_failures, "ip": max_failures * 4, "user": max_failures * 10,
                       "session": max_failures}
        self.max_keys = max_keys
        self.clock = clock
        self._fail = collections.OrderedDict()      # key -> list of times, newest last
        self._known = collections.OrderedDict()     # (user, ip) of past successes
        self._lock = threading.Lock()

    @staticmethod
    def _keys(user, ip, sid=None):
        if sid:
            return {"session": ("session", sid)}
        source = ip_key(ip)
        return {"pair": ("pair", user, source), "ip": ("ip", source), "user": ("user", user)}

    def known(self, user, ip):
        with self._lock:
            return (user[:64], ip_key(ip)) in self._known

    def begin(self, user, ip, sid=None):
        """0 = go ahead (attempt counted), otherwise the seconds to wait."""
        user = user[:64]
        now = self.clock()
        keys = self._keys(user, ip, sid)
        with self._lock:
            known = (user, ip_key(ip)) in self._known
            wait = 0
            for kind, key in keys.items():
                times = [t for t in self._fail.get(key, ()) if now - t < self.window]
                if len(times) >= self.limits[kind] and not (known and kind in ("ip", "user")):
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

    def _refund(self, key):
        times = self._fail.get(key)
        if times:
            times.pop()
            if not times:
                del self._fail[key]

    def success(self, user, ip, sid=None):
        """Clears this user's own counter only; the address counter keeps its other failures,
        so owning one valid account does not buy unlimited guesses on the others."""
        user = user[:64]
        with self._lock:
            for kind, key in self._keys(user, ip, sid).items():
                if kind in ("pair", "session"):
                    self._fail.pop(key, None)
                else:
                    self._refund(key)
            self._known.pop((user, ip_key(ip)), None)
            self._known[(user, ip_key(ip))] = True
            while len(self._known) > self.max_keys:
                self._known.popitem(last=False)

    def cancel(self, user, ip, sid=None):
        """The password was never judged (helper down): do not count it."""
        with self._lock:
            for key in self._keys(user[:64], ip, sid).values():
                self._refund(key)


# ---------------------------------------------------------------- sessions

class Session(object):
    def __init__(self, sid, user, admin, now):
        self.sid = sid
        self.user = user
        self.admin = admin
        self.csrf = secrets.token_urlsafe(32)
        self.created = self.seen = now

    def csrf_ok(self, token):
        return isinstance(token, str) and hmac.compare_digest(self.csrf.encode("ascii"),
                                                              token.encode("utf-8", "replace"))


class SessionStore(object):
    """In memory only: a restart signs everybody out."""

    def __init__(self, idle_minutes, per_user=20, total=2000, clock=time.monotonic):
        self.idle = idle_minutes * 60.0
        self.lifetime = max(SESSION_MAX_HOURS * 3600.0, self.idle)
        self.per_user, self.total, self.clock = per_user, total, clock
        self._items = {}
        self._lock = threading.Lock()

    def _expired(self, s, now):
        return now - s.seen > self.idle or now - s.created > self.lifetime

    def create(self, user, admin):
        now = self.clock()
        session = Session(secrets.token_urlsafe(32), user, admin, now)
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

    def get(self, sid):
        now = self.clock()
        with self._lock:
            session = self._items.get(sid)
            if session is None:
                return None
            if self._expired(session, now):
                del self._items[sid]
                return None
            session.seen = now
            return session

    def drop(self, sid):
        with self._lock:
            self._items.pop(sid, None)
