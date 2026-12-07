# Orchestrated Back Up

OBU runs conservative, encrypted backups of your computer's drives. It uses an S3-compatible bucket only through an rclone **crypt** remote; rclone keeps all cloud credentials and encryption secrets.

## First setup

1. Confirm the configured storage remote works:

   ```bash
   rclone lsd <provider>:<bucket>
   ```

2. Run `rclone config` and create a new remote with this shape. The storage choice is labelled **Encrypt/Decrypt a remote**; enter `crypt` at the `Storage>` prompt if it is not visible in the list.

   ```text
   name> obu-crypt
   Storage> crypt
   remote> <provider>:<bucket>
   filename_encryption> standard
   directory_name_encryption> true
   ```

   Set a strong or generated crypt password and a generated salt. Save both in a password manager: they are required to restore the data on another machine. They must never be committed or copied into `config.toml`. Rclone stores them in lightly obscured form in its local configuration, so protect that file and consider setting an rclone configuration password.

3. Confirm the new crypt remote opens successfully:

   ```bash
   rclone lsd obu-crypt:
   ```

   Always use `obu-crypt:` for backups and restores; using `<provider>:` directly bypasses encryption. This bucket is dedicated to this computer; OBU keeps each drive separately under its encrypted `hosts/<host>/<drive>/` layout.

4. Copy `config.example.toml` to `config.toml`, replace the configured source paths, and optionally set a stable hostname.
5. Review the `[filters.*]` sections in `config.toml`. They are the persistent blacklist and use native rclone filter syntax. Keep only files that can be safely recreated; a leading `-` excludes a pattern. Each source selects its ordered groups with `filters = ["common", "primary"]`.
6. Review the planned commands, then simulate the transfer:

   ```bash
   ./obu all --print-command
   ./obu all --dry-run
   ```

7. Set `schedule` in `config.toml` if the default 02:30 daily run does not suit, then enable the systemd user timer:

   ```bash
   ./obu install
   ```

The timer uses the `schedule` systemd `OnCalendar` expression from `config.toml`, adds a randomized delay of up to 30 minutes, and catches up after downtime. After changing `schedule`, rerun `./obu install` to regenerate and reload the timer. Inspect the setup without changing user units with `./obu install --print-command`.

## Operations

Run one configured source with `./obu backup primary`. Name additional configured drives `secondary`, `tertiary`, and so on. Run `./obu status` to see each configured source's latest full copy and verification results, last successful full verification, and recent actionable errors. Scoped backups do not count as full-drive verification. Records remain in `~/.local/state/obu/runs/`.

While OBU has started rclone itself, `status` also reports the active source, phase (`copy` or `cryptcheck`), PID, start time, and the latest one-line rclone statistic from its private live log. Statistics update every 30 seconds. If a crash leaves an active marker for a dead process, `status` flags it; the next safely locked backup archives that marker as a `.stale` record before starting.

Use `./obu --help` (or `-h` or `-?`) for the current command list, and `./obu <command> --help` for that command's options. These screens are generated from the command modules, so they stay aligned with the CLI.

For a foreground run, add `--progress` to see rclone's live byte count, percentage, rate, ETA, and active transfers. It remains opt-in, so scheduled backups stay quiet:

```bash
./obu backup primary --progress
./obu all --progress
```

The same flag works with `restore`. It also displays the subsequent `cryptcheck` progress, labels the verification phase, and prints a completion message after success. Run it from a terminal; closing that terminal stops the foreground backup.

Each completed copy or verification run has a private JSON record there. Rclone output is capped at 16 KiB per record. To inspect the last lines of the most recent completed run, use:

```bash
./obu logs --tail 50
./obu logs --source primary --tail 100
./obu logs --watch --source primary
```

`logs` reads a completed record by default. Add `--watch` to follow the newest matching private run log, like `tail -F`; it switches to a newer run when one starts. Press Ctrl-C to stop watching without interrupting the backup. Foreground runs started with `--progress` provide live transfer statistics; quiet scheduled runs append rclone output and errors.

To back up one file or directory before running a full drive backup, pass it as the optional second positional argument. The first argument is a configured source name. OBU preserves the path below that source's encrypted backup root:

```bash
./obu backup secondary /mnt/storage/Wallpapers --dry-run
./obu backup secondary /mnt/storage/Wallpapers
```

The target path must remain inside the selected source; a scoped backup of `Wallpapers` is stored below `secondary/current/Wallpapers` and will be reused by a later full secondary backup.

To exercise decryption and a checksum comparison without touching the original data, run the opt-in Wallpapers integration test after its scoped backup exists:

```bash
make integration-wallpapers
```

It restores only that encrypted subtree to a newly-created `/tmp/obu-restore-*` directory, runs `rclone check --one-way --links` against `/mnt/storage/Wallpapers`, and removes the temporary directory afterwards. Run `python3 tests/integration_restore_check.py --keep-temp` when inspection is needed.

Backups use `rclone copy`, never automatic remote deletion. Symlinks are preserved without following their targets. A successful transfer is followed by `rclone cryptcheck --one-way`; failures are persisted as private local records with at most 16 KiB of rclone output. Scheduled `all` runs continue past a failing source — an unavailable drive, a failed copy, or a failed cryptcheck is recorded and notified for that source alone — so one drive never blocks the others, and the run still exits nonzero whenever any source failed. When `notify-send` is available, the desktop notification simply says that the backup completed with errors and directs you to `obu logs` for the details.

For files that applications keep changing, exclude only disposable caches in the named TOML filter groups. The example uses generic names such as `GPUCache/**` and `Dawn*Cache/**`, matching cache directories at any depth. These deliberately apply to every matching directory, regardless of its application; review the list before using it. Databases, mail, and persistent storage are not generic caches: keep exclusions for them narrowly scoped in your private `config.toml`. Close applications that write important data during the copy **and** verification, or arrange a filesystem snapshot as the source; OBU does not create snapshots or stop applications automatically.

Keep computer-specific paths and application choices in `config.toml`, which Git ignores. The example configuration and test fixtures use generic paths.

VM image handling is configured by extension in a reusable filter group, selected in each source's `filters` list:

```toml
[filters.vm_images]
vm_image_extensions = [".qcow", ".qcow2", ".qed", ".vmdk", ".vdi", ".vhd", ".vhdx", ".img", ".raw"]
rules = []
```

No VM names or disk locations are required. Before each source, OBU scans for these extensions (case-insensitively, without following symlinks) and probes each image with `qemu-img info`. An image that passes is included; a lock/access/probe failure skips just that image for the run. Install `qemu-img` to enable these checks; if unavailable, matching images are skipped while other files continue. Edit the extension list to suit the computer; `.img` and `.raw` may include non-VM disk images.

Copy and verification share the same temporary exclusions. Records, `status`, and `--print-command` report skipped paths; those runs do not count as full verification. Ordinary backups retain existing remote images. If any image is skipped during explicit sync, OBU omits `--delete-excluded` for that run to preserve excluded remote files.

The probe uses [QEMU's image locking](https://www.qemu.org/docs/master/tools/qemu-img.html) without `--force-share`. It does not guarantee detection of other hypervisors or disabled locks. An included VM must stay off through copy and verification: the probe does not hold a lock for the backup or create snapshots. Existing timers pick up configuration changes on their next run.

To make a remote current tree match a source and remove paths now excluded by its filters, use the explicit `sync` command. It uses `rclone sync --delete-excluded`, so always review the plan and dry run before performing it:

```bash
./obu sync secondary --print-command
./obu sync secondary --dry-run
./obu sync secondary --progress
```

Add `--delete-before` when reclaiming space on a near-full bucket so obsolete and excluded remote files are removed before transferring new files. `sync` also runs `cryptcheck` after a successful transfer.

Restore a full current drive backup into an existing empty destination with:

```bash
mkdir /tmp/obu-primary-restore
./obu restore primary /tmp/obu-primary-restore --dry-run
./obu restore primary /tmp/obu-primary-restore
```

Restore one folder or one file by adding `--path`. Paths are relative to the configured drive root (absolute paths within that drive also work):

```bash
mkdir /tmp/obu-wallpapers-restore
./obu restore secondary /tmp/obu-wallpapers-restore --path Wallpapers

mkdir /tmp/obu-file-restore
./obu restore secondary /tmp/obu-file-restore --path Wallpapers/example.jpg
```

The target must exist and be empty, protecting it from accidental overwrite. A scoped restore reads only the matching encrypted backup subtree; it does not require a whole-drive restore.

## Development

Run `make check`. The standard-library test suite covers the public CLI plan: encryption guardrails, copy and sync semantics, and filters. No test or script reads rclone configuration or credentials.

## Run diagnostics

Each backup/sync copy and verification phase writes a private
`runs/<run-id>-<source>.diagnostics` beside its rclone log, starting before
rclone launches. It records boot ID, mount UUID, block-device model/serial/firmware,
before/after snapshots, and relevant kernel events during that phase. Device
numbers can change between boots; use UUID and device identity when comparing.
Kernel events include all matching drives to retain controller and filesystem
context. Collection is best effort: command failures are recorded and leave the
backup running. Each diagnostic command has a 10-second timeout; kernel evidence
is limited to the latest 2000 kernel entries and 256 KiB of output.

Configure `[monitoring]` in `config.toml`:

```toml
[monitoring]
kernel = true
stall_seconds = 900
drive_failure_seconds = 60
probe_timeout_seconds = 10
drive_health = false
```

After `stall_seconds` without observed byte/transfer/check counter changes, OBU
checks source directory access and NVMe controller state in a separate helper.
It also checks that the original source mount is still present. Accessible drives
continue silently even during long scans/checks. Probes run at most once every
15 seconds; a probe taking longer than `probe_timeout_seconds` counts as failed.
Repeated failures for `drive_failure_seconds` stop the current rclone process
group and fail that source with exit code 74. OBU records probe results and kernel
evidence in the diagnostic sidecar and the reason in the normal run log/JSON;
normal backup-failure notification applies. Other sources can continue. Recovery
clears the failure timer. `stall_seconds = 0` disables these access checks.

These are access/controller checks, not a full media test: cached directory reads
can succeed despite other disk problems. Missing diagnostic permissions/tools do
not themselves establish drive failure. No standalone stall warning is sent. Linux
may leave a process in uninterruptible disk I/O after termination is requested;
OBU bounds its termination wait rather than waiting indefinitely. A stuck probe
is retained rather than repeatedly spawning blocked helpers.

For scheduled kernel collection, an administrator can grant the user journal
access with `sudo usermod -aG systemd-journal "$USER"`, then fully log out and back
in (including restarting the systemd user manager). This grants access to the
system journal, not just OBU messages. Verify as the ordinary user with
`journalctl --quiet --no-pager -n 1 _TRANSPORT=kernel`. OBU never invokes sudo for
journal access; empty events alone do not prove that permissions are sufficient.

Optional health snapshots require `smartmontools` and noninteractive permission
for `sudo -n smartctl -a -j <source-device>`. An administrator should grant only
these exact read-only invocations for the relevant devices through `visudo`, not
unrestricted smartctl access. OBU records unavailable/unsupported probes, including
sources on device-mapper volumes where smartctl cannot resolve the physical drive.
Health collection defaults off. No health test, device reset, or repair is run.
These settings take effect on the next run without reinstalling the timer.

Source preparation (availability validation and VM-image scanning/probing) runs in
an isolated helper under the same drive-access monitor. Its `-prepare` log,
diagnostic sidecar and active marker are created before source traversal. A stuck
preparation can therefore fail that source with code 74 and let other sources
continue; preparation errors also get a normal failed copy/sync result. Killing a
helper blocked in kernel I/O is best effort, and OBU never waits indefinitely to
reap it. No rclone transfer starts until preparation succeeds.

OBU also samples the supervised preparation/rclone worker's procfs state. If it
remains in uninterruptible kernel I/O (`D` state) for `drive_failure_seconds`, OBU
fails the source even when cached root-directory probes pass. Diagnostics include
PID, wait channel, timestamp and blocked duration. Leaving `D` state resets the
timer. This signals persistent blocked work, not proof of a hardware defect;
`stall_seconds = 0` disables this detector along with source-access checks.
