"""Concurrent requests must change an order and run its side effects only once."""
import threading
from unittest.mock import patch

from django.db import OperationalError
from django.test import tag

from django_logic.exceptions import RefusalReason, TransitionTemporarilyUnavailable
from django_logic.state import State

from tests.stability.base import (
    StabilityTestCase, run_concurrent, requires_postgres,
)
from tests.stability.models import (
    Order, OrderProcess,
)


@tag('stability')
class TestConcurrentTransitionRequests(StabilityTestCase):
    def assert_one_request_succeeds(self, count):
        order = Order.objects.create(status='approved')
        ready = threading.Barrier(count, timeout=10)
        finished = threading.Barrier(count, timeout=10)

        def hold_order(instance, **kwargs):
            # Keep the row locked until every other request gets its answer.
            finished.wait()

        def attempt():
            fresh = Order.objects.get(pk=order.pk)
            process = OrderProcess(field_name='status', instance=fresh)
            ready.wait()
            try:
                process.fulfill()
            except TransitionTemporarilyUnavailable as error:
                finished.wait()
                return error.reason
            return 'fulfilled'

        fulfill = next(action for action in OrderProcess.transitions if action.action_name == 'fulfill')
        commands = [hold_order, *fulfill.side_effects.commands]
        with patch.object(fulfill.side_effects, '_commands', commands):
            outcomes = run_concurrent(attempt, n_threads=count)

        for _, error in outcomes:
            if isinstance(error, OperationalError):
                cause = error.__cause__
                code = getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None)
                error.add_note(f'PostgreSQL SQLSTATE {code}')
                raise error
        self.assertEqual([error for _, error in outcomes if error], [])
        self.assertCountEqual([result for result, _ in outcomes], ['fulfilled'] + [RefusalReason.LOCKED] * (count - 1))
        order.refresh_from_db()
        self.assertEqual(order.status, 'fulfilled')
        self.assertEqual(order.side_effect_log, 'se1,se2,se3,')

    @requires_postgres
    def test_two_threads_same_transition_at_most_one_wins(self):
        self.assert_one_request_succeeds(2)

    @requires_postgres
    @patch('django_logic.state.ROW_LOCK_WAIT_SECONDS', 0)
    def test_ten_threads_same_transition_at_most_one_wins(self):
        # Test simultaneous refusals here. The two-request test uses the normal wait.
        self.assert_one_request_succeeds(10)


@tag('stability')
class TestRapidSuccessiveTransitions(StabilityTestCase):
    """
    2.6 -- Complete transition A, then immediately trigger transition B.

    No lock leaks, no stale cache, both complete correctly.
    """

    def test_sequential_transitions_no_lock_leak(self):
        order = Order.objects.create(status='draft')
        state = State(order, 'status', process_name='process')

        process = OrderProcess(field_name='status', instance=order)
        process.approve()

        order.refresh_from_db()
        self.assertEqual(order.status, 'approved')

        process2 = OrderProcess(field_name='status', instance=order)
        process2.fulfill()

        order.refresh_from_db()
        self.assertEqual(order.status, 'fulfilled')

    def test_three_rapid_transitions(self):
        order = Order.objects.create(status='draft')
        state = State(order, 'status', process_name='process')

        process = OrderProcess(field_name='status', instance=order)
        process.approve()
        order.refresh_from_db()
        self.assertEqual(order.status, 'approved')

        process = OrderProcess(field_name='status', instance=order)
        process.fulfill()
        order.refresh_from_db()
        self.assertEqual(order.status, 'fulfilled')

        process = OrderProcess(field_name='status', instance=order)
        process.complete()
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')
