"""Plan archive and rejected paths without creating entries or reserving names on disk."""

from datetime import datetime
import os
from pathlib import Path
import sqlite3
import time

from .archive import build, duplicate, hash_file, owner
from .config import Config
from .database import StateError, binding, readonly, verify_binding
from .filesystem import check_mounts, directory
from .scanner import Finding, scan


def check_archive_target(cfg: Config, category: str, relative: Path) -> None:
    with directory(cfg.archive) as root:
        limit = os.fpathconf(root, "PC_PATH_MAX")
        if limit >= 0 and len(os.fsencode(relative)) >= limit:
            raise StateError("Archive-relative destination path too long")
    if owner(cfg, relative) != category or any(
            dest.is_relative_to(relative) for dest in cfg.categories.values()):
        raise StateError("Destination conflicts with category layout")


def destination(cfg: Config, item: Finding, year: int, *, templates=None) -> tuple[Path, Path]:
    path, media = item.path, item.analysis
    if path.is_absolute() or '..' in path.parts or len(path.parts) < 3:
        raise StateError("Invalid source path")
    category = path.parts[1]
    if category not in cfg.categories:
        raise StateError("Unknown source category")
    if media.status == "rejected":
        return cfg.rejected, path
    if not media.capture or not media.extension or (
            media.extension.lower() not in cfg.photo_extensions + cfg.video_extensions):
        raise StateError("Unresolved media type")
    base = cfg.categories[category]
    capture = media.capture.instant
    if capture:
        local = capture.astimezone(cfg.timezone)
        folder, stem = templates if templates is not None else (cfg.dated_directory, cfg.dated_stem)
        months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
        fields = dict(YYYY=f"{local.year:04d}", MM=f"{local.month:02d}", MMM=months[local.month-1],
                      DD=f"{local.day:02d}", hh=f"{local.hour:02d}", mm=f"{local.minute:02d}",
                      ss=f"{local.second:02d}")
        relative = base / folder.format_map(fields) / (stem.format_map(fields) + "." + media.extension.lower())
    else:
        name = path.name
        if media.corrected:
            name = path.stem + "." + media.extension
        relative = base / "unsorted" / f"{year:04d}" / name
    check_archive_target(cfg, category, relative)
    return cfg.archive, relative


def available(root: Path, relative: Path, reserved: set[Path], *,
              cursors: dict[Path, int] | None = None) -> Path:
    """Existing entries of any type occupy names. Publication must still be exclusive."""
    if relative.is_absolute() or not relative.parts or '..' in relative.parts:
        raise StateError("Unsafe destination")
    folder = root / relative.parent
    ancestor = folder
    while True:
        try:
            with directory(ancestor) as parent:
                limit = os.fpathconf(parent, "PC_NAME_MAX")
                for part in folder.relative_to(ancestor).parts:
                    if len(os.fsencode(part)) > limit:
                        raise StateError("Destination directory name too long")
                counter = cursors.get(root / relative, 0) if cursors is not None else 0
                while True:
                    name = relative.name if not counter else (
                        f"{relative.stem}_{counter:03d}{relative.suffix}")
                    if len(os.fsencode(name)) > limit:
                        raise StateError(f"Destination name too long: {name}")
                    candidate = folder / name
                    if candidate not in reserved:
                        if ancestor == folder:
                            try:
                                os.stat(name, dir_fd=parent, follow_symlinks=False)
                            except FileNotFoundError:
                                pass
                            else:
                                counter += 1
                                continue
                        if cursors is not None:
                            cursors[root / relative] = counter + 1
                        return candidate
                    counter += 1
        except FileNotFoundError:
            if ancestor == root:
                raise
            ancestor = ancestor.parent


def _plans(cfg: Config, findings: list[Finding], year: int,
           db: sqlite3.Connection | None, check_stop) -> list[dict]:
    seen = {}
    reserved = set()
    cursors = {}
    rows = []
    if db is None and any(f.analysis.status in ("dated", "undated") for f in findings):
        entries, _ = build(cfg, {}, check_stop=check_stop)
        for entry in sorted(entries, key=lambda e: os.fsencode(e.path)):
            seen.setdefault((entry.category, entry.digest), cfg.archive / entry.path)
    for item in findings:
        if check_stop:
            check_stop()
        row = item.report()
        rows.append(row)
        if item.analysis.status not in ("dated", "undated", "rejected"):
            continue
        try:
            if item.fingerprint is None:
                raise StateError("Source identity unavailable")
            root, relative = destination(cfg, item, year)
            digest = hash_file(cfg.incoming / item.path, item.fingerprint, incoming=True)
            row["sha256"] = digest.hex()
            category = item.path.parts[1]
            key = category, digest
            if root == cfg.archive:
                match = seen.get(key)
                if match is None and db is not None:
                    existing = duplicate(cfg, db, category, digest)
                    if existing is not None:
                        match = root / existing
                if match is not None:
                    row.update(action="duplicate", destination=str(match))
                    continue
            target = available(root, relative, reserved, cursors=cursors)
            if root == cfg.archive:
                check_archive_target(cfg, category, target.relative_to(root))
            reserved.add(target)
            if root == cfg.archive:
                seen[key] = target
            row.update(action="archive" if root == cfg.archive else "reject", destination=str(target))
        except (OSError, StateError) as exc:
            row.update(status="error", reason=str(exc))
    return rows


def dry_run(cfg: Config, *, wait=time.sleep, check_stop=None) -> dict:
    check_mounts(cfg.archive, cfg.rejected, cfg.database.parent)
    year = datetime.now(cfg.timezone).year
    findings = scan(cfg, wait=wait, check_stop=check_stop)
    try:
        with directory(cfg.database.parent) as parent:
            os.stat(cfg.database.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        result = {"index": "in-memory"}
        try:
            with directory(cfg.lock.parent) as parent:
                for suffix in ("-journal", "-wal", "-shm"):
                    try:
                        os.stat(cfg.database.name + suffix, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise StateError("SQLite sidecar without database")
                os.stat(cfg.lock.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            result["warning"] = "Missing database beside import.lock. Live import requires offline reconciliation."
        if any(f.analysis.status in ("dated", "undated", "rejected") for f in findings):
            binding(cfg)
        result["files"] = _plans(cfg, findings, year, None, check_stop)
        return result
    with readonly(cfg) as db:
        verify_binding(db, cfg)
        initialized = db.execute("SELECT initialized FROM settings").fetchone()[0]
        result = {"index": "sqlite" if initialized else "in-memory",
                  "files": _plans(cfg, findings, year, db if initialized else None, check_stop)}
        if db.execute("SELECT 1 FROM recovery_intents LIMIT 1").fetchone():
            result["warning"] = "Outstanding recovery. Plans exclude unresolved operations."
        elif not initialized:
            result["warning"] = "Initial index incomplete. Plans use an in-memory view."
        return result
