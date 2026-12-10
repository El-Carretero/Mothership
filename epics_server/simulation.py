"""Injected camera/DG simulators for the UNMODIFIED temporal acquisition executor.

Frames are deliberately 128x96 Mono12Packed: timing/ordering tests, not a
benchmark or verification of 780x580 physical cameras.
"""
import queue
import threading
import time
import numpy as np
from temporal_v162.run_continuous import IDS
from temporal_v162.packed_storage import PackedWriter


def pack12(image):
    flat = image.reshape(-1).astype(np.uint16)
    out = np.empty(flat.size * 3 // 2, dtype=np.uint8)
    out[0::3] = flat[0::2] >> 4
    out[1::3] = (flat[1::2] & 15) << 4 | (flat[0::2] & 15)
    out[2::3] = flat[1::2] >> 4
    return out.tobytes()


def unpack12(payload, width, height):
    src = np.frombuffer(payload, dtype=np.uint8).astype(np.uint16)
    out = np.empty(src.size * 2 // 3, dtype=np.uint16)
    out[0::2] = (src[0::3] << 4) | (src[1::3] & 15)
    out[1::2] = (src[2::3] << 4) | (src[1::3] >> 4)
    return out.reshape(height, width)


class SimRig:
    def __init__(self, cancel, fault='', progress=lambda **kw: None):
        self.cancel, self.fault, self.progress = cancel, fault, progress
        self.camera_started = threading.Event()
        self.valves_started = threading.Event()
        self.dg = SimDG(self)
        self.received = dict.fromkeys(IDS, 0)

    def pair(self, cameras, fps, frame_count, **options):
        return SimPair(self, cameras, fps, frame_count)

    def writer(self, root):
        rig = self
        class SimWriter(PackedWriter):
            def save(self, frame, metadata):
                if rig.fault == 'disk failure' and self.entries >= 16:
                    raise OSError('Injected disk write failure')
                super().save(frame, metadata)
        return SimWriter(root)


class SimDG:
    def __init__(self, rig):
        self.rig = rig
        self.connected = False
        self.stage = None
        self.last_trigger = None
        self.valve_trigger = None
        self.trace = []
        self.trials = 0

    def connect(self):
        self.connected = True
        return 'SIMULATED DG645; no socket or VISA session'

    def configure_camera_start(self, timing):
        self.stage = 'camera_start'
        return dict(simulated=True, timing=timing)

    def configure_valves(self, timing):
        self.stage = 'valves'
        return dict(simulated=True, timing=timing, count=self.trials)

    def fire_once(self, before_trigger):
        before_trigger()
        if self.rig.cancel.is_set(): raise InterruptedError('Stop requested before trigger')
        self.last_trigger = dict(stage=self.stage, status='sent', sent_monotonic=time.monotonic(), trigger_count=1, configured_valve_pulses=self.trials)
        self.trace.append(dict(self.last_trigger))
        if self.stage == 'camera_start': self.rig.camera_started.set()
        else:
            self.valve_trigger = dict(self.last_trigger)
            self.rig.valves_started.set()
            self.rig.progress(phase='ACQUIRING', valve_triggered=True)
            if self.rig.fault == 'trigger uncertain':
                self.last_trigger['status'] = 'uncertain'
                raise TimeoutError('Injected uncertain trigger receipt; never retry')
        return dict(self.last_trigger)

    def wait_idle(self, timeout): return dict(idle=True, insr=8, simulated=True)
    def disarm_idle(self): self.trace.append(dict(event='disarmed', simulated=True))
    def close(self): self.connected = False


class SimPair:
    def __init__(self, rig, cameras, fps, frame_count):
        self.rig, self.fps, self.frame_count = rig, fps, frame_count
        self._queue = queue.Queue(1024)
        self.stop_event = threading.Event()
        self.errors = []
        self.info = [dict(id=cid, role=role, simulated=True, width=128, height=96) for role, cid in IDS.items()]
        self.thread = None

    def __enter__(self): return self
    def __exit__(self, *args): self.stop()
    def arm(self, quiet_seconds):
        self.thread = threading.Thread(target=self.produce, name='SIM camera pair')
        self.thread.start()
    def verify_waiting_for_trigger(self):
        if self.rig.camera_started.is_set(): raise RuntimeError('Camera already triggered')
    def produce(self):
        try:
            while not self.rig.camera_started.wait(.01):
                if self.stop_event.is_set(): return
            start = time.monotonic()
            yy, xx = np.mgrid[:96, :128]
            carrier = 2*np.pi*(xx/12 + yy/80)
            cell = np.exp(-((xx-64)**2 + (yy-48)**2)/500)
            for index in range(self.frame_count):
                if self.stop_event.wait(max(0, start+index/self.fps-time.monotonic())): return
                if self.rig.fault == 'camera loss' and index == 8: raise RuntimeError('Injected incomplete camera frame')
                phase = .7*cell if self.rig.valves_started.is_set() else 0
                image = np.clip(1900+1500*np.cos(carrier+phase), 0, 4095).astype(np.uint16)
                pixels = pack12(image)
                for role in IDS:
                    self._queue.put(dict(role=role, index=index, frame_id=1001+index,
                        timestamp=int(index/self.fps*1e9), timestamp_tick_hz=1e9,
                        host_monotonic=time.monotonic(), status='Complete', image=pixels,
                        width=128, height=96, pixel_format='Mono12Packed', bit_depth=12, simulated=True), timeout=.5)
                    self.rig.received[role] = index+1
                self.rig.progress(received=dict(self.rig.received))
        except Exception as exc: self.errors.append(str(exc))
    def get(self, timeout): return self._queue.get(timeout=timeout)
    def check_errors(self):
        if self.errors: raise RuntimeError(self.errors[0])
    def health(self): return dict(errors=list(self.errors), simulated=True)
    def drain_pending(self):
        while not self._queue.empty(): yield self._queue.get_nowait()
    def stop(self):
        self.stop_event.set()
        if self.thread: self.thread.join(2)
