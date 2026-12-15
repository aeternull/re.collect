# re.collect changelog

## 0.1.0 — Initial release

- Import photos and videos on Linux using Python 3.11+, SQLite 3.33+ and ExifTool.
- Discover dynamic uploaders and configured categories with stable or atomic readiness.
- Resolve capture dates from metadata and strict filenames with timezone handling.
- Preserve original media bytes, correct extensions and separate undated and rejected files.
- Verify category-wide SHA-256 duplicates and support incremental or full SQLite indexing.
- Protect publication and source removal with a shared lock, durable operation records,
  independent copy verification and restart recovery.
- Provide read-only analysis, dry-run planning, consistency checks and JSON reports.
- Report controlled shutdown signals and hook conflicts in unfinished operations.
- Schedule persistent gallery updates and optional independent external notifications.
- Support system and user installation, optional systemd timers, service failure alerts,
  a standalone storage probe and offline recovery procedures.

Review [deployment checks](DEPLOYMENT.md) before enabling writes. Storage-specific
validation and live service-manager testing are required on the target installation.
