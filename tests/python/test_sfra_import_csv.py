"""Exercise the TEST upload boundary without any connection to Banner."""

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from data_processing.sfra import read_test_csv, write_gjrpsim_csv
from shared.workflow_errors import WorkflowUserError


class SfraImportCsvTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "GJRPSIM_TEST_20960229_235959.csv"
        self.header = b"ID,Last Name\r\n"
        self.content = self.header + b"TEST-1,Example\r\n"

    def test_snapshot_preserves_writer_bytes_and_order_without_exposing_data(self):
        students = pd.DataFrame({
            "id": ["TEST-2", "00001", "TEST_3"],
            "last_name": ['García, "Example"', None, "O'Example"],
        })
        path = write_gjrpsim_csv(students, self.directory, "TEST")
        original = path.read_bytes()
        snapshot = read_test_csv(path)
        path.write_bytes(self.content)
        self.assertEqual(snapshot.name, path.name)
        self.assertEqual(snapshot.content, original)
        self.assertEqual(snapshot.ids, ("TEST-2", "00001", "TEST_3"))
        with self.assertRaises(FrozenInstanceError):
            snapshot.name = "other.csv"
        for private in (*snapshot.ids, "Example", str(self.directory)):
            self.assertNotIn(private, repr(snapshot))

    def test_requires_exact_test_filename_and_valid_timestamp(self):
        self.path.write_bytes(self.content)
        snapshot = read_test_csv(self.path)
        self.assertEqual(snapshot.ids, ("TEST-1",))
        self.assertEqual(snapshot.banner_name, "GJRPSIM_20960229_235959.csv")
        self.assertLessEqual(len(snapshot.banner_name), 30)
        for old, new in (
            ("TEST", "PROD"), ("TEST", "test"), ("2096", "2097"),
            ("235959", "240000"), ("235959", "235960"), ("235959", "35959"),
            (".csv", "_c0ffee0.csv"), (".csv", "_g0ffee01.csv"), (".csv", "_C0FFEE01.csv"),
            (".csv", " (1).csv"), (".csv", ".csv.tmp"),
        ):
            with self.subTest(new=new):
                path = self.directory / self.path.name.replace(old, new)
                # Case-insensitive filesystems may resolve both names to one file.
                path.write_bytes(self.content)
                with self.assertRaises(WorkflowUserError):
                    read_test_csv(path)

    def test_rejects_changed_format_and_empty_population(self):
        for content in (
            b"", self.header, b"\xef\xbb\xbf" + self.content,
            self.content.replace(b"Last Name", b"Last_Name"),
            self.content.replace(b"ID,", b'"ID",'),
            self.content.replace(b"\r\n", b"\n"), self.content[:-2],
            self.content + b"TEST-2,Example\n", self.content + b"\r\n",
            self.content + self.header, self.header + b"TEST-1\r\n",
            self.header + b"TEST-1,Example,Extra\r\n",
            self.header + b'TEST-1,"Bad\r\nName"\r\n',
            self.header + b'TEST-1,Un"quoted\r\n', self.header + b'TEST-1,"Open\r\n',
            self.header + b"TEST-1,Invalid\xff\r\n", self.header + b"TEST-1,Null\0\r\n",
        ):
            with self.subTest(content=content), self.assertRaises(WorkflowUserError):
                self.path.write_bytes(content)
                read_test_csv(self.path)

    def test_invalid_or_duplicate_ids_do_not_expose_rows(self):
        for value in ("TEST-1", "", " TEST-1", "TEST-1 ", "TEST.0", "0" * 31, "１２３"):
            with self.subTest(value=value):
                self.path.write_bytes(self.content + f"{value},Other\r\n".encode())
                with self.assertRaises(WorkflowUserError) as error:
                    read_test_csv(self.path)
                for private in ("TEST-1", "Example", "Other"):
                    self.assertNotIn(private, str(error.exception))

    def test_missing_or_unreadable_files_have_safe_errors(self):
        with self.assertRaises(WorkflowUserError):
            read_test_csv(self.path)
        self.path.write_bytes(self.content)
        with patch.object(Path, "read_bytes", side_effect=PermissionError("private folder")):
            with self.assertRaises(WorkflowUserError) as error:
                read_test_csv(self.path)
        self.assertNotIn("private folder", str(error.exception))
