from __future__ import annotations

import tempfile
import unittest
from collections import Counter
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

from app.gui.models import WorkflowContext
from app.gui.workflow_registry import get_workflow
from data_processing.population_testing.annual import (
    BUCKETS, annual_population, annual_targets,
)
from data_processing.population_testing.config import (
    ADDITIONAL_ACCOUNTS, REQUIRED_COLUMNS, PopulationTestingConfig,
)
from data_processing.population_testing.pipeline import run_population_testing_pipeline
from data_processing.population_testing.sampling import plan_sample, select_testing_sample
from data_processing.population_testing.validate import validate_population_results
from data_processing.shared.cwid_upload import read_cwids


def enrollment(cwid, term=202680, level="Undergraduate", residency="R", program="BS"):
    row = dict.fromkeys(REQUIRED_COLUMNS, "")
    row.update({
        "CWID": cwid, "Term": term, "Primary Student Level Desc": level,
        "Student Residency": residency, "Primary Program": program,
        "Student Last Name": "Example", "Student First Name": "Synthetic",
    })
    return row


def counts_frame(counts):
    return pd.DataFrame({"BUCKET_ID": [
        code for code, count in zip(BUCKETS, counts) for _ in range(count)
    ]})


class AnnualRulesTests(unittest.TestCase):
    def test_latest_term_in_year_and_online_priority(self):
        fall = enrollment("00123", "202680", "Graduate", "L", "MS")
        source = pd.DataFrame([
            fall, enrollment("00123", 202610), enrollment("00123", "202655.0"),
            enrollment("00123", 202710), fall.copy(), enrollment("A", 202610, "Graduate", "N"),
            enrollment("B", 202655, "", "", "x-online"), enrollment("C", residency="n"),
            enrollment("D"), enrollment("", "Overall Count Distinct"),
        ])
        result = annual_population(source, 2026)
        self.assertEqual(result["CWID"].tolist(), ["00123", "A", "B", "C", "D"])
        self.assertEqual(result["BUCKET_NAME"].tolist(), [
            "Graduate Res", "Graduate Nonres", "Graduate Online", "Undergrad Nonres", "Undergrad Res",
        ])
        self.assertEqual(result.iloc[0]["Term"], "202680")
        self.assertEqual(result.iloc[0]["Student Residency"], "L")

    def test_invalid_data_fails_without_logging_student_details(self):
        for rows, reason in [
            ([enrollment("")], "CWID"), ([enrollment("ID", "bad")], "term"),
            ([enrollment("ID", 202580)], "No Spring"),
            ([enrollment("ID", level="Other")], "Graduate"),
            ([enrollment("ID", residency="Other")], "residency"),
            ([enrollment("ID"), enrollment("ID", residency="N")], "Conflicting"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason) as caught:
                annual_population(pd.DataFrame(rows), 2026)
            self.assertNotIn("Synthetic", str(caught.exception))

    def test_grad_share_includes_online_and_adjusts_for_supply(self):
        # 400 of 1,000 are graduates. Include all 100 online within the target of 200.
        df = counts_frame([100, 150, 150, 300, 300])
        self.assertEqual(list(annual_targets(df, 500).values()), [100, 50, 50, 150, 150])
        # Only ten nonresident undergraduates. Fill their shortfall with graduates.
        df = counts_frame([0, 250, 0, 10, 740])
        self.assertEqual(list(annual_targets(df, 500).values()), [0, 240, 0, 10, 250])
        with self.assertRaisesRegex(ValueError, "Available: 249 residents"):
            annual_targets(counts_frame([0, 0, 0, 500, 249]), 500)

    def test_reproducible_selection_and_validation_guard(self):
        df = counts_frame([5, 200, 200, 300, 300])
        df["IS_GRAD_ONLINE"] = df["BUCKET_ID"].eq("B000")
        config = PopulationTestingConfig(tax_year=2026, staff_names=("Tester",),
                                         sample_fraction=None, students_per_environment=125)
        plan = plan_sample(df, config)
        samples = [select_testing_sample(df, bucket_targets=plan.targets,
                                         random_seed=42) for _ in range(2)]
        pd.testing.assert_frame_equal(*samples)
        sample = samples[0]
        self.assertEqual(sample["SELECTED_FOR_TESTING"].sum(), 501)
        sample["__SOURCE_ROW__"] = sample.index
        sample["CWID"] = sample.index.astype(str)
        sample["Term"] = "202680"
        sample.loc[0, "SELECTED_FOR_TESTING"] = False
        with self.assertRaisesRegex(ValueError, "Graduate Online"):
            validate_population_results(sample, config=config, plan=plan)

    def test_staff_and_year_validation(self):
        for staff in [(), (ADDITIONAL_ACCOUNTS,), ("A", " a ")]:
            with self.assertRaisesRegex(ValueError, "staff member"):
                PopulationTestingConfig(staff_names=staff, tax_year=2026)
        with self.assertRaisesRegex(ValueError, "tax year"):
            PopulationTestingConfig(tax_year=26)
        config = PopulationTestingConfig(staff_names=(ADDITIONAL_ACCOUNTS, "A"), tax_year=2026)
        self.assertEqual(config.staff_names, ("A", ADDITIONAL_ACCOUNTS))


class AnnualWorkbookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "Tableau.xlsx"
        self.output = Path(temp.name) / "Testing.xlsx"

    def test_gui_to_reconciliation_reader_and_staff_sheets(self):
        rows = [enrollment(f"{i:06d}", residency="L" if i % 2 else "N") for i in range(800)]
        rows += [enrollment("X01", program="X-MS", level="Graduate", residency=""),
                 enrollment("X01", term=202610), enrollment("X02", term=202710)]
        pd.DataFrame(rows).to_excel(self.source, index=False)
        workflow = get_workflow("population_testing")
        self.assertEqual(workflow.category, "Testing")
        self.assertIn("1098-T", workflow.parameters[0].choices)
        self.assertFalse(workflow.supported_modes)
        context = WorkflowContext(workflow_id=workflow.workflow_id, parameters={
            "testing_type": "1098-T",
            "input_file": self.source, "output_file": self.output, "tax_year": 2026,
            "staff_names": ("One", "Two"), "students_per_environment": 125,
        })
        result = workflow.runner(context)
        self.assertTrue(result.success)
        self.assertEqual(result.output_path, self.output)
        ids = list(read_cwids(self.output).values())
        self.assertEqual(len(ids), 751)
        self.assertEqual(len(set(ids)), 751)
        self.assertIn("X01", ids)
        self.assertNotIn("X02", ids)
        self.assertTrue(all(len(cwid) == 6 for cwid in ids if cwid != "X01"))
        book = load_workbook(self.output)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames[:3], ["Testing Sample", "Summary", "Validation"])
        self.assertEqual(book.sheetnames[3:8], list(BUCKETS.values()))
        self.assertEqual(book["Graduate Res"].max_row, 1)
        for row in range(2, 7):
            for column in "DEFGHI":
                self.assertEqual(book["Summary"][f"{column}{row}"].data_type, "f")
        self.assertIn("$L$2:$L$752", book["Summary"]["E2"].value)
        sample = list(book["Testing Sample"].values)
        self.assertEqual(sample[0][9:], ("Assigned Staff", "Environment", "Bucket"))
        self.assertEqual(Counter(r[-1] for r in sample[1:]), {
            "Graduate Online": 1, "Undergrad Res": 375, "Undergrad Nonres": 375,
        })
        for i, name in enumerate(("One", "Two", ADDITIONAL_ACCOUNTS), 1):
            sheet = book[f"A{i:02d} {name}"]
            counts = Counter(row[9] for row in list(sheet.values)[1:])
            self.assertEqual(counts, {"TEST": 126 if i == 1 else 125, "PROD": 125})
        self.assertEqual({row[1] for row in list(book["Validation"].values)[1:]}, {"PASS"})
        with self.assertRaisesRegex(ValueError, "already exists"):
            workflow.runner(context)

    def test_both_workbooks_split_100_per_environment_including_backups(self):
        rows = [enrollment(f"{i:06d}", residency="R" if i % 2 else "N") for i in range(800)]
        pd.DataFrame(rows).assign(**{"Registered Credits": 12}).to_excel(self.source, index=False)
        workflow = get_workflow("population_testing")
        for choice in ("Fee Assessment", "1098-T"):
            with self.subTest(choice=choice):
                output = self.output.with_name(choice + ".xlsx")
                context = WorkflowContext(workflow.workflow_id, {
                    "testing_type": choice, "input_file": self.source, "output_file": output,
                    "staff_names": ("One", "Two"), "tax_year": 2026,
                    "sample_percent": 25, "students_per_environment": 100,
                })
                self.assertTrue(workflow.runner(context).success)
                book = load_workbook(output, read_only=True)
                self.addCleanup(book.close)
                sample = book["Testing Sample"].values
                header = next(sample)
                staff, env = header.index("Assigned Staff"), header.index("Environment")
                self.assertEqual(Counter((r[staff], r[env]) for r in sample), {
                    (name, mode): 100 for name in ("One", "Two", ADDITIONAL_ACCOUNTS)
                    for mode in ("TEST", "PROD")
                })
                details = {name: detail for name, _, detail in book["Validation"].values}
                self.assertIn("25%: 200", details["Sample size"])
                self.assertIn("Fixed count target: 600", details["Sample size"])

    def test_insufficient_residency_does_not_create_output(self):
        pd.DataFrame([enrollment("STAFF_TEST")]).to_excel(self.source, index=False)
        config = PopulationTestingConfig(input_file=self.source, output_file=self.output,
                                         tax_year=2026, staff_names=("One",),
                                         sample_fraction=None, students_per_environment=125)
        with self.assertRaisesRegex(ValueError, "250 residents"):
            run_population_testing_pipeline(config)
        self.assertFalse(self.output.exists())
