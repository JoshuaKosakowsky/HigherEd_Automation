"""Registry-driven Qt workflow form with review and asynchronous execution."""

from __future__ import annotations

import queue
from dataclasses import replace
from pathlib import Path
from typing import Callable, Iterator

from PySide6.QtCore import QDate, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QFrame, QLineEdit, QMessageBox, QPlainTextEdit,
    QRadioButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from app.gui.date_picker import DatePicker
from app.gui.models import (
    MANUAL_SOURCE, SQL_SOURCE, STANDALONE_REFUND_SOURCE, ParameterDefinition, ParameterKind,
    SfraAction, WorkflowContext, WorkflowDefinition, WorkflowMode,
)
from app.gui.parameter_defaults import ParameterDefaults
from app.gui.progress import WorkflowProgressWidget
from app.gui.services.drag_drop import FileInput
from app.gui.services.execution import WorkflowExecutor
from app.gui.services.parameters import parse_parameters
from app.gui.services.system import open_path
from app.gui.theme import button, card, label
from app.gui.workflow_registry import POPULATION_INPUTS, TESTING_TYPE
from shared.mines_paths import MinesPathError
from shared.workflow_errors import WorkflowUserError


class ChoiceInput(QWidget):
    def __init__(self, parameter: ParameterDefinition) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.options = QButtonGroup(self)
        for choice in parameter.choices:
            option = QRadioButton(choice)
            self.options.addButton(option)
            layout.addWidget(option)
            option.setChecked(choice == parameter.default)

    def text(self) -> str:
        selected = self.options.checkedButton()
        return selected.text() if selected is not None else ""


class WorkflowDetailPage(QScrollArea):
    busy_changed = Signal(bool)

    def __init__(
        self, parent, definition: WorkflowDefinition, executor: WorkflowExecutor,
        go_home: Callable[[], None], authorize: Callable[[], bool] | None = None,
        is_administrator: bool = False,
        manage_learned_makers: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.definition = definition
        self.executor = executor
        self.authorize = authorize or (lambda: True)
        self.result_queue = None
        self.active_context: WorkflowContext | None = None
        self.output_path: Path | None = None
        self.inputs = {}
        self.parameter_defaults = ParameterDefaults()
        self.manual_banner_widgets = []
        self.sql_banner_widgets = []
        self.recon_source = None
        self.refund_source = None
        self.textbook_step = None
        self.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("page")
        self.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(36, 30, 36, 30)
        layout.setSpacing(16)
        self.back_button = button("←  All workflows", go_home)
        row = QHBoxLayout()
        row.addWidget(self.back_button)
        row.addStretch()
        row.addWidget(label(definition.category.upper(), "eyebrow"))
        layout.addLayout(row)
        layout.addWidget(label(definition.name, "title"))
        layout.addWidget(label(definition.description, "muted"))
        layout.addWidget(label("01  INPUTS     /     02  REVIEW & RUN     /     03  RESULTS", "eyebrow"))
        self.form, form_layout = card()
        form_layout.addWidget(label(
            "Inputs" if definition.parameters else "Ready to set up", "section"
        ))
        if not definition.parameters:
            form_layout.addWidget(label("No files or additional inputs are needed. Review the details before running.", "muted"))
        if definition.workflow_id == "check_scan_review" and is_administrator and manage_learned_makers:
            manage = button("Manage learned makers", manage_learned_makers)
            manage.setToolTip("Review and correct shared maker suggestions without starting a scan.")
            form_layout.addWidget(manage, 0, Qt.AlignmentFlag.AlignLeft)
        input_groups = {}
        self._testing_forms = {}
        self._sfra_widgets = {}
        self._active_parameters = definition.parameters
        for parameter, parameter_layout, controls in self._form_fields(form_layout):
            if parameter.default_factory is not None:
                parameter = replace(parameter, default=parameter.default_factory())
            if definition.workflow_id in {"graduate_contract_recon", "trends", "wf_mines_balance_recon"}:
                group = ("Outputs" if parameter.key == "output_file" else
                         "W&F" if parameter.key == "wf_files" else
                         "Workday" if parameter.key in {"workday_file", "worktag_file"} else "Banner")
                if group not in input_groups:
                    frame = QFrame()
                    frame.setObjectName({"Workday": "workdayInputs", "Banner": "bannerInputs",
                                         "W&F": "wfInputs", "Outputs": "workflowOutputs"}[group])
                    group_layout = QVBoxLayout(frame)
                    group_layout.setContentsMargins(18, 16, 18, 16)
                    group_layout.setSpacing(10)
                    group_layout.addWidget(label({
                        "Workday": "Workday uploads", "W&F": "Williams and Fudge uploads",
                        "Banner": "Insights data" if definition.workflow_id == "wf_mines_balance_recon" else "Banner data",
                        "Outputs": "Outputs",
                    }[group], "section"))
                    form_layout.addWidget(frame)
                    input_groups[group] = group_layout
                    if group == "Banner":
                        group_layout.addWidget(label(self._source_heading, "field"))
                        self.recon_source = QComboBox()
                        self.recon_source.setAccessibleName(self._source_heading)
                        self.recon_source.addItem(
                            "Upload annual TGIACCD files" if definition.workflow_id == "trends" else
                            "Upload combined Insights report" if definition.workflow_id == "wf_mines_balance_recon" else
                            "Upload Banner Insights file",
                            MANUAL_SOURCE,
                        )
                        if is_administrator:
                            self.recon_source.addItem("Run SQL from PROD Insights", SQL_SOURCE)
                        group_layout.addWidget(self.recon_source)
                parameter_layout = input_groups[group]
            # Qt treats ampersands as keyboard mnemonics on labels with a buddy.
            field_label = label(parameter.label.replace("&", "&&"), "field")
            parameter_widgets = [field_label]
            if parameter.report_settings:
                heading = QHBoxLayout()
                heading.addWidget(field_label, 1)
                settings = button(
                    "Report settings…",
                    lambda checked=False, item=parameter: self._show_report_settings(item),
                )
                settings.setAccessibleName(f"Report settings for {parameter.label}")
                heading.addWidget(settings)
                parameter_layout.addLayout(heading)
                parameter_widgets.append(settings)
            else:
                parameter_layout.addWidget(field_label)
            if parameter.kind in (
                ParameterKind.INPUT_FILE, ParameterKind.MULTI_INPUT_FILE, ParameterKind.OUTPUT_FILE,
                ParameterKind.DIRECTORY,
            ):
                control = FileInput(parameter)
                field_label.setBuddy(control.editor)
            elif parameter.kind == ParameterKind.NAME_LIST:
                control = QPlainTextEdit("\n".join(str(name) for name in parameter.default or ()))
                control.setFixedHeight(112)
                field_label.setBuddy(control)
            elif parameter.kind == ParameterKind.INTEGER and parameter.required:
                control = QSpinBox()
                control.setRange(int(parameter.minimum if parameter.minimum is not None else -2147483648),
                                 int(parameter.maximum if parameter.maximum is not None else 2147483647))
                control.setValue(int(parameter.default))
                control.setKeyboardTracking(False)
                field_label.setBuddy(control)
            elif parameter.kind == ParameterKind.DATE and not parameter.default:
                control = DatePicker(parameter.label)
                field_label.setBuddy(control.button)
            elif parameter.kind == ParameterKind.DATE:
                control = QDateEdit(QDate.fromString(str(parameter.default), "yyyy-MM-dd"))
                control.setCalendarPopup(True)
                control.setDisplayFormat("yyyy-MM-dd")
                field_label.setBuddy(control)
            elif parameter.kind == ParameterKind.CHOICE:
                control = ChoiceInput(parameter)
                field_label.setBuddy(control.options.buttons()[0])
            else:
                control = QLineEdit(str(parameter.default) if parameter.default is not None else "")
                if not parameter.required and parameter.kind in (ParameterKind.INTEGER, ParameterKind.PERCENT):
                    control.setClearButtonEnabled(True)
                    control.setPlaceholderText("Optional")
                field_label.setBuddy(control)
            control.setAccessibleName(parameter.label)
            controls[parameter.key] = control
            if parameter.default_factory is not None:
                self.parameter_defaults.track(parameter.key, control, parameter.default_factory)
            parameter_layout.addWidget(control)
            parameter_widgets.append(control)
            if parameter.help_text:
                help_label = label(parameter.help_text, "muted")
                parameter_layout.addWidget(help_label)
                parameter_widgets.append(help_label)
            if definition.workflow_id == "sfra":
                self._sfra_widgets[parameter.key] = parameter_widgets
                if parameter.key == "action":
                    self.sfra_notice = label("", "status")
                    parameter_layout.addWidget(self.sfra_notice)
            if self._is_sql_source_parameter(parameter.key):
                self.sql_banner_widgets.extend(parameter_widgets)
            elif not self._sfra_widgets:
                parameter_layout.addSpacing(8)
            if self._is_manual_source_parameter(parameter.key):
                self.manual_banner_widgets.extend(parameter_widgets)
            if parameter.key == "brokers_file" and definition.workflow_id == "textbook_recon_manual":
                form_layout.addWidget(label("Banner data source", "field"))
                self.recon_source = QComboBox()
                self.recon_source.setAccessibleName("Banner data source")
                self.recon_source.addItem("Upload BOOK/FRST files manually", MANUAL_SOURCE)
                if is_administrator:
                    self.recon_source.addItem("Run SQL from PROD Insights", SQL_SOURCE)
                form_layout.addWidget(self.recon_source)
                form_layout.addSpacing(8)
            if parameter.key == "target_term" and definition.workflow_id == "refund_review":
                form_layout.addWidget(label("Refund data source", "field"))
                self.refund_source = QComboBox()
                self.refund_source.setAccessibleName("Refund data source")
                self.refund_source.addItem("Drop, browse, or enter source file paths", MANUAL_SOURCE)
                if is_administrator:
                    self.refund_source.addItem("Run batched extracts from PROD Insights", SQL_SOURCE)
                    self.refund_source.addItem("Run standalone Refund Review SQL from PROD Insights (backup)",
                                               STANDALONE_REFUND_SOURCE)
                form_layout.addWidget(self.refund_source)
                form_layout.addSpacing(8)
        if definition.workflow_id == "textbook_brokers":
            form_layout.addWidget(label("Workflow step", "field"))
            self.textbook_step = QComboBox()
            self.textbook_step.setAccessibleName("Workflow step")
            self.textbook_step.addItem("1. Prepare TSPLOAD", "prepare")
            self.textbook_step.addItem("2. Archive after TSPLOAD", "archive")
            form_layout.addWidget(self.textbook_step)
            form_layout.addWidget(label(
                "Complete TSPLOAD in Banner and verify the transactions before step 2. "
                "To resume later, select step 2 with the same Banner term.", "muted"
            ))
        self.mode = QComboBox()
        for mode in definition.supported_modes:
            self.mode.addItem("Test" if mode == WorkflowMode.TEST else "Production", mode.value)
        if definition.default_mode:
            self.mode.setCurrentIndex(self.mode.findData(definition.default_mode.value))
        self.mode.setAccessibleName("Execution mode")
        if definition.supported_modes and not self._sfra_widgets:
            form_layout.addWidget(label("Execution mode", "field"))
            form_layout.addWidget(self.mode)
        self.production_warning = label(definition.production_warning, "warning")
        form_layout.addWidget(self.production_warning)
        self.mode.currentIndexChanged.connect(self._update_production_warning)
        if self._source_control is not None:
            self._source_control.currentIndexChanged.connect(self._update_source)
            self._update_source()
        self._update_production_warning()
        layout.addWidget(self.form)
        self.error = label("", "error")
        self.error.hide()
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        review_text = "Review TEST action  →" if self._sfra_widgets else "Review & run  →"
        self.run_button = button(review_text, self._run, "primary")
        actions.addWidget(self.run_button)
        self.cancel_button = button("Cancel run", self._cancel)
        self.cancel_button.hide()
        actions.addWidget(self.cancel_button)
        actions.addStretch()
        actions.addWidget(button("Open log folder", lambda: self._open(self.executor.log_directory)))
        layout.addLayout(actions)
        self.progress = WorkflowProgressWidget(self)
        layout.addWidget(self.progress)
        self.status_label = label("Ready when you are. Review your inputs before starting.", "status")
        layout.addWidget(self.status_label)
        results = QHBoxLayout()
        self.output_button = button("Open result", self._open_output, "primary")
        self.folder_button = button("Open output folder", self._open_output_folder)
        for widget in (self.output_button, self.folder_button):
            widget.hide()
            results.addWidget(widget)
        results.addStretch()
        layout.addLayout(results)
        layout.addStretch()
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._poll_result)
        if self._testing_forms:
            selector = self.inputs["testing_type"]
            selector.options.buttonToggled.connect(self._select_testing_type)
            self._select_testing_type(selector.options.checkedButton(), True)
        if self._sfra_widgets:
            selector = self.inputs["action"]
            selector.options.buttonToggled.connect(self._select_sfra_action)
            self._select_sfra_action(selector.options.checkedButton(), True)

    def _select_sfra_action(self, option: QRadioButton, checked: bool) -> None:
        if not checked:
            return
        action = SfraAction(option.text())
        self._active_parameters = tuple(
            field for field in self.definition.parameters if field.key in action.fields
        )
        for key, widgets in self._sfra_widgets.items():
            for widget in widgets:
                widget.setVisible(key in action.fields)
        if action == SfraAction.RESUME:
            notice = "Verify the existing TEST population and published settings. Skip import and publication."
        else:
            notice = "Replace the verified TEST population, run GJRPSIM and publish any changed workflow settings."
        if action.schedules:
            notice += " Schedule one request for your account and verify execution without waiting for a signature."
        else:
            notice += " Stop at the schedule preview in Chrome without submitting."
        self.sfra_notice.setText(notice)
        self.error.hide()

    def _form_fields(
        self, form_layout: QVBoxLayout,
    ) -> Iterator[tuple[ParameterDefinition, QVBoxLayout, dict[str, QWidget]]]:
        if self.definition.workflow_id != "population_testing":
            for parameter in self.definition.parameters:
                yield parameter, form_layout, self.inputs
            return

        # Each type keeps its own paths, roster and defaults while switching.
        yield TESTING_TYPE, form_layout, self.inputs
        for name, fields in POPULATION_INPUTS.items():
            panel = QWidget()
            layout = QVBoxLayout(panel)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(form_layout.spacing())
            form_layout.addWidget(panel)
            controls: dict[str, QWidget] = {}
            self._testing_forms[name] = (panel, controls)
            for parameter in fields:
                yield parameter, layout, controls

    def _select_testing_type(self, option: QRadioButton, checked: bool) -> None:
        if not checked:
            return
        selected = option.text()
        for name, (panel, _) in self._testing_forms.items():
            panel.setVisible(name == selected)
        _, controls = self._testing_forms[selected]
        self.inputs = {"testing_type": self.inputs["testing_type"], **controls}
        self._active_parameters = (TESTING_TYPE, *POPULATION_INPUTS[selected])
        self.error.hide()
        self.progress.hide()
        self.output_path = None
        self.output_button.hide()
        self.folder_button.hide()
        self.status_label.setText("Ready when you are. Review your inputs before starting.")

    @property
    def _source_control(self) -> QComboBox | None:
        return self.refund_source if self.refund_source is not None else self.recon_source

    @property
    def _uses_prod_sql(self) -> bool:
        return self._source_control is not None and self._source_control.currentData() in (
            SQL_SOURCE, STANDALONE_REFUND_SOURCE,
        )

    @property
    def _source_heading(self) -> str:
        if self.refund_source is not None:
            return "Refund data source"
        return {
            "graduate_contract_recon": "Insights Report",
            "wf_mines_balance_recon": "Insights data source",
        }.get(self.definition.workflow_id, "Banner data source")

    def _is_manual_source_parameter(self, key: str) -> bool:
        return (
            self.definition.workflow_id == "textbook_recon_manual" and key in ("frst_file", "book_file")
        ) or (
            self.definition.workflow_id == "refund_review" and key in ("transaction_file", "context_file")
        ) or (
            self.definition.workflow_id in {"graduate_contract_recon", "trends"} and key == "banner_file"
        ) or (
            self.definition.workflow_id == "wf_mines_balance_recon" and key == "banner_file"
        )

    def _update_production_warning(self) -> None:
        self.production_warning.setVisible(
            self.mode.currentData() == WorkflowMode.PRODUCTION.value or
            self._uses_prod_sql
        )

    def _is_sql_source_parameter(self, key: str) -> bool:
        return (self.definition.workflow_id == "graduate_contract_recon" and key in {
            "start_date", "end_date", "detail_codes"}) or (
            self.definition.workflow_id == "trends" and key in {"first_fiscal_year", "last_fiscal_year"}
        )

    def _update_source(self) -> None:
        manual = self._source_control.currentData() == MANUAL_SOURCE
        for widget in self.manual_banner_widgets:
            widget.setVisible(manual)
        for widget in self.sql_banner_widgets:
            widget.setVisible(not manual)
        self._update_production_warning()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.result_queue is None and not self.executor.is_running:
            self.parameter_defaults.refresh()

    def _parse_parameters(self) -> dict:
        values = {
            key: control.toPlainText() if isinstance(control, QPlainTextEdit) else control.text()
            for key, control in self.inputs.items()
        }
        definitions = self._active_parameters
        if self._source_control is not None:
            source = self._source_control.currentData()
            if self._uses_prod_sql:
                definitions = tuple(parameter for parameter in definitions
                                    if not self._is_manual_source_parameter(parameter.key))
            else:
                definitions = tuple(parameter for parameter in definitions
                                    if not self._is_sql_source_parameter(parameter.key))
            parsed = parse_parameters(definitions, values)
            parsed["refund_source" if self.refund_source is not None else "banner_source"] = source
            return parsed
        parsed = parse_parameters(definitions, values)
        if self._sfra_widgets:
            from app.gui.services.sfra import review_days

            self.sfra_days = review_days(parsed)
        if self._testing_forms and parsed["sample_percent"] is None and parsed["students_per_environment"] is None:
            raise ValueError("Enter a sample percentage or a student count per employee, or both.")
        if self.textbook_step is not None:
            parsed["step"] = self.textbook_step.currentData()
        return parsed

    def _show_report_settings(self, parameter: ParameterDefinition) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Report settings for {parameter.label}")
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        layout.addWidget(label(parameter.label, "section"))
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(8)
        for name, value in parameter.report_settings:
            setting = label(value)
            setting.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(label(name, "field", wrap=False), setting)
        layout.addLayout(form)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)
        dialog.resize(590, dialog.sizeHint().height())
        dialog.exec()
        dialog.deleteLater()

    def _confirm(self, context: WorkflowContext) -> bool:
        dialog = QDialog(self)
        dialog.setWindowTitle("Review workflow")
        if self.definition.workflow_id == "csmf_loans":
            dialog.resize(700, 640)
        else:
            dialog.resize(620, 480)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("Ready to run?", "title"))
        layout.addWidget(label(self.definition.name, "section"))
        layout.addWidget(label(self.sfra_notice.text() if self._sfra_widgets else self.definition.description, "muted"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        summary = QWidget()
        form = QFormLayout(summary)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        if self._sfra_widgets:
            duration = f"{self.sfra_days} day" + ("s" if self.sfra_days != 1 else "")
            form.addRow(label("Workflow and agreement expiration", "field", wrap=False), label(duration))
        if self.definition.workflow_id == "csmf_loans":
            from data_processing.csmf_loans.balances import balance_summary

            form.addRow(label("Opening balances to use", "field"),
                        label(balance_summary(context.parameters["_opening_balances"])))
        if self._source_control is not None:
            form.addRow(label(self._source_heading, "field"), label(self._source_control.currentText()))
        if self.textbook_step is not None:
            form.addRow(label("Workflow step", "field"), label(self.textbook_step.currentText()))
        for parameter in self._active_parameters:
            if parameter.key not in context.parameters:
                continue
            value = context.parameters[parameter.key]
            if (self._testing_forms and value is None) or (self._sfra_widgets and not value):
                continue
            text = "\n".join(str(item) for item in value) if isinstance(value, tuple) else str(value)
            form.addRow(label(parameter.label, "field", wrap=not self._sfra_widgets), label(text))
        scroll.setWidget(summary)
        layout.addWidget(scroll)
        if context.mode == WorkflowMode.PRODUCTION:
            layout.addWidget(label("PRODUCTION MODE\n" + self.definition.production_warning, "warning"))
        elif context.mode is not None:
            layout.addWidget(label("TEST MODE", "eyebrow"))
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        run_text = "Run in production" if context.mode == WorkflowMode.PRODUCTION else "Run workflow"
        if self._sfra_widgets:
            run_text = ("Schedule my TEST account" if SfraAction(context.parameters["action"]).schedules
                        else "Prepare TEST review")
        run = controls.addButton(run_text, QDialogButtonBox.ButtonRole.AcceptRole)
        run.setObjectName("primary")
        run.setAutoDefault(False)
        controls.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _run(self) -> None:
        if self.result_queue is not None or self.executor.is_running:
            return
        self.error.hide()
        try:
            self.parameter_defaults.refresh()
            parameters = self._parse_parameters()
            if self.definition.workflow_id == "csmf_loans":
                from data_processing.csmf_loans.balances import prepare_opening_balances

                parameters["_opening_balances"] = prepare_opening_balances(
                    parameters["fiscal_year"], parameters.get("trial_balance_file"))
        except (ValueError, OSError, MinesPathError, WorkflowUserError) as error:
            self.error.setText(str(error))
            self.error.show()
            self.ensureWidgetVisible(self.error)
            return
        value = self.mode.currentData()
        mode = (WorkflowMode.PRODUCTION if self._uses_prod_sql else
                WorkflowMode(value) if value else None)
        context = WorkflowContext(self.definition.workflow_id, parameters, mode)
        if not self._confirm(context) or not self.authorize():
            return
        if parameters.get("step") == "archive" and self.textbook_step is not None:
            answer = QMessageBox.question(
                self, "Confirm TSPLOAD completion",
                f"For Banner term {parameters['term_code']}, have you uploaded TSPLOAD.csv "
                "through GJAJFLU, completed TSPLOAD, and verified that the transactions "
                "applied successfully?\n\nYes will archive the pending local and remote "
                "source files and TSPLOAD output. Select No to leave them pending.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes or not self.authorize():
                return
            parameters = {**parameters, "banner_upload_confirmed": True}
            context = WorkflowContext(self.definition.workflow_id, parameters, mode)
        self.active_context = context
        try:
            self.result_queue = self.executor.run_async(self.definition, context)
        except RuntimeError as error:
            self.error.setText(str(error))
            self.error.show()
            return
        self.cancel_button.setVisible(self.definition.cancellable)
        self.cancel_button.setEnabled(True)
        self.form.setEnabled(False)
        self.run_button.setEnabled(False)
        self.back_button.setEnabled(False)
        self.output_button.hide()
        self.folder_button.hide()
        self.output_path = None
        self.progress.start()
        self.status_label.setText("Running… Keep this window open. Your result will appear here.")
        self.busy_changed.emit(True)
        self.ensureWidgetVisible(self.progress)
        self.timer.start()

    def _cancel(self) -> None:
        if self.result_queue is None or not self.definition.cancellable:
            return
        if self.executor.cancel():
            self.cancel_button.setEnabled(False)
            self.status_label.setText(
                "Cancelling… Waiting for the current request or processing step to stop safely. "
                "No further queries will start and no review workbook will be published."
            )
        else:
            self.status_label.setText("The run is finishing. Waiting for its final result…")

    def _poll_result(self) -> None:
        if self.result_queue is None:
            return
        self.progress.refresh(self.executor.progress_snapshot)
        try:
            result = self.result_queue.get_nowait()
        except queue.Empty:
            return
        self.result_queue = None
        self.timer.stop()
        if self._sfra_widgets and SfraAction(self.inputs["action"].text()).schedules:
            # Each submission, including any same-day repeat, needs a fresh choice.
            self.inputs["after_completed"].clear()
            self.inputs["prepared_csv"].setText("")
            self.inputs["action"].options.buttons()[0].setChecked(True)
        self.progress.finish(success=result.success, cancelled=result.cancelled)
        self.cancel_button.hide()
        self.form.setEnabled(True)
        self.run_button.setEnabled(True)
        self.back_button.setEnabled(True)
        self.status_label.setText(("Cancelled\n" if result.cancelled else "Completed\n" if result.success else "Could not complete\n") + result.message)
        self.output_path = result.output_path
        self.output_button.setVisible(bool(result.success and result.output_path))
        self.folder_button.setVisible(bool(result.success and result.output_path))
        self.busy_changed.emit(False)
        self.ensureWidgetVisible(self.status_label)
        if (self.textbook_step is not None and self.active_context is not None
                and result.success and result.output_path
                and self.active_context.parameters.get("step") == "prepare"):
            # Archive the prepared term even if the open app crosses a term boundary.
            self.parameter_defaults.preserve("term_code")
            self.inputs["term_code"].setText(str(self.active_context.parameters["term_code"]))
            self.textbook_step.setCurrentIndex(self.textbook_step.findData("archive"))
            QMessageBox.information(
                self, "Next step: complete TSPLOAD, then archive",
                "TSPLOAD.csv is ready. Complete TSPLOAD in Banner and verify that the "
                "transactions applied successfully. Then use Review & run for step 2 "
                "to archive this term's files. Files remain pending until you confirm.",
            )
        if not result.success and not result.cancelled:
            QMessageBox.warning(self, "Workflow could not be completed",
                                result.message + "\n\nTechnical details were written to the GUI log.")

    def _open(self, path: Path) -> None:
        try:
            open_path(path)
        except OSError:
            QMessageBox.warning(self, "Could not open location", "The file or folder is unavailable.")

    def _open_output(self) -> None:
        if self.output_path:
            self._open(self.output_path)

    def _open_output_folder(self) -> None:
        if self.output_path:
            self._open(self.output_path.parent)
