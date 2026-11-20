import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from obu.monitoring import Monitor, progress_key
from obu.config import Monitoring, load_settings
from tests.test_cli import write_config, stub_rclone_environment, ROOT
import subprocess
import sys
import json


class MonitoringTests(unittest.TestCase):
    def test_repeated_stats_do_not_reset_stall_clock(self):
        self.assertEqual(progress_key('1 MiB / 2 MiB, 50%, 0 B/s, ETA - (xfr#2/4, chk#3/5)'),
                         progress_key('1 MiB / 2 MiB, 50%, 1 B/s, ETA 2s (xfr#2/4, chk#3/8)'))
        self.assertNotEqual(progress_key('0 B / 0 B, -, 0 B/s (chk#3/5)'),
                            progress_key('0 B / 0 B, -, 0 B/s (chk#4/5)'))

    def test_stall_checks_drive_without_notification(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Monitor, 'probe_drive', return_value={'status': 'healthy'}):
            monitor = Monitor(Path(tmp)/'run.diagnostics', Path(tmp), Monitoring(False, 10, False))
            monitor.last_progress = 0
            monitor.tick(11)
            self.assertIsNone(monitor.record.get('drive_failure'))
            self.assertEqual(monitor.record['drive_checks'][0]['status'], 'healthy')

    def test_persistent_drive_failure_aborts_even_if_stats_resume(self):
        from obu.monitoring import DriveUnavailable
        with tempfile.TemporaryDirectory() as tmp, patch.object(Monitor, 'probe_drive', return_value={'status': 'failed', 'reason': 'resetting'}):
            monitor = Monitor(Path(tmp)/'run.diagnostics', Path(tmp), Monitoring(False, 10, False))
            monitor.last_progress = 0
            monitor.tick(11)
            monitor.observe(b'1 MiB / 2 MiB, 50%, 0 B/s\n', 12)
            with self.assertRaises(DriveUnavailable):
                monitor.tick(72)
            self.assertIn('drive_failure', monitor.record)

    def test_unavailable_diagnostics_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp, patch('obu.monitoring.subprocess.Popen', side_effect=FileNotFoundError):
            monitor = Monitor(Path(tmp)/'run.diagnostics', Path(tmp), Monitoring(True, 0, True))
            monitor.start()
            monitor.finish()
            self.assertIn('unavailable', str(monitor.record))
            self.assertTrue(monitor.path.exists())
            self.assertEqual(monitor.path.stat().st_mode & 0o777, 0o600)


    def test_cli_plan_exposes_monitoring_without_collecting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = write_config(root)
            with config.open('a') as handle:
                handle.write('\n[monitoring]\nkernel = false\nstall_seconds = 12\ndrive_health = true\n')
            result = subprocess.run([sys.executable, '-m', 'obu', '--config', str(config),
                                     'backup', 'primary', '--print-command'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['monitoring'],
                             {'kernel': False, 'stall_seconds': 12, 'drive_health': True,
                              'drive_failure_seconds': 60, 'probe_timeout_seconds': 10})
            self.assertFalse((root/'state').exists())

    def test_cli_persists_before_after_for_copy_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = write_config(root)
            config.write_text(config.read_text().replace('/data/primary', str(root)))
            environment = stub_rclone_environment(root, 'exit 0')
            result = subprocess.run([sys.executable, '-m', 'obu', '--config', str(config),
                                     'backup', 'primary'], env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            records = list((root/'state'/'runs').glob('*.diagnostics'))
            self.assertEqual(len(records), 3)
            for path in records:
                record = json.loads(path.read_text())
                self.assertIn('before', record)
                self.assertIn('after', record)
                self.assertIn('kernel', record)
                self.assertIn('boot_id', record)

    def test_kernel_records_timestamp_and_device_message(self):
        with tempfile.TemporaryDirectory() as tmp, patch('obu.monitoring.collect') as collect:
            event = {'MESSAGE': 'nvme nvme1: timeout, reset controller', '__REALTIME_TIMESTAMP': '12345'}
            collect.return_value = {'stdout': json.dumps(event)+'\n'+json.dumps({'MESSAGE': 'unrelated'}),
                                    'returncode': 0, 'stderr': ''}
            monitor = Monitor(Path(tmp)/'run.diagnostics', Path(tmp), Monitoring())
            monitor.kernel()
            self.assertEqual(monitor.record['kernel']['events'], [event])

    def test_invalid_stall_setting_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = write_config(Path(tmp))
            with config.open('a') as handle:
                handle.write('\n[monitoring]\nstall_seconds = -1\n')
            with self.assertRaises(ValueError):
                load_settings(config)


    def test_silent_transfer_on_accessible_drive_finishes_without_stall_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = write_config(root)
            config.write_text(config.read_text().replace('/data/primary', str(root)) +
                              '\n[monitoring]\nkernel = false\nstall_seconds = 1\n')
            environment = stub_rclone_environment(root, 'sleep 2; exit 0')
            result = subprocess.run([sys.executable, '-m', 'obu', '--config', str(config),
                                     'backup', 'primary'], env=environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            records = list((root/'state'/'runs').glob('*.diagnostics'))
            self.assertEqual(len(records), 3)
            self.assertTrue(all(json.loads(p.read_text())['drive_checks'] for p in records
                                if '-prepare-' not in p.name))
            self.assertNotIn('Backup may be stalled', (root/'notification').read_text())


    def test_real_probe_reports_healthy_and_missing_source(self):
        from obu.monitoring import DRIVE_PROBE
        with tempfile.TemporaryDirectory() as tmp:
            for source, expected in [(tmp, 'healthy'), (tmp+'/missing', 'failed')]:
                result = subprocess.run([sys.executable, '-c', DRIVE_PROBE, source, ''],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], expected)

    def test_drive_failure_returns_failed_result_and_log_in_both_execution_modes(self):
        from obu.backup import execute
        from obu.monitoring import DriveUnavailable
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            for progress in (False, True):
                monitor = Mock()
                monitor.tick.side_effect = DriveUnavailable('controller resetting')
                log = Path(tmp)/f'{progress}.log'
                result = execute([sys.executable, '-c', 'import time; time.sleep(30)'],
                                 log_path=log, monitor=monitor, progress=progress)
                self.assertEqual(result.returncode, 74)
                self.assertIn('controller resetting', log.read_text())
                monitor.finish.assert_called_once()

    def test_blocked_worker_fails_even_when_root_probe_is_healthy(self):
        from obu.monitoring import DriveUnavailable
        with tempfile.TemporaryDirectory() as tmp:
            monitor = Monitor(Path(tmp)/'worker.diagnostics', Path(tmp), Monitoring(False, 10, False, 30))
            monitor.worker_pid = 123
            monitor.last_progress = 0
            with patch('obu.monitoring.worker_state', return_value={'pid': 123, 'state': 'D', 'wchan': 'ext4_read_bh'}), \
                    patch.object(monitor, 'probe_drive', return_value={'status': 'healthy'}):
                monitor.tick(11)
                monitor.observe(b'1 MiB / 2 MiB, 50%, 0 B/s\n', 12)
                with self.assertRaises(DriveUnavailable):
                    monitor.tick(42)
            self.assertEqual(monitor.record['drive_failure']['worker']['wchan'], 'ext4_read_bh')

    def test_worker_recovery_resets_blocked_timer(self):
        with tempfile.TemporaryDirectory() as tmp:
            monitor = Monitor(Path(tmp)/'worker.diagnostics', Path(tmp), Monitoring(False, 10, False, 30))
            monitor.worker_pid = 123
            monitor.last_progress = 1000
            with patch('obu.monitoring.worker_state', side_effect=[{'state': 'D'}, {'state': 'S'}, {'state': 'D'}]):
                monitor.tick(1)
                monitor.tick(20)
                monitor.tick(40)
            self.assertEqual(monitor.blocked_since, 40)
