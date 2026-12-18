"""One sequential, exclusively locked import batch."""

from contextlib import contextmanager, ExitStack
import errno
import logging
import os
from pathlib import Path
import stat
import signal
import sqlite3
import threading
import time

from . import archive, database, hooks, recovery, scanner
from .config import Config, ConfigError, RESERVED
from .filesystem import directory, same_mount
from .locking import ensure_directory, LockBusy
from .reporting import BatchReport
from .logging_setup import console, persistent


class Stopped(Exception):
    pass


class Shutdown:
    """Finish the active durable operation before honoring a signal."""

    def __init__(self):
        self.signum = 0

    def request(self, signum, frame):
        self.signum = self.signum or signum

    def check(self):
        if self.signum:
            raise Stopped

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            self.check()
            time.sleep(min(remaining, 0.1))
        self.check()


@contextmanager
def shutdown_signals():
    stop = Shutdown()
    with ExitStack() as stack:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(sig, stop.request)
                stack.callback(signal.signal, sig, previous)
        yield stop


def _cleanup_empty_dirs(cfg, db, check_stop):
    """Prune visible subdirectories of configured incoming categories in postorder."""
    cutoff = time.time_ns() - cfg.cleanup_empty_dirs_min_age * 10**9
    db.check_paths(cfg)
    database.verify_binding(db, cfg)
    with directory(cfg.incoming) as root:
        # Keep directory identities across visits without holding one fd per level.
        stack = [(Path("."), os.fstat(root), False)]
        while stack:
            check_stop()
            rel, expected, visited = stack.pop()
            try:
                with directory(cfg.incoming / rel) as fd:
                    same_mount(root, fd)
                    current = os.fstat(fd)
                    if not os.path.samestat(expected, current):
                        continue
                    if visited:
                        if current.st_mtime_ns > cutoff:
                            continue
                        try:
                            db.check_paths(cfg)
                            database.verify_binding(db, cfg)
                        except (FileNotFoundError, NotADirectoryError) as exc:
                            raise database.StateError("Storage unavailable during cleanup") from exc
                        with directory((cfg.incoming / rel).parent) as parent:
                            same_mount(root, parent)
                            check_stop()
                            named = os.stat(rel.name, dir_fd=parent, follow_symlinks=False)
                            if os.path.samestat(current, named) and named.st_mtime_ns <= cutoff:
                                try:
                                    os.rmdir(rel.name, dir_fd=parent)
                                except OSError as exc:
                                    if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                                        raise
                        continue

                    depth = len(rel.parts)
                    listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
                    try:
                        names = sorted(os.listdir(listing), key=os.fsencode, reverse=True)
                    finally:
                        os.close(listing)
                    # rmdir checks emptiness atomically. Revisit parents only after
                    # their children, using the parent's then-current mtime.
                    children = []
                    occupied = False
                    for name in names:
                        check_stop()
                        if (name in RESERVED or name.startswith(".")
                                or (depth == 1 and name not in cfg.categories)):
                            occupied = True
                            continue
                        try:
                            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            children.append((rel / name, info, False))
                        else:
                            occupied = True
                    if depth > 2 and not occupied:
                        stack.append((rel, current, True))
                    stack.extend(children)
            except (FileNotFoundError, NotADirectoryError):
                # Concurrent removal or replacement of a traversal component.
                continue
    db.check_paths(cfg)
    database.verify_binding(db, cfg)


class Batch:
    def __init__(self, cfg: Config, logger: logging.Logger, stop: Shutdown):
        self.cfg = cfg
        self.stop = stop
        self.logger = logger
        self.results = BatchReport(logger)

    def process(self, db: database.Connection):
        self.stop.check()
        session = recovery.Storage(self.cfg, db)
        try:
            session.recover(isolate=True, before=self.stop.check, completed=self.results.complete)
        finally:
            # An isolated conflict can precede a fatal error in a later replay.
            # Capture evidence without logging over an exception in flight.
            first_issue = len(self.results.files)
            for key, reason in session.issues.items():
                self.results.record({"path": session.blocked[key].source, "operation": key,
                                     "reason": reason}, "error")
        for index in range(first_issue, len(self.results.files)):
            self.results.diagnose(self.results.files[index])
        self.stop.check()
        initialized, = db.execute("SELECT initialized FROM settings").fetchone()
        for item in scanner.scan(self.cfg, wait=self.stop.wait, check_stop=self.stop.check,
                                 on_stale=self.results.stale_upload):
            self.stop.check()
            row = item.report()
            if item.analysis.status not in ("dated", "undated", "rejected"):
                self.results.report(row, item.analysis.status)
                continue
            if not initialized:
                archive.reconcile(db, self.cfg, check_stop=self.stop.check, logger=self.logger)
                initialized = True
                self.stop.check()
            try:
                op = session.store_intent(item)
            except (OSError, database.StateError) as exc:
                if not session.isolate_failure(exc):
                    raise
                row["reason"] = str(exc)
                self.results.report(row, "error")
            else:
                self.results.complete(op, row)

        if self.cfg.cleanup_empty_dirs and not self.results.counts["error"] and not session.blocked:
            self.stop.check()
            _cleanup_empty_dirs(self.cfg, db, self.stop.check)


FAILURES = (OSError, sqlite3.Error, database.StateError, ValueError, LockBusy)


def _locked(cfg, db, batch, logger, command, selected):
    report = batch.results
    stop = batch.stop
    manual = command == "hooks retry"
    failure = None
    code = 1
    validated = False
    warning_attempted = False

    def stopped():
        return bool(stop.signum)

    try:
        hooks.preflight(db, cfg, manual=manual)
        validated = True
        if not manual:
            batch.process(db)
        stop.check()
        if report.stale_reasons:
            db.check_paths(cfg)
            warning_attempted = True
            report.log_stale_uploads(logger)
        hooks.galleries(db, cfg, report, stopped, manual=manual, selected=selected)
    except Stopped:
        pass
    except FAILURES as exc:
        failure = str(exc) or type(exc).__name__
        code = 2 if isinstance(exc, ConfigError) else 1
        try:
            logger.error("Import stopped: %s", failure)
        except (OSError, ValueError) as secondary:
            if str(secondary) != failure:
                failure = f"{failure} (additional failure: {secondary})"
                console().error("%s", failure)
    if report.stale_reasons and not warning_attempted:
        report.log_stale_uploads(console(cfg.logging.level))
    result = report.finish(stop.signum, failure, code)
    result["command"] = command
    if cfg.notifications and validated and not stopped():
        payload = report.payload(result)
        if payload:
            # Never resume imports, update SQLite or write persistent logs after
            # a global failure. Only dispatch when the lock is still trustworthy.
            try:
                db.check_paths(cfg)
            except FAILURES:
                if not failure:
                    raise
            else:
                hooks.notify(cfg, payload, db.lock_fd, stopped, console() if failure else logger)
    return result


def run(cfg: Config, logger: logging.Logger, *, command="run", selected=None) -> tuple[int, dict]:
    with shutdown_signals() as stop:
        batch = Batch(cfg, logger, stop)
        try:
            with database.writer(cfg) as db:
                ensure_directory(cfg.logging.error_file.parent)
                with persistent(logger, cfg.logging):
                    result = _locked(cfg, db, batch, logger, command, selected)
        except FAILURES as exc:
            reason = str(exc) or type(exc).__name__
            logger.error("Import stopped: %s", reason)
            code = 3 if isinstance(exc, LockBusy) else 2 if isinstance(exc, ConfigError) else 1
            result = batch.results.finish(stop.signum, reason, code)
            result["command"] = command
        if stop.signum:
            logger.warning("Stopped by %s", signal.Signals(stop.signum).name)
            if not result["interrupted"]:
                result.update(interrupted=True, incomplete=True, signal=signal.Signals(stop.signum).name)
                if "error" not in result:
                    result["exit_code"] = 128 + stop.signum
        logger.info("Batch counts: %s command=%s exit_code=%d hooks=%d warnings=%d",
                    dict(batch.results.counts), command, result["exit_code"],
                    len(result["hooks"]), len(result["warnings"]))
        if result["suspended"]:
            logger.warning("Suspended hooks: %s", ", ".join(result["suspended"]))
        return result["exit_code"], result
