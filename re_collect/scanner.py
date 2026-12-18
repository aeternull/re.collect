"""Read-only incoming discovery, shared stability observation and media analysis."""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
import os
from pathlib import Path
import stat
import time
from typing import Callable

from .config import Config, MARKER, RESERVED
from .filesystem import check_mounts, directory, read_regular, same_mount
from .metadata import Analysis, BATCH_SIZE, classify, extract, run_exiftool


@dataclass(frozen=True)
class Fingerprint:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> "Fingerprint":
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def matches(self, info: os.stat_result) -> bool:
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and self == self.from_stat(info))


@dataclass(frozen=True)
class Finding:
    path: Path
    analysis: Analysis
    fingerprint: Fingerprint | None = None

    def report(self) -> dict:
        item = self.analysis
        result = {"path": str(self.path), "status": item.status, "reason": item.reason,
                  "warnings": item.warnings}
        if item.capture:
            stamp = item.capture.instant
            result.update(media_type=item.media_type, extension=item.extension,
                          corrected=item.corrected, capture=stamp.isoformat() if stamp else None,
                          source=item.capture.source, conflicts=item.capture.conflicts)
        return result


def _discover(cfg: Config, now_ns: int, results: dict[Path, Analysis],
              check_stop: Callable[[], None] | None = None, on_stale=None) -> dict[Path, Fingerprint]:
    pending = [Path(".")]
    candidates = {}
    seen = set()
    while pending:
        if check_stop:
            check_stop()
        parent = pending.pop()
        try:
            with directory(cfg.incoming / parent) as fd:
                info = os.fstat(fd)
                identity = (info.st_dev, info.st_ino)
                if identity in seen:
                    results[parent] = Analysis("error", "Repeated directory identity")
                    continue
                seen.add(identity)
                listing = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=fd)
                try:
                    names = sorted(os.listdir(listing), key=os.fsencode)
                finally:
                    os.close(listing)
                monitor = on_stale is not None and cfg.stale_ignored_age > 0 and len(parent.parts) >= 2
                for name in names:
                    if name in RESERVED:
                        continue
                    hidden = name.startswith(".")
                    if hidden and not monitor:
                        continue
                    relative = parent / name
                    try:
                        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError as exc:
                        if hidden:
                            continue  # Best-effort observation of an excluded entry.
                        results[relative] = Analysis("error", str(exc))
                        continue
                    regular = stat.S_ISREG(entry.st_mode)
                    if hidden or (regular and len(parent.parts) >= 2 and
                                  any(fnmatchcase(name, glob) for glob in cfg.uploader_temp_patterns)):
                        age = (now_ns - entry.st_mtime_ns) // 10**9
                        if monitor and regular and age >= cfg.stale_ignored_age:
                            on_stale("hidden" if hidden else "uploader_temp_pattern", age)
                        continue
                    if stat.S_ISDIR(entry.st_mode):
                        if len(parent.parts) == 1 and name not in cfg.categories:
                            results[relative] = Analysis("ignored", "Unknown category")
                        else:
                            pending.append(relative)
                    elif len(parent.parts) >= 2 and regular:
                        if entry.st_nlink != 1:
                            results[relative] = Analysis("deferred", "Multiple hard links")
                        elif cfg.readiness == "stable" and now_ns - entry.st_mtime_ns < cfg.min_file_age * 10**9:
                            results[relative] = Analysis("deferred", "Minimum age not reached")
                        else:
                            candidates[relative] = Fingerprint.from_stat(entry)
        except OSError as exc:
            results[parent] = Analysis("error", str(exc))
    return candidates


def _unchanged(path: Path, fd: int, fingerprint: Fingerprint) -> bool:
    with directory(path.parent) as parent:
        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    return fingerprint.matches(current) and fingerprint.matches(os.fstat(fd))


def _analyze_batch(cfg: Config, paths: list[Path], candidates: dict[Path, Fingerprint],
                   results: dict[Path, Analysis], now: datetime, runner: Callable) -> None:
    changed = Analysis("deferred", "File changed during observation")
    opened = {}
    with ExitStack() as stack:
        for relative in paths:
            path = cfg.incoming / relative
            fingerprint = candidates[relative]
            try:
                with directory(path.parent) as parent:
                    fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, fd)
                    same_mount(parent, fd)
                if not _unchanged(path, fd, fingerprint):
                    results[relative] = changed
                elif fingerprint.size == 0:
                    results[relative] = Analysis("rejected", "Empty file")
                else:
                    opened[fd] = relative
            except FileNotFoundError:
                results[relative] = changed
            except OSError as exc:
                results[relative] = Analysis("error", str(exc))
        if not opened:
            return
        rows = extract(list(opened), runner)
        for fd, relative in opened.items():
            try:
                if not _unchanged(cfg.incoming / relative, fd, candidates[relative]):
                    results[relative] = changed
                    continue
            except FileNotFoundError:
                results[relative] = changed
                continue
            except OSError as exc:
                results[relative] = Analysis("error", str(exc))
                continue
            row = rows[fd]
            results[relative] = (row if isinstance(row, Analysis)
                                 else classify(row, relative.name, cfg, now))


def _order(path: Path) -> tuple[bytes, bytes]:
    return (os.fsencode(path.parts[1]) if len(path.parts) >= 2 else b'', os.fsencode(path))


def scan(cfg: Config, *, clock=time.time_ns, wait=time.sleep, runner=run_exiftool,
         check_stop: Callable[[], None] | None = None, on_stale=None) -> list[Finding]:
    try:
        check_mounts(cfg.incoming)
    except OSError as exc:
        return [Finding(Path("."), Analysis("error", str(exc)))]
    if "incoming" in cfg.storage_identity:
        token = cfg.storage_identity["incoming"].encode()
        try:
            marker = read_regular(cfg.incoming / MARKER, len(token) + 2)
            if marker not in (token, token + b"\n"):
                return [Finding(Path("."), Analysis("error", "Incoming storage identity mismatch"))]
        except (OSError, ValueError) as exc:
            return [Finding(Path("."), Analysis("error", str(exc)))]
    results = {}
    start = clock()
    candidates = _discover(cfg, start, results, check_stop, on_stale)
    if candidates:
        if cfg.readiness == "stable":
            wait(cfg.stability_interval)
        ordered = sorted(candidates, key=_order)
        seconds, nanos = divmod(start, 10**9)
        now = datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanos // 1000)
        for index in range(0, len(ordered), BATCH_SIZE):
            if check_stop:
                check_stop()
            _analyze_batch(cfg, ordered[index:index+BATCH_SIZE], candidates, results, now, runner)
    return [Finding(path, results[path], candidates.get(path)) for path in sorted(results, key=_order)]
