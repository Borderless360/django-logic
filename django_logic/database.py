"""Apply PostgreSQL limits without scanning the server settings catalog."""
from contextlib import contextmanager

from django.db import connections, transaction


@contextmanager
def limited_lock_wait(using, seconds):
    """Wait at most ``seconds`` for the locks that this block takes.

    The limit applies inside a savepoint. A refused lock rolls the savepoint
    back, which also restores the caller's own ``lock_timeout``.
    """
    with transaction.atomic(using=using):
        with connections[using].cursor() as cursor:
            cursor.execute("SELECT current_setting('lock_timeout')")
            previous = cursor.fetchone()[0]
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f'{int(seconds * 1000)}ms'])
        yield
        with connections[using].cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", [previous])


def set_local_timeouts(cursor, *, statement_timeout, lock_timeout):
    """Limit this transaction's waits without relaxing a stricter current limit."""
    # PostgreSQL reports units such as ms, s and min. Zero means unlimited.
    cursor.execute(
        "SELECT set_config('statement_timeout', "
        "LEAST(NULLIF(EXTRACT(EPOCH FROM current_setting('statement_timeout')::interval) * 1000, 0), "
        "%s)::bigint::text, true), "
        "set_config('lock_timeout', "
        "LEAST(NULLIF(EXTRACT(EPOCH FROM current_setting('lock_timeout')::interval) * 1000, 0), "
        "%s)::bigint::text, true)",
        [statement_timeout, lock_timeout],
    )
