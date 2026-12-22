# Running workers

The database stores each submitted job and its retry history.
Workers select available jobs directly from that database.

The worker restores the user saved when the job was submitted.
If that account no longer exists, the worker records a failed job and stops it without retrying.
It leaves the business state unchanged and runs no business functions or callbacks.
Review the failed job before submitting replacement work under an authorized user.
Jobs submitted without a user still run as system work.

`dl_worker` requires Linux. On macOS or Windows, run the worker in a Linux VM
or container. The command refuses other operating systems before running its
checks or starting worker activity. Native macOS jobs can abort when looking
up a provider hostname after the worker starts a job process with `os.fork()`.
Synchronous transitions and single-process SQLite developer tests do not
require Linux.

## Selecting and retrying jobs

A worker selects an eligible job from its queues using `SELECT FOR UPDATE SKIP LOCKED`.
A running job holds its database row lock, so other workers skip that job.
Fairness-group records let each group make progress without limiting its parallel jobs.
Within a fairness group, workers select jobs by when they became ready, then by submission order.
A deferred job follows work ready before its new due time, even when the deferred job was submitted first.
This lets required newer work run before an older job checks its result again.
Jobs without a deferral keep their submission order, including jobs without a fairness key.
A failed attempt waits until its retry time. The configured error limit stops repeated failures.
Error retries keep their submission order once the retry wait ends.
A lost business connection releases its row lock. If a worker exits between selecting a job and acquiring its execution lock, another worker can recover the job after five seconds. External side effects require application duplicate protection.

When a job calls a synchronous transition on its own state field, the selected
state and its job record commit together. A savepoint rollback restores the
previous choice. If a non-atomic job commits a choice and then retries, its
side effects can run again and complete the remaining work. Give external
requests a durable receipt or idempotency key. A later change to a different
state still supersedes the job.

Each job runs in a separate process. The worker records crashes and stops
jobs that exceed their declared timeout. The job row remains the source for recovery.

Submission sends a `LISTEN/NOTIFY` notification after committing the job.
The notification names the queue of the job. A worker that does not serve that queue keeps waiting.
A lost notification costs at most the normal polling interval; the saved job remains available.
Transaction pooling uses that polling interval because it cannot keep a session subscribed to notifications.

## Worker processes

A transition without `queue=` uses the queue `django_logic`.

```
python manage.py dl_worker --queues django_logic
python manage.py dl_worker --queues django_logic.critical,django_logic.fast
```

One worker serves one group of queues. Set `--concurrency` to run several
jobs in parallel. Several workers can serve the same queues.
An unknown `BACKGROUND_EXECUTION` value fails at startup.

`dl_worker` keeps running when its queues are empty. For a deployment check, submit a test job and verify its result before sending SIGTERM.
For a single example in a test, [`ProcessScenario.background_transition()`](TESTING_GUIDE.md#processscenario-api-reference) runs the job in the test process.

Each job runs in its own process. When that process finishes, the worker can start another job.
The worker continues checking timeouts while it records failures and runs maintenance.
If a database lock prevents failure recording, the worker keeps the failure and retries the write.
When the wait persists, a warning names the job and elapsed wait.
Inspect the PostgreSQL lock holder so the worker can record the failure before another attempt starts.

## Sizing a deployment

Memory and database connections set the size of a deployment.

**Memory.** Each worker process loads the full Django application, and each running job adds its own peak memory.
Most jobs need little memory, and a few need much.
Several workers with one slot each must all have room for the largest job. One worker with several slots needs that room once.
Prefer fewer workers with a higher `--concurrency`. Use separate workers when queues need separate capacity.

**Connections.** Each running attempt normally holds one database connection.
An `atomic=False` attempt uses two: one locks its job, while the other saves
model writes independently. Applications may open additional connections. Budget
`workers × (concurrency + 3)` connections per queue group for atomic jobs.
For `atomic=False` jobs, budget `workers × (2 × concurrency + 3)`. The three extras
are the worker's LISTEN connection and the two connections of its maintenance process.
Maintenance holds one connection for its lock and one for its checks.
Add any connections that consumer callbacks open. Keep the total under the
database plan's cap, or under the pgbouncer pool size. A worker that
cannot connect logs and retries; a database at its cap refuses the web
processes too, so leave headroom for them.

## Stopping a worker

A platform sends SIGTERM before it replaces a worker, for example when it
deploys. `dl_worker` then takes no new job, waits for its running jobs, and
exits with code 0. A job process ignores SIGTERM, because some platforms send
the signal to every process. A program that the job starts inherits this, so
`terminate()` does not stop it unless the program handles SIGTERM itself. Stop
such a program with `kill()`.

A job that the worker claimed at the moment of the signal does not start. It
stays ready for another worker. A maintenance pass that still runs gets five
seconds. Then the worker stops it, and the next pass of any worker repeats
its work.

The platform ends the wait at its own limit: 30 seconds on Heroku, and
`terminationGracePeriodSeconds` on Kubernetes. A job that still runs at that
limit stops there, and the next worker runs it again from its first step. Set
the limit above the longest provider request of the worker's jobs.

## Monitoring worker availability

The worker replaces unusable connections after database errors and tries again.
Job processes close their own connections when they finish normally.
If closing a connection fails, the process attempts one warning through the configured logger.
It waits at most two seconds for that warning, then exits with the original job result.
The warning names the job and exception type without including connection error details.
The library makes no database query to report this warning. Application logging handlers still control their own work.
A repeated `could not start an attempt` or `could not start maintenance` error
can mean the database remains unavailable, even when the worker process is alive.
Alert on those repeated errors and check database availability and connection limits.
An expected job-selection statement timeout is a warning. The worker keeps its normal retry behavior.
Only a confirmed PostgreSQL lock conflict counts as a held job when checking worker activity.
If that check fails, retry status warns and uses the job's saved retry times.
Queue reports surface the database error instead of claiming a worker is active.

When `dl_worker` stops, jobs, failed-job completion and history cleanup all stop.
History cleanup deletes completed jobs that are older than `TRANSITION_MESSAGE_CLEANUP_DAYS`, which is 7 days by default.
Monitor the worker process directly:

- a process supervisor that restarts the worker and reports the restart
  (on Heroku, dyno-crash alerts);
- `python manage.py dl_transitions` during an incident: it lists the
  uncompleted rows and names the ones nothing is serving.

Maintenance reports jobs that never started.
`detect_stuck_transitions` writes one line for each queue whose jobs waited longer than the retry window without a first attempt.
The line is an ERROR when no worker started a job of that queue in the window and no worker holds one now.
It names the oldest job, the number of jobs behind it, and the `dl_worker` command that serves the queue. Alert on this line.
The line is a WARNING when a worker still takes jobs from the queue. The queue is behind, and its jobs run in turn.

A worker can serve several queues. When jobs of its other queues fill every slot for the whole window, a queue that it serves still gets the ERROR.
Give that queue its own worker, or give the worker more slots.
Maintenance runs inside a worker, so no line appears when no worker runs. That is why the process alert comes first.

The queue report does not cover two cases:

- A job that keeps deferring. It has a first attempt, so the queue report does not include it.
  Maintenance writes one WARNING an hour for each queue and transition whose jobs still defer more than 24 hours after their first start.
- A job that lost its worker after its first attempt, on a queue that no worker serves now.
  `dl_transitions` lists it. A call for its record gets the refusal reason `background_stranded` after the retry window.

## Warning and error lines

The worker and maintenance lines use the `django-logic` logger. The job lines use `django-logic.transition`.

| Line | Meaning | What to do |
| --- | --- | --- |
| ERROR `detect_stuck_transitions: TransitionMessage#… has waited … and no worker has picked up a row from that queue` | No worker starts jobs from this queue. | Start a worker for the queue, or give the queue more slots. |
| WARNING `detect_stuck_transitions: queue … is behind` | A worker serves the queue, but jobs wait longer than the retry window. | Add slots or workers if the line repeats. |
| ERROR `pull: could not start an attempt` or `pull: could not start maintenance` | The worker could not use the database to select or start work. | Check that the database is available. Check the connection limit. |
| WARNING `pull: the attempt for TransitionMessage#… ran past its declared timeout` | The worker stopped a job that ran longer than `timeout=`. The job counts one error. | Check the provider, or raise the timeout in the declaration. |
| WARNING `pull: the job process for TransitionMessage#… was killed by signal …` or `… stopped with exit code …` | A job process stopped before it saved a result. The job counts one error. | Read the worker log for that time. A kill by the platform often means too little memory. |
| WARNING `pull: recording the result for TransitionMessage#… has waited … for a database lock` | Another transaction holds the job row. | Find the transaction that holds the lock in PostgreSQL. |
| ERROR `pull: could not record the result for TransitionMessage#…` | A database error stopped the worker when it saved a failure. The worker keeps the failure and tries again. | Check that the database is available. |
| WARNING `pull: maintenance exceeded its 60s limit` or `pull: maintenance stopped with exit code …` | A maintenance pass did not finish. The next pass repeats its work. | If the line repeats, look for a blocked deletion or a slow callback. |
| ERROR `tr_id Fail action=… instance=… job=…` | One attempt of a job failed. The record field `job_failure` is `attempt`. | Nothing for one line. The job retries up to the error limit. |
| WARNING `report_deferring_jobs: queue …, transition …: … still defer more than 24 hours after the first start` | Jobs defer again and again. Each record refuses other transitions of the process while its job waits. | Find what the jobs wait for. The application decides when the wait must end. |
| WARNING `Maintenance completed TransitionMessage#… as failed` | Maintenance completed a failed job, because no job process did. The line gives the reason and the last error. | Read the last error. Find why the job process stopped. |
| ERROR `Background job … could not record its required business failure` | The `record_failure` function raised for the first time. The job stays uncompleted. | Correct the function or the business record. Maintenance tries again. |
| WARNING `Background job … still cannot record its required business failure` | A later attempt of the same failure record raised. The line gives the attempt number and the time of the first failure. | The same as for the first failure. |
| WARNING `… [superseded] worker state guard: expected …, found …` | The business state changed while the job waited. The job ran no more work, and the new state stays. | Nothing, when the change was intended. |
| ERROR `TransitionMessage#… cannot be restored` | The saved model, record, process, action or user no longer exists. The job is completed as failed. | Read the saved error before you submit the work again. |
| ERROR `… could not write failed_state …` | The database refused the failed state. | Correct the cause. Then call the action again from the current state. |
| WARNING `…: another transaction held the record for more than 2 seconds` | A transition was refused, because another transaction held the business row. | If the line repeats for one record, find the transaction that holds the row. |

## Provider receipts that must survive a failed attempt

`BackgroundTransition(atomic=False)` keeps the same job-row lock on a separate
connection. Model side effects use their normal connection in autocommit.
Final state and job completion commit together on the connection holding the lock.
A side effect's failure or deferral remains its result when another transaction holds the business row.
A deferred job keeps its due time without spending an allowed error.
A permanent failure completes the job. If its business row remains locked, the worker records that problem separately.
It leaves the business state unchanged and skips failure callbacks in that case.

This option works with transaction pooling: it uses no session advisory lock.
The locking transaction remains open during provider work, so the database
idle-transaction timeout must exceed the declared job timeout. Losing that
connection releases its lock. An external request already running may continue;
durable pending receipts or provider idempotency keys must prevent duplicate requests.
The engine checks the connection before starting each subsequent side effect.
See [provider receipts](recipes/provider-receipts.md) for the consumer contract.

## PostgreSQL connection pooling

For PgBouncer transaction pooling, set `DISABLE_SERVER_SIDE_CURSORS=True` on
the Django database configuration. Django disables prepared statements by default
with psycopg 3. Do not add psycopg 3 connection options to a psycopg2 connection.
Configure SSL for the actual application-to-pooler connection; do not copy
an environment-specific SSL setting into every deployment.

A job keeps a transaction open while it holds its row lock. Set the database
idle-transaction timeout above the declared job timeout. Budget the extra connection
for `atomic=False` as described above. A session lost during an external request
cannot stop that request; the application must prevent duplicate external changes.

## Inspecting jobs

```bash
python manage.py dl_transitions
python manage.py dl_transitions --send 1234
```

`dl_transitions` lists every uncompleted background transition, oldest first. Use `--queues` to filter the list.
Each line gives the job ID, the model and record, the process and action, and these fields:

| Field | Meaning |
| --- | --- |
| `queue` | The queue of the job. |
| `errors` | The recorded errors. The job completes as failed at `TRANSITION_MESSAGE_MAX_ERRORS`. |
| `start_attempts` | The times that a worker selected the job. |
| `deferrals` | The times that the job raised `Defer`. |
| `age` | The minutes since the job was submitted. |

The end of the line says why the job is not complete:

| Reason | Meaning |
| --- | --- |
| `business work has failed; maintenance retries recording the required failure outcome` | The `record_failure` function has not saved its record yet. |
| `waiting until <time>: <reason>` | The job deferred. It runs again after that time. |
| `at TRANSITION_MESSAGE_MAX_ERRORS` | The job spent every attempt. Maintenance completes it as failed. |
| `waiting out the retry pause after its last error` | The job runs again after `TRANSITION_MESSAGE_RETRY_MINUTES`. |
| `retry wait cleared; a worker may claim it` | `--send` cleared the wait. |
| `an attempt has started it with no recorded result` | The job runs now, or its worker stopped and another worker must take it. |
| `claimable, and waiting its turn` | A worker serves the queue, and the job waits for a free slot. |
| `claimable, with no recent queue progress` | No worker takes jobs from this queue. Start one. |
| `claimable now` | A worker takes the job at its next selection. |

`--send <pk>` clears the retry wait on one job and wakes its workers.
The job can then run when a worker has capacity. The command runs no business functions itself.
It cannot override a saved deferral or be combined with `--queues`.

## Periodic maintenance

The worker starts one maintenance process once a minute, with a 60-second limit.
Nothing else needs a schedule. Reserve its database connections as described under sizing.

One maintenance pass runs for a database at a time. A pass takes a PostgreSQL advisory lock, and a pass that finds the lock taken stops.
A pass announces itself to the other workers, and they wait one more interval before their own pass.
So a database gets one pass a minute, with one worker or with many.
A worker behind transaction pooling cannot listen. It starts its own pass each minute, and the lock still stops a pass that overlaps another.
The worker continues enforcing job timeouts while maintenance runs application callbacks.
If a pass stops, the next pass checks the remaining unfinished jobs.
Optional callbacks for completed jobs are not retried.

- `detect_stuck_transitions` completes jobs that have used their error allowance.
  It writes `failed_state` and runs failure callbacks only when the saved state still applies and can be checked under its lock.
  For `record_failure`, it saves the required business outcome with failed-job completion.
  A failed recording remains pending for maintenance; ordinary workers do not repeat its provider work.
  Otherwise, it records why the business state was left unchanged.
  It writes one WARNING for each job that it completes. A job process that completes its own failure writes no such line.
  It leaves a new failure to its job process for one maintenance interval.
  It also reports queues without progress, as described under monitoring.
- `cleanup_completed_transitions` deletes completed jobs older than `TRANSITION_MESSAGE_CLEANUP_DAYS`.
  It keeps the newest failed job per record and process so the failure remains available for investigation.
  A later job of the same record and process that completes without failure resolves that failure.
  Cleanup then deletes the failure together with that later job.
  A pass reads the jobs that are old enough to delete, and every failed job.
  It does not read the rest of the job table.

Cleanup commits bounded groups of rows. Earlier groups stay deleted if a later group is interrupted.
An enclosing caller transaction still controls when those deletions commit.
A blocked deletion can reach the maintenance time limit and be retried on the next pass.
