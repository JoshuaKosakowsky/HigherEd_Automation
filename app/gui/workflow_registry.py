"""Staff-facing workflow metadata and runner registration."""

from __future__ import annotations

from datetime import datetime, date, timedelta
from importlib import import_module
from pathlib import Path

from data_processing.csmf_loans import MONTHLY_RUN, OUTSTANDING_RUN
from data_processing.population_testing.config import (
    DEFAULT_INPUT_FILE,
    DEFAULT_OUTPUT_FILE,
    DEFAULT_SAMPLE_FRACTION,
    DEFAULT_STAFF_NAMES,
)

from app.gui.models import (
    ANNUAL_1098T, FEE_ASSESSMENT, ParameterDefinition, ParameterKind, WorkflowContext, WorkflowDefinition,
    SfraAction, WorkflowMode, WorkflowResult, WorkflowRunner,
)
from shared.banner.term import get_banner_term
from shared.mines_paths import (
    MinesPathError, get_csmf_foundation_filing_directory, get_graduate_contract_recon_directory,
    get_refund_review_directory, get_wf_recon_filing_directory,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _current_term_code() -> str:
    return get_banner_term(date.today()).code


def _previous_month_end() -> date:
    return date.today().replace(day=1) - timedelta(days=1)


def _review_tax_year() -> int:
    today = date.today()
    return today.year - (today.month < 9)


def _last_completed_fiscal_year() -> str:
    today = date.today()
    return str(today.year - (today.month < 7))


def _csmf_output() -> Path | str:
    now = datetime.now()
    try:
        directory = get_csmf_foundation_filing_directory(now.date())
    except MinesPathError:
        return ""
    return directory / f"CSMF_Recon_{now:%Y%m%d_%H%M%S}.xlsx"


def _graduate_contract_output() -> Path | str:
    now = datetime.now()
    try:
        directory = get_graduate_contract_recon_directory(now.date())
    except MinesPathError:
        return ""
    return directory / f"1305_recon_{now:%Y%m%d_%H%M%S}.xlsx"


def _refund_review_output() -> Path | str:
    now = datetime.now()
    try:
        directory = get_refund_review_directory(now.date())
    except MinesPathError:
        return ""
    term = get_banner_term(now.date()).code
    return directory / f"refund_review_{term}_{now:%Y%m%d_%H%M%S}.xlsx"


def _wf_recon_output() -> Path | str:
    now = datetime.now()
    try:
        directory = get_wf_recon_filing_directory(now.date())
    except MinesPathError:
        return ""
    return directory / f"WF_Banner_Recon_{now:%Y%m%d_%H%M%S}.xlsx"


def _defer_runner(service: str, function: str) -> WorkflowRunner:
    """Load the service when the workflow executor calls its runner."""
    def run(context: WorkflowContext) -> WorkflowResult:
        module = import_module(f"app.gui.services.{service}")
        return getattr(module, function)(context)

    return run


POPULATION_ASSIGNMENT_INPUTS = (
    ParameterDefinition(
        key="sample_percent", label="Sample percentage (%)", kind=ParameterKind.PERCENT,
        default=DEFAULT_SAMPLE_FRACTION * 100, minimum=0.01, maximum=100, required=False,
        help_text="Clear the percentage to use only the student count.",
    ),
    ParameterDefinition(
        key="students_per_environment", label="Students per employee in each environment",
        kind=ParameterKind.INTEGER, minimum=1, required=False,
        help_text="100 means 100 TEST and 100 PROD per employee. Enter at least one size. "
                  "If both are filled, the larger sample wins.",
    ),
    ParameterDefinition(
        key="staff_names", label="Staff receiving assignments", kind=ParameterKind.NAME_LIST,
        default=DEFAULT_STAFF_NAMES,
        help_text="One employee per line. The app adds one Additional Accounts pool split across TEST and PROD.",
    ),
)


POPULATION_INPUTS = {
    FEE_ASSESSMENT: (
        ParameterDefinition(
            key="input_file",
            label="Source workbook",
            kind=ParameterKind.INPUT_FILE,
            default=PROJECT_ROOT / DEFAULT_INPUT_FILE,
            help_text="Use the AR - Testing Population workbook for one semester.",
            file_types=(
                ("Excel workbooks", "*.xlsx *.xlsm"),
                ("All files", "*.*"),
            ),
            default_extension=".xlsx",
        ),
        ParameterDefinition(
            key="output_file",
            label="Save result as",
            kind=ParameterKind.OUTPUT_FILE,
            default=PROJECT_ROOT / DEFAULT_OUTPUT_FILE,
            help_text="A new formatted workbook will be written here.",
            file_types=(("Excel workbook", "*.xlsx"),),
            default_extension=".xlsx",
        ),
        *POPULATION_ASSIGNMENT_INPUTS,
    ),
    ANNUAL_1098T: (
        ParameterDefinition(key="input_file", label="Annual Tableau workbook",
            kind=ParameterKind.INPUT_FILE, file_types=(("Excel workbooks", "*.xlsx *.xlsm"),),
            help_text="Use AR - Testing Population with Spring, Summer and Fall on the first sheet."),
        ParameterDefinition(key="tax_year", label="Calendar tax year", kind=ParameterKind.INTEGER,
            minimum=1900, maximum=9998, default_factory=_review_tax_year,
            help_text="Only the latest enrollment for each CWID in this year is used."),
        *POPULATION_ASSIGNMENT_INPUTS,
        ParameterDefinition(key="output_file", label="Save 1098-T sample as",
            kind=ParameterKind.OUTPUT_FILE, file_types=(("Excel workbook", "*.xlsx"),),
            default_extension=".xlsx", help_text="Choose a new .xlsx file in an approved folder."),
    ),
}


TESTING_TYPE = ParameterDefinition(
    key="testing_type", label="Testing type", kind=ParameterKind.CHOICE,
    choices=tuple(POPULATION_INPUTS), default=FEE_ASSESSMENT,
)


WORKFLOWS: tuple[WorkflowDefinition, ...] = (
    WorkflowDefinition(
        workflow_id="sfra", name="SFRA Holds",
        description="Prepare the Student Financial Responsibility Agreement in Banner and Trailhead TEST. "
                    "Only the signed-in operator can receive a scheduled request.",
        category="Accounts Receivable", primary_role="Assistant Bursar",
        runner=_defer_runner("sfra", "run_sfra"), administrator_only=True,
        supported_modes=(WorkflowMode.TEST,),
        parameters=(
            ParameterDefinition("action", "TEST action", ParameterKind.CHOICE,
                choices=tuple(action.value for action in SfraAction), default=SfraAction.REVIEW.value),
            ParameterDefinition("directory", "Restricted output folder", ParameterKind.DIRECTORY,
                help_text="Choose an approved folder for the timestamped CSV and any exclusions."),
            ParameterDefinition("last_add_date", "Last day to add classes (inclusive)", ParameterKind.DATE,
                help_text="Both TEST expiration fields use the same number of days, including today."),
            ParameterDefinition("prepared_csv", "Reviewed operator CSV", ParameterKind.INPUT_FILE,
                file_types=(("TEST population", "GJRPSIM_TEST_*.csv"),),
                help_text="Choose the original TEST file containing only your account."),
            ParameterDefinition("after_completed", "Earlier schedule today (optional)", ParameterKind.TEXT,
                required=False, help_text="Leave blank for the first run. After one accepted self-test today, "
                "enter its scheduled Mountain time with offset, for example 2099-01-01T13:15:00-07:00."),
            ParameterDefinition("terms", "Banner terms", ParameterKind.TEXT,
                help_text="Connect to TEST Insights first. Separate six-digit codes with commas."),
            ParameterDefinition("hold_cutoff", "AB hold cutoff date (inclusive)", ParameterKind.DATE,
                help_text="Keep the original cutoff for repeat runs in the same cycle."),
            ParameterDefinition("previous_csv", "Previous TEST population CSV (if populated)", ParameterKind.INPUT_FILE,
                required=False, file_types=(("TEST population", "GJRPSIM_TEST_*.csv"),),
                help_text="If GLAEXTR has members, choose the original file matching that extract."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="write_off_activity", name="Write-Off Activity Review",
        description="Look up the latest TSAAREV Transaction Date across all charges and payments for each uploaded CWID. Review eligibility separately.",
        category="Accounts Receivable", primary_role="Collections",
        runner=_defer_runner("write_off_activity", "run_write_off_activity"),
        administrator_only=True, cancellable=True,
        supported_modes=(WorkflowMode.TEST, WorkflowMode.PRODUCTION),
        production_warning="Reads the listed accounts in PROD Insights and saves a review workbook. No Banner records are changed.",
        parameters=(
            ParameterDefinition(key="cwid_file", label="CWID list", kind=ParameterKind.INPUT_FILE,
                file_types=(("Excel workbooks", "*.xlsx *.xlsm"),),
                help_text="Use column A of the first worksheet, with or without a CWID header. Paste values and store IDs with leading zeros as text."),
            ParameterDefinition(key="output_file", label="Save activity review as", kind=ParameterKind.OUTPUT_FILE,
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="Choose a new .xlsx filename in an approved folder for student account data."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="tax_1098t", name="1098-T Reconciliation",
        description="Compare TSAAREV activity to TSATAXN Boxes 1, 4, 5 and 6. Review carryover and transaction details by CWID.",
        category="Accounts Receivable", primary_role="Assistant Bursar",
        runner=_defer_runner("tax_1098t", "run_tax_1098t"),
        administrator_only=True, cancellable=True,
        supported_modes=(WorkflowMode.TEST, WorkflowMode.PRODUCTION),
        production_warning="Reads the listed accounts and tax records in PROD Insights. No Banner records are changed.",
        parameters=(
            ParameterDefinition(key="cwid_file", label="CWID list", kind=ParameterKind.INPUT_FILE,
                file_types=(("Excel workbooks", "*.xlsx *.xlsm"),),
                help_text="Use column A on the first worksheet, with an optional CWID header. Paste values and store leading zeros as text."),
            ParameterDefinition(key="tax_year", label="Calendar tax year", kind=ParameterKind.INTEGER,
                minimum=1900, maximum=9998, default_factory=_review_tax_year,
                help_text="Defaults to the previous year through August and the current year from September. Transactions use January through December."),
            ParameterDefinition(key="output_file", label="Save reconciliation as", kind=ParameterKind.OUTPUT_FILE,
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="Choose a new .xlsx file in an approved folder for student account data."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="csmf_loans", name="CSMF Recon",
        description="Build Foundation journal drafts, loan worksheets, Current Period Activity, and Current FY Activity.",
        category="Accounts Receivable", primary_role="Assistant Bursar", cancellable=True,
        runner=_defer_runner("csmf_loans", "run_csmf_loans"),
        parameters=(
            ParameterDefinition(key="run_option", label="Current Period Activity", kind=ParameterKind.CHOICE,
                default=MONTHLY_RUN, choices=(MONTHLY_RUN, OUTSTANDING_RUN)),
            ParameterDefinition(key="fiscal_year", label="Fiscal year (ending year)", kind=ParameterKind.INTEGER,
                minimum=1900, maximum=9998,
                default_factory=lambda: _previous_month_end().year + (_previous_month_end().month >= 7),
                help_text="FY2027 means July 2026–June 2027. Upload all months you want displayed for this FY; previous output workbooks are not used."),
            ParameterDefinition(key="journal_file", label="Find Journal Lines - GA", kind=ParameterKind.INPUT_FILE,
                file_types=(("Workday exports", "*.xlsx *.xlsm *.csv"),),
                help_text="The source for all current and prior-period activity. Accounting Date identifies each transaction's month."),
            ParameterDefinition(key="trial_balance_file", label="Trial Balance (new or updated opening balances)",
                kind=ParameterKind.INPUT_FILE, required=False,
                file_types=(("Workday exports", "*.xlsx *.xlsm *.csv"),),
                help_text="Required on first use of an FY. You may upload just the projects to update; omitted projects keep their saved balances and dates. A blank/null amount clears that project's balance. Review & run shows the values before saving."),
            ParameterDefinition(key="output_file", label="Save CSMF workbook as", kind=ParameterKind.OUTPUT_FILE,
                default_factory=_csmf_output,
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="Defaults to the current fiscal period in shared OneDrive. If blank, sync the CSM Foundation folder or choose an existing approved output folder."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="refresh_detail_codes", name="Refresh Banner Detail Codes",
        description="Refresh the shared charge/payment classifications and categories used by Historical Trends directly from Banner. Validates the complete result before replacing the shared reference.",
        category="Accounts Receivable", primary_role="Office",
        runner=_defer_runner("trends", "run_refresh_detail_codes"),
        administrator_only=True,
        supported_modes=(WorkflowMode.PRODUCTION,),
        production_warning="Reads Banner detail-code metadata from PROD Insights and updates detail_codes.json beside the shared GUI permissions file. No Banner records are changed. A failed refresh preserves the saved reference.",
    ),
    WorkflowDefinition(
        workflow_id="trends", name="Historical Trends",
        description="Analyze annual TGIACCD uploads or extract Banner activity by fiscal year (July–June Feed Dates) from PROD Insights in checked pages. Creates the existing analysis workbook; SQL runs also keep annual source CSVs. SQL balances are current replicated balances.",
        category="Accounts Receivable", primary_role="Office",
        runner=_defer_runner("trends", "run_trends"),
        administrator_only=True, cancellable=True,
        production_warning="Reads all account transactions for the selected fiscal years from PROD Insights and saves annual source files and an analysis workbook. No Banner records are changed. Balances are current, not historical year-end snapshots.",
        parameters=(
            ParameterDefinition(key="banner_file", label="Annual TGIACCD files", kind=ParameterKind.MULTI_INPUT_FILE,
                file_types=(("Annual Excel or CSV files", "*.xlsx *.csv"),),
                help_text="Drop, browse, or paste one file path per line. Use one file per fiscal year named TGIACCD_fy2026.xlsx (or .csv). Uploaded years come from filenames; no hidden SQL year filters apply."),
            ParameterDefinition(key="first_fiscal_year", label="First fiscal year (ending year)", kind=ParameterKind.INTEGER,
                minimum=1900, maximum=9998,
                default_factory=_last_completed_fiscal_year,
                help_text="FY2026 means July 1, 2025 through June 30, 2026. All detail codes and terms in that Feed Date range are included."),
            ParameterDefinition(key="last_fiscal_year", label="Last fiscal year (ending year)", kind=ParameterKind.INTEGER,
                minimum=1900, maximum=9998,
                default_factory=_last_completed_fiscal_year,
                help_text="Defaults to the most recently completed fiscal year. A current or future year can be incomplete."),
            ParameterDefinition(key="output_file", label="Save trends analysis as", kind=ParameterKind.OUTPUT_FILE,
                default_factory=lambda: PROJECT_ROOT / "data" / "statistics" / f"TGIACCD_Fiscal_Year_Analysis_{datetime.now():%Y%m%d_%H%M%S}.xlsx",
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="Choose an existing approved output folder and a new filename. SQL runs also create a matching _sources folder with one checked CSV per fiscal year. Source files and existing results are never overwritten."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="canadian_tax", name="Canadian TL11A Review",
        description="Reconciles tuition paid from Insights, includes scholarships, checks course dates and converts USD to CAD using the published annual rate. Saves a review workbook and audit data.",
        category="Accounts Receivable", primary_role="Assistant Bursar",
        runner=_defer_runner("canadian_tax", "run_canadian_tax"),
        administrator_only=True, cancellable=True,
        supported_modes=(WorkflowMode.TEST, WorkflowMode.PRODUCTION),
        production_warning="This reads one student's account and enrollment from PROD Insights and saves a review. No Banner records are changed and no certificate is issued.",
        parameters=(
            ParameterDefinition(key="cwid", label="Student CWID", kind=ParameterKind.TEXT,
                                help_text="Enter the student's CWID. It is not included in progress messages."),
            ParameterDefinition(key="tax_year", label="Tax year", kind=ParameterKind.TEXT,
                                default_factory=lambda: str(date.today().year - 1), help_text="Calendar year of the courses, for example 2025."),
            ParameterDefinition(key="output_directory", label="Output location", kind=ParameterKind.TEXT,
                                default=PROJECT_ROOT / "data" / "canadian_tax",
                                help_text="Creates a new timestamped subfolder on each run with tl11a_review.xlsx, source CSVs and manifest.json."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="population_testing",
        name="Student Testing Population",
        description="Create a Fee Assessment or 1098-T sample and assign students to staff for TEST and PROD.",
        category="Testing", primary_role="Bursar",
        runner=_defer_runner("population_testing", "run_population_testing"),
        parameters=(TESTING_TYPE, *POPULATION_INPUTS[TESTING_TYPE.default]),
    ),
    WorkflowDefinition(
        workflow_id="refund_review",
        name="Refund Review",
        description=(
            "Creates a refund review workbook from downloaded files, batched Insights extracts, "
            "or the standalone Refund Review SQL backup."
        ),
        category="Accounts Receivable", primary_role="Assistant Bursar",
        runner=_defer_runner("refunds", "run_refund_review"),
        cancellable=True,
        administrator_only=True,
        production_warning=(
            "Run SQL reads production student account data from PROD Insights "
            "and creates a review workbook. It does not approve or issue refunds."
        ),
        parameters=(
            ParameterDefinition(
                key="target_term",
                label="Banner target term",
                kind=ParameterKind.TEXT,
                default_factory=_current_term_code,
                help_text="Defaults to the current Banner term using the configured term dates.",
            ),
            ParameterDefinition(
                key="transaction_file",
                label="Refund transaction download",
                kind=ParameterKind.INPUT_FILE,
                default=(
                    PROJECT_ROOT
                    / "data"
                    / "refunds"
                    / "input"
                    / "refund_transactions.xlsx"
                ),
                help_text=(
                    "Select the complete XLSX or CSV result downloaded from "
                    "refund_transactions_manual.sql."
                ),
                file_types=(
                    ("Excel and CSV files", "*.xlsx *.csv"),
                    ("All files", "*.*"),
                ),
            ),
            ParameterDefinition(
                key="context_file",
                label="Refund account-context download",
                kind=ParameterKind.INPUT_FILE,
                default=(
                    PROJECT_ROOT
                    / "data"
                    / "refunds"
                    / "input"
                    / "refund_context.xlsx"
                ),
                help_text=(
                    "Select the matching complete XLSX or CSV result downloaded "
                    "from refund_context_manual.sql."
                ),
                file_types=(
                    ("Excel and CSV files", "*.xlsx *.csv"),
                    ("All files", "*.*"),
                ),
            ),
            ParameterDefinition(
                key="output_file",
                label="Save refund review as",
                kind=ParameterKind.OUTPUT_FILE,
                default_factory=_refund_review_output,
                help_text=(
                    "Defaults to the current fiscal period in shared OneDrive. "
                    "If blank, sync the Bursar Refund/RFND folder or choose an approved output location. "
                    "Existing review workbooks are protected from overwrite."
                ),
                file_types=(("Excel workbook", "*.xlsx"),),
                default_extension=".xlsx",
            ),
        ),
    ),
    WorkflowDefinition(
        workflow_id="textbook_brokers",
        name="Textbook Brokers",
        description=(
            "Downloads pending Finaid and IA files from the Textbook Brokers SFTP "
            "server and creates a Banner-ready TSPLOAD.csv file in step 1. "
            "After completing TSPLOAD in Banner, use step 2 to confirm successful "
            "transaction loading and archive the pending local and remote files."
        ),
        category="Payments", primary_role="Assistant Bursar",
        runner=_defer_runner("textbook_brokers", "run_textbook_brokers"),
        parameters=(
            ParameterDefinition(
                key="term_code",
                label="Banner term",
                kind=ParameterKind.TEXT,
                default_factory=_current_term_code,
                help_text="Defaults to the current Banner term using the configured term dates.",
            ),
        ),
    ),
    WorkflowDefinition(
        workflow_id="check_scan_review", name="Check Scan Review",
        category="Cashier Tools", primary_role="Cashier",
        description="Review incoming PaperCut PDFs, adjust MICR and signature redactions, "
                    "and save approved copies to CASHNet or the PaperCut Redacted folder.",
        runner=_defer_runner("check_scanning", "run_check_scanning"),
    ),
    WorkflowDefinition(
        workflow_id="setup_report_watcher",
        name="Set Up Report Watcher",
        description=(
            "Windows only. Installs or updates the report filing watcher for your "
            "signed-in Windows account, starts it now, and enables it at sign-in. "
            "Run setup.ps1 first to save your name and initials. Matching Downloads "
            "reports ask for confirmation before filing. Run this on the cashier's "
            "own computer and login, not an administrator's account."
        ),
        category="Cashier Tools", primary_role="Cashier",
        runner=_defer_runner("report_watcher", "run_setup_report_watcher"),
    ),
    WorkflowDefinition(
        workflow_id="textbook_recon_manual", name="Textbook Recon",
        description="Match the monthly Brokers workbook to Banner FRST and BOOK charges.",
        category="Accounts Receivable", primary_role="Assistant Bursar",
        runner=_defer_runner("textbook_recon", "run_recon"),
        production_warning="Run SQL reads production student account transactions from Insights and saves a recon workbook.",
        parameters=(
            ParameterDefinition(
                key="brokers_file", label="Textbook Brokers workbook", kind=ParameterKind.INPUT_FILE,
                file_types=(("Excel workbook", "*.xlsx"),),
                help_text="Select the monthly workbook containing IA Charge Report and FA Charge Report.",
            ),
            ParameterDefinition(
                key="recon_month", label="Feed month (YYYY-MM)", kind=ParameterKind.TEXT,
                default_factory=lambda: _previous_month_end().strftime("%Y-%m"),
                help_text="Reconcile transactions with Feed Dates in this month.",
            ),
            ParameterDefinition(
                key="frst_file", label="FRST extract", kind=ParameterKind.INPUT_FILE,
                required=False, file_types=(("Excel or CSV", "*.xlsx *.csv"),),
                help_text="Leave blank if the month has no FRST transactions.",
            ),
            ParameterDefinition(
                key="book_file", label="BOOK extract", kind=ParameterKind.INPUT_FILE,
                required=False, file_types=(("Excel or CSV", "*.xlsx *.csv"),),
                help_text="Leave blank if the month has no BOOK transactions.",
            ),
            ParameterDefinition(
                key="output_file", label="Save recon as", kind=ParameterKind.OUTPUT_FILE,
                default_factory=lambda: PROJECT_ROOT / "data" / "textbook_brokers" / f"{_previous_month_end():%Y-%m} TBB Recon.xlsx",
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="A new workbook is created. Existing files are never overwritten.",
            ),
        ),
    ),
    WorkflowDefinition(
        workflow_id="wf_mines_balance_recon", name="W&F - Banner Recon",
        description="Compare the combined Banner collections report with W&F principal amounts and returned accounts. Unisa verification files are omitted.",
        category="Accounts Receivable", primary_role="Collections",
        runner=_defer_runner("wf_mines_balance_recon", "run_wf_mines_balance_recon"),
        cancellable=True,
        production_warning="Reads the combined collections report from PROD Insights. W&F files must still be uploaded. Saves a reconciliation workbook without changing either system.",
        parameters=(
            ParameterDefinition(key="banner_file", label="Combined Banner collections report", kind=ParameterKind.INPUT_FILE,
                file_types=(("Insights export", "*.csv *.xls *.xlsx *.xlsm"),),
                help_text="Upload the complete W&F - Banner Recon report from Insights (including Total Balance)."),
            ParameterDefinition(key="wf_files", label="Williams and Fudge files", kind=ParameterKind.MULTI_INPUT_FILE,
                file_types=(("CSV or Excel files", "*.csv *.xls *.xlsx *.xlsm"),),
                help_text="Drop CSV, XLS, XLSX or XLSM files together; no manual conversion needed. Names route recognized reports to Collections or Returned tabs; other files stay separate."),
            ParameterDefinition(key="output_file", label="Save reconciliation as", kind=ParameterKind.OUTPUT_FILE,
                default_factory=_wf_recon_output,
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="Defaults to the current fiscal period in shared OneDrive. If blank, sync the W&F Quarterly Recon folder or choose an existing approved output folder."),
        ),
    ),
    WorkflowDefinition(
        workflow_id="graduate_contract_recon", name="1305 Graduate Contract Recon",
        description="Reconcile Workday 1305 activity to Banner feed documents and student detail. Creates a combined activity view and keeps the financial source rows.",
        category="Accounts Receivable", primary_role="Grad Contracts",
        runner=_defer_runner("graduate_contract_recon", "run_graduate_contract_recon"),
        cancellable=True,
        production_warning="Reads Banner activity from PROD Insights. Workday must still be uploaded. Saves a review workbook without changing either system.",
        parameters=(
            ParameterDefinition(key="workday_file", label="Trial Balance (1305)", kind=ParameterKind.MULTI_INPUT_FILE,
                file_types=(("Excel or CSV", "*.xlsx *.xlsm *.csv"),),
                help_text="Upload the transaction detail for account 1305. If you upload several files, use nonoverlapping date ranges.",
                report_settings=(
                    ("Company", "Colorado School of Mines"),
                    ("Ledger", "Actuals"),
                    ("Book", "Common Book"),
                    ("Year", "The year being reconciled"),
                    ("Ledger Account/Summary", "1305:Graduate Contract Receivable"),
                    ("Translation Currency", "USD"),
                )),
            ParameterDefinition(key="worktag_file", label="Find Journal Lines (Previously used worktags)", kind=ParameterKind.MULTI_INPUT_FILE,
                required=False, file_types=(("Excel or CSV", "*.xlsx *.xlsm *.csv"),),
                help_text="Optional. Upload one or more exports with Line Memo and Worktags.",
                report_settings=(
                    ("Company", "Colorado School of Mines"),
                    ("Year", "The year being reconciled"),
                    ("Period", "The period(s) being reconciled"),
                    ("Ledgers", "1631E:Graduate RA TA Tuition Account Fringe\n5893E:Fellowships"),
                )),
            ParameterDefinition(key="banner_file", label="Banner Activity by Date & Detail Code download", kind=ParameterKind.INPUT_FILE,
                file_types=(("Excel or CSV", "*.xlsx *.xlsm *.csv"),),
                help_text="Upload the complete Insights result for the same scope as Workday."),
            ParameterDefinition(key="start_date", label="Start date (inclusive)", kind=ParameterKind.DATE,
                default_factory=lambda: _previous_month_end().replace(day=1).isoformat(),
                help_text="Workday Accounting Date and Banner Feed Date are filtered independently to this range."),
            ParameterDefinition(key="end_date", label="End date (inclusive)", kind=ParameterKind.DATE,
                default_factory=lambda: _previous_month_end().isoformat(),
                help_text="Use actual boundaries for a period, quarter, fiscal year, or multiple years."),
            ParameterDefinition(key="detail_codes", label="1305 Banner detail codes (comma-separated)", kind=ParameterKind.TEXT,
                default="TPDT, TPLE, Z0LE",
                help_text="Defaults to TPDT, TPLE and Z0LE for this reconciliation. Add, change or remove codes as needed; at least one code is required."),
            ParameterDefinition(key="output_file", label="Save reconciliation as", kind=ParameterKind.OUTPUT_FILE,
                default_factory=_graduate_contract_output,
                file_types=(("Excel workbook", "*.xlsx"),), default_extension=".xlsx",
                help_text="Defaults to the current fiscal period in shared OneDrive. If the path is blank, connect to Mines OneDrive or choose an existing approved folder."),
        ),
    ),
)


def get_workflows() -> tuple[WorkflowDefinition, ...]:
    return WORKFLOWS


def get_workflow(workflow_id: str) -> WorkflowDefinition:
    for workflow in WORKFLOWS:
        if workflow.workflow_id == workflow_id:
            return workflow
    raise KeyError(f"Unknown workflow: {workflow_id}")
