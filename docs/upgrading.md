# Upgrading

## Steps for the installed version

Find the installed version in the table. For versions 0.4.0 to 5.3.1, finish all jobs before changing the code.

| Installed version | Steps |
| --- | --- |
| Before 0.4.0 | Upgrades from these versions are unsupported. Do not apply the steps for 0.4.0. |
| 0.4.0 to 5.3.1, do this first | Stop the code that submits background transitions. Let the workers finish every job. Check for unfinished jobs as described below. Then stop the workers and every other process of the old release. |
| 1.0.0 or later | Make the code changes of the list below. Install the newest release. Run `migrate` once. Start the processes of the newest release. |
| 0.4.0 to 0.17.2 | Make the code changes of the list below, but keep the cache setting. Install 3.2.0 and run `migrate` once. Then install the newest release and run `migrate` once. Remove the cache setting last, as the list says. Start the processes of the newest release. |
| The count cannot reach 0 | Use the staged path: install 4.3.2, then 6.1.2, then the newest release. Skip a release that is not later than the installed version. Run `migrate` after each install. [The 6.1.2 guide](https://github.com/Borderless360/django-logic/blob/v6.1.2/docs/upgrading.md) gives the steps from 4.3.2 to 6.1.2. [The operation guide of 4.3.2](https://github.com/Borderless360/django-logic/blob/v4.3.2/docs/operation-contract.md#upgrade-and-rollback) gives the steps to 4.3.2. For a database from 0.4.0 to 0.17.2, run `migrate` with 3.2.0 before you install 4.3.2. |

If an earlier upgrade stopped with `KeyError: ('django_logic_background', 'transitionmessage')`, check which migrations ran.
A database with only some of migrations 0001 to 0010 needs the 3.2.0 step in the table.
Do not fake the missing migrations or delete their records.

Skip the SQL check if the project never installed the job table. The query fails without that table.
If the project used background jobs and the table is missing, check the database and migration history before proceeding.
A missing table does not prove that all jobs finished.

If you have the job table and run a version from 0.4.0 through 5.3.1, this count must be 0.

```sql
SELECT count(*) FROM django_logic_background_transitionmessage WHERE NOT is_completed;
```

The count must be 0 for these reasons:

- Releases 0.5.0 to 5.3.1 save some arguments of a job as a dictionary with the key `__dl_type__`.
  They are a date, a time, a `Decimal`, a UUID, a tuple and a set.
  Release 6.1.2 refuses a job with that key. The newest release has no code for the key.
  Its worker gives the dictionary to the side effect in place of the value, and the job can complete with wrong data.
- Migration 0017 refuses some unfinished jobs. It refuses a job whose saved identity is incomplete or no longer matches the code.
  It also refuses a job that holds background-effect data, a request key or a `required_next` value. Migration 0018 repeats the check for background-effect data and a request key.
  `migrate` then stops with the earlier migrations applied. The message of 0017 names release 4.3.2, which a direct upgrade does not install.

When a job does not finish, do not upgrade yet. Resolve the job with the installed version: correct its cause and let a worker finish it.
Do not mark a job as completed only to reach 0.

Do not run a process of the old release after `migrate`. Releases before 5.2.0 keep the state lock in the cache.
Releases 5.2.0 to 5.3.1 keep it in tables that migration 0023 removes.
An old process then fails, or it shares no lock with a process of the newest release.

Versions from 6.0.0 onward do not need this check. Processes of 6.x can run together with processes of the newest release.
Stop every 6.0.x worker before a declaration uses `record_failure`. See [adopting required failure records](#adopting-required-failure-records).

A worker deletes completed jobs that are older than `TRANSITION_MESSAGE_CLEANUP_DAYS`, which is 7 days by default.
[The settings table](reference.md#settings) gives the one exception.
To keep the job history of the old release, set a larger value before the first worker of the newest release starts.

This table replaces every baseline that an older guide or changelog entry names.

### Code changes by the version you come from

An entry applies when the installed version is before the release that the entry names.

- **Before 0.16.0.** The library no longer uses Celery. Remove the Celery worker, Celery beat and the import of `beat_schedule`.
  Run `python manage.py dl_worker --queues <names>` with the queues of your declarations. The worker runs maintenance itself, so nothing needs a schedule.
  Set `BACKGROUND_EXECUTION` to `'pull'`, or remove the key. Remove `STARTER_QUEUE`.
  `celery worker -l info` printed the INFO lines of the application. `dl_worker` sets up no logging.
  Give the loggers of the application a handler and the level INFO in `LOGGING`, or those lines do not appear.
  [Logging](logger.md#configure-them) shows the entry for the library and for the loggers of the application.
- **Before 0.17.0.** Test settings that set `BACKGROUND_EXECUTION` to `'sync'` call `django_logic.conf.enable_sync()` first.
- **Before 1.0.0.** `Action` and `BackgroundAction` no longer exist. Declare a `Transition` or a `BackgroundTransition` with no `target`.
  Such a `Transition` takes the state lock, which an `Action` did not. Declare `lock=False` on a `Transition` that must take no lock.
- **Before 1.1.0.** `INSTALLED_APPS` holds `'django_logic'` only. Remove `'django_logic.background'`. The app label and the table name stay.
- **Before 4.0.0.** `ProcessScenario.assert_state_trace` no longer exists, and it has no replacement. Assert the state after each step with `assert_state`.
- **Before 5.0.0.** A test that injects a failure passes `expect_raises`. Give the exception type for a side effect of the action that the test runs.
  `next_transition` and `BackgroundEffect` no longer exist. [The 6.1.2 guide](https://github.com/Borderless360/django-logic/blob/v6.1.2/docs/upgrading.md) gives the steps in its section for version 5.
- **Before 6.0.0.** `LOCK_TIMEOUT` no longer exists. Pass plain JSON in job arguments. Give a date, a time, a `Decimal` or a UUID as text. Give a tuple or a set as a list.
  `DatabaseTransition` and `submission_context` no longer exist. The 6.1.2 guide gives the steps in its section for 6.0.
  Remove `include_locked` from `get_available_actions()` and `get_available_transitions()`. There is no replacement flag.
  Both methods check the state, conditions and permissions on the supplied instance. Neither checks locks or reserves an action.
  Handle `TransitionTemporarilyUnavailable` when you call the action if another transaction holds the lock too long.
  The library also removed `transition_statistics` and the `--stats`, `--since` and `--json` options of `dl_transitions`.
  Run `python manage.py dl_transitions` to list waiting jobs. Query `TransitionMessage` for reports on the jobs that remain after cleanup.
- **Before 6.0.0, after the upgrade.** The library no longer uses the Django cache. Release 5.2.0 moved the state lock from the cache to the database. Release 6.0.0 removed the report of worker presence, which was the last cache call.
  Remove the Redis cache setting and the `redis` package when nothing else uses them.
  Do this last. Releases 3.2.0 and 4.3.2 keep the state lock in the cache, and their system check refuses a cache that is not shared.

For other changes, see the [changelog](https://github.com/Borderless360/django-logic/blob/master/CHANGELOG.md) and the [changelog before version 4](https://github.com/Borderless360/django-logic/blob/master/docs/history/CHANGELOG-pre-4.md).
The sections below give the changes of each release after 6.1.2. They apply to every upgrade.

The migrations of the job table apply in the forward direction only.
Django refuses to unapply 0017, 0021, 0022, 0024 and 0025.

## From 26.12.18 to 26.12.22

Install the release and restart the workers. This update adds no migration and requires no change to settings or jobs.
If standard output refuses the start line, the worker logs a WARNING and continues.
After SIGTERM it finishes its running jobs and exits with code 0.
Builds from a source ZIP now include the same guides as builds from a Git checkout.

`ProcessScenario` now prepares each test before its `setUp()` runs.
When a test injects an expected failure, the transition logger omits that exception.
Use `assert_raised` to check what the caller receives and `assert_error_recorded` to check what a job saves.
Application logging stays the same.

## From 26.12.17 to 26.12.18

This release adds no migration and no setting. It corrects guides and the licence fields of the package. An application behaves as before.

- The Python files of the package are the same as in 26.12.17.
- A build from source now needs setuptools 77.0.3 or later. `pip` and `uv` install it for the build by themselves.
- The package metadata gives the licence as the SPDX expression `MIT`. The licence itself does not change.

## From 26.12.15 to 26.12.17

This release adds no migration and no setting. Three things change for an application:

- `dl_worker` prints one start line on standard output. The line gives the queues, the number of attempts at a time and the name of the logger.
  A script that reads the standard output of the worker must accept this line. The log lines do not change.
  A worker that cannot print the line writes a WARNING and starts all the same.
- Three error texts of the test helpers change. A test that matches an old text must change.
  The `ValueError` for an injected failure without `expect_raises` no longer starts with `Injected failures require`.
  The failure of `assert_not_raised`, and of a call with `expect_raises=False`, no longer starts with `Expected the failure to be swallowed`.
  The timeline line of that failure no longer says `propagated (expected swallow)`.
  The failure for an error that the test did not expect keeps `raised unexpectedly` and gets a second line.
  Each text now names `expect_raises=<exception type>`, which is the value for a side effect of the action that the test runs.
- The installed package holds the guides in the folder `django_logic/docs/`. They match the installed version.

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
