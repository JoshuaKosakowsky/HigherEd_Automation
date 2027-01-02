# HigherEd Automation

This repository contains the Colorado School of Mines automation tools used by
the Bursar's Office and related business processes.

The instructions below are written for Windows users. You do not need to know
Python to set up or run the standard workflows.

## First-time setup

### 1. Confirm the prerequisites

Before starting, make sure:

- You are using a Mines-managed Windows computer.
- The complete `HigherEd_Automation` folder is synchronized to your computer.
- You have an internet connection.
- Python 3.11 or newer is installed.

If Python is not installed, download the current 64-bit Windows installer from
[python.org](https://www.python.org/downloads/windows/). During installation,
select **Add python.exe to PATH**.

### 2. Open PowerShell in this folder

Open the `HigherEd_Automation` folder in File Explorer. Right-click an empty
area in the folder and select **Open in Terminal**.

The PowerShell prompt should now show that it is inside the
`HigherEd_Automation` folder.

### 3. Run setup

Copy this command, paste it into PowerShell, and press Enter:

```powershell
.\setup.ps1
```

Setup creates a private Python environment inside this repository, installs
the required packages, verifies them, installs Playwright browser support, and
asks for your name and initials. It also installs the PowerShell shortcuts used
to run the automation tools and creates a **Mines Bursar Automation** desktop
shortcut. Your user details are stored only under your Windows account and can
be changed by running setup again. Setup may take several minutes the first
time.

The desktop interface uses PySide6 (Qt). When updating from version 0.4,
run setup again to install its new dependency. Setup verifies a real Qt window;
the desktop launcher no longer depends on Tcl/Tk.

Setup is successful when the terminal displays:

```text
SETUP COMPLETE
```

You do not need to activate Python manually. You can safely run `setup.ps1`
again after an update or if package installation was interrupted.

### If PowerShell says scripts are disabled

Run this command once:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

Enter `Y` if PowerShell asks for confirmation, then run `setup.ps1` again.

### 4. Open Mines Bursar Automation

Double-click **Mines Bursar Automation** on the Windows desktop. The app starts
with the repository's private Python environment; staff do not need to activate
Python or keep a PowerShell window open.

Available workflows are based on the signed-in Windows login and the shared
GUI access policy maintained by administrators from inside the app. The name saved
during setup is used only for the welcome message. Every view groups available
workflows alphabetically by primary role. Shared workflows keep their original
role heading, so backup cashiers see their assigned cashier jobs under **Cashier**.
Open **Bursar → Student Testing Population** and select **Fee Assessment** for a semester or **1098-T**
for a calendar year. Both use the [population testing pipeline](workflows/population_testing/README.md).
Other workflows include the manual-download **Refund Review** and the
SFTP-backed **Textbook Brokers** preparation and archive workflow. Its second
step requires confirmation that TSPLOAD applied successfully in Banner. File inputs accept
a typed or pasted path, the Browse button, or a file dropped from Explorer.
Existing command-line workflows remain available.

Admins also have a shared **Bursar Office Calendar** with a Gantt timeline for
recurring deadlines and linked coverage periods. Items apply to Everyone or
existing staff roles, with optional selections of individual people beneath
each role. Unassigned roles or people remain visible.
Use **Groups…** to organize existing items under headings such as Annual PCI
Cycle. Each part retains independent dates, recurrence, and reminders.
Compact group timelines keep those individual dates and coverage periods visible
when collapsed. Optional semester colors and filtering distinguish Fall, Spring,
Summer, and general work without inferring a semester from its date. Older
calendar files load without re-entry; update all calendar editors to 0.18.0 before
saving the new format.
Weekend adjustments are proposed for admin review, and reminders
appear inside the app without task completion tracking. See the
[Bursar Office Calendar instructions](app/gui/operations_calendar.md).

**1305 Graduate Contract Recon** is available to the **Grad Contract Sponsor**
view through uploaded Workday and Banner Insights exports. Both Workday inputs
accept multiple exports, so separate years can be uploaded together.
Administrators can also extract Banner activity directly from PROD Insights. The workflow produces
document/CWID reconciliation, period totals, verification and exception tabs,
plus a combined view that replaces matched SIS summaries with Banner detail.
Detail codes are entered explicitly with no defaults. See the
[1305 workflow instructions](data_processing/graduate_contract_recon/README.md)
for matching rules and the permission grant needed in existing shared policies.

**CSMF Recon** (0.30.0) imports Workday journal activity and Trial Balance
opening balances into loan worksheets. FY balances are saved on the shared
Bursar drive and displayed with their individual upload dates before running.
Partial Trial Balance uploads update only included projects; missing balances
can stay blank while their loan tabs and activity remain available.
As of 0.30.5, 1621 SIS rows are Loan Activity (disbursements or reversals), and
sources containing Journal are Payments; other 1621 sources remain unclassified.
As of 0.30.8, every debit has its sign flipped in Adjusted Amount, while credits
retain their source value. The workbook opens on **CSMF Payable**, followed by
**CSMF Receivable**, **Current Period Activity**, and **Current FY Activity**.
Current Period Activity reports the previous month on run days 1–10 and the
current month from day 11 onward. Current FY Activity summarizes all uploaded FY
activity. Pending Items compares raw and adjusted 1621 ending principal. See the
[CSMF technical guide](data_processing/csmf_loans/README.md).

**W&F - Banner Recon** (0.23.4) compares one combined Banner collections
report with batch Williams and Fudge uploads. Administrators may query PROD;
staff upload the combined report. Output includes Students in Collections,
W&F Collections/Returned and Reconciliation, with fee-adjusted principal totals,
account differences and returned flags. Unisa verification filenames are omitted.
As of 0.30.37, the default output is the current fiscal year and period under
`Collections\W&F\Quarterly Recon` in shared Mines OneDrive.
See the [W&F workflow guide](data_processing/wf_mines_balance_recon/README.md).

Administrators can run [1098-T Reconciliation](query/AR/tax_1098t/README.md)
under **Assistant Bursar**. Upload an Excel CWID list, select the calendar tax
year and choose TEST or PROD. The review workbook compares four TSAAREV totals
to TSATAXN and shows which transactions and carryover explain the amounts.

Administrators can run [Write-Off Activity Review](query/AR/activity/README.md)
to look up the latest TSAAREV Transaction Date for CWIDs in column A of an
Excel workbook. The review leaves eligibility decisions and Banner records unchanged.

Administrators can run **Historical Trends** with direct PROD Insights extraction,
checked monthly pages, and separate annual source CSVs. It uses July–June Feed
Dates and preserves the existing analysis. **Refresh Banner Detail Codes**
initializes/updates the shared reference from PROD; SQL trends runs also refresh
it automatically, while uploads use the saved reference. See
[Historical Trends instructions](workflows/trends/README.md).

Administrators can run **Canadian TL11A Review** with a CWID and calendar tax
year in the GUI. It defaults to TEST, reconciles paid tuition allocations,
includes scholarships, excludes FEIT/CFEE, and checks course durations including
Summer. A new output directory contains a review workbook, complete source CSVs
and an audit manifest with the published annual USD/CAD rate. Unresolved
allocations or course dates withhold amounts; cross-year payments withhold CAD.
Attendance/degree confirmation and certificate preparation remain administrator
review steps; this workflow does not fill a PDF. The
[command-line workflow](workflows/canadian_tax/README.md) also supports rebuilding
reviews from downloaded source ZIPs without Insights sign-in.

### App updates

Choose **App updates** in the sidebar to see the installation's branch and the
running version and Git revision. Staff installations follow stable `main`.
Choose **Check for updates** to look for updates to the configured branch. If an
update is available, close other automation tools and choose **Install update**. After
installation, close the app and reopen it using the desktop shortcut. If the
screen says setup is required, ask your administrator to run `setup.ps1` before
reopening. The updater downloads code; it does not install Python packages or
refresh scheduled tasks and shortcuts.

This feature requires Git on PATH and a separate Git clone for each workstation,
with a tracking branch and repository authentication already configured by the
administrator. A downloaded ZIP or copied folder without Git metadata cannot
update this way. Do not share one live Git working directory between employees
or concurrently update a checkout through OneDrive. Normal staff updates do not
require terminal commands. Administrators can choose `main` or `Development`
from the **Update branch** dropdown. The active administrator marked **Protected**
in staff access can also use **Refresh branches** to test other published
branches on their own installation. See the
[GUI update details](app/gui/README.md#app-updates) for branch switching and
[release process](tests/README.md#ci-checks-and-staff-releases) for promotion.

### Optional PowerShell shortcuts

The shortcuts are the normal way to run the automation tools on computers that
need a workflow that has not yet moved into the desktop app. Setup installs them
automatically. Close PowerShell after setup completes, then open a new PowerShell
window. The shortcuts will load without any additional commands.

The following commands will now be available:

| Shortcut | Action |
| --- | --- |
| `open-auto` | Opens the repository folder in PowerShell. |
| `start-setup` | Runs setup again. |
| `test-automation` | Runs all automated repository tests. |
| `start-population-testing` | Runs Population Testing with default settings. |
| `start-refunds` | Runs the read-only refund review workflow. |
| `start-trends` | Runs Historical Trends from annual workbooks with default settings; administrators can also run checked PROD SQL extraction in the app. |
| `start-textbook-brokers` | Runs Textbook Brokers. |
| `archive-textbook-brokers` | Archives the current Textbook Brokers term after Banner upload. |
| `setup-report-watcher` | Installs or updates the Cashier Downloads watcher for the signed-in employee. |

GUI architecture, developer launch instructions, and the rollout boundary are
documented in [app/gui/README.md](app/gui/README.md).

Developer verification uses the existing Python and PowerShell test runner.
GitHub Actions runs it on a hosted Windows machine without installing anything
on staff laptops. See [tests and CI instructions](tests/README.md) for local
commands, GitHub results, and the separate branch rules needed before rollout.

## Cashier report filing watcher

This optional role-specific tool watches the signed-in employee's Downloads
folder and ignores unrelated files silently. A matching report opens a
confirmation window showing its report date, final filename, fiscal period, and
complete destination before anything is moved or transformed.

Submission confirmations named `Submission_Confirmation_MM_DD_YYYY_HH_MM_SS.pdf`
default to the filename's date and the employee's saved initials. The confirmation
allows another cashier's initials and an optional `2723` bank suffix. The watcher
also handles JPMLB transaction results named
`Transaction_Results_MM_DD_YYYY_HH_MM_SS.csv`; those CSVs are converted to
formatted XLSX workbooks and routed to the Cashier Payments fiscal-period folder.
Configuration and installation instructions are
in [workflows/report_filing/README.md](workflows/report_filing/README.md).

## Trusted browser sessions

Repository Playwright automation uses one persistent, machine-local profile per
browser channel. On Windows, Chrome automation—including Insights TEST, Insights
PROD, MyMines, and Banner—shares:

```text
%LOCALAPPDATA%\HigherEdAutomation\Playwright\Shared_Chrome
```

Connections and SFRA reuse this profile after Chrome or the app closes.
No tab needs to stay open between jobs. When MyMines offers **Keep me
signed in** or **Keep me logged in**, the sign-in helper checks it, including
for manual logins. MyMines determines how long it recognizes the device
and when MFA is required. Session-only cookies expire when Chrome closes.
API sessions remain separated by environment in Windows
Credential Manager. Chrome is the default on Windows and macOS. Edge remains
available as an explicit fallback and uses a different profile;
sharing one Chromium data directory between browser products can corrupt it.

For Banner, run:

```powershell
.\powershell\credentials\setup_trusted_session.ps1 -System Banner -Browser chrome
```

For Mines, run:

```powershell
.\powershell\credentials\setup_trusted_session.ps1 -System Mines -Browser chrome
```

A browser window will open using the same Chrome automation profile for either
command. Log in normally and complete 2FA. Separate device trust prompts
remain manual. When login is complete, return to PowerShell and press Enter. An
Insights **Connect and sign in** flow also initializes this profile, so a
separate setup command is not required merely to use Insights.

Only one automation browser can use a profile at a time. Finish desktop
workflows before launching a standalone command with that profile. The profile
may contain SSO cookies and local storage. Never copy it, synchronize it through
OneDrive, commit it, or share it. **Sign out** on the Insights Connections page
revokes its API session but does not erase browser cookies. Previous
`Playwright_Profiles\Banner_*` and `Playwright_Profiles\mines_*` directories are
not imported or deleted automatically.

## Troubleshooting

### Python was not found

Install the current 64-bit Windows version of Python from
[python.org](https://www.python.org/downloads/windows/). Select
**Add python.exe to PATH**, close PowerShell, reopen it in this folder, and run
`setup.ps1` again.

### The `.venv` environment is incomplete or uses an old Python version

Close any automation programs, rename the `.venv` folder to `.venv_old`, and
run `setup.ps1` again. After setup succeeds and the workflows run correctly,
the old folder can be deleted.

### Package or browser installation failed

Confirm that the computer is connected to the internet and rerun:

```powershell
.\setup.ps1
```

Setup is safe to rerun and will reuse a valid existing environment.

### The desktop app cannot find the Qt Windows platform plugin

If setup fails at step 4 with `Could not find the Qt platform plugin "windows"`,
close automation programs and run this command from the updated repository:

```powershell
.\setup.ps1 -RepairGui
```

This re-downloads and reinstalls the GUI package at the version pinned in
`requirements.txt`, including its matching dependencies. Ordinary setup can
report "already satisfied" even when a package's DLL files are missing.
Setup then checks the plugin location and initializes a real Qt window.
The desktop launcher also checks native Qt initialization before opening the
hidden application and writes diagnostics to
`%LOCALAPPDATA%\HigherEdAutomation\gui-runtime-check.log`.

If repair still fails, give IT the setup output and that log. They show the
plugin location, inherited Qt environment settings, and plugin loading errors.
IT can check for quarantined DLLs, conflicting Qt settings, or missing runtime
dependencies; do not disable endpoint protection or download individual DLLs.

Each laptop needs its own setup-created `.venv`; do not copy an environment
from another computer. If the repository is in OneDrive, keep it available
locally using **Always keep on this device**. A successful install followed by
missing files needs investigation rather than repeated reinstallations.

For incoming checks, **Cashier → Check Scan Review** opens the PaperCut
intake and approval queue. See the [check scan workflow](workflows/check_scanning/README.md)
for workstation setup, OneDrive filing locations and batch cleanup.

The report watcher uses PowerShell/Windows Forms independently of Qt. For an
RDC failure, check the exact downloaded filename, the employee's access to the
Daily Closing destination, and
`%LOCALAPPDATA%\HigherEdAutomation\report-filing\report-filing.log`. See the
[watcher instructions](workflows/report_filing/README.md).

### A workflow cannot find its input

Read the missing-file path shown in the error. Confirm that the input filename
matches exactly and that OneDrive has finished synchronizing it.

### A workflow failed after it started

Review the newest file under `logs`. Preserve that log when requesting support;
it identifies the stage that failed without requiring another production run.

The desktop application writes its technical log under `logs/gui`. Use **Open
Log Folder** on a workflow page to locate it without opening PowerShell.

## Repository line endings

The root `.gitattributes` keeps repository text files in LF format on Windows
and macOS, overriding machine-specific Git newline conversion. Keep source
files as LF when editing. Git automatically detects binary files. Generated
operational files continue to use the newline formats defined by their exporters.
