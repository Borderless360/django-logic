"""One INFO line reports a transition that ends. The steps are DEBUG lines.

The lines carry no argument value and no user name.
"""
import logging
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
        with self.assertLogs('django-logic', level='DEBUG') as logs:
            tr_id = self.invoice.log_lines.approve()

        self.assertEqual(self.levels(logs), {'INFO': 1, 'DEBUG': 10})
        line, = self.info_lines(logs)
        self.assertRegex(line, rf"^{tr_id} Complete approve {self.key} from 'draft' to 'approved' in \d+ ms$")

    def test_a_transition_without_a_target_reports_the_unchanged_state(self):
        with self.assertLogs('django-logic', level='INFO') as logs:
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
        with self.assertLogs('django-logic', level='DEBUG') as logs:
            with self.assertRaises(ValueError):
                self.invoice.log_lines.refuse()

        self.assertEqual(self.levels(logs)['ERROR'], 1)
        self.assertEqual(self.info_lines(logs), [])

    def test_a_rolled_back_transition_writes_no_completion(self):
        with self.assertLogs('django-logic', level='DEBUG') as logs:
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
        with self.assertLogs('django-logic', level='DEBUG') as logs:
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
        with self.assertLogs('django-logic', level='ERROR') as logs:
            self.invoice.log_lines.notify(delivery_note='leave the parcel with a neighbour')

        record, = logs.records
        self.assertIn('delivery_note', record.argument_names)
        self.assertFalse(hasattr(record, 'kwargs'))
        self.assertNotIn('neighbour', str(vars(record)))
