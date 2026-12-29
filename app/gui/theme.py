"""Mines digital palette and shared Qt presentation primitives."""

from pathlib import Path
import re
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QFrame, QVBoxLayout

DARK_BLUE = "#21314D"
BLASTER_BLUE = "#09396C"
LIGHT_BLUE = "#879EC3"
COLORADO_RED = "#CC4628"
PALE_BLUE = "#CFDCE9"
WHITE = "#FFFFFF"
LIGHT_GRAY = "#AEB3B8"
SILVER = "#81848A"
DARK_GRAY = "#75757D"
EARTH_BLUE = "#0272DE"
MUTED_BLUE = "#57A2BD"
ENERGY_YELLOW = "#F0F600"
GOLDEN_TECH = "#F1B91A"
ENVIRONMENT_GREEN = "#80C342"
RED_FLANNEL = "#B42024"
PAGE = "#F4F6F9"
CARD = WHITE
TEXT = DARK_BLUE
MUTED = "#526078"
SUCCESS = BLASTER_BLUE
WARNING = COLORADO_RED
ERROR = RED_FLANNEL


def label(text: str, role: str = "", *, wrap: bool = True) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    if role:
        widget.setObjectName(role)
    return widget


def brand_logo() -> QLabel:
    logo = label("", "brandLogo", wrap=False)
    logo.setFixedSize(48, 48)
    logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
    logo.setAccessibleName("Colorado School of Mines logo")
    pixmap = QPixmap(str(Path(__file__).resolve().parent / "assets" / "app-logo.png"))
    # Retain enough source pixels for a crisp mark on high-DPI displays.
    pixmap = pixmap.scaled(80, 80, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    pixmap.setDevicePixelRatio(2)
    logo.setPixmap(pixmap)
    return logo


def button(text: str, callback, role: str = "") -> QPushButton:
    widget = QPushButton(text)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.setMinimumHeight(38)
    if role:
        widget.setObjectName(role)
    widget.clicked.connect(callback)
    return widget


def card() -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(24, 22, 24, 22)
    layout.setSpacing(12)
    return frame, layout


def apply_theme(application: QApplication, *, zoom_percent: int = 100) -> None:
    """Use a consistent light workspace, including on dark-mode desktops."""
    if not 75 <= zoom_percent <= 150:
        raise ValueError("Interface zoom must be between 75% and 150%.")
    scale = zoom_percent / 100
    if application.style().objectName().casefold() != "fusion":
        application.setStyle("Fusion")
    font = QFont("Segoe UI" if sys.platform == "win32" else "Arial")
    font.setPointSizeF(11 * scale)
    application.setFont(font)
    palette = QPalette()
    for role, color in (
        (QPalette.ColorRole.Window, PAGE),
        (QPalette.ColorRole.WindowText, TEXT),
        (QPalette.ColorRole.Base, WHITE),
        (QPalette.ColorRole.AlternateBase, PAGE),
        (QPalette.ColorRole.Text, TEXT),
        (QPalette.ColorRole.Button, WHITE),
        (QPalette.ColorRole.ButtonText, TEXT),
        (QPalette.ColorRole.Highlight, BLASTER_BLUE),
        (QPalette.ColorRole.HighlightedText, WHITE),
        (QPalette.ColorRole.ToolTipBase, WHITE),
        (QPalette.ColorRole.ToolTipText, TEXT),
    ):
        palette.setColor(role, QColor(color))
    application.setPalette(palette)
    stylesheet = f"""
        QWidget {{ color: {TEXT}; }}
        QMainWindow, QScrollArea, QWidget#page {{ background: {PAGE}; }}
        QScrollArea {{ border: none; }}
        QLabel {{ background: transparent; }}
        QLabel#title {{ font-size: 28px; font-weight: 700; }}
        QLabel#section {{ font-size: 18px; font-weight: 700; }}
        QLabel#workflowRole {{ color: {BLASTER_BLUE}; font-size: 22px; font-weight: 700;
            padding: 6px 0 8px; border-bottom: 1px solid {LIGHT_BLUE}; }}
        QLabel#eyebrow {{ color: {BLASTER_BLUE}; font-size: 11px; font-weight: 700; }}
        QLabel#muted {{ color: {MUTED}; }}
        QLabel#field {{ font-weight: 600; }}
        QLabel#warning {{ color: {COLORADO_RED}; background: {WHITE};
            border-left: 3px solid {COLORADO_RED}; padding: 12px; }}
        QLabel#error {{ color: {RED_FLANNEL}; padding: 4px 0; }}
        QLabel#status {{ background: {PALE_BLUE}; border-radius: 8px; padding: 14px; }}
        QFrame#card {{ background: {WHITE}; border: 1px solid {PALE_BLUE}; border-radius: 12px; }}
        QFrame#calendarFiltersPanel {{ background: {WHITE}; border: 1px solid {PALE_BLUE}; border-radius: 8px; }}
        QFrame#workdayInputs, QFrame#wfInputs {{ background: {PALE_BLUE}; border-left: 4px solid {BLASTER_BLUE}; border-radius: 8px; }}
        QFrame#bannerInputs {{ background: {PAGE}; border-left: 4px solid {LIGHT_BLUE}; border-radius: 8px; }}
        QFrame#workflowOutputs {{ background: {WHITE}; border: 1px solid {PALE_BLUE}; border-radius: 8px; }}
        QFrame#sidebar, QFrame#scanHeader {{ background: {DARK_BLUE}; }}
        QFrame#sidebar QLabel, QFrame#scanHeader QLabel {{ color: {PALE_BLUE}; }}
        QFrame#sidebar QLabel#brand, QFrame#scanHeader QLabel#brand {{ color: {WHITE}; font-size: 25px; font-weight: 800; }}
        QFrame#sidebar QLabel#brandLogo, QFrame#scanHeader QLabel#brandLogo {{ background: {WHITE}; border-radius: 6px; }}
        QFrame#sidebar QLabel#sideTitle, QFrame#scanHeader QLabel#sideTitle {{ color: {WHITE}; font-size: 16px; font-weight: 600; }}
        QFrame#sidebar QLabel#institution {{ font-size: 10px; }}
        QPushButton, QToolButton#calendarFilters {{ background: {WHITE}; border: 1px solid {LIGHT_BLUE};
            border-radius: 7px; padding: 8px 14px; min-height: 20px; font-weight: 600; }}
        QPushButton:hover, QToolButton#calendarFilters:hover {{ background: {PALE_BLUE}; border-color: {BLASTER_BLUE}; }}
        QPushButton:focus, QToolButton#calendarFilters:focus {{ border: 2px solid {EARTH_BLUE}; }}
        QToolButton#calendarFilters:checked {{ background: {PALE_BLUE}; border-color: {BLASTER_BLUE}; }}
        QPushButton#calendarClearFilters {{ background: transparent; border: none; padding: 2px 4px; color: {EARTH_BLUE}; }}
        QPushButton#calendarClearFilters:hover {{ background: {PALE_BLUE}; }}
        QPushButton#calendarClearFilters:focus {{ border: 1px solid {EARTH_BLUE}; }}
        QPushButton#calendarClearFilters:disabled {{ color: {DARK_GRAY}; }}
        QPushButton:disabled {{ color: {DARK_GRAY}; background: {PAGE}; border-color: {PALE_BLUE}; }}
        QPushButton#primary {{ background: {BLASTER_BLUE}; color: {WHITE}; border: 1px solid {BLASTER_BLUE}; }}
        QPushButton#primary:hover {{ background: {DARK_BLUE}; }}
        QPushButton#primary:disabled {{ background: {LIGHT_GRAY}; border-color: {LIGHT_GRAY}; }}
        QPushButton#scanTool {{ font-size: 18px; padding: 6px 10px; min-width: 16px; }}
        QPushButton#recycleScans:enabled {{ color: {RED_FLANNEL}; border-color: {RED_FLANNEL}; }}
        QScrollArea#scanPreview {{ background: {PALE_BLUE}; border-radius: 7px; }}
        QListWidget#skippedScans {{ background: {WHITE}; border: 1px solid {PALE_BLUE};
            border-radius: 7px; selection-background-color: {PALE_BLUE}; selection-color: {DARK_BLUE}; }}
        QListWidget#skippedScans::item {{ padding: 7px 8px; }}
        QPushButton#nav {{ background: transparent; color: {PALE_BLUE}; border: none;
            text-align: left; padding: 12px; }}
        QPushButton#nav:hover, QPushButton#nav:checked {{ background: {BLASTER_BLUE}; color: {WHITE}; }}
        QPushButton#nav:focus {{ border: 1px solid {LIGHT_BLUE}; }}
        QLineEdit, QPlainTextEdit, QComboBox, QDateEdit, QSpinBox {{
            background: {WHITE}; color: {TEXT}; border: 1px solid {LIGHT_BLUE};
            border-radius: 6px; padding: 9px; selection-background-color: {BLASTER_BLUE};
            selection-color: {WHITE}; }}
        QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QDateEdit:focus, QSpinBox:focus {{ border: 2px solid {BLASTER_BLUE}; }}
        QPlainTextEdit#scanDestination {{ color: {MUTED}; background: {PAGE};
            border: 1px solid {PALE_BLUE}; padding: 6px; }}
        /* Calendar navigation otherwise inherits dark text on Qt's blue header. */
        QCalendarWidget QWidget#qt_calendar_navigationbar {{ background: {PALE_BLUE}; }}
        QCalendarWidget QToolButton {{ background: {PALE_BLUE}; color: {DARK_BLUE};
            border: none; border-radius: 4px; padding: 4px; }}
        QCalendarWidget QToolButton:hover, QCalendarWidget QToolButton:pressed {{
            background: {LIGHT_BLUE}; color: {DARK_BLUE}; }}
        QCalendarWidget QMenu {{ background: {WHITE}; color: {TEXT}; }}
        QCalendarWidget QMenu::item:selected {{ background: {BLASTER_BLUE}; color: {WHITE}; }}
        QCalendarWidget QSpinBox {{ background: {WHITE}; color: {TEXT};
            border: 1px solid {LIGHT_BLUE}; selection-background-color: {BLASTER_BLUE};
            selection-color: {WHITE}; }}
        QLineEdit[invalid="true"], QPlainTextEdit[invalid="true"] {{ border: 2px solid {RED_FLANNEL}; }}
        QFrame#fileInput {{ border: 1px dashed {LIGHT_BLUE}; border-radius: 8px; background: {PAGE}; }}
        QFrame#fileInput[dragging="true"] {{ border: 2px solid {BLASTER_BLUE}; background: {PALE_BLUE}; }}
        QTableWidget {{ background: {WHITE}; alternate-background-color: {PAGE};
            border: 1px solid {PALE_BLUE}; border-radius: 8px; gridline-color: {PALE_BLUE};
            selection-background-color: {PALE_BLUE}; selection-color: {DARK_BLUE}; }}
        QHeaderView::section {{ background: {PALE_BLUE}; color: {DARK_BLUE};
            padding: 12px 8px; border: none; font-weight: 600; }}
        QTableWidget::item {{ padding: 8px; }}
        QProgressBar {{ background: {PALE_BLUE}; border: none; border-radius: 4px; max-height: 7px; }}
        QProgressBar::chunk {{ background: {BLASTER_BLUE}; border-radius: 4px; }}
        QProgressBar#workflowProgressBar {{ min-height: 24px; max-height: 30px; color: {DARK_BLUE}; }}
        QProgressBar#workflowProgressBar::chunk {{ background: {LIGHT_BLUE}; }}
        QProgressBar#workflowProgressBar:focus {{ border: 2px solid {DARK_BLUE}; }}
        QCheckBox {{ spacing: 9px; padding: 7px 0; }}
        QScrollBar:vertical {{ width: 12px; background: {PAGE}; }}
        QScrollBar::handle:vertical {{ background: {LIGHT_BLUE}; min-height: 30px; border-radius: 5px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
    """
    # Scale explicit stylesheet sizes too; changing only the font leaves titles
    # and control padding at their original size and saves little screen space.
    application.setStyleSheet(re.sub(
        r"(\d+)px", lambda match: f"{round(int(match[1]) * scale)}px", stylesheet,
    ))
