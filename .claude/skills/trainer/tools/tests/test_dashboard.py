"""Tests for the local dashboard generator (tools/dashboard.py).

Real payload building from a real log written through the append path — no
mocks. Rendering is checked structurally (data embedded, marker gone); pixel
truth is a manual/browser concern.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

from tools.dashboard import build_payload, main, render_html, write_dashboard
from tools.log import append_event
from tools.schema import Event, new_event

TODAY = date(2026, 8, 13)


def _write_log(tmp_path: Path, events: list[Event]) -> Path:
    path = tmp_path / "log.jsonl"
    for event in events:
        append_event(event, path=path)
    return path


def _sample_events() -> list[Event]:
    d = TODAY - timedelta(days=3)
    prev = (d - timedelta(days=1)).isoformat()
    return [
        new_event("weight", ts=f"{prev}T08:00:00", kg=95.0),
        new_event("weight", ts=f"{d.isoformat()}T08:00:00", kg=94.6),
        new_event(
            "sleep",
            ts=f"{d.isoformat()}T12:00:00",
            hours=6.5,
            score=70,
            bedtime="00:15",
            deep_min=120,
            rem_min=40,
            light_min=210,
            awake_min=10,
            source="garmin",
        ),
        new_event(
            "recovery", ts=f"{d.isoformat()}T12:00:00", hrv=52, rhr=47, source="garmin"
        ),
        new_event(
            "recovery", ts=f"{d.isoformat()}T12:00:00", stress_avg=25, source="garmin"
        ),
        new_event("steps", ts=f"{d.isoformat()}T12:00:00", count=8000, source="garmin"),
        new_event(
            "workout",
            ts=f"{d.isoformat()}T07:30:00",
            kind="cycling",
            duration_min=45.0,
            moving_min=30.0,
            source="garmin",
        ),
        new_event(
            "workout", ts=f"{d.isoformat()}T19:00:00", kind="hiking", duration_min=60.0
        ),
        new_event("meal", ts=f"{d.isoformat()}T13:00:00", kcal=800.0, protein_g=50.0),
        new_event("meal", ts=f"{d.isoformat()}T19:30:00", kcal=700.0, protein_g=40.0),
    ]


def _payload(tmp_path: Path) -> dict:
    log = _write_log(tmp_path, _sample_events())
    return build_payload(
        log_path=log,
        profile_path=tmp_path / "missing-profile.md",
        goals_path=tmp_path / "missing-goals.md",
        today=TODAY,
    )


def test_payload_series_shapes(tmp_path: Path) -> None:
    payload = _payload(tmp_path)
    day = (TODAY - timedelta(days=3)).isoformat()

    assert payload["generated"] == TODAY.isoformat()
    assert payload["weight"] is not None
    raw_days = [p for p in payload["weight"]["grid"] if p["raw"] is not None]
    assert len(raw_days) == 2

    night = next(p for p in payload["sleep"]["days"] if p["d"] == day)
    assert night["deep"] == 120 and night["score"] == 70
    assert night["bed_off"] == 735  # 00:15 -> 735 minutes past noon

    rec = next(p for p in payload["recovery"]["days"] if p["d"] == day)
    assert rec["hrv"] == 52 and rec["stress"] == 25  # merged across field-groups

    steps = next(p for p in payload["steps"]["days"] if p["d"] == day)
    assert steps["count"] == 8000

    nutrition = next(p for p in payload["nutrition"]["days"] if p["d"] == day)
    assert nutrition["kcal"] == 1500 and nutrition["protein"] == 90


def test_payload_workout_weeks_fold_kinds_and_prefer_moving(tmp_path: Path) -> None:
    payload = _payload(tmp_path)
    weeks = payload["workouts"]["weeks"]
    kinds = ["cycling", "strength", "yoga", "run", "другое"]
    assert payload["workouts"]["kinds"] == kinds
    week = next(w for w in weeks if w["by_kind"])
    assert week["by_kind"]["cycling"] == 30.0  # moving_min, not duration_min
    assert week["by_kind"]["другое"] == 60.0  # hiking folds into the tail bucket
    assert week["total"] == 90.0


def test_payload_degrades_without_profile(tmp_path: Path) -> None:
    payload = _payload(tmp_path)
    # No profile/goals: targets absent but the page still gets every series.
    assert payload["nutrition"]["kcal_target"] is None
    assert payload["tiles"]["projection"] is None
    assert payload["sleep"]["days"]


def test_render_embeds_payload_and_strips_marker(tmp_path: Path) -> None:
    payload = _payload(tmp_path)
    html = render_html(payload)
    assert "__DATA__" not in html
    match = re.search(r"const DATA = (\{.*?\});\n", html, re.S)
    assert match is not None
    assert json.loads(match.group(1)) == payload


def test_write_dashboard_and_cli(tmp_path: Path) -> None:
    log = _write_log(tmp_path, _sample_events())
    out = tmp_path / "dash.html"
    payload = build_payload(
        log_path=log,
        profile_path=tmp_path / "x",
        goals_path=tmp_path / "y",
        today=TODAY,
    )
    written = write_dashboard(payload, out)
    assert written == out and out.stat().st_size > 10_000

    out2 = tmp_path / "dash2.html"
    code = main(
        [
            "--log", str(log),
            "--profile", str(tmp_path / "x"),
            "--goals", str(tmp_path / "y"),
            "--out", str(out2),
            "--as-of", TODAY.isoformat(),
        ]
    )
    assert code == 0 and out2.exists()


def test_supersede_applies_to_series(tmp_path: Path) -> None:
    d = TODAY - timedelta(days=2)
    original = new_event(
        "sleep", ts=f"{d.isoformat()}T12:00:00", hours=6.0, source="garmin"
    )
    corrected = new_event(
        "sleep",
        ts=f"{d.isoformat()}T12:00:00",
        hours=6.0,
        deep_min=100,
        rem_min=30,
        light_min=200,
        awake_min=5,
        source="garmin",
    )
    log = _write_log(tmp_path, [original, corrected])
    payload = build_payload(
        log_path=log,
        profile_path=tmp_path / "x",
        goals_path=tmp_path / "y",
        today=TODAY,
    )
    nights = [p for p in payload["sleep"]["days"] if p["hours"] is not None]
    assert len(nights) == 1
    assert nights[0]["deep"] == 100  # the correction wins


def test_payload_waist_lists_every_measurement(tmp_path: Path) -> None:
    early = TODAY - timedelta(days=120)
    recent = TODAY - timedelta(days=1)
    log = _write_log(
        tmp_path,
        [
            new_event("waist", ts=f"{early.isoformat()}T07:30:00", cm=97.0),
            new_event("waist", ts=f"{recent.isoformat()}T07:30:00", cm=95.0),
            new_event("waist", ts=f"{recent.isoformat()}T07:40:00", cm=94.5),
        ],
    )
    payload = build_payload(
        log_path=log,
        profile_path=tmp_path / "x",
        goals_path=tmp_path / "y",
        today=TODAY,
    )
    assert payload["waist"] == [
        {"d": early.isoformat(), "cm": 97.0},
        {"d": recent.isoformat(), "cm": 94.5},  # a re-measure that day wins
    ]
