# 1098-T Reconciliation

This read-only [administrator workflow](../../../app/gui/README.md) checks the
office's TSAAREV testing rules against TSATAXN. It makes no changes to Banner
and does not determine filing eligibility. The charge sum in Box 1 is a review
measure. Payment timing and other reporting rules can cause real differences.

## Verify in Mines Insights

1. Run [the metadata inventory](validate_1098t_schema.sql) separately in TEST
   and PROD. It reads only column definitions. The app runs the same check on
   the selected connection before it sends the first batch of CWIDs.
   Each expected field shows `FOUND` or `MISSING` for its owner. The inventory
   lists TAISMGR even when only an alternate tax owner is available. Missing
   `TTBTAXN_VOID_IND` and `TTBTAXN_TEST_MODE_IND` leave those indicators blank.
2. Verify the returned owners and keys. Accounts use current SATURN.SPRIDEN
   IDs. TAISMGR.TBRACCD supplies transaction number, date, term, amount,
   detail code, aid year and receipt. TAISMGR.TBBDETC supplies type C or P.
   The app prefers TAISMGR for TTBTAXN and TTVXRCN and otherwise accepts a
   single owner with all required columns. The tax join requires TTBTAXN_PIDM
   and TTBTAXN_TAX_YEAR. For carryover the expected columns are TTVXRCN_PIDM,
   TTVXRCN_TAX_YEAR and TTVXRCN_UNREPORTED. Verify that the year on that view
   is the selected tax year and that one row represents the applicable amount.
3. In TEST, compare a known match, a student with prior adjustments and a
   carryover example against the forms. Confirm each sign, the carryover year
   and the meaning of blank boxes. Verify the detail rows by transaction number.
   Repeat the inventory after schema or permission changes.
4. If only the carryover view or keys are missing, the workbook marks carryover
   unavailable. A Box 1 discrepancy then requires review. Missing required tax
   or ledger columns stop the run, as does an incomplete single-account lookup.
   The two other SQL files contain validated application placeholders.

## Box rules

The default switches on September 1. For example, August 2027 selects 2026
and September 2027 selects 2027. The operator can change the year. Transactions
use TBRACCD_TRANS_DATE from January 1 inclusive to the next January 1 exclusive.
The year below is 2026 for illustration.

| Box | TSAAREV transaction rule | TSATAXN field |
| --- | --- | --- |
| 1 | Eligible charges in 202610, 202655 and 202680 | TTBTAXN_AMOUNT_1 |
| 4 | Eligible charges in terms before 202610 | TTBTAXN_AMOUNT_6 |
| 5 | Eligible payments across all terms | TTBTAXN_AMOUNT_4 |
| 6 | Eligible payments in terms before 202610 | TTBTAXN_AMOUNT_5 |

- Charges require blank aid year and receipt. Exclude codes starting with H or M,
  plus FEHS, FEIT, BIKE, LPPF, NSOF, FRST, BOOK, ARFD, RFND, RFDP and RFDV.
- Payments with aid year, a T prefix, COFP or FWGR qualify once per box. FDUL,
  FDSL and FDPL always lose eligibility. Prior payments also appear in Box 5.
- For each box the difference equals the signed TSAAREV total less TSATAXN.
  A zero difference matches. A nonzero Box 1 difference is explained only
  if its magnitude equals the magnitude of the single nonzero carryover to the
  cent. A difference of either $100 or ($100) with $100 carryover qualifies.
  A difference of $99.99 does not. The rule leaves both original amounts intact.
  A mismatch in any other box still puts the student in Review.
- Multiple tax rows require review even if amounts agree. No sequence is picked.
  Missing or ambiguous accounts, void records, absent activity, incomplete
  ledger data, missing tax rows, blank tax amounts and multiple carryover rows
  also require review. A blank box stays blank. A valid ledger with no eligible
  activity for a particular box produces zero for that box.
- A missing or repeated transaction number on the same account makes the
  ledger incomplete. Two $50 charges numbered 1 and 2 total $100. Two rows
  both numbered 1 require review, even when TSATAXN shows $100. This check
  happens before a prior payment is included in both Boxes 5 and 6.
- TTBTAXN_GRAD_STUD_IND and TTBTAXN_HALF_TIME_ENRL_IND appear as reported.
  Optional void and test mode indicators describe the tax record. They do not
  choose the Insights environment. No name, SSN or PIDM is exported.

## Completeness and tests

The app queries distinct IDs in batches of up to 100, checks the server row
count and CWID coverage and retries capped responses with smaller batches.
Tax rows and carryover rows are counted separately before joining to totals.
The app verifies each signed SQL total against its detail rows before saving.
Source workbook duplicates appear on the summary only.

Excel recalculates TSAAREV totals from the detail tabs by exact CWID and
subtracts TSATAXN to the cent. For example, `001` and `1` stay separate.
An empty box tab produces zero for a valid ledger. Unavailable amounts and
their differences stay blank. Statuses and notes record the checks at run
time. Rerun the workflow after source changes to refresh those findings.

Run the synthetic tests from the repository root with the app environment active.

```powershell
python -m unittest discover -s tests/python -p "test_tax_1098t.py"
python -m unittest discover -s tests/python -p "test_write_off_activity.py"
```
