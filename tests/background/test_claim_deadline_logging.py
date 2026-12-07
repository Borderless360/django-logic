"""Only the job selection deadline is reported as a temporary warning."""
import logging
from threading import Timer
from types import SimpleNamespace
from unittest.mock import patch

from django.db import DatabaseError, OperationalError, connection, transaction
from django.test import TransactionTestCase

from django_logic.background import pull
from django_logic.database import set_local_timeouts
from tests.stability.base import requires_postgres


@requires_postgres
class ClaimDeadlineLoggingTests(TransactionTestCase):
    def database_error(self, kind):
        timer = None
        probe = None
        try:
            if kind == 'connection_lost':
                probe = connection.copy(alias='claim-deadline-probe')
                with probe.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    probe_pid = cursor.fetchone()[0]
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_terminate_backend(%s)', [probe_pid])
                    self.assertTrue(cursor.fetchone()[0])
                with probe.cursor() as cursor:
                    cursor.execute('SELECT 1')
            else:
                with transaction.atomic(), connection.cursor() as cursor:
                    if kind == 'statement_timeout':
                        set_local_timeouts(cursor, statement_timeout=1000, lock_timeout=100)
                    else:
                        timer = Timer(.1, connection.connection.cancel)
                        timer.start()
                    cursor.execute('SELECT pg_sleep(2)')
        except DatabaseError as error:
            return error
        finally:
            if timer is not None:
                timer.join()
            if probe is not None:
                probe.close()
        self.fail(f'PostgreSQL did not raise the requested {kind} error')

    def assert_worker_retries_and_logs(self, error, level, *, during_start=False):
        def start(pk, *args, **kwargs):
            if pk is not None:
                raise error

        with (
            patch.object(pull, 'claim_next', side_effect=[17 if during_start else error, None]) as claim,
            patch.object(pull, '_start_attempt', side_effect=start) as start_attempt,
            patch.object(pull, '_harvest') as check_finished,
            patch.object(pull, '_wait_for_work') as wait,
            self.assertLogs('django-logic', level='WARNING') as observed,
        ):
            pull.run_worker(['claim-deadline-test'], forever=True,
                            stop_requested=lambda: wait.call_count >= 2)
        self.assertEqual(claim.call_count, 2)
        self.assertEqual(wait.call_count, 2)
        self.assertGreaterEqual(check_finished.call_count, 2)
        self.assertEqual([record.levelno for record in observed.records], [level])
        if not during_start:
            self.assertTrue(all(call.args[0] is None for call in start_attempt.call_args_list))
        return observed.records[0]

    def test_claim_statement_deadline_warns_then_retries(self):
        error = self.database_error('statement_timeout')
        cause = error.__cause__
        self.assertEqual(getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None), '57014')
        self.assertEqual(cause.diag.message_primary, 'canceling statement due to statement timeout')
        record = self.assert_worker_retries_and_logs(error, logging.WARNING)
        self.assertIn('database time limit', record.getMessage())
        self.assertIsNone(record.exc_info)

    def test_explicit_query_cancellation_remains_an_error(self):
        error = self.database_error('explicit_cancel')
        cause = error.__cause__
        self.assertEqual(getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None), '57014')
        self.assertEqual(cause.diag.message_primary, 'canceling statement due to user request')
        self.assert_worker_retries_and_logs(error, logging.ERROR)

    def test_lost_database_connection_remains_an_error(self):
        self.assert_worker_retries_and_logs(self.database_error('connection_lost'), logging.ERROR)

    def test_statement_timeout_while_starting_a_job_remains_an_error(self):
        self.assert_worker_retries_and_logs(
            self.database_error('statement_timeout'), logging.ERROR, during_start=True,
        )

    def test_unknown_or_localized_cancellation_details_remain_errors(self):
        for detail in (None, 'abandon de la requête à cause du délai maximal'):
            with self.subTest(detail=detail):
                cause = Exception('query cancelled')
                cause.sqlstate = '57014'
                if detail is not None:
                    cause.diag = SimpleNamespace(message_primary=detail)
                error = OperationalError('query cancelled')
                error.__cause__ = cause
                self.assert_worker_retries_and_logs(error, logging.ERROR)
