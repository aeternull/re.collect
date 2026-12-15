"""SQLite schema and access under a pinned, trusted state directory."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
import sqlite3
import stat
from typing import Iterator
from urllib.parse import quote_from_bytes

from .config import Config, ROOTS
from .filesystem import check_mounts, directory, read_regular
from .locking import exclusive, sync_directory

VERSION = 1
SCHEMA = (
    "CREATE TABLE settings (binding TEXT NOT NULL, initialized INTEGER NOT NULL)",
    """CREATE TABLE archive_files (
        category TEXT NOT NULL, path BLOB NOT NULL, digest BLOB NOT NULL,
        device TEXT NOT NULL, inode TEXT NOT NULL, size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
        PRIMARY KEY(category, path)) WITHOUT ROWID""",
    "CREATE INDEX by_digest ON archive_files(category, digest)",
    "CREATE TABLE recovery_intents (id TEXT PRIMARY KEY, state TEXT NOT NULL, payload BLOB NOT NULL)",
    """CREATE TABLE hook_state (
        id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, pending INTEGER NOT NULL DEFAULT 0,
        completed INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
        next_attempt INTEGER, failed INTEGER NOT NULL DEFAULT 0)""",
)


class StateError(Exception):
    pass


class Connection(sqlite3.Connection):
    lock_fd: int | None = None
    opened: os.stat_result

    def check_paths(self, cfg: Config) -> None:
        with directory(cfg.database.parent) as parent:
            for path, expected in ((cfg.database, self.opened),
                                   (cfg.lock, os.fstat(self.lock_fd) if self.lock_fd is not None else None)):
                if expected is not None:
                    entry = _entry(parent, path.name)
                    if entry is None or not os.path.samestat(entry, expected):
                        raise StateError(f"Replaced control file: {path}")


def binding(cfg: Config, *, archive_only: bool = False) -> str:
    if archive_only:
        check_mounts(cfg.archive)
    else:
        check_mounts(cfg.archive, cfg.incoming, cfg.rejected, cfg.database.parent)
    values = {"database": str(cfg.database),
              "categories": {k: str(v) for k, v in cfg.categories.items()}}
    for key in ROOTS:
        if archive_only and key != "archive":
            continue
        root = getattr(cfg, key)
        with directory(root) as fd:
            info = os.fstat(fd)
        token = cfg.storage_identity.get(key)
        if token:
            raw = token.encode()
            if read_regular(root / ".re.collect.identity", len(raw)+2) not in (raw, raw+b'\n'):
                raise StateError(f"Storage identity mismatch for {key}")
        values[key] = [str(root), info.st_dev, info.st_ino,
                       hashlib.sha256(token.encode()).hexdigest() if token else None]
    return json.dumps(values, sort_keys=True)


def verify_binding(db: sqlite3.Connection, cfg: Config, *, archive_only: bool = False) -> None:
    saved = json.loads(db.execute("SELECT binding FROM settings").fetchone()[0])
    current = json.loads(binding(cfg, archive_only=archive_only))
    changed = [key for key in current if saved.get(key) != current[key]]
    if changed:
        raise StateError("Storage binding changed: " + ", ".join(changed))


def _entry(parent: int, name: str) -> os.stat_result | None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StateError(f"Unsafe SQLite file: {name}")
    return info


def _initialize(db: sqlite3.Connection, cfg: Config) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO settings VALUES (?, 0)", (binding(cfg),))
        db.execute("PRAGMA user_version=1")


def _check_schema(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version != VERSION:
        raise StateError(f"Unsupported database schema version {version}")
    definitions = {sql for sql, in db.execute(
        "SELECT sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'")}
    if definitions != set(SCHEMA):
        raise StateError("Unexpected database schema")
    rows = db.execute("SELECT binding, initialized FROM settings").fetchall()
    if (len(rows) != 1 or rows[0][1] not in (0, 1) or not isinstance(rows[0][0], str)
            or not isinstance(json.loads(rows[0][0]), dict)):
        raise StateError("Invalid database settings")


@contextmanager
def _connect(cfg: Config, *, writable: bool, fresh: bool = False,
             lock_fd: int | None = None) -> Iterator[Connection]:
    path = cfg.database
    check_mounts(path.parent)
    with directory(path.parent) as parent:
        if writable:
            if lock_fd is None or not os.path.samestat(
                    os.fstat(lock_fd), os.stat(cfg.lock.name, dir_fd=parent, follow_symlinks=False)):
                raise StateError("Writer lock changed")
        info = _entry(parent, path.name)
        for suffix in ("-wal", "-shm", "-journal"):
            if _entry(parent, path.name + suffix) and (
                    suffix != "-journal" or not writable or info is None):
                raise StateError("SQLite sidecar present, inspect or recover under lock")
        if info is None:
            if not writable:
                raise FileNotFoundError(f"Missing database: {path}")
            if not fresh:
                raise StateError("Missing database beside import.lock: interrupted first use or lost state; reconcile offline")
            with directory(cfg.incoming) as incoming:
                try:
                    os.stat(".processing", dir_fd=incoming, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    with directory(cfg.incoming / ".processing") as claims:
                        listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=claims)
                        try:
                            if os.listdir(listing):
                                raise StateError("Unresolved claims without a database")
                        finally:
                            os.close(listing)
            fd = os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            try:
                info_created = os.fstat(fd)
            finally:
                os.close(fd)
        else:
            header = read_regular(path, 20)
            if len(header) != 20 or header[:16] != b"SQLite format 3\0" or header[18:] != b"\1\1":
                raise StateError("Corrupt, empty or non-rollback SQLite database")
        # Never let SQLite create a missing database during open.
        mode = "rw" if writable else "ro"
        uri = f"file:/proc/self/fd/{parent}/{quote_from_bytes(os.fsencode(path.name))}?mode={mode}"
        with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None,
                                     factory=Connection)) as db:
            db.lock_fd = lock_fd
            db.opened = info if info is not None else info_created
            db.check_paths(cfg)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            if writable:
                db.execute("PRAGMA synchronous=EXTRA")
                if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise StateError("SQLite rollback journal unavailable")
                if info is None:
                    _initialize(db, cfg)
                    sync_directory(parent)
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
            _check_schema(db)
            yield db


@contextmanager
def readonly(cfg: Config) -> Iterator[sqlite3.Connection]:
    with _connect(cfg, writable=False) as db:
        yield db


@contextmanager
def writer(cfg: Config) -> Iterator[Connection]:
    with exclusive(cfg) as (fresh, lock_fd):
        with _connect(cfg, writable=True, fresh=fresh, lock_fd=lock_fd) as db:
            db.check_paths(cfg)
            verify_binding(db, cfg)
            yield db


def statistics(db: sqlite3.Connection) -> dict:
    count, total = db.execute("SELECT count(*), coalesce(sum(size),0) FROM archive_files").fetchone()
    return {"version": VERSION, "initialized": bool(db.execute(
        "SELECT initialized FROM settings").fetchone()[0]), "files": count, "bytes": total,
        "recovery_intents": db.execute("SELECT count(*) FROM recovery_intents").fetchone()[0],
        "hooks": db.execute("SELECT count(*) FROM hook_state").fetchone()[0]}
