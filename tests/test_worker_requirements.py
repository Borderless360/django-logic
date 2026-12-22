"""Worker startup checks its operating system and PostgreSQL driver."""
from contextlib import redirect_stdout
from io import StringIO
import os
from tempfile import TemporaryFile
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from django_logic.management.commands import dl_worker
from django_logic.management.commands.dl_worker import validate_worker_database


class _CountsFlushes(StringIO):
    flushes = 0
    flushed = ''

    def flush(self):
        self.flushes += 1
        self.flushed = self.getvalue()
        super().flush()


class _RefusesEveryWrite(StringIO):
    def write(self, text):
        raise BrokenPipeError(32, 'Broken pipe')


class _RefusesEveryFlush(StringIO):
    def flush(self):
        raise BrokenPipeError(32, 'Broken pipe')


class WorkerRequirementTests(SimpleTestCase):
    def test_unsupported_platform_stops_before_checks_or_worker_startup(self):
        for platform in ('darwin', 'win32', 'freebsd14'):
            for skip_checks in (False, True):
                with self.subTest(platform=platform, skip_checks=skip_checks), \
                        patch.object(dl_worker, 'sys', SimpleNamespace(platform=platform)), \
                        patch.object(dl_worker.Command, 'check') as check, \
                        patch.object(dl_worker.conf, 'background_execution') as mode, \
                        patch.object(dl_worker, 'validate_worker_database') as validate_database, \
                        patch.object(dl_worker.signal, 'signal') as set_signal, \
                        patch.object(dl_worker, 'run_worker') as run_worker:
                    with self.assertRaisesMessage(CommandError, 'dl_worker requires Linux.') as raised:
                        call_command('dl_worker', queues='critical', skip_checks=skip_checks)
                    self.assertIn('Linux VM or container', str(raised.exception))
                    check.assert_not_called()
                    mode.assert_not_called()
                    validate_database.assert_not_called()
                    set_signal.assert_not_called()
                    run_worker.assert_not_called()

    def test_a_refused_start_prints_no_start_line(self):
        output = StringIO()
        with patch.object(dl_worker, 'sys', SimpleNamespace(platform='linux')), \
                patch.object(dl_worker.conf, 'background_execution', return_value=dl_worker.conf.EXECUTION_PULL), \
                patch.object(dl_worker, 'validate_worker_database'), \
                patch.object(dl_worker, 'run_worker') as run_worker:
            with self.assertRaisesMessage(CommandError, '--concurrency must be 1 or more.'):
                call_command('dl_worker', queues='critical', concurrency=0, stdout=output)
        # The concurrency check is the last start check. A refused start must not say that the worker starts.
        self.assertEqual(output.getvalue(), '')
        run_worker.assert_not_called()

    def test_a_start_line_that_cannot_be_printed_does_not_stop_the_worker(self):
        # A pipe that no process reads accepts the write and refuses the flush. A closed output refuses the write.
        for output in (_RefusesEveryWrite(), _RefusesEveryFlush()):
            with self.subTest(output=type(output).__name__):
                with patch.object(dl_worker, 'sys', SimpleNamespace(platform='linux')), \
                        patch.object(dl_worker.conf, 'background_execution', return_value=dl_worker.conf.EXECUTION_PULL), \
                        patch.object(dl_worker, 'validate_worker_database'), \
                        patch.object(dl_worker.signal, 'signal'), \
                        patch.object(dl_worker, 'run_worker') as run_worker, \
                        self.assertLogs('django-logic', level='WARNING') as logs:
                    call_command('dl_worker', queues='critical', concurrency=1, stdout=output)
                # Release 26.12.15 printed nothing and started with a closed standard output. The start line must keep that.
                run_worker.assert_called_once()
                self.assertEqual(len(logs.output), 1)
                self.assertIn('could not print its start line on standard output (BrokenPipeError', logs.output[0])

    def test_a_failed_start_line_does_not_print_again_when_output_recovers(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, 'w') as output, TemporaryFile() as restored, redirect_stdout(output), \
                patch.object(dl_worker, 'sys', SimpleNamespace(platform='linux')), \
                patch.object(dl_worker.conf, 'background_execution', return_value=dl_worker.conf.EXECUTION_PULL), \
                patch.object(dl_worker, 'validate_worker_database'), \
                patch.object(dl_worker.signal, 'signal'), \
                patch.object(dl_worker, 'run_worker') as run_worker, \
                self.assertLogs('django-logic', level='WARNING') as logs:
            try:
                call_command('dl_worker', queues='critical')
            finally:
                os.dup2(restored.fileno(), writer)
            # Python flushes standard output again when the worker stops.
            output.flush()
            run_worker.assert_called_once()
            self.assertEqual(len(logs.output), 1)
            self.assertEqual(restored.tell(), 0)

    def test_linux_command_checks_database_and_starts_worker(self):
        output = _CountsFlushes()
        output_at_worker_start = []
        with patch.object(dl_worker, 'sys', SimpleNamespace(platform='linux')), \
                patch.object(dl_worker.Command, 'check') as check, \
                patch.object(dl_worker.conf, 'background_execution', return_value=dl_worker.conf.EXECUTION_PULL), \
                patch.object(dl_worker, 'validate_worker_database') as validate_database, \
                patch.object(dl_worker.signal, 'signal') as set_signal, \
                patch.object(dl_worker, 'run_worker') as run_worker:
            run_worker.side_effect = lambda *args, **kwargs: output_at_worker_start.append(
                (output.flushed, output.flushes))
            call_command('dl_worker', queues='critical,fast', concurrency=2, skip_checks=False, stdout=output)

        start_line = (
            "dl_worker starts: queues=critical,fast, attempts at a time=2. "
            "It writes its other lines to the logger 'django-logic'. "
            "If its INFO lines do not appear, add a LOGGING entry for that logger.\n"
        )
        # One flushed line reaches standard output before the worker takes a job. A redirected output needs the flush.
        self.assertEqual(output_at_worker_start, [(start_line, 1)])
        self.assertEqual(output.getvalue(), start_line)
        check.assert_called_once()
        validate_database.assert_called_once_with()
        run_worker.assert_called_once()
        args, kwargs = run_worker.call_args
        self.assertEqual(args, (['critical', 'fast'],))
        self.assertTrue(kwargs['forever'])
        self.assertEqual(kwargs['concurrency'], 2)
        self.assertFalse(kwargs['stop_requested']())
        set_signal.assert_called_once()
        signum, handler = set_signal.call_args.args
        self.assertEqual(signum, dl_worker.signal.SIGTERM)
        handler(signum, None)
        self.assertTrue(kwargs['stop_requested']())

    def test_psycopg_three_requires_notification_timeout_support(self):
        for version in ('3.1.8', '3.1.20'):
            backend = SimpleNamespace(vendor='postgresql', Database=SimpleNamespace(__name__='psycopg', __version__=version))
            with self.subTest(version=version), patch('django_logic.management.commands.dl_worker.connection', backend):
                with self.assertRaisesMessage(CommandError, 'psycopg 3.2 or later'):
                    validate_worker_database()

    def test_current_psycopg_and_psycopg_two_are_supported(self):
        for name, version in [('psycopg', '3.2.0'), ('psycopg', '3.3.1'), ('psycopg2', '2.9.10')]:
            backend = SimpleNamespace(vendor='postgresql', Database=SimpleNamespace(__name__=name, __version__=version))
            with self.subTest(driver=name, version=version), patch('django_logic.management.commands.dl_worker.connection', backend):
                validate_worker_database()

    def test_worker_requires_postgresql(self):
        with patch('django_logic.management.commands.dl_worker.connection', SimpleNamespace(vendor='mysql')):
            with self.assertRaisesMessage(CommandError, 'requires PostgreSQL'):
                validate_worker_database()
