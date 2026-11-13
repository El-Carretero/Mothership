"""SDK mocks exercise lifecycle, hardware gating, pixels, and data-loss errors."""
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from dualcam.cameras import CameraError, MantaPair, copy_mono_frame, enumerate_cameras


class Feature:
    def __init__(self, value, limits=None, choices=None):
        self.value, self.limits, self.choices = value, limits, choices

    def get(self):
        return self.value

    def set(self, value):
        if self.choices and value not in self.choices:
            raise ValueError(value)
        if self.limits and not self.limits[0] <= value <= self.limits[1]:
            raise ValueError(value)
        self.value = value

    def get_range(self):
        if self.limits is None:
            raise ValueError("not numeric")
        return self.limits


class EnumFeature(Feature):
    def get_available_entries(self):
        return self.choices


class TriggerFeature:
    def __init__(self, cam, node):
        self.cam, self.node = cam, node

    def get(self):
        return self.cam.triggers[self.cam.features["TriggerSelector"].get()][self.node]

    def set(self, value):
        self.cam.triggers[self.cam.features["TriggerSelector"].get()][self.node] = value


class FakeCamera:
    def __init__(self, camera_id, fail_start=False, acquisition_start=True):
        self.camera_id, self.fail_start = camera_id, fail_start
        self.opened = False
        self.stopped = False
        self.handler = None
        self.queued = 0
        self.formats = ["Mono12Packed", "Mono12", "Mono8"]
        self.fmt = "Mono8"
        selectors = ["FrameStart", "AcquisitionEnd"]
        if acquisition_start:
            selectors += ["AcquisitionStart"]
        self.features = {
            "TriggerSelector": EnumFeature("FrameStart", choices=selectors),
            "AcquisitionMode": EnumFeature("Continuous", choices=["Continuous", "MultiFrame"]),
            "AcquisitionFrameCount": Feature(1, (1, 65535)),
            "ExposureAuto": EnumFeature("Continuous", choices=["Continuous", "Off"]),
            "GainAuto": EnumFeature("Continuous", choices=["Continuous", "Off"]),
            "ExposureMode": EnumFeature("Timed", choices=["Timed", "TriggerWidth"]),
            "ExposureTimeAbs": Feature(35.0, (10.0, 1000000.0)),
            "Gain": Feature(0.0, (0.0, 24.0)),
            "Width": Feature(780, (8, 780)),
            "Height": Feature(580, (8, 580)),
            "StreamBytesPerSecond": Feature(115000000, (1000000, 124000000)),
            "AcquisitionFrameRateAbs": Feature(67.0, (1.0, 67.0)),
            "AcquisitionFrameRateLimit": Feature(67.0),
            "GevTimestampTickFrequency": Feature(1000000000),
        }
        self.triggers = {s: {"TriggerMode": "On", "TriggerSource": "Software",
                             "TriggerActivation": "FallingEdge"} for s in selectors}

    def __enter__(self):
        self.opened = True
        return self

    def __exit__(self, *args):
        self.opened = False

    def get_id(self):
        return self.camera_id

    def get_serial(self):
        return "serial-" + self.camera_id

    def get_model(self):
        return "Manta G-046B ASH PoE"

    def get_feature_by_name(self, name):
        if name in ("TriggerMode", "TriggerSource", "TriggerActivation"):
            return TriggerFeature(self, name)
        return self.features[name]

    def get_pixel_formats(self):
        return self.formats

    def set_pixel_format(self, fmt):
        self.fmt = fmt

    def get_pixel_format(self):
        return self.fmt

    def prepare_capture_only(self, handler, buffer_count):
        self.handler = handler
        if self.fail_start:
            raise RuntimeError("mock start failure")

    def stop_streaming(self):
        self.stopped = True

    def queue_frame(self, frame):
        self.queued += 1

    def emit(self, frame):
        self.handler(self, self, frame)


class FakeFrame:
    def __init__(self, array=None, fmt="Mono12Packed", frame_id=1, timestamp=100, status="Complete"):
        self.array = np.asarray(array if array is not None else np.tile([[0, 1], [2048, 4095]], (290, 390)), dtype=np.uint16)
        self.fmt, self.frame_id, self.timestamp, self.status = fmt, frame_id, timestamp, status
        self.converted_to = None

    def get_pixel_format(self):
        return self.fmt

    def get_status(self):
        return self.status

    def get_id(self):
        return self.frame_id

    def get_timestamp(self):
        return self.timestamp

    def as_numpy_ndarray(self):
        return self.array[:, :, None]

    def convert_pixel_format(self, target):
        if target != "Mono16":
            raise ValueError("VmbPy 1.2.3 packed conversion requires a supported destination (Mono16)")
        self.converted_to = target
        return FakeFrame(self.array, fmt=target, frame_id=self.frame_id, timestamp=self.timestamp)


class FakeCaptureOnly:
    """Control tests use this fixture; native buffer lifecycle has separate tests."""
    def __init__(self, cam, sdk, handler, on_error, diagnostics):
        self.cam, self.handler, self.diagnostics = cam, handler, diagnostics

    def start(self, buffer_count=16):
        self.diagnostics.update(backend='explicit_test_fixture', camera_acquisition_start_commands=0)
        self.cam.prepare_capture_only(self.handler, buffer_count)

    def stop(self):
        self.cam.stop_streaming()


class FakeSystem:
    def __init__(self, cameras):
        self.cameras, self.opened = cameras, False
        self.capture_factory = FakeCaptureOnly

    def __enter__(self):
        self.opened = True
        self.capture_patch = patch('dualcam.cameras.CaptureOnlyStream', self.capture_factory)
        self.capture_patch.start()
        return self

    def __exit__(self, *args):
        self.opened = False
        self.capture_patch.stop()

    def get_all_cameras(self):
        return list(self.cameras.values())

    def get_camera_by_id(self, camera_id):
        return self.cameras[camera_id]


def setup_sdk(**camera_b_args):
    a, b = FakeCamera("a"), FakeCamera("b", **camera_b_args)
    system = FakeSystem({"a": a, "b": b})
    sdk = SimpleNamespace(VmbSystem=SimpleNamespace(get_instance=lambda: system),
                          PixelFormat=SimpleNamespace(Mono12="Mono12", Mono16="Mono16"),
                          FrameStatus=SimpleNamespace(Complete="Complete"))
    return sdk, system, a, b


CONFIG = [{"id": "a", "role": "nomarski"}, {"id": "b", "role": "mach_zehnder"}]


class TestMantaPair(unittest.TestCase):
    def test_one_external_gate_and_internal_frame_rate(self):
        sdk, system, a, b = setup_sdk()
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(CONFIG, 60, 601) as pair:
                pair.arm()
                for cam in (a, b):
                    self.assertEqual(cam.triggers["FrameStart"]["TriggerMode"], "Off")
                    self.assertEqual(cam.triggers["AcquisitionStart"], {
                        "TriggerMode": "On", "TriggerSource": "Line1", "TriggerActivation": "RisingEdge"})
                    self.assertEqual(cam.triggers["AcquisitionEnd"]["TriggerMode"], "Off")
                    self.assertEqual(cam.features["AcquisitionFrameCount"].get(), 601)
                    self.assertEqual(cam.features["ExposureAuto"].get(), "Off")
                    self.assertEqual(cam.features["AcquisitionFrameRateAbs"].get(), 60)
                    self.assertEqual(cam.fmt, "Mono12Packed")
                self.assertFalse(pair.info["cross_camera_clock_synchronized"])
            self.assertFalse(system.opened)
            self.assertFalse(a.opened)
            self.assertTrue(a.stopped and b.stopped)

    def test_unsupported_start_never_falls_back(self):
        sdk, system, a, b = setup_sdk(acquisition_start=False)
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaisesRegex(CameraError, "AcquisitionStart"):
                with MantaPair(CONFIG, 60, 10):
                    pass
        self.assertIsNone(a.handler)
        self.assertIsNone(b.handler)
        self.assertFalse(system.opened)
        self.assertFalse(a.opened)

    def test_partial_arm_failure_stops_every_started_camera(self):
        sdk, system, a, b = setup_sdk(fail_start=True)
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaisesRegex(RuntimeError, "start failure"):
                with MantaPair(CONFIG, 60, 10) as pair:
                    pair.arm()
        self.assertTrue(a.stopped and b.stopped)
        self.assertFalse(system.opened)

    def test_stream_start_cannot_silently_change_mode_or_count(self):
        for node, value in (("AcquisitionMode", "Continuous"), ("AcquisitionFrameCount", 1)):
            with self.subTest(node=node):
                sdk, system, a, b = setup_sdk()
                original = b.prepare_capture_only
                def changing_start(handler, buffer_count):
                    original(handler, buffer_count)
                    b.features[node].set(value)
                b.prepare_capture_only = changing_start
                with patch("dualcam.cameras._load_sdk", return_value=sdk):
                    with self.assertRaisesRegex(CameraError, "changed after stream start"):
                        with MantaPair(CONFIG, 60, 10) as pair:
                            pair.arm()
                self.assertTrue(a.stopped and b.stopped)
                self.assertFalse(system.opened)

    def test_async_frame_before_external_trigger_fails_preflight(self):
        sdk, _, a, _ = setup_sdk()
        original = a.prepare_capture_only
        timer = None
        def invalid_free_run(handler, buffer_count):
            nonlocal timer
            original(handler, buffer_count)
            timer = threading.Timer(0.02, lambda: a.emit(FakeFrame()))
            timer.start()
        a.prepare_capture_only = invalid_free_run
        try:
            with patch("dualcam.cameras._load_sdk", return_value=sdk):
                with MantaPair(CONFIG, 60, 2) as pair:
                    with self.assertRaisesRegex(CameraError, "before the DG trigger"):
                        pair.arm()
                    self.assertTrue(a.stopped)
        finally:
            if timer is not None:
                timer.join()

    def test_owned_pixels_and_packed_values(self):
        sdk, _, a, _ = setup_sdk()
        frame = FakeFrame(fmt="Mono12Packed")
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(CONFIG, 60, 2) as pair:
                pair.arm()
                a.emit(frame)
                result = pair.get(0.1)
                frame.array[:] = 0
                self.assertEqual(result["image"].shape, (580, 780))
                self.assertEqual(result["image"].dtype, np.uint16)
                self.assertEqual(result["image"][1, 1], 4095)
                self.assertEqual(result["index"], 0)
                self.assertEqual(frame.converted_to, "Mono16")
                self.assertEqual(a.queued, 1)

    def test_queue_overflow_is_fatal(self):
        sdk, _, a, _ = setup_sdk()
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(CONFIG, 60, 3, queue_size=1) as pair:
                pair.arm()
                a.emit(FakeFrame(frame_id=5, timestamp=100))
                a.emit(FakeFrame(frame_id=6, timestamp=200))
                with self.assertRaisesRegex(CameraError, "queue is full"):
                    pair.get(0.1)
                self.assertTrue(a.stopped)

    def test_id_gap_and_invalid_frame_are_fatal(self):
        for invalid in (FakeFrame(frame_id=8, timestamp=200),
                        FakeFrame(frame_id=6, timestamp=200, status="Incomplete")):
            sdk, _, a, _ = setup_sdk()
            with patch("dualcam.cameras._load_sdk", return_value=sdk):
                with MantaPair(CONFIG, 60, 3) as pair:
                    pair.arm()
                    a.emit(FakeFrame(frame_id=5, timestamp=100))
                    pair.get(0.1)
                    a.emit(invalid)
                    with self.assertRaises(CameraError):
                        pair.check_errors()

    def test_valid_gige_frame_id_wrap(self):
        sdk, _, a, _ = setup_sdk()
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(CONFIG, 60, 2) as pair:
                pair.arm()
                a.emit(FakeFrame(frame_id=65535, timestamp=100))
                a.emit(FakeFrame(frame_id=1, timestamp=200))
                self.assertEqual(pair.get(.1)["frame_id"], 65535)
                self.assertEqual(pair.get(.1)["frame_id"], 1)

    def test_no_silent_range_clamping(self):
        sdk, _, a, _ = setup_sdk()
        configs = [dict(CONFIG[0], exposure_us=1000001), CONFIG[1]]
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaisesRegex(CameraError, "outside"):
                with MantaPair(configs, 60, 2):
                    pass

    def test_wrong_alignment_rejected_not_guessed_from_brightness(self):
        sdk, *_ = setup_sdk()
        with self.assertRaisesRegex(CameraError, "exceeds 4095"):
            copy_mono_frame(FakeFrame(array=[[0, 65520]], fmt="Mono12Packed"), sdk)

    def test_wait_timeout_and_actual_enumerated_formats(self):
        sdk, _, a, _ = setup_sdk()
        a.formats = ["Mono8", "Mono12"]
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            listed = enumerate_cameras()
            self.assertEqual(listed[0]["pixel_formats"], ["Mono8", "Mono12"])
            configs = [dict(CONFIG[0], pixel_format="Mono12"), CONFIG[1]]
            with MantaPair(configs, 30, 2) as pair:
                pair.arm()
                with self.assertRaises(queue.Empty):
                    pair.get(.001)


if __name__ == "__main__":
    unittest.main()
