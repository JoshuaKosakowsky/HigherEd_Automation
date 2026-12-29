"""Administrator review of shared Check Scan Review suggestions."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLineEdit, QMessageBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from app.gui.services.check_scanning import MakerAdminError, MakerCorrectionStore
from app.gui.theme import button, label
from workflows.check_scanning.maker_sharing import MakerChanges, MakerPair


class LearnedMakersDialog(QDialog):
    def __init__(self, parent, store: MakerCorrectionStore) -> None:
        super().__init__(parent)
        self.store = store
        self.names: MakerChanges = {}
        self.setWindowTitle("Manage learned makers")
        self.resize(980, 600)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 24, 26, 22)
        layout.setSpacing(12)
        layout.addWidget(label("CHECK SCAN REVIEW   /   ADMINISTRATION", "eyebrow"))
        layout.addWidget(label("Learned makers", "title"))
        layout.addWidget(label(
            "Changes apply to future suggestions for all cashiers after OneDrive sync. "
            "Previously filed checks keep their original filenames.", "muted",
        ))

        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search scanned, learned or suggested names")
        self.search.setAccessibleName("Search learned makers")
        self.search.setClearButtonEnabled(True)
        filters.addWidget(self.search, 1)
        self.show_deleted = QCheckBox("Show deleted")
        filters.addWidget(self.show_deleted)
        reload_button = button("Reload", self._reload)
        reload_button.setAutoDefault(False)
        filters.addWidget(reload_button)
        layout.addLayout(filters)

        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("Shared maker corrections")
        self.table.setHorizontalHeaderLabels(("Scanned name", "Learned name", "Suggested name", "Status"))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(44)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSortIndicator(1, Qt.SortOrder.AscendingOrder)
        layout.addWidget(self.table, 1)
        self.status = label("", "muted")
        self.error = label("", "warning")
        layout.addWidget(self.status)
        layout.addWidget(self.error)

        actions = QHBoxLayout()
        self.edit_button = button("Edit name", self._edit, "primary")
        self.delete_button = button("Delete", lambda: self._confirm(restore=False))
        self.restore_button = button("Restore original", lambda: self._confirm(restore=True))
        for control in (self.edit_button, self.delete_button, self.restore_button):
            control.setAutoDefault(False)
            actions.addWidget(control)
        actions.addStretch()
        close_button = button("Close", self.accept)
        close_button.setAutoDefault(False)
        actions.addWidget(close_button)
        layout.addLayout(actions)
        self.search.textChanged.connect(self._filter)
        self.show_deleted.toggled.connect(self._filter)
        self.table.itemSelectionChanged.connect(self._update_actions)
        self.table.itemDoubleClicked.connect(lambda _: self._edit())
        self._reload()

    def _reload(self) -> None:
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.names = {}
        try:
            self.names = self.store.load()
            self.error.setText(self.store.warning)
        except MakerAdminError as error:
            self.error.setText(str(error))
        self.error.setVisible(bool(self.error.text()))
        self.table.setRowCount(len(self.names))
        for row, (pair, suggestion) in enumerate(self.names.items()):
            scanned, learned = pair
            state = "Deleted" if suggestion is None else "Edited" if suggestion != learned else "Learned"
            values = (scanned or "Manual entry only", learned, suggestion or "—", state)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                item.setData(Qt.ItemDataRole.UserRole, pair)
                self.table.setItem(row, column, item)
        self.table.setSortingEnabled(True)
        self._filter()

    def _filter(self) -> None:
        query = self.search.text().strip().casefold()
        shown = 0
        for row in range(self.table.rowCount()):
            pair = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            visible = self.show_deleted.isChecked() or self.names[pair] is not None
            visible = visible and any(query in self.table.item(row, col).text().casefold() for col in range(3))
            self.table.setRowHidden(row, not visible)
            shown += int(visible)
        self.status.setText(f"{shown} of {len(self.names)} corrections shown." if self.names
                            else "No shared corrections available.")
        self._update_actions()

    def _selected(self) -> MakerPair | None:
        items = self.table.selectedItems()
        if not items or self.table.isRowHidden(items[0].row()):
            return None
        return items[0].data(Qt.ItemDataRole.UserRole)

    def _update_actions(self) -> None:
        pair = self._selected()
        active = pair is not None and self.names[pair] is not None
        self.edit_button.setEnabled(active)
        self.delete_button.setEnabled(active)
        self.restore_button.setEnabled(pair is not None and self.names[pair] != pair[1])

    def _edit(self) -> None:
        pair = self._selected()
        if pair is None or self.names[pair] is None:
            return
        name, accepted = QInputDialog.getText(
            self, "Edit maker name",
            f"Scanned name: {pair[0] or 'Manual entry only'}\n\nSuggested name for all cashiers",
            text=self.names[pair],
        )
        if accepted and name.strip() != self.names[pair]:
            self._save(pair, name.strip(), "Maker name updated.")

    def _confirm(self, *, restore: bool) -> None:
        pair = self._selected()
        if pair is None:
            return
        if restore:
            question = f'Restore the originally learned name “{pair[1]}” for all cashiers?'
        else:
            question = (f'Delete the suggestion “{self.names[pair]}” for all cashiers? '
                        "You can restore the original name under Show deleted.")
        answer = QMessageBox.question(
            self, "Restore original name" if restore else "Delete correction",
            f"{question}\n\nScanned name: {pair[0] or 'Manual entry only'}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._save(pair, pair[1] if restore else None, "Original name restored." if restore else "Correction deleted.")

    def _save(self, pair: MakerPair, replacement: str | None, message: str) -> None:
        try:
            self.store.save(pair, self.names[pair], replacement)
        except MakerAdminError as error:
            self._reload()
            self.error.setText(str(error))
            self.error.show()
            return
        self._reload()
        self.status.setText(f"{message}  {self.status.text()}")
