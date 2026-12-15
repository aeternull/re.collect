"""Resolve group-qualified capture dates without using filesystem timestamps."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
import re
from typing import Iterator


@dataclass(frozen=True)
class Capture:
    instant: datetime | None
    source: str | None
    conflicts: tuple[str, ...] = ()


# Reject 24:00:00 before fromisoformat can normalize it to the next day.
_DATE = re.compile(
    r"([0-9]{4})([:-])([0-9]{2})\2([0-9]{2})[ T]"
    r"((?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})?"
)
_OFFSET = re.compile(r"Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _parse(text: str, offset: str | None, zone: tzinfo, require_offset: bool) -> datetime:
    match = _DATE.fullmatch(text)
    if not match:
        raise ValueError("Invalid date syntax")
    year, _, month, day, clock, fraction, explicit = match.groups()
    if explicit and offset and explicit != offset:
        raise ValueError("Conflicting offsets")
    suffix = explicit or offset
    if suffix is not None and not _OFFSET.fullmatch(suffix):
        raise ValueError("Invalid offset")
    if require_offset and not suffix:
        raise ValueError("Missing offset")
    value = datetime.fromisoformat(
        f"{year}-{month}-{day}T{clock}{fraction or ''}{suffix or ''}")
    if value.tzinfo is None:
        local = value.replace(tzinfo=zone, fold=0)
        if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != value:
            raise ValueError("Nonexistent local time")
        value = local
    return value.astimezone(UTC)


def filename_date(name: str) -> str | None:
    stem = Path(name).stem
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{3}", stem):
        return stem[:10] + " " + stem[11:19].replace("-", ":") + "." + stem[20:]
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}(?:_[0-9]{3,})?", stem):
        return stem[:10] + " " + stem[11:19].replace("-", ":")
    match = re.fullmatch(r"(?:Screenshot_([0-9]{8})-([0-9]{6})|"
                         r"(?:IMG|VID)_([0-9]{8})_([0-9]{6})|"
                         r"PXL_([0-9]{8})_([0-9]{6})([0-9]{3}))", stem)
    if not match:
        return None
    date, clock, *ms = [part for part in match.groups() if part]
    # Only the strict Pixel pattern carries milliseconds in this branch.
    return (f"{date[:4]}-{date[4:6]}-{date[6:]} {clock[:2]}:{clock[2:4]}:{clock[4:]}"
            + ("." + ms[0] + "Z" if ms else ""))


def _sources(tags: dict, video: bool) -> Iterator[tuple[str, str | None]]:
    if video:
        yield "Keys:CreationDate", None
        yield "QuickTime:CreateDate", None
        for field in ("MediaCreateDate", "TrackCreateDate"):
            tracks = [key for key in tags if re.fullmatch(rf"Track[0-9]{{1,9}}:{field}", key)]
            for key in sorted(tracks, key=lambda k: (int(k[5:k.index(':')]), k)):
                yield key, None
    else:
        yield "ExifIFD:DateTimeOriginal", "ExifIFD:OffsetTimeOriginal"
        yield "ExifIFD:CreateDate", "ExifIFD:OffsetTimeDigitized"


def resolve(tags: dict, video: bool, name: str, zone: tzinfo,
            min_year: int, now: datetime) -> Capture:
    candidates = []
    for key, offset_key in [*_sources(tags, video), ("filename", None)]:
        text = filename_date(name) if key == "filename" else tags.get(key)
        offset = tags.get(offset_key)
        if not isinstance(text, str) or (offset is not None and not isinstance(offset, str)):
            continue
        default = UTC if video and key != "filename" else zone
        try:
            utc = _parse(text, offset, default, key == "Keys:CreationDate")
            local = utc.astimezone(zone)
        except (ValueError, OverflowError):
            continue
        if local.year >= min_year and utc <= now.astimezone(UTC):
            candidates.append((key, utc))
    if not candidates:
        return Capture(None, None)
    source, best = candidates[0]
    conflicts = tuple(key for key, value in candidates[1:]
                      if abs(value - best) >= timedelta(hours=1))
    return Capture(best.astimezone(zone), source, conflicts)
