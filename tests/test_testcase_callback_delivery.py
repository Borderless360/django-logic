"""A Django ``TestCase`` runs the callbacks of a synchronous transition only inside a capture.

Django never commits the transaction that wraps a ``TestCase`` test. A callback
waits for a commit, so the test captures the registered functions and runs them.
"""
from django.test import TestCase

from django_logic import Process, ProcessManager, Transition
from tests import unbind_model_process
from tests.models import Invoice

CALLS = []


def mark_received(instance, **kwargs):
    CALLS.append('mark_received')
    Invoice.objects.filter(pk=instance.pk).update(customer_received=True)


def refuse(instance, **kwargs):
    raise ValueError('the provider refused the request')


def mark_unavailable(instance, exception, **kwargs):
    CALLS.append('mark_unavailable')
    Invoice.objects.filter(pk=instance.pk).update(is_available=False)


class DeliveryProcess(Process):
    process_name = 'delivery'
    transitions = [
        Transition('approve', sources=['draft'], target='approved', callbacks=[mark_received]),
        Transition(
            'send', sources=['draft'], target='sent', side_effects=[refuse],
            failed_state='failed', failure_callbacks=[mark_unavailable],
        ),
    ]


class TestCaseCallbackDeliveryTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ProcessManager.bind_model_process(Invoice, DeliveryProcess, state_field='status')
        cls.addClassCleanup(unbind_model_process, Invoice, DeliveryProcess)

    def setUp(self):
        CALLS.clear()
        self.invoice = Invoice.objects.create(status='draft')

    def stored(self):
        return Invoice.objects.get(pk=self.invoice.pk)

    def test_a_callback_does_not_run_without_a_commit(self):
        self.invoice.delivery.approve()

        self.assertEqual(self.stored().status, 'approved')
        self.assertEqual(CALLS, [])
        self.assertFalse(self.stored().customer_received)

    def test_a_captured_callback_runs_one_time_when_the_capture_ends(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.invoice.delivery.approve()
            self.assertEqual(CALLS, [])

        self.assertEqual(CALLS, ['mark_received'])
        self.assertTrue(self.stored().customer_received)

    def test_a_failure_callback_waits_for_the_capture_too(self):
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaisesRegex(ValueError, 'the provider refused the request'):
                self.invoice.delivery.send()
            self.assertEqual(self.stored().status, 'failed')
            self.assertEqual(CALLS, [])

        self.assertEqual(CALLS, ['mark_unavailable'])
        self.assertFalse(self.stored().is_available)

    def test_the_end_line_waits_for_the_capture_too(self):
        with self.captureOnCommitCallbacks(execute=False) as registered:
            with self.assertNoLogs('django-logic', level='INFO'):
                tr_id = self.invoice.delivery.approve()

        with self.assertLogs('django-logic', level='INFO') as logs:
            for function in registered:
                function()
        line, = logs.output
        self.assertRegex(line, rf"{tr_id} Complete approve .* from 'draft' to 'approved' in \d+ ms$")
