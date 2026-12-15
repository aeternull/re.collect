"""Observe real storage reads and descriptor lifetimes using disposable synthetic files."""

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import time
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.timing import poll, scaled
from re_collect import archive, database, recovery, storage
from tests.test_storage import DATA, SOURCE, TARGET, claims, finding, recover, sandbox, stop_at


def descriptors():
    return set(os.listdir("/proc/self/fd"))


class LifetimeTests(unittest.TestCase):
    def test_two_thousand_low_limit_transfers(self):
        script = """
import os, resource, tempfile
from pathlib import Path
from tests.test_storage import DATA, SOURCE, sandbox, finding, recovery
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (24, hard))
if os.access("/dev/shm", os.W_OK):
    tempfile.tempdir = "/dev/shm"
with sandbox() as cfg, recovery.session(cfg) as session:
    expected = set(os.listdir("/proc/self/fd"))
    for i in range(2000):
        data = DATA if i % 2 == 0 else str(i).encode()
        (cfg.incoming/SOURCE).write_bytes(data)
        path = session.store(finding(cfg, "archive" if i % 2 == 0 else "rejected"))
        if path.read_bytes() != data or expected != set(os.listdir("/proc/self/fd")):
            raise AssertionError(i)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script],
                                timeout=scaled(360), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pins_are_continuous_and_not_inherited(self):
        for mode in ("archive", "undated", "rejected", "duplicate"):
            with self.subTest(mode=mode), sandbox(mode=mode) as cfg:
                initial = descriptors()
                seen = []
                real_read = storage.VerifiedFile.read

                def tracked(fd):
                    result = real_read(fd)
                    seen.append((fd, os.fstat(fd)))
                    return result

                def checkpoint(event):
                    if event in ("before_rename", "CLAIMED", "STAGED", "PUBLISHED",
                                 "RECORDED", "final_removal_check", "claim_removed"):
                        self.assertEqual(len(seen), 1 if event in ("before_rename", "CLAIMED") else 2)
                        for fd, before in seen:
                            self.assertTrue(os.path.samestat(before, os.fstat(fd)))
                            self.assertFalse(os.get_inheritable(fd))
                    if event == "final_removal_check":
                        script = """
import os, sys
for fd in sys.argv[1:]:
    try:
        os.fstat(int(fd))
    except OSError:
        continue
    raise AssertionError(fd)
"""
                        subprocess.run([sys.executable, "-B", "-c", script,
                                        *(str(fd) for fd, _ in seen)], close_fds=False,
                                       check=True, timeout=scaled(10))
                with patch.object(storage.VerifiedFile, "read", tracked), recovery.session(
                        cfg, checkpoint) as session:
                    with patch("os.close", wraps=os.close) as close:
                        session.store(finding(cfg, mode))
                        for fd, _ in seen:
                            self.assertIn(unittest.mock.call(fd), close.call_args_list)
                self.assertEqual(initial, descriptors())

    def test_descriptors_on_errors(self):
        for stage in ("before_PREPARED", "renamed", "temp_created", "copy_chunk", "copy_verified",
                      "temp_linked", "before_link", "linked", "temp_removed", "before_RECORDED",
                      "final_removal_check", "claim_removed", "before_retire"):
            with self.subTest(stage=stage), sandbox() as cfg:
                def interrupt(event):
                    if event == stage:
                        raise InterruptedError(stage)
                with recovery.session(cfg, interrupt) as session:
                    initial = descriptors()
                    with self.assertRaises(InterruptedError):
                        session.store(finding(cfg))
                    self.assertEqual(initial, descriptors())

    def test_failed_allocation_and_unavailable_primitives(self):
        for code in (errno.ENOSPC, errno.EOPNOTSUPP, errno.EMFILE):
            with self.subTest(code=code), sandbox() as cfg, recovery.session(cfg) as session:
                original = os.open
                def fail_temp(name, flags, *args, **kwargs):
                    if flags & os.O_TMPFILE == os.O_TMPFILE:
                        raise OSError(code, "injected")
                    return original(name, flags, *args, **kwargs)
                initial = descriptors()
                with patch("os.open", fail_temp), self.assertRaises(OSError):
                    session.store(finding(cfg))
                self.assertEqual(initial, descriptors())
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_writer_close_error_stops_before_publication(self):
        with sandbox() as cfg:
            original = os.close
            def fail_close(fd):
                if (os.fstat(fd).st_size == len(DATA)
                        and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_TMPFILE == os.O_TMPFILE):
                    original(fd)
                    raise OSError(errno.EIO, "writer close")
                original(fd)
            initial = descriptors()
            with recovery.session(cfg) as s, patch("os.close", fail_close), self.assertRaises(OSError):
                s.store(finding(cfg))
            self.assertEqual(initial, descriptors())
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertFalse((cfg.archive/TARGET).exists())
            with self.assertRaisesRegex(database.StateError, "Uncertain durability"):
                recover(cfg)


@contextmanager
def observe(size):
    """Count positive reads at the syscall wrapper, including non-hash copy reads."""
    original = os.read
    sha = hashlib.sha256
    stats = {"bytes": 0, "hashes": 0}

    def counted(fd, length):
        block = original(fd, length)
        stats["bytes"] += len(block)
        return block

    class Digest:
        def __init__(self, *args, **kwargs):
            self.inner = sha(*args, **kwargs)
            self.total = 0

        def update(self, block):
            self.inner.update(block)
            self.total += len(block)
            if self.total == size:
                stats["hashes"] += 1

        def __getattr__(self, name):
            return getattr(self.inner, name)

    with patch("os.read", counted), patch("hashlib.sha256", Digest):
        yield stats


class BudgetTests(unittest.TestCase):
    def test_full_bytes_and_hashes(self):
        for mode in ("archive", "undated", "rejected", "duplicate", "stale", "cross",
                     "one_collision", "many_collisions"):
            with self.subTest(mode=mode):
                if mode == "cross" and not os.access("/dev/shm", os.W_OK):
                    self.skipTest("No writable tmpfs")
                with tempfile.TemporaryDirectory(dir="/dev/shm" if mode == "cross" else None) as out:
                    with sandbox(out) as cfg:
                        data = DATA * 1024
                        (cfg.incoming/SOURCE).write_bytes(data)
                        if mode == "cross":
                            self.assertNotEqual(cfg.archive.stat().st_dev, cfg.incoming.stat().st_dev)
                        if mode in ("duplicate", "stale"):
                            (cfg.archive/"valid.jpg").write_bytes(data)
                            if mode == "stale":
                                (cfg.archive/"first.jpg").write_bytes(data)
                            with database.writer(cfg) as db:
                                archive.reconcile(db, cfg)
                            if mode == "stale":
                                (cfg.archive/"first.jpg").write_bytes(b"z"*len(data))
                        collisions = {"one_collision": 1, "many_collisions": 12}.get(mode, 0)
                        def collide(event):
                            nonlocal collisions
                            if event == "before_link" and collisions:
                                with database.readonly(cfg) as db:
                                    target = json.loads(db.execute(
                                        "SELECT payload FROM recovery_intents").fetchone()[0])["target"]
                                (cfg.archive/target).write_bytes(b"occupied")
                                collisions -= 1
                        initial = descriptors()
                        with recovery.session(cfg, collide) as s, observe(len(data)) as stats:
                            final = s.store(finding(cfg, mode))
                        self.assertEqual(initial, descriptors())
                        self.assertEqual(collisions, 0)
                        self.assertEqual(final.read_bytes(), data)
                        passes = 3 if mode == "duplicate" else 4
                        self.assertEqual(stats, {"bytes": passes*len(data), "hashes": passes})
                        if mode == "stale":
                            self.assertEqual(final.name, "valid.jpg")
                        if mode.endswith("collision") or mode.endswith("collisions"):
                            self.assertEqual((cfg.archive/TARGET).read_bytes(), b"occupied")

    def test_fresh_after_sigkill(self):
        for stage in ("STAGED", "PUBLISHED", "RECORDED", "claim_removed", "SOURCE_REMOVED"):
            with self.subTest(stage=stage), sandbox() as cfg:
                stop_at(cfg, stage)
                with observe(len(DATA)) as stats:
                    recover(cfg)
                minimum = 1 if stage in ("claim_removed", "SOURCE_REMOVED") else 2
                self.assertGreaterEqual(stats["bytes"], minimum * len(DATA))
                self.assertGreaterEqual(stats["hashes"], minimum)
                self.assertEqual((cfg.archive/TARGET).read_bytes(), DATA)


class AdversarialTests(unittest.TestCase):
    def test_swap_in_rename_syscall(self):
        with sandbox() as cfg:
            rename = storage.rename_exclusive
            def swap(parent, name, private):
                path = cfg.incoming/SOURCE
                path.rename(cfg.incoming/"saved")
                path.write_bytes(b"other")
                rename(parent, name, private)
            with recovery.session(cfg) as s, patch.object(storage, "rename_exclusive", swap), \
                    self.assertRaises(database.StateError):
                s.store(finding(cfg))
            self.assertEqual((cfg.incoming/"saved").read_bytes(), DATA)
            self.assertEqual(claims(cfg)[0].read_bytes(), b"other")
            with self.assertRaises(database.StateError):
                recover(cfg)

    def test_source_changes(self):
        for event in ("initial_hash", "renamed", "copy_chunk", "copy_written", "copy_verified",
                      "before_claim_removal", "final_hash"):
            with self.subTest(event=event), sandbox() as cfg:
                src = cfg.incoming/SOURCE
                data = DATA * 1024
                src.write_bytes(data)
                original = src.stat()
                changed = False
                real_read = os.read
                def change():
                    nonlocal changed
                    if not changed:
                        os.pwrite(writer.fileno(), b"X", 0)
                        os.utime(writer.fileno(), ns=(original.st_atime_ns, original.st_mtime_ns))
                        changed = True
                def point(stage):
                    if stage == event:
                        change()
                def read(fd, n):
                    block = real_read(fd, n)
                    if block and os.path.samestat(os.fstat(fd), original):
                        if event == "initial_hash" or (event == "final_hash" and
                                                       (cfg.archive/TARGET).exists()):
                            change()
                    return block
                with (src.open("r+b", buffering=0) as writer, recovery.session(cfg, point) as s,
                      patch("os.read", read), self.assertRaises(database.StateError)):
                    s.store(finding(cfg))
                self.assertTrue(changed)
                retained = src if src.exists() else claims(cfg)[0]
                self.assertEqual(retained.read_bytes(), b"X" + data[1:])

    def test_actual_corruption_after_copy(self):
        with sandbox() as cfg:
            original = storage.copy_bytes
            def wrong_bytes(source, target, point):
                digest = original(source, target, point)
                os.pwrite(target, b"wrong", 0)
                return digest
            with (recovery.session(cfg) as session, patch.object(storage, "copy_bytes", wrong_bytes),
                  self.assertRaisesRegex(database.StateError, "Independent destination")):
                session.store(finding(cfg))
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertFalse(any(p.is_file() for p in cfg.archive.rglob("*")))

    def test_stream_digest_mismatch_and_independent_readback(self):
        for action in ("stream", "readback"):
            with self.subTest(action=action), sandbox() as cfg:
                original = os.read
                copying = False
                def checkpoint(event):
                    nonlocal copying
                    if event == "temporary_identity":
                        copying = True
                    elif event == "copy_written":
                        copying = False
                def corrupt(fd, n):
                    data = original(fd, n)
                    if data and (copying if action == "stream" else os.fstat(fd).st_nlink == 0):
                        return b"!" + data[1:]
                    return data
                message = "Copy stream" if action == "stream" else "Independent destination"
                with (recovery.session(cfg, checkpoint) as s, patch("os.read", corrupt),
                      self.assertRaisesRegex(database.StateError, message)):
                    s.store(finding(cfg))
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                self.assertFalse(any(p.is_file() for p in cfg.archive.rglob("*")))

    def test_unexpected_changes_outside_transition(self):
        for event in ("copy_verified", "copy_synced", "temp_linked", "STAGED", "before_link",
                      "linked", "PUBLISHED", "temp_removed", "RECORDED", "final_removal_check"):
            with self.subTest(event=event), sandbox() as cfg:
                def touch(point):
                    if point != event:
                        return
                    if event in ("copy_verified", "copy_synced"):
                        # Find the anonymous writer in this isolated operation.
                        for name in os.listdir("/proc/self/fd"):
                            try:
                                info = os.fstat(int(name))
                            except OSError:
                                continue
                            if info.st_nlink == 0 and info.st_size == len(DATA) and (
                                    os.readlink("/proc/self/fd/"+name).startswith(str(cfg.archive))):
                                os.fchmod(int(name), 0o400)
                                return
                        self.fail("anonymous fd missing")
                    path = cfg.archive/TARGET
                    if not path.exists():
                        path = next(cfg.archive.rglob("*.tmp"))
                    old = path.stat()
                    # Metadata operations within one filesystem tick can share ctime.
                    for _ in poll(.1, .002):
                        path.chmod(old.st_mode ^ 0o100)
                        path.chmod(old.st_mode)
                        if path.stat().st_ctime_ns != old.st_ctime_ns:
                            break
                    self.assertNotEqual(path.stat().st_ctime_ns, old.st_ctime_ns)
                with self.assertRaises(database.StateError), recovery.session(cfg, touch) as s:
                    s.store(finding(cfg))
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_binding_after_source_hash(self):
        for mode in ("archive", "duplicate", "rejected"):
            for action in ("remove", "swap", "overwrite", "link", "chmod", "ancestor"):
                with self.subTest(mode=mode, action=action), sandbox(mode=mode) as cfg:
                    dest = {"archive": cfg.archive/TARGET, "duplicate": cfg.archive/"existing.jpg",
                            "rejected": cfg.rejected/SOURCE}[mode]
                    def mutate(event):
                        if event != "final_removal_check":
                            return
                        old = dest.stat()
                        if action == "remove":
                            dest.unlink()
                        elif action == "swap":
                            dest.rename(dest.with_suffix(".old"))
                            dest.write_bytes(DATA)
                            os.utime(dest, ns=(old.st_atime_ns, old.st_mtime_ns))
                        elif action == "overwrite":
                            dest.write_bytes(b"z"*len(DATA))
                            os.utime(dest, ns=(old.st_atime_ns, old.st_mtime_ns))
                        elif action == "link":
                            (dest.parent/"second").hardlink_to(dest)
                        elif action == "chmod":
                            dest.chmod(old.st_mode ^ 0o100)
                        else:
                            dest.parent.rename(dest.parent.with_name("displaced"))
                    with self.assertRaises((database.StateError, OSError)), recovery.session(cfg, mutate) as s:
                        s.store(finding(cfg, mode))
                    self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_missing_stage_or_added_link(self):
        for action in ("remove", "add", "source_link"):
            with self.subTest(action=action), sandbox() as cfg:
                def fault(stage):
                    if stage == "before_link":
                        temp = next(cfg.archive.rglob("*.tmp"))
                        if action == "remove":
                            temp.unlink()
                        elif action == "add":
                            (temp.parent/"extra").hardlink_to(temp)
                        else:
                            (cfg.incoming/"link").hardlink_to(claims(cfg)[0])
                with self.assertRaises((database.StateError, OSError)), recovery.session(cfg, fault) as s:
                    s.store(finding(cfg))
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_descriptor_number_reused_or_lost(self):
        for action in ("reused", "lost"):
            with self.subTest(action=action), sandbox() as cfg:
                original = storage.VerifiedFile.read
                fds = []
                def remember(fd):
                    fds.append(fd)
                    return original(fd)
                def fault(stage):
                    if stage == "final_removal_check":
                        if action == "lost":
                            os.close(fds[1])
                        else:
                            os.dup2(fds[0], fds[1], inheritable=False)
                initial = descriptors()
                with (patch.object(storage.VerifiedFile, "read", remember), recovery.session(cfg, fault) as s,
                      self.assertRaises((OSError, database.StateError))):
                    s.store(finding(cfg))
                self.assertEqual(initial, descriptors())
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_owner_and_group_fingerprint_without_chown(self):
        from types import SimpleNamespace
        with sandbox() as cfg:
            path = cfg.incoming/SOURCE
            with path.open("rb") as file:
                pinned = storage.VerifiedFile.read(file.fileno())
                info = pinned.info
                fields = {key: getattr(info, key) for key in
                          ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns", "st_ctime_ns",
                           "st_uid", "st_gid", "st_nlink")}
                for field in ("st_uid", "st_gid"):
                    changed = SimpleNamespace(**{**fields, field: fields[field]+1})
                    with patch("os.fstat", return_value=changed), self.assertRaises(database.StateError):
                        pinned.check()

    def test_existing_duplicate_links_and_replay_baseline(self):
        for changed in (False, True):
            with self.subTest(changed=changed), sandbox(mode="duplicate") as cfg:
                path = cfg.archive/"existing.jpg"
                (cfg.archive/"history.jpg").hardlink_to(path)
                stop_at(cfg, "RECORDED", "duplicate")
                with database.readonly(cfg) as db:
                    saved = json.loads(db.execute("SELECT payload FROM recovery_intents").fetchone()[0])
                    self.assertEqual(saved["duplicate_links"], 2)
                if changed:
                    (cfg.archive/"third.jpg").hardlink_to(path)
                    with self.assertRaisesRegex(database.StateError, "Duplicate link count"):
                        recover(cfg)
                    self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                else:
                    self.assertEqual(recover(cfg), [path])
                    self.assertEqual(path.stat().st_nlink, 2)

    def test_old_recorded_intent_rehashes_both_files(self):
        with sandbox(mode="duplicate") as cfg:
            stop_at(cfg, "RECORDED", "duplicate")
            with database.writer(cfg) as db:
                saved = json.loads(db.execute("SELECT payload FROM recovery_intents").fetchone()[0])
                del saved["duplicate_links"]
                db.execute("UPDATE recovery_intents SET payload=?", (json.dumps(saved).encode(),))
            with observe(len(DATA)) as stats:
                recover(cfg)
            self.assertEqual(stats, {"bytes": 2*len(DATA), "hashes": 2})

    def test_replay_does_not_trust_matching_stat_alone(self):
        for event in ("STAGED", "RECORDED"):
            with self.subTest(event=event), sandbox() as cfg:
                stop_at(cfg, event)
                # Model unread corruption without a change to the saved fingerprint.
                read = os.read
                def fault(fd, length):
                    block = read(fd, length)
                    if block and Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(cfg.archive):
                        return b"!" + block[1:]
                    return block
                with patch("os.read", fault), self.assertRaisesRegex(database.StateError, "SHA-256"):
                    recover(cfg)
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                self.assertEqual(recover(cfg), [cfg.archive/TARGET])
