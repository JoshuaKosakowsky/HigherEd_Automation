# Student testing populations

In **Testing → Student Testing Population**, choose **Fee Assessment** (default)
or **1098-T** under **Testing type**. Each type keeps its own inputs while
the form is open. Review shows the selected type and its fields only.
Both use the Tableau **AR - Testing Population** export, the shared
[pipeline](../../data_processing/population_testing/pipeline.py) and the roster
editor. TEST and PROD are assignment labels in a local workbook. The workflow
does not connect to Banner or change student accounts.
Keep source and result workbooks in approved locations for student data.

## Sample size and assignments

Both forms default to **25%** with a blank student count. Enter at least
one size. A percentage sets population coverage. A count sets the number of
students to test per employee in **each** environment. With both entered,
compare the two totals and draw the larger sample once. Clear the percentage
to use only the count. The **Validation** sheet shows the totals entered or
calculated, the winning method, the number selected and each TEST/PROD split.

- Enter regular testers only. The app adds **Additional Accounts** once as a
  full backup allocation. The fixed target is the positive whole number
  entered × 2 environments × (testers + 1). For two employees, 100 means
  600 students, including 100 TEST and 100 PROD backups.
- Select all **Graduate Online** students (program begins with X). They count
  toward the fixed target. If they alone exceed it, keep them all. The
  percentage calculation depends on the testing type below.
- Sample without replacement using the shared daily seed. Balance workloads
  across staff and backups to within one student. Split each allocation
  evenly, giving TEST the extra student for an odd count. If a quota cannot
  be filled, stop before writing the workbook.

## Fee Assessment

Use the semester export. Group ordinary students by residency, level and
registered-credit band. Round each group's percentage up, then add all
Graduate Online students. If the fixed target wins, subtract the online
count and distribute remaining places in proportion to ordinary group sizes.
Allocate leftover places by largest fractional remainder, breaking ties by
bucket ID. A tie between the two totals keeps the percentage grouping.

For example, two groups of five and two online students give 2 + 2 + 2 = 6
at 25%. For a fixed sample of eight, select three per group and both online.
The existing worksheet order, names and columns are unchanged.

The semester launcher accepts `-SamplePercent` and `-StudentsPerEnvironment`
(Python flags `--sample-percent` and `--students-per-environment`). Omitting
both flags uses 25%. Passing just a count uses that count alone.

## 1098-T

[Issue #52](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/52)
tracks the annual staff sample. The Bursar requested five groups so the
sample covers residency and level without the semester credit bands.
To reproduce the original 125 TEST and 125 PROD allocation per person
and backup, clear the percentage and enter 125 as the count.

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
3. Apply the percentage to the unique annual population, including online
   students, and round up. From the winning target subtract the online
   students and round any remaining count up to a pair
   for an exact 50/50 residency split. The graduate target is the rounded
   graduate share of the deduplicated population times the total sample.
   Count online students toward that target. Choose the closest feasible
   graduate count within the two residency quotas, splitting each level as
   evenly as possible. If the resident or nonresident supply cannot fill
   its quota, report the required and available counts before writing.
4. If the online count meets or exceeds the winning target, no ordinary
   places remain. Otherwise pairing can add one student to the target.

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
- At 25% with four ordinary groups of 250 and no online students, 1098-T
  selects 250 students. Fee Assessment rounds up per group and selects 252.
  With one tester plus backup, a count of 100 beats either percentage at
  400 students. A count of 25 gives 100, so the percentage wins instead.
- With count 125 alone, one tester and backup, 1,000 unique students, 400 graduates including
  100 online and sufficient supply, select 100 online, 50 graduates per
  residency and 150 undergraduates per residency.
- With count 125 alone, two testers, backup and one online student, select 375 per ordinary
  residency plus that student. One tester gets 126 TEST and 125 PROD.
  The second tester and backup each receive 125 in both environments.

See [annual tests](../../tests/python/test_annual_population.py) and
[semester tests](../../tests/python/test_population_testing.py).
