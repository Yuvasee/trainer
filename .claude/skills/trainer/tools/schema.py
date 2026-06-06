"""Shared event/log schema for the trainer agent.

The durable history lives in ``log.jsonl`` under the data home (``~/.trainer``
by default; see :mod:`tools.paths`) as an append-only stream of JSON objects
(one per line). Every event shares a small common envelope
(``ts`` + ``type``) and carries type-specific fields. This module is the single
source of truth for what a valid event looks like; tools import from here so the
log format never drifts between writer and reader.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict, get_args

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------

EventType = Literal[
    "weight",
    "workout",
    "meal",
    "sleep",
    "steps",
    "recovery",
    "note",
]

EVENT_TYPES: tuple[EventType, ...] = get_args(EventType)


class BaseEvent(TypedDict):
    """Common envelope shared by every logged event."""

    ts: str  # ISO-8601 timestamp, e.g. "2026-06-06T07:30:00"
    type: EventType


class WeightEvent(BaseEvent):
    kg: float


class WorkoutEvent(BaseEvent):
    kind: str  # e.g. "strength", "run", "mobility"
    duration_min: float
    notes: NotRequired[str]


class MealEvent(BaseEvent):
    kcal: float
    protein_g: float
    notes: NotRequired[str]


class SleepEvent(BaseEvent):
    hours: float
    quality: NotRequired[int]  # 1-5 subjective


class StepsEvent(BaseEvent):
    count: int


class RecoveryEvent(BaseEvent):
    # All optional, but at least one must be present (see _FIELD_SPECS).
    soreness: NotRequired[int]  # 1-5
    stress: NotRequired[int]  # 1-5
    notes: NotRequired[str]


class NoteEvent(BaseEvent):
    text: str


Event = (
    WeightEvent
    | WorkoutEvent
    | MealEvent
    | SleepEvent
    | StepsEvent
    | RecoveryEvent
    | NoteEvent
)


class SchemaError(ValueError):
    """Raised when an event fails validation."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_event(obj: Any) -> Event:
    """Validate a decoded JSON object and return it as a typed event.

    Raises :class:`SchemaError` on any structural or type problem. This is the
    single gate every writer must pass through so malformed events never reach
    the append-only log.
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


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

# Per-type required vs optional fields, each mapping field -> accepted python
# type(s). bool is excluded from int/float because ``isinstance(True, int)`` is
# True in Python and we don't want flags silently passing as numbers. Optional
# fields, when present, are still type-checked; unknown fields are still
# rejected. ``require_any`` (used by ``recovery``) demands at least one of the
# listed fields so an otherwise all-optional event can't be logged empty.
TypeSpec = type | tuple[type, ...]


@dataclass(frozen=True)
class _FieldSpec:
    required: dict[str, TypeSpec]
    optional: dict[str, TypeSpec] = field(default_factory=dict)
    require_any: frozenset[str] = frozenset()


_FIELD_SPECS: dict[EventType, _FieldSpec] = {
    "weight": _FieldSpec(required={"kg": float}),
    "workout": _FieldSpec(
        required={"kind": str, "duration_min": float}, optional={"notes": str}
    ),
    "meal": _FieldSpec(
        required={"kcal": float, "protein_g": float}, optional={"notes": str}
    ),
    "sleep": _FieldSpec(required={"hours": float}, optional={"quality": int}),
    "steps": _FieldSpec(required={"count": int}),
    "recovery": _FieldSpec(
        required={},
        optional={"soreness": int, "stress": int, "notes": str},
        require_any=frozenset({"soreness", "stress", "notes"}),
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
