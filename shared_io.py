"""Durable JSON replacement shared by the control and acquisition modules."""
import json
import os
from pathlib import Path
import tempfile
import time


def atomic_json(path, value, *, default=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         prefix="." + path.name + "-", suffix=".tmp",
                                         dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            json.dump(value, out, indent=2, ensure_ascii=False, default=default, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        # Retry only transient Windows sharing/access conflicts, without truncation.
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(temporary, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
