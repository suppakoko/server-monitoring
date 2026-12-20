import contextlib
import gzip
import importlib.machinery
import importlib.util
import hashlib
import io
import json
import os
import pwd
import shutil
import signal
import sys
import tarfile
import tempfile
import time
import unittest
import zlib
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_ctl():
    # No bytecode: a cache folder in deploy/ would be copied by install.sh.
    with mock.patch.dict(os.environ, SRVMON_APP=ROOT), mock.patch.object(sys, "dont_write_bytecode", True):
        loader = importlib.machinery.SourceFileLoader("srvmonctl", os.path.join(ROOT, "deploy", "srvmonctl"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("srvmonctl", loader))
        with mock.patch.dict(sys.modules, srvmonctl=module):
            loader.exec_module(module)
        return module


class AsServiceCase(unittest.TestCase):
    def setUp(self):
        self.ctl = load_ctl()
        self.cfg = mock.Mock(service_user=pwd.getpwuid(os.geteuid()).pw_name, data_dir="/")

    def run_code(self, code, **kw):
        r = self.ctl.as_service(self.cfg, [sys.executable, "-c", code], **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_child_is_cut_off_from_the_terminal(self):
        # A pseudo-terminal becomes ours first, so the test means something without a real one as well.
        pid, fd = os.forkpty()
        if pid == 0:
            try:
                out = self.run_code("import os\n"
                                    "try: os.open('/dev/tty', os.O_RDWR); print('tty')\n"
                                    "except OSError: print('none')\n"
                                    "print(os.readlink('/proc/self/fd/0'), os.getsid(0) == os.getpid())")
                os.write(1, ("RESULT " + " ".join(out.split())).encode())
            finally:
                os._exit(0)
        text = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            text += chunk
        os.waitpid(pid, 0)
        os.close(fd)
        self.assertIn(b"RESULT none /dev/null True", text)

    def test_input_still_arrives(self):
        self.assertEqual(self.run_code("import sys; print(sys.stdin.read())", input="host key"), "host key")


KEYS = ("192.0.2.11 ecdsa-sha2-nistp256 AAAAec\n192.0.2.11 ssh-ed25519 AAAAed\n192.0.2.11 ssh-rsa AAAArsa\n")


class GuidedCase(unittest.TestCase):
    """Parts without a terminal; the dialogue itself is driven in tests/e2e/guided.py."""

    def setUp(self):
        self.ctl = load_ctl()

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["srvmonctl"] + list(argv)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), mock.patch.object(sys, "stdin", io.StringIO()), \
                mock.patch.object(self.ctl, "choose_language"):
            try:
                code = self.ctl.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_language(self):
        for env, wanted, expected in (({"LANG": "ko_KR.UTF-8"}, None, "ko"), ({"LANG": "en_US.UTF-8"}, None, "en"),
                                      ({"LANG": "ko_KR.UTF-8", "LC_ALL": "C"}, None, "en"), ({}, None, "en"),
                                      ({"LC_MESSAGES": "ko_KR", "LANG": "C"}, None, "ko"),
                                      ({"LANG": "ko_KR.UTF-8"}, "en", "en"), ({}, "ko", "ko")):
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(sys, "stdout", mock.Mock(encoding="utf-8")):
                self.ctl.choose_language(wanted)
            self.assertEqual(self.ctl.LANG, expected, (env, wanted))

    def test_only_one_key_is_chosen_for_comparison(self):
        self.assertEqual(self.ctl.best_key(KEYS), "192.0.2.11 ssh-ed25519 AAAAed\n")
        self.assertEqual(self.ctl.best_key(KEYS.replace("ssh-ed25519", "ssh-dss")),
                         "192.0.2.11 ecdsa-sha2-nistp256 AAAAec\n")
        with self.assertRaises(self.ctl.Failure):
            self.ctl.best_key("192.0.2.11 ssh-dss AAAA\n")

    def test_never_acts_as_root_for_the_person(self):
        me = pwd.getpwuid(os.geteuid())
        for uid, expected in ((None, None), ("0", None), ("x", None), ("4294967290", None)):
            env = {} if uid is None else {"SUDO_UID": uid, "SUDO_USER": "alice"}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertIs(self.ctl.invoking_user(), expected, uid)
        if me.pw_uid:
            with mock.patch.dict(os.environ, {"SUDO_UID": str(me.pw_uid)}, clear=True):
                self.assertEqual(self.ctl.invoking_user().pw_name, me.pw_name)

    def test_probe(self):
        self.assertEqual(self.ctl.probe("127.0.0.1", 22), "self")
        self.assertEqual(self.ctl.probe("nosuch.invalid", 22), "unknown-name")

    def test_scripts_need_name_and_address(self):
        for argv in (["add-node"], ["add-node", "n01"], ["add-node", "n01", "--yes"]):
            code, _, err = self.run_main(*argv)
            self.assertEqual(code, 2)
            self.assertIn("NAME and ADDRESS", err)

    def test_remote_commands_survive_any_login_shell(self):
        for text in (self.ctl._UPLOAD, self.ctl._SETUP):
            inner = text[text.index("'") + 1:text.rindex("'")]
            self.assertNotIn("'", inner)
            self.assertNotIn("!", inner)

    def test_korean_takes_two_columns(self):
        self.assertEqual(self.ctl.width("301호 GPU"), 9)


QR_SHA256 = "283a5a9e449318d1192a1cd888f845bc4dfdd86d2401a68632d6864413141600"


def tar_of(members, mode="w"):
    """members: name -> bytes, or a TarInfo without content."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as tar:
        for name, content in members:
            if isinstance(content, tarfile.TarInfo):
                tar.addfile(content)
                continue
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return out.getvalue()


def link(name, target):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = tarfile.SYMTYPE, target
    return name, info


class OpsCase(unittest.TestCase):
    def setUp(self):
        self.ctl = load_ctl()
        self.ops = self.ctl.ops
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)

    def archive(self, conf=b"[server]\nport = 8443\n", data=(("history.db", b"x"), (".ssh/id_ed25519", b"k")),
                extra=(), manifest=None):
        parts = [("srvmon.conf", conf)]
        about = {"srvmon_backup": 1, "version": "1.2.0", "time": 1, "host": "main",
                 "sha256": {n: hashlib.sha256(c).hexdigest() for n, c in parts + [
                     x for x in extra if isinstance(x[1], bytes)] + [("data.tar", tar_of(data))]}}
        about.update(manifest or {})
        path = os.path.join(self.folder, "b.tar.gz")
        with open(path, "wb") as f:
            f.write(tar_of([("manifest.json", json.dumps(about).encode())] + parts + list(extra)
                           + [("data.tar", tar_of(data))], "w:gz"))
        work = tempfile.mkdtemp(dir=self.folder)
        found = self.ops.Archive(path, work)
        found.check_settings(work)
        return found

    def test_good_archive(self):
        a = self.archive(extra=[("totp/alice", b"SECRET")])
        self.assertEqual(a.files, {"history.db", ".ssh/id_ed25519"})
        self.assertEqual(a.cfg.port, 8443)

    def test_bad_archives_are_refused(self):
        cases = {
            "outer path": dict(extra=[("../evil", b"x")]),
            "absolute": dict(extra=[("/etc/passwd", b"x")]),
            "totp path": dict(extra=[("totp/../../x", b"x")]),
            "outer link": dict(extra=[link("cert.pem", "/etc/shadow")]),
            "twice": dict(extra=[("srvmon.conf", b"[server]\n")]),
            "data path": dict(data=[("../evil", b"x")]),
            "data folder": dict(data=[("sub/evil", b"x")]),
            "data absolute": dict(data=[("/etc/cron.d/x", b"x")]),
            "data link": dict(data=[link("history.db", "/etc/shadow")]),
            "ssh config": dict(data=[(".ssh/config", b"Host *\n  ProxyCommand touch /tmp/x\n")]),
            "authorized_keys": dict(data=[(".ssh/authorized_keys", b"x")]),
            "other data file": dict(data=[("notes.txt", b"x")]),
            "login rules of su": dict(conf=b"[auth]\npam_service = su\n"),
            "login rules elsewhere": dict(conf=b"[auth]\npam_service = ../../tmp/x\n"),
            "ssh link": dict(data=[link(".ssh/known_hosts", "/etc/passwd")]),
            "changed": dict(manifest={"sha256": {"srvmon.conf": "0" * 64}}),
            "not ours": dict(manifest={"srvmon_backup": 2}),
            "bad conf": dict(conf=b"[server]\nport = none\n"),
            "cert without key": dict(extra=[("cert.pem", b"x")]),
        }
        for name, kw in cases.items():
            with self.assertRaises(self.ctl.Failure, msg=name):
                self.archive(**kw)

    def test_damaged_file(self):
        path = os.path.join(self.folder, "x")
        for content in (b"", b"hello", tar_of([("a", b"b")]), tar_of([("manifest.json", b"[]")], "w:gz")):
            with open(path, "wb") as f:
                f.write(content)
            with self.assertRaises(self.ctl.Failure):
                self.ops.Archive(path, self.folder)

    def test_pack_and_unpack(self):
        import sqlite3
        home = os.path.join(self.folder, "data")
        os.makedirs(os.path.join(home, ".ssh"))
        db = sqlite3.connect(os.path.join(home, "history.db"))
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t(x)")
        db.execute("INSERT INTO t VALUES(42)")
        db.commit()                                     # stays open: the copy must include the -wal part
        with open(os.path.join(home, ".ssh", "id_ed25519"), "w") as f:
            f.write("key")
        os.symlink("/etc/passwd", os.path.join(home, "audit.log"))
        for name in (".ssh/config", "notify-queue.json", "somebodys-notes"):
            with open(os.path.join(home, name), "w") as f:
                f.write("not ours to save")
        names = self.ops._DATA_NAME.pattern
        cfg = mock.Mock(service_user=pwd.getpwuid(os.geteuid()).pw_name, data_dir=home)
        packed = os.path.join(self.folder, "data.tar")
        vanished = "import os\n_list = os.listdir\nos.listdir = lambda p: _list(p) + ['notify-queue.json.new']\n"
        with open(packed, "wb") as f:       # the service writes such files all the time; a backup must not trip over them
            self.assertIsNone(self.ops.service_python(cfg, vanished + self.ops._PACK, [home, names], stdout=f))
        for python36 in (False, True):
            code = self.ops._PACK.replace('hasattr(db, "backup")', "False") if python36 else self.ops._PACK
            with open(packed, "wb") as f:
                self.assertIsNone(self.ops.service_python(cfg, code, [home, names], stdout=f))
            with tarfile.open(packed) as tar:
                self.assertEqual(sorted(tar.getnames()), [".ssh/id_ed25519", "history.db"], "links are left out")
            target = os.path.join(self.folder, "new%d" % python36)
            os.makedirs(target)
            os.mkdir(os.path.join(target, ".ssh"))
            for old in ("history.db-wal", "audit.log.3", "somebodys-notes", ".ssh/config"):
                open(os.path.join(target, old), "w").close()
            with open(packed, "rb") as f:
                self.assertIsNone(self.ops.service_python(cfg, self.ops._UNPACK, [target, names], stdin=f))
            self.assertEqual(sorted(os.listdir(target)), [".ssh", "history.db", "somebodys-notes"])
            self.assertEqual(sorted(os.listdir(os.path.join(target, ".ssh"))), ["config", "id_ed25519"])
            copy = sqlite3.connect(os.path.join(target, "history.db"))
            self.assertEqual(copy.execute("SELECT x FROM t").fetchall(), [(42,)])
            copy.close()
            with open(packed, "rb") as f:       # only databases: a roll-back after a failed update
                os.unlink(os.path.join(target, ".ssh", "id_ed25519"))
                open(os.path.join(target, "events.db"), "w").close()
                self.assertIsNone(self.ops.service_python(
                    cfg, self.ops._UNPACK, [target, self.ops._DATABASE.pattern], stdin=f))
            self.assertEqual(sorted(os.listdir(target)), [".ssh", "history.db", "somebodys-notes"])
            self.assertEqual(os.listdir(os.path.join(target, ".ssh")), ["config"])
        db.close()
        with open(os.path.join(home, "history.db"), "r+b") as f:
            f.write(b"not a database any more")
        with open(packed, "wb") as f:
            self.assertIn("damaged", self.ops.service_python(cfg, self.ops._PACK, [home, names], stdout=f))
        with open(packed, "wb") as f:
            self.assertIsNone(self.ops.service_python(cfg, self.ops._PACK, [home, names, "anyway"], stdout=f))
        with tarfile.open(packed) as tar:
            self.assertIn("history.db", tar.getnames())
        self.assertEqual(sorted(n for n in os.listdir(home) if n.startswith(".")), [".ssh"], "no leftovers")

    def view(self, conf, key=b"k", users=()):
        path = os.path.join(self.folder, "conf")
        with open(path, "wb") as f:
            f.write(conf)
        return self.ops.security_view(self.ctl.load(path), self.ops.key_name(key), users)

    def test_every_security_relevant_difference_is_shown(self):
        base = b"[node:n01]\naddress = 192.0.2.11\n"
        hook = b"[notify]\nwebhook_kind = slack\nwebhook_url = https://hooks.example.org/%s\n"
        cases = {"admin_groups": b"[auth]\nadmin_groups = users\n", "allow_root": b"[auth]\nallow_root = yes\n",
                 "allow_groups": b"[auth]\nallow_groups = x\n", "totp": b"[auth]\ntotp = external\n",
                 "[terminal] enabled": b"[terminal]\nenabled = yes\n", "[terminal] external": b"[terminal]\nexternal = yes\n",
                 "[main] ssh_port": b"[main]\nssh_port = 2200\n",
                 "allow_main_power": b"[power]\nallow_main_power = yes\n",
                 "public_host": b"[proxy]\ntrusted = 192.0.2.5\npublic_host = a.example.org\n",
                 "read_only": b"[proxy]\nread_only = no\n", "webhook": hook % b"AAAA",
                 "mail": b"[notify]\nsmtp_host = m.example.org\nmail_from = a@example.org\nmail_to = b@example.org\n",
                 "check:x": b"[check:x]\nkind = http\ntarget = http://192.0.2.9/\n"}
        for name, extra in cases.items():
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.ops.show_differences(self.view(base), self.view(base + extra))
            self.assertIn("CHANGE", out.getvalue(), name)
            self.assertIn(name, out.getvalue())
            self.assertNotIn("AAAA", out.getvalue(), "the address of a webhook is a secret")
        for new in (self.view(base.replace(b".11", b".66")), self.view(base, b"other"), self.view(base, users=["eve"])):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.ops.show_differences(self.view(base), new)
            self.assertIn("CHANGE", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.ops.show_differences(self.view(base + hook % b"A"), self.view(base + hook % b"B"))
        self.assertIn("webhook", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.ops.show_differences(self.view(base), self.view(base))
        self.assertIn("all as it is now", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out:       # the present conf is damaged: that is why one restores
            self.ops.show_differences(self.ops.security_view(self.ops.config.Config(), "-", []), self.view(base))
        self.assertIn("node:n01", out.getvalue())

    def local_backup(self, name="b.tar.gz", **patches):
        home = os.path.join(self.folder, "data")
        os.makedirs(os.path.join(home, ".ssh"), exist_ok=True)
        conf = os.path.join(self.folder, "srvmon.conf")
        with open(conf, "w") as f:
            f.write("[server]\nport = 8443\n")
        cfg = mock.Mock(service_user=pwd.getpwuid(os.geteuid()).pw_name, data_dir=home, tls_cert="/x", tls_key="/x",
                        totp_dir=os.path.join(self.folder, "totp"))
        path = os.path.join(self.folder, name)
        with mock.patch.object(self.ctl, "CONF", conf):
            self.ops.make_backup(cfg, path)
        return path

    def test_backup_is_read_back(self):
        path = self.local_backup()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.ops.Archive(path)
        with mock.patch.object(self.ops, "Archive", side_effect=self.ctl.Failure("unreadable")):
            with self.assertRaises(self.ctl.Failure):
                self.local_backup("c.tar.gz")
        self.assertFalse(os.path.exists(os.path.join(self.folder, "c.tar.gz")), "a bad backup must not stay")

    def test_one_flipped_byte_is_noticed(self):
        path = self.local_backup()
        with open(path, "rb") as f:
            good = f.read()
        for at in range(12, len(good) - 8, max(1, len(good) // 40)):
            with open(path, "wb") as f:
                f.write(good[:at] + bytes([good[at] ^ 1]) + good[at + 1:])
            try:            # a few bits before the checksum are unused: then nothing in it has changed
                self.assertEqual(gzip.decompress(good[:at] + bytes([good[at] ^ 1]) + good[at + 1:]), gzip.decompress(good))
            except (OSError, EOFError, zlib.error):
                with self.assertRaises(self.ctl.Failure, msg=at):
                    self.ops.Archive(path)

    def test_no_space(self):
        full = mock.Mock(free=50 << 20)
        with mock.patch.object(self.ops.shutil, "disk_usage", return_value=full):
            with self.assertRaisesRegex(self.ctl.Failure, "free space"):
                self.local_backup()
        self.assertFalse(os.path.exists(os.path.join(self.folder, "b.tar.gz")))

    def test_only_three_automatic_backups_stay(self):
        with mock.patch.object(self.ops, "BACKUPS", self.folder), mock.patch.object(
                self.ops, "make_backup", lambda cfg, path, anyway: open(path, "w").close()):
            by_hand = self.ops.backup_path()
            open(by_hand, "w").close()
            made = [self.ops.automatic_backup(None, ("before-update", "before-restore")[i % 2]) for i in range(6)]
        left = sorted(os.path.join(self.folder, n) for n in os.listdir(self.folder))
        self.assertEqual(len(left), 4)
        self.assertIn(by_hand, left)
        self.assertIn(made[-1], left)

    def test_detached_work_survives_the_terminal(self):
        """The shown process is killed outright; the work still ends as planned."""
        done, log = os.path.join(self.folder, "done"), os.path.join(self.folder, "log")

        def work():
            time.sleep(1)
            with open(done, "w") as f:
                f.write("x")
        pid = os.fork()
        if pid == 0:
            os.setsid()
            self.ops.detached(work, log, True)
            os._exit(0)
        time.sleep(0.4)
        os.killpg(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        for _ in range(50):
            if os.path.exists(done):
                break
            time.sleep(0.1)
        self.assertTrue(os.path.exists(done))

    def test_without_section(self):
        text = "[node:a]\naddress = 1\n\n# about b\n[check:a]\nkind = ping\n[node:b]\naddress = 2\n"
        self.assertEqual(self.ctl.without_section(text, "node", "a"),
                         "\n# about b\n[check:a]\nkind = ping\n[node:b]\naddress = 2\n")
        self.assertEqual(self.ctl.without_section(text, "check", "a"),
                         "[node:a]\naddress = 1\n\n# about b\n[node:b]\naddress = 2\n")

    def test_set_value(self):
        put = self.ops.set_value
        self.assertEqual(put("[a]\nx = 1\nkey: no\n[b]\nkey = no\n", "a", "key", "yes"), "[a]\nx = 1\nkey = yes\n[b]\nkey = no\n")
        self.assertEqual(put("[a]\n# about key\n#key = no\nx = 1\n", "a", "key", "yes"),
                         "[a]\n# about key\n#key = no\nkey = yes\nx = 1\n")
        self.assertEqual(put("[a]\nkeys = 1\n[b]\nx = 1", "b", "key", "yes"), "[a]\nkeys = 1\n[b]\nkey = yes\nx = 1\n")
        self.assertEqual(put("[a]\nx = 1", "b", "key", "yes"), "[a]\nx = 1\n\n[b]\nkey = yes\n")
        # The commented [node:...] example at the end of our own conf has an ssh_port of another kind.
        self.assertEqual(put("[main]\n#name = x\n\n#[node:n01]\n#ssh_port = 22\n", "main", "ssh_port", 2222),
                         "[main]\nssh_port = 2222\n#name = x\n\n#[node:n01]\n#ssh_port = 22\n")

    def test_own_ssh_port(self):
        cfg = mock.Mock()
        cfg.main.ssh_port = 22
        for settings, answering, result in (
                ({"port": ["22"]}, {22}, (22, True)), ({"port": ["2200", "22"]}, {22, 2200}, (2200, True)),
                ({"port": ["2200", "22"]}, {22}, (22, True)), ({}, {22}, (22, True)), ({"port": ["2200"]}, set(), (2200, False))):
            with mock.patch.object(self.ops, "sshd_settings", return_value=settings), \
                    mock.patch.object(self.ops, "listening", side_effect=lambda p: p in answering):
                self.assertEqual(self.ops.own_ssh_port(cfg), result)

    def test_listening(self):
        import socket
        for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.bind((address, 0))
                port = s.getsockname()[1]
                self.assertFalse(self.ops.listening(port))
                s.listen(1)
                self.assertTrue(self.ops.listening(port), address)
                s.settimeout(0.2)
                with self.assertRaises(socket.timeout):
                    s.accept()              # it was not connected to
        with socket.socket() as s:          # another address of ours is not the one the terminal uses
            s.bind(("127.0.0.2", 0))
            s.listen(1)
            self.assertFalse(self.ops.listening(s.getsockname()[1]))

    def test_terminal_says_what_is_true_outside(self):
        proxy = b"[proxy]\ntrusted = 192.0.2.5\npublic_host = a.example.org\n"
        for conf, en, ko in ((b"", "No access from outside", "설정돼 있지 않습니다"),
                             (proxy, "stays closed. ", "막혀 있습니다."),
                             (proxy + b"[terminal]\nexternal = yes\n", "as long as [proxy] read_only", "인 동안 막혀"),
                             (proxy + b"read_only = no\n[terminal]\nexternal = yes\nidle_minutes = 7\n", "ALSO BE OPEN", "외부 접속에서도 열립니다")):
            with tempfile.NamedTemporaryFile() as f:
                f.write(conf)
                f.flush()
                text = self.ops.terminal_texts(self.ctl.load(f.name))["on"]
            self.assertIn(en.replace("stays closed. ", "([proxy]) it stays closed."), text[0])
            self.assertIn(ko, text[1])
            self.assertEqual("stays closed" in text[0], b"read_only = no" not in conf and bool(conf))
        self.assertIn("7 minutes", text[0])
        self.assertIn("7분", text[1])

    def test_permissions(self):
        cfg = mock.Mock(port=443, checks=[], service_user=pwd.getpwuid(os.geteuid()).pw_name)
        self.assertEqual(self.ops.needed_capabilities(cfg), ["CAP_NET_BIND_SERVICE"])
        cfg.port, cfg.checks = 8443, [mock.Mock(kind="ping")]
        for text, expected in (("1\t0\n", ["CAP_NET_RAW"]), ("0\t2147483647\n", [])):
            with mock.patch("builtins.open", mock.mock_open(read_data=text)):
                self.assertEqual(self.ops.needed_capabilities(cfg), expected)

    def test_differences(self):
        for name, files in (("a", {"README.md": "1", "srvmon/x.py": "1", "srvmon/old.py": "1"}),
                            ("b", {"README.md": "1", "srvmon/x.py": "2", "srvmon/new.py": "1", "notes.txt": "1"})):
            for path, text in files.items():
                path = os.path.join(self.folder, name, path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write(text)
        self.assertEqual(self.ops.differences(os.path.join(self.folder, "a"), os.path.join(self.folder, "b")),
                         (["srvmon/x.py"], ["srvmon/new.py"], ["srvmon/old.py"]))

    def test_firewalld_port_ranges(self):
        listed = self.ops.port_listed
        self.assertTrue(listed(5020, "80/tcp 5016-5020/tcp"))
        self.assertTrue(listed(8443, "8443/tcp"))
        self.assertFalse(listed(5021, "80/tcp 5016-5020/tcp 5021/udp"))

    def test_qr(self):
        import qr
        # This picture was read back with an independent decoder (OpenCV) when the test was written.
        text = "otpauth://totp/srvmon:alice?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=srvmon"
        bits = "".join("1" if x else "0" for row in qr.matrix(text) for x in row)
        self.assertEqual(hashlib.sha256(bits.encode()).hexdigest(), QR_SHA256)
        with self.assertRaises(ValueError):
            qr.matrix("x" * 107)


if __name__ == "__main__":
    unittest.main()
