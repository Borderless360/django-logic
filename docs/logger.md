# Django-Logic Logging

State-change logging uses two standard Python loggers. Configure their
handlers through Django `LOGGING`, as you would for any library.

## Loggers

- **`django-logic`** — general library activity (the worker loop, the
  maintenance). Available in code as `from django_logic.logger import logger`.
- **`django-logic.transition`** — the transition and job lines.
  Available as `from django_logic.logger import transition_logger`.

### Configure them

`django-logic.transition` is a child of `django-logic`. Its records also reach the handlers of the parent.
Attach a handler to the parent only. A handler on both loggers writes each transition line twice.

```python
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {
        "django-logic": {"handlers": ["console"], "level": "INFO"},
    },
}
```

This entry shows the lines of the library only. For the INFO lines of the application, add its loggers in the same way.
For example, add `"shop": {"handlers": ["console"], "level": "INFO"}` for the loggers of an app with the name `shop`.

To send the transition lines to a different handler, configure the child and set `"propagate": False` on it.

## One line for each transition

A transition that ends without a failure writes one INFO line on `django-logic.transition`:

```text
tr_id Complete action_name instance_key from 'draft' to 'approved' in 12 ms
```

The two states are the values of the state field before and after the transition.
A transition without a target shows the same state twice.
The library writes the line when the database commits the change. A change that rolls back writes no line.

A background transition writes one line when it saves the job, and one when a worker completes the job:

```text
tr_id Queued action_name instance_key from 'approved' to 'fulfilling' in 3 ms as TransitionMessage#981 on queue 'critical'
tr_id Complete action_name instance_key from 'fulfilling' to 'fulfilled' in 412 ms as TransitionMessage#981
```

The duration in the worker's line is the `duration_ms` of the job. It measures the last attempt.

A transition that another transition called also names the root and the parent:

```text
tr_id Complete action_name instance_key from 'draft' to 'approved' in 12 ms root=root_id parent=parent_id
```

The root is the first transition that the application called. The parent is the transition that called this one.
The `Queued` line and the failure line of a side effect give the same two fields.
A transition that no other transition called gives neither field.

A transition that fails writes its failure line and no `Complete` line.
A job that fails for the last time also writes the final failure record described below.
A superseded job writes one WARNING.

The steps of a transition are DEBUG lines: `Start`, `Lock`, `Unlock`, `Set State`, and one line for each side effect and callback.
Set the level of `django-logic.transition` to DEBUG to read them.

## Report a job after its last failure

The `django-logic.transition` logger writes one record with `job_failure == 'final'` after
the database commits a failed job. It is an INFO record, so a handler that drops INFO records drops it.
A Python logging filter or handler can use these fields to group an alert:

| Field | Value |
| --- | --- |
| `job_model` | The model label, for example `shop.order`. |
| `job_process` | The process name. |
| `job_transition` | The action name. |
| `failure_types` | The class name of the last failure, then the names of its base classes. |
| `failure_type` | The class of the exception object in this process. |

Use `failure_types` to find a failure by its class, for example `'shop.errors.StockUnavailable' in record.failure_types`.
The names are the same when the job process completes the failure and when maintenance completes it.
The job saves the same list in `TransitionMessage.failure_types`.
The list is empty when the job process stopped before it raised an exception, for example after a timeout.
Maintenance has no exception object, so its `failure_type` is the private class `_RecordedFailure`.

The record contains no exception message, traceback, job arguments, job ID or record ID.
Rolled-back writes, retried jobs, successful jobs and jobs overtaken by a state change emit no final failure.
Delivery is best effort if the process stops or the reporting service is unavailable after commit.

Earlier diagnostic lines that describe a background attempt's error carry `job_failure == 'attempt'`.
An application that alerts only on final failures can keep those diagnostics in its own logs.

These ERROR lines carry no `job_failure` field, so such an application still receives them:

- the first failure of a `record_failure` function;
- a failed callback or failure callback;
- a failed write of `failed_state`, and a failed reload of the record after a rollback;
- a failed cleanup of `JOB_CONTEXT`;
- a failed side effect of a synchronous transition that runs outside a job;
- every line of the `django-logic` logger, which the worker and maintenance write.

## Arguments and users in log records

Log records carry no argument values. The `Start` line and the line for a failed callback attach `argument_names`.
It is the sorted list of the argument names of the call.
The line for an action that is not available gives the primary key of the user, as its exception text does.

A failure line prints the text of its exception, and that text can contain business data.
Remove it with a `logging.Filter` on the `django-logic` logger when the deployment needs that.

## Send buffered reports before a job process exits

Pull workers use `os._exit()` when each job process finishes. This skips
Python exit handlers. Buffered logs and telemetry may still be waiting to send.
The separate process that checks stuck jobs and deletes old records exits the same way.

Applications with buffered reporting can configure one function:

```python
DJANGO_LOGIC = {
    'JOB_PROCESS_FINISH': 'myapp.reporting.finish_job_process',
}
```

The function takes no arguments. It sends only reports belonging to the
current job process. It must not change business data.

```python
# myapp/reporting.py
def finish_job_process():
    collector.send_current_process_records()
```

`collector` is application code. The library does not provide a collector
or automatically flush logging handlers, queues, or Sentry.
With the default `None`, no application reporting function runs before exit.

The library calls this function on a new daemon thread after engine work
finishes, including handled job failures. Report delivery has its own
two-second limit, even when the job has `timeout=None`.
The worker continues checking other jobs while reports are sent.
If sending blocks Python itself, the worker stops that job process.
Reporting errors or timeouts do not change the recorded job outcome or add retry errors.
This also applies when the finish function raises `SystemExit` or calls `os._exit()`.

Each collector must replace inherited buffers, private locks, sender threads,
and network clients before their first use in a job process.
Check the process ID before acquiring an inherited lock, or reset state with
`os.register_at_fork(after_in_child=...)`. Discard inherited worker records
from the job's copy; the worker still owns its original buffer.
Flush only the resulting process-local state. A standard handler's `flush()`
may do nothing, and it does not flush a separate telemetry client.
When several senders can block, start them independently within the shared
two-second limit. The finish function runs on a new thread, so it must not
depend on the thread-local state of a side effect.

Delivery is best effort. A crash, `SIGKILL`, or `os._exit()` during business
work skips the function. The library retains `os._exit()` after delivery
and does not run inherited Python exit handlers. Inline execution does not create
a job process and does not call this function.


## Transition identity and locks

The DEBUG line `Start` of a synchronous transition has this literal field order:

```text
tr_id Start ProcessName action_name instance_key root_id parent_id
```

Applications may use these fields to group activity by transition or record.
A background submission appends its queue information after these fields.
The INFO lines give `root=` and `parent=` for a nested transition. An application can group that activity without the DEBUG lines.

When another PostgreSQL transaction holds the record for longer than two
seconds, `django-logic.transition` logs a warning naming the record.
The caller receives `TransitionTemporarilyUnavailable` with reason
`locked` and can retry. Repeated warnings for the same record are a reason
to inspect the database transaction holding its row lock.

`lock=False` writes the DEBUG line `Lock skipped instance_key — lock=False` and releases no lock.
Background completion and failure logs describe saved job outcomes.
Callback errors are best effort and do not change those outcomes.
