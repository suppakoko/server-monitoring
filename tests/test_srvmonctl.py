import importlib.machinery
import importlib.util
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


if __name__ == "__main__":
    unittest.main()
