"""Offline equipment simulator; real VmbPy pixel conversion, no hardware I/O.

Control fixtures implement vendor selector/enum semantics. DG commands pass
through the real Telnet parser into an in-memory byte stream. Each independent
camera producer reuses its native SDK buffer at the selected frame rate.
"""
from contextlib import contextmanager
import ctypes
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import numpy as np

from test_cameras import FakeCamera, FakeSystem, EnumFeature, Feature
from test_dg645 import Instrument, FakeSocket


def make_sdk(cameras):
    import vmbpy
    system = FakeSystem({c.camera_id: c for c in cameras})
    system.get_version = lambda: vmbpy.__version__
    return SimpleNamespace(VmbSystem=SimpleNamespace(get_instance=lambda: system),
                           PixelFormat=vmbpy.PixelFormat, FrameStatus=vmbpy.FrameStatus)


class NativeCamera(FakeCamera):
    def __init__(self, camera_id, *, fault=None, fault_index=12, real_time=True, seed=0):
        super().__init__(camera_id)
        try:
            import vmbpy
        except ImportError as exc:
            raise unittest.SkipTest(f"Vimba X / VmbPy required for native SDK tests: {exc}")
        self.formats = [vmbpy.PixelFormat.Mono12Packed, vmbpy.PixelFormat.Mono12, vmbpy.PixelFormat.Mono8]
        self.fmt = self.formats[0]
        self.fault, self.fault_index = fault, fault_index
        self.real_time, self.seed = real_time, seed
        self._halt = threading.Event()
        self._producer = None
        self.produced = 0
        self.producer_error = None
        self.expected_hashes = {}
        self.features['TriggerDelayAbs'] = Feature(0.0, (0.0, 1e6))
        self.features['SyncInSelector'] = EnumFeature('SyncIn1', choices=['SyncIn1', 'SyncIn2'])
        self.features['SyncInGlitchFilter'] = Feature(50000, (0, 50000))
        self.features['GevSCPSPacketSize'] = Feature(8228, (576, 9000))
        self.features['StreamFrameRateConstrain'] = Feature(False)
        self.features['BandwidthControlMode'] = EnumFeature('SCPD', choices=['SCPD','StreamBytesPerSecond'])

    def _node(self, name):
        from vmbpy.feature import EnumEntry
        from vmbpy.c_binding import VmbFeatureEnumEntry, VmbHandle
        raw = super().get_feature_by_name(name)
        def entry(value):
            return EnumEntry(VmbHandle(), name, VmbFeatureEnumEntry(name=str(value).encode(), intValue=0))
        class Node:
            def get_name(self):
                return name
            def get(self):
                value = raw.get()
                return entry(value) if isinstance(value, str) else value
            def set(self, value):
                raw.set(value)
            def __getattr__(self, attr):
                return getattr(raw, attr)
        class EnumNode(Node):
            def get_available_entries(self):
                return tuple(entry(v) for v in raw.get_available_entries())
        return EnumNode() if hasattr(raw, 'get_available_entries') else Node()

    def get_all_features(self):
        return tuple(self._node(n) for n in (*self.features, 'TriggerMode', 'TriggerSource', 'TriggerActivation'))

    def get_feature_by_name(self, name):
        return self._node(name)

    def stop_streaming(self):
        self.stopped = True
        self._halt.set()
        if self._producer is not None and self._producer is not threading.current_thread():
            self._producer.join(5)
            if self._producer.is_alive():
                raise RuntimeError('simulator producer did not stop')

    def trigger(self):
        self._producer = threading.Thread(target=self._produce, name='SIM-' + self.camera_id)
        self._producer.start()

    def _produce(self):
        try:
            import vmbpy
            from vmbpy.frame import Frame, AllocationMode
            from vmbpy.c_binding import VmbFrameFlags
            from dualcam.storage import pixel_checksum
            width, height = 780, 580
            bytes_per_pixel = {'Mono8':1, 'Mono12':2, 'Mono12Packed':1.5}[str(self.fmt)]
            frame = Frame(int(width*height*bytes_per_pixel), AllocationMode.AnnounceFrame)
            frame._frame.width, frame._frame.height = width, height
            frame._frame.pixelFormat = self.fmt
            frame._frame.receiveFlags = VmbFrameFlags.Dimension | VmbFrameFlags.FrameID | VmbFrameFlags.Timestamp
            frame._frame.receiveStatus = vmbpy.FrameStatus.Complete
            frame._frame.imageSize = frame._frame.bufferSize
            y,x = np.indices((height,width))
            # Exact FFT-bin carrier, smooth spatial phase, distinct role intensity.
            carrier = 2*np.pi*(x*48/width + y*6/height)
            profile = np.exp(-((x-390)/100)**2 - ((y-290)/120)**2)
            fps = self.features['AcquisitionFrameRateAbs'].value
            count = self.features['AcquisitionFrameCount'].value
            began = time.monotonic()
            for index in range(count):
                if self.real_time and self._halt.wait(max(0, began + index/fps - time.monotonic())):
                    return
                if self._halt.is_set():
                    return
                phase = (0 if index == 0 else .7 + .001*index) * profile
                pixels = np.rint(1800 + 1300*np.cos(carrier + phase) + self.seed % 5).astype(np.uint16)
                if str(self.fmt) == 'Mono8':
                    pixels = (pixels >> 4).astype(np.uint8)
                    payload = pixels
                elif str(self.fmt) == 'Mono12':
                    payload = pixels
                else:
                    pair = pixels.ravel().reshape(-1,2)
                    payload = np.empty((pair.shape[0],3), np.uint8)
                    payload[:,0] = pair[:,0] >> 4
                    payload[:,1] = ((pair[:,1] & 15) << 4) | (pair[:,0] & 15)
                    payload[:,2] = pair[:,1] >> 4
                self.expected_hashes[index] = pixel_checksum(pixels)
                ctypes.memmove(frame._buffer, payload.ctypes.data, payload.nbytes)
                frame._frame.frameID = 1000 + index
                frame._frame.timestamp = 1000000000 + int(index/fps*1e9)
                if self.fault == 'id_gap' and index >= self.fault_index:
                    frame._frame.frameID += 1
                if self.fault == 'incomplete' and index == self.fault_index:
                    frame._frame.receiveStatus = vmbpy.FrameStatus.Incomplete
                if self.fault == 'missing_first' and index == 0:
                    continue
                if self.fault == 'missing_last' and index == count-1:
                    continue
                if self.fault == 'timestamp_reversal' and index == self.fault_index:
                    frame._frame.timestamp = 1
                self.emit(frame)
                self.produced += 1
                # Emulate immediate driver buffer reuse; the app must own its copy.
                ctypes.memset(frame._buffer, 0xDD, frame._frame.bufferSize)
        except Exception as exc:
            self.producer_error = repr(exc)


@contextmanager
def simulated_hardware(*, fault=None, fault_index=12, real_time=True, seed=0):
    cameras = [NativeCamera('a', real_time=real_time, seed=seed),
               NativeCamera('b', fault=fault, fault_index=fault_index, real_time=real_time, seed=seed+1)]
    sdk = make_sdk(cameras)
    instrument = Instrument()
    command = instrument.command
    def dispatch(cmd):
        result = command(cmd)
        if cmd == '*TRG':
            for camera in cameras:
                camera.trigger()
        return result
    instrument.command = dispatch
    socket = FakeSocket(instrument)
    try:
        with patch('dualcam.cameras._load_sdk', return_value=sdk), \
             patch('dualcam.dg645.socket.create_connection', return_value=socket):
            yield cameras, instrument
    finally:
        for camera in cameras:
            camera.stop_streaming()
