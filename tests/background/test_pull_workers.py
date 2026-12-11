"""Pull execution: the claim is the retry rule, the row lock is the guard.

The claim needs real row locks (``SKIP LOCKED``), so most of these run on
PostgreSQL only — the same gating as the other concurrency tests. The
one SQLite-safe piece is the enqueue contract: pull mode leaves the
committed row for a worker instead of running inline.
"""
import threading
from datetime import timedelta

from django.db import OperationalError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from django_logic.background.models import TransitionMessage
from django_logic.background.pull import claim_next, run_once, run_worker
from django_logic.testing import open_transition_message
from tests.background.models import Widget
from tests.stability.base import requires_postgres
from tests import dl_settings


_PULL_SETTINGS = dl_settings(
    BACKGROUND_EXECUTION='pull',
    TRANSITION_MESSAGE_MAX_ERRORS=3,
    TRANSITION_MESSAGE_RETRY_MINUTES=2,
)

_CRITICAL = ['django_logic.critical']


@override_settings(DJANGO_LOGIC=_PULL_SETTINGS)
class PullEnqueueTests(TestCase):
    def test_enqueue_leaves_the_row_for_a_worker(self):
        widget = Widget.objects.create(status='draft')
        with self.captureOnCommitCallbacks(execute=True):
            widget.process.fulfil()
        widget.refresh_from_db()
        self.assertEqual(widget.status, 'fulfilling')
        row = TransitionMessage.objects.get()
        self.assertFalse(row.is_completed)


def _hold_row_lock(row_pk, locked, release):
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


@override_settings(DJANGO_LOGIC=_PULL_SETTINGS)
@requires_postgres
class PullClaimTests(TransactionTestCase):
    databases = '__all__'

    def _row(self, status='fulfilling', queue='django_logic.critical'):
        widget = Widget.objects.create(status=status)
        return widget, open_transition_message(
            widget, 'process', 'fulfil', queue_name=queue,
        )

    def test_a_fresh_row_is_claimed_and_completed(self):
        # TransactionTestCase commits for real, so the NOTIFY hook fires
        # on its own; no capture is needed.
        widget = Widget.objects.create(status='draft')
        widget.process.fulfil()
        self.assertTrue(run_once(_CRITICAL, isolate=False))
        widget.refresh_from_db()
        self.assertEqual(widget.status, 'fulfilled')
        self.assertTrue(TransitionMessage.objects.get().is_completed)

    def test_a_failed_row_waits_out_the_retry_window(self):
        _, row = self._row()
        now = timezone.now()
        TransitionMessage.objects.filter(pk=row.pk).update(
            errors_count=1, last_error_dt=now,
        )
        self.assertIsNone(claim_next(_CRITICAL))
        TransitionMessage.objects.filter(pk=row.pk).update(
            last_error_dt=now - timedelta(minutes=3),
        )
        self.assertEqual(claim_next(_CRITICAL), row.pk)

    def test_a_running_attempt_is_skipped(self):
        _, row = self._row()
        locked, release = threading.Event(), threading.Event()
        holder = threading.Thread(
            target=_hold_row_lock, args=(row.pk, locked, release),
        )
        holder.start()
        self.assertTrue(locked.wait(timeout=10))
        self.addCleanup(holder.join)
        try:
            self.assertIsNone(claim_next(_CRITICAL))
        finally:
            release.set()
            holder.join()
        self.assertEqual(claim_next(_CRITICAL), row.pk)

    def test_the_queue_filter_holds(self):
        _, row = self._row(queue='django_logic.slow')
        self.assertIsNone(claim_next(_CRITICAL))
        self.assertEqual(claim_next(['django_logic.slow']), row.pk)

    def test_an_exhausted_row_is_not_claimed(self):
        _, row = self._row()
        TransitionMessage.objects.filter(pk=row.pk).update(errors_count=3)
        self.assertIsNone(claim_next(_CRITICAL))

    def test_a_crashing_attempt_is_contained_and_counted(self):
        import tempfile
        widget = Widget.objects.create(status='draft')
        marker = tempfile.mktemp(prefix='dl_die_once_')
        widget.process.die_once(marker_path=marker)
        # First attempt: the attempt process hard-kills itself. The worker
        # survives, and the death is an error on the row.
        self.assertTrue(run_once(_CRITICAL, isolate=True))
        row = TransitionMessage.objects.get()
        self.assertFalse(row.is_completed)
        self.assertEqual(row.errors_count, 1)
        self.assertIn('[crashed]', row.last_error_message)
        # The recorded error paces the retry: not claimable inside the wait.
        self.assertIsNone(claim_next(_CRITICAL))
        with override_settings(DJANGO_LOGIC=dl_settings(
            BACKGROUND_EXECUTION='pull', TRANSITION_MESSAGE_RETRY_MINUTES=0,
        )):
            self.assertTrue(run_once(_CRITICAL, isolate=True))
        widget.refresh_from_db()
        self.assertEqual(widget.status, 'survived')

    def test_no_error_is_recorded_on_a_row_another_worker_completed(self):
        from django_logic.background.pull import _record_attempt_error

        widget = Widget.objects.create(status='fulfilled')
        row = open_transition_message(widget, 'process', 'fulfil')
        TransitionMessage.objects.filter(pk=row.pk).update(is_completed=True)
        _record_attempt_error(
            row.pk, '[crashed] the attempt process died (exit 1)')
        row.refresh_from_db()
        self.assertEqual(row.errors_count, 0)
        self.assertEqual(row.last_error_message, '')

    def test_the_safety_nets_run_during_a_sustained_backlog(self):
        from pathlib import Path
        import tempfile
        import time
        from unittest.mock import patch
        from django_logic.background import pull

        first = Widget.objects.create(status='draft')
        second = Widget.objects.create(status='draft')
        first.process.fulfil()
        second.process.fulfil()
        with tempfile.TemporaryDirectory(prefix='dl_safety_pass_') as directory:
            marker = Path(directory) / 'ran'
            def record_pass(queues, **options):
                marker.write_text(str(TransitionMessage.objects.filter(is_completed=False).count()))
            start_attempt = pull._start_attempt
            def start_and_wait_for_pass(pk, attempts, **kwargs):
                started = start_attempt(pk, attempts, **kwargs)
                if pk is None:
                    limit = time.monotonic() + 5
                    while not marker.exists():
                        if time.monotonic() >= limit:
                            self.fail('The safety-net child did not record its pass.')
                        time.sleep(0.01)
                return started
            with patch('django_logic.background.pull._run_safety_nets', record_pass), \
                    patch('django_logic.background.pull._start_attempt', start_and_wait_for_pass):
                run_worker(_CRITICAL, forever=False)
            # The child records shared evidence before the one-slot worker
            # can finish the second row. Parent-only lists cannot record it.
            self.assertGreaterEqual(int(marker.read_text()), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, 'fulfilled')
        self.assertEqual(second.status, 'fulfilled')

    def test_the_claim_skips_the_rows_this_worker_already_runs(self):
        """A worker claims faster than its attempt processes take their
        row locks. Without this the head row fills every free slot."""
        _, first = self._row()
        _, second = self._row()
        self.assertEqual(claim_next(_CRITICAL), first.pk)
        self.assertEqual(
            claim_next(_CRITICAL, exclude_pks=[first.pk]), second.pk)
        self.assertIsNone(
            claim_next(_CRITICAL, exclude_pks=[first.pk, second.pk]))

    def test_several_attempts_run_at_the_same_time(self):
        """The side-effect only finishes when all three attempts stand
        in it together, so three completed rows prove three slots."""
        import shutil
        import tempfile

        barrier_dir = tempfile.mkdtemp(prefix='dl_rendezvous_')
        self.addCleanup(shutil.rmtree, barrier_dir, ignore_errors=True)

        widgets = [Widget.objects.create(status='draft') for _ in range(3)]
        for widget in widgets:
            widget.process.rendezvous(barrier_dir=barrier_dir, width=3)

        run_worker(_CRITICAL, forever=False, concurrency=3)

        for widget in widgets:
            widget.refresh_from_db()
            self.assertEqual(widget.status, 'met')
        self.assertFalse(
            TransitionMessage.objects.filter(is_completed=False).exists()
        )

    def test_a_free_slot_takes_work_that_arrives_while_an_attempt_runs(self):
        """The burst the concurrency option exists for: a long attempt is
        running, more work arrives, and the free slots must take it
        instead of waiting out the long attempt."""
        import shutil
        import tempfile
        import time
        from unittest.mock import patch
        from django_logic.background import pull

        class _Stop(Exception):
            """Ends the loop from inside the wait, since it runs forever."""

        barrier_dir = tempfile.mkdtemp(prefix='dl_burst_')
        self.addCleanup(shutil.rmtree, barrier_dir, ignore_errors=True)

        # Neither attempt can finish until both stand in the side-effect
        # together, so the second one has to start while the first runs.
        running = Widget.objects.create(status='draft')
        running.process.rendezvous(barrier_dir=barrier_dir, width=2)
        arrives_later = Widget.objects.create(status='draft')

        waits = []
        tracked = {}
        start_attempt = pull._start_attempt
        limit = time.monotonic() + 10

        def track(pk, attempts, **kwargs):
            tracked['attempts'] = attempts
            return start_attempt(pk, attempts, **kwargs)

        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 1:
                # The work arrives while the first attempt is still running.
                arrives_later.process.rendezvous(
                    barrier_dir=barrier_dir, width=2)
                return
            if (TransitionMessage.objects.filter(is_completed=False).exists()
                    or tracked.get('attempts')):
                # The worker still has an attempt to account for. Stopping
                # here would leave its row uncompleted and blame the worker
                # for the test's own timing.
                if time.monotonic() >= limit:
                    self.fail('The concurrent attempts did not finish.')
                time.sleep(min(timeout, 0.02))
                return
            raise _Stop

        with patch('django_logic.background.pull._wait_for_work', wait), \
                patch('django_logic.background.pull._start_attempt', track):
            with self.assertRaises(_Stop):
                run_worker(_CRITICAL, concurrency=2)

        for widget in (running, arrives_later):
            widget.refresh_from_db()
            self.assertEqual(widget.status, 'met')

    def test_a_worker_that_cannot_claim_keeps_its_attempts(self):
        """A database blip must not end the loop: the worker is the only
        thing that accounts for the attempts it forked."""
        from unittest.mock import patch

        from django.db import OperationalError

        widget = Widget.objects.create(status='draft')
        widget.process.fulfil()
        with patch('django_logic.background.pull.claim_next',
                   side_effect=OperationalError('the connection went away')):
            run_worker(_CRITICAL, forever=False, concurrency=2)
        # The loop returned instead of raising, and the row is untouched.
        widget.refresh_from_db()
        self.assertEqual(widget.status, 'fulfilling')
        self.assertEqual(TransitionMessage.objects.get().errors_count, 0)

    def test_one_loop_pass_drains_and_runs_the_safety_nets(self):
        first = Widget.objects.create(status='draft')
        second = Widget.objects.create(status='draft')
        first.process.fulfil()
        second.process.fulfil()
        run_worker(_CRITICAL, forever=False)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, 'fulfilled')
        self.assertEqual(second.status, 'fulfilled')
        self.assertFalse(
            TransitionMessage.objects.filter(is_completed=False).exists()
        )


class _DriverError(Exception):
    """Stands in for the driver's own error class, ``psycopg2.Error``."""


class _Driver:
    """Stands in for the driver module a Django wrapper exposes."""

    Error = _DriverError


class _Cursor:
    def __init__(self, statements, refusal=None):
        self._statements = statements
        self._refusal = refusal

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql):
        if self._refusal is not None:
            raise self._refusal
        self._statements.append(sql)


class _RawConnection:
    """Stands in for psycopg2's connection: a C type with no ``__dict__``.

    ``__slots__`` refuses a new attribute the same way. It has no
    ``poll``, so the wait takes the psycopg 3 branch and returns at once
    instead of sleeping on a socket.
    """

    __slots__ = ('statements', 'refusal')

    def __init__(self, refusal=None):
        self.statements = []
        self.refusal = refusal

    def cursor(self):
        return _Cursor(self.statements, self.refusal)

    def notifies(self, timeout=None, stop_after=None):
        return iter(())


class _Wrapper:
    """Stands in for Django's connection wrapper, which takes attributes."""

    Database = _Driver

    def __init__(self, raw, refusal=None):
        self.connection = raw
        self._refusal = refusal

    def ensure_connection(self):
        if self._refusal is not None:
            raise self._refusal


class _WrapperThatRefusesTheFlag:
    """A wrapper with nowhere to keep the flag, to pin that the wait
    raises a bookkeeping error instead of hiding it."""

    __slots__ = ('connection',)

    Database = _Driver

    def __init__(self, raw):
        self.connection = raw

    def ensure_connection(self):
        pass


def _wait_with(wrapper, timeout=0.01, times=1):
    from unittest.mock import MagicMock, patch

    from django_logic.background.pull import _wait_for_work

    fake_connections = MagicMock()
    fake_connections.__getitem__.return_value = wrapper
    with patch('django_logic.background.pull.connections', fake_connections), \
            patch('django_logic.background.pull.time.sleep') as fake_sleep:
        for _ in range(times):
            _wait_for_work(timeout)
    return fake_sleep


class WaitListenTests(TestCase):
    """``LISTEN`` lasts for the session, so the worker issues it once per
    connection and remembers that it did."""

    def test_listen_is_issued_once_for_the_connection(self):
        from django_logic.background.pull import MAINTENANCE_CHANNEL, NOTIFY_CHANNEL

        raw = _RawConnection()
        _wait_with(_Wrapper(raw), times=3)

        self.assertEqual(raw.statements, [f'LISTEN {NOTIFY_CHANNEL}', f'LISTEN {MAINTENANCE_CHANNEL}'])

    def test_a_new_connection_listens_again(self):
        from django_logic.background.pull import MAINTENANCE_CHANNEL, NOTIFY_CHANNEL

        wrapper = _Wrapper(_RawConnection())
        _wait_with(wrapper)
        # Django replaced the connection, so the session that listened is gone.
        wrapper.connection = _RawConnection()
        _wait_with(wrapper)

        self.assertEqual(
            wrapper.connection.statements, [f'LISTEN {NOTIFY_CHANNEL}', f'LISTEN {MAINTENANCE_CHANNEL}'],
        )

    def test_a_wait_that_listens_logs_nothing(self):
        with self.assertNoLogs('django-logic'):
            _wait_with(_Wrapper(_RawConnection()), times=2)

    def test_a_wait_that_listens_does_not_sleep(self):
        fake_sleep = _wait_with(_Wrapper(_RawConnection()), times=2)

        fake_sleep.assert_not_called()


class WaitDegradeTests(TestCase):
    """When the connection cannot listen, the wait sleeps the poll
    interval instead of raising — the poll floor carries the loop."""

    def test_it_sleeps_when_the_database_is_unreachable(self):
        wrapper = _Wrapper(
            _RawConnection(), refusal=OperationalError('no connection'),
        )
        fake_sleep = _wait_with(wrapper, timeout=3.5)

        fake_sleep.assert_called_once_with(3.5)

    def test_it_sleeps_when_the_pooler_refuses_listen(self):
        raw = _RawConnection(refusal=_DriverError('LISTEN is not supported'))
        fake_sleep = _wait_with(_Wrapper(raw), timeout=3.5)

        fake_sleep.assert_called_once_with(3.5)

    def test_it_raises_a_bookkeeping_error_instead_of_hiding_it(self):
        # The degraded path is for a connection that cannot listen. A
        # failure to store the flag is a defect in this function, and a
        # caught one ran unnoticed in production for weeks.
        with self.assertRaises(AttributeError):
            _wait_with(_WrapperThatRefusesTheFlag(_RawConnection()))


@override_settings(DJANGO_LOGIC=_PULL_SETTINGS)
@requires_postgres
class NotificationWakeUpTests(TransactionTestCase):
    """A committed NOTIFY wakes a waiting worker before the poll floor."""

    databases = '__all__'

    def test_a_notification_wakes_the_wait_before_the_timeout(self):
        import time

        from django_logic.background.pull import _wait_for_work, notify_workers

        # The first wait issues LISTEN for the session.
        _wait_for_work(0.01)

        def notify_from_another_connection():
            try:
                time.sleep(0.3)
                notify_workers()
            finally:
                connections.close_all()

        notifier = threading.Thread(target=notify_from_another_connection)
        started = time.monotonic()
        notifier.start()
        try:
            _wait_for_work(10.0)
        finally:
            notifier.join()
        waited = time.monotonic() - started
        # A wait that ignores the notification takes the whole timeout.
        self.assertLess(waited, 5.0)

    def _notify_later(self, queue_name, seconds=0.3):
        import time

        from django_logic.background.pull import notify_workers

        def notify_from_another_connection():
            try:
                time.sleep(seconds)
                notify_workers(queue_name)
            finally:
                connections.close_all()

        notifier = threading.Thread(target=notify_from_another_connection)
        notifier.start()
        self.addCleanup(notifier.join)

    def test_a_notification_names_its_queue(self):
        from django_logic.background.pull import NOTIFY_CHANNEL, _wait_for_work

        _wait_for_work(0.01)
        self._notify_later('django_logic.critical')

        self.assertEqual(_wait_for_work(10.0), [(NOTIFY_CHANNEL, 'django_logic.critical')])
        self.assertEqual(_wait_for_work(0.05), [])

    def test_a_notification_for_another_queue_does_not_end_the_wait(self):
        import time

        from django_logic.background.pull import _wait_for_queues, _wait_for_work

        _wait_for_work(0.01)
        for queue_name, wakes in (('django_logic.slow', False), ('django_logic.critical', True), ('', True)):
            with self.subTest(queue_name=queue_name):
                self._notify_later(queue_name, seconds=0.2)
                started = time.monotonic()
                _wait_for_queues(['django_logic.critical'], 1.5)
                waited = time.monotonic() - started
                if wakes:
                    self.assertLess(waited, 1.2)
                else:
                    self.assertGreaterEqual(waited, 1.4)

    def test_a_worker_selects_nothing_for_a_job_of_another_queue(self):
        import time
        from unittest.mock import patch

        from django_logic.background import pull

        selections = []
        stop = threading.Event()
        claim_next = pull.claim_next

        def counted(queues, **kwargs):
            selections.append(time.monotonic())
            return claim_next(queues, **kwargs)

        def run():
            try:
                pull.run_worker(['django_logic.slow'], stop_requested=stop.is_set)
            finally:
                connections.close_all()

        def wait_for(count):
            limit = time.monotonic() + 5
            while len(selections) < count:
                self.assertLess(time.monotonic(), limit, f'The worker made {len(selections)} selections, not {count}.')
                time.sleep(0.02)

        with patch.object(pull, 'claim_next', counted), patch.object(pull, '_start_attempt'), \
                patch.object(pull, 'POLL_SECONDS', 30):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                wait_for(1)
                time.sleep(0.5)  # the worker now waits for a notification
                Widget.objects.create(status='draft').process.fulfil()  # a job of the critical queue
                time.sleep(1.0)
                self.assertEqual(len(selections), 1, 'A job of another queue must not start a selection.')
                Widget.objects.create(status='fulfilled').process.generate_export()  # a job of the slow queue
                wait_for(2)
            finally:
                stop.set()
                pull.notify_workers('django_logic.slow')
                worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
