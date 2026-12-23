"""Explicit standalone reports available in the Insights GUI query picker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from shared.insights.banner_activity import BannerActivityParameters, BannerDetailCodeParameters
from shared.insights.paged_report import ROW_COUNT, ROW_NUMBER

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class InsightsQuery:
    query_id: str
    group: str
    title: str
    relative_path: str
    description: str
    term_variable: str | None = None
    fall_term_only: bool = False
    requires_activity_parameters: bool = False
    administrator_only: bool = False
    result_count_column: str | None = None
    allowed_term_suffixes: tuple[str, ...] = ()
    default_detail_codes: tuple[str, ...] = ()
    paged_report: bool = False
    # Trusted output-column ordering for app-added pagination only.
    page_order: str = ""
    include_environment: bool = False
    requires_sfra_parameters: bool = False

    @property
    def sql_path(self) -> Path:
        return REPO_ROOT / "query" / self.relative_path

    def render_sql(
        self, term_code: str | None = None, *,
        activity: BannerActivityParameters | None = None,
        detail_codes: BannerDetailCodeParameters | None = None,
        hold_cutoff: str | None = None,
    ) -> str:
        """Render only the explicitly supported, validated report parameters."""
        sql = self.sql_path.read_text(encoding="utf-8")
        if hold_cutoff is not None and not self.requires_sfra_parameters:
            raise ValueError("This query does not take an AB hold cutoff date.")
        if self.default_detail_codes:
            if detail_codes is None or activity is not None or term_code is not None:
                raise ValueError("Enter detail codes for this all-date report.")
            return detail_codes.render_sql(sql)
        if detail_codes is not None:
            raise ValueError("This query does not take an all-date detail-code selection.")
        if self.requires_activity_parameters:
            if activity is None or term_code is not None:
                raise ValueError("Enter feed dates and detail codes for this report.")
            return activity.render_sql(sql)
        if activity is not None:
            raise ValueError("This query does not take feed dates or detail codes.")
        if self.requires_sfra_parameters:
            return _render_sfra_sql(sql, term_code, hold_cutoff)
        if self.term_variable is None:
            if term_code is not None:
                raise ValueError("This query does not take a term.")
            return sql
        term = (term_code or "").strip()
        if not _is_banner_term(term):
            raise ValueError("Enter a six-digit Banner term code.")
        if self.fall_term_only and not term.endswith("80"):
            raise ValueError("Enter a Fall Banner term ending in 80.")
        if self.allowed_term_suffixes and term[-2:] not in self.allowed_term_suffixes:
            allowed = ", ".join(self.allowed_term_suffixes)
            raise ValueError(f"Enter a Banner term with an allowed ending ({allowed}).")
        marker = "{{" + self.term_variable + "}}"
        if marker not in sql or "[[" in sql:
            raise ValueError("This query's term template is not supported.")
        rendered = sql.replace(marker, f"'{term}'")
        if "{{" in rendered or "}}" in rendered:
            raise ValueError("This query has an unsupported template parameter.")
        return rendered


def _is_banner_term(term: str) -> bool:
    return len(term) == 6 and term.isascii() and term.isdecimal()


def _render_sfra_sql(sql: str, term_codes: str | None, hold_cutoff: str | None) -> str:
    terms = dict.fromkeys(part.strip() for part in (term_codes or "").split(","))
    if not all(_is_banner_term(term) for term in terms):
        raise ValueError("Enter one or more six-digit Banner term codes, separated by commas.")
    try:
        cutoff = date.fromisoformat(hold_cutoff or "")
        if cutoff.isoformat() != hold_cutoff:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Enter a valid AB hold cutoff date as YYYY-MM-DD.") from None
    for marker, literal in (
        ("{{term_codes}}", ", ".join(f"'{term}'" for term in terms)),
        ("{{hold_cutoff}}", f"'{cutoff.isoformat()}'"),
    ):
        if marker not in sql:
            raise ValueError("The SFRA query is missing a required parameter.")
        sql = sql.replace(marker, literal)
    if "{{" in sql or "}}" in sql or "[[" in sql:
        raise ValueError("The SFRA query has an unsupported parameter.")
    # Keep the native Insights question at three columns. The app needs the
    # two window columns to verify that it saves a complete paged export.
    native_query = sql.strip().removesuffix(";")
    return (
        'SELECT sfra.*,\n'
        f'    ROW_NUMBER() OVER (ORDER BY sfra.id) AS "{ROW_NUMBER}",\n'
        f'    COUNT(*) OVER () AS "{ROW_COUNT}"\n'
        f'FROM (\n{native_query}\n) AS sfra'
    )


QUERIES: tuple[InsightsQuery, ...] = (
    InsightsQuery(
        "sfra_eligible_students", "SFRA", "Student Financial Responsibility Agreement",
        "AR/sfra/eligible_students_insights.sql",
        "One row per current CWID with a qualifying registration group in any selected term. "
        "Excludes students with an AB hold starting on or after the cutoff. "
        "Keep the first run's cutoff date for later runs in the same cycle.",
        requires_sfra_parameters=True, administrator_only=True, paged_report=True,
        result_count_column=ROW_COUNT,
    ),
    InsightsQuery(
        "prior_term_nonpayment", "Holds", "Prior-term nonpayment review",
        "AR/holds/prior_term_nonpayment.sql",
        "Enter a Fall (80) registration term to check Spring and Summer balances, or a Spring (10) "
        "term to check the preceding Fall. One row per actively registered student with prior-term "
        "debt or a balance requiring review. Includes active holds and flags unapplied payments.",
        term_variable="registration_term", allowed_term_suffixes=("10", "80"),
        administrator_only=True, result_count_column="Report Row Count",
        page_order='"Prior Balance Owed" DESC NULLS LAST, "CWID"',
    ),
    InsightsQuery(
        "late_fee_student_review", "Late fees", "Student detail and population verification",
        "AR/late_fees/late_fee_student_review.sql",
        "All stored late-fee populations and staff waiver lists, with CWIDs, names, Mines email, "
        "selected-term and account balances, posted LPPF amounts, hold history and waiver owners. "
        "Enter the term for current financial context. Filter Application, Selection ID, Creator ID and Run User ID "
        "in Excel to review a specific run. Amounts repeat across populations; do not total all rows.",
        term_variable="review_term", allowed_term_suffixes=("10", "55", "80"),
        administrator_only=True, result_count_column="Report Row Count", paged_report=True,
        include_environment=True,
    ),
    InsightsQuery(
        "term_balances_no_au", "Holds", "Term balances > 0 and no AU hold",
        "AR/holds/term_balances_no_au.sql",
        "Current and two preceding terms; one row per student/term without an AU hold "
        "ending after today. Term charges minus payments and all-term account balance. "
        "Cross-term credits require review and leave the 1.5% late-fee projection blank; "
        "PP accounts remain included. Unknown financial data stays visible for review.",
        administrator_only=True, result_count_column="Report Row Count",
        page_order='"Last Name", "First Name", "CWID", "Term" DESC',
    ),
    InsightsQuery(
        "collections_student_profile", "Holds", "Collections demographic and academic profile",
        "AR/holds/collections_student_profile.sql",
        "All historical CO holds with status and academic context for the term "
        "containing each hold's start date. Includes age, current races/recorded sex, "
        "term-effective majors/level, credits, prior academic standing and reconstructed GPA/class. "
        "Separate Admissions (FGA) and FAFSA (FGF) first-generation indicators; "
        "missing information stays Unknown. Later term outcomes are labeled.",
        administrator_only=True, result_count_column="Report Row Count",
        page_order='"CWID", "CO From Date", "CO To Date"',
    ),
    InsightsQuery(
        "wf_mines_balance_transactions", "Activity", "W&F - Mines Balance Recon transactions",
        "AR/activity/wf_mines_balance_transactions.sql",
        "All-date transaction source for the future W&F - Mines Balance Recon. "
        "Defaults to WOFF and BDRC; replace codes as needed. "
        "Includes transactions with no feed date. No hold or positive-balance filter.",
        administrator_only=True, result_count_column="Report Row Count",
        default_detail_codes=("WOFF", "BDRC"),
    ),
    InsightsQuery(
        "collections_tracking", "Holds", "W&F - Banner Recon",
        "AR/holds/collections_tracking.sql",
        "CO holds ending after today; one row per account using the latest from date. "
        "Includes separate CO/TO holds, all-term account balance, signed WOFF/BDRC Amount totals "
        "and Total Balance (account + WOFF + BDRC). "
        "Blank balances require review; feed date is not agency referral date.",
        administrator_only=True, result_count_column="Report Row Count",
        page_order='"Last Name", "First Name", "CWID"',
    ),
    InsightsQuery(
        "rh_delinquency", "Holds", "RH delinquency review",
        "AR/holds/rh_delinquency.sql",
        "All students with RH in the account delinquency field, including former students. "
        "No date cutoff: account activity does not establish when RH was assigned. "
        "Account activity is included as context for manual Banner review.",
        administrator_only=True, result_count_column="Report Row Count",
        page_order='"CWID"',
    ),
    InsightsQuery(
        "payments_without_charges", "Term corrections", "Payments in a term with no charges",
        "AR/term_corrections/payments_without_charges.sql",
        "Enter the payment's posted term (for example 202655 for Summer). "
        "Available cash-payment credits where no charge transaction ever posted; "
        "review candidates only, with no automatic destination term or correction.",
        term_variable="payment_term", administrator_only=True,
        result_count_column="Report Row Count",
        page_order='"CWID", "Transaction Number"',
    ),
    InsightsQuery(
        "banner_activity", "Activity", "Banner Activity by Date & Detail Code",
        "AR/activity/tgiaccd_transactions.sql",
        "Transactions for selected detail codes and inclusive start/end feed dates. "
        "Enter actual dates for a period, quarter, year, or multiple years.",
        requires_activity_parameters=True,
    ),
    InsightsQuery(
        "current_month_activity", "Activity", "Current month transactions",
        "AR/activity/Current_month_activity.sql",
        "All transactions with feed dates from the first of this month onward; no upper date bound.",
        page_order='"CWID", "Feed Date" DESC, "Transaction Number" DESC',
    ),
    InsightsQuery(
        "last_month_activity", "Activity", "Last month transactions",
        "AR/activity/Last_month_activity.sql",
        "All transactions with feed dates in the previous calendar month.",
        page_order='"CWID", "Feed Date" DESC, "Transaction Number" DESC',
    ),
    InsightsQuery(
        "current_month_payment", "Activity", "Current month payment activity",
        "AR/activity/Current_month_payment_activity.sql",
        "Uses the existing payment detail-code list; CFEE is labeled as a card fee.",
        page_order='"CWID", "Feed Date" DESC, "Transaction Number"',
    ),
    InsightsQuery(
        "last_month_payment", "Activity", "Last month payment activity",
        "AR/activity/Last_month_payment_activity.sql",
        "Uses the same payment detail-code list for the previous calendar month.",
        page_order='"CWID", "Feed Date" DESC, "Transaction Number"',
    ),
    InsightsQuery(
        "historical_loan_activity", "Activity", "Loan activity draft (prior two months)",
        "AR/activity/Current_month_loan_activity.sql",
        "Draft report: two months before this month; its detail-code list and grouping need review.",
        page_order='"CWID", "Detail Code"',
    ),
    InsightsQuery(
        "contact_lookup", "Contact", "Student contact information",
        "AR/contact_information/student_preferred_contacts.sql",
        "Students with account-record activity in the last eight years, with active Mines (UNIV) email "
        "and PR phone, falling back to CELL. Preference flags are not required. "
        "Requires both contacts and their types. "
        "Account updates indicate recency, not formal active status. "
        "This does not identify outstanding checks.",
        page_order='"CWID"',
    ),
    InsightsQuery(
        "refund_check_contacts", "Contact", "Refund check contacts for AP matching",
        "AR/contact_information/refund_check_contacts.sql",
        "RFND/RFDP accounts with feed dates from 200 days ago through today. "
        "Student contacts for RFND; each borrower suffix and latest borrower contacts for RFDP. "
        "Missing contacts and differing borrower records are flagged. "
        "Match to AP's outstanding-check list to identify the actual payee and uncashed checks.",
        administrator_only=True, result_count_column="Report Row Count",
        page_order='"Student CWID", "Detail Code", "Borrower Suffix"',
    ),
    InsightsQuery(
        "loan_all_enrollment", "Institutional loans", "Recent graduate and leaver review",
        "AR/loans/institutional_loan_exit_review.sql",
        "Historical institutional-loan recipients with graduation/withdrawal in the last "
        "365 days or a recent possible stop-out; enrollment is evaluated for the input term. "
        "Summer absence never establishes a stop-out. Review before sending to the loan company.",
        term_variable="target_term",
        result_count_column="__loan_row_count",
        allowed_term_suffixes=("10", "55", "80"),
        page_order='"Last Name", "First Name", "Detail Code", "Banner PIDM"',
    ),
    InsightsQuery(
        "parent_plus", "Financial aid", "Parent PLUS sample",
        "FA/Parent_plus.sql",
        "Existing query returns up to 20 RLRPAPP rows with PLUS-to-student marked Y.",
    ),
    InsightsQuery(
        "sponsored_student_summary", "Sponsors", "Sponsored student summary",
        "AR/sponsors/sponsored_student_summary.sql",
        "Current and previous term sponsor/student account summary; reconcile before operational use.",
        page_order='"Term" DESC, "Student CWID", "Sponsor ID", "Contract Priority", "Contract Number"',
    ),
    InsightsQuery(
        "current_term_account_balances", "Holds", "Current-term students with an account balance",
        "AR/holds/current_term_account_balances.sql",
        "Students actively registered in the current Mines term with a positive net balance "
        "across all terms. Shows preferred Banner phone when available. Includes accounts "
        "with CO and other holds.",
        administrator_only=True, result_count_column=ROW_COUNT, paged_report=True,
    ),
    InsightsQuery(
        "deliquent_student_accounts", "Holds", "Delinquent student accounts",
        "AR/holds/deliquent_student_accounts.sql",
        "Balances and contacts for delinquency outreach review. Excludes any CO hold; "
        "includes PP accounts with an active Hold indicator. Review PP accounts "
        "in Transact before deciding whether to send outreach.",
        page_order='"Amt" DESC, "CWID"',
    ),
    InsightsQuery(
        "refund_review", "Refunds", "Refund review SQL (large)",
        "AR/refunds/Refunds.sql",
        "Full candidate review with allocation calculations and sponsor details for third-party reviews. "
        "May exceed API timeout. Review only, no refunds issued.",
        page_order='last_name, first_name, cwid',
    ),
    InsightsQuery(
        "refund_manual_transactions", "Refunds", "Manual transaction extract (large)",
        "AR/refunds/refund_transactions_manual.sql",
        "One half of the manual refund extraction pair; use with the context extract and matching settings.",
        page_order='pidm, tran_number',
    ),
    InsightsQuery(
        "refund_manual_context", "Refunds", "Manual context extract (large)",
        "AR/refunds/refund_context_manual.sql",
        "One half of the manual refund extraction pair; use with the transaction extract and matching settings.",
        page_order='pidm, plus_auth_aidy_code, plus_auth_activity_date',
    ),
    InsightsQuery(
        "term_sample", "Testing", "Banner term reference sample",
        "insights_testing/stvterm_sample.sql",
        "At most ten Banner term reference rows; useful for a low-risk export test.",
        page_order='stvterm_code DESC',
    ),
    InsightsQuery(
        "ship_should_have_health", "SHIP", "Should have HLTH",
        "SHIP/Exception_report-Fall_ShouldHave_HLTH.sql",
        "Requires a Fall term ending in 80; legacy health-insurance exception SQL.",
        term_variable="v_fall_term_code", fall_term_only=True,
        page_order='"CWID"',
    ),
    InsightsQuery(
        "ship_should_not_have_health", "SHIP", "Should not have HLTH",
        "SHIP/Exception_report-Fall_ShouldNotHave_HLTH.sql",
        "Requires a Fall term ending in 80; legacy health-insurance exception SQL.",
        term_variable="v_fall_term_code", fall_term_only=True,
        page_order='"CWID"',
    ),
)


def get_query(query_id: str) -> InsightsQuery:
    """Resolve a selected report ID; paths never come from GUI input."""
    for query in QUERIES:
        if query.query_id == query_id:
            return query
    raise ValueError("Select an available Insights query.")
