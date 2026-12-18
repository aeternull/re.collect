from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime
import hashlib
from io import StringIO
import json
import logging
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.timing import scaled
from re_collect import archive, database, naming
from re_collect.cli import main
from re_collect.config import load_config
from re_collect.dates import Capture
from re_collect.metadata import Analysis
from re_collect.scanner import Finding


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'config.toml'
        self.config.write_text(f'''[paths]
incoming="{self.root}/in"
archive="{self.root}/archive"
rejected="{self.root}/reject"
database="{self.root}/state/index.db"
[categories.all]
destination="."
[categories.private]
destination="personal/private"
[logging]
error_file="{self.root}/logs/errors.log"
[import]
timezone="Europe/Kyiv"
''')
        self.cfg = load_config(self.config)
        self.cfg.archive.mkdir()
        self.cfg.incoming.mkdir()
        self.cfg.rejected.mkdir()

    def file(self, name, data=b'photo'):
        path = self.cfg.archive / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def cli(self, command, expected=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['--config', str(self.config), '--json', *command.split()])
        self.assertEqual(code, expected, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result['exit_code'], code)
        return result

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.stat().st_ctime_ns,
                    p.read_bytes() if p.is_file() else None) for p in self.root.rglob('*')}

    def test_index_scope_and_reuse(self):
        for path in ('2018/11/photo.JPG','unsorted/2022/name.jpg','theme/a.png',
                     'personal/private/old.jpg'):
            self.file(path)
        self.file("hidden.txt")
        (self.cfg.archive/'link.jpg').symlink_to(self.config)
        (self.cfg.archive/'cycle').symlink_to(self.root)
        self.assertEqual(self.cli('reindex')['hashed'], 4)
        self.assertEqual(self.cli('reindex')['reused'], 4)
        self.assertEqual(self.cli('reindex --full')['hashed'], 4)
        with database.readonly(self.cfg) as db:
            rows = archive.indexed(db)
            self.assertEqual(sum(r.category == 'all' for r in rows.values()), 3)
            self.assertEqual(rows[Path('personal/private/old.jpg')].category, 'private')
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('DELETE FROM archive_files')
        self.assertEqual(self.cli('info')['files'], 4)
        self.assertFalse(any(p.name.startswith('.') for p in self.cfg.archive.rglob('*')))

    def test_index_progress_and_read_budget(self):
        big = self.file("a.jpg", b"x" * (2 * 1024**2))
        self.file("b.jpg", b"xyz")
        self.cli("reindex")
        self.file("c.jpg", b"new")
        for args, hashed, planned in (([], 1, 3), ([], 0, 0), (["--full"], 3, big.stat().st_size + 6)):
            with self.subTest(args=args, hashed=hashed):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err), patch.object(archive.time, "monotonic", return_value=1), patch.object(
                    archive, "_walk", wraps=archive._walk
                ) as walks, patch.object(archive, "hash_file", wraps=archive.hash_file) as reads:
                    code = main(["--config", str(self.config), "--json", "reindex", *args])
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out.getvalue()), dict(command="reindex", exit_code=0,
                                  files=3, hashed=hashed, reused=3-hashed))
                self.assertEqual((walks.call_count, reads.call_count), (2, hashed))
                lines = err.getvalue().splitlines()
                self.assertEqual([line.split()[2:4] for line in lines],
                                 [[phase, event] for phase in ("discovery", "indexing", "validation", "commit")
                                  for event in ("start", "end")])
                self.assertIn("files=3/3 (100.0%)", lines[-1])
                self.assertIn("indexed_size=2.00 MiB/2.00 MiB", lines[-1])
                fraction = "100.0%" if planned else "n/a"
                size = "2.00 MiB" if hashed == 3 else f"{planned} B"
                self.assertIn(f"hash_read={size}/{size} ({fraction})", lines[-1])

    def test_progress_units(self):
        for power, unit in enumerate(("KiB", "MiB", "GiB", "TiB"), start=1):
            self.assertEqual(archive._size(1024**power), "1.00 " + unit)
        self.assertEqual(archive._duration(90061), "25:01:01")

    def test_progress_during_one_large_file(self):
        self.file("large.mp4", b"x" * (2 * 1024**2))
        clock = [0]
        read = os.read
        def advance(fd, size):
            block = read(fd, size)
            if len(block) == 1024**2:
                clock[0] += 30
            return block
        with database.writer(self.cfg) as db, self.assertLogs("index-test", "INFO") as log:
            with patch.object(archive.time, "monotonic", side_effect=lambda: clock[0]), patch("os.read", advance):
                archive.reconcile(db, self.cfg, logger=logging.getLogger("index-test"))
        mid = next(line for line in log.output if "indexing progress" in line)
        self.assertIn("files=0/1 (0.0%) indexed_size=0 B/2.00 MiB", mid)
        self.assertIn("hash_read=1.00 MiB/2.00 MiB (50.0%)", mid)
        self.assertIn("speed=34.13 KiB/s phase_eta=00:00:30", mid)

    def test_empty_index_and_log_level(self):
        original = self.config.read_text()
        for level in ("INFO", "WARNING"):
            self.config.write_text(original.replace("[logging]", f'[logging]\nlevel="{level}"', 1))
            err, out = StringIO(), StringIO()
            with redirect_stderr(err), redirect_stdout(out):
                self.assertEqual(main(["--config", str(self.config), "--json", "reindex"]), 0)
            self.assertEqual(json.loads(out.getvalue())["files"], 0)
            self.assertEqual("files=0/0 (n/a)" in err.getvalue(), level == "INFO")
        self.config.write_text(original)
        self.file("zero.jpg", b"")
        self.assertEqual(self.cli("reindex")["hashed"], 1)

    def test_failed_commit_never_reports_completion(self):
        self.file("old.jpg")
        self.cli("reindex")
        self.file("new.jpg")
        with database.writer(self.cfg) as db, self.assertLogs("index-test", "INFO") as log:
            # SQLite checks a deferred foreign key at COMMIT, after all inserts.
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TEMP TABLE parent(id INTEGER PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE child(id INTEGER REFERENCES parent DEFERRABLE INITIALLY DEFERRED)")
            db.execute("CREATE TEMP TRIGGER fail_commit AFTER INSERT ON archive_files "
                       "BEGIN INSERT INTO child VALUES(1); END")
            with self.assertRaises(sqlite3.IntegrityError):
                archive.reconcile(db, self.cfg, logger=logging.getLogger("index-test"))
            self.assertEqual(set(archive.indexed(db)), {Path("old.jpg")})
        self.assertTrue(any("commit start" in line for line in log.output))
        self.assertFalse(any("commit end" in line for line in log.output))

    def test_stale_entries(self):
        changed = self.file('a.jpg')
        missing = self.file('b.jpg')
        self.cli('reindex')
        changed.write_bytes(b'other')
        missing.rename(self.cfg.archive/'c.jpg')
        self.file('manual.mp4')
        before = self.snapshot()
        diff = self.cli('check', 1)
        self.assertEqual(diff['missing'], ['b.jpg'])
        self.assertEqual(diff['changed'], ['a.jpg'])
        self.assertEqual(diff['unindexed'], ['c.jpg','manual.mp4'])
        with database.readonly(self.cfg) as db:
            self.assertIsNone(archive.duplicate(self.cfg, db, 'all', hashlib.sha256(b'photo').digest()))
        self.assertEqual(before, self.snapshot())
        self.cli('reindex')
        self.cli('check')

    def test_actual_duplicate_hash(self):
        self.file("first.jpg",b"123")
        self.file("second.jpg",b"456")
        self.cli('reindex')
        digest = hashlib.sha256(b'456').digest()
        with database.writer(self.cfg) as db:
            db.execute("UPDATE archive_files SET digest=?", (digest,))
            self.assertEqual(archive.duplicate(self.cfg,db,'all',digest),Path('second.jpg'))
            self.assertIsNone(archive.duplicate(self.cfg,db,'private',digest))
            db.execute("UPDATE archive_files SET path=? WHERE path=?", (b'../a.jpg',b'first.jpg'))
            with self.assertRaises(database.StateError):
                archive.duplicate(self.cfg,db,'all',digest)

    def test_transactional_reindex(self):
        self.file('original.jpg')
        self.cli('reindex')
        self.file('new.jpg')
        with database.writer(self.cfg) as db:
            self.assertEqual(db.execute('PRAGMA synchronous').fetchone()[0],3)
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0],'delete')
            db.execute("INSERT INTO hook_state(id,fingerprint,pending) VALUES ('h','fp',3)")
            db.execute("INSERT INTO recovery_intents VALUES ('x','CLAIMED',?)", (b'{"uncertain":""}',))
            with patch('re_collect.archive.hash_file',side_effect=OSError('I/O')):
                with self.assertRaises(OSError):
                    archive.reconcile(db,self.cfg)
            self.assertEqual(len(archive.indexed(db)),1)
            with patch.object(archive.Entry,'record',side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    archive.reconcile(db,self.cfg,True)
            self.assertEqual(len(archive.indexed(db)),1)
            archive.reconcile(db,self.cfg)
            archive.reconcile(db,self.cfg,True)
            self.assertEqual(db.execute('SELECT pending FROM hook_state').fetchone(),(3,))
            self.assertEqual(db.execute('SELECT payload FROM recovery_intents').fetchone(),(b'{"uncertain":""}',))

    def test_failed_initial_scan(self):
        self.file('a.jpg')
        with patch('re_collect.archive.hash_file',side_effect=OSError('failed read')):
            self.cli('reindex',1)
        self.assertFalse(self.cli('info')['initialized'])
        self.assertTrue(self.cli('reindex')['hashed'])

    def test_corruption(self):
        self.cfg.database.parent.mkdir()
        for content in [b'',b'broken',b'SQLite format 3\0\x10\0\1\1broken']:
            self.cfg.database.write_bytes(content)
            self.cli('reindex --full',1)
            self.assertEqual(self.cfg.database.read_bytes(),content)
            self.cli('info',1)

    def test_schema_version(self):
        self.cli('reindex')
        with database.writer(self.cfg) as db:
            db.execute('PRAGMA user_version=9')
        original = self.cfg.database.read_bytes()
        self.cli('reindex',1)
        self.assertEqual(self.cfg.database.read_bytes(),original)

    def test_no_recreate_missing_database(self):
        self.cli('reindex')
        self.cfg.database.rename(self.root/'backup')
        self.cli('reindex',1)
        self.assertFalse(self.cfg.database.exists())

    def test_readonly_sidecar(self):
        self.cli('reindex')
        self.cfg.lock.rename(self.root/'preserved-lock')
        self.cli('info')
        self.cli('check')
        self.assertFalse(self.cfg.lock.exists())
        Path(str(self.cfg.database)+'-journal').write_bytes(b'pending')
        before = self.snapshot()
        self.cli('info',1)
        self.cli('check',1)
        self.assertEqual(before,self.snapshot())

    def test_config_change(self):
        self.cli('reindex')
        self.config.write_text(self.config.read_text().replace('personal/private','personal/other'))
        self.assertIn('categories',self.cli('reindex',1)['error'])

    def test_lock_process_exit(self):
        self.cli('reindex')
        inode = self.cfg.lock.stat().st_ino
        script = """from re_collect.database import writer
from re_collect.config import load_config
import sys,time
with writer(load_config(sys.argv[1])):
 print('locked', flush=True)
 time.sleep(float(sys.argv[2]))
"""
        with subprocess.Popen([sys.executable,'-B','-c',script,str(self.config),str(scaled(20))],
                              stdout=subprocess.PIPE,text=True) as proc:
            try:
                self.assertTrue(select.select([proc.stdout], [], [], scaled(10))[0])
                self.assertEqual(proc.stdout.readline().strip(),'locked')
                self.cli('reindex',3)
                self.cli('info')
            finally:
                proc.kill()
                proc.wait(timeout=scaled(5))
        self.cli('reindex')
        self.assertEqual(inode,self.cfg.lock.stat().st_ino)

    def test_sqlite_process_crash(self):
        self.file('kept.jpg')
        self.cli('reindex')
        self.file('new.jpg')
        script = """import os,sys
from re_collect.database import writer
from re_collect.config import load_config
from re_collect.archive import Entry,reconcile
cfg=load_config(sys.argv[1])
Entry.record=lambda self: os._exit(23)
with writer(cfg) as db:
 reconcile(db,cfg)
"""
        proc = subprocess.run([sys.executable,'-B','-c',script,str(self.config)],timeout=scaled(10))
        self.assertEqual(proc.returncode,23)
        with database.writer(self.cfg) as db:
            self.assertEqual(set(archive.indexed(db)),{Path('kept.jpg')})
        self.assertEqual(self.cli('reindex')['files'],2)

    def finding(self, name, data=b'x', dated=True, corrected=False):
        relative = Path(name)
        path = self.cfg.incoming/relative
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(data)
        date = datetime(2026,1,1,3,4,5,987000,tzinfo=self.cfg.timezone) if dated else None
        analysis = Analysis('dated' if dated else 'undated','fixture','photo','jpg',
                            corrected,Capture(date,'filename' if date else None))
        return Finding(relative,analysis,archive.fingerprint(path))

    def test_dry_run(self):
        findings = [self.finding('a/all/a.jpg'),self.finding('b/all/b.jpg',b'y'),
                    self.finding('c/all/c.jpg'),self.finding('d/private/x.jpg')]
        self.file("2026/01/2026-01-01_03-04-05.jpg",b'z')
        for mode in ('in-memory','sqlite'):
            if mode == 'sqlite':
                self.cli('reindex')
            before = self.snapshot()
            with patch('re_collect.naming.scan',return_value=findings):
                result = self.cli('run --dry-run')
            self.assertEqual(before,self.snapshot())
            self.assertEqual(result['index'],mode)
            a,b,c,d = result['files']
            self.assertTrue(a['destination'].endswith('03-04-05_001.jpg'))
            self.assertTrue(b['destination'].endswith('03-04-05_002.jpg'))
            self.assertEqual(c['action'],'duplicate')
            self.assertEqual(c['destination'],a['destination'])
            self.assertIn('/personal/private/2026/01/',d['destination'])

    def test_custom_layout(self):
        item = self.finding("u/all/test.jpg")
        for month, label in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1):
            instant = item.analysis.capture.instant.replace(month=month)
            dated = replace(item, analysis=replace(item.analysis, capture=Capture(instant, "filename")))
            cfg = replace(self.cfg, dated_directory="{YYYY}/{MMM}", dated_stem="IMG_{DD}_{hh}{mm}{ss}")
            self.assertEqual(naming.destination(cfg, dated, 2026)[1],
                             Path(f"2026/{label}/IMG_01_030405.jpg"))
        cfg = replace(self.cfg, dated_directory=".", dated_stem="flat")
        self.assertEqual(naming.destination(cfg, item, 2026)[1], Path("flat.jpg"))
        with self.assertRaises(database.StateError):
            naming.destination(replace(cfg, dated_directory="personal/private"), item, 2026)

    def test_custom_path_limits_and_symlink(self):
        item = self.finding("u/all/test.jpg")
        root = self.cfg.archive
        (root / "Jan").symlink_to(self.root)
        cfg = replace(self.cfg, dated_directory="{MMM}")
        _, relative = naming.destination(cfg, item, 2026)
        with self.assertRaises(OSError):
            naming.available(root, relative, set())
        limit = os.pathconf(root, "PC_NAME_MAX")
        cfg = replace(cfg, dated_directory=".", dated_stem="x" * (limit - 4))
        _, relative = naming.destination(cfg, item, 2026)
        with self.assertRaisesRegex(database.StateError, "name too long"):
            naming.available(root, relative, {root / relative})
        cfg = replace(cfg, dated_directory="/".join(["a"] * (os.pathconf(root, "PC_PATH_MAX") // 2)))
        with self.assertRaisesRegex(database.StateError, "path too long"):
            naming.destination(cfg, item, 2026)
        self.assertEqual((self.cfg.incoming / item.path).read_bytes(), b"x")

    def test_undated_and_rejected(self):
        item = self.finding('user/all/theme/Keep.Name.JPG',dated=False)
        self.assertEqual(naming.destination(self.cfg,item,2024)[1],Path('unsorted/2024/Keep.Name.JPG'))
        item = self.finding('user/all/theme/file.data',dated=False,corrected=True)
        self.assertEqual(naming.destination(self.cfg,item,2024)[1],Path('unsorted/2024/file.jpg'))
        bad = replace(item,analysis=Analysis('rejected','unsupported'))
        self.assertEqual(naming.destination(self.cfg,bad,2024),(self.cfg.rejected,item.path))

    def test_paths(self):
        root = self.cfg.archive
        (root/'link').symlink_to(self.root)
        with self.assertRaises(OSError):
            naming.available(root,Path('link/x.jpg'),set())
        with self.assertRaises(database.StateError):
            naming.available(root,Path('../x'),set())
        (root/'x.jpg').symlink_to(self.root/'missing')
        reserved = {root/f'x_{i:03}.jpg' for i in range(1,1000)}
        self.assertEqual(naming.available(root,Path('x.jpg'),reserved),root/'x_1000.jpg')
        with self.assertRaises(database.StateError):
            naming.available(root,Path('x'*255),{root/('x'*255)})

    def test_interrupted_traversal_preserves_old_view(self):
        path = self.file("a.jpg")
        self.cli('reindex')
        self.file("b.jpg",b"new")
        original = archive.hash_file

        def change_during_build(*args):
            path.write_bytes(b"changed")
            return original(*args)

        with patch("re_collect.archive.hash_file", side_effect=change_during_build):
            self.cli("reindex",1)
        self.assertEqual(self.cli('info')['files'],1)
        self.assertEqual(self.cli('check',1)['changed'],['a.jpg'])

    def test_invalid_lock_and_category_symlinks(self):
        self.cfg.database.parent.mkdir()
        target = self.root/'target'
        target.write_text('untouched')
        self.cfg.lock.symlink_to(target)
        self.cli('reindex',2)
        self.assertEqual(target.read_text(),'untouched')
        self.cfg.lock.rename(self.root/'old-link')
        (self.cfg.archive/'personal').symlink_to(self.root)
        self.cli('reindex',1)
        self.assertFalse(self.cli('info')['initialized'])

    def test_unavailable_incoming_does_not_block_archive_diagnostics(self):
        self.file('a.jpg')
        self.cli('reindex')
        self.cfg.incoming.rename(self.root/'offline')
        self.cli('check')
        self.assertEqual(self.cli('info')['files'], 1)

    def test_index_arbitrary_bytes_and_disjoint_categories(self):
        self.config.write_text(self.config.read_text().replace('destination="."','destination="family"'))
        self.file('unowned.jpg')
        name = os.fsdecode(b'family/\xff.jpg')
        self.file(name)
        self.assertEqual(self.cli('reindex')['files'],1)
        self.cli('check')
        with database.readonly(load_config(self.config)) as db:
            self.assertEqual(set(archive.indexed(db)),{Path(name)})

    def test_reindex_refuses_orphan_claims(self):
        claims = self.cfg.incoming/'.processing'
        claims.mkdir()
        (claims/'unknown').write_bytes(b'claim')
        self.cli('reindex',1)
        self.assertFalse(self.cfg.database.exists())
        self.assertEqual((claims/'unknown').read_bytes(),b'claim')

    @unittest.skipUnless(shutil.which("exiftool") and shutil.which("convert"),
                         "ExifTool and ImageMagick required")
    def test_real_dry_run(self):
        self.config.write_text(self.config.read_text() +
                               'min_file_age=0\nstability_interval=1\n')
        jpeg = subprocess.check_output(['convert','-size','8x8','xc:red','jpeg:-'],timeout=scaled(10))
        self.file('unsorted/2022/old.JPEG',jpeg)
        self.cli('reindex')
        for name in ('one/all/IMG_20200601_123456.mp4', 'two/private/IMG_20200601_123456.mp4'):
            path = self.cfg.incoming/name
            path.parent.mkdir(parents=True)
            path.write_bytes(jpeg)
        before = self.snapshot()
        a,b = self.cli("run --dry-run")["files"]
        self.assertEqual(a["action"],"duplicate")
        self.assertTrue(a["destination"].endswith("unsorted/2022/old.JPEG"))
        self.assertEqual(b["action"],"archive")
        self.assertTrue(b["destination"].endswith("personal/private/2020/06/2020-06-01_12-34-56.jpg"))
        self.assertEqual(self.snapshot(),before)

    def test_rollback_on_sqlite_write_failure(self):
        self.file("old.jpg")
        self.cli("reindex")
        self.file("extra.jpg")
        with database.writer(self.cfg) as db:
            def authorize(action, table, column, schema, trigger):
                if action == sqlite3.SQLITE_INSERT and table == "archive_files":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            with self.assertRaises(sqlite3.DatabaseError):
                archive.reconcile(db,self.cfg)
            db.set_authorizer(None)
            self.assertEqual(list(archive.indexed(db)),[Path("old.jpg")])
