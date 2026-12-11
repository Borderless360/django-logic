"""Maintenance reports jobs that still defer more than 24 hours after their first start."""
import logging
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from django_logic.background import pull
from django_logic.background.models import TransitionMessage
from django_logic.background.safety_nets import report_deferring_jobs
from django_logic.testing import open_transition_message
from tests.background.models import Widget


def deferring_job(*, queue, hours, deferrals=1, reason='provider allowance', transition='fulfil', **fields):
    status = 'fulfilling' if transition == 'fulfil' else 'fulfilled'
    job = open_transition_message(Widget.objects.create(status=status), 'process', transition, queue_name=queue)
    now = timezone.now()
    values = dict(
        first_started_at=now - timedelta(hours=hours), started_at=now - timedelta(minutes=2),
        deferral_count=deferrals, last_deferred_at=now - timedelta(minutes=1),
        last_deferral_reason=reason, deferral_reason=reason, eligible_at=now + timedelta(minutes=1),
    )
    values.update(fields)
    TransitionMessage.objects.filter(pk=job.pk).update(**values)
    job.refresh_from_db()
    return job


class DeferralReportTests(TestCase):
    def report(self):
        with self.assertLogs('django-logic', level='WARNING') as logs:
            count = report_deferring_jobs()
        return count, logs.records

    def test_one_warning_for_each_queue_and_transition(self):
        oldest = deferring_job(queue='shipping', hours=31, deferrals=3712, reason='the provider did not confirm')
        deferring_job(queue='shipping', hours=26, deferrals=7)
        other = deferring_job(queue='exports', hours=25, deferrals=2, transition='sync_inventory')

        count, records = self.report()

        self.assertEqual(count, 2)
        self.assertEqual([record.levelno for record in records], [logging.WARNING, logging.WARNING])
        exports, shipping = [record.getMessage() for record in records]
        self.assertIn("queue 'shipping', transition 'fulfil': 2 jobs still defer", shipping)
        self.assertIn(f'TransitionMessage#{oldest.pk} (bg_tests.widget#{oldest.instance_id})', shipping)
        self.assertIn('31 hours', shipping)
        self.assertIn('3712 deferrals', shipping)
        self.assertIn("'the provider did not confirm'", shipping)
        self.assertIn("queue 'exports', transition 'sync_inventory': 1 job still defers", exports)
        self.assertIn(f'TransitionMessage#{other.pk}', exports)

    def test_other_jobs_are_not_reported(self):
        now = timezone.now()
        deferring_job(queue='recent', hours=2)
        deferring_job(queue='completed', hours=30, is_completed=True)
        deferring_job(queue='failure-pending', hours=30, failure_pending=True)
        # Its last attempt failed after the deferral, so the error limit ends this job.
        deferring_job(queue='retrying', hours=30, last_error_dt=now, errors_count=1)
        never_deferred = open_transition_message(
            Widget.objects.create(status='fulfilling'), 'process', 'fulfil', queue_name='long', started_minutes_ago=3000,
        )
        TransitionMessage.objects.filter(pk=never_deferred.pk).update(first_started_at=now - timedelta(hours=50))

        with self.assertNoLogs('django-logic', level='WARNING'):
            self.assertEqual(report_deferring_jobs(), 0)

    def test_a_job_that_runs_again_after_a_deferral_is_still_reported(self):
        now = timezone.now()
        deferring_job(queue='running', hours=30, started_at=now, eligible_at=None, deferral_reason='')

        count, _ = self.report()

        self.assertEqual(count, 1)


class DeferralReportScheduleTests(TestCase):
    """The worker asks for the report in the first maintenance pass of each hour."""

    def run_passes(self, hours):
        """Run one maintenance pass inline for each entry of ``hours``."""
        passes = []
        remaining = list(hours)

        def start(pk, attempts, *, hourly, **kwargs):
            self.assertIsNone(pk)
            passes.append(hourly)
            pull._run_safety_nets(hourly=hourly)

        with patch.object(pull, '_start_attempt', start), \
                patch.object(pull, 'claim_next', return_value=None), \
                patch.object(pull, '_wait_for_work'), \
                patch.object(pull, '_hour', side_effect=lambda: remaining.pop(0)), \
                patch.object(pull, 'SAFETY_NET_SECONDS', 0):
            pull.run_worker(['shipping'], stop_requested=lambda: not remaining)
        return passes

    def test_two_maintenance_passes_in_one_hour_give_one_warning(self):
        deferring_job(queue='shipping', hours=30)

        with self.assertLogs('django-logic', level='WARNING') as logs:
            passes = self.run_passes([10, 10])

        self.assertEqual(passes, [True, False])
        self.assertEqual(len([record for record in logs.records if 'still defer' in record.getMessage()]), 1)

    def test_the_next_hour_reports_again(self):
        deferring_job(queue='shipping', hours=30)

        with self.assertLogs('django-logic', level='WARNING') as logs:
            passes = self.run_passes([10, 10, 11])

        self.assertEqual(passes, [True, False, True])
        self.assertEqual(len([record for record in logs.records if 'still defer' in record.getMessage()]), 2)
