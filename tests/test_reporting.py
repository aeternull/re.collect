"""CLI reports across partial failures and read-only planning."""

from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
import signal
import sqlite3
import unittest
from unittest.mock import patch

from re_collect import naming, recovery
from re_collect.cli import main
from re_collect.metadata import Analysis
from tests.test_importer import fresh
from tests.test_storage import DATA, SOURCE, TARGET, sandbox, stop_at


class ReportingTests(unittest.TestCase):
    def invoke(self, cfg, code, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = main(["run", "--config", str(cfg.source), "--json", *args])
        self.assertEqual(actual, code, err.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["exit_code"], actual)
        return report, err.getvalue()

    def test_partial_batch_preserves_all_outcomes_and_stops(self):
        with sandbox() as cfg:
            stop_at(cfg, "PUBLISHED")
            folder = cfg.incoming / SOURCE.parent
            for name in "abcdefg":
                (folder / name).write_bytes({"a": DATA, "d": b""}.get(name, name.encode()))

            def extract(fds, runner):
                tags = {"File:FileType": "JPEG"}
                dated = {**tags, "ExifIFD:DateTimeOriginal": "2022:03:04 05:06:07"}
                return dict(zip(fds, [dated, dated, tags, Analysis("error", "bad metadata"),
                                      dated, dated], strict=True))

            store = recovery.Storage.store_intent

            def fail(session, item):
                if item.path.name == "f":
                    raise sqlite3.OperationalError("fatal database failure")
                return store(session, item)

            with patch("re_collect.scanner.extract", extract), patch.object(
                    recovery.Storage, "store_intent", fail):
                result, log = self.invoke(cfg, 1)
            self.assertTrue(result["incomplete"])
            self.assertFalse(result["interrupted"])
            self.assertEqual(result["error"], "fatal database failure")
            self.assertEqual(result["counts"], {"imported": 2, "recovered": 1, "duplicate": 1,
                                               "undated": 1, "rejected": 1, "error": 1})
            rows = result["files"]
            self.assertTrue(rows[0]["recovered"])
            self.assertEqual(rows[1]["destination"], str(TARGET))
            self.assertEqual(rows[-1]["reason"], "bad metadata")
            self.assertIn("Batch counts", log)
            self.assertIn("fatal database failure", cfg.logging.error_file.read_text())
            self.assertEqual((cfg.archive / TARGET).read_bytes(), DATA)
            for name in "efg":
                self.assertEqual((folder / name).read_bytes(), name.encode())

    def test_local_replay_error_retained_when_next_replay_fails(self):
        with fresh() as cfg:
            for name in "ab":
                (cfg.incoming / SOURCE.parent / name).touch()
            conflict = PermissionError(errno.EACCES, "local conflict")
            with patch.object(recovery.Transfer, "stage", side_effect=conflict):
                self.invoke(cfg, 1)
            with patch.object(recovery.Transfer, "stage", side_effect=[
                    conflict, OSError(errno.EIO, "disk failure")]):
                report, _ = self.invoke(cfg, 1)
            self.assertIn("disk failure", report["error"])
            row, = report["files"]
            self.assertEqual(row["outcome"], "error")
            self.assertIn("local conflict", row["reason"])
            self.assertIn("operation", row)

    def test_log_write_failure_preserves_completed_file(self):
        with fresh() as cfg:
            (cfg.incoming / SOURCE).touch()
            with patch("re_collect.logging_setup.WarningLog.emit", side_effect=OSError("log full")):
                report, _ = self.invoke(cfg, 1)
            self.assertEqual(report["counts"], {"rejected": 1})
            self.assertEqual(report["error"], "log full")
            self.assertTrue((cfg.rejected / SOURCE).exists())

    def test_secondary_logging_failure_keeps_original_reason(self):
        with fresh() as cfg, patch("re_collect.scanner.scan", side_effect=OSError("scan offline")), \
                patch("re_collect.logging_setup.WarningLog.emit", side_effect=OSError("log full")):
            report, _ = self.invoke(cfg, 1)
            self.assertIn("scan offline", report["error"])
            self.assertIn("log full", report["error"])
            self.assertEqual(report["files"], [])

    def test_signal_and_clean_completion(self):
        with fresh() as cfg:
            report, _ = self.invoke(cfg, 0)
            self.assertFalse(report["incomplete"])
            self.assertFalse(report["interrupted"])
            self.assertNotIn("error", report)
            (cfg.incoming / SOURCE).touch()
            original = recovery.Transfer.stage

            def interrupt(transfer):
                os.kill(os.getpid(), signal.SIGTERM)
                original(transfer)

            with patch.object(recovery.Transfer, "stage", interrupt):
                report, _ = self.invoke(cfg, 143)
            self.assertEqual(report["counts"], {"rejected": 1})
            self.assertTrue(report["interrupted"])
            self.assertTrue(report["incomplete"])
            self.assertEqual(report["signal"], "SIGTERM")

    def test_dry_run_success_partial_and_all_failed(self):
        for errors in (0, 1, 2):
            with self.subTest(errors=errors), fresh() as cfg:
                folder = cfg.incoming / SOURCE.parent
                for name in "ab":
                    (folder / name).touch()
                original = naming.hash_file

                def fail_selected(path, *args, **kwargs):
                    if path.name in "ab"[:errors]:
                        raise PermissionError(errno.EACCES, "unreadable")
                    return original(path, *args, **kwargs)

                with patch.object(naming, "hash_file", fail_selected):
                    report, _ = self.invoke(cfg, int(bool(errors)), "--dry-run")
                self.assertEqual([r["status"] for r in report["files"]],
                                 ["error"] * errors + ["rejected"] * (2 - errors))
                self.assertEqual(len(list(folder.iterdir())), 2)
                for path in (cfg.lock, cfg.database, cfg.logging.error_file):
                    self.assertFalse(path.exists())

    def test_dry_run_analysis_error(self):
        with fresh() as cfg:
            (cfg.incoming / SOURCE).write_bytes(DATA)
            with patch("re_collect.scanner.extract", side_effect=lambda fds, runner:
                       {fd: Analysis("error", "tool offline") for fd in fds}):
                report, _ = self.invoke(cfg, 1, "--dry-run")
            self.assertEqual(report["files"][0]["reason"], "tool offline")
