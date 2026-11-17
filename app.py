"""Combined MFCPT and DG645/Manta control; hardware opens only on user action."""
from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
import sys
import traceback


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--data-dir", type=Path, help="MFCPT settings and session directory")
    parser.add_argument("--settings-path", type=Path, help="Camera/DG settings JSON")
    parser.add_argument("--output", type=Path, help="Camera experiment output directory")
    parser.add_argument("--open", dest="experiment", type=Path)
    args = parser.parse_args(argv)

    import app_core as core
    from integrated import __version__
    from PySide6.QtWidgets import QApplication, QMessageBox
    from dualcam.config import settings_path
    from integrated.window import MainWindow
    application = QApplication(sys.argv[:1])
    application.setApplicationName("Gas Interferometry Control")
    application.setApplicationVersion(__version__)
    root = args.data_dir or core.user_data_dir() / ("demo" if args.demo else "laboratory")
    root.mkdir(parents=True, exist_ok=True)
    lock = engine = None
    try:
        lock = core.InstanceLock(core.user_data_dir() / ("demo.lock" if args.demo else "laboratory.lock"))
        configs = core.load_configs(root / "settings.json")
        if args.demo and not (root / "settings.json").exists():
            configs = [replace(c, enabled=True, cpt_port=f"DEMO-CPT{c.index}", nex_port="DEMO-NEX", flow_unit="sim. unit") for c in configs]
        core.save_configs(root / "settings.json", configs)
        engine = core.Engine(configs, root, args.demo)
        camera_settings = args.settings_path or (root / "camera_settings.json" if args.demo else settings_path())
        window = MainWindow(engine, settings_file=camera_settings, output=args.output)
        window.show()
        if args.experiment:
            window.acquisition.open_experiment(args.experiment)
            window.tabs.setCurrentIndex(1)
        return application.exec()
    except Exception as exc:
        (root / "integrated_startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        QMessageBox.critical(None, "실행 오류", str(exc))
        return 1
    finally:
        if engine and not engine.closed.is_set(): engine.shutdown(timeout=30)
        if lock: lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
