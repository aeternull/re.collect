"""Read-only, descriptor-relative access to configuration and storage paths."""

from contextlib import contextmanager
import hashlib
import errno
import re
import os
from pathlib import Path
import stat
from typing import Callable, Iterator


@contextmanager
def directory(path: Path) -> Iterator[int]:
    """Pin each ancestor without following links, including the final directory."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError(f"Unsafe directory: {path}")
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _mounts():
    def decode(field):
        return re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), field)

    with open("/proc/self/mountinfo", "rb") as mounts:
        for line in mounts:
            fields = line.split()
            if len(fields) < 10:
                raise OSError(errno.EIO, "Incomplete mount information")
            yield fields, decode(fields[4]), decode(fields[3])


def check_mounts(*roots: Path) -> None:
    """Reject nested mountpoints, including same-device binds and mounted files."""
    prefixes = tuple(os.fsencode(root) + b"/" for root in roots)
    for _, mount, _ in _mounts():
        if mount.startswith(prefixes):
            raise OSError(errno.EXDEV, "Nested mount refused", os.fsdecode(mount))


def backing_paths(paths: tuple[Path, ...]) -> dict[Path, Path]:
    """Comparison keys only. A bind-mounted subtree can hide a shared ancestor."""
    table = {int(fields[0]): (os.fsdecode(fields[2]), Path(os.fsdecode(mount)),
                              Path(os.fsdecode(root)))
             for fields, mount, root in _mounts()}
    result = {}
    for path in paths:
        for ancestor in (path, *path.parents):
            try:
                with directory(ancestor.parent) as parent:
                    fd = os.open(ancestor.name or ".", os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                    try:
                        key = mount_id(fd)
                    finally:
                        os.close(fd)
            except FileNotFoundError:
                continue
            if key not in table:
                raise OSError(errno.EXDEV, "Missing mount information")
            device, point, root = table[key]
            if not path.is_relative_to(point):
                raise OSError(errno.EXDEV, "Mount path changed")
            result[path] = Path("/") / device / root.relative_to("/") / path.relative_to(point)
            break
        else:
            raise OSError(errno.EXDEV, "No storage ancestor")
    return result


def mount_id(fd: int) -> int:
    with open(f"/proc/self/fdinfo/{fd}", "rb") as stream:
        for line in stream:
            if line.startswith(b"mnt_id:"):
                return int(line.split()[1])
    raise OSError(errno.ENOTSUP, "Mount identity unavailable")


def same_mount(parent: int, child: int) -> None:
    if mount_id(parent) != mount_id(child):
        raise OSError(errno.EXDEV, "Mount transition refused")


def read_regular(path: Path, limit: int = -1) -> bytes:
    with directory(path.parent) as parent:
        flags = os.O_PATH | os.O_NOFOLLOW
        fd = os.open(path.name, flags, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "Expected a regular file", str(path))
            with open(f"/proc/self/fd/{fd}", "rb") as stream:
                return stream.read(limit)
        finally:
            os.close(fd)


def digest_fd(fd: int, on_block: Callable[[int], None] | None = None) -> bytes:
    """Bound verification to the observed size even if another writer appends."""
    os.lseek(fd, 0, os.SEEK_SET)
    left = os.fstat(fd).st_size
    digest = hashlib.sha256()
    while left:
        block = os.read(fd, min(1024 * 1024, left))
        if not block:
            raise OSError("File truncated during hashing")
        digest.update(block)
        left -= len(block)
        if on_block is not None:
            on_block(len(block))
    if os.read(fd, 1):
        raise OSError("File grew during hashing")
    return digest.digest()
