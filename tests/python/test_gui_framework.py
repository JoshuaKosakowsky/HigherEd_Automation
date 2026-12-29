from __future__ import annotations

import json
import logging
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.gui.models import (
    WorkflowContext,
    WorkflowDefinition,
    WorkflowMode,
    WorkflowResult,
)
from app.gui.main import build_review_login, resolve_access_config_path
from app.gui.services.execution import WorkflowExecutor, friendly_error_message
from app.gui.services.access import (
    AccessConfigurationConflictError,
    OwnerProtectionError,
    UserAccessProfile,
    create_owner_protection,
    create_shared_access_configuration,
    filter_workflows_for_view,
    get_current_login,
    load_access_configuration,
    save_access_configuration,
    upgrade_legacy_configuration,
)
from app.gui.services.drag_drop import dropped_local_paths
from PySide6.QtCore import QMimeData, QUrl
from app.gui.services.population_testing import run_population_testing
from app.gui.services.refunds import _refund_extract_cache, run_refund_review
from app.gui.services.textbook_brokers import (
    PROJECT_ROOT as TEXTBOOK_PROJECT_ROOT,
    WORKFLOW_SCRIPT,
    run_textbook_brokers,
)
from data_processing.refunds.extract import RefundExtractError, TruncatedRefundExtractError
from shared.cancellation import CancellationToken, WorkflowCancelled
from shared.insights.config import InsightsSettings
from data_processing.refunds.terms import RefundParameters
from app.gui import theme
from app.gui.workflow_registry import get_workflow, get_workflows
from shared.banner.term import get_banner_term
from shared.user_settings import (
    get_automation_user_first_name,
    get_user_settings_path,
)
from shared.mines_paths import ensure_hidden_directory, get_shared_gui_access_path, get_shared_detail_codes_path


class WorkflowRegistryTests(unittest.TestCase):
    def test_gui_startup_imports_skip_workflow_backends(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", "import sys; import app.gui.main; print(*sys.modules)"],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        deferred = {
            "numpy", "pandas", "openpyxl", "requests",
            "app.gui.pages.connections", "data_processing.refunds.extract",
            "data_processing.csmf_loans.balances",
        }
        self.assertEqual(deferred.intersection(result.stdout.split()), set())

    def test_registry_ids_are_unique_and_initial_workflows_are_registered(self) -> None:
        workflows = get_workflows()
        ids = [workflow.workflow_id for workflow in workflows]

        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(
            get_workflow("population_testing").name,
            "Student Testing Population",
        )
        self.assertNotIn("population_testing_1098t", ids)
        self.assertTrue(get_workflow("tax_1098t").administrator_only)
        self.assertEqual(get_workflow("refund_review").name, "Refund Review")
        self.assertEqual(get_workflow("textbook_brokers").name, "Textbook Brokers")

    def test_test_is_default_when_a_workflow_supports_both_modes(self) -> None:
        definition = WorkflowDefinition(
            workflow_id="mode_test",
            name="Mode Test",
            description="Test fixture",
            category="Testing",
            runner=lambda context: WorkflowResult(True, "done"),
            supported_modes=(WorkflowMode.PRODUCTION, WorkflowMode.TEST),
        )

        self.assertEqual(definition.default_mode, WorkflowMode.TEST)


class GuiBrandAndUserTests(unittest.TestCase):
    def test_theme_uses_official_mines_digital_colors(self) -> None:
        self.assertEqual(theme.DARK_BLUE, "#21314D")
        self.assertEqual(theme.BLASTER_BLUE, "#09396C")
        self.assertEqual(theme.LIGHT_BLUE, "#879EC3")
        self.assertEqual(theme.COLORADO_RED, "#CC4628")
        self.assertEqual(theme.PALE_BLUE, "#CFDCE9")
        self.assertEqual(theme.LIGHT_GRAY, "#AEB3B8")
        self.assertEqual(theme.DARK_GRAY, "#75757D")

    def test_user_settings_path_matches_powershell_setup_location(self) -> None:
        path = get_user_settings_path({"LOCALAPPDATA": "C:/Synthetic/AppData/Local"})

        self.assertEqual(
            path,
            Path("C:/Synthetic/AppData/Local") / "HigherEdAutomation"
            / "user-settings.json",
        )

    def test_first_name_reads_powershell_json_with_utf8_bom(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "user-settings.json"
            payload = {
                "SchemaVersion": 1,
                "DisplayName": "Jordan Example",
                "Initials": "JE",
            }
            settings_path.write_text(
                "\ufeff" + json.dumps(payload),
                encoding="utf-8",
            )

            self.assertEqual(
                get_automation_user_first_name(settings_path),
                "Jordan",
            )

    def test_first_name_defaults_when_settings_are_missing_or_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "missing.json"
            self.assertEqual(get_automation_user_first_name(settings_path), "User")

            settings_path.write_text("not valid json", encoding="utf-8")
            self.assertEqual(get_automation_user_first_name(settings_path), "User")


class WorkflowAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.config_path = Path(self.temporary_directory.name) / "gui_access.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "users": {
                        "M00000001": {
                            "displayName": "Admin Example",
                            "jobTitle": "Cashier",
                            "view": "administrator",
                        },
                        "ANALYST1": {
                            "displayName": "Analyst Example",
                            "jobTitle": "AR Analyst",
                            "view": "analyst",
                        },
                        "CASHIER1": {
                            "displayName": "Cashier Example",
                            "jobTitle": "Cashier",
                            "view": "cashier",
                        },
                    },
                    "views": {
                        "administrator": {"workflows": ["*"]},
                        "analyst": {"workflows": []},
                        "cashier": {"workflows": []},
                    },
                }
            ),
            encoding="utf-8",
        )

    def visible_ids(self, login: str) -> set[str]:
        configuration = load_access_configuration(self.config_path)
        profile = configuration.profile_for_login(login)
        return {
            workflow.workflow_id
            for workflow in filter_workflows_for_view(
                get_workflows(),
                configuration,
                profile.view if profile is not None else None,
            )
        }

    def test_administrator_sees_every_registered_workflow(self) -> None:
        self.assertEqual(
            self.visible_ids("m00000001"),
            {workflow.workflow_id for workflow in get_workflows()},
        )

    def test_staff_have_no_workflows_until_explicitly_assigned(self) -> None:
        self.assertEqual(self.visible_ids("ANALYST1"), set())
        self.assertEqual(self.visible_ids("CASHIER1"), set())

    def test_population_grants_collapse_to_one_assignable_workflow(self) -> None:
        payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        for grants in (["population_testing"], ["population_testing_1098t"],
                       ["population_testing", "population_testing_1098t"]):
            with self.subTest(grants=grants):
                payload["views"]["analyst"]["workflows"] = grants
                self.config_path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(self.visible_ids("ANALYST1"), {"population_testing"})
                self.assertEqual(self.visible_ids("CASHIER1"), set())

    def test_unassigned_user_sees_no_workflows(self) -> None:
        self.assertEqual(self.visible_ids("UNASSIGNED1"), set())

    def test_job_title_does_not_determine_view(self) -> None:
        configuration = load_access_configuration(self.config_path)
        profile = configuration.profile_for_login("M00000001")

        self.assertIsNotNone(profile)
        self.assertEqual(profile.job_title, "Cashier")
        self.assertEqual(profile.view, "administrator")

    def test_windows_login_prefers_username_environment_value(self) -> None:
        self.assertEqual(
            get_current_login({"USERNAME": "M00000001", "USER": "fallback"}),
            "M00000001",
        )

    def _create_shared_policy(self):
        legacy = load_access_configuration(self.config_path)
        shared_path = self.config_path.with_name("shared_access.json")
        upgraded = upgrade_legacy_configuration(legacy, owner_login="M00000001")
        return shared_path, create_shared_access_configuration(
            shared_path, upgraded, actor_login="M00000001"
        )

    def test_shared_policy_can_add_and_revoke_a_user(self) -> None:
        shared_path, configuration = self._create_shared_policy()
        users = dict(configuration.users)
        users["newuser"] = UserAccessProfile(
            "NEWUSER", "New User", "Accountant", "analyst"
        )

        saved = save_access_configuration(
            shared_path,
            replace(configuration, users=users),
            actor_login="M00000001",
        )
        self.assertEqual(saved.profile_for_login("newuser").display_name, "New User")
        self.assertTrue(shared_path.with_name(".shared_access.backup.json").exists())

        users = dict(saved.users)
        users["newuser"] = replace(users["newuser"], active=False)
        revoked = save_access_configuration(
            shared_path, replace(saved, users=users), actor_login="M00000001"
        )
        self.assertIsNone(revoked.profile_for_login("NEWUSER"))
        self.assertIsNotNone(revoked.raw_profile_for_login("NEWUSER"))

    def test_stale_administrator_update_is_rejected(self) -> None:
        shared_path, original = self._create_shared_policy()
        first_users = dict(original.users)
        first_users["new1"] = UserAccessProfile("NEW1", "One", "Title", "analyst")
        save_access_configuration(
            shared_path, replace(original, users=first_users), actor_login="M00000001"
        )
        stale_users = dict(original.users)
        stale_users["new2"] = UserAccessProfile("NEW2", "Two", "Title", "cashier")
        with self.assertRaises(AccessConfigurationConflictError):
            save_access_configuration(
                shared_path, replace(original, users=stale_users), actor_login="M00000001"
            )

    def test_owner_changes_require_the_established_password(self) -> None:
        shared_path, original = self._create_shared_policy()
        protection = create_owner_protection("synthetic-owner-password")
        protected = save_access_configuration(
            shared_path,
            replace(original, owner_protection=protection),
            actor_login="M00000001",
        )
        owner_key = protected.owner_login.casefold()
        users = dict(protected.users)
        users[owner_key] = replace(users[owner_key], job_title="Updated title")
        update = replace(protected, users=users)

        with self.assertRaises(OwnerProtectionError):
            save_access_configuration(
                shared_path, update, actor_login="M00000001", owner_password="wrong"
            )
        saved = save_access_configuration(
            shared_path,
            update,
            actor_login="M00000001",
            owner_password="synthetic-owner-password",
        )
        self.assertEqual(saved.raw_profile_for_login("M00000001").job_title, "Updated title")


class FileDropTests(unittest.TestCase):
    def test_drop_parser_preserves_spaces_and_ignores_remote_urls(self) -> None:
        mime = QMimeData()
        mime.setUrls([
            QUrl.fromLocalFile("/Input Files/finaid_one.csv"),
            QUrl.fromLocalFile("/Input Files/ia_two.csv"),
            QUrl("https://example.com/remote.csv"),
        ])
        self.assertEqual(dropped_local_paths(mime), (
            Path("/Input Files/finaid_one.csv"), Path("/Input Files/ia_two.csv"),
        ))


class MacReviewIdentityTests(unittest.TestCase):
    def test_non_windows_review_identity_uses_configured_login(self) -> None:
        login = build_review_login("M00000001", platform="darwin")

        self.assertEqual(login, "M00000001")

    def test_windows_staff_launch_cannot_override_identity(self) -> None:
        with self.assertRaisesRegex(ValueError, "not available on Windows"):
            build_review_login("M00000001", platform="win32")

    def test_windows_staff_launch_uses_shared_onedrive_policy(self) -> None:
        expected = Path("C:/Mines") / "shared.json"
        with patch("app.gui.main.get_shared_gui_access_path", return_value=expected):
            actual = resolve_access_config_path(None, None, platform="win32")
        self.assertEqual(actual, expected)

    def test_windows_staff_cannot_override_policy_path(self) -> None:
        with self.assertRaisesRegex(ValueError, "not available on Windows"):
            resolve_access_config_path(None, Path("local.json"), platform="win32")

    def test_mines_shared_policy_path_reuses_onedrive_environment(self) -> None:
        path = get_shared_gui_access_path({"OneDriveCommercial": "C:/Mines"})
        self.assertEqual(
            path,
            Path("C:/Mines") / "GRP-Bursar Office - General" / "Y-Brswork"
            / "Staff Folders" / ".highered_automation" / "gui_access.json",
        )

    def test_shared_banner_reference_is_beside_permissions(self) -> None:
        environment = {"OneDriveCommercial": "C:/Mines"}
        self.assertEqual(get_shared_detail_codes_path(environment),
                         get_shared_gui_access_path(environment).with_name("detail_codes.json"))
        fallback = {"USERPROFILE": "C:/Users/Synthetic"}
        self.assertEqual(get_shared_detail_codes_path(fallback),
                         get_shared_gui_access_path(fallback).with_name("detail_codes.json"))

    def test_hidden_policy_directory_is_created_on_non_windows_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / ".highered_automation"
            ensure_hidden_directory(target, platform="darwin")
            self.assertTrue(target.is_dir())


class BannerTermTests(unittest.TestCase):
    def test_gui_current_term_uses_shared_institution_configuration(self) -> None:
        term = get_banner_term(date(2026, 9, 6))

        self.assertEqual(term.code, "202680")
        self.assertEqual(term.name, "Fall 2026")

class PopulationTestingAdapterTests(unittest.TestCase):
    def test_unknown_or_incomplete_type_cannot_run_fee_assessment(self) -> None:
        for choice in ("Other", "1098-T"):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                run_population_testing(WorkflowContext("population_testing", {
                    "testing_type": choice, "input_file": "input.xlsx", "output_file": "output.xlsx",
                    "staff_names": ("Tester",), "sample_percent": 25,
                }))

    def test_adapter_builds_existing_pipeline_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.xlsx"
            source.touch()
            output = root / "output.xlsx"
            context = WorkflowContext(
                workflow_id="population_testing",
                parameters={
                    "input_file": source,
                    "output_file": output,
                    "sample_percent": 30,
                    "staff_names": ("Analyst One", "Analyst Two"),
                },
            )

            with patch(
                "app.gui.services.population_testing.run_population_testing_pipeline",
                return_value=output,
            ) as pipeline:
                result = run_population_testing(context)

            config = pipeline.call_args.args[0]
            self.assertIs(pipeline.call_args.kwargs["progress_reporter"], context.progress)
            self.assertEqual(config.input_file, source)
            self.assertEqual(config.output_file, output)
            self.assertEqual(config.sample_fraction, 0.3)
            self.assertEqual(config.staff_names, ("Analyst One", "Analyst Two", "Additional Accounts"))
            self.assertEqual(result.output_path, output)

    def test_adapter_refuses_to_overwrite_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.xlsx"
            source.touch()
            context = WorkflowContext(
                workflow_id="population_testing",
                parameters={
                    "input_file": source,
                    "output_file": source,
                    "sample_percent": 25,
                    "staff_names": ("Analyst",),
                },
            )

            with self.assertRaisesRegex(ValueError, "different from the source"):
                run_population_testing(context)


class RefundReviewAdapterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cache_root = Path(temporary.name)
        cache_path = patch(
            "app.gui.services.refunds.QStandardPaths.writableLocation",
            return_value=str(self.cache_root),
        )
        cache_path.start()
        self.addCleanup(cache_path.stop)

    def test_adapter_builds_existing_manual_download_pipeline_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transaction_file = root / "refund_transactions.xlsx"
            context_file = root / "refund_context.xlsx"
            output_file = root / "refund_review.xlsx"
            transaction_file.touch()
            context_file.touch()
            context = WorkflowContext(
                workflow_id="refund_review",
                parameters={
                    "target_term": "202680",
                    "transaction_file": transaction_file,
                    "context_file": context_file,
                    "output_file": output_file,
                },
            )

            with (
                patch("app.gui.services.refunds.run_refund_download_pipeline",
                      return_value=(output_file, [object(), object()])) as pipeline,
                self.assertLogs("highered_automation.gui", level="INFO") as log,
            ):
                result = run_refund_review(context)

            arguments = pipeline.call_args.kwargs
            self.assertEqual(arguments["parameters"].target_term, "202680")
            self.assertEqual(arguments["parameters"].run_date, date.today())
            self.assertEqual(arguments["transaction_file"], transaction_file)
            self.assertEqual(arguments["context_file"], context_file)
            self.assertEqual(arguments["output_file"], output_file)
            self.assertEqual(result.output_path, output_file)
            self.assertIn("2 account(s)", result.message)
            self.assertIn("does not approve or issue refunds", result.message)
            self.assertIn("source=manual target_term=202680 accounts_with_refund_proposals=2",
                          log.records[-1].getMessage())

    def test_sql_uses_existing_batched_pipeline_and_cleans_extracts(self):
        context = WorkflowContext("refund_review", {
            "refund_source": "sql", "target_term": "202680",
            "output_file": Path(self._testMethodName + ".xlsx"),
        }, WorkflowMode.PRODUCTION)
        profile = MagicMock()
        profile.settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        client = MagicMock()
        client.get_current_user.return_value.id = 7
        with (
            patch("app.gui.services.refunds.load_access_configuration") as policy,
            patch("app.gui.services.refunds.get_shared_gui_access_path"),
            patch("app.gui.services.refunds.get_current_login", return_value="ADMIN"),
            patch("app.gui.services.refunds.load_department_profiles", return_value={"PROD": profile}),
            patch("app.gui.services.refunds.build_authenticated_client", return_value=(client, "cached")) as authenticate,
            patch("app.gui.services.refunds.run_refund_pipeline", return_value=(context.parameters["output_file"], [object()])) as pipeline,
            self.assertLogs("highered_automation.gui", level="INFO") as log,
        ):
            policy.return_value.is_administrator.return_value = True
            result = run_refund_review(context)
        arguments = pipeline.call_args.kwargs
        self.assertEqual(arguments["extract_settings"].batch_count, 20)
        self.assertEqual(arguments["extract_settings"].target_term, "202680")
        self.assertEqual(arguments["extract_settings"].run_date, arguments["parameters"].run_date)
        self.assertFalse(arguments["extract_settings"].extract_directory.exists())
        self.assertEqual(arguments["transaction_template_path"].name, "refund_transactions_extract.sql")
        self.assertEqual(arguments["context_template_path"].name, "refund_context_extract.sql")
        self.assertIs(arguments["client"], client)
        self.assertTrue(callable(arguments["progress"]))
        authenticate.assert_called_once_with(profile.settings, browser="chrome")
        client.__exit__.assert_called_once()
        self.assertTrue(result.success)
        self.assertIn("1 account(s)", result.message)
        self.assertIn("source=sql target_term=202680 accounts_with_refund_proposals=1",
                      log.records[-1].getMessage())

    def test_standalone_backup_bypasses_extracts_and_their_cache(self):
        output = self.cache_root / "standalone.xlsx"
        context = WorkflowContext("refund_review", {
            "refund_source": "standalone_sql", "target_term": "209980", "output_file": output,
        }, WorkflowMode.PRODUCTION)
        client = MagicMock()
        with (
            patch("app.gui.services.refunds.load_access_configuration") as policy,
            patch("app.gui.services.refunds.get_shared_gui_access_path"),
            patch("app.gui.services.refunds.get_current_login", return_value="ADMIN"),
            patch("app.gui.services.refunds.load_department_profiles", return_value={"PROD": MagicMock()}),
            patch("app.gui.services.refunds.build_authenticated_client", return_value=(client, "cached")),
            patch("app.gui.services.refunds._refund_extract_cache") as cache,
            patch("app.gui.services.refunds.run_refund_pipeline") as batched,
            patch("app.gui.services.refunds.run_standalone_refund_pipeline", return_value=(output, [])) as backup,
            self.assertLogs("highered_automation.gui", level="INFO") as log,
        ):
            policy.return_value.is_administrator.return_value = True
            result = run_refund_review(context)
        self.assertTrue(result.success)
        self.assertEqual(result.output_path, output)
        self.assertIn("standalone Refunds.sql", result.message)
        self.assertIn("0 account(s)", result.message)
        self.assertIn("source=standalone_sql target_term=209980 accounts_with_refund_proposals=0",
                      log.records[-1].getMessage())
        self.assertEqual(backup.call_args.kwargs["target_term"], "209980")
        self.assertIs(backup.call_args.kwargs["client"], client)
        batched.assert_not_called()
        cache.assert_not_called()
        client.__exit__.assert_called_once()

    def test_failed_sql_run_resumes_saved_batches_and_success_starts_next_run_fresh(self):
        context = WorkflowContext("refund_review", {
            "refund_source": "sql", "target_term": "202680",
            "output_file": self.cache_root / "review.xlsx",
        }, WorkflowMode.PRODUCTION)
        profile = MagicMock()
        profile.settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        client = MagicMock()
        client.get_current_user.return_value.id = 7
        runs = []

        def pipeline(**kwargs):
            settings = kwargs["extract_settings"]
            runs.append(settings)
            directory = settings.extract_directory
            if len(runs) == 1:
                self.assertFalse(settings.resume)
                directory.mkdir(parents=True)
                (directory / "extract_manifest.json").write_text("{}", encoding="utf-8")
                (directory / "transactions_000.csv").write_text("synthetic completed batch", encoding="utf-8")
                raise RefundExtractError("Synthetic interrupted run")
            if len(runs) == 2:
                self.assertTrue(settings.resume)
                self.assertEqual(directory, runs[0].extract_directory)
                self.assertTrue((directory / "transactions_000.csv").exists())
            else:
                self.assertFalse(settings.resume)
                self.assertFalse(directory.exists())
            return context.parameters["output_file"], []

        with (
            patch("app.gui.services.refunds.load_access_configuration") as policy,
            patch("app.gui.services.refunds.get_shared_gui_access_path"),
            patch("app.gui.services.refunds.get_current_login", return_value="ADMIN"),
            patch("app.gui.services.refunds.load_department_profiles", return_value={"PROD": profile}),
            patch("app.gui.services.refunds.build_authenticated_client", return_value=(client, "cached")),
            patch("app.gui.services.refunds.run_refund_pipeline", side_effect=pipeline),
        ):
            policy.return_value.is_administrator.return_value = True
            with self.assertRaisesRegex(RefundExtractError, "interrupted"):
                run_refund_review(context)
            self.assertTrue(runs[0].extract_directory.exists())
            run_refund_review(context)
            self.assertFalse(runs[0].extract_directory.exists())
            run_refund_review(context)

    def test_cache_isolates_connections_principals_terms_versions_and_dates(self):
        settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        parameters = RefundParameters(target_term="202680", run_date=date(2026, 11, 14))
        paths = []
        for connection, principal, run in (
            (settings, 7, parameters),
            (replace(settings, database_id=3), 7, parameters),
            (replace(settings, base_url="https://another.example.test"), 7, parameters),
            (settings, 8, parameters),
            (settings, 7, replace(parameters, target_term="202710")),
        ):
            with self.assertRaises(WorkflowCancelled):
                with _refund_extract_cache(connection, principal, run) as directory:
                    directory.mkdir(parents=True)
                    paths.append(directory)
                    raise WorkflowCancelled()
        with patch("app.gui.services.refunds.APP_VERSION", "new-version"):
            with _refund_extract_cache(settings, 7, parameters) as directory:
                paths.append(directory)
        self.assertEqual(len(set(paths)), len(paths))
        with _refund_extract_cache(settings, 7, replace(parameters, run_date=date(2026, 11, 15))) as directory:
            self.assertNotEqual(directory, paths[0])
            self.assertFalse(paths[0].exists())
            self.assertFalse(paths[4].exists())
            self.assertTrue(paths[3].exists())  # another principal's cache is untouched

    def test_cache_excludes_concurrent_runs_and_releases_lock_on_cancellation(self):
        settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        parameters = RefundParameters(target_term="202680", run_date=date.today())
        with self.assertRaises(WorkflowCancelled):
            with _refund_extract_cache(settings, 7, parameters) as directory:
                directory.mkdir(parents=True)
                with self.assertRaisesRegex(ValueError, "Another Refund Review"):
                    with _refund_extract_cache(settings, 7, parameters):
                        self.fail("A second run acquired the active cache")
                raise WorkflowCancelled()
        self.assertTrue(directory.exists())
        with _refund_extract_cache(settings, 7, parameters):
            pass
        self.assertFalse(directory.exists())

    def test_sql_or_policy_edits_do_not_reuse_interrupted_batches(self):
        settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        parameters = RefundParameters(target_term="202680", run_date=date.today())
        queries = self.cache_root / "queries"
        queries.mkdir()
        for name in ("refund_transactions_extract.sql", "refund_context_extract.sql",
                     "refund_scope.sql", "refund_non_allowable_detail_codes.sql",
                     "refund_student_addresses.sql"):
            (queries / name).write_text("SELECT 1;", encoding="utf-8")
        with patch("app.gui.services.refunds.QUERY_DIRECTORY", queries):
            with self.assertRaises(WorkflowCancelled):
                with _refund_extract_cache(settings, 7, parameters) as old:
                    old.mkdir(parents=True)
                    raise WorkflowCancelled()
            for name in ("refund_non_allowable_detail_codes.sql", "refund_scope.sql", "refund_student_addresses.sql"):
                with self.subTest(name=name):
                    (queries / name).write_text("SELECT 2;", encoding="utf-8")
                    with _refund_extract_cache(settings, 7, parameters) as new:
                        self.assertNotEqual(old, new)
                        self.assertFalse(new.exists())
                    (queries / name).write_text("SELECT 1;", encoding="utf-8")

    def test_cleanup_failure_invalidates_completed_cache(self):
        settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        parameters = RefundParameters(target_term="202680", run_date=date.today())
        with (
            patch("app.gui.services.refunds.shutil.rmtree", side_effect=PermissionError),
            self.assertLogs("highered_automation.gui", level="WARNING"),
        ):
            with _refund_extract_cache(settings, 7, parameters) as directory:
                directory.mkdir(parents=True)
                (directory / "extract_manifest.json").write_text("{}", encoding="utf-8")
                (directory / "transactions_000.csv").write_text("synthetic batch", encoding="utf-8")
        self.assertFalse((directory / "extract_manifest.json").exists())
        self.assertTrue((directory / "transactions_000.csv").exists())

    def test_missing_principal_cannot_share_a_recovery_cache(self):
        settings = InsightsSettings("PROD", "https://insights.example.test", 2)
        parameters = RefundParameters(target_term="202680", run_date=date.today())
        with self.assertRaisesRegex(ValueError, "signed-in user"):
            with _refund_extract_cache(settings, None, parameters):
                self.fail("Anonymous cache opened")
        self.assertEqual(list(self.cache_root.iterdir()), [])

    def test_sql_rejects_non_admin_test_mode_and_missing_prod_profile(self):
        context = WorkflowContext("refund_review", {
            "refund_source": "sql", "target_term": "202680",
            "output_file": Path(self._testMethodName + ".xlsx"),
        }, WorkflowMode.TEST)
        with (
            patch("app.gui.services.refunds.load_access_configuration") as policy,
            patch("app.gui.services.refunds.get_shared_gui_access_path"),
            patch("app.gui.services.refunds.get_current_login", return_value="STAFF"),
            patch("app.gui.services.refunds.load_department_profiles", return_value={"PROD": None}),
            patch("app.gui.services.refunds.build_authenticated_client") as authenticate,
        ):
            for source in ("sql", "standalone_sql"):
                with self.subTest(source=source):
                    selected = replace(context, parameters={**context.parameters, "refund_source": source})
                    policy.return_value.is_administrator.return_value = False
                    with self.assertRaisesRegex(ValueError, "Only an administrator"):
                        run_refund_review(selected)
                    policy.return_value.is_administrator.return_value = True
                    with self.assertRaisesRegex(ValueError, "requires the PROD"):
                        run_refund_review(selected)
                    with self.assertRaisesRegex(ValueError, "PROD is not configured"):
                        run_refund_review(replace(selected, mode=WorkflowMode.PRODUCTION))
            authenticate.assert_not_called()

    def test_adapter_refuses_to_overwrite_an_existing_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transaction_file = root / "refund_transactions.xlsx"
            context_file = root / "refund_context.xlsx"
            output_file = root / "refund_review.xlsx"
            transaction_file.touch()
            context_file.touch()
            output_file.touch()
            context = WorkflowContext(
                workflow_id="refund_review",
                parameters={
                    "target_term": "202680",
                    "transaction_file": transaction_file,
                    "context_file": context_file,
                    "output_file": output_file,
                },
            )

            with patch(
                "app.gui.services.refunds.run_refund_download_pipeline"
            ) as pipeline:
                with self.assertRaisesRegex(ValueError, "already exists"):
                    run_refund_review(context)

            pipeline.assert_not_called()


class TextbookBrokersAdapterTests(unittest.TestCase):
    def test_registry_uses_only_term_input_for_sftp_workflow(self) -> None:
        workflow = get_workflow("textbook_brokers")
        self.assertEqual([parameter.key for parameter in workflow.parameters], ["term_code"])
        self.assertIn("SFTP", workflow.description)

    def test_adapter_runs_existing_launcher_in_prepare_only_mode(self) -> None:
        output = Path("C:/Mines/BOOK/202680/output/TSPLOAD.csv")
        completed = subprocess.CompletedProcess(
            [], 0, f"download log\nHIGHERED_OUTPUT_PATH={output}\n", ""
        )
        context = WorkflowContext("textbook_brokers", {"term_code": "202680"})

        with (
            patch("app.gui.services.textbook_brokers.sys.platform", "win32"),
            patch(
                "app.gui.services.textbook_brokers.shutil.which",
                return_value="C:/Windows/powershell.exe",
            ),
            patch(
                "app.gui.services.textbook_brokers.subprocess.CREATE_NO_WINDOW",
                0x08000000,
                create=True,
            ),
            patch(
                "app.gui.services.textbook_brokers.run_process",
                return_value=completed,
            ) as run,
        ):
            result = run_textbook_brokers(context)

        self.assertTrue(result.success)
        self.assertEqual(result.output_path, output)
        self.assertEqual(
            run.call_args.args[0],
            [
                "C:/Windows/powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(WORKFLOW_SCRIPT),
                "-TermCode",
                "202680",
                "-PrepareOnly",
            ],
        )
        self.assertEqual(run.call_args.kwargs["cwd"], TEXTBOOK_PROJECT_ROOT)
        self.assertEqual(run.call_args.kwargs["timeout"], 300)
        self.assertIs(run.call_args.kwargs["progress_reporter"], context.progress)
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_adapter_failure_never_claims_files_were_archived(self) -> None:
        context = WorkflowContext("textbook_brokers", {"term_code": "202680"})
        with (
            patch("app.gui.services.textbook_brokers.sys.platform", "win32"),
            patch(
                "app.gui.services.textbook_brokers.shutil.which",
                return_value="C:/Windows/powershell.exe",
            ),
            patch(
                "app.gui.services.textbook_brokers.subprocess.CREATE_NO_WINDOW",
                0,
                create=True,
            ),
            patch(
                "app.gui.services.textbook_brokers.run_process",
                return_value=subprocess.CompletedProcess([], 1, "", "failed"),
            ),
        ):
            result = run_textbook_brokers(context)

        self.assertFalse(result.success)
        self.assertIn("Nothing was archived", result.message)

    def test_no_pending_remote_files_is_a_safe_successful_no_op(self) -> None:
        context = WorkflowContext("textbook_brokers", {"term_code": "202680"})
        with (
            patch("app.gui.services.textbook_brokers.sys.platform", "win32"),
            patch(
                "app.gui.services.textbook_brokers.shutil.which",
                return_value="C:/Windows/powershell.exe",
            ),
            patch(
                "app.gui.services.textbook_brokers.subprocess.CREATE_NO_WINDOW",
                0,
                create=True,
            ),
            patch(
                "app.gui.services.textbook_brokers.run_process",
                return_value=subprocess.CompletedProcess(
                    [], 0, "HIGHERED_NO_PENDING_FILES=1\n", ""
                ),
            ),
        ):
            result = run_textbook_brokers(context)

        self.assertTrue(result.success)
        self.assertIsNone(result.output_path)
        self.assertIn("No pending", result.message)
        self.assertIn("Nothing was downloaded", result.message)

    def test_archive_requires_explicit_true_confirmation(self) -> None:
        for confirmation in (None, False, "yes", 1):
            with self.subTest(confirmation=confirmation):
                context = WorkflowContext("textbook_brokers", {
                    "term_code": "202680", "step": "archive",
                    "banner_upload_confirmed": confirmation,
                })
                with patch("app.gui.services.textbook_brokers.run_process") as run:
                    with self.assertRaisesRegex(ValueError, "Confirm.*TSPLOAD"):
                        run_textbook_brokers(context)
                    run.assert_not_called()

    def test_archive_launcher_arguments_and_failures(self) -> None:
        context = WorkflowContext("textbook_brokers", {
            "term_code": "202680", "step": "archive", "banner_upload_confirmed": True,
        })
        output = Path("C:/Mines/BOOK/202680/uploaded/TSPLOAD_example.csv")
        outcomes = (
            (subprocess.CompletedProcess([], 0, f"HIGHERED_OUTPUT_PATH={output}\n", ""), True),
            (subprocess.CompletedProcess([], 1, "", "failed"), False),
            (subprocess.CompletedProcess([], 0, "", ""), False),
            (subprocess.TimeoutExpired("powershell.exe", 300), False),
        )
        for completed, success in outcomes:
            with (
                self.subTest(completed=completed),
                patch("app.gui.services.textbook_brokers.sys.platform", "win32"),
                patch("app.gui.services.textbook_brokers.shutil.which", return_value="powershell.exe"),
                patch("app.gui.services.textbook_brokers.subprocess.CREATE_NO_WINDOW", 0, create=True),
                patch("app.gui.services.textbook_brokers.run_process") as run,
            ):
                if isinstance(completed, Exception):
                    run.side_effect = completed
                else:
                    run.return_value = completed
                result = run_textbook_brokers(context)
                self.assertEqual(result.success, success)
                arguments = run.call_args.args[0]
                self.assertEqual(arguments[-4:], ["-TermCode", "202680", "-ArchiveOnly", "-BannerUploadConfirmed"])
                self.assertNotIn("-PrepareOnly", arguments)
                if success:
                    self.assertEqual(result.output_path, output)
                else:
                    self.assertIsNone(result.output_path)
                    self.assertNotIn("Nothing was archived", result.message)
                    self.assertIn("before retrying", result.message)

    def test_unknown_step_cannot_launch_process(self) -> None:
        with patch("app.gui.services.textbook_brokers.run_process") as run:
            with self.assertRaisesRegex(ValueError, "valid.*step"):
                run_textbook_brokers(WorkflowContext("textbook_brokers", {"step": "unknown"}))
            run.assert_not_called()


class WorkflowExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.log_path = Path(self.temporary_directory.name) / "gui.log"
        self.logger = logging.getLogger(f"gui-test-{id(self)}")
        self.logger.addHandler(logging.NullHandler())

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_worker_returns_success_result(self) -> None:
        definition = WorkflowDefinition(
            workflow_id="success",
            name="Success",
            description="Test fixture",
            category="Testing",
            runner=lambda context: WorkflowResult(True, "Completed"),
        )
        executor = WorkflowExecutor(self.logger, self.log_path)

        result = executor.run_async(
            definition,
            WorkflowContext("success", {}),
        ).get(timeout=2)

        self.assertTrue(result.success)
        self.assertEqual(result.log_path, self.log_path)
        self.assertFalse(executor.is_running)

    def test_cancel_waits_for_running_step_and_returns_cancelled_result(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def runner(context):
            entered.set()
            release.wait(timeout=2)
            context.cancellation.check()
            return WorkflowResult(True, "Completed")

        definition = WorkflowDefinition("refund_review", "Refund Review", "Synthetic", "Testing", runner, cancellable=True)
        executor = WorkflowExecutor(self.logger, self.log_path)
        self.assertFalse(executor.cancel())
        results = executor.run_async(definition, WorkflowContext("refund_review", {}))
        self.assertTrue(entered.wait(timeout=2))
        self.assertTrue(executor.cancel())
        self.assertTrue(executor.is_running)
        release.set()
        result = results.get(timeout=2)
        self.assertTrue(result.cancelled)
        self.assertFalse(result.success)
        self.assertIsNone(result.output_path)
        self.assertFalse(executor.is_running)
        self.assertFalse(executor.cancel())
        repeated = executor.run_async(
            replace(definition, runner=lambda context: context.cancellation.check() or WorkflowResult(True, "Completed")),
            WorkflowContext("refund_review", {}),
        ).get(timeout=2)
        self.assertTrue(repeated.success)

    def test_request_error_after_cancellation_is_reported_as_cancelled(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def runner(context):
            entered.set()
            release.wait(timeout=2)
            raise RuntimeError("Synthetic request timeout")

        executor = WorkflowExecutor(self.logger, self.log_path)
        definition = WorkflowDefinition("refund_review", "Refund Review", "Synthetic", "Testing", runner, cancellable=True)
        results = executor.run_async(definition, WorkflowContext("refund_review", {}))
        self.assertTrue(entered.wait(timeout=2))
        self.assertTrue(executor.cancel())
        release.set()
        result = results.get(timeout=2)
        self.assertTrue(result.cancelled)
        self.assertNotIn("timeout", result.message)

    def test_non_cancellable_workflow_keeps_existing_run_behavior(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def runner(context):
            self.assertIsNone(context.cancellation)
            entered.set()
            release.wait(timeout=2)
            return WorkflowResult(True, "Completed")

        executor = WorkflowExecutor(self.logger, self.log_path)
        definition = WorkflowDefinition("other", "Other", "Synthetic", "Testing", runner)
        results = executor.run_async(definition, WorkflowContext("other", {}))
        self.assertTrue(entered.wait(timeout=2))
        self.assertFalse(executor.cancel())
        release.set()
        self.assertTrue(results.get(timeout=2).success)

    def test_worker_hides_unexpected_exception_details(self) -> None:
        def fail(context: WorkflowContext) -> WorkflowResult:
            raise RuntimeError("internal-only detail")

        definition = WorkflowDefinition(
            workflow_id="failure",
            name="Failure",
            description="Test fixture",
            category="Testing",
            runner=fail,
        )
        executor = WorkflowExecutor(self.logger, self.log_path)

        result = executor.run_async(
            definition,
            WorkflowContext("failure", {}),
        ).get(timeout=2)

        self.assertFalse(result.success)
        self.assertNotIn("internal-only detail", result.message)
        self.assertIn("could not be completed", result.message)

    def test_refund_extraction_errors_are_actionable_without_cli_flags(self) -> None:
        for error in (
            RefundExtractError("The smallest partition is still truncated. No incomplete batch was saved."),
            TruncatedRefundExtractError("transactions", "batch 1", 37322, 2000),
        ):
            with self.subTest(error=type(error).__name__):
                message = friendly_error_message(error)
                self.assertEqual(message, str(error))
                self.assertIn("incomplete", message)
                self.assertNotIn("--batch-count", message)

    def test_permission_error_has_actionable_staff_message(self) -> None:
        message = friendly_error_message(PermissionError("technical path"))

        self.assertIn("Close it in Excel", message)
        self.assertNotIn("technical path", message)


class GuiPowerShellContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        project_root = Path(__file__).resolve().parents[2]
        cls.launcher = (project_root / "launcher" / "run_gui.ps1").read_text(
            encoding="utf-8"
        )
        cls.shortcut = (
            project_root / "powershell" / "gui" / "install_desktop_shortcut.ps1"
        ).read_text(encoding="utf-8")

    def test_launcher_uses_repository_windowed_python(self) -> None:
        self.assertIn('.venv\\Scripts\\pythonw.exe', self.launcher)
        self.assertIn('-m", "app.gui.main', self.launcher)
        self.assertIn("-WorkingDirectory $projectRoot", self.launcher)

    def test_shortcut_uses_windowed_python_and_runtime_launcher(self) -> None:
        self.assertIn("Mines Bursar Automation.lnk", self.shortcut)
        self.assertIn(".venv\\Scripts\\pythonw.exe", self.shortcut)
        self.assertIn("$shortcut.TargetPath = $windowedPython", self.shortcut)
        self.assertIn("-m app.gui.runtime_check --launch", self.shortcut)
        self.assertIn("$shortcut.TargetPath = $baseWindowedPython", self.shortcut)
        self.assertIn("-m app.gui.runtime_check --bootstrap", self.shortcut)
        self.assertIn("$shortcut.WorkingDirectory = $ProjectRoot", self.shortcut)

    def test_setup_verifies_qt_widgets_dependency(self) -> None:
        project_root = Path(__file__).resolve().parents[2]
        setup = (project_root / "setup.ps1").read_text(encoding="utf-8")
        requirements = (project_root / "requirements.txt").read_text(encoding="utf-8")

        self.assertIn("verify_qt_runtime(show_window=True)", setup)
        self.assertIn("PySide6-Essentials==6.10.2", requirements)
        self.assertNotIn("tkinterdnd2", requirements)

    def test_launcher_checks_qt_before_launch(self) -> None:
        runtime_call = self.launcher.index("-m app.gui.runtime_check")
        gui_launch = self.launcher.index("-m app.gui.main")

        self.assertLess(runtime_call, gui_launch)
        self.assertNotIn("Set-GuiTkRuntimeEnvironment", self.launcher)
        self.assertIn("gui-runtime-check.log", self.launcher)
        self.assertIn(".\\setup.ps1 -RepairGui", self.launcher)


if __name__ == "__main__":
    unittest.main()
