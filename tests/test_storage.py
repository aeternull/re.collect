"""Synthetic transfers only. No configured user directories are used."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
import errno
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.timing import scaled
from re_collect import archive, database, recovery
from re_collect.config import ConfigError, load_config
from re_collect.dates import Capture
from re_collect.metadata import Analysis
from re_collect.scanner import Finding

DATA = b"synthetic-original" * 153
STAMP = 1600000000123456789
SOURCE = Path("alice/photos/trip/image.jpg")
TARGET = Path("2024/01/2024-01-02_03-04-05.jpg")
STATES = "PREPARED CLAIMED PLANNED STAGED PUBLISHED RECORDED SOURCE_REMOVED COMPLETE".split()
EVENTS = (STATES + ["before_" + s for s in STATES] + """
before_directory_identity directory_identity before_claim_directory claim_directory before_rename renamed claim_synced incoming_synced
before_target_directory target_directory temp_created before_temporary_identity
temporary_identity before_named_identity named_identity copy_chunk copy_written copy_verified copy_synced temp_linked temp_synced
before_link linked publication_synced temp_removed record_synced before_claim_removal final_removal_check
claim_removed removal_synced directory_removed cleanup_synced before_retire retired
""".split())


EVENTS.extend(f"{scope}_{action}_{n}" for scope in ("processing", "destination")
              for action in ("mkdir", "child_sync", "parent_sync") for n in range(2))


@contextmanager
def sandbox(other=None, mode='archive'):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        cfgfile = base/'config.toml'
        cfgfile.write_text(f'''[paths]
incoming="{base}/in"
archive="{other or base}/archive"
rejected="{base}/rejected"
database="{base}/state/index.db"
[logging]
error_file="{base}/log/error.log"
[import]
min_file_age=0
stability_interval=1
timezone="Europe/Kyiv"
[categories.photos]
destination="."
[[hooks.post_import]]
id="gallery"
command=["/bin/true"]
''')
        cfg = load_config(cfgfile)
        cfg.archive.mkdir()
        cfg.rejected.mkdir()
        path = cfg.incoming/SOURCE
        path.parent.mkdir(parents=True)
        path.write_bytes(DATA)
        os.utime(path, ns=(STAMP, STAMP))
        if mode == 'duplicate':
            (cfg.archive/'existing.jpg').write_bytes(DATA)
        with database.writer(cfg) as db:
            archive.reconcile(db,cfg)
        yield cfg


def finding(cfg, mode='archive'):
    instant = datetime(2024,1,2,3,4,5,999000,tzinfo=cfg.timezone)
    analysis = Analysis('dated','fixture','photo','jpg',False,Capture(instant,'filename'))
    if mode == 'rejected':
        analysis = Analysis('rejected','unsupported')
    if mode == 'undated':
        analysis = replace(analysis,status='undated',capture=Capture(None,None))
    return Finding(SOURCE, analysis, archive.fingerprint(cfg.incoming/SOURCE))


def claims(cfg):
    return list((cfg.incoming/'.processing').glob('*/source'))


def interrupt(cfg, event, mode='archive'):
    def checkpoint(stage):
        if event in ("before_collision", "collision") and stage == "STAGED":
            (cfg.archive/TARGET).write_bytes(b"other")
        if stage == event:
            os.kill(os.getpid(),signal.SIGKILL)
    with recovery.session(cfg,checkpoint) as session:
        session.store(finding(cfg,mode))


def stop_at(cfg, event, mode='archive'):
    child = """from tests.test_storage import interrupt,load_config
import sys
interrupt(load_config(sys.argv[1]), sys.argv[2], sys.argv[3])
"""
    process = subprocess.run([sys.executable,'-B','-c',child,cfg.source,event,mode],timeout=scaled(15))
    if process.returncode != -signal.SIGKILL:
        raise AssertionError(f"Missed SIGKILL at {event}: {process.returncode}")


def recover(cfg):
    with recovery.session(cfg) as session:
        return session.recover()


class RecoveryTests(unittest.TestCase):
    def assert_retained(self,cfg):
        paths = [cfg.incoming/SOURCE, *claims(cfg), cfg.archive/TARGET,
                 cfg.rejected/SOURCE, cfg.archive/'existing.jpg']
        self.assertTrue(any(p.is_file() and p.read_bytes() == DATA for p in paths))

    def assert_complete(self,cfg,mode='archive'):
        self.assertEqual(recover(cfg), [])
        self.assertFalse(claims(cfg))
        self.assertFalse(list(cfg.archive.rglob('*.tmp')))
        self.assertFalse(list(cfg.rejected.rglob('*.tmp')))
        self.assertFalse(list((cfg.incoming/'.processing').glob('*')))
        if mode != 'archive':
            self.assertFalse((cfg.incoming/SOURCE).exists())
        with database.readonly(cfg) as db:
            self.assertEqual(database.statistics(db)['recovery_intents'],0)
            rows = db.execute("SELECT pending FROM hook_state").fetchall()
            self.assertEqual(rows, [(1,)] if mode=='archive' else [])
            self.assertEqual(len(archive.indexed(db)), int(mode!='rejected'))

    def test_sigkill_transitions(self):
        for event in EVENTS:
            with self.subTest(event=event), sandbox() as cfg:
                stop_at(cfg,event)
                self.assert_retained(cfg)
                if event == 'before_PREPARED':
                    self.assertEqual(recover(cfg),[])
                    self.assertEqual((cfg.incoming/SOURCE).read_bytes(),DATA)
                    continue
                if event == "before_directory_identity":
                    with self.assertRaisesRegex(database.StateError, "Unproven"):
                        recover(cfg)
                    self.assertEqual((cfg.incoming/SOURCE).read_bytes(), DATA)
                    continue
                if event == "before_named_identity":
                    with self.assertRaisesRegex(database.StateError, "Unidentified"):
                        recover(cfg)
                    self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                    self.assertEqual(next(cfg.archive.rglob('*.tmp')).read_bytes(), DATA)
                    continue
                if not event.startswith("processing_") and event not in (
                        'PREPARED','directory_identity','before_claim_directory','claim_directory','before_rename'):
                    self.assertFalse((cfg.incoming/SOURCE).exists())
                    (cfg.incoming/SOURCE).write_bytes(b'replacement')
                recover(cfg)
                self.assert_complete(cfg)
                self.assertEqual((cfg.archive/TARGET).read_bytes(),DATA)
                if not event.startswith("processing_") and event not in (
                        'PREPARED','directory_identity','before_claim_directory','claim_directory','before_rename'):
                    self.assertEqual((cfg.incoming/SOURCE).read_bytes(),b'replacement')
                else:
                    self.assertFalse((cfg.incoming/SOURCE).exists())

    def test_alternate_states(self):
        for mode in ('duplicate','rejected'):
            events = STATES + ['renamed','before_RECORDED','claim_removed']
            for event in events:
                if mode == 'duplicate' and event == 'STAGED':
                    continue
                with self.subTest(mode=mode,event=event), sandbox(mode=mode) as cfg:
                    stop_at(cfg,event,mode)
                    self.assert_retained(cfg)
                    if event in ("PREPARED", "before_RECORDED", "CLAIMED", "PLANNED",
                                 "STAGED", "renamed", "PUBLISHED", "RECORDED"):
                        source = cfg.incoming/SOURCE if event == "PREPARED" else claims(cfg)[0]
                        self.assertEqual(source.read_bytes(), DATA)
                    recover(cfg)
                    self.assert_complete(cfg,mode)
                    path = cfg.archive/'existing.jpg' if mode=='duplicate' else cfg.rejected/SOURCE
                    self.assertEqual(path.read_bytes(),DATA)
                    if mode=='rejected':
                        self.assertEqual(path.stat().st_mtime_ns,STAMP)

    def test_copy_cross_filesystems(self):
        if not Path('/dev/shm').is_dir() or os.stat('/dev/shm').st_dev == os.stat('/tmp').st_dev:
            self.skipTest("Distinct tmpfs unavailable")
        with tempfile.TemporaryDirectory(dir='/dev/shm') as other, sandbox(other) as cfg:
            self.assertNotEqual(cfg.incoming.stat().st_dev,cfg.archive.stat().st_dev)
            stop_at(cfg,'linked')
            recover(cfg)
            self.assertEqual((cfg.archive/TARGET).read_bytes(),DATA)
            self.assert_complete(cfg)

    def test_times(self):
        for mode,normalize in [('archive',True),('archive',False),('undated',True)]:
            with self.subTest(mode=mode,normalize=normalize), sandbox() as cfg:
                cfg = replace(cfg,normalize_mtime=normalize)
                item = finding(cfg,mode)
                with recovery.session(cfg) as session:
                    final = session.store(item)
                expected = STAMP
                if normalize and mode=='archive':
                    expected = int(item.analysis.capture.instant.timestamp())*10**9
                self.assertEqual(final.stat().st_mtime_ns,expected)
                self.assertEqual(final.read_bytes(),DATA)

    def test_collision_at_link(self):
        with sandbox() as cfg:
            def collide(event):
                if event == 'before_link' and not (cfg.archive/TARGET).exists():
                    (cfg.archive/TARGET).write_bytes(b'unrelated')
            with recovery.session(cfg,collide) as session:
                final = session.store(finding(cfg))
            self.assertEqual((cfg.archive/TARGET).read_bytes(),b'unrelated')
            self.assertEqual(final.name,'2024-01-02_03-04-05_001.jpg')
            self.assertEqual(final.read_bytes(),DATA)

    def test_before_rename_replacement(self):
        with sandbox() as cfg:
            def replace_source(event):
                if event=='before_rename':
                    (cfg.incoming/SOURCE).rename(cfg.incoming/'original')
                    (cfg.incoming/SOURCE).write_bytes(b'new')
            with self.assertRaises(database.StateError), recovery.session(cfg,replace_source) as session:
                session.store(finding(cfg))
            self.assertEqual((cfg.incoming/'original').read_bytes(),DATA)
            self.assertFalse(claims(cfg))
            self.assertEqual((cfg.incoming/SOURCE).read_bytes(), b'new')
            self.assertEqual(recover(cfg), [])
            self.assertEqual((cfg.incoming/SOURCE).read_bytes(), b'new')

    def test_concurrent_writer(self):
        with sandbox() as cfg, (cfg.incoming/SOURCE).open('ab',buffering=0) as writer:
            def write(event):
                if event=='copy_chunk':
                    writer.write(b'new')
            with self.assertRaises(database.StateError), recovery.session(cfg,write) as session:
                session.store(finding(cfg))
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA+b'new')
            with patch("re_collect.metadata.extract", side_effect=lambda fds: {
                    fds[0]: {"File:FileType": "PDF"}}):
                result, = recover(cfg)
            self.assertEqual(result, cfg.rejected/SOURCE)
            self.assertEqual(result.read_bytes(), DATA+b'new')
            self.assertFalse(claims(cfg))

    def test_storage_and_configuration(self):
        with sandbox() as cfg:
            stop_at(cfg,'RECORDED')
            cfg.archive.rename(cfg.archive.parent/'unmounted')
            with self.assertRaises(OSError):
                recover(cfg)
            cfg.archive.mkdir()
            with self.assertRaises(database.StateError):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
        with sandbox() as cfg:
            stop_at(cfg,'STAGED')
            for invalid in [replace(cfg,categories={'photos':Path('new')}),
                            replace(cfg,storage_identity={'archive':'expected'})]:
                with self.assertRaises((database.StateError,ConfigError,OSError)):
                    recover(invalid)
                self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
            recover(cfg)
            self.assert_complete(cfg)

    def test_copy_failure(self):
        for code in (errno.ENOSPC,errno.EIO):
            with self.subTest(code=code), sandbox() as cfg:
                with recovery.session(cfg) as session:
                    with patch('re_collect.storage.os.write',side_effect=OSError(code,'write')), \
                         self.assertRaises(OSError):
                        session.store(finding(cfg))
                self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
                self.assertFalse((cfg.archive/TARGET).exists())
                if code == errno.EIO:
                    with self.assertRaisesRegex(database.StateError, "Uncertain durability"):
                        recover(cfg)
                    continue
                recover(cfg)
                self.assert_complete(cfg)

    def test_wrong_copy(self):
        with sandbox() as cfg:
            with recovery.session(cfg) as session:
                with patch('re_collect.storage.copy_bytes',
                           side_effect=lambda src,dst,point: os.write(dst,b'bad')), \
                     self.assertRaisesRegex(database.StateError,'SHA-256'):
                    session.store(finding(cfg))
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
            self.assertFalse((cfg.archive/TARGET).exists())
            recover(cfg)
            self.assert_complete(cfg)

    def test_changed_destination(self):
        for mode in ('archive','rejected','duplicate'):
            with self.subTest(mode=mode), sandbox(mode=mode) as cfg:
                stop_at(cfg,'RECORDED',mode)
                path = {'archive':cfg.archive/TARGET,'rejected':cfg.rejected/SOURCE,
                        'duplicate':cfg.archive/'existing.jpg'}[mode]
                path.write_bytes(b'new')
                for _ in range(2):
                    with self.assertRaises(database.StateError):
                        recover(cfg)
                    self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
                    self.assertEqual(path.read_bytes(),b'new')

    def test_failed_sqlite_transaction(self):
        with sandbox() as cfg:
            def deny(action,table,*args):
                if action == sqlite3.SQLITE_INSERT and table == 'hook_state':
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            with recovery.session(cfg) as session:
                session.db.set_authorizer(deny)
                with self.assertRaises(sqlite3.DatabaseError):
                    session.store(finding(cfg))
                self.assertEqual(archive.indexed(session.db),{})
                self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
                self.assertEqual((cfg.archive/TARGET).read_bytes(),DATA)
            recover(cfg)
            self.assert_complete(cfg)

    def test_failed_file_sync(self):
        with sandbox() as cfg:
            with recovery.session(cfg) as session:
                original = os.fsync
                def fail_temp(fd):
                    if os.fstat(fd).st_nlink == 0:
                        raise OSError(errno.EIO,"sync failed")
                    original(fd)
                with patch('os.fsync',side_effect=fail_temp), self.assertRaises(OSError):
                    session.store(finding(cfg))
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertFalse((cfg.archive/TARGET).exists())
            with self.assertRaisesRegex(database.StateError, "Uncertain durability"):
                recover(cfg)

    def test_failed_directory_sync(self):
        for event in ('linked','claim_removed'):
            with self.subTest(event=event), sandbox() as cfg:
                stop_at(cfg,event)
                original = recovery.sync_directory
                expected = (cfg.archive/TARGET).parent if event == 'linked' else next(
                    (cfg.incoming/'.processing').iterdir())
                def fail_exact(fd):
                    if os.path.samestat(expected.stat(), os.fstat(fd)):
                        raise OSError(errno.EIO, "sync")
                    original(fd)
                with patch('re_collect.recovery.sync_directory',side_effect=fail_exact), \
                        self.assertRaises(OSError):
                    recover(cfg)
                self.assert_retained(cfg)
                if event == 'linked':
                    self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
                with self.assertRaisesRegex(database.StateError, "Uncertain durability"):
                    recover(cfg)

    def test_unrelated_temp_and_changed_permissions(self):
        with sandbox() as cfg:
            stop_at(cfg,'STAGED')
            temp = next(cfg.archive.rglob('*.tmp'))
            preserved = temp.parent/"preserved"
            temp.rename(preserved)
            temp.write_bytes(DATA)
            with self.assertRaises(database.StateError):
                recover(cfg)
            self.assertEqual(preserved.read_bytes(),DATA)
            self.assertEqual(temp.read_bytes(),DATA)
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
        with sandbox() as cfg:
            stop_at(cfg,'RECORDED')
            claims(cfg)[0].parent.chmod(0o755)
            with self.assertRaises(database.StateError):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)

    def test_repeated_recovery_crash(self):
        with sandbox() as cfg:
            stop_at(cfg,'linked')
            for event in ('PUBLISHED','before_RECORDED','RECORDED','claim_removed'):
                script = """from tests.test_storage import recovery,load_config
import sys,os,signal
def stop(stage):
    if stage == sys.argv[2]:
        os.kill(os.getpid(),signal.SIGKILL)
with recovery.session(load_config(sys.argv[1]),stop) as session:
    session.recover()
"""
                result = subprocess.run([sys.executable,'-B','-c',script,cfg.source,event],timeout=scaled(10))
                self.assertEqual(result.returncode,-signal.SIGKILL)
                self.assert_retained(cfg)
            recover(cfg)
            self.assert_complete(cfg)

    def test_no_replace_claim_collision(self):
        with sandbox() as cfg:
            def collide(event):
                if event == "before_rename":
                    folder = next((cfg.incoming/'.processing').iterdir())
                    (folder/'source').write_bytes(b'other')
            with self.assertRaises(FileExistsError), recovery.session(cfg,collide) as session:
                session.store(finding(cfg))
            self.assertEqual((cfg.incoming/SOURCE).read_bytes(),DATA)
            self.assertEqual(claims(cfg)[0].read_bytes(),b'other')
            with self.assertRaises(database.StateError):
                recover(cfg)

    def test_ancestor_swap_before_removal(self):
        with sandbox() as cfg:
            def swap(event):
                if event == "before_claim_removal":
                    folder = (cfg.archive/TARGET).parent
                    folder.rename(cfg.archive/'saved')
                    folder.symlink_to(cfg.archive/'saved')
            with self.assertRaises(OSError), recovery.session(cfg,swap) as session:
                session.store(finding(cfg))
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)

    def test_replaced_private_claim(self):
        with sandbox() as cfg:
            stop_at(cfg,'RECORDED')
            path = claims(cfg)[0]
            path.rename(path.parent/'original')
            path.write_bytes(b'new')
            with self.assertRaises(database.StateError):
                recover(cfg)
            self.assertEqual(path.read_bytes(),b'new')
            self.assertEqual((path.parent/'original').read_bytes(),DATA)

    def test_sigkill_collision(self):
        for event in ('before_collision','collision'):
            with self.subTest(event=event), sandbox() as cfg:
                stop_at(cfg,event)
                self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
                final, = recover(cfg)
                self.assertEqual(final.read_bytes(),DATA)
                self.assertEqual((cfg.archive/TARGET).read_bytes(),b'other')
                self.assertEqual(final.name,'2024-01-02_03-04-05_001.jpg')
                self.assert_complete(cfg)

    def test_failed_record_commit(self):
        with sandbox() as cfg:
            def deny_commit(action, verb, *args):
                if action == sqlite3.SQLITE_TRANSACTION and verb == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            def inject(event):
                if event == 'before_RECORDED':
                    session.db.set_authorizer(deny_commit)
            with recovery.session(cfg,inject) as session:
                with self.assertRaises(sqlite3.DatabaseError):
                    session.store(finding(cfg))
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)
            with database.readonly(cfg) as db:
                self.assertEqual(db.execute('SELECT state FROM recovery_intents').fetchone(),
                                 ('PUBLISHED',))
                self.assertFalse(archive.indexed(db))
                self.assertEqual(database.statistics(db)['hooks'],0)
            recover(cfg)
            self.assert_complete(cfg)

    def test_hook_state_preserved(self):
        with sandbox() as cfg, recovery.session(cfg) as session:
            db = session.db
            db.execute("INSERT INTO hook_state VALUES (?, ?, 5, 3, 6, 99, 1)",
                       ("gallery",recovery.hook_snapshot(cfg)['gallery']))
            session.store(finding(cfg))
            self.assertEqual(db.execute(
                "SELECT pending,completed,failures,next_attempt,failed FROM hook_state"
            ).fetchone(),(6,3,6,99,1))

    def test_hardlink_and_changed_source_after_record(self):
        with sandbox() as cfg:
            stop_at(cfg,'RECORDED')
            (cfg.incoming/'link').hardlink_to(claims(cfg)[0])
            with self.assertRaises(database.StateError):
                recover(cfg)
            self.assertEqual(claims(cfg)[0].read_bytes(),DATA)

    def test_zero_byte_rejection(self):
        with sandbox() as cfg:
            (cfg.incoming/SOURCE).write_bytes(b'')
            with recovery.session(cfg) as session:
                stored = session.store(finding(cfg,'rejected'))
            self.assertEqual(stored.read_bytes(),b'')
            self.assert_complete(cfg,'rejected')

    def test_umask(self):
        with sandbox() as cfg:
            old = os.umask(0o027)
            try:
                with recovery.session(cfg) as session:
                    final = session.store(finding(cfg))
                self.assertEqual(final.stat().st_mode & 0o777, 0o640)
                self.assertEqual(final.parent.stat().st_mode & 0o777, 0o750)
            finally:
                os.umask(old)
