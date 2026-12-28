"""Cashier queue, page preview and editable redaction marks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import subprocess
import sys

from PySide6.QtCore import QByteArray, QEvent, QFile, QPoint, QPointF, QRectF, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDialog, QDialogButtonBox,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QScrollArea, QSizePolicy, QStyle, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.gui.services.check_scanning import recycle_scans, start_check_scan_process
from app.gui.theme import (
    BLASTER_BLUE, COLORADO_RED, EARTH_BLUE, MUTED, RED_FLANNEL, apply_theme, brand_logo,
    button, card, label,
)
from shared.mines_paths import MinesPathError, get_papercut_scan_directory, get_shared_gui_access_path
from workflows.check_scanning.detection import Box, Mark
from workflows.check_scanning.documents import page_count, page_pixels
from workflows.check_scanning.intake import (
    FiledScan, ScanQueue, check_scan_output_directory, decode_finding, is_pending_review, missing_redactions,
    queue_path, review_output_path,
)

DEFAULT_ZOOM = 1.0


def control(text, action, layout, role="", *, description=""):
    widget = button(text, action, role)
    widget.setAutoDefault(False)
    if description:
        widget.setAccessibleName(description)
        widget.setToolTip(description)
    layout.addWidget(widget)
    return widget


class ScanName(QLabel):
    """Keep both ends of long filenames visible without widening the window."""

    def __init__(self, name: str):
        super().__init__()
        self.name = name
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.name, Qt.TextElideMode.ElideMiddle, self.width()))


def scan_layout(dialog: QDialog, title: str, status: QLabel, detail: str = "") -> QVBoxLayout:
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    header = QFrame()
    header.setObjectName("scanHeader")
    row = QHBoxLayout(header)
    row.setContentsMargins(22, 12, 22, 12)
    row.setSpacing(14)
    row.addWidget(brand_logo())
    heading = QVBoxLayout()
    heading.setSpacing(2)
    heading.addWidget(label("BURSAR AUTOMATION  /  CASHIER TOOLS", "eyebrow", wrap=False))
    heading.addWidget(label(title, "brand", wrap=False))
    row.addLayout(heading)
    context = QVBoxLayout()
    context.setSpacing(3)
    messages = [status]
    if detail:
        messages.append(ScanName(detail))
    for message in messages:
        message.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        context.addWidget(message)
    row.addLayout(context, 1)
    layout.addWidget(header)
    return layout


def scan_key(record) -> tuple[str, str]:
    return record["name"], record["digest"]


def recycle_file(path: Path) -> bool:
    recycled, _ = QFile.moveToTrash(str(path))
    return recycled


@dataclass(frozen=True)
class SkippedScan:
    name: str
    reason: str = ""
    digest: str | None = None


@dataclass(frozen=True)
class ReviewWindowState:
    zoom: float
    geometry: QByteArray
    position: QPoint


class PageCanvas(QWidget):
    def __init__(self, review, initial_zoom: float):
        super().__init__()
        self.review = review
        self.image = QImage()
        self.selected = None
        self.drag = None
        self.original_marks = []
        self.scale = initial_zoom
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setMouseTracking(True)

    def load(self, source, page):
        pixels = page_pixels(source, page)
        h, w = pixels.shape[:2]
        self.image = QImage(pixels.data, w, h, pixels.strides[0], QImage.Format.Format_BGR888).copy()
        self.selected = self.drag = None
        self.zoom(1)

    def fit(self):
        size = self.review.scroll.viewport().size()
        self.scale = min(max(200, size.width()-5) / self.image.width(),
                         max(200, size.height()-5) / self.image.height())
        self.zoom(1)

    def zoom(self, factor, anchor=None):
        scroll = self.review.scroll
        if anchor is None:
            anchor = scroll.viewport().rect().center()
        point = self.mapFrom(scroll.viewport(), anchor)
        old_scale = self.scale
        self.scale = max(.05, min(4, self.scale * factor))
        self.setFixedSize(max(1, round(self.image.width()*self.scale)),
                          max(1, round(self.image.height()*self.scale)))
        ratio = self.scale / old_scale
        scroll.horizontalScrollBar().setValue(round(point.x() * ratio - anchor.x()))
        scroll.verticalScrollBar().setValue(round(point.y() * ratio - anchor.y()))
        self.review.zoom_label.setText(f"{self.scale:.0%}")
        self.update()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta and self.drag is None:
                anchor = obj.mapTo(self.review.scroll.viewport(), event.position().toPoint())
                self.zoom(1.15 ** (delta / 120), anchor)
            return True
        return super().eventFilter(obj, event)

    def box_rect(self, box):
        return QRectF(box.left*self.width(), box.top*self.height(),
                      (box.right-box.left)*self.width(), (box.bottom-box.top)*self.height())

    def paintEvent(self, event):
        p = QPainter(self)
        p.drawImage(QRectF(self.rect()), self.image)
        for i, mark in enumerate(self.review.marks):
            if mark.page != self.review.page:
                continue
            rect = self.box_rect(mark.box)
            if self.review.preview.isChecked():
                p.fillRect(rect, Qt.GlobalColor.black)
                continue
            color = QColor(COLORADO_RED if mark.kind == "MICR" else EARTH_BLUE)
            p.setPen(QPen(color, 3 if i == self.selected else 2))
            p.setBrush(QColor(color.red(), color.green(), color.blue(), 55))
            p.drawRect(rect)
            if i == self.selected:
                for point in (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight()):
                    p.fillRect(QRectF(point.x()-4, point.y()-4, 8, 8), color)
        p.end()

    def position(self, event):
        point = event.position()
        return QPointF(min(1., max(0., point.x()/self.width())),
                       min(1., max(0., point.y()/self.height())))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Delete and self.drag is None and not self.review.preview.isChecked():
            self.review.remove()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self.review.preview.isChecked():
            return
        start = self.position(event)
        self.original_marks = self.review.marks.copy()
        self.review.approve.setEnabled(False)
        self.selected = None
        for i in reversed(range(len(self.review.marks))):
            mark = self.review.marks[i]
            if mark.page != self.review.page:
                continue
            rect = self.box_rect(mark.box)
            if rect.adjusted(-6, -6, 6, 6).contains(event.position()):
                self.selected = i
                for corner, opposite in ((rect.topLeft(), rect.bottomRight()), (rect.bottomRight(), rect.topLeft()),
                                         (rect.topRight(), rect.bottomLeft()), (rect.bottomLeft(), rect.topRight())):
                    if (corner - event.position()).manhattanLength() <= 14:
                        self.drag = ("resize", QPointF(opposite.x()/self.width(), opposite.y()/self.height()), mark)
                        break
                else:
                    self.drag = ("move", start, mark)
                break
        else:
            self.selected = len(self.review.marks)
            mark = Mark(self.review.page, self.review.kind.currentText(), Box(start.x(), start.y(), start.x(), start.y()))
            self.review.marks.append(mark)
            self.drag = ("resize", start, mark)
        self.update()

    def mouseMoveEvent(self, event):
        if not self.drag:
            return
        mode, start, mark = self.drag
        point, b = self.position(event), mark.box
        if mode == "move":
            dx = min(1-b.right, max(-b.left, point.x()-start.x()))
            dy = min(1-b.bottom, max(-b.top, point.y()-start.y()))
            box = Box(b.left+dx, b.top+dy, b.right+dx, b.bottom+dy)
        else:
            box = Box(min(start.x(), point.x()), min(start.y(), point.y()),
                      max(start.x(), point.x()), max(start.y(), point.y()))
        self.review.marks[self.selected] = Mark(mark.page, mark.kind, box)
        self.update()

    def mouseReleaseEvent(self, event):
        if self.drag:
            self.mouseMoveEvent(event)
            b = self.review.marks[self.selected].box
            if b.left == b.right or b.top == b.bottom:
                self.review.marks.pop(self.selected)
                self.selected = None
            self.drag = None
            if self.review.marks == self.original_marks:
                self.review.update_approval()
            else:
                self.review.history.append(self.original_marks)
                self.review.review_changed()
            self.update()


class CheckReview(QDialog):
    def __init__(self, parent, queue, record, previous_output: Path | None = None, progress: str = "",
                 *, classify=None, initial_view: ReviewWindowState | None = None):
        super().__init__(parent, Qt.WindowType.Window)
        self.queue, self.record = queue, record
        self.classify = classify
        self.filing: FiledScan | None = None
        self.marked_unrelated = False
        self.skipped = False
        self.source = queue.source(record)
        self.count = page_count(self.source)
        finding = decode_finding(record)
        self.marks, self.history, self.visited = finding.marks, [], set()
        self.page = 0
        self.setWindowTitle("Review check and backup pages")
        self._first_show = True
        saved = f"Saved {previous_output.name}" if previous_output is not None else ""
        layout = scan_layout(self, "Review redactions", label(progress, "sideTitle"), saved)
        workspace = QHBoxLayout()
        workspace.setContentsMargins(16, 16, 16, 0)
        workspace.setSpacing(14)
        layout.addLayout(workspace, 1)
        document, tools = card()
        tools.setContentsMargins(14, 12, 14, 12)
        tools.setSpacing(10)
        workspace.addWidget(document, 1)
        filename = ScanName(record["name"])
        filename.setObjectName("field")
        tools.addWidget(filename)
        toolbar = QHBoxLayout()
        tools.addLayout(toolbar)
        self.prev = control("‹", lambda: self.show_page(self.page-1), toolbar, "scanTool", description="Previous page")
        self.page_label = label("", "field", wrap=False)
        toolbar.addWidget(self.page_label)
        self.next = control("›", lambda: self.show_page(self.page+1), toolbar, "scanTool", description="Next page")
        toolbar.addStretch()
        control("Fit page", lambda: self.canvas.fit(), toolbar)
        control("−", lambda: self.canvas.zoom(1/1.3), toolbar, "scanTool", description="Zoom out")
        self.zoom_label = label("", "field", wrap=False)
        self.zoom_label.setToolTip("Ctrl + mouse wheel to zoom")
        toolbar.addWidget(self.zoom_label)
        control("+", lambda: self.canvas.zoom(1.3), toolbar, "scanTool", description="Zoom in")
        self.preview = QCheckBox("Redacted preview")
        self.scroll = QScrollArea()
        self.scroll.setObjectName("scanPreview")
        self.scroll.setAccessibleName("Scanned document")
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas = PageCanvas(self, initial_view.zoom if initial_view else DEFAULT_ZOOM)
        self.scroll.setWidget(self.canvas)
        self.scroll.viewport().installEventFilter(self.canvas)
        self.canvas.installEventFilter(self.canvas)
        tools.addWidget(self.scroll, 1)
        edit = QHBoxLayout()
        tools.addLayout(edit)
        edit.addWidget(label("Draw a box", "field", wrap=False))
        self.kind = QComboBox()
        self.kind.setAccessibleName("Redaction type")
        self.kind.addItems(["MICR", "Signature", "Other"])
        missing = missing_redactions(self.marks)
        if len(missing) == 1:
            self.kind.setCurrentText(missing[0])
        edit.addWidget(self.kind)
        edit.addStretch()
        control("Delete selected", self.remove, edit).setToolTip("Click a box and press Delete to remove it.")
        control("Undo", self.undo, edit)
        tools.addWidget(label("Drag to draw a box. Drag inside to move it or drag a corner to resize.", "muted"))
        self.preview.toggled.connect(lambda _: self.canvas.update())

        details = QScrollArea()
        details.setWidgetResizable(True)
        details.setFixedWidth(314)
        workspace.addWidget(details)
        panel, form = card()
        form.setContentsMargins(18, 12, 18, 12)
        form.setSpacing(6)
        details.setWidget(panel)
        form.addWidget(label("Check details", "section"))
        # Look up corrections as each review opens, including scans already in this batch.
        try:
            self.suggested_issuer, names = queue.maker_suggestions(finding.issuer)
        except sqlite3.Error:
            self.suggested_issuer, names = finding.issuer, []
        self.issuer = QLineEdit(self.suggested_issuer)
        if names:
            completer = QCompleter(names, self.issuer)
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            self.issuer.setCompleter(completer)
        self.number = QLineEdit(finding.number)
        for title, field in (("Company / issuer", self.issuer), ("Check number", self.number)):
            caption = label(title, "field")
            caption.setBuddy(field)
            field.setAccessibleName(title)
            form.addWidget(caption)
            form.addWidget(field)
            if field is self.issuer and self.suggested_issuer != finding.issuer:
                self._show_remembered_maker(caption, finding.issuer)
        form.addWidget(label("Save to", "field"))
        self.destination = QPlainTextEdit()
        self.destination.setAccessibleName("Save to")
        self.destination.setReadOnly(True)
        self.destination.setObjectName("scanDestination")
        self.destination.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.destination.setMinimumHeight(58)
        self.destination.setMaximumHeight(190)
        # Keep the proposed filename visible when the OneDrive path wraps or the window shrinks.
        path_scroll = self.destination.verticalScrollBar()
        path_scroll.rangeChanged.connect(lambda _, end: path_scroll.setValue(end))
        form.addWidget(self.destination, 1)
        form.addStretch()
        form.addWidget(self.preview)
        self.approval_status = label("", "warning")
        # Reserve space for all warnings even when the details panel needs a scrollbar.
        margins = form.contentsMargins()
        self.warning_width = (
            details.width() - margins.left() - margins.right()
            - 2 * panel.frameWidth() - details.verticalScrollBar().sizeHint().width()
        )
        form.addWidget(self.approval_status)

        # Keep the required confirmation visible even when Check details scrolls.
        confirmation = QHBoxLayout()
        confirmation.setContentsMargins(16, 6, 16, 0)
        layout.addLayout(confirmation)
        self.confirm = QCheckBox("I checked all pages, the filename, and MICR and signature coverage.")
        confirmation.addWidget(self.confirm, 0, Qt.AlignmentFlag.AlignRight)
        actions = QHBoxLayout()
        actions.setContentsMargins(16, 4, 16, 14)
        actions.setSpacing(10)
        layout.addLayout(actions)
        control("Skip for now", self.skip, actions)
        not_a_check = control("Not a check", self.mark_not_a_check, actions)
        if record["status"] == "Unrelated":
            not_a_check.setEnabled(False)
            not_a_check.setToolTip("This scan is already marked unrelated.")
        control("Back to queue", self.reject, actions)
        actions.addStretch()
        self.approve = control("Approve && Next", self.save, actions, "primary")
        for signal in (self.issuer.textChanged, self.number.textChanged):
            signal.connect(self.review_changed)
        self.confirm.toggled.connect(self.update_approval)
        self.show_page(0)
        self._initial_view = initial_view
        if initial_view is not None and not self.restoreGeometry(initial_view.geometry):
            self._initial_view = None

    def _show_remembered_maker(self, caption: QLabel, scanned: str) -> None:
        original = caption.text()
        restore = self.issuer.addAction(
            self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowBack), QLineEdit.ActionPosition.TrailingPosition,
        )
        restore.setText("Use scanned name")
        restore.setToolTip(f"Use scanned name: {scanned}")
        restore.triggered.connect(lambda: self.issuer.setText(scanned))

        def update_caption(text: str) -> None:
            remembered = text == self.suggested_issuer
            caption.setText(f"{original} · Remembered" if remembered else original)
            self.issuer.setAccessibleDescription(f"Remembered correction for {scanned}" if remembered else "")
            restore.setVisible(text != scanned)

        self.issuer.textChanged.connect(update_caption)
        update_caption(self.issuer.text())

    def view_state(self) -> ReviewWindowState:
        return ReviewWindowState(self.canvas.scale, self.saveGeometry(), self.pos())

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._first_show:
            self._first_show = False
            QTimer.singleShot(0, self, self._place_window)

    def _place_window(self) -> None:
        if not self.isVisible():
            return
        if self._initial_view is None:
            # Let the modal window establish its restore size before maximizing.
            self.showMaximized()
        elif not self.isMaximized():
            # Frame margins can shift the restored window on differently scaled monitors.
            position = self._initial_view.position
            window = self.windowHandle()
            if window.framePosition() != position and QApplication.screenAt(position) is not None:
                window.setFramePosition(position)

    def review_changed(self, *_):
        self.confirm.setChecked(False)
        self.update_approval()

    def update_approval(self):
        issues = []
        self.proposed_output = None
        try:
            self.proposed_output = review_output_path(self.record, self.issuer.text(), self.number.text())
            destination = str(self.proposed_output)
        except ValueError as exc:
            destination = str(check_scan_output_directory())
            issues.append(str(exc))
        except (MinesPathError, OSError):
            destination = "Unavailable"
            issues.append("Check that your OneDrive filing folder is accessible.")
        if destination != self.destination.toPlainText():
            self.destination.setPlainText(destination)
        if len(self.visited) != self.count:
            issues.append("Open each remaining page before approving.")
        missing = missing_redactions(self.marks)
        if missing:
            issues.append("Draw boxes for the missing redactions (" + ", ".join(missing) + ").")
        self.confirm.setEnabled(not issues)
        self.approve.setEnabled(not issues and self.confirm.isChecked() and self.canvas.drag is None)
        if not issues and not self.confirm.isChecked():
            issues.append("Check the review confirmation to enable approval.")
        self.approval_status.setText(" ".join(issues))
        self.approval_status.setMinimumHeight(self.approval_status.heightForWidth(self.warning_width))
        self.approval_status.setVisible(bool(issues))

    def show_page(self, page):
        self.canvas.load(self.source, page)
        self.scroll.horizontalScrollBar().setValue(0)
        self.scroll.verticalScrollBar().setValue(0)
        self.page = page
        self.visited.add(page)
        self.prev.setEnabled(page > 0)
        self.next.setEnabled(page < self.count-1)
        self.page_label.setText(f"Page {page+1} of {self.count}")
        self.update_approval()

    def remove(self):
        if self.canvas.selected is not None:
            self.history.append(self.marks.copy())
            self.marks.pop(self.canvas.selected)
            self.canvas.selected = None
            self.review_changed()
            self.canvas.update()

    def undo(self):
        if self.history:
            self.marks = self.history.pop()
            self.canvas.selected = None
            self.review_changed()
            self.canvas.update()

    def save(self):
        if not self.approve.isEnabled() or self.proposed_output is None:
            return
        try:
            self.filing = self.queue.file(
                self.record, self.marks, self.issuer.text(), self.number.text(),
                expected_output=self.proposed_output, suggested_issuer=self.suggested_issuer,
            )
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            self.review_changed()
            QMessageBox.warning(self, "Check was not filed", str(exc))
            return
        self.accept()

    def mark_not_a_check(self):
        if self.classify is not None and self.classify(self.record, self):
            self.marked_unrelated = True
            self.reject()

    def skip(self):
        self.skipped = True
        self.reject()


class CheckInbox(QDialog):
    def __init__(self, queue):
        super().__init__(None, Qt.WindowType.Window)
        self.queue = queue
        self.displayed = None
        self.saved: list[FiledScan] = []
        self.checked: set[tuple[str, str]] = set()
        self.records_by_key: dict[tuple[str, str], dict] = {}
        self.visible_items: dict[tuple[str, str], QTableWidgetItem] = {}
        self.setWindowTitle("Check Scan Review")
        self.resize(950, 660)
        self.status = label("Looking for completed PaperCut scans…")
        layout = scan_layout(self, self.windowTitle(), self.status)
        body = QVBoxLayout()
        body.setContentsMargins(22, 20, 22, 18)
        body.setSpacing(16)
        layout.addLayout(body, 1)
        panel, content = card()
        body.addWidget(panel, 1)
        heading = QHBoxLayout()
        content.addLayout(heading)
        heading.addWidget(label("PaperCut inbox", "section"), 1)
        self.other = QCheckBox("Show all scans, including filed, unrelated, and dismissed items")
        heading.addWidget(self.other)
        content.addWidget(label(str(queue.inbox), "muted"))
        controls = QHBoxLayout()
        self.filename_filter = QLineEdit()
        self.filename_filter.setClearButtonEnabled(True)
        self.filename_filter.setPlaceholderText("Filter by filename")
        self.filename_filter.setAccessibleName("Filter by filename")
        controls.addWidget(self.filename_filter, 1)
        self.sort_order = QComboBox()
        self.sort_order.setAccessibleName("Sort scans")
        self.sort_order.addItems(["Oldest first", "Newest first", "Filename"])
        controls.addWidget(self.sort_order)
        self.select_shown_button = control("Select All", self.select_shown, controls)
        self.select_shown_button.setToolTip("Select every scan in the current filtered list.")
        self.clear_selection_button = control("Deselect All", self.clear_selection, controls)
        self.clear_selection_button.setToolTip("Clear all selections, including scans hidden by filters.")
        content.addLayout(controls)
        self.listing = QTableWidget(0, 2)
        self.listing.setAccessibleName("PaperCut scans")
        self.listing.setHorizontalHeaderLabels(("Filename", "Status"))
        self.listing.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.listing.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.listing.setColumnWidth(1, 192)
        self.listing.verticalHeader().hide()
        self.listing.verticalHeader().setDefaultSectionSize(40)
        self.listing.setShowGrid(False)
        self.listing.setWordWrap(False)
        self.listing.setAlternatingRowColors(True)
        self.listing.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.listing.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.listing.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.listing.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        content.addWidget(self.listing, 1)
        content.addWidget(label("Check files to build a queue, or double-click a row to review one scan.", "muted"))
        actions = QHBoxLayout()
        body.addLayout(actions)
        self.not_a_check_button = control("Not a check", self.mark_selected_unrelated, actions)
        self.not_a_check_button.setToolTip("Mark the highlighted scan as unrelated.")
        actions.addStretch()
        control("Close", self.close, actions)
        self.open_button = control("Review queue", lambda: self.review(), actions, "primary")
        self.listing.itemDoubleClicked.connect(self.review_one)
        self.listing.currentItemChanged.connect(self.update_actions)
        self.listing.itemChanged.connect(self.update_selection)
        self.other.toggled.connect(self.refresh)
        self.filename_filter.textChanged.connect(self.refresh)
        self.sort_order.currentIndexChanged.connect(self.refresh)
        try:
            self.worker = start_check_scan_process("workflows.check_scanning.watch")
        except OSError:
            self.worker = None
        self.timer = QTimer(self, interval=3000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def refresh(self, *_):
        previous = self.listing.currentItem()
        previous_key = scan_key(previous.data(Qt.ItemDataRole.UserRole)) if previous else None
        try:
            records = self.queue.records(True)
        except sqlite3.Error:
            self.status.setText("The queue is unavailable. Check the workstation’s local storage.")
            return
        if self.sort_order.currentIndex() == 1:
            records.reverse()
        elif self.sort_order.currentIndex() == 2:
            records.sort(key=lambda record: (record["name"].casefold(), record["name"]))
        self.records_by_key = {scan_key(record): dict(record) for record in records}
        self.checked.intersection_update(self.records_by_key)
        query = self.filename_filter.text().strip().casefold()
        records = [
            record for record in self.records_by_key.values()
            if (self.other.isChecked() or is_pending_review(record))
            and query in record["name"].casefold()
        ]
        displayed = [(r["name"], r["digest"], r["status"]) for r in records]
        if displayed != self.displayed:
            self.displayed = displayed
            with QSignalBlocker(self.listing):
                self.listing.clearContents()
                self.listing.setRowCount(len(records))
                self.visible_items.clear()
                for row, record in enumerate(records):
                    key = scan_key(record)
                    item = QTableWidgetItem(record["name"])
                    item.setToolTip(record["name"])
                    item.setData(Qt.ItemDataRole.UserRole, record)
                    item.setCheckState(Qt.CheckState.Checked if key in self.checked else Qt.CheckState.Unchecked)
                    self.listing.setItem(row, 0, item)
                    self.visible_items[key] = item
                    status = QTableWidgetItem(record["status"])
                    status.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    status.setData(Qt.ItemDataRole.UserRole, record)
                    status.setForeground(QColor({
                        "Check": BLASTER_BLUE, "Needs Review": COLORADO_RED, "Could not read": RED_FLANNEL,
                    }.get(record["status"], MUTED)))
                    self.listing.setItem(row, 1, status)
                if previous_key in self.visible_items:
                    self.listing.setCurrentItem(self.visible_items[previous_key])
                elif records:
                    self.listing.setCurrentCell(0, 0)
        if not self.queue.inbox.is_dir():
            self.status.setText("The intake folder is unavailable. Check business OneDrive sync.")
        elif self.worker is None or self.worker.poll() is not None:
            self.status.setText("Scan recognition stopped. Rerun setup and reopen the queue.")
        elif not records:
            if query:
                self.status.setText("No scans match that filename.")
            else:
                self.status.setText("No scans to review. Watching for new scans.")
        else:
            saved_status = f"{len(self.saved)} saved this session. " if self.saved else ""
            self.status.setText(f"{saved_status}{len(records)} shown. Watching for new scans.")
        if self.queue.maker_share and self.queue.maker_share.warning:
            self.status.setText(f"{self.status.text()}\n{self.queue.maker_share.warning}")
        self.update_actions()

    def update_actions(self, *_):
        item = self.listing.currentItem()
        count = len(self.checked)
        self.open_button.setText(f"Review queue ({count})" if count else "Review queue")
        self.open_button.setEnabled(bool(count))
        self.select_shown_button.setEnabled(any(key not in self.checked for key in self.visible_items))
        self.clear_selection_button.setEnabled(bool(count))
        self.not_a_check_button.setEnabled(
            item is not None and item.data(Qt.ItemDataRole.UserRole)["status"] != "Unrelated"
        )

    def update_selection(self, item):
        key = scan_key(item.data(Qt.ItemDataRole.UserRole))
        if item.checkState() == Qt.CheckState.Checked:
            self.checked.add(key)
        else:
            self.checked.discard(key)
        self.update_actions()

    def select_shown(self):
        self.checked.update(self.visible_items)
        self.sync_checkboxes()

    def clear_selection(self):
        self.checked.clear()
        self.sync_checkboxes()

    def sync_checkboxes(self):
        with QSignalBlocker(self.listing):
            for key, item in self.visible_items.items():
                item.setCheckState(Qt.CheckState.Checked if key in self.checked else Qt.CheckState.Unchecked)
        self.update_actions()

    def mark_selected_unrelated(self):
        item = self.listing.currentItem()
        if item:
            self.mark_unrelated(item.data(Qt.ItemDataRole.UserRole))

    def mark_unrelated(self, record, dialog: QDialog | None = None) -> bool:
        parent = self if dialog is None else dialog
        try:
            if record["status"] == "Filed":
                return self.correct_filing(record, parent)
            changed = self.queue.mark_unrelated(record)
        except sqlite3.Error:
            QMessageBox.warning(parent, "Queue unavailable", "Check local storage and try again.")
            return False
        except OSError:
            QMessageBox.warning(parent, "Scan unavailable", "Check that the original scan is synced and try again.")
            return False
        except ValueError as error:
            QMessageBox.warning(parent, "Filing correction stopped", str(error))
            return False
        if changed:
            self.checked.discard(scan_key(record))
        self.refresh()
        self.sync_checkboxes()
        if not changed:
            QMessageBox.information(parent, "Scan changed", "Select the updated scan in the queue to review it.")
        return changed

    def correct_filing(self, record, parent: QDialog) -> bool:
        digest = record["digest"]
        copies = self.queue.filed_copies(digest)
        prompt = QMessageBox(
            QMessageBox.Icon.Warning, "Correct mistaken filing?",
            f"Mark {record['name']} as Unrelated?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, parent,
        )
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.button(QMessageBox.StandardButton.Yes).setText("Correct filing")
        prompt.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if copies:
            prompt.setInformativeText(
                "The original stays in PaperCut. Verified filed copies listed under Show Details "
                "will move to the Recycle Bin. "
                "Older copies without a filing record may need manual cleanup."
            )
            prompt.setDetailedText("\n".join(str(path) for path in copies))
        else:
            prompt.setInformativeText(
                "The original stays in PaperCut. Check the filing folder for copies that need manual removal."
            )
        if prompt.exec() != QMessageBox.StandardButton.Yes.value:
            return False

        remaining = self.queue.correct_filing(record, copies, recycle_file)
        self.saved = [filing for filing in self.saved if filing.source_digest != digest]
        self.checked.discard(scan_key(record))
        self.refresh()
        self.sync_checkboxes()
        if remaining:
            warning = QMessageBox(
                QMessageBox.Icon.Warning, "Some filed copies need manual review",
                "The scan is now Unrelated. Review the listed filed copies and remove them manually if needed.",
                QMessageBox.StandardButton.Ok, parent,
            )
            warning.setDetailedText("\n".join(f"{path} — {reason}" for path, reason in remaining.items()))
            warning.exec()
        return True

    def review_one(self, item):
        self.review((scan_key(item.data(Qt.ItemDataRole.UserRole)),))

    def review(self, keys: tuple[tuple[str, str], ...] | None = None):
        self.refresh()
        if keys is None:
            keys = tuple(key for key in self.records_by_key if key in self.checked)
        if not keys:
            return

        skipped = []
        unrelated = []
        batch_view = None
        for index, key in enumerate(keys, 1):
            record = self.records_by_key.get(key)
            if record is None:
                skipped.append(SkippedScan(key[0], "scan changed or is unavailable"))
                continue
            skip_digest = record["digest"] if is_pending_review(record) else None
            if decode_finding(record).status == "Multiple check pages":
                skipped.append(SkippedScan(record["name"], "multiple check faces", skip_digest))
                self.checked.discard(key)
                continue
            try:
                previous_output = self.saved[-1].output if self.saved else None
                viewer = CheckReview(
                    self, self.queue, record, previous_output, f"Reviewing {index} of {len(keys)}",
                    classify=self.mark_unrelated, initial_view=batch_view,
                )
            except (OSError, ValueError, RuntimeError):
                skipped.append(SkippedScan(record["name"], "scan could not be opened", skip_digest))
                self.checked.discard(key)
                continue
            viewer.exec()
            batch_view = viewer.view_state()
            if viewer.filing is not None:
                self.saved.append(viewer.filing)
            elif viewer.marked_unrelated:
                unrelated.append(record["name"])
            elif viewer.skipped:
                skipped.append(SkippedScan(record["name"], digest=skip_digest))
            else:
                viewer.deleteLater()
                return
            viewer.deleteLater()
            self.checked.discard(key)
            self.refresh()
            self.sync_checkboxes()
        self.show_completion(skipped, unrelated)
        self.accept()

    def show_completion(self, skipped: list[SkippedScan], unrelated: list[str]):
        dialog = QDialog(self)
        dialog.setWindowTitle("Queue complete")
        dialog.resize(920, 680)
        count = len(self.saved)
        caption = "check saved as a redacted PDF" if count == 1 else "checks saved as redacted PDFs"
        summary = label(f"{count} {caption}.", "sideTitle")
        layout = scan_layout(dialog, dialog.windowTitle(), summary)
        body = QVBoxLayout()
        body.setContentsMargins(20, 16, 20, 16)
        body.setSpacing(12)
        layout.addLayout(body, 1)
        if self.queue.maker_share and self.queue.maker_share.warning:
            body.addWidget(label(self.queue.maker_share.warning, "warning"))
        results, content = card()
        content.setContentsMargins(18, 14, 18, 14)
        content.setSpacing(9)
        body.addWidget(results, 3 if self.saved or unrelated else 0)
        content.addWidget(label("Scan results", "section"))
        locations = QFormLayout()
        locations.setHorizontalSpacing(14)
        locations.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        content.addLayout(locations)
        if self.saved:
            folders = "\n".join(str(path) for path in dict.fromkeys(filing.output.parent for filing in self.saved))
            locations.addRow(label("Redacted copies", "field", wrap=False), label(folders, "muted"))
        locations.addRow(label("PaperCut originals", "field", wrap=False), label(str(self.queue.inbox), "muted"))
        details = [f"{filing.source_name} → {filing.output.name}" for filing in self.saved]
        if unrelated:
            details.extend(["", "Marked unrelated", *unrelated])
        if details:
            files = QPlainTextEdit("\n".join(details).strip())
            files.setReadOnly(True)
            files.setAccessibleName("Scan results and filenames")
            files.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
            files.setMinimumHeight(64)
            content.addWidget(files, 1)

        saved = {filing.source_name: filing for filing in self.saved}
        choices = QListWidget()
        choices.setObjectName("skippedScans")
        choices.setAccessibleName("Skipped scans to delete")
        choices.setSpacing(3)
        selectable = []
        if skipped:
            skipped_panel, skipped_layout = card()
            skipped_layout.setContentsMargins(18, 12, 18, 14)
            skipped_layout.setSpacing(7)
            body.addWidget(skipped_panel, 2)
            skipped_header = QHBoxLayout()
            skipped_header.addWidget(label("Skipped scans", "section"))
            skipped_header.addStretch()
            skipped_layout.addLayout(skipped_header)
            for scan in skipped:
                item = QListWidgetItem(f"{scan.name} ({scan.reason})" if scan.reason else scan.name)
                if scan.digest and scan.name not in saved:
                    item.setCheckState(Qt.CheckState.Unchecked)
                    selectable.append((item, scan))
                else:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                choices.addItem(item)
            if selectable:
                skipped_layout.addWidget(label(
                    "Select only bad scans to delete. Skipped scans have no new redacted copy.", "muted",
                ))
            choices.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
            choices.setMinimumHeight(64)
            skipped_layout.addWidget(choices, 1)
        include_saved = QCheckBox("Delete originals for saved checks")
        include_saved.setChecked(bool(saved))
        if saved and selectable:
            content.addWidget(include_saved)

        buttons = QDialogButtonBox()
        keep_label = "Keep all originals and close" if saved or selectable else "Close"
        keep = buttons.addButton(keep_label, QDialogButtonBox.ButtonRole.AcceptRole)
        keep.setObjectName("primary")
        keep.setDefault(True)
        keep.clicked.connect(dialog.accept)
        if saved or selectable:
            body.addWidget(label("Confirming deletion moves the selected PaperCut originals to the Recycle Bin.", "muted"))
            delete = buttons.addButton("", QDialogButtonBox.ButtonRole.DestructiveRole)
            delete.setObjectName("recycleScans")
            delete.setAutoDefault(False)
            selected_skips = {}

            def update_count():
                selected_skips.clear()
                for item, scan in selectable:
                    if item.checkState() == Qt.CheckState.Checked:
                        selected_skips[scan.name] = scan.digest
                if selectable:
                    select_all.setEnabled(len(selected_skips) < len(selectable))
                    deselect_all.setEnabled(bool(selected_skips))
                total = len(selected_skips) + (len(saved) if include_saved.isChecked() else 0)
                noun = "original" if total == 1 else "originals"
                delete.setText(f"Confirm deletion of {total} {noun}")
                delete.setEnabled(total > 0)

            if selectable:
                def set_skipped(state):
                    with QSignalBlocker(choices):
                        for item, _ in selectable:
                            item.setCheckState(state)
                    update_count()

                select_all = control("Select All", lambda: set_skipped(Qt.CheckState.Checked), skipped_header)
                deselect_all = control("Deselect All", lambda: set_skipped(Qt.CheckState.Unchecked), skipped_header)

            choices.itemChanged.connect(update_count)
            include_saved.toggled.connect(update_count)
            update_count()
            delete.clicked.connect(lambda: self.recycle_originals(
                dialog, saved if include_saved.isChecked() else {}, selected_skips,
            ))
        body.addWidget(buttons)
        keep.setFocus()
        dialog.exec()

    def recycle_originals(self, dialog: QDialog, saved: dict[str, FiledScan], skipped: dict[str, str]):
        count = len(saved) + len(skipped)
        verified, kept = self.queue.recycling_batch(saved, skipped)
        for path in recycle_scans(verified):
            kept.append(f"{path.name} — Could not move this scan to the Recycle Bin.")
        if kept:
            warning = QMessageBox(QMessageBox.Icon.Warning, "Some originals were kept",
                                  f"Moved {count - len(kept)} of {count} originals to the Recycle Bin.",
                                  QMessageBox.StandardButton.Ok, dialog)
            warning.setDetailedText("\n".join(kept))
            warning.exec()
        dialog.accept()

    def done(self, result):
        self.timer.stop()
        if self.worker is not None and self.worker.poll() is None:
            self.worker.kill()
            try:
                self.worker.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        super().done(result)


def main():
    app = QApplication(sys.argv)
    apply_theme(app)
    queue = ScanQueue(get_papercut_scan_directory(), queue_path(),
                      maker_directory=get_shared_gui_access_path().parent)
    inbox = CheckInbox(queue)
    inbox.exec()
    return 0


if __name__ == "__main__":
    sys.exit(main())
