"""Searchable, access-filtered workflow landing page."""

from collections import defaultdict
from typing import Callable, Iterable

from PySide6.QtWidgets import QLineEdit, QScrollArea, QWidget, QVBoxLayout, QHBoxLayout

from app.gui.models import WorkflowDefinition
from app.gui.theme import button, card, label


class HomePage(QScrollArea):
    def __init__(
        self, parent, workflows: Iterable[WorkflowDefinition],
        open_workflow: Callable[[WorkflowDefinition], None], *,
        user_first_name: str, profile_description: str | None = None,
        manage_access: Callable[[], None] | None = None,
        access_error: str | None = None,
        calendar_summary: str | None = None,
        open_calendar: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("page")
        self.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(36, 30, 36, 30)
        layout.setSpacing(18)
        layout.addWidget(label("YOUR WORKSPACE", "eyebrow"))
        layout.addWidget(label(f"Welcome {user_first_name}", "title"))
        layout.addWidget(label("Choose a workflow. Review the details. Get back to your day.", "muted"))
        if profile_description:
            layout.addWidget(label(profile_description, "muted"))
        if calendar_summary and open_calendar:
            calendar_row = QHBoxLayout()
            self.calendar_reminder = label(calendar_summary, "status")
            calendar_row.addWidget(self.calendar_reminder, 1)
            calendar_row.addWidget(button("Open Bursar Office Calendar", open_calendar))
            layout.addLayout(calendar_row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search workflows or roles…")
        self.search.setAccessibleName("Search workflows")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.cards = []
        self.categories = []
        groups = defaultdict(list)
        for definition in sorted(workflows, key=lambda item: (item.primary_role.casefold(), item.name.casefold())):
            groups[definition.primary_role].append(definition)
        for role, definitions in groups.items():
            heading = label(role, "workflowRole")
            layout.addWidget(heading)
            group_cards = []
            for definition in definitions:
                frame, content = card()
                row = QHBoxLayout()
                row.addWidget(label(definition.name, "section"), 1)
                launch = button("Review workflow  →", lambda checked=False, item=definition: open_workflow(item), "primary")
                row.addWidget(launch)
                content.addLayout(row)
                content.addWidget(label(definition.description, "muted"))
                layout.addWidget(frame)
                search_text = f"{definition.name} {definition.description} {definition.category} {role}"
                self.cards.append((frame, search_text.casefold()))
                group_cards.append(frame)
            self.categories.append((heading, group_cards))
        self.empty = label(
            access_error or (
                "No workflows are assigned to your account yet. Contact your automation administrator."
                if not self.cards else "No workflows match your search."
            ), "status",
        )
        self.empty.setVisible(not self.cards)
        layout.addWidget(self.empty)
        layout.addStretch()
        self.search.textChanged.connect(self._filter)

    def _filter(self, query: str) -> None:
        query = query.strip().casefold()
        count = 0
        for frame, text in self.cards:
            visible = query in text
            frame.setVisible(visible)
            count += visible
        for heading, frames in self.categories:
            heading.setVisible(any(not frame.isHidden() for frame in frames))
        self.empty.setVisible(count == 0)
