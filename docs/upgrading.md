# Upgrading

This guide covers an upgrade from 6.0.0 or later. From an older version, upgrade to 6.1.2 first.
The guide of a release tag gives the steps for the versions before it.
Use [the 6.1.2 guide](https://github.com/Borderless360/django-logic/blob/v6.1.2/docs/upgrading.md) for those steps.

The migrations of the job table apply in the forward direction only.
Django refuses to unapply 0017, 0021, 0022, 0024 and 0025.

## From 26.12.11 to 26.12.15

This release adds no migration and no setting. It changes how tests behave. A deployed application behaves as before.

After `enable_sync()`, a Django `TestCase` ran the callbacks of a synchronous transition at once. It now runs them only after a commit.
The INFO lines of a transition follow the same rule. This covers the end line of a synchronous transition and the `Queued` line of a background transition.

These `TestCase` tests change:

- A test that expects a callback to change a value now fails.
- A test that reads an INFO line of a transition now fails.
- A test that expects a callback to leave a value as it was still passes. But it no longer checks the callback.

Apply one of these two corrections to each such test:

- Wrap the action in `self.captureOnCommitCallbacks(execute=True)`. To read a line, put the capture inside the `assertLogs` block.
- Use a test with real commits when the code under test reads the result in the same call.
  The same applies to a test that uses `assert_callbacks_ran` or `assert_failure_callbacks_ran`.
  It also applies to a test that checks the side effects of a transition that a callback starts.

A test with real commits does not change. A suite without `enable_sync()` does not change.
A background transition in inline execution still runs its job and the callbacks of the job at once.
See [callbacks in a Django `TestCase`](TESTING_GUIDE.md#callbacks-in-a-django-testcase).

`from_snapshot` now raises `ValueError` for a name that the model does not have. Correct or remove the name in the snapshot.
A snapshot that gives `state` for a model without a `status` field must give `state_field`.
The constructor of the model now gets the recorded values. A custom `__init__` or a `post_init` receiver sees them as the snapshot gives them, such as text for a date.

## From 6.1.2 to 26.12.11

This release adds no migration and no setting. Old and new processes can run together during the upgrade.
Reserve one more database connection for each worker. A maintenance pass now holds its lock on a second connection.

Some log lines change:

- The step lines of a transition are DEBUG lines. A filter or an alert that reads `Start`, `Set State` or `Execute Start` must change.
  Read the DEBUG level, or read the new INFO line. See [one line for each transition](logger.md#one-line-for-each-transition).
- The INFO line of a nested transition gives `root=` and `parent=`. Only the `Start` line gave them before.
- The INFO and DEBUG lines of a transition now have a format string and arguments.
  A handler that stores `record.msg` stores the format string. Store `record.getMessage()`.
- The line `TransitionMessage#… created` no longer exists. The INFO line `Queued` replaces it.
- The `Complete` line of a job now gives the action, the record, the states, the duration and the job.
- Log records no longer carry `kwargs` and `state_hash`. `argument_names` gives the names of the arguments.
- The WARNING "Stuck transition … forcing terminal state" no longer exists.
  Maintenance writes "Maintenance completed TransitionMessage#…" for each job that it completes.
- A superseded job writes a WARNING. It wrote an ERROR before.
- A `record_failure` function that keeps raising writes an ERROR for its first failure only. Later attempts write a WARNING.

A dictionary in the job arguments can now contain the key `__dl_type__`. `State._get_hash()` no longer exists.

A background transition now refuses a record that was loaded from another database than `default`.
Load the record from the default database before the call. Synchronous transitions do not change.
The final failure record has a new field, `failure_types`. Read it in place of `failure_type` to find a failure by its class.

## Adopting required failure records

Apply migration 0025 using the bounded-wait procedure below, then upgrade the library on every worker before deploying
application declarations that use `record_failure`. Verify that no older worker
remains: older maintenance processes scan every queue and do not understand a saved
pending failure. After all workers use the new runtime, enable the new declarations
in an ordinary application deployment. This two-step adoption is needed only before
first use of `record_failure`; it requires no application fallback code.

The migration adds two fields with database defaults. Existing job identities,
arguments and results are preserved. A worker on the new runtime leaves a saved
pending failure unfinished if its application version has no required handler;
its diagnostic identifies the missing function so a compatible version can finish it.

### Applying changes to the job table

A non-atomic job keeps its job row locked in a separate database transaction while
its business work runs. PostgreSQL schema changes to that table wait for this
transaction to finish. A waiting schema change also delays later reads and writes
to the table. If the running job needs one of those queries before it can finish,
both sides keep waiting. PostgreSQL cannot detect this dependency between the job's
two connections as a deadlock.

Migration 0025 now limits its PostgreSQL lock wait to five seconds and preserves a shorter existing limit. If the table is
busy, `migrate` fails with a lock timeout and rolls back that migration. The waiting
schema request is removed, so the job's query can continue. Existing jobs and the
schema stay unchanged. Retry the ordinary `migrate` command after a few seconds;
workers can continue running between attempts. A successful attempt adds both
fields together. Installations that already applied 0025 do not run it again.

For an older package's copy of 0025, or another migration that changes the job table,
set a lock timeout on the migration connection before starting it:

```sh
PGOPTIONS='-c lock_timeout=5s' python manage.py migrate
```

If repeated attempts cannot find a gap, stop workers from taking new jobs and let
their running jobs finish, then apply the migration and resume workers. Check other
open transactions if the table is still busy. Stopping only the migration's client
process may leave its database session waiting for the lock; use a database-side
timeout rather than relying on a deployment command's time limit. Future migrations
that change the job table should bound their lock wait in the same way.
