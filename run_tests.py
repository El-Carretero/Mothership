"""Run isolated offline suites, with thread dumps and deadlines for stalled tests."""
import argparse
import faulthandler
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parent
SUITES = ("tests_mfcpt", "tests_dualcam", "tests_integrated")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-loopback", action="store_true", help="Only when localhost TCP is prohibited")
    parser.add_argument("--suite", choices=SUITES, help="Run just one suite in this process")
    parser.add_argument("--test-timeout", type=int, default=90, help="Dump all thread stacks and fail a stalled test")
    parser.add_argument("--suite-timeout", type=int, default=600, help="Maximum seconds for each suite process")
    args = parser.parse_args(argv)
    if args.test_timeout <= 0 or args.suite_timeout <= 0:
        parser.error("Timeouts must be positive")
    environment = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUTF8": "1"}
    if args.skip_loopback: environment["GIC_SKIP_LOOPBACK"] = "1"
    if args.suite:
        os.environ.update(environment)
        faulthandler.enable()
        class TimedResult(unittest.TextTestResult):
            def startTest(self, test):
                faulthandler.dump_traceback_later(args.test_timeout, exit=True)
                super().startTest(test)
        faulthandler.dump_traceback_later(args.test_timeout, exit=True)
        try:
            suite = unittest.defaultTestLoader.discover(str(ROOT / args.suite))
            result = unittest.TextTestRunner(verbosity=2, resultclass=TimedResult).run(suite)
            return 0 if result.wasSuccessful() else 1
        finally:
            faulthandler.cancel_dump_traceback_later()
    failed = False
    for suite in SUITES:
        print("\nRunning " + suite, flush=True)
        try:
            result = subprocess.run([sys.executable, "-u", str(Path(__file__).resolve()), "--suite", suite,
                                     "--test-timeout", str(args.test_timeout)],
                                    cwd=ROOT, env=environment, timeout=args.suite_timeout)
            failed = failed or result.returncode != 0
        except subprocess.TimeoutExpired:
            print(f"FAILED: {suite} exceeded {args.suite_timeout}s", file=sys.stderr, flush=True)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
