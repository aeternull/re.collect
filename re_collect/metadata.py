"""Bounded read-only ExifTool batches and content-based media classification."""

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import selectors
import subprocess
import time

from .config import Config, PHOTOS, VIDEOS
from .dates import Capture, resolve

BATCH_SIZE = 32
OUTPUT_LIMIT = 4 * 1024 * 1024
ARGS = ("exiftool", "-config", "", "-j", "-G1", "-a", "-api", "QuickTimeUTC=0",
        "-FileType", "-Error", "-Warning", "-ExifIFD:DateTimeOriginal",
        "-ExifIFD:OffsetTimeOriginal", "-ExifIFD:OffsetTimeDigitized",
        "-CreateDate", "-Keys:CreationDate", "-MediaCreateDate", "-TrackCreateDate")
ALIASES = (("jpg", "jpeg"), ("tif", "tiff"), ("heic", "heif"), ("mts", "m2ts"))
FORMATS = {ext.upper(): (ext,) for ext in PHOTOS + VIDEOS}
for group in ALIASES:
    for extension in group:
        FORMATS[extension.upper()] = group
FORMATS["M2T"] = FORMATS["M2TS"]


@dataclass(frozen=True)
class Analysis:
    status: str
    reason: str
    media_type: str | None = None
    extension: str | None = None
    corrected: bool = False
    capture: Capture | None = None
    warnings: tuple[str, ...] = ()


def run_exiftool(fds: list[int], timeout: float = 60) -> bytes:
    """Pass pinned files by descriptor. Never let a source name become an option."""
    argv = [*ARGS, *(f"/proc/self/fd/{fd}" for fd in fds)]
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, pass_fds=fds, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("ExifTool timed out")
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > OUTPUT_LIMIT:
                        raise ValueError("ExifTool output exceeded limit")
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            if code < 0:
                raise ValueError("ExifTool interrupted")
            return bytes(output)
        finally:
            if proc.poll() is None:
                proc.kill()


def _unique(pairs: list[tuple]) -> dict:
    row = {}
    for key, value in pairs:
        if key in row:
            # Keep unrelated rows usable. A repeated SourceFile cannot be correlated.
            if key == "SourceFile":
                raise ValueError("Duplicate SourceFile")
            row[None] = "Duplicate metadata key"
        row[key] = value
    return row


def extract(fds: list[int], runner=run_exiftool) -> dict[int, dict | Analysis]:
    """Only accept one result for each requested descriptor, even on partial failure."""
    try:
        rows = json.loads(runner(fds), object_pairs_hook=_unique)
        if not isinstance(rows, list):
            raise ValueError("Expected ExifTool JSON array")
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        error = Analysis("error", f"ExifTool failed: {exc}")
        return dict.fromkeys(fds, error)
    expected = {f"/proc/self/fd/{fd}": fd for fd in fds}
    results = {}
    for row in rows:
        path = row.get("SourceFile") if isinstance(row, dict) else None
        if not isinstance(path, str) or path not in expected:
            continue
        fd = expected[path]
        if fd in results or None in row:
            results[fd] = Analysis("error", "Duplicate ExifTool result or tag")
        else:
            results[fd] = row
    for fd in fds:
        results.setdefault(fd, Analysis("error", "Missing ExifTool result"))
    return results


def classify(tags: dict, name: str, cfg: Config, now: datetime) -> Analysis:
    errors = [v for k, v in tags.items() if k.split(':')[-1] == "Error"]
    if errors:
        if all(e in ("Corrupted file", "Corrupt JPEG data", "Invalid JPEG format")
               for e in errors):
            return Analysis("rejected", "Confirmed corrupt media")
        return Analysis("error", "ExifTool could not reliably read this file")
    kind = tags.get("File:FileType")
    if (not isinstance(kind, str) or not kind.isascii() or not kind.isalnum()
            or kind.upper() in ("UNKNOWN", "BINARY", "RAW", "RIFF")):
        return Analysis("error", "Ambiguous file type")
    warnings = tuple(str(v) for k, v in tags.items() if k.endswith(":Warning"))
    aliases = FORMATS.get(kind.upper(), ())
    enabled = [s for s in (*cfg.photo_extensions, *cfg.video_extensions) if s in aliases]
    if not aliases and kind.upper() not in {
            "PDF", "TXT", "ZIP", "RAR", "GZ", "XML", "HTML", "JSON", "CSV",
            "WAV", "MP3", "FLAC", "OGG", "M4A", "BMP", "ICO", "SVG", "PSD"}:
        return Analysis("error", f"Unrecognized file type: {kind}", warnings=warnings)
    if not enabled:
        return Analysis("rejected", f"Unsupported format: {kind}", warnings=warnings)
    video = enabled[0] in cfg.video_extensions
    capture = resolve(tags, video, name, cfg.timezone, cfg.min_year, now)
    original = Path(name).suffix[1:]
    corrected = original.lower() not in enabled
    extension = enabled[0] if corrected else original
    if capture.instant:
        extension = extension.lower()
    return Analysis("dated" if capture.instant else "undated",
                    "Capture timestamp resolved" if capture.instant else "No valid capture date",
                    "video" if video else "photo", extension, corrected, capture, warnings)
