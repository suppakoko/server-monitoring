"""One-time codes of the usual phone apps: RFC 6238 with SHA-1, 6 digits, 30 seconds.

The secret of USER is the file <totp_dir>/USER (root, 0600). Only the helper and `srvmonctl totp`,
both root, ever read it; the web process cannot. generate(), uri() and verify() work without files.
"""
import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import stat
import struct
import tempfile
import time
from urllib.parse import quote

STEP = 30
WINDOW = 1          # steps a phone clock may be off, in both directions
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}\Z")       # as config.USER_RE: no "/" and no leading dot


class TotpError(Exception):
    """The secret or the list of used codes cannot be used. Never contains a secret."""


def generate():
    """A new secret: 160 random bits in base32, the form that phone apps take."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def uri(secret, user, issuer):
    """The otpauth:// address for a QR code."""
    issuer = issuer.replace(":", " ").strip() or "srvmon"
    return "otpauth://totp/%s:%s?secret=%s&issuer=%s&algorithm=SHA1&digits=6&period=%d" % (
        quote(issuer, safe=""), quote(user, safe=""), secret, quote(issuer, safe=""), STEP)


def _key(secret):
    text = re.sub(r"[\s-]", "", secret).upper().rstrip("=")
    try:
        key = base64.b32decode(text + "=" * (-len(text) % 8))
    except (binascii.Error, ValueError):
        raise TotpError("the secret is not valid base32")
    if len(key) < 10:
        raise TotpError("the secret is too short")
    return key


def code_at(secret, step):
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    at = digest[-1] & 15
    return "%06d" % ((struct.unpack(">I", digest[at:at + 4])[0] & 0x7fffffff) % 1000000)


def verify(secret, code, last_step=None, now=None):
    """The time step the code belongs to, or None. Codes up to `last_step` count as used already.

    Store the result as the new last_step before letting anybody in."""
    code = re.sub(r"\s", "", code) if isinstance(code, str) else ""
    if not re.match(r"[0-9]{6}\Z", code):
        return None
    current = int(time.time() if now is None else now) // STEP
    if last_step is not None and last_step > current + WINDOW:
        last_step = None            # only possible if the clock was set back
    found = None
    for step in range(max(0, current - WINDOW), current + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, step), code) and (last_step is None or step > last_step):
            found = step
    return found


# ---------------------------------------------------------------- files, root only

def _path(folder, user):
    if not _NAME_RE.match(user):
        raise TotpError("invalid user name")
    return os.path.join(folder, user)


def _read(path):
    """File content, or None if there is none. Refuses files that others could have written or read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise TotpError("cannot read %s: %s" % (path, e.strerror))
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise TotpError("%s must be a file of root with mode 600" % path)
        return f.read(1024).decode("ascii", "replace").strip()


def _write(path, text):
    """Replace the file in one step, safely on disk before this returns."""
    folder = os.path.dirname(path)
    try:
        if not os.path.isdir(folder):
            os.makedirs(folder, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".", dir=folder)      # mode 0600
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.rename(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        raise TotpError("cannot write %s: %s" % (path, e.strerror))


def load_secret(folder, user):
    """The secret, or None if this user has none."""
    return _read(_path(folder, user)) or None


def save_secret(folder, user, secret):
    _key(secret)
    _write(_path(folder, user), secret)


def remove_secret(folder, user):
    """False if there was none."""
    try:
        os.unlink(_path(folder, user))
        return True
    except FileNotFoundError:
        return False


def check_and_use(secret, code, state_folder, user, now=None):
    """True once per code, also across restarts. The caller holds a lock."""
    path = _path(state_folder, user)
    last = _read(path)
    step = verify(secret, code, int(last) if last and re.match(r"[0-9]{1,12}\Z", last) else None, now)
    if step is None:
        return False
    _write(path, str(step))
    return True
