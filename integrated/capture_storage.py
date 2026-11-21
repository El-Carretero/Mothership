"""Select a writable acquisition volume before each packed capture."""

from decimal import Decimal
from pathlib import Path
import shutil
from tempfile import TemporaryFile
from uuid import uuid4

from temporal_v162.run_scan import packed_bytes_per_cycle


DEFAULT_CAPTURE_DRIVES = ("D:/", "E:/", "F:/")
MINIMUM_CYCLE_BYTES = 6_000_000_000
DRIVE_RESERVE_BYTES = 1_000_000_000


def pressure_label(value):
    return f"{format(Decimal(str(value or 0)).normalize(), 'f')}mbar"


class CaptureDrivePool:
    def __init__(self, drives, plan):
        self.drives = tuple(Path(drive) for drive in drives)
        self.next_drive = 0
        self.cycle_bytes = max(MINIMUM_CYCLE_BYTES, packed_bytes_per_cycle(plan))
        self.required_free_bytes = self.cycle_bytes + DRIVE_RESERVE_BYTES

    def available(self, pressure_name=None):
        rejected = []
        for index in range(self.next_drive, len(self.drives)):
            drive = self.drives[index]
            try:
                free = shutil.disk_usage(drive).free
                if free < self.required_free_bytes:
                    rejected.append(f"{drive}: {free / 1e9:.2f} GB free")
                    continue
                target = drive if pressure_name is None else drive / pressure_name
                if pressure_name is not None:
                    target.mkdir(exist_ok=True)
                    if target.resolve() != drive.resolve() / pressure_name:
                        raise OSError("Pressure folder points outside the selected drive")
                with TemporaryFile(dir=target) as test_file:
                    test_file.write(b"\x00")
                self.next_drive = index
                return target
            except OSError as exc:
                rejected.append(f"{drive}: {exc}")
        raise RuntimeError(
            f"No capture drive has {self.required_free_bytes / 1e9:.2f} GB free and is writable "
            f"({'; '.join(rejected)})"
        )

    def folder(self, targets, offset_ms):
        pair = f"{pressure_label(targets[1])}_{pressure_label(targets[2])}"
        pressure_dir = self.available(f"Mothership_{pair}")
        delay = format(Decimal(str(offset_ms or 0)).normalize(), "f")
        path = pressure_dir / f"{pair}_delay_{delay}ms"
        if path.exists():
            path = path.with_name(f"{path.name}_{uuid4().hex[:12]}")
        return path
