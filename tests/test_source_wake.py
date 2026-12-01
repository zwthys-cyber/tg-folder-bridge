import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import recover_collector, source_wake


class WakeTests(unittest.TestCase):
    def test_recent_heartbeat_does_not_connect(self):
        with patch.object(source_wake, 'heartbeat_age', return_value=10), \
                patch.object(source_wake, 'ensure_services') as ensure:
            source_wake.wake('existing-runtime')
        ensure.assert_not_called()

    def test_stale_heartbeat_checks_services_and_waits_for_recovery(self):
        with patch.object(source_wake, 'heartbeat_age', side_effect=[600, 610, 3]), \
                patch.object(source_wake, 'ensure_services') as ensure, \
                patch.object(source_wake.time, 'sleep') as sleep:
            source_wake.wake('existing-runtime')
        ensure.assert_called_once_with('existing-runtime')
        sleep.assert_called_once_with(5)

    def test_cold_runtime_starts_supervisor_and_waits_for_both_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'supervisord.conf').write_text('[program:souga]\ncommand=python edge_runtime.py run\n')
            responses = [subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0),
                         subprocess.CompletedProcess([], 0, stdout='souga RUNNING\ncollector STARTING\n'),
                         subprocess.CompletedProcess([], 0, stdout='souga RUNNING\ncollector RUNNING\n')]
            with patch.object(recover_collector.subprocess, 'run', side_effect=responses) as run, \
                    patch.object(recover_collector.time, 'sleep'):
                recover_collector.ensure_running(root, root)
            self.assertEqual(run.call_args_list[1].args[0][-1], str(root / 'start.py'))
            self.assertEqual(run.call_count, 4)

    def test_running_importer_is_preserved_when_only_collector_is_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'supervisord.conf').write_text('[program:souga]\ncommand=python edge_runtime.py run\n')
            responses = [subprocess.CompletedProcess([], 0),
                         subprocess.CompletedProcess([], 3, stdout='souga RUNNING\ncollector STOPPED\n'),
                         subprocess.CompletedProcess([], 0),
                         subprocess.CompletedProcess([], 0, stdout='souga RUNNING\ncollector RUNNING\n')]
            with patch.object(recover_collector.subprocess, 'run', side_effect=responses) as run, \
                    patch.object(recover_collector.time, 'sleep'):
                recover_collector.ensure_running(root, root)
            calls = [call.args[0][-2:] for call in run.call_args_list]
            self.assertEqual(calls.count(['start', 'collector']), 1)
            self.assertNotIn(['start', 'souga'], calls)
            self.assertEqual(run.call_count, 4)
