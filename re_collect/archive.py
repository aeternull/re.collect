"""Category ownership, verified content hashes and atomic index reconciliation."""

from contextlib import ExitStack
from dataclasses import astuple, dataclass
import json
import logging
import os
import re
from pathlib import Path
import sqlite3
import stat
import time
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


def hash_file(path: Path, expected: Fingerprint, on_block=None, *, incoming: bool = False) -> bytes:
    """Hash only a pinned regular file and recheck both descriptor and pathname."""
    with directory(path.parent) as parent:
        pin = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(pin)
        if (not stat.S_ISREG(info.st_mode) or Fingerprint.from_stat(info) != expected
                or (incoming and info.st_nlink != 1)):
            raise StateError(f"File changed before hashing: {path}")
        with open(f"/proc/self/fd/{pin}", "rb") as stream:
            digest = digest_fd(stream.fileno(), on_block) if on_block is not None else digest_fd(stream.fileno())
        if Fingerprint.from_stat(os.fstat(pin)) != expected or fingerprint(path) != expected:
            raise StateError(f"File changed during hashing: {path}")
        return digest
    finally:
        os.close(pin)


def _walk(cfg: Config, staging: list[str] | None = None, *, tick=None) -> Iterator[tuple[str, Path, Fingerprint]]:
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
                if tick:
                    tick()
                if name in RESERVED:
                    continue
                path = relative / name
                if staging is not None and re.fullmatch(r"\.re_collect-[0-9a-f]{32}\.tmp", name):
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


def _size(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:g} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024


def _duration(seconds):
    hours, remainder = divmod(round(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


class _IndexProgress:
    def __init__(self, logger):
        self.logger = logger
        self.total = self.total_bytes = self.planned = 0
        self.indexed_bytes = self.read = 0

    def start(self, phase):
        self.phase = phase
        self.files = 0
        self.started = self.last = time.monotonic()
        self.emit("start")

    def block(self, size):
        self.read += size
        self.emit()

    def emit(self, event="progress"):
        if self.logger is None:
            return
        now = time.monotonic()
        if event == "progress" and now - self.last < 30:
            return
        self.last = now
        elapsed = now - self.started
        if self.phase == "discovery":
            rate = self.total / elapsed if elapsed > 0 else 0
            self.logger.info("Index discovery %s files_found=%d size_found=%s "
                             "speed=%.1f files/s phase_eta=%s", event, self.total,
                             _size(self.total_bytes), rate, "00:00:00" if event == "end" else "unknown")
            return
        hashing = (self.phase == "indexing" and self.planned > 0
                   and (self.read < self.planned or event == "end"))
        done, total = (self.read, self.planned) if hashing else (self.files, self.total)
        speed = done / elapsed if elapsed > 0 else 0
        eta = "00:00:00" if event == "end" else (
            _duration((total-done)/speed) if speed and done < total else "unknown")
        file_pct = f"{100*self.files/self.total:.1f}%" if self.total else "n/a"
        byte_pct = f"{100*self.read/self.planned:.1f}%" if self.planned else "n/a"
        self.logger.info("Index %s %s files=%d/%d (%s) indexed_size=%s/%s "
                         "hash_read=%s/%s (%s) speed=%s/s phase_eta=%s",
                         self.phase, event, self.files, self.total, file_pct,
                         _size(self.indexed_bytes), _size(self.total_bytes), _size(self.read), _size(self.planned),
                         byte_pct, _size(speed) if hashing else f"{speed:.1f} files", eta)


def _planned_entries(cfg, old, check_stop, tick=None):
    for category, path, fp in _walk(cfg, tick=tick):
        if check_stop:
            check_stop()
        prior = old.get(path)
        if prior and prior.category == category and prior.fingerprint == fp:
            yield prior
        else:
            # A real SHA-256 digest is always 32 bytes, even for an empty file.
            yield Entry(category, path, fp, b"")


def _hash_entry(cfg, entry, on_block=None):
    digest = hash_file(cfg.archive / entry.path, entry.fingerprint, on_block)
    return Entry(entry.category, entry.path, entry.fingerprint, digest)


def build(cfg: Config, old: dict[Path, Entry], *,
          check_stop: Callable[[], None] | None = None) -> tuple[list[Entry], int]:
    """Streaming in-memory index for dry-run."""
    entries = []
    hashed = 0
    for entry in _planned_entries(cfg, old, check_stop):
        if not entry.digest:
            entry = _hash_entry(cfg, entry)
            hashed += 1
        entries.append(entry)
    return entries, hashed


def reconcile(db: sqlite3.Connection, cfg: Config, full: bool = False, *,
              check_stop: Callable[[], None] | None = None, logger: logging.Logger | None = None) -> dict:
    progress = _IndexProgress(logger)
    progress.start("discovery")
    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise StateError("Database integrity check failed")
    for (payload,) in db.execute("SELECT payload FROM recovery_intents"):
        try:
            evidence = json.loads(payload)
        except (ValueError, TypeError) as exc:
            raise StateError("Invalid recovery evidence") from exc
        if not isinstance(evidence, dict):
            raise StateError("Invalid recovery evidence")
        if evidence.get("uncertain"):
            raise StateError("Uncertain durability: offline reconciliation required")
    entries = []
    for entry in _planned_entries(cfg, {} if full else indexed(db), check_stop, progress.emit):
        entries.append(entry)
        progress.total += 1
        progress.total_bytes += entry.fingerprint.size
        if not entry.digest:
            progress.planned += entry.fingerprint.size
    progress.emit("end")
    progress.start("indexing")
    hashed = 0
    for i, entry in enumerate(entries):
        if check_stop:
            check_stop()
        if not entry.digest:
            entries[i] = _hash_entry(cfg, entry, progress.block)
            hashed += 1
        progress.files += 1
        progress.indexed_bytes += entry.fingerprint.size
        progress.emit()
    progress.emit("end")
    progress.start("validation")
    verify_binding(db, cfg)
    # A later subtree may have taken hours to hash. Recheck the entire
    # candidate view before discarding any prior rows.
    expected = {entry.path: (entry.category, entry.fingerprint) for entry in entries}
    for category, path, fp in _walk(cfg, tick=progress.emit):
        if check_stop:
            check_stop()
        if expected.pop(path, None) != (category, fp):
            raise StateError(f"Archive changed during indexing: {path}")
        progress.files += 1
        progress.emit()
    if expected:
        raise StateError("Files disappeared during indexing")
    if check_stop:
        check_stop()
    db.check_paths(cfg)
    progress.emit("end")
    progress.start("commit")

    def records():
        for entry in entries:
            if check_stop:
                check_stop()
            yield entry.record()
            progress.files += 1
            progress.emit()

    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM archive_files")
        db.executemany("INSERT INTO archive_files VALUES (?,?,?,?,?,?,?,?)",
                       records())
        db.execute("UPDATE settings SET initialized=1")
    progress.emit("end")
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
