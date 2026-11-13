"""Install a local virtual environment without changing the system Python.

VmbPy is obtained from the user's installed vendor SDK, never guessed on PyPI.
The SDK is optional for demo mode. This script never installs device drivers.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
import traceback
import venv

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".venv"
ENV_PYTHON = ENV / "Scripts" / "python.exe"
LOG = None


def say(message: str) -> None:
    print(message, flush=True)
    if LOG is not None:
        LOG.write(message + "\n")
        LOG.flush()


def run(args: list[str], *, required: bool = True) -> int:
    # A list argument and shell=False preserve spaces and Korean file names.
    say("\n> " + subprocess.list2cmdline(args))
    process = subprocess.Popen(
        args, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    )
    assert process.stdout is not None
    for line in process.stdout:
        say(line.rstrip("\r\n"))
    code = process.wait()
    if code and required:
        raise RuntimeError(f"Command failed with exit code {code}; see output above.")
    return code


def find_sdk_wheels() -> list[Path]:
    roots: set[Path] = set()
    for variable in ("VIMBA_X_HOME", "VIMBA_X_DIR", "VIMBAX_HOME", "VIMBAX_DIR"):
        if os.environ.get(variable):
            roots.add(Path(os.environ[variable]))
    for variable in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if os.environ.get(variable):
            roots.add(Path(os.environ[variable]) / "Allied Vision")
    found: set[Path] = set()
    for root in sorted(roots, key=str):
        if not root.is_dir():
            continue
        try:
            for wheel in root.rglob("*.whl"):
                if wheel.name.lower().startswith("vmbpy-"):
                    # Reject wheels for another operating system or architecture.
                    suffix = wheel.name.lower()
                    if suffix.endswith("-any.whl") or suffix.endswith("-win_amd64.whl"):
                        found.add(wheel.resolve())
        except (OSError, PermissionError) as error:
            say(f"Could not search SDK folder {root}: {error}")
    return sorted(found, key=str)


def choose_wheel(explicit: str | None) -> Path | None:
    if explicit:
        wheel = Path(explicit).expanduser().resolve()
        if not wheel.is_file() or wheel.suffix.lower() != ".whl":
            raise ValueError(f"--wheel must point to an existing VmbPy .whl file: {wheel}")
        if not wheel.name.lower().startswith("vmbpy-"):
            raise ValueError("--wheel must be the VmbPy wheel supplied by Allied Vision.")
        return wheel
    wheels = find_sdk_wheels()
    if len(wheels) == 1:
        return wheels[0]
    if len(wheels) > 1:
        # Identical-name SDK copies are equivalent for selection purposes.
        if len({wheel.name.casefold() for wheel in wheels}) == 1:
            return wheels[0]
        say("Multiple VmbPy SDK wheels found; no version was selected automatically:")
        for wheel in wheels:
            say(f"  {wheel}")
        say('Run install.bat --wheel "full path to the wheel matching your Vimba X SDK".')
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", help="VmbPy .whl supplied by your installed Vimba X SDK")
    parser.add_argument("--in-venv", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if os.name != "nt":
        raise RuntimeError("This installer is for 64-bit Windows. See README for the supported environment.")
    if not (3, 11) <= sys.version_info[:2] <= (3, 13) or struct.calcsize("P") != 8:
        raise RuntimeError("Use 64-bit Python 3.11, 3.12, or 3.13 (3.12 recommended).")
    say(f"Application: Gas Interferometry Control v1.0.0\nFolder: {ROOT}")
    say(f"Python: {sys.executable}\nVersion: {platform.python_version()}")
    if not options.in_venv:
        if not ENV_PYTHON.exists():
            say(f"Creating virtual environment: {ENV}")
            venv.EnvBuilder(with_pip=True).create(ENV)
        run([str(ENV_PYTHON), "-c", "import sys,struct; assert (3,11) <= sys.version_info[:2] <= (3,13) and struct.calcsize('P') == 8"])
        command = [str(ENV_PYTHON), str(Path(__file__).resolve()), "--in-venv"]
        if options.wheel:
            command += ["--wheel", str(Path(options.wheel).expanduser().resolve())]
        return run(command, required=False)
    if Path(sys.prefix).resolve() != ENV.resolve():
        raise RuntimeError("Installation into system Python refused; use install.bat.")
    run([sys.executable, "-m", "ensurepip", "--upgrade"])
    run([sys.executable, "-m", "pip", "install", "--upgrade", "pip"])
    run([sys.executable, "-m", "pip", "install", "--only-binary=:all:", "-r", str(ROOT / "requirements.txt")])
    run([sys.executable, "-c", "import PySide6,numpy,scipy,skimage,matplotlib,tifffile,PIL,serial; print('Application dependencies imported successfully.')"])
    wheel = choose_wheel(options.wheel)
    hardware_ready = False
    if wheel:
        # Reinstall the SDK-matched wrapper after an SDK upgrade while keeping
        # its dependency resolution inside the application's supported ranges.
        run([sys.executable, "-m", "pip", "install", "--force-reinstall", "--constraint", str(ROOT / "requirements.txt"), str(wheel)])
        hardware_ready = run([sys.executable, "-c", "import vmbpy; assert vmbpy.__version__ == '1.2.3', 'This release requires VmbPy 1.2.3'; print(vmbpy.VmbSystem.get_instance().get_version())"], required=False) == 0
        if not hardware_ready:
            say("VmbPy import/version check failed. Demo mode is ready; hardware mode requires fixing the SDK installation.")
    else:
        hardware_ready = run([sys.executable, "-c", "import vmbpy; assert vmbpy.__version__ == '1.2.3', 'This release requires VmbPy 1.2.3'; print(vmbpy.VmbSystem.get_instance().get_version())"], required=False) == 0
    run([sys.executable, "-m", "pip", "check"])
    if hardware_ready:
        say("\nVmbPy is importable. Verify both cameras in Vimba X Viewer, then close the Viewer before using run.bat.")
        say("This installation check does not connect to or trigger a camera or DG645.")
    else:
        say("\nDemo/review mode is installed successfully. Hardware camera support is not ready.")
        say("Install Allied Vision Vimba X with the GigE transport layer and the recommended GigE filter driver.")
        say("Then rerun install.bat, or supply the SDK's VmbPy .whl with --wheel.")
        say("SDK: https://www.alliedvision.com/en/support/software-downloads/vimba-x-sdk/vimba-x")
    say("Use run_demo.bat to check the interface without equipment.")
    return 0


if __name__ == "__main__":
    code = 1
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"install_{dt.datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}.log"
    with log_path.open("w", encoding="utf-8") as log:
        LOG = log
        try:
            code = main()
        except Exception:
            say(traceback.format_exc())
            say(f"Installation failed. Log: {log_path}")
    sys.exit(code)
