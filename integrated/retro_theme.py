"""Presentation-only Windows 9x / laboratory-terminal theme for the local GUI."""
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication


CLASSIC_STYLE = """
QWidget {
    background: #c4c4b9; color: #151713;
    font-family: 'Tahoma', 'Gulim', 'Malgun Gothic'; font-size: 12px;
    border-radius: 0px;
}
QLabel { background: transparent; }
QMainWindow, QDialog { background: #c4c4b9; }
QWidget#consoleRoot { border: 2px solid #20231f; }
QFrame#masthead {
    background: #000080; border-top: 2px solid #ffffff;
    border-left: 2px solid #ffffff; border-right: 2px solid #171747;
    border-bottom: 2px solid #171747;
}
QLabel#brand { color: #ffffff; font-family: 'Consolas'; font-size: 25px; font-weight: bold; letter-spacing: 3px; }
QLabel#subtitle { color: #c8c8f1; font-family: 'Consolas', 'Gulim'; font-size: 11px; }
QLabel#edition { color: #ffffff; border: 1px solid #9696c3; padding: 6px 10px; font-family: 'Consolas'; font-weight: bold; }
QLabel#modeBadge {
    color: #181b10; background: #e2bd57; font-weight: bold; padding: 8px 12px;
    border-top: 2px solid #fff1b5; border-left: 2px solid #fff1b5;
    border-bottom: 2px solid #66532a; border-right: 2px solid #66532a;
}
QLabel#summary {
    background: #101a14; color: #b5e8ad; padding: 8px 12px;
    border-top: 2px solid #484b42; border-left: 2px solid #484b42;
    border-right: 2px solid #f1f1e7; border-bottom: 2px solid #f1f1e7;
    font-family: 'Consolas', 'Gulim'; font-size: 12px;
}
QPushButton, QToolButton {
    background: #c4c4b9; color: #11140e; padding: 5px 10px; min-height: 18px;
    border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
    border-bottom: 2px solid #45483e; border-right: 2px solid #45483e;
}
QPushButton:hover, QToolButton:hover { background: #d5d5ca; }
QPushButton:focus, QToolButton:focus { background: #e5dfb9; color: #000080; }
QPushButton:pressed, QToolButton:pressed, QToolButton:checked, QPushButton:checked {
    border-top-color: #45483e; border-left-color: #45483e;
    border-bottom-color: #ffffff; border-right-color: #ffffff; background: #aaaa9e;
}
QPushButton:disabled, QToolButton:disabled { color: #707166; background: #bcbcb1; }
QPushButton#stopAll, QPushButton#stopOutput, QPushButton#stop {
    background: #9b3028; color: #ffffff; font-weight: bold;
    border-top-color: #ec9e91; border-left-color: #ec9e91;
    border-bottom-color: #4e1714; border-right-color: #4e1714;
}
QPushButton#stopAll { min-width: 140px; min-height: 24px; }
QPushButton#stopAll:hover, QPushButton#stopOutput:hover, QPushButton#stop:hover { background: #b34437; }
QPushButton#stopAll:pressed, QPushButton#stopOutput:pressed, QPushButton#stop:pressed {
    border-top-color: #4e1714; border-left-color: #4e1714;
    border-bottom-color: #ec9e91; border-right-color: #ec9e91;
}
QPushButton#capture, QPushButton#startOutput {
    background: #126759; color: #ffffff; font-weight: bold;
    border-top-color: #73b9a2; border-left-color: #73b9a2;
    border-bottom-color: #063a30; border-right-color: #063a30;
}
QPushButton#capture:hover, QPushButton#startOutput:hover { background: #207b68; }
QPushButton#capture:pressed, QPushButton#startOutput:pressed {
    border-top-color: #063a30; border-left-color: #063a30;
    border-bottom-color: #73b9a2; border-right-color: #73b9a2;
}
QPushButton#capture:disabled, QPushButton#startOutput:disabled, QPushButton#stop:disabled {
    background: #bcbcb1; color: #707166;
    border-top-color: #efefe4; border-left-color: #efefe4;
    border-bottom-color: #77786c; border-right-color: #77786c;
}
QTabWidget::pane {
    border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
    border-bottom: 2px solid #45483e; border-right: 2px solid #45483e;
    background: #c4c4b9;
}
QTabBar::tab {
    background: #aaa99f; padding: 7px 13px; margin-right: 3px; margin-top: 3px;
    border-top: 2px solid #eeeeE3; border-left: 2px solid #eeeeE3;
    border-right: 2px solid #45483e; border-bottom: 1px solid #77786c;
}
QTabBar::tab:selected { background: #c4c4b9; color: #000080; font-weight: bold; margin-top: 0px; border-bottom-color: #c4c4b9; }
QTabBar::tab:hover { color: #000080; }
QGroupBox { border: 2px groove #fafaf1; margin-top: 13px; padding: 12px 8px 8px; font-weight: bold; }
QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0px 5px; color: #000080; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background: #eeeeE4; color: #151713; min-height: 19px; padding: 3px 6px;
    border-top: 2px solid #5b5e52; border-left: 2px solid #5b5e52;
    border-bottom: 2px solid #ffffff; border-right: 2px solid #ffffff;
    selection-background-color: #000080; selection-color: #ffffff;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus { background: #fff8cf; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled { background: #bcbcb1; color: #65675c; }
QComboBox { padding-right: 23px; }
QComboBox QAbstractItemView { background: #eeeeE4; color: #151713; selection-background-color: #000080; selection-color: #ffffff; }
QSpinBox, QDoubleSpinBox { padding-right: 20px; }
QCheckBox { spacing: 6px; min-height: 20px; }
QCheckBox:disabled { color: #707166; }
QScrollArea { border: 0px; }
QScrollBar:vertical { width: 17px; }
QScrollBar:horizontal { height: 17px; }
QSplitter::handle { background: #999c8e; }
QSplitter::handle:horizontal { width: 5px; margin: 2px; border-left: 1px solid #ffffff; border-right: 1px solid #55594c; }
QHeaderView::section {
    background: #c4c4b9; color: #262a20; font-weight: bold; padding: 6px;
    border-top: 1px solid #ffffff; border-left: 1px solid #ffffff;
    border-right: 1px solid #73766a; border-bottom: 2px solid #73766a;
}
QTableWidget { background: #101a14; color: #b5e8ad; gridline-color: #304335; font-family: 'Consolas', 'Gulim'; font-size: 13px;
    border-top: 2px solid #484b42; border-left: 2px solid #484b42; border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
QTableWidget::item { padding: 5px; }
QTableWidget::item:selected { background: #000080; color: #ffffff; }
QPlainTextEdit, QLabel#terminalDetail {
    background: #101a14; color: #b5e8ad; font-family: 'Consolas', 'Gulim'; font-size: 12px; padding: 7px;
    border-top: 2px solid #484b42; border-left: 2px solid #484b42;
    border-bottom: 2px solid #f1f1e7; border-right: 2px solid #f1f1e7;
    selection-background-color: #000080; selection-color: #ffffff;
}
QLabel#sectionLabel, QLabel#role {
    background: #505548; color: #ffffff; padding: 5px 8px; font-family: 'Consolas', 'Gulim'; font-weight: bold; font-size: 12px;
    border-top: 1px solid #838a77; border-bottom: 1px solid #282d24;
}
QLabel#title { color: #000080; font-family: 'Consolas'; font-size: 19px; font-weight: bold; }
QLabel#muted { color: #4b5144; }
QLabel#warning { background: #ded4ac; color: #554317; border-left: 4px solid #8b712c; padding: 4px 8px; }
QLabel#statusHint { color: #414838; font-size: 11px; }
QWidget#controlBay { border: 1px solid #777b6b; }
QProgressBar { background: #101a14; color: #d0efbf; border: 2px inset #999c8e; text-align: center; min-height: 19px; font-family: 'Consolas'; }
QProgressBar::chunk { background: #000080; width: 10px; margin: 1px; }
QSlider::groove:horizontal { height: 5px; background: #696e60; border-bottom: 1px solid #ffffff; }
QSlider::handle:horizontal { background: #c4c4b9; width: 12px; margin: -6px 0;
    border-top: 2px solid #ffffff; border-left: 2px solid #ffffff; border-bottom: 2px solid #45483e; border-right: 2px solid #45483e; }
QStatusBar { background: #c4c4b9; color: #353b2d; border-top: 1px solid #ffffff; font-size: 11px; }
QStatusBar::item { border: 1px inset #878b7c; }
QToolTip { background: #ffffdc; color: #151713; border: 1px solid #151713; padding: 4px; }
"""

IMAGE_STYLE = """
background: #101a14; color: #8da58b; font-family: 'Consolas', 'Gulim';
border-top: 3px solid #45483e; border-left: 3px solid #45483e;
border-bottom: 3px solid #f1f1e7; border-right: 3px solid #f1f1e7;
"""


def apply_classic_theme():
    app = QApplication.instance()
    app.setStyle('Windows')
    palette = QPalette()
    for role, color in ((QPalette.ColorRole.Window, '#c4c4b9'),
                        (QPalette.ColorRole.Button, '#c4c4b9'),
                        (QPalette.ColorRole.Base, '#eeeee4'),
                        (QPalette.ColorRole.Text, '#151713'),
                        (QPalette.ColorRole.WindowText, '#151713'),
                        (QPalette.ColorRole.ButtonText, '#151713'),
                        (QPalette.ColorRole.Highlight, '#000080'),
                        (QPalette.ColorRole.HighlightedText, '#ffffff'),
                        (QPalette.ColorRole.Light, '#ffffff'),
                        (QPalette.ColorRole.Dark, '#45483e')):
        palette.setColor(role, QColor(color))
    app.setPalette(palette)
    app.setFont(QFont('Tahoma', 9))
    app.setStyleSheet(CLASSIC_STYLE)


def refresh_trend_labels(chart):
    # TrendFigure updates these labels at runtime. Only their presentation changes.
    for ax in chart.axes:
        for text in (ax.xaxis.label, ax.yaxis.label, ax.title):
            text.set_color('#aec5a4')
            text.set_fontfamily('Consolas')
        ax.set_title(ax.get_title(loc='left'), loc='left', color='#aec5a4', fontfamily='Consolas')


def style_trend(chart):
    chart.figure.set_facecolor('#101a14')
    chart.figure.subplots_adjust(left=.10, right=.97, bottom=.12, top=.91, hspace=.26)
    for line, color in ((chart.p_line, '#b4ec82'), (chart.target_line, '#e6bd65'),
                        (chart.flow_line, '#7ad5c5'), (chart.set_line, '#e6bd65')):
        line.set_color(color)
        line.set_linewidth(1.5)
    for ax in chart.axes:
        ax.set_facecolor('#101a14')
        for spine in ax.spines.values():
            spine.set_visible(True)
            spine.set_color('#486041')
        ax.tick_params(labelsize=9, colors='#a5b99d')
        ax.grid(True, color='#2e422d', linewidth=.65, linestyle=':')
        ax.legend(loc='upper left', frameon=False, fontsize=8, ncols=2, labelcolor='#c4d6b9')
        for text in (*ax.get_xticklabels(), *ax.get_yticklabels()):
            text.set_fontfamily('Consolas')
    refresh_trend_labels(chart)
