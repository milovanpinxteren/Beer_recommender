"""
Tests for `manage.py run_nightly` (recommendations/management/commands/
run_nightly.py), the command that replaced the old `&&`-chained dokku cron
line. The defining behavior under test: one step failing must NOT stop the
rest from running, every step's outcome must land in a NightlyRun row, and
the command must still exit non-zero so dokku cron can flag a bad night.

All six underlying management commands are mocked via `call_command` — this
suite never touches Shopify or the real learning-pipeline services.
"""

from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from recommendations.models import NightlyRun


STEP_NAMES = [
    "sync_shopify",
    "refresh_crowd_stats",
    "sync_order_lines",
    "refresh_similarity",
    "refresh_style_similarity",
    "train_like_model",
]


class RunNightlyTests(TestCase):
    @patch("recommendations.management.commands.run_nightly.call_command")
    def test_all_success(self, mock_call_command):
        call_command("run_nightly")

        run = NightlyRun.objects.latest("started_at")
        self.assertTrue(run.success)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(len(run.steps), 6)
        self.assertEqual([s["step"] for s in run.steps], STEP_NAMES)
        self.assertTrue(all(s["ok"] for s in run.steps))
        self.assertEqual(mock_call_command.call_count, 6)

    @patch("recommendations.management.commands.run_nightly.call_command")
    def test_first_step_fails_rest_still_run(self, mock_call_command):
        def side_effect(name, **kwargs):
            if name == "sync_shopify":
                raise RuntimeError("THROTTLED")
            return None

        mock_call_command.side_effect = side_effect

        with self.assertRaises(SystemExit):
            call_command("run_nightly")

        run = NightlyRun.objects.latest("started_at")
        self.assertFalse(run.success)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(len(run.steps), 6)
        self.assertEqual(mock_call_command.call_count, 6)

        by_name = {s["step"]: s for s in run.steps}
        self.assertFalse(by_name["sync_shopify"]["ok"])
        self.assertIn("THROTTLED", by_name["sync_shopify"]["detail"])
        for name in STEP_NAMES[1:]:
            self.assertTrue(by_name[name]["ok"])

    @patch("recommendations.management.commands.run_nightly.call_command")
    def test_middle_step_fails_does_not_abort_chain(self, mock_call_command):
        def side_effect(name, **kwargs):
            if name == "refresh_similarity":
                raise ValueError("stale data")
            return None

        mock_call_command.side_effect = side_effect

        with self.assertRaises(SystemExit):
            call_command("run_nightly")

        run = NightlyRun.objects.latest("started_at")
        self.assertFalse(run.success)
        self.assertEqual(mock_call_command.call_count, 6)
        by_name = {s["step"]: s for s in run.steps}
        self.assertFalse(by_name["refresh_similarity"]["ok"])
        self.assertTrue(by_name["refresh_style_similarity"]["ok"])
        self.assertTrue(by_name["train_like_model"]["ok"])

    @patch("recommendations.management.commands.run_nightly.call_command")
    def test_sync_order_lines_called_with_days_safety_bound(self, mock_call_command):
        call_command("run_nightly")

        kwargs_by_name = {c.args[0]: c.kwargs for c in mock_call_command.call_args_list}
        self.assertEqual(kwargs_by_name["sync_order_lines"], {"days": 3})

    @patch("recommendations.management.commands.run_nightly.call_command")
    def test_exit_code_nonzero_on_failure(self, mock_call_command):
        mock_call_command.side_effect = RuntimeError("boom")

        with self.assertRaises(SystemExit) as ctx:
            call_command("run_nightly")

        self.assertNotEqual(ctx.exception.code, 0)

    @patch("recommendations.management.commands.run_nightly.call_command")
    def test_exit_code_zero_on_full_success(self, mock_call_command):
        # No exception -> handle() returns normally, call_command doesn't raise.
        call_command("run_nightly")
        run = NightlyRun.objects.latest("started_at")
        self.assertTrue(run.success)
