"""Tests for the Garmin API sync mapping layer (tools/garmin_sync.py).

The network/auth layer needs real credentials and is exercised via
``--dry-run`` in the field, not here. These tests cover the pure
payload->event mapping with representative API shapes (best current knowledge
of Garmin's responses — the extraction is deliberately defensive, so a shape
drift degrades to omitted fields, never a crash) and the end-to-end append
path through the shared ``import_events`` dedup gate.
"""

from __future__ import annotations

from pathlib import Path

from tools.garmin_sync import (
    day_events,
    steps_events,
    workout_events,
)
from tools.log import append_event, import_events, read_events
from tools.schema import new_event, validate_event

SLEEP_PAYLOAD = {
    "dailySleepDTO": {
        "sleepTimeSeconds": 6 * 3600 + 6 * 60,  # 6h 6m
        "sleepScores": {"overall": {"value": 64}},
        # Wall-clock 01:26 / 07:34 encoded as fake-UTC epoch ms.
        "sleepStartTimestampLocal": 1_768_181_160_000,  # 2026-01-12T01:26:00Z
        "sleepEndTimestampLocal": 1_768_203_240_000,  # 2026-01-12T07:34:00Z
    }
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
