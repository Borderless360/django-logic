"""``ProcessScenario`` — write FSM tests that read like a business story.

Subclass it, point it at your Process + model, and drive the workflow with
``transition`` / ``background_transition`` / ``retry_transition``, asserting
behaviour (state, availability, side-effects, recorded errors) instead of
poking framework internals. Background transitions run inline. A failure shows the earlier test steps.

    class TestOrderFulfilment(ProcessScenario):
        process_class = OrderProcess
        model = Order
        state_field = 'status'

        def test_happy_path(self):
            order = self.create_instance(status='approved')
            self.background_transition(order, 'fulfil')
            self.assert_state(order, 'fulfilled')
            self.assert_side_effects_ran(['reserve_stock', 'call_courier'])
"""
from __future__ import annotations

from django.test import TransactionTestCase

from django_logic.testing.assertions import ScenarioAssertions
from django_logic.testing.output import format_failure
from django_logic.testing.runner import (
    all_transitions,
    latest_message,
    rerun_message,
    run_background_sync,
    transitions_for,
    uncompleted_message,
)
from django_logic.testing.snapshot import from_snapshot as _from_snapshot
from django_logic.testing.snapshot import snapshot as _snapshot
from django_logic.testing.tracking import track


def _exc_names(exc) -> str:
    """Human-readable name(s) for an expected-exception type or tuple."""
    if isinstance(exc, tuple):
        return ' or '.join(getattr(e, '__name__', repr(e)) for e in exc)
    return getattr(exc, '__name__', repr(exc))


class ProcessScenario(ScenarioAssertions, TransactionTestCase):
    """Base class for scenario-based Process tests."""

    process_class = None        # type[Process]
    model = None                # type[Model]
    state_field = 'status'
    def setUp(self):
        super().setUp()
        self._timeline: list[dict] = []
        self._last_tracker = None
        # The exception (if any) the last drive propagated to the caller of
        # the entrypoint — None when nothing escaped. Exposed via
        # assert_raised / assert_not_raised so a failure test can pin the
        # re-raise/swallow contract at the caller boundary.
        self._last_raised: BaseException | None = None

    # --- internals -------------------------------------------------------

    def _process(self, instance):
        return getattr(instance, self._process_name)

    def _record(self, label, outcome, detail=''):
        self._timeline.append({'label': label, 'outcome': outcome, 'detail': detail})

    def _record_assert(self, label, ok, detail=''):
        self._record(label, 'OK' if ok else 'FAILED', detail)

    def _fail(self, message, instance=None):
        transition_message = (latest_message(instance, process_name=self._process_name)
              if instance is not None else None)
        self.fail(format_failure(message, self._timeline, transition_message=transition_message))

    def _state(self, instance):
        return getattr(instance, self.state_field)

    # --- instance creation ----------------------------------------------

    def create_instance(self, **kwargs):
        """Create a model instance (state via the ``state_field`` kwarg).
        Override for factories / related setup."""
        instance = self.model.objects.create(**kwargs)
        self._record('create_instance', 'OK',
                     f'{self.model.__name__}(pk={instance.pk}, '
                     f'{self.state_field}={self._state(instance)!r})')
        return instance

    def from_snapshot(self, data_or_path):
        """Rebuild a model's own fields from a snapshot."""
        instance = _from_snapshot(data_or_path, model=self.model)
        self._record('from_snapshot', 'OK',
                     f'{self.model.__name__}(pk={instance.pk}, '
                     f'{self.state_field}={self._state(instance)!r})')
        return instance

    def snapshot(self, instance):
        return _snapshot(instance, state_field=self.state_field)

    # --- driving the process --------------------------------------------

    def transition(self, instance, action, *, fail_side_effect=None,
                   fail_with=None, expect_raises=None, **kwargs):
        """Run a synchronous transition through the normal process entrypoint.

        ``expect_raises`` says what the caller of the action receives:

        * an exception type, or a tuple of types — this exception reaches the
          caller. Use it for a side effect of this action. The error of such
          a side effect always reaches the caller, injected or not.
        * ``False`` — something fails, and no exception reaches the caller.
          Use it when a callback contains the failure: a callback raises, or
          a callback starts the transition that fails.
        * ``None`` (default) — no exception reaches the caller.
          An injected failure needs an exception type or ``False``.
        """
        return self._drive(instance, action, background=False,
                           fail_side_effect=fail_side_effect, fail_with=fail_with,
                           expect_raises=expect_raises, kwargs=kwargs)

    def background_transition(self, instance, action, *, fail_side_effect=None,
                             fail_with=None, expect_raises=None, **kwargs):
        """Submit a BackgroundTransition and run it inline.

        ``fail_side_effect`` and ``fail_with`` make the named side effect
        raise, so the real failure path runs. ``expect_raises`` means the same
        as for :meth:`transition`. The inline run records the error of a side
        effect on the job and then raises it to the caller. So pass the
        exception type for a side effect of this action. ``False`` fits a
        failure that a callback contains. It also fits ``fail_with=Defer(...)``,
        which saves a wait and raises nothing."""
        return self._drive(instance, action, background=True,
                           fail_side_effect=fail_side_effect, fail_with=fail_with,
                           expect_raises=expect_raises, kwargs=kwargs)

    def retry_transition(self, instance, *, fail_side_effect=None, fail_with=None,
                         expect_raises=None):
        """Re-run the instance's uncompleted transition inline — what a
        worker's next claim would do."""
        self._require_failure_expectation(fail_side_effect, fail_with, expect_raises)
        transition_message = uncompleted_message(instance, process_name=self._process_name)
        if transition_message is None:
            self._record('retry_transition', 'FAILED', 'no uncompleted TransitionMessage')
            self._fail('retry_transition(): no uncompleted TransitionMessage for '
                       'this instance — nothing to retry.', instance=instance)
        from django.utils import timezone
        if transition_message.eligible_at is not None and transition_message.eligible_at > timezone.now():
            self._record('retry_transition', 'FAILED', f'waiting until {transition_message.eligible_at}')
            self._fail('retry_transition(): the job is deferred. Assert the wait with assert_deferred(), '
                       'then advance the test clock past its saved deadline before retrying.', instance=instance)
        if not transitions_for(self.process_class, transition_message.transition_name):
            self._record('retry_transition', 'FAILED',
                         f'no transition named {transition_message.transition_name!r}')
            self._fail(f'retry_transition(): the uncompleted TransitionMessage '
                       f'names {transition_message.transition_name!r}, which does not exist on '
                       f'{self.process_class.__name__}.', instance=instance)
        before = self._state(instance)
        # Track the WHOLE process tree, not just the retried action — the
        # retry can run follow-up transitions from callbacks
        # whose hooks the assertions must see.
        with track(all_transitions(self.process_class),
                   fail_side_effect=fail_side_effect,
                   fail_with=fail_with) as tracker:
            raised = self._call(lambda: rerun_message(transition_message.pk))
        self._finish('retry_transition', instance, tracker, raised, before,
                     expect_raises=expect_raises)
        return instance

    # --- shared execution path ------------------------------------------

    def _drive(self, instance, action, *, background, fail_side_effect, fail_with,
               expect_raises, kwargs):
        self._require_failure_expectation(fail_side_effect, fail_with, expect_raises)
        declared = transitions_for(self.process_class, action)
        if not declared:
            self._record(f'{"background_" if background else ""}transition({action!r})',
                         'FAILED', 'no such transition')
            self._fail(f'No transition named {action!r} on '
                       f'{self.process_class.__name__} (or its nested processes).',
                       instance=instance)
        # Only every declaration being background makes this the wrong
        # entrypoint — a sync+background namesake pair is legitimately driven
        # by transition() (it resolves the sync one).
        if not background and all(
                t.is_background for t in declared):
            self._record(f'transition({action!r})', 'FAILED',
                         'background transition')
            self._fail(
                f'transition({action!r}) drives a BackgroundTransition — use '
                f'background_transition({action!r}), which runs enqueue and '
                f'the worker inline. Under the global default '
                f"BACKGROUND_EXECUTION='pull' this call only ENQUEUES the "
                f'row (no worker runs it here), so the drive returns '
                f'with the instance in its in_progress_state, an uncompleted '
                f'TransitionMessage left behind, and the real failure surfaces '
                f'later as a wrong-state or already-in-flight error.',
                instance=instance)
        before = self._state(instance)
        # Track the WHOLE process tree, not just the named action — one drive
        # can also execute transitions through callbacks. The assertions
        # must include their hooks.
        with track(all_transitions(self.process_class),
                   fail_side_effect=fail_side_effect,
                   fail_with=fail_with) as tracker:
            if background:
                raised = self._call(
                    lambda: run_background_sync(instance, self._process_name, action, kwargs))
            else:
                raised = self._call(
                    lambda: getattr(self._process(instance), action)(**kwargs))
        label = f'{"background_" if background else ""}transition({action!r})'
        self._finish(label, instance, tracker, raised, before,
                     expect_raises=expect_raises)
        return instance

    @staticmethod
    def _require_failure_expectation(fail_side_effect, fail_with, expect_raises):
        if ((fail_side_effect is not None or fail_with is not None)
                and expect_raises is None):
            raise ValueError(
                'An injected failure needs expect_raises. '
                'Use expect_raises=<exception type> for a side effect of the action that this call runs. '
                'Its error reaches the caller, also when a background transition runs inline. '
                'Use expect_raises=False only when no exception reaches the caller. '
                'For example, a callback starts the transition that fails, or fail_with is a Defer in a background transition.'
            )

    @staticmethod
    def _call(fn):
        try:
            fn()
            return None
        # Broad on purpose: re-raised below unless the test expects it.
        except Exception as exc:
            return exc

    def _finish(self, label, instance, tracker, raised, before, *,
                expect_raises=None):
        self._last_tracker = tracker
        self._last_raised = raised
        instance.refresh_from_db()
        after = self._state(instance)
        detail = f'{self.state_field}: {before} -> {after}'
        if tracker.side_effects_ran:
            detail += f'; ran={tracker.side_effects_ran}'
        if tracker.failed_side_effect:
            detail += f'; failed={tracker.failed_side_effect}'
        # The re-raise/swallow contract: side-effects re-raise to the
        # caller; callbacks swallow. assert_raised /
        # assert_not_raised own the predicates; only the timeline record
        # is local, because it carries the drive label.
        if expect_raises is not None and expect_raises is not False:
            if raised is None:
                self._record(label, 'FAILED',
                             f'expected {_exc_names(expect_raises)} to reach caller')
            elif not isinstance(raised, expect_raises):
                self._record(label, 'FAILED',
                             f'{type(raised).__name__} != {_exc_names(expect_raises)}')
            self.assert_raised(expect_raises)
        elif expect_raises is False:
            if raised is not None:
                self._record(label, 'FAILED',
                             f'{type(raised).__name__} reached the caller (expected no exception)')
            self.assert_not_raised()
        else:
            if raised is not None:
                self._record(label, 'FAILED', f'{type(raised).__name__}: {raised}')
                self._fail(f'{label} raised unexpectedly: '
                           f'{type(raised).__name__}: {raised}\n'
                           f'  If the test expects this error, pass '
                           f'expect_raises={type(raised).__name__}.', instance=instance)
        # Confirm that the selected hook was reached, rather than a different
        # hook raising the expected exception first.
        if (tracker.requested_fail_side_effect is not None
                and tracker.failed_side_effect is None):
            self._record(label, 'FAILED',
                         f'fail_side_effect={tracker.requested_fail_side_effect!r} '
                         f'never fired')
            elsewhere = ('' if raised is None else
                         f' The {type(raised).__name__} that reached the caller '
                         f'came from another hook, not from the injection.')
            self._fail(
                f'{label}: fail_side_effect='
                f'{tracker.requested_fail_side_effect!r} never fired — no '
                f'side-effect with that name executed during this drive, so '
                f'the transition completed as a happy path instead of the '
                f'failure scenario this test intends.{elsewhere}',
                instance=instance)
        self._record(label, 'OK' if raised is None else 'FAILED(injected)', detail)
