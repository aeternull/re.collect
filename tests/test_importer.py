"""Full live CLI runs against disposable media and state."""

import base64
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from re_collect import archive, database, importer, recovery, storage
from re_collect.cli import main
from re_collect.config import load_config
from re_collect.metadata import Analysis
from tests.test_read_optimization import descriptors, observe
from tests.test_storage import DATA, SOURCE, TARGET, claims, sandbox, stop_at

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                       "+A8AAQUBAScY42YAAAAASUVORK5CYII=")


@contextmanager
def fresh():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        config = base / "config.toml"
        config.write_text(f'''[paths]
incoming="{base}/in"
archive="{base}/archive"
rejected="{base}/reject"
database="{base}/state/index.db"
[logging]
error_file="{base}/log/errors.log"
[import]
readiness="atomic"
timezone="UTC"
[categories.photos]
destination="."
[[hooks.post_import]]
id="pending"
command=["/bin/true"]
''')
        cfg = load_config(config)
        for root in (cfg.incoming / SOURCE.parent, cfg.archive, cfg.rejected):
            root.mkdir(parents=True)
        yield cfg


def jpeg(fds, runner):
    return {fd: {"File:FileType": "JPEG", "ExifIFD:DateTimeOriginal": "2024:01:02 03:04:05"}
            for fd in fds}


class RunTests(unittest.TestCase):
    def invoke(self, cfg, expected=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["run", "--config", str(cfg.source), "--json"])
        self.assertEqual(code, expected, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["exit_code"], expected)
        return result, err.getvalue()

    def enable_cleanup(self, cfg):
        cfg.source.write_text(cfg.source.read_text().replace(
            "[import]", "[import]\ncleanup_empty_dirs=true\ncleanup_empty_dirs_min_age=5"))
        return load_config(cfg.source)

    def test_cleanup_age_boundaries_postorder_and_protected_entries(self):
        with fresh() as cfg:
            cfg = self.enable_cleanup(cfg)
            root = cfg.incoming
            now = time.time_ns()
            cutoff = now - 5 * 10**9
            protected = [".u/photos/keep", "u/.unknown/keep", "u/unknown/keep",
                         "u/photos/.hidden/keep", "u/photos/occupied/.entry",
                         "u/photos/linked", "u/photos/too-young", "u/photos/future"]
            for name in protected + ["u/photos/tree/leaf", "u/photos/exact"]:
                (root / name).mkdir(parents=True)
            (root / "u/photos/linked/link").symlink_to(root / "u/unknown")
            for path in root.rglob("*"):
                if not path.is_symlink():
                    os.utime(path, ns=(cutoff, cutoff))
            for name, stamp in (("too-young", cutoff+1), ("future", now+1)):
                os.utime(root / "u/photos" / name, ns=(stamp, stamp))
            with patch("re_collect.importer.time.time_ns", return_value=now):
                result, _ = self.invoke(cfg)
            self.assertFalse(result["hooks"])
            for name in protected + ["u/photos", "u", "u/photos/tree"]:
                self.assertTrue((root / name).is_dir(), name)
            self.assertFalse((root / "u/photos/exact").exists())
            self.assertFalse((root / "u/photos/tree/leaf").exists())
            parent = root / "u/photos/tree"
            with patch("re_collect.importer.time.time_ns", return_value=parent.stat().st_mtime_ns + 5*10**9):
                self.invoke(cfg)
            self.assertFalse(parent.exists())
            self.assertTrue((root / "u/photos").is_dir())

    def test_cleanup_only_enabled_live_run(self):
        with fresh() as cfg, patch.object(importer, "_cleanup_empty_dirs") as cleanup:
            self.invoke(cfg)
            cfg = self.enable_cleanup(cfg)
            for args in (["scan"], ["run", "--dry-run"], ["hooks", "retry"]):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(main([*args, "--config", str(cfg.source)]), 0)
            cleanup.assert_not_called()
            self.invoke(cfg)
            cleanup.assert_called_once()

    def test_cleanup_races_and_permission_error(self):
        for action in ("upload", "disappear", "permission"):
            with self.subTest(action=action), fresh() as cfg:
                cfg = self.enable_cleanup(cfg)
                target = cfg.incoming / SOURCE.parent
                os.utime(target, (1, 1))
                remove = os.rmdir
                def race(name, *, dir_fd):
                    if action == "upload":
                        (target / ".new").write_bytes(DATA)
                    elif action == "disappear":
                        remove(name, dir_fd=dir_fd)
                    else:
                        raise PermissionError(errno.EACCES, "cleanup denied")
                    remove(name, dir_fd=dir_fd)
                with patch("os.rmdir", side_effect=race):
                    result, _ = self.invoke(cfg, int(action == "permission"))
                if action == "upload":
                    self.assertEqual((target / ".new").read_bytes(), DATA)
                elif action == "permission":
                    self.assertIn("cleanup denied", result["error"])
                else:
                    self.assertFalse(target.exists())

    def test_cleanup_revalidates_before_removal(self):
        for action in ("replace", "stop", "mount", "binding"):
            with self.subTest(action=action), fresh() as cfg:
                cfg = self.enable_cleanup(cfg)
                target = cfg.incoming / SOURCE.parent
                os.utime(target, (1, 1))
                with database.writer(cfg) as db:
                    verify = database.verify_binding
                    calls = 0
                    def change(*args):
                        nonlocal calls
                        calls += 1
                        verify(*args)
                        if calls == 2:
                            if action == "replace":
                                target.rename(target.with_name(".saved"))
                                target.mkdir()
                                os.utime(target, (1, 1))
                            elif action == "binding":
                                raise database.StateError("Storage binding changed")
                    def stop():
                        if action == "stop" and calls == 2:
                            raise importer.Stopped()
                    with patch.object(database, "verify_binding", side_effect=change):
                        if action == "mount":
                            with patch.object(importer, "same_mount", side_effect=OSError(errno.EXDEV, "mount")), self.assertRaises(OSError):
                                importer._cleanup_empty_dirs(cfg, db, stop)
                        elif action in ("binding", "stop"):
                            with self.assertRaises(database.StateError if action == "binding" else importer.Stopped):
                                importer._cleanup_empty_dirs(cfg, db, stop)
                        else:
                            importer._cleanup_empty_dirs(cfg, db, stop)
                    self.assertTrue(target.is_dir())

    def test_read_budgets_and_descriptor_lifetime(self):
        for outcome, reads in (("imported", 4), ("undated", 4), ("rejected", 4), ("duplicate", 3)):
            with self.subTest(outcome=outcome), fresh() as cfg:
                data = DATA * 1024
                source = cfg.incoming / SOURCE
                source.write_bytes(data)
                tags = {"File:FileType": "JPEG"}
                if outcome == "rejected":
                    tags = {"File:FileType": "PDF"}
                if outcome == "imported":
                    tags["ExifIFD:DateTimeOriginal"] = "2024:01:02 03:04:05"
                if outcome == "duplicate":
                    (cfg.archive / "existing.jpg").write_bytes(data)
                    with database.writer(cfg) as db:
                        archive.reconcile(db, cfg)
                before = descriptors()
                with patch("re_collect.scanner.extract",
                           side_effect=lambda fds, runner: {fd: tags for fd in fds}), observe(len(data)) as stats:
                    result, _ = self.invoke(cfg)
                self.assertEqual(descriptors(), before)
                self.assertEqual(stats, {"bytes": reads * len(data), "hashes": reads})
                self.assertEqual(result["counts"], {outcome: 1})
                self.assertFalse(source.exists())
                root = cfg.rejected if outcome == "rejected" else cfg.archive
                self.assertEqual((root / result["files"][0]["destination"]).read_bytes(), data)
                with database.readonly(cfg) as db:
                    self.assertEqual(db.execute("SELECT pending FROM hook_state").fetchall(),
                                     [(1,)] if outcome in ("imported", "undated") else [])

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool unavailable")
    def test_real_tool_first_index_and_within_batch_duplicate(self):
        with fresh() as cfg:
            first = cfg.incoming / SOURCE.parent / "IMG_20240102_030405.bad"
            first.write_bytes(PNG)
            second = cfg.incoming / "bob/photos/image.png"
            second.parent.mkdir(parents=True)
            second.write_bytes(PNG)
            existing = cfg.archive / "old.jpg"
            existing.write_bytes(DATA)
            sizes = []
            read = os.read

            def counted(fd, length):
                block = read(fd, length)
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_size == len(PNG):
                    sizes.append(len(block))
                return block

            with patch("os.read", counted):
                result, log = self.invoke(cfg)
            self.assertEqual(sum(sizes), 7 * len(PNG))
            self.assertEqual([r["outcome"] for r in result["files"]], ["imported", "duplicate"])
            self.assertIn("corrected extension .png", log)
            self.assertEqual((cfg.archive / TARGET.with_suffix(".png")).read_bytes(), PNG)
            with database.readonly(cfg) as db:
                self.assertEqual(database.statistics(db)["files"], 2)
                self.assertEqual(db.execute("SELECT pending FROM hook_state").fetchall(), [(1,)])

    def test_ignored_input_survives_preview_and_live_duplicate(self):
        with fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
            source = cfg.incoming / SOURCE
            hidden = source.with_name(".upload")
            hidden.write_bytes(DATA)
            inode = hidden.stat().st_ino
            (cfg.archive / "existing.jpg").write_bytes(DATA)
            source.write_bytes(DATA)
            preview = StringIO()
            with redirect_stdout(preview), redirect_stderr(StringIO()):
                code = main(["run", "--dry-run", "--json", "--config", str(cfg.source)])
            self.assertEqual(code, 0)
            self.assertEqual([f["path"] for f in json.loads(preview.getvalue())["files"]],
                             [str(SOURCE)])
            result, _ = self.invoke(cfg)
            self.assertEqual(result["counts"], {"duplicate": 1})
            self.assertEqual(hidden.stat().st_ino, inode)
            self.assertEqual(hidden.read_bytes(), DATA)
            self.assertFalse(any(cfg.rejected.iterdir()))

    def test_collision_suffix_cannot_take_another_category_namespace(self):
        for other in ("photo_001.jpg", "photo_001.jpg/nested"):
            with self.subTest(other=other), fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
                with cfg.source.open("a") as stream:
                    stream.write(f'\n[categories.other]\ndestination="{other}"\n'
                                 '[naming]\ndated_directory="."\ndated_stem="photo"\n')
                original = cfg.archive / "photo.jpg"
                original.write_bytes(b"existing")
                source = cfg.incoming / SOURCE
                source.write_bytes(DATA)
                out = StringIO()
                with redirect_stdout(out), redirect_stderr(StringIO()):
                    code = main(["run", "--dry-run", "--json", "--config", str(cfg.source)])
                self.assertEqual(code, 1)
                self.assertIn("category layout", json.loads(out.getvalue())["files"][0]["reason"])
                self.assertEqual(source.read_bytes(), DATA)
                result, log = self.invoke(cfg, 1)
                self.assertIn("category layout", log)
                self.assertEqual(original.read_bytes(), b"existing")
                self.assertEqual(list(cfg.archive.iterdir()), [original])
                self.assertEqual(claims(cfg)[0].read_bytes(), DATA)

    def test_custom_layout_preview_import_and_historical_duplicate(self):
        with fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
            with cfg.source.open("a") as stream:
                stream.write('\n[naming]\ndated_directory="{MMM}"\ndated_stem="photo"\n')
            source = cfg.incoming / SOURCE
            source.write_bytes(DATA)
            source.with_name("z.jpg").write_bytes(b"new")
            (cfg.archive / "historical.jpg").write_bytes(DATA)
            folder = cfg.archive / "Jan"
            folder.mkdir()
            (folder / "photo.jpg").write_bytes(b"keep")
            out = StringIO()
            with redirect_stdout(out), redirect_stderr(StringIO()):
                self.assertEqual(main(["run", "--dry-run", "--json", "--config", str(cfg.source)]), 0)
            targets = [Path(row["destination"]) for row in json.loads(out.getvalue())["files"]]
            self.assertEqual(targets, [cfg.archive / "historical.jpg", folder / "photo_001.jpg"])
            result, _ = self.invoke(cfg)
            self.assertEqual(result["counts"], {"duplicate": 1, "imported": 1})
            self.assertEqual([cfg.archive / row["destination"] for row in result["files"]], targets)
            self.assertEqual((folder / "photo.jpg").read_bytes(), b"keep")

    def test_idle_first_and_repeat_then_first_ready(self):
        with fresh() as cfg:
            (cfg.archive / "old.jpg").write_bytes(DATA)
            with patch("re_collect.scanner.extract") as tool, patch.object(archive, "_walk") as walk:
                for _ in range(2):
                    result, log = self.invoke(cfg)
                    self.assertFalse(result["files"])
                    self.assertIn("Batch counts:", log)
                tool.assert_not_called()
                walk.assert_not_called()
            with database.readonly(cfg) as db:
                self.assertFalse(database.statistics(db)["initialized"])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            with patch("re_collect.scanner.extract", jpeg):
                result, _ = self.invoke(cfg)
                self.assertEqual(result["counts"], {"duplicate": 1})
                with patch.object(archive, "reconcile") as index:
                    self.invoke(cfg)
                    index.assert_not_called()

    def test_replay_before_replacement_without_second_index(self):
        with sandbox() as cfg:
            stop_at(cfg, "PUBLISHED")
            (cfg.incoming / SOURCE).write_bytes(DATA)
            with patch("re_collect.scanner.extract", jpeg), patch.object(archive, "reconcile") as index:
                result, _ = self.invoke(cfg)
                index.assert_not_called()
            self.assertTrue(result["files"][0]["recovered"])
            self.assertEqual(result["counts"], {"recovered": 1, "imported": 1, "duplicate": 1})
            self.assertFalse(claims(cfg))
            self.assertEqual((cfg.archive / TARGET).read_bytes(), DATA)

    def test_idle_replay_without_tool(self):
        with sandbox() as cfg:
            stop_at(cfg, "RECORDED")
            cfg.source.write_text(cfg.source.read_text().replace(
                "[import]", '[import]\nuploader_temp_patterns = ["*"]'))
            replacement = cfg.incoming / SOURCE
            replacement.write_bytes(b"new upload")
            with patch("re_collect.scanner.extract") as scan, patch("re_collect.metadata.extract") as tool:
                result, _ = self.invoke(cfg)
                scan.assert_not_called()
                tool.assert_not_called()
            self.assertEqual(replacement.read_bytes(), b"new upload")
            self.assertEqual(result["counts"]["recovered"], 1)
            self.assertFalse(claims(cfg))

    def test_live_failure_and_recovery_conflict_allow_independent_work(self):
        with fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
            cfg = self.enable_cleanup(cfg)
            first = cfg.incoming / SOURCE
            first.write_bytes(DATA)
            other = first.with_name("z.jpg")
            other.write_bytes(b"other")
            original = recovery.Transfer.stage

            def stage(transfer):
                if transfer.op.source == str(SOURCE):
                    raise PermissionError(errno.EACCES, "local conflict")
                return original(transfer)

            with patch.object(recovery.Transfer, "stage", stage), patch.object(importer, "_cleanup_empty_dirs") as cleanup:
                for i in range(2):
                    result, _ = self.invoke(cfg, 1)
                    self.assertEqual(result["counts"], {"error": 1, "imported": 1})
                    self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
                    self.assertFalse(other.exists())
                    if not i:
                        other.write_bytes(b"next")
                cleanup.assert_not_called()
            result, _ = self.invoke(cfg)
            self.assertEqual(result["counts"]["recovered"], 1)
            self.assertEqual((cfg.archive / TARGET).read_bytes(), DATA)

    def test_busy_or_unavailable_logging(self):
        with fresh() as cfg:
            path = cfg.incoming / SOURCE
            path.write_bytes(DATA)
            with database.writer(cfg):
                self.invoke(cfg, 3)
                self.assertFalse(cfg.logging.error_file.exists())
            with patch("re_collect.logging_setup.WarningLog._open", side_effect=OSError("log offline")):
                _, log = self.invoke(cfg, 1)
                self.assertIn("log offline", log)
            self.assertEqual(path.read_bytes(), DATA)

    def test_analysis_error_and_escaped_rejection(self):
        with fresh() as cfg:
            path = cfg.incoming / SOURCE
            path.write_bytes(DATA)
            bad = path.with_name("bad\n\udcff")
            bad.touch()
            with patch("re_collect.scanner.extract", side_effect=lambda fds, runner:
                       {fd: Analysis("error", "tool error") for fd in fds}):
                result, log = self.invoke(cfg, 1)
            self.assertEqual(result["counts"], {"error": 1, "rejected": 1})
            self.assertTrue(path.exists())
            self.assertTrue((cfg.rejected / bad.relative_to(cfg.incoming)).exists())
            self.assertIn(r"bad\n\udcff", log)
            self.assertIn("tool error", cfg.logging.error_file.read_text())

    def test_durability_error_stops_batch_and_next_run(self):
        with fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
            path = cfg.incoming / SOURCE
            path.write_bytes(DATA)
            second = path.with_name("z.jpg")
            second.write_bytes(b"independent")
            with patch.object(storage, "copy_bytes", side_effect=OSError(errno.EIO, "write failed")):
                self.invoke(cfg, 1)
            _, log = self.invoke(cfg, 1)
            self.assertIn("Uncertain durability", log)
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertEqual(second.read_bytes(), b"independent")

    def test_signals_finish_one_file_and_release_lock(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig), fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
                first = cfg.incoming / SOURCE
                first.write_bytes(DATA)
                second = first.with_name("z.jpg")
                second.write_bytes(b"independent")
                original = storage.copy_bytes
                handler = signal.getsignal(sig)

                def interrupt(*args):
                    os.kill(os.getpid(), sig)
                    return original(*args)

                with patch.object(storage, "copy_bytes", interrupt):
                    self.invoke(cfg, 128 + sig)
                self.assertEqual(signal.getsignal(sig), handler)
                self.assertEqual((cfg.archive / TARGET).read_bytes(), DATA)
                self.assertTrue(second.exists())
                self.invoke(cfg)
                self.assertFalse(second.exists())

    def test_signal_during_first_index_leaves_uninitialized_state(self):
        with fresh() as cfg, patch("re_collect.scanner.extract", jpeg):
            source = cfg.incoming / SOURCE
            source.write_bytes(DATA)
            (cfg.archive / "old.jpg").write_bytes(DATA)
            original = archive.hash_file

            def interrupt(*args):
                os.kill(os.getpid(), signal.SIGTERM)
                return original(*args)

            with patch.object(archive, "hash_file", interrupt):
                _, log = self.invoke(cfg, 143)
                self.assertNotIn("Index commit end", log)
            with database.readonly(cfg) as db:
                self.assertFalse(database.statistics(db)["initialized"])
            self.assertEqual(source.read_bytes(), DATA)
            result, log = self.invoke(cfg)
            self.assertIn("Index discovery start", log)
            self.assertIn("Index commit end", log)
            self.assertEqual(result["counts"], {"duplicate": 1})

    def test_signal_between_metadata_batches(self):
        with fresh() as cfg:
            for i in range(33):
                (cfg.incoming / SOURCE.parent / str(i)).write_bytes(DATA)

            def interrupt(fds, runner):
                os.kill(os.getpid(), signal.SIGINT)
                return jpeg(fds, runner)

            with patch("re_collect.scanner.extract", side_effect=interrupt) as tool:
                self.invoke(cfg, 130)
            self.assertEqual(tool.call_count, 1)
            self.assertEqual(len(list((cfg.incoming / SOURCE.parent).iterdir())), 33)

    def test_too_young_and_unknown_do_not_trigger_index_or_tool(self):
        with fresh() as cfg:
            cfg.source.write_text(cfg.source.read_text().replace(
                'readiness="atomic"', 'min_file_age=3600'))
            (cfg.incoming / SOURCE).write_bytes(DATA)
            (cfg.incoming / "alice/unknown").mkdir()
            with patch("re_collect.scanner.extract") as tool, patch.object(archive, "_walk") as walk:
                result, log = self.invoke(cfg)
            tool.assert_not_called()
            walk.assert_not_called()
            self.assertEqual(result["counts"], {"deferred": 1, "ignored": 1})
            self.assertIn("Batch counts:", log)
