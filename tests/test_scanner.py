from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from tests.timing import scaled
from re_collect.cli import main
from re_collect.config import load_config
from re_collect.metadata import BATCH_SIZE, extract, run_exiftool
from re_collect.scanner import scan


def row(fd, kind="JPEG", **tags):
    return {"SourceFile": f"/proc/self/fd/{fd}", "File:FileType": kind, **tags}


def photos(fds):
    return json.dumps([row(fd) for fd in reversed(fds)])


class Incoming(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg_file = self.root / "cfg.toml"
        self.cfg_file.write_text(f'''[paths]
incoming = "{self.root}/in"
archive = "{self.root}/archive"
rejected = "{self.root}/rejected"
database = "{self.root}/state/index.db"
[import]
min_file_age=0
stability_interval=1
timezone="Europe/Kyiv"
uploader_temp_patterns=["*.partial"]
[categories.a]
destination="."
[categories.b]
destination="other"
''')
        self.cfg = load_config(self.cfg_file)
        self.folder = self.cfg.incoming / 'u/a'
        self.folder.mkdir(parents=True)
        self.wait = Mock()
        self.runner = Mock(side_effect=photos)

    def analyze(self):
        return scan(self.cfg, wait=self.wait, runner=self.runner)


class ScannerTests(Incoming):
    def test_batch_order(self):
        for i in range(BATCH_SIZE + 1):
            (self.folder/str(i)).write_bytes(b"fixture")
        other = self.cfg.incoming/'0/b'
        other.mkdir(parents=True)
        (other/'first').write_bytes(b"fixture")
        found = self.analyze()
        self.wait.assert_called_once_with(1)
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual(len(found), BATCH_SIZE+2)
        self.assertEqual(found[-1].path, Path('0/b/first'))
        names = [os.fsencode(f.path) for f in found[:-1]]
        self.assertEqual(names, sorted(names))

    def test_idle_special_unknown_and_links(self):
        (self.folder/'temp.partial').write_bytes(b'x')
        os.mkfifo(self.folder/'fifo')
        (self.folder/'symlink').symlink_to(self.cfg_file)
        (self.folder/'loop').symlink_to(self.cfg.incoming)
        for directory in ['.processing/u/a', 'u/unknown']:
            path = self.cfg.incoming/directory
            path.mkdir(parents=True)
            (path/'x').write_bytes(b'x')
        (self.folder/'linked').hardlink_to(self.cfg_file)
        found = self.analyze()
        self.assertEqual([f.analysis.status for f in found], ['deferred','ignored'])
        self.wait.assert_not_called()
        self.runner.assert_not_called()

    def test_hidden_entries_and_temporary_publication(self):
        for relative in (".user/a/file", "u/.unknown/file", "u/a/.empty",
                         "u/a/trip/.uploads/file", "u/a/.photo.jpg", "u/a/upload.partial"):
            path = self.cfg.incoming / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.assertEqual(self.analyze(), [])
        self.wait.assert_not_called()
        self.runner.assert_not_called()

        folder = self.folder / "trip.partial"
        folder.mkdir()
        visible = folder / "photo.PARTIAL"
        (self.folder / "upload.partial").write_bytes(b"fixture")
        (self.folder / "upload.partial").rename(visible)
        for policy in ("stable", "atomic"):
            with self.subTest(policy=policy):
                self.wait.reset_mock()
                self.cfg = replace(self.cfg, readiness=policy)
                found = self.analyze()
                self.assertEqual([f.path for f in found], [visible.relative_to(self.cfg.incoming)])
                self.assertEqual(self.wait.call_count, int(policy == "stable"))

    def test_stale_age_boundary(self):
        now = 100 * 10**9
        for name, age in ((".exact", 3 * 10**9), ("young.partial", 3 * 10**9 - 1),
                          (".future", -1), ("old.partial", 5 * 10**9)):
            path = self.folder / name
            path.touch()
            os.utime(path, ns=(now-age, now-age))
        stale = []
        findings = scan(replace(self.cfg, stale_ignored_age=3), clock=lambda: now,
                        wait=self.wait, runner=self.runner,
                        on_stale=lambda reason, age: stale.append((reason, age)))
        self.assertEqual(findings, [])
        self.assertCountEqual(stale, [("hidden", 3), ("uploader_temp_pattern", 5)])
        self.wait.assert_not_called()
        self.runner.assert_not_called()

    def test_age(self):
        path = self.folder/'file'
        path.write_bytes(b'abc')
        cfg = replace(self.cfg, min_file_age=2)
        clock = path.stat().st_mtime_ns + 2_000_000_000
        for ns, status in [(clock-1, 'deferred'), (clock, 'undated')]:
            found = scan(cfg, clock=lambda: ns, wait=self.wait, runner=self.runner)
            self.assertEqual(found[0].analysis.status, status)
        self.wait.assert_called_once()

    def test_empty_and_changed(self):
        (self.folder/'empty').touch()
        path = self.folder/'growing'
        path.touch()
        self.wait.side_effect = lambda _: path.write_bytes(b'new')
        found = self.analyze()
        self.assertEqual([f.analysis.status for f in found], ['rejected','deferred'])
        self.runner.assert_not_called()

    def test_replacement_during_extraction(self):
        path = self.folder/'source'
        path.write_bytes(b'original')
        def swap(fds):
            path.rename(self.root/'old')
            path.write_bytes(b'replacement')
            self.assertEqual(Path(f'/proc/self/fd/{fds[0]}').read_bytes(), b'original')
            return photos(fds)
        self.runner.side_effect = swap
        self.assertEqual(self.analyze()[0].analysis.status, 'deferred')
        self.assertEqual(path.read_bytes(), b'replacement')

    def test_ancestor_swap(self):
        (self.folder/'source').write_bytes(b'original')
        def swap(_):
            self.folder.rename(self.root/'old')
            self.folder.symlink_to(self.root/'old')
        self.wait.side_effect = swap
        self.assertEqual(self.analyze()[0].analysis.status, 'error')
        self.runner.assert_not_called()

    def test_identity(self):
        self.cfg = replace(self.cfg, storage_identity={'incoming':'token'})
        self.assertEqual(self.analyze()[0].analysis.status, 'error')
        (self.folder / '.upload').touch()
        (self.cfg.incoming/'.re_collect.identity').write_text('wrong')
        self.assertEqual(self.analyze()[0].analysis.status, 'error')
        (self.cfg.incoming/'.re_collect.identity').write_text('token\n')
        self.assertFalse(self.analyze())

    def test_bad_batch(self):
        (self.folder/'a').write_bytes(b'fixture')
        for failure in (TimeoutError(), FileNotFoundError('exiftool'), b'{', b'{}', b'[]'):
            self.runner.side_effect = [failure]
            self.assertEqual(self.analyze()[0].analysis.status, 'error')

    def test_mixed_results(self):
        for name in 'abcdefg':
            (self.folder/name).write_bytes(b'fixture')
        def mixed(fds):
            a,b,c,d,e,f,g = fds
            return json.dumps([row(g), row(f, "UNKNOWN"), row(e), row(e),
                               row(d, **{'ExifTool:Error':'File read error'}),
                               row(c, **{'ExifTool:Error':'Corrupted file'}),
                               row(b, "PDF"), row(a, **{'ExifTool:Warning':'Minor issue'})])
        self.runner.side_effect = mixed
        found = self.analyze()
        self.assertEqual([f.analysis.status for f in found],
                         ['undated','rejected','rejected','error','error','error','undated'])
        self.assertTrue(found[0].analysis.warnings)

    def test_non_utf8(self):
        name = os.fsdecode(b'-\xff\n.jpg')
        (self.folder/name).write_bytes(b'fixture')
        report = self.analyze()[0].report()
        self.assertEqual(os.fsencode(json.loads(json.dumps(report))['path']), b'u/a/-\xff\n.jpg')

    def test_aliases_and_case(self):
        self.cfg = replace(self.cfg, photo_extensions=('jpeg','jpg'))
        for name in ('IMG_20200601_123456.JPG','no-date.JPG','noextension','wrong.txt'):
            (self.folder/name).write_bytes(b'fixture')
        found = self.analyze()
        self.assertEqual([f.analysis.extension for f in found], ['jpg','JPG','jpeg','jpeg'])
        self.assertEqual([f.analysis.corrected for f in found], [False,False,True,True])

    def test_format_table(self):
        for kind, expected in [('JPEG','jpg'), ('TIFF','tif'), ('HEIF','heic'),
                               ('M2T','mts'), ('M2TS','mts'), ('WEBM','webm'),
                               ('MKV','mkv'), ('3GP','3gp'), ('CR3','cr3'),
                               ('AVIF','avif'), ('DNG','dng'), ('M4V','m4v')]:
            with self.subTest(kind=kind):
                (self.folder/'file.bin').write_bytes(b'fixture')
                self.runner.side_effect = lambda fds: json.dumps([row(fds[0], kind)])
                self.assertEqual(self.analyze()[0].analysis.extension, expected)

    def test_missing_dependency(self):
        (self.folder/'file').write_bytes(b'fixture')
        with patch.dict(os.environ, {'PATH':''}):
            found = scan(self.cfg, wait=self.wait)
        self.assertEqual(found[0].analysis.status, 'error')
        self.assertIn('exiftool', found[0].analysis.reason)

    def test_cli_idle(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['scan', '--config', str(self.cfg_file), '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())['files'], [])
        self.assertFalse(err.getvalue())
        self.assertFalse(self.cfg.database.parent.exists())

    def test_timeout_and_output_limit(self):
        for script, limit, error in [(f'import time; time.sleep({scaled(3)})', 1024, TimeoutError),
                              ('print("x"*2048)', 512, ValueError)]:
            with patch('re_collect.metadata.ARGS', (sys.executable,'-c',script)), \
                 patch('re_collect.metadata.OUTPUT_LIMIT', limit):
                with self.assertRaises(error):
                    run_exiftool([], timeout=scaled(0.5))

    def test_partial_nonzero(self):
        script = 'import sys; print(\'[{"SourceFile":"/proc/self/fd/1","File:FileType":"JPEG"}]\'); sys.exit(1)'
        with patch('re_collect.metadata.ARGS', (sys.executable,'-c',script)):
            rows = extract([1, 2])
        self.assertEqual(rows[1]['File:FileType'], 'JPEG')
        self.assertEqual(rows[2].status, 'error')


@unittest.skipUnless(shutil.which('exiftool'), "ExifTool unavailable")
class RealMediaTests(Incoming):
    def inspect(self):
        def snapshot():
            return {p.name: (sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns,
                             p.stat().st_ctime_ns) for p in self.folder.iterdir()}
        before = snapshot()
        runner = Mock(wraps=run_exiftool)
        found = scan(self.cfg, wait=self.wait, runner=runner)
        runner.assert_called_once()
        self.assertEqual(before, snapshot())
        self.assertFalse(self.cfg.database.parent.exists())
        self.assertFalse(self.cfg.archive.exists())
        return {f.path.name: f.report() for f in found}

    @unittest.skipUnless(shutil.which('convert'), "ImageMagick unavailable")
    def test_real_images(self):
        def generate(fmt):
            return subprocess.check_output(['convert','-size','8x8','xc:green',fmt+':-'],timeout=scaled(10))
        # Construct a JPEG fixture with a new EXIF APP1 segment and one ExifIFD.
        jpeg = generate('jpeg')
        tiff = (b'II*\0' + struct.pack('<I',8) +
                struct.pack('<HHHIII',1,0x8769,4,1,26,0) +
                struct.pack('<HHHIII',1,0x9003,2,20,44,0) + b'2020:05:02 11:22:33\0')
        app1 = b'Exif\0\0' + tiff
        (self.folder/'wrong.mp4').write_bytes(
            jpeg[:2]+b'\xff\xe1'+struct.pack('>H', len(app1)+2)+app1+jpeg[2:])
        (self.folder/'missing').write_bytes(generate('png'))
        (self.folder/'unsupported.xyz').write_bytes(generate('gif'))
        files = self.inspect()
        self.assertEqual(files['wrong.mp4']['extension'],'jpg')
        self.assertEqual(files['wrong.mp4']['capture'],'2020-05-02T11:22:33+03:00')
        self.assertEqual(files['wrong.mp4']['source'],'ExifIFD:DateTimeOriginal')
        self.assertEqual(files['missing']['extension'],'png')
        self.assertEqual(files['missing']['status'],'undated')
        self.assertEqual(files['unsupported.xyz']['extension'],'gif')

    @unittest.skipUnless(shutil.which('ffmpeg'), "FFmpeg unavailable")
    def test_real_video(self):
        for fmt in ('mov','mp4'):
            extra = (['-movflags','use_metadata_tags','-metadata',
                      'com.apple.quicktime.creationdate=2020-05-02T15:00:00+05:00']
                     if fmt == 'mov' else [])
            subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i',
                            'color=size=32x32','-t','0.2','-metadata',
                            'creation_time=2020-05-02T02:03:04Z','-c:v','mpeg4',
                            *extra, self.folder/('sample.'+fmt)],check=True,timeout=scaled(10))
        subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i',
                        'color=size=32x32','-t','0.2','-c:v','mpeg2video','-f','mpegts',
                        self.folder/'transport.bin'],check=True,timeout=scaled(10))
        files = self.inspect()
        self.assertEqual(files['transport.bin']['extension'], 'mts')
        self.assertEqual(files['sample.mov']['source'],'Keys:CreationDate')
        self.assertEqual(files['sample.mov']['capture'],'2020-05-02T13:00:00+03:00')
        self.assertEqual(files['sample.mp4']['source'],'QuickTime:CreateDate')
        self.assertEqual(files['sample.mp4']['capture'],'2020-05-02T05:03:04+03:00')
