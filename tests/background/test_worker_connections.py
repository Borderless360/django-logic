"""Workers recover lost connections and close job connections when work finishes."""
import multiprocessing
import os
from pathlib import Path
import signal
import tempfile
import time
from collections import deque
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections
from django.db.backends.signals import connection_created
from django.test import TransactionTestCase, override_settings

from django_logic.background import pull
from django_logic.background.models import TransitionMessage
from django_logic.testing import open_transition_message
from tests import dl_settings
from tests.background.models import Widget
from tests.stability.base import requires_postgres


def _worker_with_connection_barrier(stop, ready, release, fail_during_wait):
    connections.close_all()
    connection.settings_dict['CONN_MAX_AGE'] = None
    connection.settings_dict['CONN_HEALTH_CHECKS'] = False
    original_wait = pull._wait_for_work
    paused = False

    def wait_for_work(timeout):
        nonlocal paused
        if not paused:
            paused = True
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_backend_pid()')
                ready.send(cursor.fetchone()[0])
            if not release.wait(timeout=10):
                raise RuntimeError('The test did not release the worker.')
            if not fail_during_wait:
                # The driver notices the closed socket before Django's next claim.
                try:
                    with connection.connection.cursor() as cursor:
                        cursor.execute('SELECT 1')
                except connection.Database.Error:
                    pass
                return
        original_wait(timeout)

    try:
        with patch.object(pull, '_wait_for_work', wait_for_work), \
                patch.object(pull, 'POLL_SECONDS', 0.05), \
                patch.object(pull, 'BUSY_POLL_SECONDS', 0.05):
            pull.run_worker(['django_logic.critical'], stop_requested=stop.is_set)
    finally:
        ready.close()
        connections.close_all()


@requires_postgres
@skipUnless(hasattr(os, 'fork'), 'needs os.fork')
@override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
class WorkerConnectionTests(TransactionTestCase):
    def _wait_until_completed(self, widget):
        deadline = time.monotonic() + 5
        while True:
            widget.refresh_from_db()
            if widget.status == 'fulfilled':
                break
            self.assertLess(time.monotonic(), deadline, 'The same worker did not run the new job.')
            time.sleep(0.02)
        row = TransitionMessage.objects.get(instance_id=str(widget.pk))
        self.assertTrue(row.is_completed)
        self.assertEqual(row.errors_count, 0)
        self.assertEqual(widget.se_log, 'ok,')

    def _recover_worker_connection(self, fail_during_wait):
        context = multiprocessing.get_context('fork')
        stop, release = context.Event(), context.Event()
        receive, send = context.Pipe(duplex=False)
        connections.close_all()
        worker = context.Process(
            target=_worker_with_connection_barrier,
            args=(stop, send, release, fail_during_wait),
        )
        worker.start()
        send.close()
        try:
            self.assertTrue(receive.poll(5), 'The worker did not open its own connection.')
            backend_pid = receive.recv()
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_terminate_backend(%s)', [backend_pid])
                self.assertTrue(cursor.fetchone()[0])
            first = Widget.objects.create(status='draft')
            first.process.fulfil()
            release.set()
            self._wait_until_completed(first)
            self.assertTrue(worker.is_alive(), 'Recovery must not restart the worker.')
            second = Widget.objects.create(status='draft')
            second.process.fulfil()
            self._wait_until_completed(second)
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            stop.set()
            worker.join(timeout=5)
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=5)
            receive.close()
        self.assertEqual(worker.exitcode, 0)

    def test_worker_reconnects_when_the_next_claim_uses_a_closed_connection(self):
        self._recover_worker_connection(fail_during_wait=False)

    def test_worker_reconnects_when_the_notification_wait_loses_its_connection(self):
        self._recover_worker_connection(fail_during_wait=True)

    @staticmethod
    def _abandoned_sessions():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_stat_clear_snapshot()')
            cursor.execute(
                'SELECT sessions_abandoned FROM pg_stat_database WHERE datname = current_database()'
            )
            return cursor.fetchone()[0]

    def test_maintenance_and_job_processes_close_their_database_sessions(self):
        widget = Widget.objects.create(status='fulfilling')
        row = open_transition_message(widget, 'process', 'fulfil')
        before = self._abandoned_sessions()
        worker_pid = os.getpid()
        with tempfile.TemporaryDirectory(prefix='django-logic-connections-') as directory:
            backend_file = Path(directory) / 'backends'

            def record_backend(sender, connection, **kwargs):
                if os.getpid() != worker_pid and connection.vendor == 'postgresql':
                    with backend_file.open('a') as output:
                        output.write(f'{connection.connection.info.backend_pid}\n')

            connection_created.connect(record_backend, weak=False)
            try:
                for job_id in (None, row.pk):
                    attempts = {}
                    pull._start_attempt(job_id, attempts, pending=deque(), queues=['django_logic.critical'])
                    try:
                        deadline = time.monotonic() + 5
                        while attempts:
                            self.assertLess(time.monotonic(), deadline, 'The job process did not finish.')
                            pull._harvest(attempts, deque(), block=True, max_wait=0.1)
                    finally:
                        for process_id in attempts:
                            try:
                                os.kill(process_id, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            try:
                                os.waitpid(process_id, 0)
                            except ChildProcessError:
                                pass
                backend_pids = [int(value) for value in backend_file.read_text().splitlines()]
                # Maintenance uses one session for its lock and one for its checks. The job process uses one.
                self.assertEqual(len(backend_pids), 3)
                # PostgreSQL reports final session statistics before removing backend activity.
                deadline = time.monotonic() + 5
                while True:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_stat_clear_snapshot()')
                        cursor.execute('SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s)', [backend_pids])
                        remaining = cursor.fetchone()[0]
                    if remaining == 0:
                        break
                    self.assertLess(time.monotonic(), deadline, 'A job database session did not end.')
                    time.sleep(0.02)
                self.assertEqual(self._abandoned_sessions(), before)
            finally:
                connection_created.disconnect(record_backend)
        self._wait_until_completed(widget)
