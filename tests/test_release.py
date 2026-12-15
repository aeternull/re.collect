"""Regression checks for release diagnostics and controlled shutdown."""

import json
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.test_storage import sandbox, stop_at, TARGET
from tests.timing import scaled
from tools import deploy


class ReleaseTests(unittest.TestCase):
    def test_sqlite_schema_minimum(self):
        with patch.object(deploy.sqlite3, "sqlite_version_info", (3, 32, 3)):
            with self.assertRaisesRegex(ValueError, "SQLite 3.33"):
                deploy.prerequisites()

    def test_conflict_before_hook_generation(self):
        with sandbox() as cfg:
            stop_at(cfg, "PUBLISHED")
            cfg.source.write_text(cfg.source.read_text().replace("/bin/true", "/bin/false"))
            before = cfg.database.read_bytes()
            for args in (["hooks", "status"], ["run"]):
                proc = subprocess.run([sys.executable, "-m", "re_collect", "--config",
                                       cfg.source, *args, "--json"], capture_output=True,
                                      timeout=scaled(15))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                report = json.loads(proc.stdout)
                self.assertEqual(report["exit_code"], 1)
                if args[0] == "hooks":
                    self.assertEqual(cfg.database.read_bytes(), before)
                    row, = report["hooks"]
                    self.assertEqual((row["id"], row["state"]), ("gallery", "conflict"))
                    self.assertNotIn(b"/bin/", proc.stdout)
                else:
                    self.assertIn("Hook command changed: gallery", report["error"])

    def test_cli_shutdown(self):
        # Deliver a real OS signal at a deterministic boundary inside the child.
        child = """
import os, sys
from re_collect import archive, importer
from re_collect.cli import main
signum = int(sys.argv.pop(1))
def interrupt(fn):
    def wrapper(*args, **kwargs):
        os.kill(os.getpid(), signum)
        return fn(*args, **kwargs)
    return wrapper
if sys.argv[1] in ('check', 'reindex'):
    archive._walk = interrupt(archive._walk)
else:
    importer.Shutdown.wait = interrupt(importer.Shutdown.wait)
raise SystemExit(main())
"""
        for args in (["scan"], ["run", "--dry-run"], ["reindex", "--full"], ["check"]):
            for sig in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(args=args, sig=sig), sandbox() as cfg:
                    (cfg.archive / TARGET.name).write_bytes(b"new")
                    before = cfg.database.read_bytes()
                    proc = subprocess.run([sys.executable, "-c", child, str(int(sig)), *args,
                                           "--config", cfg.source, "--json"], capture_output=True,
                                          timeout=scaled(15))
                    self.assertEqual(proc.returncode, 128 + sig, proc.stderr)
                    self.assertNotIn(b"Traceback", proc.stderr)
                    report = json.loads(proc.stdout)
                    self.assertEqual(report["command"], args[0])
                    self.assertEqual(report["signal"], sig.name)
                    self.assertEqual(report["exit_code"], proc.returncode)
                    self.assertTrue(report["incomplete"])
                    self.assertTrue(report["interrupted"])
                    self.assertEqual(cfg.database.read_bytes(), before)
