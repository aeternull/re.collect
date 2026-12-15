"""One sequential, exclusively locked import batch."""

from contextlib import contextmanager, ExitStack
import logging
import signal
import sqlite3
import threading
import time

from . import archive, database, hooks, recovery, scanner
from .config import Config, ConfigError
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


class Batch:
    def __init__(self, cfg: Config, logger: logging.Logger, stop: Shutdown):
        self.cfg = cfg
        self.stop = stop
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
        for item in scanner.scan(self.cfg, wait=self.stop.wait, check_stop=self.stop.check):
            self.stop.check()
            row = item.report()
            if item.analysis.status not in ("dated", "undated", "rejected"):
                self.results.report(row, item.analysis.status)
                continue
            if not initialized:
                archive.reconcile(db, self.cfg, check_stop=self.stop.check)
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


FAILURES = (OSError, sqlite3.Error, database.StateError, ValueError, LockBusy)


def _locked(cfg, db, batch, logger, command, selected):
    report = batch.results
    stop = batch.stop
    manual = command == "hooks retry"
    failure = None
    code = 1
    validated = False

    def stopped():
        return bool(stop.signum)

    try:
        hooks.preflight(db, cfg, manual=manual)
        validated = True
        if not manual:
            batch.process(db)
        stop.check()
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
        if batch.results.counts.keys() - {"ignored", "deferred"}:
            logger.info("Batch counts: %s", dict(batch.results.counts))
        if result["suspended"]:
            logger.warning("Suspended hooks: %s", ", ".join(result["suspended"]))
        return result["exit_code"], result
