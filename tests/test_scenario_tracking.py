"""Scenario instrumentation wraps a shared declaration once and always restores it."""
from django.test import SimpleTestCase

from django_logic import Process, Transition
from django_logic.testing.runner import all_transitions
from django_logic.testing.tracking import track


CALLS = []


def reserve(instance, **kwargs):
    CALLS.append(instance)


def notify(instance, **kwargs):
    pass


SHARED = Transition('reserve', sources=['draft'], target='reserved', side_effects=[reserve], callbacks=[notify])
OTHER = Transition('release', sources=['reserved'], target='draft', side_effects=[reserve])


class FirstChild(Process):
    transitions = [SHARED]


class SecondChild(Process):
    transitions = [SHARED, OTHER]


class Parent(Process):
    nested_processes = [FirstChild, SecondChild]


class SharedDeclarationTests(SimpleTestCase):
    def setUp(self):
        CALLS.clear()
        self.addCleanup(CALLS.clear)

    def assert_restored(self):
        self.assertEqual(SHARED.side_effects.commands, [reserve])
        self.assertEqual(SHARED.callbacks.commands, [notify])
        self.assertEqual(OTHER.side_effects.commands, [reserve])

    def test_a_shared_declaration_records_one_call_and_is_restored(self):
        self.assertEqual(all_transitions(Parent).count(SHARED), 2)

        with track(all_transitions(Parent)) as tracker:
            SHARED.side_effects.commands[0]('order')

        self.assertEqual(tracker.side_effects_ran, ['reserve'])
        self.assertEqual(CALLS, ['order'])
        self.assert_restored()

    def test_an_error_in_the_block_restores_the_declarations(self):
        with self.assertRaisesMessage(RuntimeError, 'the test step failed'):
            with track(all_transitions(Parent)):
                raise RuntimeError('the test step failed')

        self.assert_restored()

    def test_an_error_during_instrumentation_restores_the_earlier_declarations(self):
        broken = Transition('broken', sources=['draft'])
        broken.callbacks._commands = None  # a later declaration that cannot be instrumented

        with self.assertRaises(TypeError):
            with track([SHARED, OTHER, broken]):
                self.fail('The block must not run.')

        self.assert_restored()

    def test_a_second_scenario_is_not_affected(self):
        for order in ('first', 'second'):
            with track(all_transitions(Parent)) as tracker:
                SHARED.side_effects.commands[0](order)
            self.assertEqual(tracker.side_effects_ran, ['reserve'])
        self.assertEqual(CALLS, ['first', 'second'])
        self.assert_restored()
