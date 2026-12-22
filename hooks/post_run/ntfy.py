#!/usr/bin/env python3
"""Publish per-uploader count-only re.collect notifications through ntfy."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from urllib.parse import urlsplit


LABELS = {
    "imported": "Imported",
    "undated": "Imported without date",
    "duplicate": "Duplicates",
    "rejected": "Rejected",
    "error": "Errors",
}


def load_config(path: Path) -> tuple[str, Path, dict[str, str]]:
    """Read trusted site configuration. No credentials are embedded in it."""
    with path.open("rb") as stream:
        config = tomllib.load(stream)

    if set(config) != {"server", "auth_header", "topics"}:
        raise ValueError("Expected server, auth_header and topics")

    server = config["server"]
    auth_header = config["auth_header"]
    topics = config["topics"]

    if not isinstance(server, str) or any(c.isspace() or ord(c) < 32 for c in server):
        raise ValueError("Invalid ntfy server")

    parsed = urlsplit(server)

    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or "?" in server or "#" in server or "\\" in server):
        raise ValueError("Use an HTTPS server URL without credentials, query or fragment")

    if not isinstance(auth_header, str) or not Path(auth_header).is_absolute():
        raise ValueError("auth_header must be an absolute file path")

    if not isinstance(topics, dict) or not topics:
        raise ValueError("Configure at least one uploader topic")

    for user, topic in topics.items():
        if not user or user in (".", "..") or "/" in user:
            raise ValueError("Invalid uploader name")

        if not isinstance(topic, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", topic):
            raise ValueError("Invalid ntfy topic")

    if len(set(topics.values())) != len(topics):
        raise ValueError("Each uploader must have a distinct topic")

    return server.rstrip("/"), Path(auth_header), topics


def messages(report: dict, topics: dict[str, str]) -> list[tuple[str, str]]:
    """Build at most one message per uploader, without private file details."""
    if not isinstance(report, dict) or not isinstance(report.get("command"), str):
        raise ValueError("Invalid batch report")

    if report["command"] != "run":
        return []

    files = report.get("files")

    if not isinstance(files, list):
        raise ValueError("Missing or invalid files array")

    totals = {user: Counter() for user in topics}

    for row in files:
        if not isinstance(row, dict):
            raise ValueError("Invalid file record")

        path = row.get("path")
        outcome = row.get("outcome")

        if not isinstance(path, str) or not isinstance(outcome, str):
            raise ValueError("Invalid file path or outcome")

        parts = path.split("/")

        # A media row must have a relative uploader/category/file path.
        if len(parts) < 3 or parts[0] not in topics or any(
            part in ("", ".", "..") for part in parts
        ):
            continue

        if outcome in LABELS:
            totals[parts[0]][outcome] += 1

    return [
        (topics[user], "\n".join(
            f"{label}: {counts[key]}" for key, label in LABELS.items() if counts[key]
        ))
        for user, counts in totals.items()
        if counts
    ]


def publish(server: str, auth_header: Path, topic: str, message: str) -> bool:
    """Use a protected header file, with HTTPS and no redirects."""
    try:
        lines = auth_header.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return False

    if len(lines) != 1 or not re.fullmatch(r"Authorization: Bearer tk_[a-zA-Z0-9]+", lines[0]):
        return False

    command = [
        "curl", "--disable", "--silent", "--fail", "--globoff",
        "--proto", "=https",
        "--connect-timeout", "5", "--max-time", "10",
        "--output", "/dev/null", "--write-out", "%{http_code}",
        "--header", f"@{auth_header}",
        "--header", "Title: re.collect",
        "--header", "Content-Type: text/plain; charset=utf-8",
        "--data-binary", "@-",
        f"{server}/{topic}",
    ]

    try:
        result = subprocess.run(
            command, input=message.encode("utf-8"), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=False, timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return result.returncode == 0 and result.stdout.isdigit() and 200 <= int(result.stdout) < 300


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Trusted site TOML configuration")
    parser.add_argument("--dry-run", action="store_true", help="Preview without accessing ntfy or credentials")
    args = parser.parse_args()

    try:
        server, auth_header, topics = load_config(args.config)
        notifications = messages(json.load(sys.stdin), topics)
    except (OSError, ValueError, UnicodeError):
        print("re.collect notification: invalid configuration or JSON report", file=sys.stderr)
        return 2

    failed = False

    for topic, message in notifications:
        if args.dry_run:
            print(f"[{topic}]\n{message}\n")
        elif not publish(server, auth_header, topic, message):
            print(f"re.collect notification: delivery failed for {topic}", file=sys.stderr)
            failed = True

    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
