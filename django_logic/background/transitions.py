"""BackgroundTransition — durable, queue-routed background work.

``change_state`` enqueues the work (same steps in Pull and inline execution):

* validate conditions + permissions,
* acquire the state lock for the critical section and revalidate the
  persisted state under it (on PostgreSQL the business row is locked
  before that read and stays locked until the caller's transaction
  commits, so it is the one check and the step writes no cache key),
* atomically write ``in_progress_state`` (when declared)
  and create a ``TransitionMessage`` row,
* release the lock — from here on the uncompleted ``TransitionMessage``
  row is what gates concurrent transitions,
* hand off: notify the pull workers after commit (Pull mode), or execute
  the worker path inline (inline execution).

The worker path lives in :mod:`django_logic.background.runner` and is
shared between both modes.
"""
from __future__ import annotations

import time
from uuid import UUID
from functools import partial

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction, router, DEFAULT_DB_ALIAS

from django_logic import conf
from django_logic.background.exceptions import AlreadyInProgress
from django_logic.background.models import TransitionMessage
from django_logic.background.serializers import (
    KwargsSerializationError,
    serialize_kwargs,
)
from django_logic.exceptions import (
    RefusalReason,
    TransitionNotAllowed,
)
from django_logic.logger import (
    nested_call_text,
    transition_logger,
    TransitionEventType,
)
from django_logic.state import State
from django_logic.transition import Transition, _refuse_engine_param_kwargs, _report_end, _run_after_call


def require_default_database(action_name, instance):
    """Refuse a record that another database holds, before any write.

    The job and the business change commit in one transaction on the default database.
    """
    database = instance._state.db or DEFAULT_DB_ALIAS
    write_database = router.db_for_write(type(instance), instance=instance)
    if database != DEFAULT_DB_ALIAS or write_database != DEFAULT_DB_ALIAS:
        raise ImproperlyConfigured(
            f"BackgroundTransition '{action_name}' needs its record on the default database. "
            f'The job and the business change commit together there. This record uses {database!r}, '
            f'and its writes go to {write_database!r}. Load the record from the default database.'
        )


class BackgroundTransition(Transition):
    """Transition that runs its side-effects on a worker process.

    ``target=None`` declares a background transition that writes no
    state on success — same durability, same lock, same unfinished-job check; the worker just skips the target write.
    ``lock=False`` is refused: enqueue writes the busy state and the
    durable row under the state lock.

    Optional:
        - ``record_failure`` — a required database function called with
          ``instance, exception=error, **saved_kwargs`` when business work
          permanently fails. It chooses the business outcome and commits
          with the failed job. It cannot be combined with ``failed_state``.
          If recording fails, maintenance retries only that function.
        - ``atomic`` — defaults to True. With False, each side-effect
          keeps its committed model writes when later work fails. The job
          remains locked on a separate PostgreSQL connection. Final state
          and job completion still commit together. Provider calls need
          durable receipts or provider idempotency keys before enabling it.
          Reads of the model must also use the default PostgreSQL database. Inline sync
          execution requires autocommit, except in the test runtime, where
          the job joins the caller's transaction; pull enqueue may use one.
        - ``queue`` — the queue name this transition's row carries.
          Defaults to ``DJANGO_LOGIC['DEFAULT_QUEUE']``
          (``'django_logic'``). Name queues per SLA (e.g. ``critical`` /
          ``slow``) and give each its own ``dl_worker`` process to manage
          performance per queue.
        - ``no_retry_on`` — exception types whose failures are permanent
          for this transition. When a side-effect raises one, the worker
          takes the terminal path on that attempt instead of retrying:
          it writes ``failed_state`` (when declared), marks the row
          completed, and runs ``failure_callbacks``. Use it for
          exception types you do not control; for your own code, raise
          :class:`django_logic.background.exceptions.PermanentFailure`,
          which needs no declaration.

    Recommended:
        - ``in_progress_state`` — if omitted, the state field does not
          change until the worker finishes. Providing it is strongly
          recommended so concurrent readers see "in progress" rather
          than the pre-transition state. Transitions may share one
          freely: it is written atomically with the ``TransitionMessage``
          row, which names the exact transition, so nothing has to infer
          an owner from the state value.
    """

    is_background = True

    def __init__(
        self,
        action_name: str,
        sources: list,
        target: str | None = None,
        *,
        queue: str | None = None,
        timeout: int | None = None,
        no_retry_on: tuple = (),
        atomic: bool = True,
        record_failure=None,
        fairness_key=None,
        in_progress_state=None,
        **kwargs,
    ):
        if not kwargs.get('lock', True):
            raise ImproperlyConfigured(
                f"BackgroundTransition '{action_name}': requires its state lock; remove lock=False."
            )
        if queue is not None and (not queue or not isinstance(queue, str)):
            raise ImproperlyConfigured(
                f"BackgroundTransition '{action_name}': queue must be a "
                f"non-empty string when provided (omit it to use "
                f"DJANGO_LOGIC['DEFAULT_QUEUE'])."
            )
        if timeout is not None:
            if not isinstance(timeout, int) or timeout <= 0:
                raise ImproperlyConfigured(
                    f"BackgroundTransition '{action_name}': timeout must "
                    f"be a positive integer number of seconds, got "
                    f"{timeout!r}."
                )
        no_retry_on = tuple(
            no_retry_on if isinstance(no_retry_on, (list, tuple)) else (no_retry_on,)
        )
        for exception_type in no_retry_on:
            if not (isinstance(exception_type, type)
                    and issubclass(exception_type, BaseException)):
                raise ImproperlyConfigured(
                    f"BackgroundTransition '{action_name}': no_retry_on must "
                    f"contain exception types, got {exception_type!r}."
                )
        if type(atomic) is not bool:
            raise ImproperlyConfigured(
                f"BackgroundTransition '{action_name}': atomic must be True or False."
            )
        if record_failure is not None and not callable(record_failure):
            raise ImproperlyConfigured('record_failure must be a callable or None.')
        if record_failure is not None and kwargs.get('failed_state') is not None:
            raise ImproperlyConfigured('Use record_failure or failed_state, not both; record_failure chooses the business outcome.')
        self._required_failure_recorder = record_failure
        if fairness_key is not None and not isinstance(fairness_key, str) and not callable(fairness_key):
            raise ImproperlyConfigured(f"BackgroundTransition '{action_name}': fairness_key must be a string or callable.")
        self.fairness_key = fairness_key
        self.atomic = atomic
        self.queue = queue
        self.timeout = timeout
        self.no_retry_on = no_retry_on
        super().__init__(
            action_name=action_name, sources=sources, target=target, **kwargs
        )

        self.in_progress_state = in_progress_state
        if in_progress_state and self.target is None:
            raise ImproperlyConfigured(
                f"BackgroundTransition '{action_name}': in_progress_state requires a target "
                "so completed work leaves the busy state."
            )
        if in_progress_state and self.failed_state == in_progress_state:
            raise ImproperlyConfigured(
                f"BackgroundTransition '{action_name}': failed_state and in_progress_state must be different states."
            )
        if in_progress_state and in_progress_state not in self.sources:
            self.sources.append(in_progress_state)

    def get_queue_name(self) -> str:
        """The queue name this transition's row carries.

        Resolved lazily (not at class-definition time) so the declared
        ``queue=`` and the ``DEFAULT_QUEUE`` setting are read when the
        transition actually runs.
        """
        return self.queue or conf.default_queue()

    def change_state(self, state: State, **kwargs) -> UUID | None:
        # Before the lock, and before the kwargs are serialized into a row
        # the worker would fail on for the same reason.
        _refuse_engine_param_kwargs(self.action_name, kwargs)
        require_default_database(self.action_name, state.instance)
        if not all(isinstance(kwargs.get(key), str) and kwargs[key]
                   for key in ('process_class', 'owning_process_class')) or not state.field_name:
            raise ImproperlyConfigured(
                'Submit a background transition through its Process so the saved job '
                'records process_class, owning_process_class and field_name.'
            )
        from django_logic.background.runner import _find_transition, _load_process_from_path
        identity = TransitionMessage(
            process_name=state.process_name, field_name=state.field_name,
            transition_name=self.action_name, owning_process_class=kwargs['owning_process_class'],
        )
        try:
            recorded_process = _load_process_from_path(state.instance, kwargs['process_class'], identity)
            if _find_transition(recorded_process, identity) is not self:
                raise ValueError('The recorded class declares a different transition.')
        except Exception as error:
            raise ImproperlyConfigured(f'The background job identity cannot be restored: {error}') from error
        if not self.atomic:
            from django_logic.background.non_atomic import validate_non_atomic
            # The test runtime runs the job inside the caller's transaction.
            validate_non_atomic(
                state.instance, require_autocommit=(
                    conf.sync_mode() and not conf.sync_enabled()
                    and (self._current_call(state) or {}).get('caller_in_transaction', True)
                ),
            )
        queue_name = self.get_queue_name()
        transition_logger.debug(
            '%s %s %s %s %s %s %s [background queue=%s]', kwargs.get('tr_id'), TransitionEventType.START.value,
            kwargs['process_class'].split('.')[-1], self.action_name, state.instance_key,
            kwargs.get('root_id'), kwargs.get('parent_id'), queue_name,
            extra={'argument_names': sorted(kwargs)},
        )

        call = self._current_call(state)
        source = state.get_state()
        started = time.monotonic()
        with self._execution_scope(state, kwargs.get('user'), call, kwargs.get('tr_id')):
            try:
                transition_message = self._enqueue_atomic(state, kwargs, queue_name)
            except AlreadyInProgress:
                if TransitionMessage.retry_status(state.instance, state.process_name) == TransitionMessage.STRANDED:
                    raise TransitionNotAllowed(
                        f"BackgroundTransition '{self.action_name}' has a stranded job with no recent progress. "
                        "Check that a worker serves its queue.",
                        reason=RefusalReason.BACKGROUND_STRANDED,
                    )
                raise

        _report_end(
            call, state.instance._state.db or DEFAULT_DB_ALIAS,
            '%s %s %s %s from %r to %r in %d ms as TransitionMessage#%s on queue %r%s',
            kwargs.get('tr_id'), TransitionEventType.QUEUED.value, self.action_name, state.instance_key,
            source, state.get_state(), (time.monotonic() - started) * 1000, transition_message.pk, queue_name,
            nested_call_text(kwargs),
        )
        if conf.sync_mode():
            # Inline, bypassing transaction.on_commit, so Django's
            # TestCase (whose wrapping transaction never commits) still
            # executes the worker path. Exceptions propagate to the caller.
            from django_logic.background.runner import run_background_transition
            _run_after_call(call, partial(run_background_transition, transition_message.pk))
        else:
            # The committed row is what the workers run; the notification
            # only says "ask the database now", so a lost one costs one
            # poll interval, never the work.
            from django_logic.background.pull import notify_workers
            transaction.on_commit(partial(notify_workers, queue_name))

        return kwargs.get('tr_id')

    def _enqueue_atomic(
        self, state: State, kwargs: dict, queue_name: str
    ) -> TransitionMessage:
        """Atomic: set in_progress_state + create TransitionMessage row.

        Refuse an existing unfinished job before creating a new one.
        The caller holds the business-row lock on PostgreSQL.
        """
        rows = TransitionMessage.objects
        with transaction.atomic():
            # Do not wait on a job while holding its business row.
            if rows.filter(
                **TransitionMessage.instance_key(state.instance, state.process_name), is_completed=False,
            ).exists():
                raise AlreadyInProgress(f"Another background transition is already in progress for process '{state.process_name}'.",
                                        reason=RefusalReason.BACKGROUND_IN_FLIGHT)
            try:
                serialized = serialize_kwargs(kwargs)
            except KwargsSerializationError:
                # Re-raise so the precise refusal message is not wrapped
                # as "not JSON-serializable".
                raise
            except TypeError as e:
                raise ImproperlyConfigured(
                    f"BackgroundTransition '{self.action_name}' received a "
                    f"kwarg that is not JSON-serializable: {e}. Every value "
                    f"passed to a background transition must be persistable "
                    f"on the TransitionMessage row."
                ) from e
            resolved_fairness = (self.fairness_key(state.instance, **kwargs)
                                 if callable(self.fairness_key) else self.fairness_key) or ''
            if (not isinstance(resolved_fairness, str) or len(resolved_fairness) > 255
                    or '\x00' in resolved_fairness):
                raise ValueError('fairness_key must be a string of at most 255 characters without NUL.')
            from django_logic.background.context import capture_job_context
            transition_message = rows.create(
                # Keep the proxy class so the worker restores its behavior.
                **TransitionMessage.instance_key(
                    state.instance, state.process_name),
                proxy_model_label=TransitionMessage.proxy_label_for(
                    state.instance),
                field_name=state.field_name,
                transition_name=self.action_name,
                # Nested processes can declare the same action name.
                owning_process_class=kwargs['owning_process_class'],
                fairness_key=resolved_fairness,
                queue_name=queue_name,
                timeout_seconds=self.timeout,
                kwargs=serialized,
                job_context=capture_job_context(),
            )
            if self.in_progress_state:
                # Model constraint errors must not appear as duplicate jobs.
                state.set_state(self.in_progress_state)
                transition_logger.debug(
                    '%s %s %s', kwargs.get('tr_id'), TransitionEventType.SET_STATE.value, self.in_progress_state,
                )

        return transition_message
