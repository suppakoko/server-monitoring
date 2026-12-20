"""A terminal in the browser for administrators: the ordinary ssh client on a pty, carried over a WebSocket.

srvmon adds no rights. People sign in on the target with their own account, at ssh's own prompt; srvmon's
monitoring key is never offered. What is typed or shown is never kept, logged or looked at. The one thing
read from the pty is its mode (is echo off, is it raw), which tells "asks for a password" and "signed in"."""
import base64
import collections
import fcntl
import glob
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import signal
import ssl
import struct
import subprocess
import sys
import termios
import threading
import time

from . import auth, config

MAX_MESSAGE = 64 * 1024     # a message from the browser, in one frame or several
MAX_TYPED = 64 * 1024       # waiting for ssh to take it; then the socket is not read any more
CHUNK = 32 * 1024           # of output; the next one is read when this one is sent
RATE = 4 * 1024 * 1024      # bytes of output per second: a flood must not slow down the pages of others
PER_USER, IN_ALL = 3, 12    # terminals, counting tickets that are still good
OPENED_PER_MINUTE = 10      # by one person
TICKET_SECONDS = 30
FIRST_MESSAGE_SECONDS = 10
PING_SECONDS, SILENCE_SECONDS = 20, 75      # a browser answers pings by itself, so silence means it is gone
MAX_COLS, MAX_ROWS = 1000, 1000
TEXT, BINARY, CLOSE, PING, PONG = 1, 2, 8, 9, 10
HOST_KEYS = "/etc/ssh/ssh_host_*_key.pub"
POLLRDHUP = getattr(select, "POLLRDHUP", 0x2000)
IUTF8 = 0o40000             # not in the termios module: erase whole characters, not bytes
ENV = {"PATH": "/usr/bin:/bin", "TERM": "xterm-256color", "LANG": "C.UTF-8", "HOME": "/", "SSH_ASKPASS_REQUIRE": "never"}
# Between fork and ssh: make the pty the controlling terminal (ssh asks for passwords on /dev/tty) and allow no
# memory dump. Not preexec_fn: that runs Python code after a fork of a program with many threads, and can hang.
LAUNCH = ("import fcntl,os,resource,sys,termios;resource.setrlimit(resource.RLIMIT_CORE,(0,0));"
          "fcntl.ioctl(0,termios.TIOCSCTTY,0);os.execv(sys.argv[1],sys.argv[1:])")


class Refused(Exception):
    def __init__(self, status, code, message, wait=0):
        Exception.__init__(self, code)
        self.status, self.code, self.message, self.wait = status, code, message, wait


def refusal(cfg, session):
    """None if this session may have a terminal now, else the Refused to raise."""
    if not session.admin:
        return Refused(403, "forbidden", "Administrators only.")
    if not cfg.terminal_enabled:
        return Refused(404, "terminal_off", "The terminal is switched off.")
    if session.external and cfg.proxy_read_only:
        return Refused(403, "read_only", "From outside one can only look. Connect from the internal network.")
    if session.external and not (cfg.terminal_external and session.otp):
        return Refused(403, "forbidden", "The terminal is not open to the outside.")
    return None


# ---------------------------------------------------------------- ssh

def ssh_program():
    return shutil.which("ssh", path="/usr/bin:/bin:/usr/local/bin")


def own_host_keys():
    """(type, key) of this machine's SSH server, as far as its public key files can be read."""
    found = []
    for path in sorted(glob.glob(HOST_KEYS)):
        try:
            with open(path, encoding="ascii") as f:
                match = re.match(r"([a-z0-9@.-]{1,80}) +([A-Za-z0-9+/=]{20,4000})\s", f.read(8192) + "\n")
        except (OSError, ValueError):
            continue
        if match:
            found.append(match.groups())
    return found


def known_hosts(cfg, node):
    """The file ssh compares the target with. For the main node it is made anew from its own key files."""
    folder = os.path.join(cfg.data_dir, ".ssh")
    if node.role != "main":
        return os.path.join(folder, "known_hosts")
    if not os.path.isdir(folder):
        os.mkdir(folder, 0o700)
    path = os.path.join(folder, "known_hosts.main")
    auth.replace_file(path, "".join("%s %s %s\n" % ((node.name.lower(),) + key) for key in own_host_keys()).encode("ascii"))
    return path


def target(node):
    return ("127.0.0.1" if node.role == "main" else node.address), node.ssh_port


def ssh_argv(program, hosts_file, node, login):
    """Nothing in here may let the person in front of it do more than type at the target's own login."""
    address, port = target(node)
    options = [
        "EscapeChar=none",                  # "~!" and "~C" would be a shell and port forwarding as srvmon
        "PermitLocalCommand=no", "ProxyCommand=none", "CanonicalizeHostname=no",
        "ControlMaster=no", "ControlPath=none",         # never through the connection srvmon itself has open
        "PubkeyAuthentication=no", "IdentitiesOnly=yes", "IdentityFile=none", "IdentityAgent=none",
        "GSSAPIAuthentication=no", "HostbasedAuthentication=no", "AddKeysToAgent=no",
        "PreferredAuthentications=keyboard-interactive,password", "NumberOfPasswordPrompts=3",
        "ClearAllForwardings=yes", "ForwardAgent=no", "ForwardX11=no", "Tunnel=no",
        "StrictHostKeyChecking=yes", "UserKnownHostsFile=%s" % hosts_file, "GlobalKnownHostsFile=/dev/null",
        "UpdateHostKeys=no", "VerifyHostKeyDNS=no", "CheckHostIP=no",
        "ConnectTimeout=10", "ServerAliveInterval=30", "ServerAliveCountMax=3", "LogLevel=INFO", "RequestTTY=force",
    ]
    if node.role == "main":
        options.append("HostKeyAlias=%s" % node.name.lower())
    argv = [program, "-F", "/dev/null", "-e", "none"]
    for option in options:
        argv += ["-o", option]
    return argv + ["-p", str(port), "-l", login, "--", address]


class Ssh(object):
    """The ssh client on its own pty, in its own session and process group."""

    def __init__(self, argv):
        self.master, slave = os.openpty()
        try:
            os.set_blocking(self.master, False)
            mode = termios.tcgetattr(slave)
            mode[0] |= IUTF8
            termios.tcsetattr(slave, termios.TCSANOW, mode)
            self.resize(80, 24)
            self.process = subprocess.Popen([sys.executable, "-I", "-S", "-c", LAUNCH] + argv, env=ENV, cwd="/",
                                            stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        except Exception:
            os.close(self.master)
            raise
        finally:
            os.close(slave)
        self.asked = self.signed_in = False

    def resize(self, cols, rows):
        try:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass                            # ssh has just ended; read() will tell

    def watch(self):
        """ssh switches the echo off to ask for a password, and the pty to raw once somebody is signed in."""
        if not self.signed_in:
            try:
                flags = termios.tcgetattr(self.master)[3]
            except termios.error:
                return
            if not flags & termios.ICANON:
                self.signed_in = True
            elif not flags & termios.ECHO:
                self.asked = True

    def read(self):
        """Output so far, b"" if there is none, None once ssh has ended."""
        parts, size = [], 0
        while size < CHUNK:
            try:
                data = os.read(self.master, CHUNK - size)
            except BlockingIOError:
                break
            except OSError:                 # EIO: nobody has the other side open any more
                data = b""
            if not data:
                return b"".join(parts) or None
            parts.append(data)
            size += len(data)
        return b"".join(parts)

    def write(self, data):
        """How much of it was taken."""
        try:
            return os.write(self.master, data)
        except BlockingIOError:
            return 0
        except OSError:
            return len(data)                # ssh has ended; read() will tell

    def end(self):
        """Hang up, and make sure that nothing is left."""
        os.close(self.master)
        for number, seconds in ((signal.SIGHUP, 1), (signal.SIGKILL, 5)):
            if self.process.poll() is not None:
                return
            try:
                os.killpg(self.process.pid, number)     # not reaped yet, so the number is still its own
            except OSError:
                pass
            try:
                self.process.wait(seconds)
            except subprocess.TimeoutExpired:
                pass


# ---------------------------------------------------------------- WebSocket (RFC 6455), the server's side

class Closed(Exception):
    """The browser is gone (code None), or broke the rules and is told so with this code."""

    def __init__(self, code=None):
        Exception.__init__(self, code)
        self.code = code


def accept_key(headers):
    """Sec-WebSocket-Accept for this request; Refused if it is no proper WebSocket request."""
    def words(name):
        return [w.strip().lower() for w in ",".join(headers.get_all(name) or []).split(",")]

    keys = headers.get_all("Sec-WebSocket-Key") or []
    if "websocket" not in words("Upgrade") or "upgrade" not in words("Connection") or len(keys) != 1 \
            or not re.match(r"[A-Za-z0-9+/]{21}[AQgw]==\Z", keys[0].strip()):
        raise Refused(400, "bad_request", "This address is for the terminal page only.")
    if [v.strip() for v in headers.get_all("Sec-WebSocket-Version") or []] != ["13"]:
        raise Refused(426, "bad_request", "Only WebSocket version 13 is supported.")
    text = keys[0].strip() + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    return base64.b64encode(hashlib.sha1(text.encode("ascii")).digest()).decode("ascii")


def frame(kind, data):
    if len(data) < 126:
        head = struct.pack("!BB", 0x80 | kind, len(data))
    elif len(data) < 65536:
        head = struct.pack("!BBH", 0x80 | kind, 126, len(data))
    else:
        head = struct.pack("!BBQ", 0x80 | kind, 127, len(data))
    return head + data


def unmask(data, mask):
    size = len(data)
    key = (mask * (size // 4 + 1))[:size]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(size, "big")


class Channel(object):
    """Messages over a socket that never blocks."""

    def __init__(self, sock, early=b""):
        self.sock = sock
        self.heard = time.monotonic()
        self._data = bytearray(early)       # received, not understood yet
        self._kind, self._parts, self._size = None, [], 0       # of a message that comes in several frames
        self._out = collections.deque()
        self._sending = b""                 # OpenSSL wants to be asked again with the very same bytes
        self._pong = None                   # only the latest: pings must not pile up

    def receive(self):
        """Take what is there. Closed if the other side has hung up."""
        while len(self._data) < MAX_MESSAGE + 14:
            try:
                data = self.sock.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                return
            except OSError:
                raise Closed()
            if not data:
                raise Closed()
            self._data += data
            self.heard = time.monotonic()

    def messages(self):
        """(TEXT or BINARY, bytes) for every complete message."""
        at, data = 0, self._data
        try:
            while True:
                if len(data) - at < 2:
                    return
                first, second = data[at], data[at + 1]
                final, kind, size, head = first & 0x80, first & 0x0f, second & 0x7f, 2
                if first & 0x70 or not second & 0x80 or kind not in (0, TEXT, BINARY, CLOSE, PING, PONG) \
                        or (kind >= CLOSE and (size > 125 or not final)):
                    raise Closed(1002)
                if size >= 126:
                    head = 4 if size == 126 else 10
                    if len(data) - at < head:
                        return
                    size = int.from_bytes(data[at + 2:at + head], "big")
                if size + self._size * (kind < CLOSE) > MAX_MESSAGE:
                    raise Closed(1009)
                if len(data) - at < head + 4 + size:
                    return
                start = at + head + 4
                body = unmask(bytes(data[start:start + size]), bytes(data[start - 4:start]))
                at = start + size
                if kind == CLOSE:
                    raise Closed()
                elif kind == PING:
                    self._pong = body
                elif kind != PONG:
                    if (kind == 0) != (self._kind is not None):
                        raise Closed(1002)
                    self._kind = kind or self._kind
                    self._parts.append(body)
                    self._size += size
                    if len(self._parts) > 1000:
                        raise Closed(1009)
                    if final:
                        found = self._kind, b"".join(self._parts)
                        self._kind, self._parts, self._size = None, [], 0
                        yield found
        finally:
            del data[:at]

    def put(self, kind, data):
        self._out.append(frame(kind, data))

    @property
    def waiting(self):
        return bool(self._sending or self._out or self._pong is not None)

    def flush(self):
        """Send what the socket takes."""
        while True:
            if not self._sending:
                if self._pong is not None:
                    self._sending, self._pong = frame(PONG, self._pong), None
                elif self._out:
                    self._sending = self._out.popleft()
                else:
                    return
            try:
                sent = self.sock.send(self._sending)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                return
            except OSError:
                raise Closed()
            self._sending = self._sending[sent:]

    def wait(self, seconds, read=True, more=()):
        """Until something can be done, at most so long. more: [(fd, events)]. True if the other side hung up."""
        poller = select.poll()
        own = self.sock.fileno()
        poller.register(own, POLLRDHUP | (select.POLLIN if read else 0) | (select.POLLOUT if self.waiting else 0))
        for fd, events in more:
            poller.register(fd, events)
        if getattr(self.sock, "pending", lambda: 0)() and read:
            seconds = 0
        gone = POLLRDHUP | select.POLLHUP | select.POLLERR
        return any(fd == own and events & gone for fd, events in poller.poll(max(0, seconds) * 1000))

    def finish(self, reason, code):
        """Say why, and let it arrive."""
        try:
            if reason:
                self.put(TEXT, json.dumps({"type": "end", "reason": reason}).encode("ascii"))
            self.put(CLOSE, struct.pack("!H", code))
            end = time.monotonic() + 5
            while self.waiting and time.monotonic() < end:
                self.flush()
                if self.waiting:
                    self.wait(end - time.monotonic(), read=False)
            end = min(end, time.monotonic() + 1)
            while time.monotonic() < end:           # until the browser closes, too
                self.receive()
                for _ in self.messages():
                    pass
                self.wait(end - time.monotonic())
        except Closed:
            pass


# ---------------------------------------------------------------- terminals

class Terminal(object):
    """One ticket, and what becomes of it."""

    def __init__(self, session, ip, node, login, expires):
        self.session, self.ip, self.node, self.login, self.expires = session, ip, node, login, expires
        self.ssh = None
        self.started = time.monotonic()

    @property
    def name(self):
        """For the records. A login name nobody signed in with may be a password that was typed in the wrong
        field. (The main node only gets names of accounts that exist.)"""
        known = self.node.role == "main" or (self.ssh and self.ssh.signed_in)
        return "%s %s" % (self.node.name, self.login if known else "(not signed in)")


class Terminals(object):
    """app: gives cfg (the current one, every time), sessions and audit_log."""

    def __init__(self, app, log):
        self.app, self.log = app, log
        self.stopping = False
        self._changed = threading.Condition(threading.Lock())
        self._files = threading.Lock()
        self._tickets = {}
        self._open = []
        self._running = 0       # threads, including those that still say goodbye to the browser
        self._asked = {}        # user -> times of tickets in the last minute
        self._failed = {}       # user -> times of terminals in which a password was asked for and none was right

    def _recent(self, table, user, seconds):
        now = time.monotonic()
        for name in list(table):
            table[name] = [t for t in table[name] if now - t < seconds]
            if not table[name]:
                del table[name]
        return table.get(user, [])

    def offer(self, session, ip, node, login, known=True):
        """A ticket for one terminal. known False: there is no such account on the main node."""
        cfg, user = self.app.cfg, session.user
        problem = refusal(cfg, session)
        if problem:
            raise problem
        if not known or not isinstance(login, str) or not config.USER_RE.fullmatch(login):
            raise Refused(400, "bad_request", "This account name cannot be used here.")
        with self._changed:
            now = time.monotonic()
            for token in [t for t, x in self._tickets.items() if x.expires < now]:
                del self._tickets[token]
            taken = [x.session.user for x in list(self._tickets.values()) + self._open]
            if self.stopping or taken.count(user) >= PER_USER or len(taken) >= IN_ALL:
                raise Refused(429, "busy", "Too many terminals are open.", 10)
            if len(self._recent(self._asked, user, 60)) >= OPENED_PER_MINUTE:
                raise Refused(429, "busy", "Too many terminals were opened in a short time.", 60)
            # Every ssh allows three passwords. Without this limit, that would be a way to guess those of others.
            # Whatever may still turn into a failure counts as one.
            failed = self._recent(self._failed, user, cfg.lockout_minutes * 60)
            if len(failed) >= cfg.max_failures:
                wait = int(cfg.lockout_minutes * 60 - (now - failed[0])) + 1
                raise Refused(429, "locked", "Too many failed sign-ins in terminals. Try again in %d minute(s)."
                              % ((wait + 59) // 60), wait)
            undecided = [x for x in list(self._tickets.values()) + self._open
                         if x.session.user == user and not (x.ssh and x.ssh.signed_in)]
            if len(failed) + len(undecided) >= cfg.max_failures:
                raise Refused(429, "busy", "Sign in in the terminals that are already open, or close them.", 10)
            token = secrets.token_urlsafe(32)
            self._tickets[token] = Terminal(session, ip, node, login, now + TICKET_SECONDS)
            self._asked.setdefault(user, []).append(now)
        return token

    def redeem(self, token, session):
        """The Terminal of this ticket, now counted as open, or None. A ticket is gone after one look at it."""
        with self._changed:
            found = self._tickets.pop(token, None)
            if found is None or found.expires < time.monotonic() or found.session is not session or self.stopping:
                return None
            found.started = time.monotonic()
            self._open.append(found)
            self._running += 1
            return found

    def first_message(self, channel, session):
        """Wait for the ticket. Returns the Terminal; Closed if there will be none."""
        end = time.monotonic() + FIRST_MESSAGE_SECONDS
        while time.monotonic() < end and not self.stopping:
            for kind, data in channel.messages():
                found = self.redeem(data.decode("ascii", "replace"), session) if kind == TEXT else None
                if found is None:
                    raise Closed(1008)
                return found
            channel.receive()
            channel.flush()
            channel.wait(min(1, end - time.monotonic()))
        raise Closed(1008)

    def run(self, channel, terminal):
        """Until it is over."""
        try:
            self._run(channel, terminal)
        finally:
            with self._changed:
                self._running -= 1
                self._changed.notify_all()

    def _run(self, channel, terminal):
        reason, code = "error", 1000
        audit = self.app.audit_log
        user, ip = terminal.session.user, terminal.ip
        try:
            audit(user, ip, "terminal open", terminal.name, "ok")
            try:
                with self._files:
                    hosts_file = known_hosts(self.app.cfg, terminal.node)
                program = ssh_program()
                if program is None:
                    raise OSError("the ssh program is not installed")
                terminal.ssh = Ssh(ssh_argv(program, hosts_file, terminal.node, terminal.login))
            except OSError as e:
                self.log("terminal: ssh cannot be started: %s" % e)
            else:
                reason = self._carry(channel, terminal)
                if reason == "exit":
                    time.sleep(0.1)         # a service stop ends ssh, too, perhaps before we hear of it
                    reason = "off" if self.stopping else reason
        except Closed as e:
            reason, code = ("error", e.code) if e.code else ("closed", code)
        except Exception as e:              # the type only: its text could hold what was typed
            self.log("terminal: internal error: %s" % type(e).__name__)
        ssh = terminal.ssh
        if ssh:
            ssh.end()
        with self._changed:
            self._open.remove(terminal)
            if ssh and ssh.asked and not ssh.signed_in:
                self._failed.setdefault(user, []).append(time.monotonic())
        audit(user, ip, "terminal close", terminal.name, "ok: %s after %d s%s" % (
            reason, time.monotonic() - terminal.started, "" if ssh and ssh.signed_in else ", nobody signed in"))
        if reason not in ("closed", "lost"):
            channel.finish(reason, code)

    def _verdict(self, terminal, now, active):
        """Why it has to end now, or None."""
        cfg, session = self.app.cfg, terminal.session
        if self.stopping:
            return "off"
        if self.app.sessions.peek(session.sid, session.external) is not session:
            return "signed_out"
        node = cfg.node(terminal.node.name)
        if refusal(cfg, session) or node is None or target(node) != target(terminal.node):
            return "off"
        if now - active > cfg.terminal_idle_minutes * 60:
            return "idle"
        if now - terminal.started > cfg.terminal_max_hours * 3600:
            return "max_time"
        return None

    def _carry(self, channel, terminal):
        ssh = terminal.ssh
        waiting = bytearray()               # typed, not taken by ssh yet
        active = ping = time.monotonic()
        look, free = 0, active              # free: when the next output may be read, see RATE
        used = told = False
        while True:
            now = time.monotonic()
            if now >= look:
                if used:                    # somebody is there: that counts for the session, like a click on the page
                    self.app.sessions.get(terminal.session.sid, terminal.session.external)
                    used = False
                reason = self._verdict(terminal, now, active)
                if reason:
                    return reason
                if now - channel.heard > SILENCE_SECONDS:
                    return "lost"
                if now - ping > PING_SECONDS:
                    channel.put(PING, b"")
                    ping = now
                look = now + 1
            if len(waiting) < MAX_TYPED:
                channel.receive()
                size = None
                for kind, data in channel.messages():
                    if kind == BINARY:
                        waiting += data     # no sign of a person: the page also answers questions in the output
                        continue
                    message = control(data)
                    if message.get("type") == "active":
                        active, used = now, True
                    elif message.get("type") == "resize":
                        size = window_size(message)
                if size:
                    ssh.resize(*size)
            if waiting:
                ssh.watch()
                del waiting[:ssh.write(bytes(waiting[:4096]))]
            ssh.watch()
            if ssh.signed_in and not told:
                told = True
                if terminal.node.role != "main":        # there, the name was known from the start
                    self.app.audit_log(terminal.session.user, terminal.ip, "terminal sign-in", terminal.name, "ok")
            if not channel.waiting and free <= now:
                data = ssh.read()
                if data is None:
                    return "exit"
                if data:
                    channel.put(BINARY, data)
                    free = max(free, now - 0.1) + float(len(data)) / RATE       # 0.1: short bursts at full speed
            channel.flush()
            now = time.monotonic()
            pty = (select.POLLIN if not channel.waiting and free <= now else 0) | (select.POLLOUT if waiting else 0)
            until = look if channel.waiting or free <= now else min(look, free)
            room = len(waiting) < MAX_TYPED
            # An event mask of 0 would still report a hangup, over and over.
            if channel.wait(until - now, room, [(ssh.master, pty)] if pty else []) and not room:
                raise Closed()

    def stop(self):
        """Tell all of them to end; they notice within a second."""
        self.stopping = True

    def wait(self, seconds):
        end = time.monotonic() + seconds
        with self._changed:
            while self._running and time.monotonic() < end:
                self._changed.wait(end - time.monotonic())


def control(data):
    """A text message of the page: a JSON object. Unknown types are left to later versions."""
    try:
        message = json.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise Closed(1007)
    except (ValueError, RecursionError):
        raise Closed(1008)
    return message if isinstance(message, dict) else {}


def window_size(message):
    cols, rows = message.get("cols"), message.get("rows")
    if type(cols) is not int or type(rows) is not int or not (1 <= cols <= MAX_COLS and 1 <= rows <= MAX_ROWS):
        raise Closed(1008)
    return cols, rows
