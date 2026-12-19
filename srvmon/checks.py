"""Checks of services from the main node: http(s), tcp and ping.

The other side is not trusted: of an http answer only the header is read, up to a size and a deadline,
redirects are few and cannot lead into more private networks, and its text never reaches messages.
"""
import calendar
import hashlib
import ipaddress
import os
import re
import socket
import sqlite3
import ssl
import sys
import threading
import time
import traceback
from urllib.parse import quote, urljoin, urlsplit

from . import remote

WORKERS = 8
MAX_HEADER = 65536
MAX_REDIRECTS = 3
CERT_CRIT_DAYS = 7
KEEP_DAYS = 30
SAVE_EVERY = 60
STOP_SECONDS = 2
HOST_RE = re.compile(r"^[A-Za-z0-9_]([A-Za-z0-9._-]{0,251}[A-Za-z0-9.])?$")
STATUS_RE = re.compile(rb"^HTTP/1\.[01] ([1-5][0-9][0-9])(?:[ \r]|$)")
_NO_ANSWER = "No answer within %g seconds"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS check_hours(
  ident TEXT NOT NULL, hour INTEGER NOT NULL, good INTEGER NOT NULL, total INTEGER NOT NULL,
  PRIMARY KEY(ident, hour));
CREATE TABLE IF NOT EXISTS check_state(ident TEXT PRIMARY KEY, state TEXT NOT NULL, since REAL NOT NULL);
"""


class Failed(Exception):
    """The service did not pass. The text is shown to users."""

    def __init__(self, text, status=None, cert_days=None):
        Exception.__init__(self, text)
        self.status, self.cert_days = status, cert_days


class CannotCheck(Exception):
    """This server could not do the check, which says nothing about the service."""


def _log(text):
    sys.stderr.write("checks: %s\n" % text)
    sys.stderr.flush()


# ---------------------------------------------------------------- network

def _left(deadline, timeout):
    left = deadline - time.monotonic()
    if left <= 0:
        raise Failed(_NO_ANSWER % timeout)
    return left


_SITE_LOCAL = ipaddress.ip_network("fec0::/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_PRIVACY = ("public", "private", "link-local", "loopback")


def _privacy(address):
    """How private an IP address is: an index into _PRIVACY, or None if nothing can be served there."""
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour or (ipaddress.ip_address(int(ip) & 0xffffffff) if ip in _NAT64 else None)
        if inner is not None:                   # leads to this IPv4 address
            return _privacy(str(inner))
    if ip.is_loopback or ip.is_unspecified:
        return 3
    if ip.is_multicast:
        return None
    if ip.is_link_local:
        return 2
    if ip.is_reserved or not ip.is_global or (ip.version == 6 and ip in _SITE_LOCAL):
        return 1                                # also shared address space (100.64.0.0/10)
    return 0


def _host_name(host):
    """Host as ASCII, or Failed."""
    host = (host or "").strip("[]")
    try:
        if ":" in host:
            ipaddress.ip_address(host.split("%")[0])
            return host
        host = host.encode("idna").decode("ascii")
    except ValueError:                      # includes UnicodeError
        raise Failed("The address is not valid")
    if not HOST_RE.match(host):
        raise Failed("The address is not valid")
    return host


def _connect(host, port, deadline, timeout, most=None):
    """(socket, privacy of the peer). `most`: highest privacy a redirect may lead to."""
    try:
        found = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise Failed("The host name could not be resolved")
    error = Failed("The connection failed")
    refused = Failed("A redirect to an internal address was refused")

    def allowed(level):
        return level is not None and (most is None or level in (0, most))
    # The addresses found here are the ones used: there is no second lookup that could answer differently.
    for family, kind, proto, _, address in found[:6]:
        if not allowed(_privacy(address[0])):
            error = refused
            continue
        left = _left(deadline, timeout)
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(left)
            sock.connect(address)
            level = _privacy(sock.getpeername()[0])
            if allowed(level):
                return sock, level
            error = refused
        except socket.timeout:
            error = Failed(_NO_ANSWER % timeout)
        except ConnectionRefusedError:
            error = Failed("The connection was refused")
        except OSError:
            error = Failed("The host cannot be reached")
        sock and sock.close()
    raise error


def _der(data, pos, end):
    """(tag, start, end) of the DER element at pos."""
    tag, size = data[pos], data[pos + 1]
    pos += 2
    if size & 0x80:
        count = size & 0x7f
        if not 1 <= count <= 4:
            raise ValueError("length")
        size = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    if pos + size > end:
        raise ValueError("length")
    return tag, pos, pos + size


def cert_end(der):
    """notAfter of a DER certificate as epoch, or None. ssl shows it only for verified certificates."""
    try:
        _, pos, end = _der(der, 0, len(der))            # Certificate
        _, pos, end = _der(der, pos, end)               # TBSCertificate
        tag, _, after = _der(der, pos, end)
        if tag == 0xa0:                                 # [0] version
            pos = after
        for _ in range(3):                              # serial number, algorithm, issuer
            pos = _der(der, pos, end)[2]
        _, pos, end = _der(der, pos, end)               # Validity
        tag, start, stop = _der(der, _der(der, pos, end)[2], end)
        text = der[start:stop].decode("ascii")
        if not re.match(r"^[0-9]{12}Z$" if tag == 0x17 else r"^[0-9]{14}Z$", text):
            return None
        if tag == 0x17:
            text = ("19" if text[:2] >= "50" else "20") + text
        return calendar.timegm(time.strptime(text, "%Y%m%d%H%M%SZ"))
    except (ValueError, IndexError, OverflowError):
        return None


def _tls(sock, host, verify):
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context.wrap_socket(sock, server_hostname=host)


def _cert_days(tls):
    end = cert_end(tls.getpeercert(binary_form=True) or b"")
    return None if end is None else int((end - time.time()) // 86400)


def _open_tls(host, port, verify, deadline, timeout, most):
    """(TLS socket, privacy, certificate days)."""
    sock, level = _connect(host, port, deadline, timeout, most)
    try:
        sock.settimeout(_left(deadline, timeout))
        tls = _tls(sock, host, verify)
        return tls, level, _cert_days(tls)
    except socket.timeout:
        sock.close()
        raise Failed(_NO_ANSWER % timeout)
    except (OSError, ValueError) as e:
        sock.close()
        if not isinstance(e, ssl.CertificateError) and "CERTIFICATE_VERIFY_FAILED" not in str(e):
            raise Failed("The encrypted connection (TLS) failed")
    # The certificate was refused. Look at it once more, without sending anything, to say why.
    days = None
    try:
        sock, _ = _connect(host, port, deadline, timeout, most)
        try:
            sock.settimeout(_left(deadline, timeout))
            sock = _tls(sock, host, False)
            days = _cert_days(sock)
        finally:
            sock.close()
    except (Failed, OSError, ValueError):
        pass
    raise Failed("The certificate has expired" if days is not None and days < 0 else
                 "The certificate is not valid for this address or not trusted", cert_days=days)


def _read_header(sock, deadline, timeout):
    data = b""
    while True:
        end = data.find(b"\r\n\r\n")
        if end < 0:
            end = data.find(b"\n\n")
        if end >= 0:
            head, data = data[:end], data[end:].lstrip(b"\r\n")
            m = STATUS_RE.match(head)
            if not m:
                raise Failed("The answer is not HTTP")
            if m.group(1)[:1] != b"1":              # 1xx: the real answer follows
                return int(m.group(1)), head
            continue
        if len(data) > MAX_HEADER or (len(data) >= 12 and not STATUS_RE.match(data[:13])):
            raise Failed("The answer is not HTTP")
        sock.settimeout(_left(deadline, timeout))
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            raise Failed(_NO_ANSWER % timeout)
        except OSError:
            raise Failed("The connection was cut")
        if not chunk:
            raise Failed("The answer is not HTTP" if data and not STATUS_RE.match(data) else "The connection was cut")
        data += chunk


def _statuses(text):
    """"200-399,401" -> [(200, 399), (401, 401)]"""
    out = []
    for part in str(text or "200-399").replace(",", " ").split():
        low, _, high = part.partition("-")
        out.append((int(low), int(high or low)))
    return out


def _ascii(text, safe):
    return quote(text, safe=safe + "%")


def check_http(c):
    """(HTTP status, certificate days of the configured address)."""
    deadline = time.monotonic() + c.timeout
    expect = _statuses(c.expect_status)
    url, most, days = c.target, None, None
    for hop in range(MAX_REDIRECTS + 1):
        try:
            u = urlsplit(url)
            port = u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            raise Failed("The address is not valid", cert_days=days)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise Failed("The address is not valid", cert_days=days)
        sock = None
        try:
            host = _host_name(u.hostname)               # user names and passwords in the URL are dropped
            if u.scheme == "https":
                sock, level, found = _open_tls(host, port, c.verify_tls, deadline, c.timeout, most)
                days = found if hop == 0 else days
            else:
                sock, level = _connect(host, port, deadline, c.timeout, most)
            path = _ascii(u.path or "/", "/:@!$&'()*+,;=~")
            if u.query:
                path += "?" + _ascii(u.query, "/?:@!$&'()*+,;=~")
            name = "[%s]" % host if ":" in host else host
            if port != (443 if u.scheme == "https" else 80):
                name += ":%d" % port
            sock.settimeout(_left(deadline, c.timeout))
            try:
                sock.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: srvmon-check\r\nAccept: */*\r\n"
                              "Connection: close\r\n\r\n" % (path, name)).encode("ascii"))
            except socket.timeout:
                raise Failed(_NO_ANSWER % c.timeout)
            except OSError:
                raise Failed("The connection was cut")
            status, head = _read_header(sock, deadline, c.timeout)
        except Failed as e:
            e.cert_days = e.cert_days if hop == 0 and e.cert_days is not None else days
            raise
        finally:
            sock and sock.close()
        if hop == 0:
            most = level
        target = re.search(rb"(?im)^location:[ \t]*([^\r\n]{1,4000})\r?$", head)
        if status not in (301, 302, 303, 307, 308) or not target or (status, status) in expect:
            if not any(low <= status <= high for low, high in expect):
                raise Failed("Unexpected HTTP status %d" % status, status, days)
            return status, days
        try:
            url = urljoin(url, target.group(1).decode("latin-1").strip())
        except ValueError:
            raise Failed("The address is not valid", status, days)
    raise Failed("Too many redirects", status, days)


def check_tcp(c):
    host, _, port = c.target.rpartition(":")
    if not port.isdigit() or not 1 <= int(port[:6]) <= 65535:
        raise Failed("The address is not valid")
    sock, _ = _connect(_host_name(host), int(port), time.monotonic() + c.timeout, c.timeout)
    sock.close()
    return None, None


def check_ping(c):
    """Up to two packets; one answer is enough. Also returns the mean round trip in ms."""
    host = _host_name(c.target)
    wait = str(max(1, int(c.timeout)))
    env = dict(os.environ, LC_ALL="C", PATH="/usr/bin:/bin:/usr/sbin:/sbin:" + os.environ.get("PATH", ""))
    rc, out, err = remote.run_argv(["ping", "-n", "-q", "-c", "2", "-i", "0.3", "-W", wait, "-w", wait, "--", host],
                                   timeout=c.timeout + 2, env=env, cancel=c.cancel)
    if rc == 0:
        m = re.search(r"min/avg/max[a-z/]* = [0-9.]{1,12}/([0-9]{1,9}(?:\.[0-9]{1,6})?)/", out[-500:])
        return None, None, round(float(m.group(1)), 1) if m else None
    if rc in (1, remote.TIMED_OUT):
        raise Failed(_NO_ANSWER % c.timeout)
    low = err.lower()
    if "not known" in low or "resolution" in low or "no address" in low or "bad address" in low:
        raise Failed("The host name could not be resolved")
    if "unreachable" in low:
        raise Failed("The host cannot be reached")
    raise CannotCheck("ping does not work on the main node")


_KINDS = {"http": check_http, "tcp": check_tcp, "ping": check_ping}


# ---------------------------------------------------------------- scheduling

def shown_target(kind, target):
    """The target without user name, password, query and fragment."""
    if kind != "http":
        return target
    try:
        u = urlsplit(target)
        host = "[%s]" % u.hostname if ":" in (u.hostname or "") else u.hostname or ""
        return "%s://%s%s%s" % (u.scheme, host, ":%d" % u.port if u.port else "", u.path)
    except ValueError:
        return ""


class _Check(object):
    FIELDS = (("name", ""), ("kind", "http"), ("target", ""), ("label", ""), ("interval", 60), ("timeout", 10),
              ("expect_status", "200-399"), ("verify_tls", True), ("cert_warn_days", 21))

    def __init__(self, conf):
        for key, default in self.FIELDS:
            value = getattr(conf, key, None)
            setattr(self, key, default if value is None or value == "" else value)
        self.conf = tuple(getattr(self, k) for k, _ in self.FIELDS)
        # Availability belongs to what is checked: another target under the same name starts afresh.
        self.ident = hashlib.sha256(("%s\n%s\n%s" % (self.name, self.kind, self.target)).encode("utf-8")).hexdigest()
        self.cancel = None                  # threading.Event that ends a running command
        self.due = 0.0
        self.running = False
        self.state, self.since, self.checked = "unknown", None, None
        self.restored = None                # (state, since) before the restart
        self.ms = self.status = self.cert_days = self.error = None
        self.hours = {}                     # hour -> [good, total] of the last 30 days
        self.changed = set()                # hours to be written


class Checks(object):
    """Thread-safe. `path`: database for availability, by default <data_dir>/checks.db."""

    def __init__(self, cfg, path=None):
        self._cond = threading.Condition()
        self._checks = {}                   # name -> _Check, in configuration order
        self._stopping = False
        self._thread = self._pool = None
        self._cancel = threading.Event()
        self._next_save = 0
        self._complained = False
        path = path or os.path.join(cfg.data_dir, "checks.db")
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, timeout=5, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        self.reload(cfg)

    def start(self):
        self._pool = remote.Workers(WORKERS)
        self._thread = threading.Thread(target=self._schedule, name="srvmon_checks")
        self._thread.daemon = True
        self._thread.start()

    def stop(self):
        """Returns within STOP_SECONDS; a check that still hangs (name lookup) is left behind."""
        deadline = time.monotonic() + STOP_SECONDS
        self._cancel.set()
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        if self._thread:
            self._thread.join(STOP_SECONDS)
        if self._pool:
            self._pool.close()
            self._pool.join(deadline)
        with self._cond:
            if self._db is not None:
                self._save(time.time())
                self._db.close()
                self._db = None

    def reload(self, cfg):
        """Use the checks of a new configuration; unchanged ones keep their state."""
        with self._cond:
            fresh = {}
            for conf in getattr(cfg, "checks", None) or []:
                c = _Check(conf)
                old = self._checks.get(c.name)
                if old and old.conf == c.conf:
                    c = old
                else:
                    self._restore(c)
                fresh[c.name] = c
            self._save(time.time())
            self._checks = fresh
            self._cond.notify_all()

    def snapshot(self):
        with self._cond:
            return [self._json(c) for c in self._checks.values()]

    def _json(self, c):
        good = total = 0
        oldest = time.time() // 3600 - KEEP_DAYS * 24
        for hour, (g, n) in c.hours.items():
            if hour > oldest:
                good, total = good + g, total + n
        out = {"name": c.name, "label": c.label or c.name, "kind": c.kind, "target": shown_target(c.kind, c.target),
               "state": c.state, "since": c.since, "checked": c.checked, "ms": c.ms, "status": c.status,
               "cert_days": c.cert_days, "error": c.error,
               "up_pct_30d": round(100.0 * good / total, 2) if total else None}
        out["alerts"] = alerts = []
        if c.state == "down":
            alerts.append({"level": "crit", "key": "down", "text": "Check failed: %s" % c.error})
        days = c.cert_days
        if days is not None and days < 0:
            alerts.append({"level": "crit", "key": "cert", "text": "Certificate has expired"})
        elif days is not None and days <= c.cert_warn_days:
            alerts.append({"level": "crit" if days <= CERT_CRIT_DAYS else "warn", "key": "cert",
                           "text": "Certificate expires in %d days" % days})
        return out

    def _schedule(self):
        with self._cond:
            while not self._stopping:
                now = time.monotonic()
                wake = now + 5
                for c in self._checks.values():
                    if c.running:
                        continue
                    if c.due <= now:
                        c.running, c.due, c.cancel = True, now + c.interval, self._cancel
                        self._pool.submit(self._run, c)
                    wake = min(wake, c.due)
                if now >= self._next_save:
                    self._next_save = now + SAVE_EVERY
                    self._save(time.time())
                self._cond.wait(max(0.05, wake - now))

    def _run(self, c):
        status = days = None
        start = time.monotonic()
        try:
            status, days, *measured = _KINDS[c.kind](c)
            state, error = "up", None
        except Failed as e:
            state, error, status, days = "down", str(e), e.status, e.cert_days
        except CannotCheck as e:
            state, error = "unknown", str(e)
        except Exception:
            _log("%s: internal error\n%s" % (c.name, traceback.format_exc()))
            state, error = "unknown", "Internal error while checking"
        ms = measured[0] if state == "up" and measured else int((time.monotonic() - start) * 1000)
        now = time.time()
        with self._cond:
            c.running = False
            if self._stopping:
                return                          # perhaps cut off by stop()
            if state != c.state or c.since is None:
                c.since = now
                if c.restored and c.restored[0] == state and c.restored[1] <= now:
                    c.since = c.restored[1]
            c.restored = None
            c.state, c.error, c.status, c.cert_days, c.checked = state, error, status, days, now
            c.ms = ms if state == "up" else None
            if state != "unknown":
                count = c.hours.setdefault(int(now // 3600), [0, 0])
                count[0] += state == "up"
                count[1] += 1
                c.changed.add(int(now // 3600))
            self._cond.notify_all()

    # -- storage, called with the lock held

    def _restore(self, c):
        try:
            c.hours = {h: [g, n] for h, g, n in self._db.execute(
                "SELECT hour, good, total FROM check_hours WHERE ident=? ORDER BY hour DESC LIMIT ?",
                (c.ident, KEEP_DAYS * 24 + 1))}
            row = self._db.execute("SELECT state, since FROM check_state WHERE ident=?", (c.ident,)).fetchone()
            if row:
                c.restored = row            # `since` goes on if the first new result agrees
        except sqlite3.Error as e:
            self._complain(e)

    def _save(self, now):
        if self._db is None:
            return
        oldest = int(now // 3600) - KEEP_DAYS * 24 - 1
        try:
            with self._db:
                for c in self._checks.values():
                    for hour in [h for h in c.hours if h < oldest]:
                        del c.hours[hour]
                    for hour in c.changed & set(c.hours):
                        self._db.execute("INSERT OR REPLACE INTO check_hours VALUES(?,?,?,?)",
                                         [c.ident, hour] + c.hours[hour])
                    if c.state != "unknown":
                        self._db.execute("INSERT OR REPLACE INTO check_state VALUES(?,?,?)",
                                         (c.ident, c.state, c.since))
                # Hours of removed checks go too; bounded per pass in case the clock has jumped.
                self._db.execute("DELETE FROM check_hours WHERE rowid IN"
                                 " (SELECT rowid FROM check_hours WHERE hour < ? LIMIT 50)", (oldest - 24,))
        except sqlite3.Error as e:
            self._complain(e)
            return
        for c in self._checks.values():
            c.changed = set()
        self._complained = False

    def _complain(self, error):
        if not self._complained:
            _log("availability not stored: %s" % error)
        self._complained = True
