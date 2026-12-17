"""Run commands on sub nodes over SSH, and any child process with a hard limit on time and output."""
import hashlib
import os
import selectors
import shlex
import signal
import subprocess
import tempfile
import time

MAX_OUTPUT = 8 * 1024 * 1024        # a broken or hostile node must not exhaust memory ...
MAX_STDERR = 1024 * 1024            # ... or the disk
_STDERR_CHECK = 0.05                # seconds between looks at the size of stderr
TIMED_OUT = 124
# Unix socket paths are limited to ~104 bytes and ssh appends a 17-byte suffix while binding.
_MAX_CONTROL_PATH = 104 - 18


def _ssh_dir(cfg):
    return os.path.join(cfg.data_dir, ".ssh")


def control_path(cfg, node):
    """Socket for connection reuse, or None if data_dir is too long for one."""
    ident = "%s@%s:%s" % (node.ssh_user, node.address, node.ssh_port)
    path = os.path.join(_ssh_dir(cfg), "c-" + hashlib.sha256(ident.encode()).hexdigest()[:16])
    return path if len(os.fsencode(path)) <= _MAX_CONTROL_PATH else None


def ssh_argv(cfg, node):
    """ssh command line up to and including the host; append the remote command."""
    ctl = control_path(cfg, node)
    opts = [
        "BatchMode=yes",
        "ConnectTimeout=%d" % max(1, min(5, cfg.ssh_timeout)),
        "StrictHostKeyChecking=yes",
        "UserKnownHostsFile=%s" % os.path.join(_ssh_dir(cfg), "known_hosts"),
        "IdentitiesOnly=yes",
        "ServerAliveInterval=5",
        "ServerAliveCountMax=2",
        "LogLevel=ERROR",
    ]
    if ctl:
        opts += ["ControlMaster=auto", "ControlPath=%s" % ctl, "ControlPersist=60"]
    else:
        opts += ["ControlMaster=no", "ControlPath=none"]
    argv = ["ssh", "-T", "-x", "-a", "-i", os.path.join(_ssh_dir(cfg), "id_ed25519")]
    for opt in opts:
        argv += ["-o", opt]
    return argv + ["-p", str(node.ssh_port), "-l", node.ssh_user, "--", node.address]


def run_argv(argv, input=None, timeout=15, env=None):
    """(rc, stdout, stderr) as text; never raises for a failing command. rc 124 = timed out, 127 = not started.

    The child gets its own process group, which is killed as a whole on timeout."""
    data = input.encode("utf-8") if isinstance(input, str) else (input or b"")
    # stderr goes to a file, not a pipe: OpenSSH keeps stderr open in the ControlPersist
    # background process, so waiting for EOF on it would block for as long as that lives.
    try:
        err = tempfile.TemporaryFile()
    except OSError as e:
        return 127, "", "no writable temporary folder: %s" % e
    with err:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                    env=env, start_new_session=True)
        except (OSError, ValueError) as e:
            return 127, "", "cannot run %s: %s" % (argv[0], e)
        problem, out = None, b""
        try:
            problem, out = _pump(proc, data, err, time.monotonic() + timeout)
        finally:
            if problem or proc.poll() is None:
                _kill_group(proc)
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
        text = out.decode("utf-8", "replace")
        if problem == "timeout":
            return TIMED_OUT, text, "timed out after %g s" % timeout
        if problem:
            return 1, "", problem
        err.seek(0)
        return proc.returncode, text, err.read(65536).decode("utf-8", "replace")


def _pump(proc, data, err, deadline):
    """Feed stdin and read stdout until EOF and exit. Returns (problem or None, stdout)."""
    chunks, size = [], 0

    def trouble():
        if os.fstat(err.fileno()).st_size > MAX_STDERR:
            return "too much output"
        return "timeout" if time.monotonic() >= deadline else None

    with selectors.DefaultSelector() as sel:
        os.set_blocking(proc.stdin.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ)
        if data:
            sel.register(proc.stdin, selectors.EVENT_WRITE)
        else:
            proc.stdin.close()
        view = memoryview(data)
        while sel.get_map():
            problem = trouble()
            if problem:
                return problem, b"".join(chunks)
            for key, _ in sel.select(max(0.0, min(_STDERR_CHECK, deadline - time.monotonic()))):
                if key.fileobj is proc.stdout:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(proc.stdout)
                        if not proc.stdin.closed:           # nobody is left to read it
                            sel.unregister(proc.stdin)
                            proc.stdin.close()
                    size += len(chunk)
                    if size > MAX_OUTPUT:
                        return "too much output", b""
                    chunks.append(chunk)
                elif not proc.stdin.closed:
                    try:
                        view = view[os.write(key.fd, view[:65536]):]
                        done = not len(view)
                    except BlockingIOError:
                        done = False
                    except OSError:                         # the child closed its stdin
                        done = True
                    if done:
                        sel.unregister(proc.stdin)
                        proc.stdin.close()
    while True:                         # stdout is closed; the process may still be running
        try:
            proc.wait(_STDERR_CHECK)
            return None, b"".join(chunks)
        except subprocess.TimeoutExpired:
            problem = trouble()
            if problem:
                return problem, b"".join(chunks)


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass                            # stuck in the kernel; Popen reaps it later


def run(cfg, node, remote_cmd, input=None, timeout=15):
    """Run `remote_cmd` on a sub node -> (rc, out, err).

    A string is handed to the remote shell as is; a list is quoted word by word."""
    if node.local:
        raise ValueError("%s is the main node; SSH is for sub nodes" % node.name)
    if not isinstance(remote_cmd, str):
        remote_cmd = " ".join(shlex.quote(a) for a in remote_cmd)
    rc, out, err = run_argv(ssh_argv(cfg, node) + [remote_cmd], input=input, timeout=timeout)
    if rc == TIMED_OUT:
        # The shared connection is probably dead. Forget it, so the next call connects afresh.
        ctl = control_path(cfg, node)
        try:
            if ctl:
                os.unlink(ctl)
        except OSError:
            pass
    return rc, out, err


_REASONS = (
    ("host key verification failed", "SSH host key is unknown or has changed; register the node again"),
    ("host identification has changed", "SSH host key has changed; check the node, then register it again"),
    ("permission denied", "SSH login was refused; the monitoring key is not installed on the node"),
    ("could not resolve", "The node's address cannot be resolved"),
    ("name or service not known", "The node's address cannot be resolved"),
    ("connection refused", "The node is reachable but SSH is not running on that port"),
    ("no route to host", "The node cannot be reached over the network"),
    ("network is unreachable", "The node cannot be reached over the network"),
    ("timed out", "No answer from the node (timeout)"),
    ("connection closed", "The node closed the SSH connection"),
    ("connection reset", "The node closed the SSH connection"),
)


def explain(rc, err):
    """A failed run() in plain words."""
    low = err.lower()
    for needle, text in _REASONS:
        if needle in low:
            return text
    lines = [l.strip() for l in err.splitlines() if l.strip()]
    detail = "".join(c if c.isprintable() else "?" for c in lines[-1])[:200] if lines else ""
    return "Command failed (exit %s)%s" % (rc, ": " + detail if detail else "")
