"""collect.sh, parser, remote and collector."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from srvmon import collector, config, parser, remote  # noqa: E402

REAL_RUN_ARGV = remote.run_argv
SCRIPT = os.path.join(ROOT, "srvmon", "collect.sh")


def sample(**kw):
    """collect.sh output of an imaginary 2-core node; keyword arguments replace section bodies."""
    meta = {"host": "n01", "kernel": "5.0", "os": "Test Linux", "boot_id": "b1", "uptime": "1000.00", "ncpu": "2",
            "cpu_model": "Test  CPU", "clk_tck": "100", "pagesize": "4096", "now": "1700000000"}
    meta.update(kw.pop("meta", {}))
    sec = {
        "stat": "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0 0 0\ncpu1 50 0 50 400 0 0 0 0 0 0",
        "loadavg": "0.50 0.40 0.30 1/100 999",
        "meminfo": "MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 400 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB",
        "net": "  eth0:1000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0\nphys eth0\nspeed eth0 1000",
        "disk": "8 0 sda 1 0 100 0 1 0 200 0 0 0 0",
        "df": "Filesystem Type 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 xfs 1000 500 500 50% /",
        "gpu": "", "temp": "coretemp Core 0 45000", "md": "", "users": "", "failed": "",
        "proc": "1 0 root 10 100 25 S init",
    }
    sec.update(kw)
    order = ("stat", "loadavg", "meminfo", "net", "disk", "df", "gpu", "temp", "md", "users", "failed", "proc")
    return "@@meta\n" + "".join("%s=%s\n" % i for i in meta.items()) + \
        "".join("@@%s\n%s\n" % (n, sec[n]) for n in order) + "@@end\n"


def later(**kw):
    """The same node 10 s after sample()."""
    sec = {
        "meta": {"uptime": "1010.00"},
        "stat": "cpu  600 0 600 1700 100 0 0 0 0 0\ncpu0 550 0 550 400 0 0 0 0 0 0\ncpu1 50 0 50 1300 100 0 0 0 0 0",
        "net": "  eth0:11000 1 0 0 0 0 0 0 1252000 1 0 0 0 0 0 0\nphys eth0\nspeed eth0 1000",
        "disk": "8 0 sda 1 0 120 0 1 0 240 0 0 0 0",
        "proc": "1 0 root 10 600 25 S init",
    }
    sec.update(kw)
    return sample(**sec)


def derive(a, b):
    return parser.derive(parser.parse(a) if a else None, parser.parse(b))


class ParserTest(unittest.TestCase):
    def test_first_sample_has_no_rates(self):
        m = derive(None, sample())
        for value in (m["dt"], m["cpu"]["pct"], m["cpu"]["iowait"], m["net"]["rx"], m["net"]["pct"],
                      m["io"]["read"], m["processes"][0]["cpu"]):
            self.assertIsNone(value)
        self.assertEqual(m["cpu"]["cores"], [None, None])
        self.assertEqual(m["user_cpu"], {})
        self.assertEqual(m["mem"]["pct"], 60.0)
        self.assertEqual(m["load"], [0.5, 0.4, 0.3])
        self.assertEqual(m["system"]["cpu_model"], "Test CPU")

    def test_rates(self):
        m = derive(sample(), later())
        self.assertEqual(m["cpu"], {"pct": 50.0, "iowait": 5.0, "cores": [100.0, 0.0]})
        self.assertEqual((m["net"]["rx"], m["net"]["tx"], m["net"]["pct"]), (1000.0, 125000.0, 0.1))
        self.assertEqual(m["io"], {"read": 1024.0, "write": 2048.0})
        self.assertEqual(m["processes"][0]["cpu"], 50.0)
        self.assertEqual(m["user_cpu"], {"root": 5.0})

    def test_reboot_gives_null_rates(self):
        m = derive(sample(), later(meta={"uptime": "1010", "boot_id": "b2"}))
        self.assertIsNone(m["cpu"]["pct"])
        self.assertIsNone(m["net"]["rx"])
        self.assertEqual(m["user_cpu"], {})

    def test_missing_boot_id_is_not_comparable(self):
        self.assertIsNone(derive(sample(meta={"boot_id": ""}), later(meta={"uptime": "1010", "boot_id": ""}))["dt"])

    def test_counters_going_backwards_give_null(self):
        m = derive(later(), sample(meta={"uptime": "1020"}))
        self.assertIsNone(m["cpu"]["pct"])
        self.assertIsNone(m["net"]["rx"])
        self.assertIsNone(m["io"]["read"])
        self.assertIsNone(m["processes"][0]["cpu"])
        self.assertEqual(m["user_cpu"], {})

    def test_small_idle_step_back_is_tolerated(self):
        m = derive(sample(stat="cpu 100 0 100 800 50 0 0 0"), later(stat="cpu 200 0 100 900 49 0 0 0"))
        self.assertEqual(m["cpu"]["pct"], 50.0)
        self.assertEqual(m["cpu"]["iowait"], 0.0)

    def test_every_section_may_be_missing(self):
        m = derive("@@meta\n@@end\n", "@@meta\nuptime=5\n@@end\n")
        self.assertIsNone(m["mem"]["pct"])
        self.assertIsNone(m["load"])
        self.assertIsNone(m["temp"])
        self.assertIsNone(m["net"]["rx"])
        self.assertIsNone(m["system"]["ncpu"])
        self.assertEqual((m["fs"], m["gpus"], m["processes"]), ([], [], []))

    def test_truncated_or_foreign_text_is_rejected(self):
        for text in ("", "hello", sample()[:-7]):
            with self.assertRaises(parser.ParseError):
                parser.parse(text)

    def test_memory_without_memavailable(self):
        m = derive(None, sample(meminfo="MemTotal: 1000 kB\nMemFree: 100 kB\nBuffers: 50 kB\nCached: 300 kB\n"
                                        "SReclaimable: 20 kB\nShmem: 70 kB"))
        self.assertEqual(m["mem"]["used"], 600 * 1024)
        self.assertIsNone(m["mem"]["swap_total"])

    def test_bond_and_virtual_nics_are_not_counted(self):
        line = "%s: 10 0 0 0 0 0 0 0 10 0 0 0 0 0 0 0\n"
        names = ("lo", "eth0", "eth1", "bond0", "eth0.5", "br0", "docker0", "veth1a", "br-12ab", "virbr0")
        text = "".join(line % n for n in names)
        self.assertEqual(sorted(parser.parse(sample(net=text + "phys eth0\nphys eth1"))["net"]), ["eth0", "eth1"])
        self.assertEqual(sorted(parser.parse(sample(net=text))["net"]), ["eth0", "eth1"])

    def test_link_without_speed(self):
        m = derive(sample(), later(net="eth0: 11000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0\nphys eth0\nspeed eth0 -1"))
        self.assertIsNone(m["net"]["pct"])
        self.assertIsNone(m["net"]["ifaces"][0]["speed"])
        self.assertEqual(m["net"]["rx"], 1000.0)

    def test_temperatures(self):
        raw = parser.parse(sample(temp="coretemp Core 0 45000\nacpitz temp1 0\nx a -5000\nx b 127500\n"
                                       "nct6798 AUXTIN1 118000\nnvme Composite 51850\nbad"))
        self.assertEqual([t["c"] for t in raw["temps"]], [45.0, 51.9])
        self.assertIsNone(derive(None, sample(temp="nct6798 AUXTIN1 118000"))["temp"])

    def test_df(self):
        fs = parser.parse(sample(df="Filesystem Type 1024-blocks Used Available Capacity Mounted on\n"
                                    "/dev/sda1 ext4 1000 900 0 100% /data dir\n"
                                    "//srv/My Share cifs 100 25 75 25% /mnt/x\n"
                                    "/dev/sda1 ext4 1000 900 0 100% /data dir\n"
                                    "none x 0 0 0 - /zero\ndf: /broken: Stale file handle"))["fs"]
        self.assertEqual([(f["mount"], f["device"], f["pct"]) for f in fs],
                         [("/data dir", "/dev/sda1", 100.0), ("/mnt/x", "//srv/My Share", 25.0)])

    def test_gpu(self):
        gpus = parser.parse(sample(gpu="0, Model A, 37, 1024, 2048, 60, 120.5\n"
                                       "1, Model B, [N/A], [Not Supported], 2048, 60, [N/A]\n"
                                       "No devices were found"))["gpus"]
        self.assertEqual(len(gpus), 2)
        self.assertEqual((gpus[0]["util"], gpus[0]["mem_used"]), (37.0, 1 << 30))
        self.assertEqual((gpus[1]["util"], gpus[1]["mem_used"], gpus[1]["power"]), (None, None, None))

    def test_raid(self):
        md = """Personalities : [raid1] [raid6]
md0 : active raid1 sdb1[1] sda1[0]
      1000 blocks super 1.2 [2/2] [UU]
md1 : active raid1 sdb2[1](F) sda2[0]
      1000 blocks super 1.2 [2/1] [U_]
md2 : active raid6 sdc[4] sdd[1] sde[2]
      1000 blocks [4/3] [_UUU]
      [==>..................]  recovery = 12.6% (1/8) finish=1.0min speed=1K/sec
md3 : active raid1 sdf[0] sdg[1]
      1000 blocks [2/2] [UU]
      [=>...................]  check =  6.0% (1/8) finish=1.0min speed=1K/sec
md4 : inactive sdh[0]
md5 : active (auto-read-only) raid1 sdi[0] sdj[1]
      1000 blocks [2/2] [UU]
        resync=PENDING
unused devices: <none>"""
        self.assertEqual([r["state"] for r in parser.parse(sample(md=md))["raid"]],
                         ["ok", "degraded", "rebuilding", "ok", "degraded", "ok"])

    def test_users_and_failed_units(self):
        raw = parser.parse(sample(users="bob pts/0 x\namy pts/1 x\nbob pts/2 x",
                                  failed="a.service loaded failed failed A\n\u25cf b.mount loaded failed failed B"))
        self.assertEqual(raw["users"], ["amy", "bob"])
        self.assertEqual(raw["failed_units"], ["a.service", "b.mount"])

    def test_strange_process_names(self):
        procs = parser.parse(sample(proc="7 5 amy 10 1 2 S a (b) c) d\n8 5 amy 10 1 2 R x\x0by\x85z\n9 bad"))["procs"]
        self.assertEqual([p["comm"] for p in procs.values()], ["a (b) c) d", "x?y?z"])

    def test_process_born_between_samples_and_reused_pid(self):
        m = derive(sample(proc="7 5 amy 10 5000 2 S old\n"),
                   later(proc="7 5 bob 100500 200 2 S new\n8 5 amy 20 9999 2 S missed"))
        cpu = {p["comm"]: p["cpu"] for p in m["processes"]}
        self.assertEqual(cpu, {"new": 20.0, "missed": None})
        self.assertEqual(m["user_cpu"], {"bob": 2.0})

    def test_gpu_processes(self):
        gpu = ("0, A, 5, 1, 9, 30, 12, GPU-aa\n1, B, 5, 1, 9, 30, 12, GPU-bb\napps ok\n"
               "app GPU-aa, 1, 100\napp GPU-aa, 77, [N/A]\napp GPU-aa, 1, 5\napp GPU-zz, 1, 5\napp junk")
        gpus = parser.parse(sample(gpu=gpu))["gpus"]
        self.assertEqual(gpus[0]["procs"], [{"pid": 1, "user": "root", "mem": 100 << 20},
                                            {"pid": 77, "user": None, "mem": None}])
        self.assertEqual((gpus[0]["name"], gpus[0]["power"], gpus[1]["procs"]), ("A", 12.0, []))
        self.assertIsNone(parser.parse(sample(gpu=gpu.replace("apps ok", "")))["gpus"][0]["procs"])

    def test_gpu_hold_time(self):
        proc = "\n".join("%d 5 %s 10 1 2 S x" % x for x in ((5, "amy"), (6, "bob"), (7, "eve")))
        row = "0, A, 0, 1, 9, 30, 12, GPU-aa\n1, A, 0, 1, 9, 30, 12, GPU-bb\napps ok\n"
        a = sample(gpu=row + "app GPU-aa, 5, 300\napp GPU-aa, 6, 100\napp GPU-bb, 5, 10", proc=proc)
        b = later(gpu=row + "app GPU-aa, 5, 300\napp GPU-aa, 6, 100\napp GPU-aa, 7, 400\napp GPU-bb, 5, 10", proc=proc)
        self.assertEqual(derive(a, b)["user_gpu"], {"amy": 17.5, "bob": 2.5})       # eve came during the interval
        self.assertEqual(derive(None, b)["user_gpu"], {})
        unknown = b.replace("5, 300", "5, [N/A]")
        self.assertEqual(derive(a, unknown)["user_gpu"], {"amy": 15.0, "bob": 5.0})
        other = b.replace("5 5 amy 10", "5 5 zoe 999")                              # same PID, new process
        self.assertEqual(derive(a, other)["user_gpu"], {"bob": 10.0})

    def test_smart(self):
        disks = {d["name"]: d for d in parser.parse_smart(SMART)}
        self.assertEqual(disks["sda"], {"name": "sda", "model": "Example SSD 1", "health": "ok", "temp": 35,
                                        "wear_pct": 4, "hours": 20011})
        self.assertEqual((disks["sdb"]["health"], disks["sdb"]["temp"]), ("warn", 41))
        self.assertEqual(disks["sdc"]["health"], "failing")
        self.assertEqual(disks["nvme0n1"], {"name": "nvme0n1", "model": "Example NVMe", "health": "ok", "temp": 38,
                                            "wear_pct": 3, "hours": 1234})
        self.assertEqual(disks["nvme1n1"]["health"], "failing")
        self.assertEqual(disks["sdd"], {"name": "sdd", "model": "SAS-DISK", "health": "ok", "temp": 30,
                                        "wear_pct": None, "hours": 4321})
        self.assertEqual(disks["sde"]["health"], "unknown")
        self.assertEqual({v for k, v in disks["sr0"].items() if k != "name"}, {None, "unknown"})
        for text in ("", "@@end\n", "hello", SMART.replace("@@end", "")):
            self.assertIsNone(parser.parse_smart(text))

    def test_hostile_smart(self):
        start = time.process_time()
        for line in ("Temperature: " + "9" * 400, "9 " * 2000000, "x:" * 1000000, "\n" * 3000000,
                     "1 Power_On_Hours 0x1 1 1 1 a b - " + "9" * 300):
            json.dumps(parser.parse_smart("@@disk sda\nDevice Model: \x1b[31m%s\n%s\n@@end\n" % ("m" * 400, line)))
        many = parser.parse_smart("".join("@@disk d%d\nProduct: x\n" % i for i in range(5000)) + "@@end\n")
        self.assertEqual(len(many), parser.MAX_DISKS)
        self.assertLess(time.process_time() - start, 3)


SMART = """@@disk sda
Device Model:     Example SSD 1
SMART overall-health self-assessment test result: PASSED
ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       0
  9 Power_On_Hours          0x0032   095   095   000    Old_age   Always       -       20011h+12m+3s
177 Wear_Leveling_Count     0x0013   096   096   000    Pre-fail  Always       -       70
194 Temperature_Celsius     0x0022   065   050   000    Old_age   Always       -       35 (Min/Max 20/50)
@@disk sdb
Device Model:     Example HDD
SMART overall-health self-assessment test result: PASSED
190 Airflow_Temperature_Cel 0x0022   059   050   045    Old_age   Always       -       41
197 Current_Pending_Sector  0x0012   100   100   000    Old_age   Always       -       8
@@disk sdc
Device Model:     Example HDD
SMART overall-health self-assessment test result: FAILED!
@@disk nvme0n1
Model Number:                       Example NVMe
SMART overall-health self-assessment test result: PASSED
Critical Warning:                   0x00
Temperature:                        38 Celsius
Percentage Used:                    3%
Power On Hours:                     1,234
Media and Data Integrity Errors:    0
@@disk nvme1n1
Model Number:                       Example NVMe
SMART overall-health self-assessment test result: PASSED
Critical Warning:                   0x04
@@disk sdd
Vendor:               EXAMPLE
Product:              SAS-DISK
SMART Health Status: OK
Current Drive Temperature:     30 C
Accumulated power on time, hours:minutes 4321:15
Elements in grown defect list: 0
@@disk sde
Device Model:     Example HDD
Device is in STANDBY mode, exit(2)
@@disk sr0
Unknown USB bridge
@@end
"""


class HostileNodeTest(unittest.TestCase):
    """A sub node may send anything."""

    def check(self, *texts):
        """Derive, and make sure the result is plain JSON."""
        m = derive(*texts)
        json.dumps(m, allow_nan=False)
        return m

    def test_huge_numbers(self):
        for digits in (30, 400, 4400):
            n = "9" * digits
            bad = dict(
                stat="cpu %s\ncpu0 %s" % (" ".join([n] * 8), " ".join([n] * 8)), loadavg="%s 1 1 1/1 1" % n,
                meminfo="MemTotal: %s kB\nMemAvailable: 1 kB" % n,
                net="eth0: %s 0 0 0 0 0 0 0 %s 0 0 0 0 0 0 0\nspeed eth0 %s" % (n, n, n),
                disk="8 0 sda 1 0 %s 0 1 0 %s 0" % (n, n), df="/dev/sda1 xfs %s %s %s 1%% /" % (n, n, n),
                gpu="0, G, {0}, {0}, {0}, {0}, {0}".format(n), temp="coretemp Core 0 " + n,
                md="md0 : active raid1 a\n  x [%s/%s]" % (n, n), proc="1 0 root 10 %s %s S init" % (n, n))
            meta = {"uptime": n, "clk_tck": n, "pagesize": n, "ncpu": n}
            m = self.check(sample(), later(**bad))
            self.assertEqual([g for g in m["gpus"] if g["mem_used"] is not None], [])
            self.assertEqual((m["fs"], m["processes"]), ([], []))
            self.check(sample(), sample(meta=meta, **bad))
        for text in ("inf", "nan", "1e999", "1_0", "\u0661"):
            self.assertIsNone(derive(None, sample(gpu="0, G, %s, 1, 1, 1, 1" % text))["gpus"][0]["util"])

    def test_largest_accepted_numbers_stay_finite(self):
        n = "9" * 20
        m = self.check(sample(meminfo="MemTotal: 1 kB"),
                       later(meminfo="MemTotal: 1 kB", net="eth0: %s 0 0 0 0 0 0 0 %s 0 0 0 0 0 0 0" % (n, n),
                             proc="1 0 root 10 %s %s S init" % (n, n)))
        self.assertIsNone(m["processes"][0]["cpu"])
        self.assertEqual(m["user_cpu"], {})         # more than all cores could have worked

    def test_row_limits(self):
        procs = "\n".join("%d 0 root 10 1 1 S p" % i for i in range(25000))
        m = self.check(None, sample(
            proc=procs, df="\n".join("/dev/s%d xfs 9 1 8 1%% /m%d" % (i, i) for i in range(5000)),
            gpu="\n".join("%d, G, 1, 1, 1, 1, 1" % i for i in range(5000)),
            temp="\n".join("coretemp %d 40000" % i for i in range(5000)),
            users="\n".join("u%d pts/0 x" % i for i in range(9000)),
            failed="\n".join("u%d.service loaded" % i for i in range(5000)),
            net="\n".join("eth%d: 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0 0" % i for i in range(3000)),
            stat="\n".join("cpu%d 1 1 1 1" % i for i in range(20000))))
        self.assertEqual((len(m["processes"]), m["procs_total"]), (parser.MAX_PROCS, 25000))
        for part, most in ((m["fs"], 256), (m["gpus"], 64), (m["temps"], 512), (m["users"], 500),
                           (m["failed_units"], 500), (m["net"]["ifaces"], 256), (m["cpu"]["cores"], 8193)):
            self.assertTrue(0 < len(part) <= most, len(part))
        self.assertIsNone(self.check(None, sample())["procs_total"])
        self.assertEqual(self.check(None, sample(proc="total 70000\n1 0 root 10 1 1 S p"))["procs_total"], 70000)
        with self.assertRaises(parser.ParseError):
            parser.parse(sample(proc="x\n" * 300000))

    def test_string_limits(self):
        long = "x" * 4000
        raw = parser.parse(sample(meta={"os": long, "cpu_model": long}, df="/dev/%s xfs 9 1 8 1%% /%s" % (long[:900], long),
                                  users=long, gpu="0, %s, 1, 1, 1, 1, 1" % long, temp=long + " 40000",
                                  proc="1 0 %s 10 1 1 %s %s" % (long[:900], long[:900], long[:900])))
        proc = list(raw["procs"].values())[0]
        for text in (raw["os"], raw["cpu_model"], raw["fs"][0]["mount"], raw["fs"][0]["device"], raw["users"][0],
                     raw["gpus"][0]["name"], raw["temps"][0]["label"], proc["user"], proc["comm"], proc["state"]):
            self.assertLessEqual(len(text), 1024)

    def test_long_lines_do_not_stall(self):
        for length in (4900, 30000, 1000000):
            for unit in ("a ", "1 ", "[1", " ", "md", "recovery ", "[", "1", "x.", "@@"):
                line = "a" + (unit * length)[:length] + "b"
                names = ("stat", "loadavg", "meminfo", "net", "disk", "df", "gpu", "temp", "md", "users", "failed", "proc")
                text = sample(**{n: "md0 : active\n  " + line + "\n" + line for n in names})
                start = time.process_time()
                self.check(None, text)
                self.assertLess(time.process_time() - start, 0.5, (length, unit))

    def test_section_marks_inside_data(self):
        text = sample(df="/dev/sda1 xfs 1000 500 500 50% /\n@@proc\n9 0 root 1 1 1 S forged\n@@meta\nhost=evil",
                      users="@@end\nbob pts/0 x")
        with self.assertRaises(parser.ParseError):      # data after @@end
            parser.parse(text)
        raw = parser.parse(sample(proc="1 0 root 10 1 1 S init\n@@meta\nhost=evil\n@@df\n/dev/x xfs 9 1 8 1% /evil"))
        self.assertEqual((raw["host"], [f["mount"] for f in raw["fs"]]), ("n01", ["/"]))

    def test_df_columns_inside_names(self):
        fs = parser.parse(sample(df="src fuse.sshfs 10 1 9 10% /home/u/a ext4 100 100 0 100% /"))["fs"]
        self.assertEqual([(f["mount"], f["pct"]) for f in fs], [("/home/u/a ext4 100 100 0 100% /", 10.0)])

    def test_unit_names(self):
        self.assertEqual(parser.parse(sample(failed="<b>.x loaded\nsystemd-fsck@dev-x\\x2dy.service loaded"))
                         ["failed_units"], ["systemd-fsck@dev-x\\x2dy.service"])

    def test_node_clock_does_not_matter(self):
        m = derive(sample(), later(meta={"uptime": "1010.00", "now": "1900000000"}))
        self.assertEqual((m["dt"], m["cpu"]["pct"]), (10.0, 50.0))
        self.assertIsNone(derive(later(), sample())["dt"])      # uptime running backwards


class ScriptTest(unittest.TestCase):
    def run_script(self, argv, **kw):
        with open(SCRIPT) as f:
            return remote.run_argv(argv, input=f.read(), timeout=15, **kw)

    def test_real_output_in_available_shells(self):
        shells = [["sh", "-s"]] + [s for s in (["dash", "-s"], ["busybox", "sh", "-s"]) if shutil.which(s[0])]
        for argv in shells:
            rc, out, err = self.run_script(argv)
            self.assertEqual((rc, err), (0, ""))
            raw = parser.parse(out)
            self.assertEqual(raw["ncpu"], len([k for k in raw["cpu"] if k != "cpu"]))
            self.assertTrue(raw["boot_id"] and raw["uptime"] and raw["meminfo"]["MemTotal"])
            self.assertIn(os.getpid(), [k[0] for k in raw["procs"]])

    def test_process_name_with_spaces_and_parentheses(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        exe = os.path.join(tmp, "a) R (b c")
        shutil.copy(shutil.which("sleep"), exe)
        child = subprocess.Popen([exe, "30"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(0.2)
        procs = parser.parse(self.run_script(["sh", "-s"])[1])["procs"]
        mine = [p for p in procs.values() if p["pid"] == child.pid]
        self.assertEqual([(p["comm"], p["state"]) for p in mine], [("a) R (b c", "S")])

    def test_newline_in_a_process_name_cannot_forge_a_row(self):
        code = ("import ctypes, sys, time; ctypes.CDLL(None).prctl(15, b'a) R\\n1 (EVIL', 0, 0, 0);"
                " print('x'); sys.stdout.flush(); time.sleep(30)")
        child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        procs = parser.parse(self.run_script(["sh", "-s"])[1])["procs"].values()
        self.assertEqual([(p["pid"], p["comm"]) for p in procs if "EVIL" in p["comm"]], [(child.pid, "a) R?1 (EVIL")])
        self.assertEqual(len([p for p in procs if p["pid"] == 1]), 1)

    def test_mount_table(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        fuse = "".join("evil%d /home/u/%d fuse.sshfs rw 0 0\n" % (i, i) for i in range(500))
        with open(os.path.join(tmp, "mounts"), "w") as f:
            f.write(fuse + "/dev/sda1 / xfs rw 0 0\n/dev/sda1 /var/bind/x xfs rw 0 0\n"
                    "/dev/sdb1 /data\\040dir ext4 rw 0 0\n"
                    "/dev/sdb1 /t fuse.sshfs rw 0 0\n/dev/sdc1 /u fuse.evil rw 0 0\n"        # posing as a disk
                    "nas:/home /home nfs4 rw 0 0\nnas:/home /h fuse.sshfs rw 0 0\n"
                    "a\\040ext4\\0401 /v fuse.sshfs rw 0 0\ntmpfs /run tmpfs rw 0 0\n"
                    "/dev/sdd1 /new\\012@@proc xfs rw 0 0\nx\\012@@end /w nfs4 rw 0 0\n")
        with open(SCRIPT) as f:
            text = f.read().replace("/proc/mounts", tmp + "/mounts")
        rest = text.replace("main </dev/null", "mounts local; echo ==; mounts net")
        local, _, net = remote.run_argv(["sh", "-s"], input=rest)[1].partition("==\n")
        self.assertEqual(local.splitlines(), ["/", "/data dir"])
        net = net.splitlines()
        self.assertEqual((net[0], len(net)), ("/home", 64))
        self.assertNotIn("/v", net)

    def test_hung_commands_do_not_hang_the_script(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        for name in ("nvidia-smi", "systemctl", "df"):
            path = os.path.join(tmp, name)
            with open(path, "w") as f:
                f.write("#!/bin/sh\ntrap '' TERM\nsleep 20\n")
            os.chmod(path, 0o755)
        with open(SCRIPT) as f:
            text = f.read().replace("PATH=/usr/bin", "PATH=%s:/usr/bin" % tmp)
        t = time.monotonic()
        rc, out, _ = remote.run_argv(["sh", "-s"], input=text, timeout=15)
        self.assertLess(time.monotonic() - t, 7.5)
        self.assertEqual(rc, 0)
        self.assertTrue(parser.parse(out)["procs"])


class RemoteTest(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config()
        self.node = config.Node("n01", address="192.0.2.11", ssh_port=2222)

    def test_argv(self):
        argv = remote.ssh_argv(self.cfg, self.node)
        self.assertEqual(argv[-2:], ["--", "192.0.2.11"])
        for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes", "CheckHostIP=no", "ControlMaster=auto",
                    "UserKnownHostsFile=/var/lib/srvmon/.ssh/known_hosts"):
            self.assertIn(opt, argv)
        self.assertIn("/var/lib/srvmon/.ssh/id_ed25519", argv)

    def test_control_path_fits_a_unix_socket(self):
        self.cfg.data_dir = "/x" * 20
        self.assertLess(len(remote.control_path(self.cfg, self.node)) + 18, 105)
        self.cfg.data_dir = "/x" * 50
        self.assertIsNone(remote.control_path(self.cfg, self.node))
        self.assertIn("ControlPath=none", remote.ssh_argv(self.cfg, self.node))

    def test_remote_command_quoting(self):
        with mock.patch.object(remote, "run_argv", return_value=(0, "", "")) as run:
            remote.run(self.cfg, self.node, ["echo", "a b;c"])
            self.assertEqual(run.call_args[0][0][-1], "echo 'a b;c'")
            remote.run(self.cfg, self.node, "sh -s")
            self.assertEqual(run.call_args[0][0][-1], "sh -s")

    def test_refuses_the_main_node(self):
        with self.assertRaises(ValueError):
            remote.run(self.cfg, config.Node("m", role="main"), "true")

    def test_run_argv_basics(self):
        self.assertEqual(remote.run_argv(["sh", "-c", "cat; echo e >&2; exit 3"], input="hi"), (3, "hi", "e\n"))
        self.assertEqual(remote.run_argv(["/no/such/file"])[0], 127)
        self.assertEqual(remote.run_argv(["true"], input="x" * 1000000)[0], 0)
        big = "y" * 3000000
        self.assertEqual(remote.run_argv(["cat"], input=big)[1], big)

    def test_timeout_kills_the_whole_group(self):
        t = time.monotonic()
        rc, out, err = remote.run_argv(["sh", "-c", "sleep 60 & echo $!; wait"], timeout=0.5)
        self.assertEqual(rc, remote.TIMED_OUT)
        self.assertLess(time.monotonic() - t, 3)
        for _ in range(50):
            try:
                with open("/proc/%d/stat" % int(out)) as f:
                    if f.read().rpartition(")")[2].split()[0] == "Z":
                        return
            except OSError:
                return
            time.sleep(0.05)
        self.fail("grandchild survived")

    def test_background_process_holding_stderr_does_not_block(self):
        t = time.monotonic()
        self.assertEqual(remote.run_argv(["sh", "-c", "sleep 5 >/dev/null & echo ok"], timeout=4)[:2], (0, "ok\n"))
        self.assertLess(time.monotonic() - t, 2)

    def test_output_limit(self):
        with mock.patch.object(remote, "MAX_OUTPUT", 100000):
            rc, out, err = remote.run_argv(["sh", "-c", "yes"], timeout=10)
        self.assertEqual((rc, out, err), (1, "", "too much output"))

    def test_stderr_limit(self):
        t = time.monotonic()
        for command in ("yes >&2", "exec >&-; yes >&2"):        # with stdout open and closed
            rc, out, err = remote.run_argv(["sh", "-c", command], timeout=3)
            self.assertEqual((rc, err), (1, "too much output"))
        self.assertLess(time.monotonic() - t, 2)

    def test_explain(self):
        self.assertIn("refused", remote.explain(255, "u@h: Permission denied (publickey)."))
        self.assertIn("timeout", remote.explain(124, "timed out after 8 s"))
        self.assertEqual(remote.explain(3, "a\nodd\n"), "Command failed (exit 3): odd")


class FakeHistory(object):
    def __init__(self):
        self.rows = []

    def add(self, t, name, metrics):
        self.rows.append((name, metrics is not None))

    def add_fs(self, t, name, filesystems):
        return False

    def forecasts(self, name, now=None):
        return {}


class CollectorTest(unittest.TestCase):
    """Nodes are faked by replacing remote.run / remote.run_argv."""

    def make(self, behaviours, interval=0.2, **kw):
        cfg = config.Config()
        cfg.interval = interval
        for k, v in kw.items():
            setattr(cfg, k, v)
        cfg.nodes = [config.Node("main1", role="main")] + [config.Node(n) for n in sorted(behaviours)]
        self.calls, self.active, self.overlap = [], set(), []
        self.smart_calls, self.smart_answer = [], (90, "", "")
        lock = threading.Lock()
        started = time.monotonic()

        def run(cfg_, node, cmd, input=None, timeout=15, cancel=None):
            if cmd == collector.SMART_COMMAND:
                self.smart_calls.append(node.name)
                return self.smart_answer
            with lock:
                if node.name in self.active:
                    self.overlap.append(node.name)
                self.active.add(node.name)
                self.calls.append((node.name, time.monotonic() - started))
            try:
                return behaviours[node.name]()
            finally:
                with lock:
                    self.active.discard(node.name)

        for target, name, value in ((remote, "run", run),
                                    (remote, "run_argv", lambda *a, **k: (0, sample(), "")),
                                    (collector.jobs, "list_jobs",
                                     lambda c: {"scheduler": None, "jobs": [], "error": None})):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.history = FakeHistory()
        c = collector.Collector(cfg, self.history)
        self.addCleanup(c.stop)
        return c

    def wait(self, condition, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.02)
        self.fail("condition not reached")

    @staticmethod
    def ok():
        return 0, sample(), ""

    def count(self, name):
        return len([1 for n, _ in self.calls if n == name])

    def test_unknown_then_up_in_config_order(self):
        c = self.make({"n01": self.ok})
        self.assertEqual([n["state"] for n in c.snapshot()], ["unknown", "unknown"])
        self.assertIsNone(c.snapshot()[0]["cpu"]["pct"])
        c.start()
        self.wait(lambda: all(n["state"] == "up" for n in c.snapshot()))
        node = c.snapshot()[1]
        self.assertEqual([n["name"] for n in c.snapshot()], ["main1", "n01"])
        self.assertEqual((node["mem"]["pct"], node["power"]["status"], node["jobs"], node["error"]),
                         (60.0, "on", None, None))
        self.assertEqual(c.processes("n01")[0]["comm"], "init")
        self.assertEqual(c.processes("nope"), [])
        self.assertFalse(c.refresh("nope"))
        self.assertNotIn("user_cpu", node)

    def test_three_failures_then_down_then_back(self):
        alive = [True]
        c = self.make({"n01": lambda: self.ok() if alive[0] else (255, "", "connect: Connection refused")})
        c.start()
        state = lambda: c.snapshot()[1]
        self.wait(lambda: state()["state"] == "up")
        alive[0] = False
        before = self.count("n01")
        self.wait(lambda: state()["state"] == "down")
        self.assertGreaterEqual(self.count("n01") - before, 3)
        node = state()
        self.assertIsNone(node["mem"]["pct"])
        self.assertIsNone(node["system"]["uptime"])
        self.assertEqual(node["system"]["os"], "Test Linux")
        self.assertIn("SSH is not running", node["error"])
        self.assertEqual(node["alerts"][0]["level"], "crit")
        self.assertNotEqual(node["power"]["status"], "off")
        self.assertIsNotNone(node["last_seen"])
        self.assertEqual(c.processes("n01"), [])
        self.assertIn(("n01", False), self.history.rows)
        alive[0] = True
        self.wait(lambda: state()["state"] == "up")

    def test_slow_nodes_neither_overlap_nor_delay_others(self):
        def slow():
            time.sleep(0.7)
            return 124, "", "timed out"
        nodes = {"s%02d" % i: slow for i in range(6)}
        nodes["ok1"] = self.ok
        c = self.make(nodes, workers=4)
        c.start()
        time.sleep(2.6)
        times = [t for n, t in self.calls if n == "ok1"]
        tail = [b - a for a, b in zip(times, times[1:]) if a > 1.5]
        self.assertEqual(self.overlap, [])
        self.assertTrue(tail and max(tail) < 0.45, tail)

    def test_one_poll_per_interval_and_refresh(self):
        c = self.make({"n01": self.ok}, interval=1)
        c.start()
        time.sleep(0.5)
        self.assertEqual(self.count("n01"), 1)
        c.refresh("n01")
        self.wait(lambda: self.count("n01") == 2, 0.4)
        time.sleep(0.3)
        self.assertEqual(self.count("n01"), 2)

    def test_garbage_and_crashes_do_not_kill_polling(self):
        def crash():
            raise RuntimeError("boom")
        c = self.make({"n01": lambda: (0, "@@meta\nhost=x\n", ""), "n02": crash})
        with mock.patch.object(collector, "_log"):
            c.start()
            self.wait(lambda: [n["state"] for n in c.snapshot()][1:] == ["down", "down"])
        self.assertIn("incomplete", c.snapshot()[1]["error"])
        self.assertIn("could not be processed", c.snapshot()[2]["error"])

    def test_one_poisoned_node_does_not_hurt_the_others(self):
        c = self.make({"n01": self.ok, "n02": self.ok, "n03": self.ok})
        real = parser.derive

        def derive_(prev, cur):
            m = real(prev, cur)
            if threading.current_thread().poisoned == "n01":
                m["cpu"]["pct"] = float("inf")
                m["processes"][0]["cpu"] = float("nan")
            elif threading.current_thread().poisoned == "n02":
                raise OverflowError("boom")
            return m
        sample_ = c._sample

        def note(node):
            threading.current_thread().poisoned = node.name
            return sample_(node)
        c._sample = note
        with mock.patch.object(parser, "derive", derive_), mock.patch.object(collector, "_log"):
            c.start()
            self.wait(lambda: [n["state"] for n in c.snapshot()] == ["up", "up", "down", "up"])
            json.dumps([c.snapshot(), c.processes("n01")], allow_nan=False)
        self.assertIsNone(c.snapshot()[1]["cpu"]["pct"])
        self.assertIn("could not be processed", c.snapshot()[2]["error"])
        self.assertIn(("n02", False), self.history.rows)

    def test_snapshot_survives_unusable_state(self):
        c = self.make({"n01": self.ok, "n02": self.ok})
        c.start()
        self.wait(lambda: all(n["state"] == "up" for n in c.snapshot()))
        c.stop()
        c._states["n01"].metrics["mem"]["pct"] = float("inf")
        c._states["n02"].metrics["fs"] = [{"pct": "x"}]
        with mock.patch.object(collector, "_log"):
            main, n1, n2 = c.snapshot()
        json.dumps([main, n1, n2], allow_nan=False)
        self.assertEqual((main["state"], n1["state"], n2["state"]), ("up", "up", "unknown"))
        self.assertIsNone(n1["mem"]["pct"])
        self.assertIn("could not be used", n2["error"])

    def test_cut_process_list_is_announced(self):
        big = sample(proc="total 70000\n1 0 root 10 1 1 S p")
        c = self.make({"n01": lambda: (0, big, "")})
        c.start()
        self.wait(lambda: c.snapshot()[1]["state"] == "up")
        self.assertEqual(c.snapshot()[1]["alerts"], [{"level": "warn", "key": "procs_cut", "text": "Process list cut: 1 of 70000 shown"}])

    def test_alert_thresholds(self):
        c = self.make({})
        node = c.snapshot()[0]
        self.assertEqual(node["alerts"], [])
        node.update(cpu={"pct": 99.0}, mem={"pct": 94.9}, temp=85, gpus=[{"index": 0, "temp": None}],
                    fs=[{"mount": "/a%d", "pct": 85.0}, {"mount": "/b", "pct": 96.0}, {"mount": "/c", "pct": None}],
                    raid=[{"name": "md0", "state": "rebuilding"}])
        found = [(a["level"], a["text"]) for a in collector.alerts(c.cfg, node)]
        self.assertEqual(found, [("crit", "Disk /b 96% full"), ("warn", "CPU use 99%"), ("warn", "Temperature 85 C"),
                                 ("warn", "Disk /a%d 85% full"), ("warn", "RAID md0 is rebuilding")])

    def test_alert_keys_and_limits_of_one_node(self):
        c = self.make({})
        node = dict(c.snapshot()[0], cpu={"pct": 80.0}, fs=[
            {"mount": "/a", "pct": 70.0, "full_in_days": 3.4}, {"mount": "/b", "pct": 50.0, "full_in_days": 30}],
            disks=[{"name": "sda", "health": "failing"}, {"name": "sdb", "health": "warn"}, {"name": "sdc", "health": "ok"}])
        conf = config.Node("x")
        conf.warn_cpu, conf.warn_disk, conf.crit_disk = 75, 50, 60
        self.assertEqual([(a["level"], a["key"]) for a in collector.alerts(c.cfg, node, conf)],
                         [("crit", "disk:/a"), ("crit", "smart:sda"), ("warn", "cpu"), ("warn", "disk_forecast:/a"),
                          ("warn", "disk:/b"), ("warn", "smart:sdb")])
        self.assertEqual(len(collector.alerts(c.cfg, node, config.Node("y"))), 3)

    def test_rounds_drive_events(self):
        rounds = []

        class FakeEvents(object):
            def update(self, nodes, checks, now):
                rounds.append(([n["name"] for n in nodes], checks, time.monotonic()))
                if len(rounds) == 2:
                    raise RuntimeError("boom")

            def maintenance(self):
                return {"n01": {"until": 1, "user": "amy", "reason": "x"}}

        def slow():
            time.sleep(1.5)
            return 124, "", "timed out"
        c = self.make({"n01": self.ok, "n02": slow})
        checks_ = mock.Mock()
        checks_.snapshot.return_value = ["c"]
        c.attach(FakeEvents(), checks_)
        self.assertIsNone(c.last_round())
        with mock.patch.object(collector, "_log"):
            c.start()
            self.wait(lambda: len(rounds) >= 5, 3)      # does not wait for n02, and survives the error
        self.assertEqual(rounds[0][:2], (["main1", "n01", "n02"], ["c"]))
        self.assertGreater(rounds[4][2] - rounds[0][2], 0.5)
        self.assertLess(abs(time.time() - c.last_round()), 0.6)
        self.assertEqual([n["maintenance"] and n["maintenance"]["user"] for n in c.snapshot()], [None, "amy", None])

    def test_no_round_without_polls(self):
        c = self.make({"n01": self.ok})
        with mock.patch.object(c, "_sample", lambda node: time.sleep(1) or (None, "x")):
            c.start()
            time.sleep(0.7)
            self.assertIsNone(c.last_round())

    def test_reload(self):
        c = self.make({"n01": self.ok, "n02": self.ok, "n03": self.ok})
        c.start()
        self.wait(lambda: all(n["state"] == "up" for n in c.snapshot()))
        new = config.Config()
        new.interval, new.workers, new.retention_days = 0.2, 3, 7
        kept, moved = config.Node("n01", label="new label"), config.Node("n02", address="192.0.2.9")
        kept.warn_mem = 10
        new.nodes = [config.Node("main1", role="main"), kept, moved, config.Node("n04")]
        self.calls[:] = []
        good, real = self.ok, remote.run
        with mock.patch.object(remote, "run", lambda cfg, node, *a, **k: good() if node.name == "n04" else real(cfg, node, *a, **k)):
            c.reload(new)
            nodes = c.snapshot()
            self.assertEqual([(n["name"], n["state"]) for n in nodes],
                             [("main1", "up"), ("n01", "up"), ("n02", "unknown"), ("n04", "unknown")])
            self.assertEqual((nodes[1]["label"], nodes[1]["alerts"][0]["key"]), ("new label", "mem"))
            self.assertFalse(c.refresh("n03"))
            self.wait(lambda: all(n["state"] == "up" for n in c.snapshot()))
            self.history.rows[:] = []
            time.sleep(0.5)
        self.assertNotIn("n03", [n for n, _ in self.history.rows])
        self.assertEqual(self.history.retention, 7 * 86400)

    def test_smart_of_sub_nodes(self):
        c = self.make({"n01": self.ok})
        c.start()
        self.wait(lambda: self.smart_calls)
        time.sleep(0.6)
        self.assertEqual(self.smart_calls, ["n01"])                 # an old node is not asked again soon
        self.assertIsNone(c.snapshot()[1]["disks"])
        self.assertGreater(c._states["n01"].smart_due - time.monotonic(), 6 * 86400)
        self.smart_answer = (0, SMART, "")
        c._states["n01"].smart_due = 0
        self.wait(lambda: c.snapshot()[1]["disks"])
        self.assertIn("smart:sdc", [a["key"] for a in c.snapshot()[1]["alerts"]])
        self.smart_answer = (0, "@@disk sdc\nDevice is in STANDBY mode\nDevice Model: Example HDD\n@@end\n", "")
        c._states["n01"].smart_due = 0
        self.wait(lambda: len(c.snapshot()[1]["disks"]) == 1)
        self.assertEqual(c.snapshot()[1]["disks"][0]["health"], "failing")      # asleep is not healthy
        for text in (SMART.replace("FAILED!", "PASSED"), "@@disk sdc\n@@disk sda\nTemperature: 30 C\n@@end\n"):
            self.smart_answer = (0, text, "")                       # healthy, then no answer
            before = c._states["n01"].disks_time
            c._states["n01"].smart_due = 0
            self.wait(lambda: c._states["n01"].disks_time != before)
        health = lambda: [d["health"] for d in c.snapshot()[1]["disks"] if d["name"] == "sdc"]
        self.assertEqual(health(), ["ok"])
        c._states["n01"].disk_times["sdc"] -= 25 * 3600             # good news expires
        before = c._states["n01"].disks_time
        c._states["n01"].smart_due = 0
        self.wait(lambda: c._states["n01"].disks_time != before)
        self.assertEqual(health(), ["unknown"])
        c._states["n01"].disks_time -= 25 * 3600
        self.assertIsNone(c.snapshot()[1]["disks"])

    def test_disks_not_reached_in_time_are_not_gone(self):
        self.assertFalse(parser.parse_smart(SMART).cut)
        cut = parser.parse_smart("@@disk sda\nDevice Model: x\n@@cut\n@@end\n")
        self.assertEqual(([d["name"] for d in cut], cut.cut), (["sda"], True))
        self.assertFalse(parser.parse_smart("@@disk sda\nDevice Model: x\n @@cut\n@@end\n").cut)    # smartctl's own text
        self.assertIsNone(parser.parse_smart("@@cut\n@@end\n"))
        many = parser.parse_smart("".join("@@disk d%d\nProduct: x\n" % i for i in range(200)) + "@@end\n")
        self.assertTrue(many.cut)
        c = self.make({"n01": self.ok})
        self.smart_answer = (0, SMART, "")
        c.start()
        self.wait(lambda: c.snapshot()[1]["disks"])
        self.assertIs(c.snapshot()[1]["disks_cut"], False)
        before = {d["name"]: d["health"] for d in c.snapshot()[1]["disks"]}
        self.assertEqual(before["sdc"], "failing")
        for _ in range(2):
            self.smart_answer = (0, "@@disk sda\nDevice Model: Example SSD 1\nSMART overall-health self-assessment test"
                                    " result: PASSED\n@@cut\n@@end\n", "")
            stamp = c._states["n01"].disks_time
            c._states["n01"].smart_due = 0
            self.wait(lambda: c._states["n01"].disks_time != stamp)
            n = c.snapshot()[1]
            self.assertEqual(({d["name"]: d["health"] for d in n["disks"]}, n["disks_cut"]), (before, True))
            self.assertIn("smart:sdc", [a["key"] for a in n["alerts"]])
        self.smart_answer = (0, self.smart_answer[1].replace("@@cut\n", ""), "")      # complete, and it is not there
        c._states["n01"].smart_due = 0
        self.wait(lambda: len(c.snapshot()[1]["disks"]) == 1)
        self.assertIs(c.snapshot()[1]["disks_cut"], False)

    def test_smart_failures_are_retried_within_the_hour(self):
        c = self.make({"n01": self.ok})
        for answer, wait in (((1, "", "sudo: unable to resolve host n01"), 3600), ((137, "", ""), 3600), ((255, "", "x"), 3600),
                             ((124, "", "timed out"), 3600), ((0, "@@disk sda\nDevice Model: x\n", ""), 3600),
                             ((2, "", "srvmon: unknown action"), 3600), ((90, "", ""), 7 * 86400),
                             ((1, "", "sudo: a password is required"), 7 * 86400),
                             ((1, "", "Sorry, user x is not allowed to execute y as root on n01."), 7 * 86400)):
            self.smart_answer = answer
            self.assertEqual(c._smart_remote(c.cfg.nodes[1]), (None, wait), answer)

    def test_stop_ends_long_commands_at_once(self):
        c = self.make({"n01": self.ok})
        started = threading.Event()
        pids = []

        def run(cfg_, node, cmd, input=None, timeout=15, cancel=None):
            started.set()
            return REAL_RUN_ARGV(["sh", "-c", "echo $$ > %s; sleep 60 & wait" % path], timeout=180, cancel=cancel)
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        path = os.path.join(folder, "pid")
        with mock.patch.object(remote, "run", run):
            c.start()
            self.assertTrue(started.wait(3))
            self.wait(lambda: os.path.exists(path) and os.path.getsize(path))
            with open(path) as f:
                pid = int(f.read())
            rows = len(self.history.rows)
            t = time.monotonic()
            c.stop()
        self.assertLess(time.monotonic() - t, 2)
        self.assertRaises(OSError, os.kill, pid, 0)
        self.assertNotIn(("n01", False), self.history.rows[rows:])      # cut off is not failed

    def test_stop_does_not_wait_for_what_cannot_be_ended(self):
        c = self.make({"n01": lambda: time.sleep(30) or self.ok()})
        with mock.patch.object(collector, "STOP_SECONDS", 0.5):
            c.start()
            time.sleep(0.2)
            t = time.monotonic()
            c.stop()
        self.assertLess(time.monotonic() - t, 1.5)

    def test_task_never_waits_behind_a_stuck_one(self):
        for _ in range(300):
            stuck, ran = threading.Event(), threading.Event()
            w = remote.Workers(2)
            w.submit(stuck.wait, 20)
            w.submit(ran.set)
            ok = ran.wait(5)
            stuck.set()
            w.close()
            self.assertTrue(ok and w.join(time.monotonic() + 5))

    def test_process_can_exit_with_a_stuck_worker(self):
        code = ("import sys, time; sys.path.insert(0, %r); from srvmon import remote; w = remote.Workers(2);"
                " w.submit(time.sleep, 30); w.submit(print, 'x'); time.sleep(0.3); w.close(); print(w.join(time.monotonic()))" % ROOT)
        t = time.monotonic()
        self.assertEqual(subprocess.check_output([sys.executable, "-c", code]), b"x\nFalse\n")
        self.assertLess(time.monotonic() - t, 5)

    def test_smart_command_spares_old_nodes(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        action, sudo = os.path.join(tmp, "action"), os.path.join(tmp, "sudo")
        with open(sudo, "w") as f:
            f.write("#!/bin/sh\necho called \"$@\"\n")
        os.chmod(sudo, 0o755)
        command = collector.SMART_COMMAND.replace("/usr/local/sbin/srvmon-node-action", action)
        env = dict(os.environ, PATH=tmp + ":" + os.environ["PATH"])
        run = lambda: remote.run_argv(["sh", "-c", command], env=env)
        self.assertEqual(run()[:2], (90, ""))
        with open(action, "w") as f:
            f.write("# no smart here\ncase $1 in\n    kill)\n")
        self.assertEqual(run()[:2], (90, ""))
        shutil.copy(os.path.join(ROOT, "deploy", "srvmon-node-action"), action)
        self.assertEqual(run()[:2], (0, "called -n %s smart\n" % action))

    def test_smart_of_the_main_node(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "smart.txt")
        state = collector._NodeState(config.Node("m", role="main"))
        read = lambda: collector.Collector._smart_local(state)[0]
        with mock.patch.object(collector, "SMART_FILE", path):
            self.assertIsNone(read())
            with open(path, "w") as f:
                f.write(SMART)
            self.assertEqual(len(read()), 8)
            self.assertIsNone(read())                               # unchanged: not parsed again
            old = time.time() - 2 * 86400
            os.utime(path, (old, old))
            self.assertIsNone(read())
            os.unlink(path)
            os.mkfifo(path)
            self.assertIsNone(read())                               # does not hang

    def test_bmc_status_of_a_silent_node(self):
        c = self.make({"n01": lambda: (255, "", "No route to host")})
        c.cfg.nodes[1].bmc_address = "192.0.2.111"
        from srvmon import power
        with mock.patch.object(power, "status", return_value=("off", "")) as status:
            c.start()
            self.wait(lambda: c.snapshot()[1]["power"]["status"] == "off")
            time.sleep(0.5)
            self.assertEqual(status.call_count, 1)


class SmartNamesTwice(unittest.TestCase):
    ROWS = ("@@disk sda\nSMART overall-health self-assessment test result: PASSED\n"
            "194 Temperature_Celsius     0x0002   069   069   000    Old_age   Always       -       28 (Min/Max 20/36)\n"
            "231 Temperature_Celsius     0x0032   100   100   000    Old_age   Always       %s       0\n@@end\n")

    def test_first_value_wins(self):
        self.assertEqual([(d["temp"], d["health"]) for d in parser.parse_smart(self.ROWS % "-")], [(28, "ok")])

    def test_failure_in_the_second_row_counts(self):
        self.assertEqual(parser.parse_smart(self.ROWS % "FAILING_NOW")[0]["health"], "failing")


class SystemAccounts(unittest.TestCase):
    def test_people_and_services_are_told_apart_by_uid(self):
        lines = ["1 0 root 5 1 1 S init", "2 979 websvc 5 1 1 S app", "3 1000 alice 5 1 1 S job",
                 "4 65534 nobody 5 1 1 S x", "5 7474 7474 5 1 1 S db"]
        procs, _ = parser._parse_proc(lines)
        self.assertEqual([p["system"] for p in procs.values()], [True, True, False, True, True])


if __name__ == "__main__":
    unittest.main()
