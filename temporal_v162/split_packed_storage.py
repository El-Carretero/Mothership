"""Capture the two camera streams on separate volumes and publish one packed file."""

import json
import os
from pathlib import Path
import shutil
import tempfile

from .packed_storage import FRAME_LEDGER, PACKED_FILE, PackedWriter


class SplitPackedWriter:
    def __init__(self, root, scratch):
        self.root = root
        self.scratch = Path(tempfile.mkdtemp(prefix="mothership_packed_", dir=scratch))
        (self.scratch / "continuous").mkdir()
        self.primary = PackedWriter(root)
        try:
            self.secondary = PackedWriter(self.scratch)
        except BaseException:
            self.primary.close()
            raise

    @property
    def offset(self):
        return self.primary.offset + self.secondary.offset

    def save(self, frame, metadata):
        role = frame["role"]
        if role == "nomarski":
            self.primary.save(frame, metadata)
        elif role == "mach_zehnder":
            self.secondary.save(frame, metadata)
        else:
            raise ValueError(f"Unknown camera role: {role}")

    def close(self):
        try:
            self.primary.close()
        finally:
            self.secondary.close()

    def publish(self):
        """Append Mach–Zehnder frames and translate offsets without pixel conversion."""
        packed = self.root / PACKED_FILE
        ledger = self.root / FRAME_LEDGER
        source_packed = self.scratch / PACKED_FILE
        source_ledger = self.scratch / FRAME_LEDGER
        if packed.stat().st_size != self.primary.offset or source_packed.stat().st_size != self.secondary.offset:
            raise IOError("Closed source sizes disagree with recorded packed offsets")
        with packed.open("ab") as destination, source_packed.open("rb") as source:
            shutil.copyfileobj(source, destination, 4 * 1024 * 1024)
            destination.flush()
            os.fsync(destination.fileno())
        if packed.stat().st_size != self.offset:
            raise IOError("Final packed stream size differs from both input streams")
        next_offset = 0
        entries = 0
        with ledger.open("a", encoding="utf-8", newline="\n") as destination, source_ledger.open(encoding="utf-8") as source:
            for line in source:
                row = json.loads(line)
                if row["offset_bytes"] != next_offset or row["role"] != "mach_zehnder":
                    raise ValueError("Secondary packed ledger is discontinuous")
                row["offset_bytes"] += self.primary.offset
                next_offset += row["length_bytes"]
                entries += 1
                destination.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
            if next_offset != self.secondary.offset or entries != self.secondary.entries:
                raise ValueError("Secondary packed ledger length differs from its stream")
            destination.flush()
            os.fsync(destination.fileno())

    def remove_redundant_scratch(self):
        for name in (PACKED_FILE, FRAME_LEDGER):
            (self.scratch / name).unlink()
        (self.scratch / "continuous").rmdir()
        self.scratch.rmdir()
