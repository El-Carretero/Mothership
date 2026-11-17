"""Offline checks for shared persistence, export isolation and legacy entry points."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import app_core as core
import shared_io


class SharedPersistenceTests(unittest.TestCase):
    def test_failed_encoding_or_fsync_keeps_original_and_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            shared_io.atomic_json(path, {"previous": 1})
            before = path.read_bytes()
            for bad in ({"value": float("nan")}, {"value": object()}):
                with self.assertRaises((ValueError, TypeError)):
                    shared_io.atomic_json(path, bad)
                self.assertEqual(path.read_bytes(), before)
            with patch.object(shared_io.os, "fsync", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    shared_io.atomic_json(path, {"new": 2})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    @unittest.skipUnless(sys.platform == "win32", "Windows sharing errors")
    def test_windows_sharing_conflict_retries_complete_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            shared_io.atomic_json(path, {"before": 1})
            original = shared_io.os.replace
            calls = []
            def conflict(source, target):
                calls.append(Path(source).read_bytes())
                if len(calls) == 1:
                    error = PermissionError("sharing conflict"); error.winerror = 32
                    raise error
                return original(source, target)
            with patch.object(shared_io.os, "replace", conflict):
                shared_io.atomic_json(path, {"after": 2})
            self.assertEqual(calls[0], calls[1])
            self.assertEqual(json.loads(path.read_text()), {"after": 2})

    @unittest.skipUnless(sys.platform == "win32", "Windows sharing errors")
    def test_windows_retry_deadline_preserves_original(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            shared_io.atomic_json(path, {"before": 1})
            before = path.read_bytes()
            error = PermissionError("sharing conflict"); error.winerror = 32
            with patch.object(shared_io.os, "replace", side_effect=error), \
                    patch.object(shared_io.time, "monotonic", side_effect=[0, 2]):
                with self.assertRaises(PermissionError): shared_io.atomic_json(path, {"after": 2})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_control_core_import_needs_only_standard_library(self):
        code = "import sys, app_core; assert not any(k.startswith(('PySide6','tkinter','numpy','matplotlib')) for k in sys.modules)"
        result = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_tk_demo_window_opens_and_closes(self):
        code = '''
import tempfile, tkinter as tk
from pathlib import Path
from unittest.mock import patch
import app_core as core
original_init, original_loop = tk.Tk.__init__, tk.Tk.mainloop
def hidden(self, *a, **kw):
    original_init(self, *a, **kw); self.withdraw()
def loop(self, *a, **kw):
    self.after(250, self.on_close)
    self.after(12000, self.destroy)
    original_loop(self, *a, **kw)
with tempfile.TemporaryDirectory() as td:
    engine = core.Engine(core.load_configs(Path(td)/'settings.json'), td, demo=True)
    with patch.object(tk.Tk, '__init__', hidden), patch.object(tk.Tk, 'mainloop', loop):
        core.run_gui(engine)
    assert engine.closed.is_set() and not engine.close_error
'''
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_slow_png_export_does_not_block_sqlite_recording(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = replace(core.ChannelConfig(), scan_max_flow=60)
            store = core.SessionStore(root, [cfg], demo=True)
            engine = core.Engine.__new__(core.Engine)
            engine.store = store; engine.demo = True; engine.maps = core.MapRepository(root)
            engine.file_jobs = []; engine.event = Mock()
            rt = core.RuntimeChannel(cfg, state="SCANNING", scan=core.ScanState(cfg))
            rt.scan.points = [{"flow": f, "pressure_mbar": p, "stable": True}
                              for f,p in ((0,10),(20,20),(40,30))]
            entered, release = threading.Event(), threading.Event()
            def slow_png(*args):
                entered.set()
                if not release.wait(5): raise TimeoutError("PNG was not released")
            try:
                with core.ThreadPoolExecutor(max_workers=1) as engine.file_worker, patch.object(core, "save_map_figure", slow_png):
                    saved = engine._finish_scan(rt)
                    engine.file_jobs[0][0].result(3); engine._poll_files(); saved.result(1)
                    try:
                        self.assertTrue(entered.wait(2))
                        for seq in range(25): store.pressure(1, core.PressureSample(seq, time.time(), time.monotonic(), seq))
                        deadline = time.monotonic() + 2
                        count = 0
                        while count != 25 and time.monotonic() < deadline:
                            with core.read_only_database(store.db_path) as conn:
                                count = conn.execute("SELECT COUNT(*) FROM pressure").fetchone()[0]
                            time.sleep(.02)
                        self.assertEqual(count, 25)
                        self.assertEqual(store.dropped, 0)
                        self.assertFalse(store.failed.is_set())
                        self.assertFalse(release.is_set())
                    finally: release.set()
                    while engine.file_jobs:
                        for work, *_ in list(engine.file_jobs): work.result(3)
                        engine._poll_files()
            finally:
                release.set(); store.close()


if __name__ == "__main__": unittest.main()
