"""Parse Garmin Connect CSV exports into trainer events (pure, side-effect-free).

Garmin Connect exports one CSV per metric (Sleep, Steps, Readiness); this module
turns such a file into a list of validated event dicts tagged
``source: "garmin"``. It performs no log I/O and no dedup — callers (``log.py``'s
``import`` subcommand) own appending and idempotency. The column->field mapping
lives in :data:`_GARMIN_METRICS` and is the single place to correct when a real
export's headers differ from the documented ones below.

Format reality (verified against real Garmin Connect web exports, 2026-07-12;
files start with a UTF-8 BOM and use ``--`` for missing values):

- **Activities** — ``Activity Type``, ``Date`` (``YYYY-MM-DD HH:MM:SS`` start
  time), ``Time`` (``H:MM:SS`` duration) → one ``workout`` event per row with
  the real start ``ts``; the activity type folds through
  ``schema.normalize_kind`` (``Running`` → ``run`` …). VERIFIED against a real
  export.
- **Steps**   — an *unnamed* date column (``MM/DD/YYYY``) + ``Actual``
  (``Date``/``Steps`` also accepted). VERIFIED — but the report exported at a
  1-year zoom is *weekly totals*; uniform 7-day date spacing is detected and
  rejected (re-export at a daily zoom, e.g. the 7-day view).
- **Sleep**   — VERIFIED daily export: the date column is named after the
  report zoom (``Sleep Score 4 Weeks`` …) so the FIRST column is the date
  fallback (``"*"`` alias); ``Duration`` (``6h 6min``; ``Total Sleep``/``Sleep
  Duration``/``7:32`` also accepted) → ``hours``; ``Score`` (0-100; ``Sleep
  Score`` too) → raw ``score`` + derived ``quality`` 1-5; ``Bedtime``/``Wake
  Time`` (``1:26 AM``) → 24-hour ``bedtime``/``wake_time``. Each row ALSO
  emits a companion ``recovery`` event from the overnight health columns —
  ``HRV Status`` → ``hrv``, ``Resting Heart Rate`` → ``rhr``, ``Body
  Battery`` → ``body_battery`` — when numeric (word values like ``Balanced``
  are skipped, not errors). Not-worn days are all-``--`` rows and are
  skipped. The 1-year report export instead carries ``Avg Score/Avg
  Duration/...`` weekly averages — any non-activity file with ``Avg *``
  headers is rejected with a re-export hint.
- **Readiness** — ``Date`` + ``Score``/``Readiness``/``Training Readiness``
  (0-100) → a ``recovery`` event's ``readiness``. UNVERIFIED against a real
  file.

Dates are normalized to ISO (``YYYY-MM-DD`` and ``MM/DD/YYYY`` accepted).
Day-granular events (sleep/steps/readiness) get ``ts`` at local noon
(``T12:00:00``) — a neutral within-day time that keeps date-range filters and
the ``(type, date)`` dedup key unambiguous; workouts keep their real start time.
"""

from __future__ import annotations

import csv
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tools.schema import Event, EventType, normalize_kind, validate_event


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
    if not _is_activities(headers):
        # Activities legitimately carry Avg HR/Avg Speed columns; in any other
        # file an "Avg ..." header means a weekly-aggregate report export —
        # checked before metric detection so the aggregate hint wins over a
        # generic unrecognized-headers error.
        _reject_aggregate_headers(path, headers)
    spec = _detect_metric(headers)
    events: list[Event] = []
    for row in rows:
        norm = {_norm_header(k): (v or "") for k, v in row.items()}
        if _row_is_blank(norm, spec):
            continue
        built = spec.build(norm, spec)
        for ev in built if isinstance(built, list) else [built]:
            ev["source"] = source
            try:
                events.append(validate_event(ev))
            except Exception as exc:  # SchemaError et al. -> CLI-friendly error
                raise GarminParseError(
                    f"{path}: invalid {spec.etype} row {row!r}: {exc}"
                ) from exc
    if spec.etype == "steps":
        _reject_weekly_spacing(path, events)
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
    build: Callable[
        [dict[str, str], _MetricSpec], dict[str, Any] | list[dict[str, Any]]
    ]


def _build_sleep(row: dict[str, str], spec: _MetricSpec) -> list[dict[str, Any]]:
    """One daily sleep row -> a sleep event + a companion recovery event.

    The real daily sleep export carries overnight health columns (HRV, resting
    HR, Body Battery) that belong on a ``recovery`` event, not on ``sleep`` —
    emit both so nothing valuable is dropped. The companion is only emitted
    when at least one of its fields is present and numeric (``HRV Status`` can
    be the word "Balanced" on some devices — skipped, not an error).
    """
    ts = _noon(_row_date(row, spec))
    sleep_ev: dict[str, Any] = {
        "type": "sleep",
        "ts": ts,
        "hours": _parse_duration_h(_row_value(row, spec)),
    }
    score = _parse_int_opt(_row_opt(row, ("Sleep Score", "Score")))
    if score is not None:
        sleep_ev["score"] = score
        sleep_ev["quality"] = _score_to_quality(score)
    bedtime = _parse_clock_opt(_row_opt(row, ("Bedtime",)))
    if bedtime is not None:
        sleep_ev["bedtime"] = bedtime
    wake = _parse_clock_opt(_row_opt(row, ("Wake Time",)))
    if wake is not None:
        sleep_ev["wake_time"] = wake

    recovery_ev: dict[str, Any] = {"type": "recovery", "ts": ts}
    for field_name, aliases in (
        ("hrv", ("HRV Status", "HRV")),
        ("rhr", ("Resting Heart Rate", "RHR")),
        ("body_battery", ("Body Battery",)),
    ):
        value = _parse_int_opt(_row_opt(row, aliases))
        if value is not None:
            recovery_ev[field_name] = value

    if len(recovery_ev) > 2:  # more than the type+ts envelope
        return [sleep_ev, recovery_ev]
    return [sleep_ev]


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


def _build_workout(row: dict[str, str], spec: _MetricSpec) -> dict[str, Any]:
    kind, _known = normalize_kind(_row_value(row, spec))
    duration = _row_opt(row, ("Time", "Elapsed Time"))
    if duration is None:
        raise GarminParseError(f"activity row missing duration (Time): {row!r}")
    return {
        "type": "workout",
        "ts": _row_ts(row, spec),  # real start time, not noon
        "kind": kind,
        "duration_min": _parse_hms_minutes(duration),
    }


# Activities first: its header set also contains "Date", so it must win
# detection before the day-granular metrics get a chance to mismatch.
_GARMIN_METRICS: tuple[_MetricSpec, ...] = (
    _MetricSpec("workout", ("Date",), ("Activity Type",), _build_workout),
    # Sleep: the real daily export names its date column after the report zoom
    # ("Sleep Score 4 Weeks", ...), so "*" falls back to the FIRST column; the
    # duration column is plain "Duration" there.
    _MetricSpec(
        "sleep",
        ("Date", "*"),
        ("Total Sleep", "Sleep Duration", "Duration"),
        _build_sleep,
    ),
    # Steps: the real export's date column is UNNAMED (empty header) with
    # MM/DD/YYYY values; "Date" kept as a fallback alias.
    _MetricSpec("steps", ("Date", ""), ("Actual", "Steps"), _build_steps),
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
        # utf-8-sig: real Garmin exports open with a UTF-8 BOM that would
        # otherwise glue itself onto the first header name.
        text = path.read_text(encoding="utf-8-sig")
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
        has_date = any(
            a == "*" or _norm_header(a) in present for a in spec.date_aliases
        )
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
    """First present value among ``aliases`` (header-normalized), else ``None``.

    The sentinel alias ``"*"`` matches the FIRST column, whatever its name —
    for exports whose date-column header varies with the report zoom.
    """
    for alias in aliases:
        if alias == "*":
            if row:
                return next(iter(row.values()))
            continue
        key = _norm_header(alias)
        if key in row:
            return row[key]
    return None


def _row_date(row: dict[str, str], spec: _MetricSpec) -> str:
    raw = _lookup(row, spec.date_aliases)
    if raw is None or not raw.strip():
        raise GarminParseError(f"missing date in row {row!r}")
    return _to_iso_date(raw)


def _row_ts(row: dict[str, str], spec: _MetricSpec) -> str:
    """Full ISO timestamp from a ``YYYY-MM-DD HH:MM:SS`` cell (activities)."""
    raw = _lookup(row, spec.date_aliases)
    if raw is None or not raw.strip():
        raise GarminParseError(f"missing date in row {row!r}")
    try:
        return datetime.fromisoformat(raw.strip().replace(" ", "T")).isoformat(
            timespec="seconds"
        )
    except ValueError:
        # Date-only cell (e.g. a manually created activity) -> neutral noon.
        return _noon(_to_iso_date(raw))


def _to_iso_date(raw: str) -> str:
    """Normalize a date cell to ISO: accepts ISO (date/datetime) and MM/DD/YYYY."""
    day = raw.strip()[:10]
    if _is_iso_date(day):
        return day
    try:
        return datetime.strptime(day, "%m/%d/%Y").date().isoformat()
    except ValueError as exc:
        raise GarminParseError(f"unparseable date {raw!r}") from exc


def _row_value(row: dict[str, str], spec: _MetricSpec) -> str:
    raw = _lookup(row, spec.value_aliases)
    if raw is None:
        raise GarminParseError(f"missing value column for {spec.etype} in row {row!r}")
    return raw


def _row_opt(row: dict[str, str], aliases: tuple[str, ...]) -> str | None:
    raw = _lookup(row, aliases)
    if raw is None or _is_missing(raw):
        return None
    return raw.strip()


def _row_is_blank(row: dict[str, str], spec: _MetricSpec) -> bool:
    """A padded/missing day: the value cell is absent, blank, or Garmin's ``--``."""
    raw = _lookup(row, spec.value_aliases)
    return raw is None or _is_missing(raw)


def _is_missing(raw: str) -> bool:
    """Garmin writes ``--`` for missing values; treat it like an empty cell."""
    stripped = raw.strip()
    return not stripped or stripped == "--"


def _is_activities(headers: list[str]) -> bool:
    return "activity type" in {_norm_header(h) for h in headers}


def _reject_aggregate_headers(path: Path, headers: list[str]) -> None:
    """Refuse weekly/monthly report exports (``Avg Score``, ``Avg Duration`` …).

    The Reports pages export whatever the current zoom shows: a 1-year range
    yields weekly *averages*, which cannot honestly become daily events.
    """
    avg = [h for h in headers if _norm_header(h).startswith("avg ")]
    if avg:
        raise GarminParseError(
            f"{path}: aggregate report export (headers {avg!r}) — these are "
            f"weekly/monthly averages, not daily rows. Re-export with the "
            f"report range set to a daily zoom (e.g. the 7-day view)."
        )


def _reject_weekly_spacing(path: Path, events: list[Event]) -> None:
    """Refuse a steps export whose rows are uniformly 7 days apart.

    The weekly-totals export is column-identical to the daily one; the only
    reliable tell is the date spacing (>= 2 rows, every gap exactly 7 days).
    """
    days = sorted(date.fromisoformat(ev["ts"][:10]) for ev in events)
    if len(days) < 2:
        return
    gaps = {(b - a).days for a, b in zip(days, days[1:], strict=False)}
    if gaps == {7}:
        raise GarminParseError(
            f"{path}: rows are uniformly 7 days apart — this is a weekly-totals "
            f"report export, not daily counts. Re-export with the report range "
            f"set to a daily zoom (e.g. the 7-day view)."
        )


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


def _parse_hms_minutes(text: str) -> float:
    """Parse an activity duration ``H:MM:SS`` (or ``H:MM``) into minutes."""
    parts = text.strip().split(":")
    if len(parts) not in (2, 3) or not all(p.strip().isdigit() for p in parts):
        raise GarminParseError(f"unparseable activity duration {text!r}")
    nums = [int(p) for p in parts]
    h, m, s = (nums[0], nums[1], nums[2]) if len(nums) == 3 else (nums[0], nums[1], 0)
    return round(h * 60 + m + s / 60.0, 2)


def _parse_hm_letters(lowered: str, original: str) -> float:
    """Parse ``7h 32m`` / ``6h 29min`` / ``7h`` / ``32m`` forms into hours."""
    # Real exports write minutes as "min"; fold to the single-letter unit the
    # char-walk below understands ("mins" degrades to "ms" and fails loudly).
    lowered = lowered.replace("min", "m")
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


def _parse_int_opt(text: str | None) -> int | None:
    """Best-effort int for optional cells: ``None`` for missing or non-numeric.

    Unlike :func:`_parse_int` this never raises — some optional columns carry
    words instead of numbers on other devices/locales (e.g. ``HRV Status:
    Balanced``), and dropping them beats aborting the whole import.
    """
    if text is None:
        return None
    try:
        return int(round(float(text.strip().replace(",", ""))))
    except ValueError:
        return None


def _parse_clock_opt(text: str | None) -> str | None:
    """Parse a Garmin clock cell like ``1:26 AM`` to 24-hour ``HH:MM``.

    Returns ``None`` for missing/unparseable cells (optional field — never
    aborts the import).
    """
    if text is None:
        return None
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            return datetime.strptime(text.strip(), fmt).strftime("%H:%M")
        except ValueError:
            continue
    return None


def _score_to_quality(score: int) -> int:
    """Map a Garmin 0-100 sleep score to a 1-5 subjective quality (clamped)."""
    return max(1, min(5, round(score / 20)))


def _noon(date_iso: str) -> str:
    return f"{date_iso}T12:00:00"
