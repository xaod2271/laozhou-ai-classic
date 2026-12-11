import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

tool = Path(__file__).resolve().parents[1] / "deploy/pi/soak_report.py"
spec = importlib.util.spec_from_file_location("soak_report", tool)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


class SoakReportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / "soak.jsonl"

    def write(self, data, suffix=""):
        Path(str(self.log) + suffix).write_text("".join(json.dumps(r) + "\n" for r in data))

    @staticmethod
    def samples(n, start=200):
        return [{"boot_id": "new", "monotonic_s": start + i*60, "elapsed_s": i*60,
                 "ready": True, "memory_available_kib": 2000*1024, "throttle_flags": "throttled=0x0",
                 "backend_memory_bytes": 200 if i < 1000 else 220, "backend_memory_basis": "cgroup"}
                for i in range(n)]

    def test_rotated_full_series_preserves_unknowns(self):
        samples = self.samples(1441)
        self.write(samples[:800], ".1")
        self.write(samples[800:])
        result = report.summarise(self.log, "new")
        self.assertTrue(result["coverage_complete"])
        self.assertEqual(result["sampled_checks"], "sampled_readiness_memory_and_power_pass")
        self.assertEqual(result["backend_memory"]["median_growth_percent"], 10.0)
        self.assertIsNone(result["backend_memory"]["comparable_workload_verified"])
        self.assertIsNone(result["whole_device_pass"])
        self.assertEqual(result["gpu_busy_percent"]["observations"], 0)
        self.assertIsNone(result["kernel_oom_events"])

    def test_latest_same_boot_run_and_missing_values(self):
        old = {"boot_id": "old", "monotonic_s": 80, "elapsed_s": 10}
        recent = self.samples(2, start=100000)
        recent[0]["throttle_flags"] = None
        recent[1]["ready"] = None
        self.write([old, *self.samples(1441)], ".1")
        self.write(recent)
        result = report.summarise(self.log, "new")
        self.assertEqual((result["runs_found_on_boot"], result["samples"]), (2, 2))
        self.assertEqual(result["sampled_checks"], "insufficient_evidence")
        self.assertEqual(result["ready_count"], 1)
        self.assertFalse(result["coverage_complete"])
        self.assertIsNone(result["throttle"]["new_latched_mask"])

    def test_gap_and_real_failures_are_not_a_pass(self):
        samples = self.samples(1441)
        del samples[100]
        self.write(samples)
        result = report.summarise(self.log, "new")
        self.assertEqual(result["gaps_over_90s"], 1)
        self.assertFalse(result["coverage_complete"])
        samples[-1].update(ready=False, throttle_flags="throttled=0x10000")
        self.write(samples)
        result = report.summarise(self.log, "new")
        self.assertEqual(result["sampled_checks"], "issue_observed")
        self.assertEqual(result["throttle"]["new_latched_mask"], 0x10000)
        self.assertEqual(result["unready_count"], 1)

    def test_existing_latch_and_unscoped_error(self):
        samples = self.samples(1441)
        for r in samples:
            r["throttle_flags"] = "throttled=0x10000"
        self.write([{"sample_error": "OSError"}, *samples])
        result = report.summarise(self.log, "new")
        self.assertEqual(result["sampled_checks"], "insufficient_evidence")
        self.assertEqual(result["unattributed_or_invalid_rows_in_files"], 1)
        self.assertEqual(result["throttle"]["new_latched_mask"], 0)

    def test_endpoint_accounting_and_scope(self):
        service = {"nrestarts": 0, "invocation_id": "a", "active_state": "active"}
        before = {"boot_id":"new", "monotonic_s":220, "system_oom_kill":2,
                  "services":{"backend":service, "kiosk":service}}
        after = {"boot_id":"new", "monotonic_s":400, "system_oom_kill":3, "services":{
            "backend":{**service,"invocation_id":"b"}, "kiosk":{**service,"nrestarts":1}}}
        self.write(self.samples(4))
        result = report.summarise(self.log, "new", before, after)["endpoint_counter_checks"]
        self.assertEqual(result["system_oom_kill_delta"], 1)
        self.assertEqual(result["unmonitored_initial_s"], 20)
        self.assertEqual(result["unmonitored_final_s"], 0)
        self.assertEqual(result["endpoint_after_last_sample_s"], 20)
        self.assertEqual(result["services"]["backend"]["observation"], "invocation_changed_cause_unconfirmed")
        self.assertEqual(result["services"]["kiosk"]["observation"], "automatic_restart_observed")
        after["boot_id"] = "different"
        result = report.summarise(self.log, "new", before, after)["endpoint_counter_checks"]
        self.assertIsNone(result["system_oom_kill_delta"])

    def test_never_overwrite_monitoring_inputs_or_existing_baseline(self):
        self.log.write_text("existing-data")
        with self.assertRaises(ValueError):
            report.save({}, self.log, {self.log.resolve()})
        with self.assertRaises(FileExistsError):
            report.save({}, self.log, set(), create=True)
        self.assertEqual(self.log.read_text(), "existing-data")
