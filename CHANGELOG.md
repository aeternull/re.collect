# re.collect changelog

## Unreleased

- Add independently installed gallery and notification hook examples to the source distribution.

## 0.3.0

- Ignore hidden incoming entries and optionally remove aged empty upload subdirectories.
- Report archive indexing progress and support configurable dated archive paths for new imports.
- Report stale ignored uploads in aggregate. Configured post-run handlers receive JSON after every safely completed live import, including empty runs.
- Restore late-stage legacy recovery, block reindex during unresolved durability incidents and stop deployment maintenance when the writer lock cannot be identified.

## 0.2.0

- Standardize system and XDG directories, systemd units and internal storage markers while retaining the `re.collect` CLI.
- Reject incompatible legacy installations rather than automatically migrating operational state.
- Use one authoritative package version and the `re-collect` distribution name.
- Build deterministic source archives and wheels with controlled contents and atomic output publication.
- Verify Python 3.11–3.14, artifact metadata, checksums, independent reconstruction and offline installation in CI.

Existing 0.1.0 installations require a clean reinstallation with configuration and data preserved. Automatic migration is not supported.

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
