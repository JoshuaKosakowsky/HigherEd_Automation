# PaperCut check scan review

The **Cashier → Check Scan Review** workflow watches the top level of the
signed-in user's business OneDrive folder `Apps/Scans for PaperCut MF`.
All locally readable PDFs are eligible regardless of filename, employee login,
case or batch. It recognizes PDFs by content even if a name has lost its
extension. Temporary transfer files are skipped. The watcher waits for two
unchanged observations before opening a file and checks again after reading.
On startup it checks the whole folder, including older scans.

## Running on a workstation

Run the usual `setup.ps1` after installing this development update. The pinned
PDFium renderer and RapidOCR CPU models run on the workstation. Models ship with
the installed wheel. The workflow uses no remote OCR service.
An empty intake opens normally and waits for scans. If the workflow reports
missing PDF or OCR components, close the app, run `setup.ps1` from the updated
repository, and reopen the app.

An administrator can assign **Check Scan Review** (`check_scan_review`) to the
Cashier view under **Staff access → Manage views & permissions**. Opening it
starts intake and catches up while the review queue is open. The check watcher
has its own single-instance lock and never opens a per-file prompt.

For background intake, run `setup/setup_report_filing_watcher.ps1 -CheckScans`
once under the cashier's Windows login. This installs and starts a separate
limited, per-user scheduled task.

The OneDrive filing queue is stored at
`%LOCALAPPDATA%/HigherEdAutomation/check-scanning/queue.sqlite3`.
The first run indexes the PaperCut inbox again. It uses a fresh filing history
so a pilot copy in `Documents/Tests` cannot count as a OneDrive filing.
It stores source filenames, change information, content fingerprints, status,
suggested company and serial, boxes, and filing receipts. Page images, full OCR
text, MICR contents and signatures are not stored in the queue. A renamed copy
of previously filed content is recognized by its fingerprint on the same
workstation.

This update refreshes older **Check**, **Needs Review** and **Filed**
suggestions once for originals still in PaperCut. The watcher keeps existing
redaction boxes, filing receipts and queue decisions. The first
pass can take longer for a large inbox. Reopen a scan after intake catches up
to see updated suggestions.

## Recognition and review

Each PDF is treated as one check and its supporting pages. OCR inspects every
page. It looks directly for the paired E-13B transit symbols and the spacing of
the nine intervening routing digits, even when OCR cannot read the symbols.
Recognized MICR delimiters with digits or a routing checksum beside another
numeric field also provide strong evidence. Check-face labels can corroborate a
long numeric band when OCR joins the fields. The band can occur anywhere on a
page. A weak band, pay-to-order text alone or an unreadable image needs review.
Ordinary invoice text alone is ignored. No confidence level files a PDF.

### Filename suggestions

The scanner looks for the maker and number on the detected check page.
The pay-to line and MICR band help locate the header even when a stub
occupies most of the sheet.

- **Check number** accepts printed labels such as `CHK #`, `No.` and
  `Check Number`, including a value beside or below a separate label.
  A separate numeric field in the MICR band can corroborate a printed
  candidate. For example, a printed `000482` matching a serial of `482`
  keeps its leading zeros. The [MICR on-us fields](https://x9ware.com/wp-x9assist-help/Micr_Line.html)
  vary by bank, so the band alone never supplies a filename.
- **Company / issuer** favors an explicit maker or drawer label, then looks
  for a unique organization or a name immediately above its mailing address.
  For example, `North Shore Dental` above `123 Example Street` can qualify
  without a company suffix. Competing names leave the field blank.

Check both suggestions before approval. Either field can be edited.

### Remembered makers

When a cashier edits **Company / issuer** and successfully files the PDF,
Check Scan Review saves the correction locally and shares it through the
Bursar OneDrive folder. Opening the queue also publishes corrections learned
on that PC before sharing was enabled. Each check looks up the latest locally
synced names when its review opens, even in an existing batch. A review
already on screen keeps the cashier's edits.

For example, correcting `N0rth Shore, L.L.C.` to `North Shore LLC` also
matches a later reading of `N0RTH SHORE LLC`. Matching ignores capitalization,
extra spaces, periods and commas. It keeps spelling and legal suffixes distinct.
The **Remembered** label identifies a suggestion. The arrow in the field
restores the name read from this scan. Editing still resets approval.

If two cashiers approve different names for the same reading, the field
keeps the scanned name. A blank reading stays blank. Typing the start of a
name offers previously corrected makers from all available queues.

Each local queue writes one `check_makers.<random-id>.json` beside
`gui_access.json` under the business OneDrive root in
`GRP-Bursar Office - General\Y-Brswork\Staff Folders\.highered_automation`.
Separate files let two cashiers save while offline without replacing each
other's changes. OneDrive sync determines when another PC sees an update.
The files contain a format version and distinct pairs of normalized scanned
names and approved names. Scan fingerprints, check numbers, MICR data and
filing receipts stay out of these files. The background watcher stays local.

Anyone with read access to these files can see maker names. Cashiers need
permission to read shared names and create and replace their own JSON file.
Check Scan Review leaves the access policy and its permissions unchanged.
If the folder is missing or a file cannot be written, the queue displays a
warning and keeps the correction locally. Sharing retries on the next review
or queue launch. Unreadable files are skipped and left intact.

Replacing a PC or resetting its local queue assigns a new file ID. The old
file continues supplying suggestions. To identify it before retiring a
queue, read the ID from that queue's SQLite database with
`SELECT lower(hex(token)) FROM maker_publisher WHERE id = 1`. Retain the
file to keep those names or archive it outside the shared folder to withdraw
that queue's suggestions once the old queue is out of use.

Removing the PaperCut original after filing keeps the correction. Withdrawing
a mistaken filing with **Not a check** removes that scan's contribution on
the originating PC and updates its shared file. An independently approved
correction from another check still counts. Skips, failed saves and accepting
an unchanged suggestion do not teach new names.

### Managing shared corrections

Active administrators can open **Workflows → Check Scan Review → Manage
learned makers** without starting the scanner. Search or sort by the
normalized scanned name, the name originally learned or the current
suggestion. **Manual entry only** identifies names offered when typing
without a usable scanned name. The list includes corrections that have
reached the shared folder, with identical pairs shown once.

- **Edit name** changes the suggestion for that exact scanned and learned
  name pair. For example, changing `North Shroe LLC` to `North Shore LLC`
  corrects future suggestions for `n0rth shore llc` on every synced PC.
- **Delete** asks for confirmation and removes that pair from automatic
  suggestions and manual completion. Other pairs can still supply the same
  name. **Show deleted** reveals removed entries.
- **Restore original** reverses an edit or deletion and reinstates the
  originally learned name. The scanned text, filed PDFs and filenames stay
  unchanged throughout.

The app checks the active administrator role when loading and saving.
`check_makers.admin.json` beside `gui_access.json` stores each affected
pair and its replacement, with a null replacement for a deletion. Cashier
queues apply these decisions to both local and shared names when a review
opens. This prevents republication from undoing an edit or deletion.
Withdrawing the last source stops the suggestion. The decision still
applies if the exact pair is learned again. If the decision file is damaged,
learned suggestions pause and manual review remains available.

OneDrive file permissions govern direct access outside the app. All
cashiers need read access to the decision file. Administrators need to
create and replace it. A local lock and a final comparison catch visible
conflicts. Let OneDrive finish syncing and use **Reload** before editing
from another PC, since simultaneous offline updates can conflict.

### Review controls

- **Check** and **Needs Review** appear in the queue. **Could not read** indicates
  an incomplete or unreadable PDF. Replace or resync the source to retry it.
- Use **Not a check** on the highlighted queue item or next to **Skip for now**
  in the preview to mark the scan **Unrelated**. It remains available under
  **Show all scans**, and the original stays in the PaperCut inbox.
- For a mistakenly **Filed** scan, **Not a check** asks you to confirm the
  correction. It moves recorded copies from the filing folder to the Recycle
  Bin if they still match the saved files. Review any copies the app reports
  it could not verify or recycle.
- **Show all scans** also reveals unrelated, previously dismissed, and filed
  items. Reopen a filed scan to correct its redactions. When the desired
  filename exists, approval adds a number such as `(2)` to the new copy.
- The PaperCut inbox shows **Filename** and **Status** in separate columns.
  Filter by filename or sort by filename or scan date. Check the files
  you want to process and choose **Review queue**. **Select All** checks
  every file in the filtered list. Selections persist through filtering and
  sorting. **Deselect All** clears every selection, including hidden files.
  Double-click either column to review that scan on its own.
- Each new batch starts with the review window maximized at 100% zoom.
  The next scan keeps your monitor, window position, size, maximized state
  and zoom, even if you skip the current scan or mark it **Not a check**.
  Both windows have standard minimize, maximize and restore controls.
  Restore a window to resize it by dragging its edges. Hold **Ctrl** and
  scroll over the page to zoom around the pointer. Scroll normally to move
  through the page.
  **Fit page** shows the whole sheet. **Back to queue** returns to the picker.
- **Check details** sits beside the page preview. Verify the issuer, printed
  check number and proposed filename under **Save to**. Scroll that field to
  see the full folder path. Hover over a shortened scan name to see it in full.
- A suggested MICR box covers the line as a unit. A printed signature label
  can locate a proposed signing area.
  Missing or inaccurate suggestions require manual correction. Use the page
  controls and zoom, select a box type and drag to draw, drag a box to move it,
  or drag a corner to resize. Click a box and press **Delete** or choose
  **Delete selected** to remove it. **Undo** restores the last edit.
  **Skip for now** advances to the next selected scan without saving a copy.
- Inspect backup pages and the opaque **Redacted preview**. If a single scan
  contains separate checks or unrelated documents, separate the packet before
  filing. Multiple detected check pages are held for manual handling.
- **Check details** shows the remaining steps. Open every page, add any missing
  MICR or signature boxes, and resolve filename errors. The review confirmation
  stays above the action buttons even when you scroll through the details.
  Check it to enable **Approve & Next**. Changes to the filename or boxes
  require a fresh confirmation.
- **Approve & Next** follows the batch selected when review started, including
  any previously filed scans explicitly selected for retesting. **Queue complete**
  shows the count and filenames of the saved copies, their destination, and
  any skipped or unrelated scans. **Keep all originals and close** is the default.
- Under **Skipped scans**, check individual bad scans or use **Select All**
  and **Deselect All**. Only pending scans are selectable, and they start
  unchecked. The buttons leave **Delete originals for saved checks** unchanged.
  Clear that checkbox to discard only the selected skips. For example, two
  approved checks and one skipped scan start with two originals selected.
  Selecting the skipped scan increases the count to three.
- **Confirm deletion** shows the count and sends the selected originals to
  the Recycle Bin in one Windows operation. The app checks each original
  against the reviewed file and each saved PDF against its filing receipt.
  A skipped scan has no new copy to verify. The summary reports files that
  could not be verified or moved.

## OneDrive output

The app shows the full destination before approval and creates missing
folders on first save. The workstation's filing date determines the fiscal
year using the July rollover. For example, June 30, 2026 uses `FY26` and
July 1, 2026 uses `FY27`. With the Controller library present, a July filing
for Example Company and serial 000482 goes here.

```text
%OneDriveCommercial%/GRP-Office of the Controller - Documents/Accounting/Accounting (Shared)/CASHIER/CASHNet Copies/FY27/Example Company - 000482.pdf
```

If the Controller library itself is absent, the destination is
`%OneDriveCommercial%/Apps/Scans for PaperCut MF/Redacted`. This subfolder
is outside the top-level intake. An existing Controller library with a
missing fiscal-year folder uses the shared path. A write failure there
leaves the scan open for review. OneDrive handles synchronization after
the app saves the local file.

Approval checks the source fingerprint,
renders each displayed page onto new pixels, blacks out the selected areas, and
embeds only those resulting images in a fresh PDF. This deliberately removes
text layers, attachments and interactivity throughout the packet, including
backup pages. Page sizes and order are preserved. The staged copy is reopened
to verify its page count before publication. Existing destination files are
never overwritten. Keep originals to make later redaction changes possible.

For workstation acceptance, use synthetic small checks, full-sheet stubs,
check-plus-backup packets, ordinary invoices, rotated or faint scans, and two
issuers with similar names. Verify the queue, editable marks, filed copy,
destination and time per packet on the actual printer and workstation.
