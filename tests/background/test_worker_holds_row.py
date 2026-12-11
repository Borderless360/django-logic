"""The row-lock probe, and the two places that consult it.

``retry_status`` must not call a row stranded while a worker holds it, and
no claim may take such a row while it is held. Holding a
row lock from a second connection needs PostgreSQL; on SQLite the probe
always answers False, and the time-based classification stands — that
degradation is pinned here too.
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import Error, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from django_logic.background.models import TransitionMessage, in_flight
from django_logic.background.pull import claim_next
from django_logic.background.safety_nets import _queue_is_served, detect_stuck_transitions
from django_logic.testing import open_transition_message
from tests.background.models import Widget
from tests.stability.base import requires_postgres
from tests import dl_settings


_SYNC_SETTINGS = dl_settings(
    TRANSITION_MESSAGE_MAX_ERRORS=3, TRANSITION_MESSAGE_RETRY_MINUTES=2,
)


@override_settings(DJANGO_LOGIC=_SYNC_SETTINGS)
class TimeBasedClassificationTests(TestCase):
    """Backend-independent: no second connection, so no lock is ever held."""

    def test_a_quiet_old_row_is_stranded(self):
        widget = Widget.objects.create(status='fulfilling')
        open_transition_message(
            widget, 'process', 'fulfil', started_minutes_ago=60,
        )
        self.assertEqual(
            TransitionMessage.retry_status(widget, 'process'),
            TransitionMessage.STRANDED,
        )

    def test_a_fresh_row_is_retrying(self):
        widget = Widget.objects.create(status='fulfilling')
        open_transition_message(widget, 'process', 'fulfil')
        self.assertEqual(
            TransitionMessage.retry_status(widget, 'process'),
            TransitionMessage.RETRYING,
        )

    def test_deferred_row_stays_retrying_until_eligibility_and_pickup_grace(self):
        from django_logic import conf

        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(widget, 'process', 'fulfil', started_minutes_ago=60)
        eligible_at = timezone.now() + timedelta(hours=1)
        TransitionMessage.objects.filter(pk=row.pk).update(eligible_at=eligible_at)
        window = timedelta(minutes=conf.retry_window_minutes())
        for now in (eligible_at - timedelta(minutes=1), eligible_at, eligible_at + window):
            with self.subTest(now=now), patch('django_logic.background.models.timezone.now', return_value=now):
                self.assertEqual(TransitionMessage.retry_status(widget, 'process'), TransitionMessage.RETRYING)
                self.assertTrue(in_flight(widget, 'process'))
        with patch('django_logic.background.models.timezone.now', return_value=eligible_at + window + timedelta(seconds=1)):
            self.assertEqual(TransitionMessage.retry_status(widget, 'process'), TransitionMessage.STRANDED)
            self.assertFalse(in_flight(widget, 'process'))

    def test_no_row_answers_none(self):
        widget = Widget.objects.create(status='draft')
        self.assertIsNone(TransitionMessage.retry_status(widget, 'process'))

    def test_probe_answers_false_without_a_holder(self):
        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(widget, 'process', 'fulfil')
        self.assertFalse(TransitionMessage.worker_holds_row(row.pk))


def _hold_row_lock(row_pk, locked, release):
    """Hold the row lock on a second connection until ``release`` is set."""
    try:
        with transaction.atomic():
            list(
                TransitionMessage.objects
                .select_for_update()
                .filter(pk=row_pk)
                .values_list('pk', flat=True)
            )
            locked.set()
            release.wait(timeout=30)
    finally:
        connections.close_all()


@override_settings(DJANGO_LOGIC=_SYNC_SETTINGS)
@requires_postgres
class HeldRowTests(TransactionTestCase):
    databases = '__all__'

    @contextmanager
    def _lose_probe_connection(self):
        controller = connection.copy(alias='probe-error-controller')
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            backend_pid = cursor.fetchone()[0]
        terminated = False

        def terminate_before_probe(execute, sql, params, many, context):
            nonlocal terminated
            if 'FOR UPDATE' in sql and not terminated:
                with controller.cursor() as cursor:
                    cursor.execute('SELECT pg_terminate_backend(%s)', [backend_pid])
                    self.assertTrue(cursor.fetchone()[0])
                terminated = True
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(terminate_before_probe):
                yield
        finally:
            controller.close()
            connection.close()
            self.assertTrue(terminated, 'The test must reach the lock probe.')

    def _old_job(self):
        widget = Widget.objects.create(status='fulfilling')
        return widget, open_transition_message(
            widget, 'process', 'fulfil', started_minutes_ago=60,
        )

    def test_connection_failure_is_not_evidence_of_a_held_lock(self):
        _, row = self._old_job()
        with self.assertRaises(Error), self._lose_probe_connection():
            TransitionMessage.worker_holds_row(row.pk)

    def test_retry_status_warns_and_uses_job_age_when_the_probe_connection_fails(self):
        widget, row = self._old_job()
        with self.assertLogs('django-logic', level='WARNING') as observed, self._lose_probe_connection():
            result = TransitionMessage.retry_status(widget, 'process')
        self.assertEqual(result, TransitionMessage.STRANDED)
        self.assertEqual(len(observed.records), 1)
        self.assertIn(str(row.pk), observed.records[0].getMessage())
        self.assertIn('saved retry times', observed.records[0].getMessage())

    def test_queue_check_surfaces_probe_connection_failure(self):
        _, row = self._old_job()
        with self.assertRaises(Error), self._lose_probe_connection():
            _queue_is_served(row.queue_name, timezone.now(), 10)

    def _add_waiting_job(self, queue_name):
        waiting = open_transition_message(
            Widget.objects.create(status='fulfilling'), 'process', 'fulfil', queue_name=queue_name,
        )
        TransitionMessage.objects.filter(pk=waiting.pk).update(created=timezone.now() - timedelta(minutes=60))

    def test_delay_report_does_not_claim_a_worker_is_active_after_a_probe_failure(self):
        _, row = self._old_job()
        self._add_waiting_job(row.queue_name)
        with self.assertRaises(Error), self.assertNoLogs('django-logic', level='WARNING'), self._lose_probe_connection():
            detect_stuck_transitions()

    def test_job_listing_surfaces_probe_failure_instead_of_reporting_queue_progress(self):
        _, row = self._old_job()
        self._add_waiting_job(row.queue_name)
        output = StringIO()
        with self.assertRaises(Error), self._lose_probe_connection():
            call_command('dl_transitions', stdout=output)
        self.assertNotIn('waiting its turn', output.getvalue())

    def test_status_check_inside_transaction_leaves_waiting_job_available(self):
        """A second connection must claim work before the caller commits."""
        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(
            widget, 'process', 'fulfil', started_minutes_ago=60,
        )

        def inspect_and_claim():
            try:
                return in_flight(widget, 'process'), claim_next([row.queue_name])
            finally:
                connections.close_all()

        with transaction.atomic():
            Widget.objects.filter(pk=widget.pk).update(se_log='caller change')
            self.assertFalse(in_flight(widget, 'process'))
            with ThreadPoolExecutor(max_workers=1) as pool:
                observed = pool.submit(inspect_and_claim).result(timeout=10)
            self.assertEqual(observed, (False, row.pk))

        widget.refresh_from_db()
        self.assertEqual(widget.se_log, 'caller change')

    def _hold(self, row_pk):
        locked, release = threading.Event(), threading.Event()
        holder = threading.Thread(
            target=_hold_row_lock, args=(row_pk, locked, release),
        )
        holder.start()
        self.assertTrue(locked.wait(timeout=10))
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        return release

    def test_probe_answers_true_while_a_worker_holds_the_row(self):
        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(widget, 'process', 'fulfil')
        self._hold(row.pk)
        self.assertTrue(TransitionMessage.worker_holds_row(row.pk))

    def test_a_held_long_attempt_keeps_its_queue_served(self):
        waiting = open_transition_message(
            Widget.objects.create(status='fulfilling'), 'process', 'fulfil',
            queue_name='slow',
        )
        TransitionMessage.objects.filter(pk=waiting.pk).update(
            created=timezone.now() - timedelta(minutes=30))
        attempt = open_transition_message(
            Widget.objects.create(status='fulfilling'), 'process', 'fulfil',
            queue_name='slow', started_minutes_ago=25,
        )
        self._hold(attempt.pk)
        with self.assertLogs('django-logic', level='WARNING') as logs:
            detect_stuck_transitions()
        self.assertEqual(
            [record.levelname for record in logs.records], ['WARNING'])

    def test_a_queue_of_deferred_jobs_costs_no_lock_checks_and_a_running_job_is_still_found(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        waiting = open_transition_message(
            Widget.objects.create(status='fulfilling'), 'process', 'fulfil', queue_name='deferring',
        )
        TransitionMessage.objects.filter(pk=waiting.pk).update(created=timezone.now() - timedelta(minutes=30))
        for _ in range(24):
            deferred = open_transition_message(
                Widget.objects.create(status='fulfilling'), 'process', 'fulfil',
                queue_name='deferring', started_minutes_ago=60,
            )
            TransitionMessage.objects.filter(pk=deferred.pk).update(
                deferral_count=1, last_deferred_at=timezone.now() - timedelta(minutes=59),
                eligible_at=timezone.now() + timedelta(hours=6),
            )
        with CaptureQueriesContext(connection) as queries, self.assertLogs('django-logic', level='WARNING') as logs:
            detect_stuck_transitions()
        self.assertEqual([record.levelname for record in logs.records], ['ERROR'])
        self.assertFalse([query['sql'] for query in queries if 'FOR UPDATE' in query['sql']])

        running = open_transition_message(
            Widget.objects.create(status='fulfilling'), 'process', 'fulfil',
            queue_name='deferring', started_minutes_ago=25,
        )
        self._hold(running.pk)
        with self.assertLogs('django-logic', level='WARNING') as logs:
            detect_stuck_transitions()
        self.assertEqual([record.levelname for record in logs.records], ['WARNING'])

    def test_a_held_old_row_is_retrying_not_stranded(self):
        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(
            widget, 'process', 'fulfil', started_minutes_ago=60,
        )
        release = self._hold(row.pk)
        self.assertEqual(
            TransitionMessage.retry_status(widget, 'process'),
            TransitionMessage.RETRYING,
        )
        release.set()

    def test_the_retry_pass_leaves_a_held_row_alone(self):
        from django_logic.background.safety_nets import retry_pending

        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(
            widget, 'process', 'fulfil', started_minutes_ago=60,
        )
        release = self._hold(row.pk)
        # The attempt's row lock is the guard: the pass visits the row,
        # the runner gives it up, and nothing about it changes.
        retry_pending()
        row.refresh_from_db()
        widget.refresh_from_db()
        self.assertFalse(row.is_completed)
        self.assertEqual(widget.status, 'fulfilling')
        release.set()
