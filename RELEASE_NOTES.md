# re.collect 0.1.0

This first release imports uploaded photos and videos into a chronological
Linux archive. It preserves media bytes and embedded metadata, detects actual
formats, corrects extensions and separates undated and rejected files.

## Before your first import

1. Install Python 3.11 or later with SQLite 3.33+, timezone data and ExifTool.
   Debian 12 with Python 3.11 and Debian 13 with Python 3.13 have been exercised.
2. Verify the downloaded file against the trusted SHA256SUMS for this release.
   Use re_collect-0.1.0.tar.gz for the installer, example configuration,
   storage probe, tests and optional systemd units. The wheel contains the
   Python package and CLI only.
3. Follow the [deployment checklist](DEPLOYMENT.md). Back up all storage roots,
   verify mount identities and run the probe as the service account. Check
   permissions and replace or remove example hooks before enabling imports.
4. Use one database and lock per archive. Run reindex, check and run --dry-run
   with the same configuration. Review the results before running a live import.

**A live run removes successfully archived sources and verified incoming
duplicates.** Deduplication uses SHA-256 within each category. Publication
uses an independently verified copy and persistent recovery records. Stop
and inspect uncertain storage failures using the [recovery procedure](docs/USER_GUIDE.md#offline-recovery-procedure).

## Operating limits

- Give the importer exclusive write access to its private directories. Other
  applications may read the archive during import and recovery. Reindex after
  manual changes to avoid missing duplicates.
- Stable readiness cannot detect every paused writer. Use atomic readiness
  only when uploaders close files before publishing their final names.
- Gallery update commands can be retried after a crash and must be idempotent.
  Optional JSON notifications are independent and best effort.
- Linux filesystem capabilities vary by mount. Validate each deployment before
  enabling timers. Never delete import.lock during routine operation.

See the [changelog](CHANGELOG.md) and [operator guide](docs/USER_GUIDE.md).
