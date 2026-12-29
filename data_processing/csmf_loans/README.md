# CSMF Recon

The **Assistant Bursar → CSMF Recon** workflow (`csmf_loans`) reads
Workday files, prepares loan activity, and saves FY opening balances. It does
not complete a reconciliation. The owner confirmed this scope in
[parent #24](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/24),
[source/storage #25](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/25),
and [output #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44).

## Inputs and run review

- Select one **fiscal ending year**. FY2027 is July 2026–June 2027. The default
  follows the previous calendar month, including June's FY when run in July.
- Upload **Find Journal Lines - GA**, including every month that should appear.
  All source activity comes from this file. Previous outputs are never inputs.
  The importer handles one FY per run; a relevant line from another FY is reported rather
  than silently dropped or combined with the wrong opening balance.
- Upload **Trial Balance** on first use of that FY or when updating any opening
  balances. A file may contain just one project. Otherwise leave this input
  empty to reuse the shared saved balances.
- **Save CSMF workbook as** defaults to the workstation's current fiscal
  period in shared Mines OneDrive. You can choose an existing approved
  folder and a new `.xlsx` filename.
- **Review & run** displays the selected FY, all seven balances (including
  blanks), each project's actual upload date, and which values come from the
  new upload or saved data. It also shows the latest upload's filename/date.
  Cancelling review makes no storage changes.

As of 0.30.36, a run in November 2026 files the workbook here:

```text
%OneDriveCommercial%\GRP-Bursar Office - General\Y-Brswork\External Partners\CSM Foundation\FY27\P05 - November 2026
```

Filing uses the workstation date, with July as P01 and the fiscal year
named for its ending year. Sync the shared CSM Foundation folder first.
The workflow creates missing fiscal year and period folders when running.

No Banner/Insights login or TEST/PROD choice is needed. Existing Access Management
controls apply: administrators can see the workflow; grant `csmf_loans` to an
appropriate existing staff view without replacing the deployed access policy.

## Source formats and exact values

XLSX, XLSM and UTF-8 CSV are supported. The shared report reader detects headers
in the first 30 rows and requires exactly one matching worksheet. Columns are
matched by normalized header, not fixed positions. Sources are never modified.

Journal headers: **Project, Ledger Account, Journal Number, Accounting Date,
Source** (or **Journal Source**), **Line Memo, Ledger Debit Amount, Ledger Credit
Amount**. Line Memo becomes Description. Dates determine periods and ordering.
No repeated monthly section blocks or row deduplication are applied.

Trial Balance requires **Worktags** and **Debit Amount**. Accounting Date is
optional and is not the cache timestamp or selected FY authority. The user
selects the correct FY. Extract the exact `Project: 694511` token from, for
example, `Fund: 32 Other tags <br> Project: 694511 Parson Loan`. HTML breaks,
newlines and other tags do not change project matching. Loan-name spelling is
not used. Owner feedback from the first R1 run established the following rules
in 0.30.2, superseding the initial complete-upload requirement in #25:

- A loan may be omitted from the upload. Keep its saved value and original
  date/source, or leave it blank if no balance has ever been supplied.
- An included project with an empty/null **Debit Amount** explicitly sets that
  project's balance to blank. Empty cells, whitespace and literal `null`/`NULL`
  are accepted. A numeric zero remains a supplied zero, distinct from blank.
- Update only projects actually included in the upload. A one-project update
  does not erase other loans or change their dates/sources, and never affects
  another FY.
- Duplicate rows for one project and invalid nonblank amounts remain errors.
  The upload must contain at least one configured loan row; unrelated or empty
  reports do not update the saved file.

Bruce (694516) is still reconciled because collections may occur even though
the loan has not been used for a long time. Its missing opening balance must
not block processing or remove its tab/activity. The same omission/blank rules
apply to every configured loan.

Amounts use exact cents during parsing. Journal activity preserves the original
debit/credit value and identifies its origin. In 0.30.8, the owner reported
confirmation from their supervisor that **every Debit must have its sign
reversed in Adjusted Amount; every Credit keeps its original value**. This
supersedes the earlier restriction to SIS disbursements. The source column,
rather than account, Source or section, determines the adjustment. It applies
to payments, payables, interest, fees, unclassified/Other activity and footnotes.
A debit of 100.00 becomes -100.00; a debit of -5.00 becomes 5.00. Credits of
100.00 and -5.00 remain 100.00 and -5.00. Zero stays zero.

**Beginning Balance of the FY** already follows the Debit rule introduced in
0.30.4: a 1,000.00 opening balance becomes -1,000.00, and -25.00 becomes 25.00.
Apply this once; do not negate the adjusted balance again. Blank stays blank.
Amount, Debit/Credit, saved FY values, preview, Opening Balances snapshot and
raw source sheets retain their original values and origins.
Adjusted Amount remains editable in Excel, and subtotal SUM formulas update
from those cells. Reusing saved balances applies the sign flip to the output
once per run; it never negates the saved balance itself.
A line with two nonzero amount columns is rejected instead of netted. For a
zero line, one amount column must identify its origin; two zeros or two blanks
are ambiguous. Source strings beginning with `=` remain literal text.

## 1621 classification and signs

Owner clarification for 0.30.5 defines these rules for account **1621**
(LT Loan Receivable - Student), superseding the blanket deferral in
[output #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44).
The table includes the confirmed 0.30.8 sign rule:

| Source | Debit/Credit | Section | Activity label | Adjusted Amount |
|---|---|---|---|---|
| SIS | Debit | Loan Activity | Loan Disbursement | Opposite sign of Amount |
| SIS | Credit | Loan Activity | Loan Reversal | Same value as Amount |
| Contains Journal (`*Journal*`) | Debit / Credit | Payment | Payment | Opposite sign / Same value as Amount |
| Any other or blank source | Debit / Credit | 1621 — Unclassified | 1621 — Unclassified | Opposite sign / Same value as Amount |

Match Source case-insensitively after trimming surrounding whitespace. SIS is
an exact match; `SIS Import` stays unclassified. Journal may appear anywhere,
as in `Manual Journal` or `Journal Import`. Do not infer classifications from
the memo. The source rule distinguishes loan disbursements/reversals from
payments; Debit/Credit identifies the kind of SIS loan activity.

Classification does not override the common Debit/Credit sign rule. Unmatched
1621 sources remain visible with that same rule, and the completion message
reports their count for review.

## Workbook

The workbook opens on **CSMF Payable - JR1XXXXXXXXX**, followed by
**CSMF Receivable - JR1XXXXXXXXX**, **Current Period Activity**, and
**Current FY Activity**. The seven loan worksheets follow in this order:

| Project | Worksheet |
|---|---|
| 694511 | Parsons - 694511 |
| 694512 | Combined - 694512 |
| 694513 | CSM Board - 694513 |
| 694514 | Welch - 694514 |
| 694518 | Lewis - 694518 |
| 694521 | Pearson - 694521 |
| 694516 | Bruce - 694516 |

Rows 1–6 contain the report and column headers and stay visible when scrolling
down. All columns scroll horizontally. The Period value in B4 shows the
same **Activity through Pxx** on all seven loan tabs, based on the latest
Accounting Date in the GA upload for the selected FY. A loan with only
prior-year footnotes shows the same upload period as the other loans.
Row 7 is the FY opening balance,
row 8 its subtotal, and row 9 is blank. The group and section headings are
left-aligned. See the
[December 8 layout request in issue #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44#issuecomment-7529203834).

- **Current FY Loan Activity** groups **Principal**, **Interest**, **Late Fees**,
  and **Loan Disbursements/Reversals**, in that order. Principal interleaves
  1621 **Payment** lines and matched **Record AP - 2881** debits in date order.
  **Payment Total** adds both. **Current FY Loan Subtotals** adds Payment Total,
  Interest on loans Total (5909R), Late fees on loans Total (8309R), and
  **Record AR - 2881 Total**. The last block starts one blank row below
  the late fees subtotal. It interleaves SIS disbursements and reversals with
  matched **Record AR - 2402** and historical **Record AR - 2881** booking
  credits in date order. A disbursement of
  100, reversal of 10 and Record AR credit of 90 net to zero in that block.
  For example, 300 in principal, 30 in interest, and 5 in late fees sum to
  335 until matching debits of 300, 30, and 5 bring the subtotal to 0.00.
- **Mines & Foundation Payments** starts with **Mines Payables** (2100 and
  2402) and then **Mines Receivables** (1382). **Mines & Foundation Payments
  Subtotal** adds those two subtotals. The summaries use the SIS lines for
  principal and the 1382 lines for AR.
- **Activity for Review** groups **1621 — Unclassified**, remaining **2881**
  activity (including **Review AP — 2881**), and **Other ledger activity —
  review** before **Loan Total**.
  When prior-year activity exists, **Prior FY Loan Activity** follows Loan Total.

Transactions sort **newest to oldest** by Accounting Date within their
sections. Same-date rows retain ascending journal number and original
source-row order as tie-breakers. Activity labels distinguish 2100 and 2402.
The original Memo remains available for review, including any `+` cue.
When no opening value is supplied, its Amount, Debit/Credit and Adjusted Amount
cells remain blank. The opening subtotal formula stays blank until Adjusted
Amount contains a number; it does not turn an unknown balance into zero.

Each detail section ends with its own Adjusted Amount subtotal.
An empty section uses the same sum formula against an existing blank row, so
the subtotal calculates to zero without a placeholder transaction. Each
configured loan gets a tab even when it has no journal activity. Unknown
accounts for a configured loan appear in **Other ledger activity — review**
instead of being lost. Non-configured projects stay in the source tab with
their import status. A file with no usable configured-loan activity is rejected.

**Loan Total** appears after the last section on every loan worksheet. Its
Adjusted Amount formula adds Beginning Balance Total and each activity section
subtotal exactly once, including unclassified and Other activity when present.
The two group subtotals provide separate review figures above Loan Total.
It updates when Adjusted Amount detail cells are edited. Empty sections
contribute zero; a blank opening subtotal is ignored, leaving the total of
available activity without filling in the missing opening balance.

The final two sheets are hidden and can be unhidden for review.
`Journal Lines` follows the loan worksheets and preserves the GA columns,
source values, and import status in single-line rows. `Opening Balances`
is the final tab. It records each project's value, original upload timestamp,
and source filename, including those retained from older Trial Balance uploads.

Both activity sheets keep rows 1–5 and columns A–C visible while scrolling.
Rows 6–12 follow the loan tab order, with totals on row 13. Darker shading
highlights the period totals in I and M and the FY net amounts in P and S.
See the [December 17 layout request in issue #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44#issuecomment-7821342973).

### Current Period Activity

The default **Use current reporting month** option uses the UTC run date
to select the reporting month. Days 1–10 select the previous calendar month.
Day 11 onward selects the current month. For example, at 00:15 UTC on
December 11, 2026, **D2** shows **December 2026** beside **Reconciliation
month** in A2:C2, even where the local date is still December 10. H2 gives
the period (P06) or explains why activity is unavailable.

**Look for any outstanding balance** uses the latest valid Accounting Date
in the GA upload for the selected FY. **D2** displays its month
and year. For example, if the latest uploaded date is November 30, 2026, a
December run displays **November 2026** in catch-up mode, and every loan
tab shows **Activity through P05** in both modes. Rows excluded from the
reconciliation can establish the upload period for that FY. See the
[December 16 date request in issue #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44#issuecomment-7781061250).

- **Loan Balance** adds raw 1621 debits minus credits before the selected month
  to the FY opening balance. An October SIS debit of 100 against a FY opening
  of 1,000 makes the November beginning balance 1,100.
- **AP** shows period payments, 5909R interest and 8309R late charges.
  The interest and late-charge amounts use the collection activity labels
  and exclude AP transfer offsets.
  **Total Due to Foundation** adds those three displayed amounts for each
  loan. For example, November payments of 20, interest of 9 and late charges
  of 4 produce a total of 33 even when October also had interest.
- **AR** shows unclassified 1621 activity in **Adjustments/Reclass** and
  SIS disbursements and reversals in **Loan Activity (Net)** for the period.
  Adjustments/Reclass is zero when no unclassified 1621 activity contributes.
  **Loan Activity (Net)** displays disbursements as positive and reversals
  as negative, so net disbursements increase the amount due from the Foundation.
  **Total Due From Foundation** adds the two displayed amounts with their
  existing signs. For example, an unclassified credit of 3 and a SIS
  disbursement of 60 show as 3 and 60, for a total of 63.
- **Pending Items** compares raw and adjusted 1621 principal through month-end.
  Expected Ending Principal is in D, GL Principal in F, Variance in G, and
  Notes / Outstanding Items in H–M.
  The tab identifies a selected period with no uploaded activity. If the
  report month falls outside the uploaded FY, it identifies both fiscal
  years and leaves the period amounts blank.

### Outstanding journal drafts

**Look for any outstanding balance** uses all uploaded periods of the selected
FY to fill the existing F–I and M amount cells on **Current Period Activity**.
These cells sum the relevant Adjusted Amounts on each loan tab. The entries
in K and L and the journal draft memos follow the reporting month in D2.

- The payable draft sums posted `Manual Journal` collection credits with a
  memo starting `Unisa pmt` and deducts matched, posted payable debits by ledger
  account. A posted 2402 payable is already booked, including when its 2100
  payment is still pending.
- The receivable draft adds posted SIS disbursements and reversals and deducts
  posted 1382/2402 bookings and historical 1382/2881 bookings. CashNet receipts
  are part of FY AR activity. The catch-up amount uses the booking itself.
- At export, a flagged or unposted booking, or a negative remainder, marks the
  affected amount **Review** on Current Period Activity and its journal draft.
  Prior-year footnotes retain their existing treatment.

For example, posted principal collections of 300 and a posted transfer of
200 leave 100 to transfer, even if the Foundation payment for the 200 is
pending. SIS disbursements of 135 and reversals of 10, with 90 already booked
as AR, leave 35 to bill.

### Current FY Activity

For 0.30.11, the owner supplied **Current Month Recon** from the existing FY27
P03 reconciliation as a layout reference. Only that sheet informed the new
summary. This supersedes the empty-summary scope in
[output #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44).
**Current FY Activity** summarizes **all uploaded FY activity**, with
Foundation AP shown as due, paid, and net amounts. AR compares net SIS
disbursements with CashNet receipts.
As of 0.30.25, Pending Items compares two GA-derived 1621 principal balances.
An independent GL tie-out remains deferred.

The summary retains the reference's title, Loan Information, Interest and Fees,
AP/AR columns, Pending Items and Reconciliation Dates blocks. Its loan order is
Parsons, Combined, CSM Board, Welch, Lewis, Pearson, Bruce.
In 0.30.12 the owner confirmed that **Unisa Acct** must remain
in column B of both Loan Information and Pending Items, even though no Unisa
report is imported. The six reference identifiers are Parsons 6304, Combined
6308, CSM Board 6309, Welch 6311, Lewis 6313 and Pearson 6315; Bruce is blank in
the reference and remains blank. Pending Items links to the upper account cell,
preserving a missing identifier as blank rather than zero. These are display
identifiers only and do not change project matching or financial calculations.
Project contains only the current six-digit worktag. Historical balances,
notes, names and sign-off dates are never copied from the reference. No
reference workbook is required at runtime or stored in the repository.

The existing **Current FY Activity** mappings are:

| Summary field | Live source / calculation |
|---|---|
| Unisa Acct | Reference identifier by Project; repeated in Pending Items, with Bruce blank |
| Beginning Balance | Raw FY opening Amount + all uploaded 1621 debits - all uploaded 1621 credits |
| Adjustments/Reclass | Existing 1621 — Unclassified Total; only the summary heading changed |
| FY Loan Activity (Net) | SIS disbursements and reversals, excluding both Record AR credit labels |
| FY Payments | Adjusted Amount for 1621 Payment lines in the Principal block |
| Net Change in Principal | Sum of Adjustments/Reclass, Loan Activity and Payments (E:G), excluding the opening balance |
| Interest | Adjusted Amount for Interest on loans rows (5909R), excluding AP paid — 5909R |
| Late Charges | Adjusted Amount for Late fees on loans rows (8309R), excluding AP paid — 8309R |
| Total Interest and Fees | Sum of those two amounts; no separate interest/fee worksheets |
| AP / Total Due to Foundation (N) | Matched 2402 credits plus untransferred principal payments and interest |
| AP / Total Paid to Foundation (O) | Matched 2881, 5909R and 8309R debits, negative for normal payments |
| Net AP (P) | Signed sum of N and O, or Review if either AP amount is under review |
| AR / Total Due from Foundation (Q) | Net SIS disbursements and reversals, positive for a net disbursement |
| AR / Total Paid from Foundation (R) | CashNet 1382 activity, negative for a normal receipt |
| Net AR (S) | Signed sum of Q and R |
| Pending Items: Expected Ending Principal | Raw FY opening plus raw 1621 debits minus raw 1621 credits across all uploaded FY periods |
| Pending Items: GL Principal (1621) | Sign-corrected adjusted FY opening and adjusted 1621 detail across the same periods |
| Pending Items: Variance | Expected Ending Principal minus GL Principal, rounded to cents |

In 0.30.13, the owner requested the original headings and raw
beginning balances in the upper table. In 0.30.15, the owner corrected the
calculation to **Beginning Balance = raw FY opening + 1621 debits - 1621 credits**.
The 0.30.14 choice of **all uploaded 1621 activity**, including the reconciliation
month, still applies to **Current FY Activity**.
Row 2 identifies the fiscal year and lists included periods. The FY view
has no separate reconciliation month or prior-month cutoff.

FY column D keeps the calculation in its existing cell. Its visible Excel formula
starts with the loan tab's **F7** raw FY opening, adds raw debit Amounts, and
subtracts raw credit Amounts using `SUMIFS` for each 1621 detail range:
Payment, Loan Activity, and 1621 — Unclassified. The ranges follow each loan's
actual section sizes and keep AP offsets and other ledgers out of principal.
Within the mixed Principal block, the formulas select the 1621 Payment
lines by their Activity label.

The raw source values retain their signs, including negative credits/debits.
This is not an absolute-value conversion and does not use manually edited
Adjusted Amount values. A missing FY opening makes D zero. A supplied zero
allows the activity calculation. Adjustments/Reclass links the existing
unclassified 1621 section and Net Change in Principal sums E:G.

Links use the subtotal rows actually generated for each loan, so different
transaction counts and optional Other activity cannot shift them onto the wrong
cells. The activity columns update with Excel edits to Adjusted Amount and retain
those signs. The summary does not flip them again or reuse the old principal
subtraction formulas. Summary beginning balances instead update from edits to
the raw FY opening, raw 1621 Amounts and their Debit/Credit labels. The header
lists the selected FY and exactly the uploaded periods, including gaps. It does
not assert complete FY coverage.

Review notes and completion/review fields are blank editable cells. The
aggregate beginning balance sums D6:D12. The Loan Total includes available
activity for that loan.

Synthetic acceptance examples:

- Raw FY opening 1,000, SIS debit 100, SIS credit 25, Journal credit 40 and
  unclassified debit 3 produce summary Beginning Balance **1,038**
  (`1000 + 100 + 3 - 25 - 40`). The loan tab's adjusted opening
  remains -1,000; net loan activity is -75 and Net Change in Principal is -38.
  Interest credit 10 and fee debit 2 give Total Interest and Fees 8, without
  changing the 1621 beginning-balance calculation.
- Adding offsetting 2100/2402 amounts (-5 and 5), 2881 credit 7, regular 1382
  credit 11 and Other debit 4 gives an all-account Loan Total of -1,016.
  Prior-year 2100/1382 footnotes do not enter that total. Both Pending Items
  principal balances are 1,038 with zero variance.
- A blank Bruce FY opening contributes zero to D13. With a supplied zero FY
  opening and 20 in applicable 1621 debits, Bruce contributes 20.
- With raw opening zero, 1621 credit 25 and debit 100, D is 75. A negative
  credit of -4 adds 4 and a negative debit of -5 subtracts 5. Other-account
  entries can determine the displayed report month but do not enter D.

#### Pending Items principal comparison (0.30.25)

**D, Expected Ending Principal** uses the raw FY opening plus all uploaded
1621 debits minus credits. **E, GL Principal (1621)** uses the adjusted FY
opening and only the Payment, Loan
Activity and 1621 — Unclassified sections. The calculation reverses the sign
of their combined balance to display the receivable in the same direction as
D. Interest, fees, AP/AR and other ledger activity remain on the existing loan
tabs and are outside this comparison.

**F, Variance** is D minus E, rounded to cents. As of 0.30.26 a missing opening
contributes zero in the corresponding principal column. A supplied zero
opening still includes the loan's activity. Row 27 sums D and E separately
and calculates variance as the difference between those totals.
This compares raw and adjusted amounts from the same Workday data. It checks
internal workbook consistency, with no independent Unisa or GL balance import.

Synthetic example: a 1,000 FY opening, a July 1621 credit of 40 and an August
1621 debit of 100 give both August ending principal balances of 1,060 and a
$0.00 variance. Interest and fees leave those figures unchanged. Increasing
the August disbursement's Adjusted Amount from -100 to -95 changes GL Principal
to 1,055 and variance to 5, while Expected Ending Principal stays 1,060.

#### Foundation activity

**Total Due from Foundation (Q)** shows the FY's net SIS disbursements and
reversals. **Total Paid from Foundation (R)** shows only 1382 activity with
CashNet as the Source. **Net AR (S)** adds Q and R. Row 13 sums the activity
for all loans. Prior-year 1382 entries remain in the footnotes.

A 2402 credit that balances a 1382 debit in the same project, Accounting
Date, and Manual Journal EIB journal is labeled **Record AR - 2402**.
Historical 2881 booking credits use **Record AR - 2881**. Both appear
alongside disbursements and reversals in the combined detail subtotal.
The AR booking credits are excluded from the 1621 principal formulas,
and a matched 2402 AR credit is excluded from AP matching.

In 0.30.23 the owner confirmed that a **2402 credit** in a Foundation payable
journal is due to the Foundation. Its **2881 principal**, **5909R interest**,
and **8309R late-fee** debits are paid to the Foundation. To identify the
journal, match the configured project, Accounting Date, Journal Number, and
`Manual Journal EIB` Source. The eligible lines' **Line Memos** must contain
the word `CSMF` and one of `Pay`, `Payable`, `Paid`, or `Payment` regardless
of case. The loan name spelling, punctuation and month range can vary. The
2402 credit and its matched debits must balance. Flag unmatched candidates
with **Review AP** on the loan tab and show **Review** for that loan in N/O
and for the corresponding overall totals. The loan detail labels identify
matched 2402 credits as **AP due**, 2881 debits as **Record AP - 2881**,
and interest and late-fee debits as **AP paid**.

**Total Due to Foundation (N)** adds the matched 2402 credits and the
untransferred principal and interest. Payment Total includes the matched 2881
debit, and Interest on loans Total includes the matched interest debit.
**Total Paid to Foundation (O)** sums the matched
2881, 5909R and 8309R debits. Late fees enter N through the posted 2402 credit
and enter O through the matching debit. **Net AP (P)** adds N and O and displays
**Review** if the AP figures are under review. Both net columns also calculate
the total in row 13. Due and paid amounts include all uploaded periods in the
selected FY and update from Adjusted Amount. Prior-year items
remain footnote only.

Synthetic AP example: principal 300 and interest 30 are transferred with an
additional late fee of 5. A matching 2402 credit of 335 and debits of 300,
30 and 5 put 335 in N and -335 in O. Later collections and interest totaling
55 bring N to 390, O stays -335, and the open balance is 55. A CashNet receipt
whose memo also mentions CSMF and payment still belongs only in AR.

Synthetic AR example: a 100 SIS disbursement and a 10 reversal put 90 in Q.
A matching 1382 debit and 2402 credit of 90 record the receivable and leave
Q at 90. A 35 CashNet receipt puts -35 in R, giving Net AR of 55. A later
receipt of 55 brings R to -90 and Net AR to zero.

### CSMF Payable and Receivable journal drafts

The [December 15 update in issue #44](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/44#issuecomment-7748218362)
links both Workday drafts directly to each loan's row in **Current
Period Activity**. The month in the memos follows D2 in both modes.
Both drafts keep rows 1–7 visible while scrolling.
The templates keep their ledger row order, worktags, and zero-amount rows.

| Draft | Account | Side | Current Period Activity |
|---|---|---|---|
| Payable | 2881 | Debit | F — Payments |
| Payable | 5909R (RC 4580) | Debit | G — Interest |
| Payable | 8309R (RC 4511) | Debit | H — Late Charges |
| Payable | 2402 | Credit | I — Total Due to Foundation |
| Receivable | 1382 | Debit | M — Total Due From Foundation |
| Receivable | 2402 | Credit | M — Total Due From Foundation |

Monthly drafts reflect activity for the selected month. Rerunning that
month after the journal posts shows the same source activity. Catch-up
drafts use the remaining FY amounts described above. Include the resulting
posting in the next GA upload so a catch-up rerun deducts it.

For example, September has collections of 50 principal and 5 interest.
October has 60 principal, 6 interest and 3 late charges. An October payable
draft shows debits of 60, 6 and 3 and a credit of 69. If October also has
100 in SIS disbursements, 10 in reversals and 3 in unclassified 1621 credits,
the receivable draft shows a 1382 debit and 2402 credit of 93.

### Prior fiscal year payment footnote

Owner clarification in 0.30.7 moves a journal line to the bottom of its loan tab
when all three conditions hold: Ledger Account is **2100**, Source is exactly
**Supplier Invoice Payment**, and Accounting Date is on or before **July 31 of
the selected FY's opening calendar year**. Source matching ignores case and
surrounding whitespace. The existing FY validation still applies: for FY2027,
only July 1–31, 2026 qualifies, including July 31. August 1, 2026 and later
stay in ordinary activity; a date outside FY2027 is still rejected.

Per the owner's explicit confirmation, these payments are **excluded from
Payables Total and Loan Total**. They appear once, below Loan Total, under:

> Footnote* — Payment of a prior fiscal year obligation recorded in the current fiscal year.

The footnote rows retain all transaction columns and original Amount values, with
`Payables — 2100*` as their Activity label. They remain newest first, with the
existing journal/source-row tie-breakers. Only loans with qualifying rows show
the footnote. The raw Journal Lines sheet preserves each line and identifies
its exclusion from activity totals in Import Status. Their Adjusted Amount
follows the common sign rule: negate Debit, preserve Credit. Footnote placement
does not apply a second adjustment or change saved balances.

### Prior fiscal year AR footnote

In 0.30.10, the owner extended the same inclusive July 31 cutoff to **1382**
and explicitly confirmed that it applies to **every Source**, including blank
Source values. For FY2027, July 1–31, 2026 activity moves below Loan Total;
August 1, 2026 onward stays in the regular AR section under Mines Receivables.
The selected FY validation remains in effect, so prior/next-FY dates are still
rejected. This does not broaden the Source restriction for 2100.

Footnoted 1382 rows are excluded from **1382 Totals** and **Loan Total**. They
appear once in a separate AR block, after the 2100 block when both are present:

> Footnote** — Prior fiscal year accounts receivable activity recorded in the current fiscal year.

These rows use Activity **AR\*\*** and retain the transaction details and common
Debit/Credit sign rule. Each footnote block remains newest first and is shown
only when that loan has qualifying rows. Journal Lines retains the original
data and identifies prior-year AR exclusions in Import Status. Regular AR
detail labels remain **AR**; its subtotal is exactly **1382 Totals**.

## Persistence and partial updates

The existing Mines OneDrive resolver locates the shared Bursar automation folder:
`GRP-Bursar Office - General/Y-Brswork/Staff Folders/.highered_automation/`.
Balances are stored in `csmf_opening_balances/FY2027.json` (one file per FY),
under the local Mines OneDrive root (`OneDriveCommercial`, or the existing
`USERPROFILE/OneDrive - Colorado School of Mines` fallback). The XLSX workbook
is separate and goes to the location selected in **Save CSMF workbook as**.

JSON schema 2 stores decimal strings or JSON `null`, plus each project's
source filename/hash and timezone-aware upload timestamp. A never-supplied
project has null metadata as well. Top-level metadata identifies the latest
upload to that FY. Existing schema-1 files still load with their original
shared date/source applied to each project. Reading them does not rewrite
them; the next successful upload saves schema 2 and backs up the prior file.
No source transactions or student records are stored in the JSON.

Previewing does not save. A successful update run saves the previewed merged
balances; a run using saved balances leaves the file unchanged. Before atomic
replacement, the prior file for that FY is backed up as `FY2027.backup.json`.
A local lock and
digest check reject changes made since preview. Cancellation is accepted until
final publication; failed validation or saving preserves the previous cache.
If cache replacement fails after workbook publication, that run's newly created
workbook is removed. Existing outputs are never overwritten.

OneDrive is asynchronous: these local controls do not provide distributed
locking across offline computers. Synchronize before editing shared balances;
do not run simultaneous updates from separate workstations. Invalid saved
JSON stops the run; restore its `.backup.json` or have the owner repair the cache.

## Synthetic acceptance examples

- Upload opening balance 1,000.00 on July 10. Run August 10 without Trial Balance:
  the same 1,000.00 and July 10 timestamp are displayed and used, even if an
  accounting adjustment occurred upstream on July 20. The app cannot infer it.
- Upload only Parsons with 1,500.00 on August 10: update Parsons and its date
  after success. Combined's earlier value and July 10 date/source stay intact.
  Preserve the prior backup and all other FY files.
- Omit Bruce (694516) on first use: save a null opening balance, create its
  worksheet, and include a later collection of 75.00 as ordinary activity.
- Supply Bruce with a blank/null amount: keep/set it blank; supply 0.00 instead
  to record an explicit zero. Omit it on a later upload to retain its saved state.
- Opening Amount 1,000.00 produces Adjusted Amount -1,000.00 and opening subtotal
  -1,000.00. A later run using the saved 1,000.00 again produces -1,000.00.
- Two 1621 SIS lines, debit 100 and credit 25, appear as Loan Disbursement and
  Loan Reversal. Their Adjusted Amounts are -100 and 25, and Loan Activity
  subtotal is -75. Original Amounts remain 100 and 25.
- Two 1621 Journal lines, debit 100 and credit 100, appear as Payments with
  Adjusted Amount -100 and 100. Their Payment subtotal is zero.
- Beginning Balance Total -1,000, Payment Total 200 from two 100 credits, and
  Loan Activity Total -75 produce Loan Total -875 when all other sections are
  zero. Changing a payment's Adjusted Amount from 100 to 125 updates Payment
  Total to 225 and Loan Total to -850. A blank opening balance with only a 75
  credit payment gives Loan Total 75.
- In FY2027, a 2100 Supplier Invoice Payment debit dated July 31, 2026 for 100
  moves below Loan Total with Adjusted Amount -100 and the footnote, contributing
  nothing to either total. Another 2100 Supplier Invoice Payment debit dated
  August 1, 2026 for 40 stays in Payables and contributes -40 to Payables Total
  and Loan Total. A July 31 line for 2402 or a different Source is not moved.
  If all activity is footnoted,
  Payables Total is zero and Loan Total reflects the opening subtotal alone.
- A 1621 debit of 100 with Source `SIS Import` remains unclassified with Amount
  100 and Adjusted Amount -100; a 2100 SIS debit of 100 remains a Payable with
  Adjusted Amount -100. Interest, late fees and Other ledger debits follow the
  same sign rule. Credit values remain unchanged in every section.
- A 1382 debit of 100 and credit of 25 dated August 1 or later appear as two AR
  rows under Mines Receivables, with Adjusted Amounts -100 and 25.
  1382 Totals is -75 and adds -75 to Loan Total. Source values remain 100 and 25
  in the original order on Journal Lines, with Import Status Included.
- For FY2027, a 1382 debit of 100 dated July 31, 2026 moves to the AR footnote
  regardless of Source and keeps Adjusted Amount -100. A 1382 credit of 25
  dated August 1, 2026 stays in AR, giving 1382 Totals 25. With Beginning Balance
  Total -1,000 and no other activity, Loan Total is -975. Footnote edits do not
  affect either total.
- Two Payment or Record AP lines occupy rows 12–13, with the combined Payment
  Total on row 14. Five lines move Payment Total to row 17. An empty Principal
  block puts its zero subtotal on row 12.
- July/August transactions retain individual dates under the same activity
  sections, with August activity above July activity. Identical lines are kept;
  source worksheets retain their uploaded order. SIS and Journal transactions
  have separate section subtotals, without repeated monthly blocks.

## Deferred work and verification

Additional 1621 classifications (including any Adjustment category), AP
activity outside the confirmed payable journal pattern, independent balance
tie-outs, and further Adjusted Amount rules remain deferred.
Section subtotals sum the editable Adjusted Amount cells; they are not completed
reconciled balances.

Synthetic tests are in `tests/python/test_csmf_loans.py` and
`tests/python/test_gui_csmf_loans.py`. Shared reader changes also run the existing
graduate-contract source/service tests. Real Workday exports, native Windows
Excel behavior and shared-drive operation need owner acceptance. Technical
documentation here does not replace the office's Word SOP/manual fallback.
