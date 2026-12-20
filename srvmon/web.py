"""HTTPS server: routing, sessions, static files. Runs unprivileged.

Who is asking is decided anew for every request (App.identify), never per connection: a reverse proxy
sends the requests of many people through one connection.
"""
import contextlib
import hmac
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, audit, auth, config, history, notify, power, rights, terminal

MAX_BODY = 64 * 1024
MAX_CONNECTIONS = 256
MAX_PER_SOURCE = 64
REQUEST_SECONDS = 20        # TLS handshake + headers + body, in total (idle keep-alive counts too)
REPLY_SECONDS = 60
PROXY_IDLE_SECONDS = 120    # longer than nginx (60) and cloudflared (90) keep idle connections: else they
                            # would send a request into a connection that we are just closing
PROXY_RESERVE = 64          # connections a proxy cannot take, so that people inside still get in
MAX_PER_VISITOR = 24        # requests at the same time of one address behind the proxy
MAX_MAINTENANCE = 43200     # minutes
COOKIE = "srvmon_session"
RANGES = ("1h", "24h", "7d", "30d")
REPORT_RANGES = RANGES + history.MONTHS
HOST_RE = re.compile(r"(\[[0-9A-Fa-f:.]{2,45}\]|[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,252}))(:[0-9]{1,5})?\Z")
TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".ico": "image/x-icon", ".woff2": "font/woff2", ".json": "application/json"}
# No Strict-Transport-Security: with a self-signed certificate browsers would then refuse the page for good.
HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; base-uri 'none'; form-action 'self'; "
                                "frame-ancestors 'none'; object-src 'none'"),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)


def log(text):
    sys.stderr.write("srvmon: %s\n" % "".join(c if c.isprintable() else "?" for c in text))
    sys.stderr.flush()


class ApiError(Exception):
    def __init__(self, status, code, message, headers=(), extra=()):
        super(ApiError, self).__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers
        self.body = dict(extra, error=code, message=message)


def static_files(root=None):
    """The allow-list: URL path -> (file, type). Nothing outside it is ever opened."""
    root = root or os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    found = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            kind = TYPES.get(os.path.splitext(name)[1].lower())
            if kind and not name.startswith(".") and not os.path.islink(path):
                found["/" + os.path.relpath(path, root).replace(os.sep, "/")] = (path, kind)
    if "/index.html" in found:
        found["/"] = found["/index.html"]
    return found


def _is_loopback(address):
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return address.lower() in ("localhost", "localhost.localdomain")


def host_name(hosts):
    """The address the browser used, from its Host header(s): no port, no IPv6 brackets. "" if unusable."""
    found = HOST_RE.match(hosts[0]) if len(hosts) == 1 else None
    return found.group(1).strip("[]") if found else ""


class Client(object):
    """Who sent one request. external: it came through the reverse proxy."""

    def __init__(self, ip, external, host):
        self.ip, self.external, self.host = ip, external, host


def visitor_address(cfg, headers):
    """The visitor's address as the proxy reports it, or None if that is missing or malformed.

    Everything left of the right-most address that is not a proxy of ours was written by the visitor."""
    lines = headers.get_all(cfg.proxy_client_ip_header) or []
    entries = [e.strip() for e in ",".join(lines).split(",")]
    if len(entries) > 50 or (cfg.proxy_client_ip_header != "X-Forwarded-For" and len(entries) != 1):
        return None
    found = None
    for entry in reversed(entries):
        found = _plain_address(entry)
        if found is None or "%" in entry:       # newer Pythons accept any text after "%" as a scope
            return None
        if not _in_networks(found, cfg.proxy_trusted):
            break
    return str(found)           # all of them ours: somebody on the proxy machine itself


def _plain_address(text):
    """ip_address without the IPv4-in-IPv6 disguise, or None."""
    try:
        address = ipaddress.ip_address(text.partition("%")[0])
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _in_networks(address, networks):
    return any(address.version == net.version and address in net for net in networks)


def _account_exists(name):
    import pwd
    try:
        pwd.getpwnam(name)
        return True
    except (KeyError, ValueError, UnicodeError):
        return False


class App(object):
    """Routes and rules, without sockets. Every collaborator can be replaced by a fake in tests."""

    def __init__(self, cfg, collector=None, history=None, list_jobs=None, authenticate=None,
                 execute_many=None, kill=None, static_root=None, events=None, checks=None, notifier=None):
        self.cfg = cfg
        self.collector = collector
        self.history = history
        self.list_jobs = list_jobs
        self.authenticate = authenticate or auth.authenticate
        self.execute_many = execute_many or power.execute_many
        self.kill = kill or power.kill
        self.events, self.checks, self.notifier = events, checks, notifier
        self.started = time.time()
        self._lock = threading.Lock()
        self._busy = {}             # address behind the proxy -> requests being answered
        self._complained = {}       # kind of proxy mistake -> when it was logged
        self._testing = threading.Lock()
        self.sessions = auth.SessionStore(cfg.session_minutes)
        self.throttle = auth.Throttle(cfg.max_failures, cfg.lockout_minutes,
                                      path=os.path.join(cfg.data_dir, "known-addresses.json"))
        self._policy = threading.RLock()        # between "may sign in" and "has a session" no reload fits
        self.rights = rights.Rights(self.sessions, self._policy, lambda: self.cfg, self.rights_changed)
        self.warnings = auth.PasswordWarnings(os.path.join(cfg.data_dir, "password-warnings.json"),
                                              lambda user: auth.password_day(self.cfg, user))
        self.terminals = terminal.Terminals(self, log)
        self.static = static_files(static_root)
        self.get_routes = {"/api/nodes": self.nodes, "/api/history": self.get_history,
                           "/api/report": self.report, "/api/jobs": self.jobs, "/api/audit": self.audit,
                           "/api/events": self.get_events, "/api/checks": self.get_checks,
                           "/api/settings": self.settings}

    def audit_log(self, user, ip, action, target, result):
        audit.log(self.cfg, user, ip, action, target, result)

    def rights_changed(self, user, text):
        log("%s: %s" % (user, text))
        self.audit_log(user, "", "rights", "", "ok: " + text)

    # -- who is asking

    def is_proxy(self, ip):
        address = _plain_address(ip) if self.cfg.proxy_trusted else None
        return address is not None and _in_networks(address, self.cfg.proxy_trusted)

    def identify(self, ip, headers):
        """Client for this request; ApiError if it came in a way the conf does not allow."""
        cfg = self.cfg
        hosts = headers.get_all("Host") or []
        if len(hosts) > 1:
            raise ApiError(400, "bad_request", "Invalid Host header.")
        host = host_name(hosts)
        name, public = host.lower().rstrip("."), {h.partition(":")[0] for h in cfg.proxy_public_host}
        if not self.is_proxy(ip):
            if name in public:
                raise ApiError(403, "bad_host", "This name works only through the reverse proxy.")
            return Client(ip, False, host)
        if name not in public:
            self.complain("host", "a request from the proxy was refused: its Host header is not in public_host")
            raise ApiError(403, "bad_host", "This address is not set up for access from outside.")
        visitor = visitor_address(cfg, headers)
        if visitor is None:
            self.complain("header", "a request from the proxy was refused: %s is missing or malformed. "
                                    "The proxy must set it" % cfg.proxy_client_ip_header)
            raise ApiError(400, "bad_proxy", "The proxy did not say who is asking.")
        origins = headers.get_all("Origin") or []
        if origins and (len(origins) > 1 or not self.public_origin(origins[0], name)):
            raise ApiError(403, "bad_origin", "Request from another site refused.")
        return Client(visitor, True, host)

    def public_origin(self, origin, name):
        origin = re.sub(r":443\Z", "", origin.lower())
        return any(origin == "https://" + h and h.partition(":")[0] == name for h in self.cfg.proxy_public_host)

    def complain(self, kind, text):
        """Log a set-up mistake, at most once a minute: anybody outside can cause it."""
        now = time.monotonic()
        with self._lock:
            if now - self._complained.get(kind, -60) < 60:
                return
            self._complained[kind] = now
        log(text)

    @contextlib.contextmanager
    def slot(self, who):
        """One visitor must not use up the threads of all others behind the proxy. (People inside are
        limited by their connections.)"""
        if not who.external:
            yield
            return
        key = auth.ip_key(who.ip)
        with self._lock:
            if self._busy.get(key, 0) >= MAX_PER_VISITOR:
                raise ApiError(429, "busy", "Too many requests at the same time.", (("Retry-After", "5"),))
            self._busy[key] = self._busy.get(key, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._busy[key] -= 1
                if not self._busy[key]:
                    del self._busy[key]

    def check_writable(self, session, who, path, ip):
        if who.external and self.cfg.proxy_read_only:
            self.audit_log(session.user, ip, "change", path, "refused: read_only")
            raise ApiError(403, "read_only", "From outside one can only look. Connect from the internal network.")

    def reload(self, cfg):
        with self._policy:
            self.cfg = cfg
            self.throttle.configure(cfg.max_failures, cfg.lockout_minutes)
            ended = self.sessions.review(cfg)
        if ended:
            log("the new configuration ended %d session(s)" % len(ended))
        self.rights.recheck()

    # -- sign-in

    @staticmethod
    def locked(wait):
        return ApiError(429, "locked", "Too many failed attempts. Try again in %d minute(s)." % ((wait + 59) // 60),
                        (("Retry-After", str(wait)),))

    def judge_again(self, cfg, found, external):
        """`found` was checked by `cfg`, which may have been replaced since. Call it holding _policy."""
        now = self.cfg
        if now is cfg:
            return found
        user = auth.judge(now, found.name, found.uid, found.groups)
        if user is None or (external and not now.proxy_trusted):
            return None
        if auth.otp_needed(now, external) and not auth.otp_needed(cfg, external):
            raise ApiError(401, "otp_required", "The rules have just changed. Please sign in again.")
        user.admin = user.admin and found.admin
        return user

    def password_alarm(self, user, ip, external, day):
        """Somebody entered the right password with wrong codes, several times."""
        now = time.time()
        if not self.warnings.add(user, day):
            return
        where = "from outside" if external else "inside"
        self.audit_log(user, ip, "password alarm", where, "warning: right password, but wrong one-time codes again and "
                                                          "again. Somebody may know this password")
        if self.notifier is not None:
            self.notifier.send({"id": "password:%s:%d" % (user, now), "target": user, "kind": "account",
                                "key": "password", "level": "crit", "started": now, "ended": None, "ack": None,
                                "text": "Address %s, %s" % (ip, where)}, "opened")

    def check_password(self, cfg, user, password, ip, sid=None, external=False, otp=None):
        """User or None; ApiError 429 when throttled, 503 when the helper cannot answer.
        sid: set when a signed-in user repeats the password; strangers' failures then do not matter."""
        known = bool(sid) or self.throttle.known(user, ip, external)
        wait = self.throttle.begin(user, ip, sid, external)
        if wait:
            raise self.locked(wait)
        try:
            found = self.authenticate(cfg, user, password, known, otp=otp, external=external)
        except auth.OtpNeeded as e:         # stays counted as a failure until the code comes
            if e.code == "otp_required":
                raise ApiError(401, "otp_required", "Please enter the 6-digit code from your phone app.")
            raise ApiError(401, "otp_not_set_up", "One-time codes are not set up for this account. "
                                                  "An administrator can do it with: srvmonctl totp")
        except auth.WrongCode as e:
            if e.alarm:
                self.password_alarm(e.user or user, ip, external, e.day)
            return None
        except auth.Paused as e:
            self.password_alarm(e.user or user, ip, external, e.day)
            raise self.locked(e.wait)
        except auth.HelperError as e:
            self.throttle.cancel(user, ip, sid, external)
            log("sign-in unavailable: %s" % e)
            raise ApiError(503, "auth_unavailable", "The sign-in service is not available: %s" % e)
        except Exception:
            self.throttle.cancel(user, ip, sid, external)
            raise
        if found is not None:
            self.throttle.success(user, ip, sid, external)
        return found

    def login(self, body, who, old_sid):
        ip, cfg = who.ip, self.cfg
        user, password = body.get("username"), body.get("password")
        if not isinstance(user, str) or not isinstance(password, str):
            raise ApiError(400, "bad_request", "username and password are required")
        # What was typed as a user name may be a password: only real account names are written down.
        shown = user if _account_exists(user) else "(unknown account)"
        try:
            found = self.check_password(cfg, user, password, ip, None, who.external, body.get("otp"))
            with self._policy:
                found = found and self.judge_again(cfg, found, who.external)
                session = found and self.sessions.create(
                    found.name, found.admin, external=who.external, uid=found.uid, groups=found.groups,
                    otp=auth.otp_needed(cfg, who.external))
                if session:
                    self.rights.signed_in(found.name)
        except ApiError as e:
            self.audit_log(shown, ip, "login", "", "refused: " + e.code)
            raise
        if found is None:
            self.audit_log(shown, ip, "login", "", "refused: bad_credentials")
            raise ApiError(401, "bad_credentials", "Wrong user name or password, or no access.")
        if old_sid:
            self.sessions.drop(old_sid)
        self.audit_log(found.name, ip, "login", "from outside" if who.external else "",
                       "ok (admin)" if found.admin else "ok")
        return session

    # -- GET

    def me(self, session, who):
        main = self.cfg.main
        own = "" if who.external else who.host      # the public name is no use for ssh
        return {"user": session.user, "admin": session.admin, "csrf": session.csrf,
                "site": self.cfg.site, "version": __version__, "contact": self.cfg.contact,
                "main_name": main.name, "main_address": own if _is_loopback(main.address) else main.address,
                "terminal": terminal.refusal(self.cfg, session) is None,
                "external": who.external, "read_only": who.external and self.cfg.proxy_read_only,
                # Not to the outside: whoever sits there may be the one who knows the password.
                "password_warning": None if who.external else self.warnings.get(session.user)}

    def nodes(self, session, query):
        return {"time": time.time(), "interval": self.cfg.interval, "nodes": self.collector.snapshot()}

    def node(self, name):
        node = self.cfg.node(name)
        if node is None:
            raise ApiError(404, "unknown_node", "No such node.")
        return node

    @staticmethod
    def range_of(query, allowed):
        value = query.get("range", ["24h"])[0]
        if value not in allowed:
            raise ApiError(400, "bad_request", "range must be one of " + ", ".join(allowed))
        return value

    def get_history(self, session, query):
        node = self.node(query.get("node", [""])[0])
        return {"points": self.history.series(node.name, self.range_of(query, RANGES))}

    def report(self, session, query):
        name, now = self.range_of(query, REPORT_RANGES), int(time.time())
        start, end = history.span(name, now)
        out = {"from": start, "to": end, "nodes": self.history.report(name, now),
               "users": self.history.users(name, now)}
        first = self.history.first()
        if first is None or first - start >= history.MINUTE:
            out["data_from"] = first        # the range is incomplete; null = nothing recorded yet
        return out

    def jobs(self, session, query):
        return self.list_jobs(self.cfg)

    def audit(self, session, query):
        self.need_admin(session)
        return {"entries": audit.read(self.cfg, 200)}

    def get_events(self, session, query):
        state, days = query.get("state", ["open"])[0], query.get("days", ["30"])[0]
        if state not in ("open", "all") or not re.match(r"[0-9]{1,4}\Z", days) or int(days) < 1:
            raise ApiError(400, "bad_request", "state must be open or all, days a number from 1")
        return {"events": self.events.list(state, int(days))}

    def get_checks(self, session, query):
        return {"checks": self.checks.snapshot()}

    def settings(self, session, query):
        """What is switched on, for administrators. Never a secret, not even its beginning."""
        self.need_admin(session)
        cfg = self.cfg
        return {"version": __version__, "python": ".".join(str(n) for n in sys.version_info[:3]),
                "notify": {"channels": self.notifier.status(), "min_level": cfg.notify_min_level,
                           "repeat_hours": cfg.notify_repeat_hours, "language": cfg.notify_language,
                           "link": cfg.notify_link, "mail_to": cfg.notify_mail_to if cfg.notify_smtp_host else []},
                "proxy": {"on": bool(cfg.proxy_trusted), "public_host": cfg.proxy_public_host,
                          "trusted": [str(n) for n in cfg.proxy_trusted],
                          "client_ip_header": cfg.proxy_client_ip_header, "read_only": cfg.proxy_read_only},
                "terminal": {"enabled": cfg.terminal_enabled, "idle_minutes": cfg.terminal_idle_minutes,
                             "max_hours": cfg.terminal_max_hours, "external": cfg.terminal_external},
                "totp": cfg.totp, "metrics": bool(cfg.metrics_token), "checks": len(cfg.checks),
                "allow_main_power": cfg.allow_main_power, "session_minutes": cfg.session_minutes}

    def health(self):
        """True while poll rounds keep finishing."""
        last = self.collector.last_round() or self.started
        return time.time() - last <= 3 * self.cfg.interval

    def metrics(self, who, headers):
        from . import promtext
        token = self.cfg.metrics_token
        if not token or who.external:
            raise ApiError(404, "not_found", "Not found.")
        given = headers.get("Authorization", "").encode("utf-8", "replace")
        if not hmac.compare_digest(given, b"Bearer " + token.encode("ascii")):
            raise ApiError(401, "unauthorized", "A valid bearer token is needed.", (("WWW-Authenticate", "Bearer"),))
        return promtext.render(self.collector.snapshot(), self.checks.snapshot())

    def processes(self, name):
        return {"time": time.time(), "processes": self.collector.processes(self.node(name).name)}

    @staticmethod
    def need_admin(session):
        if not session.admin:
            raise ApiError(403, "forbidden", "Administrators only.")

    # -- POST

    def logout(self, session, body, ip):
        self.sessions.drop(session.sid)
        self.audit_log(session.user, ip, "logout", "", "ok")
        return {"ok": True}

    @staticmethod
    def text_of(body, key, limit):
        text = body.get(key, "")
        if text is None:
            return ""
        if not isinstance(text, str) or len(text) > limit:
            raise ApiError(400, "bad_request", "%s: at most %d characters" % (key, limit))
        return " ".join("".join(c if c.isprintable() else " " for c in text).split())

    @contextlib.contextmanager
    def refusals_logged(self, session, ip, action, target):
        try:
            yield
        except ApiError as e:
            self.audit_log(session.user, ip, action, target, "refused: " + e.code)
            raise

    def ack(self, session, number, body, ip):
        with self.refusals_logged(session, ip, "ack", "event " + number[:12]):
            self.need_admin(session)
            note = self.text_of(body, "note", 500)
            event = self.events.ack(int(number), session.user, note) if re.match(r"[0-9]{1,15}\Z", number) else None
            if event is None:
                raise ApiError(404, "unknown_event", "This problem is already over, or does not exist.")
        self.audit_log(session.user, ip, "ack", "%s %s" % (event["target"], event["key"]), "ok")
        return {"ok": True, "event": event}

    def close_event(self, session, number, body, who):
        """For something that vanished from the data: an administrator says it needs nobody any more."""
        with self.refusals_logged(session, who.ip, "close", "event " + number[:12]):
            self.need_admin(session)
            if who.external:                # also with read_only = no: somebody should have looked at the machine
                raise ApiError(403, "read_only", "Only from the internal network.")
            note = self.text_of(body, "note", 500)
            event = self.events.close_event(int(number), session.user, note) \
                if re.match(r"[0-9]{1,15}\Z", number) else None
            if event is None:
                raise ApiError(404, "unknown_event", "This problem is already over, or it is still being reported and "
                                                     "cannot be closed by hand.")
        self.audit_log(session.user, who.ip, "close", "%s %s" % (event["target"], event["key"]),
                       "ok: " + note if note else "ok")
        return {"ok": True, "event": event}

    def maintenance(self, session, body, ip):
        names, minutes = body.get("targets"), body.get("minutes")
        shown = ",".join(n for n in names[:50] if isinstance(n, str)) if isinstance(names, list) else ""
        with self.refusals_logged(session, ip, "maintenance", shown):
            self.need_admin(session)
            reason = self.text_of(body, "reason", 200)
            if not isinstance(minutes, int) or isinstance(minutes, bool) or not 0 <= minutes <= MAX_MAINTENANCE:
                raise ApiError(400, "bad_request", "minutes must be 0 to %d" % MAX_MAINTENANCE)
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                raise ApiError(400, "bad_request", "targets must be a list of names")
            known = {n.name for n in self.cfg.nodes} | {c.name for c in self.cfg.checks}
            if not set(names) <= known:
                raise ApiError(404, "unknown_node", "No such node or check.")
        until = int(time.time()) + minutes * 60 if minutes else None
        self.events.set_maintenance(sorted(set(names)), until, session.user, reason)
        self.audit_log(session.user, ip, "maintenance", shown, "ok: %d minutes" % minutes if minutes else "ok: ended")
        return {"ok": True, "until": until}

    def notify_test(self, session, body, ip):
        with self.refusals_logged(session, ip, "notify test", ""):
            self.need_admin(session)
            if not self._testing.acquire(blocking=False):
                raise ApiError(429, "busy", "A test is already running.", (("Retry-After", "10"),))
        try:
            results = self.notifier.test()
        finally:
            self._testing.release()
        self.audit_log(session.user, ip, "notify test", "", "ok: " + ", ".join(
            "%s %s" % (r["channel"], "delivered" if r["ok"] else "failed") for r in results) if results else "nothing set up")
        return {"results": results}

    def kill_process(self, session, name, body, ip):
        node = self.node(name)
        pid, start, signame = body.get("pid"), body.get("start"), body.get("signal")
        target = "%s pid %s" % (node.name, pid if isinstance(pid, int) else "?")
        action = "kill -%s" % (signame if signame in ("TERM", "KILL") else "?")
        try:
            self.need_admin(session)
            for value in (pid, start):
                if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 2 ** 63:
                    raise ApiError(400, "bad_request", "pid and start must be whole numbers")
            if signame not in ("TERM", "KILL"):
                raise ApiError(400, "bad_request", "signal must be TERM or KILL")
        except ApiError as e:
            self.audit_log(session.user, ip, action, target, "refused: " + e.code)
            raise
        ok, message = self.kill(self.cfg, node, pid, start, signame)
        self.audit_log(session.user, ip, action, target, ("ok: " if ok else "failed: ") + message)
        return {"ok": ok, "message": message}

    @contextlib.contextmanager
    def terminal_refusals(self):
        try:
            yield
        except terminal.Refused as e:
            raise ApiError(e.status, e.code, e.message, (("Retry-After", str(e.wait)),) if e.wait else ())

    def open_terminal(self, session, body, ip):
        """A ticket; the terminal itself starts with the WebSocket that brings it."""
        name, login = body.get("node"), body.get("login")
        node = self.cfg.node(name) if isinstance(name, str) else None
        login = session.user if login in (None, "") else login
        known = node is None or node.role != "main" or (isinstance(login, str) and _account_exists(login))
        # What was typed as a name may be a password, so it is not written down.
        target = "%s%s" % (node.name if node else "", "" if known else " (unknown account)")
        with self.refusals_logged(session, ip, "terminal open", target), self.terminal_refusals():
            problem = terminal.refusal(self.cfg, session)
            if problem:
                raise problem
            self.rights.refresh(session.user, wait=3)       # still an administrator, still not locked?
            if self.sessions.peek(session.sid, session.external) is not session:
                raise ApiError(401, "unauthorized", "Please sign in.")
            return {"ticket": self.terminals.offer(session, ip, node or self.node(name), login, known)}

    def power(self, session, body, ip, external=False):
        action, names = body.get("action"), body.get("nodes")
        shown = action if action in power.ACTIONS else "invalid action"
        target = ",".join(n for n in names[:50] if isinstance(n, str)) if isinstance(names, list) else ""
        try:
            nodes = self.power_checked(session, body, action, names, ip, external)
        except ApiError as e:
            self.audit_log(session.user, ip, shown, target, "refused: " + e.code)
            raise
        if action != "status":
            # Written first: after a main-node shutdown there may be no time to write the result.
            for node in nodes:
                self.audit_log(session.user, ip, action, node.name, "requested")
        results = self.execute_many(self.cfg, nodes, action)
        for r in results:
            self.audit_log(session.user, ip, action, r["node"], ("ok: " if r["ok"] else "failed: ") + r["message"])
        if action != "status" and self.collector is not None:
            for node in nodes:
                self.collector.refresh(node.name)       # only marks the node as due
        return {"results": results}

    def power_checked(self, session, body, action, names, ip, external):
        self.need_admin(session)
        if action not in power.ACTIONS:
            raise ApiError(400, "bad_request", "action must be one of " + ", ".join(power.ACTIONS))
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise ApiError(400, "bad_request", "nodes must be a list of node names")
        nodes = [self.node(n) for n in sorted(set(names), key=names.index)]
        if any(n.role == "main" for n in nodes) and body.get("confirm") != self.cfg.main.name:
            raise ApiError(400, "confirm_required", "Type the main node's name to confirm.")
        if action != "status":
            password, cfg = body.get("password"), self.cfg
            fresh = None
            if isinstance(password, str) and password:
                fresh = self.check_password(cfg, session.user, password, ip, session.sid, external, body.get("otp"))
            if fresh is None or fresh.name != session.user:
                raise ApiError(401, "bad_password", "Wrong password. Nothing was done.")
            with self._policy:                  # rights may have changed since sign-in, or just now
                fresh = self.judge_again(cfg, fresh, external)
                session.admin = fresh is not None and fresh.admin
                self.need_admin(session)
                if self.sessions.get(session.sid, external) is None:
                    raise ApiError(401, "unauthorized", "Please sign in.")
                if external and self.cfg.proxy_read_only:
                    raise ApiError(403, "read_only", "From outside one can only look.")
        return nodes


class _StrictLines(object):
    """The request head, line by line. Python's parser also ends a line at a bare CR, which a proxy in
    front may pass on as part of a value: a visitor could so smuggle in a header of the proxy."""

    def __init__(self, stream):
        self.stream, self.bad = stream, False

    def readline(self, limit=-1):
        line = self.stream.readline(limit)
        if line and (not line.endswith(b"\r\n") or b"\r" in line[:-2] or b"\0" in line or line[:1] in (b" ", b"\t")):
            self.bad = True
        return line


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "srvmon"
    sys_version = ""
    _replied = False
    _after = None
    who = None

    # -- replies

    def reply(self, status, body, kind, extra=(), cache="no-store"):
        self._replied = True
        self.server.set_deadline(self.connection, REPLY_SECONDS)
        self.send_response(status)
        for name, value in HEADERS + (("Cache-Control", cache), ("Content-Type", kind),
                                      ("Content-Length", str(len(body)))) + tuple(extra):
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def reply_json(self, status, data, extra=()):
        self.reply(status, json.dumps(data, allow_nan=False).encode("ascii"), "application/json", extra)

    def send_error(self, code, message=None, explain=None):
        """Used by the base class for malformed requests."""
        self.close_connection = True
        if getattr(self, "request_version", "") == "HTTP/0.9" or not hasattr(self, "request_version"):
            self.request_version = "HTTP/1.1"
        self.command = getattr(self, "command", None)
        self.reply_json(code, {"error": "bad_request", "message": "The request was not understood."})

    def log_request(self, code="-", size="-"):
        if isinstance(code, int) and code >= 400:
            path = urlsplit(getattr(self, "path", "") or "").path[:200]     # never the query string
            log("%s %s %s -> %d" % (self.who.ip if self.who else self.client_address[0], self.command, path, code))

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        self._replied, self._after, self.who = False, None, None       # nothing is carried over from the previous request
        proxy = self.server.app.is_proxy(self.client_address[0])
        self.server.set_deadline(self.connection, PROXY_IDLE_SECONDS if proxy else REQUEST_SECONDS)
        BaseHTTPRequestHandler.handle_one_request(self)

    def parse_request(self):
        stream = self.rfile
        self.rfile = lines = _StrictLines(stream)
        try:
            if not BaseHTTPRequestHandler.parse_request(self):
                return False
        finally:
            self.rfile = stream
        first = self.raw_requestline
        if lines.bad or not first.endswith(b"\r\n") or b"\r" in first[:-2] or b"\0" in first \
                or getattr(self, "headers", None) is None or self.headers.defects or self.headers.get_payload():
            self.send_error(400)
            return False
        return True

    def check_framing(self):
        """Where this request ends must be beyond doubt, or a proxy and we could disagree about it."""
        if self.headers.get_all("Transfer-Encoding"):
            raise ApiError(411, "bad_request", "A Content-Length header is required.")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1 or not all(re.match(r"[0-9]{1,9}\Z", n) for n in lengths) \
                or (self.command != "POST" and any(int(n) for n in lengths)) or not self.path.startswith("/"):
            raise ApiError(400, "bad_request", "The request was not understood.")

    # -- requests

    def do_GET(self):
        self.run(self.get)

    do_HEAD = do_GET

    def do_POST(self):
        self.run(self.post)

    def other_method(self):
        self.run(self.method_not_allowed)

    def method_not_allowed(self):
        self.close_connection = True
        self.reply_json(405, {"error": "method_not_allowed", "message": "Method not allowed."},
                        (("Allow", "GET, HEAD, POST"),))

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = other_method

    def run(self, handler):
        keep, self.close_connection = self.close_connection, True       # unless everything is in order
        app = self.server.app
        try:
            self.check_framing()
            if urlsplit(self.path).path == "/healthz" and self.command in ("GET", "HEAD"):
                self.close_connection = keep
                fine = app.health()
                return self.reply(200 if fine else 503, b"ok\n" if fine else b"stale\n", "text/plain; charset=utf-8")
            self.who = app.identify(self.client_address[0], self.headers)
            with app.slot(self.who):
                self.close_connection = keep
                handler()
            if self._after:                 # a terminal: it may take hours, so it is in no limit for requests
                self._after()
        except ApiError as e:
            self.reply_json(e.status, e.body, e.headers)
        except (OSError, ssl.SSLError):
            self.close_connection = True
        except Exception as e:
            # Type and place only: the text of an exception could quote request data.
            tb = e.__traceback__
            while tb.tb_next:
                tb = tb.tb_next
            log("internal error: %s at %s:%d" % (type(e).__name__,
                                                  os.path.basename(tb.tb_frame.f_code.co_filename), tb.tb_lineno))
            self.close_connection = True
            if not self._replied:
                self.reply_json(500, {"error": "internal", "message": "Internal error. See the service log."})

    def session_id(self):
        for part in ";".join(self.headers.get_all("Cookie") or []).split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value[:128]
        return ""

    def session(self):
        session = self.server.app.sessions.get(self.session_id(), self.who.external)
        if session is None:
            # The login page shows the site name, so it travels with this answer.
            raise ApiError(401, "unauthorized", "Please sign in.", extra={"site": self.server.app.cfg.site})
        return session

    def get(self):
        app = self.server.app
        url = urlsplit(self.path)
        if url.path == "/metrics":
            self.server.set_deadline(self.connection, None)
            return self.reply(200, app.metrics(self.who, self.headers).encode("utf-8"),
                              "text/plain; version=0.0.4; charset=utf-8")
        if not url.path.startswith("/api/"):
            return self.static(url.path)
        session = self.session()
        self.server.set_deadline(self.connection, None)
        if url.path == "/api/terminal/ws":
            return self.terminal_socket(session)
        if url.path == "/api/me":
            return self.reply_json(200, app.me(session, self.who))
        route = app.get_routes.get(url.path)
        if route:
            return self.reply_json(200, route(session, parse_qs(url.query)))
        parts = url.path.split("/")
        if len(parts) == 5 and parts[2] == "nodes" and parts[4] == "processes":
            return self.reply_json(200, app.processes(unquote(parts[3])))
        raise ApiError(404, "not_found", "Not found.")

    def terminal_socket(self, session):
        """Take the connection over for a terminal. It has no CSRF token, so the Origin header is what
        keeps other sites out; browsers always send it here. The ticket then comes as the first message."""
        app = self.server.app
        if len(self.headers.get_all("Origin") or []) != 1:
            raise ApiError(403, "bad_origin", "Request without an Origin header refused.")
        if not self.who.external:           # else it was compared in App.identify
            self.check_inside_origin()
        with app.refusals_logged(session, self.who.ip, "terminal open", ""), app.terminal_refusals():
            problem = terminal.refusal(app.cfg, session)
            if problem:
                raise problem
        with app.terminal_refusals():
            if self.command != "GET" or self.request_version != "HTTP/1.1":
                raise ApiError(400, "bad_request", "This address is for the terminal page only.")
            accept = terminal.accept_key(self.headers)
        self.close_connection = self._replied = True
        self.send_response(101)
        for name, value in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", accept)):
            self.send_header(name, value)
        self.end_headers()
        self.connection.settimeout(0)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)     # so that Ctrl+C soon shows
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            early = self.rfile.peek(1)      # what was read together with the request
        except (ssl.SSLWantReadError, BlockingIOError):
            early = b""
        channel = terminal.Channel(self.connection, early)
        try:
            found = app.terminals.first_message(channel, session)
        except terminal.Closed as e:
            if e.code:
                channel.finish("error", e.code)
            return
        self._after = lambda: (self.server.detach(self.connection, self.client_address[0]),
                               app.terminals.run(channel, found))

    def static(self, path):
        entry = self.server.app.static.get(path)
        if entry is None:
            return self.reply(404, b"Not found\n", "text/plain; charset=utf-8")
        with open(entry[0], "rb") as f:
            body = f.read()
        return self.reply(200, body, entry[1], cache="no-cache")

    def check_origin(self):
        """A second lock besides SameSite and the CSRF token; the only one that covers login."""
        if self.who.external:               # a value that is there was compared in App.identify
            if not self.headers.get("Origin"):
                raise ApiError(403, "bad_origin", "Request without an Origin header refused.")
        else:
            self.check_inside_origin()
        if self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            raise ApiError(403, "bad_origin", "Request from another site refused.")

    def check_inside_origin(self):
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or not HOST_RE.match(hosts[0]):
            raise ApiError(400, "bad_request", "Invalid Host header.")
        host = hosts[0].lower()
        origin = self.headers.get("Origin")
        if origin is not None:
            source = origin.lower()
            if source not in ("https://" + host, "https://" + re.sub(r":443\Z", "", host)):
                raise ApiError(403, "bad_origin", "Request from another site refused.")

    def read_raw(self):
        """Read the (small) body before any other check: closing a connection with unread data makes
        TCP reset it, and the browser would then see a network error instead of our answer."""
        lengths = self.headers.get_all("Content-Length") or []
        if not lengths:                     # everything else about it was settled by check_framing
            raise ApiError(411, "bad_request", "A Content-Length header is required.")
        length = int(lengths[0])
        if length > MAX_BODY:
            raise ApiError(413, "too_large", "The request is too large.")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ApiError(400, "bad_request", "Incomplete request.")
        return raw

    def parse_body(self, raw):
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "bad_request", "Content-Type must be application/json.")
        try:
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except (ValueError, RecursionError):
            raise ApiError(400, "bad_request", "The request body is not valid JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "bad_request", "The request body must be a JSON object.")
        return body

    def post(self):
        keep, self.close_connection = self.close_connection, True   # stays so if the body is not consumed
        app = self.server.app
        path = urlsplit(self.path).path
        ip = self.who.ip
        raw = self.read_raw()
        self.close_connection = keep
        self.server.set_deadline(self.connection, None)
        self.check_origin()
        if path == "/api/login":
            body = self.parse_body(raw)
            session = app.login(body, self.who, self.session_id())
            return self.reply_json(200, {"user": session.user, "admin": session.admin, "csrf": session.csrf},
                                   (self.cookie(session.sid),))
        session = self.session()
        if not session.csrf_ok(self.headers.get("X-CSRF-Token")):
            raise ApiError(403, "csrf", "The page is out of date. Reload it.")
        body = self.parse_body(raw)
        if path == "/api/logout":
            return self.reply_json(200, app.logout(session, body, ip), (self.cookie("", "; Max-Age=0"),))
        app.check_writable(session, self.who, path, ip)     # everything but logout, also routes added later
        if path == "/api/power":
            return self.reply_json(200, app.power(session, body, ip, self.who.external))
        if path == "/api/terminal":
            return self.reply_json(200, app.open_terminal(session, body, ip))
        if path == "/api/maintenance":
            return self.reply_json(200, app.maintenance(session, body, ip))
        if path == "/api/notify/test":
            return self.reply_json(200, app.notify_test(session, body, ip))
        parts = path.split("/")
        if len(parts) == 5 and parts[1:3] == ["api", "nodes"] and parts[4] == "kill":
            return self.reply_json(200, app.kill_process(session, unquote(parts[3]), body, ip))
        if len(parts) == 5 and parts[1:3] == ["api", "events"] and parts[4] == "ack":
            return self.reply_json(200, app.ack(session, parts[3], body, ip))
        if len(parts) == 5 and parts[1:3] == ["api", "events"] and parts[4] == "close":
            return self.reply_json(200, app.close_event(session, parts[3], body, self.who))
        raise ApiError(404, "not_found", "Not found.")

    @staticmethod
    def cookie(value, extra=""):
        return "Set-Cookie", "%s=%s; Path=/; HttpOnly; Secure; SameSite=Strict%s" % (COOKIE, value, extra)


def tls_context(cfg):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # Not minimum_version: Python 3.6 has no such attribute.
    for name in ("OP_NO_SSLv2", "OP_NO_SSLv3", "OP_NO_TLSv1", "OP_NO_TLSv1_1", "OP_NO_COMPRESSION",
                 "OP_CIPHER_SERVER_PREFERENCE", "OP_NO_RENEGOTIATION"):
        ctx.options |= getattr(ssl, name, 0)
    ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20:!aNULL")
    ctx.load_cert_chain(cfg.tls_cert, cfg.tls_key)
    return ctx


class Server(object):
    """One thread per connection, with caps. The TLS handshake happens in the thread, so a client
    that connects and stays silent costs one slot for REQUEST_SECONDS and delays nobody."""

    def __init__(self, cfg, app):
        self.app = app
        self.tls = tls_context(cfg)
        family = socket.AF_INET6 if ":" in cfg.listen else socket.AF_INET
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6 and cfg.listen == "::":
            self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        self.sock.bind((cfg.listen, cfg.port))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self._lock = threading.Lock()
        self._deadlines = {}        # socket -> monotonic time; one total per phase beats slow-drip clients
        self._sources = {}
        self._active = 0
        self._detached = set()      # sockets of open terminals: these have their own, much lower limit
        self._stop = threading.Event()

    def set_deadline(self, sock, seconds):
        with self._lock:
            if seconds is None:
                self._deadlines.pop(sock, None)
            else:
                self._deadlines[sock] = time.monotonic() + seconds

    def _watch(self):
        while not self._stop.wait(1.0):
            now = time.monotonic()
            with self._lock:
                for sock in [s for s, t in self._deadlines.items() if t < now]:
                    del self._deadlines[sock]
                    try:
                        # The plain-socket method: SSLSocket.shutdown would change state under its thread.
                        socket.socket.shutdown(sock, socket.SHUT_RDWR)
                    except OSError:
                        pass

    def serve_forever(self):
        threading.Thread(target=self._watch, daemon=True).start()
        self.sock.settimeout(1.0)
        while not self._stop.is_set():
            try:
                conn, address = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self._stop.is_set():
                    time.sleep(0.2)         # e.g. out of file descriptors
                continue
            ip = address[0]
            if ip.startswith("::ffff:") and "." in ip:
                ip = ip[7:]
            source = auth.ip_key(ip)
            most = MAX_CONNECTIONS - PROXY_RESERVE if self.app.is_proxy(ip) else MAX_PER_SOURCE
            with self._lock:
                full = self._active >= MAX_CONNECTIONS or self._sources.get(source, 0) >= most
                if not full:
                    self._active += 1
                    self._sources[source] = self._sources.get(source, 0) + 1
            if full:
                conn.close()
                continue
            try:
                threading.Thread(target=self._serve, args=(conn, (ip, address[1]), source), daemon=True).start()
            except RuntimeError:
                conn.close()
                self._release(source)
        self.sock.close()

    def detach(self, sock, ip):
        """Do not count this connection any more: terminals must not use up the places of the pages."""
        self._release(auth.ip_key(ip))
        with self._lock:
            self._detached.add(sock)

    def _release(self, source):
        with self._lock:
            self._active -= 1
            self._sources[source] -= 1
            if not self._sources[source]:
                del self._sources[source]

    def _serve(self, conn, address, source):
        current = conn
        try:
            proxy = self.app.is_proxy(address[0])
            conn.settimeout(PROXY_IDLE_SECONDS + 10 if proxy else REPLY_SECONDS)
            self.set_deadline(conn, REQUEST_SECONDS)
            first = conn.recv(1, socket.MSG_PEEK)
            if first and first != b"\x16":          # 0x16 starts every TLS handshake
                return self._plain_http(conn, proxy)
            if not first:
                return
            current = self.tls.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)
            self.set_deadline(conn, None)
            self.set_deadline(current, REQUEST_SECONDS)
            current.do_handshake()
            Handler(current, address, self)
            self._linger(current)
        except (OSError, ValueError):               # ssl.SSLError is an OSError
            pass
        except Exception as e:
            log("connection error: %s" % type(e).__name__)
        finally:
            with self._lock:
                counted = current not in self._detached
                self._detached.discard(current)
            for sock in (conn, current):
                self.set_deadline(sock, None)
                try:
                    sock.close()
                except OSError:
                    pass
            if counted:
                self._release(source)

    @staticmethod
    def _linger(sock):
        """After refusing an oversized body: let the client read the answer before the socket dies."""
        raw = socket.socket
        raw.shutdown(sock, socket.SHUT_WR)
        raw.settimeout(sock, 0.5)
        end = time.monotonic() + 2
        while time.monotonic() < end and raw.recv(sock, 65536):
            pass

    @staticmethod
    def _plain_http(conn, proxy):
        """http:// on the https port: point a browser to the right address instead of hanging."""
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 8192:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        found = re.search(rb"\r\nhost:[ \t]*([^\r\n]{1,260}?)[ \t]*\r\n", data, re.I)
        host = found.group(1).decode("latin-1") if found else ""
        if not proxy and data.startswith((b"GET ", b"HEAD ")) and HOST_RE.match(host):
            head = "HTTP/1.1 307 Temporary Redirect\r\nLocation: https://%s/\r\n" % host
        else:
            head = "HTTP/1.1 400 Bad Request\r\n"
        body = "This port speaks HTTPS only. Use https:// in the address.\n"
        conn.sendall((head + "Content-Type: text/plain\r\nCache-Control: no-store\r\nContent-Length: %d\r\n"
                      "Connection: close\r\n\r\n%s" % (len(body), body)).encode("ascii"))

    def stop(self):
        self._stop.set()


def warn_if_exposed(cfg):
    if cfg.proxy_public_host and cfg.totp == "off":
        log("WARNING: %s is meant for access from outside, but totp = off: a guessed or stolen Linux password "
            "is enough to get in. Set totp = external in [auth]" % ", ".join(cfg.proxy_public_host))


class Reloader(object):
    """SIGHUP: read the conf again, without ending sessions or connections."""

    FIXED = ("listen", "port", "data_dir", "service_user")     # need a restart

    def __init__(self, cfg, server, parts):
        self.cfg, self.server, self.parts = cfg, server, parts
        self.wanted = []            # a list, because a signal handler must not touch a lock

    def run(self):
        while True:
            time.sleep(0.5)
            if self.wanted:
                del self.wanted[:]
                self.reload()

    def reload(self):
        """True if the new conf is in use."""
        try:
            cfg = config.load(self.cfg.path)
            tls = tls_context(cfg)          # also takes over a renewed certificate
        except config.ConfigError as e:
            log("reload: the old configuration stays in use: %s" % e)
            return False
        except (OSError, ValueError) as e:
            log("reload: the old configuration stays in use: TLS certificate or key: %s" % e)
            return False
        for key in self.FIXED:
            if getattr(cfg, key) != getattr(self.cfg, key):
                log("reload: [server] %s changes only with a restart" % key)
                setattr(cfg, key, getattr(self.cfg, key))
        self.cfg, self.server.tls = cfg, tls
        for part in [self.server.app] + list(self.parts):
            try:
                part.reload(cfg)
            except Exception as e:
                log("reload: %s did not take the new configuration (%s); restart the service"
                    % (type(part).__name__, type(e).__name__))
        log("reload: the new configuration is in use")
        warn_if_exposed(cfg)
        return True


def main(cfg):
    from . import checks, collector, events, jobs
    store = history.History(os.path.join(cfg.data_dir, "history.db"), cfg.retention_days)
    notifier = notify.Notifier(cfg, os.path.join(cfg.data_dir, "notify-queue.json"))
    book = events.Events(os.path.join(cfg.data_dir, "events.db"), cfg)
    book.on_change = notifier.send
    watcher = checks.Checks(cfg)
    poller = collector.Collector(cfg, store)
    poller.attach(book, watcher)
    server = Server(cfg, App(cfg, poller, store, jobs.list_jobs, events=book, checks=watcher, notifier=notifier))
    reloader = Reloader(cfg, server, [poller, watcher, book, notifier])
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: (server.app.terminals.stop(), server.stop()))
    signal.signal(signal.SIGHUP, lambda *_: reloader.wanted.append(1))
    notifier.start()
    watcher.start()
    poller.start()
    server.app.rights.start()
    threading.Thread(target=reloader.run, name="srvmon-reload", daemon=True).start()
    log("listening on https://%s:%d" % (cfg.listen, server.port))
    warn_if_exposed(cfg)
    try:
        server.serve_forever()
    finally:
        server.app.rights.stop()
        server.app.terminals.stop()     # if it was not a signal
        notifier.stop()         # early: if systemd loses patience below, the queue is already safe
        poller.stop()
        watcher.stop()
        book.close()
        store.close()
        server.app.terminals.wait(3)
    return 0
