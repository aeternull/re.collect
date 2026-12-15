"""One persistent inode per database directory, held across SQLite reconnects."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
from typing import Iterator

from .config import Config, validate_storage
from .filesystem import directory


class LockBusy(Exception):
    pass


def sync_file(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        exc.sync_failed = True
        raise


def sync_directory(fd: int) -> None:
    readable = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=fd)
    try:
        sync_file(readable)
    finally:
        os.close(readable)


def ensure_directory(path: Path) -> None:
    for parent in reversed(path.parents):
        part = path.relative_to(parent).parts[0]
        with directory(parent) as fd:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                # A prior creator may have died before syncing the new entry.
                # Only this account's writable ancestors could have been created here.
                if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd):
                    continue
            with directory(parent / part) as child:
                sync_directory(child)
            sync_directory(fd)
    with directory(path) as final:
        sync_directory(final)


@contextmanager
def exclusive(cfg: Config) -> Iterator[tuple[bool, int]]:
    """Yield first-use evidence and the actual locked descriptor."""
    validate_storage(cfg)
    ensure_directory(cfg.lock.parent)
    with directory(cfg.lock.parent) as parent:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(cfg.lock.name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            fresh = True
        except FileExistsError:
            fd = os.open(cfg.lock.name, flags, dir_fd=parent)
            fresh = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockBusy("Another importer holds import.lock") from exc
            info = os.fstat(fd)
            with directory(cfg.lock.parent) as current:
                entry = os.stat(cfg.lock.name, dir_fd=current, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not os.path.samestat(info, entry)):
                raise OSError("Unsafe or replaced lock")
            if fresh:
                os.fsync(fd)
                sync_directory(parent)
            yield fresh, fd
        finally:
            os.close(fd)
