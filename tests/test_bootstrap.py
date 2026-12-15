"""Stop a fresh writer on either side of SQLite creation and schema commit."""

from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from tests.timing import scaled
from re_collect.config import load_config
from re_collect.database import StateError, statistics, writer


CHILD = """
import os, signal, sys
from re_collect import database
from re_collect.config import load_config

cfg = load_config(sys.argv[1])
stage = sys.argv[2]
def kill():
    os.kill(os.getpid(), signal.SIGKILL)

connect = database.sqlite3.connect
def instrument(*args, **kwargs):
    if stage == 'empty':
        kill()
    db = connect(*args, **kwargs)
    def trace(sql):
        if stage == 'transaction' and sql.startswith('INSERT INTO settings'):
            kill()
    db.set_trace_callback(trace)
    return db
database.sqlite3.connect = instrument
open_db = database._connect
def before(*args, **kwargs):
    if stage == 'lock':
        kill()
    return open_db(*args, **kwargs)
database._connect = before
with database.writer(cfg):
    if stage == 'committed':
        kill()
"""


class BootstrapTests(unittest.TestCase):
    def test_interrupted_first_use(self):
        for stage in ('lock', 'empty', 'transaction', 'committed'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = root/'config.toml'
                config.write_text('[paths]\n' + ''.join(
                    f'{key}="{root/key}"\n' for key in ('incoming','archive','rejected'))
                    + f'database="{root}/state/db"\n[categories.main]\ndestination="."\n')
                cfg = load_config(config)
                for path in (cfg.incoming, cfg.archive, cfg.rejected):
                    path.mkdir()
                result = subprocess.run([sys.executable, '-B', '-c', CHILD, config, stage],
                                        timeout=scaled(10))
                self.assertEqual(result.returncode, -signal.SIGKILL)
                self.assertTrue(cfg.lock.exists())
                if stage == 'committed':
                    with writer(cfg) as db:
                        self.assertFalse(statistics(db)['initialized'])
                else:
                    before = {p: p.read_bytes() for p in cfg.lock.parent.iterdir()}
                    with self.assertRaises(StateError), writer(cfg):
                        self.fail('Unexpected automatic initialization')
                    self.assertEqual(before, {p: p.read_bytes() for p in cfg.lock.parent.iterdir()})
