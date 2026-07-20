from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from vanda_monitor import (  # noqa: E402
    detect_profile,
    detect_stage,
    parse_ifconfig,
    parse_pbsnodes,
    parse_qstat,
    parse_qstat_f,
    parse_qstat_Q,
    summarize_queue_population,
)


class ParserTests(unittest.TestCase):
    def fixture(self, name: str) -> str:
        return (ROOT / "fixtures" / name).read_text(encoding="utf-8")

    def test_ifconfig_detects_wifi_and_utun(self) -> None:
        parsed = parse_ifconfig(self.fixture("ifconfig.txt"))
        self.assertTrue(parsed["wifi"]["active"])
        self.assertEqual(parsed["wifi"]["ip"], "192.0.2.137")
        self.assertTrue(parsed["vpn"]["adapter_hint"])
        self.assertIn("utun5", parsed["vpn"]["utun_interfaces"])

    def test_qstat_table(self) -> None:
        jobs = parse_qstat(self.fixture("qstat.txt"))
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["short_id"], "1215079")
        self.assertEqual(jobs[0]["name"], "p3_invdesign")
        self.assertEqual(jobs[0]["state_label"], "running")

    def test_qstat_f_variables(self) -> None:
        detail = parse_qstat_f(self.fixture("qstat_f_p3.txt"))
        self.assertEqual(detail["name"], "p3_invdesign")
        self.assertEqual(detail["variables"]["BATCH"], "16")
        self.assertEqual(detail["resource_list"]["walltime"], "04:00:00")
        self.assertTrue(detail["output_path"].endswith("p3_invdesign.o1215079"))

    def test_profile_and_stage_for_project3(self) -> None:
        job = parse_qstat(self.fixture("qstat.txt"))[0]
        detail = parse_qstat_f(self.fixture("qstat_f_p3.txt"))
        merged = {**job, **detail, "variables": detail["variables"]}
        merged["profile"] = detect_profile(merged)
        files = json.loads(self.fixture("files_p3.json"))
        stage = detect_stage(merged, self.fixture("pbs_p3.log"), files)
        self.assertEqual(merged["profile"]["kind"], "inverse design")
        self.assertIn(stage["label"], {"MACE screening", "Scoring candidates"})

    def test_stage_for_md_trajectory_growth(self) -> None:
        job = parse_qstat(self.fixture("qstat.txt"))[1]
        detail = parse_qstat_f(self.fixture("qstat_f_md.txt"))
        merged = {**job, **detail, "variables": detail["variables"]}
        merged["profile"] = detect_profile(merged)
        files = json.loads(self.fixture("files_md.json"))
        stage = detect_stage(merged, self.fixture("pbs_md.log"), files)
        self.assertEqual(merged["profile"]["kind"], "lead MD")
        self.assertEqual(stage["label"], "Trajectory growing")


    def test_parse_pbsnodes_gpu_stats(self) -> None:
        text = """\
gn-a40-036
     state = free
     resources_available.ngpus = 2
     resources_available.node_pool = gpu_node
     resources_assigned.ngpus = 0
gn-a40-008
     state = <various>
     resources_available.ngpus = 2
     resources_available.node_pool = gpu_node
     resources_assigned.ngpus = 2
gn-a40-091
     state = state-unknown,offline
     resources_available.ngpus = 2
     resources_available.node_pool = gpu_node
     resources_assigned.ngpus = 0
cn-001
     state = <various>
     resources_available.ngpus = 0
     resources_available.node_pool = cpu_node
     resources_assigned.ngpus = 0
"""
        result = parse_pbsnodes(text)
        self.assertEqual(result["gpu_total"], 4)   # 2 online nodes × 2 GPUs each
        self.assertEqual(result["gpu_used"], 2)
        self.assertEqual(result["gpu_free"], 2)
        self.assertEqual(result["gpu_nodes_online"], 2)
        self.assertEqual(result["gpu_nodes_offline"], 1)  # offline node

    def test_parse_qstat_Q_gpu_aggregation(self) -> None:
        text = """\
Queue              Max   Tot Ena Str   Que   Run   Hld   Wat   Trn   Ext Type
---------------- ----- ----- --- --- ----- ----- ----- ----- ----- ----- ----
batch_gpu            0    43 yes yes     4    38     1     0     0     0 Exe*
interactive_gpu      0     5 yes yes     0     5     0     0     0     0 Exe*
gpu                  0    18 yes yes    11     7     0     0     0     0 Exe*
batch_cpu            0   138 yes yes    44    82    10     0     0     0 Exe*
"""
        result = parse_qstat_Q(text)
        self.assertEqual(result["all_running"], 38 + 5 + 7 + 82)
        self.assertEqual(result["all_queued"], 4 + 0 + 11 + 44)
        self.assertEqual(result["gpu_running"], 38 + 5 + 7)   # 50
        self.assertEqual(result["gpu_queued"], 4 + 0 + 11)    # 15
        self.assertEqual(result["gpu_held"], 1 + 0 + 0)       # 1
        self.assertIn("batch_gpu", result["queues"])
        self.assertNotIn("batch_cpu", {k: v for k, v in result["queues"].items() if k == "batch_cpu_gpu"})

    def test_summarize_queue_population_counts_unique_users(self) -> None:
        text = """\
Job id            Name             User              Time Use S Queue
----------------  ---------------- ----------------  -------- - -----
100.stdct         gpu_a            alice             00:10:00 R batch_gpu
101.stdct         gpu_b            bob               00:00:00 Q batch_gpu
102.stdct         gpu_c            bob               00:00:00 Q gpu
103.stdct         cpu_a            carol             00:00:00 Q batch_cpu
104.stdct         gpu_d            dana              00:00:00 Q interactive_gpu
"""
        result = summarize_queue_population(parse_qstat(text))
        self.assertEqual(result["all_jobs_total"], 5)
        self.assertEqual(result["all_jobs_queued"], 4)
        self.assertEqual(result["all_queued_users"], 3)
        self.assertEqual(result["gpu_jobs_queued"], 3)
        self.assertEqual(result["gpu_queued_users"], 2)


if __name__ == "__main__":
    unittest.main()
