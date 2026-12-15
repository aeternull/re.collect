#!/usr/bin/env python3
"""Read one re.collect report from stdin. This example sends nothing."""

import json
import sys


def summarize(report: dict) -> str:
    # Use counts rather than filenames or raw error strings in public messages.
    counts = report["counts"]
    lines = [f"re.collect {report['command']} (exit {report['exit_code']})"]
    for name in ("imported", "undated", "duplicate", "rejected", "recovered", "error"):
        if counts.get(name):
            lines.append(f"{name} = {counts[name]}")
    if "error" in report:
        lines.append("Global failure. Inspect the local report.")
    for event in report["hooks"]:
        lines.append(f"Gallery {event['id']} generation {event['generation']} = {event['result']}")
    return "\n".join(lines)


if __name__ == "__main__":
    message = summarize(json.load(sys.stdin))
    # Replace this preview with the site's delivery command before deployment.
    print(message)
