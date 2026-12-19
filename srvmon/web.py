"""HTTPS server: routing, sessions, static files. Runs unprivileged."""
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

from . import __version__, audit, auth, history, power

MAX_BODY = 64 * 1024
MAX_CONNECTIONS = 256
MAX_PER_SOURCE = 64
REQUEST_SECONDS = 20        # TLS handshake + headers + body, in total (idle keep-alive counts too)
REPLY_SECONDS = 60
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
                 execute_many=None, kill=None, static_root=None):
        self.cfg = cfg
        self.collector = collector
        self.history = history
        self.list_jobs = list_jobs
        self.authenticate = authenticate or auth.authenticate
        self.execute_many = execute_many or power.execute_many
        self.kill = kill or power.kill
        self.sessions = auth.SessionStore(cfg.session_minutes)
        self.throttle = auth.Throttle(cfg.max_failures, cfg.lockout_minutes)
        self.static = static_files(static_root)
        self.get_routes = {"/api/nodes": self.nodes, "/api/history": self.get_history,
                           "/api/report": self.report, "/api/jobs": self.jobs, "/api/audit": self.audit}
        self.post_routes = {"/api/logout": self.logout, "/api/power": self.power}

    def audit_log(self, user, ip, action, target, result):
        audit.log(self.cfg, user, ip, action, target, result)

    # -- sign-in

    def check_password(self, user, password, ip, sid=None):
        """User or None; ApiError 429 when throttled, 503 when the helper cannot answer.
        sid: set when a signed-in user repeats the password; strangers' failures then do not matter."""
        known = bool(sid) or self.throttle.known(user, ip)
        wait = self.throttle.begin(user, ip, sid)
        if wait:
            raise ApiError(429, "locked", "Too many failed attempts. Try again in %d minute(s)."
                           % ((wait + 59) // 60), (("Retry-After", str(wait)),))
        try:
            found = self.authenticate(self.cfg, user, password, known)
        except auth.HelperError as e:
            self.throttle.cancel(user, ip, sid)
            log("sign-in unavailable: %s" % e)
            raise ApiError(503, "auth_unavailable", "The sign-in service is not available: %s" % e)
        except Exception:
            self.throttle.cancel(user, ip, sid)
            raise
        if found is not None:
            self.throttle.success(user, ip, sid)
        return found

    def login(self, body, ip, old_sid):
        user, password = body.get("username"), body.get("password")
        if not isinstance(user, str) or not isinstance(password, str):
            raise ApiError(400, "bad_request", "username and password are required")
        # What was typed as a user name may be a password: only real account names are written down.
        shown = user if _account_exists(user) else "(unknown account)"
        try:
            found = self.check_password(user, password, ip)
        except ApiError as e:
            self.audit_log(shown, ip, "login", "", "refused: " + e.code)
            raise
        if found is None:
            self.audit_log(shown, ip, "login", "", "refused: bad_credentials")
            raise ApiError(401, "bad_credentials", "Wrong user name or password, or no access.")
        if old_sid:
            self.sessions.drop(old_sid)
        session = self.sessions.create(found.name, found.admin)
        self.audit_log(found.name, ip, "login", "", "ok (admin)" if found.admin else "ok")
        return session

    # -- GET

    def me(self, session, host):
        main = self.cfg.main
        return {"user": session.user, "admin": session.admin, "csrf": session.csrf,
                "site": self.cfg.site, "version": __version__, "contact": self.cfg.contact,
                "main_name": main.name, "main_address": host if _is_loopback(main.address) else main.address}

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

    def power(self, session, body, ip):
        action, names = body.get("action"), body.get("nodes")
        shown = action if action in power.ACTIONS else "invalid action"
        target = ",".join(n for n in names[:50] if isinstance(n, str)) if isinstance(names, list) else ""
        try:
            nodes = self.power_checked(session, body, action, names, ip)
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

    def power_checked(self, session, body, action, names, ip):
        self.need_admin(session)
        if action not in power.ACTIONS:
            raise ApiError(400, "bad_request", "action must be one of " + ", ".join(power.ACTIONS))
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise ApiError(400, "bad_request", "nodes must be a list of node names")
        nodes = [self.node(n) for n in sorted(set(names), key=names.index)]
        if any(n.role == "main" for n in nodes) and body.get("confirm") != self.cfg.main.name:
            raise ApiError(400, "confirm_required", "Type the main node's name to confirm.")
        if action != "status":
            password = body.get("password")
            fresh = None
            if isinstance(password, str) and password:
                fresh = self.check_password(session.user, password, ip, session.sid)
            if fresh is None or fresh.name != session.user:
                raise ApiError(401, "bad_password", "Wrong password. Nothing was done.")
            session.admin = fresh.admin         # rights may have changed since sign-in
            self.need_admin(session)
        return nodes


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "srvmon"
    sys_version = ""
    _replied = False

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
            log("%s %s %s -> %d" % (self.client_address[0], self.command, path, code))

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        self._replied = False
        self.server.set_deadline(self.connection, REQUEST_SECONDS)
        BaseHTTPRequestHandler.handle_one_request(self)

    # -- requests

    def do_GET(self):
        self.run(self.get)

    do_HEAD = do_GET

    def do_POST(self):
        self.run(self.post)

    def method_not_allowed(self):
        self.close_connection = True
        self.reply_json(405, {"error": "method_not_allowed", "message": "Method not allowed."},
                        (("Allow", "GET, HEAD, POST"),))

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = method_not_allowed

    def run(self, handler):
        try:
            handler()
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
        session = self.server.app.sessions.get(self.session_id())
        if session is None:
            # The login page shows the site name, so it travels with this answer.
            raise ApiError(401, "unauthorized", "Please sign in.", extra={"site": self.server.app.cfg.site})
        return session

    def get(self):
        if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
            self.close_connection = True        # a body we do not read must not become the next request
        app = self.server.app
        url = urlsplit(self.path)
        if not url.path.startswith("/api/"):
            return self.static(url.path)
        session = self.session()
        self.server.set_deadline(self.connection, None)
        if url.path == "/api/me":
            return self.reply_json(200, app.me(session, host_name(self.headers.get_all("Host") or [])))
        route = app.get_routes.get(url.path)
        if route:
            return self.reply_json(200, route(session, parse_qs(url.query)))
        parts = url.path.split("/")
        if len(parts) == 5 and parts[2] == "nodes" and parts[4] == "processes":
            return self.reply_json(200, app.processes(unquote(parts[3])))
        raise ApiError(404, "not_found", "Not found.")

    def static(self, path):
        entry = self.server.app.static.get(path)
        if entry is None:
            return self.reply(404, b"Not found\n", "text/plain; charset=utf-8")
        with open(entry[0], "rb") as f:
            body = f.read()
        return self.reply(200, body, entry[1], cache="no-cache")

    def check_origin(self):
        """A second lock besides SameSite and the CSRF token; the only one that covers login."""
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or not HOST_RE.match(hosts[0]):
            raise ApiError(400, "bad_request", "Invalid Host header.")
        host = hosts[0].lower()
        origin = self.headers.get("Origin")
        if origin is not None:
            source = origin.lower()
            if source not in ("https://" + host, "https://" + re.sub(r":443\Z", "", host)):
                raise ApiError(403, "bad_origin", "Request from another site refused.")
        if self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            raise ApiError(403, "bad_origin", "Request from another site refused.")

    def read_raw(self):
        """Read the (small) body before any other check: closing a connection with unread data makes
        TCP reset it, and the browser would then see a network error instead of our answer."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.match(r"[0-9]{1,9}\Z", lengths[0]):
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
        ip = self.client_address[0]
        raw = self.read_raw()
        self.close_connection = keep
        self.server.set_deadline(self.connection, None)
        self.check_origin()
        if path == "/api/login":
            body = self.parse_body(raw)
            session = app.login(body, ip, self.session_id())
            return self.reply_json(200, {"user": session.user, "admin": session.admin, "csrf": session.csrf},
                                   (self.cookie(session.sid),))
        session = self.session()
        if not session.csrf_ok(self.headers.get("X-CSRF-Token")):
            raise ApiError(403, "csrf", "The page is out of date. Reload it.")
        body = self.parse_body(raw)
        if path == "/api/logout":
            return self.reply_json(200, app.logout(session, body, ip), (self.cookie("", "; Max-Age=0"),))
        if path == "/api/power":
            return self.reply_json(200, app.power(session, body, ip))
        parts = path.split("/")
        if len(parts) == 5 and parts[1:3] == ["api", "nodes"] and parts[4] == "kill":
            return self.reply_json(200, app.kill_process(session, unquote(parts[3]), body, ip))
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
            with self._lock:
                full = self._active >= MAX_CONNECTIONS or self._sources.get(source, 0) >= MAX_PER_SOURCE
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

    def _release(self, source):
        with self._lock:
            self._active -= 1
            self._sources[source] -= 1
            if not self._sources[source]:
                del self._sources[source]

    def _serve(self, conn, address, source):
        current = conn
        try:
            conn.settimeout(REPLY_SECONDS)
            self.set_deadline(conn, REQUEST_SECONDS)
            first = conn.recv(1, socket.MSG_PEEK)
            if first and first != b"\x16":          # 0x16 starts every TLS handshake
                return self._plain_http(conn)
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
            for sock in (conn, current):
                self.set_deadline(sock, None)
                try:
                    sock.close()
                except OSError:
                    pass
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
    def _plain_http(conn):
        """http:// on the https port: point a browser to the right address instead of hanging."""
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 8192:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        found = re.search(rb"\r\nhost:[ \t]*([^\r\n]{1,260}?)[ \t]*\r\n", data, re.I)
        host = found.group(1).decode("latin-1") if found else ""
        if data.startswith((b"GET ", b"HEAD ")) and HOST_RE.match(host):
            head = "HTTP/1.1 307 Temporary Redirect\r\nLocation: https://%s/\r\n" % host
        else:
            head = "HTTP/1.1 400 Bad Request\r\n"
        body = "This port speaks HTTPS only. Use https:// in the address.\n"
        conn.sendall((head + "Content-Type: text/plain\r\nCache-Control: no-store\r\nContent-Length: %d\r\n"
                      "Connection: close\r\n\r\n%s" % (len(body), body)).encode("ascii"))

    def stop(self):
        self._stop.set()


def main(cfg):
    from . import collector, jobs
    store = history.History(os.path.join(cfg.data_dir, "history.db"), cfg.retention_days)
    poller = collector.Collector(cfg, store)
    server = Server(cfg, App(cfg, poller, store, jobs.list_jobs))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: server.stop())
    poller.start()
    log("listening on https://%s:%d" % (cfg.listen, server.port))
    try:
        server.serve_forever()
    finally:
        poller.stop()
        store.close()
    return 0
