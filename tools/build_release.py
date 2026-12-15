"""Build canonical release archives with the Debian 12 packaging toolchain."""

import argparse
import gzip
import hashlib
from importlib.metadata import version
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

from wheel.wheelfile import WheelFile

ROOT = Path(__file__).resolve().parents[1]
# Fixed ZIP-compatible epoch. The release date belongs in the changelog.
EPOCH = 946684800
INPUTS = ("LICENSE", "pyproject.toml", "MANIFEST.in", "README.md", "CHANGELOG.md", "DEPLOYMENT.md",
          "RELEASE_NOTES.md", "docs/USER_GUIDE.md", "config.example.toml", "install.sh", "uninstall.sh",
          "re_collect/*.py", "tools/build_release.py", "tools/deploy.py",
          "tools/compatibility_probe.py", "tools/notify_example.py", "systemd/*.in",
          "systemd/*.timer", "systemd/*.sh", "tests/__init__.py", "tests/timing.py",
          "tests/test_*.py")


def build(work, out):
    for pattern in INPUTS:
        for src in ROOT.glob(pattern):
            dest = work / src.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            dest.chmod(0o755 if src.stat().st_mode & 0o111 else 0o644)
    project = tomllib.loads((work / "pyproject.toml").read_text())["project"]
    prefix = re.sub(r"[-_.]+", "_", project["name"]).lower() + "-" + project["version"]
    # Let setuptools resolve the manifest, entry points and metadata. Only the
    # intermediate backend output depends on the backend's spelling of dots.
    subprocess.run([sys.executable, "-B", "-c",
                    "from setuptools import build_meta as b; "
                    "b.build_sdist('raw'); b.build_wheel('raw')"], cwd=work, check=True)
    source, = (work / "raw").glob("*.tar.gz")
    binary, = (work / "raw").glob("*.whl")
    sdist = out / (prefix + ".tar.gz")
    wheel = out / (prefix + "-py3-none-any.whl")
    with tarfile.open(source) as src, sdist.open("wb") as stream, \
            gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=EPOCH) as gz, \
            tarfile.open(fileobj=gz, mode="w") as dst:
        for item in sorted(src, key=lambda entry: entry.name):
            if not item.isfile():
                continue
            data = src.extractfile(item)
            item.name = prefix + "/" + item.name.split("/", 1)[1]
            item.uid = item.gid = 0
            item.uname = item.gname = ""
            item.mtime = EPOCH
            item.mode = 0o755 if item.mode & 0o111 else 0o644
            item.pax_headers = {}
            dst.addfile(item, data)
    # WheelFile generates RECORD over the final member names and bytes.
    with zipfile.ZipFile(binary) as src, WheelFile(str(wheel), "w") as dst:
        for name in sorted(src.namelist()):
            if name.endswith(".dist-info/RECORD"):
                continue
            folder, _, member = name.partition("/")
            target = prefix + ".dist-info/" + member if folder.endswith(".dist-info") else name
            info = zipfile.ZipInfo(target, (2000, 1, 1, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(info, src.read(name))
    (out / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in (wheel, sdist)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new or empty output directory")
    out = parser.parse_args().output.resolve()
    if (sys.version_info[:2], version("setuptools"), version("wheel")) != (
            (3, 11), "66.1.1", "0.38.4"):
        parser.error("use Debian 12 Python 3.11, setuptools 66.1.1 and wheel 0.38.4")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        parser.error("output directory must be empty")
    os.environ.update(SOURCE_DATE_EPOCH=str(EPOCH), PYTHONHASHSEED="0", TZ="UTC")
    with tempfile.TemporaryDirectory() as tmp:
        build(Path(tmp), out)


if __name__ == "__main__":
    main()
