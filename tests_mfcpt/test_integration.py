"""Bounded real coordinator/recorder tests using simulated devices.

These do not qualify real CPT calibration, checksums, NEX firmware or shutoff.
"""
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_core as app


def wait_for(test, predicate, timeout=7, detail=lambda: ""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.015)
    test.fail("Application state timeout: " + str(detail()))


class EngineIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.configs = [app.ChannelConfig(index=i, name=f"CH{i}", enabled=True,
                       mfc_channel=i, stale_seconds=.2) for i in (1, 2, 3)]
        self.engine = app.Engine(self.configs, self.root, demo=True)

    def tearDown(self):
        if not self.engine.closed.is_set():
            for cfg in self.engine.configs:
                self.engine.plant.fault(cfg.mfc_channel, "")
            self.engine.shutdown(timeout=15)
        self.temp.cleanup()

    def view(self, channel=1):
        return self.engine.snapshot().get(channel, {})

    def state(self, expected, channel=1, timeout=7):
        return wait_for(self, lambda: self.view(channel) if self.view(channel).get("state") in expected else None,
                        timeout, lambda: self.view(channel))

    def request(self, action, channel=1, **kwargs):
        return self.engine.request(action, channel, **kwargs).result(timeout=3)

    def connect(self, channel=1):
        self.request("connect", channel)
        self.state({"IDLE"}, channel, timeout=3)

    def run_manual(self, channel=1, flow=20):
        self.connect(channel)
        self.request("apply", channel, mode="MANUAL", target=40, manual=flow)
        self.request("start", channel)
        self.state({"RUNNING"}, channel, timeout=3)
        wait_for(self, lambda: (self.view(channel).get("flow_acknowledged") or 0) >= flow - .05,
                 3, lambda: self.view(channel))

    def test_measurement_recorder_and_graph_do_not_consume_control_sample(self):
        self.run_manual()
        self.assertFalse(self.view()["stop_confirmed"])
        for _ in range(150):
            rows = self.engine.plot_rows(1, time.time() - 60, time.time())
            self.engine.snapshot()
            self.engine.recent_events()
            self.assertEqual(self.view()["state"], "RUNNING")
        self.assertTrue(rows)
        self.assertIsNotNone(self.view()["pressure"])
        self.assertLess(time.monotonic() - self.engine.channels[1].latest.read().mono, .2)
        self.request("stop")
        self.state({"IDLE"})
        self.assertTrue(self.view()["stop_confirmed"])

    def test_connect_stops_preexisting_output_before_becoming_idle(self):
        with self.engine.plant.lock:
            self.engine.plant.channels[1].update(setpoint=20, on=True, flow=20)
        self.connect()
        self.assertTrue(self.view()["stop_confirmed"])
        self.assertLessEqual(abs(self.view()["flow_actual"]), self.configs[0].zero_tolerance)
        with self.engine.plant.lock:
            self.assertFalse(self.engine.plant.channels[1]["on"])
            self.assertEqual(self.engine.plant.channels[1]["setpoint"], 0)

    def test_pressure_loss_latches_stop_and_does_not_automatically_resume(self):
        self.run_manual()
        self.request("demo_fault", kind="pressure loss")
        self.state({"STOPPING", "FAULT"}, timeout=2)
        stopped = self.state({"FAULT"})
        self.assertIn("Pressure", stopped["message"])
        self.assertIsNone(stopped["pressure"])
        self.assertIsNotNone(stopped["last_pressure"])
        self.request("demo_fault", kind="")
        wait_for(self, lambda: self.view()["pressure"] is not None, 2, self.view)
        time.sleep(.2)
        self.assertEqual(self.view()["state"], "FAULT")
        with self.engine.plant.lock:
            self.assertFalse(self.engine.plant.channels[1]["on"])
            self.assertEqual(self.engine.plant.channels[1]["setpoint"], 0)
        self.request("clear_fault")
        self.state({"IDLE"})
        time.sleep(.2)
        self.assertEqual(self.view()["state"], "IDLE")

    def test_bad_reply_is_not_acknowledged_as_zero(self):
        self.run_manual()
        self.request("demo_fault", kind="bad reply")
        self.state({"STOPPING", "FAULT"}, timeout=2)
        self.assertEqual(self.view()["flow_acknowledged"], 20)
        self.assertFalse(self.view()["stop_confirmed"])
        self.request("demo_fault", kind="")
        self.state({"FAULT"})
        self.assertTrue(self.view()["stop_confirmed"])
        self.assertEqual(self.view()["flow_acknowledged"], 0)
        self.assertEqual(self.view()["flow_requested"], 0)

    def test_mfc_timeout_latches_fault_and_stop_can_retry(self):
        self.run_manual()
        self.request("demo_fault", kind="MFC timeout")
        self.state({"STOPPING", "FAULT"}, timeout=2)
        self.request("demo_fault", kind="")
        self.state({"FAULT"})
        self.assertTrue(self.view()["stop_confirmed"])
        self.assertEqual(self.view()["flow_acknowledged"], 0)

    def test_high_pressure_scan_aborts_and_preserves_previous_map(self):
        self.connect()
        prior = self.engine.channels[1].mapping
        self.request("scan")
        self.state({"SCANNING"}, timeout=3)
        self.request("demo_fault", kind="high pressure")
        self.assertIn("Pressure trip", self.state({"FAULT"})["message"])
        self.assertIs(self.engine.channels[1].mapping, prior)
        self.assertIsNone(self.engine.channels[1].scan)
        partials = list(self.engine.store.directory.glob("scan_ch1_*_partial.json"))
        self.assertEqual(len(partials), 1)
        payload = json.loads(partials[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "interrupted")
        self.assertEqual(self.view()["flow_acknowledged"], 0)

    def test_scan_pressure_loss_cannot_proceed_to_next_flow(self):
        self.connect()
        self.request("scan")
        self.state({"SCANNING"}, timeout=3)
        self.request("demo_fault", kind="pressure loss")
        self.state({"FAULT"})
        self.assertIsNone(self.engine.channels[1].scan)
        self.assertEqual(self.view()["flow_acknowledged"], 0)
        partial = json.loads(next(self.engine.store.directory.glob("scan_ch1_*_partial.json")).read_text(encoding="utf-8"))
        self.assertEqual(partial["points"], [])
        with self.engine.plant.lock:
            self.assertEqual(self.engine.plant.channels[1]["setpoint"], 0)
            self.assertFalse(self.engine.plant.channels[1]["on"])

    def test_completed_scan_saves_valid_map_and_leaves_output_stopped(self):
        cfg = replace(self.engine.configs[0], scan_step=20, scan_max_flow=40,
                      scan_dwell=5, scan_window=.6, scan_hold=.15, scan_timeout=9)
        self.request("config", 1, config=cfg)
        self.connect()
        self.request("scan")
        self.state({"SCANNING"}, timeout=3)
        stopped = self.state({"IDLE"}, timeout=24)
        self.assertIn("AutoScan complete", stopped["message"])
        mapping = self.engine.channels[1].mapping
        self.assertEqual(mapping.source, "validated_scan")
        self.assertEqual(len(mapping.points), 3)
        self.assertTrue(stopped["stop_confirmed"])
        paths = list((self.root / "maps").glob("ch1_*.json"))
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].with_suffix(".csv").exists())
        self.assertEqual(len(json.loads(paths[0].read_text(encoding="utf-8"))["scan"]["points"]), 3)
        time.sleep(.2)
        self.assertEqual(self.view()["state"], "IDLE")
        self.engine.shutdown(timeout=15)
        self.assertEqual(self.engine.close_error, "")
        self.assertTrue(paths[0].with_suffix(".png").exists())
        self.assertGreater(paths[0].with_suffix(".png").stat().st_size, 1000)

    def test_stop_priority_rejects_queued_start(self):
        self.run_manual()
        stopped = self.engine.request("stop", 1)
        restart = self.engine.request("start", 1)
        stopped.result(timeout=3)
        with self.assertRaises(app.ValidationError):
            restart.result(timeout=3)
        self.state({"IDLE"})
        time.sleep(.2)
        self.assertEqual(self.view()["state"], "IDLE")
        self.assertTrue(self.view()["stop_confirmed"])

    def test_duplicate_shared_port_channel_rejected_without_second_owner(self):
        self.request("config", 2, config=replace(self.engine.configs[1], mfc_channel=1))
        self.connect()
        with self.assertRaises(app.ValidationError):
            self.request("connect", 2)
        self.assertEqual(len(self.engine.owners), 1)
        self.assertEqual(self.view(2)["state"], "OFFLINE")
        self.assertEqual(self.engine.owners[("DEMO", 1)], 1)

    def test_shared_bus_disconnect_keeps_other_channel_running(self):
        self.run_manual(1)
        self.run_manual(2)
        bus = self.engine.channels[2].bus
        self.assertIs(self.engine.channels[1].bus, bus)
        self.request("stop", 1)
        self.state({"IDLE"}, 1)
        self.request("disconnect", 1)
        self.state({"OFFLINE"}, 1)
        self.assertFalse(bus.closed)
        self.assertTrue(bus.thread.is_alive())
        self.assertEqual(self.view(2)["state"], "RUNNING")
        time.sleep(.2)
        self.assertEqual(self.view(2)["state"], "RUNNING")

    def test_shared_bus_protocol_failure_stops_all_active_channels(self):
        self.run_manual(1)
        self.run_manual(2)
        self.request("demo_fault", 1, kind="bad reply")
        self.state({"STOPPING", "FAULT"}, 1, timeout=2)
        self.state({"STOPPING", "FAULT"}, 2, timeout=2)
        self.request("demo_fault", 1, kind="")
        self.state({"FAULT"}, 1)
        self.state({"FAULT"}, 2)
        self.assertTrue(self.view(1)["stop_confirmed"])
        self.assertTrue(self.view(2)["stop_confirmed"])

    def test_shutdown_flushes_recording_and_joins_all_workers(self):
        self.run_manual()
        reader, bus = self.engine.channels[1].reader, self.engine.channels[1].bus
        self.engine.shutdown(timeout=15)
        self.assertTrue(self.engine.closed.is_set())
        for thread in (self.engine.thread, reader.thread, bus.thread, self.engine.store.thread):
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.engine.close_error, "")
        with app.database_transaction(self.engine.store.db_path) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM pressure").fetchone()[0], 0)
            self.assertGreater(db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0], 0)
            self.assertGreater(db.execute("SELECT COUNT(*) FROM events WHERE message='Session ended'").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.engine.plant.lock:
            self.assertEqual(self.engine.plant.channels[1]["setpoint"], 0)
            self.assertFalse(self.engine.plant.channels[1]["on"])

    def test_reconnect_and_new_session_preserve_previous_measurements(self):
        self.run_manual()
        self.request("stop")
        self.state({"IDLE"})
        self.request("disconnect")
        self.state({"OFFLINE"})
        path = self.engine.store.db_path
        self.connect()
        self.engine.shutdown(timeout=15)
        with app.database_transaction(path) as db:
            pressure_before = db.execute("SELECT COUNT(*) FROM pressure").fetchone()[0]
            reconnects = db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'Connecting%'").fetchone()[0]
        self.assertGreater(pressure_before, 0)
        self.assertEqual(reconnects, 2)
        second = app.Engine(self.configs, self.root, demo=True)
        try:
            self.assertNotEqual(second.store.db_path, path)
            self.assertTrue(path.exists())
        finally:
            second.shutdown(timeout=15)
        with app.database_transaction(path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pressure").fetchone()[0], pressure_before)

    def test_recording_failure_forces_stop(self):
        self.run_manual()
        self.engine.store.error = "Injected recording failure"
        self.engine.store.failed.set()
        self.state({"FAULT"})
        self.assertIn("Recording failed", self.view()["message"])
        self.assertEqual(self.view()["flow_acknowledged"], 0)
        with self.engine.plant.lock:
            self.assertFalse(self.engine.plant.channels[1]["on"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
