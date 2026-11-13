import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from dualcam.config import default_config
from dualcam.storage import create_experiment, read_image, load_manifest, safe_relative


class StorageTests(unittest.TestCase):
    def test_lossless_formats_and_duplicate_protection(self):
        image = np.array([[0, 1, 255, 256, 2048, 4095]], dtype=np.uint16)
        with tempfile.TemporaryDirectory() as td:
            for fmt in ("TIFF", "PNG", "NPY"):
                config = default_config()
                config["acquisition"]["file_format"] = fmt
                exp = create_experiment(Path(td), config)
                relative = exp.save_frame("nomarski", 0, image)
                self.assertIn(exp.manifest["name"] + "_000000", relative)
                np.testing.assert_array_equal(read_image(exp.path / relative), image)
                self.assertEqual(read_image(exp.path / relative).dtype, np.uint16)
                with self.assertRaises(ValueError):
                    exp.save_frame("nomarski", 0, image)
                exp.finish("complete")
                self.assertEqual(load_manifest(exp.path)["shots"][0]["index"], 0)

    def test_counter_survives_restart_and_missing_counter(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a = create_experiment(root, default_config())
            b = create_experiment(root, default_config())
            (root / ".manta_exp_counter.json").unlink()
            c = create_experiment(root, default_config())
            self.assertEqual([x.manifest["experiment_number"] for x in (a, b, c)], [1, 2, 3])

    def test_journal_retains_frames_without_per_frame_checkpoints(self):
        with tempfile.TemporaryDirectory() as td:
            exp = create_experiment(Path(td), default_config())
            with patch("dualcam.storage.time.monotonic", return_value=exp._last_flush + .01), patch.object(exp, "flush") as checkpoint:
                for index in range(20):
                    exp.save_frame("nomarski", index, np.zeros((4, 4), np.uint16))
                checkpoint.assert_not_called()
            self.assertEqual(len(json.loads((exp.path / "experiment.json").read_text(encoding="utf-8"))["shots"]), 0)
            with (exp.path / "frames.jsonl").open("a") as out:
                out.write('{"partial":')
            self.assertEqual(len(load_manifest(exp.path)["shots"]), 20)
            exp.finish("failed")
            self.assertEqual(len(load_manifest(exp.path)["shots"]), 20)

    def test_reject_path_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                safe_relative(Path(td), "../outside.npy")


if __name__ == "__main__":
    unittest.main()
