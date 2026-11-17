import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
from dualcam.config import default_config
from dualcam import storage


class CheckpointTests(unittest.TestCase):
    def test_journal_sync_preserves_full_recovery_without_rewriting_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = default_config(); cfg["acquisition"]["file_format"] = "NPY"
            exp = storage.create_experiment(Path(td), cfg)
            image = np.arange(64, dtype=np.uint16).reshape(8, 8)
            old_manifest = (exp.path / "experiment.json").read_bytes()
            with patch.object(exp, "flush", wraps=exp.flush) as checkpoint, \
                    patch.object(storage.os, "fsync", wraps=storage.os.fsync) as sync:
                for index in range(40):
                    exp._last_journal_sync = 0
                    exp.save_frame("nomarski", index, image)
                checkpoint.assert_not_called()
                self.assertEqual(sync.call_count, 40)
            self.assertEqual((exp.path / "experiment.json").read_bytes(), old_manifest)
            # Load through the existing crash-recovery path, including a torn final line.
            with (exp.path / "frames.jsonl").open("a") as out: out.write('{"incomplete":')
            loaded = storage.load_manifest(exp.path)
            self.assertEqual(len(loaded["shots"]), 40)
            for row in loaded["shots"]:
                self.assertEqual(storage.pixel_checksum(storage.read_image(exp.path / row["raw_path"])), row["sha256_pixels"])
            exp.finish("cancelled")
            self.assertEqual(len(json.loads((exp.path / "experiment.json").read_text())["shots"]), 40)

    def test_journal_sync_failure_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as td:
            exp = storage.create_experiment(Path(td), default_config())
            exp._last_journal_sync = 0
            with patch.object(storage.os, "fsync", side_effect=OSError("journal disk full")):
                with self.assertRaisesRegex(OSError, "journal disk full"):
                    exp.save_frame("nomarski", 0, np.zeros((2,2), np.uint16))

    def test_numpy_and_path_json_conversion_is_retained(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "values.json"
            storage.atomic_json(path, {"n": np.int64(4), "array": np.arange(3), "path": Path("frame.npy")})
            self.assertEqual(json.loads(path.read_text()), {"n": 4, "array": [0,1,2], "path": "frame.npy"})


if __name__ == "__main__": unittest.main()
