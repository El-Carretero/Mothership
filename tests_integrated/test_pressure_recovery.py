"""Offline checks of the retry budget, valve evidence, and pressure scheduling."""

import json
from ctypes import addressof, create_string_buffer, memmove
from hashlib import sha256
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, patch, sentinel

from dualcam.cameras import CameraError, copy_mono12_packed_frame
from dualcam.config import default_config
from integrated import sequence
from temporal_v162 import run_continuous
from temporal_v162.dg_separated import SeparatedDG
from temporal_v162.packed_storage import FRAME_LEDGER, PACKED_FILE
from tests_dualcam.test_dg645 import FakeSocket
from tests_integrated.test_temporal_sequence import BurstInstrument


def safe_block_report():
    return {
        "status": "failed",
        "errors": [],
        "valve_start": None,
        "finite_burst_may_continue_after_failure": False,
        "dg_last_trigger": {"stage": "camera_start"},
        "dg_disarmed_before_any_valve_trigger": True,
    }


def pressure_mock():
    pressure = Mock(started_output=True, report={})
    pressure.stop.return_value = True
    pressure.check.return_value = {
        ch: {
            "pressure": 480.0, "pressure_slope": 0.0,
            "flow_acknowledged": 100.0, "flow_actual": 100.0,
            "trim": 50.0, "auto_state": "TRACK",
        }
        for ch in sequence.CHANNELS
    }
    return pressure


class PressureRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.capture = self.output / "cycle_001_delay_000.000ms"
        self.pressure = pressure_mock()
        self.recovery = sequence.PressureRecovery(self.pressure, self.output)
        calibration = patch.object(sequence, "recalibrate", return_value=(sentinel.maps, {"points": 3}))
        self.calibrate = calibration.start()
        self.addCleanup(calibration.stop)

    def block_capture(self, report=None):
        self.capture.mkdir()
        if report is None:
            report = safe_block_report()
        (self.capture / "run_report.json").write_text(json.dumps(report), encoding="utf-8")
        raise sequence.PressureTimeout("pressure outside band")

    def test_verified_unfired_capture_is_preserved_then_retried(self):
        def succeed():
            self.assertFalse(self.capture.exists())
            self.pressure.begin.assert_called_once_with(reconnect=False)
            return sentinel.captured

        attempts = iter((self.block_capture, succeed))
        action = Mock(side_effect=lambda: next(attempts)())
        result = self.recovery.run(action, capture_folder=self.capture)

        self.assertIs(result, sentinel.captured)
        self.assertEqual(action.call_count, 2)
        self.calibrate.assert_called_once_with(self.pressure)
        self.pressure.stop.assert_called_once_with()
        self.pressure.engine.request.assert_called_once_with("sequence_pressure_maps", mappings=sentinel.maps)
        self.pressure.engine.request.return_value.result.assert_called_once_with(timeout=10.)
        self.assertIn(call.stop(), self.pressure.mock_calls)
        self.assertLess(
            self.pressure.mock_calls.index(call.stop()),
            self.pressure.mock_calls.index(call.engine.request("sequence_pressure_maps", mappings=sentinel.maps)),
        )
        preserved = self.output / "blocked_attempts" / f"{self.capture.name}_before_recalibration"
        saved = sequence.read_json(preserved / "run_report.json")
        self.assertEqual(saved, safe_block_report())

    def test_valve_or_cleanup_uncertainty_blocks_recalibration(self):
        cases = {
            "valve_acknowledged": {"valve_start": {"sent_monotonic": 10.}},
            "delivery_uncertain": {"finite_burst_may_continue_after_failure": True},
            "trigger_unknown": {"dg_last_trigger": None},
            "valve_is_last_dg_event": {"dg_last_trigger": {"stage": "valves"}},
            "cleanup_error": {"errors": ["Camera close failed"]},
            "no_disarm_evidence": {"dg_disarmed_before_any_valve_trigger": None},
        }
        for reason, changes in cases.items():
            with self.subTest(reason=reason):
                self.capture = self.output / reason
                report = safe_block_report() | changes
                action = Mock(side_effect=lambda: self.block_capture(report))
                with self.assertRaisesRegex(sequence.core.ControlError, "unfired and cleaned up"):
                    self.recovery.run(action, capture_folder=self.capture)
                self.assertTrue(self.capture.is_dir())
                action.assert_called_once_with()
        self.calibrate.assert_not_called()
        self.pressure.stop.assert_not_called()

    def test_unexpected_hardware_error_is_propagated_as_is(self):
        error = sequence.core.ControlError("CPT disconnected")
        action = Mock(side_effect=error)
        with self.assertRaises(sequence.core.ControlError) as caught:
            self.recovery.run(action)
        self.assertIs(caught.exception, error)
        self.calibrate.assert_not_called()
        action.assert_called_once_with()

    def test_initial_preparation_uses_only_one_restarted_begin(self):
        self.pressure.begin.side_effect = [sequence.PressureTimeout("initial flow"), None]
        self.recovery.run(self.pressure.begin, preparation=True)
        self.assertEqual(self.pressure.begin.call_args_list, [call(), call(reconnect=False)])
        self.calibrate.assert_called_once_with(self.pressure)

    def test_two_blocked_attempts_exhaust_the_pressure(self):
        action = Mock(side_effect=self.block_capture)
        with self.assertRaisesRegex(sequence.PressureUnrecovered, "pressure outside band"):
            self.recovery.run(action, capture_folder=self.capture)
        self.assertEqual(action.call_count, 2)
        self.calibrate.assert_called_once_with(self.pressure)
        self.assertFalse(self.capture.exists())
        self.assertEqual(
            sorted(path.name for path in (self.output / "blocked_attempts").iterdir()),
            [f"{self.capture.name}_after_recalibration", f"{self.capture.name}_before_recalibration"],
        )

    def test_later_delay_shares_the_same_pressure_budget(self):
        first = Mock(side_effect=[sequence.PressureTimeout("pressure outside band"), sentinel.captured])
        self.assertIs(self.recovery.run(first), sentinel.captured)

        next_delay = Mock(side_effect=sequence.PressureTimeout("later delay did not recover"))
        with self.assertRaisesRegex(sequence.PressureUnrecovered, "later delay"):
            self.recovery.run(next_delay)
        next_delay.assert_called_once_with()
        self.calibrate.assert_called_once_with(self.pressure)


class TemporalCapturePressureTests(unittest.TestCase):
    @staticmethod
    def packed_fixture(role, index):
        triplet = bytes((0x41 if role == "nomarski" else 0x55, 0xB3, 0x72 + index))
        return {
            "role": role, "index": index, "image": triplet * 32, "width": 8, "height": 8,
            "pixel_format": "Mono12Packed", "bit_depth": 12,
            "frame_id": index + 1, "timestamp": 10 + index, "timestamp_tick_hz": 1_000_000,
        }

    def test_pressure_guard_reuses_completed_camera_evidence_and_disarms(self):
        instrument = BurstInstrument()
        config = default_config()
        config["dg"]["wiring_profile"] = "dual_valve"
        for camera in config["cameras"]:
            camera["id"] = run_continuous.IDS[camera["role"]]
        frames = Queue()
        for role in run_continuous.IDS:
            frames.put(self.packed_fixture(role, 0))
        pair = MagicMock(info={})
        pair.get.side_effect = frames.get
        pair.health.return_value = {"received": dict.fromkeys(run_continuous.IDS, 1), "errors": []}
        pair.drain_pending.return_value = []
        pressure = Mock(side_effect=sequence.PressureTimeout("pressure outside band"))

        with (
            TemporaryDirectory() as tmp,
            patch("dualcam.dg645.socket.create_connection", return_value=FakeSocket(instrument)),
        ):
            folder = Path(tmp) / "blocked"
            dg = SeparatedDG("offline-fixture", timeout=0.5, trial_count=1)
            with self.assertRaisesRegex(sequence.PressureTimeout, "pressure outside band"):
                run_continuous.execute(
                    folder, config, dg, pair_factory=Mock(return_value=pair),
                    frame_count=1, reference_frames=1, reference_seconds=0.05,
                    prepare_margin=0.0, trial_count=1, before_valves=pressure,
                )
            report = sequence.read_json(folder / "run_report.json")
            recovery = sequence.PressureRecovery(pressure_mock(), Path(tmp))
            recovery.preserve_attempt(folder)
            self.assertFalse(folder.exists())

        pressure.assert_called_once_with()
        self.assertTrue(report["camera_event_completion"]["idle"])
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["dg_disarmed_before_any_valve_trigger"])
        self.assertIsNone(report.get("valve_start"))
        self.assertEqual(report["dg_last_trigger"]["stage"], "camera_start")
        self.assertFalse(report["finite_burst_may_continue_after_failure"])
        self.assertEqual(instrument.shots, 1)
        self.assertEqual(instrument.modes["BURM"], 0)

    def test_complete_capture_keeps_native_bytes_in_one_packed_file(self):
        class CompletedBurst(BurstInstrument):
            def command(self, command):
                result = super().command(command)
                if command == "*TRG" and self.modes["BURM"]:
                    self.insr |= 8
                return result

        instrument = CompletedBurst()
        config = default_config()
        config["dg"]["wiring_profile"] = "dual_valve"
        for camera in config["cameras"]:
            camera["id"] = run_continuous.IDS[camera["role"]]
        records = [self.packed_fixture(role, index) for index in range(2) for role in run_continuous.IDS]
        frames = Queue()
        for frame in records:
            frames.put(frame)
        pair = MagicMock(info={})
        pair.get.side_effect = frames.get
        pair.health.return_value = {"received": dict.fromkeys(run_continuous.IDS, 2), "errors": []}
        pair.drain_pending.return_value = []

        with (
            TemporaryDirectory() as tmp,
            patch("dualcam.dg645.socket.create_connection", return_value=FakeSocket(instrument)),
            patch("dualcam.cameras.MantaPair", return_value=pair) as factory,
        ):
            folder = Path(tmp) / "complete"
            report = run_continuous.execute(
                folder, config, SeparatedDG("offline-fixture", timeout=0.5, trial_count=1),
                frame_count=2, reference_frames=1, reference_seconds=0.05,
                prepare_margin=0.0, trial_count=1,
            )
            self.assertEqual(report["status"], "complete")
            self.assertTrue(report["raw_storage"]["finalized"])
            self.assertEqual({p.name for p in (folder / "continuous").iterdir()},
                             {"frames.packed", "frames.jsonl"})
            payload = (folder / PACKED_FILE).read_bytes()
            self.assertEqual(payload, b"".join(frame["image"] for frame in records))
            self.assertEqual(report["raw_storage"]["size_bytes"], len(payload))
            rows = [json.loads(line) for line in (folder / FRAME_LEDGER).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), len(records))
            for index, (row, frame) in enumerate(zip(rows, records)):
                self.assertEqual((row["offset_bytes"], row["length_bytes"]), (96 * index, 96))
                self.assertEqual(row["sha256_packed"], sha256(frame["image"]).hexdigest())
                self.assertEqual(row["timestamp"], frame["timestamp"])
        self.assertEqual(factory.call_args.kwargs["native_packed_shape"], (580, 780))
        self.assertEqual(instrument.shots, 2)

    def test_native_camera_copy_uses_image_pointer_and_owns_bytes(self):
        data = b"\x41\xb3\x72" * 32
        buffer = create_string_buffer(b"prefix" + data)
        native = SimpleNamespace(buffer=addressof(buffer), imageData=addressof(buffer) + 6,
                                 bufferSize=len(buffer))
        frame = Mock()
        frame.get_pixel_format.return_value = "Mono12Packed"
        frame.get_width.return_value = frame.get_height.return_value = 8
        result = copy_mono12_packed_frame(frame, native, (8, 8))
        memmove(native.imageData, bytes(len(data)), len(data))
        self.assertEqual(result, data)
        frame.convert_pixel_format.assert_not_called()
        native.imageData = addressof(buffer) + len(buffer)
        with self.assertRaisesRegex(CameraError, "span does not match"):
            copy_mono12_packed_frame(frame, native, (8, 8))


class PressureConditionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)

    def run_exhausted_condition(self, *, mfc_stopped=True, engine_closed=True, close_error=None):
        engine = Mock(close_error=close_error)
        engine.closed.is_set.return_value = engine_closed
        pressure = pressure_mock()
        pressure.stop.return_value = mfc_stopped
        plan = sequence.make_plan(cycles=3, trials=1)

        def fail_after_one_cycle(scan, *args, **kwargs):
            scan.mkdir()
            sample = {"cycles": [{"cycle": 1, "capture_status": "complete"}]}
            (scan / "scan_state.json").write_text(json.dumps(sample), encoding="utf-8")
            raise sequence.PressureUnrecovered("retry did not stabilize")

        with (
            patch.object(sequence.core, "Engine", return_value=engine),
            patch.object(sequence, "PressurePreparation", return_value=pressure),
            patch.object(
                sequence, "execute_scan", side_effect=fail_after_one_cycle
            ),
        ):
            should_skip = mfc_stopped and engine_closed and not close_error
            args = (
                self.output / "condition", self.output / "archive", self.output / "STOP_REQUESTED",
                {}, 500.0, plan, {}, [], self.output,
            )
            if should_skip:
                result = sequence.run_condition(*args)
            else:
                with self.assertRaisesRegex(sequence.core.ControlError, "shutdown was not confirmed"):
                    sequence.run_condition(*args)
                result = None
            self.assertEqual(pressure.report["skipped_offsets_ms"], plan["probe_delay_offsets_ms"][1:])
            pressure.stop.assert_called_once_with()
            engine.shutdown.assert_called_once_with(timeout=25.0)
            status = "skipped_pressure" if should_skip else "failed"
            pressure.checkpoint.assert_called_once_with(
                "finished", status=status, stop_confirmed_both=mfc_stopped, stop_error=None,
                engine_closed=engine_closed, shutdown_error=close_error,
            )
            return result

    def test_retry_exhaustion_skips_only_after_verified_stop(self):
        self.assertEqual(
            self.run_exhausted_condition(),
            {"target_mbar": 500.0, "status": "skipped_pressure", "skip_reason": "retry did not stabilize"},
        )

    def test_unconfirmed_mfc_stop_is_a_hard_error(self):
        self.run_exhausted_condition(mfc_stopped=False)

    def test_unconfirmed_engine_shutdown_is_a_hard_error(self):
        self.run_exhausted_condition(engine_closed=False)

    def test_reported_engine_close_error_is_a_hard_error(self):
        self.run_exhausted_condition(close_error="CPT close failed")


class PressureSchedulingTests(unittest.TestCase):
    def run_plan(self, targets, outcomes, *, discovered=None):
        recipe = {
            "pressure_targets_mbar": targets, "settle_seconds": 10.0, "recover_seconds": 10.0,
            "pressure_timeout_s": 96.0, "cycles": 1, "trials": 1, "start_ms": 0.0, "step_ms": 0.5,
        }
        config = default_config()
        config["backend"] = "hardware"
        config["dg"]["wiring_profile"] = "dual_valve"
        config["dg"]["host"] = "offline-fixture"
        for camera in config["cameras"]:
            camera["id"] = sequence.run_continuous.IDS[camera["role"]]
        configs = [SimpleNamespace(index=ch, enabled=True) for ch in sequence.CHANNELS]
        if discovered is None:
            discovered = [{"id": uid} for uid in sequence.run_continuous.IDS.values()]

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe_path, config_path, output = root / "recipe.json", root / "config.json", root / "out"
            recipe_path.write_text(json.dumps(recipe), encoding="utf-8")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            lock = Mock()
            with (
                patch.object(sequence.core, "load_configs", return_value=configs),
                patch.object(sequence.core, "InstanceLock", return_value=lock) as acquire_lock,
                patch.object(sequence, "SeparatedDG"),
                patch.object(sequence, "enumerate_cameras", return_value=discovered) as discover,
                patch.object(sequence.CaptureDrivePool, "available"),
                patch.object(sequence, "run_condition", side_effect=outcomes) as run_condition,
                patch.object(sequence, "emit_json") as emit,
            ):
                args = [
                    "--execute", "--recipe", str(recipe_path), "--settings-path", str(config_path),
                    "--data-dir", str(root), "--output", str(output), "--archive-root", str(root / "archive"),
                ]
                error = None
                try:
                    code = sequence.main(args)
                except (sequence.core.ControlError, sequence.CameraError) as exc:
                    code, error = None, exc
                discover.assert_called_once_with(probe_features=False)
                if isinstance(error, sequence.CameraError):
                    acquire_lock.assert_not_called()
                else:
                    lock.close.assert_called_once_with()
                scheduled = [item.args[4] for item in run_condition.call_args_list]
                path = output / "pressure_conditions.json"
                recorded = sequence.read_json(path) if path.exists() else []
                final_event = emit.call_args.args[0]
                return code, error, scheduled, recorded, final_event

    def test_skipped_pressure_advances_to_the_next_listed_target(self):
        skipped = {"target_mbar": 500.0, "status": "skipped_pressure", "skip_reason": "no recovery"}
        complete = {"target_mbar": 450.0, "status": "complete", "skip_reason": None}
        code, error, scheduled, recorded, event = self.run_plan([500.0, 450.0], [skipped, complete])
        self.assertIsNone(error)
        self.assertEqual(code, 0)
        self.assertEqual(scheduled, [500.0, 450.0])
        self.assertEqual(recorded, [skipped, complete])
        self.assertEqual(event["status"], "complete_with_skips")

    def test_no_next_target_ends_with_no_completed_condition(self):
        skipped = {"target_mbar": 500.0, "status": "skipped_pressure", "skip_reason": "no recovery"}
        code, error, scheduled, recorded, event = self.run_plan([500.0], [skipped])
        self.assertIsNone(error)
        self.assertEqual(code, 2)
        self.assertEqual(scheduled, [500.0])
        self.assertEqual(recorded, [skipped])
        self.assertEqual(event["status"], "no_pressure_conditions_completed")

    def test_hard_failure_does_not_start_next_target(self):
        fault = sequence.core.ControlError("MFC stop unconfirmed")
        code, error, scheduled, recorded, event = self.run_plan([500.0, 450.0], [fault])
        self.assertIsNone(code)
        self.assertIs(error, fault)
        self.assertEqual(scheduled, [500.0])
        self.assertEqual(recorded, [])
        self.assertEqual(event["type"], "plan")

    def test_missing_exact_camera_id_blocks_pressure_start(self):
        expected = sequence.run_continuous.IDS
        discovered = [{"id": expected["mach_zehnder"]}, {"id": "different_camera"}]
        code, error, scheduled, recorded, _ = self.run_plan([500.0], [], discovered=discovered)
        self.assertIsNone(code)
        self.assertIsInstance(error, sequence.CameraError)
        self.assertIn(expected["nomarski"], str(error))
        self.assertEqual(scheduled, [])
        self.assertEqual(recorded, [])

    def test_dry_plan_does_not_discover_hardware(self):
        with (
            patch.object(sequence, "enumerate_cameras", side_effect=AssertionError("Unexpected camera discovery")),
            patch.object(sequence, "emit_json"),
        ):
            self.assertEqual(sequence.main([]), 0)


if __name__ == "__main__":
    unittest.main()
