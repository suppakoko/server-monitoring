import contextlib
import importlib.machinery
import importlib.util
import io
import os
import pwd
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_ctl():
    # No bytecode: a cache folder in deploy/ would be copied by install.sh.
    with mock.patch.dict(os.environ, SRVMON_APP=ROOT), mock.patch.object(sys, "dont_write_bytecode", True):
        loader = importlib.machinery.SourceFileLoader("srvmonctl", os.path.join(ROOT, "deploy", "srvmonctl"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("srvmonctl", loader))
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


if __name__ == "__main__":
    unittest.main()
