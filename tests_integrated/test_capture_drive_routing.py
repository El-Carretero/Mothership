"""Exercise capacity-based acquisition routing without operating hardware."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, sentinel

from dualcam.config import default_config
from integrated import capture_storage, sequence
from temporal_v162.run_scan import execute_scan, make_plan, packed_bytes_per_cycle
from tests_integrated.test_pressure_recovery import pressure_mock, safe_block_report


class DriveRoutingTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.drives = [self.root / letter for letter in "DEF"]
        for drive in self.drives:
            drive.mkdir()
        self.free = dict.fromkeys(self.drives, 10_000_000_000)
        self.plan = make_plan(cycles=2, trials=20, step_ms=1, reference_seconds=30)
        self.pool = capture_storage.CaptureDrivePool(self.drives, self.plan)
        disk_usage = patch.object(capture_storage.shutil, "disk_usage", side_effect=self.disk_usage)
        disk_usage.start()
        self.addCleanup(disk_usage.stop)

    def disk_usage(self, drive):
        status = self.free[drive]
        if isinstance(status, OSError):
            raise status
        return SimpleNamespace(free=status)

    def test_30_second_reference_20_shot_budget_and_exact_threshold(self):
        self.assertEqual(self.plan["expected_frames_per_camera"], 4381)
        self.assertEqual(packed_bytes_per_cycle(self.plan), 5_963_837_776)
        self.assertEqual(self.pool.required_free_bytes, 7_000_000_000)
        drive_d, drive_e, drive_f = self.drives
        self.free[drive_d] = 7_000_000_000
        self.assertEqual(self.pool.available(), drive_d)
        self.free[drive_d] -= 1
        self.assertEqual(self.pool.available(), drive_e)
        self.free[drive_d] = 20_000_000_000
        self.free[drive_e] = 6_999_999_999
        self.assertEqual(self.pool.available(), drive_f)
        self.free[drive_e] = 20_000_000_000
        self.assertEqual(self.pool.available(), drive_f)

    def test_larger_plan_is_not_reduced_to_the_six_gb_floor(self):
        plan = make_plan(cycles=1, trials=20, reference_seconds=60)
        pool = capture_storage.CaptureDrivePool(self.drives, plan)
        self.assertGreater(packed_bytes_per_cycle(plan), 6_000_000_000)
        self.assertEqual(pool.required_free_bytes, packed_bytes_per_cycle(plan) + 1_000_000_000)

    def test_unavailable_and_unwritable_drives_are_skipped_and_full_pool_errors(self):
        drive_d, drive_e, drive_f = self.drives
        self.free[drive_d] = FileNotFoundError("drive not mounted")

        def write_probe(*, dir):
            if dir == drive_e:
                raise PermissionError("read-only")
            from tempfile import TemporaryFile
            return TemporaryFile(dir=dir)

        with patch.object(capture_storage, "TemporaryFile", side_effect=write_probe) as probe:
            self.assertEqual(self.pool.available(), drive_f)
            self.assertEqual([attempt.kwargs["dir"] for attempt in probe.call_args_list],
                             [drive_e, drive_f])

        self.free.update(dict.fromkeys(self.drives, 6_999_999_999))
        pool = capture_storage.CaptureDrivePool(self.drives, self.plan)
        with self.assertRaisesRegex(RuntimeError, r"No capture drive has 7\.00 GB"):
            pool.available()

    def test_nested_names_and_repeated_experiments_preserve_existing_files(self):
        targets = {1: 200.0, 2: 300.5}
        original = self.pool.folder(targets, 0.25)
        self.assertEqual(original, self.drives[0] / "Mothership_200mbar_300.5mbar"
                         / "200mbar_300.5mbar_delay_0.25ms")
        original.mkdir()
        raw = original / "frames.packed"
        raw.write_bytes(b"existing data")
        repeat = capture_storage.CaptureDrivePool(self.drives, self.plan)
        new_path = repeat.folder(targets, 0.25)
        self.assertEqual(new_path.parent, original.parent)
        self.assertTrue(new_path.name.startswith(original.name + "_"))
        self.assertFalse(new_path.exists())
        self.assertEqual(raw.read_bytes(), b"existing data")

    @staticmethod
    def save_capture(folder, trials, offset):
        folder.mkdir(exist_ok=True)
        report = {
            "status": "complete",
            "errors": [],
            "plan": {"valve_burst_count": trials, "probe_delay_ms": offset},
        }
        (folder / "run_report.json").write_text(json.dumps(report), encoding="utf-8")
        return report

    def test_scan_journals_across_drives_before_capture_and_will_not_retrigger(self):
        scan = self.root / "scan"
        state_path = scan / "scan_state.json"
        targets = {1: 200, 2: 300}
        drive_d, drive_e, _ = self.drives

        def capture(_, trials, offset, *, allocate_folder):
            folder = allocate_folder()
            entry = sequence.read_json(state_path)["cycles"][-1]
            self.assertEqual(entry["path"], str(folder))
            self.assertEqual(entry["capture_status"], "started")
            self.assertFalse(folder.exists())
            self.free[drive_d] = 6_999_999_999
            return self.save_capture(folder, trials, offset)

        archive = self.root / "archive"
        state = execute_scan(scan, self.plan, capture_fn=capture, archive_root=archive,
                             select_folder=lambda offset: self.pool.folder(targets, offset))
        self.assertEqual([Path(cycle["path"]).parents[1] for cycle in state["cycles"]],
                         [drive_d, drive_e])
        self.assertEqual([cycle["capture_status"] for cycle in state["cycles"]],
                         ["complete", "complete"])
        drive_d.rename(self.root / "D_offline")
        retrigger = Mock(side_effect=AssertionError("Recorded cycle must not be retriggered"))
        reallocate = Mock(side_effect=AssertionError("Recorded cycle must not get another drive"))
        with self.assertRaisesRegex(RuntimeError, "Recorded capture is unavailable"):
            execute_scan(scan, self.plan, capture_fn=retrigger, archive_root=archive,
                         select_folder=reallocate, resume=True)
        retrigger.assert_not_called()
        reallocate.assert_not_called()

    def test_verified_unfired_attempt_is_preserved_then_capacity_is_rechecked(self):
        output = self.root / "condition"
        plan = make_plan(cycles=1, trials=20, reference_seconds=30)
        state_path = output / "scan" / "scan_state.json"
        drive_d, drive_e, _ = self.drives
        config = default_config()
        config["dg"]["host"] = "offline-fixture"
        for camera in config["cameras"]:
            camera["id"] = sequence.run_continuous.IDS[camera["role"]]
        engine = Mock(close_error=None)
        engine.closed.is_set.return_value = True
        pressure = pressure_mock()
        attempted = []

        def capture(folder, _config, _dg, *, trial_count, probe_delay_ms,
                    reference_seconds, **_kwargs):
            entry = sequence.read_json(state_path)["cycles"][0]
            self.assertEqual(entry["path"], str(folder))
            self.assertEqual(entry["capture_status"], "started")
            self.assertEqual(reference_seconds, 30)
            attempted.append(folder)
            if len(attempted) == 1:
                folder.mkdir()
                (folder / "run_report.json").write_text(json.dumps(safe_block_report()), encoding="utf-8")
                self.free[drive_d] = 6_999_999_999
                raise sequence.PressureTimeout("pressure outside band")
            return self.save_capture(folder, trial_count, probe_delay_ms)

        with (
            patch.object(sequence.core, "Engine", return_value=engine),
            patch.object(sequence, "PressurePreparation", return_value=pressure),
            patch.object(sequence, "SeparatedDG"),
            patch.object(sequence, "recalibrate", return_value=(sentinel.maps, {"points": 3})),
            patch.object(sequence.run_continuous, "execute", side_effect=capture),
        ):
            result = sequence.run_condition(
                output, self.root / "archive", self.root / "STOP_REQUESTED",
                {"recover_seconds": 1.0}, [200.0, 300.0], plan, config, [], self.root,
                capture_pool=self.pool,
            )
        self.assertEqual(result["status"], "complete")
        self.assertEqual([folder.parents[1] for folder in attempted], [drive_d, drive_e])
        first, retry = attempted
        self.assertFalse(first.exists())
        blocked = first.parent / "blocked_attempts" / (first.name + "_before_recalibration")
        self.assertEqual(sequence.read_json(blocked / "run_report.json"), safe_block_report())
        self.assertEqual(sequence.read_json(state_path)["cycles"][0]["path"], str(retry))


if __name__ == "__main__":
    unittest.main()
