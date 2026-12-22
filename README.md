![django-logic](https://user-images.githubusercontent.com/6745569/87846635-dabb1500-c903-11ea-9fae-f1960dd2f82d.png)

[![CI](https://github.com/Borderless360/django-logic/actions/workflows/ci.yml/badge.svg)](https://github.com/Borderless360/django-logic/actions/workflows/ci.yml)
[![Coverage Status](https://coveralls.io/repos/github/Borderless360/django-logic/badge.svg?branch=master)](https://coveralls.io/github/Borderless360/django-logic?branch=master)
[![License](https://img.shields.io/pypi/l/django-logic.svg)](https://github.com/Borderless360/django-logic/blob/master/LICENSE)

Django Logic gives a Django app a business logic layer. Put each operation a caller
can request, such as approving an order, behind a named transition. Its declaration
says when the operation is allowed, who can run it, and which functions do the work.
A single action is useful on its own. When several actions form a workflow, they use
the same building blocks.

This follows the use-case idea from *Clean Architecture*. Views, admin pages,
management commands and tasks call the same application code. A view extracts the
actor from the request. The rule for approving the order lives in the process.
The business functions can work directly with Django models and can be tested
without constructing an HTTP request.

```python
# A view acting for the signed-in user
order.process.approve(user=request.user)

# A management command acting for an identified operator
order.process.approve(user=operator)
```

| Place | Responsibility |
| --- | --- |
| `models.py` | Store the record and its state field. |
| `process.py` | Declare actions, source states, targets, permissions and conditions. |
| `conditions.py`, `permissions.py`, `actions.py` | Implement each rule as a function that takes the record. |
| Views, tasks, admin and commands | Call an action on an existing record. |

Create the record and validate form input before calling a transition.

1. Pass `user` when a person acts. A call with no user is a system call: it skips every permission.
2. An ordinary `save()` preserves a bound state field on an existing record. For a deliberate correction, name the field in `update_fields`.
3. A worker can repeat a background side effect. Use a saved receipt or an idempotency key for external requests.

## Requirements

- Python 3.11 or later.
- Django 5.2 or later. CI tests 5.2, 6.0 and 6.1.
- Linux for the `dl_worker` background worker. On macOS or Windows, run the worker
  in a Linux VM or container. Synchronous transitions and single-process SQLite
  developer tests do not require Linux.
- PostgreSQL for background transitions. The worker claims a row with
  `SELECT FOR UPDATE SKIP LOCKED`, and SQLite has no row locks.
  Use psycopg 3.2 or later, or Django’s supported psycopg2 driver.
  The `postgres` installation extra installs psycopg 3.
- PostgreSQL row locks protect concurrent changes. SQLite supports single-process development tests.

## Install

This guide describes **26.12.22**. See the [changelog](https://github.com/Borderless360/django-logic/blob/master/CHANGELOG.md) for its changes.

```bash
pip install "django-logic[postgres]"
```

Since 26.12.11, a version number gives the UTC date of the release: 26.12.11 is 11 December 2026.
A release can change the interface, so pin an exact version.
The [upgrade guide](https://github.com/Borderless360/django-logic/blob/master/docs/upgrading.md) gives the steps for each release.

Add one entry to `INSTALLED_APPS` and create the table:

```python
INSTALLED_APPS = [
    ...,
    'django_logic',
]
```

That one entry is the whole library: the `TransitionMessage` table and
its migrations, the `dl_worker` and `dl_transitions` commands, and every
system check.

Synchronous-only applications use the same installed app and migrations.

```bash
python manage.py migrate
```

Every `DJANGO_LOGIC` key has a default, so you need no other configuration to
start.

## Declare a process

A process lists the transitions of one state field. A transition names the
states it starts from, the state it ends in, and the functions it runs.

```python
# models.py
from django.db import models


class Order(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('fulfilling', 'Fulfilling'),
        ('fulfilled', 'Fulfilled'),
        ('fulfilment_failed', 'Fulfilment failed'),
        ('cancelled', 'Cancelled'),
    ]
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default='draft')
    delivery_address = models.TextField(blank=True)
    approved_at = models.DateTimeField(null=True)
    courier_reference = models.CharField(max_length=64, blank=True)
```

```python
# process.py
from django.utils import timezone
from django_logic import Process, Transition
from django_logic.background import BackgroundTransition


def has_delivery_address(instance, **kwargs):
    return bool(instance.delivery_address.strip())


def is_staff_member(instance, user, **kwargs):
    return user.is_staff


def record_approval_time(instance, **kwargs):
    instance.approved_at = timezone.now()
    instance.save(update_fields=['approved_at'])


def send_approval_email(instance, **kwargs):
    ...


def book_courier(instance, **kwargs):
    # Save a local reference so this example needs no courier account.
    instance.courier_reference = f'demo-{instance.pk}'
    instance.save(update_fields=['courier_reference'])


class OrderProcess(Process):
    process_name = 'process'
    transitions = [
        Transition(
            action_name='approve',
            sources=['draft'],
            target='approved',
            conditions=[has_delivery_address],
            permissions=[is_staff_member],
            side_effects=[record_approval_time],
            callbacks=[send_approval_email],
        ),
        Transition(
            action_name='cancel',
            sources=['draft', 'approved'],
            target='cancelled',
        ),
        BackgroundTransition(
            action_name='fulfil',
            sources=['approved'],
            target='fulfilled',
            in_progress_state='fulfilling',
            failed_state='fulfilment_failed',
            queue='django_logic.critical',
            timeout=600,
            side_effects=[book_courier],
        ),
    ]
```

Each declaration option has one purpose:

- `conditions` — functions that answer True or False. Every one must answer
  True, or the transition is not available.
- `permissions` — functions that answer whether this user may run the
  transition. They receive `user`. A call with no user is a system call: it
  skips every permission. So `order.process.approve()` does not call
  `is_staff_member`. Pass `user=` wherever a person acts.
  To refuse a call with no user, set `permissions_class = StrictPermissions`
  on the process. Import it from `django_logic.commands`. That process then
  refuses every call with no user, for every action. Its tests, commands and
  automation must pass `user=` too.
- `side_effects` — the work of the transition. It runs before the object
  reaches the target state. A failure stops the state change, and django-logic
  writes `failed_state` when you declare one.
- `callbacks` — functions that run after the object reaches the target state.
  They are best-effort: django-logic swallows ordinary exceptions they raise.
  A callback that fails keeps what it saved before the error. Only a database
  error discards its writes. A transition that a callback starts keeps its
  failed state when it fails.
  Put required work in `side_effects`.
- `failure_callbacks` — functions that run after a side-effect fails. They
  receive `exception=` and are best-effort. Use them for optional reporting.
  Required compensation belongs in a saved business job.

A synchronous action commits its side effects and target together. Its optional callbacks run after the outer transaction commits.
See [locks and transactions](https://github.com/Borderless360/django-logic/blob/master/docs/transactions.md) for callback timing, nested actions and external-request limits.

Declare a `Transition` with no `target` for work that needs conditions,
permissions and side-effects but writes no state on success. It follows
the same rules as every transition: it takes the state lock, it is
refused while a background transition is uncompleted, and it runs callbacks after success.

An explicit `target=''` saves an empty state. Use `target=None` to leave the state unchanged.
An empty target keeps the usual source checks and state locks, including for background transitions.

Add `lock=False` when the unit of work is not the bound row. A store
process that posts one parcel's tracking is the example: the row is the
store, the work is the parcel, and two parcels must not wait for each
other. A `lock=False` transition takes no state lock and is not refused
while a background transition is uncompleted. It keeps `conditions`,
`permissions`, `side_effects`, `callbacks` and `failure_callbacks`.
Only synchronous actions that leave the state unchanged can use `lock=False`.
To write a `target` or a `failed_state`, keep the default row lock.

```python
def post_tracking(instance, **kwargs):
    ...  # tell the store about the parcel in kwargs['parcel']


Transition(
    action_name='post_tracking',
    sources=['approved', 'fulfilled'],
    lock=False,
    side_effects=[post_tracking],
)
```

Nested processes can split one action name by who is asking. Give the
person's branch `permissions_class = StrictPermissions` and the automation
branch `permissions_class = NoUserPermissions`, both from
`django_logic.commands`. `NoUserPermissions` refuses a call with a user, so
no caller matches two branches.

## Bind the model to the process

Bind in your app's `AppConfig.ready()`. This is the one supported place.

```python
# apps.py
from django.apps import AppConfig
from django_logic import ProcessManager


class ShopConfig(AppConfig):
    name = 'shop'

    def ready(self):
        from .models import Order
        from .process import OrderProcess
        ProcessManager.bind_model_process(Order, OrderProcess, state_field='status')
```

Import the model and the process **inside** `ready()`. A process references its
model, and so do its condition, permission and side-effect functions. Binding
at module import time therefore builds the import cycle
`models.py → process.py → actions.py → models.py`. Django loads every app's
models before it runs any `ready()`, so binding here cannot build that cycle,
and your action modules import the model at the top level like normal code.

Add `'shop'` to `INSTALLED_APPS`. Use PostgreSQL for a worker or the [test settings below](#test-your-process) for SQLite.
With those settings, run `python manage.py makemigrations shop` and `python manage.py migrate` to create the order table.

One physical model and process name must identify one state field, including
bindings through proxy models. Give independent fields distinct process names.
Binding sibling proxies with the same process name to different fields is
unsupported. The library does not validate that combination.

For an inherited state field on a multi-table model, drive the process through
the parent model that owns the field. Mixing parent and child process access
is unsupported. Their background identities and pending-work probes do not
share one unfinished-job check. Use a separate concrete model for an independent workflow.

## Run a transition

```python
order = Order.objects.get(pk=pk)
order.process.approve(user=request.user)
```

Use business argument names that do not conflict with the engine's trace identifiers.
See the [saved arguments reference](https://github.com/Borderless360/django-logic/blob/master/docs/reference.md#saved-arguments)
for reserved names and the temporary `context` dictionary shared by hooks.

- The accessor is the process class's `process_name`. It is `process` by
  default.
- Pass `user=` in a request handler. A call with no user is a system call: it
  skips every permission.
- Never pass the request. A transition refuses `request=` at the call:
  side effects and callbacks accept `fn(instance, **kwargs)` and can run on a worker.
  Conditions receive `instance`; permissions receive `instance, user`. Neither receives business arguments. Resolve what a hook needs in the
  view and pass plain values.
- `order.process.get_available_actions(user=request.user)` lists what this user
  may run right now.
- A refused transition raises `TransitionNotAllowed` from
  `django_logic.exceptions`. Its subclass `TransitionTemporarilyUnavailable`
  means the instance is busy, so the caller may retry shortly. Catch the
  subclass first.

See [refused actions](https://github.com/Borderless360/django-logic/blob/master/docs/refusals.md) for reason codes, temporary refusals and messages for users.

## Test your process

`django_logic.testing` gives you `ProcessScenario`, a test base class that runs
a whole workflow inline, background transitions included. A test reads like the
business process.

For SQLite, add these lines to your test settings so Django accepts the background transition during startup.
Use these settings only for tests.

```python
# settings_test.py
from django_logic.conf import enable_sync

enable_sync()
DJANGO_LOGIC = {'BACKGROUND_EXECUTION': 'sync'}
```

```python
# tests.py
from django_logic.testing import ProcessScenario

from .models import Order
from .process import OrderProcess


class TestOrderFulfilment(ProcessScenario):
    process_class = OrderProcess
    model = Order
    state_field = 'status'

    def test_happy_path(self):
        order = self.create_instance(status='approved')
        self.background_transition(order, 'fulfil')
        self.assert_state(order, 'fulfilled')
        order.refresh_from_db()
        self.assertEqual(order.courier_reference, f'demo-{order.pk}')

    def test_courier_failure_is_recorded(self):
        order = self.create_instance(status='approved')
        self.background_transition(
            order, 'fulfil',
            fail_side_effect='book_courier',
            fail_with=ConnectionError('courier down'),
            expect_raises=ConnectionError,
        )
        self.assert_state(order, 'fulfilling')
        self.assert_error_recorded(order, 'courier down')
        self.assert_error_count(order, 1)
        order.refresh_from_db()
        self.assertEqual(order.courier_reference, '')
```

`fail_side_effect='book_courier'` names the function in the `side_effects` list of `fulfil`.
The test raises `fail_with` in place of that function, so the order has no courier reference.
The error of a side effect reaches the caller, also when a background transition runs inline.
So `expect_raises` names the exception type. `expect_raises=False` fits a failure that a callback contains.
The job keeps its other attempts, so the order stays in `fulfilling`.

`ProcessScenario` runs the job inline even when your PostgreSQL test settings use the default `pull` mode.
See [inline execution](https://github.com/Borderless360/django-logic/blob/master/docs/reference.md#inline-execution) for `sync_execution()`, which runs one block inline.
See the [testing guide](https://github.com/Borderless360/django-logic/blob/master/docs/TESTING_GUIDE.md) for database requirements, transaction behavior and the scenario catalog.

## Background transitions

`BackgroundTransition` runs its side-effects on a worker process, and retries
them. Declared with no `target`, it changes no state on success — same
durability, same rules. Import it from `django_logic.background`.

The `fulfil` action in `OrderProcess` above runs `book_courier` on the `django_logic.critical` queue.

```python
# views.py — returns as soon as django-logic saves the row.
order.process.fulfil(user=request.user)
```

The call writes `in_progress_state` and one `TransitionMessage` row in a single
transaction, then returns. By default, a worker runs the side-effects and
writes the target state in one transaction. A failed attempt rolls back
its own database writes and becomes claimable again after
`TRANSITION_MESSAGE_RETRY_MINUTES`, which is 2 minutes by default. After
`TRANSITION_MESSAGE_MAX_ERRORS` attempts, 5 by default, django-logic writes
`failed_state`, runs `failure_callbacks` and completes the row.

`in_progress_state` is available only on background transitions with a target.
Several transitions may share it; each saved job records its exact transition.
Use `transaction.atomic()` when related database changes must commit with a submitted job. The action checks its conditions and permissions against the locked record.

If another action changes the model's state while a job waits, that change wins.
The worker completes the job as `superseded` and skips its side effects.

- **Side-effects must be idempotent against external systems.** A retry runs
  them again from the start, so a payment or an email can happen twice.
- `atomic=False` preserves committed model writes when later work fails. Use it
  for provider receipts that must survive a report or state-write failure.
  See [provider receipts](https://github.com/Borderless360/django-logic/blob/master/docs/recipes/provider-receipts.md) for restrictions and
  retry safety.
- `queue=` is optional. A transition without it runs on
  `DJANGO_LOGIC['DEFAULT_QUEUE']`, which is `django_logic`. Name a queue per
  service level and give it its own worker.
- `timeout=` is optional. The worker kills an attempt that runs past it and
  records one error on the row.
- Raise `PermanentFailure` from `django_logic.background` when a retry cannot
  help. The worker then takes the failure path on the first attempt. For an
  exception type you do not own, list it in `no_retry_on=(CustomsRefusal,)`.
- Use `record_failure=fn` when a failed job must save a business reason or call
  an explicit failure action. Its database changes commit with the failed job,
  including recovery after a worker stops. See [required failure records](https://github.com/Borderless360/django-logic/blob/master/docs/background-jobs.md#required-failure-records).
- While a row is uncompleted, a second background transition on the same
  instance and process raises `AlreadyInProgress`, and a synchronous transition
  on it raises `TransitionTemporarilyUnavailable`. When no worker retries the
  job any longer, both raise plain `TransitionNotAllowed` with reason
  `background_stranded`. Keep required functions in
  the job that performs the work, or save business jobs with the result that requests them.
  Callbacks run after completion and are suitable only for optional work.

## Run the workers

One `dl_worker` process serves the queues that `--queues` names. The option is required.
A transition without `queue=` uses the queue `django_logic`:

```bash
python manage.py dl_worker --queues django_logic
```

A job waits until a worker serves its queue. The `fulfil` example above declares `queue='django_logic.critical'`.
Give each group of queues its own worker:

```bash
python manage.py dl_worker --queues django_logic.critical,django_logic.fast
python manage.py dl_worker --queues django_logic.slow --concurrency=4
```

The worker prints one start line on standard output.
It writes every other line to the logger `django-logic` or to its child `django-logic.transition`.
With the default logging of Django, only the warnings and errors of these loggers appear.
This `LOGGING` entry shows the INFO lines:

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

See [logging](https://github.com/Borderless360/django-logic/blob/master/docs/logger.md) for the lines that the loggers write.

If logging or telemetry buffers reports, configure
`DJANGO_LOGIC['JOB_PROCESS_FINISH']` with an application function's dotted path.
The function sends this job process's reports before exit, with a separate
two-second limit. See [buffered reporting](https://github.com/Borderless360/django-logic/blob/master/docs/logger.md#send-buffered-reports-before-a-job-process-exits)
for process-local state requirements and delivery limits.

`--concurrency=N` says how many attempts one worker runs at a time. The default
is 1. Each attempt runs in its own job process and holds a database connection.
See [running workers](https://github.com/Borderless360/django-logic/blob/master/docs/workers.md) for deployment size, queue diagnostics, retry commands and maintenance.

## More documentation

The guides are also inside the installed package, in the folder `django_logic/docs/`, and that copy matches the installed version.

- [API and settings reference](https://github.com/Borderless360/django-logic/blob/master/docs/reference.md) — declarations, imports and configuration.
- [Background jobs](https://github.com/Borderless360/django-logic/blob/master/docs/background-jobs.md) — accepted inputs, required work, fairness and deferral.
- [Locks and transactions](https://github.com/Borderless360/django-logic/blob/master/docs/transactions.md) — database changes, callbacks and external requests.
- [Refused actions](https://github.com/Borderless360/django-logic/blob/master/docs/refusals.md) — reason codes and messages for users.
- [Upgrading](https://github.com/Borderless360/django-logic/blob/master/docs/upgrading.md) — migration requirements for each release.

- [Testing guide](https://github.com/Borderless360/django-logic/blob/master/docs/TESTING_GUIDE.md) — how to test a process, and
  the assertions `ProcessScenario` gives you.
- [Running workers](https://github.com/Borderless360/django-logic/blob/master/docs/workers.md) — how the workers
  claim and run rows, how to size a deployment, and how to run behind
  pgbouncer.
- [Waiting for work on related records](https://github.com/Borderless360/django-logic/blob/master/docs/recipes/related-records.md) — how an order waits for several fulfilments and records their results.
- [Long jobs](https://github.com/Borderless360/django-logic/blob/master/docs/recipes/long-jobs.md) — how to split work
  that runs for a long time.
- [Interactive and automatic requests](https://github.com/Borderless360/django-logic/blob/master/docs/recipes/interactive-and-automatic.md) — shared business functions with separate worker queues.
- [Logging](https://github.com/Borderless360/django-logic/blob/master/docs/logger.md) — the loggers and the events they write.
- [Changelog](https://github.com/Borderless360/django-logic/blob/master/CHANGELOG.md) — what each release changed.

## Contributing

Open pull requests against `staging`. Open an issue first for a major change.
See the [contribution guide](https://github.com/Borderless360/django-logic/blob/master/CONTRIBUTING.md).
[Report security issues privately](https://github.com/Borderless360/django-logic/security/advisories/new).

```bash
pip install -e '.[dev]'
python tests/manage.py test          # SQLite suite
python tests/manage.py test tests.test_transition
```

The default suite runs the tests that SQLite supports.
To run every test, start PostgreSQL, then use
`DJANGO_SETTINGS_MODULE=tests.settings_stability python tests/manage.py test` on Linux.
Set `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` for your test service.
The full suite also checks the SQLite rejection using its second database.
A skipped test or an empty selection fails the run.

Test changed behavior and update the affected documentation.

Report a bug in the
[issue tracker](https://github.com/Borderless360/django-logic/issues).

## License

[MIT](https://choosealicense.com/licenses/mit/)
