"""Installer for trusted offline installation prefixes. No service manager calls."""

import argparse
from contextlib import ExitStack
import ctypes
import fcntl
import grp
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib
import zipfile

SOURCE = Path(__file__).resolve().parents[1]
UNITS = SOURCE / "systemd"
CLI = "re.collect"
NAME = "re-collect"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def prerequisites():
    require(sys.platform == "linux" and sys.version_info >= (3, 11), "Require Linux and Python 3.11+")
    require(hasattr(ctypes.CDLL(None), "renameat2") and hasattr(os, "O_TMPFILE")
            and hasattr(os, "O_PATH") and hasattr(fcntl, "flock") and sqlite3.sqlite_version_info >= (3, 33),
            "Require renameat2, O_TMPFILE, O_PATH, flock and SQLite 3.33+")
    with open("/proc/self/mountinfo", "rb") as stream:
        fd = stream.fileno()
        require(stream.read(1) and Path(f"/proc/self/fd/{fd}").exists()
                and "mnt_id:" in Path(f"/proc/self/fdinfo/{fd}").read_text(),
                "Require procfs descriptors and mount IDs")
    tool = shutil.which("exiftool")
    require(tool, "ExifTool missing from PATH")
    version = subprocess.run([tool, "-config", "", "-ver"], timeout=15, capture_output=True, check=True)
    require(re.fullmatch(rb"[0-9]+(?:\.[0-9]+)+", version.stdout.strip()), "Invalid ExifTool version")


def cli():
    buf = io.BytesIO()
    buf.write(b"#!/usr/bin/python3 -I\n")
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(zipfile.ZipInfo("__main__.py"),
                         "from re_collect.cli import main\nraise SystemExit(main())\n")
        for path in sorted((SOURCE / "re_collect").glob("*.py")):
            archive.writestr(zipfile.ZipInfo("re_collect/" + path.name), path.read_bytes())
    return buf.getvalue()


def absolute(path):
    path = Path(path)
    require(path.is_absolute() and path.anchor == "/" and ".." not in path.parts,
            f"Unsafe path {path}")
    return path


def xdg(key, fallback):
    path = Path(os.environ.get(key, ""))
    return absolute(path if path.is_absolute() else Path.home() / fallback)


def check_dirs(path):
    for folder in (*reversed(path.parents), path):
        try:
            require(stat.S_ISDIR(folder.lstat().st_mode), f"Unsafe directory {folder}")
        except FileNotFoundError:
            break


def existing(path):
    check_dirs(path.parent)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe file {path}")
    return path.read_bytes()


def write(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), mode)
            os.fsync(tmp.fileno())
            os.replace(name, path)
            fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            name.unlink(missing_ok=True)


def quote(value):
    # Quote literal unit values and disable systemd specifier expansion.
    text = str(value)
    require(text.isprintable() and "$" not in text, "Unsupported service path")
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def services(paths, identity, handler):
    result = {}
    for job, base in (("run", NAME), ("reindex", NAME + "-reindex")):
        command = f'{quote(paths["cli"])} --config {quote(paths["config"])} run'
        if job == "reindex":
            command = (f'/bin/sh {quote(paths["retry"])} {quote(paths["cli"])} '
                       f'{quote(paths["config"])}')
        text = (UNITS / "job.service.in").read_text()
        text = text.replace("@JOB@", job).replace("@FAILURE@",
            "OnFailure=re-collect-failure@%n.service" if handler else "")
        result[base + ".service"] = text.replace("@IDENTITY@", identity).replace("@EXEC@", command).encode()
        result[base + ".timer"] = (UNITS / (base + ".timer")).read_bytes()
    result["retry"] = (UNITS / "reindex.sh").read_bytes()
    if handler:
        text = (UNITS / "re-collect-failure@.service.in").read_text()
        result["re-collect-failure@.service"] = text.replace("@IDENTITY@", identity).replace(
            "@HANDLER@", quote(absolute(handler))).encode()
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


def guard_writer(stack, staged, config, state):
    """Use existing locks only. Creating one could make first use ambiguous."""
    directories = {state}
    raw = existing(staged(config / "config.toml"))
    if raw is not None:
        try:
            paths = tomllib.loads(raw.decode("utf-8")).get("paths")
        except ValueError as exc:
            raise ValueError("Cannot identify writer lock: invalid configuration") from exc
        require(isinstance(paths, dict), "Cannot identify writer lock: invalid paths table")
        if "database" in paths:
            name = paths["database"]
            require(isinstance(name, str) and "\x00" not in name and not name.startswith("//")
                    and Path(name).name,
                    "Cannot identify writer lock: invalid database path")
            directories.add(absolute(name).parent)
    for folder in sorted(directories):
        lock = staged(folder / "import.lock")
        check_dirs(lock.parent)
        try:
            fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unsafe lock {lock}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"Active writer holds {lock}. Stop jobs before maintenance.") from exc
        require(os.path.samestat(info, lock.lstat()), f"Replaced lock {lock}")


def deploy(opts):
    with ExitStack() as stack:
        _deploy(opts, stack)


def reject_incompatible(staged, units, folders):
    """Only inspect the selected installation scope, including dangling links."""
    for folder in folders:
        old = staged(folder.with_name("re.collect"))
        check_dirs(old)
        if old.exists() and any(old.iterdir()):
            raise ValueError(f"Incompatible installation at {old}. Preserve data and install cleanly.")

    directory = staged(units)
    check_dirs(directory)
    if not directory.exists():
        return
    for entry in directory.iterdir():
        if entry.name.startswith(("re.collect.", "re.collect-")):
            raise ValueError(f"Incompatible systemd entry {entry}. Retire old units first.")
        if entry.name.endswith((".wants", ".requires")):
            check_dirs(entry)
            for link in entry.iterdir():
                if link.name in ("re.collect.timer", "re.collect-reindex.timer"):
                    raise ValueError(f"Incompatible timer {link}. Disable old timers first.")


def _deploy(opts, stack):
    root = absolute(opts.destdir)
    system = opts.system
    require(not system or root != Path("/") or os.geteuid() == 0,
            "System installation requires root or a staging --destdir")
    prefix = Path("/usr/local") if system else absolute(Path.home()) / ".local"
    config = (Path("/etc") if system else xdg("XDG_CONFIG_HOME", ".config")) / NAME
    state = (Path("/var/lib") if system else xdg("XDG_DATA_HOME", ".local/share")) / NAME
    logs = (Path("/var/log") if system else xdg("XDG_STATE_HOME", ".local/state")) / NAME
    units = Path("/etc/systemd/system") if system else config.parent / "systemd/user"
    share = prefix / "libexec" / NAME
    paths = dict(cli=prefix / "bin" / CLI, probe=share / "compatibility_probe.py",
                 example=config / "config.example.toml", config=config / "config.toml",
                 retry=share / "reindex.sh")
    for name in ("re-collect.service", "re-collect.timer", "re-collect-reindex.service",
                 "re-collect-reindex.timer", "re-collect-failure@.service"):
        paths[name] = units / name

    def staged(path):
        return root / path.relative_to("/")

    if opts.action == "install":
        reject_incompatible(staged, units, (config, state, logs, share))

    manifest = staged(share / "installation.json")
    raw = existing(manifest)
    prior = json.loads(raw) if raw is not None else {"files": {}}
    require(isinstance(prior, dict) and "files" in prior, "Invalid installation manifest")
    previous = prior["files"]
    require(isinstance(previous, dict) and all(isinstance(v, list) and v for v in previous.values()),
            "Invalid installation manifest")
    require(previous.keys() <= paths.keys() - {"config"}, "Unknown installation entry")
    require(not raw or prior["config"] == str(config), "Use the original configuration prefix")
    require(prior.get("state", str(state)) == str(state), "Use the original data prefix")
    guard_writer(stack, staged, config, state)
    for key, checksum in previous.items():
        data = existing(staged(paths[key]))
        require(data is None or digest(data) in checksum,
                f"Modified managed file {paths[key]}. Preserve it and move it aside first.")
    if opts.action == "uninstall":
        if raw is not None:
            for key in previous:
                staged(paths[key]).unlink(missing_ok=True)
            manifest.unlink()
        print("Uninstalled managed files. Configuration, state, logs and media preserved.")
        return

    prerequisites()
    integration = opts.systemd or prior.get("systemd", False)
    handler = opts.on_failure or prior.get("handler")
    require(not handler or integration, "--on-failure requires --systemd")
    if system:
        user = opts.service_user or prior.get("user")
        require(user, "Specify an existing --service-user for system installation")
        account = pwd.getpwnam(user)
        group = opts.service_group or prior.get("group") or grp.getgrgid(account.pw_gid).gr_name
        require(all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", v) for v in (user, group)),
                "Unsafe account name")
        owner = (account.pw_uid, grp.getgrnam(group).gr_gid)
        identity = f"User={user}\nGroup={group}\nCapabilityBoundingSet="
    else:
        require(not opts.service_user and not opts.service_group,
                "Service account options are system-only")
        user = group = None
        owner = (os.geteuid(), os.getegid())
        identity = ""
        if integration:
            identity = "\n".join("Environment=" + quote(key + "=" + str(folder)) for key, folder in (
                ("XDG_DATA_HOME", state.parent), ("XDG_STATE_HOME", logs.parent)))
    sample = (SOURCE / "config.example.toml").read_text()
    if not system:
        sample = re.sub(r"^(database|error_file) = .*\n|^# The lock .*\n", "", sample, flags=re.M)
    files = {"cli": cli(), "probe": (SOURCE / "tools/compatibility_probe.py").read_bytes(),
             "example": sample.encode()}
    if integration:
        files.update(services(paths, identity, handler))
    for key in files:
        require(existing(staged(paths[key])) is None or key in previous,
                f"Unmanaged file {paths[key]}")
    for folder in (config, state, logs):
        check_dirs(staged(folder))
    for folder in (config, state, logs):
        target = staged(folder)
        if not target.exists():
            target.mkdir(parents=True, mode=0o750 if folder == config else 0o700)
            if system and os.geteuid() == 0:
                os.chown(target, 0 if folder == config else owner[0], owner[1])
        elif folder != config and (not system or root == Path("/")):
            require(target.stat().st_uid == owner[0], f"Verify existing owner of {folder}")
    # Both versions are valid if an upgrade is interrupted between replacements.
    hashes = {key: [digest(data)] for key, data in files.items()}
    transitional = {key: sorted(set(values + previous.get(key, [])))
                    for key, values in hashes.items()}
    record = dict(files=transitional, config=str(config), state=str(state),
                  user=user, group=group, systemd=integration, handler=handler)
    write(manifest, json.dumps(record, sort_keys=True).encode(), 0o600)
    for key, data in files.items():
        write(staged(paths[key]), data, 0o755 if key in ("cli", "probe") else 0o644)
    record["files"] = hashes
    write(manifest, json.dumps(record, sort_keys=True).encode(), 0o600)
    print(f"Installed {staged(paths['cli'])}. Prepare {paths['config']} separately.")
    print("No services started. Verify permissions, ExifTool and the storage probe as the service user.")


def main():
    if sys.argv[1:2] not in (["install"], ["uninstall"]):
        raise SystemExit("Use install.sh or uninstall.sh")
    action = sys.argv[1]
    parser = argparse.ArgumentParser(prog=f"./{action}.sh", description=__doc__, allow_abbrev=False)
    parser.set_defaults(action=action)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--system", action="store_true", help="use /usr/local and /etc")
    scope.add_argument("--user", action="store_true", help="use ~/.local and XDG directories")
    parser.add_argument("--destdir", default="/", help="absolute staging root")
    if action == "install":
        parser.add_argument("--systemd", action="store_true", help="install units without activation")
        parser.add_argument("--service-user", help="existing user, required for a fresh system install")
        parser.add_argument("--service-group", help="default to the service user primary group")
        parser.add_argument("--on-failure", metavar="ABSOLUTE_EXECUTABLE")
    os.umask(0o022)
    try:
        deploy(parser.parse_args(sys.argv[2:]))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
