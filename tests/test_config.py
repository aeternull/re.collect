import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from re_collect.config import ConfigError, load_config, validate_storage


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.path = self.base / "test.toml"
        env = patch.dict(os.environ, {"HOME": temp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.text = f'''[paths]
incoming = "{self.base}/in"
archive = "{self.base}/out"
rejected = "{self.base}/bad"
[categories.main]
destination = "."
'''
        self.path.write_text(self.text)

    def parse(self, extra):
        self.path.write_text(self.text + extra)
        return load_config(self.path)

    def roots(self):
        for name in ("in", "out", "bad"):
            (self.base / name).mkdir()

    def test_example(self):
        cfg = load_config(Path(__file__).parents[1] / 'config.example.toml')
        self.assertEqual(cfg.lock, cfg.database.parent / 'import.lock')
        self.assertEqual([h.id for h in cfg.hooks], ['thumbsup', 'piwigo'])
        self.assertEqual(cfg.timezone.key, 'Europe/Kyiv')

    def test_defaults(self):
        cfg = load_config(self.path)
        self.assertEqual(cfg.lock, self.base / '.local/share/re-collect/import.lock')
        self.assertEqual(cfg.logging.error_file, self.base / '.local/state/re-collect/errors.log')
        self.assertEqual(cfg.retry_delays, (300, 900, 1800, 3600, 7200))
        self.assertEqual(cfg.stale_ignored_age, 86400)
        self.assertFalse(cfg.cleanup_empty_dirs)
        self.assertEqual(cfg.cleanup_empty_dirs_min_age, 86400)
        self.assertTrue(cfg.normalize_mtime)
        self.assertEqual(cfg.timezone.key, "local")
        self.assertFalse(cfg.hooks)
        self.assertFalse(cfg.database.parent.exists())

    def test_precedence_and_no_merge(self):
        system = self.base / 'system.toml'
        system.write_text(self.text)
        user = self.base / 'cfg/re-collect/config.toml'
        user.parent.mkdir(parents=True)
        os.environ.update(XDG_CONFIG_HOME=str(self.base/'cfg'),
                          XDG_DATA_HOME=str(self.base/'data'), XDG_STATE_HOME=str(self.base/'state'))
        with patch("re_collect.config.SYSTEM_CONFIG", system):
            self.assertEqual(load_config().lock, Path('/var/lib/re-collect/import.lock'))
            user.write_text(self.text + '[import]\nmin_file_age=0')
            self.assertEqual(load_config().min_file_age, 0)
            self.assertEqual(load_config().lock, self.base/'data/re-collect/import.lock')
            self.assertEqual(load_config().logging.error_file, self.base/'state/re-collect/errors.log')
            self.assertEqual(load_config(self.path).min_file_age, 120)
            user.write_text("invalid")
            with self.assertRaises(ConfigError):
                load_config()
            with self.assertRaises(ConfigError):
                load_config(self.base/'missing')

    def test_incompatible_defaults_block_fallback_and_new_index(self):
        old = self.base / ".config/re.collect/config.toml"
        old.parent.mkdir(parents=True)
        old.write_text(self.text)
        with patch("re_collect.config.SYSTEM_CONFIG", self.path):
            with self.assertRaisesRegex(ConfigError, "Incompatible"):
                load_config()
        state = self.base / ".local/share/re.collect"
        state.mkdir(parents=True)
        (state / "import.lock").touch()
        with self.assertRaisesRegex(ConfigError, "Incompatible"):
            load_config(self.path)
        self.assertFalse(state.with_name("re-collect").exists())

    def test_custom_database(self):
        os.environ['XDG_STATE_HOME'] = "relative"
        self.text = self.text.replace('[paths]', f'[paths]\ndatabase="{self.base}/custom/user.db"')
        cfg = self.parse('[hooks]\nretry_delays=[]')
        self.assertEqual(cfg.lock, self.base/'custom/import.lock')
        self.assertEqual(cfg.logging.error_file, self.base/'.local/state/re-collect/errors.log')
        self.assertEqual(cfg.retry_delays, ())

    def test_bad_settings(self):
        for setting in ['stability_interval=0', 'min_file_age=-1', 'min_year=10000',
                        'stale_ignored_age=-1', 'stale_ignored_age=true', 'stale_ignored_age=1.5',
                        'cleanup_empty_dirs=1', 'cleanup_empty_dirs="true"',
                        'cleanup_empty_dirs_min_age=0', 'cleanup_empty_dirs_min_age=-1',
                        'cleanup_empty_dirs_min_age=true', 'cleanup_empty_dirs_min_age=1.5',
                        'cleanup_empty_dirs_min_age="1"', 'normalize_mtime=1', 'timezone="Missing/Zone"', 'typo=true',
                        'video_extensions=["jpg"]', 'photo_extensions=["JPG","jpg"]',
                        'photo_extensions=[]\nvideo_extensions=[]', 'min_year=true',
                        'uploader_temp_patterns=["sub/*"]']:
            with self.subTest(setting=setting), self.assertRaises(ConfigError):
                self.parse('[import]\n' + setting)

    def test_invalid_naming(self):
        for value in ("/root", "a//b", "a/", "../x", ".processing", ".re_collect.identity", "{YYYY!r}",
                      "{YYYY.year}", "{MMM:>8}", "{unknown}", "{}", "{", "unsorted"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                self.parse(f'[naming]\ndated_directory="{value}"')
        for setting in ('dated_stem="x/y"', 'dated_stem=""', 'dated_stem=2', 'other="x"'):
            with self.assertRaises(ConfigError):
                self.parse("[naming]\n" + setting)

    def test_bad_tables(self):
        hook = '[[hooks.post_import]]\nid="x"\ncommand=["/example"]\n'
        for item in ['[logging]\nlevel="unknown"', '[logging]\nbackup_count=0',
                     '[logging]\nmax_bytes=false', '[hooks]\ntimeout=0',
                     '[hooks]\nretry_delays=[1,-1]', hook*2,
                     hook.replace('/example','relative'), hook.replace('x"', 'x !"'),
                     hook.replace('id="x"', ''), hook.replace('["/example"]', '"shell"'),
                     '[storage_identity]\narchive="a"\nincoming="a"', '[unknown]']:
            with self.subTest(item=item), self.assertRaises(ConfigError):
                self.parse(item)

    def test_category_namespace(self):
        for dest in ['.', '../a', '/abs', '2025/x', 'unsorted', '.processing', 'a//b']:
            with self.subTest(dest=dest), self.assertRaises(ConfigError):
                self.parse(f'[categories.other]\ndestination="{dest}"')
        with self.assertRaises(ConfigError):
            self.parse('[categories.a]\ndestination="a"\n[categories.b]\ndestination="a/b"')

    def test_storage_overlap(self):
        for value in ('relative', f'{self.base}/in/data', f'{self.base}/out',
                      f'{self.base}/../other', f'{self.base}/import.lock'):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                self.path.write_text(self.text.replace('[paths]', f'[paths]\ndatabase="{value}"'))
                load_config(self.path)

    def test_control_collisions(self):
        self.text = self.text.replace('[paths]', f'[paths]\ndatabase="{self.base}/data.1"')
        for suffix in ('data', 'data.1-wal', 'data.1-journal', 'import.lock'):
            with self.subTest(suffix=suffix), self.assertRaises(ConfigError):
                self.parse(f'[logging]\nerror_file="{self.base}/{suffix}"')

    def test_marker(self):
        self.roots()
        cfg = self.parse('[storage_identity]\narchive="expected"')
        marker = cfg.archive/'.re_collect.identity'
        (cfg.archive / ".re.collect.identity").write_text("expected")
        with self.assertRaises(FileNotFoundError):
            validate_storage(cfg)
        marker.write_text('wrong')
        with self.assertRaises(ConfigError):
            validate_storage(cfg)
        marker.write_text('expected\n')
        validate_storage(cfg)
        self.assertFalse(cfg.lock.exists())

    def test_symlinks(self):
        (self.base/'link').symlink_to(self.base)
        with self.assertRaises(ConfigError):
            load_config(self.base/'link/test.toml')
        (self.base/'config').symlink_to(self.path)
        with self.assertRaises(ConfigError):
            load_config(self.base/'config')
        self.roots()
        cfg = self.parse('[storage_identity]\narchive="expected"')
        (cfg.archive/'.re_collect.identity').symlink_to(self.path)
        with self.assertRaises(OSError):
            validate_storage(cfg)

    def test_hard_linked_lock(self):
        self.roots()
        cfg = load_config(self.path)
        cfg.lock.parent.mkdir(parents=True)
        cfg.lock.hardlink_to(self.path)
        with self.assertRaises(ConfigError):
            validate_storage(cfg)
