from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFrame, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QTabWidget, QLabel, QPushButton, QMessageBox

from app_core import atomic_json, display_number
from dualcam.gui import MainWindow as AcquisitionWindow
from .pressure_ui import PressurePanel
from .session import capture_with_telemetry
from qt_helpers import show_warning
from . import __version__
from .retro_theme import apply_classic_theme, IMAGE_STYLE


class IntegratedAcquisition(AcquisitionWindow):
    def __init__(self, engine, **kwargs):
        self.pressure_engine = engine
        super().__init__(demo=engine.demo, **kwargs)
        self.setStyleSheet("")  # Use the integrated console theme for both tabs.
        for panes in self.panes.values():
            for pane in panes.values(): pane.setStyleSheet(IMAGE_STYLE)
        self.backend.setCurrentIndex(self.backend.findData("demo" if engine.demo else "hardware"))
        self.backend.setEnabled(False)
        self.backend.setToolTip("모드 변경은 앱을 종료한 뒤 run.bat / run_demo.bat로 실행하세요.")

    def set_busy(self, busy):
        super().set_busy(busy)
        self.backend.setEnabled(False)

    def start_capture(self):
        if self.worker is not None: return
        from dualcam.engine import build_plan
        try:
            config = self.collect_config()
            build_plan(config)
            atomic_json(self.settings_file, config)
            self.config = config
        except Exception as exc:
            QMessageBox.warning(self, "촬영 설정 확인", str(exc)); return
        self.start_worker(lambda emit, cancel: capture_with_telemetry(
            config, emit, cancel, self.pressure_engine), "촬영 준비 · 압력/유량 기록 연결")


class MainWindow(QMainWindow):
    def __init__(self, engine, settings_file=None, output=None):
        super().__init__()
        apply_classic_theme()
        self.engine = engine
        self.closing = False
        self.shutdown_requested = False
        self.shutdown_warning_shown = False
        self.setWindowTitle(f"Gas Interferometry Control v{__version__} · " + ("DEMO" if engine.demo else "실제 장비"))
        available = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1560, available.width() - 40), min(1000, available.height() - 60))
        root = QWidget(); root.setObjectName("consoleRoot")
        self.setCentralWidget(root); layout = QVBoxLayout(root)
        layout.setContentsMargins(10, 10, 10, 8); layout.setSpacing(8)
        masthead = QFrame(); masthead.setObjectName("masthead")
        heading = QHBoxLayout(masthead); heading.setContentsMargins(14, 9, 14, 9)
        identity = QVBoxLayout(); identity.setSpacing(0)
        title = QLabel("MOTHERSHIP"); title.setObjectName("brand")
        subtitle = QLabel("GAS CONTROL / DUAL INTERFEROMETRY"); subtitle.setObjectName("subtitle")
        identity.addWidget(title); identity.addWidget(subtitle); heading.addLayout(identity, 1)
        edition = QLabel(f"LOCAL CONSOLE  /  v{__version__}"); edition.setObjectName("edition")
        heading.addWidget(edition); layout.addWidget(masthead)
        bar = QHBoxLayout(); bar.setSpacing(8)
        mode = QLabel("DEMO / 모의 장비" if engine.demo else "HARDWARE / 실제 장비")
        mode.setObjectName("modeBadge")
        bar.addWidget(mode)
        self.summary = QLabel("압력·유량 연결 대기"); self.summary.setWordWrap(True)
        self.summary.setObjectName("summary")
        bar.addWidget(self.summary, 1)
        self.stop_all_button = QPushButton("■  전체 중지 / STOP ALL")
        self.stop_all_button.setObjectName("stopAll")
        self.stop_all_button.clicked.connect(self.stop_all); bar.addWidget(self.stop_all_button)
        layout.addLayout(bar)
        self.tabs = QTabWidget(); layout.addWidget(self.tabs, 1)
        self.pressure = PressurePanel(engine)
        self.acquisition = IntegratedAcquisition(engine, settings_file=settings_file, output=output)
        self.tabs.addTab(self.pressure, "01  압력 / 유량 제어")
        self.tabs.addTab(self.acquisition, "02  DG645 / 카메라 / 위상·밀도 분석")
        self.pressure.changed.connect(self.update_summary)
        self.statusBar().showMessage("촬영과 MFC 출력은 각각 시작합니다. 전체 중지: MFC 정지 + 촬영/분석 중단 요청.")
        self.close_timer = QTimer(self); self.close_timer.setInterval(100); self.close_timer.timeout.connect(self.finish_close)

    def update_summary(self, views):
        self.summary.setText("  |  ".join(f"CH{i}: P {display_number(v.get('pressure'))} / F {display_number(v.get('flow_actual'))} · {v.get('state','OFFLINE')}"
                                        for i, v in views.items() if v.get("enabled")))

    def stop_all(self):
        self.pressure.send("stop_all")
        self.acquisition.stop()
        self.statusBar().showMessage("전체 중지 요청. MFC 정지 확인 중 · 이미 예약된 DG 펄스는 취소되지 않습니다.")

    def closeEvent(self, event):
        if self.engine.closed.is_set() and self.acquisition.worker is None and self.pressure.jobs_finished():
            self.pressure.finish_shutdown()
            self.acquisition.refresh_timer.stop(); self.acquisition.play_timer.stop(); self.close_timer.stop()
            try: atomic_json(self.acquisition.settings_file, self.acquisition.collect_config())
            except Exception as exc: self.acquisition.log(f"종료 설정 저장 실패: {exc}")
            event.accept(); return
        event.ignore()
        if not self.closing:
            self.closing = True
            self.stop_all()
            self.pressure.closing = True
            self.tabs.setEnabled(False)
            for dialog in self.pressure.dialogs[:]: dialog.close()
            self.close_timer.start()
            self.statusBar().showMessage("출력 정지, 촬영 종료 및 기록 저장을 기다립니다…")

    def finish_close(self):
        # Keep the recording engine alive until the capture journal is flushed.
        if self.acquisition.worker is not None: return
        if not self.shutdown_requested:
            self.shutdown_requested = True
            self.pressure.send("shutdown")
        if not self.engine.closed.is_set() or not self.pressure.jobs_finished(): return
        if self.engine.close_error and not self.shutdown_warning_shown:
            self.shutdown_warning_shown = True
            self.close_timer.stop()
            notice = show_warning(self, "장비 정지 확인 결과", self.engine.close_error)
            notice.finished.connect(lambda result: self.close())
            return
        self.close()
