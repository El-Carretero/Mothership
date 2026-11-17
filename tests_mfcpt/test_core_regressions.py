"""Regression tests for output lifecycle, recording and empirical protocol limits."""
import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import Mock
from concurrent.futures import Future
import importlib.util
from pathlib import Path
import tempfile
import threading
import time
import unittest
import sys

APP_PATH = Path(__file__).resolve().parents[1] / 'app_core.py'
spec = importlib.util.spec_from_file_location('mfcpt_regression_core', APP_PATH)
app = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app
spec.loader.exec_module(app)


class MemoryStore:
    def __init__(self, root):
        self.directory = Path(root) / 'memory-session'
        self.directory.mkdir(exist_ok=True)
        self.failed = threading.Event()
        self.error = ''
        self.events = []
        self.records = []
    def event(self, *args, **kwargs): self.events.append((args, kwargs))
    def wire(self, *args, **kwargs): pass
    def pressure(self, *args): return True
    def telemetry(self, values): self.records.append(values); return True
    def put(self, *args): return True
    def close(self): return True


def configs(**overrides):
    result = [app.ChannelConfig(index=i, name=f'CH{i}', enabled=i == 1,
                                cpt_port=f'COM{i + 3}', mfc_channel=i) for i in (1, 2, 3)]
    result[0] = dataclasses.replace(result[0], **overrides)
    return result


def wait_until(test, predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate(): return
        time.sleep(.02)
    test.fail('Timed out waiting for expected coordinator state')


class CoreRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.engines = []
    def tearDown(self):
        for engine in self.engines:
            if not engine.closed.is_set(): engine.shutdown()
        self.temp.cleanup()
    def engine(self, cfgs=None):
        engine = app.Engine(cfgs or configs(), self.root, demo=True, store=MemoryStore(self.root))
        self.engines.append(engine)
        return engine

    def test_pressure_limited_map_is_not_reported_as_completed_scan(self):
        cfg = dataclasses.replace(app.ChannelConfig(), scan_step=20, scan_max_flow=60).validate()
        scan = app.ScanState(cfg)
        scan.points = [{"flow": f, "pressure_mbar": p, "stable": True}
                       for f, p in ((0, 10), (20, 20), (40, 30))]
        scan.finished = True
        engine = object.__new__(app.Engine)
        engine.store = MemoryStore(self.root)
        engine.maps = app.MapRepository(self.root)
        engine.demo = True
        engine.event = Mock()
        engine._halt = Mock()
        engine.file_jobs = []
        rt = app.RuntimeChannel(cfg, state="SCANNING", scan=scan)
        with app.ThreadPoolExecutor(max_workers=1) as engine.file_worker:
            saved_future = engine._finish_scan(rt)
            while engine.file_jobs:
                for work, *_ in list(engine.file_jobs): work.result(3)
                engine._poll_files()
        saved_future.result()
        self.assertEqual(len(rt.mapping.points), 3)
        self.assertIn("pressure limit; 3/4 points; map save pending", engine._halt.call_args.args[1])
        self.assertTrue(any("partial map saved" in str(call) for call in engine.event.call_args_list))
        saved = json.loads(next(engine.store.directory.glob('scan_ch1_*.json')).read_text(encoding='utf-8'))
        self.assertFalse(saved['completed'])
        self.assertEqual(saved['stop_reason'], 'pressure_limit')

    def test_unknown_cpt_zero_status_does_not_refresh_pressure(self):
        parser = app.CPTParser(app.ChannelConfig(), required_run=1)
        frame = bytes.fromhex('79 00 00 00 00 00')
        self.assertEqual(parser.feed(frame * 10, wall=100., mono=50.), [])
        self.assertEqual(parser.status_frames, 10)
        self.assertEqual(parser.seq, 0)
        self.assertFalse(parser.confirmed)

    def test_cpt_zero_status_requires_explicit_calibrated_profile(self):
        cfg = dataclasses.replace(app.ChannelConfig(), cpt_zero_status_is_measurement=True)
        parser = app.CPTParser(cfg, required_run=1)
        values = parser.feed(bytes.fromhex('79 00 00 00 00 00'))
        self.assertEqual([p.value for p in values], [0.])
        self.assertNotEqual(cfg.signature(), app.ChannelConfig().signature())

    def test_pressure_framing_resynchronizes_and_keeps_valid_timestamp(self):
        parser = app.CPTParser(app.ChannelConfig(), required_run=2)
        frame = bytes.fromhex('7A FF 00 1F BF 00')  # count 8000 -> 200 legacy units
        self.assertEqual(parser.feed(b'noise' + frame[:3], wall=5., mono=2.), [])
        rows = parser.feed(frame[3:] + frame, wall=6., mono=3.)
        self.assertEqual([p.value for p in rows], [200., 200.])
        self.assertTrue(all(p.mono == 3. for p in rows))

    def test_scan_rejects_tiny_step_before_building_huge_grid(self):
        cfg = dataclasses.replace(app.ChannelConfig(), scan_step=1e-12)
        with self.assertRaises(app.ValidationError): app.ScanState(cfg)

    def test_scan_starts_at_requested_flow_and_includes_endpoint(self):
        cfg = dataclasses.replace(app.ChannelConfig(), scan_min_flow=150, scan_step=50, scan_max_flow=1000).validate()
        scan = app.ScanState(cfg)
        self.assertEqual(scan.grid, list(range(150, 1001, 50)))
        self.assertEqual(scan.desired, 150)
        self.assertEqual(app.ScanState(dataclasses.replace(cfg, scan_max_flow=975)).grid[-2:], [950, 975])

    def test_scan_rejects_invalid_start_flow(self):
        for start in (-1, 1000, 1001):
            with self.subTest(start=start), self.assertRaises(app.ValidationError):
                dataclasses.replace(app.ChannelConfig(), scan_min_flow=start).validate()

    def test_first_scan_ramp_deadline_accounts_for_nonzero_start(self):
        cfg = dataclasses.replace(app.ChannelConfig(), scan_min_flow=150, scan_step=50, slew_per_second=1).validate()
        scan = app.ScanState(cfg)
        p = app.PressureSample(1, 100., 10., 0.)
        self.assertEqual(scan.update(p, 0., None, 10.), 'ramping')
        self.assertEqual(scan.update(p, 0., None, 130.), 'ramping')
        with self.assertRaisesRegex(app.ControlError, 'deadline'):
            scan.update(p, 0., None, 216.)

    def test_scan_unacknowledged_ramp_has_deadline(self):
        scan = app.ScanState(app.ChannelConfig())
        p = app.PressureSample(1, 100., 10., 0.)
        self.assertEqual(scan.update(p, 100., None, 10.), 'ramping')
        with self.assertRaisesRegex(app.ControlError, 'deadline'):
            scan.update(p, 100., None, 101.)
        self.assertEqual(scan.points, [])

    def test_saved_operating_values_are_restored_without_starting_output(self):
        first = self.engine()
        first.request('apply', 1, mode='MANUAL', target='123.5', manual='67.8').result(2)
        first.shutdown()
        second = self.engine()
        wait_until(self, lambda: bool(second.snapshot()))
        view = second.snapshot()[1]
        self.assertEqual((view['mode'], view['configured_target'], view['manual']), ('MANUAL', 123.5, 67.8))
        self.assertEqual(view['state'], 'OFFLINE')
        self.assertFalse(second.plant.channels[1]['on'])
        self.assertTrue((self.root / 'demo_runtime_settings.json').exists())
        self.assertFalse((self.root / 'runtime_settings.json').exists())

    def test_small_demo_mfc_range_constructs_valid_mapping(self):
        engine = self.engine(configs(flow_max=100., scan_max_flow=100.))
        self.assertIsNotNone(engine.channels[1].mapping)
        self.assertEqual(engine.channels[1].mapping.points[-1], (22., 100.))

    def test_request_after_shutdown_resolves_immediately_as_error(self):
        engine = self.engine()
        engine.shutdown()
        future = engine.request('connect', 1)
        self.assertTrue(future.done())
        with self.assertRaises(app.ControlError): future.result()

    def test_cancelled_ui_requests_do_not_crash_coordinator(self):
        engine = self.engine()
        cancelled = 0
        for _ in range(200):
            request = engine.request('apply', 1, mode='MANUAL', target=20., manual=0.)
            cancelled += request.cancel()
        self.assertGreater(cancelled, 0)
        engine.request('apply', 1, mode='MANUAL', target=30., manual=0.).result(3)
        self.assertFalse(engine.closed.is_set())
        self.assertEqual(engine.channels[1].target, 30.)

    def test_connect_turns_existing_output_off_before_ready(self):
        engine = self.engine()
        engine.plant.exchange('SS1 200')
        engine.plant.exchange('SF1 1')
        engine.request('connect', 1).result(2)
        wait_until(self, lambda: engine.snapshot().get(1, {}).get('state') == 'IDLE')
        view = engine.snapshot()[1]
        self.assertFalse(engine.plant.channels[1]['on'])
        self.assertTrue(view['stop_confirmed'])
        self.assertLessEqual(abs(view['flow_actual']), engine.channels[1].cfg.zero_tolerance)

    def test_stop_requires_flow_reading_after_off_ack(self):
        engine = app.Engine.__new__(app.Engine)
        engine.store = MemoryStore(self.root)
        engine.event = lambda *args, **kwargs: None
        cfg = app.ChannelConfig()
        rt = app.RuntimeChannel(cfg, controller=app.PressureController(cfg))
        now = time.monotonic()
        rt.latest.publish(app.PressureSample(1, time.time(), now, 0.))
        rt.state = 'STOPPING'
        rt.stop_ack_zero = rt.stop_ack_off = True
        rt.stop_zero_mono = now - .02
        rt.stop_off_mono = now - .01
        rt.flow_actual = 0.
        rt.flow_mono = now - .03  # Old RF was zero; does not verify the new stop.
        rt.stop_deadline = now + 5.
        rt.next_poll = float('inf')
        rt.stop_attempts = 3
        rt.bus = type('Bus', (), {'fault_epoch': 0, 'fault_reason': ''})()
        engine._tick_channel(rt, now, .05)
        self.assertEqual(rt.state, 'STOPPING')
        rt.flow_mono = time.monotonic()
        engine._tick_channel(rt, time.monotonic(), .05)
        self.assertEqual(rt.state, 'IDLE')

    def test_repeated_stop_preserves_verification_deadline(self):
        engine = self.engine()
        engine.request('connect', 1).result(2)
        wait_until(self, lambda: engine.snapshot().get(1, {}).get('state') == 'IDLE')
        rt = engine.channels[1]
        # Direct call while coordinator is quiescent; same manager action as Stop.
        engine._halt(rt)
        deadline = rt.stop_deadline
        engine._halt(rt, 'again')
        self.assertEqual(rt.stop_deadline, deadline)

    def test_disconnect_does_not_block_control_coordinator(self):
        cfgs = configs()
        cfgs[1] = dataclasses.replace(cfgs[1], enabled=True)
        engine = self.engine(cfgs)
        engine.request('connect', 1).result(2)
        engine.request('connect', 2).result(2)
        wait_until(self, lambda: engine.snapshot().get(1, {}).get('state') == 'IDLE')
        wait_until(self, lambda: engine.snapshot().get(2, {}).get('state') == 'IDLE')
        engine.request('apply', 2, mode='MANUAL', target=25., manual=50.).result(2)
        engine.request('start', 2).result(2)
        wait_until(self, lambda: engine.snapshot().get(2, {}).get('state') == 'RUNNING')
        before_flow = engine.channels[2].flow_mono
        rt = engine.channels[1]
        original_close = rt.reader.close
        release = threading.Event()
        def slow_close(timeout=3):
            release.wait(1)
            original_close(timeout)
        rt.reader.close = slow_close
        try:
            start = time.monotonic()
            engine.request('disconnect', 1).result(.5)
            self.assertLess(time.monotonic() - start, .5)
            engine.request('apply', 2, mode='MANUAL', target=25., manual=0.).result(.5)
            self.assertEqual(rt.state, 'DISCONNECTING')
            self.assertIn(('DEMO', 1), engine.owners)
            wait_until(self, lambda: engine.channels[2].flow_mono > before_flow, .5)
            self.assertEqual(engine.snapshot()[2]['state'], 'RUNNING')
        finally: release.set()
        wait_until(self, lambda: engine.snapshot().get(1, {}).get('state') == 'OFFLINE')
        self.assertNotIn(('DEMO', 1), engine.owners)

    def test_plain_decimal_setpoint_does_not_use_scientific_notation(self):
        store = MemoryStore(self.root)
        seen = []
        class Transport:
            def exchange(self, command, cancel): seen.append(command); return 'OK'
            def close(self): pass
            def request_cancel(self): pass
        bus = app.NEXBus(Transport(), app.ChannelConfig(), store)
        try:
            bus.submit(1, 'SS', .000012, threading.Event()).result(1)
        finally: bus.close()
        self.assertEqual(seen, ['SS1 0.000012'])

    def test_recording_close_flushes_accepted_values_and_rejects_new_values(self):
        store = app.SessionStore(self.root, configs(), demo=True)
        for i in range(100):
            self.assertTrue(store.pressure(1, app.PressureSample(i, 100. + i, 50. + i, float(i))))
        self.assertTrue(store.close())
        self.assertFalse(store.pressure(1, app.PressureSample(101, 201., 151., 1.)))
        with app.database_transaction(store.db_path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM pressure').fetchone()[0], 100)


if __name__ == '__main__': unittest.main()
