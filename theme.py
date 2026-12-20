from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPixmap, QPainter, QColor
from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel

APP_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #111318;
    color: #E2E8F0;
}
QWidget {
    color: #E2E8F0;
    font-family: "Segoe UI", "Noto Sans", sans-serif;
    font-size: 13px;
}
QFrame#Card {
    background-color: #181B22;
    border: 1px solid #262B36;
    border-radius: 10px;
}
QTabWidget::pane {
    border: none;
    background-color: transparent;
}
QTabBar::tab {
    background-color: #181B22;
    color: #94A3B8;
    border: 1px solid #262B36;
    border-bottom: none;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    padding: 8px 18px;
    margin-right: 4px;
    font-weight: bold;
}
QTabBar::tab:selected {
    background-color: #2563EB;
    color: #FFFFFF;
    border-color: #3B82F6;
}
QTabBar::tab:hover:!selected {
    background-color: #222733;
    color: #E2E8F0;
}
QLabel#TitleLabel {
    font-size: 18px;
    font-weight: bold;
    color: #F8FAFC;
}
QLabel#SubLabel {
    font-size: 12px;
    color: #94A3B8;
}
QLineEdit, QSpinBox, QComboBox {
    background-color: #0F1115;
    border: 1px solid #2E3442;
    border-radius: 6px;
    padding: 6px 10px;
    color: #F1F5F9;
    min-height: 20px;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
    border: 1px solid #3B82F6;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: #181B22;
    border: 1px solid #333A48;
    selection-background-color: #2563EB;
}
QPushButton {
    background-color: #222733;
    border: 1px solid #323949;
    border-radius: 6px;
    padding: 6px 12px;
    color: #E2E8F0;
    font-weight: 500;
    min-height: 22px;
}
QPushButton:hover {
    background-color: #2C3342;
    border-color: #475569;
}
QPushButton:pressed {
    background-color: #191D26;
}
QPushButton#PrimaryBtn {
    background-color: #2563EB;
    border: 1px solid #3B82F6;
    color: #FFFFFF;
    font-weight: bold;
}
QPushButton#PrimaryBtn:hover {
    background-color: #1D4ED8;
}
QPushButton#AccentOutlineBtn {
    background-color: #172033;
    border: 1px solid #2563EB;
    color: #60A5FA;
    font-weight: bold;
}
QPushButton#AccentOutlineBtn:hover {
    background-color: #1E293B;
}
QPushButton#DangerBtn {
    background-color: #26181C;
    border: 1px solid #4C232C;
    color: #FCA5A5;
}
QPushButton#DangerBtn:hover {
    background-color: #7F1D1D;
    color: #FFFFFF;
}
QTableWidget {
    background-color: #181B22;
    border: 1px solid #262B36;
    border-radius: 10px;
    gridline-color: #212530;
    selection-background-color: #232D42;
}
QHeaderView::section {
    background-color: #14171D;
    color: #94A3B8;
    font-weight: bold;
    font-size: 12px;
    padding: 8px 10px;
    border: none;
    border-bottom: 1px solid #262B36;
}
QTextEdit {
    background-color: #0D0F13;
    border: 1px solid #262B36;
    border-radius: 8px;
    padding: 8px;
    font-family: "Consolas", "DejaVu Sans Mono", monospace;
    font-size: 12px;
    color: #CBD5E1;
}
QCheckBox {
    spacing: 6px;
}
"""
def create_tray_icon(state: str) -> QIcon:
    palette = {
        "idle": ("#22C55E", "#DCFCE7"),
        "syncing": ("#F59E0B", "#FEF3C7"),
        "error": ("#EF4444", "#FEE2E2"),
    }
    outer, inner = palette.get(state, palette["idle"])
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor(outer))
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(6, 6, 52, 52)
    painter.setBrush(QColor(inner))
    painter.drawEllipse(22, 22, 20, 20)
    painter.end()
    return QIcon(pix)

def create_status_pill(status: str, last_sync: str) -> QWidget:
    wrap = QWidget()
    lay = QVBoxLayout(wrap)
    lay.setContentsMargins(6, 6, 6, 6)
    lay.setSpacing(3)

    if "Актуально" in status or "Отслеживается" in status:
        fg, bg, bd = "#4ADE80", "#132A1E", "#1F4732"
    elif "Синхронизация" in status:
        fg, bg, bd = "#FBBF24", "#2B2212", "#4D3B1A"
    elif "Ошибка" in status or "не найдена" in status or "занят" in status:
        fg, bg, bd = "#F87171", "#2D1619", "#542329"
    else:
        fg, bg, bd = "#94A3B8", "#1E232E", "#2E3545"

    pill = QLabel(f"● {status}")
    pill.setStyleSheet(
        f"color: {fg}; background-color: {bg}; border: 1px solid {bd}; "
        f"border-radius: 10px; padding: 2px 8px; font-weight: bold; font-size: 11px;"
    )
    pill.setAlignment(Qt.AlignCenter)

    lbl_time = QLabel(f"Синхр.: {last_sync}")
    lbl_time.setStyleSheet("color: #64748B; font-size: 11px;")
    lbl_time.setAlignment(Qt.AlignCenter)

    lay.addWidget(pill)
    lay.addWidget(lbl_time)
    return wrap

def create_two_line_cell(primary_text: str, secondary_text: str, primary_bold: bool = True) -> QWidget:
    wrap = QWidget()
    lay = QVBoxLayout(wrap)
    lay.setContentsMargins(8, 6, 8, 6)
    lay.setSpacing(2)

    lbl_main = QLabel(primary_text)
    weight = "bold" if primary_bold else "normal"
    color = "#F8FAFC" if primary_bold else "#CBD5E1"
    lbl_main.setStyleSheet(f"font-weight: {weight}; color: {color}; font-size: 13px;")

    lbl_sub = QLabel(secondary_text)
    lbl_sub.setStyleSheet("color: #64748B; font-size: 11px;")

    lay.addWidget(lbl_main)
    lay.addWidget(lbl_sub)
    return wrap
