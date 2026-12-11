"""Structured logging for django-logic.

Two standard Python loggers are exposed:

- ``django-logic`` — general library activity
- ``django-logic.transition`` — transition and worker events. Transition calls include ``tr_id`` when available.
  Other records identify a job or model instance instead; not every record has a trace ID.

A transition that ends without a failure writes one INFO line. Its steps are DEBUG lines.
The line of a transition that another transition called names the root and the parent.

Configure both via ``LOGGING`` in Django settings.
"""
import logging
from contextvars import ContextVar
from enum import Enum



logger: logging.Logger = logging.getLogger('django-logic')
transition_logger: logging.Logger = logging.getLogger('django-logic.transition')
_running_job_attempt = ContextVar('running_job_attempt', default=False)


def nested_call_text(kwargs) -> str:
    """Name the root and the parent of a transition that another transition called.

    The text is empty for a transition that no other transition called.
    """
    tr_id, parent_id = kwargs.get('tr_id'), kwargs.get('parent_id')
    if parent_id is None or str(parent_id) == str(tr_id):
        return ''
    return f' root={kwargs.get("root_id")} parent={parent_id}'


class TransitionEventType(Enum):
    START = 'Start'
    QUEUED = 'Queued'
    COMPLETE = 'Complete'
    FAIL = 'Fail'
    SIDE_EFFECT = 'SideEffect'
    CALLBACK = 'Callback'
    SET_STATE = 'Set State'
    LOCK = 'Lock'
    UNLOCK = 'Unlock'
