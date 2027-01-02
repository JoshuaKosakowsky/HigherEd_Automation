"""Run the SFRA catalog query and TEST hold validation on synthetic Banner rows."""

from datetime import date
import sqlite3
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pandas as pd

from shared.insights.config import InsightsDepartmentProfile, InsightsSettings
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import candidates


class TestCandidates(TestCase):
    def setUp(self):
        self.test = InsightsDepartmentProfile(InsightsSettings("TEST", "https://test.example", 2), "")
        self.prod = InsightsDepartmentProfile(InsightsSettings("PROD", "https://prod.example", 2), "")
        self.profiles = self.enterContext(patch.object(
            candidates, "load_department_profiles", return_value={"TEST": self.test, "PROD": self.prod},
        ))
        self.client = MagicMock()
        self.build = self.enterContext(patch.object(
            candidates, "build_authenticated_client", return_value=(self.client, "cached"),
        ))
        self.enterContext(patch.object(candidates, "date")).today.return_value = date(2099, 1, 1)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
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
        self.client.run_sql.side_effect = lambda sql: pd.read_sql_query(sql, self.db)

    def load(self):
        return candidates.load_candidates(terms="209910, 209955", hold_cutoff="2098-11-04")

    def test_original_eligibility_and_current_ab_check_remain_distinct(self):
        self.db.executescript("""
            INSERT INTO saturn.spriden VALUES
                (1, '0001', 'Example', NULL, NULL), (2, '0002', NULL, NULL, NULL),
                (3, '0003', 'Example', NULL, NULL), (4, '0004', 'Example', NULL, NULL),
                (5, '0002', 'Historical', NULL, 'I');
            INSERT INTO saturn.sfbrgrp VALUES
                (1, '209910', 'GROUP1'), (1, '209955', 'GROUP2'), (2, '209955', 'GROUP2'),
                (3, '209910', 'GROUP1'), (4, '209910', 'NOT_ELIG');
            INSERT INTO saturn.sprhold VALUES
                (1, 'AB', '2098-11-03', '2099-01-02'), (1, 'AB', '2098-11-02', '2099-02-02'),
                (2, 'AB', '2098-11-03', '2099-01-01 13:00:00'), (2, 'XX', '2098-11-01', '2099-01-02'),
                (3, 'AB', '2098-11-04', '2098-12-03'), (5, 'AB', '2098-11-01', '2099-01-02');
        """)
        rows = self.load()
        self.assertEqual(rows.columns.tolist(), ["id", "last_name", "active_ab"])
        self.assertEqual(rows["id"].tolist(), ["0001", "0002"])
        self.assertEqual(rows["active_ab"].tolist(), [True, False])
        self.assertEqual(rows["active_ab"].dtype, bool)
        self.assertIs(self.build.call_args.args[0], self.test.settings)
        self.client.__exit__.assert_called_once()

    def test_empty_selection_still_has_a_boolean_flag(self):
        rows = self.load()
        self.assertTrue(rows.empty)
        self.assertEqual(rows["active_ab"].dtype, bool)

    def test_all_pages_are_checked(self):
        self.db.executemany("INSERT INTO saturn.spriden VALUES (?, ?, 'Example', NULL, NULL)",
                            ((pidm, f"T-{pidm:04}") for pidm in range(1001)))
        self.db.execute("INSERT INTO saturn.sfbrgrp SELECT spriden_pidm, '209910', 'G' FROM saturn.spriden")
        self.assertEqual(len(self.load()), 1001)
        self.assertEqual(self.client.run_sql.call_count, 2)

    def test_invalid_parameters_stop_before_query(self):
        for term, cutoff in (("209910; --", "2098-11-04"), ("209910", "2098-02-30")):
            with self.subTest(term=term), self.assertRaises(WorkflowUserError):
                candidates.load_candidates(terms=term, hold_cutoff=cutoff)
        self.build.assert_not_called()

    def test_missing_test_profile_or_prod_destination_stops(self):
        wrong_url = InsightsDepartmentProfile(InsightsSettings("TEST", self.prod.settings.base_url, 2), "")
        for profile in (None, self.prod, wrong_url):
            self.profiles.return_value["TEST"] = profile
            with self.assertRaises(WorkflowUserError):
                self.load()
        self.build.assert_not_called()

    def test_no_cached_session_stops_instead_of_launching_a_browser(self):
        self.build.side_effect = lambda settings, *, acquire_session: acquire_session()
        with self.assertRaisesRegex(WorkflowUserError, "Connect to TEST"):
            self.load()
        self.client.run_sql.assert_not_called()

    def test_invalid_results_do_not_disclose_identifiers(self):
        row = ["SYNTHETIC", "Example", True]
        for cells in ([row, row], [["bad id", "Example", 0]], [["SYNTHETIC", "Name\n", 1]],
                      [[*row[:2], "false"]], [[*row[:2], None]], [[*row[:2], 2]]):
            with self.subTest(cells=cells), self.assertRaises(WorkflowUserError) as error:
                candidates._validate(pd.DataFrame(cells, columns=["id", "last_name", "active_ab"]))
            self.assertNotIn("SYNTHETIC", str(error.exception))

    def test_missing_paging_guards_stop(self):
        self.client.run_sql.side_effect = None
        self.client.run_sql.return_value = pd.DataFrame(columns=["id", "last_name", "active_ab"])
        with self.assertRaisesRegex(WorkflowUserError, "complete SFRA report"):
            self.load()
