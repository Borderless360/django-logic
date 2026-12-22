# Changelog

## [Unreleased]

## [26.12.22] — 2026-12-22

This release corrects worker shutdown and includes the guides in builds from a source ZIP.
It adds no setting or migration. No change to existing job declarations is required.

- If a pipe had no reader or the output device was full, `dl_worker` could finish its work and exit with code 120.
  Python kept the start line and tried to print it again when the worker stopped.
  The command now writes the line directly to standard output. If the write fails, the worker logs one WARNING and continues.
  After SIGTERM it finishes its running jobs and exits with code 0.
- A build from a ZIP could omit all the guides when the archive reader replaced the symbolic link with a text file.
  The build now reads the guides directly from `docs/`. The installed location remains `django_logic/docs/`.
- `ProcessScenario` tests used to print a traceback for each failure the test asked for.
  The transition log now omits an injected exception when the test expects it. The job still records the failure.
  Other exceptions still appear in the log, even when they have the same type and message.
- A custom `setUp()` could fail with a missing `_timeline` when it used a scenario helper.
  `ProcessScenario` now prepares each test before `setUp()` runs.
- The upgrade guide now explains when to count unfinished jobs and how to update calls that used `include_locked`.
  The release notes for 26.12.11, 26.12.15 and 26.12.17 now link to each release's own guide.
- The README now defines `book_courier` and declares `fulfil` before the tests that use them.
  One `OrderProcess` keeps the approval checks and the background action together.
  The tests check the saved courier reference after success and its absence after a failure.
- A direct upgrade from 0.4.0 could stop at migration 0011 with `KeyError: ('django_logic_background', 'transitionmessage')`.
  When the migration history lacks the job model, the error now points to the 3.2.0 step in the [upgrade guide](https://github.com/Borderless360/django-logic/blob/v26.12.22/docs/upgrading.md).
  The database operations and the required upgrade steps stay the same.

## [26.12.18] — 2026-12-18

This release corrects guides and the licence fields of the package. It adds no migration and no setting.
The Python files of the package are the same as in 26.12.17, so an application behaves as before.
Nine coding agents used release 26.12.17 on 18 December 2026 with the tasks of 16 December.
The entries for the guides give what two or more of them asked for.
The [upgrade guide](https://github.com/Borderless360/django-logic/blob/master/docs/upgrading.md) has a section for this release.

### Guides

- Four of the nine agents asked for a `LOGGING` entry next to the first worker command.
  The start line of the worker says to add one, and only `docs/logger.md` gave it.
  The README now gives the entry in its section about workers.
- Two agents came from `celery worker -l info` and asked for an entry for the loggers of the application.
  `docs/logger.md` now shows it, and the upgrade guide links it.
- The upgrade guide did not say that a worker deletes completed jobs older than `TRANSITION_MESSAGE_CLEANUP_DAYS`.
  Two agents asked for this rule, because a project can lose job history that it must keep.
  The guide now gives the rule and the step that keeps the history. `docs/workers.md` gives the rule too.
- The row for 0.4.0 to 0.17.2 of the upgrade table did not give its steps in order.
  Two agents had to work out that the cache setting stays until the end. The row now gives each step in order.
- Example 4 of the testing guide set `BACKGROUND_EXECUTION` to `'sync'` inside `override_settings`.
  Three agents could not tell if that needs `enable_sync()`.
  `ProcessScenario` runs the job inline by itself, so the example no longer sets the key.
- One agent wrote a `setUp()` in a `ProcessScenario` subclass with no call of `super().setUp()`, and a second one asked for the rule.
  The error names `_timeline` and not the cause. The testing guide now gives the rule and the error text.
- `docs/workers.md` gave one worker command, with two named queues. It now gives the command for the default queue first.
- One sentence of the upgrade guide had 29 words. It is now two sentences.

### Package

- The build wrote two warnings about the licence fields of `pyproject.toml`.
  The first one says that the licence as a table stops to work after 18 February 2027. The publish job builds the package, so a release after that date fails.
  `pyproject.toml` now gives the licence as the SPDX expression `MIT`, and the licence classifier no longer exists.
  The licence itself does not change. A build from source now needs setuptools 77.0.3 or later, and the build installs it by itself.

### Tests of the library

- No test held the words about a `Defer` in the error text for an injected failure.
  No test showed that a `Defer` in a synchronous transition reaches the caller. Each has a test now.
- The test for a start line that the worker cannot print covered a write that fails.
  A pipe that no process reads fails at the flush. The test now covers both.
- A new test compares the `LOGGING` entry of the README with the entry of `docs/logger.md`.

## [26.12.17] — 2026-12-17

This release corrects the guides, the texts of the test helpers and the output of the worker. It adds no migration and no setting.
Coding agents used release 26.12.15 on 16 December 2026 with no help from a person.
Four adopted the library from PyPI, five upgraded projects from 0.13.0 and 2.3.1, and three judged the library from the web.
Each entry gives what they met. The [upgrade guide](https://github.com/Borderless360/django-logic/blob/v26.12.17/docs/upgrading.md) gives the three changes for an application.

### Upgrade guide

- The guide said "upgrade to 6.1.2 first" and sent the reader to older guides and changelog entries.
  The five upgrades installed 17 intermediate versions, and 3 of them were necessary.
  The guide now starts with one table of steps for every installed version.
  A database from 1.0.0 or later needs one `migrate` with the newest release.
  A database from 0.4.0 to 0.17.2 needs one `migrate` with 3.2.0 first.
  The table replaces every baseline that an older guide or changelog entry names.
- A direct upgrade from a release before 6.0.0 is safe only when no job is unfinished. The guide had no check for that.
  Releases 0.5.0 to 5.3.1 save some job arguments as dictionaries with the key `__dl_type__`.
  These arguments include dates, times, `Decimal` values, UUIDs, tuples and sets.
  Release 6.1.2 refuses such a job. Since 26.12.11 the library has no code for the key, so the side effect gets the dictionary.
  Migration 0017 stops `migrate` when an unfinished job has an incomplete identity, and its message names release 4.3.2.
  The table now starts with one SQL check that counts the unfinished jobs. The count must be 0.
  Every process of the old release must also stop before `migrate`, because the newest release does not share a state lock with it.
  The staged path through 4.3.2 and 6.1.2 stays for a deployment whose count cannot reach 0.
  An installed version of 6.0.0 or later needs neither step.
- The code changes of an old project were in two changelog files and in the guide of the 6.1.2 tag.
  The guide now lists them by the version that a project comes from, from 0.16.0 to 6.0.0.
- All five upgraded projects kept Redis and the cache setting. No current guide said that the library makes no cache call.
  Release 5.2.0 moved the state lock from the Django cache to the database, and release 6.0.0 removed the report of worker presence.
  The guide now says when a project can remove the cache setting and the `redis` package.

### Test helpers

- Six of nine agents had a failing test run on `expect_raises`. Four of them chose `expect_raises=False` first.
  The error texts and two docstrings gave `False` as an equal choice. It is not.
  The error of a side effect reaches the caller of its action, also when a background transition runs inline.
  `False` fits a failure that a callback contains, and a `Defer` that a test injects into a background transition.
  The `ValueError` for an injected failure, the failure of `assert_not_raised` and the docstrings of `transition()` and `background_transition()` now say so.
  Two failure texts now give `expect_raises=` with the exception type that the test met.
  They are the failure of `assert_not_raised` and the failure for an error that the test did not expect.
  The helpers behave as before. A test that matches an old text must change.

### Worker

- `dl_worker` wrote nothing at its start. With the default logging of Django, Python drops the INFO lines of the worker.
  Five of nine agents met an empty worker log. Two agents that came from `celery worker -l info` lost the INFO lines of their application too.
  `dl_worker` now prints one start line on standard output, after its start checks pass.
  The line gives the queues, the number of attempts at a time and the name of the logger.
  A worker that cannot print the line logs a WARNING and starts.
  The README names the logger `django-logic` and links the `LOGGING` entry.

### README

- All four agents that adopted the library did not expect that a call with no user skips a permission.
  The README gave the rule three times in three wordings, far from the first permissions example.
  Two agents then set `permissions_class = StrictPermissions`. That class refuses every call with no user, for every action of the process.
  The README now gives the rule once in full, next to the first permissions example, with the effect of `StrictPermissions`.
- The README had no test example for a failure, and it gave the retry defaults as setting names only.
  Three of the four agents that adopted the library asked for the numbers.
  The README now has the example and the numbers: 5 attempts, 2 minutes apart.
- The first worker command served queues that a first project does not use. It now serves the default queue `django_logic`.
- The sentence "Configure the database below." had no section below it. It no longer exists.
- One relative link did not work on PyPI. It is now an absolute link.
- The README did not say how versions are numbered. It now gives the rule, and it says to pin an exact version.

### Package

- Five of nine agents asked for the guides inside the installed package. Two agents without web access missed facts that only the guides give.
  The wheel now holds the guides in the folder `django_logic/docs/`. They match the installed version. They add about 45 KB to the wheel.
  The changelog files stay outside the wheel.
- The summary on PyPI said "state machines", and the keywords held `workflow`.
  All three agents that judged the library from the web called it a state machine framework.
  The summary now uses the words of the README: a business logic layer, whose background transition saves its job with the state change.
  The keyword `workflow` no longer exists.
- `CLAUDE.md` called the library a workflow library. It now uses the words of the README.
- `RELEASING.md` now says that a release which changes an upgrade step updates the table of the upgrade guide.

## [26.12.15] — 2026-12-15

This release changes how tests behave. It adds no migration and no setting. A deployed application behaves as before.
The [upgrade guide](https://github.com/Borderless360/django-logic/blob/v26.12.15/docs/upgrading.md) gives the corrections for the tests of an application.

### Tests

- A Django `TestCase` ran the callbacks of a synchronous transition at once after `enable_sync()` (#456).
  A deployed application runs them when the outer transaction commits. So such a test did not follow the rule of the application.
  In such a test, the callbacks of a transition that a callback started did not run at all.
  This test-only path no longer exists. The callbacks of a synchronous transition and the INFO lines of every transition wait for a commit in every test.
  Wrap the action in `captureOnCommitCallbacks(execute=True)`, or use a test with real commits.
  A test that expects a callback to leave a value as it was still passes, but it no longer checks the callback.
  The [upgrade guide](https://github.com/Borderless360/django-logic/blob/v26.12.15/docs/upgrading.md) gives both corrections.
  A background transition in inline execution still runs its job and the callbacks of the job in the caller.
- `from_snapshot` accepted a name that the model does not have (#463).
  It kept the value on the Python object and saved the row with the default of the field.
  It now builds the record with the constructor of the model and raises `ValueError` before it saves.
  The message gives each such name. The same applies to the name that receives `state`.
  A custom `__init__` or a `post_init` receiver now gets the recorded values, such as text for a date.
  It got the defaults of the fields before. A `TypeError` from such code reaches the caller unchanged.
  A snapshot of a model whose state field is not `status` must give `state_field`.
  The restore does not detect a state that goes to another field of the model.

## [26.12.11] — 2026-12-11

This release adds no migration and no setting. Workers and producers of 6.x can run together with it.
Versions now use the calendar date of the release.
The [upgrade guide](https://github.com/Borderless360/django-logic/blob/v26.12.11/docs/upgrading.md) lists what a log filter or an alert must change.

### Log lines

- A transition wrote about ten INFO lines. It now writes one INFO line when it ends without a failure.
  The line names the transition, the action, the record, the state before and after, and the duration.
  The line of a transition that another transition called also names the root and the parent.
  A background transition writes one line when it saves the job and one when a worker completes the job.
  The library writes each line when the database commits the change. A change that rolls back writes no line.
  The step lines are now DEBUG lines. Set the `django-logic.transition` logger to DEBUG to read them.
  Failure lines keep their levels.
- Log lines could carry personal data. The line for an action that is not available printed the user.
  That line and its exception text now give the primary key of the user.
  Log records attached every argument value as `kwargs`. They now attach the sorted argument names as `argument_names`.
- A superseded job wrote an ERROR line. The library expects this result when the business state changes while a job waits.
  The line is now a WARNING. `completion_kind` and the `[superseded]` text in `last_error_message` do not change.

### Failed jobs

- A background job with `record_failure=` wrote the WARNING "Stuck transition … forcing terminal state" for each ordinary failure.
  The job process now completes its own failure without that line.
  Maintenance writes one WARNING for each job that it completes. The line gives the reason and the last error.
- A `record_failure` function that kept raising wrote an ERROR with a traceback and a WARNING for each attempt.
  The first failure now writes one ERROR with the traceback.
  Each later attempt writes one WARNING with the attempt number and the time of the first failure.
  `failure_side_effect_error` saves the number and the time.
- Maintenance could complete a new failure before its job process did.
  The `record_failure` function and the failure callbacks then received a recorded failure without the original exception.
  The job process now waits up to two seconds for its own job. Maintenance leaves a new failure to its job process for one maintenance interval.
- The final failure record named the private class `_RecordedFailure` when maintenance completed the job.
  The record now carries `failure_types`: the class name of the last failure and the names of its base classes.
  Every failed job saves these names in `TransitionMessage.failure_types`, with or without `record_failure`.
  A job whose process stopped without an exception saves an empty list. `failure_type` does not change.
- A side effect whose `repr()` raised stopped a background job before the side effect ran (#464).
  The worker now names a side effect without a call to `repr()`.

### Waiting jobs and cleanup

- A job that deferred again and again had no report, and its record refused other transitions of that process.
  Maintenance now writes one WARNING an hour for each queue and transition whose jobs still defer more than 24 hours after their first start.
  The line gives the number of jobs, the oldest job, its deferral count and its last reason. The report changes no job.
- The queue report asked for a row lock on each deferred job of a queue (#472).
  It now skips a job whose last attempt ended with a deferral.
- Completed-job cleanup kept a failed job after a later job of the same record and process completed without failure.
  Cleanup now deletes that failure together with the later job. A failure that no later job resolved stays.

### Worker and database load

- Each new job woke every worker, and each worker then ran a job selection. A worker that does not serve the queue of the job did the same.
  The notification now names the queue, and a worker that serves other queues keeps waiting.
  A notification without a queue name still wakes every worker, so workers and producers of 6.x can run together with this release.
- Each worker ran its own maintenance pass every minute, so several workers repeated the same checks.
  One maintenance pass now runs for a database at a time. A pass takes a PostgreSQL advisory lock, and a pass that finds the lock taken stops.
  A pass announces itself, and the other workers then wait one more interval. A database gets one pass a minute.
  A worker that cannot listen, for example behind transaction pooling, still starts its own pass.
  A pass holds the lock on a second connection. Reserve one more database connection for each worker.

### Databases

- A background submission for a record that was loaded from another database saved its job on the default database (#459).
  A rollback on the other database kept the job, and a worker then changed the record with the same primary key on the default database.
  The submission now raises `ImproperlyConfigured` before any write, for every background transition.
  The job table and the business changes of background transitions use the default database only.
  A worker restores the record of a job from the default database. Synchronous transitions still use the database of their record.

### Testing

- `assert_idempotent` passed a function that remembers its work on the Python object (#470).
  A retry on a worker gets a new object, so the test hid a repeated external change.
  The second call now receives a new copy of the row. With `refresh_from_db=False`, both calls still receive the same object.
- `ProcessScenario` wrapped a declaration two times when two processes list it (#462).
  It recorded each call twice and left a wrapper on the declaration after the test.
  It now wraps each declaration once. It restores every declaration, also after an error during the set-up.
- The library's own PostgreSQL suite no longer needs Redis (#466). The `dev` extra no longer installs `redis`.

### Removed

- The check that refused a job argument dictionary with the key `__dl_type__`.
  Only jobs saved before 6.0.0 have that key. Upgrade from 6.0.0 or later.
- The `state_hash` field of the Start line, and `State._get_hash()`. Nothing read them after 6.0.0 removed the state lock.
- The reverse step of migrations 0021 and 0022. Django now refuses to unapply them, as it refuses 0017, 0024 and 0025.
  The migration files do not change, and this release adds no migration.
- Unused arguments of the private worker functions `_start_attempt`, `_run_safety_nets` and `_execute_attempt` (#468).
  A test that calls or replaces these functions must drop `pending` and `queues`.

## [6.1.2] — 2026-12-08

- Migrations 0017, 0024 and 0025 now apply in the forward direction only.
  Django refuses to recreate discarded job columns or remove saved state and failure decisions.
- This release adds no migration. Installations already on 6.1.1 keep their existing schema and job data.

## [6.1.1] — 2026-12-07

- Background submissions reject a supplied user without a primary key.
  Pass a saved user, or omit `user` or pass `None` for intentional system work.
- Migration 0025 limits its PostgreSQL lock wait to five seconds and preserves a shorter existing limit. A busy job table
  leaves the migration unapplied so running jobs can continue and the upgrade can
  be retried. Existing job data is preserved; installations that already applied
  0025 need no further schema change. The upgrade guide explains bounded retries
  while workers run and how to arrange a quiet period if needed.
- Background workers restore business records and submitting users from each
  model's write database. A delayed replica no longer makes new records appear
  missing or lets an old user copy authorize a job after deletion or permission
  changes. Required failure recovery follows the same rule.
- State reads after saves and failed attempts use the database already used by
  the operation. A non-atomic job records restoration failures on the connection
  holding that job, without waiting on its own lock.
- Workers replace unusable database connections after claim, maintenance-start or notification-wait errors.
  This fixes jobs waiting indefinitely after PostgreSQL closes a worker's connection (#450).
- Job and maintenance processes close their database connections before normal exit.
  PostgreSQL no longer counts those normal completions as abandoned sessions (#449).
  A cleanup failure attempts one warning within the existing report-delivery time limit.
  Cleanup and reporting failures do not change the job result. Successful cleanup adds no reporting wait.
- A job-selection statement timeout produces a warning and keeps the normal retry wait.
  Explicit query cancellation and connection failures remain errors.
- A failed database connection no longer counts as evidence that a worker holds a job.
  Retry status warns and uses the saved retry times. Queue reports surface the database error instead of claiming worker progress.

## [6.1.0] — 2026-11-28

- `BackgroundTransition(record_failure=fn)` records a required business failure
  in the same database transaction as failed-job completion. It also runs during
  recovery after a job process stops on its final attempt. A failed recording
  remains available for maintenance without repeating provider work. Saved users,
  application permissions and temporary deferrals keep their existing meaning.
- `failure_matches(exception, ErrorType)` preserves business error distinctions
  after recovery by comparing saved exception type names without importing them.
- Migration 0025 adds the saved failure decision and type names. Apply it before
  starting this version. Replace old workers before enabling `record_failure`.

## [6.0.1] — 2026-11-27

- A background job submitted by a user stops if that account is deleted before execution.
  Previously, the worker ran the job without a user, allowing application code to treat it as system work.
  The worker now records a failed job without running business functions or callbacks, including during failure maintenance.
  The business state remains unchanged. Review the job before submitting replacement work under an authorized user.
  Jobs submitted without a user still run normally. This change requires no database migration.

## [6.0.0] — 2026-11-27

- Background jobs accept plain JSON arguments. Finish jobs containing legacy type tags before upgrading.
- `get_available_actions()` and `get_available_transitions()` no longer accept `include_locked`.
  Both methods check the supplied record without checking locks. Handle `TransitionTemporarilyUnavailable` when calling the action.
- This release removes `transition_statistics` and the `--stats`, `--since` and `--json` options of `dl_transitions`.
  Use `dl_transitions` to list waiting jobs. Query `TransitionMessage` for reports on the jobs the database still holds.
- Looking up an undeclared action raises `AttributeError`. A declared action can still refuse a call.
- A synchronous `Transition` commits required database changes and its target together.
  Its callbacks run after the outermost commit. Use `BackgroundTransition(atomic=False)` for
  jobs that independently commit progress.
- PostgreSQL locks the business record while checking the source, conditions and permissions.
  Migration 0023 removes the separate state lock tables. Remove `DatabaseTransition`,
  `LOCK_TIMEOUT` and `submission_context` as described in the [upgrade guide](docs/upgrading.md).
- A job can use a synchronous action on its own process to choose its outcome.
  Migration 0024 records that choice in the business transaction. A retry resumes from the
  committed choice, and rolling back a savepoint discards the choice made inside it.
  Workers claim a job and record its start in one SQL statement.
- Custom `is_valid` methods still determine availability. Their boolean result supplies no
  guard-specific reason or user-facing message.

## [5.3.1] — 2026-11-25

### Fixed

- Applications can report a background job once its final failure is saved. Earlier versions logged
  individual attempts before the worker knew whether the job would retry. The new log record names
  the model, process, transition and exception class. It omits the job arguments and exception text.
  A reporting error leaves the saved failure intact. This release requires no database migration.

## [5.3.0] — 2026-11-24

### Fixed

- A state-lock check outside a transaction on the default database reads through the default connection.
  Before, each check opened and closed its own PostgreSQL connection.
  A web request that listed available transitions opened one connection for each process it checked.
  Inside such a transaction, a check still uses its own short connection,
  so it sees locks that other connections committed after the transaction started.
- A listing of available transitions reads the lock of its record once.
  Before, it read the same lock again for each nested process.
- The log line for a failed side effect now carries its exception, like the line for a failed callback.
  The line for a record that cannot be reloaded after a rollback does too.
  Before, only the text named the exception. An error tracker such as Sentry then
  grouped these lines by their text and could not filter them by exception class.
- Completed-job cleanup no longer reads the whole job table on each pass.
  Before, a pass with nothing to delete still visited every completed job.
  Every worker runs a pass once a minute.
  Cleanup now reads the jobs that did not fail through an index by age.
  It reads the failed jobs through an index by record and process.
  That read finds each failure that a newer failure of the same record and process replaced.
  The retention rule does not change. Cleanup keeps the newest failed job of each record and process.
  A pass still reads every failed job, so its time grows with the number of failures that cleanup keeps.

### Upgrade

- Migrations 0021 and 0022 each add one index to the job table.
  PostgreSQL builds each index without blocking job writes, so producers and workers can keep running.
  A build waits for the transactions that were open when it started.
  If something interrupts a build, PostgreSQL leaves an invalid index.
  Drop `dl_bg_cleanup_age_idx` or `dl_bg_failure_idx` in that case, then run `migrate` again.
- The saved-job format does not change. Deploy the same package to application processes and workers.
- An error tracker now groups the failed side-effect line by its exception.
  Issues that it grouped by the text of the line stop receiving events.
  See the [upgrade requirements](docs/upgrading.md).

## [5.2.2] — 2026-11-20

### Fixed

- An older copy of a record can now save changes without undoing a transition.
  An ordinary save of an existing record excludes its bound state fields.
  To write a state field directly, name it in `update_fields`.
  An ordinary save keeps the existing signal behavior for fully loaded records. An insert writes the initial state.
- `ProcessManager.state_fields(model)` lists the protected field names, including fields shared with parent and proxy models.
- Preserve normal inserts and copies between databases while protecting state
  when a supplied primary key identifies an existing record.
- Restore migration SQL inspection after the earlier migrations were combined.
  Existing migration history and database operations remain unchanged.

### Worker requirements

- `dl_worker` requires Linux and now rejects unsupported systems before starting
  work. Use a Linux container or virtual machine on macOS or Windows.
  Ordinary synchronous library use and local SQLite tests remain available.

### Upgrade

- Upgrading from 5.2.1 adds no database migration or saved-job format change.
  Deploy the same package to application processes and workers.
- An ordinary save preserves bound process state. Name a state field explicitly
  in `update_fields` only when deliberately writing it outside a transition.

## [5.2.1] — 2026-11-20

### Fixed

- Reduce PostgreSQL time spent setting transaction limits during work selection,
  worker supervision and state-lock operations. Read the two current settings
  directly and apply both limits in one statement instead of scanning `pg_settings` twice.
- Preserve stricter current timeouts, PostgreSQL time units and transaction-local
  settings. No migration, declaration or worker configuration change is needed.

## [5.2.0] — 2026-11-17

### Fixed

- A stopped background job releases the locks taken by its nested synchronous
  transitions. The worker removes only that process owner after confirmed exit,
  and records its failure before another worker can retry.
- PostgreSQL stores ownership separately from business transactions. Losing a
  business connection does not release the token while its configured lease is valid.
  Token-checked deletion and process ownership prevent delayed operations from
  removing or recreating another process's lock.

### Changed

- Replace cache state locks with committed ownership records. No business-facing
  option, cache adapter or compatibility path is added. DatabaseTransition remains
  for work that PostgreSQL can roll back completely.
- Migration 0020 creates two internal tables. Stop every old process that runs transitions
  before switching versions; old and new locking stores do not coordinate.
  Budget the short independent ownership connections. See the
  [upgrade requirements](docs/upgrading.md).
- Preserve the full configured ownership lease for unobserved interruptions.
  Lease expiry does not guarantee an old external operation stopped; application
  receipts and duplicate protection are still required.

## [5.1.2] — 2026-11-16

### Fixed

- Allow related records to complete foreign-key checks while a PostgreSQL transition protects the referenced row.
  Use `FOR NO KEY UPDATE` for state protection. Concurrent updates, deletion and key changes still wait until the transaction ends.
  This removes an unnecessary lock conflict reproduced during concurrent shipment completion and courier manifest preparation.

### Upgrade

- No new migration or declaration change is needed.
- Review explicit application locks on the same records. Stronger application locks can retain the original conflict.
  Protecting a state row does not freeze its related records; applications must coordinate changes to collections used by business rules.
  See [locks and transactions](docs/transactions.md).

## [5.1.1] — 2026-11-16

### Fixed

- A successful inline job restores its application context without passing an unrelated exception being handled by its caller.
- When application-context restoration prevents maintenance from completing the business action, retain the earlier business error alongside the context failure.
- Name `JOB_CONTEXT` in capture errors while preserving their exception types.
- Make worker diagnostics describe deferred jobs, maintenance failures, actual saved states and operating-system signal names accurately.

### Changed

- Remove the unused `TransitionMessage.operation_name` alias; use `transition_name`.
- Simplify current guides, distinguish the three context APIs, and document repeatability tests, maintenance failures and manual/automatic action choices.
- State the required stop, migrate and restart procedure for migration 0019. Published migrations are unchanged; 5.1.0 installations need no new migration.


## [5.1.0] — 2026-11-16

### Added

- Preserve application audit context with the project-level `JOB_CONTEXT` adapter.
  Capture trusted context when accepting a job and restore it for attempts, retries and completion hooks.
  The context has its own nullable field; business declarations and arguments do not carry it.
- Add `ProcessScenario.assert_deferred()` to check a saved wait. A premature `retry_transition()` now fails instead of reporting an unexecuted attempt as successful.

### Changed

- Declare synchronous transition options explicitly and keep background-only validation in `BackgroundTransition`.
  Unknown options raise `TypeError`. Every process binding requires the installed `django_logic` app.
- Keep business arguments named `action_name` instead of silently dropping them.
  Both synchronous and background hooks receive the actual declaring process class.
- Organize current documentation into declarations, jobs, transactions, refusals, workers and upgrades.
  Preserve release notes before version 4 in a separate historical archive.
- Require PostgreSQL and Redis tests on every supported Django version before publishing.
  Validate a dated changelog entry before uploading package files.

### Fixed

- A state object without its own lock token cannot release another object's cache lock.
- Reject reserved action arguments before waiting for a lock, and refuse unknown or malformed saved type tags.
- Preserve trace identifiers through background success and failure callbacks.
- Complete unrestorable jobs through one failure path that clears current waiting metadata.
- Complete jobs as failed after repeated application-context setup errors, without running work under incorrect attribution.
  Context cleanup errors are logged separately. They cannot hide required-work errors, count a failure twice or retry committed success.
- Log unexpected job-process exceptions before exit so the recorded crash can be investigated.
- Export `AlreadyInProgress` from `django_logic.background` and reject conflicting `dl_transitions --send` and `--queues` options.

### Upgrade

- Apply migration 0019. It adds nullable application context and removes six database defaults used by older producers; model defaults remain.
- Use Django 5.2 or later. Tested versions are 5.2, 6.0 and 6.1.
  PostgreSQL workers require psycopg 3.2 or later, or Django's supported psycopg2 driver.
  The `postgres` extra installs psycopg 3; install `redis` when using Django's Redis cache.
- Adapters must clear missing context with `restore(None)` and restore ambient context when their scope exits.
- Concurrent production state guarantees require PostgreSQL. SQLite remains suitable for single-process business tests.
- See [upgrading](docs/upgrading.md) and the [API reference](docs/reference.md).

## [5.0.0] — 2026-11-13

### Removed

- Remove `BackgroundEffect`, `background_effects`, `next_transition` and `NextTransition`.
  Required work uses ordinary business jobs or functions within one job; callbacks remain optional.
- Remove saved-job restoration guesses. Workers require the recorded process class, declaring class, field and action.
- Migrations 0017 and 0018 refuse unsupported unfinished work before removing seven obsolete job columns.
  Historical migration files and compatible ordinary jobs remain available.

### Changed

- Require explicit `expect_raises` for injected `ProcessScenario` failures.
- A process call records its actual bound root class instead of trusting a forwarded `process_class` value.
- Document paged imports using saved progress and `Defer`, and manual and automatic actions sharing functions with separate queues.

### Fixed

- Temporary errors while constructing a saved job's Process or State remain retryable.
- Bound database waits while reading timeouts and recording stopped-job failures, so other running jobs retain timeout checks.

### Upgrade

- Upgrade from 4.3.2 with old producers and workers stopped. Mixed versions are unsupported.
- Finish jobs affected by removed declarations or application renames before applying migrations.
- Removed column values cannot be restored by reversing the migrations. Preserve historical metadata where required.
- See [upgrading](docs/upgrading.md).

## [4.3.2] — 2026-11-13

- `dl_worker` handles SIGTERM. It takes no new job, waits for its running jobs, and exits with code 0.
  A job process ignores SIGTERM, because Heroku sends the signal to every process of a dyno.
  A program that the job starts inherits this: stop such a program with `kill()`, not `terminate()`.
  Before, the worker and its job processes stopped at once. The next worker ran each job again from its first step.
  An application reproduced the cost with real worker processes and a mock courier.
  A stop came during a courier label request that the courier had accepted.
  The next run sent the request again, and the courier held the order twice.
  On Kubernetes the worker is the first process of its container, and it did not get SIGTERM without a handler.
  The pod worked for its whole grace period and then stopped at once.
  The platform still ends the wait at its own limit: 30 seconds on Heroku, `terminationGracePeriodSeconds` on Kubernetes.
  A job that still runs at that limit stops there, as before.
  A job that the worker claimed at the moment of the signal does not start; it stays ready for another worker.
  A safety-net pass that still runs gets five seconds, then the worker stops it. The next pass repeats its work.
  `run_worker` takes an optional `stop_requested` callable for the same purpose.
  No setting, migration or queue changes.

## [4.3.1] — 2026-11-12

- On PostgreSQL, saving a background job no longer writes a cache lock. The business-row lock protects the save.
  Before, a process killed during the save left the cache lock on the record until `LOCK_TIMEOUT`, two hours by default.
  Every transition on that record was refused with "State is locked" for that time.
  An application reproduced it. Its order import completion saves one shipping job for each order.
  An application test kills the job process right after it saves that row. The retry was refused, because the order stayed locked.
  The save still refuses a record that has a cache lock, and it still refuses a nested call for the same record.
  Other databases keep the cache lock for the save. Synchronous transitions keep their cache lock.
  No public name, setting, migration or worker configuration changes.

## [4.3.0] — 2026-11-11

- A callback or follow-up transition that fails with an ordinary error keeps what it saved before the error,
  also inside a transaction. Before, every error rolled back the callback's savepoint.
  An application's order and fulfilment workflows start each other from callbacks: a fulfilment's callback moves its order.
  When the order transition failed there, its failed state and the records of its failure callbacks were rolled back
  with the savepoint. The order kept its old state and nothing recorded the failure.
  A pull worker runs callbacks outside a transaction and already kept these writes, so tests and web requests
  behaved differently from workers.
  A database error still discards the callback's writes and keeps the caller's transaction usable.
  The error is still logged and swallowed, and later callbacks still run.
  Check callbacks that relied on their partial writes being discarded when they raise.
- In the test runtime (`enable_sync()`), an `atomic=False` background transition called inside a transaction
  runs in that transaction, on the caller's connection. Before, it refused, and such a test had to be a `TransactionTestCase`.
  An application's courier label requests need `atomic=False`, and several hundred application tests reach one inside `TestCase`.
  An ordinary error keeps the writes made so far; a database error discards the attempt's writes.
  The writes disappear if the test's own transaction rolls back.
  Pull workers and inline execution with autocommit keep the separate job connection.
  A `sync_execution()` block in a deployment that did not call `enable_sync()` keeps the refusal inside a transaction,
  because a caller rollback would discard provider receipts.
  No public name, setting, migration or worker configuration changes.

## [4.2.0] — 2026-11-11

- Add explicit `atomic=True` support to synchronous `Transition` and `DatabaseTransition` declarations.
  Required database changes and the final state save now succeed or roll back together when this option is enabled.
  An application's claim acceptance test reproduced retained claim and credit writes after a failed final state save.
  Application receipt completion and integration results also need this guarantee.
  A consumer qualification enables this option for a synchronous reconciliation action.
  Its final-state-save fault test checks rollback of required writes and a successful retry.
  Consumer declarations must explicitly enable the option and verify their rollback behavior before deployment.
  The synchronous default remains `False`; background defaults do not change.
  After rollback, failure callbacks receive reloaded model values, and the original error reaches the caller.
  Optional callbacks, writes to another database and external effects remain outside this guarantee.
  Subclasses that override `complete_transition` cannot enable the option; existing subclasses retain their default behavior.
- Save an explicitly empty target state. `target=None` still leaves the state unchanged;
  callers using `target=''` for that purpose must change it to `None`.
  An application's tracking reset tests require a saved empty status.
  Empty-state resets retain state protection, stale-state checks and transaction rollback.
  Background work can finish in the empty state after an in-progress state.
  No database migration or worker configuration change is required.

## [4.1.2] — 2026-11-10

- Release a status check's temporary job-row lock before returning, even inside a caller's transaction.
  Reading `in_flight()` no longer prevents another worker from starting the job until that caller commits.
- Keep optional follow-up lookup and guard failures inside the existing error handler and transaction savepoint.
  A failed optional follow-up no longer makes a completed action appear to fail or breaks its surrounding transaction.
- Include action, model record and saved job identity in background failure logs.
  After `dl_transitions --send`, distinguish a cleared retry wait from an attempt with no recorded result.
- Remove insert-conflict handling that public PostgreSQL submissions cannot reach.
  Keep the unfinished-job check, transaction rollback and database uniqueness constraint.
- Remove redundant worker checks and attribute defaults used only by unsupported test fixtures.
  Copy saved inputs into independent effect jobs without reading the submitting user again.
  Simplify synchronous database-only scope tracking while retaining row protection, cache-lock checks and reentry refusal.
- Correct temporary-refusal, retry, lock-visibility and competing-start documentation.
  Restore the list of engine-managed arguments; callers must use other names for business data.
  No database migration, queue setting or provider rate change is required.

## [4.1.1] — 2026-11-05

- Remove the state re-check after the job insert. On PostgreSQL the business row is locked before the first state read and stays locked until the caller's transaction commits, so the re-check could not fire. Its two tests go with it.
- Validate hook signatures in one walk of the process tree. The undocumented `collect_hook_signature_offenders` and `collect_request_param_offenders` are removed; no consumer imported them.
- Move the boot gate into `django_logic.conf` and delete `django_logic/background/apps.py`, which defined no app.
- Delete `django_logic/background/operations.py`; the fairness key check lives in its one caller. Drop two always-true clauses from the cleanup subquery and four dead lines: an unused options dict, a class attribute that is always overwritten, a traceback re-attachment, and a `getattr` on an attribute every transition has.
- Delete test fixtures and helpers that no test used.
- Run the `DatabaseTransition` tests in the stability job. They need PostgreSQL and Redis and ran in no CI job.

## [4.1.0] — 2026-11-04

- Add `DatabaseTransition` for synchronous PostgreSQL work that can roll back completely.
  Its nested transitions and job submissions use transaction protection without persistent cache locks.
  An application import, stock and bulk-update completion can retry after a killed job without waiting for a two-hour cache timeout.
  Ordinary transitions retain shared cache protection for external calls.
  Existing cache locks, source checks, pending jobs, permissions and reentry refusal remain respected.

## [4.0.2] — 2026-11-04

- Correct guidance for synchronous transactions and callbacks, lock refusals, client ordering, effect retention, testing and release preparation.
  Keep existing APIs, execution behavior and upgrade prerequisites.

- Preserve non-atomic side effects' failures and postponements when another transaction holds the business row.
  A permanent failure stops retries; a postponed job keeps its due time and error allowance.
  An application uses both results for provider submissions and waits between manifest operations.
- Report eligible retries and expired postponements as waiting work instead of suggesting their previous attempt is still running.
- Include the full declaring process class in text statistics to distinguish same-named provider actions.
- Fail the worker-presence regression test when its worker process raises an exception after reporting presence.
- Correct worker, transaction, retry, retention and upgrade guidance to match the current implementation.

## [4.0.1] — 2026-11-04

- Select a client's ready work before an older job postponed until later.
  An application manifest completion repeatedly waited for shipping jobs that were queued behind it.
  Postponed jobs now use their existing due time for ordering within the client.
  Client turns, job locks, retry limits and database schema stay unchanged.

## [4.0.0] — 2026-11-03

- Model snapshots no longer copy partial background job records. An application's billing
  and shipping-completion tests create required jobs explicitly. Keep model-field
  capture because these current consumer tests use it.
- Remove the unused scenario process-name override and state-trace assertion.
  Engine tests observe state writes with a test-only helper. Consumer test drives
  no longer replace `State.set_state`. Unknown failure injections still fail tests.

- A refused action no longer runs every condition and permission again to build
  an unused action list. An application uses the existing reason and user message instead.
  Remove `TransitionNotAllowed.available_actions`; callers can explicitly list actions.
- Remove unused transition command-class overrides, `BackgroundEffect.no_retry_on`,
  and `ProcessManager.unbind_model_process`. Internal tests keep their own binding
  cleanup helper. An application uses stock command classes in the current engine.

- Remove unused public request keys, `operation_options`, `RequestConflict`,
  `required_next` and `cancel_pending`. An application uses none
  of these APIs. Its required work uses ordinary background jobs and saved
  business completion states. Background effects keep their unique request keys.
- Repeated submissions are refused while a job is unfinished. After completion,
  a valid action creates a new job. Concurrent duplicates roll back preparation
  writes and callbacks from the refused submission.
- Remove `request_fingerprint` and `required_next` from the model state only.
  The database columns and defaults remain so 3.3 producers can keep inserting
  during deployment. Before upgrading, verify no unfinished job has a nonempty
  `required_next`. Cleanup no longer retains public request keys indefinitely.
- Effect jobs are inserted with parent completion. Reopening a completed parent
  by hand now fails on the effect's unique key instead of reusing old effects.
- Require new public options, columns and settings to ship with a consumer that
  uses them. The release notes explain the problem solved.

- Complete jobs whose model or transition no longer exists while retaining the
  job lock. A failed completion write now reaches normal failure reporting.
- Check failed-job business state once, under its row lock. A superseded job
  now logs a warning. If that lock times out after a manual state change,
  completion is recorded as failed instead of superseded; the manual state
  remains unchanged and failure callbacks do not run.
- Share hook validation traversal and let Python reject positional transition
  arguments before work starts. Validation messages for declared hooks stay unchanged.
- Create client turn records when a worker first selects that client's jobs,
  avoiding the duplicate write during submission. Existing queued jobs remain eligible.
- Stop the worker if another handler consumed a job process's exit status.
  An unknown result can no longer count as a successful job process.

- Remove obsolete broker design notes, Docker test wrappers and duplicate
  contributor instructions. Keep the current worker, release and credential rules.
  The tag workflow remains the publishing path and retains its existing checks.

- Remove the ten migrations replaced by the initial squash. Keep its `replaces`
  history and the next migration's dependency so upgraded and rolled-back
  applications resolve the same schema. Databases on 0.17.x or earlier must
  first run `migrate` using Django Logic 3.2 before taking this release.
- Remove custom messages for the classes and app entry retired in 1.0/1.1.
  Install `django_logic` alone; removed names now use Python's normal import errors.

Earlier releases: [changelog before version 4](docs/history/CHANGELOG-pre-4.md).
