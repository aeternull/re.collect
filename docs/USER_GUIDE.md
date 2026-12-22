# re.collect user guide

[Quick start](../README.md#quick-start) · Run repository commands from the project root.

Linux media archive importer for Python 3.11+. Run manually or use optional systemd timers.
**`run` moves ready media and removes verified incoming
duplicates.** Use `scan` or `run --dry-run` for a read-only preview.
ExifTool is required for analysis of ready nonempty incoming files.

This guide describes the current source tree. Use the documentation shipped
with your release for its installation paths. See the [release notes](../RELEASE_NOTES.md),
[changelog](../CHANGELOG.md) and [Debian 12 Incus deployment checklist](../DEPLOYMENT.md).
The source distribution includes the installer, units, probe and tests.
The wheel provides the Python package and CLI entry point.

## Names and distribution files

The product, repository and CLI use `re.collect`. The Python distribution,
Linux directories and systemd units use `re-collect`. Distribution
filenames use `re_collect-X.Y.Z.tar.gz` and
`re_collect-X.Y.Z-py3-none-any.whl`. Import `re_collect` or run
`python3 -m re_collect`. The standard library retains the name `re`.

## Try it from the repository

Run from the checkout root. Help and version need no configuration.
For the remaining commands, prepare a [configuration](#configuration)
named `config.toml` and use disposable media. Both forms of `reindex`
write to the database.

```sh
python3 -m re_collect --version
python3 -m re_collect --help
python3 -m re_collect hooks retry --help
python3 -m re_collect --config config.toml --json scan
python3 -m re_collect --config config.toml run --dry-run
python3 -m re_collect --config config.toml reindex
python3 -m re_collect --config config.toml info
python3 -m re_collect --config config.toml check
python3 -m re_collect --config config.toml reindex --full
```

Use `--json` for machine-readable results on stdout and `--verbose` for
debug diagnostics on stderr. See the [CLI reference](#cli-reference)
for exit codes.

## Installation

Use a trusted checkout and trusted installation prefixes outside all managed
media roots. Linux, /usr/bin/python3 (3.11+ with SQLite 3.33+, zoneinfo and TOML),
timezone data and ExifTool on PATH are required. On Debian 12 check the
python3, tzdata and libimage-exiftool-perl packages. The installer checks
the interpreter, SQLite version, renameat2, O_TMPFILE, flock, procfs and
ExifTool version output. Run the filesystem probe below separately as the
actual account. No pip, package manager, network access, user creation or
service activation is involved.

~~~sh
# One account only, no systemd required
./install.sh --user
"$HOME/.local/bin/re.collect" --version

# Alternative system installation using an existing account
sudo ./install.sh --system --service-user www-data --service-group www-data --systemd
/usr/local/bin/re.collect --version
~~~

Choose one scope per archive. Add --systemd to either installation command
to render services and timers. Omit it on a fresh install for CLI-only use.
For system installs the primary group is used when no group is specified.
User mode takes its identity from the caller. Run it without sudo.
The scripts also accept `--destdir /absolute/staging/root` for both
installation checks and file changes. Generated units reference the final
paths. Non-root staging does not emulate privileged ownership. Never use a staging tree as live state.

| Artifact | System | User |
|---|---|---|
| Self-contained Python executable | /usr/local/bin/re.collect | ~/.local/bin/re.collect |
| Probe, install manifest and optional reindex helper | /usr/local/libexec/re-collect | ~/.local/libexec/re-collect |
| Configuration directory | /etc/re-collect | $XDG_CONFIG_HOME/re-collect |
| Database and persistent import.lock | /var/lib/re-collect | $XDG_DATA_HOME/re-collect |
| Rotating logs | /var/log/re-collect | $XDG_STATE_HOME/re-collect |
| Optional units | /etc/systemd/system | $XDG_CONFIG_HOME/systemd/user |

The installer writes config.example.toml only. Prepare config.toml separately
and keep it readable by the service. For a fresh user installation, start with the following copy.

~~~sh
case ${XDG_CONFIG_HOME:-} in
  /*) cfgdir="$XDG_CONFIG_HOME/re-collect" ;;
  *)  cfgdir="$HOME/.config/re-collect" ;;
esac
cp -n "$cfgdir/config.example.toml" "$cfgdir/config.toml"
~~~

Review the copy before use. The user example omits database and log paths
to follow XDG defaults. Keep the same HOME and XDG settings across upgrades,
manual runs and uninstall. User units record the effective data and state
directories. Ensure the user manager discovers the same configuration root.
An empty, relative or absent XDG value falls back to the home default.

Only newly created system state and log directories receive service ownership
and mode 0700. A new system config directory is root-owned, mode 0750 with
the service group. Verify existing directories and custom paths yourself.
No existing media ownership, mode, ACL, mount or layout is adjusted.

## CLI reference

All commands accept --config PATH, --json and --verbose. Help and version
also work without a configuration. Use the same explicit config for every
writer. The installed command can replace python3 -m re_collect below.

| Command | Effect |
|---|---|
| scan | Read incoming and report analysis and readiness. |
| run --dry-run | Plan in memory without persistent state changes or hooks. |
| run | Recover, import, process due gallery work and notify. |
| info | Read database statistics and operational counts. |
| check | Compare the archive and index without changing either. |
| reindex [--full] | Initialize or refresh the index, optionally recomputing all hashes. |
| hooks status | Read gallery status and configured notification IDs. |
| hooks retry [HOOK_ID] | Immediately retry selected pending gallery work. |

Exit codes are 0 for success or idle, 1 for failure or partial results,
2 for invalid arguments/configuration, 3 for writer contention, 130 for
SIGINT and 143 for SIGTERM. An inconsistent `check` or failed gallery
attempt returns 1. A notification failure does not change the exit code.
Shutdown is cooperative during scan, dry-run, check and reindex. The current file, subprocess or transaction may finish first.
Interrupted JSON reports include signal, interrupted and incomplete fields.
Read-only commands can report an unavailable database or pending journal without recovering it.

### Example media layout

~~~text
incoming/alice/memories/trip/IMG_20240102_030405.jpg
incoming/.processing/<operation-id>/source
archive/2024/01/2024-01-02_03-04-05.jpg
archive/private/unsorted/<batch-year>/photo.png
rejected/alice/memories/trip/empty.jpg
~~~

These examples use the category mappings in config.example.toml. User
names are discovered from incoming. Only the rejected tree retains the
original user and full relative path. Deduplication is category-wide across
users, years and unsorted files. A separate category may keep the same bytes.

## Read-only scan

Scan walks `incoming/user/category/...` in category and relative path byte order.
It skips symlinks, special files, reserved entries and configured temporary names.
Discovery skips every incoming name beginning with a dot, including hidden
uploaders, configured categories and nested directories. It leaves these
entries in place. Visible unknown categories are reported without traversal.
The same rules apply to scan, dry-run and live import.

In `[import]`, `uploader_temp_patterns = ["*.part", "*.partial"]` would also
skip matching regular files by basename, case-sensitively. The default is
`[]`. A directory called `trip.part` is still traversed within a visible
configured category. When an uploader renames a temporary file to a visible
final name, normal readiness checks apply. Storage identity checks, archive
indexing and recovery of existing claims operate independently of discovery.

Choose one readiness policy in the TOML `[import]` section.

- `readiness = "stable"` (default) supports ordinary uploads. One shared stability wait
covers all age-eligible candidates. Multiple hard links and changing files are
deferred. A stalled upload may still appear stable. Atomic completion followed
by immutability is recommended. File descriptors opened by writers can remain
writable across renames. A write after the last check can be lost when the
claim is unlinked. Neither repeated hashing nor an age threshold prevents this.
- `readiness = "atomic"` skips minimum age and the shared wait. Use this only
  if uploaders complete and close every write before atomically publishing the
  final filename and never modify it again. Keep temporary uploads outside
  discovery or exclude their names with `uploader_temp_patterns`.

Both policies check the regular file, link count and fingerprint and verify
the actual bytes. Neither introduces delayed source retention.

Stable empty files are reported as rejected. ExifTool reads up to 32 pinned
descriptors per batch through Linux procfs with a 60-second timeout and 4 MiB
JSON limit. Per-file errors, uncertain classification or malformed responses
leave inputs for later review. Warnings alone do not prove corruption. ExifTool
does not fully decode media. Paths in JSON use Python filesystem surrogate
escapes for undecodable bytes and can be recovered with `os.fsencode`.

| Detected format | Compatible extensions |
|---|---|
| JPEG | jpg, jpeg |
| TIFF | tif, tiff |
| HEIC, HEIF | heic, heif |
| M2T, M2TS, MTS | mts, m2ts |
| PNG, WEBP, AVIF, GIF, DNG, CR2, CR3, NEF, ARW, RAF | matching lowercase extension |
| MP4, MOV, MKV, AVI, WEBM, 3GP, M4V | matching lowercase extension |

The first configured compatible extension is proposed for a missing or wrong
suffix. Compatible undated names retain their spelling. Dated extensions are
lowercased. Scan reports the proposed extension without applying it.

Photo dates prefer ExifIFD DateTimeOriginal then CreateDate with corresponding
offsets. Video dates prefer offset-qualified Keys CreationDate, QuickTime
CreateDate, then MediaCreateDate and TrackCreateDate in numeric track order.
QuickTime integer dates default to UTC. Strict original filename patterns are
the final fallback. Naive photo dates and non-Pixel filename dates use the configured zone,
choosing the first occurrence of repeated times and skipping nonexistent times.
Invalid, future and too-early dates fall through to the next candidate. Conflicts
of at least one hour are reported. Missing capture dates remain undated.

### Optional cleanup of empty incoming directories

Set `[import].cleanup_empty_dirs = true` to prune visible subdirectories
below configured incoming user/category pairs after live import and before
gallery hooks. Cleanup defaults to false. `cleanup_empty_dirs_min_age`
defaults to 86400 seconds and accepts a positive integer. Enabled cleanup
also walks incoming on idle runs. A read-only command or manual hook retry
does not run it. Import errors, outstanding recovery conflicts and shutdown
skip cleanup. Cleanup alone queues no gallery work. The run still sends its ordinary report.

The importer walks children first and uses directory mtime as the age
estimate. Removing a child refreshes its parent's mtime. A newly empty
parent can qualify on a later run after the threshold elapses. User and
category roots, hidden and reserved directories, unknown categories and
symlinks are preserved. Any entry, including an ignored temporary file,
keeps its containing directory nonempty.

Upload clients do not share the importer's lock. The importer rechecks
storage, directory identity and age before calling `rmdir`. If a client
creates a file first, the kernel refuses to remove the directory. A client
that needs an empty directory may see it disappear and must recreate the
path and retry. Linux cannot atomically compare inode and mtime with
`rmdir`: a concurrent rename or substitution in the final window can
remove an empty directory different from the one checked. Enable cleanup
only where clients tolerate these races.

### Pixel filename timestamps

Interpret the strict `PXL_YYYYMMDD_HHMMSSmmm` fallback as UTC, then convert
to the archive timezone. In Europe/Kyiv, `PXL_20260101_230000000.jpg` resolves
to January 2 at 01:00 local time. Embedded dates retain priority.

## Dated archive names

The optional global `[naming]` table controls new dated imports within each
category destination. The defaults are shown in config.example.toml. For
example, `dated_directory = "{YYYY}/{MMM}"` and `dated_stem = "IMG_{DD}_{hh}{mm}{ss}"`
produce `2026/Jan/IMG_01_030405.jpg`. Use `"."` for a flat category.
Fields use archive-local capture time.

| Field | Meaning | Example |
|---|---|---|
| `{YYYY}` | Four-digit year | 2026 |
| `{MM}` | Two-digit month | 01 |
| `{MMM}` | Fixed English month abbreviation, Jan–Dec | Jan |
| `{DD}` | Day of month | 09 |
| `{hh}` | Hour on the 24-hour clock | 14 |
| `{mm}` | Minute | 05 |
| `{ss}` | Second | 03 |

Literal characters are ASCII letters, digits, hyphens and underscores.
Only the directory template accepts slash-separated components. The detected
extension and collision suffix are supplied automatically. Existing paths
remain valid for deduplication and indexing. Undated and rejected inputs
retain their original naming rules. Recovery uses the policy captured when
the import started, including when a changed claim requires fresh analysis.
Custom output names do not extend the filename timestamp parser.

## Archive index and planning

- `reindex` initializes the SQLite index or reconciles existing rows. It reuses
  SHA-256 only when device, inode, size, mtime_ns and ctime_ns match. It scans
  historical folders by configured extension (case-insensitive). Misnamed and
  extensionless historical media may be missed. Nested category destinations
  belong to their own categories. Historical duplicates remain in place.
- `reindex --full` recomputes every media digest. Both modes build a candidate
  view in memory and verify the traversal again before replacing archive rows
  in one transaction. Memory usage scales with file count. Recovery and hook
  rows survive reconciliation. A failed scan leaves the previous index intact.
- `info` reports index initialization, totals and operational record counts.
  `check` compares current paths and fingerprints against the index, reporting
  missing, changed and unindexed paths and staging names that need inspection. It does not rehash unchanged files.
- `run --dry-run` hashes stable supported inputs and verifies indexed duplicates
  by reading actual archive bytes in the same category. Manually added or modified archive files may cause
  missed duplicates until reindexing. With no initialized index it builds an in-memory
  view when needed. It simulates earlier batch decisions, reserves collision
  names in memory and never creates destination directories. Plans are advisory.
  Publication requires an atomic no-replace operation and fresh checks.
- By default, dated names use `YYYY/MM/YYYY-MM-DD_HH-MM-SS.ext` in the archive timezone.
  Undated files retain their names except necessary extension corrections
  under `unsorted/<current year>`. Rejected names retain the user, category
  and relative path. Collisions add `_001`, `_002`, ... before the last suffix.

### State safety

Dedicate one trusted state directory to each archive. Live `run`, `reindex`
and `hooks retry` validate storage and hold the same exclusive, nonblocking
`flock` on `import.lock` beside the configured database. The lock lasts
until the last copy of the descriptor closes. A hook or descendant can
keep it after the importer exits. Never delete or replace the lock to
resolve contention. Two databases with different locks cannot coordinate
writers for the same archive. Use filesystems with reliable locking,
directory fsync and SQLite rollback journaling. Bind aliases, network mounts and external writers can
invalidate these assumptions. Do not edit the archive during maintenance.

Schema version 1 uses DELETE journaling and synchronous EXTRA. Read-only
commands never create a lock, log, index or SQLite sidecar. A pending journal
blocks read-only inspection until a writer can safely recover it. Unsupported
schemas, corrupt databases, conflicting bindings, orphan claims and a missing
database beside an existing lock require inspection. The lock alone cannot
distinguish a crash before initial creation from a lost database. Stop all
writers and establish the history offline before restoring or initializing. Full reindex cannot
recover lost operational state. For offline backup stop all writers, ensure
SQLite recovery is complete, and preserve the database and corresponding
configuration and storage state together. Restore a verified matching backup
offline and reconcile outstanding claims before resuming. Never discard a
pending journal or replace a missing database with an empty file.

### Index progress in the journal

Initial indexing during a live import, `reindex` and `reindex --full` log
the start and successful end of discovery, indexing, validation and commit
at INFO. During long phases the next traversal entry, hash block or database
row emits an update once 30 seconds have elapsed. A blocked filesystem or
SQLite call can delay it. For system installations use
`journalctl -f -u re-collect.service -u re-collect-reindex.service`.
Progress uses stderr and respects the configured console level. With
`--json`, stdout still contains one final JSON document.

Discovery counts eligible files and their sizes during the existing walk.
Totals and percentages become available after discovery. `files` counts
completed files in the current phase. `indexed_size` counts the logical
size of completed index entries, including reused entries. `hash_read`
counts bytes actually read for hashing, including the current file, against
the planned hash workload. Percentages use their respective denominators.
A zero denominator displays `n/a`.

Sizes and byte rates use binary units (KiB through TiB). ETA uses HH:MM:SS.
Speed and ETA use elapsed time in the current phase. Indexing uses hash
bytes per second while hash work remains, and file throughput for reuse.
Validation and commit use rows or files per second. ETA is unknown during
discovery and until a rate can be estimated. A completed hash count can
precede validation and the SQLite transaction. Only the end of commit
confirms the new index. An interrupted attempt starts afresh on the next run.

## Live import and recovery

After reviewing the preview and checking storage, start a live batch with
`python3 -m re_collect --config config.toml run`. The process holds the
same exclusive lock through database setup, logging, recovery, scanning,
first indexing and all transfers. Even an idle first run can create the
state directory, persistent lock, database and warning log. With no ready
files and no recovery work, it skips ExifTool and archive traversal. Every live run logs one INFO summary. Due gallery retries can still run. The first ready file
triggers initial indexing if necessary.

Recovery runs before discovery. A stable changed claim can require fresh
analysis even if no new upload exists. A local conflict reserves its paths
and media while independent transfers continue. Check the warning log and
exit status even if some files arrived successfully. Global identity,
database or durability failures stop the batch. Resolve the cause before
starting another run. Never discard an unfinished operation to clear an error.

The scanner supplies findings in category and source byte order directly
to storage. Each completed transfer is visible to subsequent duplicate
checks. There is no separate planning hash. SIGINT and SIGTERM request a
stop between operations, metadata batches or indexed files. An active
transfer can take time to finish. Abrupt interruption requires a fresh
recovery pass.

Use `run --json` for per-file outcomes and counts. Destinations are relative
to the archive for imported, undated and duplicate outcomes and to the
rejected root for rejections. The recovered count is a subset of completed
outcomes. JSON escapes non-UTF-8 filename bytes using Python surrogateescape.
Use `os.fsencode` after JSON decoding on Linux to recover the original bytes.
Plain runs send diagnostics and summaries to stderr.

If a live batch stops on a global failure, the JSON report retains all
completed outcomes and observed local errors in `files` and `counts`.
The top-level `error` describes the global failure separately. Processing
stops immediately. An unfinished transfer may appear in the next recovery
pass. The report is held in memory and cannot survive SIGKILL or power loss.

For live batches, `exit_code` matches the process result. `incomplete` is true
for any unsuccessful batch, including isolated errors, contention and signal
stops. `interrupted` indicates a shutdown signal and `signal` gives its name
when present. A simultaneous global failure takes precedence for the exit
code. Deferred and ignored inputs alone do not mark a batch incomplete.
Argument and configuration errors before batch creation use the CLI error
response. Dry-run returns 1 if any analysis or planning row has status
`error`, even when other rows have valid plans.

New archive entries, including undated media, record pending hook generations.
Gallery updates run after a successful or partially successful batch. A global
failure stops further imports and gallery work. See [Hooks](#hooks).

| Durable state | Evidence and replay |
|---|---|
| PREPARED | Persist the original path, fingerprint, digest and batch decisions before claiming. Check for an existing claim before looking at the original name. |
| CLAIMED | Claim by Linux no-replace rename into a private operation directory under incoming/.processing. Validate the retained source identity across rename and sync both directories. |
| PLANNED | Persist the destination, operation type and mtime decision. Verify existing duplicates by content within the category. |
| STAGED | Hash while copying into a destination-local anonymous inode, independently verify it by readback, sync and link a known temporary name. An interrupted anonymous copy can be restarted. |
| PUBLISHED | Publish by no-replace hard link. Verify inode, bytes and directory durability. Persist a new collision choice before retry. Duplicates skip staging. |
| RECORDED | Clean only the proven temporary link. Commit the new archive row, pending hook generations and state together. Duplicates and rejections create no event. |
| SOURCE_REMOVED | Reverify destination and claim, unlink only the private claim, sync its directory. A missing claim after recording requires a verified durable destination. |
| COMPLETE | Remove only the known empty operation directory, sync its parent and retire the intent. |

Claims require same-filesystem `renameat2(RENAME_NOREPLACE)`. Destination
storage may be a different filesystem. It must support Linux `O_TMPFILE`,
linking through procfs, hard links, file and directory fsync, and the requested
mtime precision. Unsupported operations stop with recoverable state. Normal
file and directory creation honors umask and inherited default ACLs. Dated
mtime uses the resolved whole-second instant by default. Undated, rejected
and normalization-disabled copies preserve source mtime. Duplicates leave
the existing file untouched.

Keep the state directory and private processing tree under trusted control.
An uploader with an open descriptor can keep writing after rename. Observed
changes stop removal. No pathname protocol can guarantee finality against
uncooperative writers. A replacement at the original incoming name is never
unlinked. If a replacement wins the race immediately before rename, it may
be inside the claim directory. Unexpected claims, changed bindings or
permissions, mismatched hashes and uncertain publication evidence require
inspection. Preserve the SQLite database, claims and staging entries together.
Do not manually clear them to force retries. Restore known storage availability
and permissions before replay. Reconcile conflicting data offline.

### Trust and filesystem boundaries

Only the importer may write its private processing and state directories.
Archive readers are welcome. Prevent other processes from modifying the
archive or rejected files during import and recovery. This includes services
sharing the importer UID or a writable group. Linux has no atomic
compare-inode-and-unlink operation. Even final descriptor and pathname checks
cannot protect against arbitrary same-UID interference. Keep the log directory
trusted and reserve the log basename and all numbered rotation slots exclusively
for the importer. Rotation replaces the oldest slot.

Incoming, archive, rejected and state may be separate filesystems. Nested
mounts inside any of them, including same-device bind mounts and mounted
files, are refused. Keep the mount topology unchanged while operating.
Linux procfs must expose mountinfo, fdinfo mount IDs and self/fd. A bare
mountpoint can look valid at first use. Configure identity markers on removable
roots. No xattrs, extra Linux capabilities, ownership changes or ACL repairs
are required. The service needs read access to sources and existing duplicates,
search and read access for directory traversal and sync, and write and search
access where entries are created, moved or removed. Check UID and GID mappings
inside unprivileged containers. Setgid directories can supply the destination
group. Default ACL inheritance can allow broader access than umask 0007
suggests. Inspect effective rights, including the ACL mask.

### Reads and verification

An uninterrupted new, undated or rejected transfer normally reads the file
four times. The importer hashes the original, hashes its bytes again while
copying, independently reads and hashes the destination, then fully hashes
the claim before removal. A duplicate normally takes three reads. These cover
the original, the actual archive candidate and the final claim. Stale
candidates can require more reads. These counts include the initial source
hash and exclude additional reads by ExifTool or archive indexing. They
measure logical reads, which may hit the OS page cache.

The importer holds the verified source and destination descriptors during
the operation. It checks the full fingerprint and pathname bindings before
and after controlled operations. A rename preserves one source link. Naming
the anonymous copy, publishing and cleaning up change its link count from
zero to one, two and finally one. Only the expected link-count and ctime
changes are accepted. The last checks after source hashing confirm both
names still refer to the verified objects before the private claim is removed.

There is no second full destination hash at removal on this uninterrupted
path. Silent corruption or an external write after readback that evades
fingerprint checks may go undetected. A descriptor pins the inode but cannot
prevent writes. This design depends on the trust and durability assumptions
above. Keep independent backups. Readback does not establish physical media
health. On loss of a descriptor or unexpected changes, stop and discard live
evidence. Recovery uses the same durable states, opens files again and
verifies their actual bytes against the saved expectations. It rechecks the
destination by hashing at removal. It never trusts a prior process's cache.
Serious sync failures still require offline reconciliation.

### Offline recovery procedure

1. Stop schedulers, uploaders and every importer or other writer. Keep the
   original paths intact. Record mount sources, permissions, service IDs,
   configuration and error messages. If possible take a consistent snapshot
   of all roots, the complete state directory including SQLite sidecars,
   claims and staging links. Store an independent verified backup before repairs.
2. Check the expected storage, root tokens and mount topology. Restore the
   original mounts before any replay. A moved or missing parent or lock
   requires identity reconciliation. Never create an empty lock or database
   as a repair. Copying a backup can change inode numbers. Do not edit the
   saved identities to suppress a mismatch.
3. Inspect a working copy of the stopped database. Preserve the untouched
   backup. Recover a hot journal only on the working copy with SQLite and
   the matching sidecars. Run the following read-only queries after recovery.

```sql
PRAGMA integrity_check;
SELECT binding, initialized FROM settings;
SELECT id, state, CAST(payload AS TEXT) FROM recovery_intents ORDER BY rowid;
SELECT id, fingerprint, pending, completed FROM hook_state;
```

4. Match each ID to `incoming/.processing/<id>/source`, the saved original
   relative name, target and `.re_collect-<id>.tmp` in the target directory.
   Compare SHA-256, file type, device, inode, link count, ownership, permissions
   and nanosecond timestamps. Check archive and rejected staging entries.
   Preserve any new upload at the original name. Preserve unaccounted files
   separately with their paths and hashes. An unproven directory or temporary,
   a changed publication, a lost claim or an older incomplete intent requires
   explicit reconciliation. Never infer ownership from a name or digest alone.
5. For an `uncertain` incident, stop even if subsequent reads succeed.
   Both reindex modes refuse to update the index while the incident remains recorded.
   Diagnose and repair the backing storage. Verify a known-good independent
   copy or restore from a verified consistent snapshot. If the source was
   already removed, secure the destination and consult backups. If SQLite
   could not record the incident, treat the reported I/O error the same way.
   Never clear the flag based on another successful fsync. No automatic
   override or generic SQL repair is provided.
6. For lost state, restore a verified matching database and files together.
   A lock without a database can also mean interrupted bootstrap. Only after
   proving there was no previous import, no journal, no claims, staging
   objects or pending hooks may an administrator archive the entire unused
   bootstrap directory offline and allow fresh initialization. Otherwise
   reconcile from backups. Reindex cannot reconstruct operational history.
7. For intact state, restore the original bindings and any conflicting hook
   command. Isolate new uploads before starting a fresh `run`, which
   can also import ready files. A changed prepublication
   claim is observed again and analyzed using its original filename. Only
   proven unpublished staging can be reset. A stale unclaimed original can
   be retired without touching its replacement. Newly added hook IDs apply
   to future publications. Removed IDs keep their history. Check all
   unresolved IDs, `info` and `check` before restarting writers. Escalate
   unresolved evidence for case-specific
   offline reconciliation and keep the original snapshot.

### Standalone container probe

Copy only `tools/compatibility_probe.py` into the container. Use four trusted
scratch parents with matching filesystem and ACL policies, outside production
trees. The probe creates and removes only its own random temporary directories.
Run from the container with Python 3.11+ as the intended service account.

```sh
sudo -u www-data -- python3 -I -B tools/compatibility_probe.py \
    /scratch/incoming /scratch/archive /scratch/rejected /scratch/state
```

The standard-library probe tests contention, SQLite, no-replace rename,
anonymous copying, procfs links, collision refusal, hashes, timestamps and
directory sync. It prints modes, groups and optional getfacl output. Verify
the expected group and ACLs manually. A pass cannot certify power-loss
durability, a particular uploader or the actual production mounts.

## Configuration

Copy [config.example.toml](../config.example.toml) to a separate local file and
adapt the paths, categories and optional hooks. Select one file with
`--config PATH`, or use the first available file in this order:

1. `$XDG_CONFIG_HOME/re-collect/config.toml` (default `~/.config/re-collect/config.toml`)
2. `/etc/re-collect/config.toml`

An invalid selected file stops processing. Files are never merged. A nonempty
old user configuration directory blocks implicit fallback to the system file.
A nonempty old state directory blocks use of the corresponding default database.
Review the existing installation before proceeding.

Use absolute
storage paths without symlinks. Set three disjoint media roots and at least one
category. Use a dedicated database directory outside the media roots. The lock
path is always `import.lock` beside the database. One archive uses one database
and one lock. Independent databases cannot coordinate access to the same archive.

For user and custom configurations, omit `paths.database` and
`logging.error_file` to default to `$XDG_DATA_HOME/re-collect/index.sqlite3`
and `$XDG_STATE_HOME/re-collect/errors.log`. The XDG fallbacks are
`~/.local/share` and `~/.local/state`. System defaults are shown in the example.
Omitting the timezone loads historical rules from the system localtime file.
The example lists the default supported extensions and numeric settings.
Remove the hooks section and its entries to disable hooks. Hook commands are
argument arrays with an absolute executable path and an explicit unique ID.

Optional storage preflight accepts a `[storage_identity]` table with distinct
single-line tokens for any of `incoming`, `archive` and `rejected`. Each enabled
root requires a matching pre-provisioned `.re_collect.identity` file.
Write the configured token as UTF-8 with at most one trailing LF.
The importer never creates or repairs markers. No other marker name is
accepted. Scan checks only the incoming root and its configured marker. It creates no state directories,
locks, logs or databases. Filesystem reads may update access times.

### Configuration keys

| Section | Settings |
|---|---|
| paths | Required absolute incoming, archive and rejected paths. Optional database file. |
| import | timezone, readiness, min_file_age (120 s), stability_interval (5 s), min_year (1900), normalize_mtime (true), photo_extensions, video_extensions, uploader_temp_patterns (empty), cleanup_empty_dirs (false), cleanup_empty_dirs_min_age (86400 s). |
| categories.NAME | Required destination relative to the archive. One category may use the root marker ".". |
| storage_identity | Optional single-line incoming, archive and rejected tokens. |
| logging | level, error_file, max_bytes and backup_count. |
| hooks | timeout, retry_delays and optional post_import and post_run arrays. |

## Hooks

All commands are optional. Remove entries for commands you have not installed.
See [standalone hook examples](../hooks/README.md) for gallery and notification scripts.
Use unique case-sensitive IDs across both lists and absolute executable paths.
The importer passes each argument literally. No shell interpolation occurs.

```toml
[hooks]
retry_delays = [300, 900, 1800, 3600, 7200]
timeout = 300

[[hooks.post_import]]
id = "thumbsup"
command = ["/usr/local/bin/update-thumbsup", "/etc/thumbsup/gallery.json"]

[[hooks.post_import]]
id = "piwigo"
command = ["/usr/local/bin/update-piwigo", "/etc/re-collect/gallery.ssh", "gallery"]

[[hooks.post_run]]
id = "ntfy"
command = ["/usr/local/bin/re-collect-notify", "--config", "/etc/re-collect/ntfy.toml"]
timeout = 60
```

### Gallery updates

Each new archive publication, including undated and recovered publications,
advances the pending generation in the same transaction as archive recording.
Each eligible ID runs once at batch end for all its outstanding generations.
Duplicates and rejected files add no gallery work. Due retries run even
without new files. Each command is independent. A failed attempt returns
batch exit code 1 and leaves successful imports committed.

| State | Behavior |
|---|---|
| idle | No outstanding generation. |
| pending | The next run attempts the latest outstanding generation. |
| waiting | Wait until next_attempt, an absolute Unix time in seconds. |
| failed | Retry budget exhausted. Manual intervention required. |
| inactive | Removed ID. Its history is retained. |
| conflict | Existing gallery ID has conflicting configuration. Restore it or reconcile offline. |

A successful command completes the attempted generation and clears failures.
On failure the scheduler uses the next configured delay. Supply up to five
positive delays in seconds. The defaults allow one initial attempt
and five retries after 5, 15, 30, 60 and 120 minutes respectively. An empty
list suspends immediately on failure. New media never clears failures,
shortens backoff or reactivates a suspended ID. Changing delays preserves
an existing deadline. A suspended ID alone does not fail a later batch.

```sh
python3 -m re_collect --config config.toml hooks status --json
python3 -m re_collect --config config.toml hooks retry thumbsup
python3 -m re_collect --config config.toml hooks retry --json
```

Status reads an existing database without taking the writer lock. It checks
both recorded hook generations and command fingerprints in unfinished
recovery records. A conflict returns exit code 1 even before the first
gallery update has been queued. Manual retry bypasses backoff and resets
the selected pending IDs for a fresh attempt and retry budget. It never scans incoming. With no ID it applies
to all configured galleries with outstanding work. A new ID starts with
future publications. Restoring an old ID with identical argv restores its
history. Use a new ID for a different command. Never edit live SQLite state.

Gallery commands **must be idempotent**. A process crash after external
success but before the SQLite commit can repeat the command. Interrupted
attempts remain pending. Use trusted foreground commands that do not
daemonize, modify managed media or state, or call the importer recursively.
The command inherits the existing lock descriptor to prevent overlapping
work if the importer dies. A descendant retaining it can delay future runs.
Do not manipulate the lock. An abrupt importer death can leave a command
running without timeout supervision. Check for surviving children before
intervening. On normal timeout or shutdown the importer sends SIGTERM to
the group and allows five seconds before SIGKILL. Processes that escape
the group cannot be controlled this way. Child stdout and stderr are
discarded. Keep secrets outside argv and protect scripts and their environment.

### Notifications

Each post_run command receives one UTF-8 JSON document on stdin after
gallery processing. It contains the CLI batch report including `files`,
`counts`, `hooks` (attempted ID, generation, result and error, with failure
count and deadline when recorded), `suspended` IDs and any global error.
A result of `unconfirmed` means recording the external outcome failed.
Treat paths and error messages as untrusted and potentially private.

Every completed live import sends its report, including empty, deferred-only and
waiting-only runs. Manual hook retry sends a report for attempts or errors.
External handlers choose which reports to forward and how often.

The top-level `warnings` array is empty or contains an aggregate with
`code = "stale_ignored_uploads"`, `file_count`, `oldest_age_seconds` and
`by_reason` counts. In `[import]`, `stale_ignored_age` defaults to 86400
seconds; set it to zero to disable these warnings. Discovery compares file mtime
with scan start time, including the threshold itself. It counts regular hidden
files and visible regular files matching uploader patterns in configured incoming
categories. Hidden names take precedence over pattern matches. Reserved entries,
symlinks and contents of excluded directories do not contribute. A file still
present on a later run can be reported again. Warnings leave file outcomes and
exit status unchanged.

Read-only commands, dry-run and reindex never send notifications.
After a global failure delivery requires safe startup and an intact lock
binding. The importer skips delivery on shutdown or unsafe startup.
Delivery is best effort. Each notification has its own timeout (default
60 seconds including stdin delivery). Delivery failures are logged without
changing the report, import exit code or gallery scheduling. There is no
notification queue or automatic retry.

[hooks/post_run/preview.py](../hooks/post_run/preview.py) previews a summary without
sending anything. To test the consumer with a synthetic report, run

```sh
echo '{"command":"run","exit_code":0,"counts":{"imported":2},"hooks":[]}' | python3 hooks/post_run/preview.py
```

Replace the preview output with your own delivery mechanism in a trusted
external script and point the command at its installed path. See [independent service failure alerts](#independent-service-failure-alerts)
for optional systemd integration.

## systemd operation

Both scopes use the same job and failure templates under systemd/. System
jobs set User and Group and drop the capability bounding set. User jobs
run as the current user. Both use UMask=0007 and NoNewPrivileges=yes.
They retain the configured filesystems, network for external commands
and /proc/self/fd. Additional sandboxing must be tested with actual mounts,
ExifTool and hooks. In particular, hiding procfs or substituting bind mounts
inside storage roots can break safe publication.

- re-collect.timer schedules re-collect.service every five minutes.
- re-collect-reindex.timer schedules re-collect-reindex.service weekly
  on Monday at 00:02:30 in the manager calendar timezone, between import ticks. It uses incremental
  reindex. Its helper waits 300 seconds and tries again only on exit 3.
  No database lock is held during the wait.
  A continuously busy writer can still starve the weekly job. Inspect
  the journal and schedule an idle maintenance window if necessary. Other outcomes return immediately.
- Both calendar timers are persistent. A missed activation can run immediately
  on startup. A running oneshot is not started twice. The shared database
  lock serializes independent import, hook and index writers.
- SuccessExitStatus accepts 3, 130, 143, SIGINT and SIGTERM. Ordinary
  contention and graceful stops do not invoke failure handling. A real error
  still fails the unit. TimeoutStartSec=infinity allows long oneshots.
  RuntimeMaxSec is unsuitable for limiting oneshot startup and is omitted.
- KillMode=control-group targets the service and its descendants. On a
  normal stop the importer can finish an active transfer. After an abnormal
  main-process exit systemd can remove surviving hook processes in the
  service cgroup, allowing inherited locks to close. TimeoutStopSec=30min
  allows a long shutdown before forced termination. Increase it using
  systemctl edit for slower storage. A forced kill requires normal recovery.
  Processes outside the cgroup and uninterruptible kernel I/O need separate
  diagnosis. Manual runs have no systemd cleanup.

### Independent service failure alerts

To opt in, install a trusted foreground executable that accepts the failing
unit name as its sole argument, then add the --on-failure installation option.

~~~sh
sudo ./install.sh --system --service-user www-data --service-group www-data \
  --systemd --on-failure /usr/local/bin/re-collect-service-alert
~~~

Both jobs then reference re-collect-failure@%n.service. This separate
oneshot runs as the service account with a 60-second start timeout, no stdin,
no importer, no database or lock dependency and no OnFailure of its own.
It can handle a missing executable, invalid configuration or fatal crash
even when no JSON exists. Keep it independent of the media mounts. Supply
credentials outside unit arguments. The handler's stdout and stderr are
discarded. Check its unit status for delivery failures.

post_run carries detailed batch data. OnFailure reports service failure.
A partial import or unsuccessful gallery command can produce both. Enable
service alerts only when needed. A shared external receiver can correlate
by unit and time or use MONITOR_EXIT_STATUS and MONITOR_SERVICE_RESULT when
available to prioritize startup failures, crashes and timeouts. Avoid blindly
discarding exit 1, which can occur before any report exists. OnFailure does
not report every skipped condition or dependency failure. No provider is
configured by the installer.

## Debian 12 in an unprivileged Incus container

Example only. The existing account is www-data:www-data. Use a dedicated
account instead if other same-UID applications cannot be trusted. Verify
the container's UID and GID maps separately using id, /proc/self/uid_map
and /proc/self/gid_map. For example, a host identity 1000 can be mapped to
container identity 33 with an authorized Incus mapping of both IDs. These
numbers are site-specific. Verify host backing ownership and subordinate ID
allocations before changing any mapping. Do not repair mismatches with a
recursive chown or ACL rewrite.

| Role | Example container path |
|---|---|
| Incoming | /mnt/incoming |
| Archive | /mnt/memories |
| Rejected | /mnt/rejected |
| Config | /etc/re-collect/config.toml |
| SQLite | /var/lib/re-collect/index.sqlite3 |
| Errors | /var/log/re-collect/errors.log |

Setgid on the parent normally propagates its group and setgid to new
subdirectories. With ordinary creation modes and UMask=0007, expected
media file and setgid directory modes are 0660 and 2770. A default ACL
changes mode derivation and the effective ACL mask. Check group membership,
parent traversal, actual modes and getfacl output on disposable creations.
The private processing and state directories must remain protected.
No extra capability or privileged container is required on compatible storage.

### Mount dependencies and activation

Use the [deployment checklist](../DEPLOYMENT.md) for backup, validation,
activation and rollback. For system jobs whose storage is mounted by
systemd, consider the same drop-in on `re-collect.service` and
`re-collect-reindex.service`. Use mountpoint assertions only for paths
that are actual mountpoints.

~~~ini
[Unit]
RequiresMountsFor=/mnt/incoming /mnt/memories /mnt/rejected
AssertPathIsMountPoint=/mnt/incoming
AssertPathIsMountPoint=/mnt/memories
AssertPathIsMountPoint=/mnt/rejected
~~~

For Incus-provided mounts check container startup ordering separately.
Verify identity tokens before writes. Keep the failure handler independent
of these mounts. For user units use `systemctl --user` and `journalctl --user`
without sudo. Unattended timers require a running user manager. Arrange
lingering separately if permitted by local policy.

## Logging and troubleshooting

The console defaults to INFO on stderr. logging.level controls verbosity.
The rotating WARNING+ log defaults to 5242880 bytes and five backups.
Reserve its entire namespace. Read-only commands do not write it. Check
the journal for failures before the log becomes available.

| Symptom | First action |
|---|---|
| Busy writer, exit 3 | Check running services and surviving hook processes. Never delete import.lock. |
| Missing storage or changed identity | Stop jobs and verify mounts, tokens, permissions and the offline snapshot. |
| ExifTool missing or analysis errors | Verify PATH under the actual account and inspect the affected files. |
| No space or failed fsync | Check quota, inodes and storage health. Preserve claims and follow offline recovery. |
| No gallery update | Inspect hooks status, next_attempt and suspended IDs. |
| Missing notification | Check handler permissions, timeout and journal. Delivery has no replay queue. |

## Upgrades and uninstallation

**Moving from v0.1.0 requires a clean reinstall.** The installer
refuses incompatible files, units and state in the selected prefixes
before writing. It provides no automatic migration or aliases. Check
custom paths and external schedulers separately. With the original
version, resolve unfinished imports and outstanding gallery work,
including suspended or inactive IDs, before retiring it. Stop on any
uncertainty. Preserve configuration, the complete database directory
including the lock and sidecars, logs, media and permissions in a verified
offline backup. Use the uninstaller that came with the old version.
A new index cannot reconstruct recovery records or hook history. Never change stored bindings or command fingerprints to force reuse.

**Upgrading from v0.2.0 to v0.3.0 uses the same layout and SQLite schema 1.** Stop both timers and wait for active jobs
and manual writers to finish.
Take a consistent [offline backup](#offline-recovery-procedure). Run the
same installation command from the verified new source distribution or trusted checkout, using the
original scope and paths. Repeated installs
retain the integration settings and handler when omitted. Each managed
file is replaced atomically. A checksum manifest accepts both versions
during an interrupted upgrade. Repeat installation before restarting any
service. Keep jobs stopped until the entire upgrade has completed.
The installer and uninstaller take nonblocking exclusive locks on any
existing default and configured database locks without creating missing
ones. Maintenance stops before writes if a writer is busy or if the existing
configuration cannot identify the database lock. Other explicit configurations and writers starting
before the first lock exists require administrative coordination.
Use the original user configuration and data prefixes.
Preserve local changes separately in systemd drop-ins. The installer refuses
unmanaged collisions, modified managed files, symlinks and hard-linked targets.
Keep the installation tree private from untrusted writers during maintenance.
Review changes in config.example.toml manually. Reload systemd, check status
and run a preview before reactivating timers.

To uninstall system mode, first disable the optional timers if installed
and allow active services to finish. Run these steps from the checkout.

~~~sh
sudo systemctl disable --now re-collect.timer re-collect-reindex.timer
sudo ./uninstall.sh --system
sudo systemctl daemon-reload
~~~

For user mode run ./uninstall.sh --user with the original XDG settings and
use systemctl --user for manager steps. Skip manager commands for CLI-only
installs. Reinstall after uninstall to drop optional integration settings.
Only manifest-listed managed files and their manifest are removed. Live
configuration, state, persistent lock, log files, media, external scripts,
drop-ins and directories remain. No automatic data purge is provided.

## Tests

```sh
python3 -B -W error -m unittest discover -v
```

### Slow hardware

Run from the extracted source tree as an unprivileged user. The test harness
reads `RE_COLLECT_TEST_TIMEOUT_SCALE` once at startup. The default is 1.
Use a finite multiplier of at least 1, for example 10 on slow storage.

~~~sh
RE_COLLECT_TEST_TIMEOUT_SCALE=10 python3 -B -W error -m unittest discover -v
~~~

To repeat the three process and crash-recovery checks separately, run

~~~sh
RE_COLLECT_TEST_TIMEOUT_SCALE=10 python3 -B -W error -m unittest -v \
  tests.test_deployment.DeploymentTests.test_inherited_lock_after_abnormal_exit \
  tests.test_hooks.HookTests.test_interrupt_running_hook_keeps_pending_and_serializes_retry \
  tests.test_final_audit.SafetyTests.test_completed_restart_keeps_evidence_for_missing_or_changed_file
~~~

The multiplier extends subprocess deadlines, marker waits, synthetic child
lifetimes and cleanup budgets. Marker polling stays responsive. A 15-second
crash-injection timeout becomes 150 seconds at scale 10. Tests that deliberately
exercise timeouts may take longer. The setting does not affect the installed
CLI, upload readiness, deployment services, hook scheduling or production
timeouts. Keep it out of the service environment.

Runtime Python dependencies are standard library only. Integration tests use
ExifTool and optional ImageMagick (convert) and FFmpeg to generate real media in
temporary directories. Missing test tools produce explicit skips. The deployment tests use isolated staging roots. They check rendered system
and user units with systemd-analyze when available, without activating timers.
They exercise Linux subprocesses and locks outside a running service manager.
Actual cgroup cleanup, timer delivery, mount ordering and OnFailure dispatch
must be verified separately on an isolated deployment.

### CI verification

The CI workflow runs on every push, pull request and manual dispatch.
Documentation and LICENSE are release inputs. The following commands run
the two parts of the unittest suite with warnings treated as errors.
An empty suite or any skipped test fails its job.

~~~sh
RE_COLLECT_TEST_TIMEOUT_SCALE=2 python3 -B -W error -m tests.ci runtime
python3 -B -W error -m tests.ci packages
~~~

The runtime job runs on Python 3.11, 3.12, 3.13 and 3.14. It includes the
portable builder input tests. Provide ExifTool, ImageMagick, FFmpeg, ACL
tools, timezone data, systemd-analyze, writable /dev/shm and a separate
temporary filesystem supporting hard links, ACLs and inode reuse.
The packages job runs the canonical build tests below. Ordinary local
unittest discovery reports skips when prerequisites are missing.

## Reproducible release builds

The release builder targets **Debian 12 amd64**. Runtime support for Python
3.11–3.14 is tested separately. The verified build host ran Debian 12.15
with the following Debian packages.

| Component | Version | Debian package revision |
|---|---|---|
| CPython | 3.11.2 | python3.11 3.11.2-6+deb12u9 |
| setuptools | 66.1.1 | python3-setuptools 66.1.1-1+deb12u2 |
| wheel | 0.38.4 | python3-wheel 0.38.4-2 |
| zlib | 1.2.13 | zlib1g 1:1.2.13.dfsg-1+deb12u1 |

Provision python3-setuptools and python3-wheel in advance. Installation
tests require python3-venv, pip 23.0.1, python3-wheel-whl and ExifTool.
The sdist test installs wheel 0.38.4 from /usr/share/python-wheels in a
fresh virtual environment. Set RE_COLLECT_TEST_WHEEL_DIR to a local
directory containing that Debian wheel when using extracted packages.
The builder checks the OS major
version, architecture and component versions above at runtime. Debian package
revisions record the tested environment. GitHub CI also produced byte-identical
artifacts with zlib1g 1:1.2.13.dfsg-1 (zlib 1.2.13). Byte identity across other
toolchains or compression libraries has not been established.

Run from a trusted, clean checkout without concurrent source edits. The only
version declaration is `__version__` in `re_collect/__init__.py`. Setuptools
reads that attribute. The builder checks the CLI and package metadata.
For a release, pass the actual tag via `--tag vX.Y.Z`. A GitHub tag ref in
`GITHUB_REF` is checked automatically. Verify the commit separately.

The offline builder snapshots the exact files listed in `tools/build_release.py`.
Update the list when project files change. Extra inputs, links and special files
are rejected. Local development documents, caches, build output and repository
infrastructure listed as exclusions stay out of both packages. Optional hook
examples are included in the sdist only and are not installed automatically. The sdist adds
PKG-INFO from the wheel metadata. Its sorted USTAR entries use numeric owners
0/0, empty owner names, modes 0644 or 0755 and timestamp 946684800. Gzip uses
level 9, the same timestamp and no original filename. Wheel entries use
2000-01-01 00:00:00, mode 0644 and deterministic ordering.

Use an existing trusted parent directory and a **new output name**. The builder
writes both archives and GNU-format SHA256SUMS in a private sibling directory
and publishes them together with Linux `renameat2(RENAME_NOREPLACE)`. Even an
empty output directory blocks publication. Errors clean up the staging directory.
A forced kill can leave a hidden staging directory. Never use it as a release.

~~~sh
work=$(mktemp -d)
python3 -B -W error -m unittest -v tests.test_build_release
python3 -I -B tools/build_release.py "$work/first"
(cd "$work/first" && sha256sum -c SHA256SUMS)
tar -xzf "$work"/first/*.tar.gz -C "$work"
(umask 077 && python3 -I -B "$work"/re_collect-*/tools/build_release.py "$work/second")
diff -r "$work/first" "$work/second"
~~~

The canonical tests inspect both archives before extraction, including file
bytes, permissions, metadata, LICENSE and wheel RECORD. They rebuild from the
sdist with changed paths, mtimes and umask and install both formats offline in
separate virtual environments. They run pip check and exercise install.sh
from the verified sdist with a disposable user staging root. Check for
skipped tests on other systems.
Publish only the verified archives and SHA256SUMS after explicit approval.
Checksums establish integrity. Verify the source of the checksums separately.

## License

re.collect is distributed under the [MIT License](../LICENSE).
