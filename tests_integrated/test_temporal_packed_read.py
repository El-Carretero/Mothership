"""Packed decoding happens only when an offline reader is called."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import tifffile

from dualcam.storage import pixel_checksum
from temporal_v162 import analyze_dual, archive_storage, raw_frames
from temporal_v162.analysis_parallel import extract_frames
from temporal_v162.analyze_continuous_roi import load_rows
from temporal_v162.packed_storage import PackedWriter


class TemporalPackedReadTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "continuous").mkdir()
        self.spool = self.root / raw_frames.PACKED_FILE
        self.ledger = self.root / "continuous" / "frames.jsonl"
        self.height, self.width = raw_frames.SENSOR_SHAPE

    def create_capture(self):
        # Verified SDK nibble layout: 0x123 and 0xAB5 -> 0x12 0x53 0xAB.
        payload = bytes((0x12, 0x53, 0xAB)) * (self.height * self.width // 2)
        camera_ids = {"mach_zehnder": "DEV_000F314F18CA", "nomarski": "DEV_000F314F2871"}
        writer = PackedWriter(self.root)
        try:
            for index in range(2):
                for role, camera_id in camera_ids.items():
                    writer.save({
                        "image": payload, "role": role, "index": index, "status": "Complete",
                        "frame_id": index + 1, "timestamp": index * 16_666_667,
                        "timestamp_tick_hz": 1_000_000_000, "pixel_format": "Mono12Packed",
                        "bit_depth": 12, "width": self.width, "height": self.height,
                    }, {"camera_id": camera_id, "nominal_time_s": index / 60})
        finally:
            writer.close()
        self.rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.report = {
            "status": "complete", "errors": [],
            "plan": {"expected_frames_per_camera": 2},
            "raw_storage": {"format": "Mono12Packed", "file": raw_frames.PACKED_FILE,
                            "ledger": "continuous/frames.jsonl", "size_bytes": self.spool.stat().st_size,
                            "finalized": True},
        }
        (self.root / "run_report.json").write_text(json.dumps(self.report), encoding="utf-8")

    def write_ledger(self):
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in self.rows), encoding="utf-8")

    def test_decodes_all_12_bit_values(self):
        expected = np.arange(4096, dtype=np.uint16).reshape(64, 64)
        pairs = expected.reshape(-1, 2)
        encoded = np.column_stack((pairs[:, 0] >> 4, (pairs[:, 1] & 15) * 16 + pairs[:, 0] % 16,
                                   pairs[:, 1] >> 4)).astype(np.uint8)
        np.testing.assert_array_equal(raw_frames.unpack_mono12packed(encoded.tobytes(), 64, 64), expected)

    def test_metadata_load_does_not_unpack_and_reader_counts_payload_bytes(self):
        self.create_capture()
        with patch("temporal_v162.raw_frames.unpack_mono12packed") as unpack:
            rows, timing = load_rows(self.root, self.report)
            unpack.assert_not_called()
        self.assertEqual(timing["mach_zehnder"]["frames"], 2)
        extractor = SimpleNamespace(field=lambda image: image[0, :4])
        result = list(extract_frames(self.root, rows["mach_zehnder"], extractor))
        for _, field, saturation, frame_size in result:
            np.testing.assert_array_equal(field, [0x123, 0xAB5, 0x123, 0xAB5])
            self.assertEqual(field.dtype, np.uint16)
            self.assertEqual(saturation, 0)
            self.assertEqual(frame_size, self.height * self.width * 3 // 2)

    def test_reader_rejects_corrupted_payload_before_unpacking(self):
        self.create_capture()
        with self.spool.open("r+b") as stream:
            stream.write(b"\0")
        with patch("temporal_v162.raw_frames.unpack_mono12packed") as unpack:
            with self.assertRaisesRegex(ValueError, "hash or length mismatch"):
                raw_frames.read_frame(self.root, self.rows[0])
            unpack.assert_not_called()

    def test_ledger_requires_contiguous_ranges_and_exact_spool_size(self):
        self.create_capture()
        self.rows[1]["offset_bytes"] -= 1
        self.write_ledger()
        with self.assertRaisesRegex(ValueError, "not contiguous"):
            load_rows(self.root, self.report)
        self.rows[1]["offset_bytes"] += 1
        self.write_ledger()
        with self.spool.open("ab") as stream:
            stream.write(b"\0")
        with self.assertRaisesRegex(ValueError, "stream size"):
            load_rows(self.root, self.report)

    def test_legacy_tiff_remains_readable_and_pixel_checked(self):
        expected = np.full(raw_frames.SENSOR_SHAPE, 4095, dtype=np.uint16)
        filename = "continuous/legacy.tiff"
        tifffile.imwrite(self.root / filename, expected, photometric="minisblack")
        row = {"file": filename, "sha256_pixels": pixel_checksum(expected)}
        np.testing.assert_array_equal(raw_frames.read_frame(self.root, row), expected)
        with self.assertRaisesRegex(ValueError, "pixel hash mismatch"):
            raw_frames.read_frame(self.root, dict(row, sha256_pixels="invalid"))

    def test_analysis_requires_durable_capture_finalization(self):
        self.create_capture()
        self.report["raw_storage"]["finalized"] = False
        with self.assertRaisesRegex(ValueError, "run report disagrees"):
            load_rows(self.root, self.report)

    def test_packed_original_cannot_be_deleted_by_analysis_or_cleanup(self):
        self.create_capture()
        archive = self.root / "archive"
        with self.assertRaisesRegex(ValueError, "omit --delete-local"):
            analyze_dual.main(self.root, archive_root=archive, delete_local=True)
        with self.assertRaisesRegex(ValueError, "legacy TIFF"):
            archive_storage.cleanup_local(self.root, archive)
        self.assertTrue(self.spool.is_file())
        self.assertFalse(archive.exists())
