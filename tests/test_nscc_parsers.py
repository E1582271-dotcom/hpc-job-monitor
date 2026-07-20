"""Unit tests for NSCC SLURM parser functions."""
import sys
import unittest
from pathlib import Path

# Add backend to path so we can import directly
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from nscc_monitor import (
    _parse_gres_gpu_count,
    _slurm_time_to_sec,
    parse_mybalance,
    parse_sinfo,
    parse_squeue,
)


class TestSlurmTimeToSec(unittest.TestCase):
    def test_hmmss(self):
        self.assertEqual(_slurm_time_to_sec("1:23:45"), 5025)

    def test_day_format(self):
        self.assertEqual(_slurm_time_to_sec("2-03:00:00"), 2 * 86400 + 3 * 3600)

    def test_mmss(self):
        self.assertEqual(_slurm_time_to_sec("59:00"), 3540)

    def test_unlimited(self):
        self.assertIsNone(_slurm_time_to_sec("UNLIMITED"))

    def test_empty(self):
        self.assertIsNone(_slurm_time_to_sec(""))


class TestParseGresGpuCount(unittest.TestCase):
    def test_squeue_format(self):
        self.assertEqual(_parse_gres_gpu_count("gres:gpu:2"), 2)

    def test_sinfo_a100_format(self):
        self.assertEqual(_parse_gres_gpu_count("gpu:a100:4"), 4)

    def test_null(self):
        self.assertEqual(_parse_gres_gpu_count("(null)"), 0)

    def test_empty(self):
        self.assertEqual(_parse_gres_gpu_count(""), 0)


class TestParseSqueue(unittest.TestCase):
    SAMPLE = (
        "12345678|train_mace|RUNNING|1:23:45|2-00:00:00|gpu|gn-a100-01|gres:gpu:2|1\n"
        "12345679|preprocess|PENDING|0:00:00|1-00:00:00|gpu|Resources|gres:gpu:1|1\n"
        "12345680|failed_job|FAILED|0:45:00|1-00:00:00|gpu|None|(null)|1\n"
    )

    def setUp(self):
        self.jobs = parse_squeue(self.SAMPLE)

    def test_count(self):
        self.assertEqual(len(self.jobs), 3)

    def test_running_job(self):
        j = self.jobs[0]
        self.assertEqual(j["id"], "12345678")
        self.assertEqual(j["name"], "train_mace")
        self.assertEqual(j["state_label"], "running")
        self.assertEqual(j["gpu_count"], 2)
        self.assertEqual(j["elapsed_seconds"], 5025)
        self.assertEqual(j["walltime_seconds"], 2 * 86400)

    def test_pending_job(self):
        j = self.jobs[1]
        self.assertEqual(j["state_label"], "queued")
        self.assertEqual(j["reason"], "Resources")

    def test_failed_job(self):
        j = self.jobs[2]
        self.assertEqual(j["state_label"], "attention")
        self.assertEqual(j["gpu_count"], 0)


class TestParseSinfo(unittest.TestCase):
    SAMPLE = (
        "gn-a100-01|allocated|gpu:a100:4|4/0/0/4\n"
        "gn-a100-02|idle|gpu:a100:4|0/4/0/4\n"
        "gn-a100-03|mixed|gpu:a100:4|2/2/0/4\n"
        "gn-a100-04|drain|gpu:a100:4|0/0/4/4\n"
        "login-01|idle|(null)|0/2/0/2\n"       # CPU-only node, no GPU gres
    )

    def test_counts(self):
        result = parse_sinfo(self.SAMPLE)
        self.assertEqual(result["gpu_nodes_online"], 3)   # alloc, idle, mixed
        self.assertEqual(result["gpu_nodes_offline"], 1)  # drain
        self.assertEqual(result["gpu_total"], 12)          # 3 × 4 GPUs online

    def test_gpu_used_from_jobs(self):
        fake_jobs = [
            {"state_label": "running", "gpu_count": 3},
            {"state_label": "queued",  "gpu_count": 2},
        ]
        result = parse_sinfo(self.SAMPLE, running_jobs=fake_jobs)
        self.assertEqual(result["gpu_used"], 3)
        self.assertEqual(result["gpu_free"], 9)


class TestParseMybalance(unittest.TestCase):
    def test_table_format(self):
        text = (
            "Project         | Allocation | Used    | Balance\n"
            "----------------+-----------+---------+--------\n"
            "demo_user        | 5000.00   | 342.50  | 4657.50\n"
        )
        result = parse_mybalance(text)
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["balance"], 4657.50)

    def test_balance_keyword(self):
        result = parse_mybalance("Balance: 1234.5 GPU-hours")
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["balance"], 1234.5)

    def test_unavailable(self):
        result = parse_mybalance("unavailable")
        self.assertFalse(result["available"])

    def test_empty(self):
        result = parse_mybalance("")
        self.assertFalse(result["available"])


if __name__ == "__main__":
    unittest.main()
