"""Calendar controls for dates that require an explicit choice."""

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import QCalendarWidget, QDialog, QDialogButtonBox, QHBoxLayout, QVBoxLayout, QWidget

from app.gui.theme import button


def choose_date(parent: QWidget, title: str, current: QDate) -> QDate | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    calendar = QCalendarWidget(dialog)
    calendar.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
    calendar.setSelectedDate(current if current.isValid() else QDate.currentDate())
    layout.addWidget(calendar)
    controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    controls.accepted.connect(dialog.accept)
    controls.rejected.connect(dialog.reject)
    calendar.activated.connect(dialog.accept)
    layout.addWidget(controls)
    selected = calendar.selectedDate() if dialog.exec() == QDialog.DialogCode.Accepted else None
    dialog.deleteLater()
    return selected


class DatePicker(QWidget):
    """Keep an unset date empty until the operator accepts the calendar."""

    def __init__(self, title: str) -> None:
        super().__init__()
        self.title = title
        self._date = QDate()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.button = button("Choose date…", self._choose)
        self.button.setAccessibleName(title)
        layout.addWidget(self.button)
        layout.addStretch()

    def text(self) -> str:
        return self._date.toString(Qt.DateFormat.ISODate)

    def _choose(self) -> None:
        selected = choose_date(self, self.title, self._date)
        if selected is not None:
            self._date = selected
            self.button.setText(self.text())
            self.button.setAccessibleName(f"{self.title}, {self.text()}")
