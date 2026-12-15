"""Category ownership, verified content hashes and atomic index reconciliation."""

from contextlib import ExitStack
from dataclasses import astuple, dataclass
import os
import re
from pathlib import Path
import sqlite3
import stat
from typing import Callable, Iterator

from .config import Config, RESERVED
from .database import StateError, verify_binding
from .filesystem import check_mounts, directory, digest_fd, same_mount
from .scanner import Fingerprint
from .storage import VerifiedFile, open_verified


@dataclass(frozen=True)
class Entry:
    category: str
    path: Path  # Relative to the archive root, including the category destination.
    fingerprint: Fingerprint
    digest: bytes

    def record(self) -> tuple:
        dev, ino, size, mtime, ctime = astuple(self.fingerprint)
        return self.category, os.fsencode(self.path), self.digest, str(dev), str(ino), size, mtime, ctime


def owner(cfg: Config, relative: Path) -> str | None:
    if relative.is_absolute() or not relative.parts or '..' in relative.parts:
        raise StateError(f"Unsafe archive path: {relative}")
    if any(part in RESERVED for part in relative.parts):
        return None
    root = None
    for category, dest in cfg.categories.items():
        if not dest.parts:
            root = category
        elif relative.is_relative_to(dest):
            return category
    return root


def fingerprint(path: Path) -> Fingerprint:
    with directory(path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise StateError(f"Not a regular file: {path}")
    return Fingerprint.from_stat(info)


def hash_file(path: Path, expected: Fingerprint, *, incoming: bool = False) -> bytes:
    """Hash only a pinned regular file and recheck both descriptor and pathname."""
    with directory(path.parent) as parent:
        pin = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(pin)
        if (not stat.S_ISREG(info.st_mode) or Fingerprint.from_stat(info) != expected
                or (incoming and info.st_nlink != 1)):
            raise StateError(f"File changed before hashing: {path}")
        with open(f"/proc/self/fd/{pin}", "rb") as stream:
            digest = digest_fd(stream.fileno())
        if Fingerprint.from_stat(os.fstat(pin)) != expected or fingerprint(path) != expected:
            raise StateError(f"File changed during hashing: {path}")
        return digest
    finally:
        os.close(pin)


def _walk(cfg: Config, staging: list[str] | None = None) -> Iterator[tuple[str, Path, Fingerprint]]:
    check_mounts(cfg.archive)
    extensions = set(cfg.photo_extensions + cfg.video_extensions)
    pending = []
    destinations = list(cfg.categories.values())
    for dest in destinations:
        try:
            with directory(cfg.archive / dest):
                pass
        except FileNotFoundError:
            if not dest.parts:
                raise
            continue
        if not dest.parts or Path('.') not in destinations:
            pending.append(dest)
    visited = set()
    while pending:
        relative = pending.pop()
        with directory(cfg.archive / relative) as parent:
            listing = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=parent)
        try:
            info = os.fstat(listing)
            key = info.st_dev, info.st_ino
            if key in visited:
                raise StateError("Repeated archive directory identity")
            visited.add(key)
            for name in sorted(os.listdir(listing), key=os.fsencode):
                if name in RESERVED:
                    continue
                path = relative / name
                if staging is not None and re.fullmatch(r"\.re\.collect-[0-9a-f]{32}\.tmp", name):
                    staging.append(str(path))
                entry = os.stat(name, dir_fd=listing, follow_symlinks=False)
                if stat.S_ISDIR(entry.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(entry.st_mode) and path.suffix[1:].lower() in extensions:
                    category = owner(cfg, path)
                    if category is not None:
                        yield category, path, Fingerprint.from_stat(entry)
            if Fingerprint.from_stat(os.fstat(listing)) != Fingerprint.from_stat(info):
                raise StateError(f"Directory changed during traversal: {relative}")
        finally:
            os.close(listing)


def _index_path(raw: bytes) -> Path:
    if not isinstance(raw, bytes) or b"\0" in raw:
        raise StateError("Invalid archive index path")
    path = Path(os.fsdecode(raw))
    if path.is_absolute() or '..' in path.parts or not path.parts or os.fsencode(path) != raw:
        raise StateError("Invalid archive index path")
    return path


def indexed(db: sqlite3.Connection) -> dict[Path, Entry]:
    result = {}
    for category, raw, digest, dev, ino, size, mtime, ctime in db.execute(
            "SELECT category,path,digest,device,inode,size,mtime_ns,ctime_ns FROM archive_files"):
        path = _index_path(raw)
        if (path in result or not isinstance(digest, bytes) or len(digest) != 32
                or not all(type(v) is int for v in (size, mtime, ctime)) or size < 0
                or not all(isinstance(v, str) and v.isascii() and v.isdecimal() for v in (dev, ino))):
            raise StateError("Invalid archive index entry")
        fp = Fingerprint(int(dev), int(ino), size, mtime, ctime)
        result[path] = Entry(category, path, fp, digest)
    return result


def build(cfg: Config, old: dict[Path, Entry], *,
          check_stop: Callable[[], None] | None = None) -> tuple[list[Entry], int]:
    entries = []
    hashed = 0
    for category, path, fp in _walk(cfg):
        if check_stop:
            check_stop()
        prior = old.get(path)
        if prior and prior.category == category and prior.fingerprint == fp:
            entries.append(prior)
        else:
            digest = hash_file(cfg.archive / path, fp)
            entries.append(Entry(category, path, fp, digest))
            hashed += 1
    return entries, hashed


def reconcile(db: sqlite3.Connection, cfg: Config, full: bool = False, *,
              check_stop: Callable[[], None] | None = None) -> dict:
    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise StateError("Database integrity check failed")
    entries, hashed = build(cfg, {} if full else indexed(db), check_stop=check_stop)
    verify_binding(db, cfg)
    # A later subtree may have taken hours to hash. Recheck the entire
    # candidate view before discarding any prior rows.
    expected = {entry.path: (entry.category, entry.fingerprint) for entry in entries}
    for category, path, fp in _walk(cfg):
        if check_stop:
            check_stop()
        if expected.pop(path, None) != (category, fp):
            raise StateError(f"Archive changed during indexing: {path}")
    if expected:
        raise StateError("Files disappeared during indexing")
    if check_stop:
        check_stop()
    db.check_paths(cfg)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM archive_files")
        db.executemany("INSERT INTO archive_files VALUES (?,?,?,?,?,?,?,?)",
                       (entry.record() for entry in entries))
        db.execute("UPDATE settings SET initialized=1")
    return {"files": len(entries), "hashed": hashed, "reused": len(entries)-hashed}


def check(db: sqlite3.Connection, cfg: Config, *, check_stop: Callable[[], None] | None = None) -> dict:
    verify_binding(db, cfg, archive_only=True)
    if not db.execute("SELECT initialized FROM settings").fetchone()[0]:
        raise StateError("Initial archive index is incomplete")
    old = indexed(db)
    changes = {"missing": [], "changed": [], "unindexed": [], "staging": []}
    for category, path, fp in _walk(cfg, changes["staging"]):
        if check_stop:
            check_stop()
        entry = old.pop(path, None)
        if entry is None:
            changes["unindexed"].append(str(path))
        elif category != entry.category or fp != entry.fingerprint:
            changes["changed"].append(str(path))
    changes["missing"] = sorted(map(str, old), key=os.fsencode)
    return changes


def verified_duplicate(cfg: Config, db: sqlite3.Connection, category: str, digest: bytes,
                       stack: ExitStack) -> tuple[Path, VerifiedFile] | None:
    """Transfer ownership of the matching descriptor only. Close stale candidates eagerly."""
    rows = db.execute("SELECT path FROM archive_files WHERE category=? AND digest=? ORDER BY path",
                      (category, digest))
    for raw, in rows:
        path = _index_path(raw)
        if owner(cfg, path) != category:
            raise StateError("Index path outside category")
        absolute = cfg.archive / path
        try:
            with ExitStack() as candidate, directory(absolute.parent) as parent:
                verified = open_verified(candidate, parent, absolute.name)
                if verified.digest == digest.hex():
                    stack.enter_context(candidate.pop_all())
                    return path, verified
        except FileNotFoundError:
            continue
    return None


def duplicate(cfg: Config, db: sqlite3.Connection, category: str, digest: bytes) -> Path | None:
    with ExitStack() as stack:
        match = verified_duplicate(cfg, db, category, digest, stack)
        return match[0] if match else None
