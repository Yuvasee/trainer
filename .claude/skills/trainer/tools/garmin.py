"""Parse Garmin Connect CSV exports into trainer events (pure, side-effect-free).

Garmin Connect exports one CSV per metric (Sleep, Steps, Readiness); this module
turns such a file into a list of validated event dicts tagged
``source: "garmin"``. It performs no log I/O and no dedup — callers (``log.py``'s
``import`` subcommand) own appending and idempotency. The column->field mapping
lives in :data:`_GARMIN_METRICS` and is the single place to correct when a real
export's headers differ from the documented ones below.

Format assumption (stated so a wrong guess is a one-line table edit, not a
rewrite): Garmin Connect's web "Export CSV" is *per-metric* — one metric page,
one CSV — so one file == one metric, detected from its header row. Assumed
documented columns:

- **Sleep**   — ``Date``, ``Total Sleep`` (a duration like ``7h 32m`` or
  ``7:32``), optional ``Sleep Score`` (0-100, mapped to ``quality`` 1-5).
- **Steps**   — ``Date``, ``Actual`` (step count; some exports label it ``Steps``).
- **Readiness** — ``Date``, ``Score`` (Training Readiness / Body Battery 0-100,
  mapped to a ``recovery`` event's ``readiness``).

``Date`` is assumed ``YYYY-MM-DD``; ``YYYY-MM-DD HH:MM:SS`` is tolerated by taking
the first 10 chars. Emitted events get ``ts`` at local noon (``T12:00:00``) — a
neutral within-day time that keeps date-range filters and the ``(type, date)``
dedup key unambiguous without implying a clock time the day-granular export never
gave us.
"""

from __future__ import annotations

import csv
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from tools.schema import Event, EventType, validate_event


class GarminParseError(Exception):
    """Raised when an export file is missing, unreadable, or unrecognizable."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse_garmin_export(path: Path, *, source: str = "garmin") -> list[Event]:
    """Read one Garmin per-metric CSV and return validated events (source-tagged).

    Pure w.r.t. the log: reads the CSV file only, appends nothing. Detects the
    metric from the header row via :data:`_GARMIN_METRICS`, injects ``source``
    into every event, and validates each against the schema so a malformed export
    fails *here*, before any append. Rows with an empty/blank value cell are
    skipped (Garmin pads missing days). Raises :class:`GarminParseError` on a
    missing file, empty file, headers matching no known metric, or an
    unparseable/out-of-range cell.
    """
    rows, headers = _read_csv(path)
    spec = _detect_metric(headers)
    events: list[Event] = []
    for row in rows:
        norm = {_norm_header(k): (v or "") for k, v in row.items()}
        if _row_is_blank(norm, spec):
            continue
        ev = spec.build(norm, spec)
        ev["source"] = source
        try:
            events.append(validate_event(ev))
        except Exception as exc:  # SchemaError et al. -> uniform CLI-friendly error
            raise GarminParseError(
                f"{path}: invalid {spec.etype} row {row!r}: {exc}"
            ) from exc
    return events


# ---------------------------------------------------------------------------
# Mapping table — EDIT HERE when a real Garmin export's headers differ.
# ---------------------------------------------------------------------------
# Each metric declares:
#   date_aliases:  candidate column names for the date (first match wins),
#   value_aliases: candidate names for the required *value* column,
#   build:         pure fn(norm_row, spec) -> event dict (``source`` added by caller).
# Header matching is case-insensitive and whitespace-trimmed (see ``_norm_header``).


@dataclass(frozen=True)
class _MetricSpec:
    etype: EventType
    date_aliases: tuple[str, ...]
    value_aliases: tuple[str, ...]
    build: Callable[[dict[str, str], _MetricSpec], dict[str, Any]]


def _build_sleep(row: dict[str, str], spec: _MetricSpec) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "type": "sleep",
        "ts": _noon(_row_date(row, spec)),
        "hours": _parse_duration_h(_row_value(row, spec)),
    }
    score = _row_opt(row, ("Sleep Score",))
    if score:
        ev["quality"] = _score_to_quality(_parse_int(score))
    return ev


def _build_steps(row: dict[str, str], spec: _MetricSpec) -> dict[str, Any]:
    return {
        "type": "steps",
        "ts": _noon(_row_date(row, spec)),
        "count": _parse_int(_row_value(row, spec)),
    }


def _build_readiness(row: dict[str, str], spec: _MetricSpec) -> dict[str, Any]:
    return {
        "type": "recovery",
        "ts": _noon(_row_date(row, spec)),
        "readiness": _parse_int(_row_value(row, spec)),
    }


_GARMIN_METRICS: tuple[_MetricSpec, ...] = (
    _MetricSpec("sleep", ("Date",), ("Total Sleep", "Sleep Duration"), _build_sleep),
    _MetricSpec("steps", ("Date",), ("Actual", "Steps"), _build_steps),
    _MetricSpec(
        "recovery",
        ("Date",),
        ("Score", "Readiness", "Training Readiness"),
        _build_readiness,
    ),
)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _read_csv(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    """Read the CSV into row dicts + header list; raise on missing/empty file."""
    if not path.exists():
        raise GarminParseError(f"file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GarminParseError(f"cannot read {path}: {exc}") from exc
    reader = csv.DictReader(text.splitlines())
    headers = reader.fieldnames
    if not headers:
        raise GarminParseError(f"{path}: empty file (no header row)")
    rows = list(reader)
    return rows, list(headers)


def _detect_metric(headers: list[str]) -> _MetricSpec:
    """Pick the metric whose date + value columns are both present in ``headers``."""
    present = {_norm_header(h) for h in headers}
    for spec in _GARMIN_METRICS:
        has_date = any(_norm_header(a) in present for a in spec.date_aliases)
        has_value = any(_norm_header(a) in present for a in spec.value_aliases)
        if has_date and has_value:
            return spec
    raise GarminParseError(
        f"unrecognized Garmin export; headers {headers!r} match no known metric "
        f"(edit _GARMIN_METRICS to add/correct column names)"
    )


def _norm_header(name: str) -> str:
    return name.strip().lower()


def _lookup(row: dict[str, str], aliases: tuple[str, ...]) -> str | None:
    """First present value among ``aliases`` (header-normalized), else ``None``."""
    for alias in aliases:
        key = _norm_header(alias)
        if key in row:
            return row[key]
    return None


def _row_date(row: dict[str, str], spec: _MetricSpec) -> str:
    raw = _lookup(row, spec.date_aliases)
    if raw is None or not raw.strip():
        raise GarminParseError(f"missing date in row {row!r}")
    day = raw.strip()[:10]
    if not _is_iso_date(day):
        raise GarminParseError(f"unparseable date {raw!r}")
    return day


def _row_value(row: dict[str, str], spec: _MetricSpec) -> str:
    raw = _lookup(row, spec.value_aliases)
    if raw is None:
        raise GarminParseError(f"missing value column for {spec.etype} in row {row!r}")
    return raw


def _row_opt(row: dict[str, str], aliases: tuple[str, ...]) -> str | None:
    raw = _lookup(row, aliases)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def _row_is_blank(row: dict[str, str], spec: _MetricSpec) -> bool:
    """A padded/missing day: the value cell is absent or whitespace-only."""
    raw = _lookup(row, spec.value_aliases)
    return raw is None or not raw.strip()


def _is_iso_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        return False


def _parse_duration_h(text: str) -> float:
    """Parse a Garmin sleep duration to hours: ``7h 32m`` / ``7:32`` / bare hours."""
    raw = text.strip()
    if not raw:
        raise GarminParseError("empty duration")
    lowered = raw.lower()
    hours = 0.0
    if "h" in lowered or "m" in lowered:
        hours = _parse_hm_letters(lowered, raw)
    elif ":" in raw:
        hours = _parse_hm_colon(raw)
    else:
        try:
            hours = float(raw)
        except ValueError as exc:
            raise GarminParseError(f"unparseable duration {text!r}") from exc
    return round(hours, 2)


def _parse_hm_letters(lowered: str, original: str) -> float:
    """Parse ``7h 32m`` / ``7h`` / ``32m`` forms into hours."""
    h_part = 0.0
    m_part = 0.0
    token = ""
    try:
        for ch in lowered:
            if ch.isdigit() or ch == ".":
                token += ch
            elif ch == "h":
                h_part = float(token) if token else 0.0
                token = ""
            elif ch == "m":
                m_part = float(token) if token else 0.0
                token = ""
            elif ch.isspace():
                continue
            else:
                raise ValueError(ch)
    except ValueError as exc:
        raise GarminParseError(f"unparseable duration {original!r}") from exc
    return h_part + m_part / 60.0


def _parse_hm_colon(raw: str) -> float:
    """Parse ``7:32`` (hours:minutes) into hours."""
    parts = raw.split(":")
    if len(parts) != 2:
        raise GarminParseError(f"unparseable duration {raw!r}")
    try:
        h = float(parts[0])
        m = float(parts[1])
    except ValueError as exc:
        raise GarminParseError(f"unparseable duration {raw!r}") from exc
    return h + m / 60.0


def _parse_int(text: str) -> int:
    raw = text.strip().replace(",", "")
    try:
        return int(round(float(raw)))
    except ValueError as exc:
        raise GarminParseError(f"unparseable number {text!r}") from exc


def _score_to_quality(score: int) -> int:
    """Map a Garmin 0-100 sleep score to a 1-5 subjective quality (clamped)."""
    return max(1, min(5, round(score / 20)))


def _noon(date_iso: str) -> str:
    return f"{date_iso}T12:00:00"
