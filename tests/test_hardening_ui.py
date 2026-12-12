"""Executable M14-M16 frontend and L1/L7 offline regressions."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from open_dachs_manager.diagnosis_250h import build_250h_diagnosis
from open_dachs_manager.firmware import _run_decompressor

ROOT = Path(__file__).resolve().parents[1]


class HardeningUITests(unittest.TestCase):
    def test_node_chart_behaviors(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for executable UI regressions")
        result = subprocess.run(
            [node, str(ROOT / "tests/hardening_ui_behavior.cjs")],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS:", result.stdout)

    @staticmethod
    def samples():
        start = datetime(2026, 1, 1, tzinfo=UTC)
        return [
            {"recorded_at": (start + timedelta(minutes=15 * index)).isoformat(),
             "operating_seconds": 3600000 + 900 * index,
             "starts": 100 + index // 8, "coolant": 80, "power": 5,
             "power_target": 5}
            for index in range(81)
        ]

    def test_incomplete_backfill_preserves_observed_events_without_completeness_claim(self):
        samples = self.samples()
        events = [{"recorded_at": samples[5]["recorded_at"], "status": 10}]
        incomplete = build_250h_diagnosis(samples, status_events=events)
        complete = build_250h_diagnosis(samples, status_events=events, history_complete=True)
        self.assertFalse(incomplete["status_history_complete"])
        self.assertTrue(complete["status_history_complete"])
        for result in (incomplete, complete):
            self.assertEqual(result["intervals"][0]["protection_shutdowns"], 1)
            self.assertTrue(result["intervals"][0]["sufficient"])
        self.assertFalse(incomplete["intervals"][0]["protection_shutdowns_complete"])
        self.assertTrue(complete["intervals"][0]["protection_shutdowns_complete"])
        self.assertTrue(any(n["metric"] == "status_history" for n in incomplete["notices"]))
        self.assertFalse(any(n["metric"] == "status_history" for n in complete["notices"]))
        self.assertEqual(incomplete["action_count"], complete["action_count"])

    def test_status_gap_remains_incomplete_after_backfill(self):
        samples = self.samples()
        result = build_250h_diagnosis(
            samples, history_complete=True,
            status_events=[{"recorded_at": samples[4]["recorded_at"], "status": None}],
        )
        self.assertFalse(result["intervals"][0]["protection_shutdowns_complete"])
        self.assertEqual(result["intervals"][0]["protection_shutdowns"], 0)
        self.assertTrue(any(n["metric"] == "status_history" for n in result["notices"]))

    def test_insufficient_samples_keep_completion_metadata(self):
        self.assertFalse(build_250h_diagnosis([])["status_history_complete"])
        self.assertTrue(build_250h_diagnosis([], history_complete=True)["status_history_complete"])

    def test_missing_decompressor_pipe_is_reaped_and_rejected(self):
        process = Mock(stdout=None)
        process.poll.return_value = None
        with patch("open_dachs_manager.firmware.subprocess.Popen", return_value=process):
            with self.assertRaisesRegex(RuntimeError, "Ausgabe-Pipe"):
                _run_decompressor(b"offline fixture", 10)
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=0.25)

    def test_missing_pipe_check_survives_python_optimization(self):
        code = """
from unittest.mock import Mock, patch
from open_dachs_manager.firmware import _run_decompressor
process = Mock(stdout=None)
with patch('open_dachs_manager.firmware.subprocess.Popen', return_value=process):
    try:
        _run_decompressor(b'offline', 10)
    except RuntimeError as exc:
        if 'Ausgabe-Pipe' not in str(exc):
            raise
    else:
        raise RuntimeError('missing runtime check')
process.wait.assert_called_once()
"""
        result = subprocess.run(
            [sys.executable, "-O", "-c", code], cwd=ROOT,
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
