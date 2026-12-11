"""Pull execution: workers claim rows from the database.

The committed ``TransitionMessage`` row is the signal. A worker asks the
database for one claimable row, runs the shared execute path on it, and
asks again. Unfinished jobs remain in the database until they complete.
See ``docs/workers.md`` for the worker design.

The claim's WHERE clause is the retry rule:

* a fresh row is claimable at once;
* a row whose attempt just failed becomes claimable again after
  ``RETRY_MINUTES`` — nothing has to re-dispatch it, it is simply
  visible again;
* a row whose attempt runs right now is row-locked by that attempt, so
  ``SKIP LOCKED`` passes over it;
* a lost job connection releases its row lock. A recently claimed job
  whose worker never started can be claimed again after five seconds.

``LISTEN/NOTIFY`` is the wake-up: enqueue fires one notification after
commit, and its payload names the queue. A waiting worker that serves
the queue asks the database at once instead of at the next poll. A
worker that serves other queues keeps waiting. A lost notification costs
one poll interval — the row waits in the database either way. The
wake-up exists for pickup latency on a direct Postgres connection;
pgbouncer transaction pooling rejects LISTEN, and there the worker falls
back to the poll floor.

Each attempt runs in a separate job process. A failure in that process
does not stop the worker. ``--concurrency`` says how many job processes a
worker runs at a time; the default of one keeps the worker sequential.

The worker runs periodic maintenance in one separate process with a time limit.
The worker can check running jobs while maintenance runs application callbacks.
One maintenance pass runs for a database at a time. A pass announces itself, and
the other workers then wait one more interval, so the workers share one pass a minute.
"""
from __future__ import annotations

import os
import select
import signal
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import DEFAULT_DB_ALIAS, Error, close_old_connections, connections, transaction

from django_logic.logger import logger
from django_logic.database import set_local_timeouts
from django_logic.background import reporting
#: One channel for every queue. The payload names the queue of the new job,
#: so a worker that does not serve it keeps waiting. A notification without
#: a payload means "every queue"; a worker of an earlier version sends it.
NOTIFY_CHANNEL = 'django_logic_work'

#: A maintenance pass announces itself on this channel.
MAINTENANCE_CHANNEL = 'django_logic_maintenance'

#: The key of the advisory lock that a maintenance pass holds. A lock belongs to one database.
MAINTENANCE_LOCK = 7407430920666744458

#: The floor under LISTEN/NOTIFY: a worker asks the database at least
#: this often even when no notification arrives.
POLL_SECONDS = 5.0

#: The floor while the worker still has attempts running. Shorter than
#: ``POLL_SECONDS``: an attempt that crashes leaves no error on its row,
#: and only the worker can record one.
BUSY_POLL_SECONDS = 1.0

#: Check finished job processes promptly while a full worker waits for a free slot.
CHILD_POLL_SECONDS = 0.01

# Stop claiming when too many error writes are waiting. Running job processes
# can still finish, so the maximum also includes the worker's concurrency.
MAX_PENDING_ACCOUNTING = 1000
ACCOUNTING_RETRIES_PER_PASS = 16
ACCOUNTING_WARNING_SECONDS = 5.0
ACCOUNTING_WARNING_REPEAT_SECONDS = 60.0

#: How often the loop runs maintenance (delayed-job report, cleanup).
SAFETY_NET_SECONDS = 60.0
SAFETY_NET_TIMEOUT_SECONDS = 60.0
# A pass that still runs when the worker is asked to stop gets this long.
SAFETY_NET_STOP_SECONDS = 5.0


def notify_workers(queue_name: str = '') -> None:
    """Tell the listening workers of ``queue_name`` to ask the database now.

    Without a queue name the notification is for every worker. Best effort:
    a lost notification is covered by the poll floor.
    """
    try:
        with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            cursor.execute('SELECT pg_notify(%s, %s)', [NOTIFY_CHANNEL, queue_name])
    except Exception as exc:
        logger.warning('pull: NOTIFY failed (the poll floor covers it): %s', exc)


def claim_next(queues: list[str], *, exclude_pks=()) -> int | None:
    """Return the pk of one claimable row for ``queues``, or ``None``.

    Selecting a job records its start. A stopped worker leaves the job available after a short wait.
    """
    from django_logic.background.safety_nets import _claimable
    from django_logic.background.fairness import claim_fair
    from django_logic.background.models import TransitionMessage

    rows = TransitionMessage.ready_to_start(_claimable(queues))
    if exclude_pks:
        rows = rows.exclude(pk__in=exclude_pks)
    return claim_fair(rows)


def run_once(queues: list[str], *, isolate: bool) -> bool:
    """Claim and execute at most one row. Returns whether one ran.

    With ``isolate=True`` (what the worker loop uses) the attempt runs in
    a forked job process, so a crash — ``os._exit`` in consumer code, a
    segmentation fault, the platform's memory killer — kills the attempt,
    not the worker. The worker records the crash as an error on the row,
    so a crashing attempt gets the same paced, bounded retries as a
    failing one. The call returns only after the failure is recorded,
    so a caller never loses that record.
    """
    from django_logic.background.runner import run_claimed_transition

    pk = claim_next(queues)
    if pk is None:
        return False
    if isolate and hasattr(os, 'fork'):
        attempts: dict[int, _Attempt] = {}
        pending: deque[_Attempt] = deque()
        _start_attempt(pk, attempts, pending=pending)
        while attempts or pending:
            _harvest(attempts, pending, block=True)
    else:
        run_claimed_transition(pk)
    return True


@dataclass
class _Attempt:
    """One job process and any failure the worker still needs to record."""

    # A maintenance pass has no message row.
    pk: int | None
    timeout_seconds: float | None
    deadline: float | None
    killed: bool = False
    exit_code: int | None = None
    next_retry_at: float = 0.0
    deferred_since: float | None = None
    last_deferred_warning: float | None = None
    result_fd: int | None = None
    work_exit_code: int | None = None


@contextmanager
def _supervisor_transaction(alias):
    """Bound database waits so the worker can keep checking job deadlines."""
    with transaction.atomic(using=alias):
        if connections[alias].vendor == 'postgresql':
            with connections[alias].cursor() as cursor:
                set_local_timeouts(cursor, statement_timeout=1000, lock_timeout=100)
        yield


def _hour() -> int:
    return int(time.time() // 3600)


def _start_attempt(pk: int | None, attempts: dict[int, _Attempt], *, pending, queues=(), hourly=False) -> None:
    """Fork one attempt or maintenance pass and track its deadline.

    The worker and the job process must not share a database
    connection — a connection closed (or crashed) on one side poisons
    the other's session. The worker closes every connection before the
    fork; each side then opens its own lazily.
    """
    from django_logic.background.models import TransitionMessage
    from django_logic.background.runner import run_claimed_transition
    from django_logic.conf import job_process_finish

    finish = job_process_finish()
    timeout_seconds = SAFETY_NET_TIMEOUT_SECONDS
    if connections[DEFAULT_DB_ALIAS].vendor != 'postgresql':
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured('Forked job processes require the default PostgreSQL database.')
    if not connections[DEFAULT_DB_ALIAS].get_autocommit():
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured('Start job processes outside a caller transaction.')
    read_fd = write_fd = None
    try:
        if finish is not None:
            read_fd, write_fd = os.pipe()
            os.set_blocking(read_fd, False)
        with _supervisor_transaction(DEFAULT_DB_ALIAS):
            if pk is not None:
                rows = TransitionMessage.objects.filter(pk=pk)
                timeout_seconds = rows.values_list('timeout_seconds', flat=True).first()
        connections.close_all()
        attempt_pid = os.fork()
    except BaseException:
        if read_fd is not None:
            os.close(read_fd)
            os.close(write_fd)
        raise
    if attempt_pid == 0:
        # A platform can send its stop signal to every process. The worker then
        # waits for this job; only the platform's kill ends it early.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if read_fd is not None:
            os.close(read_fd)
        for running in attempts.values():
            if running.result_fd is not None:
                os.close(running.result_fd)
        status = 1
        try:
            if pk is None:
                _run_safety_nets(queues, hourly=hourly)
            else:
                run_claimed_transition(pk)
            status = 0
        except BaseException:
            if pk is None:
                logger.exception('Maintenance process failed. See this traceback before the next maintenance pass.')
            else:
                logger.exception('Job process failed while running job %s. See this traceback before retrying.', pk)
        finally:
            try:
                if finish is not None:
                    reporting.finish_job_process(finish, write_fd, status)
            finally:
                # These connections belong to this job process, not its worker.
                try:
                    connections.close_all()
                except Exception as exc:
                    reporting._warn_connection_cleanup(pk, type(exc).__name__)
                finally:
                    # Cleanup and reporting failures must not replace the job result.
                    # Do not run inherited exit handlers or resend the worker's buffers.
                    os._exit(status)
    if write_fd is not None:
        os.close(write_fd)
    attempts[attempt_pid] = _Attempt(
        pk=pk,
        timeout_seconds=timeout_seconds,
        deadline=(
            None if timeout_seconds is None
            else time.monotonic() + timeout_seconds
        ),
        result_fd=read_fd,
    )


def _read_work_result(attempt: _Attempt) -> None:
    """Once work ends, give report delivery its own deadline and preserve the outcome."""
    if attempt.result_fd is None:
        return
    try:
        result = os.read(attempt.result_fd, reporting.WORK_RESULT.size)
    except BlockingIOError:
        return
    os.close(attempt.result_fd)
    attempt.result_fd = None
    if len(result) == reporting.WORK_RESULT.size:
        attempt.work_exit_code, finished_at = reporting.WORK_RESULT.unpack(result)
        attempt.deadline = finished_at + reporting.FINISH_SECONDS


def _poll_delay(attempts: dict[int, _Attempt], maximum: float) -> float:
    now = time.monotonic()
    for attempt in attempts.values():
        if attempt.killed:
            # Collect a stopped process's exit status before another long wait.
            maximum = min(maximum, 0.01)
        elif attempt.deadline is not None:
            maximum = min(maximum, max(0.0, attempt.deadline - now))
    return maximum


def _stop_overdue(attempts: dict[int, _Attempt]) -> None:
    now = time.monotonic()
    for pid, attempt in attempts.items():
        _read_work_result(attempt)
        if attempt.killed or attempt.deadline is None or now < attempt.deadline:
            continue
        attempt.killed = True
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            # The job process finished between the deadline check and the signal.
            pass


def _finish_attempt(attempt: _Attempt, pending: deque[_Attempt]) -> None:
    _read_work_result(attempt)
    if attempt.result_fd is not None:
        os.close(attempt.result_fd)
        attempt.result_fd = None
    if attempt.work_exit_code is not None:
        attempt.exit_code = attempt.work_exit_code
        attempt.killed = False
    attempt.deadline = None
    if not _try_account(attempt):
        attempt.next_retry_at = time.monotonic() + BUSY_POLL_SECONDS
        pending.append(attempt)


def _retry_accounting(attempts, pending, budget, wait_until):
    # Retry times increase as entries join the queue. Rotating failed writes
    # gives each retained attempt a turn without keeping a recyclable PID.
    while pending and budget:
        now = time.monotonic()
        if pending[0].next_retry_at > now or (wait_until is not None and now >= wait_until):
            break
        _stop_overdue(attempts)
        attempt = pending.popleft()
        if not _try_account(attempt):
            attempt.next_retry_at = time.monotonic() + BUSY_POLL_SECONDS
            pending.append(attempt)
        budget -= 1
    return budget


def _harvest(
    attempts: dict[int, _Attempt], pending: deque[_Attempt], *,
    block: bool, max_wait: float | None = None,
) -> None:
    """Collect process exit statuses, enforce deadlines, and record failures.

    Running job processes are tracked by process ID. Finished processes leave
    that dictionary immediately, even when a database lock delays the record.
    Unsaved failure records keep the message ID and do not count as running jobs.

    A blocking call returns after a process exits or its wait limit passes.
    Each call limits retry work so other jobs can continue.
    """
    wait_until = None if max_wait is None else time.monotonic() + max_wait
    budget = ACCOUNTING_RETRIES_PER_PASS
    while attempts or pending:
        _stop_overdue(attempts)
        budget = _retry_accounting(attempts, pending, budget, wait_until)
        if not attempts and not pending:
            return
        now = time.monotonic()
        remaining = None if wait_until is None else max(0.0, wait_until - now)
        if not attempts:
            if not block or remaining == 0 or budget == 0:
                return
            delay = max(0.0, pending[0].next_retry_at - now)
            time.sleep(delay if remaining is None else min(delay, remaining))
            continue
        next_deadline = min(
            (attempt.deadline for attempt in attempts.values()
             if attempt.deadline is not None and not attempt.killed),
            default=None,
        )
        pid, raw_status = os.waitpid(
            -1, 0 if block and next_deadline is None
            and not pending and wait_until is None
            and not any(item.result_fd is not None for item in attempts.values())
            else os.WNOHANG,
        )
        if pid == 0:
            if not block or remaining == 0 or budget == 0:
                return
            delay = CHILD_POLL_SECONDS if remaining is None else min(CHILD_POLL_SECONDS, remaining)
            time.sleep(_poll_delay(attempts, delay))
            continue
        attempt = attempts.pop(pid, None)
        if attempt is None:
            # Application code can start another process that finishes here.
            continue
        attempt.exit_code = os.waitstatus_to_exitcode(raw_status)
        _finish_attempt(attempt, pending)
        if block:
            return


def _try_account(attempt: _Attempt) -> bool:
    """Record how a finished job process ended. Return whether the write succeeded.

    The write must not raise out of the worker loop: the database that
    refuses it is often the same one whose outage crashed the attempt,
    and a worker that dies here leaves its other attempts running with
    nothing to enforce their ``timeout=``.
    """
    try:
        _account(attempt, attempt.exit_code)
    except Exception as exc:
        cause = exc.__cause__
        if (getattr(cause, 'sqlstate', None)
                or getattr(cause, 'pgcode', None)) == '55P03':
            now = time.monotonic()
            if attempt.deferred_since is None:
                attempt.deferred_since = now
            waited = now - attempt.deferred_since
            if (waited >= ACCOUNTING_WARNING_SECONDS
                    and (attempt.last_deferred_warning is None
                         or now - attempt.last_deferred_warning >= ACCOUNTING_WARNING_REPEAT_SECONDS)):
                logger.warning(
                    'pull: recording the result for TransitionMessage#%s has waited %.1fs '
                    'for a database lock. The worker retains the error and retries; '
                    'check the PostgreSQL lock holder if the wait continues.',
                    attempt.pk, waited,
                    extra={'transition_message_pk': attempt.pk, 'wait_seconds': waited},
                )
                attempt.last_deferred_warning = now
            return False
        logger.error(
            'pull: could not record the result for '
            'TransitionMessage#%s (%s: %s); the worker keeps it and '
            'retries the write.',
            attempt.pk, type(exc).__name__, exc,
        )
        return False
    return True


def _account(attempt: _Attempt, exit_code: int) -> None:
    """Record one error on the row when the attempt did not end cleanly.

    When a job process stops before recording its failure, the worker records
    one error. The job waits for ``TRANSITION_MESSAGE_RETRY_MINUTES`` before
    another attempt. ``TRANSITION_MESSAGE_MAX_ERRORS`` bounds those retries.

    If the exit status shows a process finished on its own, do not record
    a timeout. ``os.kill`` can succeed after a process exits,
    so its result alone does not prove that the process was still running.
    """
    if attempt.pk is None:
        _report_safety_net_result(attempt, exit_code)
        return
    if attempt.killed and exit_code == -signal.SIGKILL:
        _record_attempt_error(
            attempt.pk,
            f'[timeout] the attempt ran past '
            f'timeout={attempt.timeout_seconds}s and was stopped',
        )
        logger.warning(
            f'pull: the attempt for TransitionMessage#{attempt.pk} ran past '
            f'its declared timeout={attempt.timeout_seconds}s and was '
            f'stopped. This counts as one error; the configured retry wait applies.'
        )
        return
    if exit_code == 0:
        return
    if exit_code < 0:
        try:
            signal_name = f' ({signal.Signals(-exit_code).name})'
        except ValueError:
            signal_name = ''
        reason = f'was killed by signal {-exit_code}{signal_name}'
    else:
        reason = f'stopped with exit code {exit_code}; see the worker log'
    _record_attempt_error(attempt.pk, f'[crashed] the job process {reason}')
    logger.warning(
        f'pull: the job process for TransitionMessage#{attempt.pk} {reason}. '
        f'The database released its lock. This counts as one error; the configured retry wait applies.'
    )


def _record_attempt_error(pk: int, message: str) -> None:
    """Record one error on the row — unless the row completed first.

    Another worker on the same queue can claim the row the moment the
    dead attempt's lock is released. Do not wait for that worker: this
    process must still enforce its other attempts' deadlines.
    The conditional update protects a row that already completed.
    """
    from django.db.models import F
    from django.utils import timezone

    from django_logic.background.models import TransitionMessage, db_safe_text

    rows = TransitionMessage.objects.filter(pk=pk)
    with _supervisor_transaction(DEFAULT_DB_ALIAS):
        job = rows.select_for_update(nowait=True).values('pk', 'failure_pending').first()
        now = timezone.now()
        if job and job['failure_pending']:
            rows.filter(is_completed=False).update(
                failure_side_effect_error=db_safe_text(message), modified=now,
            )
            return
        updated = rows.filter(is_completed=False).update(
            errors_count=F('errors_count') + 1,
            last_error_message=db_safe_text(message),
            last_error_dt=now,
            modified=now,
        )
    if not updated:
        logger.info(
            f'pull: TransitionMessage#{pk} completed on another worker '
            f'before the error could be recorded; nothing to record.'
        )


@contextmanager
def _maintenance_pass():
    """Yield whether this process runs the maintenance pass. A pass that finds the lock taken stops.

    The lock needs one transaction that stays open for the whole pass. A second
    connection holds it, and the checks commit their own transactions on the first.
    This lock works with transaction pooling.
    """
    if connections[DEFAULT_DB_ALIAS].vendor != 'postgresql':
        yield True
        return
    from django_logic.background.non_atomic import _job_connection

    with _job_connection() as alias, transaction.atomic(using=alias):
        with connections[alias].cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_xact_lock(%s)', [MAINTENANCE_LOCK])
            mine = cursor.fetchone()[0]
        if mine:
            # The other workers wait one more interval, so a database gets one pass a minute.
            try:
                with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
                    cursor.execute('SELECT pg_notify(%s, %s)', [MAINTENANCE_CHANNEL, ''])
            except Exception as exc:
                logger.warning('pull: the maintenance pass could not announce itself: %s', exc)
        yield mine


def _run_safety_nets(queues=(), *, hourly=False) -> None:
    """Complete jobs at the error limit, report jobs that never started,
    and remove old completed jobs. The worker schedules these checks.

    The first pass of each hour also reports the jobs that still defer after 24 hours.
    """
    from django_logic.background.safety_nets import (
        cleanup_completed_transitions,
        detect_stuck_transitions,
        report_deferring_jobs,
    )

    with _maintenance_pass() as mine:
        if not mine:
            logger.debug('pull: another maintenance pass runs for this database. This pass stops.')
            return
        for step in (
            detect_stuck_transitions,
            *((report_deferring_jobs,) if hourly else ()),
            cleanup_completed_transitions,
        ):
            try:
                step()
            except Exception as exc:
                logger.error('pull: maintenance %s failed: %s',
                             getattr(step, '__name__', step), exc)


def _report_safety_net_result(attempt: _Attempt, exit_code: int) -> None:
    if attempt.killed and exit_code == -signal.SIGKILL:
        logger.warning(
            'pull: maintenance exceeded its %ss limit and was stopped. '
            'Uncompleted rows will be checked on the next pass.',
            attempt.timeout_seconds,
        )
    elif exit_code != 0:
        logger.warning(
            'pull: maintenance stopped with exit code %s. '
            'Uncompleted rows will be checked on the next pass.',
            exit_code,
        )


def _wait_for_queues(queues, timeout: float) -> float | None:
    """Wait until a job arrives for one of ``queues`` or ``timeout`` passes.

    A notification for another queue does not end the wait, so that worker
    selects nothing for it. Return the time when another worker announced a
    maintenance pass during this wait, or ``None``.
    """
    deadline = time.monotonic() + timeout
    maintenance_at = None
    while True:
        heard = _wait_for_work(max(0.0, deadline - time.monotonic()))
        now = time.monotonic()
        # No list: the connection cannot listen, and the poll interval has passed.
        if not isinstance(heard, list):
            return maintenance_at
        if any(channel == MAINTENANCE_CHANNEL for channel, payload in heard):
            maintenance_at = now
        if (not heard or now >= deadline
                or any(channel == NOTIFY_CHANNEL and (not payload or payload in queues) for channel, payload in heard)):
            return maintenance_at


def _wait_for_work(timeout: float) -> list | None:
    """Sleep until a notification arrives or ``timeout`` passes.

    Return the ``(channel, payload)`` pairs that arrived. The list is empty
    after a timeout. The result is ``None`` when the connection cannot listen.

    Holds one LISTEN connection per worker process. ``LISTEN`` lasts for
    the session, so it is issued once per connection, not per wait.
    psycopg 2 and 3 expose notifications differently, so the wait
    branches on the driver: psycopg 2 keeps a ``notifies`` list the
    caller drains after ``select``; psycopg 3 waits inside the
    ``notifies()`` generator. When the connection cannot listen (a
    pooler that rejects LISTEN, a broken socket), the wait degrades to
    a plain sleep and the poll floor carries the loop. Only a database,
    driver or socket error degrades. Anything else is raised, so a
    defect in this function cannot run unseen.
    """
    connection = connections[DEFAULT_DB_ALIAS]
    # The LISTEN and the wait run on the raw connection, so they raise
    # the driver's own errors, not the ones Django wraps. The degraded
    # path names both, and OSError for a socket select cannot wait on.
    cannot_listen = (Error, connection.Database.Error, OSError)
    try:
        connection.ensure_connection()
        raw = connection.connection
        # The flag lives on the Django wrapper. psycopg2's connection is
        # a C type that takes no new attribute, so a flag kept there is
        # lost and the worker listens again on every wait. The flag holds
        # the connection it listened on: a reconnect gives a new object,
        # which listens again on its own session.
        if getattr(connection, '_django_logic_listening', None) is not raw:
            with raw.cursor() as cursor:
                cursor.execute(f'LISTEN {NOTIFY_CHANNEL}')
                cursor.execute(f'LISTEN {MAINTENANCE_CHANNEL}')
            connection._django_logic_listening = raw
        if hasattr(raw, 'poll'):
            # psycopg 2. A notification that arrived during earlier
            # statements already sits in the list, so check it before
            # sleeping on the socket.
            raw.poll()
            if not raw.notifies:
                select.select([raw], [], [], timeout)
                raw.poll()
            heard = [(notification.channel, notification.payload) for notification in raw.notifies]
            del raw.notifies[:]
            return heard
        # psycopg 3 (3.2 or later). The generator returns at the
        # first notification or when the timeout passes, and it
        # consumes what it yields, so nothing accumulates.
        return [
            (notification.channel, notification.payload)
            for notification in raw.notifies(timeout=timeout, stop_after=1)
        ]
    except cannot_listen as exc:
        logger.warning(
            'pull: the notification wait failed (%s); sleeping the poll '
            'interval instead.', exc,
        )
        # Raw driver errors bypass Django's connection error tracking.
        connection.errors_occurred = True
        close_old_connections()
        time.sleep(timeout)


def run_worker(
    queues: list[str], *, forever: bool = True, concurrency: int = 1,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    """The worker loop: fill the free attempt slots from the claimable
    rows, record the results of finished attempts, run maintenance on
    schedule, wait for a notification, repeat.

    ``concurrency`` is how many attempts this worker runs at a time. One
    worker with several slots shares one memory pool and one maintenance
    process; several one-slot workers each reserve memory
    for their heaviest attempt. Every slot holds its own database
    connection while it runs, so size ``concurrency`` against the
    connection cap (see docs/workers.md).

    One additional process runs maintenance with a 60-second limit.
    It does not use an attempt slot. Reserve two connections for it:
    one holds the lock of the pass, and one runs the checks.

    ``forever=False`` drains what is claimable now, waits for the
    attempts it started, runs maintenance, and returns. Tests can use it
    to finish the work currently ready in the selected queues.

    ``stop_requested`` is a callable that the loop asks before it takes
    new work. Once it returns true, the worker starts nothing new, waits
    for its running jobs, and returns. A maintenance pass that still runs
    gets ``SAFETY_NET_STOP_SECONDS``; the next pass repeats its work.
    ``dl_worker`` sets it from SIGTERM, so a deploy lets a running job finish.
    """
    logger.info(
        'pull worker starting: queues=%s, attempts at a time=%s',
        ','.join(queues), concurrency,
    )
    attempts: dict[int, _Attempt] = {}
    pending: deque[_Attempt] = deque()
    last_safety_net = None
    last_report_hour = None
    stop_requested = stop_requested or (lambda: False)
    while True:
        if stop_requested():
            logger.info(
                'pull worker stopping: it takes no new job and waits for %s running job(s)',
                sum(attempt.pk is not None for attempt in attempts.values()),
            )
            limit = time.monotonic() + SAFETY_NET_STOP_SECONDS
            for attempt in attempts.values():
                if attempt.pk is None and attempt.deadline > limit:
                    attempt.deadline = limit
                    attempt.timeout_seconds = SAFETY_NET_STOP_SECONDS
            while attempts or pending:
                _harvest(attempts, pending, block=True, max_wait=BUSY_POLL_SECONDS)
            logger.info('pull worker stopped')
            return
        claimed_any = False
        try:
            while (not stop_requested()
                   and sum(attempt.pk is not None for attempt in attempts.values()) < concurrency
                   and len(pending) < MAX_PENDING_ACCOUNTING):
                # A large capacity setting must not postpone checks on jobs
                # already running while the worker fills its other slots.
                _stop_overdue(attempts)
                try:
                    pk = claim_next(
                        queues,
                        exclude_pks=[attempt.pk for attempt in attempts.values()
                                     if attempt.pk is not None] + [attempt.pk for attempt in pending],
                    )
                except Error as exc:
                    cause = exc.__cause__ or exc
                    code = getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None)
                    reason = getattr(getattr(cause, 'diag', None), 'message_primary', None)
                    if code != '57014' or reason != 'canceling statement due to statement timeout':
                        raise
                    logger.warning(
                        'Job selection exceeded its database time limit; '
                        'the worker will retry.'
                    )
                    close_old_connections()
                    break
                # A stop request can arrive during the claim. The job stays
                # ready for another worker.
                if pk is None or stop_requested():
                    break
                _start_attempt(pk, attempts, pending=pending)
                claimed_any = True
        except Exception as exc:
            # The worker must keep checking running jobs and recording failures.
            # The wait below limits retries when the database remains unavailable.
            logger.error(
                'pull: could not start an attempt (%s: %s). The worker '
                'still checks running jobs and records failures.',
                type(exc).__name__, exc,
            )
            close_old_connections()
        if stop_requested():
            continue
        # A full worker still checks deadlines and schedules maintenance.
        before_harvest = len(attempts) + len(pending)
        before_children = len(attempts)
        _harvest(attempts, pending, block=False)
        harvested = (len(attempts) < before_children
                     or len(attempts) + len(pending) < before_harvest)
        now = time.monotonic()
        safety_net_running = any(attempt.pk is None for attempt in attempts.values())
        if (not stop_requested() and not safety_net_running
                and (last_safety_net is None or forever or claimed_any)
                and (last_safety_net is None or now - last_safety_net >= SAFETY_NET_SECONDS)):
            hour = _hour()
            try:
                _start_attempt(None, attempts, pending=pending, queues=queues, hourly=hour != last_report_hour)
                last_report_hour = hour
            except Exception as exc:
                logger.error('pull: could not start maintenance: %s', exc)
                close_old_connections()
            last_safety_net = now
        if claimed_any or harvested:
            continue
        full = sum(attempt.pk is not None for attempt in attempts.values()) >= concurrency
        if (attempts or pending) and (full or not forever or len(pending) >= MAX_PENDING_ACCOUNTING):
            # Finished job processes do not notify PostgreSQL. A full worker waits for
            # them directly, but returns in time to schedule maintenance.
            max_wait = None
            if forever:
                max_wait = BUSY_POLL_SECONDS
                if not safety_net_running:
                    max_wait = min(max_wait, max(
                        0.0, last_safety_net + SAFETY_NET_SECONDS - time.monotonic(),
                    ))
            _harvest(attempts, pending, block=True, max_wait=max_wait)
            continue
        if not forever:
            return
        # A shorter wait while attempts run: an attempt that crashes leaves
        # no error on its row, and the row is claimable the moment its lock
        # dies, so the worker should not sit out a full poll interval
        # before recording it.
        delay = BUSY_POLL_SECONDS if attempts or pending else POLL_SECONDS
        if pending:
            delay = min(delay, max(0.0, pending[0].next_retry_at - time.monotonic()))
        maintenance_at = _wait_for_queues(queues, _poll_delay(attempts, delay))
        if maintenance_at is not None:
            # Another worker runs the maintenance pass of this interval and of this hour.
            last_safety_net = maintenance_at
            last_report_hour = _hour()
