"""Exercise the actual SFRA query and export against synthetic Banner rows."""

import csv
from datetime import datetime
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from app.gui.models import WorkflowContext, WorkflowMode
from app.gui.services.insights import run_insights_connection
from data_processing.sfra import write_gjrpsim_csv
from shared.insights.query_catalog import get_query
from shared.workflow_errors import WorkflowUserError


TERMS = "209910, 209955"
CUTOFF = "2098-11-04"


class SfraQueryTests(unittest.TestCase):
    def setUp(self):
        self.query = get_query("sfra_eligible_students")
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        # ISO dates/timestamps compare chronologically as TEXT in this fixture.
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS saturn;
            CREATE TABLE saturn.spriden (
                spriden_pidm INTEGER, spriden_id TEXT, spriden_last_name TEXT,
                spriden_first_name TEXT, spriden_change_ind TEXT
            );
            CREATE TABLE saturn.sfbrgrp (
                sfbrgrp_pidm INTEGER, sfbrgrp_term_code TEXT, sfbrgrp_rgrp_code TEXT
            );
            CREATE TABLE saturn.sprhold (
                sprhold_pidm INTEGER, sprhold_hldd_code TEXT,
                sprhold_from_date TEXT, sprhold_to_date TEXT
            );
        """)

    def add_identity(self, pidm, first="Joshua"):
        self.db.execute("INSERT INTO saturn.spriden VALUES (?, ?, 'Example', ?, NULL)",
                        (pidm, f"TEST-{pidm:04}", first))

    def rows(self, terms=TERMS):
        sql = self.query.render_sql(terms, hold_cutoff=CUTOFF)
        return self.db.execute(sql + " ORDER BY id").fetchall()

    def insights_rows(self, *terms):
        sql = self.query.sql_path.read_text(encoding="utf-8")
        # Model the native question's bound parameters for one or more terms
        # and one date. Run the published SQL without the app's page wrapper.
        sql = sql.replace("{{term_codes}}", ", ".join("?" for _ in terms))
        cursor = self.db.execute(sql.replace("{{hold_cutoff}}", "?"), (*terms, CUTOFF))
        self.assertEqual([column[0] for column in cursor.description], ["id", "last_name", "first_name"])
        return cursor.fetchall()

    def test_current_identity_only_and_one_row_per_student_across_terms(self):
        self.add_identity(1)
        self.add_identity(2)  # Same name, different current CWID.
        self.db.executescript("""
            INSERT INTO saturn.spriden VALUES
                (1, 'TEST-0001', 'Example', 'Josh', 'N'),
                (1, 'TEST-OLD', 'Example', 'Josh', 'I'),
                (3, 'TEST-0030', 'Example', 'Historical only', 'N');
            INSERT INTO saturn.sfbrgrp VALUES
                (1, '209910', 'GROUP1'), (1, '209910', 'GROUP2'),
                (1, '209955', 'GROUP1'), (2, '209955', 'GROUP1'),
                (3, '209955', 'GROUP1');
        """)
        self.assertEqual(self.rows(), [
            ("TEST-0001", "Example", "Joshua", 1, 2),
            ("TEST-0002", "Example", "Joshua", 2, 2),
        ])
        self.assertEqual(self.rows("209910"), [("TEST-0001", "Example", "Joshua", 1, 1)])
        self.assertEqual(self.insights_rows("209910", "209955"), [row[:3] for row in self.rows()])
        self.assertEqual(self.insights_rows("209910"), [("TEST-0001", "Example", "Joshua")])

    def test_registration_and_inclusive_hold_rules_match_original(self):
        for pidm in range(1, 10):
            self.add_identity(pidm)
        self.db.executescript("""
            INSERT INTO saturn.sfbrgrp VALUES
                (1, '209910', 'GROUP1'), (1, '209955', 'NOT_ELIG'),
                (2, '209910', 'GROUP1'), (3, '209955', 'GROUP1'),
                (4, '209955', 'GROUP1'), (5, '209910', 'GROUP1'),
                (6, '209910', NULL), (7, '209955', 'NOT_ELIG'),
                (8, '209980', 'GROUP1');
            INSERT INTO saturn.sprhold VALUES
                (1, 'AB', '2098-11-03 23:59:59', '2099-12-31'),
                (2, 'AB', '2098-11-04 00:00:00', '2098-11-04'),
                (3, 'AB', '2098-11-05', NULL),
                (4, 'XX', '2098-11-04', NULL),
                (5, 'AB', NULL, NULL);
        """)
        self.assertEqual([row[0] for row in self.rows()], ["TEST-0001", "TEST-0004", "TEST-0005"])
        self.assertEqual(self.insights_rows("209910", "209955"), [row[:3] for row in self.rows()])

    def test_parameters_are_validated_and_normalized(self):
        for terms in (None, "", "209910,", "20991", "２０９９１０", "209910'); --"):
            with self.subTest(terms=terms), self.assertRaisesRegex(ValueError, "term codes"):
                self.query.render_sql(terms, hold_cutoff=CUTOFF)
        for cutoff in (None, "", "2098-02-29", "20981104", "2098-11-04'; --"):
            with self.subTest(cutoff=cutoff), self.assertRaisesRegex(ValueError, "cutoff date"):
                self.query.render_sql(TERMS, hold_cutoff=cutoff)
        sql = self.query.render_sql(" 209910, 209955, 209910 ", hold_cutoff=CUTOFF)
        self.assertIn("IN ('209910', '209955')", sql)
        self.assertNotIn("{{", sql)

    def test_export_reads_multiple_pages_and_keeps_original_headers(self):
        for pidm in range(1, 1002):
            self.add_identity(pidm)
        self.db.executemany("INSERT INTO saturn.sfbrgrp VALUES (?, '209910', 'GROUP1')",
                            ((pidm,) for pidm in range(1, 1002)))
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.side_effect = lambda sql: pd.read_sql_query(sql, self.db)
        profile = SimpleNamespace(settings=SimpleNamespace(environment="TEST"), experience_url="")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.gui.services.insights.load_department_profiles", return_value={"TEST": profile}),
            patch("app.gui.services.insights.get_shared_gui_access_path", return_value=Path(directory) / "access.json"),
            patch("app.gui.services.insights.load_access_configuration") as policy,
            patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached")) as build,
        ):
            output = Path(directory) / "sfra.xlsx"
            params = {"action": "query_export", "query_id": self.query.query_id,
                      "term_code": TERMS, "hold_cutoff": CUTOFF, "output_path": str(output)}

            for admin, cutoff in ((False, CUTOFF), (True, "not a date")):
                policy.return_value.is_administrator.return_value = admin
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export", {**params, "hold_cutoff": cutoff}, WorkflowMode.TEST,
                ))
                self.assertFalse(result.success)
                self.assertFalse(output.exists())
                build.assert_not_called()

            result = run_insights_connection(WorkflowContext("insights_query_export", params, WorkflowMode.TEST))
            self.assertTrue(result.success, result.message)
            self.assertEqual(client.run_sql.call_count, 2)
            workbook = pd.read_excel(output)
            self.assertEqual(list(workbook.columns), ["id", "last_name", "first_name"])
            self.assertEqual(workbook["id"].tolist(), [f"TEST-{pidm:04}" for pidm in range(1, 1002)])

            csv_params = dict(params, gjrpsim_directory=directory)
            del csv_params["output_path"]
            result = run_insights_connection(WorkflowContext("insights_query_export", csv_params, WorkflowMode.TEST))
            self.assertTrue(result.success, result.message)
            self.assertEqual(client.run_sql.call_count, 4)
            with result.output_path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.reader(stream))
            self.assertEqual(rows[0], ["ID", "Last Name"])
            self.assertEqual(rows[1:], workbook[["id", "last_name"]].values.tolist())

    def test_gjrpsim_requires_admin_matching_environment_and_complete_sfra_result(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.side_effect = lambda sql: pd.read_sql_query(sql, self.db)
        profile = SimpleNamespace(settings=SimpleNamespace(environment="TEST"), experience_url="")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.gui.services.insights.load_department_profiles", return_value={"TEST": profile}),
            patch("app.gui.services.insights.get_shared_gui_access_path", return_value=Path(directory) / "access.json"),
            patch("app.gui.services.insights.load_access_configuration") as policy,
            patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached")) as build,
        ):
            def run(**changes):
                params = {"action": "query_export", "query_id": self.query.query_id,
                          "term_code": TERMS, "hold_cutoff": CUTOFF, "gjrpsim_directory": directory}
                return run_insights_connection(WorkflowContext(
                    "insights_query_export", {**params, **changes}, WorkflowMode.TEST,
                ))

            policy.return_value.is_administrator.return_value = False
            self.assertFalse(run().success)
            policy.return_value.is_administrator.return_value = True
            self.assertFalse(run(query_id="last_month_payment", term_code=None, hold_cutoff=None).success)
            self.assertFalse(run(output_path=str(Path(directory) / "other.xlsx")).success)
            self.assertFalse(run(gjrpsim_directory="relative").success)
            profile.settings.environment = "PROD"
            self.assertFalse(run().success)
            build.assert_not_called()
            profile.settings.environment = "TEST"
            empty = run()
            self.assertTrue(empty.success, empty.message)
            self.assertIsNone(empty.output_path)
            self.assertIn("no eligible", empty.message)
            self.add_identity(1)
            self.db.execute("INSERT INTO saturn.sfbrgrp VALUES (1, '209910', 'GROUP1')")
            client.run_sql.side_effect = lambda sql: pd.read_sql_query(sql, self.db).assign(
                **{"Report Row Count": 2},
            )
            self.assertFalse(run().success)
            self.assertEqual(list(Path(directory).iterdir()), [])


class GjrpsimCsvTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.students = pd.DataFrame({
            "id": ["00001", "TEST-2"], "last_name": ['García, "Test"', None],
            "first_name": ["Omit", "Omit"],
        })

    def test_timestamp_to_the_second_preserves_template_bytes_and_prevents_overwrite(self):
        with patch("data_processing.sfra.datetime") as clock:
            clock.now.return_value = datetime(2099, 1, 2, 3, 4, 5)
            first = write_gjrpsim_csv(self.students, self.directory, "TEST")
            self.assertEqual(first.name, "GJRPSIM_TEST_20990102_030405.csv")
            with self.assertRaisesRegex(WorkflowUserError, "No file was replaced"):
                write_gjrpsim_csv(self.students.iloc[:1], self.directory, "TEST")
            prod = write_gjrpsim_csv(self.students, self.directory, "PROD")
            self.assertEqual(prod.name, "GJRPSIM_PROD_20990102_030405.csv")
            clock.now.return_value = datetime(2099, 1, 2, 3, 4, 6)
            second = write_gjrpsim_csv(self.students, self.directory, "TEST")
            self.assertEqual(second.name, "GJRPSIM_TEST_20990102_030406.csv")
        self.assertEqual(set(self.directory.iterdir()), {first, prod, second})
        self.assertEqual(first.read_bytes(), (
            'ID,Last Name\r\n00001,"García, ""Test"""\r\nTEST-2,\r\n'
        ).encode("utf-8"))

    def test_invalid_data_leaves_no_partial_file_or_identifiers_in_errors(self):
        for students in (
            self.students.iloc[:0], self.students.drop(columns="id"),
            self.students.assign(last_name=["Example", "Example\nOther"]),
            *(self.students.assign(id=["TEST-1", value]) for value in
              (None, "", " ", "TEST-1", "TEST,2", 123, "TEST-2 ")),
        ):
            with self.subTest(), self.assertRaises(WorkflowUserError) as caught:
                write_gjrpsim_csv(students, self.directory, "TEST")
            self.assertNotIn("TEST-", str(caught.exception))
            self.assertEqual(list(self.directory.iterdir()), [])
