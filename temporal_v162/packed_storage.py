"""Write native Mono12Packed frames and their provenance in capture order."""

from contextlib import ExitStack
from hashlib import sha256
import json
import os


PACKED_WIDTH = 780
PACKED_HEIGHT = 580
PACKED_FRAME_BYTES = PACKED_WIDTH * PACKED_HEIGHT * 3 // 2
PACKED_FILE = "continuous/frames.packed"
FRAME_LEDGER = "continuous/frames.jsonl"


class PackedWriter:
    def __init__(self, root):
        self.offset = 0
        self.entries = 0
        self.stack = ExitStack()
        try:
            self.spool = self.stack.enter_context((root / PACKED_FILE).open("xb", buffering=0))
            self.ledger = self.stack.enter_context((root / FRAME_LEDGER).open("x", encoding="utf-8", newline="\n"))
        except BaseException:
            self.stack.close()
            raise

    def save(self, frame, metadata):
        pixels = frame["image"]
        width, height = frame["width"], frame["height"]
        if (frame["pixel_format"] != "Mono12Packed" or frame["bit_depth"] != 12
                or not isinstance(pixels, bytes)
                or type(width) is not int or not 0 < width <= PACKED_WIDTH or width % 2
                or type(height) is not int or not 0 < height <= PACKED_HEIGHT
                or len(pixels) != width * height * 3 // 2):
            raise RuntimeError("Expected a complete native Mono12Packed frame")
        row = dict(
            {key: value for key, value in frame.items() if key != "image"},
            **metadata, file=PACKED_FILE, offset_bytes=self.offset, length_bytes=len(pixels),
            sha256_packed=sha256(pixels).hexdigest(),
        )
        entry = json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n"
        if self.spool.write(pixels) != len(pixels):
            raise IOError("Incomplete write to packed frame spool")
        self.ledger.write(entry)
        self.offset += len(pixels)
        self.entries += 1
        if self.entries % 120 == 0:
            self.ledger.flush()

    def close(self):
        with self.stack:
            self.spool.flush()
            os.fsync(self.spool.fileno())
            if os.fstat(self.spool.fileno()).st_size != self.offset:
                raise IOError("Packed spool size differs from the recorded frame offsets")
            self.ledger.flush()
            os.fsync(self.ledger.fileno())
