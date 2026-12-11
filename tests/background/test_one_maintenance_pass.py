"""One maintenance pass runs for a database at a time, and the workers share one pass a minute."""
import json
import os
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings

from django_logic.background import pull, safety_nets
from tests import dl_settings
from tests.stability.base import requires_postgres


@requires_postgres
class MaintenanceLockTests(TransactionTestCase):
    def test_a_pass_stops_while_another_pass_runs(self):
        entered, release = threading.Event(), threading.Event()

        def hold_a_pass():
            try:
                with pull._maintenance_pass() as mine:
                    self.assertTrue(mine)
                    entered.set()
                    release.wait(10)
            finally:
                connections.close_all()

        holder = threading.Thread(target=hold_a_pass)
        holder.start()
        try:
            self.assertTrue(entered.wait(5))
            with patch.object(safety_nets, 'detect_stuck_transitions') as detect, \
                    patch.object(safety_nets, 'cleanup_completed_transitions') as cleanup:
                pull._run_safety_nets()
                self.assertEqual((detect.call_count, cleanup.call_count), (0, 0))
                release.set()
                holder.join(timeout=10)
                pull._run_safety_nets()
                self.assertEqual((detect.call_count, cleanup.call_count), (1, 1))
        finally:
            release.set()
            holder.join(timeout=10)

    def test_a_pass_announces_itself_and_a_stopped_pass_does_not(self):
        pull._wait_for_work(0.01)  # the first wait listens

        with patch.object(safety_nets, 'detect_stuck_transitions'), \
                patch.object(safety_nets, 'cleanup_completed_transitions'):
            pull._run_safety_nets()
        self.assertEqual(pull._wait_for_work(5.0), [(pull.MAINTENANCE_CHANNEL, '')])

        entered, release = threading.Event(), threading.Event()

        def hold_a_pass():
            try:
                with pull._maintenance_pass():
                    entered.set()
                    release.wait(10)
            finally:
                connections.close_all()

        holder = threading.Thread(target=hold_a_pass)
        holder.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertEqual(pull._wait_for_work(5.0), [(pull.MAINTENANCE_CHANNEL, '')])
            pull._run_safety_nets()
            self.assertEqual(pull._wait_for_work(0.3), [])
        finally:
            release.set()
            holder.join(timeout=10)

    def test_the_wait_reports_when_another_worker_announced_a_pass(self):
        pull._wait_for_work(0.01)
        with patch.object(safety_nets, 'detect_stuck_transitions'), \
                patch.object(safety_nets, 'cleanup_completed_transitions'):
            pull._run_safety_nets()
        before = time.monotonic()

        heard_at = pull._wait_for_queues(['django_logic.critical'], 0.5)

        self.assertIsNotNone(heard_at)
        self.assertGreaterEqual(heard_at, before)
        self.assertGreaterEqual(time.monotonic() - before, 0.4, 'An announcement must not end the wait for work.')
        self.assertIsNone(pull._wait_for_queues(['django_logic.critical'], 0.05))


class MaintenanceScheduleTests(TestCase):
    """A worker waits one more interval after another worker announces a pass."""

    def run_worker(self, *, waits, heard):
        """Run the loop for ``waits`` waits of one second. ``heard`` maps a wait number to an announcement."""
        now = [1000.0]
        passes = []
        count = [0]

        def start(pk, attempts, *, hourly, **kwargs):
            passes.append((now[0], hourly))

        def wait(queues, timeout):
            count[0] += 1
            now[0] += 1.0
            return now[0] if heard(count[0]) else None

        with patch.object(pull, '_start_attempt', start), \
                patch.object(pull, 'claim_next', return_value=None), \
                patch.object(pull, '_wait_for_queues', wait), \
                patch.object(pull, '_hour', side_effect=lambda: int(now[0] // 3600)), \
                patch.object(pull.time, 'monotonic', side_effect=lambda: now[0]):
            pull.run_worker(['django_logic.critical'], stop_requested=lambda: count[0] >= waits)
        return passes

    def test_a_worker_that_hears_nothing_runs_a_pass_each_minute(self):
        passes = self.run_worker(waits=130, heard=lambda number: False)

        self.assertEqual([moment for moment, hourly in passes], [1000.0, 1060.0, 1120.0])

    def test_an_announcement_moves_the_next_pass_by_one_interval(self):
        passes = self.run_worker(waits=130, heard=lambda number: number == 30)

        self.assertEqual([moment for moment, hourly in passes], [1000.0, 1090.0])

    def test_a_worker_that_hears_a_pass_each_minute_runs_none(self):
        passes = self.run_worker(waits=300, heard=lambda number: number % 55 == 0)

        self.assertEqual([moment for moment, hourly in passes], [1000.0])

    def test_the_worker_that_hears_a_pass_leaves_the_hourly_report_to_it(self):
        # The loop starts at second 1000 of an hour. The next hour starts at second 3600.
        def heard(number):
            return number % 55 == 0 and number < 2700

        passes = self.run_worker(waits=2800, heard=heard)

        # Another worker ran the passes until second 3695, also the first pass of the new hour.
        self.assertEqual(passes, [(1000.0, True), (3755.0, False)])


def _run_counting_worker(directory, name):
    """A worker process for this test. It writes one line for each pass that runs its checks."""
    detect = safety_nets.detect_stuck_transitions

    def counted():
        with (directory / 'passes').open('a') as stream:
            stream.write(json.dumps({'worker': name, 'time': time.time()}) + '\n')
        return detect()

    safety_nets.detect_stuck_transitions = counted
    pull.SAFETY_NET_SECONDS = 1.0
    pull.POLL_SECONDS = 0.1
    pull.run_worker([f'django_logic.{name}'], stop_requested=(directory / 'stop').exists)


@requires_postgres
@unittest.skipUnless(hasattr(os, 'fork'), 'needs os.fork')
@override_settings(DJANGO_LOGIC=dl_settings(BACKGROUND_EXECUTION='pull'))
class ThreeWorkerTests(TransactionTestCase):
    def test_three_workers_share_one_maintenance_pass_for_each_interval(self):
        with tempfile.TemporaryDirectory(prefix='dl_one_pass_') as name:
            directory = Path(name)
            pids = []
            connections.close_all()
            try:
                for worker in ('first', 'second', 'third'):
                    pid = os.fork()
                    if pid == 0:
                        status = 1
                        try:
                            _run_counting_worker(directory, worker)
                            status = 0
                        finally:
                            os._exit(status)
                    pids.append(pid)
                time.sleep(6.5)
                (directory / 'stop').touch()
                limit = time.monotonic() + 15
                for pid in pids:
                    while True:
                        done, raw_status = os.waitpid(pid, os.WNOHANG)
                        if done:
                            self.assertEqual(os.waitstatus_to_exitcode(raw_status), 0)
                            break
                        self.assertLess(time.monotonic(), limit, 'A worker did not stop.')
                        time.sleep(0.05)
                pids = []
            finally:
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                    except (ProcessLookupError, ChildProcessError):
                        pass
            passes = [json.loads(line) for line in (directory / 'passes').read_text().splitlines()]
        # The interval is one second, and the workers ran for six seconds.
        # Each worker alone runs six or seven passes, so three workers without a shared schedule run about twenty.
        self.assertGreaterEqual(len(passes), 4, passes)
        self.assertLessEqual(len(passes), 10, passes)
