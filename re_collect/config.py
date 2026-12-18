"""Load one TOML configuration without creating application state."""

from dataclasses import dataclass, replace
from itertools import combinations
import os
from pathlib import Path
import re
import stat
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .filesystem import backing_paths, check_mounts, directory, read_regular

SYSTEM_CONFIG = Path("/etc/re-collect/config.toml")
ROOTS = ("incoming", "archive", "rejected")
PHOTOS = "jpg jpeg png webp heic heif avif gif tif tiff dng cr2 cr3 nef arw raf".split()
VIDEOS = "mp4 mov mkv avi webm 3gp m4v mts m2ts".split()
MARKER = ".re_collect.identity"
RESERVED = {".processing", MARKER}


class ConfigError(ValueError):
    """Invalid configuration or unsafe storage layout."""


DEFAULT_DIRECTORY = "{YYYY}/{MM}"
DEFAULT_STEM = "{YYYY}-{MM}-{DD}_{hh}-{mm}-{ss}"
_COMPONENT = re.compile(r"(?:[A-Za-z0-9_-]|\{(?:YYYY|MMM|MM|DD|hh|mm|ss)\})+")


def validate_templates(directory, stem):
    if not isinstance(directory, str) or not isinstance(stem, str):
        raise ConfigError("Expected text for dated naming templates")
    parts = [] if directory == "." else directory.split("/")
    if not all(_COMPONENT.fullmatch(part) for part in [*parts, stem]):
        raise ConfigError("Invalid dated naming template")
    if parts and parts[0] == "unsorted":
        raise ConfigError("Reserved dated directory: unsorted")


@dataclass(frozen=True)
class Hook:
    id: str
    command: tuple[str, ...]


@dataclass(frozen=True)
class Notification(Hook):
    timeout: int


@dataclass(frozen=True)
class LogSettings:
    error_file: Path
    level: str
    max_bytes: int
    backup_count: int


@dataclass(frozen=True)
class Config:
    source: Path
    incoming: Path
    archive: Path
    rejected: Path
    database: Path
    categories: dict[str, Path]
    storage_identity: dict[str, str]
    timezone: ZoneInfo
    readiness: str
    cleanup_empty_dirs: bool
    cleanup_empty_dirs_min_age: int
    min_file_age: int
    stability_interval: int
    min_year: int
    normalize_mtime: bool
    photo_extensions: tuple[str, ...]
    video_extensions: tuple[str, ...]
    stale_ignored_age: int
    uploader_temp_patterns: tuple[str, ...]
    logging: LogSettings
    hooks: tuple[Hook, ...]
    retry_delays: tuple[int, ...]
    timeout: int
    dated_directory: str = DEFAULT_DIRECTORY
    dated_stem: str = DEFAULT_STEM
    notifications: tuple[Notification, ...] = ()

    @property
    def lock(self) -> Path:
        return self.database.parent / "import.lock"


def _xdg(name: str, fallback: str) -> Path:
    path = Path(os.environ.get(name, ""))
    return (path if path.is_absolute() else Path.home() / fallback) / "re-collect"


def _table(value: object, name: str, keys: str | None = None) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"Expected a table for {name}")
    if keys is not None:
        extra = value.keys() - set(keys.split())
        if extra:
            raise ConfigError(f"Unknown key in {name}: {min(extra)}")
    return value


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value or '\x00' in value:
        raise ConfigError(f"Expected nonempty text for {key}")
    return value


def _integer(value: object, key: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ConfigError(f"{key} must be an integer >= {minimum}")
    return value


def _array(value: object, key: str) -> list:
    if not isinstance(value, list):
        raise ConfigError(f"Expected an array for {key}")
    return value


def _absolute(value: object, key: str) -> Path:
    raw = _text(value, key)
    path = Path(raw)
    if not path.is_absolute() or not path.name or '..' in path.parts or raw.startswith('//'):
        raise ConfigError(f"Expected a safe absolute path for {key}")
    return path


def _categories(raw: object) -> dict[str, Path]:
    result = {}
    for key, entry in _table(raw, "categories").items():
        if not key or '/' in key or key in RESERVED | {'.', '..'} or '\x00' in key:
            raise ConfigError(f"Unsafe category: {key}")
        section = _table(entry, key, "destination")
        dest = _text(section.get("destination"), f"{key}.destination")
        parts = dest.split('/')
        if dest != '.' and any(p in RESERVED | {'', '.', '..'} for p in parts):
            raise ConfigError(f"Unsafe category destination: {dest}")
        path = Path(dest)
        for previous in result.values():
            if path == previous or (path.parts and previous.parts and
                                    (path in previous.parents or previous in path.parents)):
                raise ConfigError(f"Overlapping category destinations: {dest}")
        result[key] = path
    if not result:
        raise ConfigError("At least one category is required")
    if Path('.') in result.values():
        for path in result.values():
            if path.parts and re.match(r'^(?:[0-9]{4}|unsorted)', path.parts[0]):
                raise ConfigError(f"Reserved root category namespace: {path}")
    return result


def _extensions(section: dict, key: str, allowed: list[str]) -> tuple[str, ...]:
    values = _array(section.get(key, allowed), key)
    items = tuple(_text(v, key).lower() for v in values)
    if len(set(items)) != len(items) or not set(items) <= set(allowed):
        raise ConfigError(f"Duplicate or unsupported entry in {key}")
    return items


def _hooks(raw: object, *, notify: bool = False) -> tuple[Hook, ...]:
    result = {}
    key = "hooks.post_run" if notify else "hooks.post_import"
    for item in _array(raw, key):
        entry = _table(item, key, "id command timeout" if notify else "id command")
        name = _text(entry.get("id"), "hook id")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name) or name in result:
            raise ConfigError(f"Invalid or duplicate hook ID: {name}")
        argv = tuple(_text(v, "command") for v in _array(entry.get("command"), "command"))
        if not argv:
            raise ConfigError(f"Missing command for {name}")
        _absolute(argv[0], "executable")
        if notify:
            result[name] = Notification(name, argv, _integer(entry.get("timeout", 60), "timeout"))
        else:
            result[name] = Hook(name, argv)
    return tuple(result.values())


def _timezone(section: dict) -> ZoneInfo:
    if "timezone" in section:
        return ZoneInfo(_text(section["timezone"], "timezone"))
    # The system-managed localtime file contains historical transitions.
    with open("/etc/localtime", "rb") as local:
        return ZoneInfo.from_file(local, key="local")


def _reject_old_defaults(folder: Path) -> None:
    """Never silently select a different configuration or start a second index."""
    old = folder.with_name("re.collect")
    try:
        with directory(old) as fd:
            listing = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=fd)
            try:
                if os.listdir(listing):
                    raise ConfigError(f"Incompatible installation at {old}. Review existing data.")
            finally:
                os.close(listing)
    except FileNotFoundError:
        pass


def _parse(source: Path, data: dict) -> Config:
    _table(data, "config", "paths import categories logging hooks storage_identity naming")
    paths = _table(data.get("paths"), "paths", "incoming archive rejected database")
    media = _table(data.get("import", {}), "import",
                   "timezone readiness min_file_age stability_interval min_year normalize_mtime "
                   "photo_extensions video_extensions uploader_temp_patterns stale_ignored_age cleanup_empty_dirs cleanup_empty_dirs_min_age")
    logs = _table(data.get("logging", {}), "logging", "error_file level max_bytes backup_count")
    hooks = _table(data.get("hooks", {}), "hooks", "post_import post_run timeout retry_delays")
    markers = _table(data.get("storage_identity", {}), "storage_identity", " ".join(ROOTS))
    if any('\n' in _text(v, k) or '\r' in v for k, v in markers.items()) or (
            len(set(markers.values())) != len(markers)):
        raise ConfigError("Storage tokens must be distinct single lines")

    system = source == SYSTEM_CONFIG
    state = Path("/var/lib/re-collect") if system else _xdg("XDG_DATA_HOME", ".local/share")
    log_dir = Path("/var/log/re-collect") if system else _xdg("XDG_STATE_HOME", ".local/state")
    database = _absolute(paths.get("database", str(state / "index.sqlite3")), "database")
    if database == state / "index.sqlite3":
        _reject_old_defaults(state)
    error_file = _absolute(logs.get("error_file", str(log_dir / "errors.log")), "error_file")
    level = _text(logs.get("level", "INFO"), "level").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError("Invalid logging level")
    logging = LogSettings(error_file, level,
                          _integer(logs.get("max_bytes", 5242880), "max_bytes"),
                          _integer(logs.get("backup_count", 5), "backup_count"))
    cleanup = media.get("cleanup_empty_dirs", False)
    if type(cleanup) is not bool:
        raise ConfigError("cleanup_empty_dirs must be a boolean")
    normalize = media.get("normalize_mtime", True)
    year = _integer(media.get("min_year", 1900), "min_year")
    if type(normalize) is not bool or year > 9999:
        raise ConfigError("Invalid normalize_mtime or min_year")
    photos = _extensions(media, "photo_extensions", PHOTOS)
    videos = _extensions(media, "video_extensions", VIDEOS)
    if not (photos or videos):
        raise ConfigError("Enable at least one media format")
    patterns = tuple(_text(v, "pattern") for v in
                     _array(media.get("uploader_temp_patterns", []), "uploader_temp_patterns"))
    if any('/' in pattern for pattern in patterns):
        raise ConfigError("Temporary patterns must match basenames")
    delays = _array(hooks.get("retry_delays", [300, 900, 1800, 3600, 7200]), "retry_delays")
    if len(delays) > 5:
        raise ConfigError("At most five hook retries are supported")
    readiness = media.get("readiness", "stable")
    if readiness not in ("stable", "atomic"):
        raise ConfigError("readiness must be stable or atomic")
    naming = _table(data.get("naming", {}), "naming", "dated_directory dated_stem")
    folder = naming.get("dated_directory", DEFAULT_DIRECTORY)
    stem = naming.get("dated_stem", DEFAULT_STEM)
    validate_templates(folder, stem)
    cfg = Config(readiness=readiness, dated_directory=folder, dated_stem=stem,
        source=source, **{key: _absolute(paths.get(key), key) for key in ROOTS},
        database=database, categories=_categories(data.get("categories")),
        storage_identity=markers, timezone=_timezone(media),
        stale_ignored_age=_integer(media.get("stale_ignored_age", 86400), "stale_ignored_age", 0),
        cleanup_empty_dirs=cleanup,
        cleanup_empty_dirs_min_age=_integer(media.get("cleanup_empty_dirs_min_age", 86400),
                                            "cleanup_empty_dirs_min_age"),
        min_file_age=_integer(media.get("min_file_age", 120), "min_file_age", 0),
        stability_interval=_integer(media.get("stability_interval", 5), "stability_interval"),
        min_year=year, normalize_mtime=normalize, photo_extensions=photos,
        video_extensions=videos, uploader_temp_patterns=patterns, logging=logging,
        hooks=_hooks(hooks.get("post_import", [])),
        notifications=_hooks(hooks.get("post_run", []), notify=True),
        retry_delays=tuple(_integer(d, "retry_delays") for d in delays),
        timeout=_integer(hooks.get("timeout", 300), "timeout"))
    if {h.id for h in cfg.hooks} & {h.id for h in cfg.notifications}:
        raise ConfigError("Duplicate hook ID across hook types")
    # Reserve room for the Unix timestamp in a signed SQLite integer.
    if max(cfg.timeout, *cfg.retry_delays, *(h.timeout for h in cfg.notifications), 0) >= 2**62:
        raise ConfigError("Hook delay or timeout too large")
    _validate_layout(cfg)
    return cfg


def _control_paths(cfg: Config) -> tuple[Path, ...]:
    return (cfg.database, cfg.lock, cfg.logging.error_file,
            *(Path(f"{cfg.database}{s}") for s in ("-journal", "-shm", "-wal")))


def is_backup(path: Path, settings: LogSettings) -> bool:
    prefix = f"{settings.error_file}."
    suffix = str(path).removeprefix(prefix)
    return (suffix.isascii() and suffix.isdigit() and not suffix.startswith('0')
            and len(suffix) <= len(str(settings.backup_count))
            and int(suffix) <= settings.backup_count)


def _validate_layout(cfg: Config, *, physical: bool = False) -> None:
    paths = (cfg.incoming, cfg.archive, cfg.rejected, cfg.source, *_control_paths(cfg))
    settings = cfg.logging
    if physical:
        mapped = backing_paths(paths)
        paths = tuple(mapped[path] for path in paths)
        settings = replace(settings, error_file=mapped[settings.error_file])
    for path, other in combinations(paths, 2):
        if path == other or path in other.parents or other in path.parents:
            raise ConfigError(f"Overlapping paths: {path} and {other}")
    for path in paths:
        if any(is_backup(part, settings) for part in (path, *path.parents)):
            raise ConfigError(f"Path conflicts with rotated log: {path}")


def validate_storage(cfg: Config) -> None:
    """Preflight for mutations. Diagnostics need not require all roots."""
    check_mounts(cfg.incoming, cfg.archive, cfg.rejected, cfg.database.parent)
    roots = {}
    for name in ROOTS:
        path = getattr(cfg, name)
        with directory(path) as fd:
            info = os.fstat(fd)
            roots[path] = (info.st_dev, info.st_ino)
        if name in cfg.storage_identity:
            token = cfg.storage_identity[name].encode()
            actual = read_regular(path / MARKER, len(token) + 2)
            if actual not in (token, token + b'\n'):
                raise ConfigError(f"Storage identity mismatch for {name}")
    if len(set(roots.values())) != len(roots):
        raise ConfigError("Storage roots alias each other")
    for path in (*roots, cfg.database, cfg.logging.error_file):
        for parent in reversed(path.parents):
            try:
                with directory(parent) as fd:
                    info = os.fstat(fd)
            except FileNotFoundError:
                break
            if (info.st_dev, info.st_ino) in roots.values():
                raise ConfigError(f"Storage alias via {parent}")
    _validate_layout(cfg, physical=True)
    controls = list(_control_paths(cfg))
    parent = cfg.logging.error_file.parent
    try:
        with directory(parent) as fd:
            listing = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=fd)
            try:
                controls.extend(parent / name for name in os.listdir(listing)
                                if is_backup(parent / name, cfg.logging))
            finally:
                os.close(listing)
    except FileNotFoundError:
        pass
    for path in controls:
        try:
            with directory(path.parent) as fd:
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ConfigError(f"Unsafe state file: {path}")


def load_config(path: Path | None = None) -> Config:
    try:
        if path is None:
            path = _xdg("XDG_CONFIG_HOME", ".config") / "config.toml"
            try:
                raw = read_regular(path)
            except FileNotFoundError:
                _reject_old_defaults(path.parent)
                path = SYSTEM_CONFIG
                raw = read_regular(path)
        else:
            path = Path(path).absolute()
            raw = read_regular(path)
        return _parse(path, tomllib.loads(raw.decode("utf-8")))
    except ConfigError:
        raise
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
