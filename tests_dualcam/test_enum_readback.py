"""Regression coverage for VmbPy EnumEntry readbacks; no device access."""
from enum import Enum
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from dualcam.cameras import CameraError, MantaPair, _feature_value, _read, _set


class SDKLikeEntry:
    """VmbPy 1.2.x entry shape: __str__/as_tuple, no name/get_name."""
    def __init__(self, value):
        self.value = value

    def __str__(self):
        return self.value

    def as_tuple(self):
        return self.value, 0


class EnumNode:
    def __init__(self, value, choices, factory=SDKLikeEntry, stuck=False):
        self.value, self.choices = value, choices
        self.factory, self.stuck = factory, stuck
        self.writes = []

    def get(self):
        return self.factory(self.value)

    def set(self, value):
        self.writes.append(value)
        if not self.stuck:
            self.value = value

    def get_available_entries(self):
        return tuple(self.factory(value) for value in self.choices)


class CameraNode:
    def __init__(self, node):
        self.node = node

    def get_feature_by_name(self, name):
        return self.node


def _mock_module():
    """Load sibling mocks under both unittest discovery and pytest."""
    spec = importlib.util.spec_from_file_location(
        "enum_readback_camera_mocks", Path(__file__).with_name("test_cameras.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestEnumReadback(unittest.TestCase):
    def test_sdk_like_read_returns_symbolic_name(self):
        entry = SDKLikeEntry("AcquisitionStart")
        self.assertNotEqual(entry, "AcquisitionStart")
        self.assertFalse(hasattr(entry, "get_name"))
        cam = CameraNode(EnumNode("AcquisitionStart", ["FrameStart", "AcquisitionStart"]))
        self.assertEqual(_read(cam, "TriggerSelector"), "AcquisitionStart")

    def test_unchanged_enum_avoids_redundant_write(self):
        node = EnumNode("AcquisitionStart", ["FrameStart", "AcquisitionStart"])
        self.assertEqual(_set(CameraNode(node), "TriggerSelector", "AcquisitionStart"),
                         ("TriggerSelector", "AcquisitionStart"))
        self.assertEqual(node.writes, [])

    def test_changed_enum_roundtrips_and_actual_mismatch_still_fails(self):
        node = EnumNode("FrameStart", ["FrameStart", "AcquisitionStart"])
        self.assertEqual(_set(CameraNode(node), "TriggerSelector", "AcquisitionStart"),
                         ("TriggerSelector", "AcquisitionStart"))
        self.assertEqual(node.writes, ["AcquisitionStart"])
        stuck = EnumNode("FrameStart", node.choices, stuck=True)
        with self.assertRaisesRegex(CameraError, "readback.*FrameStart.*AcquisitionStart"):
            _set(CameraNode(stuck), "TriggerSelector", "AcquisitionStart")

    def test_unavailable_enum_still_rejected(self):
        node = EnumNode("FrameStart", ["FrameStart"])
        with self.assertRaisesRegex(CameraError, "unsupported"):
            _set(CameraNode(node), "TriggerSelector", "AcquisitionStart")
        self.assertEqual(node.writes, [])

    def test_numeric_boolean_and_text_values_remain_native(self):
        for value in (0, 601, 35.5, False, True, "firmware-1.0", None):
            with self.subTest(value=value):
                self.assertIs(_feature_value(value), value)
                node = type("NativeNode", (), {"get": lambda self, v=value: v})()
                result = _read(CameraNode(node), "NativeFeature")
                self.assertIs(result, value)

    def test_other_named_enum_wrappers_remain_supported(self):
        class Named(Enum):
            MultiFrame = 1
        class LegacyEntry:
            def get_name(self):
                return "MultiFrame"
        for value in (Named.MultiFrame, LegacyEntry()):
            self.assertEqual(_feature_value(value), "MultiFrame")

    def test_full_pair_configuration_and_post_arm_enum_readbacks(self):
        mocks = _mock_module()
        sdk, system, camera_a, camera_b = mocks.setup_sdk()
        for camera in (camera_a, camera_b):
            for name, node in list(camera.features.items()):
                if isinstance(node, mocks.EnumFeature):
                    camera.features[name] = EnumNode(node.value, node.choices)
            original_lookup = camera.get_feature_by_name

            def lookup(name, cam=camera, original=original_lookup):
                if name not in ("TriggerMode", "TriggerSource", "TriggerActivation"):
                    return original(name)
                class TriggerNode:
                    def get(self):
                        selector = cam.features["TriggerSelector"].value
                        return SDKLikeEntry(cam.triggers[selector][name])
                    def set(self, value):
                        selector = cam.features["TriggerSelector"].value
                        cam.triggers[selector][name] = value
                return TriggerNode()
            camera.get_feature_by_name = lookup
        with patch("dualcam.cameras._load_sdk", return_value=sdk):
            with MantaPair(mocks.CONFIG, 30, 5) as pair:
                pair.arm()
                pair.verify_waiting_for_trigger()
                for camera in (camera_a, camera_b):
                    self.assertEqual(_read(camera, "AcquisitionMode"), "MultiFrame")
                    self.assertEqual(_read(camera, "AcquisitionFrameCount"), 5)
                    self.assertEqual(camera.triggers["AcquisitionStart"], {
                        "TriggerMode": "On", "TriggerSource": "Line1",
                        "TriggerActivation": "RisingEdge"})
                    self.assertEqual(camera.triggers["FrameStart"]["TriggerMode"], "Off")
        self.assertFalse(system.opened)
        self.assertTrue(camera_a.stopped and camera_b.stopped)

    def test_actual_vmbpy_enum_entry_without_device_access(self):
        try:
            from vmbpy.feature import EnumEntry
            from vmbpy.c_binding import VmbFeatureEnumEntry, VmbHandle
        except ImportError as exc:
            self.skipTest(f"Optional VmbPy SDK is not installed: {exc}")

        def entry(value):
            info = VmbFeatureEnumEntry(name=value.encode("ascii"), intValue=1)
            # Construct only the data wrapper. No VmbSystem, camera, or native query.
            return EnumEntry(VmbHandle(), "TriggerSelector", info)

        node = EnumNode("AcquisitionStart", ["FrameStart", "AcquisitionStart"], entry)
        cam = CameraNode(node)
        self.assertEqual(_read(cam, "TriggerSelector"), "AcquisitionStart")
        self.assertEqual(_set(cam, "TriggerSelector", "AcquisitionStart"),
                         ("TriggerSelector", "AcquisitionStart"))
        self.assertEqual(node.writes, [])
        self.assertEqual(_set(cam, "TriggerSelector", "FrameStart"),
                         ("TriggerSelector", "FrameStart"))
        self.assertEqual(node.writes, ["FrameStart"])
        node.stuck = True
        with self.assertRaisesRegex(CameraError, "readback.*differs"):
            _set(cam, "TriggerSelector", "AcquisitionStart")


if __name__ == "__main__":
    unittest.main()
