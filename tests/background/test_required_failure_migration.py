"""The required-failure upgrade waits briefly for running work and preserves jobs."""
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from threading import Event
import time

from django.db import OperationalError, connection, connections, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from django_logic.background.non_atomic import _job_connection
from tests.background.migration_setup import start_at_migration
from tests.stability.base import requires_postgres


@requires_postgres
class MigrationLockTimeoutTests(TransactionTestCase):
    def test_respects_shorter_operator_limit_and_restores_session_after_commit(self):
        migration = import_module('django_logic.migrations.0025_required_failure_record')
        with connection.cursor() as cursor:
            cursor.execute("SHOW lock_timeout")
            original_timeout = cursor.fetchone()[0]
        try:
            for operator_limit, expected_limit in [('1s', '1s'), ('0', '5s'), ('30s', '5s')]:
                with self.subTest(operator_limit=operator_limit):
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT set_config('lock_timeout', %s, false)", [operator_limit])
                    with connection.schema_editor(atomic=True) as schema_editor:
                        migration.limit_lock_wait(None, schema_editor)
                        with connection.cursor() as cursor:
                            cursor.execute("SHOW lock_timeout")
                            self.assertEqual(cursor.fetchone()[0], expected_limit)
                    with connection.cursor() as cursor:
                        cursor.execute("SHOW lock_timeout")
                        self.assertEqual(cursor.fetchone()[0], operator_limit)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, false)", [original_timeout])


class RequiredFailureMigrationTests(TransactionTestCase):
    app_label = 'django_logic_background'
    old_target = [(app_label, '0024_job_state_result')]
    new_target = [(app_label, '0025_required_failure_record')]

    def setUp(self):
        self.latest = MigrationExecutor(connection).loader.graph.leaf_nodes(self.app_label)
        self.addCleanup(self.migrate, self.latest)
        old_state = start_at_migration(self.old_target)
        self.jobs = old_state.apps.get_model(self.app_label, 'TransitionMessage')
        for name, completed in [('pending', False), ('completed', True)]:
            self.jobs.objects.create(
                app_label='bg_tests', model_name='widget', instance_id=name,
                process_name='process', field_name='status', transition_name='fulfil',
                queue_name='migration-test', is_completed=completed,
                kwargs={'saved_value': name}, last_error_message='saved reason',
            )
        self.before = list(self.jobs.objects.order_by('pk').values())

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets)

    def assert_preserved(self, jobs):
        after = list(jobs.objects.order_by('pk').values())
        self.assertEqual(
            [{name: row[name] for name in self.before[0]} for row in after], self.before,
        )
        for row in after:
            self.assertIs(row['failure_pending'], False)
            self.assertEqual(row['failure_types'], [])

    def test_job_decisions_survive_an_attempt_to_remove_their_table(self):
        decisions = self.jobs._meta.apps.get_model(self.app_label, 'JobStateResult')
        job = self.jobs.objects.get(is_completed=True)
        decisions.objects.create(job=job, value='approved')

        with self.assertRaises(IrreversibleError):
            self.migrate([(self.app_label, '0023_remove_state_lock_ownership')])

        self.assertEqual(decisions.objects.get(job=job).value, 'approved')

    def test_forward_upgrade_preserves_pending_and_completed_jobs(self):
        state = self.migrate(self.new_target)
        self.assert_preserved(state.apps.get_model(self.app_label, 'TransitionMessage'))

    @requires_postgres
    def test_lock_timeout_releases_waiting_job_read_and_upgrade_can_be_retried(self):
        migration_ready, read_ready = Event(), Event()
        backend_ids = {}

        def migrate_while_job_runs():
            try:
                with connection.cursor() as cursor:
                    # Bound the regression even when testing the unchanged release.
                    cursor.execute("SET statement_timeout = '10s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    backend_ids['migration'] = cursor.fetchone()[0]
                migration_ready.set()
                started = time.monotonic()
                try:
                    self.migrate(self.new_target)
                except OperationalError as error:
                    return error, time.monotonic() - started
                raise AssertionError('The migration succeeded while the job held its row.')
            finally:
                connections.close_all()

        def read_jobs():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '12s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    backend_ids['reader'] = cursor.fetchone()[0]
                read_ready.set()
                return list(self.jobs.objects.order_by('pk').values())
            finally:
                connections.close_all()

        def wait_for_lock(role, mode):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute(
                        'SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s '
                        'AND relation = %s::regclass AND mode = %s AND NOT granted)',
                        [backend_ids[role], self.jobs._meta.db_table, mode],
                    )
                    if cursor.fetchone()[0]:
                        return
                time.sleep(0.01)
            self.fail(f'The {role} did not wait for its {mode}.')

        with ThreadPoolExecutor(max_workers=2) as executor:
            # Non-atomic jobs hold this row on a separate connection while business
            # work uses the default connection. A queued ALTER also blocks that read.
            with _job_connection() as alias, transaction.atomic(using=alias):
                self.jobs.objects.using(alias).select_for_update().get(pk=self.before[0]['id'])
                migration = executor.submit(migrate_while_job_runs)
                self.assertTrue(migration_ready.wait(3))
                wait_for_lock('migration', 'AccessExclusiveLock')
                reader = executor.submit(read_jobs)
                self.assertTrue(read_ready.wait(3))
                wait_for_lock('reader', 'AccessShareLock')
                error, elapsed = migration.result(timeout=12)
                self.assertEqual(reader.result(timeout=3), self.before)
                self.assertEqual(
                    getattr(error.__cause__, 'sqlstate', None)
                    or getattr(error.__cause__, 'pgcode', None), '55P03',
                )
                self.assertLess(elapsed, 8)

        self.assertNotIn(self.new_target[0], MigrationRecorder(connection).applied_migrations())
        with connection.cursor() as cursor:
            columns = {item.name for item in connection.introspection.get_table_description(
                cursor, self.jobs._meta.db_table,
            )}
        self.assertFalse({'failure_pending', 'failure_types'} & columns)
        self.assertEqual(list(self.jobs.objects.order_by('pk').values()), self.before)

        state = self.migrate(self.new_target)
        self.assert_preserved(state.apps.get_model(self.app_label, 'TransitionMessage'))
