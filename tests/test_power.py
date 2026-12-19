import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import auth, config, power  # noqa: E402

FAKE_IPMITOOL = """#!/bin/sh
{ echo "ARGS $*"; echo "PW $IPMI_PASSWORD"; echo "PW2 ${IPMITOOL_PASSWORD-unset}"; } >> "$(dirname "$0")/log"
case "$*" in
  *192.0.2.250*) echo "Error: Unable to establish IPMI v2 / RMCP+ session" >&2; exit 1;;
  *"power status") echo "Chassis Power is $(cat "$(dirname "$0")/state")";;
  *) echo "Chassis Power Control: Done";;
esac
"""
SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "srvmon-node-action")


class PowerCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        tool = os.path.join(self.dir, "ipmitool")
        with open(tool, "w") as f:
            f.write(FAKE_IPMITOOL)
        os.chmod(tool, 0o755)
        self.state("on")
        env = mock.patch.dict(os.environ, PATH=self.dir + ":" + os.environ["PATH"], IPMITOOL_PASSWORD="inherited")
        env.start()
        self.addCleanup(env.stop)
        self.cfg = config.Config()
        self.main = config.Node("main", role="main", address="127.0.0.1")
        self.plain = config.Node("n01", address="192.0.2.11")
        self.bmc = config.Node("n02", address="192.0.2.12", bmc_address="192.0.2.112", bmc_user="admin",
                               bmc_password="s3cret pw")
        self.dead_bmc = config.Node("n03", address="192.0.2.13", bmc_address="192.0.2.250", bmc_user="admin")
        self.wol = config.Node("n04", address="192.0.2.14", mac="00:11:22:33:44:55", wol_broadcast="127.0.0.1")
        self.cfg.nodes = [self.main, self.plain, self.bmc, self.dead_bmc, self.wol]
        self.ssh_reply = (0, "", "")
        self.ssh_calls = []
        ssh = mock.patch.object(power, "_ssh", self.fake_ssh)
        ssh.start()
        self.addCleanup(ssh.stop)

    def fake_ssh(self, cfg, node, command, timeout=20):
        self.ssh_calls.append((node.name, command))
        return self.ssh_reply

    def state(self, value):
        with open(os.path.join(self.dir, "state"), "w") as f:
            f.write(value)

    def ipmi_log(self):
        try:
            with open(os.path.join(self.dir, "log")) as f:
                return f.read()
        except OSError:
            return ""

    def test_capabilities(self):
        cap = power.capabilities
        self.assertEqual([k for k, v in cap(self.cfg, self.main).items() if v], ["status"])
        self.cfg.allow_main_power = True
        self.assertEqual(cap(self.cfg, self.main), {"status": True, "on": False, "shutdown": True, "reboot": True,
                                                    "off": False, "reset": False})
        self.assertTrue(all(cap(self.cfg, self.bmc).values()))
        self.assertFalse(cap(self.cfg, self.plain)["on"])
        self.assertTrue(cap(self.cfg, self.wol)["on"])
        self.assertFalse(cap(self.cfg, self.wol)["off"])

    def test_ipmi_password_only_in_env(self):
        for action, verb in (("on", "on"), ("off", "off"), ("reset", "reset")):
            self.assertTrue(power.execute(self.cfg, self.bmc, action)[0])
            self.assertIn("-H 192.0.2.112 -U admin -E -N 3 -R 2 chassis power %s\n" % verb, self.ipmi_log())
        self.assertIn("PW s3cret pw\nPW2 unset", self.ipmi_log())
        self.assertFalse([l for l in self.ipmi_log().splitlines() if l.startswith("ARGS") and "s3cret" in l])

    def test_status(self):
        self.assertEqual(power.status(self.cfg, self.main)[0], "on")
        self.assertEqual(power.status(self.cfg, self.bmc)[0], "on")
        self.state("off")
        self.assertEqual(power.status(self.cfg, self.bmc)[0], "off")
        self.assertEqual(power.status(self.cfg, self.plain)[0], "on")
        self.ssh_reply = (255, "", "ssh: connect to host 192.0.2.11 port 22: No route to host")
        state, text = power.status(self.cfg, self.plain)
        self.assertEqual(state, "unknown")                  # unreachable is not "off"
        self.assertIn("no route", text)
        self.assertFalse(power.execute(self.cfg, self.dead_bmc, "status")[0])

    def test_soft_actions(self):
        self.ssh_reply = (0, "srvmon: accepted reboot\n", "")
        self.assertTrue(power.execute(self.cfg, self.plain, "reboot")[0])
        self.assertEqual(self.ssh_calls[-1], ("n01", "sudo -n /usr/local/sbin/srvmon-node-action reboot"))
        self.ssh_reply = (255, "srvmon: accepted reboot\n", "Connection to 192.0.2.11 closed by remote host.")
        ok, text = power.execute(self.cfg, self.plain, "reboot")
        self.assertTrue(ok and "accepted" in text)

    def test_dropped_versus_never_connected(self):
        self.ssh_reply = (255, "", "Connection to 192.0.2.11 closed by remote host.")
        ok, text = power.execute(self.cfg, self.plain, "shutdown")
        self.assertFalse(ok)
        self.assertIn("may or may not have arrived", text)
        for err in ("ssh: connect to host 192.0.2.11 port 22: Connection refused",
                    "ssh: connect to host 192.0.2.11 port 22: Connection timed out",
                    "kex_exchange_identification: Connection closed by remote host",
                    "ssh_exchange_identification: Connection closed by remote host",
                    "Host key verification failed.", "x@192.0.2.11: Permission denied (publickey)."):
            self.ssh_reply = (255, "", err)
            ok, text = power.execute(self.cfg, self.plain, "shutdown")
            self.assertFalse(ok, err)
            self.assertIn("nothing was sent", text)
        for reply in ((124, "", "timed out after 20 s"), (255, "", ""),
                      (255, "", "Timeout, server 192.0.2.11 not responding.")):
            self.ssh_reply = reply
            ok, text = power.execute(self.cfg, self.plain, "shutdown")
            self.assertFalse(ok)
            self.assertIn("may or may not have arrived", text)

    def test_refusals_in_plain_words(self):
        for reply, words in (((1, "", "sudo: a password is required"), "sudo rule"),
                             ((1, "", "sudo: x: command not found"), "not installed"),
                             ((127, "", "cannot run ssh: no such file"), "ssh client is not installed"),
                             ((0, "", ""), "did not say that it accepted"), ((5, "", "srvmon: broken"), "broken")):
            self.ssh_reply = reply
            ok, text = power.execute(self.cfg, self.plain, "reboot")
            self.assertFalse(ok)
            self.assertIn(words, text)

    def test_shutdown_falls_back_to_bmc_but_reboot_does_not(self):
        self.ssh_reply = (255, "", "ssh: connect to host 192.0.2.12 port 22: Connection refused")
        ok, text = power.execute(self.cfg, self.bmc, "shutdown")
        self.assertTrue(ok and "accepted instead" in text)
        self.assertIn("chassis power soft", self.ipmi_log())
        self.assertFalse(power.execute(self.cfg, self.bmc, "reboot")[0])
        self.assertFalse(power.execute(self.cfg, self.dead_bmc, "shutdown")[0])

    def test_only_the_accepted_line_is_success(self):
        """No wording of an error may ever count as success, known or not."""
        for action in ("shutdown", "reboot"):
            for rc in (255, 124, -9, 143, 0, 1):
                for err in ("", "Connection to 192.0.2.11 closed by remote host.", "client_loop: send disconnect",
                            "ssh_exchange_identification: Connection closed by remote host", "words never seen"):
                    for out in ("", "welcome\n", "srvmon: accepted kill\n", "x srvmon: accepted %s\n" % action):
                        self.ssh_reply = (rc, out, err)
                        self.assertFalse(power.execute(self.cfg, self.plain, action)[0], (rc, out, err))
            self.ssh_reply = (255, "welcome\nsrvmon: accepted %s\n" % action, "words never seen")
            self.assertTrue(power.execute(self.cfg, self.plain, action)[0])

    def test_midway_timeout_is_not_called_unsent(self):
        self.ssh_reply = (255, "", "client_loop: send disconnect: Connection timed out")
        self.assertNotIn("nothing was sent", power.execute(self.cfg, self.plain, "reboot")[1])

    def test_bmc_fallback_says_when_ssh_was_ambiguous(self):
        self.ssh_reply = (124, "", "timed out after 20 s")
        ok, text = power.execute(self.cfg, self.bmc, "shutdown")
        self.assertTrue(ok)
        self.assertIn("may or may not have arrived", text)
        self.assertIn("requested as well", text)

    def test_kill_is_honest_about_a_dropped_connection(self):
        for rc, out, err, want, words in (
                (255, "srvmon: accepted kill; SIGTERM sent to process 42\n", "client_loop: x", True, "sent to process"),
                (255, "", "Connection to 192.0.2.11 closed by remote host.", False, "may or may not"),
                (124, "", "timed out", False, "may or may not"),
                (255, "", "ssh_exchange_identification: Connection closed by remote host", False, "nothing was sent")):
            self.ssh_reply = (rc, out, err)
            ok, text = power.kill(self.cfg, self.plain, 42, 777, "TERM")
            self.assertEqual(ok, want, err)
            self.assertIn(words, text)

    def test_silent_helper_is_unknown_not_refused(self):
        self.cfg.allow_main_power = True
        with mock.patch.object(auth, "helper_request", side_effect=auth.HelperError("no answer", True)):
            self.assertIn("not known", power.execute(self.cfg, self.main, "reboot")[1])
        with mock.patch.object(auth, "helper_request", side_effect=auth.HelperError("cannot reach")):
            self.assertNotIn("not known", power.execute(self.cfg, self.main, "reboot")[1])

    def test_wol(self):
        with mock.patch.object(power.socket, "socket") as fake:
            ok, text = power.execute(self.cfg, self.wol, "on")
        packet, target = fake.return_value.sendto.call_args[0]
        self.assertEqual(packet, b"\xff" * 6 + b"\x00\x11\x22\x33\x44\x55" * 16)
        self.assertEqual(target, ("127.0.0.1", 9))
        self.assertTrue(ok)
        self.assertIn("sent", text)
        self.assertNotIn("powered on", text)
        self.assertFalse(power.execute(self.cfg, self.plain, "on")[0])

    def test_bmc_failure_with_mac_uses_wol(self):
        self.dead_bmc.mac = self.wol.mac
        with mock.patch.object(power, "send_wol") as send:
            self.assertTrue(power.execute(self.cfg, self.dead_bmc, "on")[0])
        self.assertEqual(send.call_count, 1)

    def test_not_configured(self):
        for action in ("off", "reset"):
            self.assertFalse(power.execute(self.cfg, self.plain, action)[0])
        self.assertFalse(power.execute(self.cfg, self.plain, "explode")[0])

    def test_main_node(self):
        with mock.patch.object(auth, "helper_request", return_value={"ok": True, "message": "m"}) as req:
            for action in ("on", "off", "reset", "shutdown", "reboot"):
                self.assertFalse(power.execute(self.cfg, self.main, action)[0])
            self.assertEqual(req.call_count, 0)
            self.cfg.allow_main_power = True
            for action in ("on", "off", "reset"):
                self.assertFalse(power.execute(self.cfg, self.main, action)[0])
            self.assertEqual(power.execute(self.cfg, self.main, "reboot"), (True, "m"))
            self.assertEqual(req.call_args[0][1], {"op": "action", "action": "reboot"})

    def test_many_parallel_main_last(self):
        order, lock = [], threading.Lock()

        def slow(cfg, node, action):
            if node.name == "n02":
                raise RuntimeError("x")
            time.sleep(0.3)
            with lock:
                order.append(node.name)
            return True, "ok"
        with mock.patch.object(power, "execute", slow):
            t = time.time()
            res = power.execute_many(self.cfg, self.cfg.nodes, "shutdown")
        self.assertLess(time.time() - t, 1.0)
        self.assertEqual([r["node"] for r in res], ["main", "n01", "n02", "n03", "n04"])
        self.assertEqual([r["ok"] for r in res], [True, True, False, True, True])
        self.assertEqual(order[-1], "main")

    def test_kill(self):
        self.ssh_reply = (0, "srvmon: accepted kill; SIGTERM sent to process 42\n", "")
        self.assertTrue(power.kill(self.cfg, self.plain, 42, 777, "TERM")[0])
        self.assertTrue(self.ssh_calls[-1][1].endswith("srvmon-node-action kill 42 777 TERM"))
        n = len(self.ssh_calls)
        self.assertFalse(power.kill(self.cfg, self.plain, 1, 777, "TERM")[0])
        self.assertFalse(power.kill(self.cfg, self.plain, 42, 777, "HUP")[0])
        self.assertEqual(len(self.ssh_calls), n)
        self.ssh_reply = (4, "", "srvmon: PID 42 now belongs to another process; nothing was killed")
        self.assertEqual(power.kill(self.cfg, self.plain, 42, 777, "TERM")[1][:6], "PID 42")


class SshConfigCase(unittest.TestCase):
    def test_no_ssh_configuration_is_read(self):
        from srvmon import remote
        cfg = config.Config()
        argv = remote.ssh_argv(cfg, config.Node("n01", address="192.0.2.11"))
        self.assertEqual(argv[:3], ["ssh", "-F", "/dev/null"])
        self.assertEqual(argv.count("-F"), 1)


class NodeActionCase(unittest.TestCase):
    """The script itself, only with `id` faked and every power command replaced by a recorder.
    PATH inside the script is fixed, so the copy under test gets a patched PATH line."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        self.tool("id", "echo 0")
        for name in ("systemd-run", "systemctl", "shutdown", "poweroff", "reboot", "logger"):
            self.tool(name, 'echo "%s $*" >> "%s/log"' % (name, self.dir))
        for name in ("cat", "sleep"):
            os.symlink(shutil.which(name), os.path.join(self.bin, name))
        with open(SCRIPT) as f:
            text = f.read()
        fixed = "PATH=/usr/sbin:/usr/bin:/sbin:/bin\n"
        self.assertEqual(text.count(fixed), 1)
        self.copy = os.path.join(self.dir, "action")
        with open(self.copy, "w") as f:
            f.write(text.replace(fixed, "PATH=%s\n" % self.bin))

    def tool(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n%s\n" % body)
        os.chmod(path, 0o755)

    def run_script(self, *args):
        p = subprocess.Popen(["/bin/sh", self.copy] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate(timeout=20)
        return p.returncode, out.decode(), err.decode()

    def log(self):
        try:
            with open(os.path.join(self.dir, "log")) as f:
                return f.read()
        except OSError:
            return ""

    def test_invalid_arguments_do_nothing(self):
        for args in ((), ("",), ("halt",), ("shutdown", "now"), ("reboot", "-f"), ("--help",), ("shutdown;id",),
                     ("kill",), ("kill", "5"), ("kill", "1", "1", "TERM"), ("kill", "0", "1", "TERM"),
                     ("kill", "-1", "1", "TERM"), ("kill", "5 6", "1", "TERM"), ("kill", "$(id)", "1", "TERM"),
                     ("kill", "../1", "1", "TERM"), ("kill", "5", "x", "TERM"), ("kill", "5", "1", "9"),
                     ("kill", "99999999999999999999", "1", "TERM"), ("kill", "5", "1", "TERM", "x"),
                     ("kill", "5\n6", "1", "TERM")):
            rc, out, _ = self.run_script(*args)
            self.assertEqual((rc, out), (2, ""), args)
        self.assertEqual(self.log(), "")

    def test_needs_root(self):
        self.tool("id", "echo 1000")
        self.assertEqual(self.run_script("shutdown")[0], 3)
        self.assertEqual(self.log(), "")

    def test_kill_matches_start_time(self):
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        with open("/proc/%d/stat" % child.pid) as f:
            start = int(f.read().rpartition(")")[2].split()[19])
        rc, _, err = self.run_script("kill", str(child.pid), str(start + 1), "TERM")
        self.assertEqual(rc, 4)
        self.assertIn("another process", err)
        self.assertIsNone(child.poll())
        rc, out, _ = self.run_script("kill", str(child.pid), str(start), "TERM")
        self.assertEqual(rc, 0)
        self.assertIn(power.ACCEPTED, out)
        self.assertEqual(child.wait(5), -15)

    def test_odd_process_name(self):
        tool = os.path.join(self.dir, "a) R 1 (b")
        shutil.copy(shutil.which("sleep"), tool)
        child = subprocess.Popen([tool, "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(0.2)
        with open("/proc/%d/stat" % child.pid) as f:
            start = f.read().rpartition(")")[2].split()[19]
        self.assertEqual(self.run_script("kill", str(child.pid), start, "KILL")[0], 0)

    def smart(self, devices, smartctl="echo \"ARGS $*\"; echo @@cut"):
        """`date` is faked as well: every call is 20 seconds later than the one before."""
        self.tool("lsblk", "printf '%s'" % "".join(d + " disk\\n" for d in devices))
        self.tool("smartctl", smartctl)
        self.tool("date", 'n=$(cat "{0}/now" 2>/dev/null || echo 0); echo $((n + 20)) > "{0}/now"; echo $n'.format(self.dir))
        for name in ("timeout", "head", "sed", "cat", "readlink"):
            if not os.path.lexists(os.path.join(self.bin, name)):
                os.symlink(shutil.which(name), os.path.join(self.bin, name))
        with open(self.copy) as f:
            text = f.read()
        self.assertEqual(text.count('[ -b "/dev/$dev" ]'), 1)
        with open(self.copy, "w") as f:
            f.write(text.replace('[ -b "/dev/$dev" ]', "true").replace("SYSBLOCK=/sys/block", "SYSBLOCK=" + self.dir))
        rc, out, _ = self.run_script("smart")
        self.assertEqual(rc, 0)
        return out.splitlines()

    def test_smart_says_when_time_ran_out(self):
        lines = self.smart(["sda", "sdb", "sdc", "sdd"])
        self.assertEqual([l for l in lines if l.startswith("@@")], ["@@disk sda", "@@disk sdb", "@@cut", "@@end"])
        self.assertIn("ARGS -n standby -i -H -A /dev/sda", lines)
        self.assertIn(" @@cut", lines)                  # printed by smartctl: cannot pass for ours

    def test_smart_with_enough_time_is_complete(self):
        self.assertEqual([l for l in self.smart(["sda", "sdb"]) if l.startswith("@@")], ["@@disk sda", "@@disk sdb", "@@end"])

    def test_smart_leaves_out_empty_usb_slots_but_not_failed_disks(self):
        for name, place, size in (("sda", "pci0/ata1", "0"), ("sdb", "pci0/usb1/1-1", "0"), ("sdc", "pci0/usb1/1-2", "800")):
            os.makedirs(os.path.join(self.dir, "devices", place, name))
            os.symlink(os.path.join("devices", place, name), os.path.join(self.dir, name))
            with open(os.path.join(self.dir, name, "size"), "w") as f:
                f.write(size + "\n")
        self.assertEqual([l for l in self.smart(["sda", "sdb", "sdc"]) if l.startswith("@@")], ["@@disk sda", "@@disk sdc", "@@end"])

    def test_power_is_scheduled_not_immediate(self):
        for action, verb, flag in (("shutdown", "poweroff", "-h"), ("reboot", "reboot", "-r")):
            t = time.time()
            rc, out, _ = self.run_script(action)
            self.assertEqual((rc, out), (0, "srvmon: accepted %s\n" % action))
            self.assertLess(time.time() - t, 1.5)
            if os.path.isdir("/run/systemd/system"):
                self.assertIn("--on-active=2", self.log())
                self.assertIn("systemctl %s\n" % verb, self.log())
            else:
                time.sleep(2.5)
                self.assertIn("shutdown %s now\n" % flag, self.log())


if __name__ == "__main__":
    unittest.main()
