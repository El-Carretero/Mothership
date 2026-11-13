"""Offline combined workflow and screenshot check. Never opens real equipment."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QFontDatabase
import app_core as core
from integrated.window import MainWindow
from integrated.pressure_ui import HistoryDialog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve(); root.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    for name in ("segoeui.ttf", "segoeuib.ttf", "malgun.ttf", "malgunbd.ttf"):
        path = Path("C:/Windows/Fonts") / name
        if path.is_file(): QFontDatabase.addApplicationFont(str(path))
    configs = [replace(c, enabled=True, cpt_port=f"DEMO-CPT{c.index}", nex_port="DEMO-NEX", flow_unit="sim. unit")
               for c in core.load_configs(root / "unused_settings.json")]
    engine = core.Engine(configs, root / "pressure", demo=True)
    window = MainWindow(engine, settings_file=root / "camera.json", output=root / "experiments")
    window.resize(1560, 1080); window.show()
    def wait(predicate, timeout=40):
        deadline = time.monotonic()+timeout
        while not predicate():
            app.processEvents()
            if time.monotonic() > deadline: raise TimeoutError("Demo smoke check timed out")
            time.sleep(.01)
        app.processEvents()
    def pause(seconds):
        until = time.monotonic()+seconds
        wait(lambda: time.monotonic() >= until)
    try:
        with patch("app_core.SerialNEXTransport.open", side_effect=AssertionError("Real serial open in demo")), \
             patch("dualcam.cameras._load_sdk", side_effect=AssertionError("Real camera open in demo")):
            engine.request("connect", 1).result(3)
            wait(lambda: engine.snapshot().get(1, {}).get("state") == "IDLE")
            window.pressure.manual.setText("180"); window.pressure.apply(start=True)
            wait(lambda: engine.snapshot()[1]["state"] == "RUNNING")
            acq = window.acquisition
            acq.mode.setCurrentIndex(acq.mode.findData("single")); acq.auto_analyze.setChecked(True)
            acq.start_capture(); wait(lambda: acq.worker is None)
            assert acq.manifest["status"] == "complete", acq.manifest
            assert acq.manifest["analysis_status"] == "complete", acq.manifest
            assert engine.snapshot()[1]["state"] == "RUNNING"
            pause(2)
            window.grab().save(str(root / "pressure_view.png"))
            window.tabs.setCurrentIndex(1); pause(.5)
            window.grab().save(str(root / "acquisition_view.png"))
            info = core.history_info(engine.store.db_path)
            dialog = HistoryDialog(window.pressure, str(engine.store.db_path), info)
            window.pressure.retain_dialog(dialog)
            wait(lambda: dialog.loaded is not None)
            dialog.grab().save(str(root / "history_view.png")); dialog.close()
            exported = core.export_recording(engine.store.db_path, root / "exports", 1, info["start"], info["end"])
            core.diagnostics_archive(engine.store, engine.root, root / "diagnostics.zip", engine.snapshot())
            window.stop_all(); wait(lambda: engine.snapshot()[1]["state"] == "IDLE")
            assert engine.snapshot()[1]["stop_confirmed"]
            summary = {"capture_status": acq.manifest["status"], "analysis_status": acq.manifest["analysis_status"],
                       "frames": len(acq.manifest["shots"]), "experiment": str(acq.experiment),
                       "exported_files": len(exported), "stop_confirmed": True, "real_hardware_opened": False}
            window.close(); wait(lambda: engine.closed.is_set() and not window.isVisible())
            assert not engine.close_error, engine.close_error
            summary["shutdown_error"] = engine.close_error
            (root / "smoke_result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            print(json.dumps(summary))
    finally:
        if not engine.closed.is_set(): engine.shutdown(30)
        window.pressure.finish_shutdown()
        window.deleteLater(); app.processEvents()


if __name__ == "__main__": main()
