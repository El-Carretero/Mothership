import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import bootstrap


class BootstrapTests(unittest.TestCase):
    def test_launch_arguments_remain_literal(self):
        with tempfile.TemporaryDirectory(prefix="MFCPT space ") as td:
            root = Path(td) / "runtime"
            executable = root / "Scripts/python.exe"
            with patch.object(bootstrap, "runtime_root", return_value=root), \
                 patch.object(bootstrap, "prepare_runtime", return_value=executable), \
                 patch.object(bootstrap.subprocess, "call", return_value=0) as call:
                self.assertEqual(bootstrap.main(["--data-dir", "C:/Data with spaces/$name"]), 0)
                arguments = call.call_args.args[0]
                self.assertEqual(arguments[-1], "C:/Data with spaces/$name")
                self.assertEqual(arguments[:2], [str(executable), str(bootstrap.PACKAGE / "app_core.py")])
                self.assertNotIn("shell", call.call_args.kwargs)

    def test_existing_runtime_skips_install_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executable = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            executable.parent.mkdir(); executable.touch()
            with patch.object(bootstrap.subprocess, "run", return_value=Mock(returncode=0)) as run, \
                 patch.object(bootstrap.venv, "EnvBuilder") as builder:
                self.assertEqual(bootstrap.prepare_runtime(root, root / "log.txt"), executable)
                builder.assert_not_called()
                self.assertEqual(run.call_count, 1)

    def test_failed_preflight_installs_from_file_then_rechecks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executable = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            executable.parent.mkdir(); executable.touch()
            with patch.object(bootstrap.subprocess, "run", side_effect=[Mock(returncode=1), Mock(returncode=0), Mock(returncode=0)]) as run:
                bootstrap.prepare_runtime(root, root / "log.txt")
                installer = run.call_args_list[1].args[0]
                self.assertIn("--only-binary=:all:", installer)
                self.assertEqual(installer[-1], str(bootstrap.PACKAGE / "requirements.txt"))
                self.assertEqual(run.call_args_list[2].args[0][-1], "--preflight")


if __name__ == "__main__":
    unittest.main()
