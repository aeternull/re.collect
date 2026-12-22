# re.collect

**Collect. Organize. Preserve.**

[![CI](https://github.com/aeternull/re.collect/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/aeternull/re.collect/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/aeternull/re.collect)](https://github.com/aeternull/re.collect/releases)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)](#requirements)
[![Linux](https://img.shields.io/badge/platform-Linux-333333)](#requirements)
[![MIT](https://img.shields.io/badge/license-MIT-2EA44F)](LICENSE)

**A reliable, self-hosted media archive importer.**

Over the years, photos and videos accumulate across phones, computers and
backup folders. Different filenames, duplicate copies and inconsistent dates
make a personal media archive increasingly difficult to maintain.

re.collect brings uploaded media into a chronological archive on your Linux
server without rewriting the original media bytes. Keep using your favorite
upload tools and gallery, and browse the archive with a regular file manager.

[Quick start](#quick-start) · [User guide](docs/USER_GUIDE.md) · [Deployment checklist](DEPLOYMENT.md)

> [!WARNING]
> A live `run` moves ready files out of the incoming folder and removes
> incoming duplicates after verifying the archived copy. Back up your files
> and review `run --dry-run` before your first live import.

## How it works

```mermaid
flowchart LR
    A[Incoming files] --> B[Check readiness]
    B -->|Ready| C[Identify format and date]
    C -->|Supported| D{Verified duplicate?}
    C -->|Rejected| E[Rejected folder]
    D -->|No| F[Copy, verify and publish]
    F --> G[Archive]
    D -->|Yes| H[Keep archived copy]
```

- **Automatic organization.** Read capture dates from metadata, then try
  recognized filenames. Keep undated media in a separate folder.
- **Original media bytes.** Correct misleading extensions without rewriting
  embedded metadata or transcoding video.
- **Category-wide deduplication.** Check SHA-256 matches across uploaders
  and years. Separate categories can keep independent copies.
- **Verified storage.** Read back each new copy before publication and
  avoid overwriting existing files. Persistent records support crash recovery.
- **Flexible operation.** Run manually, schedule with systemd or use JSON
  reports in your own scripts.

## Example archive

Alice and Bob upload identical JPEGs to the same `memories` category.
Neither copy has a capture date in its metadata. Alice’s filename supplies
the date. The PNG has no known date.

**Before import**

```text
incoming/
├── alice/memories/
│   ├── trip/IMG_20240518_142300.jpg
│   ├── drawing.png
│   └── empty.jpg
└── bob/memories/
    └── copy.jpg
```

**After a live import in 2026**

```text
archive/
├── 2024/05/2024-05-18_14-23-00.jpg
└── unsorted/2026/drawing.png

rejected/
└── alice/memories/empty.jpg
```

The JPEG appears once. The undated PNG keeps its name under the import
year. The empty file retains its original path in the rejected folder.

## Requirements

- Linux with Python 3.11+, SQLite 3.33+, timezone data and ExifTool.
- Storage supporting the required Linux operations, including `flock`,
  `renameat2`, `O_TMPFILE`, hard links and directory sync. Run the probe below.
- One database and one persistent lock per archive. Keep other applications
  from writing to the archive during import and recovery.

The importer uses the Python standard library and external ExifTool.
The core CLI runs without root or systemd. The offline installer uses
`/usr/bin/python3`. See [storage requirements](docs/USER_GUIDE.md#trust-and-filesystem-boundaries)
for mount, permission and uploader constraints.

## Quick start

Use a fresh user installation and a disposable archive. Run these commands
in one shell as a regular user. Stop if any step fails.

### 1. Install

On Debian, install missing prerequisites with
`sudo apt install python3 tzdata libimage-exiftool-perl`. From the root of
a trusted checkout or extracted source distribution, run

```sh
./install.sh --user
cli="$HOME/.local/bin/re.collect"
"$cli" --version
```

The installer writes an example configuration and starts no services.
Upgrading from v0.2.0 uses the existing installation layout. Moving from
v0.1.0 requires a clean reinstall. Review
[data preservation and upgrade limits](docs/USER_GUIDE.md#upgrades-and-uninstallation)
before changing an existing installation.

### 2. Configure a practice archive

This example keeps all media, logs and state under a fresh temporary directory.
Use only disposable copies here.

```sh
demo=$(mktemp -d /tmp/re-collect.XXXXXXXX)
mkdir -p "${demo:?}/incoming/alice/memories" "$demo/archive" "$demo/rejected" "$demo/state"
cfg="$demo/config.toml"
cat > "$cfg" <<EOF_CONFIG
[paths]
incoming = "$demo/incoming"
archive = "$demo/archive"
rejected = "$demo/rejected"
database = "$demo/state/index.sqlite3"

[import]
timezone = "UTC"

[categories.memories]
destination = "."

[logging]
error_file = "$demo/logs/errors.log"
EOF_CONFIG
```

### 3. Check storage compatibility

Run the probe as the account that will import files. For production, repeat
it on separate scratch directories matching each real filesystem and ACL policy.

```sh
mkdir "$demo/probe"
python3 -I -B "$HOME/.local/libexec/re-collect/compatibility_probe.py" \
  "$demo/probe" "$demo/probe" "$demo/probe" "$demo/probe"
```

### 4. Index and preview

Copy a test photo into `$demo/incoming/alice/memories/`. By default a file
must be at least 120 seconds old and remain unchanged for five seconds.
If the file is deferred, repeat the preview later.

```sh
"$cli" --config "$cfg" reindex
"$cli" --config "$cfg" check
"$cli" --config "$cfg" scan
"$cli" --config "$cfg" run --dry-run
```

`reindex` writes the SQLite index. The preview shows the planned
destination and leaves your media in place.
Before using real files, review the [example configuration](config.example.toml),
remove unused example hooks and follow the [deployment checklist](DEPLOYMENT.md).

## CLI essentials

Use `re.collect --config /path/to/config.toml <command>`. Add `--json` for scripts.

| Command | Purpose |
|---|---|
| `scan` | Inspect incoming files and capture dates. |
| `run --dry-run` | Preview destinations and duplicates. |
| `run` | Recover interrupted work, import files and run due hooks. |
| `info` | Show archive statistics and operational state. |
| `check` | Compare the archive with its index. |
| `reindex` | Refresh the index after manual archive changes. |
| `reindex --full` | Recompute all indexed media hashes. |
| `hooks status` | Inspect pending updates and conflicts. |
| `hooks retry` | Retry pending gallery updates. |

## Integrations

Use a `post_import` command to synchronize **Piwigo**, rebuild a **Thumbsup**
gallery or update another media catalog. Supply your own script and make it
safe to retry. Gallery updates have a persistent retry schedule.

Optional `post_run` commands receive a JSON report on standard input for
every completed live import, including empty runs. External scripts can deliver email, ntfy or Telegram messages.
Delivery is best effort and independent of gallery retries.
See [optional hook examples](hooks/README.md) for independent Thumbsup, Piwigo
and ntfy scripts.

## Documentation

[Full user guide](docs/USER_GUIDE.md) · [Hooks](docs/USER_GUIDE.md#hooks) ·
[systemd](docs/USER_GUIDE.md#systemd-operation) · [Recovery](docs/USER_GUIDE.md#offline-recovery-procedure) ·
[Release notes](RELEASE_NOTES.md) · [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
