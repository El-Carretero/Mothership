"""Compare checkpoint writes with identical synthetic frames and clock cadence."""
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch
sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import numpy as np
from dualcam import storage
from dualcam.config import default_config

now = [100.0]
frames = 2400
counts = {"manifest_writes": 0, "manifest_bytes": 0, "fsync_calls_during_frames_and_finish": 0}
original_json, original_sync = storage.atomic_json, storage.os.fsync
def write(path, value):
    if Path(path).name == "experiment.json":
        counts["manifest_writes"] += 1
        counts["manifest_bytes"] += len(json.dumps(value, indent=2, ensure_ascii=False,
                                                   default=storage._json_default, allow_nan=False).encode())
    return original_json(path, value)
def sync(fd):
    counts["fsync_calls_during_frames_and_finish"] += 1
    return original_sync(fd)
with tempfile.TemporaryDirectory() as td:
    cfg = default_config(); cfg["acquisition"]["file_format"] = "NPY"
    image = np.arange(64, dtype=np.uint16).reshape(8,8)
    durations = []
    with patch.object(storage.time, "monotonic", side_effect=lambda: now[0]), \
            patch.object(storage, "atomic_json", write):
        exp = storage.create_experiment(Path(td), cfg)
        with patch.object(storage.os, "fsync", sync):
            for index in range(frames):
                now[0] = 100 + index / 120
                started = time.perf_counter()
                exp.save_frame("nomarski", index, image)
                durations.append(time.perf_counter() - started)
            exp.finish("complete")
    loaded = storage.load_manifest(exp.path)
    assert len(loaded["shots"]) == frames
    assert all(storage.pixel_checksum(storage.read_image(exp.path / row["raw_path"])) == row["sha256_pixels"]
               for row in loaded["shots"])
    counts.update(frames=frames, dtype="uint16", shape=[8,8], simulated_frame_rate_hz=120,
                  elapsed_save_s=sum(durations), frame_save_p99_ms=sorted(durations)[int(frames*.99)]*1000,
                  recovered_frames=len(loaded["shots"]), pixels_verified=True)
print(json.dumps(counts, indent=2))
