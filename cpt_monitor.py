"""Pressure-only CPT monitor. Reuses CPT framing; never constructs an MFC Engine."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QVBoxLayout, QWidget
import app_core as core


class MonitorLog:
    """Bounded diagnostic events only; continuous raw acquisition is not recorded."""
    def __init__(self, directory):
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.failed = threading.Event()
        self.logger = logging.Logger("CPT monitor")
        self.handler = RotatingFileHandler(Path(directory) / "diagnostic.log",
                                           maxBytes=500_000, backupCount=2, encoding="utf-8")
        self.handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.logger.addHandler(self.handler)

    def pressure(self, channel, sample):
        return True

    def wire(self, *args):
        pass

    def event(self, level, source, message, details=None):
        self.logger.log(getattr(logging, level, logging.INFO), "%s: %s", source, message)

    def close(self):
        self.handler.close()
        self.logger.removeHandler(self.handler)


def measurement(latest, cfg, now=None):
    sample = latest.read()
    now = time.monotonic() if now is None else now
    age = max(0.0, now - sample.mono) if sample else None
    fresh = sample is not None and 0 <= now - sample.mono <= cfg.stale_seconds
    return {"pressure_mbar": sample.value if fresh else None,
            "sample_age_s": age, "sequence": sample.seq if sample else None,
            "status": latest.get_status(), "fresh": fresh}


def sources_from_settings(path, ports=None):
    configs = core.load_configs(path)
    if ports:
        if len(ports) > 3:
            raise ValueError("At most three CPT ports are supported.")
        configs = [replace(configs[min(i, len(configs)-1)], index=i+1, enabled=True,
                           name=f"CPT{i+1}", cpt_port=port, cpt_serial="", cpt_location="")
                   for i, port in enumerate(ports)]
    else:
        configs = [cfg for cfg in configs if cfg.enabled]
    inventory = core.serial_ports()
    sources = []
    used = set()
    for cfg in configs:
        port = core.resolve_port(cfg.cpt_port, cfg.cpt_serial, cfg.cpt_location, inventory)
        if port.upper() in used:
            raise ValueError("The same CPT port was selected more than once.")
        used.add(port.upper())
        # This installation's operator explicitly selected the legacy zero interpretation.
        cfg = replace(cfg, cpt_zero_status_is_measurement=True)
        sources.append({"cfg": cfg, "port": port, "latest": core.LatestPressure(), "reader": None})
    if not sources:
        raise ValueError("No enabled CPT channels. Select CPT ports using --ports.")
    return sources


class PressureWindow(QMainWindow):
    def __init__(self, sources, store, status_path=None, snapshot_image=None):
        super().__init__()
        self.sources = sources
        self.store = store
        self.status_path = Path(status_path) if status_path else None
        self.snapshot_image = Path(snapshot_image) if snapshot_image else None
        self.snapshot_saved = False
        self._closing = False
        self._closed = False
        self._cleanup_thread = None
        self._cleanup_errors = []
        self._last_status_write = 0.0
        self.setWindowTitle("CPT Live Pressure")
        self.resize(1040, 430)
        self.setMinimumSize(800, 340)
        self.setStyleSheet("""
            QMainWindow, QWidget#page {background:#f3f6fa; color:#162333; font-family:'Malgun Gothic';}
            QLabel {background:transparent;}
            QFrame#card {background:white; border:1px solid #dbe3eb; border-radius:16px;}
            QCheckBox {font-size:12px; color:#566779;}
        """)
        page = QWidget()
        page.setObjectName("page")
        self.setCentralWidget(page)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 20)
        header = QHBoxLayout()
        title = QLabel("CPT 실시간 압력")
        title.setStyleSheet("font-size:25px; font-weight:700;")
        header.addWidget(title)
        header.addStretch()
        top = QCheckBox("항상 위에 표시")
        top.toggled.connect(self._set_on_top)
        header.addWidget(top)
        layout.addLayout(header)
        caption = QLabel(f"연결된 압력계 {len(sources)}대 · 0.1초 간격 표시")
        caption.setStyleSheet("font-size:13px; color:#617487;")
        layout.addWidget(caption)
        layout.addSpacing(12)
        cards = QHBoxLayout()
        cards.setSpacing(18)
        for source in sources:
            card = QFrame()
            card.setObjectName("card")
            box = QVBoxLayout(card)
            box.setContentsMargins(24, 20, 24, 20)
            label = QLabel(f"CPT {source['cfg'].index}   ·   {source['port']}")
            label.setStyleSheet("font-size:18px; font-weight:600; color:#455970;")
            box.addWidget(label)
            row = QHBoxLayout()
            value = QLabel("—")
            value.setStyleSheet("font-family:Consolas; font-size:66px; font-weight:700; color:#142a40;")
            value.setMinimumWidth(290)
            row.addWidget(value)
            row.addStretch()
            unit = QLabel("mbar")
            unit.setStyleSheet("font-size:23px; color:#6a7d90;")
            row.addWidget(unit, alignment=Qt.AlignmentFlag.AlignVCenter)
            box.addLayout(row, stretch=1)
            status = QLabel("연결 준비 중")
            status.setStyleSheet("font-size:14px; color:#6a7d90;")
            age = QLabel("최근 수신 —")
            age.setStyleSheet("font-size:12px; color:#718397;")
            box.addWidget(status)
            box.addWidget(age)
            source.update(value_label=value, status_label=status, age_label=age)
            cards.addWidget(card, stretch=1)
        layout.addLayout(cards, stretch=1)
        self.footer = QLabel("압력계를 연결하고 있습니다…")
        self.footer.setStyleSheet("font-size:12px; color:#617487;")
        layout.addWidget(self.footer)
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.refresh)
        self.close_timer = QTimer(self)
        self.close_timer.setInterval(100)
        self.close_timer.timeout.connect(self._poll_cleanup)

    def _set_on_top(self, checked):
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()

    def start_readers(self):
        try:
            for source in self.sources:
                source["reader"] = core.CPTReader(source["cfg"], source["latest"], self.store, source["port"])
        except Exception:
            self.stop_readers()
            raise
        self.timer.start()
        self.refresh()

    def refresh(self):
        now = time.monotonic()
        rows = []
        for source in self.sources:
            row = measurement(source["latest"], source["cfg"], now)
            row.update(channel=source["cfg"].index, port=source["port"])
            rows.append(row)
            if row["fresh"]:
                source["value_label"].setText(f"{row['pressure_mbar']:.1f}")
                source["value_label"].setStyleSheet("font-family:Consolas; font-size:66px; font-weight:700; color:#142a40;")
                status, color = "● 수신 중", "#087f6b"
            else:
                source["value_label"].setText("—")
                status = row["status"]
                if status.startswith("Probing"):
                    status = "연결 확인 중"
                elif status.startswith("Initializing"):
                    status = "초기화 중"
                elif status.startswith("CPT reconnect"):
                    status = "연결 오류 · 자동 재연결 중"
                elif row["sample_age_s"] is not None:
                    status = "수신 지연"
                else:
                    status = "연결 준비 중"
                color = "#b66917"
            source["status_label"].setText(status)
            source["status_label"].setToolTip(row["status"])
            source["status_label"].setStyleSheet(f"font-size:14px; color:{color};")
            age = row["sample_age_s"]
            source["age_label"].setText("최근 수신 —" if age is None else f"최근 수신 {age:.3f}초 전")
        self.footer.setText("마지막 화면 갱신  " + datetime.now().strftime("%H:%M:%S"))
        if self.status_path and now-self._last_status_write >= 1:
            self._last_status_write = now
            try:
                core.atomic_json(self.status_path, {"running": True, "wall": time.time(),
                                 "window_title": self.windowTitle(), "visible": self.isVisible(),
                                 "qt_platform": QApplication.platformName(), "channels": rows})
            except OSError as exc:
                self.store.event("WARNING", "MONITOR", f"Status file: {exc}")
        if self.snapshot_image and not self.snapshot_saved and all(r["fresh"] for r in rows):
            self.snapshot_image.parent.mkdir(parents=True, exist_ok=True)
            self.snapshot_saved = self.grab().save(str(self.snapshot_image))

    def stop_readers(self):
        readers = [s["reader"] for s in self.sources if s.get("reader")]
        for reader in readers:
            reader.stop_event.set()
        errors = []
        for reader in readers:
            try:
                reader.close()
            except Exception as exc:
                errors.append(str(exc))
        return errors

    def closeEvent(self, event):
        if self._closed:
            event.accept()
            return
        event.ignore()
        if self._closing:
            return
        self._closing = True
        self.timer.stop()
        self.footer.setText("압력계 연결을 종료하고 있습니다…")
        def cleanup():
            self._cleanup_errors = self.stop_readers()
        self._cleanup_thread = threading.Thread(target=cleanup, name="CPT monitor shutdown", daemon=True)
        self._cleanup_thread.start()
        self.close_timer.start()

    def _poll_cleanup(self):
        if self._cleanup_thread.is_alive():
            return
        self.close_timer.stop()
        if self._cleanup_errors:
            self._closing = False
            self.timer.start()
            QMessageBox.warning(self, "연결 종료 확인", "\n".join(self._cleanup_errors))
            return
        if self.status_path:
            try:
                core.atomic_json(self.status_path, {"running": False, "wall": time.time(), "channels": []})
            except OSError:
                pass
        self._closed = True
        self.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=core.user_data_dir()/"laboratory/settings.json")
    parser.add_argument("--ports", nargs="+", help="Override CPT ports; defaults to enabled saved CPT channels")
    parser.add_argument("--status-file", type=Path)
    parser.add_argument("--snapshot-image", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("CPT Live Pressure")
    root = core.user_data_dir()/"cpt_monitor"
    store = MonitorLog(root)
    lock = window = None
    try:
        lock = core.InstanceLock(core.user_data_dir()/"laboratory.lock")
        sources = sources_from_settings(args.settings, args.ports)
        window = PressureWindow(sources, store, args.status_file or root/"live_status.json", args.snapshot_image)
        window.show()
        window.start_readers()
        return app.exec()
    except Exception as exc:
        store.event("ERROR", "STARTUP", str(exc))
        QMessageBox.critical(None, "CPT 압력 표시 실행 오류", str(exc))
        return 1
    finally:
        if window:
            window.stop_readers()
        if lock:
            lock.close()
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())

