"""Release acceptance checks independent of the builder's archive writers."""

import base64
import csv
from email.parser import BytesParser
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from re_collect import __version__
from tests.timing import scaled
from tools import build_release as builder

ROOT = Path(__file__).absolute().parents[1]
PREFIX = f"re_collect-{__version__}"
SOURCE = PREFIX + ".tar.gz"
WHEEL = PREFIX + "-py3-none-any.whl"
INFO = PREFIX + ".dist-info/"
SCRIPT = ROOT / "tools/build_release.py"


def run(*command, cwd, umask=0o022, ref=""):
    result = subprocess.run(command, cwd=cwd, umask=umask, timeout=scaled(60),
                            capture_output=True, text=True,
                            env=dict(os.environ, GITHUB_REF=ref, PYTHONPATH="", PIP_NO_INDEX="1",
                                     PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1"))
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


class InputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.root = self.parent / "checkout"
        self.out = self.parent / "release"
        for name, content in builder.snapshot(ROOT).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def test_version_and_tag(self):
        data = builder.snapshot(self.root)
        self.assertEqual(builder.source_version(data), __version__)
        with self.assertRaisesRegex(ValueError, "tag"):
            builder.build(self.root, self.out, "v99.99.99")
        for value in ('"../1"', '"01.2.3"', 'str(1)', '"1.2.3"\n__version__ = "4.5.6"'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                builder.source_version({**data, "re_collect/__init__.py":
                                        f"__version__ = {value}".encode()})
        data["pyproject.toml"] = data["pyproject.toml"].replace(b're_collect.__version__', b'x')
        with self.assertRaises(ValueError):
            builder.source_version(data)

    def test_cli_mismatch_stops_before_publication(self):
        (self.root / "re_collect/__main__.py").write_text("print('wrong version')\n")
        with self.assertRaisesRegex(ValueError, "CLI"):
            builder.build(self.root, self.out)
        self.assertEqual(list(self.parent.iterdir()), [self.root])

    def test_invalid_inputs(self):
        target = self.root / "re_collect/cli.py"
        target.unlink()
        for kind in ("missing", "link", "fifo", "hardlink", "directory"):
            with self.subTest(kind=kind):
                if kind == "link":
                    target.symlink_to(self.root / "LICENSE")
                elif kind == "fifo":
                    os.mkfifo(target)
                elif kind == "hardlink":
                    target.hardlink_to(self.root / "LICENSE")
                elif kind == "directory":
                    target.mkdir()
                with self.assertRaises((OSError, ValueError)):
                    builder.build(self.root, self.out)
                self.assertFalse(self.out.exists())
                if target.is_dir():
                    target.rmdir()
                else:
                    target.unlink(missing_ok=True)
        target.write_bytes((ROOT / "re_collect/cli.py").read_bytes())
        for name in ("unexpected", "tests/test_extra.py", "docs/secret", "re_collect/extra.py",
                     "hooks/post_run/private.toml", "hooks/secret"):
            path = self.root / name
            path.touch()
            with self.assertRaisesRegex(ValueError, "unexpected"):
                builder.snapshot(self.root)
            path.unlink()

    def test_nested_hook_directory_rejects_links(self):
        folder = self.root / "hooks/post_run"
        folder.rename(self.parent / "post_run")
        folder.symlink_to(self.parent / "post_run")
        with self.assertRaises((OSError, ValueError)):
            builder.snapshot(self.root)

    def test_unsafe_ancestors_and_destinations(self):
        for out in (self.parent / "x/../release", self.parent / "absent/child"):
            with self.assertRaises((ValueError, OSError)):
                builder.build(self.root, out)
        self.out.symlink_to(self.root)
        with self.assertRaises(ValueError):
            builder.build(self.root, self.out / "release")
        self.out.unlink()
        folder = self.root / "tools"
        folder.rename(self.parent / "tools")
        folder.symlink_to(self.parent / "tools")
        with self.assertRaisesRegex(ValueError, "unsafe entry"):
            builder.build(self.root, self.out)

    def test_no_overwrite(self):
        self.out.symlink_to("missing")
        with self.assertRaises(FileExistsError):
            builder.build(self.root, self.out)
        self.assertTrue(self.out.is_symlink())
        self.out.unlink()
        self.out.mkdir()
        with self.assertRaises(FileExistsError):
            builder.build(self.root, self.out)
        sentinel = self.out / SOURCE
        sentinel.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            builder.build(self.root, self.out)
        self.assertEqual(sentinel.read_bytes(), b"keep")

    def test_failure_cleanup(self):
        def fail(stage, *args):
            (stage / SOURCE).write_bytes(b"partial")
            self.assertFalse(self.out.exists())
            raise OSError("injected")

        with patch.object(builder, "write_archives", fail), self.assertRaisesRegex(OSError, "injected"):
            builder.build(self.root, self.out)
        self.assertEqual(list(self.parent.iterdir()), [self.root])

    def test_empty_directory_created_during_build(self):
        def competing_writer(stage, *args):
            (stage / SOURCE).touch()
            self.out.mkdir()

        with patch.object(builder, "write_archives", competing_writer), self.assertRaises(FileExistsError):
            builder.build(self.root, self.out)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(set(self.parent.iterdir()), {self.root, self.out})


def verify(test, out):
    test.assertEqual({p.name for p in out.iterdir()}, {SOURCE, WHEEL, "SHA256SUMS"})
    sums = "".join(hashlib.sha256((out / name).read_bytes()).hexdigest() + "  " + name + "\n"
                   for name in (WHEEL, SOURCE))
    test.assertEqual((out / "SHA256SUMS").read_bytes(), sums.encode())
    expected = set("""LICENSE README.md CHANGELOG.md DEPLOYMENT.md RELEASE_NOTES.md
                      pyproject.toml MANIFEST.in config.example.toml install.sh uninstall.sh
                      docs/USER_GUIDE.md""".split())
    for directory in ("re_collect", "tools", "systemd", "tests"):
        expected.update(str(p.relative_to(ROOT)) for p in (ROOT / directory).iterdir() if p.is_file())
    expected.update({"hooks/README.md", "hooks/post_import/piwigo.sh",
                     "hooks/post_import/thumbsup.sh", "hooks/post_run/preview.py",
                     "hooks/post_run/ntfy.py", "hooks/post_run/ntfy.example.toml"})
    raw = (out / SOURCE).read_bytes()
    test.assertEqual(raw[:10], b"\x1f\x8b\x08\x00" + (946684800).to_bytes(4, "little") + b"\x02\xff")
    tar = gzip.decompress(raw)
    with tarfile.open(out / SOURCE) as archive:
        test.assertEqual(archive.getnames(), sorted(PREFIX + "/" + n for n in expected | {"PKG-INFO"}))
        for item in archive:
            name = item.name.split("/", 1)[1]
            test.assertTrue(item.isreg())
            test.assertEqual(tar[item.offset + 257:item.offset + 265], b"ustar\x0000")
            test.assertEqual((item.uid, item.gid, item.uname, item.gname, item.mtime),
                             (0, 0, "", "", 946684800))
            executable = name in ("install.sh", "uninstall.sh", "hooks/post_import/piwigo.sh",
                                  "hooks/post_import/thumbsup.sh", "hooks/post_run/preview.py",
                                  "hooks/post_run/ntfy.py")
            test.assertEqual(item.mode, 0o755 if executable else 0o644)
            content = archive.extractfile(item).read()
            if name == "PKG-INFO":
                metadata = content
            else:
                test.assertEqual(content, (ROOT / name).read_bytes(), name)
    package = {name for name in expected if name.startswith("re_collect/")}
    entries = package | {INFO + name for name in (
        "LICENSE", "WHEEL", "METADATA", "entry_points.txt", "top_level.txt", "RECORD")}
    with zipfile.ZipFile(out / WHEEL) as archive:
        test.assertEqual(archive.namelist(), sorted(entries))
        for item in archive.infolist():
            test.assertEqual(item.date_time, (2000, 1, 1, 0, 0, 0))
            test.assertEqual(item.external_attr >> 16, 0o100644)
            test.assertEqual(item.compress_type, zipfile.ZIP_DEFLATED)
        for name in package:
            test.assertEqual(archive.read(name), (ROOT / name).read_bytes())
        test.assertEqual(archive.read(INFO + "LICENSE"), (ROOT / "LICENSE").read_bytes())
        test.assertEqual(archive.read(INFO + "METADATA"), metadata)
        headers = BytesParser().parsebytes(metadata)
        test.assertEqual((headers["Name"], headers["Version"]), ("re-collect", __version__))
        test.assertIn(b"Tag: py3-none-any", archive.read(INFO + "WHEEL"))
        test.assertEqual(archive.read(INFO + "entry_points.txt").strip(),
                         b"[console_scripts]\nre.collect = re_collect.cli:main")
        rows = list(csv.reader(archive.read(INFO + "RECORD").decode().splitlines()))
        test.assertEqual(sorted(row[0] for row in rows), sorted(entries))
        for name, digest, size in rows:
            if name == INFO + "RECORD":
                test.assertEqual((digest, size), ("", ""))
            else:
                content = archive.read(name)
                encoded = base64.urlsafe_b64encode(hashlib.sha256(content).digest())
                test.assertEqual(digest, "sha256=" + encoded.decode().rstrip("="))
                test.assertEqual(int(size), len(content))


class CanonicalBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            builder.check_environment()
        except (ValueError, OSError, builder.PackageNotFoundError) as exc:
            raise unittest.SkipTest(f"canonical builder unavailable: {exc}") from exc
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.work = Path(temp.name)
        cls.first = cls.work / "first"
        # Preserve the actual tag for the checkout, never for synthetic versions.
        run(sys.executable, SCRIPT, cls.first, cwd=cls.work, ref=os.getenv("GITHUB_REF", ""))

    def test_contents(self):
        verify(self, self.first)
        print((self.first / "SHA256SUMS").read_text(), end="")

    def test_version_change_propagates(self):
        tree = self.work / "edited"
        for name, content in builder.snapshot(ROOT).items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (tree / "re_collect/__init__.py").write_text('__version__ = "7.8.9"\n')
        out = self.work / "edited-build"
        run(sys.executable, tree / "tools/build_release.py", out, "--tag", "v7.8.9", cwd=self.work)
        with zipfile.ZipFile(out / "re_collect-7.8.9-py3-none-any.whl") as wheel:
            metadata = wheel.read("re_collect-7.8.9.dist-info/METADATA")
            self.assertEqual(BytesParser().parsebytes(metadata)["Version"], "7.8.9")
        with tarfile.open(out / "re_collect-7.8.9.tar.gz") as source:
            self.assertEqual(source.extractfile("re_collect-7.8.9/PKG-INFO").read(), metadata)

    def extract_source(self, parent):
        verify(self, self.first)
        with tarfile.open(self.first / SOURCE) as archive:
            # Membership and regular-file types were checked before extraction.
            for member in archive:
                path = parent / member.name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(archive.extractfile(member).read())
                path.chmod(member.mode)
        return parent / PREFIX

    def test_rebuild_from_sdist(self):
        tree = self.extract_source(self.work / "rebuild")
        for path in tree.rglob("*"):
            os.utime(path, (1700000000, 1700000000))
        second = self.work / "second"
        run(sys.executable, tree / "tools/build_release.py", second, cwd=self.work, umask=0o077)
        verify(self, second)
        for path in self.first.iterdir():
            self.assertEqual(path.read_bytes(), (second / path.name).read_bytes())

    @unittest.skipUnless(shutil.which("exiftool"), "staged install requires ExifTool")
    def test_install_script_from_sdist(self):
        tree = self.extract_source(self.work / "installer")
        stage = self.work / "stage"
        run(tree / "install.sh", "--user", "--destdir", stage, cwd=self.work)
        cli = stage / Path.home().relative_to("/") / ".local/bin/re.collect"
        self.assertEqual(run(cli, "--version", cwd=self.work).strip(), "re.collect " + __version__)
        self.assertIn("hooks", run(cli, "--help", cwd=self.work))

    def test_concurrent_builders(self):
        out = self.work / "race"
        args = [sys.executable, SCRIPT, out]
        with subprocess.Popen(args, cwd=self.work, stderr=subprocess.PIPE) as first, \
                subprocess.Popen(args, cwd=self.work, stderr=subprocess.PIPE) as second:
            errors = [p.communicate(timeout=scaled(60))[1] for p in (first, second)]
            self.assertEqual(sorted([first.returncode, second.returncode]), [0, 2], errors)
        self.assertFalse(list(self.work.glob(".race-*")))
        verify(self, out)

    def test_offline_installs(self):
        verify(self, self.first)
        for name in (SOURCE, WHEEL):
            with self.subTest(name=name):
                env = self.work / ("source-env" if name == SOURCE else "wheel-env")
                run(sys.executable, "-m", "venv", env, cwd=self.work)
                python = env / "bin/python"
                pip = (python, "-m", "pip", "--no-cache-dir")
                if name == SOURCE:
                    wheels = Path(os.getenv("RE_COLLECT_TEST_WHEEL_DIR", "/usr/share/python-wheels"))
                    wheel = wheels / "wheel-0.38.4-py3-none-any.whl"
                    if not wheel.is_file():
                        self.skipTest("sdist installation requires Debian python3-wheel-whl")
                    run(*pip, "install", "--no-index", "--no-deps", wheel, cwd=self.work)
                    run(python, "-I", "-c", "from importlib.metadata import version; "
                        "assert [version(k) for k in ('pip', 'setuptools', 'wheel')] == "
                        "['23.0.1', '66.1.1', '0.38.4']", cwd=self.work)
                run(*pip, "install", "--no-index", "--no-build-isolation", "--no-deps",
                    self.first / name, cwd=self.work)
                run(*pip, "check", cwd=self.work)
                run(python, "-I", "-c", "import re_collect,sys; from pathlib import Path; "
                    "from importlib.metadata import version; "
                    "assert Path(re_collect.__file__).is_relative_to(sys.prefix); "
                    "assert version('re-collect') == re_collect.__version__", cwd=self.work)
                self.assertEqual(run(env / "bin/re.collect", "--version", cwd=self.work).strip(),
                                 "re.collect " + __version__)
                self.assertIn("hooks", run(python, "-I", "-m", "re_collect", "--help", cwd=self.work))
