"""Command-line interface for re.collect."""

import argparse
from collections import Counter
import json
import signal
import sys
import sqlite3
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, load_config
from .scanner import scan
from . import archive, database, hooks, importer
from .locking import ensure_directory, LockBusy
from .logging_setup import console, persistent
from .naming import dry_run


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--config", type=Path, metavar="PATH", help="select a TOML configuration")
    common.add_argument("--verbose", action="store_true", help="show debug diagnostics")
    common.add_argument("--json", action="store_true", help="write a JSON result to stdout")
    common.add_argument("--version", action="version", version=f"re.collect {__version__}")
    root = argparse.ArgumentParser(prog="re.collect", parents=[common], allow_abbrev=False,
                                   description="Linux media archive importer")
    commands = root.add_subparsers(dest="command", required=True)

    def add(group, name: str, description: str) -> argparse.ArgumentParser:
        return group.add_parser(name, help=description, description=description,
                                parents=[common], allow_abbrev=False)

    run = add(commands, "run", "Recover, import ready media and run due hooks")
    run.add_argument("--dry-run", action="store_true", help="plan without changing state")
    add(commands, "scan", "Analyze incoming media")
    add(commands, "check", "Check archive and index consistency")
    index = add(commands, "reindex", "Reconcile the archive index")
    index.add_argument("--full", action="store_true", help="rehash all archive media")
    add(commands, "info", "Report statistics and state")
    hooks = add(commands, "hooks", "Inspect or retry post-import hooks")
    actions = hooks.add_subparsers(dest="action", required=True)
    add(actions, "status", "Report hook status")
    retry = add(actions, "retry", "Retry pending work for one or all hooks")
    retry.add_argument("hook_id", nargs="?", metavar="HOOK_ID")
    return root


def _scan(cfg, logger, as_json: bool, stop) -> int:
    rows = [finding.report() for finding in scan(cfg, wait=stop.wait, check_stop=stop.check)]
    stop.check()
    counts = Counter(row["status"] for row in rows)
    for row in rows:
        path = row["path"]
        if row["status"] == "error":
            logger.error("%s: %s", path, row["reason"])
        elif row["status"] in ("ignored", "undated", "rejected", "deferred"):
            logger.warning("%s: %s", path, row["reason"])
        if row.get("corrected"):
            logger.info("%s: proposed extension .%s", path, row["extension"])
        for warning in row["warnings"]:
            logger.warning("%s: %s", path, warning)
        if row.get("conflicts"):
            logger.warning("%s: selected %s conflicts with %s", path, row["source"],
                           ", ".join(row["conflicts"]))
        if not as_json:
            details = row["reason"]
            if row.get("media_type"):
                details = f"{row['media_type']} .{row['extension']} " + (
                    f"{row['capture']} ({row['source']})" if row['capture'] else details)
            print(f"{row['status']} {path!r} {details!r}")
    code = int(bool(counts["error"]))
    if as_json:
        print(json.dumps({"command": "scan", "exit_code": code, "counts": counts, "files": rows}))
    return code


def _live(cfg, options, logger):
    command = "hooks retry" if options.command == "hooks" else "run"
    code, result = importer.run(cfg, logger, command=command,
                                selected=getattr(options, "hook_id", None))
    if getattr(options, "json", False):
        print(json.dumps(result))
    elif command == "hooks retry":
        print("Attempted hooks:", len(result["hooks"]))
    return code


def _state_command(cfg, options, logger, stop) -> int:
    command = options.command
    code = 0
    if command == "reindex":
        with database.writer(cfg) as db:
            ensure_directory(cfg.logging.error_file.parent)
            with persistent(logger, cfg.logging):
                try:
                    result = archive.reconcile(db, cfg, options.full, check_stop=stop.check, logger=logger)
                except (OSError, sqlite3.Error, database.StateError) as exc:
                    logger.error("Reindex failed: %s", exc)
                    raise
    elif command == "hooks" and options.action == "status":
        with database.readonly(cfg) as db:
            rows = hooks.status(db, cfg)
        code = int(any(row["state"] == "conflict" for row in rows))
        command = "hooks status"
        result = {"hooks": rows, "notifications": [h.id for h in cfg.notifications]}
    elif command == "run":
        result = dry_run(cfg, wait=stop.wait, check_stop=stop.check)
        if "warning" in result:
            logger.warning(result["warning"])
        for row in result["files"]:
            if row["status"] == "error":
                logger.error("%s: %s", row["path"], row["reason"])
                code = 1
            if row.get("corrected"):
                logger.info("%s: proposed extension .%s", row["path"], row["extension"])
    else:
        with database.readonly(cfg) as db:
            if command == "check":
                result = archive.check(db, cfg, check_stop=stop.check)
                code = int(any(result.values()))
            else:
                result = database.statistics(db)
                try:
                    database.verify_binding(db, cfg)
                except (OSError, database.StateError) as exc:
                    result["warning"] = str(exc)
                    logger.warning("%s", exc)
    stop.check()
    if getattr(options, "json", False):
        print(json.dumps({"command": command, "exit_code": code, **result}))
    else:
        if command == "check" and not code:
            print("Archive index is consistent.")
        for key, value in result.items():
            if isinstance(value, list):
                for entry in value:
                    print(f"{key}: {entry!r}")
            else:
                print(f"{key}: {value}")
    return code


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    try:
        options = parser().parse_args(args)
    except SystemExit as exc:
        if exc.code and as_json:
            print(json.dumps({"error": "Invalid arguments", "exit_code": 2}))
        return int(exc.code or 0)

    logger = console()
    command = options.command
    if command == "hooks":
        command += " " + options.action
    try:
        cfg = load_config(getattr(options, "config", None))
        if getattr(options, "hook_id", None) is not None:
            if options.hook_id not in {h.id for h in cfg.hooks}:
                raise ConfigError(f"Unknown hook ID: {options.hook_id}")
        logger = console(cfg.logging.level, getattr(options, "verbose", False))
        logger.debug("Loaded configuration from %s", cfg.source)
    except ConfigError as exc:
        code, message = 2, str(exc)
    else:
        try:
            if command == "hooks retry" or (command == "run" and not options.dry_run):
                return _live(cfg, options, logger)
            with importer.shutdown_signals() as stop:
                if command == "scan":
                    return _scan(cfg, logger, as_json, stop)
                return _state_command(cfg, options, logger, stop)
        except importer.Stopped:
            name = signal.Signals(stop.signum).name
            code = 128 + stop.signum
            logger.warning("Stopped by %s", name)
            if as_json:
                print(json.dumps(dict(command=command, exit_code=code, signal=name,
                                      interrupted=True, incomplete=True)))
            return code
        except LockBusy as exc:
            code, message = 3, str(exc)
        except ConfigError as exc:
            code, message = 2, str(exc)
        except (OSError, sqlite3.Error, database.StateError, ValueError) as exc:
            code, message = 1, str(exc)
    logger.error("%s", message)
    if as_json:
        print(json.dumps({"command": command, "error": message, "exit_code": code}))
    return code
