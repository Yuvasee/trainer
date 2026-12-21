"""Real validation tests for the log/event schema."""

from __future__ import annotations

import pytest

from tools.schema import (
    CANONICAL_KINDS,
    EVENT_TYPES,
    SchemaError,
    new_event,
    normalize_kind,
    validate_event,
)


def test_event_types_cover_plan() -> None:
    assert set(EVENT_TYPES) == {
        "weight",
        "waist",
        "workout",
        "meal",
        "sleep",
        "steps",
        "recovery",
        "adherence",
        "note",
    }


def test_validate_accepts_each_type() -> None:
    samples = [
        {"ts": "2026-06-06T07:30:00", "type": "weight", "kg": 82.4},
        {"ts": "2026-06-06T07:31:00", "type": "waist", "cm": 94.5, "notes": "navel"},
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


# --- Phase 2: new fields (readiness/estimated/source) + adherence type ------


def test_validate_accepts_new_optional_fields() -> None:
    samples = [
        {
            "ts": "2026-06-06T12:30:00",
            "type": "meal",
            "kcal": 640.0,
            "protein_g": 45.0,
            "estimated": True,
        },
        {
            "ts": "2026-06-06T23:00:00",
            "type": "sleep",
            "hours": 7.5,
            "quality": 4,
            "source": "garmin",
        },
        {
            "ts": "2026-06-06T21:00:00",
            "type": "steps",
            "count": 8200,
            "source": "garmin",
        },
        {
            "ts": "2026-06-06T08:00:00",
            "type": "recovery",
            "readiness": 72,
            "source": "garmin",
        },
    ]
    for s in samples:
        assert validate_event(s) is s


def test_readiness_range_accepts_bounds() -> None:
    for value in (0, 100, 50):
        ev = validate_event(
            {"ts": "2026-06-06T08:00:00", "type": "recovery", "readiness": value}
        )
        assert ev["readiness"] == value  # type: ignore[typeddict-item]


def test_readiness_out_of_range_rejected() -> None:
    for value in (-1, 101, 150):
        with pytest.raises(
            SchemaError, match="readiness must be between 0 and 100"
        ):
            validate_event(
                {"ts": "2026-06-06T08:00:00", "type": "recovery", "readiness": value}
            )


def test_readiness_satisfies_require_any() -> None:
    # readiness alone is enough to make a recovery event non-empty.
    ev = validate_event(
        {"ts": "2026-06-06T08:00:00", "type": "recovery", "readiness": 60}
    )
    assert ev["type"] == "recovery"


def test_source_alone_does_not_satisfy_require_any() -> None:
    # provenance is metadata, not a logged signal.
    with pytest.raises(SchemaError, match="at least one of"):
        validate_event(
            {"ts": "2026-06-06T08:00:00", "type": "recovery", "source": "garmin"}
        )


def test_soreness_stress_quality_range_enforced() -> None:
    with pytest.raises(SchemaError, match="soreness must be between 1 and 5"):
        validate_event(
            {"ts": "2026-06-06T08:00:00", "type": "recovery", "soreness": 6}
        )
    with pytest.raises(SchemaError, match="stress must be between 1 and 5"):
        validate_event(
            {"ts": "2026-06-06T08:00:00", "type": "recovery", "stress": 0}
        )
    with pytest.raises(SchemaError, match="quality must be between 1 and 5"):
        validate_event(
            {"ts": "2026-06-06T23:00:00", "type": "sleep", "hours": 7.0, "quality": 9}
        )


def test_negative_sleep_hours_rejected() -> None:
    with pytest.raises(SchemaError, match="hours must be >= 0"):
        validate_event(
            {"ts": "2026-06-06T23:00:00", "type": "sleep", "hours": -1.0}
        )


def test_negative_steps_count_rejected() -> None:
    with pytest.raises(SchemaError, match="count must be >= 0"):
        validate_event(
            {"ts": "2026-06-06T21:00:00", "type": "steps", "count": -100}
        )


def test_negative_weight_kg_rejected() -> None:
    with pytest.raises(SchemaError, match="kg must be > 0"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "weight", "kg": -5.0})


def test_zero_weight_kg_rejected() -> None:
    # A weight of 0 kg is physically impossible and would poison the EMA trend.
    with pytest.raises(SchemaError, match="kg must be > 0"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "weight", "kg": 0.0})


def test_negative_workout_duration_rejected() -> None:
    with pytest.raises(SchemaError, match="duration_min must be >= 0"):
        validate_event(
            {
                "ts": "2026-06-06T18:00:00",
                "type": "workout",
                "kind": "run",
                "duration_min": -30.0,
            }
        )


def test_negative_meal_kcal_or_protein_rejected() -> None:
    with pytest.raises(SchemaError, match="kcal must be >= 0"):
        validate_event(
            {
                "ts": "2026-06-06T12:30:00",
                "type": "meal",
                "kcal": -100.0,
                "protein_g": 30.0,
            }
        )
    with pytest.raises(SchemaError, match="protein_g must be >= 0"):
        validate_event(
            {
                "ts": "2026-06-06T12:30:00",
                "type": "meal",
                "kcal": 500.0,
                "protein_g": -5.0,
            }
        )


def test_non_finite_numbers_rejected() -> None:
    # json.loads parses the bare literals NaN/Infinity into floats; they must
    # never reach the append-only log or they poison every downstream average.
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(SchemaError, match="kg must be a finite number"):
            validate_event(
                {"ts": "2026-06-06T07:30:00", "type": "weight", "kg": bad}
            )
        with pytest.raises(SchemaError, match="kcal must be a finite number"):
            validate_event(
                {
                    "ts": "2026-06-06T12:30:00",
                    "type": "meal",
                    "kcal": bad,
                    "protein_g": 30.0,
                }
            )


def test_zero_values_still_accepted() -> None:
    # 0 is a legitimate boundary (e.g. a rest day), not an error.
    assert (
        validate_event({"ts": "2026-06-06T21:00:00", "type": "steps", "count": 0})[
            "count"  # type: ignore[typeddict-item]
        ]
        == 0
    )
    assert (
        validate_event({"ts": "2026-06-06T23:00:00", "type": "sleep", "hours": 0.0})[
            "hours"  # type: ignore[typeddict-item]
        ]
        == 0.0
    )


def test_meal_estimated_accepts_bool() -> None:
    for flag in (True, False):
        ev = validate_event(
            {
                "ts": "2026-06-06T12:30:00",
                "type": "meal",
                "kcal": 500.0,
                "protein_g": 30.0,
                "estimated": flag,
            }
        )
        assert ev["estimated"] is flag  # type: ignore[typeddict-item]


def test_meal_estimated_rejects_non_bool() -> None:
    with pytest.raises(SchemaError, match="estimated must be bool"):
        validate_event(
            {
                "ts": "2026-06-06T12:30:00",
                "type": "meal",
                "kcal": 500.0,
                "protein_g": 30.0,
                "estimated": "yes",
            }
        )


def test_bool_still_rejected_for_numeric_fields() -> None:
    # The bool-expected branch must not weaken the numeric guard elsewhere.
    with pytest.raises(SchemaError, match="must not be a bool"):
        validate_event(
            {"ts": "2026-06-06T07:30:00", "type": "weight", "kg": True}
        )
    with pytest.raises(SchemaError, match="must not be a bool"):
        validate_event(
            {"ts": "2026-06-06T08:00:00", "type": "recovery", "readiness": True}
        )


def test_adherence_valid_statuses() -> None:
    for status in ("on-plan", "over", "under"):
        ev = validate_event(
            {"ts": "2026-06-06T20:00:00", "type": "adherence", "status": status}
        )
        assert ev["status"] == status  # type: ignore[typeddict-item]


def test_adherence_accepts_optional_notes() -> None:
    ev = validate_event(
        {
            "ts": "2026-06-06T20:00:00",
            "type": "adherence",
            "status": "over",
            "notes": "birthday cake",
        }
    )
    assert ev["type"] == "adherence"


def test_adherence_bad_status_rejected() -> None:
    with pytest.raises(SchemaError, match="status must be one of"):
        validate_event(
            {"ts": "2026-06-06T20:00:00", "type": "adherence", "status": "slacking"}
        )


def test_adherence_requires_status() -> None:
    with pytest.raises(SchemaError, match="missing required field 'status'"):
        validate_event({"ts": "2026-06-06T20:00:00", "type": "adherence"})


def test_adherence_rejects_unknown_field() -> None:
    with pytest.raises(SchemaError, match="unexpected field"):
        validate_event(
            {
                "ts": "2026-06-06T20:00:00",
                "type": "adherence",
                "status": "on-plan",
                "mood": "guilty",
            }
        )


def test_new_optional_fields_still_reject_unknowns() -> None:
    # Adding optionals must not open the door to arbitrary extra fields.
    with pytest.raises(SchemaError, match="unexpected field"):
        validate_event(
            {
                "ts": "2026-06-06T21:00:00",
                "type": "steps",
                "count": 8200,
                "device": "watch",
            }
        )


def test_normalize_kind_rewrites_aliases() -> None:
    assert normalize_kind("bike") == ("cycling", True)
    assert normalize_kind("calisthenics") == ("strength", True)
    assert normalize_kind("core") == ("strength", True)
    assert normalize_kind("jog") == ("run", True)


def test_normalize_kind_canonical_passthrough() -> None:
    for kind in CANONICAL_KINDS:
        assert normalize_kind(kind) == (kind, True)


def test_normalize_kind_is_case_insensitive_and_trims() -> None:
    assert normalize_kind("Bike") == ("cycling", True)
    assert normalize_kind("RUN") == ("run", True)
    assert normalize_kind("  Jog ") == ("run", True)


def test_normalize_kind_unknown_returns_original_unchanged() -> None:
    assert normalize_kind("crossfit") == ("crossfit", False)
    assert normalize_kind("HIIT") == ("HIIT", False)  # original case preserved


def test_workout_enrichment_fields_accepted() -> None:
    ev = validate_event(
        {
            "ts": "2026-08-06T06:53:24",
            "type": "workout",
            "kind": "cycling",
            "duration_min": 91.08,
            "moving_min": 53.77,
            "distance_km": 18.15,
            "avg_hr": 114,
            "kcal": 748,
            "source": "garmin",
        }
    )
    assert ev["moving_min"] == 53.77


def test_workout_enrichment_fields_range_checked() -> None:
    base = {
        "ts": "2026-08-06T06:53:24",
        "type": "workout",
        "kind": "cycling",
        "duration_min": 30.0,
    }
    with pytest.raises(SchemaError, match="moving_min"):
        validate_event({**base, "moving_min": -1.0})
    with pytest.raises(SchemaError, match="avg_hr"):
        validate_event({**base, "avg_hr": 300})
    with pytest.raises(SchemaError, match="kcal"):
        validate_event({**base, "kcal": -5})
    with pytest.raises(SchemaError, match="distance_km"):
        validate_event({**base, "distance_km": -0.1})
    with pytest.raises(SchemaError, match="avg_cadence_spm"):
        validate_event({**base, "avg_cadence_spm": 400})


def test_sleep_stage_minutes_accepted_and_bounded() -> None:
    ev = validate_event(
        {
            "ts": "2026-08-05T12:00:00",
            "type": "sleep",
            "hours": 6.58,
            "deep_min": 120,
            "rem_min": 34,
            "light_min": 241,
            "awake_min": 1,
            "source": "garmin",
        }
    )
    assert ev["deep_min"] == 120
    with pytest.raises(SchemaError, match="rem_min"):
        validate_event(
            {"ts": "2026-08-05T12:00:00", "type": "sleep", "hours": 7.0,
             "rem_min": 2000}
        )


def test_recovery_stress_avg_accepted_and_satisfies_require_any() -> None:
    ev = validate_event(
        {
            "ts": "2026-08-05T12:00:00",
            "type": "recovery",
            "stress_avg": 21,
            "source": "garmin",
        }
    )
    assert ev["stress_avg"] == 21
    with pytest.raises(SchemaError, match="stress_avg"):
        validate_event(
            {"ts": "2026-08-05T12:00:00", "type": "recovery", "stress_avg": 101}
        )


def test_waist_rejects_implausible_cm() -> None:
    with pytest.raises(SchemaError, match="waist.cm must be between 40 and 200"):
        validate_event({"ts": "2026-06-06T07:30:00", "type": "waist", "cm": 9.45})
