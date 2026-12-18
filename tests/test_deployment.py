"""Install into isolated staging roots. Never talk to a live service manager."""

import json
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from tools import deploy
from tests.test_hooks import configure, python
from tests.test_importer import fresh
from tests.test_storage import DATA, SOURCE
from tests.timing import poll, scaled, wait_for_marker
from re_collect import __version__, database, locking


REPO = Path(__file__).resolve().parents[1]
CONFIG = b"[paths]\n# preserved user configuration\n"
ACCOUNT = pwd.getpwuid(os.getuid()).pw_name


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "stage"
        self.env = dict(os.environ, HOME="/home/example", XDG_CONFIG_HOME="/custom/config",
                        XDG_DATA_HOME="/custom/data", XDG_STATE_HOME="/custom/logs")
        self.tools = self.tmp / "tools"
        self.tools.mkdir()
        self.script("exiftool", "echo 12.57")
        self.env["PATH"] = str(self.tools) + os.pathsep + os.environ["PATH"]
        self.cli = self.root / "usr/local/bin/re.collect"
        self.config = self.root / "etc/re-collect/config.toml"
        self.units = self.root / "etc/systemd/system"

    def script(self, name, text):
        path = self.tools / name
        path.write_text("#!/bin/sh\n" + text + "\n")
        path.chmod(0o755)
        return path

    def invoke(self, *args, user=False, remove=False, fail=False):
        command = [REPO / ("uninstall.sh" if remove else "install.sh"),
                   "--user" if user else "--system", "--destdir", self.root]
        if not (remove or user):
            command.extend(["--service-user", ACCOUNT])
        result = subprocess.run([*command, *args], env=self.env, capture_output=True,
                                text=True, timeout=scaled(20))
        self.assertEqual(result.returncode, 2 if fail else 0, result.stderr)
        return result

    def test_distribution_and_cli_names(self):
        project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["name"], "re-collect")
        self.assertEqual(project["scripts"], {"re.collect": "re_collect.cli:main"})

    def test_incompatible_layout_refused_before_writes(self):
        cases = (
            (False, "usr/local/libexec/re.collect/installation.json"),
            (False, "etc/re.collect/config.toml"),
            (False, "var/lib/re.collect/index.sqlite3-journal"),
            (False, "var/log/re.collect/errors.log"),
            (False, "etc/systemd/system/re.collect.service.d/override.conf"),
            (True, "custom/config/re.collect/config.toml"),
            (True, "custom/data/re.collect/import.lock"),
            (True, "custom/config/systemd/user/re.collect.service"),
            (True, "custom/config/systemd/user/timers.target.wants/re.collect.timer"),
        )
        for i, (user, name) in enumerate(cases):
            with self.subTest(name=name):
                self.root = self.tmp / str(i)
                old = self.root / name
                old.parent.mkdir(parents=True)
                if name.endswith(".timer"):
                    old.symlink_to("../re.collect.timer")
                else:
                    old.write_bytes(DATA)

                def snapshot():
                    return {p: (p.lstat().st_ino, p.lstat().st_mtime_ns, p.lstat().st_size)
                            for p in self.root.rglob("*")}

                before = snapshot()
                self.assertIn("Incompatible", self.invoke(user=user, fail=True).stderr)
                self.assertEqual(snapshot(), before)

    def test_mixed_installation_preserves_managed_files(self):
        old = self.root / "etc/re.collect"
        old.mkdir(parents=True)
        self.invoke()
        inode = self.cli.stat().st_ino
        residual = old / "config.toml"
        residual.write_bytes(DATA)
        self.invoke("--systemd", fail=True)
        self.assertEqual(self.cli.stat().st_ino, inode)
        self.assertFalse(self.units.exists())
        self.invoke(remove=True)
        self.assertEqual(residual.read_bytes(), DATA)

    def test_system_upgrade_and_uninstall(self):
        self.invoke()
        self.assertFalse(self.units.exists())
        self.assertFalse(self.config.exists())
        self.assertTrue(self.config.with_name("config.example.toml").exists())
        self.assertIn(__version__.encode(), subprocess.check_output([self.cli, "--version"], timeout=scaled(10)))
        self.assertIn(b"hooks", subprocess.check_output([self.cli, "--help"], timeout=scaled(10)))
        self.assertEqual((self.root / "var/lib/re-collect").stat().st_mode & 0o777, 0o700)
        files = [self.config, self.root / "var/lib/re-collect/index.sqlite3",
                 self.root / "var/lib/re-collect/import.lock",
                 self.root / "var/log/re-collect/errors.log", self.root / "mnt/archive/photo"]
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(DATA)
        self.config.write_bytes(CONFIG)
        def snapshot():
            return [(p.read_bytes(), p.stat().st_ino, p.stat().st_mode, p.stat().st_mtime_ns)
                    for p in files]
        before = snapshot()
        self.invoke("--systemd")
        self.invoke()
        self.assertTrue((self.units / "re-collect.service").exists())
        self.invoke(remove=True)
        self.invoke(remove=True)
        self.assertFalse(self.cli.exists())
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertEqual(before, snapshot())

    def test_user_paths_and_preservation(self):
        self.invoke("--service-user", ACCOUNT, user=True, fail=True)
        self.invoke("--systemd", user=True)
        self.invoke(user=True)
        binary = self.root / "home/example/.local/bin/re.collect"
        self.assertIn(__version__.encode(), subprocess.check_output([binary, "--version"], timeout=scaled(10)))
        config = self.root / "custom/config/re-collect/config.toml"
        sample = config.with_name("config.example.toml").read_text()
        self.assertNotIn("/var/lib/", sample)
        self.assertNotIn("/var/log/", sample)
        config.write_bytes(CONFIG)
        self.assertTrue((self.root / "custom/data/re-collect").is_dir())
        self.assertTrue((self.root / "custom/logs/re-collect").is_dir())
        retained = [self.root / name for name in (
            "custom/data/re-collect/index.sqlite3", "custom/data/re-collect/import.lock",
            "custom/logs/re-collect/errors.log", "mnt/archive/photo")]
        for path in retained:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(DATA)
        inodes = [path.stat().st_ino for path in retained]
        self.invoke(user=True)
        self.invoke(user=True, remove=True)
        self.assertEqual([path.stat().st_ino for path in retained], inodes)
        self.assertTrue(all(path.read_bytes() == DATA for path in retained))
        self.assertFalse(binary.exists())
        self.assertEqual(config.read_bytes(), CONFIG)

    def test_maintenance_refuses_unidentifiable_writer_before_writes(self):
        self.invoke()
        manifest = self.root / "usr/local/libexec/re-collect/installation.json"
        for raw in (b"", b"bad toml", b"\xff", b"paths=3", b"[paths]\ndatabase=2",
                    b'[paths]\ndatabase="relative/db"', b'[paths]\ndatabase="/"', b'[paths]\ndatabase="///data/index"'):
            self.config.write_bytes(raw)
            for remove in (False, True):
                with self.subTest(raw=raw, remove=remove):
                    before = [(p.stat().st_ino, p.read_bytes()) for p in (manifest, self.cli)]
                    self.invoke(remove=remove, fail=True)
                    self.assertEqual(before, [(p.stat().st_ino, p.read_bytes())
                                              for p in (manifest, self.cli)])
                    self.assertEqual(self.config.read_bytes(), raw)

    def test_xdg_fallback(self):
        self.env.update(XDG_CONFIG_HOME="", XDG_DATA_HOME="relative", XDG_STATE_HOME="")
        self.invoke(user=True)
        home = self.root / "home/example"
        self.assertTrue((home / ".local/share/re-collect").is_dir())
        self.assertTrue((home / ".local/state/re-collect").is_dir())
        self.assertTrue((home / ".config/re-collect/config.example.toml").is_file())

    def test_missing_and_invalid_prerequisites(self):
        self.env["PATH"] = str(self.tools)
        (self.tools / "dirname").symlink_to(shutil.which("dirname"))
        (self.tools / "exiftool").unlink()
        self.assertIn("ExifTool missing", self.invoke(fail=True).stderr)
        self.script("exiftool", "echo malformed")
        self.invoke(fail=True)
        self.assertFalse(self.root.exists())
        with patch.object(sys, "version_info", (3, 10)):
            with self.assertRaisesRegex(ValueError, "Python"):
                deploy.prerequisites()
        with patch.object(deploy.ctypes, "CDLL", return_value=object()):
            with self.assertRaisesRegex(ValueError, "renameat2"):
                deploy.prerequisites()

    def test_unsafe_and_unmanaged_paths(self):
        self.root.mkdir()
        (self.root / "usr").symlink_to(self.tools)
        self.invoke(fail=True)
        self.assertFalse((self.tools / "local").exists())
        (self.root / "usr").unlink()
        self.cli.parent.mkdir(parents=True)
        self.cli.write_bytes(DATA)
        self.invoke(fail=True)
        self.assertEqual(self.cli.read_bytes(), DATA)
        self.cli.unlink()
        self.invoke()
        self.cli.write_bytes(DATA)
        self.invoke(remove=True, fail=True)
        self.assertEqual(self.cli.read_bytes(), DATA)

    def test_real_upgrade_and_repeat(self):
        source = self.tmp / "source"
        for name in ("tools", "re_collect"):
            shutil.copytree(REPO / name, source / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("install.sh", "config.example.toml"):
            shutil.copy2(REPO / name, source / name)
        self.invoke()
        self.config.write_bytes(CONFIG)
        (source / "re_collect/__init__.py").write_text('__version__ = "0.1.1-test"\n')
        for _ in range(2):
            subprocess.run([source / "install.sh", "--system", "--destdir", self.root],
                           env=self.env, check=True, capture_output=True, timeout=scaled(20))
            self.assertIn(b"0.1.1-test", subprocess.check_output([self.cli, "--version"], timeout=scaled(10)))
            self.assertEqual(self.config.read_bytes(), CONFIG)
        self.invoke(remove=True)
        self.assertEqual(self.config.read_bytes(), CONFIG)

    def test_weekly_busy_retry_only(self):
        seen = self.tmp / "seen"
        self.script("sleep", 'echo "$1" >> "$SEEN"')
        fake = self.script("cli", '''echo "$*" >> "$SEEN"
if [ ! -e "$SEEN.once" ]; then touch "$SEEN.once"; exit "$FIRST"; fi
exit 0''')
        for code in (0, 1, 2, 3, 130, 143):
            with self.subTest(code=code):
                seen.write_text("")
                seen.with_suffix(".once").unlink(missing_ok=True)
                result = subprocess.run(["/bin/sh", REPO / "systemd/reindex.sh", fake, "/config"],
                                        env=dict(self.env, SEEN=str(seen), FIRST=str(code)), timeout=scaled(5))
                once = "--config /config reindex"
                self.assertEqual(result.returncode, 0 if code == 3 else code)
                self.assertEqual(seen.read_text().splitlines(), [once, "300", once] if code == 3 else [once])

    def test_failure_handler_and_success_policy(self):
        self.invoke("--systemd")
        self.assertNotIn("OnFailure=", (self.units / "re-collect.service").read_text())
        marker = self.tmp / "alert"
        handler = self.script("alert", 'echo "$1" > "$MARKER"')
        self.invoke("--systemd", "--on-failure", handler)
        for job in ("re-collect", "re-collect-reindex"):
            unit = (self.units / (job + ".service")).read_text()
            self.assertIn("OnFailure=re-collect-failure@%n.service", unit)
            self.assertIn("SuccessExitStatus=3 130 143 SIGINT SIGTERM", unit)
            self.assertIn("TimeoutStartSec=infinity", unit)
            self.assertIn("KillMode=control-group", unit)
            self.assertNotIn("RuntimeMaxSec", unit)
            self.assertIn("Persistent=true", (self.units / (job + ".timer")).read_text())
        text = (self.units / "re-collect-failure@.service").read_text()
        self.assertNotIn("OnFailure=", text)
        self.assertIn(f'ExecStart="{handler}" %i', text)
        subprocess.run([handler, "re-collect.service"], check=True, env=dict(self.env, MARKER=str(marker)), timeout=scaled(10))
        self.assertEqual(marker.read_text().strip(), "re-collect.service")
        self.assertFalse((self.root / "var/lib/re-collect/import.lock").exists())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze missing")
    def test_static_unit_validation(self):
        for user in (False, True):
            with self.subTest(user=user):
                self.invoke("--systemd", "--on-failure", "/bin/true", user=user)
                directory = self.root / "custom/config/systemd/user" if user else self.units
                scratch = self.tmp / ("user" if user else "system")
                scratch.mkdir(mode=0o700)
                prefix = "/home/example/.local" if user else "/usr/local"
                for path in directory.iterdir():
                    (scratch / path.name).write_text(path.read_text().replace(prefix, str(self.root) + prefix))
                search = str(scratch) + (":/usr/lib/systemd/user" if user else ":/usr/lib/systemd/system")
                result = subprocess.run(["systemd-analyze", *(["--user"] if user else []),
                                         "verify", *scratch.iterdir()], capture_output=True, timeout=scaled(15),
                                        env=dict(self.env, SYSTEMD_UNIT_PATH=search, XDG_RUNTIME_DIR=str(scratch)))
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_inherited_lock_after_abnormal_exit(self):
        with fresh() as cfg:
            ready = cfg.source.parent / "ready"
            release = cfg.source.parent / "release"
            hook = python("""from pathlib import Path
import sys,time
Path(sys.argv[1]).touch()
end = time.monotonic() + float(sys.argv[3])
while time.monotonic() < end and not Path(sys.argv[2]).exists():
    time.sleep(.02)
""", ready, release, scaled(30))
            configure(cfg, [("g", hook)])
            (cfg.incoming / SOURCE).write_bytes(DATA)
            parent = python("""from tests.test_importer import jpeg
from unittest.mock import patch
from re_collect.cli import main
import sys
with patch('re_collect.scanner.extract',jpeg):
    sys.exit(main(['run','--config',sys.argv[1]]))
""", cfg.source)
            with subprocess.Popen(parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                try:
                    wait_for_marker(ready, proc)
                    proc.kill()
                    self.assertEqual(proc.wait(timeout=scaled(5)), -signal.SIGKILL)
                    with self.assertRaises(locking.LockBusy), database.writer(cfg):
                        self.fail("overlapping writer")
                finally:
                    release.touch()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=scaled(5))
            for _ in poll(4, .02):
                try:
                    with database.writer(cfg) as db:
                        self.assertEqual(db.execute("SELECT completed FROM hook_state").fetchone(), (0,))
                    break
                except locking.LockBusy:
                    continue
            else:
                self.fail("lock still held")

    def test_installed_cli_synthetic_and_preserved_state(self):
        self.invoke()
        with fresh() as cfg:
            source = cfg.incoming / SOURCE
            source.touch()
            def call(*args):
                out = subprocess.check_output([self.cli, "--config", cfg.source, "--json", *args],
                                              cwd=self.tmp, stderr=subprocess.PIPE, timeout=scaled(15))
                return json.loads(out)
            self.assertEqual(call("run", "--dry-run")["files"][0]["action"], "reject")
            self.assertTrue(source.exists())
            self.assertEqual(call("run")["counts"], {"rejected": 1})
            self.assertFalse(source.exists())
            rejected = cfg.rejected / SOURCE
            files = [cfg.source, cfg.database, cfg.lock, cfg.logging.error_file, rejected]
            before = [(p.stat().st_ino, p.read_bytes()) for p in files]
            self.invoke()
            self.assertEqual(call("info")["files"], 0)
            self.invoke(remove=True)
            self.assertEqual(before, [(p.stat().st_ino, p.read_bytes()) for p in files])

    def test_interrupted_install_can_resume(self):
        opts = type("Options", (), dict(action="install", destdir=str(self.root), system=True,
                    service_user=ACCOUNT, service_group=None, systemd=True, on_failure=None))
        real = deploy.write

        def fail(path, data, mode):
            if path.name == "compatibility_probe.py":
                raise OSError("interrupted")
            real(path, data, mode)

        with patch.dict(os.environ, self.env), patch.object(deploy, "write", fail):
            with self.assertRaisesRegex(OSError, "interrupted"):
                deploy.deploy(opts)
        self.assertTrue(self.cli.is_file())
        self.invoke()
        self.assertTrue((self.units / "re-collect.service").exists())
        self.invoke(remove=True)
        self.assertFalse(self.cli.exists())
