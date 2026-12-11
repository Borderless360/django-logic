"""Log lines for failed, repeated and superseded jobs say what happened, at the right level."""
import logging
from datetime import timedelta

from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from django_logic.background.models import TransitionMessage
from django_logic.background.pull import run_once
from django_logic.background.runner import run_background_transition
from django_logic.background.safety_nets import detect_stuck_transitions
from tests.background.models import Widget
from tests.background.test_record_failure import QUEUE, RECORD_ERROR, SETTINGS, FailureFixture
from tests.background.test_worker_state_guard import _make_transition_message
from tests.stability.base import requires_postgres


def warnings(logs):
    return [record.getMessage() for record in logs.records if record.levelno == logging.WARNING]


@override_settings(DJANGO_LOGIC=SETTINGS)
class FailureCompletionLogTests(FailureFixture, TestCase):
    def test_a_job_process_completes_its_own_failure_without_a_warning(self):
        job = self.enqueue()
        with self.assertLogs('django-logic', level='DEBUG') as logs:
            run_background_transition(job.pk)

        self.assert_recorded_once(job)
        self.assertEqual(warnings(logs), [])
        self.assertNotIn('Stuck transition', '\n'.join(logs.output))

    def test_maintenance_writes_one_warning_for_a_job_at_the_error_limit(self):
        job = self.enqueue()
        self.make_exhausted(job)
        with self.assertLogs('django-logic', level='WARNING') as logs:
            self.assertEqual(detect_stuck_transitions(), 1)

        self.assert_recorded_once(job)
        self.assertEqual([record.levelname for record in logs.records], ['WARNING'])
        line, = warnings(logs)
        self.assertIn(f'Maintenance completed TransitionMessage#{job.pk}', line)
        self.assertIn(f'bg_tests.widget#{self.widget.pk} work', line)
        self.assertIn('as failed', line)
        self.assertIn('reached the limit of 2 errors', line)
        self.assertIn('[crashed] the job process stopped', line)

    def test_maintenance_says_when_a_failure_record_was_not_saved(self):
        job = self.enqueue()
        TransitionMessage.objects.filter(pk=job.pk).update(
            failure_pending=True, errors_count=1, last_error_message='provider rejected this work',
            modified=timezone.now() - timedelta(minutes=2),
        )
        with self.assertLogs('django-logic', level='WARNING') as logs:
            self.assertEqual(detect_stuck_transitions(), 1)

        self.assert_recorded_once(job)
        line, = warnings(logs)
        self.assertIn(f'Maintenance completed TransitionMessage#{job.pk}', line)
        self.assertIn('no job process saved its required failure record', line)

    def test_a_failure_record_that_keeps_raising_writes_one_error_then_warnings(self):
        job = self.enqueue()
        self.make_exhausted(job)
        RECORD_ERROR.append('ordinary')
        with self.assertLogs('django-logic', level='WARNING') as logs:
            for _ in range(3):
                self.assertEqual(detect_stuck_transitions(), 0)

        self.assertEqual([record.levelname for record in logs.records], ['ERROR', 'WARNING', 'WARNING'])
        first, second, third = logs.records
        self.assertIs(first.exc_info[0], RuntimeError)
        self.assertIn(f'Background job {job.pk} could not record', first.getMessage())
        self.assertIsNone(second.exc_info)
        self.assertIn('attempt 2', second.getMessage())
        self.assertIn('attempt 3', third.getMessage())
        job.refresh_from_db()
        self.assertRegex(
            job.failure_side_effect_error,
            r'^record_failure \(attempt 3, first failure [^)]+\): RuntimeError: recording temporarily failed$',
        )
        first_failure = job.failure_side_effect_error.split('first failure ')[1].split(')')[0]
        self.assertIn(f'The first attempt failed at {first_failure}', second.getMessage())
        self.assertIn(f'The first attempt failed at {first_failure}', third.getMessage())
        self.assert_required_changes_pending(job)

        RECORD_ERROR.clear()
        with self.assertLogs('django-logic', level='WARNING') as logs:
            self.assertEqual(detect_stuck_transitions(), 1)
        self.assertEqual([record.levelname for record in logs.records], ['WARNING'])
        self.assert_recorded_once(job)

    def test_the_job_process_reports_the_first_failure_of_its_record(self):
        job = self.enqueue()
        RECORD_ERROR.append('ordinary')
        with self.assertLogs('django-logic', level='WARNING') as logs:
            run_background_transition(job.pk)
            self.assertEqual(detect_stuck_transitions(), 0)

        # The business failure, the first failure of its record, then one line for the later attempt.
        self.assertEqual([record.levelname for record in logs.records], ['ERROR', 'ERROR', 'WARNING'])
        self.assertEqual(logs.records[0].job_failure, 'attempt')
        self.assertIn('could not record its required business failure', logs.records[1].getMessage())
        self.assertIn('attempt 2', logs.records[2].getMessage())


@requires_postgres
@override_settings(DJANGO_LOGIC={**SETTINGS, 'TRANSITION_MESSAGE_MAX_ERRORS': 1})
class StoppedJobProcessLogTests(FailureFixture, TransactionTestCase):
    def test_maintenance_writes_one_warning_after_a_job_process_stops(self):
        job = self.enqueue(work_mode='crash')
        self.assertTrue(run_once([QUEUE], isolate=True))
        with self.assertLogs('django-logic', level='WARNING') as logs:
            self.assertEqual(detect_stuck_transitions(), 1)

        self.assert_recorded_once(job)
        self.assertEqual([record.levelname for record in logs.records], ['WARNING'])
        line, = warnings(logs)
        self.assertIn(f'Maintenance completed TransitionMessage#{job.pk}', line)
        self.assertIn('reached the limit of 1 errors', line)
        self.assertIn('[crashed]', line)


class SupersededLogTests(TestCase):
    def test_a_superseded_job_writes_a_warning(self):
        widget = Widget.objects.create(status='fulfilling')
        job = _make_transition_message(widget, transition_name='fulfil')
        Widget.objects.filter(pk=widget.pk).update(status='cancelled')

        with self.assertLogs('django-logic', level='WARNING') as logs:
            run_background_transition(job.pk)

        record, = logs.records
        self.assertEqual(record.levelno, logging.WARNING)
        self.assertIn('[superseded]', record.getMessage())
        job.refresh_from_db()
        self.assertEqual(job.completion_kind, 'superseded')
        self.assertTrue(job.last_error_message.startswith('[superseded]'))
