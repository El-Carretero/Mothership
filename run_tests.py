"""Run the original suites and the combined-app suite in isolated processes."""
import os
import argparse
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--skip-loopback", action="store_true", help="Only for environments that prohibit localhost TCP")
args = parser.parse_args()
environment = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUTF8": "1"}
if args.skip_loopback: environment["GIC_SKIP_LOOPBACK"] = "1"
failed = False
for suite in ("tests_mfcpt", "tests_dualcam", "tests_integrated"):
    print("\nRunning " + suite, flush=True)
    result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", suite, "-v"],
                            cwd=root, env=environment)
    failed = failed or result.returncode != 0
raise SystemExit(1 if failed else 0)
