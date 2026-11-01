"""Tests for the Garmin API sync mapping layer (tools/garmin_sync.py).

The network/auth layer needs real credentials and is exercised via
``--dry-run`` in the field, not here. These tests cover the pure
payload->event mapping with representative API shapes (best current knowledge
of Garmin's responses — the extraction is deliberately defensive, so a shape
drift degrades to omitted fields, never a crash) and the end-to-end append
path through the shared ``import_events`` dedup gate.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from tools.garmin_sync import (
    apply_plan,
    backfill_plan,
    day_events,
    sleep_event,
    steps_events,
    stress_event,
    workout_events,
)
from tools.log import append_event, import_events, read_events
from tools.report import summarize_week
from tools.schema import new_event, validate_event

SLEEP_PAYLOAD = {
    "dailySleepDTO": {
        "sleepTimeSeconds": 6 * 3600 + 6 * 60,  # 6h 6m
        "sleepScores": {"overall": {"value": 64}},
        # Wall-clock 01:26 / 07:34 encoded as fake-UTC epoch ms.
        "sleepStartTimestampLocal": 1_768_181_160_000,  # 2026-01-12T01:26:00Z
        "sleepEndTimestampLocal": 1_768_203_240_000,  # 2026-01-12T07:34:00Z
        # Stage seconds as the real API reports them (verified 2026-08-07).
        "deepSleepSeconds": 7200,
        "remSleepSeconds": 2040,
        "lightSleepSeconds": 12660,
        "awakeSleepSeconds": 60,
    }
}
STRESS_PAYLOAD = {
    "calendarDate": "2026-07-12",
    "maxStressLevel": 93,
    "avgStressLevel": 21,
}
HRV_PAYLOAD = {"hrvSummary": {"lastNightAvg": 54, "status": "BALANCED"}}
RHR_PAYLOAD = {
    "allMetrics": {
        "metricsMap": {
            "WELLNESS_RESTING_HEART_RATE": [
                {"value": 46.0, "calendarDate": "2026-07-12"}
            ]
        }
    }
}
BB_PAYLOAD = [
    {
        "date": "2026-07-12",
        "charged": 60,
        "bodyBatteryValuesArray": [[1, 40], [2, 63], [3, 55]],
    }
]
READINESS_PAYLOAD = [{"score": 48, "calendarDate": "2026-07-12"}]


def test_day_events_full_payloads() -> None:
    events = day_events(
        "2026-07-12",
        sleep=SLEEP_PAYLOAD,
        hrv=HRV_PAYLOAD,
        rhr=RHR_PAYLOAD,
        body_battery=BB_PAYLOAD,
        readiness=READINESS_PAYLOAD,
    )
    assert [ev["type"] for ev in events] == ["sleep", "recovery"]
    sleep_ev, recovery_ev = events
    assert sleep_ev["hours"] == 6.1
    assert sleep_ev["score"] == 64
    assert 1 <= sleep_ev["quality"] <= 5
    assert sleep_ev["bedtime"] == "01:26"
    assert sleep_ev["wake_time"] == "07:34"
    assert sleep_ev["source"] == "garmin"
    assert sleep_ev["deep_min"] == 120
    assert sleep_ev["rem_min"] == 34
    assert sleep_ev["light_min"] == 211
    assert sleep_ev["awake_min"] == 1
    assert recovery_ev == {
        "type": "recovery",
        "ts": "2026-07-12T12:00:00",
        "source": "garmin",
        "hrv": 54,
        "rhr": 46,
        "body_battery": 63,  # max of the values array, not "charged"
        "readiness": 48,
    }
    # Everything built must pass the real schema gate.
    for ev in events:
        validate_event(ev)


def test_day_events_all_missing_yields_nothing() -> None:
    assert (
        day_events(
            "2026-07-12",
            sleep=None,
            hrv=None,
            rhr=None,
            body_battery=None,
            readiness=None,
        )
        == []
    )


def test_day_events_partial_payload_drops_fields_not_events() -> None:
    # Sleep with no score/timestamps + hrv-only recovery: still two lean events.
    events = day_events(
        "2026-07-12",
        sleep={"dailySleepDTO": {"sleepTimeSeconds": 7 * 3600}},
        hrv=HRV_PAYLOAD,
        rhr=None,
        body_battery=None,
        readiness=None,
    )
    sleep_ev, recovery_ev = events
    assert sleep_ev["hours"] == 7.0
    assert "score" not in sleep_ev and "bedtime" not in sleep_ev
    assert recovery_ev["hrv"] == 54
    assert "rhr" not in recovery_ev and "readiness" not in recovery_ev


def test_day_events_zero_sleep_skipped() -> None:
    # Watch not worn: sleepTimeSeconds 0 must not produce a 0-hour sleep event.
    events = day_events(
        "2026-07-12",
        sleep={"dailySleepDTO": {"sleepTimeSeconds": 0}},
        hrv=None,
        rhr=None,
        body_battery=None,
        readiness=None,
    )
    assert events == []


def test_day_events_emits_standalone_stress_recovery_event() -> None:
    # stress_avg must be its OWN recovery event so the per-field import dedup
    # lets it land on days whose hrv/rhr row predates the field.
    events = day_events(
        "2026-07-12",
        sleep=None,
        hrv=HRV_PAYLOAD,
        rhr=None,
        body_battery=None,
        readiness=None,
        stress=STRESS_PAYLOAD,
    )
    assert [ev["type"] for ev in events] == ["recovery", "recovery"]
    hrv_ev, stress_ev = events
    assert hrv_ev["hrv"] == 54 and "stress_avg" not in hrv_ev
    assert stress_ev == {
        "type": "recovery",
        "ts": "2026-07-12T12:00:00",
        "stress_avg": 21,
        "source": "garmin",
    }
    for ev in events:
        validate_event(ev)


def test_stress_event_negative_means_no_data() -> None:
    assert stress_event("2026-07-12", {"avgStressLevel": -1}) is None
    assert stress_event("2026-07-12", None) is None
    assert stress_event("2026-07-12", {}) is None


def test_sleep_event_stage_fields_optional() -> None:
    ev = sleep_event("2026-07-12", {"dailySleepDTO": {"sleepTimeSeconds": 7 * 3600}})
    assert ev is not None
    assert ev["hours"] == 7.0
    assert "deep_min" not in ev and "rem_min" not in ev
    validate_event(ev)


def test_steps_events_maps_and_skips_empty_days() -> None:
    events = steps_events(
        [
            {"calendarDate": "2026-07-13", "totalSteps": 7788, "stepGoal": 8000},
            {"calendarDate": "2026-07-14", "totalSteps": 0},
            {"totalSteps": 5000},  # no date -> skipped
        ]
    )
    assert len(events) == 1
    assert events[0]["ts"] == "2026-07-13T12:00:00"
    assert events[0]["count"] == 7788
    validate_event(events[0])


def test_workout_events_normalizes_snake_case_kinds() -> None:
    events = workout_events(
        [
            {
                "startTimeLocal": "2026-07-12 09:12:08",
                "duration": 1227.0,
                "activityType": {"typeKey": "cycling"},
            },
            {
                "startTimeLocal": "2026-07-13 18:00:00",
                "duration": 3600.0,
                "activityType": {"typeKey": "strength_training"},
            },
            {"duration": 600.0, "activityType": {"typeKey": "yoga"}},  # no start
        ]
    )
    assert len(events) == 2
    assert events[0]["ts"] == "2026-07-12T09:12:08"
    assert events[0]["kind"] == "cycling"
    assert events[0]["duration_min"] == 20.45
    assert events[1]["kind"] == "strength"  # strength_training -> strength
    for ev in events:
        validate_event(ev)


def test_sync_events_flow_through_shared_dedup(tmp_path: Path) -> None:
    # End-to-end through import_events: manual soreness on the day does not
    # block the API recovery companion; a second pass is a no-op.
    log = tmp_path / "log.jsonl"
    append_event(new_event("recovery", ts="2026-07-12T08:00:00", soreness=3), log)
    events = day_events(
        "2026-07-12",
        sleep=SLEEP_PAYLOAD,
        hrv=HRV_PAYLOAD,
        rhr=RHR_PAYLOAD,
        body_battery=BB_PAYLOAD,
        readiness=READINESS_PAYLOAD,
    )
    imported, skipped = import_events(events, path=log)
    assert (imported, skipped) == (2, 0)
    imported, skipped = import_events(events, path=log)
    assert (imported, skipped) == (0, 2)
    recs = [ev for ev in read_events(path=log) if ev["type"] == "recovery"]
    assert len(recs) == 2  # manual + garmin, no duplicates


def test_steps_events_excludes_accumulating_today() -> None:
    rows = [
        {"calendarDate": "2026-07-14", "totalSteps": 9842},
        {"calendarDate": "2026-07-15", "totalSteps": 51},  # today, partial
        {"calendarDate": "2026-07-16", "totalSteps": 10},  # future-ish, excluded
    ]
    events = steps_events(rows, before="2026-07-15")
    assert [ev["ts"][:10] for ev in events] == ["2026-07-14"]


def test_workout_events_maps_moving_distance_hr_kcal() -> None:
    # Real API shape (verified 2026-08-07): a ride whose tracking wasn't
    # stopped — duration 91 min but movingDuration 54 min.
    events = workout_events(
        [
            {
                "startTimeLocal": "2026-08-06 06:53:24",
                "duration": 5464.5,
                "movingDuration": 3226.0,
                "distance": 18154.78,
                "averageHR": 114.0,
                "calories": 748.0,
                "activityType": {"typeKey": "cycling"},
            },
            {  # strength session: no distance/moving; averageHR 0 -> dropped
                "startTimeLocal": "2026-08-06 18:00:00",
                "duration": 2700.0,
                "movingDuration": 0.0,
                "distance": 0.0,
                "averageHR": 0.0,
                "activityType": {"typeKey": "strength_training"},
            },
        ]
    )
    ride, lift = events
    assert ride["duration_min"] == 91.08
    assert ride["moving_min"] == 53.77
    assert ride["distance_km"] == 18.15
    assert ride["avg_hr"] == 114
    assert ride["kcal"] == 748
    assert "moving_min" not in lift and "distance_km" not in lift
    assert "avg_hr" not in lift and "kcal" not in lift
    for ev in events:
        validate_event(ev)


def test_workout_events_maps_running_cadence_only() -> None:
    # Real API shape (verified 2026-10-18): runs carry steps/min; rides carry
    # rpm under a different key, which must not leak into avg_cadence_spm.
    run, ride, glitch = workout_events(
        [
            {
                "startTimeLocal": "2026-10-16 09:25:05",
                "duration": 5110.0,
                "averageRunningCadenceInStepsPerMinute": 150.890625,
                "activityType": {"typeKey": "running"},
            },
            {
                "startTimeLocal": "2026-10-16 18:00:00",
                "duration": 1800.0,
                "averageBikingCadenceInRevPerMinute": 82.0,
                "activityType": {"typeKey": "cycling"},
            },
            {  # sensor glitch -> drop field, keep event
                "startTimeLocal": "2026-10-17 08:25:06",
                "duration": 2858.0,
                "averageRunningCadenceInStepsPerMinute": 0.0,
                "activityType": {"typeKey": "running"},
            },
        ]
    )
    assert run["avg_cadence_spm"] == 151
    assert "avg_cadence_spm" not in ride
    assert "avg_cadence_spm" not in glitch
    for ev in (run, ride, glitch):
        validate_event(ev)


def test_backfill_plan_adds_cadence_to_enriched_run() -> None:
    logged_run = {
        "type": "workout",
        "ts": "2026-10-16T09:25:05",
        "kind": "run",
        "duration_min": 85.17,
        "moving_min": 84.74,
        "distance_km": 11.91,
        "avg_hr": 136,
        "kcal": 985,
        "source": "garmin",
    }
    fresh_run = {**logged_run, "avg_cadence_spm": 151}
    imports, corrections = backfill_plan([logged_run], [fresh_run])
    assert imports == []
    assert corrections == [fresh_run]
    # Idempotent once the corrected copy is logged.
    assert backfill_plan([logged_run, fresh_run], [fresh_run]) == ([], [])


def test_backfill_plan_splits_imports_and_corrections() -> None:
    existing = [
        # Garmin workout logged before the enrichment fields existed.
        {
            "type": "workout",
            "ts": "2026-08-05T09:23:27",
            "kind": "cycling",
            "duration_min": 39.84,
            "source": "garmin",
        },
        # Garmin sleep already enriched (idempotency: must NOT re-correct).
        {
            "type": "sleep",
            "ts": "2026-08-05T12:00:00",
            "hours": 6.6,
            "deep_min": 120,
            "source": "garmin",
        },
        # Manual sleep on another day: must never be touched.
        {"type": "sleep", "ts": "2026-08-03T07:10:00", "hours": 6.0},
    ]
    fresh = [
        # Enriched copy of the existing workout -> correction (merged).
        {
            "type": "workout",
            "ts": "2026-08-05T09:23:27",
            "kind": "cycling",
            "duration_min": 39.84,
            "moving_min": 35.5,
            "source": "garmin",
        },
        # Unknown workout ts -> plain import.
        {
            "type": "workout",
            "ts": "2026-08-04T07:42:51",
            "kind": "cycling",
            "duration_min": 32.4,
            "moving_min": 20.1,
            "source": "garmin",
        },
        # Already-enriched sleep -> nothing.
        {
            "type": "sleep",
            "ts": "2026-08-05T12:00:00",
            "hours": 6.6,
            "deep_min": 120,
            "source": "garmin",
        },
        # Garmin copy of a manually logged day -> nothing (manual wins).
        {
            "type": "sleep",
            "ts": "2026-08-03T12:00:00",
            "hours": 6.1,
            "deep_min": 90,
            "source": "garmin",
        },
        # Sleep for a day with no event at all -> import.
        {
            "type": "sleep",
            "ts": "2026-08-02T12:00:00",
            "hours": 7.2,
            "deep_min": 95,
            "source": "garmin",
        },
        # Recovery always routes to the import gate (per-field dedup there).
        {
            "type": "recovery",
            "ts": "2026-08-05T12:00:00",
            "stress_avg": 21,
            "source": "garmin",
        },
    ]
    imports, corrections = backfill_plan(existing, fresh)
    assert [(ev["type"], ev["ts"]) for ev in imports] == [
        ("workout", "2026-08-04T07:42:51"),
        ("sleep", "2026-08-02T12:00:00"),
        ("recovery", "2026-08-05T12:00:00"),
    ]
    assert len(corrections) == 1
    corrected = corrections[0]
    assert corrected["ts"] == "2026-08-05T09:23:27"
    assert corrected["moving_min"] == 35.5
    assert corrected["duration_min"] == 39.84  # merged, nothing lost


def test_backfill_plan_correction_uses_latest_logged_copy() -> None:
    # A day already corrected once: the LATEST copy has the fields, so a
    # re-run plans nothing even though the oldest line still lacks them.
    existing = [
        {
            "type": "sleep",
            "ts": "2026-08-05T12:00:00",
            "hours": 6.6,
            "source": "garmin",
        },
        {
            "type": "sleep",
            "ts": "2026-08-05T12:00:00",
            "hours": 6.6,
            "deep_min": 120,
            "source": "garmin",
        },
    ]
    fresh = [
        {
            "type": "sleep",
            "ts": "2026-08-05T12:00:00",
            "hours": 6.6,
            "deep_min": 120,
            "source": "garmin",
        }
    ]
    imports, corrections = backfill_plan(existing, fresh)
    assert imports == [] and corrections == []


def test_workout_events_since_drops_pre_handover_activities() -> None:
    rows = [
        {
            "startTimeLocal": "2026-07-14 07:06:15",
            "duration": 1889.0,
            "activityType": {"typeKey": "running"},
        },
        {
            "startTimeLocal": "2026-07-15 09:00:00",
            "duration": 1200.0,
            "activityType": {"typeKey": "cycling"},
        },
    ]
    events = workout_events(rows, since="2026-07-15")
    assert [ev["ts"] for ev in events] == ["2026-07-15T09:00:00"]


# ---------------------------------------------------------------------------
# Convergence: a sync before wake-up / watch upload logs partial night values;
# later runs re-fetch the window and append same-ts corrections.
# Payload shapes and values are the real 2026-10-22 / 2026-10-30 API responses.
# ---------------------------------------------------------------------------

DAY_1022 = "2026-10-22"
HRV_1022 = {"hrvSummary": {"calendarDate": DAY_1022, "lastNightAvg": 54}}
RHR_1022 = {
    "allMetrics": {
        "metricsMap": {
            "WELLNESS_RESTING_HEART_RATE": [{"value": 52.0, "calendarDate": DAY_1022}]
        }
    }
}
READINESS_1022 = [
    {
        "calendarDate": DAY_1022,
        "timestampLocal": "2026-10-22T09:38:36.0",
        "score": 60,
        "level": "MODERATE",
    }
]
BB_DESCRIPTORS = [
    {
        "bodyBatteryValueDescriptorIndex": 0,
        "bodyBatteryValueDescriptorKey": "timestamp",
    },
    {
        "bodyBatteryValueDescriptorIndex": 1,
        "bodyBatteryValueDescriptorKey": "bodyBatteryLevel",
    },
]
# Only the early-night points had uploaded at sync time.
BB_1022_PARTIAL = [
    {
        "date": DAY_1022,
        "charged": 2,
        "drained": 0,
        "bodyBatteryValuesArray": [[1792618560000, 19], [1792622160000, 21]],
        "bodyBatteryValueDescriptorDTOList": BB_DESCRIPTORS,
    }
]
BB_1022_FINAL = [
    {
        "date": DAY_1022,
        "charged": 59,
        "drained": 60,
        "bodyBatteryValuesArray": [
            [1792618560000, 19],
            [1792644660000, 70],
            [1792650960000, 78],
            [1792673280000, 56],
            [1792674000000, 56],
            [1792701720000, 20],
        ],
        "bodyBatteryValueDescriptorDTOList": BB_DESCRIPTORS,
    }
]


def _sync_day(
    log: Path, day: str, **payloads: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One sync run for ``day``: build, plan against the log, append."""
    built = [validate_event(ev) for ev in day_events(day, **payloads)]
    plan = backfill_plan(read_events(path=log), built, converge_since=day)
    apply_plan(*plan, path=log)
    return plan


def _payloads_1022(body_battery: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "sleep": None,
        "hrv": HRV_1022,
        "rhr": RHR_1022,
        "body_battery": body_battery,
        "readiness": READINESS_1022,
    }


def test_partial_then_complete_body_battery_yields_one_correction(
    tmp_path: Path,
) -> None:
    log = tmp_path / "log.jsonl"
    imports, corrections = _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_PARTIAL))
    assert corrections == []
    assert [ev["body_battery"] for ev in imports] == [21]

    imports, corrections = _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_FINAL))
    assert imports == []
    assert corrections == [
        {
            "type": "recovery",
            "ts": "2026-10-22T12:00:00",
            "source": "garmin",
            "body_battery": 78,
        }
    ]
    assert len(read_events(path=log)) == 2  # original line kept, correction appended


def test_rerun_after_correction_appends_nothing(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_PARTIAL))
    _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_FINAL))
    before = log.read_text()

    assert _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_FINAL)) == ([], [])
    assert log.read_text() == before


def test_unchanged_values_append_nothing(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_FINAL))
    before = log.read_text()

    assert _sync_day(log, DAY_1022, **_payloads_1022(BB_1022_FINAL)) == ([], [])
    assert log.read_text() == before


def test_late_wakeup_fills_missing_metrics_and_corrects_rhr(tmp_path: Path) -> None:
    # 2026-10-30, synced 09:30, woke 09:30: HRV/readiness/sleep not computed
    # yet, rhr and Body Battery partial. The import gate alone would block the
    # hrv/readiness forever (the day already "has" recovery metrics).
    day = "2026-10-30"
    log = tmp_path / "log.jsonl"
    rhr = {
        "allMetrics": {
            "metricsMap": {
                "WELLNESS_RESTING_HEART_RATE": [{"value": 52.0, "calendarDate": day}]
            }
        }
    }
    bb_partial = [
        {
            "date": day,
            "bodyBatteryValuesArray": [[1793311200000, 19], [1793322000000, 23]],
        }
    ]
    _sync_day(
        log,
        day,
        sleep={},
        hrv={},
        rhr=rhr,
        body_battery=bb_partial,
        readiness=[],
    )

    rhr["allMetrics"]["metricsMap"]["WELLNESS_RESTING_HEART_RATE"][0]["value"] = 47.0
    bb_final = [
        {
            "date": day,
            "bodyBatteryValuesArray": [
                [1793311200000, 19],
                [1793339820000, 91],
                [1793344860000, 99],
                [1793368260000, 63],
            ],
        }
    ]
    imports, corrections = _sync_day(
        log,
        day,
        sleep=SLEEP_PAYLOAD,
        hrv={"hrvSummary": {"calendarDate": day, "lastNightAvg": 64}},
        rhr=rhr,
        body_battery=bb_final,
        readiness=[{"calendarDate": day, "score": 8, "level": "POOR"}],
    )
    assert [ev["type"] for ev in imports] == ["sleep"]  # first sleep for the day
    assert corrections == [
        {
            "type": "recovery",
            "ts": f"{day}T12:00:00",
            "source": "garmin",
            "hrv": 64,
            "rhr": 47,
            "body_battery": 99,
            "readiness": 8,
        }
    ]
    # The report reads the corrected values, not an average with the partial.
    week = summarize_week(
        read_events(path=log), week_start=date(2026, 10, 26), today=date(2026, 11, 1)
    )
    assert week.recovery.avg_rhr == 47.0
    assert week.recovery.latest_readiness == 8


def test_converge_leaves_manual_metrics_and_old_days_alone() -> None:
    day = "2026-10-30"
    existing = [
        new_event("recovery", ts=f"{day}T12:00:00", rhr=52, source="garmin"),
        # User typed readiness off the watch before the sync could see it.
        new_event("recovery", ts=f"{day}T09:45:00", readiness=9),
        new_event("recovery", ts="2026-10-20T12:00:00", rhr=49, source="garmin"),
    ]
    fresh = [
        {
            "type": "recovery",
            "ts": f"{day}T12:00:00",
            "rhr": 52,
            "readiness": 8,
            "source": "garmin",
        },
        # Before the convergence window: legacy import-gate path, no correction.
        {
            "type": "recovery",
            "ts": "2026-10-20T12:00:00",
            "rhr": 50,
            "source": "garmin",
        },
    ]
    imports, corrections = backfill_plan(existing, fresh, converge_since="2026-10-26")
    assert corrections == []
    assert [ev["ts"] for ev in imports] == ["2026-10-20T12:00:00"]


def test_sleep_and_steps_converge_on_final_values() -> None:
    sleep_ts = "2026-10-30T12:00:00"
    steps_ts = "2026-10-29T12:00:00"
    partial_sleep = {
        "type": "sleep",
        "ts": sleep_ts,
        "hours": 2.4,
        "bedtime": "01:14",
        "source": "garmin",
    }
    final_sleep = {
        **partial_sleep,
        "hours": 7.98,
        "score": 88,
        "quality": 4,
        "wake_time": "09:30",
    }
    partial_steps = {"type": "steps", "ts": steps_ts, "count": 7095, "source": "garmin"}
    final_steps = {**partial_steps, "count": 8778}
    existing = [partial_steps, partial_sleep]

    imports, corrections = backfill_plan(
        existing, [final_sleep, final_steps], converge_since="2026-10-26"
    )
    assert imports == []
    assert corrections == [final_sleep, final_steps]
    # Without a convergence window (plain backfill) only enrichment applies.
    assert backfill_plan(existing, [final_sleep, final_steps]) == ([], [])
    assert backfill_plan(
        [*existing, final_sleep, final_steps],
        [final_sleep, final_steps],
        converge_since="2026-10-26",
    ) == ([], [])
