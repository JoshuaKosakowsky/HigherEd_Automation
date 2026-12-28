# Student testing populations

Both entries under **Testing** use the Tableau **AR - Testing Population**
export, the shared [pipeline](../../data_processing/population_testing/pipeline.py)
and the existing roster editor. TEST and PROD are assignment labels in a local
workbook. Neither entry connects to Banner or changes student accounts.
Keep source and result workbooks in approved locations for student data.

## Student Testing Population (semester fee assessment)

The original `population_testing` workflow and its existing command-line
launcher use residency, level and registered-credit bands. The default
sample is 25% of each ordinary group, rounded up. Every Graduate Online
student is included. Additional Accounts receives TEST assignments only.
The existing worksheet order, names and columns are unchanged.

## 1098-T Testing Population

[Issue #52](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/52)
tracks the annual staff sample. The Bursar requested five groups so the
sample covers residency and level without the semester credit bands.
The owner confirmed full Graduate Online coverage and a backup allocation
of 125 TEST and 125 PROD when implementing #52.

Use a first-sheet export of Spring, Summer and Fall for the calendar tax
year from Tableau → Banner SaaS Reports → Production - Accounts Receivable
(AR) → AR - Bursar Workbook → AR - Testing Population. The app takes a
year, staff roster and new absolute .xlsx output path. The roster editor
lists regular testers. The pipeline appends Additional Accounts once.
The year defaults to the previous year through August and the current
year from September, consistent with the reconciliation form.

### Selection and assignment

1. Normalize the existing Tableau columns and remove total rows. Limit
   records to the chosen calendar year's terms ending in 10, 55 and 80.
   Keep the latest enrollment per CWID. A missing or invalid ID or
   conflicting level, program or residency in the latest term stops the run.
   Supply all three terms in the export. Missing source rows cannot be inferred.
2. Use the existing X program prefix for **Graduate Online**. Include every
   such student, regardless of residency or credit load. Divide the remaining
   students into **Graduate Nonres**, **Graduate Res**, **Undergrad Nonres**
   and **Undergrad Res**. R and L count as residents, N as nonresident.
3. Target 250 unique students per regular tester plus 250 for backup.
   Subtract the online students and round the remaining count up to a pair
   for an exact 50/50 residency split. The graduate target is the rounded
   graduate share of the deduplicated population times the total sample.
   Count online students toward that target. Choose the closest feasible
   graduate count within the two residency quotas, splitting each level as
   evenly as possible. If the resident or nonresident supply cannot fill
   its quota, report the required and available counts before writing.
4. Sample without replacement using the shared daily seed. Balance assignments
   across the roster. Each regular tester receives at least 125 TEST and
   125 PROD. Additional Accounts receives exactly 125 of each. Any extra
   accounts go to regular testers. An odd assignment count gives TEST the
   extra account. If online students alone meet or exceed the minimum,
   the minimum leaves no ordinary slots and all online students are retained.

### Output and review

**Testing Sample** is first with plain CWIDs in column A, plus assignment,
environment and bucket. **Summary** uses Excel formulas for coverage by
group. **Validation** records checks at generation time. All five group
tabs show the corresponding population, including unselected students.
The staff tabs and Additional Accounts show assignments.

[1098-T Reconciliation (#86)](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/86)
is a separate administrator workflow. Its [CWID importer](../../data_processing/shared/cwid_upload.py)
reads every selected student from the first worksheet, including both
environments and backups. It does not filter rows by environment or apply
Excel filters. Use a separate values-only list for any narrower review.

### Synthetic acceptance cases

- A student in Spring and Fall 2026 and Spring 2027 contributes one Fall row
  to the 2026 population. Graduate residency L maps to Graduate Res.
- With one tester and backup, 1,000 unique students, 400 graduates including
  100 online and sufficient supply, select 100 online, 50 graduates per
  residency and 150 undergraduates per residency.
- With two testers, backup and one online student, select 375 per ordinary
  residency plus that student. One tester gets 126 TEST and 125 PROD.
  The second tester and backup each receive 125 in both environments.

See [annual tests](../../tests/python/test_annual_population.py) and
[semester tests](../../tests/python/test_population_testing.py).
