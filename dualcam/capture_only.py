"""Host capture for hardware AcquisitionStart on legacy Manta GigE cameras.

VmbPy.start_streaming() also runs the CAMERA AcquisitionStart command. On the
reported G-046B firmware this starts images without the external edge. Use the
VmbC buffer/capture API only, preserving VmbPy Frame conversion and ownership.
No monkey-patching of the SDK, access modes, or camera features is performed.

The two internal accessors (_handle and _frame_handle_accessor) are isolated
here and restricted to the inspected VmbPy 1.2.3 ABI. Other versions fail closed.
"""
from __future__ import annotations

import threading
import time
from ctypes import byref, sizeof


# If native cleanup fails, C may still own these pointers. Never free them while
# the DLL may reference them. A failed cleanup requires restarting the process.
_PINNED_AFTER_CLEANUP_FAILURE = []


def _bindings(sdk):
    if sdk.__version__ != '1.2.3':
        raise RuntimeError('Capture-only acquisition requires VmbPy 1.2.3; found '
                           + str(sdk.__version__) + '. No AcquisitionStart fallback was used.')
    from vmbpy.c_binding import call_vmb_c, VmbUint32
    from vmbpy.c_binding.vmb_c import FRAME_CALLBACK_TYPE
    from vmbpy.stream import _frame_handle_accessor
    from types import SimpleNamespace
    return SimpleNamespace(call=call_vmb_c, uint32=VmbUint32, callback=FRAME_CALLBACK_TYPE,
                           frame_handle=_frame_handle_accessor, Frame=sdk.Frame,
                           allocation=sdk.AllocationMode.AnnounceFrame)


class CaptureOnlyStream:
    def __init__(self, cam, sdk, handler, on_error, diagnostics):
        self.cam, self.sdk = cam, sdk
        self.handler, self.on_error, self.diagnostics = handler, on_error, diagnostics
        self.frames = []
        self.announced = []
        self.callback = None
        self.stream = None
        self.capture_started = False
        self.stopping = threading.Event()
        self.callback_lock = threading.RLock()
        self.cleanup_done = False
        self.binding = None
        diagnostics.update(backend='VmbC_capture_only', camera_acquisition_start_commands=0,
                           camera_commands=[], events=[], callbacks=0, requeued=0)

    def _record(self, operation):
        self.diagnostics['events'].append({'operation': operation, 'monotonic': time.monotonic()})

    def _call(self, operation, *args):
        self._record(operation)
        return self.binding.call(operation, *args)

    def _abort_camera(self):
        self._record('AcquisitionAbort')
        self.diagnostics['camera_commands'].append('AcquisitionAbort')
        self.cam.get_feature_by_name('AcquisitionAbort').run()

    def start(self, buffer_count=16):
        if self.binding is not None:
            raise RuntimeError('CaptureOnlyStream is single-use')
        self.binding = _bindings(self.sdk)
        streams = self.cam.get_streams()
        if len(streams) != 1:
            raise RuntimeError('Expected one Manta stream, found ' + str(len(streams)))
        self.stream = streams[0]
        if self.stream.is_streaming():
            raise RuntimeError('Camera stream is already active')
        self.handle = self.stream._handle
        # This is a STOP command, not a software start. Clear an earlier run
        # before preparing receive buffers, including after a failed capture.
        self._abort_camera()
        alignment = self._stream_int('StreamBufferAlignment', 1)
        buffer_count = max(buffer_count, self._stream_int('StreamAnnounceBufferMinimum', 1))
        if not 1 <= buffer_count <= 256 or alignment < 1:
            raise RuntimeError('Invalid stream buffer requirements')
        payload = self.binding.uint32(0)
        self._call('VmbPayloadSizeGet', self.handle, byref(payload))
        if not 1 <= payload.value <= 128 * 1024 * 1024:
            raise RuntimeError('Invalid stream payload size: ' + str(payload.value))
        self.frames = [self.binding.Frame(payload.value, self.binding.allocation, alignment)
                       for _ in range(buffer_count)]
        self.callback = self.binding.callback(self._on_frame)
        try:
            for frame in self.frames:
                raw = self.binding.frame_handle(frame)
                self._call('VmbFrameAnnounce', self.handle, byref(raw), sizeof(raw))
                self.announced.append(frame)
            # Queue before CaptureStart, as VmbPy 1.2.3 itself does. Deliberately
            # omit its final state, which executes AcquisitionStart.run().
            for frame in self.frames:
                raw = self.binding.frame_handle(frame)
                self._call('VmbCaptureFrameQueue', self.handle, byref(raw), self.callback)
            self.capture_started = True  # Also clean a partially successful start.
            self._call('VmbCaptureStart', self.handle)
            self.diagnostics['prepared_monotonic'] = time.monotonic()
        except BaseException:
            try:
                self.stop()
            except Exception as cleanup:
                self.diagnostics['cleanup_error'] = str(cleanup)
            raise

    def _stream_int(self, name, default):
        # Missing optional features use the same defaults as VmbPy. A present
        # but unreadable feature remains an error.
        features = {f.get_name(): f for f in self.stream.get_all_features()}
        return int(features[name].get()) if name in features else default

    def _on_frame(self, camera_handle, stream_handle, raw_ptr):
        try:
            with self.callback_lock:
                if self.stopping.is_set():
                    return
                raw = raw_ptr.contents
                frame = next((f for f in self.frames
                              if self.binding.frame_handle(f).buffer == raw.buffer), None)
                if frame is None:
                    raise RuntimeError('SDK callback returned an unknown frame buffer')
                self.diagnostics['callbacks'] += 1
                self.handler(self.cam, self, frame)
        except BaseException as exc:
            # No Python exception may escape a ctypes callback unnoticed.
            self.on_error('capture-only callback: ' + str(exc))

    def queue_frame(self, frame):
        if self.stopping.is_set():
            return
        if not any(frame is own for own in self.frames):
            raise RuntimeError('Cannot queue a frame belonging to another stream')
        raw = self.binding.frame_handle(frame)
        self.binding.call('VmbCaptureFrameQueue', self.handle, byref(raw), self.callback)
        self.diagnostics['requeued'] += 1

    def stop(self):
        if self.cleanup_done:
            return
        self.cleanup_done = True
        self.stopping.set()
        if self.stream is None:
            return
        errors = []
        try:
            self._abort_camera()
        except Exception as exc:
            errors.append('AcquisitionAbort: ' + str(exc))
        can_release = True
        if self.capture_started:
            try:
                self._call('VmbCaptureEnd', self.handle)
                self.capture_started = False
            except Exception as exc:
                can_release = False
                errors.append('VmbCaptureEnd: ' + str(exc))
        try:
            self._call('VmbCaptureQueueFlush', self.handle)
        except Exception as exc:
            can_release = False
            errors.append('VmbCaptureQueueFlush: ' + str(exc))
        if can_release:
            for frame in self.announced:
                try:
                    raw = self.binding.frame_handle(frame)
                    self._call('VmbFrameRevoke', self.handle, byref(raw))
                except Exception as exc:
                    can_release = False
                    errors.append('VmbFrameRevoke: ' + str(exc))
        if can_release:
            self.announced.clear()
            self.frames.clear()
        else:
            _PINNED_AFTER_CLEANUP_FAILURE.append(self)
            errors.append('Native buffer ownership uncertain; restart the application')
        self.diagnostics['cleanup_complete'] = not errors
        if errors:
            self.diagnostics['cleanup_error'] = '; '.join(errors)
            raise RuntimeError(self.diagnostics['cleanup_error'])
