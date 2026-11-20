"""Local drive diagnostics and bounded source-access monitoring."""
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time

from .config import Monitoring
from .activity import process_state
import sys


class DriveUnavailable(RuntimeError):
    """Source failed repeated bounded access checks."""


DRIVE_PROBE = r"""
import json, os, pathlib, sys
try:
    source = pathlib.Path(sys.argv[1])
    info = source.stat()
    expected_mount = sys.argv[2]
    if expected_mount:
        mounts = pathlib.Path('/proc/self/mountinfo').read_text().splitlines()
        # findmnt supplies the original mount target; kernel mountinfo escapes spaces.
        escaped = expected_mount.replace('\\', r'\134').replace(' ', r'\040').replace('\t', r'\011')
        if not any(line.split()[4] == escaped for line in mounts):
            raise OSError(19, 'original source mount is no longer present')
    device = pathlib.Path(f"/sys/dev/block/{os.major(info.st_dev)}:{os.minor(info.st_dev)}").resolve()
    states = {}
    for parent in [device, *device.parents]:
        if parent.name.startswith("nvme") and (parent / "state").exists():
            states[str(parent)] = (parent / "state").read_text().strip()
    with os.scandir(source) as entries:
        entry = next(entries, None)
        if entry is not None:
            entry.stat(follow_symlinks=False)
    bad = any(state not in ("live", "running") for state in states.values())
    print(json.dumps({"status": "failed" if bad else "healthy", "controller_states": states, "device": str(device)}))
except OSError as error:
    print(json.dumps({"status": "failed", "reason": str(error), "errno": error.errno}))
"""


def progress_key(line: str) -> tuple[str, ...] | None:
    transferred = re.search(r'([\d.]+\s*[KMGTPE]?i?B)\s*/', line)
    counters = re.findall(r'(?:xfr|chk)#(\d+)', line)
    if not transferred and not counters:
        return None
    return tuple(([transferred.group(1)] if transferred else []) + counters)


def collect(command: list[str]) -> dict:
    process = None
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, stderr = process.communicate(timeout=10)
        return {'command': command, 'returncode': process.returncode,
                'stdout': stdout[-262144:], 'stderr': stderr[-4096:]}
    except subprocess.TimeoutExpired:
        process.kill()
        # communicate() without a deadline would wait forever on blocked disk I/O.
        try:
            process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            process.stdout.close()
            process.stderr.close()
        return {'command': command, 'unavailable': 'diagnostic command timed out',
                'pid': process.pid, 'exitcode': process.poll()}
    except OSError as error:
        return {'command': command, 'unavailable': str(error)}


def worker_state(pid: int) -> dict:
    """Read procfs only; this never accesses the source filesystem."""
    state = process_state(pid)
    try:
        wchan = Path(f"/proc/{pid}/wchan").read_text().strip()
    except OSError:
        wchan = "unavailable"
    return {"pid": pid, "state": state, "wchan": wchan}


class Monitor:
    def __init__(self, path: Path, source: Path, settings: Monitoring):
        self.path, self.source, self.settings = path, source, settings
        self.started = datetime.now(UTC).isoformat()
        self.last_progress = time.monotonic()
        self.worker_pid = None
        self.blocked_since = None
        self.last_worker_sample = None
        self.key = None
        self.pending = ''
        self.failed_since = None
        self.next_probe = 0
        self.probe = None
        self.probe_started = None
        self.expected_mount = ""
        self.record = {'started_at': self.started, 'source_path': str(source), 'drive_checks': []}

    def save(self):
        try:
            self._save()
        except OSError as error:
            self.record["write_error"] = str(error)

    def _save(self):
        temporary = self.path.with_suffix('.tmp')
        with open(temporary, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
            json.dump(self.record, handle, indent=2)
            handle.write('\n')
        temporary.chmod(0o600)
        temporary.replace(self.path)

    def snapshot(self):
        mount = collect(['findmnt', '--json', '--target', str(self.source), '--output', 'SOURCE,TARGET,FSTYPE,UUID'])
        devices = collect(['lsblk', '--json', '--paths', '--output', 'NAME,PKNAME,MODEL,SERIAL,REV,UUID,MOUNTPOINTS'])
        result = {'at': datetime.now(UTC).isoformat(), 'mount': mount, 'devices': devices}
        if self.settings.drive_health:
            try:
                device = json.loads(mount['stdout'])['filesystems'][0]['source'].split('[')[0]
                # smartctl resolves supported devices; -a only reads health/error data.
                result['health'] = collect(['sudo', '-n', 'smartctl', '-a', '-j', device])
            except (KeyError, ValueError, IndexError):
                result['health'] = {'unavailable': 'source block device could not be resolved'}
        return result

    def kernel(self):
        result = collect(['journalctl', '--quiet', '--no-pager', '--output=json', '--lines=2000', '--since', self.started,
                          '_TRANSPORT=kernel'])
        lines = result.pop('stdout', '').splitlines()
        events = []
        for line in lines:
            try:
                event = json.loads(line)
                message = event.get('MESSAGE', '')
                if re.search(r'nvme|I/O error|EXT4-fs.*(?:error|abort|fail)|BTRFS.*(?:error|abort)|XFS.*(?:error|corrupt)|AER:', message, re.I):
                    events.append(event)
            except (ValueError, TypeError):
                continue
        result['events'] = events
        result['limit_note'] = 'Latest 2000 kernel entries; stored output capped at 256 KiB.'
        # journalctl may return success with no entries when access is restricted.
        result['access_note'] = 'Empty events do not prove kernel journal access; configure journal permissions.'
        self.record['kernel'] = result

    def start(self):
        self.record['before'] = self.snapshot()
        try:
            self.expected_mount = json.loads(self.record['before']['mount']['stdout'])['filesystems'][0]['target']
        except (KeyError, ValueError, IndexError):
            pass
        try:
            self.record['boot_id'] = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        except OSError:
            pass
        self.save()
        self.last_progress = time.monotonic()

    def observe(self, chunk: bytes, now=None):
        now = time.monotonic() if now is None else now
        self.pending += chunk.decode(errors='replace').replace('\r', '\n')
        lines = self.pending.split('\n')
        self.pending = lines.pop()[-8192:]
        for line in lines:
            key = progress_key(line)
            if key is not None and key != self.key:
                self.key = key
                self.last_progress = now


    def probe_drive(self, now):
        # Poll a single helper rather than waiting: disk I/O can remain in D state
        # after SIGKILL. Retain that child and never accumulate more blocked probes.
        if self.probe is None:
            self.probe = subprocess.Popen([sys.executable, '-c', DRIVE_PROBE, str(self.source), self.expected_mount],
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                          start_new_session=True)
            self.probe_started = now
            return None
        if self.probe.poll() is None:
            if now - self.probe_started >= self.settings.probe_timeout_seconds:
                try:
                    self.probe.kill()
                except ProcessLookupError:
                    pass
                return {'status': 'failed', 'reason': 'source access probe timed out', 'pid': self.probe.pid}
            return None
        output = self.probe.stdout.read(16384)
        self.probe.stdout.close()
        self.probe = None
        try:
            return json.loads(output)
        except ValueError:
            return {'status': 'unavailable', 'reason': 'drive probe returned no valid result'}

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        if self.worker_pid is not None and self.settings.stall_seconds:
            worker = worker_state(self.worker_pid)
            if worker.get('state') == 'D':
                if self.blocked_since is None:
                    self.blocked_since = now
                worker['blocked_seconds'] = now-self.blocked_since
            else:
                self.blocked_since = None
            previous = self.record.get('worker_samples', [])
            if (self.last_worker_sample is None or now-self.last_worker_sample >= 5
                    or (previous and previous[-1]['state'] != worker.get('state'))):
                worker['at'] = datetime.now(UTC).isoformat()
                self.record['worker_samples'] = (previous + [worker])[-200:]
                self.last_worker_sample = now
                self.save()
            if self.blocked_since is not None and now-self.blocked_since >= self.settings.drive_failure_seconds:
                self.record['drive_failure'] = {
                    'at': datetime.now(UTC).isoformat(), 'worker': worker,
                    'reason': 'worker persistently blocked in uninterruptible kernel I/O',
                    'failed_for_seconds': now-self.blocked_since,
                }
                if self.settings.kernel:
                    self.kernel()
                self.save()
                raise DriveUnavailable(f"worker {self.worker_pid} blocked in kernel I/O for "
                                       f"{now-self.blocked_since:.0f}s (wait channel: {worker.get('wchan')})")
        stalled = self.settings.stall_seconds and now-self.last_progress >= self.settings.stall_seconds
        if not stalled and self.failed_since is None and self.probe is None:
            return
        if now < self.next_probe:
            return
        try:
            result = self.probe_drive(now)
        except OSError as error:
            result = {'status': 'unavailable', 'reason': str(error)}
        if result is None:
            return
        self.next_probe = now + 15
        result['at'] = datetime.now(UTC).isoformat()
        self.record['drive_checks'].append(result)
        self.record['drive_checks'] = self.record['drive_checks'][-200:]
        if result['status'] == 'failed':
            if self.failed_since is None:
                self.failed_since = now
                if self.settings.kernel:
                    self.kernel()
            if now-self.failed_since >= self.settings.drive_failure_seconds:
                self.record['drive_failure'] = {'at': result['at'], 'reason': result,
                                                'failed_for_seconds': now-self.failed_since}
                if self.settings.kernel:
                    self.kernel()
                self.save()
                raise DriveUnavailable(f"source drive inaccessible for {now-self.failed_since:.0f}s: {result}")
        elif result['status'] == 'healthy':
            self.failed_since = None
        self.save()

    def finish(self):
        if self.probe is not None:
            if self.probe.poll() is None:
                try:
                    self.probe.kill()
                except ProcessLookupError:
                    pass
            if self.probe.stdout is not None:
                self.probe.stdout.close()
            self.record["probe_cleanup"] = {"pid": self.probe.pid, "exitcode": self.probe.poll()}
        self.record['after'] = self.snapshot()
        if self.settings.kernel:
            self.kernel()
        self.record['finished_at'] = datetime.now(UTC).isoformat()
        self.save()
