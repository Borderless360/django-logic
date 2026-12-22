"""Assertions in ``django_logic.testing`` that used to pass while checking
nothing.

Each test here fails if its guard is removed:

* a bare string where a list of names belongs must raise, not iterate the
  string one character at a time.
* ``from_snapshot`` must reject a snapshot of another model and a name that
  the model does not have, and must save no row when it refuses.
* the wrong entrypoint, and an injection that never fired, must fail at once
  rather than later for some other reason.
* ``process_name`` derives from ``process_class`` when a scenario declares no
  name of its own.
"""
import datetime

from django.db.models.signals import post_init
from django.test import override_settings
from django.utils import timezone

from django_logic.background import Defer
from django_logic.background.models import TransitionMessage
from django_logic.testing import ProcessScenario
from django_logic.testing.snapshot import from_snapshot, snapshot
from tests import dl_settings
from tests.background.models import (
    Conversation,
    MixedSyncBgProcess,
    Widget,
    WidgetAmbiguousCallbackProcess,
    WidgetBgChainProcess,
    WidgetProcess,
    WidgetSyncProcess,
)
from tests.models import Invoice, InvoiceLine, InvoiceReceipt


# --- A bare string where a list of names belongs ----------------------------


class BareStringNameArgumentTests(ProcessScenario):
    process_class = WidgetSyncProcess
    model = Widget
    state_field = 'status'

    def test_assert_not_available_rejects_a_bare_string(self):
        # 'approve' is available, but iterating the string one character at a
        # time matched nothing, so the assertion used to pass.
        widget = self.create_instance(status='draft')
        with self.assertRaises(TypeError) as ctx:
            self.assert_not_available(widget, 'approve')
        self.assertIn('must be a list of names', str(ctx.exception))
        self.assertIn("['approve']", str(ctx.exception))

    def test_assert_side_effects_not_ran_rejects_a_bare_string(self):
        # 'se_a' did run, but per-character iteration made the assertion pass.
        widget = self.create_instance(status='draft')
        self.transition(widget, 'approve')
        with self.assertRaises(TypeError) as ctx:
            self.assert_side_effects_not_ran('se_a')
        self.assertIn('must be a list of names', str(ctx.exception))

    def test_every_name_collection_argument_rejects_a_bare_string(self):
        widget = self.create_instance(status='draft')
        self.transition(widget, 'approve')
        calls = {
            'assert_available': lambda: self.assert_available(widget, 'approve'),
            'assert_not_available':
                lambda: self.assert_not_available(widget, 'approve'),
            'assert_side_effects_ran':
                lambda: self.assert_side_effects_ran('se_a'),
            'assert_side_effects_not_ran':
                lambda: self.assert_side_effects_not_ran('se_a'),
            'assert_callbacks_ran':
                lambda: self.assert_callbacks_ran('cb_after_approve'),
            'assert_failure_callbacks_ran':
                lambda: self.assert_failure_callbacks_ran('fcb_on_fail'),
            'capture': lambda: self.capture(widget, 'status'),
            'assert_unchanged':
                lambda: self.assert_unchanged(widget, {}, 'status'),
        }
        for name, call in calls.items():
            with self.subTest(assertion=name):
                with self.assertRaises(TypeError):
                    call()


class CustomSetupTests(ProcessScenario):
    process_class = WidgetProcess
    model = Widget

    def setUp(self):
        self.widget = self.create_instance(status='draft')

    def test_scenario_helpers_work_in_a_custom_setup(self):
        self.assert_state(self.widget, 'draft')
        self.transition(self.widget, 'cancel')
        self.assert_state(self.widget, 'cancelled')


class ExpectRaisesMismatchTests(ProcessScenario):
    """A failed test names both the expected and the actual exception."""

    process_class = WidgetSyncProcess
    model = Widget
    state_field = 'status'

    def test_an_expected_injected_error_reaches_the_caller_without_a_log_entry(self):
        widget = self.create_instance(status='draft')
        with self.assertNoLogs('django-logic.transition', level='ERROR'):
            self.transition(widget, 'reject', expect_raises=(ValueError, RuntimeError),
                            fail_side_effect='se_reject_attempt', fail_with=ValueError)
        self.assert_raised(ValueError)
        self.assert_state(widget, 'rejection_failed')

    def test_a_mismatched_raise_names_both_types(self):
        widget = self.create_instance(status='draft')
        with (
            self.assertLogs('django-logic.transition', level='ERROR') as logs,
            self.assertRaises(AssertionError) as ctx,
        ):
            self.transition(widget, 'reject', expect_raises=KeyError,
                            fail_side_effect='se_reject_attempt',
                            fail_with=ValueError('wrong type'))
        self.assertIsInstance(logs.records[0].exc_info[1], ValueError)
        message = str(ctx.exception)
        self.assertIn('ValueError', message)
        self.assertIn('KeyError', message)

    def test_an_error_that_the_test_did_not_expect_names_the_option_for_it(self):
        widget = self.create_instance(status='draft')
        with self.assertRaises(AssertionError) as raised:
            self.transition(widget, 'capture_fail')
        message = str(raised.exception)
        self.assertIn('raised unexpectedly: ValueError', message)
        self.assertIn('pass expect_raises=ValueError.', message)

    def test_a_defer_in_a_synchronous_transition_reaches_the_caller(self):
        widget = self.create_instance(status='draft')
        due = timezone.now() + datetime.timedelta(minutes=1)
        with self.assertRaises(AssertionError) as raised:
            self.transition(
                widget, 'reject', fail_side_effect='se_reject_attempt', fail_with=Defer(until=due),
                expect_raises=False)
        message = str(raised.exception)
        self.assertIn('Defer reached the caller', message)
        self.assertIn('pass expect_raises=Defer.', message)


# The error text must name the value that applies to a side effect of the action.
_EXCEPTION_TYPE_FOR_A_SIDE_EFFECT = 'Use expect_raises=<exception type> for a side effect of the action that this call runs.'


class InjectedFailureExpectationTests(ProcessScenario):
    process_class = WidgetProcess
    model = Widget
    state_field = 'status'

    def test_a_job_records_both_expected_failures_without_logging_them(self):
        widget = self.create_instance(status='draft')
        with self.assertNoLogs('django-logic.transition', level='ERROR'):
            self.background_transition(
                widget, 'fulfil', fail_side_effect='bg_ok',
                fail_with=ConnectionError('courier down'), expect_raises=ConnectionError)
            self.retry_transition(
                widget, fail_side_effect='bg_ok',
                fail_with=lambda: ConnectionError('still down'), expect_raises=ConnectionError)
        self.assert_error_count(widget, 2)
        self.assert_error_recorded(widget, 'still down')
        self.assert_state(widget, 'fulfilling')

    def test_missing_expectation_is_rejected_before_a_transition_runs(self):
        for method, action in ((self.transition, 'cancel'),
                               (self.background_transition, 'fulfil')):
            for injection in ({'fail_side_effect': 'bg_ok'},
                              {'fail_with': ValueError('boom')},
                              {'fail_side_effect': 'bg_ok', 'expect_raises': None}):
                with self.subTest(action=action, injection=injection):
                    widget = self.create_instance(status='draft')
                    with self.assertRaisesMessage(ValueError, _EXCEPTION_TYPE_FOR_A_SIDE_EFFECT) as raised:
                        method(widget, action, **injection)
                    self.assertIn('expect_raises=False only when no exception reaches the caller', str(raised.exception))
                    self.assert_state(widget, 'draft')
                    self.assertFalse(TransitionMessage.objects.exists())
                    self.assertEqual(widget.se_log, '')

    def test_false_for_a_side_effect_of_an_inline_background_transition_names_the_exception_type(self):
        widget = self.create_instance(status='draft')
        with self.assertRaises(AssertionError) as raised:
            self.background_transition(
                widget, 'fulfil', fail_side_effect='bg_ok',
                fail_with=ConnectionError('courier down'), expect_raises=False)
        message = str(raised.exception)
        self.assertIn('ConnectionError reached the caller: courier down', message)
        self.assertIn('also when a background transition runs inline', message)
        self.assertIn('pass expect_raises=ConnectionError.', message)
        # The attempt ran and recorded its error before the test failed.
        self.assert_error_count(widget, 1)

    def test_false_fits_a_defer_in_a_background_transition(self):
        widget = self.create_instance(status='draft')
        due = timezone.now() + datetime.timedelta(minutes=1)
        with self.assertRaisesMessage(ValueError, 'or fail_with is a Defer in a background transition.'):
            self.background_transition(widget, 'fulfil', fail_side_effect='bg_ok', fail_with=Defer(until=due))
        self.background_transition(
            widget, 'fulfil', fail_side_effect='bg_ok', fail_with=Defer(until=due), expect_raises=False)
        self.assert_deferred(widget, until=due)

    def test_missing_retry_expectation_does_not_run_another_attempt(self):
        widget = self.create_instance(status='draft')
        self.background_transition(
            widget, 'fulfil', fail_side_effect='bg_ok',
            fail_with=ValueError('first attempt failed'), expect_raises=ValueError)
        row = TransitionMessage.objects.get()
        attempts = row.start_attempt_count
        with self.assertRaisesMessage(ValueError, _EXCEPTION_TYPE_FOR_A_SIDE_EFFECT):
            self.retry_transition(widget, fail_side_effect='bg_ok')
        row.refresh_from_db()
        self.assertEqual(row.start_attempt_count, attempts)
        self.assertEqual(row.errors_count, 1)
        self.assert_state(widget, 'fulfilling')


class SnapshotRestoreGuardTests(ProcessScenario):
    process_class = WidgetProcess
    model = Widget
    state_field = 'status'

    def test_wrong_model_snapshot_is_rejected_loudly(self):
        widget = self.create_instance(status='draft')
        data = snapshot(widget, state_field='status')
        with self.assertRaises(ValueError) as ctx:
            from_snapshot(data, model=Invoice)
        message = str(ctx.exception)
        self.assertIn('bg_tests.Widget', message)
        self.assertIn(Invoice._meta.label, message)
        # It wrote nothing, so there is no half-restored instance.
        self.assertFalse(Invoice.objects.exists())

    def test_scenario_from_snapshot_rejects_a_snapshot_of_another_model(self):
        widget = self.create_instance(status='draft')
        data = self.snapshot(widget)
        data['model'] = Invoice._meta.label
        with self.assertRaises(ValueError):
            self.from_snapshot(data)

    def test_a_name_that_the_model_does_not_have_is_refused_before_a_row_is_saved(self):
        widget = self.create_instance(status='fulfilling', se_log='label bought,')
        data = self.snapshot(widget)
        Widget.objects.filter(pk=widget.pk).delete()
        # The model renamed one field and removed another after the test recorded the snapshot.
        data['fields']['side_effect_log'] = data['fields'].pop('se_log')
        data['fields']['removed_flag'] = True
        for restore in (self.from_snapshot, from_snapshot):
            with self.subTest(restore=restore.__qualname__):
                with self.assertRaises(ValueError) as raised:
                    restore(data)
                message = str(raised.exception)
                self.assertIn('bg_tests.Widget', message)
                self.assertIn("'side_effect_log'", message)
                self.assertIn("'removed_flag'", message)
                self.assertFalse(Widget.objects.exists())

    def test_a_state_is_refused_when_the_model_does_not_have_the_name_that_receives_it(self):
        invoice = Invoice.objects.create()
        # A snapshot that gives no ``state_field`` writes its state to ``status``.
        with self.assertRaises(ValueError) as raised:
            from_snapshot({'model': 'tests.InvoiceLine', 'state': 'paid', 'fields': {'invoice_id': invoice.pk}})
        self.assertIn("'status'", str(raised.exception))
        self.assertIn('state_field', str(raised.exception))
        self.assertFalse(InvoiceLine.objects.exists())

    def test_a_type_error_of_the_model_reaches_the_caller_with_its_own_cause(self):
        widget = self.create_instance(status='draft', se_log='refused text')
        data = self.snapshot(widget)
        Widget.objects.filter(pk=widget.pk).delete()

        def refuse_the_text(sender, instance, **kwargs):
            if instance.se_log == 'refused text':
                raise TypeError('se_log refuses this text')

        post_init.connect(refuse_the_text, sender=Widget)
        self.addCleanup(post_init.disconnect, refuse_the_text, sender=Widget)
        with self.assertRaisesMessage(TypeError, 'se_log refuses this text'):
            from_snapshot(data)
        self.assertFalse(Widget.objects.exists())

    def test_a_captured_record_with_a_foreign_key_and_a_generated_field_is_restored(self):
        receipt = InvoiceReceipt.objects.create(invoice=Invoice.objects.create(), note='paid')
        data = snapshot(receipt)
        self.assertLessEqual({'invoice_id', 'computed_note'}, set(data['fields']))
        InvoiceReceipt.objects.filter(pk=receipt.pk).delete()

        restored = from_snapshot(data)

        self.assertEqual((restored.pk, restored.invoice_id), (receipt.pk, receipt.invoice_id))
        self.assertEqual((restored.note, restored.computed_note), ('paid', 'PAID'))

    def test_a_hand_written_snapshot_with_some_fields_keeps_the_defaults_of_the_others(self):
        restored = self.from_snapshot({
            'model': 'bg_tests.Widget', 'state': 'fulfilling', 'fields': {'se_log': 'label bought,'},
        })
        self.assertEqual(
            (restored.status, restored.se_log, restored.audit_status),
            ('fulfilling', 'label bought,', 'clean'),
        )




# --- The wrong entrypoint for a background transition ------------------------


class BackgroundEntrypointGuardTests(ProcessScenario):
    process_class = WidgetProcess
    model = Widget
    state_field = 'status'

    @override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
    def test_transition_refuses_a_background_action_under_pull_mode(self):
        # A test environment left on the global default. This used to leave a
        # committed row no worker runs, so the test failed later and somewhere
        # else, with an uncompleted row left behind.
        widget = self.create_instance(status='draft')
        with self.assertRaises(AssertionError) as ctx:
            self.transition(widget, 'fulfil')
        message = str(ctx.exception)
        self.assertIn('use background_transition', message)
        self.assertNotIn('AlreadyInProgress', message)
        self.assertEqual(
            TransitionMessage.objects.filter(
                instance_id=str(widget.pk)).count(), 0)
        self.assert_state(widget, 'draft')

    def test_transition_refuses_a_background_action_under_sync_mode_too(self):
        widget = self.create_instance(status='draft')
        with self.assertRaises(AssertionError) as ctx:
            self.transition(widget, 'fulfil')
        self.assertIn('use background_transition', str(ctx.exception))

    def test_background_transition_is_still_the_way_to_drive_it(self):
        widget = self.create_instance(status='draft')
        self.background_transition(widget, 'fulfil')
        self.assert_state(widget, 'fulfilled')


class MixedNamesakeEntrypointTests(ProcessScenario):
    """One action_name declared both synchronously and in the background.
    ``transition()`` drives the synchronous one, so the guard must allow it."""

    process_class = MixedSyncBgProcess
    model = Conversation
    state_field = 'status'

    def test_sync_namesake_is_still_driven_by_transition(self):
        conversation = self.create_instance(status='open',
                                            source_integration='gmail')
        self.transition(conversation, 'archive')
        self.assert_state(conversation, 'archived_sync')


# --- An injection that never fired must not pass on another hook's error ----


class InjectionNeverFiredTests(ProcessScenario):
    process_class = WidgetSyncProcess
    model = Widget
    state_field = 'status'

    def test_matching_exception_from_another_hook_is_not_evidence(self):
        # 'se_c' lives on 'notify' and cannot run during a 'capture_fail'
        # drive; 'capture_fail' raises ValueError from sync_boom, which
        # satisfies expect_raises. Pre-fix the #94 guard stood down because
        # *something* raised, so the injection silently never fired.
        widget = self.create_instance(status='draft')
        with self.assertRaises(AssertionError) as ctx:
            self.transition(widget, 'capture_fail',
                            fail_side_effect='se_c',
                            fail_with=ValueError('injected, never runs'),
                            expect_raises=ValueError)
        message = str(ctx.exception)
        self.assertIn('never fired', message)
        self.assertIn('another hook', message)

    def test_an_injection_that_does_fire_still_passes(self):
        widget = self.create_instance(status='draft')
        self.transition(widget, 'capture_fail',
                        fail_side_effect='sync_boom',
                        fail_with=ValueError('injected'),
                        expect_raises=ValueError)
        self.assert_state(widget, 'capture_failed')


# --- B7/E7: process_name derives from process_class ------------------------


class DerivedProcessNameSyncTests(ProcessScenario):
    """No ``process_name`` here on purpose: it must derive from
    ``process_class.process_name`` ('ambig_callback'). Every other scenario in the
    suite declares one, so the derivation was unpinned."""

    process_class = WidgetAmbiguousCallbackProcess
    model = Widget
    state_field = 'status'

    def test_derived_accessor_drives_the_right_machine(self):
        self.assertEqual(self._process_name, 'ambig_callback')
        widget = self.create_instance(status='draft')
        self.transition(widget, 'start')
        self.assert_state(widget, 'started')
        self.assert_side_effects_ran(['se_start'])


class DerivedProcessNameBackgroundTests(ProcessScenario):
    """The derived accessor must also scope the TransitionMessage lookups —
    ``process_name=None`` matched no row and made them pass/fail for the
    wrong reason."""

    process_class = WidgetBgChainProcess
    model = Widget
    state_field = 'status'

    def test_a_callback_can_handle_an_injected_failure_without_logging_it(self):
        widget = self.create_instance(status='draft')
        with self.assertNoLogs('django-logic.transition', level='ERROR'):
            self.background_transition(
                widget, 'bg_fulfil', fail_side_effect='se_bg_export_se',
                fail_with=ValueError('export failed'), expect_raises=False)
        self.assert_not_raised()
        self.assert_error_recorded(widget, 'export failed')
        self.assert_state(widget, 'chain_exporting')

    def test_message_lookups_use_the_derived_accessor(self):
        self.assertEqual(self._process_name, 'bg_chain')
        widget = self.create_instance(status='draft')
        self.background_transition(
            widget, 'bg_fulfil', expect_raises=ValueError, fail_side_effect='se_bg_fulfil_se',
            fail_with=ValueError('courier down'))
        self.assert_state(widget, 'chain_fulfilling')
        self.assert_error_recorded(widget, 'courier down')
        self.assert_error_count(widget, 1)
        self.retry_transition(widget)          # uncompleted_message lookup
        self.assert_state(widget, 'exported')
