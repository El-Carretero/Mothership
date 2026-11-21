"""Offline checks for the persistent sequence and verified unfired recovery."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from integrated import sequence
from temporal_v162 import run_scan


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def unfired_report():
    return {
        "status": "failed",
        "error": "camera lost a frame before the burst",
        "finished": "recorded",
        "errors": ["nomarski: frame 14 status Incomplete"],
        "camera_health": {"errors": ["nomarski: frame 14 status Incomplete"]},
        "raw_storage": {"finalized": True},
        "dg_last_trigger": {"stage": "camera_start", "status": "sent"},
        "valve_start": None,
        "finite_burst_may_continue_after_failure": False,
        "dg_disarmed_before_any_valve_trigger": True,
    }


def shutdown_receipt():
    return {
        "phase": "finished",
        "stop_confirmed_both": True,
        "engine_closed": True,
        "stop_error": None,
        "shutdown_error": "",
    }


class SafeResumeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cond = self.root / "condition"
        self.archive = self.root / "archive"
        self.plan = run_scan.make_plan(cycles=2, trials=20, step_ms=1, reference_seconds=30)
        self.plan.update(automatic_capture_retry=True, expected_frames_per_camera=1)
        self.started = []

    def save_complete(self, path, trials, offset):
        size = 2 * run_scan.PACKED_FRAME_BYTES
        (path / run_scan.PACKED_FILE).parent.mkdir(parents=True)
        with (path / run_scan.PACKED_FILE).open("wb") as output:
            output.truncate(size)
        (path / run_scan.FRAME_LEDGER).write_text("\n".join((
            json.dumps({"role": "mach_zehnder"}),
            json.dumps({"role": "nomarski"}),
        )), encoding="utf-8")
        report = {
            "status": "complete", "errors": [],
            "saved": dict.fromkeys(run_scan.capture.IDS, 1),
            "plan": {"valve_burst_count": trials, "probe_delay_ms": offset},
            "valve_start": {"stage": "valves", "status": "sent", "trigger_count": 1,
                            "configured_valve_pulses": trials},
            "valve_completion": {"idle": True, "insr": 8},
            "raw_storage": {"format": "Mono12Packed", "size_bytes": size, "finalized": True,
                            "file": run_scan.PACKED_FILE, "ledger": run_scan.FRAME_LEDGER},
        }
        write_json(path / "run_report.json", report)
        return report

    def run_fixture(self, failure_count):
        def run_condition(output, archive, _stop_file, _recipe, target, plan, *_args,
                          resume, auto_recover, capture_pool):
            output.mkdir(exist_ok=resume)

            def capture(_folder, trials, offset, *, allocate_folder):
                path = allocate_folder()
                self.started.append((offset, path))
                index = sum(delay == offset for delay, _ in self.started)
                if offset == 1 and index <= failure_count:
                    write_json(path / "run_report.json", unfired_report())
                    (path / "preserved.raw").write_bytes(b"original")
                    raise sequence.CameraError("incomplete camera frame")
                return self.save_complete(path, trials, offset)

            try:
                run_scan.execute_scan(
                    output / "scan", plan, capture_fn=capture, resume=resume, archive_root=archive,
                    select_folder=lambda offset: self.root / f"capture_{len(self.started)}",
                    recover_unfired=auto_recover,
                )
            finally:
                write_json(output / "pressure_summary.json", shutdown_receipt())
            return {"target_mbar": target, "status": "complete", "skip_reason": None}

        with patch.object(sequence, "run_condition", side_effect=run_condition) as run:
            result = sequence.run_supervised_condition(
                self.cond, self.archive, self.root / "STOP_REQUESTED", {},
                [200, 200], self.plan, {}, [], self.root, capture_pool=None, auto_recover=True,
            )
        return result, run

    def test_resumes_only_unfired_and_preserves_previous_attempt(self):
        result, runner = self.run_fixture(1)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(runner.call_count, 2)
        self.assertEqual([delay for delay, _ in self.started], [0, 1, 1])
        failed = self.started[1][1]
        self.assertEqual((failed / "preserved.raw").read_bytes(), b"original")
        state = sequence.read_json(self.cond / "scan" / "scan_state.json")
        self.assertEqual(state["cycles"][1]["prior_attempts"][0]["path"], str(failed))
        self.assertEqual(sequence.read_json(self.cond / "automatic_restarts.json")[0]["cycle"], 2)
        with patch.object(sequence, "run_condition") as hardware:
            second = sequence.run_supervised_condition(
                self.cond, self.archive, self.root / "STOP_REQUESTED", {},
                [200, 200], self.plan, {}, [], self.root, capture_pool=None, auto_recover=True,
            )
        self.assertEqual(second["status"], "complete")
        hardware.assert_not_called()

    def test_retry_budget_does_not_allow_a_third_attempt(self):
        with self.assertRaisesRegex(RuntimeError, "safe retry was consumed"):
            self.run_fixture(2)
        self.assertEqual([delay for delay, _ in self.started], [0, 1, 1])

    def test_no_resume_for_cancellation_or_uncertain_trigger(self):
        report = unfired_report()
        self.assertTrue(run_scan.confirmed_unfired(report))
        for changes in (
            {"dg_last_trigger": {"status": "uncertain", "stage": "valves"}},
            {"dg_disarmed_before_any_valve_trigger": False},
            {"finite_burst_may_continue_after_failure": True},
            {"raw_storage": {"finalized": False}},
            {"finished": None},
            {"error": "STOP_REQUESTED; no further master trigger"},
            {"errors": ["Camera close: busy"]},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(run_scan.confirmed_unfired(dict(report, **changes)))

    def test_completed_receipt_with_missing_raw_blocks_resume(self):
        self.run_fixture(0)
        (self.started[0][1] / run_scan.PACKED_FILE).unlink()
        with self.assertRaises(OSError):
            sequence.next_condition_cycle(self.cond, self.archive, self.plan, auto_recover=True)

    def test_unconfirmed_mfc_stop_prevents_recovery(self):
        self.run_fixture(0)
        write_json(self.cond / "pressure_summary.json", dict(shutdown_receipt(), stop_confirmed_both=False))
        with self.assertRaisesRegex(sequence.core.ControlError, "shutdown were not verified"):
            sequence.next_condition_cycle(self.cond, self.archive, self.plan, auto_recover=True)


if __name__ == "__main__":
    unittest.main()
