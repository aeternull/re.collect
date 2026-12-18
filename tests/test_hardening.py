"""Adversarial storage tests confined to disposable local fixtures."""

from dataclasses import replace
from datetime import datetime
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.timing import scaled
from re_collect import archive, database, filesystem, metadata, naming, recovery, scanner, storage
from re_collect.config import ConfigError, Hook, load_config
from re_collect.logging_setup import WarningLog
from tests.test_storage import DATA, SOURCE, TARGET, claims, finding, recover, sandbox, stop_at


def intent(cfg):
    with database.readonly(cfg) as db:
        return json.loads(db.execute("SELECT payload FROM recovery_intents").fetchone()[0])


class HardeningTests(unittest.TestCase):
    def test_atomic_readiness(self):
        with sandbox() as cfg:
            self.assertEqual(cfg.readiness, "stable")
            path = cfg.incoming/SOURCE
            path.write_bytes(b"")
            cfg.source.write_text(cfg.source.read_text().replace(
                "min_file_age=0", 'readiness="atomic"\nmin_file_age=10000'))
            cfg = load_config(cfg.source)
            item, = scanner.scan(cfg, wait=lambda _: self.fail("unexpected stability wait"))
            self.assertEqual(item.analysis.status, "rejected")
            with recovery.session(cfg) as s:
                self.assertEqual(s.store(item).read_bytes(), b"")
            cfg.source.write_text(cfg.source.read_text().replace('atomic', 'unsafe'))
            with self.assertRaises(ConfigError):
                load_config(cfg.source)

    def test_conflicting_json_and_unknown_format(self):
        for key in ("SourceFile", "File:FileType"):
            row = '[{"SourceFile":"/proc/self/fd/7","File:FileType":"JPEG","%s":"PDF"}]' % key
            self.assertEqual(metadata.extract([7], lambda _: row)[7].status, "error")
        with sandbox() as cfg:
            self.assertEqual(metadata.classify({"File:FileType": "NEWFMT"}, "a.jpg", cfg,
                                               datetime.now(cfg.timezone)).status, "error")

    def test_nested_bind_and_file_mounts(self):
        with sandbox() as cfg:
            for path in (cfg.archive/"sub dir", cfg.incoming/SOURCE, cfg.rejected/"m", cfg.lock):
                mount = os.fsencode(path).replace(b" ", b"\\040")
                line = b"52 21 8:1 / " + mount + b" rw - ext4 /dev/x rw\n"
                with patch("re_collect.filesystem.open", return_value=io.BytesIO(line)):
                    with self.assertRaises(OSError) as exc:
                        filesystem.check_mounts(cfg.archive, cfg.rejected, cfg.incoming, cfg.lock.parent)
                    self.assertEqual(exc.exception.errno, errno.EXDEV)
            with filesystem.directory(Path("/")) as a, filesystem.directory(Path("/proc")) as b:
                with self.assertRaises(OSError):
                    filesystem.same_mount(a, b)

    def test_custom_destination_on_nested_mount(self):
        with sandbox() as cfg:
            cfg = replace(cfg, dated_directory="{MMM}", dated_stem="photo")
            _, dest = naming.destination(cfg, finding(cfg), 2024)
            self.assertEqual(dest, Path("Jan/photo.jpg"))
            mount = os.fsencode(cfg.archive / dest.parent)
            line = b"52 21 8:1 / " + mount + b" rw - ext4 /dev/x rw\n"
            with patch("re_collect.filesystem.open", return_value=io.BytesIO(line)):
                with self.assertRaises(OSError) as exc:
                    with database.writer(cfg):
                        self.fail("Nested mount accepted")
            self.assertEqual(exc.exception.errno, errno.EXDEV)
            self.assertEqual((cfg.incoming / SOURCE).read_bytes(), DATA)

    def test_schema_prefix(self):
        with sandbox() as cfg:
            with database.writer(cfg) as db:
                db.execute("CREATE TABLE sqliteXunexpected (x INT)")
            with self.assertRaisesRegex(database.StateError, "schema"), database.writer(cfg):
                self.fail()

    def test_control_replaced(self):
        for name in ("lock", "database"):
            with self.subTest(name=name), sandbox() as cfg, database.writer(cfg) as db:
                path = getattr(cfg, name)
                path.rename(path.with_suffix(".saved"))
                path.touch()
                with self.assertRaisesRegex(database.StateError, "Replaced control"):
                    recovery.Storage(cfg, db, lambda _: None)
                self.assertEqual((cfg.incoming/SOURCE).read_bytes(), DATA)

    def test_stale_prepared_and_replacement(self):
        with sandbox() as cfg:
            stop_at(cfg, "claim_directory")
            (cfg.incoming/SOURCE).write_bytes(b"replacement")
            self.assertEqual(recover(cfg), [])
            self.assertEqual((cfg.incoming/SOURCE).read_bytes(), b"replacement")
            self.assertFalse(list((cfg.incoming/".processing").iterdir()))
            with database.readonly(cfg) as db:
                self.assertEqual(database.statistics(db)["recovery_intents"], 0)

    def test_existing_private_directory(self):
        with sandbox() as cfg:
            stop_at(cfg, "PREPARED")
            folder = cfg.incoming/".processing"/intent(cfg)["id"]
            folder.parent.mkdir(mode=0o700)
            folder.mkdir(mode=0o700)
            with self.assertRaisesRegex(database.StateError, "Unproven"):
                recover(cfg)
            self.assertTrue(folder.exists())
            self.assertEqual((cfg.incoming/SOURCE).read_bytes(), DATA)

    def test_orphan(self):
        with sandbox() as cfg:
            folder = cfg.incoming/".processing"
            folder.mkdir(mode=0o700)
            unknown = folder/"orphan"
            unknown.write_bytes(DATA)
            with self.assertRaisesRegex(database.StateError, "Orphan"):
                recover(cfg)
            self.assertEqual(unknown.read_bytes(), DATA)

    def test_independent_work(self):
        with sandbox() as cfg:
            stop_at(cfg, "RECORDED")
            (cfg.archive/TARGET).write_bytes(b"unrelated")
            other = SOURCE.with_name("another.jpg")
            (cfg.incoming/other).write_bytes(b"another")
            item = finding_for(cfg, other)
            with recovery.session(cfg) as s:
                self.assertEqual(s.recover(isolate=True), [])
                self.assertEqual(len(s.issues), 1)
                self.assertEqual(s.store(item).read_bytes(), b"another")
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertEqual((cfg.archive/TARGET).read_bytes(), b"unrelated")

    def test_record_evidence(self):
        for table in ("archive_files", "hook_state"):
            with self.subTest(table=table), sandbox() as cfg:
                stop_at(cfg, "RECORDED")
                with database.writer(cfg) as db:
                    db.execute("DELETE FROM " + table)
                for _ in range(2):
                    with self.assertRaises(database.StateError):
                        recover(cfg)
                    self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_hook_snapshot(self):
        with sandbox() as cfg:
            stop_at(cfg, "STAGED")
            with self.assertRaisesRegex(database.StateError, "Hook command changed"):
                recover(replace(cfg, hooks=(Hook("gallery", ("/other",)),)))
            recover(replace(cfg, hooks=(Hook("added", ("/new",)),)))
            with database.readonly(cfg) as db:
                self.assertEqual(db.execute("SELECT id,pending FROM hook_state").fetchall(),
                                 [("gallery", 1)])

    def test_pinned_original_directory(self):
        with sandbox() as cfg:
            original = (cfg.incoming/SOURCE).parent
            moved = original.with_name("relocated")
            def move(event):
                if event == "renamed":
                    original.rename(moved)
            with recovery.session(cfg, move) as s:
                self.assertEqual(s.store(finding(cfg)).read_bytes(), DATA)

    def test_staging_inode_reuse(self):
        # Another process can acquire the freed inode. Retry only fixture setup
        # and retain other allocations so the same wrong inode cannot cycle.
        for _ in range(4):
            with sandbox() as cfg:
                stop_at(cfg, "STAGED")
                temp = next(cfg.archive.rglob("*.tmp"))
                info = temp.stat()
                temp.unlink()
                for n in range(256):
                    temp.write_bytes(DATA)
                    os.utime(temp, ns=(info.st_mtime_ns, info.st_mtime_ns))
                    if temp.stat().st_ino == info.st_ino:
                        break
                    temp.rename(temp.with_name(f"unused-{n}"))
                else:
                    continue
                self.assertNotEqual(temp.stat().st_ctime_ns, info.st_ctime_ns)
                for _ in range(2):
                    with self.assertRaises(database.StateError):
                        recover(cfg)
                    self.assertEqual(temp.read_bytes(), DATA)
                    self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                    self.assertFalse((cfg.archive/TARGET).exists())
                return
        self.skipTest("Allocator did not reuse inode")

    def test_link_source_swap(self):
        with sandbox() as cfg:
            def swap(event):
                if event == "before_link":
                    tmp = next(cfg.archive.rglob("*.tmp"))
                    tmp.rename(tmp.with_suffix(".saved"))
                    tmp.symlink_to("missing")
            with self.assertRaises(database.StateError), recovery.session(cfg, swap) as s:
                s.store(finding(cfg))
            self.assertFalse(os.path.lexists(cfg.archive/TARGET))
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_last_check(self):
        for mode in ("archive", "duplicate", "rejected"):
            for action in ("write", "replace"):
                with self.subTest(mode=mode, action=action), sandbox(mode=mode) as cfg:
                    dst = {"archive": cfg.archive/TARGET, "duplicate": cfg.archive/"existing.jpg",
                           "rejected": cfg.rejected/SOURCE}[mode]
                    def change(event):
                        if event == "final_removal_check":
                            if action == "write":
                                writer.write(b"more")
                            else:
                                dst.rename(dst.with_suffix(".old"))
                                dst.write_bytes(b"unrelated")
                    with (self.assertRaises(database.StateError),
                          (cfg.incoming/SOURCE).open("ab", buffering=0) as writer,
                          recovery.session(cfg, change) as s):
                        s.store(finding(cfg, mode))
                    self.assertEqual(claims(cfg)[0].read_bytes(),
                                     DATA + (b"more" if action == "write" else b""))
                    self.assertEqual(dst.read_bytes(), DATA if action == "write" else b"unrelated")

    def test_partial_naming_policy_blocks_recovery(self):
        for key in ("dated_directory", "dated_stem"):
            with self.subTest(key=key), sandbox() as cfg:
                stop_at(cfg, "CLAIMED")
                saved = intent(cfg)
                del saved[key]
                with database.writer(cfg) as db:
                    db.execute("UPDATE recovery_intents SET payload=?", (json.dumps(saved).encode(),))
                    db.commit()
                with self.assertRaisesRegex(database.StateError, "Incomplete recovery naming"):
                    recover(cfg)
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                self.assertEqual(intent(cfg), saved)

    def test_reanalysis_keeps_original_naming_policy(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), sandbox() as cfg:
                if not legacy:
                    with cfg.source.open("a") as stream:
                        stream.write('\n[naming]\ndated_directory="{MMM}"\ndated_stem="saved"\n')
                stop_at(cfg, "CLAIMED")
                if legacy:
                    saved = intent(cfg)
                    del saved["dated_directory"], saved["dated_stem"]
                    with database.writer(cfg) as db:
                        db.execute("UPDATE recovery_intents SET payload=?", (json.dumps(saved).encode(),))
                        db.commit()
                claims(cfg)[0].write_bytes(b"changed")
                cfg.source.write_text(cfg.source.read_text().split("[naming]")[0] +
                                      '[naming]\ndated_directory="new"\ndated_stem="new"\n')
                cfg = load_config(cfg.source)
                with patch("re_collect.recovery.time.sleep"), patch(
                    "re_collect.metadata.extract", side_effect=lambda fds: {
                        fd: {"File:FileType": "JPEG", "ExifIFD:DateTimeOriginal": "2024:01:02 03:04:05"}
                        for fd in fds}):
                    final, = recover(cfg)
                self.assertEqual(final, cfg.archive / (TARGET if legacy else Path("Jan/saved.jpg")))
                self.assertEqual(final.read_bytes(), b"changed")

    def test_legacy_recorded_replay_preserves_hook_generation(self):
        for state in ("RECORDED", "SOURCE_REMOVED"):
            with self.subTest(state=state), sandbox() as cfg:
                stop_at(cfg, state)
                saved = intent(cfg)
                del saved["dated_directory"], saved["dated_stem"]
                with database.writer(cfg) as db:
                    db.execute("UPDATE recovery_intents SET payload=?", (json.dumps(saved).encode(),))
                    hooks = db.execute("SELECT * FROM hook_state").fetchall()
                self.assertTrue(hooks)
                self.assertEqual(recover(cfg), [cfg.archive / TARGET])
                self.assertEqual(recover(cfg), [])
                self.assertEqual((cfg.archive / TARGET).read_bytes(), DATA)
                with database.readonly(cfg) as db:
                    self.assertEqual(db.execute("SELECT * FROM hook_state").fetchall(), hooks)

    def test_reindex_preserves_evidence_during_durability_incident(self):
        with sandbox() as cfg:
            stop_at(cfg, "RECORDED")
            saved = intent(cfg)
            saved["uncertain"] = "device failure"
            with database.writer(cfg) as db:
                db.execute("UPDATE recovery_intents SET payload=?", (json.dumps(saved).encode(),))
                before = list(db.iterdump())
                for full in (False, True):
                    with self.subTest(full=full), patch.object(archive, "_planned_entries") as walk:
                        with self.assertRaisesRegex(database.StateError, "Uncertain durability"):
                            archive.reconcile(db, cfg, full)
                        walk.assert_not_called()
                        self.assertEqual(list(db.iterdump()), before)

    def test_reanalyze_after_restart(self):
        for event in ("renamed", "CLAIMED", "PLANNED", "STAGED"):
            with self.subTest(event=event), sandbox() as cfg:
                stop_at(cfg, event)
                claims(cfg)[0].write_bytes(b"")
                with patch("re_collect.recovery.time.sleep"):
                    final, = recover(cfg)
                self.assertEqual(final, cfg.rejected/SOURCE)
                self.assertEqual(final.read_bytes(), b"")
                self.assertFalse(list(cfg.archive.rglob("*.tmp")))
                self.assertFalse(claims(cfg))

    def test_partial_writes(self):
        for code in (errno.ENOSPC, errno.EIO):
            with sandbox() as cfg:
                data = DATA * 1024
                (cfg.incoming/SOURCE).write_bytes(data)
                write = os.write
                calls = 0
                def short(fd, block):
                    nonlocal calls
                    calls += 1
                    if calls == 5:
                        raise OSError(code, "injected")
                    return write(fd, block[:300000])
                with recovery.session(cfg) as s, patch("os.write", short), self.assertRaises(OSError):
                    s.store(finding(cfg))
                self.assertEqual(calls, 5)
                self.assertEqual(claims(cfg)[0].read_bytes(), data)
                if code == errno.ENOSPC:
                    self.assertEqual(recover(cfg)[0].read_bytes(), data)
                else:
                    self.assertTrue(intent(cfg)["uncertain"])
                    for _ in range(2):
                        with self.assertRaises(database.StateError):
                            recover(cfg)

    def test_ancestor_lost_before_staging(self):
        with sandbox() as cfg:
            year = cfg.archive/"2024"
            year.mkdir()
            stop_at(cfg, "PLANNED")
            year.rename(cfg.archive/"offline")
            year.mkdir()
            with self.assertRaisesRegex(database.StateError, "ancestor changed"):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertFalse(any(year.iterdir()))

    def test_orphan_staging_check(self):
        with sandbox() as cfg:
            name = ".re_collect-" + "0"*32 + ".tmp"
            path = cfg.archive/name
            path.write_bytes(DATA)
            with database.readonly(cfg) as db:
                self.assertEqual(archive.check(db, cfg)["staging"], [name])
            self.assertEqual(path.read_bytes(), DATA)

    def test_unrelated_same_timestamp(self):
        with sandbox() as cfg:
            stop_at(cfg, "RECORDED")
            (cfg.archive/TARGET).unlink()
            other = SOURCE.with_name("another.jpg")
            (cfg.incoming/other).write_bytes(b"another")
            item = replace(finding_for(cfg, other), analysis=metadata.Analysis(
                "dated", "fixture", "photo", "jpg", False,
                metadata.Capture(datetime(2024,1,2,3,4,5,tzinfo=cfg.timezone), "filename")))
            with recovery.session(cfg) as session:
                session.recover(isolate=True)
                final = session.store(item)
            self.assertTrue(final.name.endswith("_001.jpg"))
            self.assertFalse((cfg.archive/TARGET).exists())
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_later_incident_blocks_earlier_replay(self):
        with sandbox() as cfg:
            stop_at(cfg, "CLAIMED")
            second = intent(cfg)
            second["id"] = "c"*32
            second["uncertain"] = "device failure"
            with database.writer(cfg) as db:
                db.execute("INSERT INTO recovery_intents VALUES (?,?,?)",
                           (second["id"], "CLAIMED", json.dumps(second).encode()))
            with recovery.session(cfg) as session, self.assertRaisesRegex(
                    database.StateError, "Uncertain durability"):
                session.recover(isolate=True)
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertFalse(any(cfg.archive.iterdir()))

    def test_real_claim_analysis_uses_original_name(self):
        if not shutil.which("exiftool"):
            self.skipTest("ExifTool unavailable")
        with sandbox() as cfg:
            source = SOURCE.with_name("PXL_20240102_230000123.dat")
            (cfg.incoming/source).write_bytes(DATA)
            def stop(event):
                if event == "CLAIMED":
                    raise InterruptedError()
            with self.assertRaises(InterruptedError), recovery.session(cfg, stop) as s:
                s.store(finding_for(cfg, source))
            import base64
            data = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
            claims(cfg)[0].write_bytes(data)
            final, = recover(cfg)
            self.assertEqual(final, cfg.archive/"2024/01/2024-01-03_01-00-00.png")
            self.assertEqual(final.read_bytes(), data)

    def test_hot_journal(self):
        with sandbox() as cfg:
            script = """
import os, signal, sys, sqlite3
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=3")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE settings SET initialized=0")
db.execute("CREATE TABLE spill(x BLOB)")
for _ in range(128):
    db.execute("INSERT INTO spill VALUES(zeroblob(8192))")
os.kill(os.getpid(), signal.SIGKILL)
"""
            p = subprocess.run([sys.executable, "-B", "-c", script, cfg.database], timeout=scaled(10))
            self.assertEqual(p.returncode, -signal.SIGKILL)
            journal = Path(str(cfg.database)+"-journal")
            before = journal.read_bytes()
            self.assertEqual(before[:8].hex(), "d9d505f920a163d7")
            with self.assertRaises(database.StateError), database.readonly(cfg):
                self.fail()
            self.assertEqual(journal.read_bytes(), before)
            with database.writer(cfg) as db:
                self.assertTrue(database.statistics(db)["initialized"])
            self.assertFalse(journal.exists())

    def test_missing_database_dry_run(self):
        with sandbox() as cfg:
            cfg.database.rename(cfg.database.with_suffix(".saved"))
            with patch("re_collect.naming.scan", return_value=[finding(cfg)]):
                self.assertIn("offline", naming.dry_run(cfg)["warning"])
            self.assertFalse(cfg.database.exists())

    def test_fd_leak(self):
        with sandbox() as cfg:
            cfg.logging.error_file.parent.mkdir()
            with filesystem.directory(cfg.logging.error_file.parent) as parent:
                log = WarningLog(cfg.logging, parent)
                count = len(os.listdir("/proc/self/fd"))
                with patch("os.fstat", side_effect=OSError(errno.EIO, "injected")):
                    for _ in range(30):
                        with self.assertRaises(OSError):
                            log._open()
                self.assertEqual(len(os.listdir("/proc/self/fd")), count)

    @unittest.skipUnless(shutil.which("setfacl"), "setfacl unavailable")
    def test_default_acl(self):
        for other, expected in (("---", 0o660), ("r-x", 0o664)):
            with sandbox() as cfg:
                cfg.archive.chmod(0o2770)
                subprocess.run(["setfacl", "-m", "d:u::rwx,d:g::rwx,d:o::"+other,
                                cfg.archive], check=True, timeout=scaled(10))
                old = os.umask(0o007)
                try:
                    with recovery.session(cfg) as s:
                        final = s.store(finding(cfg))
                finally:
                    os.umask(old)
                self.assertEqual(final.stat().st_mode & 0o777, expected)
                self.assertEqual(final.parent.stat().st_mode & 0o7777,
                                 0o2770 if other == "---" else 0o2775)
                self.assertEqual(final.stat().st_gid, cfg.archive.stat().st_gid)


def finding_for(cfg, relative):
    return scanner.Finding(relative, metadata.Analysis("rejected", "fixture"),
                           archive.fingerprint(cfg.incoming/relative))


def measure(cfg, mode, replay=False):
    counts = [0, 0, 0]
    original = filesystem.digest_fd
    copy = storage.copy_bytes

    def digest(fd):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        counts[0 if path.is_relative_to(cfg.incoming) else 1] += 1
        return original(fd)

    def transfer(*args):
        counts[2] += 1
        return copy(*args)

    with (patch.object(storage, "digest_fd", digest), patch.object(archive, "digest_fd", digest),
          patch.object(storage, "copy_bytes", transfer), recovery.session(cfg) as session):
        if replay:
            session.recover()
        else:
            session.store(finding(cfg, mode))
    return counts


class ReplayAuditTests(unittest.TestCase):
    def test_read_budget(self):
        for mode, counts in (("archive", [2, 1, 1]), ("duplicate", [2, 1, 0]),
                             ("rejected", [2, 1, 1])):
            with self.subTest(mode=mode), sandbox(mode=mode) as cfg:
                self.assertEqual(measure(cfg, mode), counts)
            with sandbox(mode=mode) as cfg:
                stop_at(cfg, "RECORDED", mode)
                self.assertEqual(measure(cfg, mode, True), [1, 1, 0])

    def test_unknown_commit_result_both_sides(self):
        for event in ("before_RECORDED", "RECORDED"):
            with self.subTest(event=event), sandbox() as cfg:
                def lose_result(point):
                    if point == event:
                        raise database.sqlite3.OperationalError("lost commit response")
                with self.assertRaises(database.sqlite3.Error), recovery.session(cfg, lose_result) as s:
                    s.store(finding(cfg))
                self.assertEqual(intent(cfg)["state"], "RECORDED" if event == "RECORDED" else "PUBLISHED")
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                recover(cfg)
                self.assertEqual(recover(cfg), [])
                with database.readonly(cfg) as db:
                    self.assertEqual(db.execute("SELECT id,pending FROM hook_state").fetchall(),
                                     [("gallery", 1)])
                    self.assertEqual(archive.indexed(db)[TARGET].digest, hashlib.sha256(DATA).digest())

    def test_repeated_reanalysis_interruption(self):
        script = """
import os, signal, sys
from unittest.mock import patch
from re_collect import recovery, config
def kill(event):
    if event == sys.argv[2]:
        os.kill(os.getpid(), signal.SIGKILL)
with recovery.session(config.load_config(sys.argv[1]), kill) as s, patch("time.sleep"):
    s.recover()
"""
        with sandbox() as cfg:
            stop_at(cfg, "STAGED")
            claims(cfg)[0].write_bytes(b"")
            for event in ("reset_staging", "reset_unlinked", "reanalyzed"):
                proc = subprocess.run([sys.executable, "-B", "-c", script, cfg.source, event],
                                      timeout=scaled(10))
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                self.assertEqual(claims(cfg)[0].read_bytes(), b"")
            self.assertEqual(recover(cfg), [cfg.rejected/SOURCE])
            self.assertEqual(recover(cfg), [])

    def test_lost_or_changed_record(self):
        with sandbox() as cfg:
            stop_at(cfg, "RECORDED")
            saved = intent(cfg)
            saved["claimed"] = None
            with database.writer(cfg) as db:
                db.execute("UPDATE recovery_intents SET payload=?", (json.dumps(saved).encode(),))
            with self.assertRaisesRegex(database.StateError, "claim identity"):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_published_directory_io_failure(self):
        with sandbox() as cfg:
            stop_at(cfg, "linked")
            location = (cfg.archive/TARGET).parent.stat()
            sync = os.fsync
            def fail(fd):
                if os.path.samestat(location, os.fstat(fd)):
                    raise OSError(errno.ENOSPC, "writeback failed")
                sync(fd)
            with patch("os.fsync", fail), self.assertRaises(OSError):
                recover(cfg)
            self.assertTrue(intent(cfg)["uncertain"])
            with self.assertRaisesRegex(database.StateError, "Uncertain durability"):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_collision_limit_and_replay(self):
        with sandbox() as cfg:
            stop_at(cfg, "STAGED")
            with patch("os.link", side_effect=FileExistsError()), self.assertRaisesRegex(
                    database.StateError, "Repeated concurrent"):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertEqual(recover(cfg)[0].read_bytes(), DATA)

    def test_standalone_probe(self):
        with sandbox() as cfg:
            root = cfg.source.parent
            before = set(root.iterdir())
            probe = Path(__file__).resolve().parents[1]/"tools"/"compatibility_probe.py"
            result = subprocess.run([sys.executable, "-I", "-B", probe, *([root]*4)],
                                    capture_output=True, timeout=scaled(15))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"PASS:", result.stdout)
            self.assertEqual(before, set(root.iterdir()))

    def test_large_multiblock_copy(self):
        with sandbox() as cfg:
            data = DATA * 1000
            (cfg.incoming/SOURCE).write_bytes(data)
            write = os.write
            with recovery.session(cfg) as session, patch(
                    "os.write", side_effect=lambda fd, block: write(fd, block[:100000])):
                final = session.store(finding(cfg))
            self.assertEqual(final.read_bytes(), data)
            self.assertEqual([p for p in cfg.archive.rglob("*") if p.is_file()], [final])
            self.assertFalse(any(cfg.rejected.iterdir()))

    def test_unknown_tag_does_not_poison_sibling(self):
        raw = ('[{"SourceFile":"/proc/self/fd/8","File:FileType":"JPEG","File:FileType":"PDF"},'
               '{"SourceFile":"/proc/self/fd/9","File:FileType":"PNG"}]')
        rows = metadata.extract([8, 9], lambda _: raw)
        self.assertEqual(rows[8].status, "error")
        self.assertEqual(rows[9]["File:FileType"], "PNG")
