from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.timing import scaled
from re_collect.cli import main
from re_collect.logging_setup import console, persistent
from re_collect.config import LogSettings


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.cfg = self.base / "config.toml"
        self.cfg.write_text(f'''[paths]
incoming="{self.base}/in"
archive="{self.base}/archive"
rejected="{self.base}/reject"
database="{self.base}/index.sqlite3"
[categories.media]
destination="."
[logging]
error_file="{self.base}/errors.log"
[[hooks.post_import]]
id="sync"
command=["/missing"]
''')

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_help_and_version(self):
        for argv in (['--help'], ['--version'], ['run', '--help'], ['hooks', 'retry', '--help']):
            with self.subTest(argv=argv):
                result = subprocess.run([sys.executable, "-B", "-m", "re_collect", *argv],
                                        capture_output=True, text=True, timeout=scaled(5),
                                        env={"HOME": str(self.base), "PATH": ""})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("re.collect", result.stdout)
                self.assertFalse(result.stderr)

    def test_commands_do_not_mutate(self):
        before = {p: p.stat().st_mtime_ns for p in self.base.rglob('*')}
        for command in ("run", "run --dry-run", "scan", "check", "info", "reindex --full",
                        "hooks status", "hooks retry", "hooks retry sync"):
            with self.subTest(command=command):
                code, out, err = self.invoke('--config', str(self.cfg), *command.split(), '--json')
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out)['exit_code'], code)
                if command == 'scan':
                    self.assertEqual(json.loads(out)['counts'], {'error': 1})
                    self.assertIn('No such file', err)
                elif command in ('check', 'info', 'hooks status'):
                    self.assertIn('Missing database', err)
                else:
                    self.assertIn('No such file', err)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.base.rglob('*')})

    def test_errors(self):
        for args in (['scan', '--full'], ['--config', 'missing', 'run'],
                     ['hooks', 'retry', 'bad', '--config', str(self.cfg)], ['hooks']):
            code, out, err = self.invoke('--json', *args)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)['exit_code'], code)
            self.assertTrue(err)

    def test_console(self):
        code, out, err = self.invoke('info', '--config', str(self.cfg), '--verbose')
        self.assertEqual(code, 1)
        self.assertFalse(out)
        self.assertIn('DEBUG', err)

    def test_injected_line(self):
        self.cfg.write_text(self.cfg.read_text().replace('id="sync"', 'id="bad\\nERROR"'))
        code, out, err = self.invoke('info', '--config', str(self.cfg))
        self.assertEqual(code, 2)
        self.assertEqual(len(err.splitlines()), 1)

    def test_warning_rotation(self):
        log = self.base / "errors.log"
        settings = LogSettings(log, "INFO", 1, 2)
        with redirect_stderr(StringIO()):
            logger = console()
            with persistent(logger, settings):
                logger.info("not persistent")
                self.assertEqual(log.read_bytes(), b'')
                logger.warning("old")
                logger.error("second")
                logger.warning("third")
                logger.error("bad\nname")
        self.assertIn('bad\\nname', log.read_text())
        self.assertIn('third', (self.base / 'errors.log.1').read_text())
        self.assertIn('second', (self.base / 'errors.log.2').read_text())
        self.assertFalse((self.base / 'errors.log.3').exists())

    def test_log_errors_propagate(self):
        log = self.base / "errors.log"
        with redirect_stderr(StringIO()):
            logger = console()
        settings = LogSettings(log, "INFO", 1000, 1)
        with persistent(logger, settings):
            with patch('re_collect.logging_setup.os.open', side_effect=OSError("full")):
                with redirect_stderr(StringIO()), self.assertRaises(OSError):
                    logger.warning("write failure")
        unsafe = self.base / 'unsafe'
        unsafe.symlink_to(log)
        with self.assertRaises(OSError), persistent(logger, LogSettings(unsafe, "INFO", 100, 1)):
            self.fail("Unexpectedly followed a symlink")

    def test_unsafe_last_backup(self):
        log = self.base / "errors.log"
        log.write_text("keep")
        backup = self.base / "errors.log.1"
        backup.symlink_to(self.cfg)
        with redirect_stderr(StringIO()):
            logger = console()
            with persistent(logger, LogSettings(log, "INFO", 1, 1)):
                with self.assertRaises(OSError):
                    logger.warning("rotate")
        self.assertTrue(backup.is_symlink())
        self.assertEqual(log.read_text(), "keep")
