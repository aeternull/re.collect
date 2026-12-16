"""Locked gallery scheduling and best-effort external notifications."""

import json
import logging
import math
import os
import selectors
import signal
import subprocess
import time
from typing import Callable

from . import database, recovery
from .config import Config, Hook
from .database import StateError


def _terminate(proc: subprocess.Popen) -> None:
    # A group leader can exit on TERM while a descendant ignores it.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            proc.poll()
            os.killpg(proc.pid, 0)
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def execute(hook: Hook, timeout: int, lock_fd: int, stopped: Callable[[], bool],
            payload: bytes | None = None) -> str | None:
    """Return a sanitized failure reason. Never buffer or log child output."""
    deadline = time.monotonic() + timeout
    try:
        # Keep the existing flock alive if the importer dies during a command.
        proc = subprocess.Popen(hook.command, start_new_session=True, pass_fds=(lock_fd,),
                                stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "launch failed"
    with proc:
        try:
            with selectors.DefaultSelector() as selector:
                offset = 0
                if proc.stdin:
                    os.set_blocking(proc.stdin.fileno(), False)
                    selector.register(proc.stdin, selectors.EVENT_WRITE)
                while True:
                    if stopped():
                        _terminate(proc)
                        return "interrupted"
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        _terminate(proc)
                        return "timeout"
                    interval = min(remaining, 0.1)
                    if proc.stdin and not proc.stdin.closed:
                        if selector.select(interval):
                            offset += os.write(proc.stdin.fileno(), payload[offset:offset + 65536])
                            if offset == len(payload):
                                selector.unregister(proc.stdin)
                                proc.stdin.close()
                        continue
                    try:
                        code = proc.wait(timeout=interval)
                        return None if code == 0 else f"exit {code}"
                    except subprocess.TimeoutExpired:
                        continue
        except OSError:
            _terminate(proc)
            return "pipe or process error"
        except BaseException:
            _terminate(proc)
            raise


def _stored_status(db, cfg: Config) -> dict[str, dict]:
    expected = recovery.hook_snapshot(cfg)
    names = {h.id for h in cfg.notifications}
    result = {key: dict(id=key, state="idle", pending=0, completed=0, failures=0,
                        next_attempt=None) for key in expected}
    for key, fp, pending, done, failures, due, failed in db.execute(
            "SELECT id,fingerprint,pending,completed,failures,next_attempt,failed "
            "FROM hook_state ORDER BY id"):
        if (not all(type(v) is int for v in (pending, done, failures, failed))
                or not 0 <= done <= pending or failures < 0 or failed not in (0, 1)
                or (due is not None and (type(due) is not int or due < 0))
                or bool(failures) != (bool(failed) or due is not None)
                or (failed and due is not None) or (done == pending and failures)):
            raise StateError(f"Invalid hook state: {key}")
        if key in names or (key in expected and expected[key] != fp):
            state = "conflict"
        elif key not in expected:
            state = "inactive"
        elif failed:
            state = "failed"
        elif due is not None and due > time.time():
            state = "waiting"
        else:
            state = "pending" if pending > done else "idle"
        result[key] = dict(id=key, state=state, pending=pending, completed=done,
                           failures=failures, next_attempt=due)
    return result


def status(db, cfg: Config, *, manual: bool = False) -> list[dict]:
    rows = _stored_status(db, cfg)
    expected = recovery.hook_snapshot(cfg)
    for data, in db.execute("SELECT payload FROM recovery_intents"):
        try:
            op = recovery.Intent(**json.loads(data))
            op.validate(cfg)
            if manual and op.uncertain:
                raise StateError("Uncertain durability: inspect state before retry")
            for key, fp in op.hooks.items():
                if expected.get(key, fp) != fp or any(h.id == key for h in cfg.notifications):
                    row = rows.setdefault(key, dict(id=key, pending=0, completed=0,
                                                    failures=0, next_attempt=None))
                    row["state"] = "conflict"
        except (ValueError, TypeError, AttributeError, IndexError, KeyError) as exc:
            raise StateError("Invalid recovery evidence") from exc
    return list(rows.values())


def preflight(db, cfg: Config, *, manual: bool) -> None:
    for row in status(db, cfg, manual=manual):
        if row["state"] == "conflict":
            raise StateError(f"Hook command changed: {row['id']}")


def _save(db, cfg, row, reason, manual):
    generation = row["pending"]
    failures = 0
    due = None
    failed = False
    done = row["completed"]
    if reason is None:
        done = generation
    else:
        failures = 1 if manual else row["failures"] + 1
        failed = failures > len(cfg.retry_delays)
        if not failed:
            due = math.ceil(time.time()) + cfg.retry_delays[failures - 1]
    db.check_paths(cfg)
    database.verify_binding(db, cfg)
    with db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            "UPDATE hook_state SET completed=?,failures=?,next_attempt=?,failed=? "
            "WHERE id=? AND fingerprint=? AND pending>=? AND completed=?",
            (done, failures, due, failed, row["id"], recovery.hook_snapshot(cfg)[row["id"]],
             generation, row["completed"]))
        if changed.rowcount != 1:
            raise StateError("Hook generation changed")
    state = "failed" if failed else "waiting" if reason else "success"
    return state, due, failures


def galleries(db, cfg: Config, report, stopped, *, manual=False, selected=None):
    rows = _stored_status(db, cfg)
    report.suspended = [key for key, row in rows.items() if row["state"] == "failed"]
    for hook in cfg.hooks:
        row = rows[hook.id]
        if stopped():
            break
        if selected is not None and selected != hook.id:
            continue
        if row["state"] != "pending" and not (manual and row["state"] in ("waiting", "failed")):
            continue
        db.check_paths(cfg)
        database.verify_binding(db, cfg)
        if manual:
            db.execute("UPDATE hook_state SET failures=0,failed=0,next_attempt=NULL WHERE id=?",
                       (hook.id,))
            if hook.id in report.suspended:
                report.suspended.remove(hook.id)
        reason = execute(hook, cfg.timeout, db.lock_fd, stopped)
        event = dict(id=hook.id, generation=row["pending"], result="unconfirmed", error=reason)
        report.hooks.append(event)
        if reason == "interrupted":
            event["result"] = "interrupted"
            break
        event["result"], event["next_attempt"], event["failures"] = _save(
            db, cfg, row, reason, manual)
        if event["result"] == "failed":
            report.suspended.append(hook.id)
        if reason:
            report.logger.error("Gallery hook %s: %s (%s)", hook.id, reason, event["result"])
        else:
            report.logger.info("Gallery hook %s completed generation %s", hook.id, row["pending"])


def notify(cfg: Config, payload: bytes, lock_fd: int, stopped, logger: logging.Logger):
    for hook in cfg.notifications:
        if stopped():
            break
        try:
            reason = execute(hook, hook.timeout, lock_fd, stopped, payload)
        except (OSError, ValueError, subprocess.SubprocessError):
            reason = "delivery failed"
        if reason:
            try:
                logger.error("Notification hook %s: %s", hook.id, reason)
            except (OSError, ValueError):
                # The console handler precedes the persistent log.
                logging.getLogger("re_collect").error("Notification log unavailable")
