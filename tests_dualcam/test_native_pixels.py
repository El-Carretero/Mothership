"""Actual VmbPy/ImageTransform bytes, without a camera or transport layer.

Only the native-frame test fixture uses private structure fields. The production
code uses public APIs. Legacy GigE Mono12Packed packs two pixels in three bytes:
high8(p0), low4(p1)<<4 | low4(p0), high8(p1).
"""
import ctypes
import unittest
import numpy as np
from dualcam.cameras import copy_mono_frame


class NativePixels(unittest.TestCase):
    def test_all_4096_codes_and_nonzero_image_pointer_offset(self):
        try:
            import vmbpy as sdk
            from vmbpy.frame import Frame, AllocationMode
            from vmbpy.c_binding import VmbFrameFlags, VmbUint8
        except ImportError as exc:
            self.skipTest(str(exc))
        truth = np.arange(4096, dtype=np.uint16).reshape(64, 64)
        pair = truth.ravel().reshape(-1, 2)
        packed = np.empty((pair.shape[0], 3), np.uint8)
        packed[:, 0] = pair[:, 0] >> 4
        packed[:, 1] = ((pair[:, 1] & 15) << 4) | (pair[:, 0] & 15)
        packed[:, 2] = pair[:, 1] >> 4
        prefix = 32
        frame = Frame(packed.nbytes + prefix, AllocationMode.AnnounceFrame)
        ctypes.memmove(ctypes.addressof(frame._buffer) + prefix, packed.ctypes.data, packed.nbytes)
        frame._frame.width, frame._frame.height = 64, 64
        frame._frame.pixelFormat = sdk.PixelFormat.Mono12Packed
        frame._frame.receiveStatus = sdk.FrameStatus.Complete
        frame._frame.receiveFlags = VmbFrameFlags.Dimension | VmbFrameFlags.ImageData
        frame._frame.imageData = ctypes.cast(ctypes.addressof(frame._buffer) + prefix, ctypes.POINTER(VmbUint8))
        frame._frame.imageSize = packed.nbytes
        actual, fmt, bits = copy_mono_frame(frame, sdk)
        np.testing.assert_array_equal(actual, truth)
        self.assertEqual((fmt, bits, actual.dtype), ('Mono12Packed', 12, np.dtype('uint16')))
        self.assertIsNone(actual.dtype.metadata)
        ctypes.memset(ctypes.addressof(frame._buffer), 0, frame._frame.bufferSize)
        np.testing.assert_array_equal(actual, truth)  # Native buffer recycling cannot corrupt saved pixels.


if __name__ == '__main__':
    unittest.main()
