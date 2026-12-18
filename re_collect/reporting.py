"""Accumulate completed outcomes independently of logging and batch termination."""

from collections import Counter
import json
import logging
import signal

from .recovery import Intent


class BatchReport:
    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.counts = Counter()
        self.files = []
        self.hooks = []
        self.suspended = []
        self.stale_reasons = Counter()
        self.oldest_age = 0

    def stale_upload(self, reason: str, age: int):
        self.stale_reasons[reason] += 1
        self.oldest_age = max(self.oldest_age, age)

    def log_stale_uploads(self, logger):
        if self.stale_reasons:
            logger.warning("stale_ignored_uploads files=%d oldest_age_seconds=%d by_reason=%s",
                           sum(self.stale_reasons.values()), self.oldest_age, dict(self.stale_reasons))

    def record(self, row: dict, outcome: str):
        row["outcome"] = outcome
        self.files.append(row)
        self.counts[outcome] += 1

    def report(self, row: dict, outcome: str):
        self.record(row, outcome)
        self.diagnose(row)

    def diagnose(self, row: dict):
        outcome = row["outcome"]
        path = row["path"]
        for warning in row.get("warnings", ()):
            self.logger.warning("%s: %s", path, warning)
        if row.get("conflicts"):
            self.logger.warning("%s: selected %s conflicts with %s", path, row["source"],
                                ", ".join(row["conflicts"]))
        if outcome == "error":
            self.logger.error("%s: %s", path, row["reason"])
        elif outcome in ("ignored", "deferred"):
            if outcome == "ignored" or row["reason"] == "Multiple hard links":
                self.logger.warning("%s: %s", path, row["reason"])
        else:
            level = logging.WARNING if outcome in ("undated", "rejected") else logging.INFO
            self.logger.log(level, "%s%s %s -> %s (%s%s%s)",
                            "Recovered " if row.get("recovered") else "", outcome, path,
                            row["destination"], row["reason"],
                            f", source={row['source']}" if row.get("source") else "",
                            f", corrected extension .{row['extension']}" if row.get("corrected") else "")

    def complete(self, op: Intent, row: dict | None = None):
        if row is None:
            row = {**op.analysis, "path": op.source, "reason": "Recovered transfer",
                   "recovered": True}
            self.counts["recovered"] += 1
        row["destination"] = op.target
        outcome = op.kind
        if outcome == "archive":
            outcome = "undated" if row["status"] == "undated" else "imported"
        self.report(row, outcome)

    def finish(self, signum: int, failure: str | None = None, failure_code: int = 1) -> dict:
        if failure is not None:
            code = failure_code
        elif signum:
            code = 128 + signum
        else:
            code = int(bool(self.counts["error"]) or any(h["error"] for h in self.hooks))
        result = {"hooks": self.hooks, "suspended": self.suspended,
                  "counts": self.counts, "files": self.files, "exit_code": code,
                  "interrupted": bool(signum), "incomplete": bool(code)}
        result["warnings"] = []
        if self.stale_reasons:
            result["warnings"].append({"code": "stale_ignored_uploads",
                                       "file_count": sum(self.stale_reasons.values()),
                                       "oldest_age_seconds": self.oldest_age,
                                       "by_reason": dict(self.stale_reasons)})
        if failure is not None:
            result["error"] = failure
        if signum:
            result["signal"] = signal.Signals(signum).name

        return result

    def payload(self, result: dict) -> bytes | None:
        if (result.get("command") == "run" or result.get("error") or self.hooks or
                self.counts.keys() - {"ignored", "deferred"}):
            return (json.dumps(result) + "\n").encode("utf-8")
        return None
