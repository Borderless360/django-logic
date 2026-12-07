from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings

from django_logic import Process, Transition
from django_logic.background import BackgroundTransition
from django_logic.background.models import TransitionMessage
from django_logic.exceptions import TransitionNotAllowed
from tests import dl_settings
from tests.models import Invoice


class RecordAcceptedAction:
    def change_state(self, state, *, record_action, **kwargs):
        result = super().change_state(state, **kwargs)
        record_action(self.action_name)
        return result


class ReviewedTransition(RecordAcceptedAction, Transition):
    pass


class ReviewedBackgroundTransition(RecordAcceptedAction, BackgroundTransition):
    pass


class InvoiceReview(Process):
    transitions = [
        ReviewedTransition('review', sources=['draft'], target='reviewed'),
        ReviewedBackgroundTransition('send', sources=['reviewed'], target='sent'),
    ]


class RecordCommittedAction:
    def change_state(self, state, *, record_after_commit, **kwargs):
        result = super().change_state(state, **kwargs)
        transaction.on_commit(
            lambda: record_after_commit(self.action_name),
            using=state.instance._state.db,
        )
        return result


class CommittedTransition(RecordCommittedAction, Transition):
    pass


class CommittedBackgroundTransition(RecordCommittedAction, BackgroundTransition):
    pass


class InvoiceCommittedReview(Process):
    transitions = [
        CommittedTransition('review', sources=['draft'], target='reviewed'),
        CommittedBackgroundTransition('send', sources=['reviewed'], target='sent'),
    ]


@override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
class TransitionSubclassTests(TestCase):
    def test_subclass_can_record_an_accepted_action_and_keep_its_own_argument(self):
        invoice = Invoice.objects.create(status='draft')
        process = InvoiceReview(instance=invoice, field_name='status')
        actions = []

        with self.assertRaises(TransitionNotAllowed):
            process.send(record_action=actions.append)
        self.assertEqual(actions, [])

        self.assertIsNotNone(process.review(record_action=actions.append))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'reviewed')
        self.assertIsNotNone(process.send(record_action=actions.append))
        self.assertEqual(actions, ['review', 'send'])
        job = TransitionMessage.objects.get(instance_id=invoice.pk, transition_name='send')
        self.assertNotIn('record_action', job.kwargs)


@override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
class TransitionSubclassCommitTests(TransactionTestCase):
    databases = {'default', 'other'}

    def test_subclass_records_once_after_the_outer_transaction_commits(self):
        for action, source in [('review', 'draft'), ('send', 'reviewed')]:
            with self.subTest(action=action):
                invoice = Invoice.objects.create(status=source)
                process = InvoiceCommittedReview(instance=invoice, field_name='status')
                actions = []

                with transaction.atomic():
                    result = getattr(process, action)(record_after_commit=actions.append)
                    self.assertIsNotNone(result)
                    self.assertEqual(actions, [])

                self.assertEqual(actions, [action])
                invoice.refresh_from_db()
                self.assertEqual(invoice.status, 'reviewed')
                if action == 'send':
                    job = TransitionMessage.objects.get(instance_id=invoice.pk, transition_name=action)
                    self.assertNotIn('record_after_commit', job.kwargs)
                    self.assertFalse(job.is_completed)

    def test_subclass_does_not_record_an_action_when_the_outer_transaction_rolls_back(self):
        for action, source in [('review', 'draft'), ('send', 'reviewed')]:
            with self.subTest(action=action):
                invoice = Invoice.objects.create(status=source)
                process = InvoiceCommittedReview(instance=invoice, field_name='status')
                actions = []

                with self.assertRaisesMessage(RuntimeError, 'Cancel the request'):
                    with transaction.atomic():
                        getattr(process, action)(record_after_commit=actions.append)
                        self.assertEqual(actions, [])
                        raise RuntimeError('Cancel the request')

                self.assertEqual(actions, [])
                invoice.refresh_from_db()
                self.assertEqual(invoice.status, source)
                self.assertFalse(TransitionMessage.objects.filter(instance_id=invoice.pk).exists())

    def test_subclass_waits_for_the_records_database_to_commit(self):
        invoice = Invoice.objects.using('other').create(status='draft')
        process = InvoiceCommittedReview(instance=invoice, field_name='status')
        actions = []

        with transaction.atomic(using='other'):
            process.review(record_after_commit=actions.append)
            self.assertEqual(actions, [])
            with transaction.atomic(using='default'):
                pass
            self.assertEqual(actions, [])

        self.assertEqual(actions, ['review'])
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'reviewed')
