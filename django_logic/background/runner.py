"""Worker execution of a background transition.

``run_background_transition(transition_message_id)`` owns a single attempt at executing
a durable background transition. It runs the same way in:

* the pull worker loop (:mod:`django_logic.background.pull`), and
* inline execution, directly after enqueue in the same process.

Default atomic execution:

1. One ``atomic`` block that:

   * locks the TransitionMessage row with ``select_for_update(nowait=True)``
     (another worker already holds it → raise ``OperationalError`` →
     caller exits silently),
   * restores the instance + transition,
   * verifies the instance is still in the state enqueue left behind
     (the *state guard*). On a mismatch the row completes as superseded
     and the side-effects are skipped, so a manual fix is never
     overwritten,
   * runs each side-effect in order **inside a savepoint**, so a failed
     attempt rolls back every side-effect write. The savepoint also
     keeps the outer transaction healthy when a side-effect raises
     ``DatabaseError``, so the error bookkeeping below still runs,
   * on success, writes the ``target`` state (when one is declared)
     and marks the TransitionMessage completed,
   * on ``Defer``, saves the next eligible time without counting an error,
   * on other failures, records the error and retries unless it is permanent or the error allowance is exhausted.
     Terminal failure checks the business state under its lock before writing ``failed_state`` and completing the job.

2. After the atomic block (best-effort):

   * success callbacks (success path), or
   * failure callbacks (terminal-failure path).

``atomic=False`` declarations use :mod:`django_logic.background.non_atomic`
to preserve provider receipts without an enclosing model transaction.

Side-effect exceptions re-raise out of ``run_background_transition``
only in **inline execution**, so inline callers and tests can ``assertRaises``
directly. In **Pull mode** the runner swallows them once it has
recorded the outcome on the row (``errors_count`` + ``last_error``, or
``failed_state`` + completion). The claim's retry wait owns retries;
re-raising out of the worker loop would only add noise.
"""
from __future__ import annotations

import importlib
import re
from datetime import timedelta
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from django.apps import apps
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, OperationalError, connections, router, transaction
from django.db.models import Q
from django.utils import timezone

from django_logic import conf
from django_logic.background.context import JobContextError, restored_job_context
from django_logic.background.exceptions import _RecordedFailure, _RestoreError
from django_logic.background.models import JobStateResult, TransitionMessage, _TEXT_LIMIT, db_safe_text
from django_logic.background.observability import set_sentry_context
from django_logic.background.serializers import deserialize_kwargs
from django_logic.background.transitions import BackgroundTransition
from django_logic.commands import _command_name, _run_in_savepoint, write_failed_state
from django_logic.database import limited_lock_wait
from django_logic.logger import TransitionEventType, _running_job_attempt, transition_logger
from django_logic.process import _iter_process_tree, _transition_context
from django_logic.state import ROW_LOCK_WAIT_SECONDS


@dataclass
class _JobActions:
    pk: int
    state_key: str | None = None
    wrote_result: bool = False  # A savepoint may have rolled the write back.

    def remember_result(self, state):
        using = state.instance._state.db or DEFAULT_DB_ALIAS
        if using == DEFAULT_DB_ALIAS and self.state_key == state.instance_key:
            # This write must commit or roll back with the nested action's business state.
            column = state.instance._meta.get_field(state.field_name)
            JobStateResult.objects.using(using).update_or_create(
                job_id=self.pk, defaults={'value': column.value_to_string(state.instance)},
            )
            self.wrote_result = True


def _selected_state(message, state):
    job = _active_job.get()
    # Only a previous attempt or a nested write in this attempt can have left a decision.
    if job is not None and job.pk == message.pk and message.start_attempt_count == 1 and not job.wrote_result:
        return None
    stored = (JobStateResult.objects.using(message._state.db).filter(job_id=message.pk)
              .values_list('value', flat=True).first())
    return state.instance._meta.get_field(state.field_name).to_python(stored) if stored is not None else None


_active_job = ContextVar('django_logic_active_job', default=None)


@dataclass
class _Outcome:
    """What the worker's atomic block produced — drives best-effort hooks."""

    terminal: bool  # Work is done (target, failed, or nothing to run)
    succeeded: bool
    exception: BaseException | None = None
    transition: BackgroundTransition | None = None
    state_obj: Any = None
    kwargs: dict | None = None
    failure_pending: bool = False


def run_background_transition(transition_message_id: int) -> None:
    """Run a single attempt at the transition identified by ``transition_message_id``.

    Designed to be call-compatible from both the pull worker loop and an
    inline sync dispatcher.
    """
    rows = TransitionMessage.objects.filter(pk=transition_message_id, is_completed=False).filter(
        Q(eligible_at__isnull=True) | Q(eligible_at__lte=timezone.now()))
    if TransitionMessage.claim_start(TransitionMessage.ready_to_start(rows)) is not None:
        run_claimed_transition(transition_message_id)


def run_claimed_transition(transition_message_id):
    with ExitStack() as stack:
        try:
            stack.enter_context(restored_job_context(transition_message_id))
        except JobContextError as error:
            _record_context_failure(transition_message_id, error)
            if conf.sync_mode():
                raise
            return
        return _run_background_transition(transition_message_id)


def _run_background_transition(transition_message_id):
    token = _running_job_attempt.set(True)
    job_token = _active_job.set(_JobActions(transition_message_id))
    try:
        outcome = _run_atomic(transition_message_id)
        if isinstance(outcome, _NonAtomicAttempt):
            from django_logic.background.non_atomic import run_non_atomic
            outcome = run_non_atomic(transition_message_id)
        if outcome.failure_pending:
            # The failure decision has committed. A stopped handler must not repeat business work.
            _finalize_stuck_attempt(
                transition_message_id, exception=outcome.exception, measure_duration=True,
            )
    except _NothingToDo:
        return
    finally:
        _active_job.reset(job_token)
        _running_job_attempt.reset(token)

    # Best-effort hooks after the transaction commits.
    if outcome.terminal and outcome.succeeded and outcome.transition is not None:
        _run_success_hooks(outcome)
    elif outcome.terminal and not outcome.succeeded and outcome.transition is not None:
        _run_failure_callbacks(
            outcome.transition, outcome.state_obj,
            outcome.kwargs, outcome.exception,
        )

    if outcome.exception is not None:
        # Inline execution raises the error so the caller and tests can react.
        # Pull mode must NOT re-raise. The outcome is already recorded on
        # the row and the claim's retry wait owns retries; re-raising out
        # of the worker loop would only add noise.
        if conf.sync_mode():
            raise outcome.exception


class _NonAtomicAttempt:
    """Run this declaration without an enclosing model transaction."""


class _NothingToDo(Exception):
    """Internal signal: the row is already completed, missing, or locked
    by another worker. Caller should exit silently."""


UNRESTORABLE_MARKER = '[unrestorable]'


def finalize_stuck_attempt(transition_message_id: int) -> bool:
    """Force a stuck (``errors_count >= MAX_ERRORS``, uncompleted) row
    into a terminal state (``failed_state`` + ``mark_as_completed``).

    Called by ``detect_stuck_transitions``. If a worker holds the row we exit
    silently, because the running attempt finalizes it on its own. Otherwise we
    restore the transition, run the terminal-failure steps, and mark the row
    completed.

    Returns True if the row was finalized, False if skipped.
    """
    with ExitStack() as stack:
        try:
            stack.enter_context(restored_job_context(transition_message_id))
        except JobContextError as error:
            if isinstance(error.__cause__, DatabaseError):
                # A temporary context lookup failure must not discard required business recording.
                raise
            return _record_context_failure(transition_message_id, error, finalizing=True)
        return _finalize_stuck_attempt(transition_message_id)


def _record_context_failure(transition_message_id, error, *, finalizing=False):
    """Record adapter failure without running application code in the wrong context."""
    with transaction.atomic():
        try:
            job = TransitionMessage.objects.select_for_update(nowait=True).get(
                pk=transition_message_id, is_completed=False,
            )
        except (TransitionMessage.DoesNotExist, OperationalError):
            return False
        if finalizing:
            _complete_restore_failure(job, error, earlier_error=job.last_error_message)
            return True
        return _handle_restore_failure(job, error).terminal


def _finalize_stuck_attempt(transition_message_id, *, exception=None, measure_duration=False):
    """Complete a failed job. A job process passes its own ``exception``. Maintenance passes none."""
    hooks = None
    with transaction.atomic():
        rows = TransitionMessage.objects.filter(pk=transition_message_id, is_completed=False)
        try:
            if (exception is not None and ROW_LOCK_WAIT_SECONDS > 0
                    and connections[DEFAULT_DB_ALIAS].vendor == 'postgresql'):
                # Another connection can hold this job for a moment to check its queue.
                # The job process waits for its own job, as a state change waits for a business row.
                with limited_lock_wait(DEFAULT_DB_ALIAS, ROW_LOCK_WAIT_SECONDS):
                    transition_message = rows.select_for_update().get()
            else:
                transition_message = rows.select_for_update(nowait=True).get()
        except TransitionMessage.DoesNotExist:
            return False
        except OperationalError:
            transition_logger.debug(
                'TransitionMessage#%s: another connection holds the job. A later maintenance pass completes it.',
                transition_message_id,
            )
            return False

        if transition_message.eligible_at is not None and transition_message.eligible_at > timezone.now():
            return False

        reason = (
            'The job failed, and no job process saved its required failure record.'
            if transition_message.failure_pending else
            f'The job reached the limit of {conf.max_errors()} errors, and no job process completed it.'
        )
        # Build an exception from the stored last_error_message so the failure
        # callbacks see the same kind of error the last attempt would have
        # passed them.
        err = exception if exception is not None else _RecordedFailure(
            transition_message.last_error_message or 'The job process stopped before recording its result.',
            transition_message.failure_types,
        )
        hooks = _finalize_stuck_row(transition_message, err, measure_duration=measure_duration)

    if exception is None and transition_message.is_completed:
        # A job process completes its own failure without this line, so each line names a job that needed help.
        transition_logger.warning(
            'Maintenance completed TransitionMessage#%s (%s#%s %s, queue %s) as %s. %s Last error: %r',
            transition_message.pk, transition_message.recorded_model_label, transition_message.instance_id,
            transition_message.transition_name, transition_message.queue_name, transition_message.completion_kind,
            reason, transition_message.last_error_message,
        )
    # Run failure_callbacks after the atomic commits (best-effort).
    if hooks is not None:
        _run_failure_callbacks(*hooks)
    return transition_message.is_completed


def _finalize_stuck_row(
    transition_message: TransitionMessage,
    exception: BaseException,
    *, measure_duration=False,
):
    """Complete a failed job during maintenance.

    Must run inside the caller's atomic block, with the row already locked.
    It restores the transition, applies the state guard, and ends in the
    same shared completion as the worker attempt path
    (``_complete_terminal_failure``).

    If the transition cannot be restored, because the model is uninstalled or
    the transition was renamed, we still mark the row completed so retries
    stop. The failed_state write is skipped: there is nothing to write it on.

    Returns the ``(transition, state, kwargs, exception)`` tuple the caller
    needs to run ``failure_callbacks`` *after* its atomic block commits, so
    the callbacks do not run while the row lock is held. Returns ``None`` when
    the row could not be restored and there is nothing to call.
    """
    try:
        # In a savepoint: _restore reads the instance, and restore_user reads
        # the user table. A DatabaseError there would break the caller's
        # transaction and take the completion below down with it.
        with transaction.atomic():
            _, process, transition = _restore(transition_message)
    except DatabaseError:
        # A database outage does not establish that the business record is missing.
        raise
    except Exception as exc:
        if transition_message.failure_pending:
            _retry_failure_record(transition_message, exc)
            return None
        _complete_restore_failure(transition_message, exc)
        return None

    if transition_message.failure_pending and transition._required_failure_recorder is None:
        _retry_failure_record(
            transition_message,
            RuntimeError('The required record_failure function is missing from this application version.'),
        )
        return None

    kwargs, decode_error = _decode_kwargs(transition_message)
    if transition._required_failure_recorder is not None and decode_error is not None:
        if isinstance(decode_error, DatabaseError):
            raise decode_error
        _complete_restore_failure(
            transition_message,
            _RestoreError(f'Saved arguments or user could not be restored: {type(decode_error).__name__}: {decode_error}'),
            earlier_error=transition_message.last_error_message,
        )
        return None
    if isinstance(decode_error, _RestoreError):
        _complete_restore_failure(transition_message, decode_error, earlier_error=transition_message.last_error_message)
        return None
    if decode_error is not None:
        # kwargs that no longer decode must not block the finalization:
        # failed_state and the completion still land, so retries stop.
        transition_logger.warning(
            f'detect_stuck: TransitionMessage#{transition_message.pk} kwargs failed to decode '
            f'({type(decode_error).__name__}: {decode_error}); finalizing with empty kwargs.'
        )
    state = process.state

    if transition._required_failure_recorder is not None:
        if not transition_message.failure_pending and transition_message.errors_count < conf.max_errors():
            return None
        return _record_required_failure(
            transition_message, transition, state, kwargs, exception,
            measure_duration=measure_duration,
        )

    # A maintenance finalization is not a worker attempt. started_at belongs to
    # the abandoned attempt, so measuring from it would inflate duration_ms.
    return _complete_terminal_failure(
        transition_message, transition, state, kwargs, exception,
        prefix='detect_stuck:',
        consequence='Completing the row anyway so it stops retrying.',
        measure_duration=False,
    )


def _failure_type_names(error):
    """Name the class of a failure and its base classes. A recorded failure carries its saved names."""
    if isinstance(error, _RecordedFailure):
        return list(error.type_names)
    return [f'{cls.__module__}.{cls.__qualname__}' for cls in type(error).__mro__ if issubclass(cls, BaseException)]


def _mark_failure_pending(job, error=None):
    job.failure_pending = True
    fields = ['failure_pending', 'modified']
    if error is not None:
        job.failure_types = _failure_type_names(error)
        fields.append('failure_types')
    job.save(using=job._state.db, update_fields=fields)


_FAILURE_RECORD_ATTEMPT = re.compile(r'record_failure \(attempt (\d+), first failure ([^)]+)\): ')


def _retry_failure_record(job, error):
    """Keep the job for another attempt of its failure record. Only the first failure is an ERROR."""
    earlier = _FAILURE_RECORD_ATTEMPT.match(job.failure_side_effect_error)
    attempt = int(earlier[1]) + 1 if earlier else 1
    first_failure = earlier[2] if earlier else timezone.now().isoformat(timespec='seconds')
    # The saved note carries the count to the next maintenance process.
    job.record_failure_side_effect_error(
        error, label=f'record_failure (attempt {attempt}, first failure {first_failure})',
    )
    job.eligible_at = timezone.now() + timedelta(minutes=conf.retry_minutes())
    job.deferral_reason = 'Waiting to record the required business failure.'
    job.save(using=job._state.db, update_fields=['eligible_at', 'deferral_reason', 'modified'])
    if attempt == 1:
        transition_logger.error(
            'Background job %s could not record its required business failure: %s: %s. '
            'Maintenance tries the record again and does not repeat the business work. '
            'The record accepts no other transition of this process until the failure record is saved.',
            job.pk, type(error).__name__, error, exc_info=error,
        )
    else:
        transition_logger.warning(
            'Background job %s still cannot record its required business failure: %s: %s. '
            'This is attempt %s. The first attempt failed at %s.',
            job.pk, type(error).__name__, error, attempt, first_failure,
        )


def _record_required_failure(job, transition, state, kwargs, exception, *, measure_duration):
    """Save the application outcome and failed job together, or leave both for recovery."""
    _mark_failure_pending(job)
    using = job._state.db or DEFAULT_DB_ALIAS

    def record():
        if using != DEFAULT_DB_ALIAS or state.instance._state.db != DEFAULT_DB_ALIAS:
            raise RuntimeError('record_failure requires business writes and the job on the default database.')
        with state.protected():
            state.instance.refresh_from_db(using=using)
            selected = _selected_state(job, state)
            matches, expected, current = _state_guard_matches(transition, state, selected)
            if not matches:
                job.mark_as_superseded(
                    f'[superseded] failure recording expected {expected}, found {current!r}. '
                    'The business state changed; the required failure function was not run.'
                )
                return None
            def apply():
                # Ordinary transition checks see the failed job in the same transaction.
                _finish_failed_job(job, exception, measure_duration=measure_duration)
                token = _transition_context.set({'tr_id': kwargs.get('tr_id'), 'root_id': kwargs.get('root_id')})
                job_token = _active_job.set(None)
                try:
                    transition._required_failure_recorder(state.instance, exception=exception, **kwargs)
                finally:
                    _active_job.reset(job_token)
                    _transition_context.reset(token)
                return (transition, state, kwargs, exception)

            # Detect a suppressed database error before the protecting transaction can discard it silently.
            return _run_in_savepoint(using, apply)

    try:
        return _run_in_savepoint(using, record)
    except Exception as error:
        # Completion and required writes rolled back; keep the original failure decision and reason.
        job.refresh_from_db(using=using)
        _retry_failure_record(job, error)
        return None


def _complete_terminal_failure(
    transition_message: TransitionMessage,
    transition,
    state,
    kwargs: dict,
    exception: BaseException,
    *,
    prefix: str,
    consequence: str,
    measure_duration: bool,
    using=None,
):
    """Complete a failed job after checking the business row under its lock.

    A newer business state wins. If its state cannot be checked under the
    bounded lock, record that problem and complete the failed job without changing
    the business state or running failure callbacks. A rejected state write
    after the check still preserves the existing callback behavior.

    Returns the ``(transition, state, kwargs, exception)`` tuple the
    caller needs to run ``failure_callbacks`` after its atomic block
    commits and the row lock is released, or ``None`` when callbacks must
    not run.
    """
    try:
        # A failed business-row check must not discard the job's recorded error.
        with transaction.atomic(using=using or state.instance._state.db or DEFAULT_DB_ALIAS), state.protected():
            selected = _selected_state(transition_message, state)
            matches, expected, current = _state_guard_matches(transition, state, selected)
            write_error = None
            if matches and selected is not None:
                setattr(state.instance, state.field_name, current)
            elif matches and transition.failed_state:
                write_error = write_failed_state(
                    state, transition.failed_state,
                    prefix=prefix, consequence=consequence, using=using,
                )
    except Exception as error:
        transition_message.record_failure_side_effect_error(
            error, label='failed_state protection',
        )
        transition_logger.warning(
            f'{prefix} Completing the failed job without changing the business '
            f'state or running failure callbacks because its state could not '
            f'be checked under the row lock: {type(error).__name__}: {error}'
        )
        _finish_failed_job(transition_message, exception, measure_duration=measure_duration)
        return None
    if not matches:
        note = (
            f'[superseded] {prefix} failure completion: expected {expected}, '
            f'found {current!r}. The business state changed, so failed_state '
            f'and failure callbacks are skipped. Earlier error: '
            f'{transition_message.last_error_message or "(none recorded)"}'
        )
        transition_logger.warning(note)
        transition_message.mark_as_superseded(note)
        return None
    if write_error is not None:
        transition_message.record_failure_side_effect_error(
            write_error, label='failed_state write')
    _finish_failed_job(transition_message, exception, measure_duration=measure_duration)
    return (transition, state, kwargs, exception)


def _finish_failed_job(job, error, *, measure_duration):
    # Every failed job saves the class names of its last failure. Maintenance reads them when no exception object exists.
    job.failure_types = _failure_type_names(error)
    job.mark_as_completed(measure_duration=measure_duration, ended_in_failure=True)
    fields = {
        'job_failure': 'final', 'job_model': job.recorded_model_label,
        'job_process': job.process_name, 'job_transition': job.transition_name,
        'failure_type': type(error), 'failure_types': job.failure_types,
    }

    def log_failure():
        transition_logger.info(
            'Background job %s.%s.%s finished in failure (%s).',
            fields['job_model'], fields['job_process'], fields['job_transition'],
            fields['failure_types'][0] if fields['failure_types'] else 'no exception class', extra=fields,
        )

    transaction.on_commit(log_failure, using=job._state.db, robust=True)


def _run_failure_callbacks(transition, state, kwargs, exception) -> None:
    """Run a terminal row's ``failure_callbacks`` after its execution block exits.

    Pull workers have committed by this point. Inline callers may still hold an outer transaction.

    Restoration failures and jobs whose business state cannot be checked do not run these callbacks.
    ``Callbacks.execute`` already swallows ordinary exceptions; this guard also covers a malformed hook list.
    """
    kwargs = kwargs or {}
    token = _transition_context.set({'root_id': kwargs.get('root_id'), 'tr_id': kwargs.get('tr_id')})
    try:
        transition.failure_callbacks.execute(
            state, exception=exception, **(kwargs or {})
        )
    except Exception as e:
        transition_logger.error(
            f'{(kwargs or {}).get("tr_id")} failure_callbacks failed '
            f'(best-effort, swallowed): {e}',
            exc_info=True,
        )
    finally:
        _transition_context.reset(token)


def _run_atomic(transition_message_id: int) -> _Outcome | _NonAtomicAttempt:
    """Run an atomic declaration, or return the explicit non-atomic choice.

    Default execution uses one atomic block. Read it top to bottom:

    lock the row -> decode the saved kwargs -> restore the instance and
    its transition -> stop if something else moved the instance -> run
    the side-effects and the target write in one savepoint -> account
    the result on the row.

    Invariant: everything that must survive together lives inside this
    atomic block — row lock, side-effects, the target state write, and
    either mark_as_completed (on success / terminal failure) or the
    errors_count increment (on retryable failure). The same transaction
    completes a job whose model or transition no longer exists.

    The start times and attempt count are deliberate exceptions.
    Other connections must see them while the attempt runs.
    They must survive a rollback, so the caller commits them before this block opens.
    """
    with transaction.atomic():
        transition_message = _lock_uncompleted_row(transition_message_id)

        # Per-transition monitoring identity (Sentry transaction name + tags);
        # best-effort, no-op without sentry-sdk. See observability.py.
        set_sentry_context(transition_message)

        kwargs, decode_error = _decode_kwargs(transition_message)
        if isinstance(decode_error, _RestoreError):
            return _handle_restore_failure(transition_message, decode_error)

        restored, restore_error = _restore_for_attempt(transition_message)
        if restore_error is not None:
            return _handle_restore_failure(transition_message, restore_error)
        instance, process, transition = restored
        _active_job.get().state_key = process.state.instance_key
        if not transition.atomic:
            return _NonAtomicAttempt()
        state = process.state

        try:
            with state.protected() if (transition.target is not None or transition.failed_state) else nullcontext():
                return _run_atomic_state(transition_message, transition, state, instance, kwargs, decode_error)
        except Exception as error:
            return _handle_failure(transition_message, transition, state, kwargs, error)


def _run_atomic_state(transition_message, transition, state, instance, kwargs, decode_error):
    superseded = _superseded_outcome(
        transition_message, transition, state, kwargs
    )
    if superseded is not None:
        return superseded

    token = _transition_context.set(
        {
            'root_id': kwargs.get('root_id'),
            'tr_id': kwargs.get('tr_id'),
        }
    )
    try:
        transition_logger.debug(
            '%s Execute Start %s %s queue=%s',
            kwargs.get('tr_id'), transition.action_name, state.instance_key, transition_message.queue_name,
        )
        if decode_error is not None:
            return _handle_failure(
                transition_message, transition, state, kwargs, decode_error
            )
        source = state.get_state()

        def execute_and_complete():
            _execute_attempt(instance, transition, state, kwargs)
            with state.protected():
                return _complete_after_side_effects(transition_message, transition, state, kwargs, source)
        try:
            return _run_in_savepoint(
                instance._state.db or DEFAULT_DB_ALIAS, execute_and_complete,
            )
        except Exception as error:
            transition_message.refresh_from_db(using=transition_message._state.db)
            instance.refresh_from_db(using=instance._state.db, fields=[state.field_name])
            return _handle_failure(
                transition_message, transition, state, kwargs, error
            )
    finally:
        _transition_context.reset(token)


def _lock_uncompleted_row(transition_message_id: int, *, using=None) -> TransitionMessage:
    """Lock the row for this attempt, or raise ``_NothingToDo``.

    Already completed / missing, and held by another worker, are the
    documented exit-silently cases: the row stays claimable and a later
    claim retries it, so nothing is lost by skipping.
    """
    try:
        message = (
            # A non-atomic job may insert its state decision on its separate business connection.
            # The weaker PostgreSQL lock allows that foreign key while excluding other workers.
            TransitionMessage.objects.using(using)
            .select_for_update(nowait=True, no_key=True)
            .filter(Q(eligible_at__isnull=True) | Q(eligible_at__lte=timezone.now()))
            .get(pk=transition_message_id, is_completed=False, failure_pending=False)
        )
    except TransitionMessage.DoesNotExist as exc:
        transition_logger.info(
            f'TransitionMessage#{transition_message_id} already completed or missing; '
            f'nothing to do'
        )
        raise _NothingToDo() from exc
    except OperationalError as exc:
        transition_logger.info(
            f'TransitionMessage#{transition_message_id} locked by another worker; '
            f'skipping this attempt'
        )
        raise _NothingToDo() from exc

    return message


def _decode_kwargs(transition_message) -> 'tuple[dict, BaseException | None]':
    """Decode the kwargs saved at enqueue. Returns ``(kwargs, error)``.

    A decode failure counts like any other attempt failure. Raised here it
    would escape before record_error, leaving errors_count at 0, and
    the claim filter would offer the row to workers forever. So we
    return the error and the caller passes it to _handle_failure once the
    row is restored. The savepoint keeps the outer transaction healthy when
    the failure is a DatabaseError, so the error bookkeeping still runs.
    """
    try:
        with transaction.atomic():
            kwargs = deserialize_kwargs(transition_message.kwargs)
    except Exception as exc:
        return {'context': {}}, exc
    # Mirror the synchronous path (Transition._init_transition_context):
    # side-effects/callbacks may read a framework-provided ``context``
    # dict. serialize_kwargs drops it at enqueue, so rebuild it here —
    # otherwise a side-effect declared as ``def fn(instance, context,
    # **kwargs)`` works synchronously but raises in background mode.
    kwargs.setdefault('context', {})
    kwargs['owning_process_class'] = transition_message.owning_process_class
    return kwargs, None


def _restore_for_attempt(transition_message):
    """Rebuild ``(instance, process, transition)`` from the row.

    Return ``(triple, None)`` on success or ``(None, error)`` on failure.
    The caller records the outcome while it still holds the job row.
    """
    try:
        # In a savepoint for the same reason as the decode: _restore reads
        # the instance and (for user kwargs) the user table, so a
        # DatabaseError must break only the savepoint. Otherwise the error
        # bookkeeping cannot run.
        with transaction.atomic():
            return _restore(transition_message), None
    except Exception as exc:
        # Missing declarations complete immediately. Other restore failures
        # count toward the configured error allowance and can retry.
        return None, exc


def _superseded_outcome(
    transition_message, transition, state, kwargs, *, after_side_effects=False, selected=None,
) -> '_Outcome | None':
    """The state guard: stop if something else moved the instance.

    The worker restores the transition by name. Check the saved business
    state so pending work cannot overwrite a later change or manual correction.

    Returns the superseded ``_Outcome``, or ``None`` when the state still
    matches and the attempt should proceed.
    """
    if not after_side_effects:
        selected = _selected_state(transition_message, state)
    matches, expected, current = _state_guard_matches(transition, state, selected)
    if matches:
        if selected is not None:
            setattr(state.instance, state.field_name, current)
        return None
    skipped = (
        'Final state write skipped; earlier side effects may have completed.'
        if after_side_effects else 'Side-effects skipped.'
    )
    note = (
        f'[superseded] worker state guard: expected {expected}, '
        f'found {current!r} — the instance was moved by something '
        f'else while this transition was pending. {skipped} '
        f'The external state change wins.'
    )
    transition_logger.warning(
        '%s TransitionMessage#%s %s %s: %s',
        kwargs.get('tr_id'), transition_message.pk, transition.action_name, state.instance_key, note,
    )
    transition_message.mark_as_superseded(note)
    return _Outcome(terminal=True, succeeded=False)


def _complete_after_side_effects(transition_message, transition, state, kwargs, source, *, using=None):
    """With the business row locked, preserve an explicit result or apply the expected target."""
    selected = _selected_state(transition_message, state)
    superseded = _superseded_outcome(
        transition_message, transition, state, kwargs, after_side_effects=True, selected=selected,
    )
    if superseded is not None:
        return superseded
    if transition.target is not None and selected is None:
        database = {'using': using} if using is not None else {}
        state.set_state(transition.target, **database)
        transition_logger.debug('%s %s %s', kwargs.get('tr_id'), TransitionEventType.SET_STATE.value, transition.target)
    return _handle_success(transition_message, transition, state, kwargs, source)


def _execute_attempt(instance, transition, state, kwargs):
    """Isolate required work so a suppressed database error cannot appear successful."""
    def run_commands():
        for command in transition.side_effects.commands:
            transition_logger.debug(
                '%s %s %s', kwargs.get('tr_id'), TransitionEventType.SIDE_EFFECT.value, _command_name(command),
            )
            command(instance, **kwargs)

    _run_in_savepoint(instance._state.db or DEFAULT_DB_ALIAS, run_commands)


def _handle_restore_failure(
    transition_message: TransitionMessage, error: BaseException,
) -> _Outcome:
    """Complete missing work, or count a temporary restore failure for retry."""
    if isinstance(error, _RestoreError):
        _complete_restore_failure(transition_message, error)
        return _Outcome(terminal=True, succeeded=False)

    transition_message.record_error(error)
    transition_logger.error(
        f'TransitionMessage#{transition_message.pk} restore raised '
        f'{type(error).__name__}: {error}',
        exc_info=(type(error), error, error.__traceback__),
        extra={'job_failure': 'attempt'},
    )
    if transition_message.errors_count < conf.max_errors():
        return _Outcome(terminal=False, succeeded=False, exception=error)

    _complete_restore_failure(transition_message, error)
    return _Outcome(terminal=True, succeeded=False, exception=error)


def _complete_restore_failure(transition_message, error, *, earlier_error=None):
    note = str(error) or 'restore failed'
    if isinstance(error, (_RestoreError, JobContextError)):
        note = f'{UNRESTORABLE_MARKER} {note}'
    note = db_safe_text(note)
    if earlier_error:
        # Keep both causes visible even when either error contains a large response.
        earlier_note = db_safe_text(f'. Earlier error: {earlier_error}')[:_TEXT_LIMIT // 2]
        note = note[:_TEXT_LIMIT - len(earlier_note)] + earlier_note
    transition_message.last_error_message = note
    transition_message.last_error_dt = timezone.now()
    transition_message.save(
        using=transition_message._state.db,
        update_fields=['last_error_message', 'last_error_dt', 'modified'],
    )
    _finish_failed_job(transition_message, error, measure_duration=False)
    transition_logger.error(
        f'TransitionMessage#{transition_message.pk} cannot be restored: {error}. '
        'The job is completed as failed. Business state is unchanged. '
        'Check the saved identity and error before submitting replacement work.',
        extra={'job_failure': 'attempt'},
    )


def _handle_success(
    transition_message: TransitionMessage,
    transition: BackgroundTransition,
    state,
    kwargs: dict,
    source,
) -> _Outcome:
    # The caller writes the target in the same transaction as this completion.
    transition_message.mark_as_completed()
    values = (
        kwargs.get('tr_id'), TransitionEventType.COMPLETE.value, transition.action_name, state.instance_key,
        source, state.get_state(), transition_message.duration_ms or 0, transition_message.pk,
    )

    def report():
        transition_logger.info('%s %s %s %s from %r to %r in %d ms as TransitionMessage#%s', *values)

    transaction.on_commit(report, using=transition_message._state.db, robust=True)
    return _Outcome(
        terminal=True,
        succeeded=True,
        transition=transition,
        state_obj=state,
        kwargs=kwargs,
    )


def _handle_failure(
    transition_message: TransitionMessage,
    transition: BackgroundTransition,
    state,
    kwargs: dict,
    error: BaseException,
    *, using=None,
) -> _Outcome:
    from django_logic.background.exceptions import Defer
    # A record another transaction holds for longer than the row lock wait
    # is an error like any other. It counts toward the retry limit, so a
    # job stuck behind an abandoned transaction ends up reported instead
    # of waiting quietly forever.
    if isinstance(error, Defer):
        transition_message.eligible_at = (
            error.until if settings.USE_TZ else timezone.make_naive(error.until, timezone.get_default_timezone())
        )
        transition_message.deferral_reason = db_safe_text(error.reason)
        transition_message.deferral_count += 1
        transition_message.last_deferred_at = timezone.now()
        transition_message.last_deferred_until = transition_message.eligible_at
        transition_message.last_deferral_reason = transition_message.deferral_reason
        transition_message.save(using=using or transition_message._state.db,
                                update_fields=['eligible_at', 'deferral_reason', 'deferral_count',
                                               'last_deferred_at', 'last_deferred_until',
                                               'last_deferral_reason', 'modified'])
        return _Outcome(terminal=False, succeeded=False)
    transition_message.eligible_at = None
    transition_message.deferral_reason = ''
    transition_message.save(using=using or transition_message._state.db, update_fields=['eligible_at', 'deferral_reason'])
    transition_message.record_error(error)
    transition_logger.error(
        f'{kwargs.get("tr_id")} {TransitionEventType.FAIL.value} '
        f'action={transition.action_name} instance={state.instance_key} '
        f'job={transition_message.pk}: '
        f'{type(error).__name__}: {error}',
        exc_info=(type(error), error, error.__traceback__),
        extra={'job_failure': 'attempt'},
    )

    exhausted = transition_message.errors_count >= conf.max_errors()
    terminal = exhausted or _failure_is_permanent(transition, error)
    if terminal and transition._required_failure_recorder is not None:
        _mark_failure_pending(transition_message, error)
        return _Outcome(
            terminal=False, succeeded=False, exception=error, failure_pending=True,
        )
    if terminal and not exhausted:
        transition_logger.info(
            f'{kwargs.get("tr_id")} {transition.action_name} failed '
            f'permanently ({type(error).__name__}); not retried.'
        )
    run_failure_hooks = True
    if terminal:
        # The completion comes AFTER record_error, so letting a rejected
        # failed_state write propagate would roll that error back and hold
        # errors_count one below MAX_ERRORS forever. The instance then stays
        # in its in_progress_state, which is an implicit source of the same
        # transition, so it can be run again.
        run_failure_hooks = _complete_terminal_failure(
            transition_message, transition, state, kwargs, error,
            prefix=f'{kwargs.get("tr_id")}',
            consequence=(
                'Completing the job so it stops retrying. The business state is unchanged; '
                'correct the failed_state write and call the action again from the current state.'
            ),
            measure_duration=True,
            using=using,
        ) is not None
    # Not terminal: leave uncompleted → claimable again after the retry wait.
    return _Outcome(
        terminal=terminal,
        succeeded=False,
        exception=error,
        transition=transition if run_failure_hooks else None,
        state_obj=state,
        kwargs=kwargs,
    )


def _failure_is_permanent(transition, error: BaseException) -> bool:
    """Whether ``error`` says another attempt gets the same answer.

    True for :class:`PermanentFailure` (the raise site declares it) and for
    the exception types the transition lists in ``no_retry_on`` (the
    declaration declares it, for types the consumer does not control).
    """
    from django_logic.background.exceptions import PermanentFailure

    if isinstance(error, PermanentFailure):
        return True
    no_retry_on = transition.no_retry_on
    return bool(no_retry_on) and isinstance(error, no_retry_on)


def _run_success_hooks(outcome: _Outcome) -> None:
    assert outcome.transition is not None
    kwargs = outcome.kwargs or {}
    token = _transition_context.set({'root_id': kwargs.get('root_id'), 'tr_id': kwargs.get('tr_id')})
    try:
        outcome.transition.callbacks.execute(
            outcome.state_obj, **(outcome.kwargs or {})
        )
    except Exception as e:
        transition_logger.error(
            f'{(outcome.kwargs or {}).get("tr_id")} callbacks failed '
            f'(best-effort, swallowed): {e}',
            exc_info=True,
        )
    finally:
        _transition_context.reset(token)


def _state_guard_matches(transition, state, selected=None) -> tuple[bool, str, str]:
    """Does the persisted state still match what enqueue left behind?

    * Transition with ``in_progress_state`` — enqueue wrote it, so the
      instance must still be exactly there.
    * Transition without ``in_progress_state`` — the instance must
      still be in one of the declared sources.

    Returns ``(matches, expected_description, current_state)``.
    """
    current = state.get_persisted_state()
    if selected is not None:
        return current == selected, f"the job's selected state {selected!r}", current
    if transition.in_progress_state:
        return (
            current == transition.in_progress_state,
            f'in_progress_state {transition.in_progress_state!r}',
            current,
        )
    return (
        current in transition.sources,
        f'one of sources {transition.sources!r}',
        current,
    )


def _restore(transition_message: TransitionMessage):
    """Resolve ``(instance, process, transition)`` from a TransitionMessage row."""
    # The key columns name the concrete model; recorded_model_label names
    # the class that recorded the row. Restore that class, so proxy
    # methods and overrides stay visible to side-effects and callbacks.
    recorded_model = transition_message.recorded_model_label
    try:
        model = apps.get_model(recorded_model)
    except LookupError as exc:
        raise _RestoreError(f'model {recorded_model} not installed') from exc

    concrete = model._meta.concrete_model._meta
    if (transition_message.app_label, transition_message.model_name) != (concrete.app_label, concrete.model_name):
        raise _RestoreError('The saved model key must name the concrete model.')

    try:
        # _base_manager, not objects. A filtered default manager, such as one
        # that hides archived rows, raises DoesNotExist for an instance that
        # still exists. The restore-error path would then complete the row and
        # strand the instance in in_progress_state with no failed_state and no
        # retries. Framework code that reloads by pk must ignore default
        # manager filters, as Django does for related objects.
        # A replica may not yet contain this record or its latest state.
        instance = model._base_manager.using(router.db_for_write(model)).get(
            pk=transition_message.instance_id,
        )
    except model.DoesNotExist as exc:
        raise _RestoreError(
            f'{transition_message.app_label}.{transition_message.model_name}#{transition_message.instance_id} not found'
        ) from exc

    recorded_path = (transition_message.kwargs.get('process_class')
                     if isinstance(transition_message.kwargs, dict) else None)
    process = _load_process_from_path(instance, recorded_path, transition_message)

    transition = _find_transition(process, transition_message)
    return instance, process, transition


def _load_process_from_path(instance, dotted: str, transition_message: TransitionMessage):
    from django.core.exceptions import FieldDoesNotExist
    from django_logic.process import Process

    try:
        if not isinstance(dotted, str) or not dotted or not transition_message.field_name:
            raise ValueError('A saved job requires process_class and field_name.')
        module_path, class_name = dotted.rsplit('.', 1)
        process_class = getattr(importlib.import_module(module_path), class_name)
        if not isinstance(process_class, type) or not issubclass(process_class, Process):
            raise ValueError('process_class must name a Process class.')
        if f'{process_class.__module__}.{process_class.__name__}' != dotted:
            raise ValueError('process_class must name the declared class, not an alias.')
        if process_class.process_name != transition_message.process_name:
            raise ValueError('The recorded process_name does not match process_class.')
        instance._meta.get_field(transition_message.field_name)
    except (AttributeError, FieldDoesNotExist, ImportError, TypeError, ValueError) as error:
        raise _RestoreError(
            f'recorded process_class {dotted!r} could not be loaded: {error}'
        ) from error
    # A valid constructor can fail temporarily; keep those errors eligible for retry.
    return process_class(field_name=transition_message.field_name, instance=instance)


def _find_transition(process, transition_message: TransitionMessage):
    """Resolve the recorded declaring class and background action exactly."""
    action_name = transition_message.transition_name
    owning_path = transition_message.owning_process_class
    if not owning_path:
        raise _RestoreError('A saved job requires owning_process_class; refusing to guess.')
    for process_cls in _iter_process_tree(type(process)):
        if f'{process_cls.__module__}.{process_cls.__name__}' != owning_path:
            continue
        for transition in process_cls.transitions:
            if transition.action_name == action_name and transition.is_background:
                return transition
    raise _RestoreError(
        f'recorded owning_process_class {owning_path!r} does not declare '
        f'background transition {action_name!r} in the recorded process tree; refusing to guess.'
    )
