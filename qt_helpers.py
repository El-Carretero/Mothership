"""Qt notifications that do not suspend the caller or disable Stop controls."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox


def show_warning(parent, title, text):
    box = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.Ok, parent)
    box.setWindowModality(Qt.WindowModality.NonModal)
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    box.show()
    return box
