"""Qt front end for the MFCPT-derived control engine."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
import time

from PySide6.QtCore import QTimer, Signal, Qt
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QFormLayout,
    QComboBox, QLineEdit, QPushButton, QLabel, QCheckBox, QTabWidget,
    QScrollArea, QDialog, QFileDialog, QMessageBox, QPlainTextEdit,
    QTableWidget, QTableWidgetItem, QHeaderView, QSplitter, QDoubleSpinBox)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.backends.backend_qt import NavigationToolbar2QT

import app_core as core
from .retro_theme import style_trend, refresh_trend_labels


class LockedCanvas(FigureCanvasQTAgg):
    def draw(self):
        if not core.PLOT_LOCK.acquire(blocking=False):
            if not hasattr(self, "_plot_retry"):
                self._plot_retry = QTimer(self)
                self._plot_retry.setSingleShot(True)
                self._plot_retry.timeout.connect(self.draw_idle)
            if not self._plot_retry.isActive(): self._plot_retry.start(50)
            return
        try:
            return super().draw()
        finally:
            core.PLOT_LOCK.release()


def button(text, callback, layout):
    result = QPushButton(text)
    result.clicked.connect(lambda checked=False: callback())
    layout.addWidget(result)
    return result


class PressurePanel(QWidget):
    changed = Signal(object)

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.current = 1
        self.pending = []
        self.jobs = []
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="History export")
        self.generation = {i: 0 for i in (1, 2, 3)}
        self.closing = False
        self.paused = None
        self.last_plot = 0
        self.last_events = None
        self.dialogs = []
        root = QVBoxLayout(self)
        top = QHBoxLayout()
        section = QLabel(f"PRESSURE & FLOW  /  MFCPT {core.VERSION}")
        section.setObjectName("sectionLabel"); top.addWidget(section)
        top.addStretch()
        button("기록 열기", self.open_history, top)
        button("현재 구간 내보내기", self.export_live, top)
        button("진단 ZIP", self.diagnostics, top)
        root.addLayout(top)
        self.table = QTableWidget(3, 6)
        self.table.setHorizontalHeaderLabels(["채널 / 상태", "압력", "실제 유량", "ACK 설정값", "P / F 경과시간", "정지 확인"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setMaximumHeight(145)
        self.table.setMinimumHeight(140)
        self.table.cellClicked.connect(lambda row, col: self.channel.setCurrentIndex(row))
        root.addWidget(self.table)
        split = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(split, 1)
        controls = QWidget(); controls.setObjectName("controlBay")
        left = QVBoxLayout(controls)
        caption = QLabel("CHANNEL CONTROL"); caption.setObjectName("sectionLabel")
        left.addWidget(caption)
        form = QFormLayout()
        self.channel = QComboBox(); self.channel.addItems(["CH1", "CH2", "CH3"])
        self.channel.currentIndexChanged.connect(lambda i: self.select_channel(i + 1))
        self.mode = QComboBox(); self.mode.addItems(["MANUAL", "AUTO"])
        self.target = QLineEdit("150")
        self.manual = QLineEdit("0")
        form.addRow("채널", self.channel); form.addRow("제어 방식", self.mode)
        form.addRow("목표 압력", self.target); form.addRow("수동 유량", self.manual)
        left.addLayout(form)
        self.target.returnPressed.connect(self.apply)
        self.manual.returnPressed.connect(self.apply)
        self.connect_button = button("Connect · 출력 0 / OFF 확인", lambda: self.send("connect", self.current), left)
        self.disconnect_button = button("Disconnect", lambda: self.send("disconnect", self.current), left)
        self.apply_button = button("설정 적용", self.apply, left)
        self.start_button = button("START OUTPUT", lambda: self.apply(start=True), left)
        self.start_button.setObjectName("startOutput")
        self.stop_button = button("STOP OUTPUT", lambda: self.send("stop", self.current), left)
        self.stop_button.setObjectName("stopOutput")
        self.scan_button = button("AutoScan", self.start_scan, left)
        button("Fault 해제", lambda: self.send("clear_fault", self.current), left)
        button("장비 / 제어 설정", self.settings, left)
        button("압력–유량 맵", self.show_map, left)
        if engine.demo:
            self.fault = QComboBox()
            self.fault.addItems(["정상", "pressure loss", "MFC timeout", "bad reply", "high pressure"])
            left.addWidget(self.fault)
            button("데모 고장 적용", lambda: self.send("demo_fault", self.current,
                kind="" if self.fault.currentIndex() == 0 else self.fault.currentText()), left)
        self.detail = QLabel(); self.detail.setWordWrap(True)
        self.detail.setObjectName("terminalDetail")
        left.addWidget(self.detail); left.addStretch()
        scroller = QScrollArea(); scroller.setWidgetResizable(True); scroller.setWidget(controls)
        scroller.setMinimumWidth(290); split.addWidget(scroller)
        right = QWidget(); rlayout = QVBoxLayout(right)
        chartbar = QHBoxLayout()
        self.window = QComboBox(); self.window.addItems(["10", "30", "60", "300", "600"]); self.window.setCurrentText("60")
        chartbar.addWidget(QLabel("표시 시간 (s)")); chartbar.addWidget(self.window)
        self.pause = QCheckBox("그래프 일시정지"); self.pause.toggled.connect(self.pause_graph)
        self.auto_y = QCheckBox("Auto Y"); self.auto_y.setChecked(True)
        chartbar.addWidget(self.pause); chartbar.addWidget(self.auto_y); chartbar.addStretch()
        rlayout.addLayout(chartbar)
        self.chart = core.TrendFigure()
        style_trend(self.chart)
        self.canvas = LockedCanvas(self.chart.figure)
        rlayout.addWidget(self.canvas, 1)
        hint = QLabel("ACK = 장비가 수락한 명령값 · 실제 유량은 RF 측정값 · 압력 단위는 보정 설정 기준")
        hint.setObjectName("statusHint"); hint.setWordWrap(True); rlayout.addWidget(hint)
        split.addWidget(right); split.setStretchFactor(1, 1)
        split.setSizes([310, 1100])
        log_title = QLabel("EVENT LOG / 시스템 기록"); log_title.setObjectName("sectionLabel")
        root.addWidget(log_title)
        self.logs = QPlainTextEdit(); self.logs.setReadOnly(True); self.logs.setMaximumBlockCount(1000); self.logs.setMaximumHeight(76)
        self.logs.setPlaceholderText("> 대기 중 · 연결 및 제어 이벤트가 여기에 표시됩니다.")
        root.addWidget(self.logs)
        self.status = QLabel("Connect는 출력을 켜지 않습니다. START OUTPUT으로 시작합니다.")
        self.status.setObjectName("statusHint")
        self.status.setWordWrap(True); root.addWidget(self.status)
        self.timer = QTimer(self); self.timer.setInterval(100); self.timer.timeout.connect(self.poll); self.timer.start()
        self.select_channel(1)

    def select_channel(self, index):
        self.current = index
        self.chart.reset_limits()
        self.pause.setChecked(False)
        view = self.engine.snapshot().get(index, {})
        self.mode.setCurrentText(view.get("mode", "MANUAL"))
        self.target.setText(str(view.get("configured_target", 150)))
        self.manual.setText(str(view.get("manual", 0)))

    def send(self, action, channel=None, success=None, **payload):
        if action in ("stop_all", "shutdown"):
            for idx in self.generation: self.generation[idx] += 1
        elif action in ("stop", "disconnect"):
            self.generation[channel] += 1
        future = self.engine.request(action, channel, **payload)
        self.pending.append((future, success))
        return future

    def apply(self, start=False):
        if self.closing: return
        idx = self.current
        self.generation[idx] += 1
        generation = self.generation[idx]
        def started():
            if not self.closing and self.generation[idx] == generation:
                self.send("start", idx)
        self.send("apply", idx, mode=self.mode.currentText(), target=self.target.text(),
                  manual=self.manual.text(), success=started if start else None)

    def start_scan(self):
        cfg = self.engine.configs[self.current - 1]
        if QMessageBox.question(self, "AutoScan", f"CH{self.current}: {cfg.scan_min_flow:g} → {cfg.scan_max_flow:g} {cfg.flow_unit}\n"
                f"Step {cfg.scan_step:g}, 압력 상한 {cfg.scan_max_pressure:g}\n완료·중단 시 출력이 정지합니다. 시작할까요?") == QMessageBox.StandardButton.Yes:
            self.send("scan", self.current)

    def job(self, operation, success=None):
        self.jobs.append((self.pool.submit(operation), success))

    def poll(self):
        for pending in (self.pending, self.jobs):
            for item in pending[:]:
                future, success = item
                if future.done():
                    pending.remove(item)
                    try:
                        value = future.result()
                        if success and not self.closing: success(value) if pending is self.jobs else success()
                    except Exception as exc:
                        self.status.setText(str(exc)); self.logs.appendPlainText("ERROR: " + str(exc))
        views = self.engine.snapshot()
        self.changed.emit(views)
        for idx in (1, 2, 3):
            v = views.get(idx, {})
            values = [f"{v.get('name', f'CH{idx}')} · {v.get('state', 'OFFLINE')}",
                core.display_number(v.get("pressure")), core.display_number(v.get("flow_actual")),
                core.display_number(v.get("flow_acknowledged")),
                f"{core.display_number(v.get('pressure_age'))} / {core.display_number(v.get('flow_age'))} s",
                "확인됨" if v.get("stop_confirmed") else "—"]
            for column, value in enumerate(values):
                self.table.setItem(idx - 1, column, QTableWidgetItem(value))
        v = views.get(self.current, {})
        self.detail.setText(f"{v.get('message', '')}\n{v.get('pressure_label', '')}\n"
            f"유량 단위: {v.get('flow_unit', '')}\n적용: {v.get('mode', '')} / 목표 {v.get('configured_target', '—')}\n"
            f"요청 {core.display_number(v.get('flow_requested'))} · 전송 {core.display_number(v.get('flow_commanded'))}\n"
            f"표준편차 {core.display_number(v.get('pressure_std'))} · 드리프트 {core.display_number(v.get('pressure_slope'))}\n"
            f"AUTO: {v.get('auto_state', '')} · 맵: {v.get('map_range') or '없음'}")
        state = v.get("state", "OFFLINE")
        self.connect_button.setEnabled(not self.closing and state == "OFFLINE")
        self.start_button.setEnabled(not self.closing and state == "IDLE")
        self.scan_button.setEnabled(not self.closing and state == "IDLE")
        events = self.engine.recent_events()
        if events != self.last_events:
            self.logs.setPlainText("\n".join(f"{time.strftime('%H:%M:%S',time.localtime(t))} {level} {src}: {message}"
                                           for t, level, src, message in events[-80:]))
            self.last_events = events
        if self.engine.store.failed.is_set(): self.status.setText("기록 오류: " + self.engine.store.error)
        if (time.monotonic() - self.last_plot >= .5 and not self.closing and self.isVisible()
                and core.PLOT_LOCK.acquire(blocking=False)):
            try:
                self.last_plot = time.monotonic()
                end = self.paused[0] if self.paused else time.time()
                width = float(self.window.currentText())
                rows = self.paused[1] if self.paused else self.engine.plot_rows(self.current, end-width, end)
                cfg = self.engine.configs[self.current - 1]
                self.chart.update(rows, end, width, cfg.flow_unit, autoscale=self.auto_y.isChecked(),
                                  target_tolerance=cfg.lock_error, pressure_label=cfg.pressure_label)
                refresh_trend_labels(self.chart)
                self.canvas.draw_idle()
            finally:
                core.PLOT_LOCK.release()

    def pause_graph(self, checked):
        end = time.time()
        self.paused = (end, self.engine.plot_rows(self.current, end - 600, end)) if checked else None

    def retain_dialog(self, dialog):
        self.dialogs.append(dialog)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.destroyed.connect(lambda: self.dialogs.remove(dialog) if dialog in self.dialogs else None)
        dialog.show()

    def show_map(self):
        v = self.engine.snapshot().get(self.current, {})
        if not v.get("map_points"):
            self.status.setText("이 설정에 유효한 압력–유량 맵이 없습니다."); return
        dialog = QDialog(self); dialog.setWindowTitle(f"CH{self.current} 압력–유량 맵"); dialog.resize(800, 580)
        layout = QVBoxLayout(dialog)
        canvas = LockedCanvas(core.map_figure(v["map_points"], v["flow_unit"], v["pressure_label"]))
        layout.addWidget(NavigationToolbar2QT(canvas, dialog)); layout.addWidget(canvas)
        self.retain_dialog(dialog)

    def settings(self):
        idx = self.current; cfg = replace(self.engine.configs[idx-1])
        dialog = QDialog(self); dialog.setWindowTitle(f"CH{idx} 장비 / 제어 설정"); dialog.resize(720, 760)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("장비 설정은 해당 채널을 Disconnect한 뒤 저장합니다."))
        tabs = QTabWidget(); layout.addWidget(tabs)
        inventory = core.serial_ports(); fields = {}
        groups = {
            "장비": "enabled name cpt_port nex_port mfc_channel flow_unit flow_max setup_tag high_pressure_limit stale_seconds poll_interval slew_per_second flow_response_timeout",
            "제어 / AutoScan": "kp ki filter_tau deadband trim_limit lock_error release_error flow_tolerance zero_tolerance scan_min_flow scan_step scan_max_flow scan_max_pressure scan_dwell scan_timeout scan_window scan_hold scan_std scan_slope scan_mean_delta",
            "프로토콜 / 보정": "nex_baud terminator serial_timeout ack_pattern flow_pattern cpt_a cpt_b cpt_zero_status_is_measurement pressure_reference pressure_min pressure_max pressure_label",
        }
        for title, keys in groups.items():
            page = QWidget(); form = QFormLayout(page)
            for key in keys.split():
                old = getattr(cfg, key)
                if isinstance(old, bool):
                    widget = QCheckBox(); widget.setChecked(old)
                elif key in ("cpt_port", "nex_port"):
                    widget = QComboBox(); widget.setEditable(True)
                    widget.addItems([p["port"] for p in inventory]); widget.setCurrentText(old)
                else: widget = QLineEdit(str(old))
                fields[key] = widget; form.addRow(key.replace("_", " "), widget)
            scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(page); tabs.addTab(scroll, title)
        save_button = QPushButton("설정 저장"); layout.addWidget(save_button)
        def save():
            try:
                values = asdict(cfg)
                for key, widget in fields.items():
                    old = values[key]
                    if isinstance(old, bool): value = widget.isChecked()
                    else:
                        text = widget.currentText() if isinstance(widget, QComboBox) else widget.text()
                        if isinstance(old, (float, int)):
                            value = core.number(text, name=key)
                            if isinstance(old, int):
                                if int(value) != value: raise core.ValidationError(f"{key}: 정수가 필요합니다.")
                                value = int(value)
                        else: value = text.strip()
                    values[key] = value
                for kind in ("cpt", "nex"):
                    if values[f"{kind}_port"] != getattr(cfg, f"{kind}_port"):
                        values[f"{kind}_serial"] = ""; values[f"{kind}_location"] = ""
                    matches = [p for p in inventory if p["port"].upper() == values[f"{kind}_port"].upper()]
                    if len(matches) == 1:
                        values[f"{kind}_serial"] = matches[0]["serial"]
                        values[f"{kind}_location"] = matches[0]["location"]
                self.send("config", idx, config=core.ChannelConfig(**values).validate(), success=dialog.accept)
            except Exception as exc: QMessageBox.warning(dialog, "설정 확인", str(exc))
        save_button.clicked.connect(save)
        self.retain_dialog(dialog)

    def export_live(self):
        destination = QFileDialog.getExistingDirectory(self, "CSV / PNG / PDF / SVG 저장")
        if not destination: return
        end = self.paused[0] if self.paused else time.time()
        start = end-float(self.window.currentText()); idx = self.current
        self.job(lambda: core.export_recording(self.engine.store.db_path, destination, idx, start, end),
                 lambda paths: self.status.setText(f"내보내기 완료: {destination}"))

    def diagnostics(self):
        path, _ = QFileDialog.getSaveFileName(self, "진단 ZIP 저장", "MFCPT_diagnostics.zip", "ZIP (*.zip)")
        if path:
            views = self.engine.snapshot()
            self.job(lambda: core.diagnostics_archive(self.engine.store, self.engine.root, path, views),
                     lambda value: self.status.setText(f"진단 저장 완료: {path}"))

    def open_history(self):
        path, _ = QFileDialog.getOpenFileName(self, "압력 / 유량 기록", str(self.engine.root / "sessions"), "SQLite (*.sqlite *.db)")
        if path:
            self.job(lambda: core.history_info(path), lambda info: self.retain_dialog(HistoryDialog(self, path, info)))

    def begin_shutdown(self):
        if self.closing: return
        self.closing = True
        self.send("shutdown")
        self.setEnabled(False)
        for dialog in self.dialogs[:]: dialog.close()

    def jobs_finished(self):
        return all(f.done() for f, callback in self.jobs)

    def finish_shutdown(self):
        self.timer.stop()
        self.pool.shutdown(wait=True)


class HistoryDialog(QDialog):
    def __init__(self, panel, path, info):
        super().__init__(panel)
        self.panel, self.path, self.info = panel, path, info
        self.loaded = None; self.request_number = 0; self.alive = True
        self.finished.connect(lambda result: setattr(self, "alive", False))
        self.setWindowTitle("압력 / 유량 기록 · " + Path(path).name); self.resize(1000, 740)
        root = QVBoxLayout(self)
        controls = QHBoxLayout(); root.addLayout(controls)
        self.channel = QComboBox(); self.channel.addItems([str(c) for c in info["channels"]])
        controls.addWidget(QLabel("CH")); controls.addWidget(self.channel)
        self.start = QDoubleSpinBox(); self.end = QDoubleSpinBox()
        span = max(.001, (info["end"] or 0)-(info["start"] or 0))
        for widget in (self.start, self.end): widget.setRange(0, span); widget.setDecimals(3)
        self.end.setValue(span)
        controls.addWidget(QLabel("시작/끝 (기록 시작 후 s)")); controls.addWidget(self.start); controls.addWidget(self.end)
        button("구간 보기", self.refresh, controls)
        button("전체", self.all, controls)
        button("CSV + 그림 내보내기", self.export, controls)
        self.chart = core.TrendFigure(); style_trend(self.chart)
        self.canvas = LockedCanvas(self.chart.figure)
        root.addWidget(NavigationToolbar2QT(self.canvas, self)); root.addWidget(self.canvas, 1)
        self.detail = QLabel("그래프를 클릭하면 해당 시점의 기록을 확인합니다."); self.detail.setWordWrap(True); root.addWidget(self.detail)
        self.canvas.mpl_connect("button_press_event", self.inspect)
        self.refresh()

    def bounds(self):
        origin = self.info["start"] or 0
        return origin+self.start.value(), origin+self.end.value(), int(self.channel.currentText() or 1)

    def all(self):
        self.start.setValue(0); self.end.setValue(self.end.maximum()); self.refresh()

    def refresh(self):
        start, end, idx = self.bounds()
        if not start < end: self.detail.setText("기록이 없거나 시간 구간이 올바르지 않습니다."); return
        self.request_number += 1; generation = self.request_number
        def done(data):
            if not self.alive or generation != self.request_number: return
            self.loaded = (start, end, idx)
            cfg = core.range_config(data["info"]["metadata"], idx, start, end)
            self.chart.reset_limits()
            self.chart.update(data["control"], end, end-start, cfg.get("flow_unit", "device unit"), live=False,
                              pressure_rows=data["pressure"], pressure_label=cfg.get("pressure_label", "Pressure"))
            refresh_trend_labels(self.chart)
            self.canvas.draw_idle()
            self.detail.setText(f"표시 구간 {end-start:.3f} s · 표시 bin {data['bin_seconds']:.6g} s")
        self.panel.job(lambda: core.history_plot(self.path, idx, start, end), done)

    def inspect(self, event):
        if self.loaded is None or event.xdata is None: return
        start, end, idx = self.loaded; wall = start+event.xdata
        def done(data):
            if self.alive:
                self.detail.setText(str(data)); self.chart.set_cursor(wall-start); self.canvas.draw_idle()
        self.panel.job(lambda: core.history_inspect(self.path, idx, wall, start, end), done)

    def export(self):
        start, end, idx = self.bounds()
        path = QFileDialog.getExistingDirectory(self, "선택 구간 저장")
        if path and start < end:
            self.panel.job(lambda: core.export_recording(self.path, path, idx, start, end),
                           lambda value: self.panel.status.setText(f"내보내기 완료: {path}"))

    def closeEvent(self, event):
        self.alive = False
        super().closeEvent(event)
