"""Create/reuse a private runtime and start MFCPT without shell code strings."""
from __future__ import annotations

from contextlib import contextmanager
import importlib.metadata
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
import venv

PACKAGE = Path(__file__).resolve().parent
REQUIRED = {"pyserial": ("3.5", "4"), "matplotlib": ("3.8", "3.11")}


def runtime_root():
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share"))
    return root / "MFCPT" / f"runtime-2.1-py{sys.version_info.major}{sys.version_info.minor}"


@contextmanager
def setup_lock(path, timeout=180):
    """Only installation is serialized; application owns its own process lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b" "); handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Another MFCPT installer is still running. Try again after it finishes.")
                time.sleep(.2)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def preflight():
    """Executed in the private interpreter before equipment is touched."""
    import tkinter
    import matplotlib
    import serial
    if not hasattr(serial, "Serial"):
        raise RuntimeError("The serial module is not pyserial")
    for distribution, (low, high) in REQUIRED.items():
        def parts(version):
            return tuple(int(p) for p in version.split(".")[:2])
        found = importlib.metadata.version(distribution)
        if not parts(low) <= parts(found) < parts(high):
            raise RuntimeError(f"{distribution} {found} is outside {low} <= version < {high}")
    return 0


def prepare_runtime(root, log):
    python = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.exists():
        print("Preparing MFCPT runtime...", flush=True)
        venv.EnvBuilder(with_pip=True).create(root)
    with log.open("a", encoding="utf-8") as output:
        output.write(f"\n{time.strftime('%Y-%m-%d %H:%M:%S')} setup Python {sys.version}\n"); output.flush()
        check = subprocess.run([str(python), str(PACKAGE / "bootstrap.py"), "--preflight"],
                               stdout=output, stderr=subprocess.STDOUT, timeout=60)
        if check.returncode:
            print("Installing required packages (first run needs Internet)...", flush=True)
            subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                            "--only-binary=:all:", "-r", str(PACKAGE / "requirements.txt")],
                           stdout=output, stderr=subprocess.STDOUT, timeout=300, check=True)
            subprocess.run([str(python), str(PACKAGE / "bootstrap.py"), "--preflight"],
                           stdout=output, stderr=subprocess.STDOUT, timeout=60, check=True)
    return python


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--preflight"]:
        return preflight()
    root = runtime_root(); root.parent.mkdir(parents=True, exist_ok=True)
    log = root.parent / "setup.log"
    try:
        if not (3, 10) <= sys.version_info[:2] < (3, 15):
            raise RuntimeError("Install standard 64-bit Python 3.10-3.14 from python.org (with Tcl/Tk and pip).")
        with setup_lock(root.parent / "runtime-setup.lock"):
            python = prepare_runtime(root, log)
        if argv == ["--test"]:
            return subprocess.call([str(python), "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=PACKAGE)
        print("Starting MFCPT...", flush=True)
        return subprocess.call([str(python), str(PACKAGE / "app_core.py"), *argv], cwd=PACKAGE)
    except Exception as error:
        with log.open("a", encoding="utf-8") as output:
            output.write(traceback.format_exc())
        print(f"Startup failed: {error}\nDetails: {log}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
