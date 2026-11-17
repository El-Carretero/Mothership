"""Qt controls and experiment viewer. All instrument I/O runs in a worker."""
from __future__ import annotations

import copy
import json
import threading
import traceback
from pathlib import Path

import numpy as np
from PySide6.QtCore import Qt, QThread, QTimer, Signal, Slot, QUrl
from qt_helpers import show_warning
from PySide6.QtGui import QDesktopServices, QImage, QPixmap
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QGridLayout, QFormLayout, QTabWidget, QGroupBox, QLineEdit, QComboBox,
    QDoubleSpinBox, QSpinBox, QCheckBox, QFileDialog, QMessageBox, QSplitter,
    QScrollArea, QPlainTextEdit, QProgressBar, QSlider, QDialog, QSizePolicy,
)

from . import __version__
from .config import ROLES, ROLE_LABELS, default_config, merge_defaults, settings_path
from .storage import atomic_json, load_manifest, read_image, safe_relative


STYLE = """
QMainWindow, QDialog { background: #101923; color: #e4edf6; }
QWidget { background: #101923; font-family: 'Segoe UI', 'Malgun Gothic'; font-size: 12px; color: #e4edf6; }
QTabWidget::pane, QGroupBox { border: 1px solid #324150; border-radius: 5px; }
QGroupBox { margin-top: 12px; padding-top: 10px; font-weight: bold; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
QTabBar::tab { background: #1a2836; padding: 9px 10px; }
QTabBar::tab:selected { background: #2b465e; color: #8bd8ff; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit {
 background: #182633; border: 1px solid #3b5265; padding: 5px; border-radius: 3px; }
QComboBox QAbstractItemView { background: #182633; selection-background-color: #38617c; }
QPushButton { background: #253c4e; border: 1px solid #45647b; border-radius: 4px; padding: 7px 10px; }
QPushButton:hover { background: #36566f; }
QPushButton:disabled { color: #6c7a88; background: #1a2630; }
QPushButton#capture { background: #087f90; border: 1px solid #26c3d4; font-weight: bold; }
QPushButton#stop { background: #72392f; }
QLabel#muted { color: #9ab0c3; }
QLabel#warning { color: #ffc77c; }
QLabel#title { font-size: 22px; font-weight: bold; }
QLabel#role { color: #89d9ec; font-size: 16px; font-weight: bold; }
QScrollArea { border: 0; background: transparent; }
QProgressBar { background: #182633; border: 1px solid #344c60; text-align: center; height: 18px; }
QProgressBar::chunk { background: #1190a1; }
QSlider::groove:horizontal { height: 5px; background: #344c60; }
QSlider::handle:horizontal { background: #6bd1e4; width: 14px; margin: -5px 0; border-radius: 6px; }
QToolTip { background: #edf6fb; color: #152531; }
"""


def note(text, warning=False):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setObjectName("warning" if warning else "muted")
    return label


def number(value, minimum, maximum, decimals=3, suffix=""):
    widget = QDoubleSpinBox()
    widget.setDecimals(decimals)
    widget.setRange(minimum, maximum)
    widget.setValue(float(value))
    widget.setSuffix(suffix)
    widget.setKeyboardTracking(False)
    return widget


def combo(options, current):
    widget = QComboBox()
    for label, value in options:
        widget.addItem(label, value)
    index = widget.findData(current)
    if index >= 0:
        widget.setCurrentIndex(index)
    return widget


class Worker(QThread):
    event = Signal(dict)
    failed = Signal(str)

    def __init__(self, operation, parent=None):
        super().__init__(parent)
        self.operation = operation
        self.cancel = threading.Event()

    def run(self):
        try:
            self.operation(self.event.emit, self.cancel)
        except Exception as exc:
            self.event.emit({"type": "log", "message": traceback.format_exc()})
            path = getattr(exc, "experiment_path", None)
            if path:
                self.event.emit({"type": "experiment", "path": str(path)})
            self.failed.emit(str(exc))


class ImagePane(QLabel):
    """Display-only scaling; acquisition samples are never modified."""
    def __init__(self, placeholder):
        super().__init__()
        self.original = None
        self.placeholder = placeholder
        self.setText(placeholder)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(220, 150)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setStyleSheet("background: #0a1017; border: 1px solid #2a4052; color: #829aae;")
        self.setToolTip("더블 클릭: 큰 창에서 보기")

    def clear_image(self, text=None):
        self.original = None
        self.clear()
        self.setText(text or self.placeholder)

    def set_file(self, path):
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self.clear_image("이미지를 읽을 수 없습니다")
        else:
            self.original = pixmap
            self.render()

    def set_array(self, array):
        array = np.asarray(array)
        lo, hi = np.percentile(array, (0.5, 99.5))
        if hi <= lo:
            lo, hi = 0, max(1, float(array.max()))
        pixels = np.ascontiguousarray(np.clip((array.astype(float) - lo) * 255 / (hi - lo), 0, 255).astype(np.uint8))
        qimage = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.strides[0], QImage.Format.Format_Grayscale8).copy()
        self.original = QPixmap.fromImage(qimage)
        self.render()

    def render(self):
        if self.original is not None:
            self.setPixmap(self.original.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.render()

    def mouseDoubleClickEvent(self, event):
        if self.original is None:
            return
        dialog = QDialog(self.window())
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(self.placeholder)
        dialog.resize(1100, 800)
        layout = QVBoxLayout(dialog)
        image = ImagePane(self.placeholder)
        image.original = self.original
        layout.addWidget(image)
        dialog.exec()


class MainWindow(QMainWindow):
    def __init__(self, demo=False, settings_file=None, output=None):
        super().__init__()
        self.settings_file = Path(settings_file) if settings_file else settings_path()
        self.config = default_config()
        startup_error = None
        if self.settings_file.is_file():
            try:
                self.config = merge_defaults(json.loads(self.settings_file.read_text(encoding="utf-8")))
            except Exception as exc:
                startup_error = f"설정 읽기 실패 — 기본값 사용: {exc}"
        if demo:
            self.config["backend"] = "demo"
        if output:
            self.config["output_root"] = str(output)
        self.worker = None
        self.experiment = None
        self.manifest = None
        self.rows = {}
        self.indices = []
        self.loaded_display = None
        self.camera_fields = {}
        self.detected_cameras = {}
        self.analysis_fields = {}
        self.setWindowTitle(f"DG645 · Manta Dual Acquisition — v{__version__}")
        self.resize(1540, 1060)
        self.setMinimumSize(1180, 800)
        self.setStyleSheet(STYLE)
        self._build_ui()
        self.update_plan_label()
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(700)
        self.refresh_timer.timeout.connect(self.refresh_experiment)
        self.refresh_timer.start()
        self.play_timer = QTimer(self)
        self.play_timer.setInterval(250)
        self.play_timer.timeout.connect(self.play_next)
        if startup_error:
            self.log(startup_error)

    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        titlebar = QHBoxLayout()
        title = QLabel(f"DUAL INTERFEROMETRY  /  {__version__}")
        title.setObjectName("title")
        titlebar.addWidget(title)
        titlebar.addStretch()
        self.backend = combo([("실제 장비", "hardware"), ("DEMO · 합성 영상", "demo")], self.config["backend"])
        self.backend.setMinimumWidth(185)
        self.backend.currentIndexChanged.connect(self.update_plan_label)
        titlebar.addWidget(self.backend)
        layout.addLayout(titlebar)
        layout.addWidget(note("DG645 1회 시작 → 두 카메라 AcquisitionStart → 내부 FPS로 유한 촬영. 후속 프레임의 정밀 동시는 보장되지 않습니다.", True))
        layout.addWidget(note("DG / 촬영 탭에서 실제 배선 프로필을 확인하세요. Manta1=Nomarski, Manta2=Mach–Zehnder 역할입니다.", True))
        split = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(split, 1)
        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setContentsMargins(0, 0, 4, 0)
        self.tabs = QTabWidget()
        self.tabs.setMinimumWidth(370)
        left.addWidget(self.tabs, 1)
        self._timing_tab()
        self._camera_tab()
        self._analysis_tab()
        self._storage_tab()
        self.plan_label = note("")
        left.addWidget(self.plan_label)
        actions = QHBoxLayout()
        self.capture_button = QPushButton("새 실험 촬영")
        self.capture_button.setObjectName("capture")
        self.capture_button.clicked.connect(self.start_capture)
        self.stop_button = QPushButton("중지")
        self.stop_button.setObjectName("stop")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop)
        actions.addWidget(self.capture_button, 2)
        actions.addWidget(self.stop_button)
        left.addLayout(actions)
        self.progress = QProgressBar()
        self.progress.setValue(0)
        left.addWidget(self.progress)
        self.activity = QLabel("대기")
        left.addWidget(self.activity)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(500)
        self.logs.setMaximumHeight(125)
        left.addWidget(self.logs)
        split.addWidget(controls)
        right = QWidget()
        view = QVBoxLayout(right)
        view.setContentsMargins(4, 0, 0, 0)
        buttons = QHBoxLayout()
        self.open_button = QPushButton("실험 열기")
        self.open_button.clicked.connect(self.choose_experiment)
        self.analyze_button = QPushButton("현재 설정으로 분석")
        self.analyze_button.clicked.connect(self.start_analysis)
        self.analyze_button.setEnabled(False)
        folder_button = QPushButton("폴더 보기")
        folder_button.clicked.connect(self.open_folder)
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.analyze_button)
        buttons.addWidget(folder_button)
        buttons.addStretch()
        view.addLayout(buttons)
        self.experiment_label = note("저장된 실험을 열거나 새 촬영을 시작하세요.")
        self.experiment_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        view.addWidget(self.experiment_label)
        nav = QHBoxLayout()
        self.previous_button = QPushButton("◀ 이전")
        self.previous_button.clicked.connect(lambda: self.step_shot(-1))
        self.next_button = QPushButton("다음 ▶")
        self.next_button.clicked.connect(lambda: self.step_shot(1))
        self.play_button = QPushButton("재생")
        self.play_button.setCheckable(True)
        self.play_button.toggled.connect(self.toggle_play)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.valueChanged.connect(self.show_position)
        self.slider.sliderPressed.connect(lambda: self.follow_latest.setChecked(False))
        self.slider.actionTriggered.connect(lambda action: self.follow_latest.setChecked(False))
        self.shot_number = QSpinBox()
        self.shot_number.setRange(0, 0)
        self.shot_number.setPrefix("Shot ")
        self.shot_number.valueChanged.connect(self.select_shot)
        self.shot_number.editingFinished.connect(lambda: self.follow_latest.setChecked(False))
        for w in (self.previous_button, self.play_button, self.slider, self.next_button, self.shot_number):
            nav.addWidget(w, 1 if w is self.slider else 0)
        view.addLayout(nav)
        self.shot_label = note("000000 = 고정 Reference · 원본 밝기 조절은 화면 표시에만 적용")
        view.addWidget(self.shot_label)
        self.follow_latest = QCheckBox("촬영 중 최신 샷 따라가기")
        self.follow_latest.setChecked(True)
        view.addWidget(self.follow_latest)
        grid = QGridLayout()
        self.panes = {}
        self.role_info = {}
        self.role_metadata = {}
        self.metadata_buttons = {}
        for col, role in enumerate(ROLES):
            label = QLabel(ROLE_LABELS[role])
            label.setObjectName("role")
            grid.addWidget(label, 0, col)
            self.panes[role] = {}
            for row, (key, text) in enumerate((("raw", "RAW · 원본"), ("phase_png", "PHASE · rad"), ("density_png", "DENSITY · Ar cm⁻³"))):
                container = QWidget()
                box = QVBoxLayout(container)
                box.setContentsMargins(0, 0, 0, 0)
                box.setSpacing(3)
                box.addWidget(note(text))
                pane = ImagePane(text + "\n데이터 없음")
                box.addWidget(pane, 1)
                self.panes[role][key] = pane
                grid.addWidget(container, row + 1, col)
                grid.setRowStretch(row + 1, 1)
            self.role_info[role] = note("")
            details = QWidget()
            details_layout = QVBoxLayout(details)
            details_layout.setContentsMargins(0, 0, 0, 0)
            details_layout.addWidget(self.role_info[role])
            details_button = QPushButton("분석 조건 · 경고 보기")
            details_button.setEnabled(False)
            details_button.clicked.connect(lambda checked=False, r=role: self.show_analysis_details(r))
            self.metadata_buttons[role] = details_button
            details_layout.addWidget(details_button)
            grid.addWidget(details, 4, col)
        view.addLayout(grid, 1)
        split.addWidget(right)
        split.setSizes([390, 1150])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)

    def new_tab(self, title):
        area = QScrollArea()
        area.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setSpacing(12)
        area.setWidget(content)
        self.tabs.addTab(area, title)
        return layout

    def _timing_tab(self):
        layout = self.new_tab("DG / 촬영")
        dg = self.config["dg"]
        self.dg_fields = {}
        self.host = QLineEdit(dg["host"])
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(dg["port"])
        form = QFormLayout()
        form.addRow("DG645 IP", self.host)
        form.addRow("TCP 포트", self.port)
        self.wiring_profile = combo([
            ("기존: AB=밸브 · CD=Manta1 · EF=Manta2 · GH=미사용", "legacy"),
            ("2밸브: AB=Valve1 · CD=Valve2 · EF=Manta1 · GH=Manta2", "dual_valve"),
        ], dg.get("wiring_profile", "legacy"))
        self.wiring_profile.setMinimumContentsLength(18)
        self.wiring_profile.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.wiring_profile.setToolTip("legacy: AB=Valve1, CD=Manta1, EF=Manta2\ndual_valve: AB=Valve1, CD=Valve2, EF=Manta1, GH=Manta2")
        form.addRow("출력 배선", self.wiring_profile)
        self.wiring_profile.currentIndexChanged.connect(self.update_plan_label)
        layout.addLayout(form)
        check = QPushButton("DG 연결 확인 (트리거 없음)")
        check.clicked.connect(self.check_dg)
        layout.addWidget(check)
        self.dg_test_button = QPushButton("DG 1회 출력 시험 (밸브 동작)")
        self.dg_test_button.clicked.connect(self.test_dg_output)
        layout.addWidget(self.dg_test_button)
        layout.addWidget(note("출력 시험은 선택한 배선 프로필의 밸브·카메라 출력을 1회 구동합니다. 실제 밸브가 동작하며 영상은 촬영하지 않습니다.", True))
        form = QFormLayout()
        definitions = [
            ("camera_delay_ms", "두 카메라 시작 지연", 0, 1e6, 3, " ms"),
            ("camera_width_us", "두 카메라 펄스폭", 6, 1e6, 3, " µs"),
            ("valve_delay_ms", "Valve1 / AB 지연", 0, 1e6, 3, " ms"),
            ("valve_width_ms", "Valve1 / AB 펄스폭", .001, 1e6, 3, " ms"),
            ("valve2_delay_ms", "Valve2 / CD 지연 (2밸브)", 0, 1e6, 3, " ms"),
            ("valve2_width_ms", "Valve2 / CD 펄스폭 (2밸브)", .001, 1e6, 3, " ms"),
            ("camera_amplitude_v", "두 카메라 진폭", .5, 5, 2, " V"),
            ("valve_amplitude_v", "Valve1 / AB 진폭", .5, 5, 2, " V"),
            ("valve2_amplitude_v", "Valve2 / CD 진폭 (2밸브)", .5, 5, 2, " V"),
        ]
        for key, label, low, high, digits, suffix in definitions:
            widget = number(dg[key], low, high, digits, suffix)
            self.dg_fields[key] = widget
            widget.valueChanged.connect(self.update_plan_label)
            form.addRow(label, widget)
        layout.addLayout(form)
        layout.addWidget(note("지연 기준: T0. 각 밸브는 실험당 1회. 출력 offset = 0 V. DG 진폭은 50 Ω 부하 기준이며 실제 입력 전압을 확인하세요."))
        acquisition = self.config["acquisition"]
        form = QFormLayout()
        self.mode = combo([("Continuous", "continuous"), ("Single shot", "single")], acquisition["mode"])
        self.fps = number(acquisition["fps"], 1, 60, 3, " Hz")
        self.duration = number(acquisition["duration_s"], .001, 10, 3, " s")
        self.single_delay = number(acquisition["single_measure_delay_ms"], 0, 1e6, 3, " ms")
        self.auto_analyze = QCheckBox("촬영 완료 후 자동 분석")
        self.auto_analyze.setChecked(acquisition["auto_analyze"])
        for label, widget in (("샷 모드", self.mode), ("카메라 FPS", self.fps), ("촬영 시간", self.duration), ("Single: AB 이후 측정", self.single_delay)):
            form.addRow(label, widget)
        layout.addLayout(form)
        layout.addWidget(self.auto_analyze)
        layout.addWidget(note("첫 프레임은 밸브 열기 전 Ref입니다. 진공 상태는 별도 확인이 필요합니다. Single은 Ref 1장 + 측정 1장입니다. 중지를 눌러도 이미 예약된 밸브 펄스는 완료됩니다.", True))
        self.mode.currentIndexChanged.connect(self.update_plan_label)
        for widget in (self.fps, self.duration, self.single_delay):
            widget.valueChanged.connect(self.update_plan_label)
        layout.addStretch()

    def _camera_tab(self):
        layout = self.new_tab("카메라")
        self.detect_button = QPushButton("카메라 검색")
        self.detect_button.clicked.connect(self.detect_cameras)
        layout.addWidget(self.detect_button)
        for camera in self.config["cameras"]:
            role = camera["role"]
            group = QGroupBox(ROLE_LABELS[role])
            form = QFormLayout(group)
            camera_id = QComboBox()
            camera_id.setEditable(True)
            camera_id.addItem(camera["id"])
            fields = dict(id=camera_id,
                exposure_us=number(camera["exposure_us"], .01, 1e7, 2, " µs"),
                gain_db=number(camera["gain_db"], 0, 50, 2, " dB"),
                pixel_format=combo([(f, f) for f in ("Mono12Packed", "Mono12", "Mono8")], camera["pixel_format"]))
            self.camera_fields[role] = fields
            for key, label in (("id", "카메라 ID"), ("exposure_us", "노출"), ("gain_db", "Gain"), ("pixel_format", "Pixel format")):
                form.addRow(label, fields[key])
            fields["auto_pack_12bit"] = QCheckBox("FPS 부족 시 Mono12Packed 자동 적용 (12비트 유지)")
            fields["auto_pack_12bit"].setChecked(camera.get("auto_pack_12bit", True))
            form.addRow(fields["auto_pack_12bit"])
            fields["exposure_us"].valueChanged.connect(self.update_plan_label)
            layout.addWidget(group)
        layout.addWidget(note("장비가 지원하는 범위와 형식은 촬영 전에 확인됩니다. Mono12/Mono12Packed는 저장 시 uint16의 0–4095 값을 유지합니다. 노출과 Gain은 수동 설정입니다."))
        layout.addWidget(note("Gigabit PoE 스위치와 PC Gigabit NIC가 필요합니다. 두 카메라의 IP는 서로 달라야 합니다. 카메라 ID와 광학계의 실제 연결을 확인하세요.", True))
        layout.addStretch()

    def _analysis_tab(self):
        layout = self.new_tab("분석")
        layout.addWidget(note("고정 진공 Ref → Fourier 위상차 → 광경로 평균 중성 Ar 밀도. 파장·광경로·부호·2π 차수를 확인하세요. 이물질 복원 기능은 포함되지 않습니다.", True))
        for role in ROLES:
            values = self.config["analysis"][role]
            group = QGroupBox(ROLE_LABELS[role])
            form = QFormLayout(group)
            fields = {
                "wavelength_nm": number(values["wavelength_nm"], 468, 2059, 3, " nm"),
                "path_length_mm": number(values["path_length_mm"], .0001, 1000, 4, " mm"),
                "pixel_size_um": number(values.get("pixel_size_um", 0), 0, 1e5, 4, " µm/px"),
                "filter_radius": number(values["filter_radius"], .001, .45, 4, " cyc/px"),
                "carrier_x": number(.06 if values["carrier_x"] is None else values["carrier_x"], -.49, .49, 5),
                "carrier_y": number(.01 if values["carrier_y"] is None else values["carrier_y"], -.49, .49, 5),
                "phase_sign": combo([("+1", 1), ("−1", -1)], values["phase_sign"]),
            }
            branch = QSpinBox()
            branch.setRange(-100000, 100000)
            branch.setValue(values["phase_branch"])
            fields["phase_branch"] = branch
            auto = QCheckBox("Ref에서 carrier 자동 검출")
            auto.setChecked(values["carrier_x"] is None)
            fields["auto_carrier"] = auto
            for key, label in (("wavelength_nm", "레이저 파장"), ("path_length_mm", "가스 광경로"), ("pixel_size_um", "물체면 배율 (0=px)"), ("phase_sign", "위상 부호"), ("phase_branch", "추가 2π 차수")):
                form.addRow(label, fields[key])
            form.addRow(auto)
            form.addRow("Carrier X", fields["carrier_x"])
            form.addRow("Carrier Y", fields["carrier_y"])
            form.addRow("FFT 필터 반경", fields["filter_radius"])
            for key in ("carrier_x", "carrier_y"):
                fields[key].setEnabled(not auto.isChecked())
            auto.toggled.connect(lambda checked, f=fields: [f[k].setEnabled(not checked) for k in ("carrier_x", "carrier_y")])
            if role == "nomarski":
                fields["nomarski_mode"] = combo([
                    ("이상적: 한 경로가 진공", "ideal_reference_arm"),
                    ("수직 shear 적분", "finite_shear"),
                    ("차분 위상만 (밀도 없음)", "differential_only")], values["nomarski_mode"])
                fields["shear_px"] = number(values.get("shear_px", 0), 0, 579, 3, " px")
                fields["shear_boundary"] = combo([("위쪽 경계 φ=0", "top"), ("아래쪽 경계 φ=0", "bottom")], values.get("shear_boundary", "top"))
                form.addRow("Nomarski 모델", fields["nomarski_mode"])
                form.addRow("수직 shear", fields["shear_px"])
                form.addRow("적분 경계", fields["shear_boundary"])
                form.addRow(note("기본 모델은 한쪽 광선이 진공을 지나는 이상 조건입니다. 두 광선 모두 가스셀을 통과하면 측정한 shear와 알려진 경계가 필요합니다.", True))
            self.analysis_fields[role] = fields
            layout.addWidget(group)
        layout.addStretch()

    def _storage_tab(self):
        layout = self.new_tab("저장")
        layout.addWidget(QLabel("기본 저장 위치"))
        self.output = QLineEdit(self.config["output_root"])
        layout.addWidget(self.output)
        choose = QPushButton("저장 위치 선택")
        choose.clicked.connect(self.choose_output)
        layout.addWidget(choose)
        self.file_format = combo([("TIFF · 무손실 8/16-bit", "TIFF"), ("PNG · 무손실 8/16-bit", "PNG"), ("NumPy · 원본 배열", "NPY")], self.config["acquisition"]["file_format"])
        layout.addWidget(self.file_format)
        layout.addWidget(note("폴더: YYYYMMDD_HHMMSS_ExpN\n파일: YYYYMMDD_HHMMSS_ExpN_000001.tiff\n\n각 광학계의 raw 폴더에 분리 저장됩니다. 000000은 변경하지 않는 Reference입니다. Exp 번호는 저장 위치별로 이어집니다.\n\n분석 결과: 위상/밀도 PNG, 수치 배열 NPZ, 분석 조건 JSON. 촬영 조건과 프레임 ID는 experiment.json에 기록됩니다."))
        save = QPushButton("현재 설정 저장")
        save.clicked.connect(self.save_settings)
        layout.addWidget(save)
        layout.addStretch()

    def collect_config(self):
        config = copy.deepcopy(self.config)
        config["backend"] = self.backend.currentData()
        config["output_root"] = self.output.text().strip()
        config["dg"].update({key: w.value() for key, w in self.dg_fields.items()})
        config["dg"].update(host=self.host.text().strip(), port=self.port.value(), camera_offset_v=0, valve_offset_v=0, valve2_offset_v=0,
                            wiring_profile=self.wiring_profile.currentData())
        config["acquisition"].update(mode=self.mode.currentData(), fps=self.fps.value(), duration_s=self.duration.value(),
            single_measure_delay_ms=self.single_delay.value(), auto_analyze=self.auto_analyze.isChecked(), file_format=self.file_format.currentData())
        config["cameras"] = []
        for role in ROLES:
            fields = self.camera_fields[role]
            camera_id = fields["id"].currentText().strip()
            camera = dict(role=role, id=camera_id, exposure_us=fields["exposure_us"].value(),
                          gain_db=fields["gain_db"].value(), pixel_format=fields["pixel_format"].currentData(),
                          auto_pack_12bit=fields["auto_pack_12bit"].isChecked())
            previous = next((c for c in self.config["cameras"] if c["role"] == role), {})
            # Retain the binding across restarts. A newly discovered ID obtains
            # its serial from the actual enumeration, never from list order.
            serial = previous.get("serial") if previous.get("id") == camera_id else None
            if not serial:
                serial = self.detected_cameras.get(camera_id, {}).get("serial")
            if serial:
                camera["serial"] = str(serial)
            config["cameras"].append(camera)
            settings = config["analysis"][role]
            for key, widget in self.analysis_fields[role].items():
                if key != "auto_carrier":
                    settings[key] = widget.currentData() if isinstance(widget, QComboBox) else widget.value()
            if self.analysis_fields[role]["auto_carrier"].isChecked():
                settings["carrier_x"] = settings["carrier_y"] = None
        return config

    def update_plan_label(self, *args):
        if not hasattr(self, "plan_label") or not hasattr(self, "file_format"):
            return
        single = self.mode.currentData() == "single"
        self.fps.setEnabled(not single)
        self.duration.setEnabled(not single)
        self.single_delay.setEnabled(single)
        for key, widget in self.dg_fields.items():
            if key.startswith("valve2_"):
                widget.setEnabled(self.wiring_profile.currentData() == "dual_valve")
        from .engine import build_plan
        try:
            config = self.collect_config()
            # Preview timing even before real camera IDs have been selected.
            config["backend"] = "demo"
            plan = build_plan(config)
            self.plan_label.setText(f"카메라당 Ref 1 + 측정 {plan['measurement_count_per_camera']}장\n실효 FPS {plan['effective_fps']:.4g} Hz · {self.wiring_profile.currentText()}")
        except Exception as exc:
            self.plan_label.setText(f"설정 확인: {exc}")

    def log(self, text):
        self.logs.appendPlainText(str(text))

    def save_settings(self):
        try:
            self.config = self.collect_config()
            atomic_json(self.settings_file, self.config)
            self.log("설정을 저장했습니다.")
        except Exception as exc:
            QMessageBox.warning(self, "설정 저장", str(exc))

    def start_worker(self, operation, description):
        if self.worker is not None:
            return
        self.play_button.setChecked(False)
        self.worker = Worker(operation, self)
        self.worker.event.connect(self.on_event, Qt.ConnectionType.QueuedConnection)
        self.worker.failed.connect(self.worker_failed, Qt.ConnectionType.QueuedConnection)
        self.worker.finished.connect(self.worker_finished, Qt.ConnectionType.QueuedConnection)
        self.set_busy(True)
        self.activity.setText(description)
        self.progress.setValue(0)
        self.worker.start()

    def set_busy(self, busy):
        self.tabs.setEnabled(not busy)
        self.backend.setEnabled(not busy)
        self.capture_button.setEnabled(not busy)
        self.open_button.setEnabled(not busy)
        self.analyze_button.setEnabled(not busy and bool(self.manifest and self.manifest.get("reference_sequence_validated")))
        self.stop_button.setEnabled(busy)

    def start_capture(self):
        from .engine import build_plan, run_capture
        try:
            config = self.collect_config()
            build_plan(config)
            atomic_json(self.settings_file, config)
            self.config = config
        except Exception as exc:
            QMessageBox.warning(self, "촬영 설정 확인", str(exc))
            return
        self.start_worker(lambda emit, cancel: run_capture(config, emit, cancel), "촬영 준비")

    def start_analysis(self):
        if not self.experiment:
            return
        from .engine import run_analysis
        path = self.experiment
        settings = self.collect_config()["analysis"]
        self.start_worker(lambda emit, cancel: run_analysis(path, settings, emit, cancel), "촬영 후 분석")

    def stop(self):
        if self.worker:
            self.worker.cancel.set()
            self.stop_button.setEnabled(False)
            self.activity.setText("중지 처리 중 · 예약된 DG 펄스 완료 대기")
            self.log("중지 요청: 이미 시작된 밸브 출력은 취소되지 않습니다.")

    @Slot(str)
    def worker_failed(self, text):
        self.log("ERROR: " + text)
        show_warning(self, "작업 오류", text)

    @Slot()
    def worker_finished(self):
        worker = self.worker
        self.worker = None
        if worker:
            worker.deleteLater()
        self.set_busy(False)
        self.refresh_experiment(force=True)
        # Live-follow may have reached any frame before the worker finishes.
        # Always open the first measurement afterwards unless the user browsed manually.
        if (self.follow_latest.isChecked() or self.shot_number.value() == 0) and 1 in self.indices:
            self.slider.setValue(self.indices.index(1))
        self.activity.setText("대기 · 로그 및 실험 상태 확인")

    @Slot(dict)
    def on_event(self, event):
        kind = event.get("type")
        if kind == "log":
            self.log(event["message"])
        elif kind == "state":
            self.activity.setText(event["message"])
        elif kind == "camera_format":
            widget = self.camera_fields[event["role"]]["pixel_format"]
            widget.setCurrentIndex(widget.findData(event["actual"]))
        elif kind == "progress":
            total = event["total"]
            self.progress.setMaximum(max(total, 1))
            self.progress.setValue(event["current"])
            self.activity.setText(f"{'촬영' if event['stage'] == 'capture' else '분석'}  {event['current']} / {total}")
        elif kind == "experiment":
            self.open_experiment(Path(event["path"]), load_settings=False)
        elif kind == "cameras":
            hardware = self.backend.currentData() == 'hardware'
            selectable = [c for c in event['items'] if not hardware or
                          ('Simulator' not in c.get('model', '') and
                           any(s in c.get('model', '') for s in ('G-046B', 'G046B')))]
            self.detected_cameras = {str(c["id"]): c for c in selectable}
            for fields in self.camera_fields.values():
                widget = fields["id"]
                current = widget.currentText()
                widget.clear()
                for camera in selectable:
                    widget.addItem(str(camera["id"]))
                    widget.setItemData(widget.count() - 1, f"{camera.get('model', '')} · {camera.get('serial', '')}", Qt.ItemDataRole.ToolTipRole)
                widget.setCurrentText(current)
            self.log(f"선택 가능한 카메라 {len(selectable)}대 · 시뮬레이터/다른 모델 {len(event['items'])-len(selectable)}대 제외. Manta1/Manta2 ID를 각각 지정하세요.")
            for camera in selectable:
                self.log(f"{camera['id']} · {camera.get('model', '')} · serial {camera.get('serial', '')}")
            for camera in event["items"]:
                if camera.get("error"):
                    self.log(f"{camera['id']}: 카메라 설정 조회 실패: {camera['error']}")
        elif kind == "done":
            self.log(f"{event['stage']}: {event['status']}")
            self.refresh_experiment(force=True)

    def detect_cameras(self):
        if self.backend.currentData() == "demo":
            self.on_event({"type": "cameras", "items": [{"id": "DEMO-NOMARSKI"}, {"id": "DEMO-MACH-ZEHNDER"}]})
            return
        def operation(emit, cancel):
            from .cameras import enumerate_cameras
            emit({"type": "cameras", "items": enumerate_cameras()})
        self.start_worker(operation, "카메라 검색")

    def check_dg(self):
        if self.backend.currentData() == "demo":
            self.log("DEMO: DG 연결을 생략했습니다.")
            return
        host, port = self.host.text().strip(), self.port.value()
        def operation(emit, cancel):
            from .dg645 import DG645
            instrument = DG645(host, port)
            try:
                identity = instrument.connect()
                emit({"type": "log", "message": f"DG645 연결 확인: {identity}"})
            finally:
                instrument.close()
        self.start_worker(operation, "DG645 연결 확인")

    def test_dg_output(self):
        from .dg_test import run_dg_output_test
        config = self.collect_config()
        self.start_worker(lambda emit, cancel: run_dg_output_test(config, emit, cancel),
                          "DG 단독 출력 시험 · 카메라 촬영 없음")

    def choose_output(self):
        folder = QFileDialog.getExistingDirectory(self, "저장 위치", self.output.text())
        if folder:
            self.output.setText(folder)

    def choose_experiment(self):
        folder = QFileDialog.getExistingDirectory(self, "experiment.json이 있는 실험 폴더", self.output.text())
        if folder:
            self.open_experiment(Path(folder))

    def open_experiment(self, path, load_settings=True):
        try:
            path = Path(path)
            if path.is_file():
                path = path.parent
            manifest = load_manifest(path)
            self.experiment, self.manifest = path, manifest
            self.loaded_display = None
            self.refresh_experiment(force=True)
            if load_settings:
                self.log("실험을 열었습니다. 재분석에는 분석 탭의 현재 설정을 사용합니다.")
            self.set_busy(self.worker is not None)
        except Exception as exc:
            QMessageBox.warning(self, "실험 열기", str(exc))

    def refresh_experiment(self, force=False):
        if not self.experiment:
            return
        try:
            manifest = load_manifest(self.experiment)
            old_index = self.shot_number.value()
            self.manifest = manifest
            self.rows = {(r["role"], int(r["index"])): r for r in manifest["shots"]}
            indices = sorted({int(r["index"]) for r in manifest["shots"]})
            changed = indices != self.indices
            self.indices = indices
            self.slider.blockSignals(True)
            self.slider.setRange(0, max(0, len(indices) - 1))
            capturing = self.worker is not None and manifest.get("status") not in ("complete", "failed", "cancelled")
            if capturing and self.follow_latest.isChecked() and indices:
                self.slider.setValue(len(indices) - 1)
            elif old_index in indices:
                self.slider.setValue(indices.index(old_index))
            self.slider.blockSignals(False)
            self.shot_number.setRange(min(indices, default=0), max(indices, default=0))
            synthetic = "[DEMO · 합성] " if manifest.get("synthetic_data") else ""
            self.experiment_label.setText(f"{synthetic}{manifest['name']}  |  촬영 {manifest.get('status')}  /  분석 {manifest.get('analysis_status', '미실행')}")
            self.experiment_label.setToolTip(str(self.experiment))
            if force or changed or self.worker:
                self.show_position(self.slider.value(), force=force)
        except Exception as exc:
            self.log(f"실험 상태 읽기: {exc}")

    def step_shot(self, direction):
        self.follow_latest.setChecked(False)
        self.slider.setValue(self.slider.value() + direction)

    def select_shot(self, index):
        if index in self.indices:
            self.slider.setValue(self.indices.index(index))

    def show_position(self, position, force=False):
        if not self.indices or position >= len(self.indices):
            self.role_metadata.clear()
            for role, panes in self.panes.items():
                for pane in panes.values():
                    pane.clear_image()
                self.role_info[role].setText("")
                self.metadata_buttons[role].setEnabled(False)
            return
        index = self.indices[position]
        self.shot_number.blockSignals(True)
        self.shot_number.setValue(index)
        self.shot_number.blockSignals(False)
        rows = [self.rows.get((role, index)) for role in ROLES]
        signature = (str(self.experiment), index, json.dumps(rows, sort_keys=True))
        if signature == self.loaded_display and not force:
            return
        self.loaded_display = signature
        sequence_verified = self.manifest.get("reference_sequence_validated", False)
        if sequence_verified:
            label = 'REFERENCE · 고정 진공 기준' if index == 0 else 'MEASUREMENT'
            count_label = f"전체 {len(self.indices)}쌍"
        else:
            label = '첫 수신 프레임 · Reference 미검증' if index == 0 else '수신 순서 · 샷 대응 미검증'
            count_label = f"{len(self.indices)}개 수신 인덱스 (카메라 간 짝 확정 아님)"
        self.shot_label.setText(f"{index:06d}  {label}  |  {count_label} · 더블 클릭: 확대")
        for role, row in zip(ROLES, rows):
            panes = self.panes[role]
            self.role_metadata.pop(role, None)
            self.metadata_buttons[role].setEnabled(False)
            panes["density_png"].setToolTip("더블 클릭: 큰 창에서 보기")
            if row is None:
                for pane in panes.values():
                    pane.clear_image("프레임 없음")
                self.role_info[role].setText("누락 / 수신 대기")
                continue
            try:
                panes["raw"].set_array(read_image(safe_relative(self.experiment, row["raw_path"])))
                outputs = row.get("analysis_files", {})
                for key in ("phase_png", "density_png"):
                    if outputs.get(key):
                        panes[key].set_file(safe_relative(self.experiment, outputs[key]))
                    else:
                        text = ("고정 Reference (자기 자신과 비교하지 않음)" if sequence_verified else "Reference/샷 대응 미검증\n완전한 촬영 시퀀스가 필요합니다") if index == 0 else (row.get("analysis_error") or "아직 분석되지 않았습니다\n촬영 후 분석 버튼을 누르세요")
                        if key == "density_png" and outputs:
                            text = "밀도 미산출 · Nomarski 모델/보정값 확인"
                        panes[key].clear_image(text)
                t = row.get("nominal_exposure_start_s")
                timing_label = f"T0 기준 예정 {t:.6f} s" if sequence_verified and t is not None else "프레임 순서/명목 시각 미검증"
                self.role_info[role].setText(f"Frame ID {row.get('frame_id', '—')} · {row.get('pixel_format', '')}\n{timing_label}")
                self.role_info[role].setToolTip(str(row["raw_path"]))
                metadata_path = outputs.get("metadata_json")
                if metadata_path:
                    try:
                        metadata = json.loads(safe_relative(self.experiment, metadata_path).read_text(encoding="utf-8"))
                        self.role_metadata[role] = metadata
                        self.metadata_buttons[role].setEnabled(True)
                        density_status = str(metadata.get("density_status", "unknown"))
                        density_label = "밀도 미산출" if density_status.startswith("unavailable") else "밀도: 가정 조건 확인"
                        warnings = metadata.get("warnings", [])
                        self.role_info[role].setText(self.role_info[role].text() +
                            f"\n{density_label} · 경고 {len(warnings)}건")
                        self.role_info[role].setToolTip(str(row["raw_path"]) + "\n" + density_status +
                            ("\n" + "\n".join(str(item) for item in warnings) if warnings else ""))
                        if density_status.startswith("unavailable"):
                            panes["density_png"].setToolTip("밀도 미산출: " + density_status + "\n분석 조건 · 경고 보기에서 원인을 확인하세요.")
                    except Exception as exc:
                        self.role_info[role].setText(self.role_info[role].text() + f"\n분석 메타데이터 읽기 실패: {exc}")
            except Exception as exc:
                for pane in panes.values():
                    pane.clear_image(f"읽기 실패: {exc}")

    def show_analysis_details(self, role):
        metadata = self.role_metadata.get(role)
        if not metadata:
            return
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(f"{ROLE_LABELS[role]} — 분석 조건 및 경고")
        dialog.resize(780, 620)
        layout = QVBoxLayout(dialog)
        layout.addWidget(note(f"밀도 상태: {metadata.get('density_status', 'unknown')}", True))
        text = QPlainTextEdit()
        text.setReadOnly(True)
        warnings = "\n".join(f"• {item}" for item in metadata.get("warnings", []))
        text.setPlainText("분석 경고\n" + (warnings or "없음") + "\n\n전체 분석 조건\n" +
                          json.dumps(metadata, ensure_ascii=False, indent=2))
        layout.addWidget(text, 1)
        close = QPushButton("닫기")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def toggle_play(self, enabled):
        self.play_button.setText("일시정지" if enabled else "재생")
        self.play_timer.start() if enabled else self.play_timer.stop()

    def play_next(self):
        if self.indices:
            self.slider.setValue((self.slider.value() + 1) % len(self.indices))

    def open_folder(self):
        path = self.experiment or Path(self.output.text())
        if path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def closeEvent(self, event):
        if self.worker:
            self.stop()
            self.log("현재 작업 정리가 끝나면 창을 닫을 수 있습니다.")
            event.ignore()
        else:
            try:
                atomic_json(self.settings_file, self.collect_config())
            except Exception:
                pass
            event.accept()
