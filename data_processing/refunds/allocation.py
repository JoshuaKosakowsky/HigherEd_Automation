from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import re
from typing import Any, Iterable

import pandas as pd

from .terms import RefundParameters, derive_target_term, fiscal_year_start
from shared.cancellation import CancellationToken
from shared.progress import ProgressReporter


CENT = Decimal("0.01")
ZERO = Decimal("0.00")
CLEARING_INSURANCE_PER_PAYMENT = Decimal("35.00")
STUDENT_CHECK_MINIMUM = Decimal("25.00")
UNKNOWN_TRANSACTION_NUMBER = 2**63 - 1
PRIORITY_PATTERN = re.compile(r"^[0-9]{1,3}$")
ORIGINAL_PAYMENT_CODES = {"ACHK", "CRDS", "CRED", "CRVC", "CRAM", "CRMC"}
CARD_PAYMENT_CODES = ("CRAM", "CRDS", "CRMC", "CRVC")
THIRD_PARTY_PAYMENT_CODES = {"C529", "Z0LE", "TPPY"}
POSTED_STUDENT_REFUND_CODES = {"ARFD", "RFND"}
STUDENT_REFUND_ACTIVITY_CODES = POSTED_STUDENT_REFUND_CODES | {"RFDV"}
STUDENT_ADDRESS_COLUMNS = (
    "student_address_type", "student_address_line1", "student_address_line2",
    "student_address_line3", "student_address_city", "student_address_state",
    "student_address_zip", "student_address_nation",
)

TRANSACTION_COLUMNS = {
    "pidm",
    "term_code",
    "aidy_code",
    "tran_number",
    "detail_code",
    "amount",
    "stored_balance",
    "effective_date",
    "activity_date",
    "feed_date",
    "detail_desc",
    "type_ind",
    "priority",
    "category_code",
    "title_iv_ind",
    "non_allowable_charge_ind",
}

CONTEXT_COLUMNS = {
    *STUDENT_ADDRESS_COLUMNS,
    "student_address_review",
    "pidm",
    "cwid",
    "last_name",
    "first_name",
    "deceased_ind",
    "deceased_date",
    "confidential_ind",
    "account_control_row_count",
    "refund_hold_count",
    "raw_delinquency_code",
    "raw_refund_account_ind",
    "account_control_activity_date",
    "active_ed_row_count",
    "ed_activity_date",
    "plus_auth_row_ind",
    "plus_auth_aidy_code",
    "plus_to_student",
    "plus_auth_activity_date",
    "sponsor_names",
    "sponsor_ids",
    "contract_numbers",
    "sponsor_attachment_term",
}

REPORT_COLUMNS = [
    "cwid",
    "last_name",
    "first_name",
    "full_account_balance",
    "total_refund_amount",
    "title_iv_balance_due_note",
    "proposed_student_delivery",
    "student_refund_amount",
    "proposed_parent_delivery",
    "parent_refund_amount",
    "student_refund_available_amount",
    "parent_refund_available_amount",
    "student_clearing_reserve_amount",
    "parent_clearing_reserve_amount",
    "clearing_payment_amount",
    "clearing_insurance_amount",
    "clearing_payment_count",
    "clearing_next_eligible_date",
    "clearing_final_eligible_date",
    *STUDENT_ADDRESS_COLUMNS,
    "student_check_address_flag",
    "balance_sources",
    "latest_dc_source",
    "plus_to_student_status",
    "parent_plus_target_term",
    "refund_split_status",
    "third_party_review_required_ind",
    "third_party_match_source",
    "refund_hold_ind",
    "raw_delinquency_code",
    "active_ed_ind",
    "raw_refund_account_ind",
    "refund_account_selected_ind",
    "fdpl_row_count",
    "target_term_fdpl_amount",
    "fdpl_aidy_code",
    "fdpl_priority_tie_rule",
    "unused_fdpl_amount",
    "unused_non_fdpl_amount",
    "total_unused_payment_amount",
    "unpaid_charge_amount",
    "allocation_review_required_ind",
    "previous_term_balance_before_current_payments",
    "prior_terms_balance_before_current_payments",
    "title_iv_applied_to_older_fiscal_years",
    "unrestricted_applied_to_older_terms",
    "original_payment_row_count",
    "original_payment_total",
    "original_payment_detail",
    "deceased_ind",
    "deceased_date",
    "confidential_ind",
    "plus_auth_row_count",
    "plus_auth_raw_values",
    "negative_source_count",
    "ambiguous_source_pool_count",
    "review_status",
    "review_reasons",
    "last_ar_activity_date",
    "account_control_activity_date",
    "ed_activity_date",
    "plus_auth_activity_date",
    "sponsor_names",
    "sponsor_ids",
    "contract_numbers",
    "third_party_current_term",
    "current_term_tppy_total",
    "current_term_z0le_total",
    "z0le_activity_last_7_days",
]


def _is_missing(value: object) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    return False


def _text(value: object, *, upper: bool = False) -> str | None:
    if _is_missing(value):
        return None
    result = str(value).strip()
    if not result:
        return None
    return result.upper() if upper else result


def _integer(value: object, default: int = 0) -> int:
    if _is_missing(value):
        return default
    return int(value)


def _decimal(value: object, *, missing_as_zero: bool = True) -> Decimal | None:
    if _is_missing(value):
        return ZERO if missing_as_zero else None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"Invalid financial amount: {value!r}") from error


def _money(value: Decimal | int | str) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _date(value: object) -> date | None:
    if _is_missing(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        parsed = pd.to_datetime(text, errors="coerce")
        return None if pd.isna(parsed) else parsed.date()


def _datetime(value: object) -> datetime | None:
    if _is_missing(value):
        return None
    if isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text[:19])
    except ValueError:
        parsed = pd.to_datetime(text, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.to_pydatetime().replace(tzinfo=None)


def _max_datetime(values: Iterable[object]) -> datetime | None:
    timestamps = [
        parsed for value in values if (parsed := _datetime(value)) is not None
    ]
    return max(timestamps) if timestamps else None


def _priority(value: object) -> str | None:
    text = _text(value)
    if text is None or not PRIORITY_PATTERN.fullmatch(text):
        return None
    return text.zfill(3)


def _effective_priority(priority: str | None) -> tuple[str | None, int | None]:
    # Refund reconstruction treats 800/000 alike, including sponsor and COF
    # payments. Funding eligibility is checked separately for each charge.
    if priority in {"800", "000"}:
        return "000", 1
    if priority is None:
        return None, None
    return priority, int(priority) * 10 + 1


def _priority_matches(charge_priority: str | None, payment_priority: str | None) -> bool:
    if charge_priority is None or payment_priority is None:
        return False
    return all(payment == "0" or payment == charge for charge, payment in zip(charge_priority, payment_priority))


def _sort_number(value: object) -> int:
    return _integer(value, UNKNOWN_TRANSACTION_NUMBER)


def _normalize_columns(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result.columns = [
        re.sub(r"[^a-z0-9]+", "_", str(column).strip().lower()).strip("_")
        for column in result.columns
    ]
    return result


def _validate_columns(frame: pd.DataFrame, required: set[str], label: str) -> None:
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(
            f"{label} extract is missing columns (rerun the current refund export SQL): "
            f"{', '.join(missing)}"
        )


def _normalize_transaction(row: dict[str, Any], source_id: int) -> dict[str, Any]:
    term = _text(row["term_code"]) or ""
    raw_amount = _decimal(row["amount"]) or ZERO
    type_ind = _text(row["type_ind"], upper=True)
    accounting_amount = (
        -raw_amount if type_ind == "P" else raw_amount if type_ind == "C" else None
    )
    priority = _priority(row["priority"])
    return {
        "source_id": source_id,
        "pidm": _integer(row["pidm"]),
        "term_code": term,
        "term_sort": int(term) if fiscal_year_start(term) is not None else None,
        "fiscal_year_start": fiscal_year_start(term),
        "aidy_code": _text(row["aidy_code"]),
        "tran_number": _sort_number(row["tran_number"]),
        "detail_code": _text(row["detail_code"], upper=True) or "",
        "raw_amount": raw_amount,
        "amount_missing": _is_missing(row["amount"]),
        "stored_balance": _decimal(row["stored_balance"], missing_as_zero=False),
        "effective_date": _date(row["effective_date"]),
        "activity_date": _datetime(row["activity_date"]),
        "feed_date": _date(row["feed_date"]),
        "detail_desc": _text(row["detail_desc"]) or "[Description unavailable]",
        "type_ind": type_ind,
        "priority_code": priority,
        "category_code": _text(row["category_code"], upper=True) or "",
        "is_title_iv": _text(row["title_iv_ind"], upper=True) == "Y",
        "non_allowable_charge_ind": _text(row["non_allowable_charge_ind"], upper=True),
        "accounting_amount": accounting_amount,
    }


def _payment_sources(transactions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    rows = [row for row in transactions if row["type_ind"] == "P" and row["term_sort"] is not None]
    grouped: dict[tuple[object, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(row["term_code"], row["aidy_code"], row["detail_code"])].append(row)

    sources: list[dict[str, Any]] = []
    negative_groups = 0
    for group in grouped.values():
        group_net = sum((row["raw_amount"] for row in group), ZERO)
        if group_net < 0:
            negative_groups += 1
        prior_positive = ZERO
        for row in sorted(group, key=lambda item: item["tran_number"]):
            if row["raw_amount"] <= 0:
                continue
            amount = _money(min(row["raw_amount"], max(group_net - prior_positive, ZERO)))
            prior_positive += row["raw_amount"]
            if amount <= 0:
                continue
            effective, priority_sort = _effective_priority(row["priority_code"])
            if row["is_title_iv"]:
                fund_type = "TITLE_IV"
            elif row["category_code"].startswith("FA"):
                fund_type = "NON_TITLE_IV_FA"
            elif row["category_code"] == "CSH":
                fund_type = "CASH"
            else:
                fund_type = "OTHER_UNRESTRICTED"
            sources.append({
                **row,
                "source_amount": amount,
                "stored_unused_amount": _money(max(-(row["stored_balance"] or ZERO), ZERO)),
                "effective_priority_code": effective,
                "payment_priority_sort": priority_sort,
                "fund_type": fund_type,
            })
    return sources, negative_groups


def _charge_sources(
    transactions: list[dict[str, Any]],
    target_term_sort: int,
) -> tuple[list[dict[str, Any]], int]:
    """Build term-and-priority charge pools through the target term.

    Charge credits/reversals net only within their term, priority and eligibility.
    Keeping every term separate is required because cross-term payment rules are
    applied later, from the oldest outstanding term forward.
    """
    rows = [
        row for row in transactions
        if row["type_ind"] == "C"
        and row["detail_code"] not in STUDENT_REFUND_ACTIVITY_CODES
        and row["term_sort"] is not None
        and row["term_sort"] <= target_term_sort
    ]
    grouped: dict[tuple[object, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(row["term_code"], row["priority_code"], row["non_allowable_charge_ind"])].append(row)

    charges: list[dict[str, Any]] = []
    negative_groups = 0
    for (term_code, priority, non_allowable), group in grouped.items():
        group_net = sum((row["raw_amount"] for row in group), ZERO)
        if group_net < 0:
            negative_groups += 1
        prior_positive = ZERO
        surviving: list[tuple[dict[str, Any], Decimal]] = []
        for row in sorted(group, key=lambda item: item["tran_number"]):
            if row["raw_amount"] <= 0:
                continue
            amount = _money(min(row["raw_amount"], max(group_net - prior_positive, ZERO)))
            prior_positive += row["raw_amount"]
            if amount > 0:
                surviving.append((row, amount))
        if not surviving:
            continue
        first = surviving[0][0]
        charges.append({
            "term_code": term_code,
            "term_sort": first["term_sort"],
            "fiscal_year_start": first["fiscal_year_start"],
            "tran_number": min(row["tran_number"] for row, _ in surviving),
            "detail_code": f"PRIORITY_{priority or 'INVALID'}",
            "detail_desc": "Aggregated charges at the same term and priority",
            "priority_code": priority,
            "non_allowable_charge_ind": non_allowable,
            "charge_amount": _money(sum((amount for _, amount in surviving), ZERO)),
        })
    return charges, negative_groups


@dataclass(frozen=True)
class PostedStudentRefunds:
    refunds: list[dict[str, Any]]
    negative_group_count: int
    void_review_count: int


def _posted_student_refunds(
    transactions: list[dict[str, Any]],
    history: list[dict[str, Any]],
) -> PostedStudentRefunds:
    """Recognize issued student refunds without reopening settled disbursements.

    Keep the full allocation history and its priority/FY restrictions. A settled
    refund may reconcile against today's sources when it was funded at posting
    or belongs to a cumulatively settled transaction prefix. Otherwise only
    earlier remaining payments may explain it, as before.
    """
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in transactions:
        if row["type_ind"] == "C" and row["detail_code"] in POSTED_STUDENT_REFUND_CODES:
            grouped[(row["term_code"], row["detail_code"])].append(row)

    refunds: list[dict[str, Any]] = []
    negative_groups = 0
    for group in grouped.values():
        group_net = sum((row["raw_amount"] for row in group), ZERO)
        if group_net < ZERO:
            negative_groups += 1
        prior_positive = ZERO
        for row in sorted(group, key=lambda item: item["tran_number"]):
            if row["raw_amount"] <= ZERO:
                continue
            amount = _money(min(row["raw_amount"], max(group_net - prior_positive, ZERO)))
            prior_positive += row["raw_amount"]
            if amount > ZERO:
                refunds.append({**row, "refund_amount": amount})
    # RFDV has no original-refund link in the extract. Cancel only a unique,
    # same-term, equal-amount, settled pair in the correct transaction order.
    # Partial, repeated/ambiguous, parent, and unpaired voids require review.
    voids = [row for row in transactions
             if row["type_ind"] == "C" and row["detail_code"] == "RFDV"
             and row["raw_amount"] != ZERO]
    candidates: dict[int, list[int]] = defaultdict(list)
    refund_matches: dict[int, int] = defaultdict(int)
    settled_pairs: set[tuple[int, int]] = set()
    for void in voids:
        parent_candidate = any(
            row["type_ind"] == "C" and row["detail_code"] == "RFDP"
            and row["term_code"] == void["term_code"]
            and row["tran_number"] < void["tran_number"]
            and row["raw_amount"] > ZERO and row["raw_amount"] == -void["raw_amount"]
            for row in transactions
        )
        for refund in refunds:
            if (void["raw_amount"] < ZERO
                    and refund["term_code"] == void["term_code"]
                    and refund["tran_number"] < void["tran_number"]
                    and refund["refund_amount"] == -void["raw_amount"]):
                candidates[void["source_id"]].append(refund["source_id"])
                refund_matches[refund["source_id"]] += 1
                if (void["stored_balance"] == ZERO and refund["stored_balance"] == ZERO
                        and not parent_candidate):
                    settled_pairs.add((void["source_id"], refund["source_id"]))
    cancelled = {
        matches[0] for void_id, matches in candidates.items()
        if len(matches) == 1 and refund_matches[matches[0]] == 1
        and (void_id, matches[0]) in settled_pairs
    }
    refunds = [row for row in refunds if row["source_id"] not in cancelled]
    balance = ZERO
    amounts_known = True
    prefix_settled = True
    settled_through = -1
    credit_before: dict[int, Decimal] = {}
    for row in sorted(history, key=lambda item: item["tran_number"]) if refunds else []:
        if amounts_known:
            credit_before[row["source_id"]] = max(-balance, ZERO)
        amounts_known = amounts_known and not row["amount_missing"]
        balance += row["accounting_amount"] or ZERO
        prefix_settled = prefix_settled and amounts_known and row["stored_balance"] == ZERO
        if prefix_settled and _money(balance) == ZERO:
            settled_through = row["tran_number"]
    for refund in refunds:
        refund["settled_history"] = refund["stored_balance"] == ZERO and (
            refund["tran_number"] <= settled_through
            or credit_before.get(refund["source_id"], ZERO) >= refund["refund_amount"]
        )
    refunds.sort(key=lambda row: row["tran_number"])
    return PostedStudentRefunds(refunds, negative_groups, len(voids) - len(cancelled))


def _payment_sort_key(source: dict[str, Any]) -> tuple[object, ...]:
    priority = source["payment_priority_sort"]
    # A later term's high-priority scholarship must not displace earlier aid.
    # Priority bands and transaction-number ties still apply within each term.
    return (
        source["term_sort"],
        -(priority if priority is not None else -1),
        source["tran_number"],
        source["detail_code"],
    )


def _charge_sort_key(charge: dict[str, Any]) -> tuple[object, ...]:
    return (charge["term_sort"], -(int(charge["priority_code"]) if charge["priority_code"] else -1), charge["tran_number"], charge["detail_code"])


def _open_allocation_window(
    transactions: list[dict[str, Any]],
    target_term_sort: int,
) -> tuple[list[dict[str, Any]], int | None]:
    """Exclude the most recent cumulatively settled historical prefix.

    A zero cumulative raw balance alone does not prove settlement: restricted
    payments can leave offsetting unpaid charges. Require every stored balance
    in the prefix to be known and zero as supporting evidence of settlement.
    Replaying that closed history under today's priorities can resurrect loans
    that were consumed or refunded years ago. Activity after the last zero
    boundary remains fully term-specific and is allocated oldest term first.
    """
    balances_by_term: dict[int, Decimal] = defaultdict(lambda: ZERO)
    unresolved_terms: set[int] = set()
    for row in transactions:
        term_sort = row["term_sort"]
        if term_sort is not None and term_sort <= target_term_sort:
            balances_by_term[term_sort] += row["accounting_amount"] or ZERO
            if row["stored_balance"] != ZERO or row["amount_missing"]:
                unresolved_terms.add(term_sort)

    cumulative = ZERO
    settled_through: int | None = None
    unresolved_prefix = False
    for term_sort in sorted(balances_by_term):
        cumulative = _money(cumulative + balances_by_term[term_sort])
        unresolved_prefix = unresolved_prefix or term_sort in unresolved_terms
        if term_sort < target_term_sort and cumulative == ZERO and not unresolved_prefix:
            settled_through = term_sort

    if settled_through is None:
        return transactions, None
    return (
        [row for row in transactions if row["term_sort"] > settled_through],
        settled_through,
    )


def _apply_pairs(
    charges: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    *,
    title_iv_cap: Decimal | None = None,
) -> tuple[dict[int, Decimal], list[Decimal], list[dict[str, Any]]]:
    """Apply ordered payments to ordered term/priority charge pools."""
    payment_remaining = {source["source_id"]: source["allocation_amount"] for source in sources}
    charge_remaining = [charge["charge_amount"] for charge in charges]
    transfers: list[dict[str, Any]] = []
    given_by_fy: dict[int, Decimal] = defaultdict(lambda: ZERO)
    received_by_fy: dict[int, Decimal] = defaultdict(lambda: ZERO)

    for charge_index, charge in enumerate(charges):
        for source in sources:
            if charge_remaining[charge_index] <= 0:
                break
            if not _priority_matches(charge["priority_code"], source["effective_priority_code"]):
                continue
            # Unknown charge flags fail closed for Title IV. Neither an
            # artificial wildcard nor a student authorization overrides Y.
            if source["is_title_iv"] and charge["non_allowable_charge_ind"] != "N":
                continue
            available_charge = charge_remaining[charge_index]
            available_payment = payment_remaining[source["source_id"]]
            if available_payment <= 0:
                continue
            cap_available = available_payment
            cross_fy_title_iv = (
                title_iv_cap is not None
                and source["is_title_iv"]
                and source["fiscal_year_start"] != charge["fiscal_year_start"]
            )
            if cross_fy_title_iv:
                cap_available = max(
                    min(
                        title_iv_cap - given_by_fy[source["fiscal_year_start"]],
                        title_iv_cap - received_by_fy[charge["fiscal_year_start"]],
                    ),
                    ZERO,
                )
            applied = _money(min(available_charge, available_payment, cap_available))
            if applied <= 0:
                continue
            charge_remaining[charge_index] -= applied
            payment_remaining[source["source_id"]] -= applied
            if cross_fy_title_iv:
                given_by_fy[source["fiscal_year_start"]] += applied
                received_by_fy[charge["fiscal_year_start"]] += applied
            transfers.append({"amount": applied, "charge": charge, "source": source})
    return payment_remaining, charge_remaining, transfers


def _apply_posted_student_refunds(
    refunds: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    payment_remaining: dict[int, Decimal],
) -> tuple[Decimal, Decimal]:
    """Deduct issued refunds from the current policy reconstruction once.

    Normal charges have already been handled oldest-term first. ARFD/RFND then
    bypass priority matching because they document money already returned. A
    settled refund with historical funding/settlement evidence may use current
    sources after later charges displaced its original funding. Unproved refunds
    retain the earlier-payment restriction; deficits still block recipient splits.
    """
    applied_total = ZERO
    unmatched_total = ZERO
    for refund in refunds:
        refund_remaining = refund["refund_amount"]
        for source in sources:
            if refund_remaining <= ZERO:
                break
            if (source["tran_number"] >= refund["tran_number"]
                    and not refund["settled_history"]):
                continue
            available = payment_remaining[source["source_id"]]
            if available <= ZERO:
                continue
            applied = _money(min(refund_remaining, available))
            payment_remaining[source["source_id"]] -= applied
            refund_remaining -= applied
            applied_total += applied
        unmatched_total += refund_remaining
    return _money(applied_total), _money(unmatched_total)


def _context_for_account(context_rows: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if context_rows:
        first = context_rows[0]
    else:
        first = {}
    account = {
        **{column: _text(first.get(column)) for column in STUDENT_ADDRESS_COLUMNS},
        "student_address_review": _text(first.get("student_address_review")),
        "cwid": _text(first.get("cwid")),
        "last_name": _text(first.get("last_name")),
        "first_name": _text(first.get("first_name")),
        "deceased_ind": _text(first.get("deceased_ind")),
        "deceased_date": _date(first.get("deceased_date")),
        "confidential_ind": _text(first.get("confidential_ind")),
        "account_control_row_count": _integer(first.get("account_control_row_count")),
        "refund_hold_count": _integer(first.get("refund_hold_count")),
        "raw_delinquency_code": _text(first.get("raw_delinquency_code")),
        "raw_refund_account_ind": _text(first.get("raw_refund_account_ind")),
        "account_control_activity_date": _datetime(first.get("account_control_activity_date")),
        "active_ed_row_count": _integer(first.get("active_ed_row_count")),
        "ed_activity_date": _datetime(first.get("ed_activity_date")),
    }
    # Address selection is performed once in the shared SQL before authorizations
    # are joined. Differing copies in a downloaded context cannot be chosen safely.
    addresses = {
        tuple(_text(row.get(column)) for column in (*STUDENT_ADDRESS_COLUMNS, "student_address_review"))
        for row in context_rows
    }
    if len(addresses) > 1 or not account["student_address_type"]:
        account.update({column: None for column in STUDENT_ADDRESS_COLUMNS})
        account["student_address_review"] = "Withhold check refund"
    elif account["student_address_review"] not in {None, "UPDATE WORKDAY", "Withhold check refund"}:
        account["student_address_review"] = "Withhold check refund"
    authorization_rows = [
        row for row in context_rows
        if _integer(row.get("plus_auth_row_ind")) == 1
    ]
    return account, authorization_rows


def _format_money(value: Decimal) -> str:
    return f"{value:.2f}"


def _join_reasons(values: Iterable[str | None]) -> str | None:
    selected = [value for value in values if value]
    return "; ".join(selected) if selected else None


def _mines_park_review(transactions: list[dict[str, Any]], parameters: RefundParameters) -> bool:
    """Review surviving HOMP charges, including recently billed older terms.

    Net reversals by term/detail, reducing newest charges first just as payment
    reversals do. Use the surviving charge's date, not a recent reversal's date.
    Inspect full history because a paid housing charge can still require review.
    """
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in transactions:
        if row["type_ind"] == "C" and row["detail_code"] == "HOMP":
            grouped[row["term_code"]].append(row)
    for term, rows in grouped.items():
        remaining = sum((row["raw_amount"] for row in rows), ZERO)
        for row in sorted(rows, key=lambda item: item["tran_number"]):
            if remaining <= ZERO:
                break
            if row["raw_amount"] <= ZERO:
                continue
            remaining -= min(row["raw_amount"], remaining)
            effective = row["effective_date"]
            if term == parameters.target_term or (
                effective is not None
                and 0 <= (parameters.run_date - effective).days <= 32
            ):
                return True
    return False


def _account_term_balances(transactions: list[dict[str, Any]]) -> dict[str, Decimal | None]:
    """Net full-history charges minus payments by term; unknown amounts stay unknown."""
    balances: dict[str, Decimal] = defaultdict(lambda: ZERO)
    unknown_terms: set[str] = set()
    for row in transactions:
        if row["accounting_amount"] is None or row["amount_missing"]:
            unknown_terms.add(row["term_code"])
        else:
            balances[row["term_code"]] += row["accounting_amount"]
    return {
        term: None if term in unknown_terms else _money(balances[term])
        for term in balances.keys() | unknown_terms
    }


def _tppy_credit_term_review(
    transactions: list[dict[str, Any]], term_balances: dict[str, Decimal | None],
) -> bool:
    """Any TPPY history requires review for a same-term credit or unknown balance.

    A reversal does not remove the need to review sponsor ownership. Use full
    history, not allocation remnants or the selected term's payment sources.
    """
    tppy_terms = {row["term_code"] for row in transactions if row["detail_code"] == "TPPY"}
    return any(term_balances[term] is None or term_balances[term] < ZERO for term in tppy_terms)


def _third_party_details(
    transactions: list[dict[str, Any]], context_rows: list[dict[str, Any]],
    parameters: RefundParameters,
) -> dict[str, object]:
    current_term = derive_target_term(parameters.run_date)
    current_rows = [row for row in transactions if row["term_code"] == current_term]
    first = context_rows[0] if context_rows else {}
    totals: dict[str, Decimal | None] = {}
    for code in ("TPPY", "Z0LE"):
        rows = [row for row in current_rows if row["detail_code"] == code]
        totals[code] = None if any(row["amount_missing"] for row in rows) else _money(
            sum((row["raw_amount"] for row in rows), ZERO))
    return {
        **{column: _text(first.get(column)) for column in
           ("sponsor_names", "sponsor_ids", "contract_numbers")},
        "third_party_current_term": current_term,
        "current_term_tppy_total": totals["TPPY"],
        "current_term_z0le_total": totals["Z0LE"],
        "z0le_activity_last_7_days": "Y" if any(
            row["detail_code"] == "Z0LE" and row["feed_date"] is not None
            and 0 <= (parameters.run_date - row["feed_date"]).days <= 6
            for row in transactions
        ) else "N",
    }


def _recent_tppy_review(
    transactions: list[dict[str, Any]], parameters: RefundParameters
) -> bool:
    """Review surviving TPPY payments in the target term or past 32 days.

    Inspect full history so an applied TPPY payment still triggers review. Net
    reversals within the same payment-source group and use the surviving positive
    payment's effective date rather than the reversal date.
    """
    grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
    for row in transactions:
        if row["type_ind"] == "P" and row["detail_code"] == "TPPY":
            grouped[(row["term_code"], row["aidy_code"])].append(row)
    for (term, _aid_year), rows in grouped.items():
        group_net = sum((row["raw_amount"] for row in rows), ZERO)
        prior_positive = ZERO
        for row in sorted(rows, key=lambda item: item["tran_number"]):
            if row["raw_amount"] <= ZERO:
                continue
            surviving = min(row["raw_amount"], max(group_net - prior_positive, ZERO))
            prior_positive += row["raw_amount"]
            if surviving <= ZERO:
                continue
            effective = row["effective_date"]
            if term == parameters.target_term or (
                effective is not None
                and 0 <= (parameters.run_date - effective).days <= 32
            ):
                return True
    return False


def _clearing_payments(transactions: list[dict[str, Any]], run_date: date) -> dict[str, Any]:
    """Reserve surviving payments even when applied or in settled history."""
    sources, _ = _payment_sources(transactions)
    pending = [
        source for source in sources
        if source["detail_code"] in {"CHCK", "ACHK"}
        and (source["effective_date"] is None
             or run_date < source["effective_date"] + timedelta(days=16))
    ]
    dates = [source["effective_date"] + timedelta(days=16) for source in pending
             if source["effective_date"] is not None and source["effective_date"] <= run_date]
    return {
        "principal": _money(sum((source["source_amount"] for source in pending), ZERO)),
        "count": len(pending),
        "date_review_count": sum(source["effective_date"] is None or source["effective_date"] > run_date
                                 for source in pending),
        "next_date": min(dates) if dates else None,
        "final_date": max(dates) if dates else None,
    }


def _student_delivery(
    student_amount: Decimal | None,
    sources: list[dict[str, Any]],
    *,
    run_date: date,
    refund_hold: bool,
    third_party: bool,
    active_ed: bool,
) -> tuple[str, dict[str, Any]]:
    amounts = {
        "ach_eligible": ZERO,
        "ach_wait": ZERO,
        "ach_old": ZERO,
        "ach_date_review": ZERO,
        "check_wait": ZERO,
        "check_date_review": ZERO,
        **{code: ZERO for code in CARD_PAYMENT_CODES},
    }
    next_eligible: list[date] = []
    check_next_eligible: list[date] = []
    for source in sources:
        amount = source["source_credit_amount"]
        if source["detail_code"] in CARD_PAYMENT_CODES:
            amounts[source["detail_code"]] += amount
        if source["detail_code"] == "CHCK":
            effective = source["effective_date"]
            if effective is None or effective > run_date:
                amounts["check_date_review"] += amount
            elif run_date < effective + timedelta(days=16):
                amounts["check_wait"] += amount
                check_next_eligible.append(effective + timedelta(days=16))
        if source["detail_code"] != "ACHK":
            continue
        effective = source["effective_date"]
        if effective is None or effective > run_date:
            amounts["ach_date_review"] += amount
        elif run_date < effective + timedelta(days=16):
            amounts["ach_wait"] += amount
            next_eligible.append(effective + timedelta(days=16))
        elif (run_date - effective).days <= 180:
            amounts["ach_eligible"] += amount
        else:
            amounts["ach_old"] += amount

    student = student_amount or ZERO
    # Pending ACH is already included in the account-level reserve. Retain
    # cleared original-method portions up to the amount available now; ordinary
    # student funds absorb the reserve before eligible ACH/card portions do.
    remaining = student
    available = {}
    for key in ("ach_eligible", *CARD_PAYMENT_CODES, "ach_old", "ach_date_review"):
        available[key] = min(amounts[key], remaining)
        remaining -= available[key]
    standard = _money(remaining)
    components: list[tuple[str, Decimal]] = [
        ("AFRD (Transact)", available["ach_eligible"]),
        *((f"{code} (Transact)", available[code]) for code in CARD_PAYMENT_CODES),
        ("AFRD (Transact) - May Be Too Old", available["ach_old"]),
        ("ACHK Date Review", available["ach_date_review"]),
        ("ARFD (System)" if active_ed else "RFND (CHECK)", standard),
    ]
    active_components = [(label, _money(amount)) for label, amount in components if amount > 0]

    if student <= 0:
        delivery = "NONE"
    elif refund_hold:
        delivery = "Refund Hold - Student"
    elif third_party:
        delivery = "THIRD_PARTY_REVIEW"
    elif len(active_components) == 1:
        label, _ = active_components[0]
        delivery = label
    else:
        delivery = "; ".join(f"{label} {_format_money(amount)}" for label, amount in active_components)

    return delivery, {
        **amounts,
        "next_eligible": min(next_eligible) if next_eligible else None,
        # CHCK remains one normal-delivery amount, so wait until every surviving
        # CHCK source represented by that amount has cleared.
        "check_next_eligible": max(check_next_eligible) if check_next_eligible else None,
        "standard": standard,
        "check_below_minimum": not active_ed and ZERO < standard < STUDENT_CHECK_MINIMUM,
    }


def _allocate_account(
    transactions: list[dict[str, Any]],
    context_rows: list[dict[str, Any]],
    parameters: RefundParameters,
    legacy_third_party_cwids: set[str],
) -> dict[str, Any] | None:
    target_sort = int(parameters.target_term)
    previous_sort = int(parameters.previous_term)
    account, authorization_rows = _context_for_account(context_rows)

    if any(row["type_ind"] not in {"C", "P"} for row in transactions):
        return None

    full_balance = _money(sum((row["accounting_amount"] or ZERO for row in transactions), ZERO))
    invalid_priority_count = sum(
        row["raw_amount"] != 0
        and row["priority_code"] is None
        and row["detail_code"] not in STUDENT_REFUND_ACTIVITY_CODES
        for row in transactions
    )
    missing_amount_count = sum(row["amount_missing"] for row in transactions)
    # Respect completed applications across the whole account, including the
    # current term. Offsetting nonzero row balances do not prove settlement.
    if (full_balance == ZERO and not missing_amount_count
            and all(row["stored_balance"] == ZERO for row in transactions)):
        return None
    negative_source_count = sum(row["raw_amount"] < 0 for row in transactions)
    invalid_term_count = sum(row["raw_amount"] != 0 and row["term_sort"] is None for row in transactions)
    future_term_count = sum(
        row["raw_amount"] != 0 and row["term_sort"] is not None and row["term_sort"] > target_sort
        for row in transactions
    )
    term_balances = _account_term_balances(transactions)
    future_term_credit = any(
        balance is not None and balance < ZERO
        and fiscal_year_start(term) is not None and int(term) > target_sort
        for term, balance in term_balances.items()
    )
    invalid_charge_flag_count = sum(
        row["type_ind"] == "C" and row["raw_amount"] != 0
        and row["detail_code"] not in STUDENT_REFUND_ACTIVITY_CODES
        and row["non_allowable_charge_ind"] not in {"Y", "N"}
        for row in transactions
    )
    missing_balance_count = sum(row["stored_balance"] is None for row in transactions)

    eligible_transactions = [
        row for row in transactions
        if row["term_sort"] is not None and row["term_sort"] <= target_sort
    ]
    allocation_transactions, _settled_through = _open_allocation_window(
        eligible_transactions,
        target_sort,
    )
    payment_sources, negative_payment_groups = _payment_sources(allocation_transactions)
    clearing = _clearing_payments(eligible_transactions, parameters.run_date)

    charges, negative_charge_groups = _charge_sources(
        allocation_transactions,
        target_sort,
    )
    posted = _posted_student_refunds(
        allocation_transactions, eligible_transactions
    )

    # Preserve every payment source and every term/priority charge pool. Charges
    # are handled oldest-term first; payment eligibility and ordering are then
    # evaluated for the actual charge instead of against a synthetic FY balance.
    staged_sources: list[dict[str, Any]] = [
        {**source, "allocation_amount": _money(source["source_amount"])}
        for source in payment_sources
        if source["source_amount"] > 0
    ]
    staged_sources.sort(key=_payment_sort_key)
    staged_charges = sorted(charges, key=_charge_sort_key)

    cap = _money(parameters.title_iv_cross_fy_cap)
    payment_remaining, charge_remaining, transfers = _apply_pairs(
        staged_charges,
        staged_sources,
        title_iv_cap=cap,
    )
    posted_refund_applied, unmatched_posted_refunds = _apply_posted_student_refunds(
        posted.refunds,
        staged_sources,
        payment_remaining,
    )

    selected_sources = []
    for sequence, source in enumerate(staged_sources, start=1):
        remaining = _money(payment_remaining[source["source_id"]])
        source["payment_sequence"] = sequence
        if remaining > 0:
            selected_sources.append({**source, "source_credit_amount": remaining})
    ordinary_unpaid_charges = _money(sum(charge_remaining, ZERO))
    unpaid_charges = _money(ordinary_unpaid_charges + unmatched_posted_refunds)
    policy_unused_total = _money(sum((source["source_credit_amount"] for source in selected_sources), ZERO))
    unused_fdpl = _money(sum((source["source_credit_amount"] for source in selected_sources if source["detail_code"] == "FDPL"), ZERO))
    unused_non_fdpl = policy_unused_total - unused_fdpl
    account_credit = _money(max(-full_balance, ZERO))
    non_allowable_balance = _money(sum((
        remaining for charge, remaining in zip(staged_charges, charge_remaining)
        if charge["non_allowable_charge_ind"] == "Y"
    ), ZERO))
    unused_title_iv = _money(sum((
        source["source_credit_amount"] for source in selected_sources if source["is_title_iv"]
    ), ZERO))
    # Only confirmed non-allowable charges may coexist with this extra refund.
    # Other unpaid charges/cap mismatches retain the existing reconciliation gate.
    title_iv_exception = (
        min(unused_title_iv, non_allowable_balance)
        if unpaid_charges == non_allowable_balance and not invalid_charge_flag_count
        else ZERO
    )
    refund_amount = _money(account_credit + title_iv_exception)
    if refund_amount <= ZERO:
        return None
    policy_credit_mismatch = policy_unused_total != refund_amount
    # Policy allocation determines the source even when Banner applied aid
    # differently. Missing aid balances still require source-data review.
    missing_aid_balance = any(
        source["fund_type"] in {"TITLE_IV", "NON_TITLE_IV_FA"}
        and source["stored_balance"] is None
        for source in selected_sources
    )

    eligible_balance = _money(sum((row["accounting_amount"] or ZERO for row in allocation_transactions), ZERO))
    reconstructed_balance = _money(unpaid_charges - policy_unused_total)
    ledger_residual = _money(eligible_balance - reconstructed_balance)

    selected_by_id = {source["source_id"]: source["source_credit_amount"] for source in selected_sources}
    stored_difference_count = sum(
        abs(selected_by_id.get(source["source_id"], ZERO) - source["stored_unused_amount"]) > Decimal("0.01")
        for source in staged_sources
    )
    negative_net_source_count = (
        negative_payment_groups + negative_charge_groups + posted.negative_group_count
    )

    title_iv_to_older = _money(sum((
        transfer["amount"] for transfer in transfers
        if transfer["source"]["is_title_iv"]
        and transfer["source"]["fiscal_year_start"] > transfer["charge"]["fiscal_year_start"]
    ), ZERO))
    unrestricted_to_older = _money(sum((
        transfer["amount"] for transfer in transfers
        if not transfer["source"]["is_title_iv"]
        and transfer["source"]["term_sort"] > transfer["charge"]["term_sort"]
    ), ZERO))

    previous_balance = _money(sum((
        row["accounting_amount"] or ZERO for row in eligible_transactions
        if row["term_code"] == parameters.previous_term
    ), ZERO))
    prior_balance = _money(sum((
        row["accounting_amount"] or ZERO for row in eligible_transactions
        if row["term_sort"] < previous_sort
    ), ZERO))

    current_fdpl = [
        source for source in payment_sources
        if source["term_code"] == parameters.target_term and source["detail_code"] == "FDPL"
    ]
    fdpl_amount = _money(sum((source["source_amount"] for source in current_fdpl), ZERO))
    fdpl_aid_years = sorted({source["aidy_code"] for source in current_fdpl if source["aidy_code"] is not None})

    auth_summaries: dict[str | None, dict[str, Any]] = {}
    parent_fdpl_amount = ZERO
    missing_auth_count = 0
    conflicting_auth_count = 0
    student_fdpl_count = 0
    parent_fdpl_count = 0
    for aid_year in sorted({source["aidy_code"] for source in selected_sources if source["detail_code"] == "FDPL"}, key=lambda item: item or ""):
        matches = [row for row in authorization_rows if _text(row.get("plus_auth_aidy_code")) == aid_year]
        values = [_text(row.get("plus_to_student"), upper=True) for row in matches]
        y_count = sum(value == "Y" for value in values)
        n_count = sum(value == "N" for value in values)
        invalid_count = sum(value not in {"Y", "N"} for value in values)
        if not matches:
            status = "MISSING"
            missing_auth_count += 1
        elif invalid_count or (y_count and n_count) or not (y_count or n_count):
            status = "CONFLICT"
            conflicting_auth_count += 1
        elif y_count:
            status = "Y"
            student_fdpl_count += 1
        else:
            status = "N"
            parent_fdpl_count += 1
        raw_values = sorted({value if value is not None else "[blank]" for value in values})
        auth_summaries[aid_year] = {
            "status": status,
            "row_count": len(matches),
            "raw": ", ".join(raw_values) if raw_values else "[missing]",
            "activity": _max_datetime(row.get("plus_auth_activity_date") for row in matches),
        }
        if status == "N":
            parent_fdpl_amount += sum((
                source["source_credit_amount"] for source in selected_sources
                if source["detail_code"] == "FDPL" and source["aidy_code"] == aid_year
            ), ZERO)

    if not auth_summaries:
        plus_status = "NOT_APPLICABLE"
    elif missing_auth_count:
        plus_status = "MISSING"
    elif conflicting_auth_count:
        plus_status = "CONFLICT"
    elif student_fdpl_count and parent_fdpl_count:
        plus_status = "MIXED"
    elif student_fdpl_count:
        plus_status = "Y"
    else:
        plus_status = "N"

    plus_auth_count = sum(summary["row_count"] for summary in auth_summaries.values())
    plus_auth_raw = " | ".join(
        f"{aid_year or '[no aid year]'}: {summary['raw']}"
        for aid_year, summary in auth_summaries.items()
    ) or None
    plus_auth_activity = _max_datetime(summary["activity"] for summary in auth_summaries.values())

    split_blocked = any((
        clearing["date_review_count"],
        invalid_priority_count,
        missing_amount_count,
        invalid_term_count,
        future_term_count,
        invalid_charge_flag_count,
        negative_net_source_count,
        posted.void_review_count,
        missing_auth_count,
        conflicting_auth_count,
        ledger_residual != ZERO,
        policy_credit_mismatch,
        missing_aid_balance,
    ))
    if split_blocked:
        parent_amount = None
        student_amount = None
        insurance = student_reserved = parent_reserved = None
        student_available = parent_available = None
    else:
        parent_amount = _money(parent_fdpl_amount)
        student_amount = _money(policy_unused_total - parent_amount)
        # Insurance never reduces the parent's refund. Principal uses the
        # remaining student portion first, then the parent's portion.
        insurance = min(student_amount, CLEARING_INSURANCE_PER_PAYMENT * clearing["count"])
        student_principal = min(student_amount - insurance, clearing["principal"])
        student_reserved = insurance + student_principal
        parent_reserved = min(parent_amount, clearing["principal"] - student_principal)
        student_available = student_amount - student_reserved
        parent_available = parent_amount - parent_reserved

    cwid_upper = (account["cwid"] or "").upper()
    third_party_matches = []
    if cwid_upper.startswith("TPS"):
        third_party_matches.append("TPS_CWID_PREFIX")
    if cwid_upper in legacy_third_party_cwids:
        third_party_matches.append("LEGACY_CWID_LIST")
    third_party_codes = sorted({
        source["detail_code"] for source in selected_sources
        if source["term_code"] == parameters.target_term
        and source["detail_code"] in THIRD_PARTY_PAYMENT_CODES
    })
    recent_tppy_review = _recent_tppy_review(transactions, parameters)
    if (recent_tppy_review or _tppy_credit_term_review(transactions, term_balances)) and "TPPY" not in third_party_codes:
        third_party_codes.append("TPPY")
    third_party_matches.extend(third_party_codes)
    third_party = bool(third_party_matches)
    mines_park_review = _mines_park_review(transactions, parameters)
    refund_hold = account["refund_hold_count"] > 0
    active_ed = account["active_ed_row_count"] > 0
    student_delivery, delivery_values = _student_delivery(
        student_available,
        selected_sources,
        run_date=parameters.run_date,
        refund_hold=refund_hold,
        third_party=third_party,
        active_ed=active_ed,
    )
    if refund_hold and (parent_available or ZERO) > ZERO:
        parent_delivery = "Refund Hold - Parent"
    elif third_party and (parent_available or ZERO) > ZERO:
        parent_delivery = "THIRD_PARTY_REVIEW"
    elif (parent_available or ZERO) > 0 and plus_status in {"N", "MIXED"}:
        parent_delivery = "RFDP"
    elif (parent_available or ZERO) > 0:
        parent_delivery = "PARENT_PLUS_AUTH_REVIEW"
    else:
        parent_delivery = "NONE"

    allocation_review = (
        split_blocked
        or missing_balance_count > 0
        or (unpaid_charges > 0 and title_iv_exception <= ZERO)
        or policy_credit_mismatch
        or ledger_residual != ZERO
    )
    raw_refund = (account["raw_refund_account_ind"] or "").upper()
    refund_selected = "Y" if raw_refund == "Y" else "N" if raw_refund in {"", "N"} else "UNKNOWN"

    original_sources = [source for source in selected_sources if source["detail_code"] in ORIGINAL_PAYMENT_CODES]
    original_total = _money(sum((source["source_credit_amount"] for source in original_sources), ZERO))
    original_detail = " | ".join(
        f"{source['term_code']} / {source['detail_code']} / priority {source['effective_priority_code']} / "
        f"tran {source['tran_number']} / {_format_money(source['source_credit_amount'])}"
        for source in sorted(original_sources, key=lambda item: (item["term_sort"], item["tran_number"]))
    ) or None
    balance_sources = " | ".join(
        f"{source['effective_priority_code']} / {source['term_code']} / tran {source['tran_number']} / "
        f"{source['detail_code']} ({source['detail_desc'].strip()}) / {source['fund_type']} / "
        f"remaining {_format_money(source['source_credit_amount'])}"
        for source in selected_sources
    ) or None
    latest_source = max(
        (source for source in selected_sources if source["tran_number"] != UNKNOWN_TRANSACTION_NUMBER),
        key=lambda source: source["tran_number"],
        default=None,
    )

    address_flag = (
        account["student_address_review"]
        if not active_ed and delivery_values["standard"] > ZERO else None
    )
    reasons = _join_reasons([
        "STUDENT_CHECK_ADDRESS_REVIEW" if address_flag else None,
        "CHCK_ACHK_EFFECTIVE_DATE_MISSING_OR_FUTURE" if clearing["date_review_count"] else None,
        "PAYMENT_CLEARING_RESERVE" if (student_reserved or ZERO) + (parent_reserved or ZERO) > ZERO else None,
        "STUDENT_CHECK_REFUND_BELOW_25" if delivery_values["check_below_minimum"] else None,
        "MISSING_OR_INVALID_DETAIL_PRIORITY" if invalid_priority_count else None,
        "MISSING_TRANSACTION_AMOUNT" if missing_amount_count else None,
        "MISSING_TRANSACTION_BALANCE" if missing_balance_count else None,
        "STORED_BALANCE_DIFFERS_FROM_RECONSTRUCTED_ALLOCATION" if stored_difference_count else None,
        "UNRECOGNIZED_TERM_CODE" if invalid_term_count else None,
        "FUTURE_TERM_ACTIVITY_EXCLUDED_FROM_ALLOCATION" if future_term_count else None,
        "FUTURE_TERM_CREDIT" if future_term_credit else None,
        "MISSING_OR_INVALID_NON_ALLOWABLE_CHARGE_FLAG" if invalid_charge_flag_count else None,
        "NEGATIVE_NET_SOURCE_REQUIRES_REVIEW" if negative_net_source_count else None,
        "REFUND_VOID_REQUIRES_REVIEW" if posted.void_review_count else None,
        "UNPAID_CHARGES_AFTER_POLICY_ALLOCATION" if unpaid_charges > 0 and title_iv_exception <= ZERO else None,
        "POLICY_REFUND_DIFFERS_FROM_FULL_ACCOUNT_CREDIT" if policy_credit_mismatch else None,
        "ALLOCATION_LEDGER_DOES_NOT_RECONCILE_TO_INCLUDED_TRANSACTIONS" if ledger_residual != ZERO else None,
        "REFUND_HOLD_RH" if refund_hold else None,
        "DECEASED_PERSON" if (account["deceased_ind"] or "").upper() == "Y" else None,
        "THIRD_PARTY_ACCOUNT_REVIEW_REQUIRED" if third_party else None,
        "Possible Third Party refund" if third_party_codes else None,
        "Mines Park Charge - Review" if mines_park_review else None,
        "CURRENT_SPRIDEN_MISSING" if account["cwid"] is None else None,
        f"TBBACCT_ROW_COUNT_{account['account_control_row_count']}" if account["account_control_row_count"] != 1 else None,
        f"MULTIPLE_ACTIVE_ED_ROWS_{account['active_ed_row_count']}" if account["active_ed_row_count"] > 1 else None,
        "PLUS_AUTH_RECORD_MISSING" if plus_status == "MISSING" else None,
        "PLUS_AUTH_VALUES_CONFLICT" if plus_status == "CONFLICT" else None,
        "REVIEW_ACH_CC_IN_TRANSACT" if original_sources else None,
        "ACHK_CLEARING_PERIOD_NOT_MET" if delivery_values["ach_wait"] > 0 else None,
        "ACHK_OVER_180_DAYS_MAY_BE_TOO_OLD_FOR_ORIGINAL_METHOD" if delivery_values["ach_old"] > 0 else None,
        "ACHK_EFFECTIVE_DATE_MISSING_OR_FUTURE" if delivery_values["ach_date_review"] > 0 else None,
        (
            f"CHCK_CLEARING_WAIT_UNTIL_{delivery_values['check_next_eligible']:%m/%d/%Y}"
            f"_AMOUNT_{_format_money(delivery_values['check_wait'])}"
        ) if delivery_values["check_wait"] > 0 else None,
        "CHCK_EFFECTIVE_DATE_MISSING_OR_FUTURE"
        if delivery_values["check_date_review"] > 0 else None,
        (
            f"POSTED_STUDENT_REFUND_RECONCILED_AMOUNT_{_format_money(posted_refund_applied)}"
        ) if posted_refund_applied > ZERO else None,
    ])

    if refund_hold:
        review_status = "HOLD"
    elif allocation_review:
        review_status = "MANUAL_REVIEW"
    elif (account["deceased_ind"] or "").upper() == "Y" or third_party or mines_park_review or account["cwid"] is None:
        review_status = "MANUAL_REVIEW"
    elif account["account_control_row_count"] != 1 or account["active_ed_row_count"] > 1:
        review_status = "MANUAL_REVIEW"
    elif (plus_status in {"MISSING", "CONFLICT"}
          or delivery_values["ach_date_review"] > 0
          or delivery_values["check_date_review"] > 0):
        review_status = "MANUAL_REVIEW"
    elif (student_reserved or ZERO) + (parent_reserved or ZERO) > ZERO:
        review_status = "WAIT_PAYMENT_CLEARING"
    elif address_flag:
        review_status = "WAIT_CHECK_ADDRESS"
    elif delivery_values["check_below_minimum"]:
        review_status = "WAIT_CHECK_MINIMUM"
    elif original_sources:
        review_status = "TRANSACT_REVIEW"
    else:
        review_status = "READY_FOR_STAFF_REVIEW"

    result = {
        **{column: account[column] for column in STUDENT_ADDRESS_COLUMNS},
        "student_check_address_flag": address_flag,
        **_third_party_details(transactions, context_rows, parameters),
        "cwid": account["cwid"],
        "last_name": account["last_name"],
        "first_name": account["first_name"],
        "full_account_balance": full_balance,
        "total_refund_amount": refund_amount,
        "title_iv_balance_due_note": (
            "Yes" if title_iv_exception > ZERO and not split_blocked else "No"
        ),
        "proposed_student_delivery": student_delivery,
        "student_refund_amount": student_amount,
        "proposed_parent_delivery": parent_delivery,
        "parent_refund_amount": parent_amount,
        "student_refund_available_amount": student_available,
        "parent_refund_available_amount": parent_available,
        "student_clearing_reserve_amount": student_reserved,
        "parent_clearing_reserve_amount": parent_reserved,
        "clearing_payment_amount": clearing["principal"],
        "clearing_insurance_amount": insurance,
        "clearing_payment_count": clearing["count"],
        "clearing_next_eligible_date": clearing["next_date"],
        "clearing_final_eligible_date": clearing["final_date"],
        "balance_sources": balance_sources,
        "latest_dc_source": latest_source["detail_code"] if latest_source else None,
        "plus_to_student_status": plus_status,
        "parent_plus_target_term": parameters.target_term,
        "refund_split_status": "UNDETERMINED_SEE_REVIEW_REASONS" if student_amount is None else "CALCULATED_SUBJECT_TO_REVIEW",
        "third_party_review_required_ind": "Y" if third_party else "N",
        "third_party_match_source": ", ".join(third_party_matches) or None,
        "refund_hold_ind": "Y" if refund_hold else "N",
        "raw_delinquency_code": account["raw_delinquency_code"],
        "active_ed_ind": "Y" if active_ed else "N",
        "raw_refund_account_ind": account["raw_refund_account_ind"],
        "refund_account_selected_ind": refund_selected,
        "fdpl_row_count": len(current_fdpl),
        "target_term_fdpl_amount": fdpl_amount if current_fdpl else None,
        "fdpl_aidy_code": ", ".join(fdpl_aid_years) if fdpl_aid_years else None,
        "fdpl_priority_tie_rule": "EFFECTIVE_PRIORITY_THEN_EARLIEST_TRAN_NUMBER",
        "unused_fdpl_amount": unused_fdpl,
        "unused_non_fdpl_amount": unused_non_fdpl,
        "total_unused_payment_amount": policy_unused_total,
        "unpaid_charge_amount": unpaid_charges,
        "allocation_review_required_ind": "Y" if allocation_review else "N",
        "previous_term_balance_before_current_payments": previous_balance,
        "prior_terms_balance_before_current_payments": prior_balance,
        "title_iv_applied_to_older_fiscal_years": title_iv_to_older,
        "unrestricted_applied_to_older_terms": unrestricted_to_older,
        "original_payment_row_count": len(original_sources),
        "original_payment_total": original_total,
        "original_payment_detail": original_detail,
        "deceased_ind": account["deceased_ind"],
        "deceased_date": account["deceased_date"],
        "confidential_ind": account["confidential_ind"],
        "plus_auth_row_count": plus_auth_count,
        "plus_auth_raw_values": plus_auth_raw,
        "negative_source_count": negative_source_count,
        "ambiguous_source_pool_count": 0,
        "review_status": review_status,
        "review_reasons": reasons,
        "last_ar_activity_date": _max_datetime(row["activity_date"] for row in transactions),
        "account_control_activity_date": account["account_control_activity_date"],
        "ed_activity_date": account["ed_activity_date"],
        "plus_auth_activity_date": plus_auth_activity,
    }
    return result


def allocate_refunds(
    transaction_frame: pd.DataFrame,
    context_frame: pd.DataFrame,
    parameters: RefundParameters,
    *,
    legacy_third_party_cwids: Iterable[str] = (),
    cancellation: CancellationToken | None = None,
    progress_reporter: ProgressReporter | None = None,
) -> pd.DataFrame:
    """Calculate the refund review report from flat Banner extracts."""
    if cancellation:
        cancellation.check()
    if progress_reporter:
        progress_reporter.report("Preparing refund transactions and account context")
    transactions = _normalize_columns(transaction_frame)
    context = _normalize_columns(context_frame)
    _validate_columns(transactions, TRANSACTION_COLUMNS, "Transaction")
    _validate_columns(context, CONTEXT_COLUMNS, "Context")
    if not context["sponsor_attachment_term"].map(_text).eq(parameters.target_term).all():
        raise ValueError("Context sponsor attachments are from a different term. Rerun the current refund export SQL.")

    normalized_transactions = []
    if progress_reporter:
        progress_reporter.report("Normalizing refund transactions", completed=0, total=len(transactions))
    for source_id, row in enumerate(transactions.to_dict("records"), start=1):
        if cancellation and source_id % 500 == 1:
            cancellation.check()
        normalized_transactions.append(_normalize_transaction(row, source_id))
        if progress_reporter and (source_id % 500 == 0 or source_id == len(transactions)):
            progress_reporter.report("Normalizing refund transactions", completed=source_id, total=len(transactions))
    transactions_by_pidm: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in normalized_transactions:
        transactions_by_pidm[row["pidm"]].append(row)

    context_by_pidm: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in context.to_dict("records"):
        context_by_pidm[_integer(row["pidm"])].append(row)

    legacy = {str(cwid).strip().upper() for cwid in legacy_third_party_cwids if str(cwid).strip()}
    report_rows = []
    total_accounts = len(transactions_by_pidm)
    if progress_reporter:
        progress_reporter.report("Calculating refunds by account", completed=0, total=total_accounts)
    for completed, (pidm, account_transactions) in enumerate(transactions_by_pidm.items(), 1):
        if cancellation:
            cancellation.check()
        result = _allocate_account(
            account_transactions,
            context_by_pidm.get(pidm, []),
            parameters,
            legacy,
        )
        if result is not None:
            report_rows.append(result)
        if progress_reporter:
            progress_reporter.report("Calculating refunds by account", completed=completed, total=total_accounts)

    if progress_reporter:
        progress_reporter.report("Sorting refund review results")
    report_rows.sort(key=lambda row: (
        row["last_name"] or "",
        row["first_name"] or "",
        row["cwid"] or "",
    ))
    return pd.DataFrame(report_rows, columns=REPORT_COLUMNS)
