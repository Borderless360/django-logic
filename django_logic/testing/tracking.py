"""Record successful hooks and let tests make a chosen side effect fail."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager

from django_logic.logger import transition_logger


_HOOK_SLOTS = (
    ('side_effects', 'side_effects_ran'),
    ('callbacks', 'callbacks_ran'),
    ('failure_callbacks', 'failure_callbacks_ran'),
)


class ExecutionTracker:
    """Records what ran during one tracked transition attempt."""

    def __init__(self):
        self.side_effects_ran: list[str] = []
        self.callbacks_ran: list[str] = []
        self.failure_callbacks_ran: list[str] = []
        self.failed_side_effect: str | None = None
        self.requested_fail_side_effect: str | None = None


def _name(fn) -> str:
    return getattr(fn, '__name__', repr(fn))


def _coerce_exception(fail_with, hook_name) -> BaseException:
    if isinstance(fail_with, BaseException):
        return fail_with
    if callable(fail_with):
        return fail_with()
    return Exception(f'injected failure in side-effect {hook_name!r}')


def _make_wrapper(fn, recorded, fail_side_effect, fail):
    name = _name(fn)

    def wrapper(instance, **kwargs):
        if fail_side_effect is not None and name == fail_side_effect:
            fail(name)
        result = fn(instance, **kwargs)
        recorded.append(name)
        return result

    wrapper.__name__ = name
    return wrapper


@contextmanager
def track(transitions, *, fail_side_effect=None, fail_with=None, expect_raises=None):
    """Track the action and any transitions its callbacks start. Restore shared hooks when the step ends."""
    tracker = ExecutionTracker()
    tracker.requested_fail_side_effect = fail_side_effect

    def fail(name):
        error = _coerce_exception(fail_with, name)
        tracker.failed_side_effect = name
        if expect_raises is False or (expect_raises is not None and isinstance(error, expect_raises)):
            # Another hook can raise a different exception with the same type and message.
            def keep_log(record):
                return not record.exc_info or record.exc_info[1] is not error

            transition_logger.addFilter(keep_log)
            restore.callback(transition_logger.removeFilter, keep_log)
        raise error

    wrapped = []
    with ExitStack() as restore:
        for transition in transitions:
            for slot, sink_attr in _HOOK_SLOTS:
                bundle = getattr(transition, slot)
                # Two processes can list one declaration. A second wrapper would record each call twice.
                if any(bundle is other for other in wrapped):
                    continue
                wrapped.append(bundle)
                restore.callback(setattr, bundle, '_commands', bundle._commands)
                inject_here = fail_side_effect if slot == 'side_effects' else None
                bundle._commands = [
                    _make_wrapper(fn, getattr(tracker, sink_attr), inject_here, fail)
                    for fn in bundle._commands
                ]
        yield tracker
