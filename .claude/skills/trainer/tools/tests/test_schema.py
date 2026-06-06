"""Real validation tests for the log/event schema."""

from __future__ import annotations

import pytest

from tools.schema import EVENT_TYPES, SchemaError, new_event, validate_event


def test_event_types_cover_plan() -> None:
    assert set(EVENT_TYPES) == {
        "weight",
        "workout",
        "meal",
        "sleep",
        "steps",
        "recovery",
        "note",
    }


def test_validate_accepts_each_type() -> None:
    samples = [
        {"ts": "2026-06-06T07:30:00", "type": "weight", "kg": 82.4},
        {
            "ts": "2026-06-06T18:00:00",
            "type": "workout",
            "kind": "strength",
            "duration_min": 55.0,
            "notes": "push day",
        },
        {
            "ts": "2026-06-06T12:30:00",
            "type": "meal",
            "kcal": 640.0,
            "protein_g": 45.0,
            "notes": "lunch",
        },
        {"ts": "2026-06-06T23:00:00", "type": "sleep", "hours": 7.5, "quality": 4},
        {"ts": "2026-06-06T21:00:00", "type": "steps", "count": 8200},
        {
            "ts": "2026-06-06T08:00:00",
            "type": "recovery",
            "soreness": 2,
            "stress": 3,
            "notes": "ok",
        },
        {"ts": "2026-06-06T09:00:00", "type": "note", "text": "felt good"},
    ]
    for s in samples:
        assert validate_event(s) is s


def test_weight_accepts_integer_for_float_field() -> None:
    ev = validate_event({"ts": "2026-06-06T07:30:00", "type": "weight", "kg": 82})
    assert ev["kg"] == 82  # type: ignore[typeddict-item]


def test_rejects_unknown_type() -> None:
    with pytest.raises(SchemaError, match="unknown or missing"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "vibes", "x": 1})


def test_rejects_missing_field() -> None:
    with pytest.raises(SchemaError, match="missing required field 'kg'"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "weight"})


def test_rejects_wrong_type() -> None:
    with pytest.raises(SchemaError, match="kg must be float"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "weight", "kg": "heavy"})


def test_rejects_bool_as_number() -> None:
    with pytest.raises(SchemaError, match="must not be a bool"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "steps", "count": True})


def test_rejects_bad_timestamp() -> None:
    with pytest.raises(SchemaError, match="ISO-8601"):
        validate_event({"ts": "yesterday", "type": "note", "text": "hi"})


def test_rejects_extra_fields() -> None:
    with pytest.raises(SchemaError, match="unexpected field"):
        validate_event(
            {"ts": "2026-06-06T07:30:00", "type": "weight", "kg": 80.0, "mood": "good"}
        )


def test_rejects_non_object() -> None:
    with pytest.raises(SchemaError, match="must be an object"):
        validate_event(["not", "a", "dict"])


def test_optional_fields_may_be_omitted() -> None:
    # workout without notes, meal without notes, sleep without quality are valid.
    samples = [
        {
            "ts": "2026-06-06T18:00:00",
            "type": "workout",
            "kind": "strength",
            "duration_min": 55.0,
        },
        {
            "ts": "2026-06-06T12:30:00",
            "type": "meal",
            "kcal": 640.0,
            "protein_g": 45.0,
        },
        {"ts": "2026-06-06T23:00:00", "type": "sleep", "hours": 7.0},
        {"ts": "2026-06-06T08:00:00", "type": "recovery", "soreness": 2},
    ]
    for s in samples:
        assert validate_event(s) is s


def test_optional_field_present_wrong_type_invalid() -> None:
    with pytest.raises(SchemaError, match="quality must be int"):
        validate_event(
            {
                "ts": "2026-06-06T23:00:00",
                "type": "sleep",
                "hours": 7.0,
                "quality": "great",
            }
        )
    with pytest.raises(SchemaError, match="notes must be str"):
        validate_event(
            {
                "ts": "2026-06-06T18:00:00",
                "type": "workout",
                "kind": "run",
                "duration_min": 30.0,
                "notes": 5,
            }
        )


def test_unknown_field_still_rejected_with_optionals() -> None:
    with pytest.raises(SchemaError, match="unexpected field"):
        validate_event(
            {
                "ts": "2026-06-06T23:00:00",
                "type": "sleep",
                "hours": 7.0,
                "mood": "ok",
            }
        )


def test_recovery_requires_at_least_one_field() -> None:
    with pytest.raises(SchemaError, match="at least one of"):
        validate_event({"ts": "2026-06-06T08:00:00", "type": "recovery"})


def test_recovery_single_field_is_valid() -> None:
    ev = validate_event(
        {"ts": "2026-06-06T08:00:00", "type": "recovery", "stress": 3}
    )
    assert ev["type"] == "recovery"


def test_new_event_defaults_timestamp() -> None:
    ev = new_event("note", text="auto ts")
    assert ev["type"] == "note"
    assert "T" in ev["ts"]


def test_new_event_validates() -> None:
    with pytest.raises(SchemaError):
        new_event("weight", kg="nope")
