# Student account holds and delinquency reports

## Current-term students with an account balance

[`current_term_account_balances.sql`](current_term_account_balances.sql) returns
one row per student actively registered in the current Mines term with a
positive net Banner account balance. All hold statuses are eligible, including
students with a `CO` collections hold.

- The database's current date selects Spring (`10`) through May 15, Summer
  (`55`) May 16 through July 15, and Fall (`80`) July 16 through December 31,
  using the calendar year in the term code. These are the
  [Mines Banner term rules](../../../config/institutions/mines/banner_terms.json).
- Active registration means at least one `SFRSTCR` course in that term whose
  status has `STVRSTS_INCL_SECT_ENRL = Y`. Multiple qualifying courses still
  produce one account row, and zero-credit courses count when Banner includes
  them in section enrollment. This follows the registration rule from the
  [prior-term nonpayment review](https://github.com/JoshuaKosakowsky/HigherEd_Automation/pull/48).
- `Account Balance` adds posted charges and subtracts posted payments/credits
  using `TBRACCD_AMOUNT` and `TBBDETC_TYPE_IND` across all Banner activity,
  including older and future terms. Signed reversals retain their signs.
  Only balances greater than zero after rounding to cents qualify. A missing
  amount or a missing, unknown, or duplicate detail-code classification
  prevents qualification because the net balance cannot be established.
- The result shows CWID, first and last name, registration term, account
  balance, and preferred phone, sorted by largest balance first. Identity and
  contact fields are blank if a unique current `SPRIDEN` identity with a CWID
  cannot be found.
- `Preferred Phone` follows the [delinquent student accounts phone rule](#past-due-amount-and-contacts).
  It uses the highest-sequence nonblank primary (`Y`) `SPRTELE` number,
  excluding inactive (`I`) records. NULL status is treated as active and NULL
  sequence sorts last. Number, area code, and extension break ties. The report
  includes area code and extension when available and keeps students whose
  preferred phone is blank.

| Synthetic case | Result |
| --- | --- |
| Current Fall registration, $600 prior-term charge, $200 payment in another term, active CO hold | Included with a $400 account balance |
| Qualifying student with two active primary numbers, a newer inactive number, and a non-primary number | One row with the highest-sequence active primary number |
| Qualifying student with only non-primary numbers | Included with a blank preferred phone |
| Current Fall registration, $100 charge and $100 credit across terms | Excluded because the net balance is zero |
| Fall waitlist only or Spring registration only, $200 account balance | Excluded because there is no active Fall registration |

Run the SQL as a native Banner Insights question with no parameters. To add the
phone column to an existing saved Insights question, replace its SQL with the
updated file contents.

The app's **Connections → Holds — Current-term students with an account balance**
uses the same SQL. It checks the report row numbers and count while fetching pages,
then removes those two technical columns from the Excel export. For first use,
run [`validate_hold_schema.sql`](validate_hold_schema.sql) and compare sample
registrations, balances, and preferred phones with Banner, including a student
with a CO hold. For a due-date-based amount and CO exclusion, see the separate
[delinquent student accounts report](#past-due-amount-and-contacts).

## Prior-term nonpayment review

Use [`prior_term_nonpayment.sql`](prior_term_nonpayment.sql) to review active
registrations for possible nonpayment drops. Enter the Spring (`YYYY10`) or
Fall (`YYYY80`) semester being reviewed, even if it has not started. The report
uses the latest available registration and payment data. It does not drop
students or update Banner.

The original [issue #57](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/57)
and [PR #48](https://github.com/JoshuaKosakowsky/HigherEd_Automation/pull/48)
describe the earlier seasonal limits. This review now checks **every earlier
term** because unpaid charges can survive several registration cycles. The
two columns below replace the seasonal balances and `Prior Balance Owed`.

- **Current Charges** shows the remaining charges for the selected semester.
  This amount can be zero. Current charges alone never qualify a student.
- **Past Charges** totals remaining charges from all earlier six-digit Banner
  terms, including summers. Future charges are excluded from both columns.
  An undated posting, such as `000000`, cannot establish prior debt.

Active registration requires at least one `SFRSTCR` course with
`STVRSTS_INCL_SECT_ENRL = Y`. Count distinct CRNs, including zero-credit
registrations. A waitlisted, dropped or withdrawn section does not count
when Banner excludes its status from section enrollment.

For each source term, sum signed remaining `TBRACCD_BALANCE` on charges
(`TBBDETC_TYPE_IND = C`), round to cents and floor credits at zero. Applied
payments already reduce the original charge, even if posted to another term.
A negative remaining payment balance in any term sets `Unapplied Payment Found`
for manual review. The report does not assign that payment to a charge.

A student must have positive **Past Charges** and a positive **all-term net
account balance** when both are known. This separate account check prevents
a fully offset account from appearing because an old charge is still open.
It sums posted `TBRACCD_AMOUNT` for charges minus payments across all activity,
including future and undated postings, preserving reversals and rounding the
result to cents. A known zero or negative account balance always excludes
the student. A known zero past balance also excludes them.

Missing charge balances or ambiguous detail codes leave the affected charge
column blank. A missing posted amount or unknown or duplicate classification
makes the account net uncertain. When either eligibility amount is unknown and
the other does not rule out the student, keep the row with **Review Notes**.
Verify these rows in Banner before any drop decision. The notes also flag
incomplete current charges and missing or duplicate current identities.

Active holds are context only. The report lists distinct `SPRHOLD` codes with
a start date through today or blank and an end date strictly after today.
There are no separate due-date, hold, aid, sponsorship or payment-plan exclusions.

| Synthetic case for registration in `202710` | Result |
| --- | --- |
| $500 current, no prior debt, $300 future | Excluded |
| $500 current, $25 from `201080` | $500 current and $25 past |
| $500 current, $50 from `202680` and $10 from `201080` | $500 current and $60 past |
| No current charges, $0.01 from `202655` | $0 current and $0.01 past |
| $100 open from `202680`, $100 unapplied payment, nothing else | Excluded because the net is zero |
| Same $100 charge and payment plus $50 current | $50 current and $100 past with a payment warning |
| Missing prior charge balance, positive account net | Blank past amount and a review note |
| Waitlist only, $100 prior debt | Excluded |

### Publish in Insights

1. In the intended Banner Insights database, open **New → SQL query** and run
   [`validate_hold_schema.sql`](validate_hold_schema.sql). Confirm the report's
   `SFRSTCR`, `STVRSTS`, `TBRACCD`, `TBBDETC`, `SPRIDEN`, and `SPRHOLD` columns
   are `FOUND`. Use the same database for the report.
2. Create a native SQL question or update the existing saved question with the entire
   [`prior_term_nonpayment.sql`](prior_term_nonpayment.sql) file. Keep the
   `{{registration_term}}` placeholder unquoted in the SQL editor.
3. In the Variables panel, set `registration_term` to **Text**, use an input
   box, and label it **Registration term**. Leave the default blank and keep
   **Always require a value** off if shown. That toggle forces a default, while
   the SQL placeholder itself requires an entry. Enter six digits, for example
   `202680` or `202710`. Invalid and unsupported terms return no rows.
4. Run in TEST where available. Compare course status, prior charges, recent
   application of payments, and hold dates against Banner for representative
   cases. Save the table as **Prior-term nonpayment review** in the approved AR
   collection. Use its existing staff permissions.
5. Keep `Report Row Count` in the SQL. When downloading directly from Insights,
   compare that value to the exported data-row count to detect a capped export.
   Recheck current registration and payment application in Banner before taking
   action, allowing for Insights replication delay. The query is read-only.

See the editor and widget documentation for the Insights controls.
[Native SQL editor](https://www.metabase.com/docs/latest/questions/native-editor/writing-sql) ·
[Filter widget settings](https://www.metabase.com/docs/latest/questions/native-editor/filter-widgets)

### Run in the app

Open **Connections → Holds — Prior-term nonpayment review**, choose **TEST**
or **PROD**, enter the six-digit Spring or Fall Banner term, and select **Run
selected query and save Excel**. This is an administrator export. The app
runs the repository SQL directly and checks the result count before saving a new
workbook. It retries capped results in ordered pages and removes the count
column before saving. Publishing the Insights question is independent of app setup.

## Term balances > 0 and no AU hold

From **0.26.0**, `term_balances_no_au.sql` reports the current and two previous
terms, one row per student/positive term, excluding AU holds ending after today.
It retains term charges minus payments, shows the all-term account balance,
and flags cross-term credits without allocating them. Review accounts have
blank 1.5% fee-inclusive projections. PP accounts remain included; unknown
financial data remains visible as review exceptions. The app uses the existing
administrator Connections picker and complete-result workbook export.
See [rules, synthetic examples and first-run checks](term_balances_no_au_README.md).

## In-house collections

Run [`in_house_collections.sql`](in_house_collections.sql) as a standalone
Banner Insights question with no parameters. It returns one row per student
account when **at least one of the three displayed terms is positive** and
**the full account balance is positive** after rounding to cents. A credit
outside the window can completely offset a displayed debt.

- The database date selects the current Mines term and the previous two,
  including Summer, using the [Mines calendar](../../../config/institutions/mines/banner_terms.json).
  Each term code appears next to its balance, oldest first. December 2026
  shows `202610`, `202655`, `202680`. January 2027 shows `202655`, `202680`, `202710`.
- As in the [outreach report](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/59),
  any student history qualifies, including former students. Any `CO` hold
  record excludes the student, regardless of dates. Other holds, registration
  and charge due dates do not restrict this list.
- Each term uses [posted charges minus payments](term_balances_no_au_README.md#financial-rules-and-cross-term-review)
  with reversal signs preserved. No activity displays zero. Credits remain
  negative in their posted terms. **Account Balance** uses all postings,
  including older and future terms, summed before rounding. A missing amount
  or missing, duplicate or unknown detail type excludes the account because
  its balance cannot be verified.
- Review payment application in Banner before outreach. The term columns
  show where activity posted and do not allocate a credit to a specific debt.
  Use **Account Balance** for the net amount owed across all terms.
- [Preferred contacts](#past-due-amount-and-contacts) are optional. If there
  is no unique current identity with an ID, identity and contact fields stay
  blank. **Comments** starts blank in each export. Notes entered in Excel
  stay in that workbook.

| Synthetic example for a December run | Result |
| --- | --- |
| Fall charge of $100, prior-year credit of $100 or more | Excluded because the account is paid or in credit |
| Fall charge of $100, prior-year credit of $75 | Included with $100 in Fall and $25 overall |
| Spring credit of $60, Summer charge of $10, next Spring charge of $200 | Included with $10 in Summer and $150 overall |
| Debt only in next Spring | Excluded because none of the displayed terms is positive |
| Positive Fall and account balances, expired CO hold | Excluded because of CO history |

Before first use, run [the schema check](validate_hold_schema.sql) and compare
fully offset and partially offset accounts with Banner in TEST.

## Collections demographic and academic profile

`collections_student_profile.sql` is the shared Insights/app report for all
historical CO hold date pairs, with hold status and academic context from
the term containing each CO start date. It includes demographics, term-effective
program/major/level, credit load, prior GPA/standing and reconstructed class.
From patch 0.25.2, Admissions (FGA) and FAFSA (FGF) have separate first-generation
indicators: each is Yes when its code is in the CO term's effective attribute
set and Unknown otherwise. Later outcomes are labeled. Patch 0.25.4 removes
redundant metadata/raw-code/review columns and displays the two CO term
boundary dates as YYYY-MM-DD. Run `validate_collections_profile_schema.sql` and
`inspect_collections_profile_codes.sql` before local acceptance. See
[field definitions, first-generation indicators and acceptance checks](collections_student_profile_README.md).
App 0.25.0 exposes it through the administrator-only Connections report picker.

From patch 0.25.3, `validate_collections_profile_indicators.sql` provides a
standalone aggregate-only Insights check: a total plus the four FGA/FGF
combinations, counts of indicator/effective-term mismatches, and counts of
missing context. It returns no student identifiers. See the report guide for
interpretation and refreshing the embedded report after source changes.

## W&F - Banner Recon (collections tracking)

`collections_tracking.sql` supports analyst reconciliation of accounts formally
sent to the collections agency, identified by a `CO` hold whose to date is
strictly after the database's `CURRENT_DATE`. Codes are trimmed and matched
without case sensitivity; comparisons ignore time of day. Holds ending today
or with NULL end dates do not qualify. There is no from-date cutoff: even a
future-start hold qualifies under the requested end-date rule.

The owner requested all qualifying accounts, including zero and credit balances,
with one row per student using the latest qualifying from date. NULL from dates
rank last; equal from dates use the latest to date. Exact duplicate holds yield
the same displayed values. The report uses current SPRIDEN identities
(`SPRIDEN_CHANGE_IND IS NULL`), assumed unique per PIDM. There is no enrollment
or SGBSTDN filter; the qualifying CO hold defines the account population.

Output (0.27.3): `CWID`, `Last Name`, `First Name`, `CO Hold`, `TO Hold`, `Has SSN`,
`CO From Date`, `CO To Date`, `Current Account Balance`, `WOFF`, `BDRC`,
`Total Balance`. Latest Feed Date is no longer selected. The balance uses the
delinquency report's all-term charges-minus-payments method with TBBDETC types
C/P, signed reversals and rounding to cents. Future terms are included. Unknown
detail types, missing amounts or no transactions leave the balance blank while
retaining the account; a blank is not a known zero. Transaction feed dates do
not restrict the population or balances.

From 0.23.4, [issue #15](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/15)
combines W&F's Banner sources in this query. The owner clarified during
implementation: retain active CO accounts only, and sum signed posted Amount
for WOFF/BDRC. TO holds use the same end-date rule as CO and add an indicator
without adding rows. WOFF/BDRC include all dates and signed reversals, without
using remaining Balance. No matching code activity is zero when transactions
exist; unknown amounts stay NULL. Total Balance is Current Account Balance +
WOFF + BDRC; a NULL component leaves it NULL. No-transaction accounts stay blank.

Example: charges 500, WOFF payment Amounts 125 and -25, BDRC payment 50 give
Current Account Balance 350, WOFF 100, BDRC 50 and Total Balance 500. Duplicate
TO holds cannot multiply those totals. TO-only and WOFF-only accounts without
qualifying CO remain outside the population. This replaces the old hold-only
export schema; saved Insights questions must be updated before manual upload.

Run `validate_hold_schema.sql` first.
Paste the SQL into a native Insights question, or choose **Connections →
Holds — W&F - Banner Recon** in app 0.23.4 with administrator access. No
parameters are needed. The app reuses TEST/PROD connection controls, rejects
incomplete API results using `Report Row Count`, removes that internal count
from the workbook, and preserves existing files. Both CO date columns export
as real Excel calendar dates. Publishing a saved Insights question is separate.
App 0.19.1 preserves far-future hold dates such as 9999-12-31 as real Excel
dates; these exceed pandas' default timestamp range. Invalid dates still stop
the export without saving a workbook.

Synthetic acceptance examples (today = 2099-10-02):

- CO ending 2099-10-03 qualifies; ending 2099-10-02, even at 23:59, does not.
- Two qualifying CO holds starting January 1 and March 1 yield March 1's dates
  once, without multiplying the balance. A newer expired hold does not win.
- Charges 100, charge reversal -25, payment 20 and payment reversal -5 produce
  60, including across terms. Balances 0 and -50 remain in the output.
- A qualifying hold with no transaction rows remains with blank balances; an
  unknown detail type leaves balance blank for reconciliation.

Tests execute the actual SQL in SQLite with date syntax and the clock adapted,
and exercise the mocked app export. Before operational use, validate native
PostgreSQL execution and reconcile balances against TSAAREV and dates against
SOAHOLD, including duplicates, paid accounts and blanks. Confirm unique current
identities and detail-code definitions. Insights replication delay still applies.
The existing delinquency outreach report's any-CO exclusion is unchanged.

## TSAACCT delinquency codes and current balances

Run [`tsaacct_delinquency_balances.sql`](tsaacct_delinquency_balances.sql) as a
native Banner Insights question with no parameters. The AR Analyst / Collections
Specialist can review every nonblank TSAACCT delinquency code alongside the
account's current net balance ([#92](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/92)).
The query reads `TAISMGR.TBBACCT.TBBACCT_DELI_CODE`, the same field used for
[RH](#rh-delinquency-review). It includes new codes automatically. Student
history, enrollment, dates, other holds and balance sign do not limit the list.

Each row shows **CWID**, **Last Name**, **First Name**, **Delinquency Code**
and **Current Account Balance**. Codes are trimmed, uppercased and sorted by
code, then name and CWID. Repeated copies of a code on one account collapse
to one row. Different codes on the same account each show its full balance.
Count that balance only once when totaling accounts. Identity fields stay
blank if there is no unique current SPRIDEN record with a CWID.

As in the [current-term report](#current-term-students-with-an-account-balance),
the balance adds posted charges and subtracts payments across all terms,
including future terms, preserving reversal signs and rounding to cents.
No transactions, a missing amount or an unknown or duplicate detail-code
classification leaves the balance blank. A zero shows a net zero balance.
Use Banner to verify payment history, due dates and collection eligibility
before taking action.

| Synthetic example | Expected result |
| --- | --- |
| Null, empty or whitespace-only code | No row |
| Both ` rh ` and `RH`, $100 charge and $100 payment in another term | One RH row with $0.00 |
| New code Z1, $100 charge and $125 payment | Z1 with a $25.00 credit (−$25.00) |
| Code Z2 with no transaction history | Z2 with a blank balance |

Before first use, run [`validate_hold_schema.sql`](validate_hold_schema.sql)
and compare sample codes and balances against Banner in TEST.

## RH delinquency review

`rh_delinquency.sql` returns every student whose account has
`TBBACCT_DELI_CODE = RH`, using the same source as the refund workflow.
Codes are trimmed and matched without case sensitivity. This is the account
delinquency field, separate from `SPRHOLD` hold records. No SPRHOLD record,
positive balance, transaction history, or current enrollment is required.
Former students qualify through any `SGBSTDN` record. Other holds, including
CO and PP, do not exclude students from this manual RH review.

Output has one row per current student identity: `CWID`, `First Name`,
`Last Name`, `Delinquency Code`, and `Account Activity Date`.
Only `SPRIDEN_CHANGE_IND IS NULL` identities are used. Multiple student-history
or RH control records do not multiply students; the latest activity among RH
control rows is displayed as a date without a time component. Excel exports
store it as a real date cell rather than text.
Missing activity dates remain blank and do not exclude students.

There is **no date cutoff**. The available `TBBACCT_ACTIVITY_DATE` records
account maintenance and does not establish when RH was assigned. Filtering it
as an RH start date could omit older holds after unrelated account changes.
Review the date as context only; confirm RH age and disposition in Banner.
The report does not remove RH or change Banner.

### Publish and run

1. Run `validate_hold_schema.sql` and resolve MISSING fields, including the
   three TBBACCT fields required by this report.
2. Paste `rh_delinquency.sql` into a native Banner Insights question named
   **RH delinquency review**. No variables or date/term inputs are needed.
3. Save in the staff AR collection and grant intended staff view/run access
   through existing Insights permissions, as for the wrong-term payment report.
4. Reconcile RH, non-RH, former-student, and missing-date examples against
   Banner before operational use. Allow for Insights replication delays.

Administrators can also choose **Connections → Holds — RH delinquency review**,
select TEST or PROD, and save a new `.xlsx` workbook. This reuses the existing
connection and export setup, rechecks administrator access before authentication,
and preserves existing files. No new workflow permissions are needed.

The SQL includes `Report Row Count`, counting the full result before API caps.
Compare this with exported rows when running in Insights. The app validates
the count and removes that internal column from Excel. It retries capped
results in ordered pages and rejects incomplete results without saving.
An empty result means no qualifying students in the replicated data.

## Delinquent student accounts outreach

Run `validate_hold_schema.sql` in Banner Insights first and confirm every field
is `FOUND`, then run `deliquent_student_accounts.sql`. Both queries are read-only.
The report returns `CWID`, `First Name`, `Last Name`, `Amt`, `Past Due Amt`,
`Preferred Email`, `Preferred Phone`, and `Hold`, with the largest net balance first.
The filename retains the requested spelling, `deliquent`.

In the app, open **Connections**, select TEST or PROD, choose
**Holds — Delinquent student accounts**, and click **Run selected query and
save Excel**. No term input is required. Choose an approved workbook destination;
an existing workbook will not be overwritten. This uses the existing
administrator-only Insights export access.

This list supports outreach about upcoming late fees or collections. Accounts
with any `CO` hold record are excluded because they are already in collections
and should not receive these delinquency communications.
Accounts with PP holds are included for manual review. Transact errors affecting
payment arrangements cannot be determined from this Insights report, so a PP
hold alone does not establish whether a student should receive a message.

## Population and balance

- An account must have an `SGBSTDN` record. Former students are included;
  current enrollment is not required. Sponsor and other nonstudent accounts
  without student records are excluded.
- The current identity is the `SPRIDEN_CHANGE_IND IS NULL` row.
- `Amt` is `TBRACCD_AMOUNT` for charges (`TBBDETC_TYPE_IND = 'C'`) minus
  payments/credits (`'P'`), across **all terms**, including future terms.
  Negative amounts retain their sign so reversals offset the original posting.
- Only a net balance rounded to cents greater than zero qualifies. This does
  not select every unpaid charge or every positive term independently. A credit
  in another term offsets debt, and fully offset accounts are omitted.
- Missing amounts, unmatched detail codes, and types other than `C`/`P` exclude
  the entire account rather than producing an incomplete amount. This means
  the report is not exhaustive if such data exists; review those accounts
  separately before relying on it operationally.

## Past-due amount and contacts

`Past Due Amt` sums positive remaining `TBRACCD_BALANCE` values on charge
transactions whose `TBRACCD_DUE_DATE` is strictly before today. Charges due
today or in the future, fully paid charges, and payment rows are not included.
This uses remaining balances rather than original charge amounts to avoid
counting charges already paid. Date comparisons ignore time of day.

The value is NULL (blank) if any charge has a missing balance, or any positive
remaining charge has no due date. A known zero past-due amount displays zero.
The account still appears if it meets the original balance and hold rules;
there is no new requirement that `Past Due Amt > 0`.

This is a transaction-based past-due amount and depends on Banner payment
application. Unapplied payments or credits can leave overdue charge balances
larger than the net `Amt`; the query does not invent a credit allocation or cap
the value. Reconcile this with Banner before using it to determine eligibility.
The ODS aging reports use their own population/date filters, so their totals
need not match this student-only report without aligning those definitions.

`Preferred Email` selects a nonblank, active (`A`), preferred (`Y`) GOREMAL
address. University (`UNIV`) email takes priority among qualifying records,
then latest activity (NULL dates last), then address/type to resolve ties.
An active preferred address of another type is used if no preferred university
address qualifies. There is no activity-date cutoff.

`Preferred Phone` selects a nonblank primary (`Y`) SPRTELE number whose status
is not inactive (`I`), following the loan reports' treatment of NULL status as
active. Highest sequence number wins, with number/area/extension breaking ties.
Area code and extension are included when available. Non-primary numbers are
not substituted. Missing qualifying contacts display NULL without dropping the
student; ranking contacts before joining preserves one row per account.

Oldest due date is omitted because the existing aging reports cover aging.

## CO exclusion and PP review indicator

Any `SPRHOLD` record with hold code `CO` excludes the account, regardless of
start/end dates, including expired, future-dated, or NULL-dated records. This
implements the collections exclusion without inferring eligibility from CO
dates. Hold codes are trimmed and matched without case sensitivity.

A PP hold is active when its start date is today or earlier (or NULL) and its
end date is **strictly later than today**, using the database's `CURRENT_DATE`.
Dates are cast to `date`, ignoring time of day. `Hold` displays `PP` when at
least one active PP record exists; otherwise it is NULL (blank). Other hold
codes are not displayed. PP accounts remain in the output for manual review
against Transact before deciding whether outreach is appropriate. Multiple
holds cannot duplicate students because the PP indicator uses `EXISTS` and
the CO exclusion uses `NOT EXISTS`. An account with both PP and CO is excluded.

A hold ending today is not active under this requested rule. A future-start PP
hold is also not active, even when its end date is later. A NULL end date does
not satisfy `> CURRENT_DATE`; confirm whether local Banner practice treats NULL
as indefinite before relying on the PP indicator.

## Operational review and useful additions

Compare sample `Amt` values with TSAAREV and hold dates with SOAHOLD, including
cross-term credits, reversals, expired holds, future-start holds, and holds ending
today. Confirm that one current SPRIDEN row exists per PIDM and detail codes are
unique in TBBDETC. Insights refresh lag can make the list stale; recheck the live
balance and holds before taking action. A balance owed does not necessarily
mean it is due or eligible for a PP hold.

Validate sample past-due amounts, preferred contacts, and the local meanings of
contact indicators as well. Validate the institution's hold eligibility rules
before turning this review list into an action list. Despite the report name,
a positive net account balance alone does not establish delinquency.

Synthetic tests execute the report in SQLite with only date casts adapted to
SQLite's `date()` function and a fixed run date. They verify selection logic;
they do not replace live PostgreSQL schema and Banner reconciliation checks.
