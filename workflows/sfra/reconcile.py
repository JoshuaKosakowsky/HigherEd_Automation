"""Compare the complete Banner TEST extract with the submitted SFRA IDs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from time import monotonic

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame

from banner.trailhead import verify_test_form
from data_processing.shared.cwid_upload import CWID
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview


PAGERS = ".slick-pager:visible"
NEXT_PAGE = 'span.next-grid-page[aria-label="Next Page"]'


def _verify_result(population: preview.Population) -> None:
    frame = population.frame
    verify_test_form(frame, "GLAEXTR")
    if not population.operator.strip():
        raise WorkflowUserError("The TEST extract has no verified operator.")
    preview.verify_result_keys(frame, population.operator)
    if preview.read_count(frame) != population.count:
        raise WorkflowUserError("The TEST extract count changed during verification.")


def _pager_state(frame: Frame) -> tuple[int, int] | None:
    # Banner can show duplicate controls above and below the grid. Both must agree.
    controls = frame.locator(PAGERS).evaluate_all("""pagers => pagers.map(pager => {
        const pages = pager.querySelectorAll('input.ui-input-paging[aria-label="Page"]');
        const sizes = pager.querySelectorAll('select.ui-select-paging');
        return pages.length === 1 && sizes.length === 1 ? [pages[0].value, sizes[0].value] : null;
    })""")
    if len(controls) not in (1, 2) or not controls[0] or controls[0] != controls[-1]:
        return None
    page, size = controls[0]
    if not page.isascii() or not page.isdecimal() or size not in {"10", "20", "30", "40", "50"}:
        return None
    return int(page), int(size)


def _read_page(
    frame: Frame, page: int, size: int, rows: int, previous: tuple[str, ...],
) -> tuple[str, ...]:
    # The active ID is an input. Read only the ID column, never the name cells.
    cells = frame.locator('#grdGlbextr [role="gridcell"]:first-child:visible')
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if _pager_state(frame) == (page, size):
            values = tuple(cells.evaluate_all("""cells => cells.map(cell => {
                const inputs = cell.querySelectorAll('input:not([type=hidden])');
                if (inputs.length > 1) return null;
                return inputs.length ? inputs[0].value : cell.innerText.trim();
            })"""))
            # The pager can advance before SlickGrid replaces the previous rows.
            complete = len(values) == rows and values != previous and all(
                isinstance(value, str) and CWID.fullmatch(value) for value in values
            )
            if complete and _pager_state(frame) == (page, size):
                return values
        frame.page.wait_for_timeout(150)
    raise WorkflowUserError("Could not verify a complete page of TEST extract IDs.")


def _advance(frame: Frame, page: int, size: int) -> None:
    # The disabled class belongs to the parent of the Next Page icon in Banner.
    pagers = frame.locator(PAGERS)
    ready = pagers.evaluate_all("""(pagers, selector) => [1, 2].includes(pagers.length)
        && pagers.every(pager => {
            const next = pager.querySelectorAll(selector);
            return next.length === 1 &&
                !next[0].closest('[disabled], [aria-disabled=true], .disabled, .ui-state-disabled');
        })""", NEXT_PAGE)
    if not ready or _pager_state(frame) != (page, size):
        raise WorkflowUserError("Could not verify Next Page on the TEST extract.")
    # The controls are mirrors. Advance once and require exactly the next page.
    pagers.first.locator(NEXT_PAGE).click(timeout=5_000)


def _read_ids(population: preview.Population) -> Iterator[str]:
    frame = population.frame
    state = _pager_state(frame)
    if not state or state[0] != 1:
        raise WorkflowUserError("Expected the first page of a fresh TEST extract.")
    size = state[1]
    previous = ()
    for page, offset in enumerate(range(0, population.count, size), start=1):
        if offset:
            _verify_result(population)
            _advance(frame, page - 1, size)
            verify_test_form(frame, "GLAEXTR")
            preview.verify_result_keys(frame, population.operator)
        rows = min(size, population.count - offset)
        previous = _read_page(frame, page, size, rows, previous)
        yield from previous


def verify_membership(population: preview.Population, expected: tuple[str, ...]) -> int:
    """Verify every ID regardless of sort order. Never include IDs in diagnostics."""
    if not expected or not all(isinstance(value, str) and CWID.fullmatch(value) for value in expected):
        raise WorkflowUserError("Expected a nonempty TEST file with valid CWIDs.")
    wanted = Counter(expected)
    if len(wanted) != len(expected):
        raise WorkflowUserError("The TEST file contains duplicate CWIDs.")
    if population.count != len(expected):
        raise WorkflowUserError(
            f"GLAEXTR returned {population.count:,} records for {len(expected):,} TEST file rows."
        )
    try:
        _verify_result(population)
        found = Counter(_read_ids(population))
        _verify_result(population)
    except PlaywrightError:
        # Browser errors can contain URLs and fragments of student records.
        raise WorkflowUserError("Could not verify all GLAEXTR records in TEST.") from None
    if found != wanted:
        missing = (wanted - found).total()
        extra = (found - wanted).total()
        raise WorkflowUserError(
            f"TEST membership differs from the file. Missing {missing:,}, unexpected or duplicate {extra:,}."
        )
    return population.count
