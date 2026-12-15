"""One INFO line reports a transition that ends. The steps are DEBUG lines.

The lines carry no argument value and no user name.
"""
import logging
import re
from collections import Counter

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase

from django_logic import Process, ProcessManager, Transition
from django_logic.background import BackgroundTransition
from django_logic.background.models import TransitionMessage
from django_logic.exceptions import TransitionNotAllowed
from tests import unbind_model_process
from tests.models import Invoice


def reserve_stock(instance, **kwargs):
    pass


def book_courier(instance, **kwargs):
    pass


def send_receipt(instance, **kwargs):
    pass


def reject(instance, **kwargs):
    raise ValueError('the provider refused the request')


def next_invoice(instance):
    return Invoice.objects.filter(pk__gt=instance.pk).order_by('pk').first()


def relay_to_next(instance, **kwargs):
    following = next_invoice(instance)
    if following is not None:
        following.log_lines.relay()


def ship_next(instance, **kwargs):
    next_invoice(instance).log_lines.ship()


def refuse_next(instance, **kwargs):
    next_invoice(instance).log_lines.refuse()


def broken_receipt(instance, **kwargs):
    raise ValueError('the receipt service is not available')


class LogLineProcess(Process):
    process_name = 'log_lines'
    transitions = [
        Transition('approve', sources=['draft'], target='approved',
                   side_effects=[reserve_stock, book_courier], callbacks=[send_receipt]),
        Transition('check', sources=['draft'], side_effects=[reserve_stock]),
        Transition('refuse', sources=['draft'], target='approved', side_effects=[reject]),
        Transition('notify', sources=['draft'], target='approved', callbacks=[broken_receipt]),
        Transition('relay', sources=['draft'], target='approved', side_effects=[relay_to_next]),
        Transition('relay_shipment', sources=['draft'], target='approved', side_effects=[ship_next]),
        Transition('relay_refusal', sources=['draft'], target='approved', side_effects=[refuse_next]),
        BackgroundTransition('ship', sources=['approved'], target='shipped', in_progress_state='shipping',
                             side_effects=[reserve_stock, book_courier], callbacks=[send_receipt]),
    ]


class TransitionLogLineTests(TestCase):
    def setUp(self):
        ProcessManager.bind_model_process(Invoice, LogLineProcess, state_field='status')
        self.addCleanup(unbind_model_process, Invoice, LogLineProcess)
        self.invoice = Invoice.objects.create(status='draft')
        self.key = f'tests_invoice-status-{self.invoice.pk}'

    def levels(self, logs):
        return Counter(record.levelname for record in logs.records)

    def info_lines(self, logs):
        return [record.getMessage() for record in logs.records if record.levelno == logging.INFO]

    def test_a_synchronous_transition_writes_one_info_line(self):
        with self.assertLogs('django-logic', level='DEBUG') as logs, self.captureOnCommitCallbacks(execute=True):
            tr_id = self.invoice.log_lines.approve()

        self.assertEqual(self.levels(logs), {'INFO': 1, 'DEBUG': 10})
        line, = self.info_lines(logs)
        self.assertRegex(line, rf"^{tr_id} Complete approve {self.key} from 'draft' to 'approved' in \d+ ms$")

    def test_a_transition_without_a_target_reports_the_unchanged_state(self):
        with self.assertLogs('django-logic', level='INFO') as logs, self.captureOnCommitCallbacks(execute=True):
            tr_id = self.invoice.log_lines.check()

        line, = self.info_lines(logs)
        self.assertRegex(line, rf"^{tr_id} Complete check {self.key} from 'draft' to 'draft' in \d+ ms$")

    def test_a_background_transition_writes_one_line_for_the_submission_and_one_for_the_job(self):
        Invoice.objects.filter(pk=self.invoice.pk).update(status='approved')
        self.invoice.refresh_from_db()
        with self.assertLogs('django-logic', level='DEBUG') as logs:
            with self.captureOnCommitCallbacks(execute=True):
                tr_id = self.invoice.log_lines.ship()

        job = TransitionMessage.objects.get()
        self.assertEqual(self.levels(logs), {'INFO': 2, 'DEBUG': 11})
        queued, completed = self.info_lines(logs)
        self.assertRegex(queued, (
            rf"^{tr_id} Queued ship {self.key} from 'approved' to 'shipping' in \d+ ms "
            rf"as TransitionMessage#{job.pk} on queue 'django_logic'$"
        ))
        self.assertRegex(completed, (
            rf"^{tr_id} Complete ship {self.key} from 'shipping' to 'shipped' in \d+ ms "
            rf"as TransitionMessage#{job.pk}$"
        ))

    def test_a_failed_transition_keeps_its_error_line_and_writes_no_completion(self):
        with self.assertLogs('django-logic', level='DEBUG') as logs, self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(ValueError):
                self.invoice.log_lines.refuse()

        self.assertEqual(self.levels(logs)['ERROR'], 1)
        self.assertEqual(self.info_lines(logs), [])

    def test_a_rolled_back_transition_writes_no_completion(self):
        with self.assertLogs('django-logic', level='DEBUG') as logs, self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.invoice.log_lines.approve()
                transaction.set_rollback(True)

        self.assertEqual(self.info_lines(logs), [])
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'draft')

    def test_a_refused_call_names_the_user_by_primary_key(self):
        user = get_user_model().objects.create(username='casey@example.com')
        with self.assertLogs('django-logic', level='DEBUG') as logs:
            with self.assertRaises(TransitionNotAllowed) as refused:
                self.invoice.log_lines.ship(user=user)

        record, = logs.records
        self.assertEqual(record.levelno, logging.DEBUG)
        for text in (record.getMessage(), str(refused.exception)):
            self.assertIn(f'user {user.pk}', text)
            self.assertNotIn('casey@example.com', text)

    def test_log_records_carry_argument_names_without_values(self):
        user = get_user_model().objects.create(username='casey@example.com')
        with self.assertLogs('django-logic', level='DEBUG') as logs, self.captureOnCommitCallbacks(execute=True):
            self.invoice.log_lines.approve(user=user, delivery_note='leave the parcel with a neighbour')

        start, = [record for record in logs.records if ' Start ' in record.getMessage()]
        self.assertEqual(start.argument_names, [
            'delivery_note', 'owning_process_class', 'parent_id', 'process_class', 'root_id', 'tr_id', 'user',
        ])
        for record in logs.records:
            self.assertFalse(hasattr(record, 'kwargs'))
            self.assertFalse(hasattr(record, 'state_hash'))
            self.assertNotIn('neighbour', str(vars(record)))
            self.assertNotIn('casey@example.com', str(vars(record)))

    def test_a_failed_callback_line_carries_argument_names_without_values(self):
        with self.assertLogs('django-logic', level='ERROR') as logs, self.captureOnCommitCallbacks(execute=True):
            self.invoice.log_lines.notify(delivery_note='leave the parcel with a neighbour')

        record, = logs.records
        self.assertIn('delivery_note', record.argument_names)
        self.assertFalse(hasattr(record, 'kwargs'))
        self.assertNotIn('neighbour', str(vars(record)))


class NestedTransitionLogLineTests(TestCase):
    """The line of a transition that another transition called names the root and the parent."""

    def setUp(self):
        ProcessManager.bind_model_process(Invoice, LogLineProcess, state_field='status')
        self.addCleanup(unbind_model_process, Invoice, LogLineProcess)
        self.first = Invoice.objects.create(status='draft')

    def key(self, invoice):
        return f'tests_invoice-status-{invoice.pk}'

    def line_of(self, logs, invoice, event):
        """Return the one line of this event that names the invoice."""
        names_the_invoice = re.compile(rf'[ =]{re.escape(self.key(invoice))}[ :]')
        line, = [
            message for message in (record.getMessage() for record in logs.records)
            if f' {event} ' in message and names_the_invoice.search(message)
        ]
        return line

    def test_a_transition_that_no_other_transition_called_names_no_root(self):
        with self.assertLogs('django-logic', level='INFO') as logs, self.captureOnCommitCallbacks(execute=True):
            self.first.log_lines.relay()

        self.assertRegex(self.line_of(logs, self.first, 'Complete'), r" from 'draft' to 'approved' in \d+ ms$")

    def test_each_nested_transition_names_the_root_and_its_own_parent(self):
        second = Invoice.objects.create(status='draft')
        third = Invoice.objects.create(status='draft')
        with self.assertLogs('django-logic', level='INFO') as logs, self.captureOnCommitCallbacks(execute=True):
            root_id = self.first.log_lines.relay()

        second_line = self.line_of(logs, second, 'Complete')
        second_id = second_line.split(' ')[0]
        self.assertRegex(self.line_of(logs, self.first, 'Complete'), r" in \d+ ms$")
        self.assertRegex(second_line, rf" in \d+ ms root={root_id} parent={root_id}$")
        self.assertRegex(self.line_of(logs, third, 'Complete'), rf" in \d+ ms root={root_id} parent={second_id}$")
        self.assertNotEqual(str(root_id), second_id)

    def test_a_nested_background_transition_names_them_when_it_saves_the_job_and_when_the_job_completes(self):
        second = Invoice.objects.create(status='approved')
        with self.assertLogs('django-logic', level='INFO') as logs, self.captureOnCommitCallbacks(execute=True):
            root_id = self.first.log_lines.relay_shipment()

        job = TransitionMessage.objects.get()
        self.assertRegex(self.line_of(logs, second, 'Queued'), (
            rf" as TransitionMessage#{job.pk} on queue 'django_logic' root={root_id} parent={root_id}$"
        ))
        self.assertRegex(self.line_of(logs, second, 'Complete'), (
            rf" as TransitionMessage#{job.pk} root={root_id} parent={root_id}$"
        ))

    def test_the_failure_line_of_a_nested_transition_names_them(self):
        second = Invoice.objects.create(status='draft')
        with self.assertLogs('django-logic', level='ERROR') as logs:
            with self.assertRaises(ValueError):
                self.first.log_lines.relay_refusal()

        outer = self.line_of(logs, self.first, 'SideEffect')
        root_id = outer.split(' ')[0]
        self.assertIn(f'failed action=relay_refusal instance={self.key(self.first)}: ValueError', outer)
        self.assertIn(
            f'failed action=refuse instance={self.key(second)} root={root_id} parent={root_id}: ValueError',
            self.line_of(logs, second, 'SideEffect'),
        )
