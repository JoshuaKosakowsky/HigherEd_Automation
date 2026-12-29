"""Compare SQL totals in exact cents, retaining the original signed differences."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from data_processing.shared.source_exports import ZERO, money, parse_date, text

BOXES = (1, 4, 5, 6)
EXPLAINED = "Explained by carryover"
MATCH = "Match"
REVIEW = "Review"


@dataclass(frozen=True)
class Comparison:
    calculated: Decimal | None
    reported: Decimal | None
    difference: Decimal | None
    status: str


@dataclass(frozen=True)
class Detail:
    box: int
    number: str
    day: date
    term: str
    code: str
    amount: Decimal
    aid: str
    receipt: str
    reason: str


@dataclass(frozen=True)
class Review:
    status: str
    notes: str
    boxes: dict[int, Comparison]
    carryover: Decimal | None
    carry_status: str
    grad: str
    half_time: str
    tax_rows: int
    void: str
    test_mode: str
    details: list[Detail]


def compare(box: int, calculated: Decimal | None, reported: Decimal | None,
            carryover: Decimal | None) -> Comparison:
    if calculated is None or reported is None:
        return Comparison(calculated, reported, None, "Unavailable")
    difference = calculated - reported
    if difference == ZERO:
        status = MATCH
    elif box == 1 and carryover and abs(difference) == abs(carryover):
        status = EXPLAINED
    else:
        status = "Difference"
    return Comparison(calculated, reported, difference, status)


def _amount(value: object) -> Decimal | None:
    return money(value) if text(value) else None


def review_rows(rows: list, *, carry_available: bool) -> Review:
    """One account summary repeated across the detail rows, or one empty detail."""
    row = rows[0]
    notes = []
    if row.matches != 1:
        notes.append("CWID not found" if row.matches == 0 else "Multiple accounts")
    else:
        if not row.ledger_rows:
            notes.append("No TSAAREV activity for year")
        if row.invalid_rows:
            notes.append(f"Check {row.invalid_rows} incomplete TSAAREV row(s)")
        if row.tax_rows != 1:
            notes.append("No TSATAXN record" if not row.tax_rows else "Multiple TSATAXN records")
        elif text(row.void_ind).upper() in {"Y", "1", "TRUE"}:
            notes.append("Void TSATAXN record")

    carryover = None
    if not carry_available:
        carry_status = "View or keys unavailable"
    elif not row.carry_rows:
        carry_status = "No carryover record"
    elif row.carry_rows > 1:
        carry_status = "Multiple carryover records"
        notes.append(carry_status)
    else:
        carryover = _amount(row.unreported)
        carry_status = "Available" if carryover is not None else "Blank carryover"

    details = []
    subtotals = dict.fromkeys(BOXES, ZERO)
    for item in rows:
        if not text(item.box):
            if len(rows) != 1:
                raise ValueError("Unexpected empty detail.")
            continue
        detail = Detail(int(item.box), text(item.tran), parse_date(item.trans_date),
                        text(item.term), text(item.code), money(item.amount),
                        text(item.aid), text(item.receipt), text(item.reason))
        subtotals[detail.box] += detail.amount
        details.append(detail)

    boxes = {}
    for number in BOXES:
        calculated = money(getattr(row, f"calc{number}"))
        if subtotals[number] != calculated:
            raise ValueError("Detail does not reconcile to the SQL total.")
        reported = _amount(getattr(row, f"tax{number}"))
        if not row.ledger_rows or row.invalid_rows or row.matches != 1:
            calculated = None
        if row.tax_rows == 1 and reported is None:
            notes.append(f"Blank TSATAXN Box {number}")
        comparison = compare(number, calculated, reported, carryover)
        boxes[number] = comparison
        if comparison.status == "Difference":
            notes.append(f"Box {number} difference")
    status = REVIEW if notes else boxes[1].status
    if boxes[1].status == EXPLAINED:
        notes.append("Box 1 difference equals carryover in magnitude")
    elif boxes[1].status == "Difference" and carryover is None and row.carry_rows <= 1:
        notes.append(carry_status)
    return Review(status, ". ".join(notes), boxes, carryover, carry_status,
                  text(row.grad), text(row.half_time), int(row.tax_rows),
                  text(row.void_ind), text(row.test_mode), details)
