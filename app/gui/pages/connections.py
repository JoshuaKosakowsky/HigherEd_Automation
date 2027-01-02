"""Staff sign-in, separate from department-level environment provisioning."""

from __future__ import annotations

import queue
from datetime import datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QDate, QSettings, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFileDialog, QCalendarWidget, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLineEdit, QMessageBox, QProgressBar, QScrollArea,
    QVBoxLayout, QWidget,
)

from app.gui import APP_NAME
from app.gui.models import WorkflowContext, WorkflowDefinition, WorkflowMode
from app.gui.parameter_defaults import ParameterDefaults
from app.gui.services.execution import WorkflowExecutor
from app.gui.services.insights import run_insights_connection
from app.gui.theme import button, card, label
from mymines.credentials import MyMinesCredentialStore
from shared.credentials import CredentialStoreError
from shared.insights.config import InsightsConfigurationError, load_department_profiles
from shared.insights.banner_activity import BannerActivityParameters, BannerDetailCodeParameters
from shared.insights.query_catalog import QUERIES, get_query


_SFRA_CUTOFF_KEY = "insights/sfra_hold_cutoff"


def _current_month_start() -> str:
    today = QDate.currentDate()
    return QDate(today.year(), today.month(), 1).toString("yyyy-MM-dd")


class ConnectionsPage(QScrollArea):
    busy_changed = Signal(bool)

    def __init__(
        self, parent, executor: WorkflowExecutor, authorize: Callable[[], bool], *,
        settings: QSettings | None = None,
    ):
        super().__init__(parent)
        self._settings = settings if settings is not None else QSettings(
            QSettings.Scope.UserScope, "HigherEdAutomation", APP_NAME, self,
        )
        self._sfra_hold_cutoff = QDate.fromString(
            self._settings.value(_SFRA_CUTOFF_KEY, "", type=str), Qt.DateFormat.ISODate,
        )
        self.executor = executor
        self.authorize = authorize
        self.result_queue = None
        self.parameter_defaults = ParameterDefaults()
        self.statuses: dict[str, str] = {}
        self.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("page")
        self.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(36, 30, 36, 30)
        layout.setSpacing(18)
        layout.addWidget(label("INSIGHTS / ADMIN CONNECTIONS", "eyebrow"))
        layout.addWidget(label("Connections", "title"))
        layout.addWidget(label(
            "Connect to Ellucian Insights, manage your MyMines login, and export approved reports.",
            "muted",
        ))
        self.profiles = {}
        self.config_error = None
        try:
            self.profiles = load_department_profiles()
        except InsightsConfigurationError as error:
            self.config_error = str(error)

        connection_card, connection = card()
        heading = QHBoxLayout()
        heading.addWidget(label("Insights connection", "section"), 1)
        environment = QVBoxLayout()
        environment.setSpacing(4)
        environment.addWidget(label("Environment", "field"))
        self.mode = QComboBox()
        self.mode.setAccessibleName("Insights environment")
        self.mode.setMinimumWidth(160)
        self.mode.addItem("TEST", "TEST")
        self.mode.addItem("PROD", "PROD")
        environment.addWidget(self.mode)
        heading.addLayout(environment)
        connection.addLayout(heading)
        self.instructions = label("")
        self.instructions.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        connection.addWidget(self.instructions)
        self.status_label = label("", "status")
        connection.addWidget(self.status_label)
        primary_actions = QHBoxLayout()
        secondary_actions = QHBoxLayout()
        self.actions = {}
        for action, title, target in (
            ("connect", "Connect and sign in", primary_actions),
            ("check", "Check connection", primary_actions),
            ("reconnect", "Sign in again", secondary_actions),
            ("logout", "Sign out", secondary_actions),
        ):
            control = button(title, lambda checked=False, value=action: self._run(value),
                             "primary" if action == "connect" else "")
            self.actions[action] = control
            target.addWidget(control)
        primary_actions.addStretch()
        secondary_actions.addStretch()
        connection.addLayout(primary_actions)
        connection.addLayout(secondary_actions)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        connection.addWidget(self.progress)
        layout.addWidget(connection_card)

        login_card, login = card()
        login.addWidget(label("MyMines autofill", "section"))
        login.addWidget(label(
            "Optional. Save your login on this computer; complete MFA in the browser when prompted.",
            "muted",
        ))
        self.credential_status = label("", "muted")
        login.addWidget(self.credential_status)
        credentials_row = QHBoxLayout()
        self.save_login_button = button("Set or update saved login", self._save_mines_login)
        self.remove_login_button = button("Remove saved login", self._remove_mines_login)
        credentials_row.addWidget(self.save_login_button)
        credentials_row.addWidget(self.remove_login_button)
        credentials_row.addStretch()
        login.addLayout(credentials_row)
        layout.addWidget(login_card)

        export_card, export = card()
        export.addWidget(label("Export an approved report", "section"))
        export.addWidget(label("Choose a report and save it to an approved location.", "muted"))
        export.addWidget(label("Report", "field"))
        self.queries = QComboBox()
        self.queries.setAccessibleName("Insights query")
        for query in sorted(QUERIES, key=lambda item: (item.group.casefold(), item.title.casefold())):
            self.queries.addItem(f"{query.group} — {query.title}", query.query_id)
        export.addWidget(self.queries)
        self.query_description = label("", "muted")
        export.addWidget(self.query_description)
        self.term_label = label("Banner term", "field")
        self.term = QLineEdit()
        self.term.setAccessibleName("Banner term for selected query")
        self.term.setPlaceholderText("Six-digit term, for example 202680")
        export.addWidget(self.term_label)
        export.addWidget(self.term)
        self.sfra_inputs = QWidget()
        sfra_form = QFormLayout(self.sfra_inputs)
        sfra_form.setContentsMargins(0, 0, 0, 0)
        self.sfra_terms = QLineEdit()
        self.sfra_terms.setAccessibleName("SFRA Banner terms separated by commas")
        self.sfra_terms.setPlaceholderText("For example, 202710 or 202710, 202755")
        sfra_form.addRow("Banner terms (comma-separated)", self.sfra_terms)
        self.sfra_cutoff_button = button("", self._choose_sfra_cutoff)
        self._show_sfra_cutoff()
        cutoff_controls = QHBoxLayout()
        cutoff_controls.addWidget(self.sfra_cutoff_button)
        cutoff_controls.addWidget(button("Use today", lambda: self._save_sfra_cutoff(QDate.currentDate())))
        cutoff_controls.addStretch()
        sfra_form.addRow("AB hold cutoff date (inclusive)", cutoff_controls)
        sfra_form.addRow(label(
            "GJRPSIM saves ID and last name locally. It does not upload data or apply holds.", "muted",
        ))
        export.addWidget(self.sfra_inputs)
        self.activity_inputs = QWidget()
        activity_form = QFormLayout(self.activity_inputs)
        activity_form.setContentsMargins(0, 0, 0, 0)
        today = QDate.currentDate()
        self.start_date = QDateEdit(QDate(today.year(), today.month(), 1))
        self.end_date = QDateEdit(today)
        self.parameter_defaults.track(
            "start_date", self.start_date,
            _current_month_start,
        )
        self.parameter_defaults.track(
            "end_date", self.end_date, lambda: QDate.currentDate().toString("yyyy-MM-dd"),
        )
        for control, name in (
            (self.start_date, "Start Feed Date (inclusive)"),
            (self.end_date, "End Feed Date (inclusive)"),
        ):
            control.setCalendarPopup(True)
            control.setDisplayFormat("yyyy-MM-dd")
            control.setAccessibleName(name)
            activity_form.addRow(name, control)
        self.detail_codes = QLineEdit()
        self.detail_codes.setAccessibleName("Detail codes separated by commas")
        self.detail_codes.setPlaceholderText("Enter detail codes separated by commas")
        activity_form.addRow("Detail codes (comma-separated)", self.detail_codes)
        activity_form.addRow(label("Both dates include the entire day. Replace codes as needed.", "muted"))
        export.addWidget(self.activity_inputs)
        self.all_date_inputs = QWidget()
        all_date_form = QFormLayout(self.all_date_inputs)
        all_date_form.setContentsMargins(0, 0, 0, 0)
        self.all_date_detail_codes = QLineEdit()
        self.all_date_detail_codes.setAccessibleName("All-date detail codes separated by commas")
        all_date_form.addRow("Detail codes (comma-separated)", self.all_date_detail_codes)
        all_date_form.addRow(label("All dates, including transactions without a feed date.", "muted"))
        export.addWidget(self.all_date_inputs)
        self._all_date_query_id = None
        export.addWidget(label("Reports may contain student and financial data.", "muted"))
        self.actions["query_export"] = button(
            "Run selected query and save Excel",
            lambda checked=False: self._run("query_export"),
            "primary",
        )
        export_actions = QHBoxLayout()
        export_actions.addWidget(self.actions["query_export"])
        self.actions["gjrpsim"] = button(
            "Run SFRA and save GJRPSIM CSV",
            lambda checked=False: self._run("query_export", gjrpsim=True),
        )
        export_actions.addWidget(self.actions["gjrpsim"])
        export_actions.addStretch()
        export.addLayout(export_actions)
        layout.addWidget(export_card)
        layout.addStretch()
        self.mode.currentIndexChanged.connect(self._refresh)
        self.queries.currentIndexChanged.connect(self._refresh_query)
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._poll)
        self._refresh_query()
        self._refresh()

    def _show_sfra_cutoff(self) -> None:
        text = self._sfra_hold_cutoff.toString(Qt.DateFormat.ISODate) or "Choose date…"
        self.sfra_cutoff_button.setText(text)
        self.sfra_cutoff_button.setAccessibleName(f"AB hold cutoff date (inclusive), {text}")

    def _choose_sfra_cutoff(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("AB hold cutoff date")
        layout = QVBoxLayout(dialog)
        calendar = QCalendarWidget(dialog)
        calendar.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
        calendar.setSelectedDate(self._sfra_hold_cutoff if self._sfra_hold_cutoff.isValid() else QDate.currentDate())
        layout.addWidget(calendar)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        calendar.activated.connect(dialog.accept)
        layout.addWidget(controls)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._save_sfra_cutoff(calendar.selectedDate())
        dialog.deleteLater()

    def _save_sfra_cutoff(self, cutoff: QDate) -> None:
        self._sfra_hold_cutoff = cutoff
        self._show_sfra_cutoff()
        self._settings.setValue(_SFRA_CUTOFF_KEY, cutoff.toString(Qt.DateFormat.ISODate))
        self._settings.sync()
        if self._settings.status() != QSettings.Status.NoError:
            QMessageBox.warning(self, "SFRA cutoff could not be saved",
                                "You can use this cutoff now. Choose it again if you reopen the app.")

    def _refresh_query(self) -> None:
        query = get_query(self.queries.currentData())
        self.query_description.setText(query.description)
        requires_term = query.term_variable is not None
        self.term_label.setVisible(requires_term)
        self.term.setVisible(requires_term)
        self.sfra_inputs.setVisible(query.requires_sfra_parameters)
        self.actions["gjrpsim"].setVisible(query.requires_sfra_parameters)
        self.activity_inputs.setVisible(query.requires_activity_parameters)
        self.all_date_inputs.setVisible(bool(query.default_detail_codes))
        if query.default_detail_codes and self._all_date_query_id != query.query_id:
            self.all_date_detail_codes.setText(", ".join(query.default_detail_codes))
            self._all_date_query_id = query.query_id

    def _refresh(self) -> None:
        environment = self.mode.currentData()
        profile = self.profiles.get(environment)
        for control in self.actions.values():
            control.setEnabled(profile is not None and self.result_queue is None)
        self.queries.setEnabled(profile is not None and self.result_queue is None)
        self.term.setEnabled(profile is not None and self.result_queue is None)
        self.sfra_inputs.setEnabled(profile is not None and self.result_queue is None)
        self.activity_inputs.setEnabled(profile is not None and self.result_queue is None)
        self.all_date_inputs.setEnabled(profile is not None and self.result_queue is None)
        self.save_login_button.setEnabled(self.result_queue is None)
        self.remove_login_button.setEnabled(self.result_queue is None)
        try:
            saved = MyMinesCredentialStore().load()
        except CredentialStoreError:
            self.credential_status.setText("The saved MyMines login could not be read. Update it to use autofill.")
        else:
            self.credential_status.setText(
                f"Saved for {saved.username}. MFA stays with you."
                if saved else "No MyMines login saved. You can still sign in manually."
            )
        if profile is None:
            self.instructions.setText(self.config_error or (
                f"{environment} is not configured for the department yet. "
                "The application owner configures it once, not each employee."
            ))
            self.instructions.setToolTip("")
        else:
            self.instructions.setText(
                f"Connect opens MyMines and launches {environment} Insights. "
                "Complete MFA in the browser if prompted."
            )
            self.instructions.setToolTip(
                f"If automatic navigation stops, open {profile.experience_url} "
                "in the same browser and select Reporting → Insights."
            )
        self.status_label.setText(self.statuses.get(environment, "No connection checked yet."))

    def _save_mines_login(self) -> None:
        if self.result_queue is not None or not self.authorize():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Save MyMines login")
        layout = QVBoxLayout(dialog)
        layout.addWidget(label(
            "Saved locally in Windows Credential Manager or macOS Keychain. "
            "Only MyMines sign-in uses this password; you complete MFA yourself.",
            "muted",
        ))
        form = QFormLayout()
        username = QLineEdit()
        username.setAccessibleName("MyMines username")
        password = QLineEdit()
        password.setAccessibleName("MyMines password")
        password.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Username", username)
        form.addRow("Password", password)
        layout.addLayout(form)
        error_label = label("", "error")
        layout.addWidget(error_label)
        controls = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )

        def save() -> None:
            try:
                MyMinesCredentialStore().save(username.text(), password.text())
            except (ValueError, CredentialStoreError) as error:
                error_label.setText(str(error))
                return
            password.clear()
            dialog.accept()

        controls.accepted.connect(save)
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)
        dialog.exec()
        password.clear()
        self._refresh()

    def _remove_mines_login(self) -> None:
        if self.result_queue is not None or not self.authorize():
            return
        try:
            MyMinesCredentialStore().delete()
        except CredentialStoreError as error:
            QMessageBox.warning(self, "Saved login unavailable", str(error))
        self._refresh()

    def _run(self, action: str, *, gjrpsim: bool = False) -> None:
        if self.result_queue is not None or self.executor.is_running or not self.authorize():
            return
        environment = self.mode.currentData()
        if not self.profiles.get(environment):
            return
        if action == "query_export":
            self.parameter_defaults.refresh()
            query = get_query(self.queries.currentData())
            term_code = self.term.text().strip() if query.term_variable else None
            hold_cutoff = None
            if query.requires_sfra_parameters:
                term_code = self.sfra_terms.text().strip()
                hold_cutoff = self._sfra_hold_cutoff.toString(Qt.DateFormat.ISODate)
            try:
                activity = None
                detail_codes = None
                if query.requires_activity_parameters:
                    activity = BannerActivityParameters.from_inputs(
                        self.start_date.date().toString("yyyy-MM-dd"),
                        self.end_date.date().toString("yyyy-MM-dd"),
                        self.detail_codes.text(),
                    )
                if query.default_detail_codes:
                    detail_codes = BannerDetailCodeParameters.from_inputs(self.all_date_detail_codes.text())
                query.render_sql(term_code, activity=activity, detail_codes=detail_codes, hold_cutoff=hold_cutoff)
            except (OSError, ValueError) as error:
                QMessageBox.warning(self, "Query input needed", str(error))
                return
            parameters = {"action": action, "query_id": query.query_id}
            if gjrpsim:
                directory = QFileDialog.getExistingDirectory(
                    self, f"Choose a folder for the {environment} GJRPSIM CSV", str(Path.home()),
                )
                if not directory or not self.authorize():
                    return
                parameters["gjrpsim_directory"] = str(Path(directory).resolve())
            else:
                suggested_name = (
                    f"{query.query_id}_{environment.lower()}_"
                    f"{datetime.now():%Y%m%d_%H%M%S}.xlsx"
                )
                filename, _ = QFileDialog.getSaveFileName(
                    self, f"Save {query.title}",
                    str(Path.home() / suggested_name), "Excel workbooks (*.xlsx)",
                )
                if not filename or not self.authorize():
                    return
                output_path = Path(filename).resolve()
                if output_path.exists():
                    QMessageBox.warning(
                        self, "Workbook already exists", "Choose a new filename for this export."
                    )
                    return
                parameters["output_path"] = str(output_path)
            if term_code is not None:
                parameters["term_code"] = term_code
            if hold_cutoff is not None:
                parameters["hold_cutoff"] = hold_cutoff
            if activity is not None:
                parameters.update(
                    start_date=activity.start_date.isoformat(),
                    end_date=activity.end_date.isoformat(),
                    detail_codes=", ".join(activity.detail_codes),
                )
            if detail_codes is not None:
                parameters["detail_codes"] = ", ".join(detail_codes.detail_codes)
        else:
            parameters = {"action": action}
        is_query = action == "query_export"
        workflow_id = "insights_query_export" if is_query else "insights_connection"
        title = "Insights query export" if is_query else "Insights connection"
        definition = WorkflowDefinition(
            workflow_id, title, "", "Connections", run_insights_connection,
        )
        context = WorkflowContext(definition.workflow_id, parameters, WorkflowMode(environment))
        try:
            self.result_queue = self.executor.run_async(definition, context)
        except RuntimeError:
            self.status_label.setText("Another task is running. Wait for it to finish.")
            return
        self.running_environment = environment
        self.mode.setEnabled(False)
        self._refresh()
        self.status_label.setText("Working… If a browser opens, complete sign-in there and return here for the result.")
        self.verticalScrollBar().setValue(0)
        self.progress.show()
        self.busy_changed.emit(True)
        self.timer.start()

    def _poll(self) -> None:
        if self.result_queue is None:
            return
        try:
            result = self.result_queue.get_nowait()
        except queue.Empty:
            return
        self.timer.stop()
        self.result_queue = None
        self.statuses[self.running_environment] = (
            f"Last result at {datetime.now():%H:%M:%S} — " + result.message
        )
        self.mode.setEnabled(True)
        self.progress.hide()
        self._refresh()
        self.verticalScrollBar().setValue(0)
        self.busy_changed.emit(False)
