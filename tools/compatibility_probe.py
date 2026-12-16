#!/usr/bin/env python3
"""Exercise Linux storage primitives only in new scratch subdirectories."""

import argparse
from contextlib import ExitStack, closing
import ctypes
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def describe(path):
    info = path.stat()
    print(path, "dev", info.st_dev, "gid", info.st_gid, "mode", oct(info.st_mode & 0o7777),
          flush=True)
    if shutil.which("getfacl"):
        subprocess.run(["getfacl", "-p", str(path)], check=True)


def directory(stack, path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    with open(f"/proc/self/fdinfo/{fd}") as stream:
        check(any(line.startswith("mnt_id:") for line in stream), "No mount ID")
    os.fsync(fd)
    return fd


def claim(stack, root, data):
    private = root / ".processing"
    private.mkdir(mode=0o700)
    original = root / "input"
    original.write_bytes(data)
    parent = directory(stack, root)
    target = directory(stack, private)
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    for name in (b"source", b"second"):
        if rename(parent, b"input", target, name, 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        if name == b"source":
            original.write_bytes(b"replacement")
            check(rename(parent, b"input", target, name, 1) == -1 and
                  ctypes.get_errno() == errno.EEXIST, "rename replaced existing file")
    os.fsync(target)
    os.fsync(parent)
    check((private / "second").read_bytes() == b"replacement", "Replacement lost")
    return private / "source"


def publish(stack, source, root, digest):
    folder = root / "year"
    folder.mkdir()
    parent = directory(stack, folder)
    os.fstatvfs(parent)
    with open(source, "rb") as src, os.fdopen(
            os.open(".", os.O_TMPFILE | os.O_RDWR, 0o666, dir_fd=parent), "w+b") as out:
        shutil.copyfileobj(src, out)
        out.flush()
        fd = out.fileno()
        timestamp = 1600000000123456789
        os.utime(fd, ns=(os.fstat(fd).st_atime_ns, timestamp))
        os.fsync(fd)
        out.seek(0)
        check(hashlib.sha256(out.read()).digest() == digest, "Copy mismatch")
        os.link(f"/proc/self/fd/{fd}", "stage", src_dir_fd=parent,
                dst_dir_fd=parent, follow_symlinks=True)
    os.fsync(parent)
    with open(folder / "stage", "rb") as pin:
        def link():
            os.link(f"/proc/self/fd/{pin.fileno()}", "final", src_dir_fd=parent,
                    dst_dir_fd=parent, follow_symlinks=True)
        link()
        try:
            link()
        except FileExistsError:
            pass
        else:
            raise RuntimeError("No-replace link failed")
    os.fsync(parent)
    final = folder / "final"
    check(final.samefile(folder / "stage"), "Unexpected publication inode")
    (folder / "stage").unlink()
    os.fsync(parent)
    with final.open("rb") as src:
        os.fsync(src.fileno())
        check(hashlib.sha256(src.read()).digest() == digest, "Final digest mismatch")
    check(final.stat().st_mtime_ns == timestamp, "Timestamp precision insufficient")
    describe(folder)
    describe(final)


def state_probe(stack, state):
    parent = directory(stack, state)
    lock = state / "import.lock"
    with lock.open("xb") as held, lock.open("rb") as other:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise RuntimeError("flock contention failed")
        with closing(sqlite3.connect(f"/proc/self/fd/{parent}/index.db")) as db:
            check(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",), "Journal")
            db.execute("PRAGMA synchronous=EXTRA")
            check(db.execute("PRAGMA synchronous").fetchone() == (3,), "Durability")
            with db:
                db.execute("CREATE TABLE probe(x)")
                db.execute("INSERT INTO probe VALUES (1)")
            check(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "SQLite")
        os.fsync(parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("incoming", "archive", "rejected", "state"):
        parser.add_argument(name, type=Path, help="Trusted scratch parent on the target filesystem")
    args = parser.parse_args()
    os.umask(0o007)
    print("uid", os.geteuid(), "gid", os.getegid(), "groups", os.getgroups())
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(("CapEff:", "CapPrm:")):
            print(line)
    check(Path("/proc/self/mountinfo").read_bytes(), "No mount table")
    with ExitStack() as stack:
        roots = []
        for path in vars(args).values():
            check(path.is_absolute() and path.resolve(strict=True) == path, "Unsafe scratch path")
            roots.append(Path(stack.enter_context(tempfile.TemporaryDirectory(
                dir=path, prefix="re_collect-probe-"))))
        incoming, archive, rejected, state = roots
        state_probe(stack, state)
        data = os.urandom(65536)
        source = claim(stack, incoming, data)
        digest = hashlib.sha256(data).digest()
        for root in (archive, rejected):
            publish(stack, source, root, digest)
        check(source.read_bytes() == data, "Source mismatch")
    print("PASS: storage primitives. Review reported ACLs, groups and modes separately.")


if __name__ == "__main__":
    main()
