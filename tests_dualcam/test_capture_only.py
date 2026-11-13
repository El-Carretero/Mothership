"""Actual VmbPy 1.2.3 Frame/ctypes ABI, simulated VmbC transport (no device).

These tests execute the new adapter, not the older high-level camera mock.
"""
import ctypes
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
try:
    import vmbpy
    from vmbpy.c_binding import VmbFrame, VmbFrameFlags, VmbHandle
except ImportError as exc:
    raise unittest.SkipTest(f"Vimba X / VmbPy required for native SDK tests: {exc}")
from dualcam.capture_only import CaptureOnlyStream


class NativeTransport:
    def __init__(self, fail=None):
        self.calls, self.buffers, self.queued = [], [], []
        self.fail, self.failed = fail, False
        self.active = False
        self.software_starts = 0
        self.camera = SimpleNamespace(
            _disconnected=False,
            get_access_mode=lambda: vmbpy.AccessMode.Full,
            get_streams=lambda: (self.stream,),
            get_feature_by_name=self.feature,
        )
        self.stream = SimpleNamespace(_handle=VmbHandle(23), is_streaming=lambda: False,
                                      get_all_features=lambda: ())

    def feature(self, name):
        def run():
            self.calls.append(name)
            if name == 'AcquisitionStart':
                self.software_starts += 1
                self.emit(1)  # Reproduce the observed legacy-Manta command behavior.
            elif name != 'AcquisitionAbort':
                raise AssertionError(name)
        return SimpleNamespace(run=run)

    def call(self, name, *args):
        self.calls.append(name)
        if name == self.fail and not self.failed:
            self.failed = True
            raise RuntimeError('injected ' + name)
        if name == 'VmbPayloadSizeGet':
            args[1]._obj.value = 8
        elif name == 'VmbFrameAnnounce':
            self.buffers.append(ctypes.cast(args[1], ctypes.POINTER(VmbFrame)))
        elif name == 'VmbCaptureFrameQueue':
            self.queued.append((ctypes.cast(args[1], ctypes.POINTER(VmbFrame)), args[2]))
        elif name == 'VmbCaptureStart':
            self.active = True
        elif name == 'VmbCaptureEnd':
            self.active = False
        elif name == 'VmbCaptureQueueFlush':
            self.queued.clear()
        elif name == 'VmbFrameRevoke':
            pass
        else:
            raise AssertionError(name)

    def emit(self, fid):
        if not self.active or not self.queued:
            return
        ptr, callback = self.queued.pop(0)
        raw = ptr.contents
        raw.width, raw.height = 4, 2
        raw.pixelFormat = vmbpy.PixelFormat.Mono8
        raw.receiveStatus = vmbpy.FrameStatus.Complete
        raw.receiveFlags = VmbFrameFlags.Dimension | VmbFrameFlags.FrameID | VmbFrameFlags.Timestamp
        raw.frameID, raw.timestamp, raw.imageSize = fid, fid * 20000000, 8
        ctypes.memmove(raw.buffer, bytes(range(8)), 8)
        callback(VmbHandle(7), self.stream._handle, ptr)


class TestCaptureOnly(unittest.TestCase):
    def make(self, transport, handler=None, sdk=vmbpy):
        rows, errors, diagnostics = [], [], {}
        def receive(cam, stream, frame):
            rows.append((frame.get_id(), frame.get_timestamp(), frame.as_numpy_ndarray().copy()))
            stream.queue_frame(frame)
        cap = CaptureOnlyStream(transport.camera, sdk, handler or receive, errors.append, diagnostics)
        return cap, rows, errors, diagnostics

    def test_native_callback_requeue_and_no_camera_start(self):
        transport = NativeTransport()
        cap, rows, errors, d = self.make(transport)
        with patch('vmbpy.c_binding.call_vmb_c', transport.call):
            cap.start(3)
            self.assertEqual(rows, [])
            self.assertNotIn('AcquisitionStart', transport.calls)
            for i in range(1, 101): transport.emit(i)
            cap.stop()
        self.assertEqual([r[0] for r in rows], list(range(1, 101)))
        for _, _, pixels in rows:
            np.testing.assert_array_equal(pixels.ravel(), np.arange(8, dtype=np.uint8))
        self.assertEqual(errors, [])
        self.assertEqual(d['requeued'], 100)
        self.assertEqual(d['camera_acquisition_start_commands'], 0)
        self.assertTrue(d['cleanup_complete'])
        self.assertEqual(transport.calls.count('VmbFrameRevoke'), 3)
        self.assertLess(transport.calls.index('VmbCaptureEnd'), transport.calls.index('VmbFrameRevoke'))

    def test_actual_sdk_final_state_causes_software_start_regression(self):
        from vmbpy.stream import _StateAcquiring
        transport = NativeTransport()
        cap, rows, errors, _ = self.make(transport)
        with patch('vmbpy.c_binding.call_vmb_c', transport.call):
            cap.start(3)
            self.assertEqual(rows, [])
            # Execute the actual installed SDK state, not a replacement function.
            _StateAcquiring(SimpleNamespace(cam=transport.camera)).enter()
            self.assertEqual(transport.software_starts, 1)
            self.assertEqual(len(rows), 1)
            cap.stop()
        self.assertEqual(errors, [])

    def test_partial_prepare_failures_release_every_announced_buffer(self):
        for failure in ('VmbFrameAnnounce', 'VmbCaptureFrameQueue', 'VmbCaptureStart'):
            with self.subTest(failure=failure):
                transport = NativeTransport(failure)
                cap, _, _, _ = self.make(transport)
                with patch('vmbpy.c_binding.call_vmb_c', transport.call):
                    with self.assertRaisesRegex(RuntimeError, 'injected'):
                        cap.start(3)
                    cap.stop()
                self.assertNotIn('AcquisitionStart', transport.calls)
                self.assertEqual(transport.calls.count('VmbFrameRevoke'), len(transport.buffers))

    def test_failed_capture_end_does_not_release_live_buffers(self):
        transport = NativeTransport('VmbCaptureEnd')
        cap, _, _, d = self.make(transport)
        with patch('vmbpy.c_binding.call_vmb_c', transport.call):
            cap.start(3)
            with self.assertRaisesRegex(RuntimeError, 'restart the application'): cap.stop()
        self.assertEqual(len(cap.frames), 3)
        self.assertNotIn('VmbFrameRevoke', transport.calls)
        self.assertFalse(d['cleanup_complete'])

    def test_callback_exception_is_reported_and_stop_blocks_late_callbacks(self):
        transport = NativeTransport()
        def failing(*_): raise RuntimeError('handler failure')
        cap, _, errors, _ = self.make(transport, failing)
        with patch('vmbpy.c_binding.call_vmb_c', transport.call):
            cap.start(3)
            transport.emit(1)
            ptr, cb = transport.queued[0]
            cap.stop()
            cb(VmbHandle(7), transport.stream._handle, ptr)
        self.assertEqual(len(errors), 1)
        self.assertIn('handler failure', errors[0])

    def test_wrong_sdk_version_never_uses_high_level_fallback(self):
        transport = NativeTransport()
        cap, _, _, _ = self.make(transport, sdk=SimpleNamespace(__version__='99.0'))
        with self.assertRaisesRegex(RuntimeError, 'requires VmbPy 1.2.3'): cap.start()
        self.assertEqual(transport.calls, [])

    def test_two_camera_pair_uses_real_adapter_and_waits_for_external_event(self):
        from test_cameras import setup_sdk, CONFIG, Feature
        from dualcam.cameras import MantaPair
        _, system, a, b = setup_sdk()
        system.capture_factory = CaptureOnlyStream
        sdk = SimpleNamespace(**{name:getattr(vmbpy,name) for name in
                              ('__version__','Frame','AllocationMode','PixelFormat','FrameStatus')},
                              VmbSystem=SimpleNamespace(get_instance=lambda:system))
        transports = [NativeTransport(), NativeTransport()]
        for i,(cam,transport) in enumerate(zip((a,b),transports)):
            transport.stream._handle = VmbHandle(23+i)
            original = cam.get_feature_by_name
            cam.get_feature_by_name = lambda name, original=original,t=transport: (
                t.feature(name) if name in ('AcquisitionAbort','AcquisitionStart') else original(name))
            cam.get_streams = lambda t=transport:(t.stream,)
            cam.features['Width'] = Feature(4,(1,4))
            cam.features['Height'] = Feature(2,(1,2))
            cam.formats=[vmbpy.PixelFormat.Mono8]
        def native_call(name,*args):
            return transports[args[0].value-23].call(name,*args)
        configs=[dict(c,pixel_format='Mono8') for c in CONFIG]
        with patch('dualcam.cameras._load_sdk',return_value=sdk), \
             patch('vmbpy.c_binding.call_vmb_c',native_call):
            with MantaPair(configs,50,3) as pair:
                pair.arm()
                self.assertEqual(pair.health()['received'],dict(nomarski=0,mach_zehnder=0))
                self.assertTrue(pair.info['pretrigger_quiet_check_seconds']>=.25)
                for i in range(1,4):
                    for t in transports:t.emit(i)
                frames=[pair.get(timeout=.1) for _ in range(6)]
                self.assertEqual(sorted(f['index'] for f in frames),[0,0,1,1,2,2])
                self.assertEqual({f['role'] for f in frames},{'nomarski','mach_zehnder'})
        for t in transports:
            self.assertNotIn('AcquisitionStart',t.calls)
            self.assertEqual(t.calls.count('VmbFrameRevoke'),16)


if __name__ == '__main__': unittest.main()
