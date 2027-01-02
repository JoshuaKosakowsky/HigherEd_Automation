"""Synthetic connection setup, action and Qt checks; no live authentication."""

import json
import os
import queue
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import requests
from openpyxl import load_workbook

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import (
    QApplication, QCalendarWidget, QDialog, QDialogButtonBox, QFileDialog, QFrame, QMessageBox, QPushButton,
)
from PySide6.QtCore import QDate, QSettings

from app.gui.models import WorkflowContext, WorkflowMode, WorkflowResult
from app.gui.pages.connections import ConnectionsPage
from app.gui.services.insights import run_insights_connection
from shared.insights.client import InsightsClient
from shared.insights.config import (
    InsightsConfigurationError, InsightsDepartmentProfile, InsightsSettings,
    load_department_profiles,
)
from shared.insights.paged_report import ROW_COUNT, ROW_NUMBER
from shared.insights.query_catalog import QUERIES, get_query
from shared.insights.banner_activity import BannerActivityParameters, BannerDetailCodeParameters


def numbered_page(frame, start=1, total=None, count=ROW_COUNT):
    page = frame.copy()
    page[ROW_NUMBER] = range(start, start + len(page))
    page[count] = len(page) if total is None else total
    return page


def profiles():
    return {"TEST": InsightsDepartmentProfile(
        InsightsSettings("TEST", "https://test.example.edu", 2,
                         sso_start_url="https://portal.example.edu"),
        "https://experience.example.edu/test",
    ), "PROD": None}


def production_profile():
    return InsightsDepartmentProfile(
        InsightsSettings("PROD", "https://prod.example.edu", 7,
                         sso_start_url="https://portal.example.edu"),
        "https://experience.example.edu/prod",
    )


class DepartmentInsightsTests(unittest.TestCase):
    def test_department_profiles_ignore_local_environment_and_keep_hosts_separate(self):
        with patch.dict(os.environ, {"INSIGHTS_ENV": "PROD", "INSIGHTS_TEST_API_KEY": "synthetic"}):
            result = load_department_profiles()
        self.assertEqual(result["TEST"].settings.environment, "TEST")
        self.assertIsNone(result["TEST"].settings.api_key)
        self.assertEqual(result["PROD"].settings.environment, "PROD")
        self.assertIsNone(result["PROD"].settings.api_key)
        self.assertNotEqual(result["TEST"].settings.base_url, result["PROD"].settings.base_url)
        self.assertEqual(result["PROD"].settings.base_url, "https://minessis-insights.50115.elluciancloud.com")
        self.assertEqual(result["PROD"].settings.database_id, 2)

    def test_rejects_secret_fields_and_invalid_profiles(self):
        valid = {"schemaVersion": 1, "environments": {"TEST": {
            "base_url": "https://test.example.edu", "database_id": 2,
            "sso_start_url": "https://portal.example.edu",
            "experience_url": "https://experience.example.edu/test",
        }, "PROD": None}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            for key, value in (("api_key", "synthetic-secret"), ("database_id", True),
                               ("experience_url", "https://example.edu?jwt=synthetic")):
                payload = json.loads(json.dumps(valid))
                payload["environments"]["TEST"][key] = value
                path.write_text(json.dumps(payload))
                with self.subTest(key=key), self.assertRaises(InsightsConfigurationError):
                    load_department_profiles(path)


class InsightsQueryCatalogTests(unittest.TestCase):
    def test_catalog_contains_existing_standalone_reports_only(self):
        self.assertEqual(len({query.query_id for query in QUERIES}), len(QUERIES))
        for query in QUERIES:
            with self.subTest(query=query.query_id):
                sql = query.sql_path.read_text(encoding="utf-8")
                self.assertTrue(sql.strip())
                self.assertNotIn("validate_", query.relative_path.lower())
                if query.requires_activity_parameters:
                    activity = BannerActivityParameters.from_inputs("2026-01-01", "2026-03-31", "TPDT, TDLE, Z0LE")
                    self.assertNotIn("{{", query.render_sql(activity=activity))
                elif query.default_detail_codes:
                    codes = BannerDetailCodeParameters(query.default_detail_codes)
                    self.assertNotIn("{{", query.render_sql(detail_codes=codes))
                elif query.requires_sfra_parameters:
                    self.assertNotIn("{{", query.render_sql("209910, 209955", hold_cutoff="2098-11-04"))
                elif query.term_variable is None:
                    self.assertNotIn("{{", sql)
                else:
                    self.assertNotIn("{{", query.render_sql("202680"))
                self.assertNotIn("__REFUND_SCOPE_SQL__", sql)
                self.assertNotIn("__CWID_FILTER__", sql)

    def test_last_month_queries_have_both_calendar_bounds(self):
        for query_id in ("last_month_activity", "last_month_payment"):
            with self.subTest(query=query_id):
                sql = get_query(query_id).sql_path.read_text(encoding="utf-8")
                self.assertIn("date_trunc('month', CURRENT_DATE) - INTERVAL '1 month'", sql)
                self.assertIn("< date_trunc('month', CURRENT_DATE)", sql)

    def test_term_query_rejects_non_numeric_or_missing_input(self):
        loan = get_query("loan_all_enrollment")
        with self.assertRaises(ValueError):
            loan.render_sql("202680'; DELETE FROM tbraccd; --")
        with self.assertRaises(ValueError):
            loan.render_sql()
        ship = get_query("ship_should_have_health")
        with self.assertRaises(ValueError):
            ship.render_sql("202655")
        self.assertIn("'202680'", ship.render_sql("202680"))


class InsightsConnectionServiceTests(unittest.TestCase):
    def setUp(self):
        self.profile_patch = patch("app.gui.services.insights.load_department_profiles", return_value=profiles())
        self.profile_patch.start()
        self.addCleanup(self.profile_patch.stop)

    def run_action(self, action, mode=WorkflowMode.TEST):
        return run_insights_connection(WorkflowContext("insights_connection", {"action": action}, mode))

    def test_export_logs_catalog_title_and_prepared_body_size_for_both_outcomes(self):
        query = get_query("last_month_activity")
        prepared_sizes = []

        def respond(request, **kwargs):
            prepared_sizes.append(len(request.body))
            response = requests.Response()
            response.request = request
            if len(prepared_sizes) == 1:
                response.status_code = 200
                response._content = json.dumps({"status": "completed", "data": {
                    "rows": [["private-row", 1, 1]],
                    "cols": [{"name": name} for name in ("value", ROW_NUMBER, ROW_COUNT)],
                }}).encode()
            else:
                response.status_code = 403
                response.headers["Content-Type"] = "text/plain"
                response._content = b"Forbidden"
            return response

        with tempfile.TemporaryDirectory() as directory, requests.Session() as transport:
            client = InsightsClient("https://test.example.edu", 2, api_key="private-key", http_session=transport)
            with (
                patch.object(transport, "send", side_effect=respond),
                patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached")),
                self.assertLogs("highered_automation.insights", "INFO") as log,
            ):
                for expected, filename in ((True, "first.xlsx"), (False, "second.xlsx")):
                    context = WorkflowContext("insights_query_export", {
                        "action": "query_export", "query_id": query.query_id,
                        "output_path": str(Path(directory) / filename),
                    }, WorkflowMode.TEST)
                    self.assertEqual(run_insights_connection(context).success, expected)

        succeeded, failed = log.output
        self.assertIn("Insights query succeeded", succeeded)
        self.assertIn("Insights request failed", failed)
        for line, size in zip(log.output, prepared_sizes, strict=True):
            self.assertIn(f"report={query.title!r}, request_bytes={size}", line)
            self.assertNotIn("private-", line)

    def test_wf_all_date_export_uses_defaults_or_replacement_codes_and_removes_count(self):
        for codes, expected in ((None, "IN ('WOFF', 'BDRC')"), (' hlth, HLTH ', "IN ('HLTH')")):
            with self.subTest(codes=codes), tempfile.TemporaryDirectory() as directory:
                client = MagicMock()
                client.__enter__.return_value = client
                client.run_sql.return_value = pd.DataFrame({
                    "'Amount'": [-10, 0], "'Feed Date'": ['1900-01-01', None],
                    'Report Row Count': [2, 2],
                })
                output = Path(directory) / 'wf.xlsx'
                params = {'action': 'query_export', 'query_id': 'wf_mines_balance_transactions',
                          'output_path': str(output)}
                if codes is not None:
                    params['detail_codes'] = codes
                with patch('app.gui.services.insights.load_access_configuration') as policy, patch(
                    'app.gui.services.insights.build_authenticated_client', return_value=(client, 'cached'),
                ):
                    policy.return_value.is_administrator.return_value = True
                    result = run_insights_connection(WorkflowContext('insights_query_export', params, WorkflowMode.TEST))
                self.assertTrue(result.success, result.message)
                sql = client.run_sql.call_args.args[0]
                self.assertIn(expected, sql)
                self.assertNotIn('CAST(', sql)
                self.assertNotIn('{{', sql)
                client.run_sql_file.assert_not_called()
                with closing(load_workbook(output)) as book:
                    self.assertEqual(book.active.max_column, 2)
                    self.assertEqual(book.active['A2'].value, -10)
                    self.assertEqual(book.active['B2'].value, datetime(1900, 1, 1))
                    self.assertIsNone(book.active['B3'].value)

    def test_wf_missing_invalid_capped_and_empty_results_use_existing_completeness_control(self):
        for frame, success in (
            (pd.DataFrame({"'Amount'": [1], 'Report Row Count': [2]}), False),
            (pd.DataFrame({"'Amount'": [1]}), False),
            (pd.DataFrame({"'Amount'": [1], 'Report Row Count': [True]}), False),
            (pd.DataFrame(columns=["'Amount'", 'Report Row Count']), True),
        ):
            with self.subTest(success=success, columns=list(frame.columns)), tempfile.TemporaryDirectory() as directory:
                client = MagicMock()
                client.__enter__.return_value = client
                client.run_sql.return_value = frame
                output = Path(directory) / 'wf.xlsx'
                with patch('app.gui.services.insights.load_access_configuration') as policy, patch(
                    'app.gui.services.insights.build_authenticated_client', return_value=(client, 'cached'),
                ):
                    policy.return_value.is_administrator.return_value = True
                    result = run_insights_connection(WorkflowContext('insights_query_export', {
                        'action': 'query_export', 'query_id': 'wf_mines_balance_transactions',
                        'output_path': str(output),
                    }, WorkflowMode.TEST))
                self.assertEqual(result.success, success, result.message)
                self.assertEqual(output.exists(), success)

    def test_wf_invalid_codes_dates_or_non_admin_stop_before_authentication(self):
        for overrides, admin in (({'detail_codes': ''}, True),
                                 ({'detail_codes': "WOFF'); DELETE FROM x; --"}, True),
                                 ({'start_date': '1900-01-01'}, True), ({}, False)):
            with self.subTest(overrides=overrides, admin=admin), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / 'wf.xlsx'
                with patch('app.gui.services.insights.load_access_configuration') as policy, patch(
                    'app.gui.services.insights.build_authenticated_client',
                ) as build:
                    policy.return_value.is_administrator.return_value = admin
                    result = run_insights_connection(WorkflowContext('insights_query_export', {
                        'action': 'query_export', 'query_id': 'wf_mines_balance_transactions',
                        'output_path': str(output), **overrides,
                    }, WorkflowMode.TEST))
                self.assertFalse(result.success)
                build.assert_not_called()
                self.assertFalse(output.exists())

    def test_activity_export_uses_existing_auth_and_preserves_plain_workbook(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.return_value = pd.DataFrame({
            "'Amount'": [-10.50], "'Feed Date'": ["2026-01-31T23:59:59Z"],
            "Transaction User": ["SYNTHETIC_USER"], "__activity_row_count": [1],
        })
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached session")) as build:
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export", {"action": "query_export", "query_id": "banner_activity",
                    "start_date": "2026-01-01", "end_date": "2026-01-31", "detail_codes": "TPDT, HLTH",
                    "output_path": str(output)}, WorkflowMode.TEST,
                ))
            self.assertTrue(result.success, result.message)
            book = load_workbook(output)
            self.assertEqual(book.active["B2"].value, datetime(2026, 1, 31, 23, 59, 59))
            self.assertEqual(book.active["A2"].value, -10.50)
            self.assertEqual(book.active.max_column, 3)
            self.assertFalse(book.active.tables)
            book.close()
        self.assertEqual(build.call_args.args[0].environment, "TEST")
        self.assertTrue(build.call_args.kwargs["use_saved_mines_login"])
        self.assertIn("IN ('TPDT', 'HLTH')", client.run_sql.call_args.args[0])
        client.run_sql_file.assert_not_called()

    def test_invalid_activity_inputs_never_authenticate_or_save(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with patch("app.gui.services.insights.build_authenticated_client") as build:
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export", {"action": "query_export", "query_id": "banner_activity",
                    "start_date": "2026-02-01", "end_date": "2026-01-31", "detail_codes": "TPDT",
                    "output_path": str(output)}, WorkflowMode.TEST,
                ))
            self.assertFalse(result.success)
            self.assertIn("on or after", result.message)
            self.assertFalse(output.exists())
            build.assert_not_called()

    def test_capped_activity_never_saves_partial_workbook(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.return_value = pd.DataFrame({"'Amount'": [10], "__activity_row_count": [2]})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached session")):
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export", {"action": "query_export", "query_id": "banner_activity",
                    "start_date": "2026-01-01", "end_date": "2026-01-01", "detail_codes": "TPDT",
                    "output_path": str(output)}, WorkflowMode.TEST,
                ))
            self.assertFalse(result.success)
            self.assertIn("completeness guards", result.message)
            self.assertFalse(output.exists())

    def test_unconfigured_prod_never_authenticates(self):
        with patch("app.gui.services.insights.build_authenticated_client") as build:
            result = self.run_action("connect", WorkflowMode.PRODUCTION)
        self.assertFalse(result.success)
        build.assert_not_called()

    def test_check_without_session_never_opens_browser(self):
        with patch("app.gui.services.insights.DailyInsightsSessionCache") as cache:
            cache.return_value.load.return_value = None
            with patch("app.gui.services.insights.build_authenticated_client") as build:
                result = self.run_action("check")
        self.assertFalse(result.success)
        self.assertIn("Sign-in", result.message)
        build.assert_not_called()

    def test_connect_reuses_builder_and_only_runs_smoke_sql(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.get_current_user.return_value = SimpleNamespace(id=123)
        client.run_sql_file.return_value = pd.DataFrame([[1]])
        with patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached session")) as build:
            result = self.run_action("connect")
        self.assertTrue(result.success)
        self.assertEqual(build.call_args.args[0].environment, "TEST")
        self.assertEqual(build.call_args.kwargs["browser"], "chrome")
        self.assertFalse(build.call_args.kwargs["force_login"])
        self.assertEqual(build.call_args.kwargs["experience_url"], "https://experience.example.edu/test")
        self.assertTrue(build.call_args.kwargs["use_saved_mines_login"])
        self.assertEqual(client.run_sql_file.call_args.args[0].name, "connection_check.sql")
        client.__exit__.assert_called_once()

    def test_logout_only_clears_selected_session(self):
        with patch("app.gui.services.insights.clear_cached_session", return_value=True) as clear:
            result = self.run_action("logout")
        self.assertTrue(result.success)
        self.assertEqual(clear.call_args.args[0].environment, "TEST")

    def test_prod_uses_only_its_own_department_settings(self):
        configured = profiles()
        configured["PROD"] = production_profile()
        client = MagicMock()
        client.__enter__.return_value = client
        client.get_current_user.return_value = SimpleNamespace(id=456)
        client.run_sql_file.return_value = pd.DataFrame([[1]])
        with (
            patch("app.gui.services.insights.load_department_profiles", return_value=configured),
            patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached session")) as build,
        ):
            result = self.run_action("connect", WorkflowMode.PRODUCTION)
        self.assertTrue(result.success)
        selected = build.call_args.args[0]
        self.assertEqual(selected.environment, "PROD")
        self.assertEqual(selected.base_url, "https://prod.example.edu")
        self.assertEqual(selected.database_id, 7)
        self.assertEqual(build.call_args.kwargs["experience_url"], "https://experience.example.edu/prod")
        self.assertIn("PROD verified", result.message)

    def test_unexpected_error_never_reaches_general_logger(self):
        with patch("app.gui.services.insights.build_authenticated_client", side_effect=RuntimeError("synthetic-secret")):
            result = self.run_action("connect")
        self.assertFalse(result.success)
        self.assertNotIn("synthetic-secret", result.message)

    def test_query_export_uses_selected_sql_and_test_destination(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.return_value = numbered_page(pd.DataFrame(
            [
                ["TEST-1", 12.50, "2026-09-01T00:00:00Z"],
                ["TEST-2", 15.00, "2026-09-02T13:45:30Z"],
            ],
            columns=["CWID", "Amount", "Feed Date"],
        ))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with patch(
                "app.gui.services.insights.build_authenticated_client",
                return_value=(client, "cached session"),
            ) as build:
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": "last_month_payment", "output_path": str(output)},
                    WorkflowMode.TEST,
                ))
            self.assertTrue(result.success, result.message)
            self.assertEqual(result.output_path, output)
            workbook = pd.read_excel(output)
            self.assertEqual(workbook.loc[0, "CWID"], "TEST-1")
            self.assertEqual(workbook.loc[0, "Amount"], 12.50)
            with closing(load_workbook(output, read_only=True)) as exported:
                sheet = exported.active
                self.assertEqual(sheet["C2"].value, datetime(2026, 9, 1))
                self.assertEqual(sheet["C3"].value, datetime(2026, 9, 2, 13, 45, 30))
                self.assertEqual(sheet["C2"].data_type, "d")
                self.assertEqual(sheet["C2"].number_format.lower(), "yyyy-mm-dd hh:mm:ss")
        self.assertEqual(build.call_args.args[0].environment, "TEST")
        self.assertIn(get_query("last_month_payment").render_sql().strip().removesuffix(";"),
                      client.run_sql.call_args.args[0])

    def test_current_month_workbook_matches_direct_sql_under_2000_row_api_cap(self):
        with closing(sqlite3.connect(":memory:")) as db, tempfile.TemporaryDirectory() as directory:
            db.create_function("date_trunc", 2, lambda unit, today: "2099-01-01")
            db.executescript("""
                CREATE TABLE spriden (spriden_pidm, spriden_id, spriden_first_name,
                                      spriden_last_name, spriden_change_ind);
                INSERT INTO spriden VALUES (1, 'TEST-1', 'Test', 'Student', NULL);
                CREATE TABLE tbbdetc (tbbdetc_detail_code, tbbdetc_desc, tbbdetc_dcat_code,
                                      tbbdetc_type_ind, tbbdetc_priority);
                INSERT INTO tbbdetc VALUES ('CASH', 'Cash', 'PAY', 'P', 1);
                CREATE TABLE tbraccd (tbraccd_pidm, tbraccd_term_code, tbraccd_detail_code,
                    tbraccd_amount, tbraccd_balance, tbraccd_feed_date, tbraccd_tran_number);
            """)
            client = MagicMock()

            def capped_sql(sql):
                # SQLite lacks PostgreSQL whole-record ordering. Transaction
                # numbers are unique in this fixture, so no ties need breaking.
                sql = sql.replace(', report_source) AS "__Report Row Number"', ') AS "__Report Row Number"')
                return pd.read_sql_query(sql, db).iloc[:2000].copy()

            client.run_sql.side_effect = capped_sql
            client.run_sql_file.side_effect = lambda path: capped_sql(path.read_text(encoding="utf-8"))
            for start, total in ((1, 2000), (2001, 3535)):
                db.executemany("INSERT INTO tbraccd VALUES (1, '209980', 'CASH', ?, 0, '2099-01-10', ?)",
                               ((number / 100, number) for number in range(start, total + 1)))
                expected = pd.read_sql_query(get_query("current_month_activity").render_sql(), db)
                expected["Feed Date"] = pd.to_datetime(expected["Feed Date"])
                output = Path(directory) / f"activity-{total}.xlsx"
                with self.subTest(total=total), patch(
                    "app.gui.services.insights.build_authenticated_client", return_value=(client, "cached"),
                ):
                    result = run_insights_connection(WorkflowContext("insights_query_export", {
                        "action": "query_export", "query_id": "current_month_activity", "output_path": output,
                    }, WorkflowMode.TEST))
                    self.assertTrue(result.success, result.message)
                    self.assertIn(f"exported {total:,} rows", result.message)
                    actual = pd.read_excel(output, dtype={"Term": str})
                    pd.testing.assert_frame_equal(actual, expected, check_dtype=False)

    def test_counted_report_restarts_with_pages_and_checks_original_count(self):
        count = "__loan_row_count"
        rows = pd.DataFrame({"ID": ["TEST-1", "TEST-2", "TEST-3"]})
        first = rows.iloc[:2].assign(**{count: 3})
        first.attrs["rows_truncated"] = True
        for total in (3, 2):
            with self.subTest(total=total), tempfile.TemporaryDirectory() as directory:
                client = MagicMock()
                client.run_sql.side_effect = [
                    first, numbered_page(rows.iloc[:2], 1, total, count),
                    numbered_page(rows.iloc[2:], 3, total, count),
                ]
                output = Path(directory) / "loans.xlsx"
                with patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached")):
                    result = run_insights_connection(WorkflowContext("insights_query_export", {
                        "action": "query_export", "query_id": "loan_all_enrollment",
                        "term_code": "209980", "output_path": output,
                    }, WorkflowMode.TEST))
                self.assertEqual(result.success, total == 3, result.message)
                self.assertEqual(output.exists(), total == 3)
                if result.success:
                    pd.testing.assert_frame_equal(pd.read_excel(output), rows)
                else:
                    self.assertIn("changed during extraction", result.message)

    def test_final_page_marked_truncated_never_creates_a_workbook(self):
        client = MagicMock()
        page = numbered_page(pd.DataFrame({"Amount": [1]}))
        page.attrs["rows_truncated"] = True
        client.run_sql.return_value = page
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.gui.services.insights.build_authenticated_client", return_value=(client, "cached"),
        ):
            output = Path(directory) / "activity.xlsx"
            result = run_insights_connection(WorkflowContext("insights_query_export", {
                "action": "query_export", "query_id": "current_month_activity", "output_path": output,
            }, WorkflowMode.TEST))
            self.assertFalse(result.success)
            self.assertIn("truncated", result.message)
            self.assertFalse(output.exists())

    def test_query_export_does_not_replace_existing_workbook(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            output.write_bytes(b"existing")
            with patch("app.gui.services.insights.build_authenticated_client") as build:
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": "current_month_activity", "output_path": str(output)},
                    WorkflowMode.TEST,
                ))
            self.assertFalse(result.success)
            self.assertEqual(output.read_bytes(), b"existing")
            build.assert_not_called()

    def test_query_export_uses_selected_prod_profile(self):
        configured = profiles()
        configured["PROD"] = production_profile()
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.return_value = numbered_page(pd.DataFrame(columns=["CWID", "Amount"]))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with (
                patch("app.gui.services.insights.load_department_profiles", return_value=configured),
                patch("app.gui.services.insights.build_authenticated_client", return_value=(client, "cached session")) as build,
            ):
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": "sponsored_student_summary", "output_path": str(output)},
                    WorkflowMode.PRODUCTION,
                ))
            self.assertTrue(result.success, result.message)
            self.assertTrue(output.exists())
        self.assertEqual(build.call_args.args[0].base_url, "https://prod.example.edu")
        self.assertIn(get_query("sponsored_student_summary").render_sql().strip().removesuffix(";"),
                      client.run_sql.call_args.args[0])

    def test_delinquency_report_exports_balances_contacts_and_pp_indicator(self):
        query = get_query("deliquent_student_accounts")
        self.assertIsNone(query.term_variable)
        client = MagicMock()
        client.__enter__.return_value = client
        columns = ["CWID", "First Name", "Last Name", "Amt", "Past Due Amt",
                   "Preferred Email", "Preferred Phone", "Hold"]
        client.run_sql.return_value = numbered_page(pd.DataFrame([
            ["TEST-1", "Synthetic", "Student", 100, 50,
             "student@example.invalid", "(303) 5550101", "PP"],
            ["TEST-2", "Synthetic", "Student", 75, 0, None, None, None],
        ], columns=columns))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "delinquency.xlsx"
            with patch(
                "app.gui.services.insights.build_authenticated_client",
                return_value=(client, "cached session"),
            ):
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": query.query_id,
                     "output_path": str(output)},
                    WorkflowMode.TEST,
                ))
            self.assertTrue(result.success, result.message)
            workbook = pd.read_excel(output)
            self.assertEqual(list(workbook.columns), columns)
            self.assertEqual(workbook["CWID"].tolist(), ["TEST-1", "TEST-2"])
            self.assertEqual(workbook["Amt"].tolist(), [100, 75])
            self.assertEqual(workbook["Past Due Amt"].tolist(), [50, 0])
            self.assertEqual(workbook.loc[0, "Preferred Email"], "student@example.invalid")
            self.assertEqual(workbook.loc[0, "Preferred Phone"], "(303) 5550101")
            self.assertEqual(workbook.loc[0, "Hold"], "PP")
            self.assertTrue(pd.isna(workbook.loc[1, "Hold"]))
        self.assertIn(query.render_sql().strip().removesuffix(";"), client.run_sql.call_args.args[0])

    def test_unknown_query_is_rejected_before_authentication(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with patch("app.gui.services.insights.build_authenticated_client") as build:
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": "validate_refund_schema", "output_path": str(output)},
                    WorkflowMode.TEST,
                ))
        self.assertFalse(result.success)
        self.assertIn("Select an available", result.message)
        build.assert_not_called()

    def test_term_query_renders_validated_sql_before_execution(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.run_sql.return_value = pd.DataFrame(columns=["CWID", "__loan_row_count"])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "loans.xlsx"
            with patch(
                "app.gui.services.insights.build_authenticated_client",
                return_value=(client, "cached session"),
            ):
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": "loan_all_enrollment",
                     "term_code": "202655", "output_path": str(output)},
                    WorkflowMode.TEST,
                ))
            self.assertTrue(result.success, result.message)
        sql = client.run_sql.call_args.args[0]
        self.assertIn("CAST('202655' AS varchar(6))", sql)
        self.assertNotIn("{{target_term}}", sql)

    def test_late_fee_report_exports_complete_pages_from_selected_environment(self):
        for mode in (WorkflowMode.TEST, WorkflowMode.PRODUCTION):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                client = MagicMock()
                client.__enter__.return_value = client

                def page(numbers):
                    return pd.DataFrame({
                        "CWID": [f"TEST-{n}" for n in numbers],
                        "First Name": ["Synthetic"] * len(numbers),
                        "Current Term Net Balance": [100] * len(numbers),
                        "Population Key": [str(n) for n in numbers],
                        "Report Row Count": [3] * len(numbers),
                        "__Report Row Number": numbers,
                    })
                client.run_sql.side_effect = [page([1, 2]), page([3])]
                output = Path(directory) / "late_fees.xlsx"
                with patch("app.gui.services.insights.load_department_profiles", return_value={
                    "TEST": profiles()["TEST"], "PROD": production_profile(),
                }), patch(
                    "app.gui.services.insights.get_shared_gui_access_path",
                    return_value=Path(directory) / "access.json",
                ), patch(
                    "app.gui.services.insights.load_access_configuration"
                ) as policy, patch(
                    "app.gui.services.insights.build_authenticated_client", return_value=(client, "cached"),
                ) as build:
                    policy.return_value.is_administrator.return_value = True
                    result = run_insights_connection(WorkflowContext("insights_query_export", {
                        "action": "query_export", "query_id": "late_fee_student_review",
                        "term_code": "202680", "output_path": str(output),
                    }, mode))
                self.assertTrue(result.success, result.message)
                self.assertEqual(build.call_args.args[0].environment, mode.value)
                self.assertEqual(client.run_sql.call_count, 2)
                client.run_sql_file.assert_not_called()
                for call in client.run_sql.call_args_list:
                    self.assertNotIn("{{", call.args[0])
                    self.assertIn("CAST('202680' AS varchar(6))", call.args[0])
                book = pd.read_excel(output, dtype={"Population Key": str})
                self.assertEqual(book["CWID"].tolist(), ["TEST-1", "TEST-2", "TEST-3"])
                self.assertEqual(set(book["Environment"]), {mode.value})
                self.assertNotIn("Report Row Count", book.columns)
                self.assertNotIn("__Report Row Number", book.columns)

    def test_late_fee_report_requires_admin_valid_term_and_complete_results(self):
        cases = (
            (False, "202680", False), (True, "2026';--", False),
            (True, "202620", False), (True, "202680", True),
        )
        for administrator, term, incomplete in cases:
            with self.subTest(administrator=administrator, term=term), tempfile.TemporaryDirectory() as directory:
                client = MagicMock()
                client.__enter__.return_value = client
                client.run_sql.return_value = pd.DataFrame({"CWID": ["TEST-1"]})
                output = Path(directory) / "late_fees.xlsx"
                with patch(
                    "app.gui.services.insights.get_shared_gui_access_path",
                    return_value=Path(directory) / "access.json",
                ), patch(
                    "app.gui.services.insights.load_access_configuration"
                ) as policy, patch(
                    "app.gui.services.insights.build_authenticated_client", return_value=(client, "cached"),
                ) as build:
                    policy.return_value.is_administrator.return_value = administrator
                    result = run_insights_connection(WorkflowContext("insights_query_export", {
                        "action": "query_export", "query_id": "late_fee_student_review",
                        "term_code": term, "output_path": str(output),
                    }, WorkflowMode.TEST))
                self.assertFalse(result.success)
                self.assertFalse(output.exists())
                if not incomplete:
                    build.assert_not_called()

    def test_invalid_term_never_authenticates(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "loans.xlsx"
            with patch("app.gui.services.insights.build_authenticated_client") as build:
                result = run_insights_connection(WorkflowContext(
                    "insights_query_export",
                    {"action": "query_export", "query_id": "loan_all_enrollment",
                     "term_code": "not-a-term", "output_path": str(output)},
                    WorkflowMode.TEST,
                ))
        self.assertFalse(result.success)
        build.assert_not_called()


class ConnectionsPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.executor = MagicMock()
        self.executor.is_running = False
        self.results = queue.Queue()
        self.executor.run_async.return_value = self.results
        vault_patch = patch("app.gui.pages.connections.MyMinesCredentialStore")
        self.vault = vault_patch.start().return_value
        self.vault.load.return_value = None
        self.addCleanup(vault_patch.stop)
        settings_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.settings_path = Path(settings_dir) / "preferences.ini"
        self.page = self.make_page()

    def make_page(self):
        settings = QSettings(str(self.settings_path), QSettings.Format.IniFormat)
        with patch("app.gui.pages.connections.load_department_profiles", return_value=profiles()):
            page = ConnectionsPage(None, self.executor, lambda: True, settings=settings)
        self.addCleanup(page.deleteLater)
        return page

    def test_initial_test_and_unconfigured_prod(self):
        self.assertEqual(self.page.mode.currentData(), "TEST")
        self.assertTrue(self.page.actions["connect"].isEnabled())
        self.assertTrue(self.page.widgetResizable())
        self.assertEqual(len(self.page.widget().findChildren(QFrame, "card")), 3)
        self.executor.run_async.assert_not_called()
        self.page.mode.setCurrentIndex(1)
        self.assertTrue(all(not item.isEnabled() for item in self.page.actions.values()))

    def test_activity_controls_calendar_defaults_visibility_and_busy_state(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("banner_activity"))
        self.assertFalse(self.page.activity_inputs.isHidden())
        self.assertTrue(self.page.term.isHidden())
        self.assertTrue(self.page.start_date.calendarPopup())
        self.assertTrue(self.page.end_date.calendarPopup())
        self.assertEqual(self.page.detail_codes.text(), "")
        self.page._run("connect")
        self.assertFalse(self.page.activity_inputs.isEnabled())
        self.results.put(WorkflowResult(True, "TEST verified"))
        self.page._poll()
        self.assertTrue(self.page.activity_inputs.isEnabled())
        self.page.queries.setCurrentIndex(self.page.queries.findData("last_month_activity"))
        self.assertTrue(self.page.activity_inputs.isHidden())

    def test_activity_parameters_reach_background_task(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("banner_activity"))
        self.page.start_date.setDate(QDate(2024, 1, 1))
        self.page.end_date.setDate(QDate(2026, 12, 31))
        self.page.detail_codes.setText("hlth, TPDT, hlth")
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(QFileDialog, "getSaveFileName", return_value=(str(Path(directory) / "activity.xlsx"), "")):
                self.page._run("query_export")
        params = self.executor.run_async.call_args.args[1].parameters
        self.assertEqual(params["start_date"], "2024-01-01")
        self.assertEqual(params["end_date"], "2026-12-31")
        self.assertEqual(params["detail_codes"], "HLTH, TPDT")
        self.assertNotIn("term_code", params)

    def test_late_fee_picker_requires_term_and_dispatches_without_saved_insights_question(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("late_fee_student_review"))
        self.assertFalse(self.page.term.isHidden())
        self.assertTrue(self.page.activity_inputs.isHidden())
        self.page.term.clear()
        with patch.object(QMessageBox, "warning") as warning, patch.object(QFileDialog, "getSaveFileName") as save:
            self.page._run("query_export")
        warning.assert_called_once()
        save.assert_not_called()
        self.page.term.setText("202680")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            QFileDialog, "getSaveFileName", return_value=(str(Path(directory) / "late_fees.xlsx"), "")
        ):
            self.page._run("query_export")
        params = self.executor.run_async.call_args.args[1].parameters
        self.assertEqual(params["query_id"], "late_fee_student_review")
        self.assertEqual(params["term_code"], "202680")

    def test_sfra_cutoff_is_required_and_today_stays_fixed_for_reruns(self):
        self.assertTrue(self.page.sfra_inputs.isHidden())
        self.page.queries.setCurrentIndex(self.page.queries.findData("sfra_eligible_students"))
        self.assertFalse(self.page.sfra_inputs.isHidden())
        self.assertTrue(self.page.term.isHidden())
        self.assertTrue(self.page.activity_inputs.isHidden())
        self.page.sfra_terms.setText("209910, 209955")
        with patch.object(QMessageBox, "warning") as warning, patch.object(QFileDialog, "getSaveFileName") as save:
            self.page._run("query_export")
        warning.assert_called_once()
        save.assert_not_called()

        with (
            patch("app.gui.pages.connections.QDate", wraps=QDate) as clock,
            tempfile.TemporaryDirectory() as directory,
        ):
            clock.currentDate.return_value = QDate(2098, 11, 4)
            use_today = next(control for control in self.page.sfra_inputs.findChildren(QPushButton)
                             if control.text() == "Use today")
            use_today.click()
            for day in (4, 5):
                clock.currentDate.return_value = QDate(2098, 11, day)
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(Path(directory) / "sfra.xlsx"), "")):
                    self.page._run("query_export")
                params = self.executor.run_async.call_args.args[1].parameters
                self.assertEqual(params["query_id"], "sfra_eligible_students")
                self.assertEqual(params["term_code"], "209910, 209955")
                self.assertEqual(params["hold_cutoff"], "2098-11-04")
                self.assertFalse(self.page.sfra_inputs.isEnabled())
                self.results.put(WorkflowResult(True, "Exported"))
                self.page._poll()
        self.assertEqual(self.executor.run_async.call_count, 2)

    def test_gjrpsim_only_for_sfra_uses_selected_folder_and_same_cutoff(self):
        button = self.page.actions["gjrpsim"]
        self.assertTrue(button.isHidden())
        self.page.queries.setCurrentIndex(self.page.queries.findData("sfra_eligible_students"))
        self.assertFalse(button.isHidden())
        self.page.sfra_terms.setText("209910, 209955")
        self.page._save_sfra_cutoff(QDate(2098, 11, 4))
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(QFileDialog, "getExistingDirectory", side_effect=["", directory]),
            patch.object(QFileDialog, "getSaveFileName") as save,
        ):
            button.click()
            self.executor.run_async.assert_not_called()
            button.click()
            save.assert_not_called()
            self.assertFalse(button.isEnabled())
            context = self.executor.run_async.call_args.args[1]
            self.assertEqual(context.mode, WorkflowMode.TEST)
            self.assertEqual(context.parameters, {
                "action": "query_export", "query_id": "sfra_eligible_students",
                "term_code": "209910, 209955", "hold_cutoff": "2098-11-04",
                "gjrpsim_directory": str(Path(directory).resolve()),
            })
            self.results.put(WorkflowResult(True, "Exported"))
            self.page._poll()
            self.assertTrue(button.isEnabled())
        self.page.queries.setCurrentIndex(self.page.queries.findData("last_month_payment"))
        self.assertTrue(button.isHidden())

    def test_sfra_calendar_saves_only_confirmed_date_and_restores_it(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("sfra_eligible_students"))
        self.assertEqual(self.page.sfra_cutoff_button.text(), "Choose date…")
        options = QDialogButtonBox.StandardButton

        def choose(dialog):
            dialog.findChild(QCalendarWidget).setSelectedDate(QDate(2098, 11, 3))
            dialog.findChild(QDialogButtonBox).button(options.Ok).click()
            return dialog.result()

        with patch.object(QDialog, "exec", new=choose):
            self.page.sfra_cutoff_button.click()
        self.assertEqual(self.page.sfra_cutoff_button.text(), "2098-11-03")
        self.assertIn("sfra_hold_cutoff=2098-11-03", self.settings_path.read_text(encoding="utf-8"))
        self.executor.run_async.assert_not_called()

        self.page.close()
        reopened = self.make_page()
        reopened.queries.setCurrentIndex(reopened.queries.findData("sfra_eligible_students"))
        self.assertEqual(reopened.sfra_cutoff_button.text(), "2098-11-03")

        shown_dates = []

        def cancel(dialog):
            calendar = dialog.findChild(QCalendarWidget)
            shown_dates.append(calendar.selectedDate())
            calendar.setSelectedDate(QDate(2098, 11, 9))
            dialog.findChild(QDialogButtonBox).button(options.Cancel).click()
            return dialog.result()

        with patch.object(QDialog, "exec", new=cancel):
            reopened.sfra_cutoff_button.click()
        self.assertEqual(shown_dates, [QDate(2098, 11, 3)])
        self.assertEqual(reopened.sfra_cutoff_button.text(), "2098-11-03")
        self.assertIn("sfra_hold_cutoff=2098-11-03", self.settings_path.read_text(encoding="utf-8"))

    def test_nonpayment_picker_accepts_spring_but_rejects_summer(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("prior_term_nonpayment"))
        self.assertFalse(self.page.term.isHidden())
        self.page.term.setText("202655")
        with patch.object(QMessageBox, "warning") as warning, patch.object(QFileDialog, "getSaveFileName") as save:
            self.page._run("query_export")
        warning.assert_called_once()
        save.assert_not_called()
        self.page.term.setText("202710")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            QFileDialog, "getSaveFileName", return_value=(str(Path(directory) / "nonpayment.xlsx"), "")
        ):
            self.page._run("query_export")
        params = self.executor.run_async.call_args.args[1].parameters
        self.assertEqual(params["query_id"], "prior_term_nonpayment")
        self.assertEqual(params["term_code"], "202710")

    def test_wf_defaults_no_date_inputs_and_parameters_reach_background_task(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData('wf_mines_balance_transactions'))
        self.assertTrue(self.page.activity_inputs.isHidden())
        self.assertTrue(self.page.term.isHidden())
        self.assertFalse(self.page.all_date_inputs.isHidden())
        self.assertEqual(self.page.all_date_detail_codes.text(), 'WOFF, BDRC')
        self.page.all_date_detail_codes.setText(' bdrc, woff, BDRC ')
        with tempfile.TemporaryDirectory() as directory, patch.object(
            QFileDialog, 'getSaveFileName', return_value=(str(Path(directory) / 'wf.xlsx'), ''),
        ):
            self.page._run('query_export')
        params = self.executor.run_async.call_args.args[1].parameters
        self.assertEqual(params['detail_codes'], 'BDRC, WOFF')
        self.assertNotIn('start_date', params)
        self.assertNotIn('end_date', params)
        self.assertFalse(self.page.all_date_inputs.isEnabled())

    def test_wf_manual_codes_survive_switching_and_blank_codes_cannot_export(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData('wf_mines_balance_transactions'))
        self.page.all_date_detail_codes.setText('HLTH')
        self.page.queries.setCurrentIndex(self.page.queries.findData('banner_activity'))
        self.assertTrue(self.page.all_date_inputs.isHidden())
        self.assertEqual(self.page.detail_codes.text(), '')
        self.page.queries.setCurrentIndex(self.page.queries.findData('wf_mines_balance_transactions'))
        self.assertEqual(self.page.all_date_detail_codes.text(), 'HLTH')
        self.page.all_date_detail_codes.clear()
        with patch.object(QMessageBox, 'warning') as warning, patch.object(QFileDialog, 'getSaveFileName') as save:
            self.page._run('query_export')
        warning.assert_called_once()
        save.assert_not_called()
        self.executor.run_async.assert_not_called()

    def test_invalid_activity_selection_stops_before_file_picker(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("banner_activity"))
        self.page.detail_codes.clear()
        with patch.object(QMessageBox, "warning") as warning, patch.object(QFileDialog, "getSaveFileName") as save:
            self.page._run("query_export")
        warning.assert_called_once()
        save.assert_not_called()
        self.executor.run_async.assert_not_called()

    def test_untouched_activity_dates_refresh_before_export_after_month_boundary(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("banner_activity"))
        self.page.detail_codes.setText("HLTH")
        with patch("app.gui.pages.connections.QDate", wraps=QDate) as clock, \
             patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            for today in (QDate(2027, 1, 1), QDate(2028, 3, 1)):
                clock.currentDate.return_value = today
                self.page._run("query_export")
                self.assertEqual(self.page.start_date.date(), QDate(today.year(), today.month(), 1))
                self.assertEqual(self.page.end_date.date(), today)
        self.executor.run_async.assert_not_called()

    def test_explicit_activity_dates_survive_refresh_even_when_restored(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("banner_activity"))
        self.page.detail_codes.setText("HLTH")
        start = self.page.start_date.date()
        end = self.page.end_date.date()
        self.page.start_date.setDate(start.addDays(-1))
        self.page.start_date.setDate(start)
        self.page.end_date.setDate(end.addDays(-1))
        self.page.end_date.setDate(end)
        with patch("app.gui.pages.connections.QDate", wraps=QDate) as clock, \
             patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            clock.currentDate.return_value = QDate(2027, 1, 1)
            self.page._run("query_export")
        self.assertEqual(self.page.start_date.date(), start)
        self.assertEqual(self.page.end_date.date(), end)

    def test_saved_mines_login_can_be_removed_without_touching_insights_session(self):
        self.vault.load.return_value = SimpleNamespace(username="synthetic.user")
        self.page._refresh()
        self.assertIn("synthetic.user", self.page.credential_status.text())
        self.page._remove_mines_login()
        self.vault.delete.assert_called_once()
        self.executor.run_async.assert_not_called()

    def test_busy_state_and_environment_result_separation(self):
        self.page._run("connect")
        self.assertFalse(self.page.mode.isEnabled())
        context = self.executor.run_async.call_args.args[1]
        self.assertEqual(context.mode, WorkflowMode.TEST)
        self.results.put(WorkflowResult(True, "TEST verified"))
        self.page._poll()
        self.assertTrue(self.page.mode.isEnabled())
        self.assertIn("TEST verified", self.page.status_label.text())
        self.page.mode.setCurrentIndex(1)
        self.assertNotIn("TEST verified", self.page.status_label.text())

    def test_action_rechecks_authorization(self):
        self.page.authorize = lambda: False
        self.page._run("connect")
        self.executor.run_async.assert_not_called()

    def test_configured_prod_connects_without_confirmation(self):
        self.page.profiles["PROD"] = production_profile()
        self.page.mode.setCurrentIndex(1)
        with patch.object(QMessageBox, "question") as ask:
            self.page._run("connect")
        ask.assert_not_called()
        context = self.executor.run_async.call_args.args[1]
        self.assertEqual(context.mode, WorkflowMode.PRODUCTION)

    def test_prod_action_keeps_prod_context(self):
        self.page.profiles["PROD"] = production_profile()
        self.page.mode.setCurrentIndex(1)
        self.page._run("connect")
        context = self.executor.run_async.call_args.args[1]
        self.assertEqual(context.mode, WorkflowMode.PRODUCTION)
        self.results.put(WorkflowResult(True, "PROD verified"))
        self.page._poll()
        self.page.mode.setCurrentIndex(0)
        self.assertNotIn("PROD verified", self.page.status_label.text())

    def test_query_action_selects_report_and_output_before_starting(self):
        index = self.page.queries.findData("last_month_activity")
        self.page.queries.setCurrentIndex(index)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with patch.object(
                QFileDialog, "getSaveFileName", return_value=(str(output), "Excel workbooks (*.xlsx)")
            ):
                self.page._run("query_export")
            context = self.executor.run_async.call_args.args[1]
            self.assertEqual(context.mode, WorkflowMode.TEST)
            self.assertEqual(context.parameters["query_id"], "last_month_activity")
            self.assertEqual(context.parameters["output_path"], str(output.resolve()))
            self.results.put(WorkflowResult(True, "One row exported", output_path=output))
            self.page._poll()
            self.assertIn("One row exported", self.page.status_label.text())

    def test_prod_query_runs_without_confirmation(self):
        self.page.profiles["PROD"] = production_profile()
        self.page.mode.setCurrentIndex(1)
        self.page.detail_codes.setText("HLTH")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "activity.xlsx"
            with (
                patch.object(QMessageBox, "question") as ask,
                patch.object(QFileDialog, "getSaveFileName", return_value=(str(output), "Excel workbooks (*.xlsx)")),
            ):
                self.page._run("query_export")
            ask.assert_not_called()
            context = self.executor.run_async.call_args.args[1]
            self.assertEqual(context.mode, WorkflowMode.PRODUCTION)
            self.assertEqual(context.parameters["output_path"], str(output.resolve()))

    def test_term_query_requires_input_before_file_dialog(self):
        self.page.queries.setCurrentIndex(self.page.queries.findData("loan_all_enrollment"))
        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QFileDialog, "getSaveFileName") as save,
        ):
            self.page._run("query_export")
        warning.assert_called_once()
        save.assert_not_called()
        self.executor.run_async.assert_not_called()
