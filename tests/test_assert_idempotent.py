"""Tests for ``django_logic.testing.assert_idempotent`` (issue #106).

Background side-effects re-run from scratch on every retry, so they must be
idempotent. The helper applies a side-effect twice and asserts the second
application changes nothing observable — via instance fields and/or a
``capture(instance)`` callable for off-instance effects.
"""
from django.test import TestCase

from django_logic.testing import assert_idempotent
from tests.background.models import Widget


def set_status_done(instance, **kwargs):
    instance.status = 'done'
    instance.save(update_fields=['status'])


def set_status_to(instance, value=None, **kwargs):
    instance.status = value
    instance.save(update_fields=['status'])


def append_to_log(instance, **kwargs):
    instance.se_log = (instance.se_log or '') + 'ran,'
    instance.save(update_fields=['se_log'])


def create_sibling(instance, **kwargs):
    Widget.objects.create(status='sibling')


def get_or_create_sibling(instance, **kwargs):
    Widget.objects.get_or_create(status='sibling')


def append_in_memory(instance, **kwargs):
    instance.kwargs_seen.append('x')


SEEN_OBJECTS = []


def add_entry_once_for_this_object(instance, **kwargs):
    """Not idempotent: the marker is on the Python object, and a retry gets a new object."""
    SEEN_OBJECTS.append(instance)
    if getattr(instance, 'entry_added', False):
        return
    Widget.objects.using(instance._state.db).create(status='entry')
    instance.entry_added = True


def add_entry_once_for_this_row(instance, **kwargs):
    """Idempotent: the saved row says that the entry exists."""
    if instance.se_log:
        return
    Widget.objects.create(status='entry')
    instance.se_log = 'entry added'
    instance.save(update_fields=['se_log'])


class AssertIdempotentTests(TestCase):

    def test_idempotent_side_effect_passes(self):
        widget = Widget.objects.create()
        assert_idempotent(set_status_done, widget, fields=['status'])
        self.assertEqual(widget.status, 'done')

    def test_non_idempotent_side_effect_fails_with_diff(self):
        widget = Widget.objects.create()
        with self.assertRaises(AssertionError) as ctx:
            assert_idempotent(append_to_log, widget, fields=['se_log'])
        message = str(ctx.exception)
        self.assertIn('append_to_log is not idempotent', message)
        self.assertIn("se_log: 'ran,' -> 'ran,ran,'", message)
        self.assertIn('retry', message)

    def test_capture_catches_off_instance_effect(self):
        widget = Widget.objects.create()
        siblings = Widget.objects.filter(status='sibling')
        with self.assertRaises(AssertionError) as ctx:
            assert_idempotent(create_sibling, widget,
                              capture=lambda i: siblings.count())
        self.assertIn('capture(): 1 -> 2', str(ctx.exception))

    def test_capture_passes_for_guarded_off_instance_effect(self):
        widget = Widget.objects.create()
        siblings = Widget.objects.filter(status='sibling')
        assert_idempotent(get_or_create_sibling, widget,
                          capture=lambda i: siblings.count())
        self.assertEqual(siblings.count(), 1)

    def test_requires_fields_or_capture(self):
        widget = Widget.objects.create()
        with self.assertRaises(TypeError) as ctx:
            assert_idempotent(set_status_done, widget)
        self.assertIn('fields', str(ctx.exception))
        self.assertIn('capture', str(ctx.exception))
        # An empty fields list is the same vacuous no-op observation.
        with self.assertRaises(TypeError):
            assert_idempotent(set_status_done, widget, fields=[])

    def test_kwargs_are_forwarded_to_fn(self):
        widget = Widget.objects.create()
        assert_idempotent(set_status_to, widget, fields=['status'],
                          value='shipped')
        self.assertEqual(widget.status, 'shipped')

    def test_in_place_mutation_caught_without_refresh(self):
        # refresh_from_db=False observes in-memory state; the deep copy at
        # observation time keeps an in-place list mutation from aliasing the
        # first observation into a vacuous pass.
        widget = Widget.objects.create()
        with self.assertRaises(AssertionError) as ctx:
            assert_idempotent(append_in_memory, widget,
                              fields=['kwargs_seen'], refresh_from_db=False)
        self.assertIn("kwargs_seen: ['x'] -> ['x', 'x']", str(ctx.exception))

    def test_a_marker_on_the_object_does_not_hide_a_repeat(self):
        self.addCleanup(SEEN_OBJECTS.clear)
        widget = Widget.objects.create()
        entries = Widget.objects.filter(status='entry')
        with self.assertRaises(AssertionError) as ctx:
            assert_idempotent(add_entry_once_for_this_object, widget, capture=lambda i: entries.count())
        self.assertIn('capture(): 1 -> 2', str(ctx.exception))
        first, second = SEEN_OBJECTS
        self.assertIs(first, widget)
        self.assertIsNot(second, widget)
        self.assertEqual((second.pk, type(second)), (widget.pk, Widget))

    def test_a_condition_saved_on_the_row_passes(self):
        widget = Widget.objects.create()
        entries = Widget.objects.filter(status='entry')
        assert_idempotent(add_entry_once_for_this_row, widget, fields=['se_log'], capture=lambda i: entries.count())
        self.assertEqual(entries.count(), 1)
        self.assertEqual(widget.se_log, 'entry added')

    def test_the_same_object_is_used_twice_without_refresh(self):
        self.addCleanup(SEEN_OBJECTS.clear)
        widget = Widget.objects.create()
        entries = Widget.objects.filter(status='entry')
        assert_idempotent(add_entry_once_for_this_object, widget, capture=lambda i: entries.count(),
                          refresh_from_db=False)
        self.assertEqual(SEEN_OBJECTS, [widget, widget])
        self.assertIs(SEEN_OBJECTS[1], widget)


class AssertIdempotentDatabaseTests(TestCase):
    databases = {'default', 'other'}

    def test_the_second_copy_comes_from_the_database_of_the_record(self):
        self.addCleanup(SEEN_OBJECTS.clear)
        widget = Widget.objects.using('other').create()
        entries = Widget.objects.using('other').filter(status='entry')
        with self.assertRaises(AssertionError):
            assert_idempotent(add_entry_once_for_this_object, widget, capture=lambda i: entries.count())
        self.assertEqual([seen._state.db for seen in SEEN_OBJECTS], ['other', 'other'])
        self.assertFalse(Widget.objects.using('default').exists())
