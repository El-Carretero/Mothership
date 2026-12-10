import json
import sys
from types import SimpleNamespace

import pytest

from epics_server import monitor


def run_cpt(tmp_path, monkeypatch, modes, *, allowed=True, fail_setup=False, wrong_identity=False, horizon=100):
    clock = SimpleNamespace(now=100.0, stopped=False)
    class Stop:
        def is_set(self): return clock.stopped or clock.now >= 100+horizon
        def wait(self, duration):
            clock.now += duration
            return self.is_set()
        def set(self): clock.stopped = True
    monkeypatch.setattr(monitor, 'time', SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    opened = []
    calls = []
    class Serial:
        in_waiting = 0
        def __init__(self, **kwargs): self.initialized = False; self.reads = 0
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def open(self):
            self.mode = modes[min(len(opened), len(modes)-1)]
            opened.append(self)
        def read(self, count):
            clock.now += .25
            if self.mode == 'streaming' or (self.initialized and self.mode != 'silent'):
                self.reads += 1
                if self.mode == 'drop' and self.reads > 2: raise OSError('USB removed')
                if self.mode == 'stall' and self.reads > 2: return b''
                if self.mode in ('good', 'streaming') and self.reads == 2: clock.stopped = True
                return bytes.fromhex('790000000000')*5
            return b''
    monkeypatch.setitem(sys.modules, 'serial', SimpleNamespace(Serial=Serial))
    monkeypatch.setattr(monitor, 'serial_ports', lambda: [dict(port='COM7', serial='c1',
        vid=0x0403 if wrong_identity else 0x10c4, pid=0xea60)])
    def initialize(ser, stop, wire):
        calls.append(clock.now)
        if fail_setup and len(calls) == 1: raise OSError('Initialization interrupted')
        ser.initialized = True
        return 38
    monkeypatch.setattr(monitor, 'initialize_cpt', initialize)
    config = tmp_path/'config.json'
    config.write_text(json.dumps(dict(channels=[dict(index=1, nex_serial='n1', cpt_serial='c1',
        mfc_channel=1, cpt_initialize=allowed, cpt_zero_status_is_measurement=True)], cameras=[])))
    runtime = monitor.MonitorRuntime(tmp_path/'data', config, start_workers=False)
    runtime.closed = Stop()
    try:
        runtime._cpt(runtime.config['channels'][0])
        return runtime.devices['cpt1'].copy(), opened, calls
    finally: runtime.close()


@pytest.mark.parametrize('failure', ['drop', 'stall'])
def test_cpt_recovers_after_usb_disconnect_or_silent_stream(tmp_path, monkeypatch, failure):
    state, opened, calls = run_cpt(tmp_path, monkeypatch, [failure, 'good'])
    assert len(opened) == 2 and len(calls) == 2
    assert calls[1]-calls[0] >= monitor.CPT_INITIALIZATION_COOLDOWN
    assert state['status'] == 'RECEIVING' and state['sample_count'] == 10
    assert state['value'] == 0 and state['connection_count'] == 2


def test_failed_initialization_is_retried_with_cooldown(tmp_path, monkeypatch):
    state, opened, calls = run_cpt(tmp_path, monkeypatch, ['good'], fail_setup=True)
    assert len(calls) == 2 and calls[1]-calls[0] >= monitor.CPT_INITIALIZATION_COOLDOWN
    assert state['status'] == 'RECEIVING'


def test_silent_device_does_not_get_initialization_storm(tmp_path, monkeypatch):
    state, opened, calls = run_cpt(tmp_path, monkeypatch, ['silent'], horizon=70)
    assert len(calls) == 3
    assert all(b-a >= monitor.CPT_INITIALIZATION_COOLDOWN for a, b in zip(calls, calls[1:]))
    assert state['value'] is None and state['sample_count'] == 0


@pytest.mark.parametrize('allowed', [False, True])
def test_streaming_sensor_needs_no_initialization(tmp_path, monkeypatch, allowed):
    state, opened, calls = run_cpt(tmp_path, monkeypatch, ['streaming'], allowed=allowed)
    assert not calls and len(opened) == 1 and state['status'] == 'RECEIVING'


def test_passive_mode_never_initializes_silent_sensor(tmp_path, monkeypatch):
    state, opened, calls = run_cpt(tmp_path, monkeypatch, ['silent'], allowed=False, horizon=10)
    assert not calls and len(opened) == 1 and state['status'] == 'PASSIVE_LISTEN'


def test_reconnect_never_opens_wrong_usb_device(tmp_path, monkeypatch):
    state, opened, calls = run_cpt(tmp_path, monkeypatch, ['good'], wrong_identity=True, horizon=10)
    assert not calls and not opened and state['status'] == 'CPT_UNAVAILABLE'
