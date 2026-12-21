"""Shared event/log schema for the trainer agent.

The durable history lives in ``log.jsonl`` under the data home (``~/.trainer``
by default; see :mod:`tools.paths`) as an append-only stream of JSON objects
(one per line). Every event shares a small common envelope
(``ts`` + ``type``) and carries type-specific fields. This module is the single
source of truth for what a valid event looks like; tools import from here so the
log format never drifts between writer and reader.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict, get_args

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------

EventType = Literal[
    "weight",
    "waist",
    "workout",
    "meal",
    "sleep",
    "steps",
    "recovery",
    "adherence",
    "note",
]

EVENT_TYPES: tuple[EventType, ...] = get_args(EventType)

# Canonical workout kinds and the aliases we fold into them. This is the single
# source of truth for workout vocabulary. Normalization is opt-in, not part of
# this module's write path: ``new_event``/``validate_event`` accept ``kind`` as
# given and never call ``normalize_kind`` themselves. Today the only caller is
# the CLI ``log add`` boundary (``log.py._cmd_add``), which normalizes before
# building the event; callers going through ``new_event``/``log_event``
# directly, or reading historical rows, get whatever string was written.
# Matching is case-insensitive (see ``normalize_kind``); unknown kinds are
# accepted as-is.
CANONICAL_KINDS: frozenset[str] = frozenset(
    {"strength", "run", "cycling", "yoga", "swim", "mobility", "dance"}
)

WORKOUT_KIND_ALIASES: dict[str, str] = {
    "bike": "cycling",
    "calisthenics": "strength",
    "core": "strength",
    "jog": "run",
    # Garmin Connect activity types (verified against a real Activities.csv
    # export, 2026-07-12) fold onto the same canonical kinds.
    "running": "run",
    "trail running": "run",
    "treadmill running": "run",
    "indoor cycling": "cycling",
    "road cycling": "cycling",
    "strength training": "strength",
    "swimming": "swim",
    "lap swimming": "swim",
    "open water swimming": "swim",
}


class BaseEvent(TypedDict):
    """Common envelope shared by every logged event."""

    ts: str  # ISO-8601 timestamp, e.g. "2026-06-06T07:30:00"
    type: EventType


class WeightEvent(BaseEvent):
    kg: float


class WaistEvent(BaseEvent):
    cm: float  # waist circumference at the navel, morning, relaxed exhale
    notes: NotRequired[str]


class WorkoutEvent(BaseEvent):
    kind: str  # e.g. "strength", "run", "mobility"
    duration_min: float  # elapsed time (kept for back-compat; can be inflated
    #                      when tracking wasn't stopped — prefer moving_min)
    moving_min: NotRequired[float]  # device moving time — the honest load number
    distance_km: NotRequired[float]
    avg_hr: NotRequired[int]  # session average heart rate, bpm
    avg_cadence_spm: NotRequired[int]  # running cadence, steps/min (runs only)
    kcal: NotRequired[int]  # device-estimated active calories
    notes: NotRequired[str]
    source: NotRequired[str]  # provenance, e.g. "manual", "garmin"


class MealEvent(BaseEvent):
    kcal: float
    protein_g: float
    notes: NotRequired[str]
    estimated: NotRequired[bool]  # True when kcal/protein are eyeballed, not measured


class SleepEvent(BaseEvent):
    hours: float
    quality: NotRequired[int]  # 1-5 subjective
    score: NotRequired[int]  # 0-100 raw device sleep score (e.g. Garmin)
    bedtime: NotRequired[str]  # 24-hour "HH:MM" ("01:26" = after midnight)
    wake_time: NotRequired[str]  # 24-hour "HH:MM"
    deep_min: NotRequired[int]  # device sleep-stage minutes
    rem_min: NotRequired[int]
    light_min: NotRequired[int]
    awake_min: NotRequired[int]
    source: NotRequired[str]  # provenance, e.g. "manual", "garmin"


class StepsEvent(BaseEvent):
    count: int
    source: NotRequired[str]  # provenance, e.g. "manual", "garmin"


class RecoveryEvent(BaseEvent):
    # All optional, but at least one must be present (see _FIELD_SPECS).
    soreness: NotRequired[int]  # 1-5
    stress: NotRequired[int]  # 1-5
    readiness: NotRequired[int]  # 0-100 (e.g. a Garmin/whoop readiness score)
    hrv: NotRequired[int]  # overnight HRV, ms (device-reported)
    rhr: NotRequired[int]  # resting heart rate, bpm
    body_battery: NotRequired[int]  # 0-100 (Garmin Body Battery)
    stress_avg: NotRequired[int]  # 0-100 all-day average stress (Garmin)
    notes: NotRequired[str]
    source: NotRequired[str]  # provenance, e.g. "manual", "garmin"


class AdherenceEvent(BaseEvent):
    status: str  # "on-plan" | "over" | "under"
    notes: NotRequired[str]


class NoteEvent(BaseEvent):
    text: str


Event = (
    WeightEvent
    | WaistEvent
    | WorkoutEvent
    | MealEvent
    | SleepEvent
    | StepsEvent
    | RecoveryEvent
    | AdherenceEvent
    | NoteEvent
)


class SchemaError(ValueError):
    """Raised when an event fails validation."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_event(obj: Any) -> Event:
    """Validate a decoded JSON object and return it as a typed event.

    Raises :class:`SchemaError` on any structural, type, or value problem. This
    is the single gate every writer must pass through so malformed events never
    reach the append-only log.
    """
    if not isinstance(obj, dict):
        raise SchemaError(f"event must be an object, got {type(obj).__name__}")

    etype = obj.get("type")
    if etype not in EVENT_TYPES:
        raise SchemaError(f"unknown or missing event type: {etype!r}")

    _require_timestamp(obj.get("ts"))

    spec = _FIELD_SPECS[etype]
    for name, expected in spec.required.items():
        _require_field(obj, name, expected, etype)
    for name, expected in spec.optional.items():
        if name in obj:
            _check_type(obj[name], name, expected, etype)

    allowed = {"ts", "type", *spec.required.keys(), *spec.optional.keys()}
    extra = set(obj.keys()) - allowed
    if extra:
        raise SchemaError(f"unexpected field(s) for {etype}: {sorted(extra)}")

    if spec.require_any and not (spec.require_any & obj.keys()):
        wanted = sorted(spec.require_any)
        raise SchemaError(
            f"{etype} event needs at least one of: {wanted}"
        )

    # Value constraints run last, on fields that already passed the type gate.
    # Required fields are guaranteed present here; optionals are checked only when set.
    for name, check in spec.constraints.items():
        if name in obj:
            problem = check(obj[name])
            if problem is not None:
                raise SchemaError(f"{etype}.{name} {problem}")

    return obj  # type: ignore[return-value]


def new_event(etype: EventType, ts: str | None = None, **fields: Any) -> Event:
    """Build and validate a new event, defaulting ``ts`` to now (local)."""
    if etype not in EVENT_TYPES:
        raise SchemaError(f"unknown event type: {etype!r}")
    payload: dict[str, Any] = {
        "ts": ts if ts is not None else datetime.now().isoformat(timespec="seconds"),
        "type": etype,
        **fields,
    }
    return validate_event(payload)


def event_field_names(etype: EventType) -> tuple[str, ...]:
    """Payload fields of ``etype`` (required first), without ``ts``/``type``."""
    spec = _FIELD_SPECS[etype]
    return (*spec.required, *spec.optional)


def normalize_kind(raw: str) -> tuple[str, bool]:
    """Fold a workout ``kind`` to its canonical form.

    Matching is case-insensitive and ignores surrounding whitespace. Returns
    ``(canonical_kind, True)`` when ``raw`` is a known alias or canonical kind,
    and ``(raw, False)`` — the original string, untouched — when it is unknown.
    Pure and silent: callers decide whether an unknown kind deserves a warning.
    """
    key = raw.strip().lower()
    if key in WORKOUT_KIND_ALIASES:
        return WORKOUT_KIND_ALIASES[key], True
    if key in CANONICAL_KINDS:
        return key, True
    return raw, False


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

# Per-type required vs optional fields, each mapping field -> accepted python
# type(s). bool is excluded from int/float because ``isinstance(True, int)`` is
# True in Python and we don't want flags silently passing as numbers; a field
# that genuinely wants a bool (e.g. meal.estimated) declares ``bool`` explicitly.
# Optional fields, when present, are still type-checked; unknown fields are still
# rejected. ``require_any`` (used by ``recovery``) demands at least one of the
# listed fields so an otherwise all-optional event can't be logged empty.
# ``constraints`` maps a field to a :data:`Validator` enforcing value-level rules
# (ranges, enums); it runs after the type gate, so validators may assume the
# value already has the right python type.
TypeSpec = type | tuple[type, ...]

# A validator receives an already-type-checked value and returns ``None`` if it
# is acceptable, or a short message fragment (e.g. "must be between 1 and 5")
# that is appended after "<etype>.<field> " to form the SchemaError message.
Validator = Callable[[Any], str | None]


@dataclass(frozen=True)
class _FieldSpec:
    required: dict[str, TypeSpec]
    optional: dict[str, TypeSpec] = field(default_factory=dict)
    require_any: frozenset[str] = frozenset()
    constraints: dict[str, Validator] = field(default_factory=dict)


def _in_range(lo: int, hi: int) -> Validator:
    """A validator asserting ``lo <= value <= hi`` (inclusive)."""

    def check(value: Any) -> str | None:
        if not (lo <= value <= hi):
            return f"must be between {lo} and {hi}"
        return None

    return check


def _one_of(*allowed: str) -> Validator:
    """A validator asserting ``value`` is one of ``allowed``."""

    def check(value: Any) -> str | None:
        if value not in allowed:
            return f"must be one of {list(allowed)}"
        return None

    return check


def _require_finite(value: Any) -> str | None:
    """Reject non-finite floats (NaN / ±Infinity).

    ``json.loads`` parses the bare literals ``NaN``/``Infinity`` into floats,
    so without this guard they slip through the numeric validators and land in
    the append-only log, permanently poisoning every downstream average / EMA /
    TDEE (they all collapse to ``nan``).
    """
    if isinstance(value, float) and not math.isfinite(value):
        return "must be a finite number"
    return None


def _non_negative(value: Any) -> str | None:
    """A validator asserting ``value`` is finite and ``>= 0`` (no upper bound)."""
    if (err := _require_finite(value)) is not None:
        return err
    if value < 0:
        return "must be >= 0"
    return None


def _strictly_positive(value: Any) -> str | None:
    """A validator asserting ``value`` is finite and strictly ``> 0``.

    Used for quantities where 0 is physically impossible and would corrupt
    downstream trends (e.g. a ``weight.kg`` of 0 poisons the EMA weight trend
    and the observed-TDEE derivation).
    """
    if (err := _require_finite(value)) is not None:
        return err
    if value <= 0:
        return "must be > 0"
    return None


def _hhmm(value: Any) -> str | None:
    """A validator asserting a 24-hour ``HH:MM`` clock-time string."""
    try:
        datetime.strptime(value, "%H:%M")
    except (ValueError, TypeError):
        return "must be a 24-hour HH:MM time, e.g. '23:55' or '01:26'"
    return None


_ONE_TO_FIVE = _in_range(1, 5)

_FIELD_SPECS: dict[EventType, _FieldSpec] = {
    "weight": _FieldSpec(
        required={"kg": float}, constraints={"kg": _strictly_positive}
    ),
    "waist": _FieldSpec(
        required={"cm": float},
        optional={"notes": str},
        constraints={"cm": _in_range(40, 200)},
    ),
    "workout": _FieldSpec(
        required={"kind": str, "duration_min": float},
        optional={
            "moving_min": float,
            "distance_km": float,
            "avg_hr": int,
            "avg_cadence_spm": int,
            "kcal": int,
            "notes": str,
            "source": str,
        },
        constraints={
            "duration_min": _non_negative,
            "moving_min": _non_negative,
            "distance_km": _non_negative,
            "avg_hr": _in_range(25, 250),
            "avg_cadence_spm": _in_range(60, 260),
            "kcal": _in_range(0, 10000),
        },
    ),
    "meal": _FieldSpec(
        required={"kcal": float, "protein_g": float},
        optional={"notes": str, "estimated": bool},
        constraints={"kcal": _non_negative, "protein_g": _non_negative},
    ),
    "sleep": _FieldSpec(
        required={"hours": float},
        optional={
            "quality": int,
            "score": int,
            "bedtime": str,
            "wake_time": str,
            "deep_min": int,
            "rem_min": int,
            "light_min": int,
            "awake_min": int,
            "source": str,
        },
        constraints={
            "quality": _ONE_TO_FIVE,
            "hours": _non_negative,
            "score": _in_range(0, 100),
            "bedtime": _hhmm,
            "wake_time": _hhmm,
            "deep_min": _in_range(0, 1440),
            "rem_min": _in_range(0, 1440),
            "light_min": _in_range(0, 1440),
            "awake_min": _in_range(0, 1440),
        },
    ),
    "steps": _FieldSpec(
        required={"count": int},
        optional={"source": str},
        constraints={"count": _non_negative},
    ),
    "recovery": _FieldSpec(
        required={},
        optional={
            "soreness": int,
            "stress": int,
            "readiness": int,
            "hrv": int,
            "rhr": int,
            "body_battery": int,
            "stress_avg": int,
            "notes": str,
            "source": str,
        },
        require_any=frozenset(
            {
                "soreness",
                "stress",
                "readiness",
                "hrv",
                "rhr",
                "body_battery",
                "stress_avg",
                "notes",
            }
        ),
        constraints={
            "soreness": _ONE_TO_FIVE,
            "stress": _ONE_TO_FIVE,
            "readiness": _in_range(0, 100),
            "hrv": _in_range(1, 300),
            "rhr": _in_range(20, 150),
            "body_battery": _in_range(0, 100),
            "stress_avg": _in_range(0, 100),
        },
    ),
    "adherence": _FieldSpec(
        required={"status": str},
        optional={"notes": str},
        constraints={"status": _one_of("on-plan", "over", "under")},
    ),
    "note": _FieldSpec(required={"text": str}),
}


def _require_timestamp(ts: Any) -> None:
    if not isinstance(ts, str):
        raise SchemaError("'ts' must be an ISO-8601 string")
    try:
        datetime.fromisoformat(ts)
    except ValueError as exc:
        raise SchemaError(f"'ts' is not a valid ISO-8601 timestamp: {ts!r}") from exc


def _require_field(
    obj: dict[str, Any],
    name: str,
    expected: TypeSpec,
    etype: EventType,
) -> None:
    if name not in obj:
        raise SchemaError(f"{etype} event missing required field '{name}'")
    _check_type(obj[name], name, expected, etype)


def _check_type(
    value: Any,
    name: str,
    expected: TypeSpec,
    etype: EventType,
) -> None:
    # A field that expects a bool must get exactly a bool (and nothing else does).
    if expected is bool:
        if not isinstance(value, bool):
            raise SchemaError(
                f"{etype}.{name} must be bool, got {type(value).__name__}"
            )
        return
    # Everywhere else bool is rejected: isinstance(True, int) is True in Python
    # and we don't want flags silently passing as numbers.
    if isinstance(value, bool):
        raise SchemaError(f"{etype}.{name} must not be a bool")
    # Accept ints where a float is expected (JSON has no float/int distinction
    # for whole numbers), but never the reverse.
    if expected is float and isinstance(value, int):
        return
    if not isinstance(value, expected):
        tname = _type_name(expected)
        raise SchemaError(
            f"{etype}.{name} must be {tname}, got {type(value).__name__}"
        )


def _type_name(expected: TypeSpec) -> str:
    if isinstance(expected, tuple):
        return " or ".join(t.__name__ for t in expected)
    return expected.__name__
