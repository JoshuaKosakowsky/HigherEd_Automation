"""Durable, per-user PaperCut scan inventory and filing verification."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date
import hashlib
from itertools import count
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from time import monotonic

from shared.mines_paths import (
    MinesPathError, get_cashnet_copies_directory, get_controller_documents_directory, get_papercut_scan_directory,
)
from shared.user_settings import get_user_settings_path
from .detection import NEEDS_REVIEW, Box, Finding, Mark, maker_key
from .documents import inspect_pdf, local_ocr, page_count, redact_pdf
from .maker_sharing import MakerPairs, MakerShare


FIELD_VERSION = 2


def _needs_field_refresh(status: str, version: int | None) -> bool:
    return status in ("Check", NEEDS_REVIEW, "Filed") and (version or 1) < FIELD_VERSION


def queue_path() -> Path:
    settings = get_user_settings_path()
    if settings is None:
        raise ValueError("Local app data is unavailable for this login.")
    # Documents/Tests pilot receipts cannot establish that a OneDrive copy was filed.
    return settings.parent / "check-scanning" / "queue.sqlite3"


def check_scan_output_directory(day: date | None = None) -> Path:
    controller = get_controller_documents_directory()
    if not controller.exists():
        return get_papercut_scan_directory() / "Redacted"
    if not controller.is_dir():
        raise NotADirectoryError(f"Check the Controller library in OneDrive: {controller}")
    return get_cashnet_copies_directory(day or date.today())


@dataclass(frozen=True)
class FiledScan:
    source_name: str
    source_digest: str
    output: Path
    output_digest: str


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _verify_filed_copy(path: Path, checksum: str) -> None:
    # A receipt may predate a July rollover or a change in synced libraries.
    fiscal_folder = path.parent
    shared = (fiscal_folder.parent == get_cashnet_copies_directory(date.today()).parent
              and re.fullmatch(r"FY[0-9]{2}", fiscal_folder.name) is not None)
    fallback = get_papercut_scan_directory() / "Redacted"
    if (not shared and fiscal_folder != fallback) or path.is_symlink():
        raise ValueError("The redacted copy is outside the filing destination.")
    try:
        version = fingerprint(path)
        unchanged = _file_digest(path) == checksum and fingerprint(path) == version
    except OSError as error:
        raise ValueError("The redacted copy is unavailable.") from error
    if not unchanged or path.is_symlink():
        raise ValueError("The redacted copy changed after approval.")


def inbox_versions(inbox: Path) -> dict[str, tuple[int, int, int]]:
    versions = {}
    for path in inbox.iterdir():
        if path.is_symlink() or path.suffix.lower() in {".tmp", ".partial", ".crdownload", ".part"}:
            continue
        try:
            if path.is_file():
                versions[path.name] = fingerprint(path)
        except OSError:
            continue
    return versions


def decode_finding(record) -> Finding:
    info = json.loads(record["finding"])
    return Finding(info["status"], [Mark(m["page"], m["kind"], Box(**m["box"])) for m in info["marks"]],
                   info["issuer"], info["number"])


def missing_redactions(marks: list[Mark]) -> tuple[str, ...]:
    marked = {mark.kind for mark in marks}
    return tuple(kind for kind in ("MICR", "Signature") if kind not in marked)


def is_pending_review(record) -> bool:
    return record["status"] not in ("Not a PDF", "Unrelated", "Dismissed", "Filed")


def review_output_path(record, issuer: str, number: str) -> Path:
    target = check_scan_output_directory() / output_name(issuer, number)
    if record["status"] == "Filed" and target.exists():
        for copy in count(2):
            candidate = target.with_stem(f"{target.stem} ({copy})")
            if not candidate.exists():
                return candidate
    return target


def _publish_copy(stage: Path, target: Path) -> None:
    # Windows rename refuses existing destinations. POSIX link gives the same guarantee.
    if os.name == "nt":
        os.rename(stage, target)
    else:
        os.link(stage, target)


class ScanQueue:
    def __init__(self, inbox: Path, database: Path, *, maker_directory: Path | None = None):
        self.inbox = inbox
        self.database = database
        self.maker_share: MakerShare | None = None
        database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scans (
                    name TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, ctime INTEGER,
                    digest TEXT NOT NULL, status TEXT NOT NULL, finding TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS scans_digest ON scans(digest);
                CREATE TABLE IF NOT EXISTS publications (
                    digest TEXT PRIMARY KEY, target TEXT NOT NULL, checksum TEXT NOT NULL,
                    completed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS repeat_publications (
                    digest TEXT NOT NULL, target TEXT NOT NULL, checksum TEXT NOT NULL,
                    PRIMARY KEY (digest, target));
                CREATE TABLE IF NOT EXISTS filing_corrections (digest TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS maker_corrections (
                    digest TEXT PRIMARY KEY, detected TEXT NOT NULL, approved TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS maker_publisher (
                    id INTEGER PRIMARY KEY CHECK(id=1), token BLOB NOT NULL);
            """)
            db.execute("UPDATE scans SET status=? WHERE status=?", (NEEDS_REVIEW, "Needs a look"))
            db.execute(
                "UPDATE scans SET finding=json_set(finding,'$.status',?) WHERE json_extract(finding,'$.status')=?",
                (NEEDS_REVIEW, "Needs a look"),
            )
            if maker_directory is not None:
                # Identify this local queue without exposing a login, machine name or scan digest.
                db.execute("INSERT OR IGNORE INTO maker_publisher VALUES(1, randomblob(16))")
                token, = db.execute("SELECT token FROM maker_publisher WHERE id=1").fetchone()
                self.maker_share = MakerShare(maker_directory, token.hex())
        self._publish_makers()

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def records(self, include_other: bool = False):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM scans WHERE status != 'Not a PDF' ORDER BY mtime, name").fetchall()
        return rows if include_other else [row for row in rows if is_pending_review(row)]

    def _local_makers(self) -> MakerPairs:
        with self.connect() as db:
            rows = db.execute("SELECT DISTINCT detected, approved FROM maker_corrections")
            return {(row["detected"], row["approved"]) for row in rows}

    def _publish_makers(self) -> None:
        if self.maker_share is not None:
            try:
                self.maker_share.publish(self._local_makers())
            except sqlite3.Error:
                # A sharing failure after commit must not report a failed PDF filing.
                self.maker_share.write_warning = "Maker sharing will retry when the local queue is available."

    def maker_suggestions(self, detected: str) -> tuple[str, list[str]]:
        """Return the review default and names available for manual completion."""
        key = maker_key(detected)
        pairs = self._local_makers()
        if self.maker_share is not None:
            if self.maker_share.write_warning:
                self.maker_share.publish(pairs)
            pairs.update(self.maker_share.other_corrections())
        matches = {name for scanned, name in pairs if key and key == scanned}
        default = next(iter(matches)) if len(matches) == 1 else detected
        return default, sorted({name for _, name in pairs}, key=lambda name: (name.casefold(), name))

    @staticmethod
    def _remember_maker(db: sqlite3.Connection, digest: str, detected: str, suggested: str, approved: str) -> None:
        # Accepting a suggestion is not independent evidence. Withdrawal of
        # the original correction must still remove its effect on later scans.
        if approved == suggested:
            return
        db.execute("DELETE FROM maker_corrections WHERE digest=?", (digest,))
        if maker_key(approved):
            db.execute(
                "INSERT INTO maker_corrections(digest, detected, approved) VALUES(?,?,?)",
                (digest, maker_key(detected), approved),
            )

    def known_versions(self) -> dict[str, tuple[int, int, int] | None]:
        with self.connect() as db:
            rows = db.execute("""
                SELECT name, size, mtime, ctime, status, json_extract(finding, '$.field_version') AS field_version
                FROM scans
            """)
            return {
                row["name"]: None if _needs_field_refresh(row["status"], row["field_version"])
                else (row["size"], row["mtime"], row["ctime"])
                for row in rows
            }

    def source(self, record) -> bytes:
        path = self.inbox / record["name"]
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != record["digest"]:
            raise ValueError("This source changed. Reopen it after the queue refreshes.")
        if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-4096:]:
            raise ValueError("The source PDF is incomplete. Wait for the scan to finish syncing.")
        return data

    def mark_unrelated(self, record) -> bool:
        with self.connect() as db:
            result = db.execute(
                "UPDATE scans SET status='Unrelated' "
                "WHERE name=? AND digest=? AND status NOT IN ('Not a PDF', 'Unrelated', 'Filed')",
                (record["name"], record["digest"]),
            )
            return result.rowcount == 1

    def filed_copies(self, digest: str) -> dict[Path, str]:
        with self.connect() as db:
            return self._filed_copies(db, digest)

    @staticmethod
    def _filed_copies(db: sqlite3.Connection, digest: str) -> dict[Path, str]:
        rows = db.execute(
            "SELECT target, checksum FROM publications WHERE digest=? AND completed=1 "
            "UNION ALL SELECT target, checksum FROM repeat_publications WHERE digest=?",
            (digest, digest),
        )
        return {Path(row["target"]): row["checksum"] for row in rows}

    def correct_filing(
        self, record, confirmed_copies: dict[Path, str], recycle: Callable[[Path], bool],
    ) -> dict[Path, str]:
        """Withdraw a mistaken filing and return copies that need manual cleanup."""
        digest = record["digest"]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT status FROM scans WHERE name=? AND digest=?", (record["name"], digest))
            row = current.fetchone()
            if row is None or row["status"] != "Filed":
                raise ValueError("The scan status changed. Reopen it to review the current filing.")
            if self._filed_copies(db, digest) != confirmed_copies:
                raise ValueError("The filed copies changed. Review the updated list before correcting the filing.")
            self.source(record)

            db.execute("INSERT OR IGNORE INTO filing_corrections VALUES(?)", (digest,))
            db.execute("UPDATE scans SET status='Unrelated' WHERE digest=?", (digest,))
            db.execute("DELETE FROM publications WHERE digest=?", (digest,))
            db.execute("DELETE FROM repeat_publications WHERE digest=?", (digest,))
            db.execute("DELETE FROM maker_corrections WHERE digest=?", (digest,))
            remaining = {}
            for path, checksum in confirmed_copies.items():
                other_owner = db.execute(
                    "SELECT 1 FROM publications WHERE target=? COLLATE NOCASE "
                    "UNION ALL SELECT 1 FROM repeat_publications WHERE target=? COLLATE NOCASE LIMIT 1",
                    (str(path), str(path)),
                ).fetchone()
                if other_owner:
                    remaining[path] = "This path is also recorded for another scan."
                    continue
                try:
                    _verify_filed_copy(path, checksum)
                    if not recycle(path):
                        remaining[path] = "Could not move this copy to the Recycle Bin."
                except ValueError as error:
                    remaining[path] = str(error)
                except OSError:
                    remaining[path] = "Could not move this copy to the Recycle Bin."
        self._publish_makers()
        return remaining

    def file(self, record, marks, issuer: str, number: str, *, expected_output: Path | None = None,
             suggested_issuer: str | None = None) -> FiledScan:
        finding = decode_finding(record)
        if finding.status == "Multiple check pages":
            raise ValueError("Separate or verify this multi-check packet manually before filing.")
        if suggested_issuer is None:
            suggested_issuer = finding.issuer
        target = review_output_path(record, issuer, number)
        if expected_output is not None and expected_output != target:
            raise ValueError("The destination changed. Review the new path and confirm again.")
        repeat_review = record["status"] == "Filed"
        if missing_redactions(marks):
            raise ValueError("Mark the MICR band and the issuer signature before filing.")
        source = self.source(record)
        name = record["name"]
        digest = record["digest"]
        if not repeat_review:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                old = db.execute("SELECT * FROM publications WHERE digest=?", (digest,)).fetchone()
                if old and Path(old["target"]).is_file():
                    old_target = Path(old["target"])
                    if _file_digest(old_target) != old["checksum"]:
                        raise ValueError("The previously filed copy has changed. Review the destination manually.")
                    db.execute("UPDATE publications SET completed=1 WHERE digest=?", (digest,))
                    db.execute("UPDATE scans SET status='Filed' WHERE digest=?", (digest,))
                    return FiledScan(name, digest, old_target, old["checksum"])
        if target.exists():
            raise FileExistsError("That filename already exists. Review the issuer and check number.")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Write only redacted data into the destination directory.
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".check-scan-", suffix=".tmp", delete=False) as tmp:
            stage = Path(tmp.name)
        try:
            redact_pdf(source, marks, stage)
            checksum = _file_digest(stage)
            filing = FiledScan(name, digest, target, checksum)
            if page_count(stage.read_bytes()) != page_count(source):
                raise ValueError("The output page count could not be verified.")
            self.source(record)
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT status FROM scans WHERE name=? AND digest=?",
                                     (record["name"], digest)).fetchone()
                if current is None or current["status"] != record["status"]:
                    raise ValueError("The queue entry changed. Refresh before filing.")
                if repeat_review:
                    # Keep the initial receipt for deduplication and track repeat copies for corrections.
                    db.execute("INSERT OR REPLACE INTO repeat_publications VALUES(?,?,?)",
                               (digest, str(target), checksum))
                    self._remember_maker(db, digest, finding.issuer, suggested_issuer, issuer.strip())
                    _publish_copy(stage, target)
                else:
                    pending = db.execute("SELECT target FROM publications WHERE digest=?", (digest,)).fetchone()
                    if pending and Path(pending["target"]).exists():
                        raise ValueError("A copy was already filed. Reopen the queue to reconcile it.")
                    db.execute("INSERT OR REPLACE INTO publications(digest,target,checksum) VALUES(?,?,?)",
                               (digest, str(target), checksum))
            if not repeat_review:
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    intent = db.execute("SELECT target, checksum FROM publications WHERE digest=?", (digest,)).fetchone()
                    if tuple(intent) != (str(target), checksum):
                        raise ValueError("Another review changed this filing. Reopen the queue.")
                    self._remember_maker(db, digest, finding.issuer, suggested_issuer, issuer.strip())
                    _publish_copy(stage, target)
                    db.execute("UPDATE publications SET completed=1 WHERE digest=?", (digest,))
                    db.execute("DELETE FROM filing_corrections WHERE digest=?", (digest,))
                    db.execute("UPDATE scans SET status='Filed' WHERE digest=?", (digest,))
            self._publish_makers()
            return filing
        finally:
            stage.unlink(missing_ok=True)

    def original_for_recycling(self, filing: FiledScan) -> Path:
        """Verify the filed bytes and the original immediately before recycling."""
        _verify_filed_copy(filing.output, filing.output_digest)
        with self.connect() as db:
            if db.execute("SELECT 1 FROM filing_corrections WHERE digest=?", (filing.source_digest,)).fetchone():
                raise ValueError("The filing was withdrawn and the original scan was kept.")
        return self._verified_original(filing.source_name, filing.source_digest)

    def skipped_for_recycling(self, name: str, digest: str) -> Path:
        """Only an explicitly selected skip still pending review can be discarded."""
        with self.connect() as db:
            row = db.execute("SELECT status FROM scans WHERE name=? AND digest=?", (name, digest)).fetchone()
        if row is None or not is_pending_review(row):
            raise ValueError("The skipped scan changed or is no longer pending review.")
        return self._verified_original(name, digest)

    def _verified_original(self, name: str, digest: str) -> Path:
        path = self.inbox / name
        if path.parent != self.inbox or path.is_symlink() or not path.is_file():
            raise ValueError("The original scan is unavailable.")
        version = fingerprint(path)
        if _file_digest(path) != digest or fingerprint(path) != version or path.is_symlink():
            raise ValueError("The original scan changed after review.")
        return path

    def recycling_batch(
        self, saved: dict[str, FiledScan], skipped: dict[str, str],
    ) -> tuple[list[Path], list[str]]:
        """Verify the selected scans and report any that must stay in PaperCut."""
        checked = {}
        kept = []
        for name in (*saved, *skipped):
            try:
                original = self.inbox / name
                versions = {original: fingerprint(original)}
                if name in saved:
                    filing = saved[name]
                    try:
                        versions[filing.output] = fingerprint(filing.output)
                    except OSError as error:
                        raise ValueError("The redacted copy is unavailable.") from error
                    original = self.original_for_recycling(filing)
                else:
                    original = self.skipped_for_recycling(name, skipped[name])
                checked[original] = versions
            except ValueError as error:
                kept.append(f"{name} — {error}")
            except (OSError, sqlite3.Error, MinesPathError):
                kept.append(f"{name} — The original scan could not be verified.")

        # Hashing a large batch can take time. Check early files again before dispatch.
        ready = []
        for original, versions in checked.items():
            try:
                if all(not path.is_symlink() and fingerprint(path) == version for path, version in versions.items()):
                    ready.append(original)
                    continue
            except OSError:
                pass
            kept.append(f"{original.name} — A file changed or became unavailable during verification.")
        return ready, kept


def output_name(issuer: str, number: str) -> str:
    issuer, number = issuer.strip(), number.strip()
    if not issuer or not number:
        raise ValueError("Enter the company name and check number.")
    if not re.fullmatch(r"[0-9A-Za-z-]+", number):
        raise ValueError("Use letters, digits or hyphens in the check number.")
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', issuer):
        raise ValueError('Remove any forbidden Windows filename characters from the company name (< > : " / \\ | ? *).')
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\.", issuer, re.I):
        raise ValueError("Edit the company name so it can be used in a Windows filename.")
    if len(issuer) + len(number) > 210:
        raise ValueError("Shorten the company name or check number so the filename fits.")
    return f"{issuer} - {number}.pdf"


class ScanIntake:
    def __init__(self, queue: ScanQueue, recognize=None):
        self.queue = queue
        self.recognize = recognize
        self.observed = {}

    def poll(self, stop=lambda: False) -> None:
        """Reconcile the entire directory; duplicate events or a restart need no special handling."""
        now = monotonic()
        files = inbox_versions(self.queue.inbox)
        known = self.queue.known_versions()
        with self.queue.connect() as db:
            for name in known.keys() - files.keys():
                db.execute("DELETE FROM scans WHERE name=?", (name,))
        self.observed = {name: value for name, value in self.observed.items() if name in files}
        for name, version in files.items():
            if stop():
                return
            if known.get(name) == version:
                continue
            last, since = self.observed.get(name, (None, now))
            if last != version:
                self.observed[name] = (version, now)
                continue
            if now - since < 2 or not version[0]:
                continue
            path = self.queue.inbox / name
            try:
                with path.open("rb") as src:
                    head = src.read(1024)
                    if b"%PDF-" not in head and path.suffix.lower() != ".pdf":
                        with self.queue.connect() as db:
                            db.execute("INSERT OR REPLACE INTO scans VALUES(?,?,?,?,?,?,?)",
                                       (name, *version, "", "Not a PDF", "{}"))
                        continue
                    data = head + src.read()
                if fingerprint(path) != version:
                    continue
            except OSError:
                continue
            digest = hashlib.sha256(data).hexdigest()
            with self.queue.connect() as db:
                duplicate = db.execute("""
                    SELECT finding, status, json_extract(finding, '$.field_version') AS field_version
                    FROM scans WHERE digest=? ORDER BY field_version DESC, (name=?) DESC LIMIT 1
                """, (digest, name)).fetchone()
            if duplicate and not _needs_field_refresh(duplicate["status"], duplicate["field_version"]):
                info, status = duplicate["finding"], duplicate["status"]
            else:
                if self.recognize is None:
                    self.recognize = local_ocr()
                try:
                    if b"%%EOF" not in data[-4096:]:
                        raise ValueError("Incomplete PDF")
                    finding = inspect_pdf(data, self.recognize)
                except (OSError, ValueError, RuntimeError):
                    finding = Finding("Could not read")
                if duplicate:
                    # Refresh suggestions once without replacing earlier marks,
                    # multi-check safeguards or the cashier's filing decision.
                    cached = json.loads(duplicate["finding"])
                    status = duplicate["status"]
                    if finding.status in ("Check", NEEDS_REVIEW):
                        cached.update(issuer=finding.issuer, number=finding.number)
                else:
                    cached, status = asdict(finding), finding.status
                info = json.dumps({**cached, "field_version": FIELD_VERSION})
            # A long OCR pass must not replace a newer scan or a cashier's decision.
            try:
                if fingerprint(path) != version:
                    continue
            except OSError:
                continue
            with self.queue.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                corrected = db.execute("SELECT 1 FROM filing_corrections WHERE digest=?", (digest,)).fetchone()
                filed = db.execute("SELECT completed FROM publications WHERE digest=?", (digest,)).fetchone()
                if corrected:
                    status = "Unrelated"
                elif filed and filed["completed"]:
                    status = "Filed"
                db.execute("""INSERT INTO scans VALUES(?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                    size=excluded.size,mtime=excluded.mtime,ctime=excluded.ctime,digest=excluded.digest,
                    status=CASE WHEN scans.digest=excluded.digest THEN scans.status ELSE excluded.status END,
                    finding=excluded.finding""", (name, *version, digest, status, info))
