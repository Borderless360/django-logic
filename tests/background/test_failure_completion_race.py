"""The job process completes its own failure. Maintenance does not take a new failure first.

The final failure record names the original exception class in both cases.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from django_logic.background import runner
from django_logic.background.models import TransitionMessage
from django_logic.background.runner import run_background_transition
from django_logic.background.safety_nets import detect_stuck_transitions
from tests.background.models import Widget
from tests.background.test_pull_workers import _hold_row_lock
from tests.background.test_record_failure import RECORD_CALLS, SETTINGS, FailureFixture
from tests.stability.base import requires_postgres


PROVIDER_REFUSED = 'tests.background.test_record_failure.ProviderRefused'
PERMANENT_FAILURE = 'django_logic.background.exceptions.PermanentFailure'


def final_records(logs):
    return [record for record in logs.records if getattr(record, 'job_failure', None) == 'final']


@override_settings(DJANGO_LOGIC=SETTINGS)
class NewFailureTests(FailureFixture, TestCase):
    def pending_failure(self, *, seconds_ago):
        job = self.enqueue(work_mode='typed')
        TransitionMessage.objects.filter(pk=job.pk).update(
            failure_pending=True, errors_count=1, last_error_message='provider refused this particular item',
            failure_types=[PROVIDER_REFUSED, PERMANENT_FAILURE, 'builtins.Exception', 'builtins.BaseException'],
            modified=timezone.now() - timedelta(seconds=seconds_ago),
        )
        return job

    def test_maintenance_leaves_a_new_failure_to_its_job_process(self):
        job = self.pending_failure(seconds_ago=5)
        with self.assertNoLogs('django-logic', level='WARNING'):
            self.assertEqual(detect_stuck_transitions(), 0)
        self.assert_required_changes_pending(job)
        self.assertEqual(RECORD_CALLS, [])

    def test_maintenance_completes_a_failure_after_one_maintenance_interval(self):
        job = self.pending_failure(seconds_ago=61)
        with self.assertLogs('django-logic.transition', level='INFO') as logs:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(detect_stuck_transitions(), 1)

        self.assert_recorded_once(job)
        self.assertEqual(self.widget.kwargs_seen[0]['matched_types']['specific'], True)
        final, = final_records(logs)
        self.assertEqual(final.failure_types[:2], [PROVIDER_REFUSED, PERMANENT_FAILURE])
        self.assertIn('ProviderRefused', final.getMessage())
        self.assertNotIn('_RecordedFailure', final.getMessage())

    def test_a_job_process_reports_the_same_type_names(self):
        job = self.enqueue(work_mode='typed')
        with self.assertLogs('django-logic.transition', level='INFO') as logs:
            with self.captureOnCommitCallbacks(execute=True):
                run_background_transition(job.pk)

        self.assert_recorded_once(job)
        final, = final_records(logs)
        self.assertEqual(final.failure_types[:2], [PROVIDER_REFUSED, PERMANENT_FAILURE])
        self.assertEqual(job.failure_types, final.failure_types)


class SavedFailureTypeTests(TestCase):
    """A job without ``record_failure`` saves the class names of its last failure too."""

    @override_settings(DJANGO_LOGIC={**SETTINGS, 'BACKGROUND_EXECUTION': 'sync', 'TRANSITION_MESSAGE_MAX_ERRORS': 1})
    def test_a_final_failure_saves_its_type_names_and_reports_them(self):
        widget = Widget.objects.create(status='draft')
        with self.assertLogs('django-logic.transition', level='INFO') as logs:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(ValueError):
                    widget.process.crash()

        job = TransitionMessage.objects.get()
        self.assertTrue(job.ended_in_failure)
        self.assertEqual(job.failure_types, ['builtins.ValueError', 'builtins.Exception', 'builtins.BaseException'])
        final, = final_records(logs)
        self.assertEqual(final.failure_types, job.failure_types)
        self.assertIs(final.failure_type, ValueError)

    @override_settings(DJANGO_LOGIC={**SETTINGS, 'TRANSITION_MESSAGE_MAX_ERRORS': 3})
    def test_an_attempt_that_will_retry_saves_no_type_names(self):
        widget = Widget.objects.create(status='draft')
        with self.captureOnCommitCallbacks(execute=True):
            widget.process.crash()
        job = TransitionMessage.objects.get()
        run_background_transition(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.errors_count, job.is_completed, job.failure_types), (1, False, []))

    @override_settings(DJANGO_LOGIC={**SETTINGS, 'TRANSITION_MESSAGE_MAX_ERRORS': 1})
    def test_a_stopped_job_process_leaves_no_type_names(self):
        widget = Widget.objects.create(status='draft')
        with self.captureOnCommitCallbacks(execute=True):
            widget.process.crash()
        job = TransitionMessage.objects.get()
        TransitionMessage.objects.filter(pk=job.pk).update(
            errors_count=1, last_error_message='[crashed] the job process was killed by signal 9 (SIGKILL)',
        )
        with self.assertLogs('django-logic.transition', level='INFO') as logs:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(detect_stuck_transitions(), 1)

        job.refresh_from_db()
        self.assertTrue(job.ended_in_failure)
        self.assertEqual(job.failure_types, [])
        final, = final_records(logs)
        self.assertEqual(final.failure_types, [])
        self.assertIn('no exception class', final.getMessage())


@requires_postgres
@override_settings(DJANGO_LOGIC=SETTINGS)
class FailureCompletionRaceTests(FailureFixture, TransactionTestCase):
    def test_the_job_process_waits_for_a_short_hold_of_its_job_and_completes_its_own_failure(self):
        job = self.enqueue(work_mode='typed')
        failure_decided, locked, release = Event(), Event(), Event()
        complete_failure = runner._finalize_stuck_attempt

        def complete_after_the_other_connection_holds_the_job(*args, **kwargs):
            failure_decided.set()
            self.assertTrue(locked.wait(5))
            return complete_failure(*args, **kwargs)

        def run_job():
            try:
                with patch.object(runner, '_finalize_stuck_attempt', complete_after_the_other_connection_holds_the_job):
                    run_background_transition(job.pk)
            finally:
                connections.close_all()

        with self.assertLogs('django-logic', level='INFO') as logs, ThreadPoolExecutor(max_workers=2) as executor:
            running = executor.submit(run_job)
            self.assertTrue(failure_decided.wait(5))
            # Another connection holds the job for a moment, as a check of the queue does.
            holder = executor.submit(_hold_row_lock, job.pk, locked, release)
            self.assertTrue(locked.wait(5))
            Event().wait(0.3)
            release.set()
            holder.result(timeout=5)
            running.result(timeout=10)

        self.assert_recorded_once(job)
        self.assertEqual(self.widget.kwargs_seen[0]['matched_types'], {
            'specific': True, 'permanent': True, 'either': True, 'unrelated': False,
        })
        self.assertNotIn('Maintenance completed', '\n'.join(logs.output))
        final, = final_records(logs)
        self.assertEqual(final.failure_types[0], PROVIDER_REFUSED)
        self.assertEqual(detect_stuck_transitions(), 0)
        self.assertEqual(len(RECORD_CALLS), 1)

    def test_a_job_process_that_cannot_take_its_job_in_time_leaves_the_failure_to_maintenance(self):
        job = self.enqueue(work_mode='typed')
        locked, release = Event(), Event()
        complete_failure = runner._finalize_stuck_attempt
        holders = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(holders.shutdown)

        def complete_while_the_other_connection_keeps_the_job(*args, **kwargs):
            holder = holders.submit(_hold_row_lock, job.pk, locked, release)
            self.assertTrue(locked.wait(5))
            try:
                return complete_failure(*args, **kwargs)
            finally:
                release.set()
                holder.result(timeout=5)

        with patch.object(runner, '_finalize_stuck_attempt', complete_while_the_other_connection_keeps_the_job), \
                patch('django_logic.background.runner.ROW_LOCK_WAIT_SECONDS', 0.2):
            run_background_transition(job.pk)

        self.assert_required_changes_pending(job)
        self.assertEqual(detect_stuck_transitions(), 0, 'Maintenance waits one maintenance interval for the job process.')
        TransitionMessage.objects.filter(pk=job.pk).update(modified=timezone.now() - timedelta(seconds=61))
        with self.assertLogs('django-logic.transition', level='INFO') as logs:
            self.assertEqual(detect_stuck_transitions(), 1)
        self.assert_recorded_once(job)
        final, = final_records(logs)
        self.assertEqual(final.failure_types[0], PROVIDER_REFUSED)
