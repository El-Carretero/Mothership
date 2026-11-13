"""Camera timer quantization and selector-specific SDK compatibility regressions."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from dualcam.cameras import CameraError, MantaPair, _number


def _mocks():
    spec = importlib.util.spec_from_file_location(
        "numeric_compat_camera_mocks", Path(__file__).with_name("test_cameras.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SDKCodeError(Exception):
    """Structured C-layer error contract; deliberately no useful message text."""
    def __init__(self, code):
        super().__init__("SDK operation failed")
        self.code = code

    def get_error_code(self):
        return self.code


def wrapped_error(code):
    error = RuntimeError("Feature query failed")
    error.__cause__ = SDKCodeError(code)
    return error


class QuantizedRate:
    def __init__(self, actual):
        self.value = 67.0
        self.actual = actual

    def get(self):
        return self.value

    def set(self, requested):
        self.value = self.actual

    def get_range(self):
        return 1.0, 67.0

    def get_increment(self):
        return None


class SelectorDelay:
    """FrameStart works; AcquisitionStart has the requested compatibility fault."""
    def __init__(self, camera, code=-17, *, current=None, failure_at="range"):
        self.camera, self.code = camera, code
        self.current, self.failure_at = current, failure_at

    def acquisition_start(self):
        return str(self.camera.features["TriggerSelector"].get()) == "AcquisitionStart"

    def get_range(self):
        if self.acquisition_start() and self.failure_at == "range":
            raise wrapped_error(self.code)
        return 0.0, 1000000.0

    def get(self):
        if self.acquisition_start():
            if self.failure_at == "get" or self.current is None:
                raise wrapped_error(self.code)
            return self.current
        return 0.0

    def get_increment(self):
        if self.acquisition_start() and self.failure_at == "increment":
            raise wrapped_error(self.code)
        return None

    def set(self, value):
        if self.acquisition_start():
            raise wrapped_error(self.code)


class TestNumericCompatibility(unittest.TestCase):
    def test_exact_logged_60_hz_readback_and_limit_are_accepted(self):
        mocks = _mocks()
        sdk, _, a, b = mocks.setup_sdk()
        actual = 59.99880002399952
        for camera in (a, b):
            camera.features["AcquisitionFrameRateAbs"] = QuantizedRate(actual)
            camera.features["AcquisitionFrameRateLimit"].value = actual
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(mocks.CONFIG, 60, 5) as pair:
                for role in ("nomarski", "mach_zehnder"):
                    self.assertEqual(pair.info["cameras"][role]["fps"], actual)

    def test_materially_wrong_camera_rate_still_rejected(self):
        mocks = _mocks()
        sdk, _, a, _ = mocks.setup_sdk()
        a.features["AcquisitionFrameRateAbs"] = QuantizedRate(59.9)
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair(mocks.CONFIG, 60, 5):
                    pass

    def test_unsupported_acquisition_start_delay_is_skipped_and_recorded(self):
        mocks = _mocks()
        sdk, _, a, b = mocks.setup_sdk()
        for camera in (a, b):
            camera.features["TriggerDelayAbs"] = SelectorDelay(camera)
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(mocks.CONFIG, 30, 5) as pair:
                for role in ("nomarski", "mach_zehnder"):
                    details = pair.info["cameras"][role]["trigger_delays"]["AcquisitionStart"]
                    self.assertEqual(details["node"], "TriggerDelayAbs")
                    self.assertEqual(details["selector"], "AcquisitionStart")
                    self.assertEqual(details["status"], "unsupported")
                    self.assertEqual(details["sdk_error_code"], -17)

    def test_readable_zero_delay_does_not_need_unimplemented_range(self):
        mocks = _mocks()
        sdk, _, a, b = mocks.setup_sdk()
        for camera in (a, b):
            node = SelectorDelay(camera, current=0.0)
            node.get_range = Mock(side_effect=wrapped_error(-17))
            camera.features["TriggerDelayAbs"] = node
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(mocks.CONFIG, 30, 5):
                for camera in (a, b):
                    camera.features["TriggerDelayAbs"].get_range.assert_not_called()

    def test_required_numeric_not_implemented_still_fails(self):
        mocks = _mocks()
        camera = mocks.FakeCamera("a")
        class RequiredNode:
            def get_range(self):
                raise wrapped_error(-17)
        camera.features["AcquisitionFrameRateAbs"] = RequiredNode()
        with self.assertRaises(CameraError):
            _number(camera, "AcquisitionFrameRateAbs", 60)

    def test_known_nonzero_delay_cannot_be_silently_ignored(self):
        mocks = _mocks()
        sdk, _, a, _ = mocks.setup_sdk()
        a.features["TriggerDelayAbs"] = SelectorDelay(a, current=123.0)
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair(mocks.CONFIG, 30, 5):
                    pass

    def test_delay_communication_errors_are_not_treated_as_unsupported(self):
        for code in (-12, -20):
            for operation in ("get", "set"):
                with self.subTest(code=code, operation=operation):
                    mocks = _mocks()
                    sdk, _, a, _ = mocks.setup_sdk()
                    a.features["TriggerDelayAbs"] = SelectorDelay(
                        a, code, current=123.0, failure_at=operation)
                    with patch("dualcam.cameras._load_sdk", return_value=sdk):
                        with self.assertRaises(CameraError):
                            with MantaPair(mocks.CONFIG, 30, 5):
                                pass

    def test_nonzero_delay_after_successful_write_is_rejected(self):
        mocks = _mocks()
        sdk, _, a, _ = mocks.setup_sdk()
        node = SelectorDelay(a, current=123.0)
        node.set = lambda value: None  # Device accepts write but keeps incorrect delay.
        a.features["TriggerDelayAbs"] = node
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair(mocks.CONFIG, 30, 5):
                    pass

    def test_delay_readback_error_after_write_is_not_skipped(self):
        mocks = _mocks()
        sdk, _, a, _ = mocks.setup_sdk()
        node = SelectorDelay(a, current=123.0)
        original_get = node.get
        node.written = False
        def mark_written(value):
            node.written = True
        def readback():
            if node.acquisition_start() and node.written:
                raise wrapped_error(-17)
            return original_get()
        node.set, node.get = mark_written, readback
        a.features["TriggerDelayAbs"] = node
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair(mocks.CONFIG, 30, 5):
                    pass

    def test_exception_message_alone_cannot_claim_unsupported_feature(self):
        mocks = _mocks()
        sdk, _, a, _ = mocks.setup_sdk()
        node = SelectorDelay(a)
        node.get = Mock(side_effect=RuntimeError("NotImplemented_ -17"))
        a.features["TriggerDelayAbs"] = node
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair(mocks.CONFIG, 30, 5):
                    pass

    def test_numeric_query_communication_errors_propagate(self):
        for code in (-12, -20):
            for operation in ("get_range", "get_increment"):
                with self.subTest(code=code, operation=operation):
                    mocks = _mocks()
                    camera = mocks.FakeCamera("a")
                    node = QuantizedRate(60.0)
                    setattr(node, operation, Mock(side_effect=wrapped_error(code)))
                    camera.features["AcquisitionFrameRateAbs"] = node
                    with self.assertRaises(CameraError):
                        _number(camera, "AcquisitionFrameRateAbs", 60)

    def test_optional_feature_lookup_communication_error_is_not_missing(self):
        mocks = _mocks()
        camera = mocks.FakeCamera("a")
        error = wrapped_error(-20)
        camera.get_feature_by_name = Mock(side_effect=error)
        with self.assertRaises(CameraError) as caught:
            _number(camera, "TriggerDelayAbs", 0, required=False)
        self.assertIs(caught.exception.__cause__, error)

    def test_actual_vmbpy_not_implemented_cause_is_recognized(self):
        try:
            from vmbpy.error import VmbFeatureError
            from vmbpy.c_binding import VmbCError, VmbError
        except ImportError as exc:
            self.skipTest(f"Optional VmbPy SDK is not installed: {exc}")
        mocks = _mocks()
        sdk, _, a, _ = mocks.setup_sdk()
        node = SelectorDelay(a)
        def actual_get():
            if not node.acquisition_start():
                return 0.0
            raise VmbFeatureError("Get failed") from VmbCError(VmbError.NotImplemented_)
        node.get = actual_get
        a.features["TriggerDelayAbs"] = node
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(mocks.CONFIG, 30, 5) as pair:
                details = pair.info["cameras"]["nomarski"]["trigger_delays"]["AcquisitionStart"]
                self.assertEqual(details["status"], "unsupported")
                self.assertEqual(details["sdk_error_code"], -17)


if __name__ == "__main__":
    unittest.main()
