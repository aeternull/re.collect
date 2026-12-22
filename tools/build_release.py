"""Build the three offline release artifacts on Debian 12 amd64."""

import argparse
import ast
import ctypes
from email.parser import BytesParser
import gzip
import hashlib
from importlib.metadata import PackageNotFoundError, version
import io
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
import zlib

ROOT = Path(__file__).absolute().parents[1]
EPOCH = 946684800
AT_FDCWD = -100
RENAME_NOREPLACE = 1
EXECUTABLES = {"install.sh", "uninstall.sh", "hooks/post_import/piwigo.sh",
               "hooks/post_import/thumbsup.sh", "hooks/post_run/preview.py", "hooks/post_run/ntfy.py"}
FILES = {
    "": """LICENSE pyproject.toml MANIFEST.in README.md CHANGELOG.md DEPLOYMENT.md
           RELEASE_NOTES.md config.example.toml install.sh uninstall.sh""",
    "docs": "USER_GUIDE.md",
    "hooks": "README.md",
    "hooks/post_import": "piwigo.sh thumbsup.sh",
    "hooks/post_run": "ntfy.py ntfy.example.toml preview.py",
    "re_collect": """__init__.py __main__.py archive.py cli.py config.py database.py dates.py
                     filesystem.py hooks.py importer.py locking.py logging_setup.py metadata.py
                     naming.py recovery.py reporting.py scanner.py storage.py""",
    "systemd": """job.service.in re-collect-failure@.service.in re-collect-reindex.timer
                  re-collect.timer reindex.sh""",
    "tools": "build_release.py compatibility_probe.py deploy.py",
    "tests": """__init__.py ci.py timing.py test_archive.py test_bootstrap.py test_build_release.py
                test_cli.py test_config.py test_dates.py test_deployment.py test_final_audit.py
                test_hardening.py test_hook_examples.py test_hooks.py test_importer.py test_read_optimization.py
                test_release.py test_reporting.py test_scanner.py test_storage.py test_timing.py""",
}
# Repository infrastructure, local context and regenerated sdist metadata.
EXCLUDED = set(""".git .github .gitignore .local-archives .agents .aws .codex .venv
                  AGENTS.md PROJECT_STATUS.md SPEC.md dist build re_collect.egg-info
                  PKG-INFO""".split())


def check_environment():
    os_info = platform.freedesktop_os_release()
    if (os_info["ID"], os_info["VERSION_ID"], platform.machine(), sys.implementation.name,
        sys.version_info[:3], zlib.ZLIB_RUNTIME_VERSION, version("setuptools"), version("wheel")) != (
            "debian", "12", "x86_64", "cpython", (3, 11, 2), "1.2.13", "66.1.1", "0.38.4"):
        raise ValueError("require Debian 12 amd64, CPython 3.11.2, zlib 1.2.13, "
                         "setuptools 66.1.1 and wheel 0.38.4")


def open_folder(root, folder):
    """Open each allowlisted directory component without following links."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in Path(folder).parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def snapshot(root):
    """Read each allowed regular file once. Never open devices or follow links."""
    data = {}
    for folder, names in FILES.items():
        path = root / folder
        fd = open_folder(root, folder)
        try:
            allowed = set(names.split())
            ignored = {"__pycache__"}
            if not folder:
                ignored |= EXCLUDED
            children = {Path(name).name for name in FILES
                        if name and Path(name).parent == Path(folder)}
            entries = set(os.listdir(fd))
            extra = entries - allowed - ignored - children
            if extra:
                raise ValueError(f"unexpected input in {path}: {min(extra)!r}")
            for name in entries & children:
                if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    raise ValueError(f"unsafe entry: {path / name}")
            for name in entries & ignored:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise ValueError(f"unsafe entry: {path / name}")
            for name in sorted(allowed):
                key = str(Path(folder) / name)
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f"unsafe input: {key}")
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                       dir_fd=fd), "rb") as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        raise ValueError(f"replaced input: {key}")
                    data[key] = stream.read()
                    if info.st_ctime_ns != os.fstat(stream.fileno()).st_ctime_ns:
                        raise ValueError(f"changed input: {key}")
        finally:
            os.close(fd)
    return data


def source_version(data):
    tree = ast.parse(data["re_collect/__init__.py"])
    values = [node.value for node in tree.body if isinstance(node, ast.Assign)
              for target in node.targets if isinstance(target, ast.Name) and target.id == "__version__"]
    value = ast.literal_eval(values[0]) if len(values) == 1 else None
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", value):
        raise ValueError("expected one literal __version__ in X.Y.Z form")
    config = tomllib.loads(data["pyproject.toml"].decode())
    project = config["project"]
    if (project["name"] != "re-collect" or "version" in project or project["dynamic"] != ["version"]
            or config["tool"]["setuptools"]["dynamic"]["version"] != {"attr": "re_collect.__version__"}):
        raise ValueError("inconsistent distribution name or version source")
    return value


def wheel_contents(data, release):
    # The backend sees only the snapshot, never the checkout or user site.
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for name, content in data.items():
            dest = work / name
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(content)
        env = {"PATH": os.defpath, "HOME": tmp, "LC_ALL": "C.UTF-8",
               "SOURCE_DATE_EPOCH": str(EPOCH), "TZ": "UTC"}
        cli = subprocess.check_output([sys.executable, "-B", "-m", "re_collect", "--version"],
                                      cwd=work, env=env, text=True)
        if cli.strip() != f"re.collect {release}":
            raise ValueError("CLI disagrees with source version")
        subprocess.run([sys.executable, "-I", "-B", "-c",
                        "from setuptools import build_meta; build_meta.build_wheel('raw')"],
                       cwd=work, check=True, stdout=subprocess.DEVNULL, env=env)
        prefix = f"re_collect-{release}"
        info = prefix + ".dist-info/"
        files = {k: v for k, v in data.items() if k.startswith("re_collect/")}
        files[info + "LICENSE"] = data["LICENSE"]
        expected = files.keys() | {info + k for k in ("METADATA", "WHEEL", "entry_points.txt",
                                                      "top_level.txt", "RECORD")}
        with zipfile.ZipFile(work / "raw" / (prefix + "-py3-none-any.whl")) as raw:
            if sorted(raw.namelist()) != sorted(expected):
                raise ValueError("unexpected backend wheel contents")
            for item in raw.infolist():
                # wheel 0.38.4 omits the file type only for its generated RECORD.
                if not stat.S_ISREG(item.external_attr >> 16) and not (
                        item.filename == info + "RECORD" and item.external_attr >> 16 == 0o664):
                    raise ValueError(f"unsafe wheel member: {item.filename}")
                content = raw.read(item)
                if files.get(item.filename, content) != content:
                    raise ValueError(f"modified wheel member: {item.filename}")
                files[item.filename] = content
    metadata = files[info + "METADATA"]
    headers = BytesParser().parsebytes(metadata)
    if headers["Name"] != "re-collect" or headers["Version"] != release:
        raise ValueError("wheel metadata disagrees with source")
    return files, metadata


def write_archives(out, data, release):
    files, metadata = wheel_contents(data, release)
    prefix = f"re_collect-{release}"
    wheel = out / (prefix + "-py3-none-any.whl")
    source = out / (prefix + ".tar.gz")
    # Keep backend RECORD intact since neither names nor file bytes change.
    with zipfile.ZipFile(wheel, "x") as archive:
        for name, content in sorted(files.items()):
            item = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            item.external_attr = 0o100644 << 16
            archive.writestr(item, content, zipfile.ZIP_DEFLATED, compresslevel=9)
    with source.open("xb") as stream, gzip.GzipFile(
            filename="", fileobj=stream, mode="wb", compresslevel=9, mtime=EPOCH) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, content in sorted({**data, "PKG-INFO": metadata}.items()):
            item = tarfile.TarInfo(prefix + "/" + name)
            item.mtime = EPOCH
            item.mode = 0o755 if name in EXECUTABLES else 0o644
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
    (out / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in (wheel, source)), encoding="ascii")


def publish(stage, out):
    # POSIX rename can replace an empty directory. Fail closed without renameat2.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(AT_FDCWD, os.fsencode(stage), AT_FDCWD, os.fsencode(out), RENAME_NOREPLACE):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), out)


def build(root, out, tag=None):
    if ".." in out.parts or out == Path("."):
        raise ValueError("unsafe output path")
    out = out.absolute()
    for parent in (*reversed(out.parents), *reversed(root.parents), root):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise ValueError(f"unsafe directory: {parent}")
    if os.path.lexists(out):
        raise FileExistsError(f"output already exists: {out}")
    data = snapshot(root)
    release = source_version(data)
    if tag is not None and tag != "v" + release:
        raise ValueError("release tag disagrees with source version")
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=f".{out.name}-") as tmp:
        stage = Path(tmp)
        write_archives(stage, data, release)
        publish(stage, out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="absent directory under an existing trusted parent")
    parser.add_argument("--tag", help="expected release tag vX.Y.Z")
    args = parser.parse_args()
    try:
        check_environment()
        ref = os.environ.get("GITHUB_REF", "")
        tag = ref.removeprefix("refs/tags/") if ref.startswith("refs/tags/") else None
        if tag is not None and args.tag is not None and args.tag != tag:
            raise ValueError("conflicting release tags")
        build(ROOT, args.output, args.tag if args.tag is not None else tag)
    except (OSError, ValueError, KeyError, PackageNotFoundError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
