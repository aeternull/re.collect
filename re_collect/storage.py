"""Filesystem primitives for a single verified, recoverable transfer."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import ctypes
import errno
import os
from pathlib import Path
import stat
from typing import Callable, Iterator

from .database import StateError
from .filesystem import directory, digest_fd, same_mount
from .locking import sync_directory, sync_file


def require(condition: bool, message: str) -> None:
    if not condition:
        raise StateError(message)


def identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode]


def signature(info: os.stat_result) -> list[int]:
    return [*identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def lookup(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def rename_exclusive(src: int, name: str, dst: int) -> None:
    """Linux RENAME_NOREPLACE. A check followed by plain rename would race."""
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "renameat2"):
        raise OSError(errno.ENOSYS, "renameat2 unavailable")
    if libc.renameat2(src, os.fsencode(name), dst, b"source", 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), name)


def ensure_parents(root: Path, relative: Path, checkpoint: Callable[[str], None],
                   *, private: bool = False,
                   created: Callable[[list[int]], None] | None = None) -> None:
    require(not relative.is_absolute() and '..' not in relative.parts, "Unsafe directory path")
    path = root
    prefix = "processing" if private else "destination"
    for index, part in enumerate(relative.parts):
        with directory(path) as parent:
            try:
                os.mkdir(part, 0o700 if private else 0o777, dir_fd=parent)
            except FileExistsError:
                require(not (created and index == len(relative.parts) - 1),
                        "Unproven existing operation directory")
            else:
                if created and index == len(relative.parts) - 1:
                    created(identity(os.stat(part, dir_fd=parent, follow_symlinks=False)))
                checkpoint(f"{prefix}_mkdir_{index}")
            path /= part
            with directory(path) as child:
                same_mount(parent, child)
                require(os.path.samestat(os.fstat(child), os.stat(
                    part, dir_fd=parent, follow_symlinks=False)), "Directory changed")
                if private:
                    check_private(child)
                # Replay both syncs even when a previous process left the entry visible.
                sync_directory(child)
                checkpoint(f"{prefix}_child_sync_{index}")
            sync_directory(parent)
            checkpoint(f"{prefix}_parent_sync_{index}")


def check_private(fd: int) -> None:
    info = os.fstat(fd)
    require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) & 0o777 == 0o700,
            "Unsafe processing directory permissions")


@contextmanager
def regular(parent: int, name: str) -> Iterator[int]:
    pin = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        same_mount(parent, pin)
        require(stat.S_ISREG(os.fstat(pin).st_mode), "Expected regular file")
        fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY)
        try:
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(pin)


@dataclass
class VerifiedFile:
    """Content evidence tied to a live descriptor owned by one transfer stack."""

    fd: int
    info: os.stat_result
    digest: str

    @classmethod
    def read(cls, fd: int) -> "VerifiedFile":
        before = os.fstat(fd)
        result = cls(fd, before, digest_fd(fd).hex())
        result.check()
        return result

    def check(self, parent: int | None = None, name: str = "") -> os.stat_result:
        current = os.fstat(self.fd)
        require(signature(current) == signature(self.info)
                and current.st_nlink == self.info.st_nlink, f"Descriptor changed: {name}")
        if parent is not None:
            entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
            require(signature(entry) == signature(current) and entry.st_nlink == current.st_nlink,
                    f"Path changed: {name}")
        return current

    def transitioned(self, parent: int, name: str, links: tuple[int, int]) -> None:
        """Immediately after our syscall, only ctime and the specified count may change."""
        after = os.fstat(self.fd)
        require((self.info.st_nlink, after.st_nlink) == links
                and signature(self.info)[:-1] == signature(after)[:-1],
                f"Unexpected transition: {name}")
        self.info = after
        self.check(parent, name)

    def verify(self, parent: int, name: str, expected: list[int], digest: str, *,
               sync: bool = False, single: bool = False, fresh: bool = False) -> os.stat_result:
        info = self.check(parent, name)
        require(signature(info)[:len(expected)] == expected, f"Identity changed: {name}")
        require(not single or info.st_nlink == 1, "Unexpected source link count")
        require(self.digest == digest, f"SHA-256 mismatch: {name}")
        if fresh:
            require(digest_fd(self.fd).hex() == digest, f"SHA-256 mismatch: {name}")
        if sync:
            sync_file(self.fd)
        return self.check(parent, name)


def open_verified(stack: ExitStack, parent: int, name: str) -> VerifiedFile:
    fd = stack.enter_context(regular(parent, name))
    result = VerifiedFile.read(fd)
    result.check(parent, name)
    return result


def copy_bytes(source: int, target: int, checkpoint: Callable[[str], None]) -> str:
    # A writer may keep an upload open across rename. Never chase a growing EOF.
    digest = hashlib.sha256()
    os.lseek(source, 0, os.SEEK_SET)
    left = os.fstat(source).st_size
    while left:
        block = os.read(source, min(left, 1024 * 1024))
        require(bool(block), "Claim truncated during copy")
        digest.update(block)
        left -= len(block)
        remaining = memoryview(block)
        while remaining:
            written = os.write(target, remaining)
            if not written:
                raise OSError(errno.EIO, "Short write")
            remaining = remaining[written:]
        checkpoint("copy_chunk")
    require(not os.read(source, 1), "Claim grew during copy")
    return digest.hexdigest()


def stage_copy(stack: ExitStack, source: VerifiedFile, parent: int, temporary: str,
               mtime_ns: int, digest: str, remember: Callable[[list[int]], None],
               checkpoint: Callable[[str], None]) -> VerifiedFile:
    size = source.check().st_size
    space = os.fstatvfs(parent)
    if size > space.f_bavail * space.f_frsize:
        raise OSError(errno.ENOSPC, "Insufficient destination space")
    writer = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o666, dir_fd=parent)
    try:
        checkpoint("temp_created")
        remember(identity(os.fstat(writer)))
        require(copy_bytes(source.fd, writer, checkpoint) == digest, "Copy stream SHA-256 mismatch")
        source.check()
        checkpoint("copy_written")
        os.utime(writer, ns=(os.fstat(writer).st_atime_ns, mtime_ns))
        # Keep the readback descriptor through removal. Surface writer close errors
        # while the claim is still intact and before publishing the final name.
        fd = os.open(f"/proc/self/fd/{writer}", os.O_RDONLY)
        stack.callback(os.close, fd)
        target = VerifiedFile.read(fd)
        require(target.digest == digest, "Independent destination SHA-256 mismatch")
        require(target.info.st_mtime_ns == mtime_ns, "Destination mtime precision mismatch")
        checkpoint("copy_verified")
        sync_file(writer)
        checkpoint("copy_synced")
        target.check()
        os.link(f"/proc/self/fd/{writer}", temporary, src_dir_fd=parent,
                dst_dir_fd=parent, follow_symlinks=True)
        target.transitioned(parent, temporary, (0, 1))
        remember(signature(target.info))
    finally:
        try:
            os.close(writer)
        except OSError as exc:
            exc.sync_failed = True
            raise
    checkpoint("temp_linked")
    sync_directory(parent)
    checkpoint("temp_synced")
    return target
