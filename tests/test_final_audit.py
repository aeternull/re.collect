"""Release safety regressions. Use disposable filesystems and injected failures."""

from dataclasses import replace
import errno
import os
from pathlib import Path
import fcntl
import unittest
from unittest.mock import patch

from re_collect import archive, config, database, filesystem, naming, recovery
from tests import test_deployment, test_hooks
from tests.test_importer import fresh
from tests.test_storage import DATA, SOURCE, TARGET, claims, sandbox, stop_at


class SafetyTests(unittest.TestCase):
    def test_control_alias_even_before_log_creation(self):
        with fresh() as cfg:
            cfg.database.parent.mkdir()
            alias = cfg.logging.error_file.parent
            alias.mkdir()
            mounts = [([b"1", b"0", b"8:1"], b"/", b"/"),
                      ([b"2", b"1", b"8:1"], os.fsencode(alias), os.fsencode(cfg.database.parent))]

            def mount_id(fd):
                return 2 if Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(alias) else 1

            with patch.object(filesystem, "_mounts", return_value=mounts), \
                    patch.object(filesystem, "mount_id", mount_id):
                for name in (cfg.database.name, "import.lock", cfg.database.name + "-journal"):
                    log = replace(cfg.logging, error_file=alias / name)
                    with self.assertRaisesRegex(config.ConfigError, "Overlapping"):
                        config.validate_storage(replace(cfg, logging=log))
                log = replace(cfg.logging, error_file=alias / "error")
                with self.assertRaisesRegex(config.ConfigError, "rotated"):
                    config.validate_storage(replace(cfg, database=cfg.database.parent / "error.1",
                                                    logging=log))
                mounts[1] = (mounts[1][0], os.fsencode(alias), os.fsencode(cfg.archive / "sub"))
                with self.assertRaisesRegex(config.ConfigError, "Overlapping"):
                    config.validate_storage(cfg)
            self.assertFalse(cfg.lock.exists())

    def test_completed_restart_keeps_evidence_for_missing_or_changed_file(self):
        for changed in (False, True):
            with self.subTest(changed=changed), sandbox() as cfg:
                stop_at(cfg, "COMPLETE")
                final = cfg.archive / TARGET
                if changed:
                    final.write_bytes(b"changed")
                else:
                    final.unlink()
                with recovery.session(cfg) as session:
                    self.assertFalse(session.recover(isolate=True))
                    self.assertTrue(session.issues)
                    self.assertEqual(session.db.execute(
                        "SELECT state FROM recovery_intents").fetchall(), [("COMPLETE",)])
                if changed:
                    self.assertEqual(final.read_bytes(), b"changed")

    def test_secondary_error_cannot_isolate_serious_io_failure(self):
        with fresh() as cfg:
            source = cfg.incoming / SOURCE
            source.write_bytes(DATA)
            other = source.with_name("z.jpg")
            other.write_bytes(b"other")
            runner = test_hooks.HookTests()
            with patch.object(recovery.Transfer, "stage", side_effect=OSError(errno.EIO, "disk")), \
                    patch.object(recovery.Transfer, "mark_uncertain",
                                 side_effect=PermissionError(errno.EACCES, "cannot record")):
                report, _ = runner.invoke(cfg, code=1)
            self.assertIn("cannot record", report["error"])
            self.assertIn("disk", report["error"])
            self.assertEqual(other.read_bytes(), b"other")
            self.assertEqual(claims(cfg)[0].read_bytes(), DATA)
            self.assertFalse(report["hooks"])

    def test_corrupt_index_types_fail_closed(self):
        with sandbox(mode="duplicate") as cfg, database.writer(cfg) as db:
            db.execute("UPDATE archive_files SET digest=?", (b"bad",))
            with self.assertRaises(database.StateError):
                archive.reconcile(db, cfg)
            archive.reconcile(db, cfg, full=True)
            db.execute("UPDATE archive_files SET path=123")
            with self.assertRaises(database.StateError):
                archive.check(db, cfg)
            with self.assertRaises(database.StateError):
                archive.duplicate(cfg, db, "photos", db.execute(
                    "SELECT digest FROM archive_files").fetchone()[0])

    def test_first_dry_run_checks_rejected_volume(self):
        with fresh() as cfg:
            (cfg.incoming / SOURCE).touch()
            (cfg.rejected / ".re_collect.identity").write_text("wrong")
            with self.assertRaisesRegex(database.StateError, "identity"):
                naming.dry_run(replace(cfg, storage_identity={"rejected": "expected"}))
            self.assertFalse(cfg.database.exists())


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.stage = test_deployment.DeploymentTests()
        self.addCleanup(self.stage.doCleanups)
        self.stage.setUp()

    def test_maintenance_refuses_active_default_or_custom_writer(self):
        stage = self.stage
        stage.invoke()
        for directory in ("var/lib/re-collect", "custom/db"):
            parent = stage.root / directory
            parent.mkdir(exist_ok=True, parents=True)
            if directory == "custom/db":
                stage.config.write_text('[paths]\ndatabase="/custom/db/app.sqlite3"\n')
            lock = parent / "import.lock"
            with lock.open("xb") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                before = stage.cli.stat().st_ino
                for uninstall in (False, True):
                    result = stage.invoke(remove=uninstall, fail=True)
                    self.assertIn("Active writer", result.stderr)
                    self.assertEqual(stage.cli.stat().st_ino, before)
            stage.invoke()
        stage.invoke(remove=True)
        self.assertTrue(lock.exists())

    def test_upgrade_cannot_silently_switch_user_database_directory(self):
        stage = self.stage
        stage.invoke("--systemd", user=True)
        stage.env["XDG_DATA_HOME"] = "/changed"
        result = stage.invoke(user=True, fail=True)
        self.assertIn("original data prefix", result.stderr)
        self.assertFalse((stage.root / "changed").exists())

    def test_weekly_job_is_between_import_ticks(self):
        self.stage.invoke("--systemd")
        text = (self.stage.units / "re-collect-reindex.timer").read_text()
        self.assertIn("OnCalendar=Mon *-*-* 00:02:30", text)
