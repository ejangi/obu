"""Preparation must never perform source I/O in the supervising process."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from obu.backup import prepare_source
from obu.config import Source, Monitoring
from obu.monitoring import DriveUnavailable
from tests.test_cli import write_config
from obu.config import load_settings


def blocked_worker(source, connection):
    time.sleep(60)


class PreparationTests(unittest.TestCase):
    def test_blocked_preparation_is_failed_and_active_marker_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = load_settings(write_config(root))
            source = Source('primary', root, ())
            with patch('obu.backup.Monitor.tick', side_effect=DriveUnavailable('controller resetting')):
                with self.assertRaises(DriveUnavailable):
                    prepare_source(settings, 'test', source, worker=blocked_worker)
            self.assertFalse((settings.state_dir/'runs'/'active.json').exists())
            diagnostic = json.loads((settings.state_dir/'runs'/'test-prepare-primary.diagnostics').read_text())
            self.assertEqual(diagnostic['phase'], 'prepare')
            self.assertIn('controller resetting', diagnostic['preparation_error'])

    def test_preparation_validates_source_and_resolves_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = load_settings(write_config(root))
            source = Source('primary', root, ('- **/.cache/**',))
            self.assertEqual(prepare_source(settings, 'test', source), source)

    def test_failed_preparation_is_persisted_and_other_sources_continue(self):
        import subprocess
        from obu.backup import run_backup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = load_settings(write_config(root))
            primary = Source('primary', root, ())
            secondary = Source('secondary', root, ())
            result = subprocess.CompletedProcess([], 0, '', '')
            with patch('obu.backup.prepare_source', side_effect=[DriveUnavailable('access timed out'), secondary]), \
                    patch('obu.backup.execute', return_value=result) as execute, \
                    patch('obu.backup.send'):
                code = run_backup(settings, [primary, secondary], dry_run=False, progress=False, print_command=False)
            self.assertEqual(code, 74)
            records = [json.loads(p.read_text()) for p in (settings.state_dir/'runs').glob('*-primary.json')]
            self.assertEqual(records[0]['returncode'], 74)
            self.assertIn('preparation failed', records[0]['stderr'])
            self.assertEqual(execute.call_count, 2)  # secondary copy and cryptcheck
            self.assertTrue(all('/secondary/current' in call.args[0][3] for call in execute.call_args_list))

    def test_persistent_blocked_worker_is_detected_without_failing_root_probe(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = replace(load_settings(write_config(root)), monitoring=Monitoring(False, 10, False, 1))
            source = Source('primary', root, ())
            with patch('obu.monitoring.worker_state', return_value={'state': 'D', 'wchan': 'ext4_read_bh'}):
                with self.assertRaisesRegex(DriveUnavailable, 'ext4_read_bh'):
                    prepare_source(settings, 'blocked', source, worker=blocked_worker)
            diagnostic = json.loads((settings.state_dir/'runs'/'blocked-prepare-primary.diagnostics').read_text())
            self.assertIn('drive_failure', diagnostic)
            self.assertFalse((settings.state_dir/'runs'/'active.json').exists())
            self.assertIsNotNone(diagnostic['helper']['exitcode'])
