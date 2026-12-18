"""Phase 6 integration tests. Only local scratch commands and synthetic files."""

from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.timing import poll, scaled, wait_for_marker
from re_collect import database, hooks, recovery
from re_collect.cli import main
from re_collect.config import ConfigError, load_config
from tests.test_importer import fresh, jpeg
from tests.test_storage import DATA, SOURCE, sandbox, stop_at


def configure(cfg, gallery=(), notify=(), settings=""):
    text = cfg.source.read_text().split("[[hooks.post_import]]")[0].split("[hooks]")[0]
    text += "[hooks]\n" + settings + "\n"
    for group, commands in (("post_import", gallery), ("post_run", notify)):
        for name, argv, *timeout in commands:
            text += f'[[hooks.{group}]]\nid={json.dumps(name)}\ncommand={json.dumps(argv)}\n'
            if timeout:
                text += f'timeout={timeout[0]}\n'
    cfg.source.write_text(text)
    return load_config(cfg.source)


def python(script, *args):
    return [sys.executable, "-B", "-c", script, *map(str, args)]


def append(path):
    return python("import sys;open(sys.argv[1],'a').write('x')", path)


def capture(path):
    return python("import sys;open(sys.argv[1],'ab').write(sys.stdin.buffer.read())", path)


class HookTests(unittest.TestCase):
    def invoke(self, cfg, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("re_collect.scanner.extract", jpeg):
            actual = main(["--config", str(cfg.source), "--json", *(args or ["run"])])
        self.assertEqual(actual, code, err.getvalue())
        row = json.loads(out.getvalue())
        self.assertEqual(row["exit_code"], code)
        return row, err.getvalue()

    def status(self, cfg, **kwargs):
        return {r["id"]: r for r in self.invoke(cfg, "hooks", "status", **kwargs)[0]["hooks"]}

    def test_configuration(self):
        with fresh() as cfg:
            cfg = configure(cfg, notify=[("n", ["/bin/true"])])
            self.assertEqual(cfg.notifications[0].timeout, 60)
            for argv in ([], ["relative"], [""], ["/bin/true", 5]):
                with self.assertRaises(ConfigError):
                    configure(cfg, notify=[("n", argv)])
            for value in ("0", "-1", "true", '"60"'):
                with self.assertRaises(ConfigError):
                    configure(cfg, notify=[("n", ["/bin/true"], value)])
            with self.assertRaises(ConfigError):
                configure(cfg, settings="retry_delays=[1,2,3,4,5,6]")
            with self.assertRaises(ConfigError):
                configure(cfg, [("x", ["/bin/true"])], [("x", ["/bin/true"])])

    def test_coalescing_payload_and_duplicate_only(self):
        with fresh() as cfg:
            calls = cfg.source.parent / "calls"
            payload = calls.with_suffix(".json")
            configure(cfg, [("gallery", append(calls))], [("n", capture(payload))])
            folder = cfg.incoming / SOURCE.parent
            for name in ("a", "b", "c"):
                (folder / name).write_bytes(name.encode())
            result, _ = self.invoke(cfg)
            self.assertEqual(json.loads(payload.read_bytes()), result)
            self.assertEqual(calls.read_text(), "x")
            self.assertEqual(result["hooks"][0]["generation"], 3)
            self.assertEqual(self.status(cfg)["gallery"]["completed"], 3)
            (folder / "a").write_bytes(b"a")
            (folder / "d").touch()
            result, _ = self.invoke(cfg)
            self.assertEqual(result["counts"], {"duplicate": 1, "rejected": 1})
            self.assertFalse(result["hooks"])
            self.assertEqual(calls.read_text(), "x")
            self.assertEqual(json.loads(payload.read_text().splitlines()[-1]), result)

    def test_all_retry_intervals_exhaustion_and_manual_retry(self):
        with fresh() as cfg:
            log = cfg.source.parent / "delivery"
            flag = log.with_suffix(".ready")
            command = python("import os,sys;sys.exit(not os.path.exists(sys.argv[1]))", flag)
            configure(cfg, [("gallery", command)], [("n", capture(log))])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            (cfg.incoming / SOURCE).with_name(".upload").touch()
            cfg.source.write_text(cfg.source.read_text().replace(
                "[import]", "[import]\ncleanup_empty_dirs=true"))
            old = (cfg.incoming / SOURCE).parent / "empty"
            old.mkdir()
            os.utime(old, (1, 1))
            now = 1800000000
            for i, delay in enumerate((300, 900, 1800, 3600, 7200), 1):
                with patch("re_collect.hooks.time.time", return_value=now):
                    result, _ = self.invoke(cfg, code=1)
                    self.assertFalse(old.exists())
                    row = self.status(cfg)["gallery"]
                    self.assertEqual(row["failures"], i)
                    self.assertEqual(row["next_attempt"], now + delay)
                    self.assertEqual(json.loads(log.read_text().splitlines()[-1]), result)
                now += delay
                with patch("re_collect.hooks.time.time", return_value=now - 1):
                    idle, _ = self.invoke(cfg)
                    self.assertFalse(idle["hooks"])
                    self.assertEqual(json.loads(log.read_text().splitlines()[-1]), idle)
                    if i == 1:
                        (cfg.incoming / SOURCE).write_bytes(b"new")
                        self.assertFalse(self.invoke(cfg)[0]["hooks"])
                        updated = self.status(cfg)["gallery"]
                        self.assertEqual(updated, dict(row, pending=2))
            with patch("re_collect.hooks.time.time", return_value=now):
                result, _ = self.invoke(cfg, code=1)
            self.assertEqual(result["suspended"], ["gallery"])
            self.assertEqual(self.status(cfg)["gallery"]["failures"], 6)
            (cfg.incoming / SOURCE).write_bytes(b"another")
            self.assertEqual(self.invoke(cfg)[0]["suspended"], ["gallery"])
            flag.touch()
            result, _ = self.invoke(cfg, "hooks", "retry", "gallery")
            self.assertEqual(result["hooks"][0]["result"], "success")
            self.assertEqual(json.loads(log.read_text().splitlines()[-1]), result)
            row = self.status(cfg)["gallery"]
            self.assertEqual((row["completed"], row["failures"], row["state"]), (3, 0, "idle"))
            self.assertFalse(self.invoke(cfg, "hooks", "retry")[0]["hooks"])

    def test_independent_hooks_launch_errors_and_retry_all(self):
        with fresh() as cfg:
            log = cfg.source.parent / "notification"
            noisy = python("import sys;print('SECRET'*500000);print('SECRET',file=sys.stderr)")
            configure(cfg, [("missing", ["/no-such-hook", "SECRET"]), ("bad", ["/bin/false"]),
                            ("ok", noisy)], [("badnotify", ["/bin/false"]), ("n", capture(log))],
                      "retry_delays=[]")
            (cfg.incoming / SOURCE).write_bytes(DATA)
            result, err = self.invoke(cfg, code=1)
            self.assertEqual([r["result"] for r in result["hooks"]], ["failed", "failed", "success"])
            self.assertEqual(json.loads(log.read_text()), result)
            self.assertNotIn("SECRET", err + cfg.logging.error_file.read_text() + log.read_text())
            self.assertIn("badnotify", cfg.logging.error_file.read_text())
            result, _ = self.invoke(cfg, "hooks", "retry", code=1)
            self.assertEqual([r["id"] for r in result["hooks"]], ["missing", "bad"])
            self.assertEqual(self.status(cfg)["bad"]["failures"], 1)
            self.assertFalse((cfg.incoming / SOURCE).exists())

    def test_config_change_history_and_reactivation(self):
        with fresh() as cfg:
            old = ("old", ["/bin/false"])
            configure(cfg, [old])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            self.invoke(cfg, code=1)
            row = self.status(cfg)["old"]
            configure(cfg, [("new", ["/bin/true"])])
            self.assertFalse(self.invoke(cfg)[0]["hooks"])
            self.assertEqual(self.status(cfg)["old"]["state"], "inactive")
            self.assertEqual(self.status(cfg)["new"]["pending"], 0)
            configure(cfg, [("old", ["/bin/true"])])
            (cfg.incoming / SOURCE).write_bytes(b"replacement")
            self.assertEqual(self.status(cfg, code=1)["old"]["state"], "conflict")
            self.invoke(cfg, code=1)
            self.invoke(cfg, "hooks", "retry", code=1)
            self.assertTrue((cfg.incoming / SOURCE).exists())
            configure(cfg, [old], settings="retry_delays=[1]")
            self.assertEqual(self.status(cfg)["old"], row)

    def test_recovery_publication_and_undated(self):
        with sandbox() as cfg:
            stop_at(cfg, "PUBLISHED", "undated")
            log = cfg.source.parent / "notify"
            configure(cfg, [("gallery", ["/bin/true"])], [("n", capture(log))])
            report, _ = self.invoke(cfg)
            self.assertEqual(report["counts"], {"recovered": 1, "undated": 1})
            self.assertEqual(report["hooks"][0]["result"], "success")
            self.assertEqual(json.loads(log.read_text()), report)

    def test_global_failure_notifies_without_gallery_and_local_error(self):
        with fresh() as cfg:
            log = cfg.source.parent / "notify"
            configure(cfg, [("g", ["/bin/true"])], [("n", capture(log))])
            path = cfg.incoming / SOURCE
            path.write_bytes(DATA)
            path.with_name("z").write_bytes(b"last")
            store = recovery.Storage.store_intent

            def fail(session, item):
                if item.path.name == "z":
                    raise sqlite3.OperationalError("database failed")
                return store(session, item)

            with patch.object(recovery.Storage, "store_intent", fail):
                result, _ = self.invoke(cfg, code=1)
            self.assertEqual(json.loads(log.read_text()), result)
            self.assertEqual(result["counts"], {"imported": 1})
            self.assertFalse(result["hooks"])
            with patch.object(recovery.Storage, "store_intent", side_effect=FileNotFoundError(2,"gone")):
                result, _ = self.invoke(cfg, code=1)
            self.assertEqual(result["counts"], {"error": 1})
            self.assertEqual(json.loads(log.read_text().splitlines()[-1]), result)

    def test_stale_warnings_and_idle_delivery(self):
        with fresh() as cfg:
            payload = cfg.source.parent / "reports"
            configure(cfg, notify=[("capture", capture(payload))])
            cfg.source.write_text(cfg.source.read_text().replace("[import]",
                '[import]\nuploader_temp_patterns=["*.part"]'))
            folder = (cfg.incoming / SOURCE).parent
            for name in (".old.part", "old.part", "fresh.part", ".blocked/nested", ".re_collect.identity"):
                path = folder / name
                path.parent.mkdir(exist_ok=True)
                path.touch()
                if name != "fresh.part":
                    os.utime(path, (1, 1))
            (folder / ".link").symlink_to(folder / "old.part")
            for enabled in (True, False):
                if not enabled:
                    cfg.source.write_text(cfg.source.read_text().replace("[import]", "[import]\nstale_ignored_age=0"))
                report, log = self.invoke(cfg)
                self.assertEqual(json.loads(payload.read_text().splitlines()[-1]), report)
                self.assertEqual(report["counts"], {})
                self.assertFalse(report["incomplete"])
                self.assertIn("Batch counts:", log)
                if enabled:
                    message = next(line.split("WARNING: ", 1)[1] for line in log.splitlines()
                                   if "WARNING: stale_ignored_uploads" in line)
                    self.assertEqual(log.count("WARNING: stale_ignored_uploads"), 1)
                    self.assertIn("WARNING " + message, cfg.logging.error_file.read_text())
                    warning, = report["warnings"]
                    self.assertEqual(warning["code"], "stale_ignored_uploads")
                    self.assertEqual(warning["file_count"], 2)
                    self.assertEqual(warning["by_reason"], {"hidden": 1, "uploader_temp_pattern": 1})
                    self.assertGreaterEqual(warning["oldest_age_seconds"], 86400)
                else:
                    self.assertEqual(report["warnings"], [])
            self.assertEqual(len(payload.read_text().splitlines()), 2)
            self.assertEqual(cfg.logging.error_file.read_text().count("WARNING stale_ignored_uploads"), 1)

    def test_stale_warning_after_global_failure_uses_only_stderr(self):
        with fresh() as cfg:
            cfg.source.write_text(cfg.source.read_text().replace(
                "[import]", "[import]\ncleanup_empty_dirs=true"))
            path = (cfg.incoming / SOURCE).with_name(".old")
            path.touch()
            os.utime(path, (1, 1))
            with patch("re_collect.importer._cleanup_empty_dirs", side_effect=OSError("storage failed")):
                report, log = self.invoke(cfg, code=1)
            self.assertEqual(report["warnings"][0]["file_count"], 1)
            self.assertEqual(log.count("WARNING: stale_ignored_uploads"), 1)
            persistent = cfg.logging.error_file.read_text()
            self.assertIn("storage failed", persistent)
            self.assertNotIn("stale_ignored_uploads", persistent)

    def test_no_events_or_read_only(self):
        with fresh() as cfg:
            log = cfg.source.parent / "notify"
            configure(cfg, notify=[("n", append(log))])
            self.invoke(cfg, "hooks", "status", code=1)
            self.assertFalse(cfg.lock.exists())
            self.invoke(cfg)
            self.invoke(cfg, "reindex")
            path = cfg.incoming / SOURCE
            path.write_bytes(DATA)
            for args in (("scan",), ("run", "--dry-run"), ("check",), ("info",),
                         ("hooks", "status"), ("hooks", "retry")):
                self.invoke(cfg, *args)
            cfg.source.write_text(cfg.source.read_text().replace('readiness="atomic"', 'min_file_age=3600'))
            self.invoke(cfg)
            self.assertEqual(log.read_text(), "xx")
            with database.writer(cfg):
                self.invoke(cfg, "hooks", "retry", code=3)
            self.assertEqual(log.read_text(), "xx")

    def test_failed_notification_timeout_and_closed_pipe(self):
        with fresh() as cfg:
            log = cfg.source.parent / "notify"
            cfg = configure(cfg, notify=[("slow", python(f"import time;time.sleep({scaled(30)})"), math.ceil(scaled(1))),
                                         ("no", ["/bin/false"]), ("yes", capture(log))])
            (cfg.incoming / SOURCE).touch()
            result, err = self.invoke(cfg)
            self.assertIn("timeout", err)
            self.assertEqual(json.loads(log.read_text()), result)
            with database.writer(cfg) as db:
                reason = hooks.execute(cfg.notifications[1], math.ceil(scaled(5)), db.lock_fd, lambda: False,
                                       b"x" * 2000000)
                self.assertIn(reason, ("pipe or process error", "exit 1"))

    def test_group_timeout(self):
        with fresh() as cfg:
            marker = cfg.source.parent / "child"
            child = """import os,signal,sys,time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open(sys.argv[1],'w').write(str(os.getpid()))
time.sleep(float(sys.argv[2]))
"""
            leader = python("import subprocess,sys,time;subprocess.Popen(sys.argv[1:]);time.sleep(float(sys.argv[-1]))",
                            *python(child, marker, scaled(40)))
            configure(cfg, [("slow", leader), ("ok", ["/bin/true"])], settings=f"timeout={math.ceil(scaled(1))}")
            (cfg.incoming / SOURCE).write_bytes(DATA)
            result, _ = self.invoke(cfg, code=1)
            self.assertEqual(result["hooks"][0]["error"], "timeout")
            self.assertEqual(result["hooks"][1]["result"], "success")
            pid = int(marker.read_text())
            for _ in poll(1):
                try:
                    if Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
                        break
                except FileNotFoundError:
                    break
            else:
                self.fail("descendant survived timeout")

    def test_kill_after_external_success_before_commit(self):
        with fresh() as cfg:
            calls = cfg.source.parent / "count"
            configure(cfg, [("x", append(calls))])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            script = """import os,signal,sys
from unittest.mock import patch
from tests.test_importer import jpeg
from re_collect.cli import main
def kill(*args):
    os.kill(os.getpid(),signal.SIGKILL)
with patch('re_collect.scanner.extract',jpeg), patch('re_collect.hooks._save',kill):
    main(['run','--config',sys.argv[1]])
"""
            proc = subprocess.run(python(script, cfg.source), capture_output=True, timeout=scaled(15))
            self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)
            self.assertEqual(calls.read_text(), "x")
            self.assertEqual(self.status(cfg)["x"]["completed"], 0)
            self.invoke(cfg)
            self.assertEqual(calls.read_text(), "xx")
            self.assertEqual(self.status(cfg)["x"]["completed"], 1)

    def test_interrupt_running_hook_keeps_pending_and_serializes_retry(self):
        with fresh() as cfg:
            marker = cfg.source.parent / "started"
            release = marker.with_name("release")
            cmd = python("""import pathlib,sys,time
path=pathlib.Path(sys.argv[1])
if not path.exists():
    path.touch()
    end = time.monotonic() + float(sys.argv[2])
    while time.monotonic() < end and not pathlib.Path(sys.argv[3]).exists():
        time.sleep(.02)
""", marker, scaled(30), release)
            configure(cfg, [("active", cmd)])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            script = """from tests.test_importer import jpeg
from unittest.mock import patch
from re_collect.cli import main
import sys
with patch('re_collect.scanner.extract',jpeg):
    sys.exit(main(['run','--json','--config',sys.argv[1]]))
"""
            with subprocess.Popen(python(script, cfg.source), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    wait_for_marker(marker, proc)
                    self.invoke(cfg, "hooks", "retry", code=3)
                    proc.terminate()
                    stdout, stderr = proc.communicate(timeout=scaled(10))
                    self.assertEqual(proc.returncode, 143, stderr)
                    self.assertEqual(json.loads(stdout)["hooks"][0]["result"], "interrupted")
                finally:
                    release.touch()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=scaled(5))
            row = self.status(cfg)["active"]
            self.assertEqual((row["state"], row["failures"]), ("pending", 0))
            self.assertEqual(self.invoke(cfg)[0]["hooks"][0]["result"], "success")

    def test_retry_only_selected_and_uncertain_guard(self):
        with fresh() as cfg:
            configure(cfg, [("a", ["/bin/false"]), ("b", ["/bin/false"])])
            path = cfg.incoming / SOURCE
            path.write_bytes(DATA)
            self.invoke(cfg, code=1)
            old = self.status(cfg)["b"]
            result, _ = self.invoke(cfg, "hooks", "retry", "a", code=1)
            self.assertEqual([r["id"] for r in result["hooks"]], ["a"])
            self.assertEqual(old, self.status(cfg)["b"])
            path.write_bytes(b"second")
            with patch.object(recovery.Transfer, "stage", side_effect=OSError(5, "disk error")):
                self.invoke(cfg, code=1)
            result, _ = self.invoke(cfg, "hooks", "retry", code=1)
            self.assertIn("Uncertain durability", result["error"])
            self.assertFalse(result["hooks"])

    def test_notice_only_failure_preserves_success_and_independent_delivery(self):
        with fresh() as cfg:
            log = cfg.source.parent / "notify"
            configure(cfg, notify=[("missing", ["/does-not-exist"]), ("ok", capture(log))])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            result, err = self.invoke(cfg)
            self.assertIn("launch failed", err)
            self.assertEqual(json.loads(log.read_text()), result)
            self.assertEqual(result["counts"], {"imported": 1})
            self.assertEqual(self.status(cfg), {})
            self.assertFalse(result["incomplete"])

    def test_completed_generation_never_advances_past_attempt(self):
        with fresh() as cfg:
            configure(cfg, [("g", ["/bin/true"])])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            original = hooks._save

            def advance(db, *args):
                self.assertFalse(db.in_transaction)
                db.execute("UPDATE hook_state SET pending=pending+1")
                return original(db, *args)

            with patch.object(hooks, "_save", advance):
                self.invoke(cfg)
            row = self.status(cfg)["g"]
            self.assertEqual((row["pending"], row["completed"]), (2, 1))
            self.invoke(cfg)
            self.assertEqual(self.status(cfg)["g"]["completed"], 2)
