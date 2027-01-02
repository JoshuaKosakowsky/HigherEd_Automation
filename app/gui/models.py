"""Typed contracts shared by the GUI, registry, and workflow adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from shared.cancellation import CancellationToken
from shared.progress import ProgressReporter


MANUAL_SOURCE = "manual"
SQL_SOURCE = "sql"
STANDALONE_REFUND_SOURCE = "standalone_sql"
FEE_ASSESSMENT = "Fee Assessment"
ANNUAL_1098T = "1098-T"


class WorkflowMode(str, Enum):
    """Execution environments for workflows that have an environment choice."""

    TEST = "TEST"
    PRODUCTION = "PROD"


class SfraAction(str, Enum):
    """The selected TEST action determines both the visible fields and the permitted inputs."""

    REVIEW = "Prepare my account for review"
    SCHEDULE = "Prepare, schedule and verify my account"
    RESUME = "Schedule and verify my reviewed CSV"
    INSIGHTS = "Prepare a TEST Insights population for review"

    @property
    def schedules(self) -> bool:
        return self in (self.SCHEDULE, self.RESUME)

    @property
    def fields(self) -> tuple[str, ...]:
        common = ("action", "directory", "last_add_date")
        if self == self.INSIGHTS:
            return (*common, "terms", "hold_cutoff", "previous_csv")
        if self == self.RESUME:
            return (*common, "prepared_csv", "after_completed")
        if self == self.SCHEDULE:
            return (*common, "after_completed")
        return common


class ParameterKind(str, Enum):
    """Input controls supported by the generic workflow detail page."""

    TEXT = "text"
    DATE = "date"
    INTEGER = "integer"
    INPUT_FILE = "input_file"
    MULTI_INPUT_FILE = "multi_input_file"
    OUTPUT_FILE = "output_file"
    DIRECTORY = "directory"
    PERCENT = "percent"
    NAME_LIST = "name_list"
    CHOICE = "choice"


@dataclass(frozen=True)
class ParameterDefinition:
    key: str
    label: str
    kind: ParameterKind
    default: Any = ""
    help_text: str = ""
    required: bool = True
    minimum: float | None = None
    maximum: float | None = None
    file_types: tuple[tuple[str, str], ...] = ()
    default_extension: str = ""
    default_factory: Callable[[], Any] | None = field(default=None, repr=False)
    report_settings: tuple[tuple[str, str], ...] = ()
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkflowContext:
    workflow_id: str
    parameters: Mapping[str, Any]
    mode: WorkflowMode | None = None
    cancellation: CancellationToken | None = field(default=None, compare=False, repr=False)
    progress: ProgressReporter = field(default_factory=ProgressReporter, compare=False, repr=False)


@dataclass(frozen=True)
class WorkflowResult:
    success: bool
    message: str
    output_path: Path | None = None
    log_path: Path | None = None
    cancelled: bool = False


WorkflowRunner = Callable[[WorkflowContext], WorkflowResult]


@dataclass(frozen=True)
class WorkflowDefinition:
    workflow_id: str
    name: str
    description: str
    category: str
    runner: WorkflowRunner
    parameters: tuple[ParameterDefinition, ...] = field(default_factory=tuple)
    supported_modes: tuple[WorkflowMode, ...] = field(default_factory=tuple)
    production_warning: str = (
        "This process will create or transmit production output."
    )
    administrator_only: bool = False
    cancellable: bool = False
    primary_role: str = "Unassigned"

    @property
    def default_mode(self) -> WorkflowMode | None:
        """Always prefer TEST when a workflow offers an environment choice."""
        if WorkflowMode.TEST in self.supported_modes:
            return WorkflowMode.TEST
        if self.supported_modes:
            return self.supported_modes[0]
        return None
