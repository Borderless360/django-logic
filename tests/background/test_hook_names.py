"""A side effect whose ``repr`` raises still runs on a worker."""
from django.test import TestCase, TransactionTestCase

from django_logic import Process
from django_logic.background import BackgroundTransition
from django_logic.background.models import TransitionMessage
from tests.background.models import Widget
from tests.stability.base import requires_postgres


class Hook:
    """A callable object. Its ``repr`` raises, as a lazy proxy object can."""

    def __init__(self, name=None):
        self.calls = []
        if name:
            self.__name__ = name

    def __call__(self, instance, **kwargs):
        self.calls.append(instance.pk)

    def __repr__(self):
        raise RuntimeError('This object has no text form.')


NAMED = Hook('reserve_stock')
UNNAMED = Hook()


class HookNameProcess(Process):
    process_name = 'hook_names'
    transitions = [
        BackgroundTransition('run', sources=['draft'], target='done', side_effects=[NAMED, UNNAMED]),
    ]


class NonAtomicHookNameProcess(Process):
    process_name = 'non_atomic_hook_names'
    transitions = [
        BackgroundTransition('run', sources=['draft'], target='done', side_effects=[NAMED, UNNAMED], atomic=False),
    ]


class HookNameCase:
    process = None

    def setUp(self):
        super().setUp()
        for hook in (NAMED, UNNAMED):
            hook.calls.clear()
            self.addCleanup(hook.calls.clear)
        self.widget = Widget.objects.create()

    def test_each_side_effect_runs_once_and_the_job_completes(self):
        with self.assertLogs('django-logic.transition', level='DEBUG') as logs:
            self.process(field_name='status', instance=self.widget).run()

        self.assertEqual((NAMED.calls, UNNAMED.calls), ([self.widget.pk], [self.widget.pk]))
        job = TransitionMessage.objects.get()
        self.assertEqual(job.completion_kind, 'succeeded')
        self.widget.refresh_from_db()
        self.assertEqual(self.widget.status, 'done')
        lines = '\n'.join(logs.output)
        self.assertIn('SideEffect reserve_stock', lines)
        self.assertIn('SideEffect Hook', lines)


class AtomicHookNameTests(HookNameCase, TestCase):
    process = HookNameProcess


@requires_postgres
class NonAtomicHookNameTests(HookNameCase, TransactionTestCase):
    process = NonAtomicHookNameProcess
