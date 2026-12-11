"""Complete jobs at the error limit, report delays, and remove old completed jobs.

Plain functions. The pull worker loop runs them on a fixed cadence
(``pull.run_worker``), so no scheduler has to be configured for them.
Tests with inline execution call them directly, or through ``retry_pending()`` for
the retry pass.

What each one owns:

* :func:`retry_pending` — run every claimable row inline. The visibility
  rule is the same one the pull claim uses: uncompleted, retries left,
  and past the retry wait after the last recorded error.
* :func:`detect_stuck_transitions` — finalize rows stuck at
  ``MAX_ERRORS``, and report, once per queue, rows that wait past the
  retry window.
* :func:`report_deferring_jobs` — report, once per queue and transition,
  jobs that still defer more than 24 hours after their first start.
* :func:`cleanup_completed_transitions` — delete old completed rows,
  keeping the newest terminal-failure row per instance and process.

The worker enforces ``timeout=`` on each job process. PostgreSQL releases
its row lock when its connection closes.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from django_logic import conf
from django_logic.background.models import TransitionMessage
from django_logic.background.pull import SAFETY_NET_SECONDS
from django_logic.background.runner import (
    finalize_stuck_attempt,
    run_background_transition,
)
from django_logic.logger import logger


_CLEANUP_BATCH_SIZE = 1000

#: A job that still defers this long after its first start is reported.
DEFERRAL_REPORT_HOURS = 24


def _claimable(queues: list[str] | None = None):
    """Rows a worker may take now. The one place the visibility rule is
    written — the pull claim and the sync retry pass both read it."""
    retry_cutoff = timezone.now() - timedelta(
        minutes=conf.retry_minutes())
    rows = TransitionMessage.objects.filter(
        is_completed=False,
        failure_pending=False,
        errors_count__lt=conf.max_errors(),
    ).filter(
        Q(last_error_dt__isnull=True) | Q(last_error_dt__lt=retry_cutoff)
    )
    rows = rows.filter(Q(eligible_at__isnull=True) | Q(eligible_at__lte=timezone.now()))
    if queues is not None:
        rows = rows.filter(queue_name__in=queues)
    return rows.order_by('created', 'pk')


def _queue_is_served(queue_name: str, now, window_minutes: int) -> bool:
    """Whether a worker takes rows from this queue: it started one inside
    the retry window, or it holds one right now.

    A long attempt starts nothing new but keeps its row lock, so the lock
    probe tells a busy worker from a missing one. A dead worker's lock dies
    with its connection. Only a row with no error and no deferral after its
    start can be in an attempt. Rows that wait for a retry, wait for a
    deferral or spent every attempt are not probed, so they cost no probes.
    """
    recent = now - timedelta(minutes=window_minutes)
    rows = TransitionMessage.objects.filter(queue_name=queue_name)
    # Two ranges of the (is_completed, started_at) index instead of a scan.
    if rows.filter(
        Q(is_completed=True, started_at__gte=recent)
        | Q(is_completed=False, started_at__gte=recent)
    ).exists():
        return True
    in_attempt = rows.filter(
        Q(last_error_dt__isnull=True) | Q(last_error_dt__lt=F('started_at')),
        Q(last_deferred_at__isnull=True) | Q(last_deferred_at__lt=F('started_at')),
        is_completed=False, started_at__isnull=False,
    ).values_list('pk', flat=True)
    return any(TransitionMessage.worker_holds_row(pk) for pk in in_attempt)


def retry_pending() -> int:
    """Run every claimable row inline. Count calls that return without raising.

    Outside inline execution, that count also includes failed attempts.
    It does not establish that their business work succeeded.

    A failing side-effect re-raises out of ``run_background_transition``
    in inline execution; the failure is already recorded on its row, so the scan
    logs it and keeps going. Rows another connection holds are skipped by
    the runner's own row-lock guard.
    """
    ran = 0
    for pk in list(_claimable(None).values_list('pk', flat=True)):
        try:
            run_background_transition(pk)
        except Exception as e:
            logger.warning(f'retry_pending: TransitionMessage#{pk} failed: {e}')
            continue
        ran += 1
    return ran


def detect_stuck_transitions() -> int:
    """Finalize rows stuck at ``MAX_ERRORS``, and report the queues whose
    rows wait past the retry window with no attempt.

    It writes one line per queue, so a long backlog does not write one
    line per row every minute. A queue a worker still takes rows from is
    behind, which is a WARNING. A queue no worker takes rows from is an
    ERROR. Recent starts and completions provide the evidence for each queue.

    Returns the number of rows finalized.
    """
    now = timezone.now()
    report_after = conf.retry_window_minutes()
    never_started = TransitionMessage.objects.filter(
        is_completed=False,
        started_at__isnull=True,
        created__lt=now - timedelta(minutes=report_after),
    )
    waiting = (
        never_started
        .values('queue_name')
        .annotate(rows=Count('pk'), oldest=Min('created'))
        .order_by('queue_name')
    )
    for queue in waiting:
        queue_name, rows = queue['queue_name'], queue['rows']
        oldest_pk = (
            never_started.filter(queue_name=queue_name)
            .order_by('created', 'pk')
            .values_list('pk', flat=True)
            .first()
        )
        age_minutes = int((now - queue['oldest']).total_seconds() // 60)
        if _queue_is_served(queue_name, now, report_after):
            waited = f'{rows} rows have' if rows > 1 else '1 row has'
            logger.warning(
                f'detect_stuck_transitions: queue {queue_name!r} is behind. '
                f'{waited} waited longer than {report_after} minutes; '
                f'the oldest, TransitionMessage#{oldest_pk}, has waited '
                f'{age_minutes} minutes. A worker takes rows from this queue, '
                f'so they run in turn.'
            )
            continue
        behind = f' {rows - 1} more rows wait behind it.' if rows > 1 else ''
        logger.error(
            f'detect_stuck_transitions: TransitionMessage#{oldest_pk} has '
            f'waited {age_minutes} minutes on queue {queue_name!r}, and no '
            f'worker has picked up a row from that queue for {report_after} '
            f'minutes.{behind} Does a worker serve that queue? Start one '
            f'(dl_worker --queues {queue_name}); it takes the rows at once. '
            f'If one runs, other work holds all its slots.'
        )

    max_errors = conf.max_errors()
    # The job process completes its own failure. Maintenance takes a failure that stays for one maintenance interval.
    new_failure = Q(
        failure_pending=True, eligible_at__isnull=True, modified__gt=now - timedelta(seconds=SAFETY_NET_SECONDS),
    )
    stuck_ids = list(
        TransitionMessage.objects
        .filter(is_completed=False)
        .filter(Q(failure_pending=True) | Q(errors_count__gte=max_errors))
        .filter(Q(eligible_at__isnull=True) | Q(eligible_at__lte=now))
        .exclude(new_failure)
        .values_list('pk', flat=True)
    )
    finalized = 0
    for pk in stuck_ids:
        try:
            if finalize_stuck_attempt(pk):
                finalized += 1
        except Exception as e:
            # One bad row must not stop the scan.
            logger.error(
                f'detect_stuck_transitions: failed to finalize '
                f'TransitionMessage#{pk}: {e}'
            )
    return finalized


def report_deferring_jobs() -> int:
    """Warn about the jobs that still defer more than 24 hours after their first start.

    ``Defer`` has no limit, and the record accepts no other transition of the
    process while its job waits. The application decides when a wait must end,
    so this report changes no job. It writes one line for each queue and
    transition, and returns the number of lines.
    """
    now = timezone.now()
    # The last attempt of these jobs did not end with an error, so the error limit does not end them.
    deferring = TransitionMessage.objects.filter(
        Q(last_error_dt__isnull=True) | Q(last_error_dt__lt=F('last_deferred_at')),
        is_completed=False, failure_pending=False, deferral_count__gt=0,
        first_started_at__lt=now - timedelta(hours=DEFERRAL_REPORT_HOURS),
    )
    groups = (
        deferring.values('queue_name', 'transition_name').annotate(jobs=Count('pk'))
        .order_by('queue_name', 'transition_name')
    )
    lines = 0
    for group in groups:
        oldest = (
            deferring.filter(queue_name=group['queue_name'], transition_name=group['transition_name'])
            .order_by('first_started_at', 'pk').first()
        )
        if oldest is None:
            continue
        logger.warning(
            'report_deferring_jobs: queue %r, transition %r: %s more than %s hours after the first start. '
            'The oldest is TransitionMessage#%s (%s#%s): first start %s hours ago, %s deferrals, last reason %r. '
            'A record accepts no other transition of the process while its job defers. '
            'Find what these jobs wait for.',
            group['queue_name'], group['transition_name'],
            f"{group['jobs']} jobs still defer" if group['jobs'] > 1 else '1 job still defers',
            DEFERRAL_REPORT_HOURS, oldest.pk, oldest.recorded_model_label, oldest.instance_id,
            int((now - oldest.first_started_at).total_seconds() // 3600), oldest.deferral_count,
            oldest.last_deferral_reason,
        )
        lines += 1
    return lines


def cleanup_completed_transitions() -> int:
    """Delete completed rows older than ``CLEANUP_DAYS``.

    Cleanup keeps the newest failed job per instance and process.
    Its recorded failure explains which business work still needs attention.
    A later job of that instance and process that completed without failure
    resolves the failure. Cleanup then deletes the failure with that later job.

    Each batch commits separately, so a stopped maintenance process keeps
    earlier progress. A caller's outer transaction still controls its commit.
    """
    cutoff = timezone.now() - timedelta(days=conf.cleanup_days())
    completed = TransitionMessage.objects.filter(is_completed=True)
    # ended_in_failure, not an errors_count comparison: a permanent failure
    # completes at one error, and a retried success can carry several, so
    # the count cannot tell them apart. Every terminal-failure path sets
    # the flag; a superseded row does not — the external state change won
    # and the instance did not enter its failed state.
    failures = completed.filter(ended_in_failure=True)
    # The newest failure of an instance and process has position 1, and it stays.
    # One ordered read of the failed jobs finds every failure that a newer one replaced.
    replaced = failures.annotate(position=Window(
        RowNumber(),
        partition_by=[F('app_label'), F('model_name'), F('instance_id'), F('process_name')],
        order_by=[F('completed_at').desc(), F('pk').desc()],
    )).filter(position__gt=1).values('pk')
    # Age alone decides for a job that did not fail, so this read skips every kept failure.
    deleted = (
        _delete_in_batches(completed.filter(ended_in_failure=False, modified__lt=cutoff), resolved=failures)
        + _delete_in_batches(failures.filter(modified__lt=cutoff, pk__in=replaced))
    )
    if deleted:
        logger.info(f'cleanup_completed_transitions: deleted {deleted} rows')
    return deleted


_JOB_KEY = ('app_label', 'model_name', 'instance_id', 'process_name')


def _delete_in_batches(eligible, *, resolved=None) -> int:
    """Delete the eligible jobs oldest first. Each batch commits separately.

    ``resolved`` holds the kept failures. A batch also deletes the failures
    that one of its jobs resolved.
    """
    deleted = 0
    kept = []
    while True:
        with transaction.atomic():
            candidates = eligible.exclude(pk__in=kept) if kept else eligible
            message_ids = list(
                candidates.select_for_update(skip_locked=True).order_by('modified', 'pk')
                .values_list('pk', flat=True)[:_CLEANUP_BATCH_SIZE]
            )
            if not message_ids:
                break
            if resolved is not None:
                removed, still_needed = _delete_resolved_failures(resolved, message_ids)
                deleted += removed
                if still_needed:
                    # A later pass deletes these jobs with their failures.
                    kept += still_needed
                    message_ids = [message_id for message_id in message_ids if message_id not in still_needed]
            # Recheck eligibility because a row can change after selection.
            _, counts = eligible.filter(pk__in=message_ids).delete()
        deleted += counts.get(TransitionMessage._meta.label, 0)
    return deleted


def _delete_resolved_failures(failures, later_job_ids):
    """Delete the failures that came before one of these jobs of the same instance and process.

    The read starts from the jobs of one batch and uses the failure index.
    A kept failure that no job resolves costs this read nothing.

    Return the number of deleted failures, and the jobs that must stay. A job
    stays when another transaction holds a failure that it resolved. The job is
    the only record that the failure is resolved.
    """
    earlier_failure = failures.filter(
        completed_at__lt=OuterRef('completed_at'), **{name: OuterRef(name) for name in _JOB_KEY},
    )
    later_jobs = TransitionMessage.objects.filter(pk__in=later_job_ids)
    resolving = (
        later_jobs.filter(Exists(earlier_failure))
        .values(*_JOB_KEY).annotate(latest=Max('completed_at')).order_by()
    )
    deleted = 0
    still_needed = []
    for job in resolving:
        resolved = failures.filter(completed_at__lt=job.pop('latest'), **job)
        failure_ids = list(resolved.select_for_update(skip_locked=True).values_list('pk', flat=True))
        _, counts = failures.filter(pk__in=failure_ids).delete()
        deleted += counts.get(TransitionMessage._meta.label, 0)
        if resolved.exists():
            still_needed += later_jobs.filter(**job).values_list('pk', flat=True)
    return deleted, still_needed
