import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srvmon import config, jobs  # noqa: E402

SQUEUE = """M|101|amy|RUNNING|batch|64|1-02:03:04|n[01-02]|train | v2
M|102_[1-9]|bob|PENDING|gpu|8|0:00||array job

broken line
"""

TORQUE = """Job Id: 11.master
    Job_Name = long run
    Job_Owner = amy@master.example
    resources_used.walltime = 01:02:03
    job_state = R
    queue = batch
    exec_host = n01/0+n01/1+n01/2+n01/3+n02/0+n02/1+n02/2+
\tn02/3
    Resource_List.nodes = 2:ppn=4
    Variable_List = PBS_O_HOME=/home/amy,
\tjob_state = Q

Job Id: 12.master
    Job_Name = waiting
    Job_Owner = bob@master.example
    job_state = Q
    queue = batch
    Resource_List.nodes = 2:ppn=8+1:ppn=4

Job Id: 13.master
    Job_Name = finished
    Job_Owner = bob@master.example
    job_state = C
"""

PBSPRO = """Job Id: 21.pbs
    Job_Name = STDIN
    Job_Owner = amy@pbs
    resources_used.walltime = 00:10:00
    job_state = R
    queue = workq
    exec_host = n03/0*8+n04/1*8
    Resource_List.ncpus = 16
"""


class ParseTest(unittest.TestCase):
    def test_squeue(self):
        a, b = jobs.parse_squeue(SQUEUE, "M")
        self.assertEqual(a, {"id": "101", "user": "amy", "state": "RUNNING", "queue": "batch", "cores": 64,
                             "elapsed": "1-02:03:04", "nodes": "n[01-02]", "name": "train | v2"})
        self.assertEqual((b["id"], b["state"], b["nodes"]), ("102_[1-9]", "PENDING", ""))

    def test_torque(self):
        a, b = jobs.parse_qstat(TORQUE)
        self.assertEqual(a, {"id": "11.master", "name": "long run", "user": "amy", "state": "RUNNING",
                             "queue": "batch", "nodes": "n01,n02", "cores": 8, "elapsed": "01:02:03"})
        self.assertEqual((b["state"], b["cores"], b["nodes"], b["elapsed"]), ("PENDING", 20, "", ""))

    def test_pbs_pro(self):
        job, = jobs.parse_qstat(PBSPRO)
        self.assertEqual((job["nodes"], job["cores"]), ("n03,n04", 16))

    def test_exec_host_ranges(self):
        self.assertEqual(jobs._exec_host("n01/0-3,8+n02/0"), (["n01", "n02"], 6))

    def test_expand_hosts(self):
        self.assertEqual(jobs.expand_hosts("n[01-03,7],gpu1"), ["n01", "n02", "n03", "n7", "gpu1"])
        self.assertEqual(jobs.expand_hosts("r[1-2]n[09-10]"), ["r1n09", "r1n10", "r2n09", "r2n10"])
        self.assertEqual(jobs.expand_hosts(""), [])
        self.assertLess(len(jobs.expand_hosts("n[1-999999999]")), 2)

    def test_count_by_host(self):
        self.assertEqual(jobs.count_by_host(jobs.parse_squeue(SQUEUE, "M") + jobs.parse_qstat(TORQUE)),
                         {"n01": 2, "n02": 2})

    def test_newline_in_a_slurm_job_name_cannot_forge_a_row(self):
        rows = jobs.parse_squeue("M|5|amy|RUNNING|q|1|0:01|n01|evil\n6|root|RUNNING|q|1|0:01|n01|forged\n", "M")
        self.assertEqual([(j["id"], j["user"], j["name"]) for j in rows], [("5", "amy", "evil")])

    def test_multi_line_pbs_value_cannot_change_a_job(self):
        text = TORQUE.replace("    Variable_List = PBS", "    Variable_List = A=\n    Job_Owner = root@x\n"
                                                         "    job_state = H\nJob Id: 12.master trailing\nB=PBS")
        self.assertEqual([(j["id"], j["user"], j["state"]) for j in jobs.parse_qstat(text)],
                         [("11.master", "amy", "RUNNING"), ("12.master", "bob", "PENDING")])

    def test_hostile_sizes(self):
        start = time.monotonic()
        self.assertIsNone(jobs.parse_squeue("M|5|amy|RUNNING|q|%s|0:01|n01|x" % ("9" * 5000), "M")[0]["cores"])
        jobs.expand_hosts("[" * 100000)
        self.assertLessEqual(len(jobs.expand_hosts(",".join("n%d[1-60000]" % i for i in range(50)))), 65536)
        big = "Job Id: 1.m\n    job_state = R\n    Variable_List = A\n" + ("\t" + "x" * 70 + "\n") * 50000
        self.assertEqual(len(jobs.parse_qstat(big)), 1)
        self.assertLess(time.monotonic() - start, 3)


class ListTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        for patcher in (mock.patch.dict(jobs._cache, time=None, value=None),
                        mock.patch.object(jobs, "_path", lambda: self.dir)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cfg = config.Config()

    def tool(self, name, body):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\nPATH=/usr/bin:/bin\n" + body)
        os.chmod(path, 0o755)

    def test_no_scheduler_is_not_an_error(self):
        self.assertEqual(jobs.list_jobs(self.cfg), {"scheduler": None, "jobs": [], "error": None})

    def test_slurm_and_cache(self):
        self.tool("squeue", "echo x >> %s/calls\nm=${4%%%%|*}\nsed \"s/^M|/$m|/\" <<'E'\n%sE\n" % (self.dir, SQUEUE))
        for _ in range(3):
            result = jobs.list_jobs(self.cfg)
        self.assertEqual((result["scheduler"], len(result["jobs"]), result["error"]), ("slurm", 2, None))
        with open(os.path.join(self.dir, "calls")) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_pbs(self):
        self.tool("qstat", "[ \"$*\" = -f ] || exit 9\ncat <<'E'\n%sE\n" % TORQUE)
        result = jobs.list_jobs(self.cfg)
        self.assertEqual((result["scheduler"], len(result["jobs"]), result["error"]), ("pbs", 2, None))

    def test_failure_is_reported(self):
        self.tool("squeue", "echo 'cannot contact controller' >&2\nexit 1\n")
        result = jobs.list_jobs(self.cfg)
        self.assertEqual((result["scheduler"], result["jobs"]), ("slurm", []))
        self.assertIn("cannot contact controller", result["error"])

    def test_foreign_qstat(self):
        self.tool("qstat", "echo 'queuename qtype resv/used/tot.'\n")
        self.assertIn("not understood", jobs.list_jobs(self.cfg)["error"])


if __name__ == "__main__":
    unittest.main()
