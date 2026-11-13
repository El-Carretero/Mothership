from __future__ import annotations
import copy
import json
import hashlib
import os
import re
import threading
import time
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import numpy as np
import tifffile
from PIL import Image
from . import __version__

def _json_default(value):
    if isinstance(value, (np.integer, np.floating)):
        return value.item()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"Cannot serialize {type(value).__name__}")

def atomic_json(path: Path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Independent windows may save settings simultaneously. Each write owns a
    # distinct staging file; failed JSON encoding never damages the old file.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         prefix="." + path.name + "-", suffix=".tmp",
                                         dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            json.dump(value, out, indent=2, ensure_ascii=False, default=_json_default, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        # Windows may briefly deny replacement while another writer/reader
        # holds the destination. Keep the complete staging file and retry only
        # sharing/access conflicts for a bounded interval; never truncate it.
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


@contextmanager
def analysis_lock(path: Path):
    """One analysis writer per experiment across application processes."""
    lock = Path(path) / ".analysis.lock"
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise RuntimeError(
            "이 실험은 다른 분석 작업이 사용 중입니다. 비정상 종료 뒤 남은 잠금이라면 "
            f"모든 분석 작업이 끝났는지 확인한 후 삭제하세요: {lock}"
        ) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            json.dump({"pid": os.getpid(), "created_at": datetime.now().astimezone().isoformat()}, out)
        yield
    finally:
        lock.unlink(missing_ok=True)

def load_manifest(path: Path) -> dict:
    path = Path(path)
    if path.is_dir():
        path = path / "experiment.json"
    with path.open(encoding="utf-8") as src:
        result = json.load(src)
    if result.get("schema_version") != 1 or not isinstance(result.get("shots"), list):
        raise ValueError("지원하지 않는 실험 파일 형식입니다.")
    # Recover completed raw frames beyond the last periodic checkpoint. A crash
    # can leave an incomplete final journal line; it is never a valid frame.
    journal = path.parent / "frames.jsonl"
    if journal.is_file():
        known = {(r["role"], r["index"]) for r in result["shots"]}
        with journal.open(encoding="utf-8") as source:
            for line in source:
                try:
                    row = json.loads(line)
                    key = (row["role"], row["index"])
                except (ValueError, KeyError, TypeError):
                    continue
                if key not in known:
                    result["shots"].append(row)
                    known.add(key)
    return result

def read_image(path: Path) -> np.ndarray:
    path = Path(path)
    if path.suffix.lower() == ".npy":
        return np.load(path, allow_pickle=False)
    if path.suffix.lower() in (".tif", ".tiff"):
        return tifffile.imread(path)
    with Image.open(path) as im:
        return np.array(im)


def pixel_checksum(image: np.ndarray) -> str:
    """Hash unpacked values with their dtype and shape, independent of container."""
    array = np.ascontiguousarray(image)
    digest = hashlib.sha256()
    digest.update(str(array.dtype).encode("ascii"))
    digest.update(json.dumps(list(array.shape)).encode("ascii"))
    digest.update(memoryview(array).cast("B"))
    return digest.hexdigest()

def safe_relative(base: Path, relative: str) -> Path:
    base = Path(base).resolve()
    target = (base / relative).resolve()
    if not target.is_relative_to(base):
        raise ValueError("실험 폴더 밖의 파일 경로는 허용하지 않습니다.")
    return target

class Experiment:
    def __init__(self, path: Path, manifest: dict):
        self.path, self.manifest = Path(path), manifest
        self._lock = threading.RLock()
        self._last_flush = 0.0
        self._frame_keys = {(r["role"], r["index"]) for r in manifest["shots"]}

    @classmethod
    def load(cls, path: Path):
        return cls(Path(path), load_manifest(path))

    def flush(self):
        with self._lock:
            atomic_json(self.path / "experiment.json", self.manifest)
            journal = self.path / "frames.jsonl"
            if journal.exists():
                with journal.open("ab") as out:
                    out.flush()
                    os.fsync(out.fileno())
            self._last_flush = time.monotonic()

    write_manifest = flush

    def record_event(self, event: dict):
        with self._lock:
            self.manifest["events"].append({"time": datetime.now().astimezone().isoformat(), **event})
            self.flush()

    def save_frame(self, role: str, index: int, image: np.ndarray, metadata: dict | None = None) -> str:
        if role not in ("nomarski", "mach_zehnder") or index < 0:
            raise ValueError("Invalid role or shot index")
        with self._lock:
            if (role, index) in self._frame_keys:
                raise ValueError(f"Duplicate frame {role}/{index}; no image overwritten")
            fmt = self.manifest["config"]["acquisition"].get("file_format", "TIFF").upper()
            extension = {"TIFF": ".tiff", "PNG": ".png", "NPY": ".npy"}[fmt]
            filename = f"{self.manifest['name']}_{index:06d}{extension}"
            relative = Path(role) / "raw" / filename
            target = self.path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise FileExistsError(target)
            array = np.asarray(image)
            if array.ndim != 2 or array.dtype not in (np.dtype("uint8"), np.dtype("uint16")):
                raise ValueError("Raw images must be 2-D uint8/uint16; no implicit conversion")
            tmp = target.with_name(target.name + ".tmp")
            if fmt == "TIFF":
                tifffile.imwrite(tmp, array, photometric="minisblack", metadata=None)
            elif fmt == "PNG":
                Image.fromarray(array).save(tmp, format="PNG")
            else:
                with tmp.open("wb") as out:
                    np.save(out, array, allow_pickle=False)
            os.replace(tmp, target)
            row = dict(metadata or {})
            row.update(role=role, index=int(index), raw_path=relative.as_posix(),
                       is_reference=index == 0, dtype=str(array.dtype), shape=list(array.shape),
                       sha256_pixels=pixel_checksum(array))
            self.manifest["shots"].append(row)
            self._frame_keys.add((role, index))
            with (self.path / "frames.jsonl").open("a", encoding="utf-8", newline="\n") as out:
                out.write(json.dumps(row, ensure_ascii=False, default=_json_default, allow_nan=False) + "\n")
            # Avoid rewriting/fsyncing a growing manifest at 120 frames/s.
            # Normal completion/error paths always take a final checkpoint.
            if time.monotonic() - self._last_flush >= 0.25:
                self.flush()
            return relative.as_posix()

    def finish(self, status: str, extra: dict | None = None):
        with self._lock:
            self.manifest.update(extra or {})
            self.manifest.update(status=status, updated_at=datetime.now().astimezone().isoformat())
            self.flush()

def create_experiment(root: Path, config: dict) -> Experiment:
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    # This lock prevents two application processes from claiming the same Exp number.
    lock = root / ".manta_exp_lock"
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise RuntimeError(f"다른 프로그램이 실험 폴더를 생성 중입니다. 남은 잠금이면 삭제 후 재시도: {lock}") from exc
    try:
        counter_path = root / ".manta_exp_counter.json"
        maximum = 0
        if counter_path.exists():
            try:
                maximum = max(0, int(json.loads(counter_path.read_text(encoding="utf-8"))["last_exp"]))
            except (ValueError, KeyError, json.JSONDecodeError):
                pass
        for p in root.iterdir():
            match = re.fullmatch(r"\d{8}_\d{6}_Exp(\d+)", p.name)
            if p.is_dir() and match:
                maximum = max(maximum, int(match.group(1)))
        number = maximum + 1
        now = datetime.now().astimezone()
        name = f"{now:%Y%m%d_%H%M%S}_Exp{number}"
        path = root / name
        path.mkdir(exist_ok=False)
        manifest = dict(schema_version=1, app_version=__version__, name=name,
                        experiment_number=number, created_at=now.isoformat(),
                        status="created", config=copy.deepcopy(config), shots=[], events=[])
        exp = Experiment(path, manifest)
        exp.flush()
        atomic_json(counter_path, {"last_exp": number})
        return exp
    finally:
        lock.rmdir()
