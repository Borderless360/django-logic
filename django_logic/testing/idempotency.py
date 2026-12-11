"""Idempotency assertion for background side-effects.

Background side-effects re-run FROM SCRATCH on every retry (a crashed
worker's released row, a failed row claimed again after the retry wait),
so every side-effect
must be idempotent: a second application must change nothing observable.
``assert_idempotent`` calls the function twice and compares the results::

    from django_logic.testing import assert_idempotent

    assert_idempotent(send_invoice, invoice,
                      fields=['sent_at'],
                      capture=lambda i: i.emails.count())
"""
from __future__ import annotations

import copy


def assert_idempotent(fn, instance, *, fields=None, capture=None,
                      refresh_from_db=True, **kwargs):
    """Apply ``fn(instance, **kwargs)`` twice and assert the second
    application changes nothing observable.

    Background side-effects re-run from scratch on every retry, so they must
    be idempotent — this pins that contract for one side-effect the way a
    consumer would otherwise hand-roll ("call twice, compare").

    The second application receives a new copy of the row, loaded from the
    database of ``instance``, as a retry on a worker does. A marker that the
    first application left on the Python object therefore cannot hide a repeat.
    With ``refresh_from_db=False`` both applications receive ``instance``
    itself; use it for an object that is not a saved model.

    The observation is the named ``fields`` read off the instance (refreshed
    from the DB first unless ``refresh_from_db=False``) plus, when given, the
    result of ``capture(instance)`` — use ``capture`` for effects the
    instance's own columns can't see (related-row counts, mock call_counts).
    At least one of ``fields``/``capture`` is required: with neither, the
    observation is empty and the assertion would pass vacuously. Observed
    values are deep-copied, so mutable values (lists, dicts) are compared by
    value at observation time, not by a shared reference ``fn`` mutated.

    Raises ``AssertionError`` with the first-vs-second observation diff.
    """
    fields = list(fields or ())
    if not fields and capture is None:
        raise TypeError(
            'assert_idempotent requires fields=[...] and/or '
            'capture=callable — with neither, nothing is observed and the '
            'assertion would pass vacuously.')

    def observe(observed):
        if refresh_from_db:
            observed.refresh_from_db()
        obs = {field: getattr(observed, field) for field in fields}
        if capture is not None:
            obs['capture()'] = capture(observed)
        return copy.deepcopy(obs)

    fn(instance, **kwargs)
    first = observe(instance)
    again = instance
    if refresh_from_db:
        again = type(instance)._base_manager.using(instance._state.db).get(pk=instance.pk)
    fn(again, **kwargs)
    second = observe(again)
    if refresh_from_db:
        # The caller's object shows the saved result of both applications.
        instance.refresh_from_db()

    if first != second:
        name = getattr(fn, '__name__', repr(fn))
        diff = [f'{key}: {first[key]!r} -> {second[key]!r}'
                for key in first if first[key] != second[key]]
        raise AssertionError(
            f'{name} is not idempotent — the second application changed '
            'the observation:\n  ' + '\n  '.join(diff) + '\n'
            'Background side-effects re-run from scratch on every retry, '
            'so a second application must change nothing observable.')
