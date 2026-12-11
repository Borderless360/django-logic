"""A synchronous transition writes on the database of its record. A background transition needs the default database.

Mutation testing showed the routing fix was unguarded: pointing
``State.get_persisted_state`` — and every engine savepoint — back at ``default``
left the suite green, because the test settings had one database. The second
``other`` alias and the routed fixtures here make each of those mutants fail:

* ``get_persisted_state`` must read the instance's own alias;
* the synchronous ``fail_transition`` savepoint must open on that alias.

A background transition saves its job and the business change in one
transaction on ``default``. A startup check refuses a router that sends a
background-bound model to another database, but it only runs at check time.
A record that a caller loads with an explicit ``.using()`` passes that check,
so the submission refuses it before any write. The bindings and the router are
installed per test, after the startup checks.
"""
from tests import dl_settings, unbind_model_process
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models.signals import post_save
from django.test import TestCase, override_settings
from django.utils import timezone

from django_logic import Process, ProcessManager, Transition
from django_logic.background import BackgroundTransition
from django_logic.background.models import TransitionMessage
from django_logic.background.runner import finalize_stuck_attempt
from django_logic.state import State
from tests.models import Invoice


def _boom(instance, **kwargs):
    raise ValueError('boom')


def _sibling_then_boom(instance, **kwargs):
    Invoice.objects.using(instance._state.db).create(status='sibling')
    raise ValueError('boom')


class RoutedFailProcess(Process):
    process_name = 'routed_fail_proc'
    transitions = [
        Transition('go', sources=['draft'], target='done',
                   failed_state='failed', side_effects=[_boom]),
    ]


class RoutedBgProcess(Process):
    process_name = 'routed_bg_proc'
    transitions = [
        BackgroundTransition(
            'go', sources=['draft'], target='done',
            in_progress_state='running', failed_state='failed',
            side_effects=[_sibling_then_boom]),
    ]


class _InvoiceOnOtherRouter:
    def db_for_read(self, model, **hints):
        return 'other' if model.__name__ == 'Invoice' else None

    def db_for_write(self, model, **hints):
        return 'other' if model.__name__ == 'Invoice' else None


class GetPersistedStateAliasTests(TestCase):
    databases = {'default', 'other'}

    def test_reads_the_instance_alias_not_default(self):
        invoice = Invoice.objects.using('other').create(status='real')
        # The same pk on 'default' holds a different value, so an unrouted read
        # returns 'decoy'.
        Invoice.objects.using('default').create(pk=invoice.pk, status='decoy')
        self.assertEqual(invoice._state.db, 'other')
        self.assertEqual(
            State(invoice, 'status').get_persisted_state(), 'real')


class SyncFailedStateAliasTests(TestCase):
    databases = {'default', 'other'}

    def setUp(self):
        ProcessManager.bind_model_process(
            Invoice, RoutedFailProcess, state_field='status')
        self.addCleanup(
            unbind_model_process, Invoice, RoutedFailProcess)
        cache.clear()
        self.addCleanup(cache.clear)

    def test_failed_state_lands_on_the_instance_alias(self):
        invoice = Invoice.objects.using('other').create(status='draft')
        with self.assertRaises(ValueError):
            invoice.routed_fail_proc.go()
        self.assertEqual(
            Invoice.objects.using('other').get(pk=invoice.pk).status, 'failed')
        self.assertFalse(Invoice.objects.using('default').exists())

    def test_rejected_failed_state_write_rolls_back_on_the_instance_alias(self):
        invoice = Invoice.objects.using('other').create(status='draft')

        def veto_failed(sender, instance, **kwargs):
            if instance.status == 'failed':
                # A write inside set_state, then a failure. The
                # fail_transition savepoint must roll both back on 'other'; a
                # savepoint opened on 'default' guards nothing.
                Invoice.objects.using(instance._state.db).create(
                    status='audit')
                raise RuntimeError('db refuses failed')

        post_save.connect(veto_failed, sender=Invoice)
        self.addCleanup(post_save.disconnect, veto_failed, sender=Invoice)

        with self.assertRaises(ValueError):  # the original error, unchanged
            invoice.routed_fail_proc.go()
        self.assertEqual(
            Invoice.objects.using('other').get(pk=invoice.pk).status, 'draft')
        self.assertFalse(
            Invoice.objects.using('other').filter(status='audit').exists())


class BackgroundSubmissionDatabaseTests(TestCase):
    databases = {'default', 'other'}

    def setUp(self):
        ProcessManager.bind_model_process(
            Invoice, RoutedBgProcess, state_field='status')
        self.addCleanup(
            unbind_model_process, Invoice, RoutedBgProcess)
        # The same primary key holds a different record on each database.
        self.primary = Invoice.objects.using('default').create(pk=7, status='draft')
        self.secondary = Invoice.objects.using('other').create(pk=7, status='draft')

    def assert_nothing_changed(self, notify):
        self.assertEqual(Invoice.objects.using('default').get(pk=7).status, 'draft')
        self.assertEqual(Invoice.objects.using('other').get(pk=7).status, 'draft')
        self.assertFalse(TransitionMessage.objects.exists())
        notify.assert_not_called()

    @override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
    def test_a_record_of_another_database_is_refused_before_any_write(self):
        with patch('django_logic.background.pull.notify_workers') as notify:
            with self.captureOnCommitCallbacks(execute=True), self.captureOnCommitCallbacks(using='other', execute=True):
                with self.assertRaisesMessage(ImproperlyConfigured, 'needs its record on the default database'):
                    with transaction.atomic(using='other'):
                        self.secondary.routed_bg_proc.go()
        self.assert_nothing_changed(notify)

    @override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
    def test_a_record_whose_writes_go_to_another_database_is_refused(self):
        with patch('django_logic.background.pull.notify_workers') as notify, \
                override_settings(DATABASE_ROUTERS=[_InvoiceOnOtherRouter()]):
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(ImproperlyConfigured, 'needs its record on the default database'):
                    self.primary.routed_bg_proc.go()
        self.assert_nothing_changed(notify)

    @override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
    def test_a_record_of_the_default_database_is_accepted_and_the_other_record_does_not_change(self):
        with patch('django_logic.background.pull.notify_workers') as notify:
            with self.captureOnCommitCallbacks(execute=True):
                self.primary.routed_bg_proc.go()
        notify.assert_called_once_with('django_logic')
        job = TransitionMessage.objects.get()
        self.assertEqual((job.instance_id, job._state.db), ('7', 'default'))
        self.assertEqual(Invoice.objects.using('default').get(pk=7).status, 'running')
        self.assertEqual(Invoice.objects.using('other').get(pk=7).status, 'draft')


@override_settings(DATABASE_ROUTERS=[_InvoiceOnOtherRouter()])
class SavedJobDatabaseTests(TestCase):
    """A worker restores the record of a saved job from the default database only."""

    databases = {'default', 'other'}

    def setUp(self):
        ProcessManager.bind_model_process(
            Invoice, RoutedBgProcess, state_field='status')
        self.addCleanup(
            unbind_model_process, Invoice, RoutedBgProcess)

    @override_settings(DJANGO_LOGIC={
        'BACKGROUND_EXECUTION': 'sync',
        'TRANSITION_MESSAGE_MAX_ERRORS': 2,
    })
    def test_a_job_never_changes_a_record_of_another_database(self):
        invoice = Invoice.objects.using('other').create(status='running')
        transition_message = TransitionMessage.objects.create(
            app_label='tests',
            model_name='invoice',
            instance_id=str(invoice.pk),
            process_name='routed_bg_proc',
            field_name='status',
            owning_process_class=f'{__name__}.RoutedBgProcess',
            kwargs={'process_class': f'{__name__}.RoutedBgProcess'},
            transition_name='go',
            queue_name='django_logic',
            started_at=timezone.now() - timedelta(seconds=120),
            errors_count=2,
        )

        self.assertTrue(finalize_stuck_attempt(transition_message.pk))

        transition_message.refresh_from_db()
        self.assertTrue(transition_message.ended_in_failure)
        self.assertIn('[unrestorable]', transition_message.last_error_message)
        self.assertEqual(Invoice.objects.using('other').get(pk=invoice.pk).status, 'running')
        self.assertFalse(Invoice.objects.using('default').exists())
