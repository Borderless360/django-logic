# Testing Guide — how to test django-logic processes

> Two rules this whole guide follows:
>
> 1. **You test your process, not the worker.** Delivery, retries, recovery
>    after a stopped process and queue routing are the work of the library.
>    Its own suite, its PostgreSQL suite and real-worker tests check them.
>    Inline process tests need no worker. Non-atomic jobs still need PostgreSQL.
> 2. **You test what happens to the object, not the declaration.** Assert the
>    states of the object, the fields that the side effects changed, and what
>    the caller receives after a failure. A check that a declared function was
>    called is not enough. See
>    [Test the behavior, not the declaration](#test-the-behavior-not-the-declaration).

## Table of contents

1. [Test the behavior, not the declaration](#test-the-behavior-not-the-declaration)
2. [Setup](#setup)
3. [The scenario catalog](#the-scenario-catalog)
4. [ProcessScenario API reference](#processscenario-api-reference)
5. [Testing without ProcessScenario](#testing-without-processscenario)

---

## Test the behavior, not the declaration

Write a process test only if it can fail when the process does the wrong thing.

**A test that repeats the declaration cannot fail.** It asserts that a declared
transition is available, or that a listed side effect was called.
Or it patches an engine function and checks the call.
Such a test passes when the test and the code come from the same source.
A change that keeps the declaration and changes the behavior still passes.
A tool that writes the code and this kind of test together gives a test that finds nothing.

**A test of the behavior** drives a saved object through a transition and asserts what happened to it:

- the state before and after, also the in-progress state and the failed state;
- the fields that the side effects changed, and the order of the side effects;
- after a failure: the final state, the failure callbacks that ran, and the exception that reached the caller.

These assertions state an intent that the code does not contain.
They fail when the engine or a rewrite changes the behavior.


## Setup

Background transitions execute on pull workers by default
(`BACKGROUND_EXECUTION` defaults to `'pull'`). Tests opt into **inline execution**, where enqueue (validate + persist the `TransitionMessage` +
write `in_progress_state`) and execute (side-effects + target state) run
inline in the test process — the *real* code paths, not a re-implementation:

```python
# settings_test.py
from django_logic.conf import enable_sync

enable_sync()
DJANGO_LOGIC = {
    'BACKGROUND_EXECUTION': 'sync',
}
```

SQLite supports synchronous process tests and default atomic background jobs.
`BackgroundTransition(atomic=False)` requires PostgreSQL, including inline tests.
Inline tests start no worker process. Use PostgreSQL to verify concurrent behavior.

If a specific test file needs inline execution while the global setting is
`'pull'`, use the context manager instead:

```python
from django_logic.background import sync_execution

with sync_execution():
    order.process.fulfil()
```

**What you should test** — your states, transitions, conditions, permissions,
side-effect behaviour, failure handling, and retry outcomes.

**What you should NOT test** — that the worker loop claims rows, that the database
survives restarts, that maintenance runs on schedule, that a
crashed worker's row is claimed again. Those are library guarantees; inline execution does not exercise them.

---
## The scenario catalog

Every example uses `django_logic.testing.ProcessScenario`, a subclass of `TransactionTestCase`.
Each test has its own history. You can use `create_instance()` and the other helpers in your own `setUp()`.

```python
# processes.py
class OrderProcess(Process):
    transitions = [
        Transition(
            action_name='approve', sources=['draft'], target='approved',
            conditions=[has_stock], permissions=[is_staff],
            side_effects=[validate_order],
        ),
        BackgroundTransition(
            action_name='fulfil', sources=['approved'], target='fulfilled',
            in_progress_state='fulfilling', failed_state='fulfilment_failed',
            queue='critical',
            side_effects=[reserve_stock, call_courier],
            callbacks=[send_confirmation_email],
        ),
        BackgroundTransition(
            action_name='sync_inventory', sources=['fulfilled'],
            side_effects=[push_to_erp],
        ),
        Transition(action_name='cancel', sources=['draft', 'approved'],
                   target='cancelled'),
    ]

# tests.py
from django_logic.testing import ProcessScenario

class OrderScenario(ProcessScenario):
    process_class = OrderProcess
    model = Order
    state_field = 'status'      # default 'status'
```

### 1. Happy path through several transitions

The baseline scenario: drive the process end to end, assert each state.

```python
def test_order_lifecycle(self):
    order = self.create_instance(status='draft')
    self.transition(order, 'approve', user=self.staff)
    self.assert_state(order, 'approved')

    self.background_transition(order, 'fulfil')   # enqueue + execute inline
    self.assert_state(order, 'fulfilled')
    self.assert_side_effects_ran(['reserve_stock', 'call_courier'])
    self.assert_callbacks_ran(['send_confirmation_email'])
```

### 2. Synchronous failure → failed_state + failure hooks + re-raise

Inject a failure into one *named* side-effect — every other side-effect runs
for real, so the genuine failure path executes. A synchronous `SideEffects`
failure runs `fail_transition` (writes `failed_state`, runs the failure hooks)
and then **re-raises to the caller** — pin that with `expect_raises`.

```python
def test_validation_failure_voids_the_order(self):
    order = self.create_instance(status='draft')
    self.transition(order, 'approve',
                    fail_side_effect='validate_order',
                    fail_with=ValueError('bad address'),
                    expect_raises=ValueError)          # <- the caller sees it
    self.assert_state(order, 'draft')                  # or failed_state if declared
    # If approve declared failure hooks, assert they ran:
    # self.assert_failure_callbacks_ran(['notify_ops'])
```

A test that injects a failure must pass `expect_raises`. Otherwise the helper raises `ValueError` before the action runs.
A side effect passes its exception to the caller. An exception in a callback does not reach the caller.

`ProcessScenario` keeps the injected exception out of the transition log when the test expects it.
A background job still records the failure. Other exceptions still appear in the log, even if their type and message match.

### 3. Background failure → in-progress + recorded error

A failed background attempt leaves the instance in `in_progress_state`, the
error recorded on the durable row, and the row uncompleted (in production
a worker claims it again after the retry wait).

```python
def test_courier_failure_is_recorded(self):
    order = self.create_instance(status='approved')
    self.background_transition(
        order, 'fulfil',
        fail_side_effect='call_courier',
        fail_with=ConnectionError('Courier timeout'),
        expect_raises=ConnectionError)

    self.assert_state(order, 'fulfilling')        # left in progress
    self.assert_error_recorded(order, 'Courier timeout')
    self.assert_error_count(order, 1)
    self.assert_side_effects_not_ran(['call_courier'])
```

**Per-attempt rollback:** the failed attempt's *database* writes are
rolled back — `reserve_stock`'s rows do not survive attempt 1, and the retry
re-creates them exactly once. The idempotency you still owe is for *external*
calls (`call_courier` may genuinely fire twice across attempts).

```python
def test_failed_attempt_rolls_back_db_writes(self):
    order = self.create_instance(status='approved')
    self.background_transition(order, 'fulfil',
                               fail_side_effect='call_courier',
                               fail_with=ConnectionError('boom'),
                               expect_raises=ConnectionError)
    self.assertFalse(StockReservation.objects.filter(order=order).exists())
```

### 4. Terminal failure at TRANSITION_MESSAGE_MAX_ERRORS → failed_state

```python
@override_settings(DJANGO_LOGIC={'TRANSITION_MESSAGE_MAX_ERRORS': 2})
def test_persistent_failure_reaches_failed_state(self):
    order = self.create_instance(status='approved')
    self.background_transition(order, 'fulfil',
                               fail_side_effect='call_courier',
                               fail_with=ConnectionError('down'),
                          expect_raises=ConnectionError)
    self.retry_transition(order,                     # attempt 2 = terminal
                          fail_side_effect='call_courier',
                          fail_with=ConnectionError('down'),
                          expect_raises=ConnectionError)
    self.assert_state(order, 'fulfilment_failed')
    self.assert_error_count(order, 2)
```

The override replaces the whole `DJANGO_LOGIC` dictionary for this test.
`ProcessScenario` runs the job inline by itself, so the override needs no `BACKGROUND_EXECUTION` key.

### Waiting for a required result

A deferred job has not completed. Assert its saved wait and the business state:

```python
self.background_transition(order, 'fulfil')
self.assert_deferred(order, reason='Waiting for stock')
self.assert_state(order, 'fulfilling')
```

Complete the dependency, then advance the clock past the saved deadline (`patch` is from `unittest.mock`; `timedelta` is from `datetime`):

```python
job = self.assert_deferred(order, reason='Waiting for stock')
with patch('django.utils.timezone.now', return_value=job.eligible_at + timedelta(seconds=1)):
    self.retry_transition(order)
```

The helper refuses a retry while the job is still waiting, so an unexecuted attempt cannot pass as success.

### 5. Snapshot & replay — turn a production bug into a test

Capture a stuck instance in production (shell, admin action, Sentry hook):

```python
from django_logic.testing import snapshot
data = snapshot(order)    # The model fields and state only.
```

Reproduce and prove the fix:

```python
from django_logic.testing import open_transition_message


def test_reproduce_stuck_order_12345(self):
    order = self.from_snapshot('fixtures/bug_12345.json')
    open_transition_message(order, 'process', 'fulfil', field_name='status')
    self.assert_state(order, 'fulfilling')
    self.retry_transition(order)
    self.assert_state(order, 'fulfilled')
```

`from_snapshot` builds the record with the constructor of the model. It refuses a name that the model does not have.
The error gives each such name. When the model renames or removes a field, correct or remove the name in the snapshot.
A custom `__init__` or a `post_init` receiver gets the values as the snapshot gives them, such as text for a date.

A snapshot that you write by hand can give some of the fields. The other fields get their defaults.
The restore writes `state` to `status`, or to the name that `state_field` gives.
A snapshot of a model whose state field is not `status` must give `state_field`.
The restore cannot detect a state that goes to another field of the model.

The five scenarios above show the common cases. The library's own suite under `tests/` has the others.
It covers condition and permission checks, a retry that succeeds, the unfinished-job check and superseded jobs.
It also covers callbacks that start another action, nested processes, the caller boundary and failures across two processes.
Copy from there when you need one.

## ProcessScenario API reference

Class attributes: `process_class`, `model`, `state_field` (default
`'status'`). The accessor comes from `process_class.process_name`.

**Driving the process**

| Method | What it does |
|---|---|
| `create_instance(**fields)` | Create a model instance (state via the `state_field` kwarg). Override for factories. |
| `transition(obj, action, **kwargs)` | Run a synchronous transition through the normal entrypoint. |
| `background_transition(obj, action, **kwargs)` | Run a `BackgroundTransition` enqueue **and** execute inline. |
| `retry_transition(obj)` | Run the unfinished job when due; fails the test if the job is still deferred. |
| `snapshot(obj)` / `from_snapshot(data_or_path)` | Capture / rebuild the model fields. Create background jobs separately with `open_transition_message`. |

`transition`, `background_transition` and `retry_transition` all accept:

- `fail_side_effect='name'` with `fail_with=SomeError(...)` makes the named side effect raise.
  Every other function runs as usual. Another, unexpected exception fails the test.
- `expect_raises=` states what the caller receives.
  An exception type, or a tuple of types, asserts that this exception reached the caller.
  `False` asserts that no exception reached the caller.
  An injected failure needs this option. Without it, the call raises `ValueError` before the action runs.
  Without an injected failure, a call without the option asserts that no exception reached the caller.

  For `background_transition`, the caller boundary belongs to inline execution.
  The inline runner raises the exception of the side effect to the caller.
  A caller in pull mode returns when the job is saved, and it sees only a refusal at submission (`TransitionNotAllowed`).
  There, use `expect_raises` for the refusal.
  Check the result of the work with `assert_error_recorded`, `assert_error_count` and `assert_state`.

  A direct `order.process.fulfil()` call keeps the submission state on the caller's object.
  The worker writes the outcome on its own instance, including during inline execution.
  A scenario drive refreshes the object after it finishes, so `order.status` reflects the saved outcome.
  After a direct call, use `assert_state` or `refresh_from_db()` to read that outcome.

**Assertions**

*State & availability*

| Assertion | Checks |
|---|---|
| `assert_state(obj, expected)` | The persisted state field. |
| `assert_available(obj, actions, user=None)` / `assert_not_available(...)` | Actions offered / not offered by `get_available_actions` — test availability *behaviour*, not the definition. |

*Domain outcome (assert what the object became)*

| Assertion | Checks |
|---|---|
| `capture(obj, fields)` | Snapshot named fields as a baseline (DB-fresh; does not mutate `obj`). Returns a dict for the asserts below. |
| `assert_changed(obj, before, {field: (old, new)})` | Each field held `old` before and holds `new` now — fails if a hook ran but produced the wrong change. |
| `assert_unchanged(obj, before, fields)` | The named fields still hold their `before` values. |
| `assert_related_count(queryset, n)` | A queryset / related manager currently has `n` rows (for `delete_*` / generate-style hooks). |

*Wiring (a hook ran — pair with an outcome assertion above)*

| Assertion | Checks |
|---|---|
| `assert_side_effects_ran(names)` / `assert_side_effects_not_ran(names)` | Which side-effects executed in the last tracked drive (by function `__name__` — tracked, not mocked: the real code ran). In a test with real commits, tracking covers the whole process tree, including callback follow-ups. |
| `assert_callbacks_ran(names)` | Which callbacks executed. |
| `assert_failure_callbacks_ran(names)` | Which failure hooks executed (for failure-path scenarios). |

*Caller boundary & durable row*

| Assertion | Checks |
|---|---|
| `assert_raised(exc_type=None, match=None)` | The last drive propagated an exception to the caller (optionally of a type / containing a substring). |
| `assert_not_raised()` | No exception reached the caller in the last drive. |
| `assert_error_recorded(obj, contains)` | Substring of `last_error_message` on the latest `TransitionMessage`. |
| `assert_deferred(obj, reason=None, until=None)` | The latest job is unfinished with a future due time; optionally check its reason and deadline. |
| `assert_error_count(obj, expected)` | `errors_count` on the latest `TransitionMessage`. |
| `assert_transition_owner(obj, 'app.process.OrderProcess', transition_name=None)` | The dotted path of the process class that declared the recorded transition. |

On failure, every assertion raises with a numbered timeline of each step the
test took and the relevant `TransitionMessage` — built
for humans *and* AI agents to diagnose without re-running.

---

## Checking repeatable business functions

`assert_idempotent` calls a function twice and compares the selected fields and any additional observations after each call:

```python
from django_logic.testing import assert_idempotent

assert_idempotent(
    book_courier, order,
    fields=['tracking_number'],
    capture=lambda order: {'bookings': courier_mock.book.call_count},
)
```

Use the application's actual mock in `capture` to check external request counts; model fields alone cannot show a duplicate provider request.
Pass business arguments as keyword arguments.
The second call receives a new copy of the row, as a retry on a worker does. A marker that the first call left on the Python object cannot hide a repeat.
With `refresh_from_db=False`, both calls receive the same object. Use it for objects that are not saved models.
The helper checks repeated calls in this scenario. Separate interruption tests must cover failures between a provider accepting work and the application saving its result.

## Testing without ProcessScenario

A plain `TestCase` also works once inline execution is on. The scenario class is a convenience, not a requirement.
In a `TestCase`, the callbacks of a synchronous transition run only inside a capture.
See [callbacks in a Django `TestCase`](#callbacks-in-a-django-testcase). The examples below drive a background transition:

```python
from django_logic.background.models import TransitionMessage


class FulfilmentTests(TestCase):     # DJANGO_LOGIC['BACKGROUND_EXECUTION']='sync'
    def test_happy_path(self):
        order = Order.objects.create(status='approved')
        order.process.fulfil()
        order.refresh_from_db()
        self.assertEqual(order.status, 'fulfilled')

    def test_side_effect_failure_propagates(self):
        # In inline execution the side-effect exception re-raises to the caller
        # AFTER being recorded on the TransitionMessage.
        #
        # NB: patch what the side-effect CALLS, never the side-effect
        # itself — the Transition captured the function object at
        # class-definition time, so patching its module attribute does NOT
        # replace it and the injection would silently never fire.
        # ProcessScenario's fail_side_effect= avoids this footgun entirely.
        order = Order.objects.create(status='approved')
        with patch('myapp.services.courier_client.book', side_effect=CourierError):
            with self.assertRaises(CourierError):
                order.process.fulfil()
        transition_message = TransitionMessage.objects.get(instance_id=str(order.pk))
        self.assertEqual(transition_message.errors_count, 1)
```

Two lower-level helpers mirror production behaviour exactly:

```python
from django_logic.background import retry_pending
retry_pending()   # run every claimable row inline, as a worker pass would (inline execution)

from django_logic.background.runner import run_background_transition
run_background_transition(transition_message.pk)   # one worker attempt for a specific row
```

Use `TransactionTestCase` (or `ProcessScenario`, which extends it) when your
assertions depend on real transaction boundaries — e.g. proving a failed
attempt's writes rolled back. An `atomic=False` job runs inside `TestCase` too:
in the test runtime it joins the test's transaction.

### Callbacks in a Django `TestCase`

The callbacks of a synchronous transition run when the outer transaction commits. Its INFO end line waits for the same commit.
Django never commits the transaction that wraps a `TestCase` test, so the callbacks do not run in that test.
Capture them to check their result:

```python
from django.core import mail


class ApprovalTests(TestCase):
    # In this example, approve declares callbacks=[send_approval_email].
    def test_approval_sends_an_email(self):
        order = Order.objects.create(status='draft')
        with self.captureOnCommitCallbacks(execute=True):
            order.process.approve()
        self.assertEqual(len(mail.outbox), 1)
```

To read the INFO end line, put the capture inside the `assertLogs` block. The line then comes while the block reads.

The capture runs the callbacks when its block ends. It also runs the callbacks of a transition that a callback starts.
Give `using=` when the record is on another database than `default`.
With pytest-django, the `django_capture_on_commit_callbacks` fixture does the same.
The capture commits nothing, so it cannot show what another connection reads.

Use a test with real commits (`TransactionTestCase`, or `ProcessScenario` alone) in these cases:

- The code under test reads the result of a callback in the same call. An example is a view that answers with it.
- The test uses `assert_callbacks_ran` or `assert_failure_callbacks_ran`.
- The test checks the side effects of a transition that a callback starts.
- The test checks a commit, a rollback or what another connection reads.

A scenario class that also extends `TestCase` follows the `TestCase` rule.
Its tracking does not see a callback that a capture runs, or a transition that such a callback starts.
So `assert_side_effects_not_ran` passes for that transition, even when its side effects ran.

A test that expects a callback to leave a value as it was passes without the callback.
Capture the callbacks in such a test too, so that it still checks the callback.

A background transition is different in inline execution. Its job runs in the caller, and the callbacks of the job run with it.
They do not wait for a commit. Its `Queued` INFO line waits for a commit, as the end line of a synchronous transition does.

### An uncompleted row as a fixture

Tests that pin behaviour around the unfinished-job check need a live
`TransitionMessage`. Do not build the row by hand — one wrong field and the
unfinished-job check never sees it. The helper writes every field from the instance itself:

```python
from django_logic.testing import open_transition_message

row = open_transition_message(order, 'process', 'fulfil')
with self.assertRaises(TransitionTemporarilyUnavailable):
    order.process.cancel()          # the call reports unfinished work

# An attempt that started an hour ago, for the retry-window branches:
row = open_transition_message(order, 'process', 'fulfil', started_minutes_ago=60)
```

---


## Tests with real commits

Inline execution of `atomic=False` work requires autocommit, except in the test runtime.
There, a job called inside a transaction runs in that transaction and keeps its writes when a later step fails.
Tests of transactional submission must submit in pull mode, commit, then call `retry_pending()` to execute saved jobs inline.
Its return value counts calls without raised exceptions, including failed attempts in pull mode.
Check saved job and business results to establish success.
Use `TransactionTestCase` for those real commits.
Do not add an empty production job just to make transactional submission run inside a synchronous test.
