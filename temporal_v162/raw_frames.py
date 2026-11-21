"""Verified raw frame reads for explicitly requested offline analysis."""

import hashlib
import numpy as np
import tifffile

from dualcam.storage import pixel_checksum
from .archive_storage import safe_file
from .packed_storage import PACKED_FILE, PACKED_HEIGHT, PACKED_WIDTH


SENSOR_SHAPE = (PACKED_HEIGHT, PACKED_WIDTH)


def is_packed_row(row):
    return row.get("file") == PACKED_FILE or "sha256_packed" in row


def _packed_size(width, height):
    max_height, max_width = SENSOR_SHAPE
    if (type(width) is not int or type(height) is not int
            or not 0 < width <= max_width or width % 2
            or not 0 < height <= max_height):
        raise ValueError("Invalid Mono12Packed dimensions")
    return width * height * 3 // 2


def _packed_range(row):
    if (row.get("file") != PACKED_FILE or row.get("pixel_format") != "Mono12Packed"
            or row.get("bit_depth") != 12):
        raise ValueError("Invalid Mono12Packed frame metadata")
    width, height = row.get("width"), row.get("height")
    length = _packed_size(width, height)
    offset = row.get("offset_bytes")
    if (type(offset) is not int or offset < 0
            or type(row.get("length_bytes")) is not int or row["length_bytes"] != length):
        raise ValueError("Invalid Mono12Packed byte range")
    digest = row.get("sha256_packed")
    if (not isinstance(digest, str) or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)):
        raise ValueError("Invalid Mono12Packed payload digest")
    return offset, length, width, height


def validate_packed_ledger(root, rows, *, required=False):
    """Check one contiguous stream with no missing, repeated, or unindexed bytes."""
    packed = any(is_packed_row(row) for row in rows)
    if not packed and not required:
        return
    if not rows:
        raise ValueError("Empty Mono12Packed frame ledger")
    offset = 0
    for row in rows:
        start, length, _, _ = _packed_range(row)
        if start != offset:
            raise ValueError("Mono12Packed frame ledger ranges are not contiguous")
        offset += length
    path = safe_file(root, PACKED_FILE)
    if not path.is_file() or path.stat().st_size != offset:
        raise ValueError("Mono12Packed stream size differs from its frame ledger")
    return offset


def unpack_mono12packed(payload, width, height):
    """Decode legacy GigE Mono12Packed without altering any 12-bit value."""
    length = _packed_size(width, height)
    if len(payload) != length:
        raise ValueError("Unexpected Mono12Packed payload length")
    triples = np.frombuffer(payload, dtype=np.uint8).reshape(-1, 3)
    pixels = np.empty(width * height, dtype=np.uint16)
    pixels[0::2] = (triples[:, 0].astype(np.uint16) << 4) | (triples[:, 1] & 15)
    pixels[1::2] = (triples[:, 2].astype(np.uint16) << 4) | (triples[:, 1] >> 4)
    return pixels.reshape(height, width)


def frame_bytes(root, row):
    if is_packed_row(row):
        return _packed_range(row)[1]
    return safe_file(root, row["file"]).stat().st_size


def read_frame(root, row):
    """Read a verified raw frame as a 16-bit analysis array, without writing it."""
    if is_packed_row(row):
        offset, length, width, height = _packed_range(row)
        if (height, width) != SENSOR_SHAPE:
            raise ValueError("Unexpected raw geometry for Temporal phase analysis")
        with safe_file(root, PACKED_FILE).open("rb") as stream:
            stream.seek(offset)
            payload = stream.read(length)
        if len(payload) != length or hashlib.sha256(payload).hexdigest() != row["sha256_packed"]:
            raise ValueError("Mono12Packed payload hash or length mismatch")
        return unpack_mono12packed(payload, width, height)

    image = tifffile.imread(safe_file(root, row["file"]))
    if image.shape != SENSOR_SHAPE or image.dtype != np.uint16 or image.max() > 4095:
        raise ValueError("Unexpected legacy TIFF raw format")
    if pixel_checksum(image) != row["sha256_pixels"]:
        raise ValueError("Legacy TIFF pixel hash mismatch: " + row["file"])
    return image
