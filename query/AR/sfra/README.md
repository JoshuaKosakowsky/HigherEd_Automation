# Student Financial Responsibility Agreement (SFRA)

The read-only SFRA report uses the same SQL in Insights and the desktop app.
Both return `id`, `last_name`, and `first_name` in CWID order.
See [issue #79](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/79)
for the selection criteria.

## Set up the question in Insights

1. Run `validate_sfra_schema.sql` in the target Banner database and check for
   any `MISSING` fields.
2. Create a native SQL question in that database. Paste
   [`eligible_students_insights.sql`](eligible_students_insights.sql).
3. Configure the two variables in the query sidebar.

   | Variable | Type | Configuration |
   | --- | --- | --- |
   | `term_codes` | Basic **Text** | Label **Banner terms**. Enable **People can pick → Multiple values**. Enter each six-digit term as a separate value. |
   | `hold_cutoff` | Basic **Date** | Label **AB hold cutoff date (inclusive)**. Pick one calendar date. |

4. Supply both parameters before running. Keep the first run's cutoff for
   subsequent runs in the same cycle. Save the question as **SFRA — Student
   Financial Responsibility Agreement** in the authorized Insights collection.
5. Use **Download results** to export the question as Excel or CSV.

See [Metabase's basic SQL parameter settings](https://www.metabase.com/docs/latest/questions/native-editor/basic-sql-parameters)
and [export instructions](https://www.metabase.com/docs/latest/questions/exporting-results).

## Export from Connections

Administrators select **Connections → SFRA — Student Financial Responsibility Agreement**.
Choose TEST or PROD and enter one six-digit Banner term or a comma-separated
list. Select **Choose date…** to pick the inclusive **AB hold cutoff date** in
the calendar, or select **Use today** for the first run. The app saves the
chosen date for your workstation user and restores it when you reopen the app.
Keep that date for later runs in the same cycle. Click the displayed date to
change it when starting a new cycle.
Select **Run selected query and save Excel** for the three-column report.

### Prepare a GJRPSIM CSV

Select **Run SFRA and save GJRPSIM CSV** and choose an approved folder.
This runs the query directly with the same terms, cutoff and completeness
checks. Each button runs a separate query, so results can change between runs.
The CSV contains just `ID,Last Name` with CRLF line endings and UTF-8 encoding
without a byte order mark. The first column preserves CWID text including
leading zeros. A missing last name yields an empty second field. Avoid
resaving in Excel, which can change the IDs.

For example, `GJRPSIM_TEST_20990102_030405.csv` identifies the environment
and local date and time to the second. If the name already exists in the
selected folder, the export stops and leaves the existing file intact.
An empty result creates no file. A missing, invalid or duplicate CWID stops
the whole export.

Earlier TEST CSVs with an eight-character hexadecimal suffix remain valid
for review and scheduling. Keep the original filename.

This step only prepares a local file. It does not clear GLAEXTR, upload to
GJAJFLU, submit GJRPSIM or apply holds. The filename reduces collisions but
cannot prevent processing a population twice. Before operational use, verify
the accepted filename and encoding, the Banner and Trailhead environment,
and the imported population against the exact exported IDs.

## SFRA Holds in the desktop app

Administrators open **Workflows → Assistant Bursar → SFRA Holds**.
The card runs the [combined Python workflow](../../../workflows/sfra/review_test.py)
in TEST from the desktop app. Connections and SFRA share a local Chrome
profile. Chrome can close between jobs. The next run reuses that profile
and selects **Keep me signed in** when MyMines offers it. If sign-in is
required, the app can use the login saved in **Connections** on this computer.
Complete MFA or any remaining sign-in prompts in the SFRA tab.
Allow up to five minutes for the redirects to finish. The
automation checks both the configured TEST address and the visible
**Trailhead Test home** link before opening Banner. If sign-in times out
or opens Trailhead PROD, the run stops before the first Banner lookup.

Before each form or job search, the app selects **Home** if another
dashboard tab is active. It allows up to two minutes for one editable
field in the **Banner Search** card, including embedded card content.
It ignores other dashboard search boxes. If discovery fails, the error
identifies the requested code and the GUI log records the workflow stage.
Check that stage and any existing Banner job before repeating a run.

| TEST action | What the automation does |
| --- | --- |
| Prepare my account for review (default) | Use the signed-in Banner operator, prepare a fresh import and open the schedule preview. |
| Prepare, schedule and verify my account | Prepare a fresh import, submit one schedule for the operator and verify the new request. |
| Schedule and verify my reviewed CSV | Check the original operator-only TEST CSV against GLAEXTR and the published settings, then schedule and verify. Skip clearing, importing and publishing. |
| Prepare a TEST Insights population for review | Use the existing TEST connection, Banner terms and inclusive AB cutoff. Supply the previous TEST CSV if the existing extract has members. Stop at the preview. |

1. Choose the action, an existing restricted output folder and the last day
   to add classes. Choose the dates explicitly on this form. The cutoff
   saved in Connections applies only to exports there. Leave **Earlier
   schedule today** empty for a first run. For a repeat, use the
   [accepted self-test rules](#submit-an-operator-only-test-request).
2. Select **Review TEST action**. Check the action, dates and inclusive
   duration for both expiration fields. **Fresh preparation changes TEST
   even during review.** It can replace the verified extract, run GJRPSIM
   and publish changed settings.
3. **Prepare TEST review** leaves the schedule open in Chrome. Inspect it,
   then close just the schedule tab without submitting to return to the app.
   **Schedule my TEST account** submits once and checks execution in Workflow
   Runs. This can take several minutes. A verified request awaiting signature
   is a successful test. The app closes the workflow tabs, returns the
   counts and resets the action to review without waiting for anyone to sign.
4. Check the result for exclusions. The restricted folder contains any
   exclusion CSV with IDs and reasons. An active AB hold on the operator
   prevents another self-test. If execution is uncertain, inspect the
   existing job and schedule before taking any further action.

## Prepare a TEST run through schedule review

The [combined workflow](../../../workflows/sfra/review_test.py) addresses
[issue #95](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/95).
It can replace a verified TEST extract, submit one **GJRPSIM** import and
publish changes to the TEST workflow. The default leaves **Schedule a
Request** open. The [explicit self-test](#submit-an-operator-only-test-request)
can schedule the signed-in operator only. Insights populations remain review-only.

For a standalone **operator-only** test on Windows, open PowerShell at
the repository root after setup. Use an existing restricted folder and
the last registration date for the cycle. The command opens Chrome with
the workstation's shared automation profile, so finish any other automation
using that profile first.

```powershell
$folder = Read-Host "Full path to the restricted TEST output folder"
$lastAddDate = Read-Host "Last registration date (YYYY-MM-DD)"
.\.venv\Scripts\python.exe -m workflows.sfra.review_test --operator-only --directory "$folder" --last-add-date "$lastAddDate"
```

Complete MyMines sign-in or MFA in Chrome if prompted. The command uses
the signed-in operator and skips Insights. At **Schedule a Request**,
review the person filter and the one-time preview. Close the automation
window without submitting to finish the rehearsal and return to PowerShell.

From a running Python session with a signed-in Trailhead TEST Home page,
use the existing Playwright page. For an explicit operator-only rehearsal,
the call is

```python
from workflows.sfra import review_test

result = review_test.run(
    page, directory=restricted_folder, last_add_date=last_registration_day,
    operator_only=True,
)
```

Supply an absolute `Path` and a `date`. The operator test uses only the
eight digits from the signed-in Banner operator ID, checks SOAHOLD and
leaves the optional CSV surname blank. It accepts an existing extract
only if the sole member is the same operator. It never substitutes the
operator for an empty eligibility result.

For the normal TEST route, replace `operator_only=True` with `terms` and
`hold_cutoff` strings. Provide `previous_csv` as the original prior TEST
CSV path if the extract has members. Both routes require a restricted
output folder. For a new standalone browser session with the automation
profile free, the equivalent command using synthetic dates is

```sh
python -m workflows.sfra.review_test --directory "/restricted/sfra" --last-add-date 2099-03-16 --terms 209910 --hold-cutoff 2098-11-04
```

1. The normal route requires an existing authenticated TEST Insights
   connection. It wraps the original report in an [active AB check](validate_active_holds.sql)
   through the current SPRIDEN identity and SPRHOLD. Each matched ID is
   excluded once when any AB To Date is later than the run date. An AB
   ending today stays eligible for this check. The original start-date
   cutoff still applies. Review the exclusion CSV in the restricted folder
   or `result.excluded` in memory. Zero remaining candidates stops preparation.
2. Write and validate a timestamped TEST CSV before any clear. Check the
   exact prior membership, clear only a matching nonempty selection and
   verify zero members. Verify the GJAJFLU filename and operator, check
   again for an empty extract, submit GJRPSIM once and compare every ID.
3. Calculate the inclusive duration once. Check both TEST day values,
   date-based AB, removal on expiration and the linked removal block.
   Start from a clean published workflow. Save and publish once if settings
   changed. Reuse a matching published version when nothing changed.
4. Requery GLAEXTR after the Designer check. Only an exact match reaches
   the operator-specific **Person Filter**, **One time**, **Schedule Now**
   preview. No agreement, hold or workflow request is issued by this path.

After an interruption, inspect the last successful stage before continuing.
Use the read-only comparison below with the same CSV to verify an import.
Do not repeat a job or publish again to recover a missing confirmation.

### Inspect the TEST population

The separate [GLAEXTR diagnostic](../../../workflows/sfra/preview.py)
for [issue #95](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/95)
queries the signed-in operator's existing Banner TEST list. From the repository
root with the project virtual environment active, run
`python -m workflows.sfra.preview`. Close other automation Chrome windows
first because they share one local profile.

Complete MyMines sign-in and MFA in the window if prompted. The diagnostic
waits up to five minutes for sign-in, opens the configured Trailhead TEST
Home and searches the Banner card for GLAEXTR. It verifies the Trailhead
address, **SaaSTest** heading and embedded Banner TEST address. After
**AR_STU**, it checks or sets Creator ID to **JPHOU** before entering
**AR_SFRA_ELIG_REG_NEW**. This order lets Banner validate the selection
under its creator. User ID must stay at Banner's original value. The
diagnostic checks that **Delete All** is unchecked before using **Go**.

The terminal reports the count only after rechecking the displayed keys.
For example, two pagers showing `Record 1 of 23` indicate 23 records.
Conflicting totals stop the preview. An empty result requires Banner's
no-records message because a blank manual entry row can display
`Record 1 of 1`. Review the form and close the
automation Chrome window to finish. The count alone cannot establish
membership or authorize a hold run. This diagnostic has no PROD mode,
population edits, file transfers, saves, job submissions or workflow actions.

### Clear and verify a TEST extract

The [TEST clear command](../../../workflows/sfra/clear_test.py) removes all
members of the signed-in operator's **AR_STU / AR_SFRA_ELIG_REG_NEW / JPHOU**
extract. It leaves student accounts, holds and the selection definition alone.
Use the read-only preview first. Check that this is the intended TEST list
and that nobody is loading it or using it for a job. Close that preview.

Run `python -m workflows.sfra.clear_test --expected-count N` from the
repository root, replacing `N` with the approved positive count. **This
command confirms Delete All automatically** when the live TEST checks pass.
The count is a safeguard against changes. It cannot detect a different list
of the same size or lock the extract against concurrent edits.

For example, with an expected count of 23, a list of 22, 24 or zero stops
before Delete All. For 23 records, the command checks the count again,
uses Start Over, verifies the same keys and operator, then selects Delete
All. It accepts only the specific Trailhead deletion question in a single
dialog. Success requires both a Banner deletion count of 23 and a new
GLAEXTR lookup showing no records and a blank ID cell for that operator.

If confirmation is interrupted or the checks disagree, use
`python -m workflows.sfra.preview` to inspect the current list before
doing anything else. The command never retries deletion or proceeds to
an upload, hold or scheduled job.

### Import and reconcile a TEST file

The [TEST import command](../../../workflows/sfra/import_test.py) for
[issue #95](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/95)
uses one visible Chrome session for the entire run. It moves between
Banner forms through Trailhead TEST and leaves the result open for inspection.
From the repository root with the project environment active, replace the
example path with the original TEST CSV.

| Action | Command |
| --- | --- |
| Compare the existing GLAEXTR list read-only | `python -m workflows.sfra.import_test "/path/GJRPSIM_TEST_20990102_030405.csv"` |
| Upload and submit once, then compare | `python -m workflows.sfra.import_test "/path/GJRPSIM_TEST_20990102_030405.csv" --submit` |
| Compare an existing upload and prepare an unsubmitted schedule | `python -m workflows.sfra.import_test "/path/GJRPSIM_TEST_20990102_030405.csv" --review-schedule` |

Use only approved TEST input. The importer checks the TEST filename,
timestamp, exact CSV formatting and unique nonempty IDs. A filename cannot
prove data provenance or eligibility. The importer reads the file once and
uses that snapshot for both the upload and the comparison.

With `--submit`, the command performs these checks and actions.

1. Look up the signed-in operator's **AR_STU / AR_SFRA_ELIG_REG_NEW / JPHOU**
   extract in GLAEXTR. Stop if it contains any rows. Clearing it requires
   the separate clear command and an approved count.
2. Upload to a blank GJAJFLU row for **GJRPSIM**. Banner uses
   `GJRPSIM_20990102_030405.csv` to fit both 30-character fields.
   Different workstations exporting in the same second can generate the
   same Banner name. Verify both names, the success notice and the stored
   file path. Recheck that the same operator's extract is empty.
3. Submit GJRPSIM through GJAPCTL with **DATABASE** output and no saved
   defaults or scheduled time. Verify all nine rows before Save. Use the
   three keys above, manual records (`M`), current IDs (`I`), the exact
   uploaded name and `N` for purge, previous IDs and last-name checking.
   The last name is optional. A job sequence confirms submission only.
4. Reopen GLAEXTR for that operator. If fewer rows have arrived, repeat
   the lookup for up to two minutes. Compare the CWIDs across all pages
   regardless of order. With synthetic input `TEST_A, TEST_B`, Banner rows
   `TEST_B, TEST_A` pass, while `TEST_A, TEST_A` fail even though the count
   is two. Terminal output omits student identifiers and names.

An unexpected result or an interruption can leave an uploaded file or
a submitted job in TEST. **Do not repeat the submission.** Inspect the
file and job status in Banner and use the read-only comparison above.
The two empty checks cannot lock the shared selection against concurrent
changes. The import never opens Business Process Automation. Schedule
review is a separate mode for an existing upload. Neither mode runs a
workflow or applies holds.

### Prepare or publish Bursar - SFRA in TEST

The [TEST Designer command](../../../workflows/sfra/bpa_test.py) for
[issue #95](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/95)
edits only **Bursar - SFRA** in Trailhead TEST. By default it edits only
the two durations and leaves changes unsaved in Chrome for review.
The command never schedules or runs a workflow, changes the Banner extract
or applies a hold to a person.

Run `python -m workflows.sfra.bpa_test --last-add-date YYYY-MM-DD`
from the repository root with the project environment active. Supply the
last day to add courses for the applicable second eight-week session from
the [Registrar's academic calendar](https://registrar.mines.edu/academic-calendar/).
The command uses the local run date and includes both endpoints so the
agreement covers the last registration day. The AB hold query cutoff is
separate. For example, July 13 through October 28, 2026 gives 108 days.
A same-day deadline gives one day. A past date or more than 365 days
stops the preview before either value is entered.

The command checks both blocks and day units, enters the one calculated
number in **Start → Expiration Date** and **Financial Responsibility
Agreement → Due In**, then reopens each block to verify the values.
TEST has one agreement. A second agreement is unexpected in this TEST
preview. Closing or refreshing the Designer can discard the unsaved edits.

#### Include Add SFRA Hold

Append `--add-sfra-hold` to the same command to configure **Add SFRA Hold**
in the draft. Choose date-based timing so the hold starts when the workflow
reaches this step. This is independent of the academic term used for the
eligibility query. The command stops on an existing term-based configuration
or a different hold type.

The command searches for `SFRA` and requires **Must Sign SFRA, Bursar x3158
(AB)**. A search for `AB` can also return unrelated descriptions. For
example, a result ending in `(DS)` must never be selected even if it is
listed first. An already selected matching hold is verified without
replacing it. The existing **Started For** assignment, **Expire Hold** on
cancellation and hold reason remain unchanged.

Enable **Remove hold on Workflow Expiration** so an unsigned agreement's
hold expires when the workflow expires. This checkbox is separate from
the cancellation setting. For example, with both durations set to 75 days,
the checkbox must still be checked after reopening **Add SFRA Hold**.

The Designer can flag a temporary mismatch on **Remove Person Hold**.
Opening that block refreshes the linked details. The command checks the
read-only link to **Add SFRA Hold**, the matching AB type and the assignee
without editing that block. It rechecks both durations, reopens the hold
properties and stops for review if the validation indicator remains.
An unsaved draft can still have **Publish** disabled after the warning clears.

When the automation already controls a signed-in Trailhead TEST page,
call `bpa_test.run(page, last_add_date=..., add_sfra_hold=True)` with that
page to reuse the session. For a draft that already has the correct
durations, `bpa_test.configure_hold(page, days)` updates only the hold
settings and verifies both durations. The standalone command starts the
shared automation profile and does not attach to a running Chrome process.

#### Save and publish in TEST

Only use both flags together when publication is intended. The command
prepares the full TEST draft and confirms publication automatically.

```shell
python -m workflows.sfra.bpa_test --last-add-date YYYY-MM-DD --add-sfra-hold --publish
```

Omitting `--publish` keeps the draft unsaved. Supplying `--publish`
without `--add-sfra-hold` stops before Chrome opens. When the application
already controls the open draft, `bpa_test.save_and_publish(page, days)`
checks the expected day count and hold settings without re-entering them.

1. Verify the TEST Designer, **Bursar - SFRA**, the linked AB hold,
   removal on expiration, both durations and the absence of validation
   errors. Check for a pending draft before and after inspecting the blocks.
2. Click **Save** once. Require a fresh **Ready to publish.** message,
   disabled **Save** and enabled **Publish** on the same workflow.
3. Click **Publish** once. Allow up to 30 seconds for **OK TO PUBLISH**.
   Confirm only within a single **Ready to Publish** panel naming
   **Bursar - SFRA**, with **Cancel** and no scheduling, execution or
   data entry options. If the panel has no dialog role, also require its
   **Ready to Publish** heading and **Close** button.
4. Require a fresh **Process published successfully.** message on that
   TEST workflow. Stop there. **Publish** may remain enabled afterward.

For example, if a 75-day draft has **Due In** set to 74, the existing-draft
check stops before Save. If the dialog names another workflow, the saved
draft remains unconfirmed. After a timeout or interruption, check the
workflow status in TEST before retrying. The command never retries a save
or publication automatically.

If the combined desktop run stops here after saving, it has already
reconciled GLAEXTR against the imported CSV. Keep the original CSV and
check the saved workflow version in TEST. Fresh preparation repeats the
import. **Schedule and verify my reviewed CSV** requires an already
published workflow and submits a schedule, so it is unsuitable for
reviewing an unpublished draft.

### Review a one-time TEST schedule

The [schedule preview](../../../workflows/sfra/schedule_test.py) for
[issue #95](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/95)
uses the existing **Bursar - SFRA** workflow. It does not save or publish
the Designer, submit a schedule or start a run.

Use the original TEST CSV with `--review-schedule` as shown above.
This option cannot be combined with `--submit`. For an existing signed-in
Trailhead TEST Home page, use
`import_test.run(page, source=source, submit=False, review_schedule=True)`
with the snapshot returned by `read_test_csv`. This reuses the open session.
The standalone command starts the shared profile separately.

1. Compare the entire current GLAEXTR extract to the CSV. A different
   student in a two-row extract stops the preview even if both counts are two.
2. Use the verified operator's page to open **Bursar - SFRA**. Stop if the
   Designer has unsaved changes. Open **Schedules** from the workflow menu.
   Only the list's **Schedule** button opens a new request.
3. Select **Person Filter**. Several extracts can share the code
   `AR_SFRA_ELIG_REG_NEW`. Match the full title, including application,
   selection, creator and operator. For example, for operator `TEST_A`,
   accept only `AR_STU-^AR_SFRA_ELIG_REG_NEW-^JPHOU-^TEST_A`.
   A missing or ambiguous match stops the preview.
4. Keep **One time** and select the **Schedule Now** radio button.
   Verify the populated code, title, recurrence and time preview again.
   Leave the request open. The form's **Schedule** button would submit
   the request and is never clicked.

The displayed time is a proposal. It can become stale while the form
is open. The filter refers to a shared population whose membership can
change. A successful preview does not establish eligibility, confirm
notification isolation or authorize execution.

### Submit an operator-only TEST request

**These commands submit a real one-time request in TEST.** Confirm that
the workflow routes holds to Banner TEST and that assignment and notification
settings target only the operator. Use the Windows environment, `$folder`
and `$lastAddDate` from the [review instructions](#prepare-a-test-run-through-schedule-review).
Choose **one** of the following paths.

**Schedule an existing reviewed population.** Use the original timestamped
local `GJRPSIM_TEST_*.csv`. The file and current GLAEXTR population must
each contain exactly the signed-in operator's CWID. The published settings
must already match. This mode skips the clear, upload, import and publication.

```powershell
$csv = Read-Host "Full path to the reviewed TEST CSV"
.\.venv\Scripts\python.exe -m workflows.sfra.review_test --operator-only --directory "$folder" --last-add-date "$lastAddDate" --prepared-csv "$csv" --submit-self-test
```

**Prepare and schedule in one run.** This mode creates a fresh operator
CSV, verifies and replaces the TEST extract, submits GJRPSIM and publishes
changed TEST workflow settings before scheduling.

```powershell
.\.venv\Scripts\python.exe -m workflows.sfra.review_test --operator-only --directory "$folder" --last-add-date "$lastAddDate" --submit-self-test
```

For Python callers, pass `operator_only=True, submit_self_test=True` to
`review_test.run`. Supply `prepared_csv=path` for the reviewed path.
The result's `runs` field contains the verified counts after execution.
Review-only and empty results have `runs=None`.

The [scheduler](../../../workflows/sfra/schedule_test.py) checks history
before replacing the extract and again before opening the request.
Open, ambiguous and same-day schedules block submission by default.
For an intentional repeat after **one** accepted self-test today, append
`--after-completed` with the earlier **scheduled** Mountain time and
offset. For example, a synthetic 1:15 PM MST schedule on January 1, 2099
uses `--after-completed "2099-01-01T13:15:00-07:00"`, even if execution
started at 1:16 PM. The code must confirm that exact executed schedule,
the accepted agreement, and removal of the same hold. A pending signature,
an active AB in SOAHOLD, or a second same-day schedule stops the test.
Only the verified prior request ID is excluded when matching the new run.

For example, a synthetic operator `M00000007` can schedule only `00000007`.
GLAEXTR and SOAHOLD are queried again before submission. A second member
or a different single member stops the test. The scheduler prepares a
fresh one-time request and checks that Mountain and UTC times agree on a
future five-minute boundary within five minutes. It clicks the final
**Schedule** button once. The receipt is a unique row for the operator
and scheduled time. **Upcoming** confirms scheduling only.

Never retry a submission on a timeout. Inspect the existing row. For a
known slot, `schedule_test.check_self_test(page, cwid=operator_cwid,
slot=slot, url=url)` resumes from that TEST Schedules page using the
original address and timezone-aware local start time. It has no submit
action.

#### Verify the result

The checker waits for the scheduled time and monitors **Upcoming** and
**Processing** for up to five more minutes. It closes the automatic Tasks
drawer if it covers Schedules, leaving the task itself unanswered.
**Executed** opens **View Instances**. Schedule Details must show exactly
one member with no errors or cancellations/expirations. TEST can display
a dash in **Pending** when **Completed** is 1. That combination still
requires independent verification of the accepted agreement and hold
removal in Workflow Data.

**View Runs** can open a new tab. The checker follows the TEST list in
the current or newly opened tab and ignores older tabs. The list itself
can include earlier instances of the same workflow. The
[Workflow Runs check](../../../workflows/sfra/workflow_runs.py) matches
the ERP ID, request ID, workflow version and absolute start time in the
request details. It requires the correct hold assignee, a returned hold
ID and a completion timestamp for **Add SFRA Hold**. A 1:15 PM slot can
match a 1:16 PM start. A 1:10 PM or 1:20 PM start needs review.

The returned counts separate **Started** at **Financial Responsibility
Agreement** with a pending task from **Completed** at **End - Accepted**.
Missing, ambiguous, failed or unexpected results stop verification. Do
not resend based on an empty error search. The check does not accept or
decline an agreement.

#### Recheck the operator's TEST hold after signing

For [issue #95](https://github.com/JoshuaKosakowsky/HigherEd_Automation/issues/95),
keep the original **Workflow Runs** request detail and the operator's
unfiltered **SOAHOLD** results open in the same signed-in TEST browser
context. Leave the Banner form free of unsaved edits. Call the read-only
helper from that session with the original request ID, displayed version
(for example, `V13.0.0`), eight-digit operator CWID and timezone-aware
schedule slot. Keep identifiers in memory.

```python
from workflows.sfra import workflow_runs

result = workflow_runs.check_release(
    request_page, soahold_page, request_id=request_id, version=version,
    cwid=operator_cwid, slot=slot,
)
```

The helper reloads the same request and checks **Workflow Data**. The
diagram alone shows both branches. A completed request must record
**Completed** and **i agree** on the agreement, then **Remove Person Hold**
for the same assignee and hold ID, then **End - Accepted**. The timestamps
must be in order and can share the same minute.

The [SOAHOLD check](../../../workflows/sfra/soahold.py) uses **Start Over**
and **Go**, verifying that Banner retains the original ID. It follows each
cell's `aria-labelledby` reference to pair **Hold Type** and **To** in the
same row, including when Banner displays the hold code in an editor. It
checks the full visible page and stops for review on filters, incomplete or multiple
pages, or unreadable AB dates. A blank row alone cannot prove an empty
account. The check requires Banner's no-records message for that case.

`result.released` requires both verified acceptance and zero active AB
holds. Inspect `result.runs` and `result.holds` separately if the agreement
is pending or a hold remains. Banner can keep an ended row for history.
An AB is active for this check only when its **To** date is later than
today on the workstation. For example, on January 1, 2099, a retained AB
ending January 1 counts as ended. A second AB ending January 2 blocks
confirmation. This check leaves the eligibility query below unchanged.
Recheck the original request if needed. Never submit it again to verify it.

## Selection rules

- At least one SFBRGRP row in the selected terms must have a registration group
  other than NULL or `NOT_ELIG`. A `NOT_ELIG` row does not override a separate
  qualifying row. Multiple matching rows or terms do not multiply the result.
- Any `AB` hold for the person starting **on or after** the cutoff excludes them.
  An earlier `AB` hold, an `AB` hold with no start date, or a different hold code
  does not exclude them. There is no end-date, release, or active-status filter.
- Use the current Banner identity (`SPRIDEN_CHANGE_IND IS NULL`), which Banner
  treats as one per person. Historical names and previous IDs do not appear.
  Distinct people with the same name remain separate.

For example, a synthetic student with current name Joshua, historical name Josh,
and qualifying rows in both `209910` and `209955` appears once when both terms
are entered. For a cutoff of `2098-11-04`, an `AB` hold from `2098-11-03` does
not exclude them, but an `AB` hold from `2098-11-04` does.

## Verification and extraction

Compare a first Insights download with the application export using the same
terms and cutoff. The app renders the term and date parameters in the same SQL
file, then adds two internal columns for checking row counts and continuity
across API pages. It omits those columns from Excel. Each page is a separate
database read.
