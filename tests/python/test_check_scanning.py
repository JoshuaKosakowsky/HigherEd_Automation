"""Exercise PaperCut intake and permanent redaction using synthetic documents only."""

from datetime import date
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np
import pypdfium2 as pdf

from shared.mines_paths import (
    get_cashnet_copies_directory, get_controller_documents_directory, get_papercut_scan_directory,
    get_shared_gui_access_path,
)
from app.gui.services.check_scanning import MakerAdminError, MakerCorrectionStore
from app.gui.services.process import python_module_launch
from workflows.check_scanning.detection import Box, Line, Mark, inspect_page
from workflows.check_scanning.documents import inspect_pdf, page_count, page_pixels, redact_pdf
from workflows.check_scanning.intake import (
    ScanIntake, ScanQueue, check_scan_output_directory, decode_finding, output_name, review_output_path,
)


def picture(check=False):
    h, w = (420, 1000) if check else (700, 550)
    pixels = np.full((h, w, 3), 255, np.uint8)
    labels = [(32, 42, "SAMPLE INVOICE"), (32, 100, "Invoice 0987")] if not check else [
        (40, 45, "Example Company LLC"), (710, 48, "Check #000482"),
        (40, 143, "Pay to the order of"), (570, 152, "123.00"),
        (620, 277, "Sample Signer"), (620, 308, "Authorized Signature"),
        (65, 371, "123456780   44000123456   000482"),
    ]
    for x, y, text in labels:
        cv2.putText(pixels, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 0, 0), 2, cv2.LINE_AA)
    return pixels


def packet(*pages):
    with pdf.PdfDocument.new() as document:
        for pixels in pages:
            h, w = pixels.shape[:2]
            page = document.new_page(w / 2, h / 2)
            obj = pdf.PdfImage.new(document)
            bitmap = pdf.PdfBitmap.new_native(w, h, pdf.raw.FPDFBitmap_BGR)
            bitmap.to_numpy()[:] = pixels
            obj.set_bitmap(bitmap)
            obj.set_matrix(pdf.PdfMatrix().scale(w / 2, h / 2))
            page.insert_obj(obj)
            page.gen_content()
            page.close()
            bitmap.close()
        result = io.BytesIO()
        document.save(result)
        return result.getvalue()


def pdf_with_invisible_text() -> bytes:
    # Use a standard PDF font and invisible text rendering mode (3 Tr).
    # The input text is searchable without depending on the host's Qt fonts.
    content = b"BT /F1 18 Tf 3 Tr 72 550 Td (SYNTHETIC PRIVATE CHECK LINE) Tj ET"
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Title (PRIVATE TEST TITLE) >>",
    )
    fixture = io.BytesIO()
    fixture.write(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(fixture.tell())
        fixture.write(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    xref = fixture.tell()
    fixture.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1))
    for offset in offsets:
        fixture.write(b"%010d 00000 n \n" % offset)
    fixture.write(b"trailer\n<< /Size %d /Root 1 0 R /Info 6 0 R >>\n"
                  b"startxref\n%d\n%%%%EOF\n" % (len(offsets) + 1, xref))
    return fixture.getvalue()


class CheckScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, {"OneDriveCommercial": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.home = self.root / "home"
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.inbox = get_papercut_scan_directory()
        self.inbox.mkdir(parents=True)
        self.queue = ScanQueue(self.inbox, self.root / "local" / "queue.db")
        self.source = packet(picture(), picture(True))
        self.day = date(2026, 7, 1)

    def index(self, intake):
        with patch("workflows.check_scanning.intake.monotonic", side_effect=[1, 4]):
            intake.poll()
            self.assertFalse(intake.queue.records(True))
            intake.poll()

    def test_exact_business_paths_year_rollover_and_safe_names(self):
        self.assertEqual(self.inbox.relative_to(self.root).parts, ("Apps", "Scans for PaperCut MF"))
        folder = get_cashnet_copies_directory(date(2026, 6, 30))
        self.assertEqual(folder.relative_to(self.root).parts, ("GRP-Office of the Controller - Documents",
                         "Accounting", "Accounting (Shared)", "CASHIER", "CASHNet Copies", "FY26"))
        self.assertEqual(get_cashnet_copies_directory(self.day), folder.with_name("FY27"))
        self.assertEqual(check_scan_output_directory(self.day), self.inbox / "Redacted")
        get_controller_documents_directory().mkdir()
        self.assertEqual(check_scan_output_directory(date(2026, 6, 30)), folder)
        self.assertEqual(check_scan_output_directory(self.day), folder.with_name("FY27"))
        self.assertEqual(output_name("Example LLC", "000482"), "Example LLC - 000482.pdf")
        self.assertEqual(output_name("Example, Inc.", "000482"), "Example, Inc. - 000482.pdf")
        for name, number in (("../Other", "123"), ("A", "../other"), ("", "001"), ("A", "")):
            with self.assertRaises(ValueError):
                output_name(name, number)

    def test_micr_symbols_and_split_numeric_evidence_anywhere_on_page(self):
        def line(text, x1, x2):
            return Line(text, Box(x1, .23, x2, .27))
        for parts in ([line("⑆123456780⑆", .22, .4)], [line("123456780", .22, .4), line("44000123456", .43, .63)]):
            finding = inspect_page(2, parts)
            self.assertEqual(finding.status, "Check")
            self.assertEqual(finding.marks[0].page, 2)
            self.assertLess(finding.marks[0].box.left, .22)
        self.assertEqual(inspect_page(0, [line("Pay to the order of", .1, .5)]).status, "Needs Review")
        self.assertEqual(inspect_page(0, [line("Invoice number 123456780", .1, .6)]).status, "Unrelated")

    def test_check_header_is_local_to_the_face_on_a_full_sheet(self):
        for offset in (0, .32, .65):
            with self.subTest(offset=offset):
                lines = [
                    Line("North Shore Dental", Box(.08, offset+.02, .35, offset+.04)),
                    Line("123 Example Street", Box(.08, offset+.05, .32, offset+.065)),
                    Line("Sample City, CO", Box(.08, offset+.07, .27, offset+.085)),
                    Line("No.000482", Box(.76, offset+.02, .9, offset+.04)),
                    Line("PAY TO THE", Box(.08, offset+.12, .23, offset+.14)),
                    Line("Recipient Foundation", Box(.08, offset+.15, .40, offset+.17)),
                    Line("123456780 44000123456 000482", Box(.07, offset+.28, .83, offset+.30)),
                ]
                stub = .02 if offset else .62
                lines.extend([
                    Line("Backup Vendor LLC", Box(.08, stub, .35, stub+.02)),
                    Line("Check #98765", Box(.75, stub, .91, stub+.02)),
                ])
                finding = inspect_page(1, lines)
                self.assertEqual((finding.status, finding.issuer, finding.number),
                                 ("Check", "North Shore Dental", "000482"))
                self.assertEqual([(m.page, m.kind) for m in finding.marks], [(1, "MICR")])

    def test_micr_corroborates_printed_serial_without_exporting_bank_fields(self):
        serial = Line("000482", Box(.8, .08, .91, .12))
        other = Line("776655", Box(.67, .18, .82, .21))
        band = Box(.05, .78, .95, .84)
        for text in ("⑆123456780⑆ 44000123456⑉ 482", "⑉0000482⑉ ⑆123456780⑆ 44000123456⑉",
                     "12345678044000123456 000482"):
            with self.subTest(text=text):
                micr = Line(text, band)
                self.assertEqual(inspect_page(0, [other, micr, serial]).number, "000482")
                self.assertEqual(inspect_page(0, [micr]).number, "")
                self.assertEqual(inspect_page(0, [micr, Line("048", serial.box)]).number, "")
                for value in ("123456780", "44000123456", "0000"):
                    finding = inspect_page(0, [micr, Line("No. " + value, serial.box)])
                    self.assertEqual(finding.number, "")
        for text in ("123456780 44000123456", "12345678044000123456000482",
                     "123456781 44000123456 000482", "123456780 44000123456 000482 99"):
            with self.subTest(unstructured=text):
                self.assertEqual(inspect_page(0, [serial, other, Line(text, band)]).number, "")
        self.assertEqual(inspect_page(0, [Line("000482", band)], (band,)).number, "")

    def test_printed_number_labels_split_across_ocr_boxes_and_ambiguous_values(self):
        band = Box(.06, .75, .91, .8)
        context = [Line("Pay to the order of", Box(.06, .4, .4, .43))]
        label = Box(.66, .1, .79, .14)
        for text in ("CHK #000482", "Check No: 000482", "Cheque No. 000482", "No.000482", "#000482"):
            self.assertEqual(inspect_page(0, context + [Line(text, label)], (band,)).number, "000482")
        for box in (Box(.8, .1, .95, .14), Box(.67, .15, .78, .19)):
            parts = [Line("CHECK NUMBER", label), Line("000482", box)]
            self.assertEqual(inspect_page(0, context + parts, (band,)).number, "000482")
            for other_label in ("Invoice", "Account", "Date"):
                parts[0] = Line(other_label, label)
                self.assertEqual(inspect_page(0, context + parts, (band,)).number, "")
        conflicting = [Line("Check 4781", label), Line("Check 4782", Box(.66, .24, .81, .28))]
        self.assertEqual(inspect_page(0, context + conflicting, (band,)).number, "")
        self.assertEqual(inspect_page(0, context + [Line("Invoice Check #1234", label)], (band,)).number, "")

    def test_maker_labels_names_and_exclusions(self):
        context = [
            Line("Pay to the order of", Box(.05, .4, .34, .45)),
            Line("Recipient LLC", Box(.06, .48, .35, .52)),
            Line("Example Credit Union", Box(.13, .2, .38, .24)),
            Line("Example Bank, Inc.", Box(.18, .08, .4, .12)),
        ]
        band = Box(.07, .8, .94, .86)
        name = Box(.05, .08, .31, .12)
        for text, expected in (
            ("Example Co., L.L.C.", "Example Co., L.L.C."),
            ("Silver Creek School District", "Silver Creek School District"),
            ("Maker:North Shore Dental", "North Shore Dental"),
            ("Issued by Example Partnership", "Example Partnership"),
            ("Payment Advice", ""), ("LLC", ""), ("Example LLC 44000123456", ""),
        ):
            self.assertEqual(inspect_page(0, context + [Line(text, name)], (band,)).issuer, expected)
        value = Line("Taylor Sample", Box(.05, .14, .28, .18))
        for lines in ([Line("Drawer:", name), value],
                      [value, Line("P.O.Box 41", Box(.05, .19, .28, .23))]):
            self.assertEqual(inspect_page(0, context + lines, (band,)).issuer, "Taylor Sample")
        split = [Line("North Shore", name), Line("L.L.C.", Box(.32, .08, .41, .12))]
        self.assertEqual(inspect_page(0, context + split, (band,)).issuer, "North Shore L.L.C.")
        ambiguous = [Line("Acme LLC", name), Line("Other LLC", value.box)]
        self.assertEqual(inspect_page(0, context + ambiguous, (band,)).issuer, "")
        self.assertEqual(inspect_page(0, [Line("Acme LLC", name), Line("No.000482", value.box)]).status,
                         "Unrelated")

    def test_stability_mixed_names_unrelated_restart_and_catchup(self):
        longname = "custom vendor packet.PDF"
        (self.inbox / longname).write_bytes(self.source)
        (self.inbox / "renamed without extension").write_bytes(packet(picture()))
        (self.inbox / "summary.txt").write_text("Ignore me")
        (self.inbox / "pending.tmp").write_bytes(self.source[:400])
        (self.inbox / "broken.pdf").write_bytes(b"%PDF-incomplete")
        calls = []
        def recognize(image):
            calls.append(None)
            return [Line("⑆123456780⑆", Box(.2,.6,.6,.7))] if image.shape[1] > image.shape[0] else [
                Line("Invoice", Box(.1,.1,.3,.2))]
        intake = ScanIntake(self.queue, recognize)
        self.index(intake)
        self.assertEqual({r["name"]: r["status"] for r in self.queue.records(True)},
                         {longname: "Check", "renamed without extension": "Unrelated", "broken.pdf": "Could not read"})
        self.assertEqual(len(calls), 3)
        self.assertEqual(decode_finding(next(r for r in self.queue.records() if r["name"] == longname)).marks[0].page, 1)
        restart = ScanIntake(self.queue, recognize)
        restart.poll()
        self.assertEqual(len(calls), 3)
        (self.inbox / longname).write_bytes(packet(picture()))
        with patch("workflows.check_scanning.intake.monotonic", side_effect=[10,13]):
            restart.poll()
            restart.poll()
        self.assertEqual([r["name"] for r in self.queue.records()], ["broken.pdf"])
        self.assertEqual(self.source[:5], b"%PDF-")

    def _maker_records(self, *makers, queue=None):
        queue = queue or self.queue
        source = packet(picture(True))
        for i in range(len(makers)):
            (queue.inbox / f"check-{i}.pdf").write_bytes(source + f"\n% copy {i}\n".encode())
        readings = enumerate(makers, 1)

        def recognize(_):
            index, maker = next(readings)
            lines = [
                Line(f"Check #{index:06}", Box(.71, .07, .9, .12)),
                Line("Pay to the order of", Box(.05, .35, .3, .4)),
                Line("Authorized Signature", Box(.63, .68, .91, .74)),
                Line("⑆123456780⑆ 44000123456", Box(.05, .82, .93, .88)),
            ]
            if maker:
                lines.append(Line(f"Maker: {maker}", Box(.05, .07, .39, .12)))
            return lines

        self.index(ScanIntake(queue, recognize))
        return sorted(queue.records(), key=lambda row: decode_finding(row).number)

    def test_approved_maker_is_available_to_already_indexed_reviews_and_can_be_restored(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckReview

        app = QApplication.instance() or QApplication([])
        first, second = self._maker_records("N0rth Shore, L.L.C.", "N0RTH SHORE LLC")
        approved = "North Shore LLC"
        view = CheckReview(None, self.queue, first)
        self.addCleanup(view.close)
        view.issuer.setText(approved)
        view.number.setText("000482")
        view.confirm.click()
        view.approve.click()
        self.assertIsNotNone(view.filing)

        reopened = ScanQueue(self.inbox, self.queue.database)
        next_view = CheckReview(None, reopened, second)
        self.addCleanup(next_view.close)
        self.assertEqual(next_view.issuer.text(), approved)
        self.assertEqual(next_view.number.text(), "000002")
        self.assertTrue(next_view.destination.toPlainText().endswith("North Shore LLC - 000002.pdf"))
        self.assertIn("Remembered", next_view.issuer.accessibleDescription())
        self.assertFalse(next_view.approve.isEnabled())
        next_view.confirm.click()
        restore, = [action for action in next_view.issuer.actions() if action.text() == "Use scanned name"]
        restore.trigger()
        self.assertEqual(next_view.issuer.text(), "N0RTH SHORE LLC")
        self.assertFalse(next_view.confirm.isChecked())
        self.assertFalse(next_view.approve.isEnabled())
        next_view.issuer.setText(approved)
        next_view.confirm.click()
        next_view.approve.click()
        self.assertIsNotNone(next_view.filing)
        app.processEvents()

        # Accepting the suggestion doesn't teach it again. Withdraw its original source.
        filed = next(row for row in reopened.records(True) if row["digest"] == first["digest"])
        copies = reopened.filed_copies(filed["digest"])
        reopened.correct_filing(filed, copies, lambda path: True)
        self.assertEqual(reopened.maker_suggestions("N0rth Shore LLC"), ("N0rth Shore LLC", []))

    def test_maker_corrections_handle_conflicts_refiling_and_failed_publication(self):
        scanned = "Examp1e Services LLC"
        first, second = self._maker_records(scanned, scanned)
        marks = decode_finding(first).marks
        north, south = "Example North LLC", "Example South LLC"
        with patch("workflows.check_scanning.intake._publish_copy", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                self.queue.file(first, marks, north, "001")
        self.assertEqual(self.queue.maker_suggestions(scanned), (scanned, []))

        self.queue.file(first, marks, north, "001")
        self.assertEqual(self.queue.maker_suggestions(scanned), (north, [north]))
        self.assertEqual(self.queue.maker_suggestions("Examp1e Services Inc")[0], "Examp1e Services Inc")
        # Recovering a receipt does not publish or remember the supplied new name.
        self.queue.file(first, marks, south, "003")
        self.assertEqual(self.queue.maker_suggestions(scanned), (north, [north]))

        self.queue.file(second, marks, south, "002", suggested_issuer=north)
        self.assertEqual(self.queue.maker_suggestions(scanned), (scanned, [north, south]))
        filed = next(row for row in self.queue.records(True) if row["digest"] == first["digest"])
        self.queue.file(filed, marks, south, "001")
        self.assertEqual(self.queue.maker_suggestions(scanned), (south, [south]))
        self.assertEqual(decode_finding(filed).issuer, scanned)

    def test_missing_maker_offers_manual_completion_only_and_skips_do_not_teach(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckReview

        app = QApplication.instance() or QApplication([])
        first, second, third = self._maker_records("", "", "")
        marks = decode_finding(first).marks
        self.queue.file(first, marks, "North Shore Dental", "001")
        self.queue.file(second, marks, "Example 44000123456", "002")
        view = CheckReview(None, self.queue, third)
        self.addCleanup(view.close)
        self.assertEqual(view.issuer.text(), "")
        completer = view.issuer.completer()
        completer.setCompletionPrefix("nor")
        self.assertEqual(completer.currentCompletion(), "North Shore Dental")
        view.issuer.setText("Skipped LLC")
        view.skip()
        app.processEvents()
        self.assertEqual(self.queue.maker_suggestions(""), ("", ["North Shore Dental"]))

    def test_shared_makers_publish_existing_corrections_and_withdraw_without_copying_receipts(self):
        from app.gui.pages import check_scans

        access = get_shared_gui_access_path()
        access.parent.mkdir(parents=True)
        access.write_bytes(b'{"policy":"untouched"}')
        other = ScanQueue(self.root / "other", self.root / "other.db", maker_directory=access.parent)
        other.inbox.mkdir()
        scanned, approved = "N0RTH SHORE LLC", "North Shore LLC"
        second, = self._maker_records(scanned, queue=other)
        first, = self._maker_records("N0rth Shore, L.L.C.")
        self.queue.file(first, decode_finding(first).marks, approved, "000482")
        self.assertEqual(other.maker_suggestions(scanned), (scanned, []))

        # Launching review with an existing queue publishes its old corrections.
        with (patch.object(check_scans, "QApplication"), patch.object(check_scans, "apply_theme"),
              patch.object(check_scans, "queue_path", return_value=self.queue.database),
              patch.object(check_scans, "CheckInbox") as inbox):
            self.assertEqual(check_scans.main(), 0)
        writer, = inbox.call_args.args
        snapshot, = access.parent.glob("check_makers.*.json")
        self.assertRegex(snapshot.name, r"^check_makers\.[0-9a-f]{32}\.json$")
        self.assertEqual(json.loads(snapshot.read_bytes()), {
            "version": 1, "corrections": [{"detected": "n0rth shore llc", "approved": approved}],
        })
        self.assertEqual(other.maker_suggestions(decode_finding(second).issuer), (approved, [approved]))
        self.assertEqual(other.maker_suggestions(""), ("", [approved]))
        self.assertEqual(other.filed_copies(first["digest"]), {})
        other.file(second, decode_finding(second).marks, approved, "000483", suggested_issuer=approved)
        self.assertEqual(list(access.parent.glob("check_makers.*.json")), [snapshot])

        with patch("workflows.check_scanning.maker_sharing.os.replace") as replace:
            writer = ScanQueue(self.inbox, writer.database, maker_directory=access.parent)
            replace.assert_not_called()
        filed, = writer.records(True)
        writer.correct_filing(filed, writer.filed_copies(filed["digest"]), lambda _: True)
        self.assertEqual(json.loads(snapshot.read_bytes())["corrections"], [])
        self.assertEqual(other.maker_suggestions(scanned), (scanned, []))
        self.assertEqual(access.read_bytes(), b'{"policy":"untouched"}')

    def test_independent_cashiers_sync_conflicting_corrections_and_refiling(self):
        # Simulate two PCs approving while offline, then exchanging their files.
        left, right = self.root / "left", self.root / "right"
        left.mkdir()
        right.mkdir()
        writer = ScanQueue(self.inbox, self.queue.database, maker_directory=left)
        other = ScanQueue(self.root / "other", self.root / "other.db", maker_directory=right)
        other.inbox.mkdir()
        scanned, north, south = "Examp1e Services LLC", "Example North LLC", "Example South LLC"
        first, = self._maker_records(scanned, queue=writer)
        second, = self._maker_records(scanned, queue=other)
        marks = decode_finding(first).marks
        with patch("workflows.check_scanning.intake._publish_copy", side_effect=OSError):
            with self.assertRaises(OSError):
                writer.file(first, marks, north, "001")
        self.assertFalse(list(left.iterdir()))
        writer.file(first, marks, north, "001")
        other.file(second, marks, south, "002")
        a, = left.iterdir()
        b, = right.iterdir()
        self.assertNotEqual(a.name, b.name)
        (left / b.name).write_bytes(b.read_bytes())
        (right / a.name).write_bytes(a.read_bytes())
        for queue in (writer, other):
            self.assertEqual(queue.maker_suggestions(scanned), (scanned, [north, south]))

        filed, = writer.records(True)
        writer.file(filed, marks, south, "001")
        self.assertEqual((left / b.name).read_bytes(), b.read_bytes())
        (right / a.name).write_bytes(a.read_bytes())
        self.assertEqual(other.maker_suggestions(scanned), (south, [south]))
        writer.correct_filing(filed, writer.filed_copies(filed["digest"]), lambda _: True)
        (right / a.name).write_bytes(a.read_bytes())
        self.assertEqual(other.maker_suggestions(scanned), (south, [south]))

    def test_missing_or_unwritable_maker_folder_preserves_local_filing_and_retries(self):
        folder = get_shared_gui_access_path().parent
        writer = ScanQueue(self.inbox, self.queue.database, maker_directory=folder)
        scanned, approved = "Examp1e Services LLC", "Example Services LLC"
        first, = self._maker_records(scanned)
        saved = writer.file(first, decode_finding(first).marks, approved, "001")
        self.assertTrue(saved.output.is_file())
        self.assertEqual(writer.maker_suggestions(scanned), (approved, [approved]))
        self.assertTrue(writer.maker_share.warning)
        self.assertFalse(folder.exists())

        folder.mkdir(parents=True)
        self.assertEqual(writer.maker_suggestions(scanned), (approved, [approved]))
        self.assertFalse(writer.maker_share.warning)
        snapshot, = folder.iterdir()
        previous = snapshot.read_bytes()
        filed, = writer.records(True)
        with patch("workflows.check_scanning.maker_sharing.os.replace", side_effect=PermissionError):
            writer.correct_filing(filed, writer.filed_copies(filed["digest"]), lambda _: True)
            self.assertEqual(writer.maker_suggestions(scanned), (scanned, []))
            self.assertTrue(writer.maker_share.warning)
            self.assertEqual(snapshot.read_bytes(), previous)
            self.assertEqual(list(folder.iterdir()), [snapshot])
        writer.maker_suggestions(scanned)
        self.assertFalse(writer.maker_share.warning)
        self.assertEqual(json.loads(snapshot.read_bytes())["corrections"], [])

    def test_bad_shared_maker_files_are_preserved_and_do_not_hide_valid_files(self):
        folder = get_shared_gui_access_path().parent
        folder.mkdir(parents=True)
        writer = ScanQueue(self.inbox, self.queue.database, maker_directory=folder)
        scanned, approved = "Examp1e Services LLC", "Example Services LLC"
        first, = self._maker_records(scanned)
        writer.file(first, decode_finding(first).marks, approved, "001")
        other = ScanQueue(self.inbox, self.root / "peer.db", maker_directory=folder)
        damaged = folder / f"check_makers.{'1' * 32}.json"
        for content in (b"{", b'{"version":2,"corrections":[]}', json.dumps({
            "version": 1, "corrections": [{"detected": "examp1e services llc", "approved": "Example 44000123456"}],
        }).encode()):
            damaged.write_bytes(content)
            self.assertEqual(other.maker_suggestions(scanned), (approved, [approved]))
            self.assertTrue(other.maker_share.warning)
            self.assertEqual(damaged.read_bytes(), content)
        damaged.unlink()
        self.assertEqual(other.maker_suggestions(scanned), (approved, [approved]))
        self.assertFalse(other.maker_share.warning)
        writer.maker_share.path.write_bytes(b'{"version":2}')
        reopened = ScanQueue(self.inbox, self.queue.database, maker_directory=folder)
        self.assertEqual(reopened.maker_suggestions(scanned), (approved, [approved]))
        self.assertTrue(reopened.maker_share.warning)
        self.assertEqual(writer.maker_share.path.read_bytes(), b'{"version":2}')

    def _maker_admin_queue(self):
        access = get_shared_gui_access_path()
        access.parent.mkdir(parents=True)
        access.write_text(json.dumps({
            "schemaVersion": 3, "metadata": {"ownerLogin": "owner"},
            "views": {"administrator": {"workflows": ["*"]}, "cashier": {"workflows": ["check_scan_review"]}},
            "users": {
                "owner": {"displayName": "Owner", "jobTitle": "Manager", "view": "administrator"},
                "admin": {"displayName": "Admin", "jobTitle": "Manager", "view": "administrator"},
                "staff": {"displayName": "Staff", "jobTitle": "Cashier", "view": "cashier"},
            },
        }), encoding="utf-8")
        self.queue = ScanQueue(self.inbox, self.queue.database, maker_directory=access.parent)
        return MakerCorrectionStore(access, "admin")

    def test_admin_maker_edits_deletions_and_restores_apply_to_local_and_peer_queues(self):
        store = self._maker_admin_queue()
        access = get_shared_gui_access_path()
        policy = access.read_bytes()
        peer = ScanQueue(self.inbox, self.root / "peer.db", maker_directory=access.parent)
        scanned, wrong, correct = "N0rth Shore, L.L.C.", "North Shroe LLC", "North Shore LLC"
        first, second = self._maker_records(scanned, scanned)
        saved = self.queue.file(first, decode_finding(first).marks, wrong, "001")
        pair = ("n0rth shore llc", wrong)
        self.assertEqual(store.load(), {pair: wrong})
        snapshot = self.queue.maker_share.path.read_bytes()
        store.save(pair, wrong, correct)
        self.assertEqual(store.load(), {pair: correct})
        for queue in (self.queue, peer):
            self.assertEqual(queue.maker_suggestions(scanned), (correct, [correct]))

        store.save(pair, correct, None)
        self.assertEqual(store.load(), {pair: None})
        self.assertEqual(self.queue.maker_share.path.read_bytes(), snapshot)
        # A cashier approving the same mistake again republishes the original pair.
        self.queue.maker_share.path.unlink()
        self.queue.file(second, decode_finding(second).marks, wrong, "002")
        self.assertEqual(self.queue.maker_share.path.read_bytes(), snapshot)
        for queue in (self.queue, peer):
            self.assertEqual(queue.maker_suggestions(scanned), (scanned, []))

        store.save(pair, None, wrong)
        for queue in (self.queue, peer):
            self.assertEqual(queue.maker_suggestions(scanned), (wrong, [wrong]))
        self.assertTrue(saved.output.is_file())
        self.assertEqual(access.read_bytes(), policy)

    def test_admin_maker_changes_target_one_pair_and_preserve_manual_completion(self):
        store = self._maker_admin_queue()
        scanned, north, south = "Examp1e Services LLC", "Example North LLC", "Example South LLC"
        first, second, blank = self._maker_records(scanned, scanned, "")
        for number, row, name in (("001", first, north), ("002", second, south), ("003", blank, north)):
            self.queue.file(row, decode_finding(row).marks, name, number)
        self.assertEqual(self.queue.maker_suggestions(scanned), (scanned, [north, south]))
        store.save(("examp1e services llc", north), north, None)
        self.assertEqual(self.queue.maker_suggestions(scanned), (south, [north, south]))
        store.save(("", north), north, "Example East LLC")
        self.assertEqual(self.queue.maker_suggestions(""), ("", ["Example East LLC", south]))

    def test_admin_maker_store_rejects_stale_invalid_and_unauthorized_changes(self):
        store = self._maker_admin_queue()
        access = get_shared_gui_access_path()
        first, = self._maker_records("Examp1e Services LLC")
        self.queue.file(first, decode_finding(first).marks, "Example LLC", "001")
        pair, = store.load()
        corrected = "Example Services LLC"
        store.save(pair, pair[1], corrected)
        with self.assertRaises(MakerAdminError):
            store.save(pair, pair[1], None)
        for invalid in ("", "Example 44000123456", "Bad/Name"):
            with self.subTest(invalid=invalid), self.assertRaises(MakerAdminError):
                store.save(pair, corrected, invalid)
        with patch("os.replace", side_effect=PermissionError), self.assertRaises(MakerAdminError):
            store.save(pair, corrected, None)
        self.assertEqual(store.load(), {pair: corrected})

        policy = json.loads(access.read_bytes())
        policy["users"]["admin"]["active"] = False
        access.write_text(json.dumps(policy), encoding="utf-8")
        for denied in (store, MakerCorrectionStore(access, "staff")):
            with self.assertRaises(MakerAdminError):
                denied.load()
            with self.assertRaises(MakerAdminError):
                denied.save(pair, corrected, None)
        self.assertEqual(MakerCorrectionStore(access, "owner").load(), {pair: corrected})

    def test_admin_maker_save_respects_another_writer_and_withdrawn_sources(self):
        store = self._maker_admin_queue()
        folder = get_shared_gui_access_path().parent
        first, = self._maker_records("Examp1e Services LLC")
        self.queue.file(first, decode_finding(first).marks, "Example LLC", "001")
        pair, = store.load()
        lock = folder / ".check_makers.admin.lock"
        lock.touch()
        with self.assertRaises(MakerAdminError):
            store.save(pair, pair[1], None)
        self.assertTrue(lock.exists())
        lock.unlink()
        store.save(pair, pair[1], "Example Services LLC")

        # The last source disappears while another administrator is editing.
        filed, = self.queue.records(True)
        self.queue.correct_filing(filed, self.queue.filed_copies(filed["digest"]), lambda _: True)
        self.assertEqual(store.load(), {})
        self.assertEqual(self.queue.maker_suggestions("Examp1e Services LLC"), ("Examp1e Services LLC", []))
        previous = (folder / "check_makers.admin.json").read_bytes()
        with self.assertRaises(MakerAdminError):
            store.save(pair, "Example Services LLC", None)
        self.assertEqual((folder / "check_makers.admin.json").read_bytes(), previous)
        self.assertFalse(lock.exists())
        self.assertFalse(list(folder.glob(".check_makers.*.tmp")))

    def test_unreadable_admin_maker_decisions_suppress_suggestions_without_overwriting(self):
        store = self._maker_admin_queue()
        scanned = "Examp1e Services LLC"
        first, = self._maker_records(scanned)
        self.queue.file(first, decode_finding(first).marks, "Example LLC", "001")
        pair, = store.load()
        decisions = get_shared_gui_access_path().with_name("check_makers.admin.json")
        decisions.write_bytes(b"{")
        self.assertEqual(self.queue.maker_suggestions(scanned), (scanned, []))
        self.assertTrue(self.queue.maker_share.warning)
        with self.assertRaises(MakerAdminError):
            store.load()
        with self.assertRaises(MakerAdminError):
            store.save(pair, pair[1], None)
        self.assertEqual(decisions.read_bytes(), b"{")

    def test_legacy_checks_refresh_fields_once_without_changing_filing_or_marks(self):
        for i, name in enumerate(("current.pdf", "filed.pdf", "unrelated.pdf")):
            (self.inbox / name).write_bytes(packet(picture(True)) + f"\n%{i}\n".encode())
        band = Line("123456780 44000123456 000482", Box(.05, .8, .92, .85))
        self.index(ScanIntake(self.queue, lambda _: [band]))
        old = decode_finding(self.queue.records()[0])
        with self.queue.connect() as db:
            db.execute("UPDATE scans SET finding=json_remove(finding, '$.field_version')")
            db.execute("UPDATE scans SET status='Filed' WHERE name='filed.pdf'")
            db.execute("UPDATE scans SET status='Unrelated' WHERE name='unrelated.pdf'")

        calls = []
        def recognize(image):
            calls.append(None)
            return [
                band, Line("North Shore Services", Box(.05, .05, .34, .10)),
                Line("CHK No. 000482", Box(.75, .05, .92, .10)),
                Line("Authorized Signature", Box(.66, .6, .86, .63)),
            ]

        intake = ScanIntake(self.queue, recognize)
        with patch("workflows.check_scanning.intake.monotonic", side_effect=[1, 4, 7, 10]):
            intake.poll()
            intake.poll()
            restarted = ScanIntake(self.queue, recognize)
            restarted.poll()
            restarted.poll()
        self.assertEqual(len(calls), 2)
        records = {record["name"]: record for record in self.queue.records(True)}
        self.assertEqual({name: row["status"] for name, row in records.items()}, {
            "current.pdf": "Check", "filed.pdf": "Filed", "unrelated.pdf": "Unrelated",
        })
        self.assertEqual(decode_finding(records["unrelated.pdf"]), old)
        for name in ("current.pdf", "filed.pdf"):
            row = records[name]
            finding = decode_finding(row)
            self.assertEqual((finding.issuer, finding.number), ("North Shore Services", "000482"))
            self.assertEqual(finding.marks, old.marks)
            self.assertNotIn("123456780", row["finding"])
            self.assertNotIn("44000123456", row["finding"])

    def test_local_ocr_named_fields_and_permanent_filing(self):
        name = "changed by cashier.pdf"
        (self.inbox / name).write_bytes(self.source)
        self.index(ScanIntake(self.queue))
        record, = self.queue.records()
        finding = decode_finding(record)
        self.assertEqual(finding.status, "Check")
        self.assertEqual(finding.number, "000482")
        self.assertIn("Example Company", finding.issuer)
        self.assertEqual({(m.page, m.kind) for m in finding.marks}, {(1,"MICR"),(1,"Signature")})
        get_controller_documents_directory().mkdir()
        folder = get_cashnet_copies_directory(date.today())
        self.assertFalse(folder.exists())
        with self.assertRaisesRegex(ValueError, "signature"):
            self.queue.file(record, [finding.marks[0]], finding.issuer, finding.number)
        self.assertFalse(folder.exists())
        collision = folder / output_name(finding.issuer, finding.number)
        folder.mkdir(parents=True)
        collision.write_bytes(b"an existing document")
        with self.assertRaises(FileExistsError):
            self.queue.file(record, finding.marks, finding.issuer, finding.number)
        self.assertEqual(collision.read_bytes(), b"an existing document")
        collision.unlink()
        folder.rmdir()
        target = self.queue.file(record, finding.marks, finding.issuer, finding.number).output
        self.assertEqual(target, collision)
        self.assertFalse((self.inbox / "Redacted").exists())
        data = target.read_bytes()
        self.assertEqual(page_count(data), 2)
        self.assertEqual((self.inbox/name).read_bytes(), self.source)
        with pdf.PdfDocument(data) as doc:
            for page in doc:
                self.assertEqual(page.get_textpage().count_chars(), 0)
                self.assertEqual([obj.type for obj in page.get_objects()], [pdf.raw.FPDF_PAGEOBJ_IMAGE])
            self.assertEqual(doc[0].get_size(), (275.,350.))
            self.assertEqual(doc[1].get_size(), (500.,210.))
            embedded = next(doc[1].get_objects()).get_bitmap().to_numpy().copy()
        # Inspect the embedded image itself. An overlay could hide intact source pixels.
        for mark in finding.marks:
            b = mark.box
            h, w = embedded.shape[:2]
            interior = embedded[int(b.top*h)+1:int(b.bottom*h)-1, int(b.left*w)+1:int(b.right*w)-1]
            self.assertGreater(interior.size, 0)
            self.assertEqual(interior.max(), 0)
        self.assertLess(np.abs(page_pixels(data,0).astype(float)-page_pixels(self.source,0)).mean(), 2.)
        self.assertEqual(self.queue.records(), [])
        self.assertEqual(self.queue.file(record, finding.marks, finding.issuer, finding.number).output, target)
        self.assertEqual(list(folder.iterdir()), [target])

    def test_destination_change_requires_review_and_preserves_prior_fiscal_receipts(self):
        original = self.inbox / "packet.pdf"
        original.write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        marks = [Mark(1, kind, Box(.25, .5, .8, .9)) for kind in ("MICR", "Signature")]
        proposed = review_output_path(record, "Example LLC", "001")
        self.assertEqual(proposed.parent, self.inbox / "Redacted")
        self.assertFalse(proposed.parent.exists())
        get_controller_documents_directory().mkdir()
        with self.assertRaisesRegex(ValueError, "destination changed"):
            self.queue.file(record, marks, "Example LLC", "001", expected_output=proposed)
        with patch("workflows.check_scanning.intake.date") as clock:
            clock.today.return_value = date(2026, 6, 30)
            filing = self.queue.file(record, marks, "Example LLC", "001")
            self.assertEqual(filing.output.parent.name, "FY26")
            clock.today.return_value = self.day
            self.assertEqual(check_scan_output_directory().name, "FY27")
            self.assertEqual(self.queue.original_for_recycling(filing), original)
        self.assertTrue(filing.output.is_file())
        self.assertFalse(proposed.exists())

    def test_changed_source_and_invalid_geometry(self):
        path = self.inbox / "packet.pdf"
        path.write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        path.write_bytes(packet(picture()))
        with self.assertRaisesRegex(ValueError, "changed"):
            self.queue.source(record)
        with self.assertRaises(ValueError):
            redact_pdf(self.source, [Mark(0, "MICR", Box(.2,.3,.1,.4))], io.BytesIO())

    def test_skipped_scan_must_still_match_the_reviewed_pdf_and_pending_status(self):
        original = self.inbox / "skip.pdf"
        original.write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        digest = record["digest"]
        self.assertEqual(self.queue.skipped_for_recycling(original.name, digest), original)
        original.write_bytes(self.source + b"\n% different scan\n")
        with self.assertRaisesRegex(ValueError, "original scan changed"):
            self.queue.skipped_for_recycling(original.name, digest)
        original.write_bytes(self.source)
        self.queue.mark_unrelated(record)
        with self.assertRaisesRegex(ValueError, "no longer pending"):
            self.queue.skipped_for_recycling(original.name, digest)
        self.assertTrue(original.exists())

    def test_batch_keeps_original_if_files_change_while_verifying_later_scans(self):
        first = self.inbox / "first.pdf"
        later = self.inbox / "later.pdf"
        first.write_bytes(self.source)
        later.write_bytes(self.source + b"\n% another scan\n")
        self.index(ScanIntake(self.queue, lambda _: []))
        records = {row["name"]: row for row in self.queue.records()}
        marks = [Mark(1, kind, Box(.25, .5, .8, .9)) for kind in ("MICR", "Signature")]
        filing = self.queue.file(records[first.name], marks, "Example LLC", "001")
        verify = self.queue.skipped_for_recycling
        for path in (first, filing.output):
            with self.subTest(path=path):
                original = path.read_bytes()

                def replace_during_batch(name, digest):
                    path.write_bytes(b"new file")
                    return verify(name, digest)

                with patch.object(self.queue, "skipped_for_recycling", side_effect=replace_during_batch):
                    ready, kept = self.queue.recycling_batch(
                        {first.name: filing}, {later.name: records[later.name]["digest"]},
                    )
                self.assertEqual(ready, [later])
                self.assertEqual(len(kept), 1)
                self.assertIn(first.name, kept[0])
                path.write_bytes(original)

    def test_recycling_requires_the_approved_original_and_redacted_copy(self):
        original = self.inbox / "packet.pdf"
        original.write_bytes(self.source)
        self.index(ScanIntake(self.queue))
        record, = self.queue.records()
        finding = decode_finding(record)
        filing = self.queue.file(record, finding.marks, finding.issuer, finding.number)

        self.assertEqual(self.queue.original_for_recycling(filing), original)
        original.write_bytes(self.source + b"\n% replacement scan\n")
        with self.assertRaisesRegex(ValueError, "original scan changed"):
            self.queue.original_for_recycling(filing)
        original.write_bytes(self.source)

        filing.output.write_bytes(b"changed copy")
        with self.assertRaisesRegex(ValueError, "redacted copy changed"):
            self.queue.original_for_recycling(filing)
        filing.output.unlink()
        with self.assertRaisesRegex(ValueError, "redacted copy is unavailable"):
            self.queue.original_for_recycling(filing)
        self.assertTrue(original.is_file())

    def test_correct_filing_recycles_verified_copies_and_remembers_the_classification(self):
        original = self.inbox / "packet.pdf"
        original.write_bytes(self.source)
        self.index(ScanIntake(self.queue))
        record, = self.queue.records()
        finding = decode_finding(record)
        first = self.queue.file(record, finding.marks, "Example LLC", "001")
        filed, = self.queue.records(True)
        confirmed = self.queue.filed_copies(filed["digest"])
        repeat = self.queue.file(filed, finding.marks, "Example LLC", "001")
        changed = self.queue.file(filed, finding.marks, "Example LLC", "001")
        blocked = self.queue.file(filed, finding.marks, "Example LLC", "001")
        changed.output.write_bytes(b"replacement PDF")
        untracked = first.output.with_stem(f"{first.output.stem} (5)")
        untracked.write_bytes(first.output.read_bytes())
        recycled = self.root / "recycled"
        recycled.mkdir()

        def recycle(path):
            if path == blocked.output:
                return False
            path.rename(recycled / path.name)
            return True

        with self.assertRaisesRegex(ValueError, "filed copies changed"):
            self.queue.correct_filing(filed, confirmed, recycle)
        self.assertEqual(list(recycled.iterdir()), [])
        copies = self.queue.filed_copies(filed["digest"])
        remaining = self.queue.correct_filing(filed, copies, recycle)
        self.assertEqual(remaining, {
            changed.output: "The redacted copy changed after approval.",
            blocked.output: "Could not move this copy to the Recycle Bin.",
        })
        self.assertEqual({path.name for path in recycled.iterdir()}, {first.output.name, repeat.output.name})
        self.assertEqual(changed.output.read_bytes(), b"replacement PDF")
        self.assertTrue(untracked.is_file())
        self.assertEqual(original.read_bytes(), self.source)
        self.assertEqual(self.queue.filed_copies(filed["digest"]), {})
        self.assertEqual(self.queue.records(), [])
        self.assertEqual(self.queue.records(True)[0]["status"], "Unrelated")
        with self.assertRaisesRegex(ValueError, "filing was withdrawn"):
            self.queue.original_for_recycling(blocked)
        with self.assertRaisesRegex(ValueError, "queue entry changed"):
            self.queue.file(filed, finding.marks, "Example LLC", "001")

        renamed = self.inbox / "renamed packet.pdf"
        original.rename(renamed)
        reopened = ScanQueue(self.inbox, self.queue.database)
        self.index(ScanIntake(reopened, lambda _: []))
        corrected, = reopened.records(True)
        self.assertEqual((corrected["name"], corrected["status"]), (renamed.name, "Unrelated"))
        new_filing = reopened.file(corrected, finding.marks, "Example LLC", "001")
        self.assertEqual(new_filing.output, first.output)
        self.assertEqual(reopened.original_for_recycling(new_filing), renamed)

    def test_hidden_text_attachment_and_rotated_crop_do_not_survive_as_source_objects(self):
        with pdf.PdfDocument(pdf_with_invisible_text()) as doc:
            doc[0].set_cropbox(2, 4, 500, 660)
            doc[0].set_rotation(90)
            doc.new_attachment("unredacted-original").set_data(b"PRIVATE-ATTACHMENT")
            original = io.BytesIO()
            doc.save(original)
        source = original.getvalue()
        with pdf.PdfDocument(source) as doc:
            self.assertEqual(doc[0].get_rotation(), 90)
            self.assertEqual(doc[0].get_cropbox(), (2, 4, 500, 660))
            self.assertIn("SYNTHETIC PRIVATE CHECK LINE", doc[0].get_textpage().get_text_range())
            self.assertEqual(doc.get_metadata_value("Title"), "PRIVATE TEST TITLE")
            self.assertEqual(doc.count_attachments(), 1)
        source_pixels = page_pixels(source, 0)
        self.assertTrue(np.all(source_pixels == 255))

        out = io.BytesIO()
        redact_pdf(source, [Mark(0, "MICR", Box(.15, .25, .55, .35))], out)
        with pdf.PdfDocument(out.getvalue()) as result:
            self.assertEqual(result.count_attachments(), 0)
            self.assertEqual(result[0].get_textpage().count_chars(), 0)
            self.assertNotIn("PRIVATE", str(result.get_metadata_dict()))
            pixels = page_pixels(out.getvalue(), 0)
            height, width = pixels.shape[:2]
            self.assertEqual(pixels.shape, source_pixels.shape)
            self.assertEqual(pixels[int(height*.30),int(width*.3)].max(),0)

    def test_two_check_faces_block_filing(self):
        name = self.inbox / "two.pdf"
        name.write_bytes(packet(picture(True), picture(True)))
        self.index(ScanIntake(self.queue, lambda _: [Line("⑆123456780⑆", Box(.1,.8,.7,.9))]))
        record, = self.queue.records()
        self.assertEqual(record["status"], "Multiple check pages")
        with self.assertRaisesRegex(ValueError, "multi-check"):
            self.queue.file(record, [], "Example", "111")

    def test_watcher_starts_using_the_same_local_queue_as_review(self):
        from workflows.check_scanning import watch
        with (patch.dict(os.environ, {"LOCALAPPDATA": str(self.root/"profile")}),
              patch.object(ScanIntake, "poll", autospec=True) as poll,
              patch.object(watch.time, "sleep", side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                watch.main()
            instance, = poll.call_args.args
            self.assertEqual(instance.queue.inbox, self.inbox)
            self.assertEqual(instance.queue.database.name, "queue.sqlite3")
            self.assertTrue(instance.queue.database.is_file())

    def test_missing_renderer_shows_setup_instructions(self):
        from app.gui.models import WorkflowContext
        from app.gui.services import check_scanning
        from shared.workflow_errors import WorkflowUserError

        missing = ModuleNotFoundError("No module named 'pypdfium2'", name="pypdfium2")
        with (patch.object(check_scanning, "import_module", side_effect=missing),
              patch.object(check_scanning, "start_check_scan_process") as launch):
            with self.assertRaisesRegex(WorkflowUserError, r"run setup\.ps1") as error:
                check_scanning.run_check_scanning(WorkflowContext("check_scan_review", {}))
            self.assertIs(error.exception.__cause__, missing)
            launch.assert_not_called()

    def test_check_scan_process_uses_no_console_flag_on_windows(self):
        from app.gui.services import check_scanning

        module = "workflows.check_scanning.watch"
        command, environment = python_module_launch(module)
        with (patch.object(check_scanning.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
              patch.object(check_scanning.subprocess, "Popen") as launch):
            self.assertIs(check_scanning.start_check_scan_process(module), launch.return_value)
            self.assertEqual(launch.call_args.args, (command,))
            self.assertEqual(launch.call_args.kwargs["env"], environment)
            self.assertEqual(launch.call_args.kwargs["creationflags"], 0x08000000)

    def test_windows_pdfium_startup_primes_the_platform_cache_with_native_version(self):
        from shared import windows_platform
        from workflows.check_scanning import documents

        windows = SimpleNamespace(
            platform="win32", getwindowsversion=lambda: SimpleNamespace(platform_version=(10, 0, 26100))
        )
        original_lookup = windows_platform.platform._syscmd_ver

        def check_lookup():
            self.assertEqual(windows_platform.platform._syscmd_ver(), ("", "", "10.0.26100"))

        with (patch.object(windows_platform, "sys", windows),
              patch.object(windows_platform.platform, "uname", side_effect=check_lookup) as uname,
              patch.object(documents, "import_module", return_value=pdf) as load):
            self.assertIs(documents._load_pdfium(), pdf)
            self.assertIs(windows_platform.platform._syscmd_ver, original_lookup)
            uname.assert_called_once()
            load.assert_called_once_with("pypdfium2")

    @unittest.skipUnless(sys.platform == "win32", "Windows console discovery is Windows-only")
    def test_windows_check_scan_imports_keep_the_venv_without_a_console(self):
        probe = r"""
import ctypes
from pathlib import Path
import platform
import re
import sys

def check_for_console_probe(event, args):
    if event == "subprocess.Popen" and re.search(r"\bver\b", str(args[1]), flags=re.I):
        raise AssertionError("Check scan startup attempted to run the Windows ver command")

sys.addaudithook(check_for_console_probe)
from workflows.check_scanning import intake
import rapidocr
import onnxruntime
assert platform.system() == "Windows"
assert Path(sys.prefix).resolve() == Path(sys.argv[1]).resolve()
assert not ctypes.windll.kernel32.GetConsoleWindow()
"""
        command, environment = python_module_launch("workflows.check_scanning.watch")
        result = subprocess.run(
            [command[0], "-c", probe, sys.prefix], cwd=Path(__file__).resolve().parents[2],
            env=environment, capture_output=True, text=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_empty_inbox_waits_for_scans(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.gui.pages.check_scans import CheckInbox

        app = QApplication.instance() or QApplication([])
        self.assertEqual(list(self.inbox.iterdir()), [])
        ScanIntake(self.queue).poll()
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "profile")}):
            view = CheckInbox(self.queue)
            try:
                self.assertEqual(view.listing.rowCount(), 0)
                self.assertFalse(view.open_button.isEnabled())
                self.assertFalse(view.select_shown_button.isEnabled())
                self.assertFalse(view.clear_selection_button.isEnabled())
                self.assertIn("Watching for new scans", view.status.text())
                self.assertNotIn(
                    "Enable scanning at sign-in",
                    {button.text() for button in view.findChildren(QPushButton)},
                )
            finally:
                view.reject()
                app.processEvents()

    def test_visible_transit_shapes_locate_band_without_any_recognized_text(self):
        from workflows.check_scanning.micr import transit_bands
        pixels = np.full((800,1000,3), 255, np.uint8)
        x, y, pitch = 95, 320, 24
        for start in (x, x+10*pitch):
            pixels[y+4:y+19,start:start+5] = 0
            pixels[y:y+7,start+10:start+17] = 0
            pixels[y+16:y+23,start+10:start+17] = 0
        no_digits = pixels.copy()
        self.assertEqual(transit_bands(no_digits), [])
        for offset, digit in enumerate("123456780", start=1):
            cv2.putText(pixels, digit, (x+pitch*offset, y+22), cv2.FONT_HERSHEY_SIMPLEX, .9, (0,0,0), 2)
        cv2.putText(pixels,"000482", (x+pitch*12,y+22),cv2.FONT_HERSHEY_SIMPLEX,.9,(0,0,0),2)
        finding = inspect_pdf(packet(pixels), lambda _: [])
        self.assertEqual(finding.status, "Check")
        band, = finding.marks
        self.assertLess(band.box.left, x/1000)
        self.assertGreater(band.box.right, (x+pitch*12+75)/1000)
        self.assertGreater(band.box.top, .3)

    def test_queue_opens_maximized_review_with_resizable_window_controls(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QEventLoop, QTimer, Qt
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckInbox, CheckReview

        app = QApplication.instance() or QApplication([])
        (self.inbox / "window.pdf").write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        with patch("app.gui.pages.check_scans.start_check_scan_process"):
            inbox = CheckInbox(self.queue)
        self.addCleanup(inbox.close)
        controls = Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
        self.assertEqual(inbox.windowFlags() & controls, controls)
        observed = {}

        def inspect_review():
            view = app.activeModalWidget()
            try:
                app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 100)
                observed["review"] = isinstance(view, CheckReview)
                observed["controls"] = view.windowFlags() & controls
                observed["maximized"] = view.isMaximized() and not view.isFullScreen()
                # Fractional display scaling can round a frame edge by one logical pixel.
                screen = view.screen().availableGeometry()
                observed["fills_screen"] = view.frameGeometry().contains(screen.adjusted(1, 1, -1, -1))
                view.showNormal()
                app.processEvents()
                height = view.height()
                view.resize(view.width(), height + 25)
                observed["resized"] = view.height() == height + 25
                view.showMinimized()
                observed["minimized"] = view.isMinimized()
                view.showNormal()
                app.processEvents()
                observed["restored"] = not view.isMinimized() and not view.isMaximized()
                view.showMaximized()
                observed["remaximized"] = view.isMaximized()
                observed["zoom"] = view.zoom_label.text()
            finally:
                view.reject()

        def open_review():
            inbox.select_shown()
            QTimer.singleShot(0, inspect_review)
            inbox.open_button.click()
            inbox.reject()

        QTimer.singleShot(0, open_review)
        inbox.exec()
        self.assertEqual(observed, {
            "review": True, "controls": controls, "maximized": True, "fills_screen": True,
            "resized": True, "minimized": True, "restored": True, "remaximized": True, "zoom": "100%",
        })

    def _resized_review(self, app, record):
        from app.gui.pages.check_scans import CheckReview

        view = CheckReview(None, self.queue, record, Path(record["name"]), "Reviewing 2 of 3")
        self.addCleanup(view.close)
        view.issuer.setText("Example Company " * 9)
        view.number.setText("000482")
        view.marks = [Mark(0, "MICR", Box(.1, .8, .9, .9)), Mark(0, "Signature", Box(.6, .5, .9, .7))]
        view.show_page(1)
        view.show()
        app.processEvents()
        view.showNormal()
        view.resize(900, 620)
        app.processEvents()
        return view

    def test_review_keeps_long_names_and_filing_controls_usable_when_resized(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.gui.pages.check_scans import ScanName
        from app.gui.theme import apply_theme

        app = QApplication.instance() or QApplication([])
        apply_theme(app)
        name = "scan_" + "W" * 100 + "_001.pdf"
        (self.inbox / name).write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        view = self._resized_review(app, record)

        names = view.findChildren(ScanName)
        self.assertEqual({item.toolTip() for item in names}, {name, f"Saved {name}"})
        for item in names:
            self.assertTrue(item.text().endswith("_001.pdf"))
            self.assertLess(len(item.text()), len(name))
        self.assertTrue(view.destination.isReadOnly())
        self.assertTrue(view.destination.toPlainText().endswith(" - 000482.pdf"))
        scrollbar = view.destination.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())
        self.assertTrue(view.confirm.isEnabled())
        self.assertFalse(view.confirm.visibleRegion().isEmpty())
        self.assertFalse(view.approve.isEnabled())
        tools = {button.accessibleName() for button in view.findChildren(QPushButton)}
        self.assertTrue({"Previous page", "Next page", "Zoom in", "Zoom out"} <= tools)

    def test_review_confirmation_stays_visible_at_each_interface_zoom(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QScrollArea
        from app.gui.theme import apply_theme

        app = QApplication.instance() or QApplication([])
        self.addCleanup(apply_theme, app)
        (self.inbox / "review.pdf").write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()

        for zoom in (75, 85, 100, 115, 125, 150):
            with self.subTest(zoom=zoom):
                apply_theme(app, zoom_percent=zoom)
                view = self._resized_review(app, record)
                details = next(area for area in view.findChildren(QScrollArea)
                               if area.isAncestorOf(view.issuer))
                scroll = details.verticalScrollBar()
                for position in (scroll.minimum(), scroll.maximum()):
                    scroll.setValue(position)
                    app.processEvents()
                    for control in (view.confirm, view.approve):
                        self.assertEqual(control.visibleRegion().boundingRect(), control.rect())

                self.assertTrue(view.confirm.isEnabled())
                self.assertFalse(view.approve.isEnabled())
                view.confirm.click()
                self.assertTrue(view.approve.isEnabled())
                view.number.setText("000483")
                self.assertFalse(view.confirm.isChecked())
                self.assertFalse(view.approve.isEnabled())
                view.close()

    def test_preview_ctrl_wheel_and_normal_scroll(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckReview

        app = QApplication.instance() or QApplication([])
        (self.inbox / "zoom.pdf").write_bytes(self.source)
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        view = CheckReview(None, self.queue, record)
        self.addCleanup(view.close)
        view.show()
        app.processEvents()
        self.assertEqual(view.zoom_label.text(), "100%")
        self.assertEqual(view.canvas.scale, 1.0)
        view.scroll.setFixedSize(400, 280)
        app.processEvents()
        viewport = view.scroll.viewport()
        anchor = viewport.rect().center()

        def wheel(widget, delta, modifiers):
            local = widget.mapFrom(viewport, anchor)
            event = QWheelEvent(QPointF(local), QPointF(viewport.mapToGlobal(anchor)),
                                QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton,
                                modifiers, Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(widget, event)
            app.processEvents()

        wheel(viewport, -120, Qt.KeyboardModifier.NoModifier)
        self.assertGreater(view.scroll.verticalScrollBar().value(), 0)
        self.assertEqual(view.canvas.scale, 1.0)
        before = view.canvas.mapFrom(viewport, anchor) / view.canvas.scale
        wheel(view.canvas, 120, Qt.KeyboardModifier.ControlModifier)
        self.assertGreater(view.canvas.scale, 1.0)
        after = view.canvas.mapFrom(viewport, anchor) / view.canvas.scale
        self.assertLessEqual((before - after).manhattanLength(), 2)
        wheel(viewport, -120, Qt.KeyboardModifier.ControlModifier)
        self.assertAlmostEqual(view.canvas.scale, 1.0)
        view.canvas.fit()
        self.assertLessEqual(view.canvas.height(), viewport.height())
        self.assertLessEqual(view.canvas.width(), viewport.width())

    def test_cashier_draw_move_resize_undo_and_preview(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckReview

        app = QApplication.instance() or QApplication([])
        (self.inbox / "manual.pdf").write_bytes(packet(picture(True)))
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        view = CheckReview(None, self.queue, record)
        view.issuer.setText("Example LLC")
        view.number.setText("000482")
        target = self.inbox / "Redacted" / "Example LLC - 000482.pdf"
        self.assertEqual(view.destination.toPlainText(), str(target))
        view.show()
        self.addCleanup(view.close)
        app.processEvents()
        canvas = view.canvas
        start = QPoint(canvas.width()//5, canvas.height()//3)
        end = start+QPoint(60, 30)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=end)
        before = view.marks[0].box
        center = (start+end)/2
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=center)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=center+QPoint(9, 5))
        moved = view.marks[0].box
        self.assertGreater(moved.left, before.left)
        corner = canvas.box_rect(moved).bottomRight().toPoint()
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=corner)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=corner+QPoint(20, 10))
        self.assertGreater(view.marks[0].box.right, moved.right)
        view.remove()
        self.assertEqual(view.marks, [])
        view.undo()
        self.assertEqual(len(view.marks), 1)
        view.preview.setChecked(True)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(10,10))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(50,40))
        self.assertEqual(len(view.marks), 1)
        self.assertFalse(view.approve.isEnabled())
        self.assertIn("missing redactions (Signature)", view.approval_status.text())
        view.marks.append(Mark(0, "Signature", Box(.65, .55, .9, .75)))
        view.update_approval()
        self.assertTrue(view.confirm.isEnabled())
        view.confirm.setChecked(True)
        view.approve.click()
        self.assertEqual(page_count(target.read_bytes()), 1)
        self.assertEqual(self.queue.records(), [])
        self.assertFalse(get_controller_documents_directory().exists())
        ScanIntake(self.queue).poll()
        self.assertEqual(len(self.queue.records(True)), 1)

    def test_delete_key_removes_only_selected_redaction_and_preserves_field_editing(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckReview

        app = QApplication.instance() or QApplication([])
        (self.inbox / "marks.pdf").write_bytes(packet(picture(True)))
        self.index(ScanIntake(self.queue, lambda _: []))
        record, = self.queue.records()
        view = CheckReview(None, self.queue, record)
        self.addCleanup(view.close)
        view.show()
        app.processEvents()
        marks = [Mark(0, "MICR", Box(.1, .8, .9, .95)), Mark(0, "Signature", Box(.6, .5, .9, .7))]
        view.marks = marks.copy()
        view.issuer.setText("Example LLC")
        view.number.setText("000482")
        canvas = view.canvas
        canvas.fit()

        for mark, field in zip(marks, (view.issuer, view.number)):
            point = canvas.box_rect(mark.box).center().toPoint()
            QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=point)
            field.setFocus()
            previous = field.text()
            field.setCursorPosition(0)
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Delete)
            self.assertEqual(field.text(), previous[1:])
            self.assertEqual(view.marks, marks)
            view.confirm.setChecked(True)
            self.assertTrue(view.approve.isEnabled())

            QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=point)
            self.assertIs(app.focusWidget(), canvas)
            QTest.keyClick(canvas, Qt.Key.Key_Delete)
            self.assertEqual(view.marks, marks)
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=point)
            view.preview.setChecked(True)
            QTest.keyClick(canvas, Qt.Key.Key_Delete)
            self.assertEqual(view.marks, marks)
            view.preview.setChecked(False)
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Delete)
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Delete)
            self.assertEqual(view.marks, [other for other in marks if other != mark])
            self.assertFalse(view.confirm.isChecked())
            self.assertFalse(view.approve.isEnabled())
            self.assertIn(mark.kind, view.approval_status.text())
            view.undo()
            self.assertEqual(view.marks, marks)

    def test_review_explains_approval_requirements_before_saving(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from app.gui.pages.check_scans import CheckReview

        app = QApplication.instance() or QApplication([])
        (self.inbox / "packet.pdf").write_bytes(self.source)
        self.index(ScanIntake(self.queue))
        record, = self.queue.records()
        view = CheckReview(None, self.queue, record)
        view.show()
        self.addCleanup(view.close)
        app.processEvents()
        self.assertFalse(view.approve.isEnabled())
        self.assertIn("remaining page", view.approval_status.text())
        view.next.click()
        view.issuer.setText("Example: Inc.")
        self.assertIn("Windows filename characters", view.approval_status.text())
        view.issuer.setText("Example Inc.")
        self.assertIn("review confirmation", view.approval_status.text())
        view.confirm.click()
        self.assertTrue(view.approve.isEnabled())
        point = view.canvas.box_rect(view.marks[0].box).center().toPoint()
        QTest.mouseClick(view.canvas, Qt.MouseButton.LeftButton, pos=point)
        self.assertTrue(view.approve.isEnabled())
        view.number.setText("000483")
        self.assertFalse(view.approve.isEnabled())
        self.assertIn("review confirmation", view.approval_status.text())
        view.confirm.click()
        view.approve.click()
        target = self.inbox / "Redacted" / "Example Inc. - 000483.pdf"
        self.assertEqual(page_count(target.read_bytes()), 2)

    def test_selected_queue_advances_through_three_checks_including_a_filed_scan(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QEventLoop, Qt
        from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QListWidget, QPlainTextEdit
        from app.gui.pages.check_scans import CheckInbox, CheckReview

        app = QApplication.instance() or QApplication([])
        first = self.inbox / "first scan.pdf"
        second = self.inbox / "second scan.pdf"
        third = self.inbox / "third scan.pdf"
        first.write_bytes(self.source)
        second.write_bytes(self.source + b"\n% second synthetic scan\n")
        third.write_bytes(self.source + b"\n% third synthetic scan\n")
        skipped_scan = self.inbox / "skip scan.pdf"
        skipped_scan.write_bytes(self.source + b"\n% skip this check\n")
        unselected = self.inbox / "unselected scan.pdf"
        unselected.write_bytes(self.source + b"\n% leave this check in the inbox\n")
        self.index(ScanIntake(self.queue))
        previously_filed = next(record for record in self.queue.records() if record["name"] == third.name)
        self.queue.file(previously_filed, decode_finding(previously_filed).marks, "Example Company LLC", "000484")

        serials = iter(("000482", "000483", "000484"))
        reviewed = []
        opening_zooms = []
        opened_maximized = []
        restored_frames = []
        summaries = []

        def approve(viewer):
            viewer.show()
            app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 100)
            reviewed.append(viewer.record["name"])
            opening_zooms.append(viewer.zoom_label.text())
            opened_maximized.append(viewer.isMaximized())
            if viewer.record["name"] == first.name:
                viewer.canvas.zoom(1.25)
                viewer.showNormal()
                app.processEvents()
                viewer.resize(viewer.width(), 610)
                viewer.move(12, 45)
                app.processEvents()
            if not viewer.isMaximized():
                restored_frames.append(viewer.frameGeometry())
            if viewer.record["name"] == skipped_scan.name:
                viewer.canvas.zoom(1.2)
                viewer.showMaximized()
                app.processEvents()
                viewer.skip()
                return
            viewer.show_page(1)
            viewer.issuer.setText("Example Company LLC")
            viewer.number.setText(next(serials))
            viewer.confirm.click()
            self.assertTrue(viewer.approve.isEnabled())
            viewer.approve.click()
            self.assertIsNotNone(viewer.filing)

        def read_summary(dialog):
            summaries.append(dialog.windowTitle())
            self.assertEqual(dialog.windowTitle(), "Queue complete")
            labels = [label.text() for label in dialog.findChildren(QLabel)]
            self.assertIn("3 checks saved as redacted PDFs.", labels)
            self.assertIn(str(self.inbox), labels)
            self.assertIn(str(self.inbox / "Redacted"), labels)
            files = dialog.findChild(QPlainTextEdit).toPlainText().splitlines()
            self.assertEqual(files, [
                "first scan.pdf → Example Company LLC - 000482.pdf",
                "second scan.pdf → Example Company LLC - 000483.pdf",
                "third scan.pdf → Example Company LLC - 000484 (2).pdf",
            ])
            skipped = dialog.findChild(QListWidget).item(0)
            self.assertEqual(skipped.text(), skipped_scan.name)
            self.assertEqual(skipped.checkState(), Qt.CheckState.Unchecked)
            buttons = dialog.findChild(QDialogButtonBox)
            choices = {button.text(): button for button in buttons.buttons()}
            self.assertIn("Confirm deletion of 3 originals", choices)
            keep = choices["Keep all originals and close"]
            self.assertTrue(keep.isDefault())
            keep.click()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

        with (patch("app.gui.pages.check_scans.start_check_scan_process") as launch,
              patch.object(CheckReview, "exec", approve),
              patch.object(QDialog, "exec", read_summary)):
            worker = launch.return_value
            worker.poll.return_value = None
            view = CheckInbox(self.queue)
            self.addCleanup(view.close)
            view.show()
            app.processEvents()
            self.assertEqual(view.listing.rowCount(), 4)
            self.assertEqual(view.select_shown_button.text(), "Select All")
            self.assertEqual(view.clear_selection_button.text(), "Deselect All")
            view.select_shown_button.click()
            self.assertEqual(view.open_button.text(), "Review queue (4)")
            self.assertFalse(view.select_shown_button.isEnabled())
            view.filename_filter.setText("first")
            self.assertEqual(view.listing.rowCount(), 1)
            view.clear_selection_button.click()
            self.assertFalse(view.open_button.isEnabled())
            self.assertFalse(view.clear_selection_button.isEnabled())
            self.assertTrue(view.select_shown_button.isEnabled())
            self.assertEqual(view.listing.item(0, 0).checkState(), Qt.CheckState.Unchecked)
            view.other.setChecked(True)
            view.sort_order.setCurrentText("Filename")
            view.select_shown_button.click()
            view.filename_filter.clear()
            self.assertEqual(view.open_button.text(), "Review queue (1)")
            self.assertEqual(view.listing.item(0, 0).checkState(), Qt.CheckState.Checked)
            view.listing.item(1, 0).setCheckState(Qt.CheckState.Checked)
            view.listing.item(2, 0).setCheckState(Qt.CheckState.Checked)
            view.listing.item(3, 0).setCheckState(Qt.CheckState.Checked)
            self.assertEqual(view.open_button.text(), "Review queue (4)")
            view.open_button.click()
            self.assertEqual(reviewed, [first.name, second.name, skipped_scan.name, third.name])
            self.assertEqual(opening_zooms, ["100%", "125%", "125%", "150%"])
            self.assertEqual(opened_maximized, [True, False, False, True])
            self.assertEqual(restored_frames[1:], [restored_frames[0], restored_frames[0]])
            self.assertEqual(summaries, ["Queue complete"])
            self.assertFalse(view.isVisible())
            worker.kill.assert_called_once()
        self.assertEqual(first.read_bytes(), self.source)
        self.assertTrue(second.is_file())
        self.assertTrue(third.is_file())
        self.assertEqual({record["name"] for record in self.queue.records()}, {skipped_scan.name, unselected.name})

    def test_delete_originals_from_summary_recycles_only_verified_scans(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import (
            QApplication, QCheckBox, QDialog, QDialogButtonBox, QListWidget, QMessageBox, QPushButton,
        )
        from app.gui.pages.check_scans import CheckInbox, SkippedScan

        app = QApplication.instance() or QApplication([])
        first = self.inbox / "approved.pdf"
        second = self.inbox / "missing copy.pdf"
        bad = self.inbox / "bad scan.pdf"
        bad.write_bytes(self.source + b"\n% manually skipped scan\n")
        unselected = self.inbox / "unselected.pdf"
        first.write_bytes(self.source)
        second.write_bytes(self.source + b"\n% second synthetic scan\n")
        unselected.write_bytes(self.source + b"\n% unselected scan\n")
        self.index(ScanIntake(self.queue))
        records = {record["name"]: record for record in self.queue.records()}
        filings = [
            self.queue.file(records[original.name], decode_finding(records[original.name]).marks, "Example LLC", serial)
            for original, serial in ((first, "001"), (second, "002"))
        ]
        filings[1].output.unlink()
        recycled_path = self.root / "recycled.pdf"
        warnings = []

        def recycle(paths):
            paths[0].rename(recycled_path)
            paths[1].rename(self.root / "recycled-bad.pdf")
            return []

        def read_summary(dialog):
            buttons = dialog.findChild(QDialogButtonBox)
            delete = next(button for button in buttons.buttons() if button.text() == "Confirm deletion of 2 originals")
            controls = {button.text(): button for button in dialog.findChildren(QPushButton)}
            choices = dialog.findChild(QListWidget)
            include_saved = dialog.findChild(QCheckBox)
            controls["Select All"].click()
            self.assertTrue(include_saved.isChecked())
            self.assertEqual(choices.item(0).checkState(), Qt.CheckState.Checked)
            self.assertFalse(choices.item(1).flags() & Qt.ItemFlag.ItemIsUserCheckable)
            self.assertEqual(choices.item(1).checkState(), Qt.CheckState.Unchecked)
            self.assertEqual(delete.text(), "Confirm deletion of 3 originals")
            controls["Deselect All"].click()
            self.assertTrue(include_saved.isChecked())
            self.assertEqual(delete.text(), "Confirm deletion of 2 originals")
            include_saved.click()
            self.assertFalse(delete.isEnabled())
            controls["Select All"].click()
            self.assertFalse(include_saved.isChecked())
            self.assertEqual(delete.text(), "Confirm deletion of 1 original")
            include_saved.click()
            self.assertEqual(delete.text(), "Confirm deletion of 3 originals")
            delete.click()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

        def read_warning(message):
            warnings.append((message.text(), message.detailedText()))

        with (patch("app.gui.pages.check_scans.start_check_scan_process"),
              patch.object(QDialog, "exec", read_summary),
              patch("app.gui.pages.check_scans.recycle_scans", side_effect=recycle) as move,
              patch.object(QMessageBox, "exec", read_warning),
              patch.object(QMessageBox, "question") as prompt):
            view = CheckInbox(self.queue)
            self.addCleanup(view.close)
            view.saved.extend(filings)
            view.show_completion([
                SkippedScan(bad.name, digest=records[bad.name]["digest"]),
                SkippedScan(unselected.name, "scan changed or is unavailable"),
            ], [])
            move.assert_called_once_with([first, bad])
            prompt.assert_not_called()
            app.processEvents()

        self.assertFalse(first.exists())
        self.assertFalse(bad.exists())
        self.assertEqual(recycled_path.read_bytes(), self.source)
        self.assertTrue(filings[0].output.is_file())
        self.assertTrue(second.is_file())
        self.assertTrue(unselected.is_file())
        self.assertEqual(warnings, [
            ("Moved 2 of 3 originals to the Recycle Bin.", "missing copy.pdf — The redacted copy is unavailable."),
        ])

    def test_skipped_only_batch_allows_one_bad_scan_to_be_deleted(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QListWidget, QPushButton
        from app.gui.pages.check_scans import CheckInbox, CheckReview

        app = QApplication.instance() or QApplication([])
        bad = self.inbox / "bad.pdf"
        bad.write_bytes(self.source)
        good = self.inbox / "good.pdf"
        good.write_bytes(self.source + b"\n% different scan\n")
        self.index(ScanIntake(self.queue, lambda _: []))

        def choose_bad_scan(dialog):
            buttons = dialog.findChild(QDialogButtonBox)
            delete = next(b for b in buttons.buttons() if buttons.buttonRole(b) == QDialogButtonBox.ButtonRole.DestructiveRole)
            self.assertFalse(delete.isEnabled())
            choices = dialog.findChild(QListWidget)
            self.assertEqual(choices.count(), 2)
            controls = {button.text(): button for button in dialog.findChildren(QPushButton)}
            select, deselect = controls["Select All"], controls["Deselect All"]
            self.assertFalse(deselect.isEnabled())
            select.click()
            self.assertFalse(select.isEnabled())
            self.assertTrue(all(choices.item(i).checkState() == Qt.CheckState.Checked for i in range(2)))
            self.assertEqual(delete.text(), "Confirm deletion of 2 originals")
            deselect.click()
            self.assertFalse(delete.isEnabled())
            self.assertFalse(deselect.isEnabled())
            self.assertTrue(all(choices.item(i).checkState() == Qt.CheckState.Unchecked for i in range(2)))
            item, = choices.findItems(bad.name, Qt.MatchFlag.MatchExactly)
            item.setCheckState(Qt.CheckState.Checked)
            self.assertTrue(select.isEnabled())
            self.assertTrue(deselect.isEnabled())
            self.assertEqual(delete.text(), "Confirm deletion of 1 original")
            delete.click()

        with (patch("app.gui.pages.check_scans.start_check_scan_process"),
              patch("app.gui.pages.check_scans.recycle_scans", return_value=[]) as move,
              patch.object(CheckReview, "exec", CheckReview.skip),
              patch.object(QDialog, "exec", choose_bad_scan)):
            view = CheckInbox(self.queue)
            self.addCleanup(view.close)
            view.select_shown()
            view.review()
            move.assert_called_once_with([bad])
            app.processEvents()
        self.assertTrue(good.exists())
        self.assertFalse((self.inbox / "Redacted").exists())

    def test_windows_recycling_submits_one_batch_and_reports_partial_success(self):
        from app.gui.services import check_scanning

        paths = [self.inbox / f"scan {i}.pdf" for i in range(3)]
        for path in paths:
            path.write_bytes(self.source)

        def partial_move(originals):
            originals[0].rename(self.root / "recycled.pdf")
            raise OSError("The remaining files are locked")

        with (patch.object(check_scanning.sys, "platform", "win32"),
              patch.object(check_scanning, "_recycle_windows_batch", side_effect=partial_move) as move):
            self.assertEqual(check_scanning.recycle_scans(paths), paths[1:])
            move.assert_called_once_with(paths)

    def test_filed_scan_can_be_reviewed_again_and_saves_numbered_copy(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.gui.pages.check_scans import CheckInbox, CheckReview

        app = QApplication.instance() or QApplication([])
        (self.inbox / "packet.pdf").write_bytes(self.source)
        self.index(ScanIntake(self.queue))
        record, = self.queue.records()
        finding = decode_finding(record)
        original = self.queue.file(record, finding.marks, "Example LLC", "000482").output
        original_bytes = original.read_bytes()
        repeated = original.with_stem(f"{original.stem} (2)")
        summaries = []

        def approve_again(viewer):
            self.assertEqual(viewer.record["status"], "Filed")
            buttons = {button.text(): button for button in viewer.findChildren(QPushButton)}
            self.assertIn("Not a check", buttons)
            self.assertTrue(buttons["Not a check"].isEnabled())
            viewer.issuer.setText("Example LLC")
            self.assertEqual(viewer.destination.toPlainText(), str(repeated))
            viewer.show_page(1)
            viewer.marks.append(Mark(0, "Other", Box(.55, .55, .70, .70)))
            viewer.confirm.click()
            self.assertTrue(viewer.approve.isEnabled())
            viewer.approve.click()

        def record_summary(inbox, skipped, unrelated):
            summaries.append(inbox.saved.copy())

        with (patch("app.gui.pages.check_scans.start_check_scan_process"),
              patch.object(CheckReview, "exec", approve_again),
              patch.object(CheckInbox, "show_completion", record_summary)):
            view = CheckInbox(self.queue)
            self.addCleanup(view.close)
            self.assertEqual(view.listing.rowCount(), 0)
            view.other.setChecked(True)
            self.assertEqual(view.listing.rowCount(), 1)
            view.review_one(view.listing.currentItem())
            self.assertEqual([(filing.source_name, filing.output) for filing in view.saved], [("packet.pdf", repeated)])
            self.assertEqual(summaries, [view.saved])
            app.processEvents()

        self.assertEqual(original.read_bytes(), original_bytes)
        new_pixels = page_pixels(repeated.read_bytes(), 0)
        old_pixels = page_pixels(original_bytes, 0)
        point = (int(new_pixels.shape[0] * .6), int(new_pixels.shape[1] * .6))
        self.assertEqual(new_pixels[point].max(), 0)
        self.assertEqual(old_pixels[point].min(), 255)
        self.assertEqual(self.queue.file(record, finding.marks, "Example LLC", "000482").output, original)

    def test_filed_scan_can_be_marked_unrelated_from_preview(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
        from app.gui.pages.check_scans import CheckInbox, CheckReview

        app = QApplication.instance() or QApplication([])
        original = self.inbox / "packet.pdf"
        original.write_bytes(self.source)
        self.index(ScanIntake(self.queue))
        record, = self.queue.records()
        filing = self.queue.file(record, decode_finding(record).marks, "Example LLC", "001")
        confirmations = iter((QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes))
        recycled = self.root / "recycled.pdf"
        summaries = []

        def mark_in_preview(viewer):
            button = next(button for button in viewer.findChildren(QPushButton) if button.text() == "Not a check")
            button.click()
            self.assertFalse(viewer.marked_unrelated)
            self.assertTrue(filing.output.is_file())
            self.assertEqual(self.queue.records(True)[0]["status"], "Filed")
            button.click()
            self.assertTrue(viewer.marked_unrelated)

        def confirm(message):
            self.assertIn(str(filing.output), message.detailedText())
            self.assertEqual(message.defaultButton().text(), "Cancel")
            return next(confirmations).value

        def recycle(path):
            path.rename(recycled)
            return True

        def read_summary(inbox, skipped, unrelated):
            summaries.append((inbox.saved.copy(), skipped, unrelated))

        with (patch("app.gui.pages.check_scans.start_check_scan_process"),
              patch("app.gui.pages.check_scans.recycle_file", side_effect=recycle) as move,
              patch.object(QMessageBox, "exec", confirm),
              patch.object(CheckReview, "exec", mark_in_preview),
              patch.object(CheckInbox, "show_completion", read_summary)):
            view = CheckInbox(self.queue)
            self.addCleanup(view.close)
            view.saved.append(filing)
            view.other.setChecked(True)
            self.assertTrue(view.not_a_check_button.isEnabled())
            view.review_one(view.listing.currentItem())
            self.assertFalse(view.not_a_check_button.isEnabled())
            move.assert_called_once_with(filing.output)
            app.processEvents()

        self.assertEqual(summaries, [([], [], [original.name])])
        self.assertEqual(self.queue.records(True)[0]["status"], "Unrelated")
        self.assertTrue(original.is_file())
        self.assertTrue(recycled.is_file())
        self.assertFalse(filing.output.exists())

    def test_uncertain_scans_can_be_marked_unrelated_from_queue_and_preview(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.gui.pages.check_scans import CheckInbox, CheckReview

        app = QApplication.instance() or QApplication([])
        first = self.inbox / "first scan.pdf"
        second = self.inbox / "second scan.pdf"
        first.write_bytes(self.source)
        second.write_bytes(self.source + b"\n% separate scan\n")
        self.index(ScanIntake(self.queue, lambda _: []))
        with self.queue.connect() as db:
            db.execute(
                "UPDATE scans SET status='Needs a look', finding=json_set(finding,'$.status','Needs a look')"
            )
        queue = ScanQueue(self.inbox, self.queue.database)
        self.assertEqual([r["status"] for r in queue.records()], ["Needs Review", "Needs Review"])
        self.assertEqual(decode_finding(queue.records()[0]).status, "Needs Review")
        self.assertFalse(queue.mark_unrelated({"name": first.name, "digest": "stale"}))

        def mark_in_preview(viewer):
            layout = viewer.layout()
            actions = layout.itemAt(layout.count() - 1).layout()
            skip = actions.itemAt(0).widget()
            not_a_check = actions.itemAt(1).widget()
            self.assertEqual((skip.text(), not_a_check.text()), ("Skip for now", "Not a check"))
            self.assertTrue(not_a_check.isEnabled())
            not_a_check.click()

        def verify_summary(inbox, skipped, unrelated):
            self.assertEqual(skipped, [])
            self.assertEqual(unrelated, [second.name])

        with (patch("app.gui.pages.check_scans.start_check_scan_process"),
              patch.object(CheckReview, "exec", mark_in_preview),
              patch.object(CheckInbox, "show_completion", verify_summary)):
            view = CheckInbox(queue)
            self.addCleanup(view.close)
            self.assertNotIn("Dismiss from queue", [button.text() for button in view.findChildren(QPushButton)])
            self.assertEqual(view.listing.rowCount(), 2)
            self.assertEqual(view.listing.item(0, 0).text(), first.name)
            self.assertEqual(view.listing.item(0, 1).text(), "Needs Review")
            self.assertFalse(view.listing.item(0, 1).flags() & Qt.ItemFlag.ItemIsUserCheckable)
            view.listing.setCurrentCell(0, 1)
            view.select_shown_button.click()
            self.assertEqual(view.open_button.text(), "Review queue (2)")
            view.not_a_check_button.click()
            self.assertEqual(view.listing.rowCount(), 1)
            self.assertEqual(view.open_button.text(), "Review queue (1)")
            view.listing.itemDoubleClicked.emit(view.listing.item(0, 1))
            self.assertEqual(view.listing.rowCount(), 0)
            view.other.setChecked(True)
            self.assertEqual(view.listing.rowCount(), 2)
            self.assertFalse(view.not_a_check_button.isEnabled())
            statuses = {
                view.listing.item(i, 0).data(Qt.ItemDataRole.UserRole)["status"]
                for i in range(view.listing.rowCount())
            }
            self.assertEqual(statuses, {"Unrelated"})
            app.processEvents()
        reopened = ScanQueue(self.inbox, queue.database)
        ScanIntake(reopened).poll()
        self.assertEqual([r["status"] for r in reopened.records(True)], ["Unrelated", "Unrelated"])
        self.assertEqual(first.read_bytes(), self.source)
        self.assertTrue(second.is_file())
