"""Check inclusive SFRA expiration durations without connecting to Trailhead."""

from datetime import date, datetime
import unittest

from data_processing.sfra import sfra_expiration_days
from shared.workflow_errors import WorkflowUserError


class SfraExpirationTests(unittest.TestCase):
    def test_sop_example_includes_start_and_expiration(self):
        self.assertEqual(sfra_expiration_days(date(2026, 7, 13), date(2026, 10, 28)), 108)

    def test_single_day_and_calendar_boundaries(self):
        for start, end, expected in (
            (date(2099, 3, 1), date(2099, 3, 1), 1),
            (date(2099, 12, 31), date(2100, 1, 1), 2),
            (date(2096, 2, 28), date(2096, 3, 1), 3),
        ):
            with self.subTest(start=start, end=end):
                self.assertEqual(sfra_expiration_days(start, end), expected)

    def test_reversed_dates_are_rejected(self):
        with self.assertRaises(WorkflowUserError):
            sfra_expiration_days(date(2099, 1, 2), date(2099, 1, 1))

    def test_requires_calendar_dates_for_both_inputs(self):
        valid = date(2099, 1, 1)
        for invalid in (None, "2099-01-01", datetime(2099, 1, 1)):
            for start, end in ((valid, invalid), (invalid, valid)):
                with self.subTest(start=start, end=end), self.assertRaises(WorkflowUserError):
                    sfra_expiration_days(start, end)
