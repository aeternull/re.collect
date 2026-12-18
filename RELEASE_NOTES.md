# re.collect release notes

## 0.3.0

Configured `post_run` commands now receive the JSON report after every safely completed live import, including empty and deferred-only runs. Apply notification filtering and rate limiting in the external handler. Reports can include aggregate warnings for stale ignored uploads.

Hidden incoming entries are left untouched. Empty upload subdirectory cleanup is opt-in. Dated archive directory and filename templates apply to new imports. Reindex reports phase progress through the logger.

Recovery accepts historical naming defaults for late-stage intents. Both reindex modes stop on recorded durability incidents. Before installation or removal, correct an unreadable or malformed configuration or an invalid database path so the writer lock can be identified.

**Upgrading from v0.2.0.** The installation layout and SQLite schema 1 are unchanged. Stop timers and writers, take a consistent offline backup, then repeat the original installation command in the same scope from the verified v0.3.0 source. Keep the existing configuration, database and lock. See the [upgrade procedure](docs/USER_GUIDE.md#upgrades-and-uninstallation) before restarting jobs.

## 0.2.0

This update changes installation paths and release packaging. The CLI
remains `re.collect`. The archive layout, media verification rules and
SQLite schema 1 stay the same.

**Upgrading from v0.1.0 requires a clean reinstall.** There is no automatic
migration. Stop uploads and scheduled jobs. Resolve unfinished imports and
pending gallery work with the original version before retiring it. Preserve
media, configuration, logs and the complete state directory, including
SQLite sidecars and `import.lock`, in a verified offline backup. Reindexing
cannot restore recovery records or hook history. Review the
[upgrade limits](docs/USER_GUIDE.md#upgrades-and-uninstallation) and
[deployment checklist](DEPLOYMENT.md) before enabling writes.

### Installation changes

- The Python distribution, Linux and XDG directories and systemd units use
  `re-collect`. Check service overrides, custom paths and external schedulers.
  The offline installer refuses incompatible layouts before writing.
- The Python package and release archive prefix remain `re_collect`.
  Storage identity checks now require `.re_collect.identity` on enabled roots.
  Publication temporaries use `.re_collect-<id>.tmp`. Never rename or delete
  recovery files to bypass a check.

### Build and verification

The CLI, package metadata and release filenames share one version source.
The offline builder creates a deterministic sdist, wheel and `SHA256SUMS`
and publishes the complete set atomically to a new directory. CI tests
Python 3.11–3.14, checks release tags, verifies archive contents and
compares an independent rebuild from the sdist byte for byte. It exercises
both package formats and the bundled installer. See the
[verified build environment](docs/USER_GUIDE.md#reproducible-release-builds).

## 0.1.0 — Initial release

This first release imports uploaded photos and videos into a chronological
Linux archive. It preserves media bytes and embedded metadata, detects actual
formats, corrects extensions and separates undated and rejected files.

### Before your first import

1. Install Python 3.11 or later with SQLite 3.33+, timezone data and ExifTool.
   Debian 12 with Python 3.11 and Debian 13 with Python 3.13 have been exercised.
2. Verify the downloaded file against the trusted SHA256SUMS for this release.
   Use re_collect-0.1.0.tar.gz for the installer, example configuration,
   storage probe, tests and optional systemd units. The wheel contains the
   Python package and CLI only.
3. Follow the [deployment checklist](https://github.com/aeternull/re.collect/blob/v0.1.0/DEPLOYMENT.md). Back up all storage roots,
   verify mount identities and run the probe as the service account. Check
   permissions and replace or remove example hooks before enabling imports.
4. Use one database and lock per archive. Run reindex, check and run --dry-run
   with the same configuration. Review the results before running a live import.

**A live run removes successfully archived sources and verified incoming
duplicates.** Deduplication uses SHA-256 within each category. Publication
uses an independently verified copy and persistent recovery records. Stop
and inspect uncertain storage failures using the [recovery procedure](https://github.com/aeternull/re.collect/blob/v0.1.0/docs/USER_GUIDE.md#offline-recovery-procedure).

### Operating limits

- Give the importer exclusive write access to its private directories. Other
  applications may read the archive during import and recovery. Reindex after
  manual changes to avoid missing duplicates.
- Stable readiness cannot detect every paused writer. Use atomic readiness
  only when uploaders close files before publishing their final names.
- Gallery update commands can be retried after a crash and must be idempotent.
  Optional JSON notifications are independent and best effort.
- Linux filesystem capabilities vary by mount. Validate each deployment before
  enabling timers. Never delete import.lock during routine operation.

See the [changelog](https://github.com/aeternull/re.collect/blob/v0.1.0/CHANGELOG.md) and [operator guide](https://github.com/aeternull/re.collect/blob/v0.1.0/docs/USER_GUIDE.md).
