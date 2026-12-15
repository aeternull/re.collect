"""Wall-clock budgets for test harnesses and synthetic children only."""

import math
import os
import time

VARIABLE = "RE_COLLECT_TEST_TIMEOUT_SCALE"


def parse_scale(value: str) -> float:
    try:
        scale = float(value)
    except ValueError:
        scale = math.nan
    if not math.isfinite(scale) or scale < 1:
        raise ValueError(f"{VARIABLE} must be a finite number >= 1")
    return scale


SCALE = parse_scale(os.environ.get(VARIABLE, "1"))


def scaled(seconds: float) -> float:
    return seconds * SCALE


def poll(seconds: float, interval: float = .01):
    """Scale the deadline, keeping the polling interval short even on slow hosts."""
    end = time.monotonic() + scaled(seconds)
    while True:
        yield
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(interval, remaining))


def wait_for_marker(marker, proc):
    for _ in poll(5):
        if marker.exists():
            return
        if proc.poll() is not None:
            raise AssertionError(f"Child exited with {proc.returncode} before {marker.name}")
    raise AssertionError(f"Missing {marker.name} after {scaled(5)} seconds")
