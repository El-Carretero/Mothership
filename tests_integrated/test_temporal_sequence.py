"""Offline regression checks for the pressure/Temporal handoff and DG routing."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from dualcam.config import default_config
from dualcam.dg645 import CHANNELS, DG645Error
from integrated import sequence
from temporal_v162.dg_separated import SeparatedDG
from temporal_v162.run_scan import capture_capacity, execute_scan, make_plan, packed_bytes_per_cycle
from tests_dualcam.test_dg645 import FakeSocket, Instrument


class BurstInstrument(Instrument):
    def __init__(self):
        super().__init__()
        self.burst = {"BURC": 1, "BURP": 2.1, "BURD": 0.0, "BURT": 0}

    def command(self, command):
        name, _, value = command.partition(" ")
        if name.removesuffix("?") not in self.burst:
            return super().command(command)
        self.commands.append(command)
        if name.endswith("?"):
            return str(self.burst[name[:-1]])
        self.burst[name] = int(value) if name in {"BURC", "BURT"} else float(value)
        return None


class TemporalRoutingTests(unittest.TestCase):
    def test_pc06_uses_the_validated_two_camera_capture_settings(self):
        cfg = default_config()
        for camera in cfg["cameras"]:
            camera["id"] = sequence.run_continuous.IDS[camera["role"]]
        configured = sequence.run_continuous.config_for_ids(cfg)
        self.assertEqual(
            {camera["role"]: camera["id"] for camera in configured["cameras"]},
            sequence.run_continuous.IDS,
        )
        for camera in configured["cameras"]:
            self.assertEqual(camera["pixel_format"], "Mono12Packed")
            self.assertEqual(camera["exposure_us"], 35.)
            self.assertEqual(camera["gain_db"], 0.)
            self.assertFalse(camera["auto_pack_12bit"])
        self.assertEqual(configured["acquisition"]["fps"], 60)

    def test_dual_valve_edges_follow_each_scan_offset(self):
        for offset_ms in (0.0, 0.5, 16.0):
            with self.subTest(offset_ms=offset_ms):
                self.verify_dual_valve_edges(offset_ms)

    def verify_dual_valve_edges(self, offset_ms):
        instrument = BurstInstrument()
        cfg = default_config()
        cfg["dg"].update(wiring_profile="dual_valve", valve2_delay_ms=50, valve2_width_ms=12)
        for camera in cfg["cameras"]:
            camera["id"] = sequence.run_continuous.IDS[camera["role"]]
        timing = sequence.run_continuous.config_for_ids(cfg, offset_ms)["dg"]
        self.assertEqual(timing["valve2_delay_ms"], timing["valve_delay_ms"])
        self.assertEqual(timing["valve2_width_ms"], 100)
        # A direct DG caller with an old CD setting must still get AB's timing.
        timing.update(valve2_delay_ms=50, valve2_width_ms=12)
        with patch("dualcam.dg645.socket.create_connection", return_value=FakeSocket(instrument)):
            dg = SeparatedDG("offline-fixture", timeout=0.5, trial_count=50)
            try:
                dg.connect()
                start = dg.configure_camera_start(timing)["absolute_delays_s"]
                for a, b in ("AB", "CD"):
                    self.assertEqual(start[a], start[b])
                for a, b in ("EF", "GH"):
                    self.assertAlmostEqual(start[b] - start[a], 20e-6)
                self.assertEqual(instrument.shots, 0)
                dg.fire_once()
                dg.wait_idle(1)

                valves = dg.configure_valves(timing)["absolute_delays_s"]
                for a, b in ("EF", "GH"):
                    self.assertEqual(valves[a], valves[b])
                self.assertEqual(valves["A"], valves["C"])
                self.assertEqual(valves["B"], valves["D"])
                self.assertAlmostEqual(valves["A"], (1000 - offset_ms) / 1000)
                self.assertAlmostEqual(valves["B"] - valves["A"], .1)
                self.assertEqual(instrument.burst["BURC"], 50)
                self.assertAlmostEqual(instrument.burst["BURP"], 2.1)

                def reject_pressure():
                    raise RuntimeError("pressure confirmation failed")

                with self.assertRaisesRegex(RuntimeError, "pressure confirmation failed"):
                    dg.fire_once(before_trigger=reject_pressure)
                self.assertEqual(instrument.shots, 1)
            finally:
                dg.close()

    def test_cd_readback_mismatch_blocks_burst(self):
        instrument = BurstInstrument()
        timing = dict(wiring_profile="dual_valve", valve_delay_ms=999.5)
        with patch("dualcam.dg645.socket.create_connection", return_value=FakeSocket(instrument)):
            dg = SeparatedDG("offline-fixture", timeout=0.5, trial_count=50)
            try:
                dg.connect()
                dg.configure_camera_start(timing)
                dg.fire_once()
                dg.wait_idle(1)
                dg.configure_valves(timing)
                instrument.delays[CHANNELS["C"]] = (0, 0.5)

                with self.assertRaisesRegex(DG645Error, "DG645 C delay mismatch"):
                    dg.fire_once()
                self.assertEqual(instrument.shots, 1)
            finally:
                dg.close()


class PressureHandoffTests(unittest.TestCase):
    def run_two_delays(self, storage_ok):
        events = []
        engine = Mock(close_error=None)
        engine.closed.is_set.return_value = True
        pressure = Mock(started_output=True, report={})
        pressure.begin.side_effect = lambda: events.append("pressure stable")
        pressure.wait_band.side_effect = lambda seconds: events.append(("recheck", seconds))
        pressure.verify_before_valves.side_effect = lambda: events.append("pressure gate") or {1: 500}
        pressure.stop.side_effect = lambda: events.append("MFC stop") or True
        engine.shutdown.side_effect = lambda **kwargs: events.append("shutdown")

        def capture(path, config, dg, *, trial_count, probe_delay_ms, check_pressure, before_valves):
            events.append(("camera start", probe_delay_ms))
            check_pressure()
            before_valves()
            if not storage_ok:
                raise OSError("Packed write failed")
            events.append(("valve burst", probe_delay_ms))
            path.mkdir()
            (path / "frames.packed").write_bytes(b"raw capture")
            report = {
                "status": "complete",
                "errors": [],
                "plan": {"valve_burst_count": trial_count, "probe_delay_ms": probe_delay_ms},
            }
            (path / "run_report.json").write_text(json.dumps(report), encoding="utf-8")
            return report

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = default_config()
            config["dg"]["host"] = "offline-fixture"
            for camera in config["cameras"]:
                camera["id"] = sequence.run_continuous.IDS[camera["role"]]
            plan = make_plan(cycles=2, trials=1)
            with (
                patch.object(sequence.core, "Engine", return_value=engine),
                patch.object(sequence, "PressurePreparation", return_value=pressure),
                patch.object(sequence.run_continuous, "execute", side_effect=capture),
                patch("temporal_v162.analyze_dual.main", side_effect=AssertionError("Unexpected analysis")),
                patch.object(sequence.shutil, "disk_usage", return_value=Mock(free=10**12)),
            ):
                args = (
                    root / "pressure", root / "archive", root / "STOP_REQUESTED",
                    {"recover_seconds": 1.0}, 500.0, plan, config, [], root,
                )
                if storage_ok:
                    sequence.run_condition(*args)
                    state = sequence.read_json(root / "pressure" / "scan" / "scan_state.json")
                    self.assertEqual([row["analysis_status"] for row in state["cycles"]], ["deferred", "deferred"])
                    for row in state["cycles"]:
                        self.assertEqual((Path(row["path"]) / "frames.packed").read_bytes(), b"raw capture")
                    self.assertFalse((root / "archive").exists())
                else:
                    with self.assertRaisesRegex(OSError, "Packed write failed"):
                        sequence.run_condition(*args)
        return events

    def test_saved_packed_capture_then_delay_change_with_pressure_held(self):
        self.assertEqual(self.run_two_delays(True), [
            "pressure stable", ("camera start", 0.0), "pressure gate", ("valve burst", 0.0),
            ("recheck", 1.0), ("camera start", 0.5), "pressure gate",
            ("valve burst", 0.5), "MFC stop", "shutdown",
        ])

    def test_failed_packed_write_stops_mfc_without_advancing_delay(self):
        self.assertEqual(self.run_two_delays(False), [
            "pressure stable", ("camera start", 0.0), "pressure gate", "MFC stop", "shutdown",
        ])


class DeferredScanTests(unittest.TestCase):
    def test_reserve_accumulates_all_captures(self):
        plan = make_plan(cycles=3, trials=1)
        self.assertEqual(capture_capacity(plan)["local_bytes"],
                         3 * packed_bytes_per_cycle(plan) + sequence.LOCAL_RESERVE)

    def test_completed_capture_is_not_retriggered_on_resume(self):
        plan = make_plan(cycles=1, trials=1)
        report = {"status": "complete", "errors": [], "plan": {
            "valve_burst_count": 1, "probe_delay_ms": 0.0,
        }}

        def capture(folder, trials, offset):
            folder.mkdir()
            (folder / "run_report.json").write_text(json.dumps(report), encoding="utf-8")
            return report

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "scan"
            first = execute_scan(root, plan, capture_fn=capture)
            self.assertEqual(first["cycles"][0]["analysis_status"], "deferred")
            replay = Mock(side_effect=AssertionError("Unexpected second trigger"))
            result = execute_scan(root, plan, capture_fn=replay, resume=True)
            replay.assert_not_called()
            self.assertEqual(result["status"], "complete")
