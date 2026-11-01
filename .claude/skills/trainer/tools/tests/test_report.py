"""Real tests for tools/report.py — rollup math + nudge composition/rendering.

Hand-computed fixtures, no mocks. Events are written through the real
tools.log append path and read back; determinism comes from the ``today=`` /
``--as-of`` parameter, not from patching the clock.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from tools.log import append_event
from tools.metrics import Goals, MacroTargets, Profile, TrendPoint, WeightTrend
from tools.report import (
    _SPARSE_NUTRITION_MSG,
    DailyNudge,
    HrvWeekChange,
    build_nudge,
    hrv_week_change,
    late_bedtime_streak,
    load_and_build_nudge,
    main,
    render_nudge,
    render_rollups,
    summarize_week,
    weekly_rollups,
    write_today,
)
from tools.schema import Event, new_event

WEEK_START = date(2026, 6, 1)  # Monday, ISO week 23
TODAY = date(2026, 6, 30)  # Tuesday, well after WEEK_START

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ev(etype: str, day: date, **fields: object) -> Event:
    return new_event(etype, ts=f"{day.isoformat()}T08:00:00", **fields)  # type: ignore[arg-type]


def _write_log(tmp_path: Path, events: list[Event]) -> Path:
    path = tmp_path / "log.jsonl"
    for event in events:
        append_event(event, path=path)
    return path


def _trend(points: list[tuple[date, float]]) -> WeightTrend:
    tps = tuple(TrendPoint(day=d, raw_kg=kg, ema_kg=kg) for d, kg in points)
    return WeightTrend(
        points=tps,
        span_days=10,
        alpha=2 / 11,
        latest_ema_kg=tps[-1].ema_kg if tps else None,
        latest_day=tps[-1].day if tps else None,
    )


def _full_profile() -> Profile:
    return Profile(
        weight_kg=80.0, height_cm=180.0, age=30.0, sex="male", activity="moderate"
    )


# ---------------------------------------------------------------------------
# Rollup math
# ---------------------------------------------------------------------------


def test_summarize_week_meals_totals_and_avgs() -> None:
    events = [
        _ev("meal", WEEK_START, kcal=600.0, protein_g=40.0, notes=""),
        _ev("meal", WEEK_START, kcal=500.0, protein_g=30.0, notes=""),
        _ev(
            "meal", WEEK_START + timedelta(days=1), kcal=700.0, protein_g=50.0, notes=""
        ),
    ]
    rollup = summarize_week(events, week_start=WEEK_START, today=TODAY)
    m = rollup.meals
    assert m.total_kcal == 1800.0
    assert m.meal_count == 3
    assert m.logged_days == 2
    assert m.avg_kcal_per_logged_day == 900.0


def test_summarize_week_protein_avg_per_logged_day() -> None:
    events = [
        _ev("meal", WEEK_START, kcal=600.0, protein_g=40.0, notes=""),
        _ev("meal", WEEK_START, kcal=500.0, protein_g=30.0, notes=""),
        _ev(
            "meal", WEEK_START + timedelta(days=1), kcal=700.0, protein_g=50.0, notes=""
        ),
    ]
    m = summarize_week(events, week_start=WEEK_START, today=TODAY).meals
    # divisor is logged_days (2), not 7: (40+30+50)/2 == 60
    assert m.avg_protein_per_logged_day == 60.0


def test_summarize_week_workouts_by_kind() -> None:
    events = [
        _ev("workout", WEEK_START, kind="strength", duration_min=30.0, notes=""),
        _ev(
            "workout",
            WEEK_START + timedelta(days=2),
            kind="strength",
            duration_min=40.0,
            notes="",
        ),
        _ev(
            "workout",
            WEEK_START + timedelta(days=3),
            kind="run",
            duration_min=25.0,
            notes="",
        ),
    ]
    w = summarize_week(events, week_start=WEEK_START, today=TODAY).workouts
    assert w.count == 3
    assert w.total_minutes == 95.0
    assert w.by_kind == (("strength", 2), ("run", 1))
    assert w.minutes_by_kind == (("strength", 70.0), ("run", 25.0))


def test_summarize_week_sleep_steps_recovery_averages() -> None:
    events = [
        _ev("sleep", WEEK_START, hours=8.0, quality=4),
        _ev("sleep", WEEK_START + timedelta(days=1), hours=6.0, quality=2),
        _ev("steps", WEEK_START, count=10000),
        _ev("steps", WEEK_START + timedelta(days=1), count=8000),
        _ev("recovery", WEEK_START, soreness=4, stress=3, notes=""),
        _ev("recovery", WEEK_START + timedelta(days=1), soreness=2, stress=1, notes=""),
    ]
    r = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert r.sleep.avg_hours == 7.0
    assert r.sleep.avg_quality == 3.0
    assert r.steps.avg_steps == 9000.0
    assert r.steps.total_steps == 18000
    assert r.recovery.avg_soreness == 3.0
    assert r.recovery.avg_stress == 2.0


def test_summarize_week_sleep_without_quality_does_not_crash(
    tmp_path: Path,
) -> None:
    # `quality` is optional on sleep events (Garmin imports and lightweight
    # manual logs omit it), so a real week mixes quality-bearing and
    # quality-less nights. _sleep_summary must average only present qualities
    # and never KeyError on a missing field through the full report path.
    events = [
        _ev("sleep", WEEK_START, hours=8.0, quality=4),  # with quality
        _ev("sleep", WEEK_START + timedelta(days=1), hours=6.0, source="garmin"),
    ]
    sleep = summarize_week(events, week_start=WEEK_START, today=TODAY).sleep
    assert sleep.logged_nights == 2
    assert sleep.avg_hours == 7.0  # both nights averaged
    assert sleep.avg_quality == 4.0  # only the one present quality value

    # A week with no qualities at all keeps avg_quality None (not 0/crash).
    none_events = [_ev("sleep", WEEK_START, hours=7.5, source="garmin")]
    sleep_none = summarize_week(none_events, week_start=WEEK_START, today=TODAY).sleep
    assert sleep_none.avg_hours == 7.5
    assert sleep_none.avg_quality is None

    # And the full rollup + nudge paths must not crash on quality-less sleep.
    this_week_start = TODAY - timedelta(days=TODAY.weekday())
    recent_events = [
        _ev("sleep", this_week_start, hours=8.0, quality=4),
        _ev("sleep", this_week_start + timedelta(days=1), hours=6.0, source="garmin"),
    ]
    path = _write_log(tmp_path, recent_events)
    summary = weekly_rollups(path, weeks=1, today=TODAY)
    week_sleep = summary.weeks[-1].sleep
    assert week_sleep.avg_hours == 7.0
    assert week_sleep.avg_quality == 4.0
    nudge = load_and_build_nudge(
        log_path=path,
        profile_path=tmp_path / "nope.md",
        goals_path=tmp_path / "nope2.md",
        today=TODAY,
    )
    assert isinstance(nudge, DailyNudge)


def test_summarize_week_weight_uses_trend_ema() -> None:
    events = [
        _ev("weight", WEEK_START, kg=80.0),
        _ev("weight", WEEK_START, kg=82.0),  # same-day -> averaged to 81
        _ev("weight", WEEK_START + timedelta(days=6), kg=79.0),
    ]
    trend = _trend(
        [
            (WEEK_START - timedelta(days=1), 81.0),  # outside the week, ignored
            (WEEK_START, 81.0),
            (WEEK_START + timedelta(days=6), 79.0),
        ]
    )
    ws = summarize_week(events, week_start=WEEK_START, today=TODAY, trend=trend).weight
    assert ws.logged_days == 2
    assert ws.avg_kg == 80.0  # mean of daily means (81, 79)
    assert ws.start_ema_kg == 81.0
    assert ws.end_ema_kg == 79.0
    assert ws.ema_delta_kg == -2.0


def test_summarize_week_one_sided_recovery_events_do_not_crash(
    tmp_path: Path,
) -> None:
    # Recovery requires only one of soreness/stress/notes, so a real week can
    # mix soreness-only, stress-only and notes-only entries. _recovery_summary
    # must average only present values and never KeyError on a missing field.
    events = [
        _ev("recovery", WEEK_START, soreness=4),  # soreness only
        _ev("recovery", WEEK_START + timedelta(days=1), soreness=2),
        _ev("recovery", WEEK_START + timedelta(days=2), stress=5),  # stress only
        _ev("recovery", WEEK_START + timedelta(days=3), notes="tired"),  # notes only
    ]
    rec = summarize_week(events, week_start=WEEK_START, today=TODAY).recovery
    assert rec.logged_days == 4
    assert rec.avg_soreness == 3.0  # mean of the two present soreness values
    assert rec.avg_stress == 5.0  # the single present stress value

    # And the full rollup + nudge paths must not crash on this data either.
    # Log into the week containing TODAY so weeks=1 picks it up.
    this_week_start = TODAY - timedelta(days=TODAY.weekday())
    recent_events = [
        _ev("recovery", this_week_start, soreness=4),
        _ev("recovery", this_week_start + timedelta(days=1), soreness=2),
        _ev("recovery", this_week_start + timedelta(days=2), stress=5),
        _ev("recovery", this_week_start + timedelta(days=3), notes="tired"),
    ]
    path = _write_log(tmp_path, recent_events)
    summary = weekly_rollups(path, weeks=1, today=TODAY)
    week_rec = summary.weeks[-1].recovery
    assert week_rec.avg_soreness == 3.0
    assert week_rec.avg_stress == 5.0
    nudge = load_and_build_nudge(
        log_path=path,
        profile_path=tmp_path / "nope.md",
        goals_path=tmp_path / "nope2.md",
        today=TODAY,
    )
    assert isinstance(nudge, DailyNudge)


def test_summarize_week_recovery_absent_field_is_none() -> None:
    # When no event carried a given field, its average stays None (not 0/crash).
    events = [_ev("recovery", WEEK_START, notes="ok")]
    rec = summarize_week(events, week_start=WEEK_START, today=TODAY).recovery
    assert rec.logged_days == 1
    assert rec.avg_soreness is None
    assert rec.avg_stress is None


def test_summarize_week_empty_returns_none_not_zero() -> None:
    rollup = summarize_week([], week_start=WEEK_START, today=TODAY)
    assert rollup.days_with_any_event == 0
    assert rollup.meals.logged_days == 0
    assert rollup.meals.total_kcal == 0.0
    assert rollup.meals.avg_kcal_per_logged_day is None
    assert rollup.weight.avg_kg is None
    assert rollup.sleep.avg_hours is None


def test_week_boundaries_iso_monday_sunday() -> None:
    sunday = WEEK_START + timedelta(days=6)
    next_monday = WEEK_START + timedelta(days=7)
    events = [
        _ev("steps", sunday, count=5000),
        _ev("steps", next_monday, count=6000),
    ]
    this_week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert this_week.week_start.weekday() == 0
    assert this_week.steps.logged_days == 1  # only the Sunday entry
    assert this_week.iso_week == 23


def test_week_boundary_year_change() -> None:
    # 2025-12-29 is Monday of ISO week 1 of iso-year 2026.
    iso_week1_monday = date(2025, 12, 29)
    assert iso_week1_monday.isocalendar().week == 1
    rollup = summarize_week(
        [_ev("steps", date(2025, 12, 31), count=3000)],
        week_start=iso_week1_monday,
        today=TODAY,
    )
    assert rollup.iso_year == 2026
    assert rollup.iso_week == 1
    assert rollup.steps.logged_days == 1


def test_weekly_rollups_fills_empty_weeks_contiguously(tmp_path: Path) -> None:
    as_of = TODAY
    last_start = as_of - timedelta(days=as_of.weekday())
    first_start = last_start - timedelta(weeks=3)
    events = [
        _ev("steps", first_start, count=1000),
        _ev("steps", last_start, count=2000),
    ]
    path = _write_log(tmp_path, events)
    summary = weekly_rollups(path, weeks=4, today=as_of)
    assert len(summary.weeks) == 4
    assert summary.weeks[0].days_with_any_event == 1
    assert summary.weeks[1].days_with_any_event == 0
    assert summary.weeks[2].days_with_any_event == 0
    assert summary.weeks[3].days_with_any_event == 1
    # contiguous mondays
    starts = [w.week_start for w in summary.weeks]
    assert starts == [first_start + timedelta(weeks=i) for i in range(4)]


def test_weekly_rollups_partial_flag(tmp_path: Path) -> None:
    as_of = TODAY
    path = _write_log(tmp_path, [_ev("steps", as_of, count=1000)])
    summary = weekly_rollups(path, weeks=2, today=as_of)
    assert summary.weeks[0].partial is False
    assert summary.weeks[-1].partial is True


# ---------------------------------------------------------------------------
# Nudge composition / rendering
# ---------------------------------------------------------------------------


def test_build_nudge_full() -> None:
    recent = summarize_week(
        [_ev("meal", TODAY, kcal=2000.0, protein_g=160.0, notes="")],
        week_start=TODAY - timedelta(days=TODAY.weekday()),
        today=TODAY,
    )
    trend = _trend([(TODAY - timedelta(days=14), 82.0), (TODAY, 80.0)])
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=trend,
        today=TODAY,
    )
    assert nudge.bmr_tdee is not None
    assert nudge.macros is not None
    assert nudge.trend is not None
    assert nudge.rate is not None
    assert nudge.degraded is False
    assert nudge.headline


def test_build_nudge_protein_low_flag() -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    recent = summarize_week(
        [_ev("meal", week_start, kcal=2000.0, protein_g=50.0, notes="")],
        week_start=week_start,
        today=TODAY,
    )
    nudge = build_nudge(
        profile=_full_profile(),  # protein target 2.0 * 80 = 160 g
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=None,
        today=TODAY,
    )
    codes = {f.code for f in nudge.flags}
    assert "protein_low" in codes
    flag = next(f for f in nudge.flags if f.code == "protein_low")
    assert flag.severity == 2


def test_build_nudge_rate_too_fast_drives_headline() -> None:
    # ~2 kg loss/week: 84 -> 80 over 14 days on an EMA grid.
    start = TODAY - timedelta(days=14)
    points = [
        (start + timedelta(days=i), 84.0 - (4.0 * i / 14)) for i in range(15)
    ]
    trend = _trend(points)
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=None,
        trend=trend,
        today=TODAY,
    )
    assert nudge.rate is not None
    assert nudge.rate.verdict == "too_fast_loss"
    top = nudge.flags[0]
    assert top.code == "rate_too_fast"
    assert top.severity == 3
    assert nudge.headline == top.message


def test_build_nudge_no_goals_degrades() -> None:
    trend = _trend([(TODAY - timedelta(days=14), 82.0), (TODAY, 80.0)])
    nudge = build_nudge(
        profile=_full_profile(),
        goals=None,
        recent=None,
        trend=trend,
        today=TODAY,
    )
    assert nudge.projection is None
    assert "goals.target_kg" in nudge.missing
    assert nudge.degraded is True
    assert nudge.headline


def test_build_nudge_no_weigh_in_flag() -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    recent = summarize_week(
        [_ev("meal", week_start, kcal=2000.0, protein_g=160.0, notes="")],
        week_start=week_start,
        today=TODAY,
    )
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=None,
        today=TODAY,
    )
    assert "no_weigh_in" in {f.code for f in nudge.flags}
    assert "log:weight" in nudge.missing


def test_flags_sorted_severity_then_code() -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    # low protein (sev2 protein_low), no weigh-in (sev2), low sleep (sev1)
    recent = summarize_week(
        [
            _ev("meal", week_start, kcal=1500.0, protein_g=40.0, notes=""),
            _ev("sleep", week_start, hours=5.0, quality=2),
        ],
        week_start=week_start,
        today=TODAY,
    )
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=None,
        today=TODAY,
    )
    severities = [f.severity for f in nudge.flags]
    assert severities == sorted(severities, reverse=True)
    # within same severity, code ascending
    sev2 = [f.code for f in nudge.flags if f.severity == 2]
    assert sev2 == sorted(sev2)


def test_render_nudge_well_formed_when_degraded() -> None:
    nudge = build_nudge(
        profile=None, goals=None, recent=None, trend=None, today=TODAY
    )
    text = render_nudge(nudge)
    for header in ("# Today", "## Targets", "## Trend & rate", "## Flags"):
        assert header in text
    assert "None" not in text


def test_render_nudge_contains_targets() -> None:
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=None,
        trend=None,
        today=TODAY,
    )
    assert nudge.macros is not None
    text = render_nudge(nudge)
    assert f"{nudge.macros.protein_g:.0f} g" in text
    assert f"{nudge.macros.kcal:.0f} kcal" in text


def test_render_nudge_pretty_strategy_label() -> None:
    # V-008: nudge/today must render `lean-bulk`, never the raw enum token.
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="lean_bulk"),
        recent=None,
        trend=None,
        today=TODAY,
    )
    text = render_nudge(nudge)
    assert "lean-bulk" in text
    assert "lean_bulk" not in text


def test_render_nudge_bmr_floor_note() -> None:
    # V-007: a floored target renders the shared plain-language Safety note,
    # not the old terse `[BMR floor]` tag. The floor is unreachable through
    # build_nudge's activity x strategy multipliers (min 1.2 x 0.85 > 1), so
    # swap in a floored MacroTargets and exercise the pure renderer directly.
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=None,
        trend=None,
        today=TODAY,
    )
    assert nudge.macros is not None
    floored = replace(
        nudge,
        macros=MacroTargets(
            strategy="cut",
            kcal=1600.0,
            protein_g=150.0,
            fat_g=53.0,
            carbs_g=131.0,
            bmr_floored=True,
        ),
    )
    text = render_nudge(floored)
    assert "Safety:" in text
    assert "raised to BMR" in text
    assert "[BMR floor]" not in text


def test_render_rollups_table(tmp_path: Path) -> None:
    path = _write_log(tmp_path, [_ev("steps", TODAY, count=5000)])
    summary = weekly_rollups(path, weeks=2, today=TODAY)
    text = render_rollups(summary)
    assert "| Week start |" in text
    for week in summary.weeks:
        assert str(week.week_start) in text


def test_render_rollups_rounds_averages_no_long_float_tails(
    tmp_path: Path,
) -> None:
    # kcal/protein/sleep/steps values chosen to produce a repeating decimal
    # mean, so unrounded display (the `'0'`/`'1'` width-spec bug) would show a
    # long float tail like "1833.3333333333333" instead of a rounded value.
    week_start = _week_start_for(TODAY)
    events = [
        _ev("meal", week_start, kcal=1000.0, protein_g=100.0),
        _ev("meal", week_start + timedelta(days=1), kcal=2000.0, protein_g=150.0),
        _ev("meal", week_start + timedelta(days=2), kcal=2500.0, protein_g=175.0),
        _ev("sleep", week_start, hours=7.1),
        _ev("sleep", week_start + timedelta(days=1), hours=7.2),
        _ev("sleep", week_start + timedelta(days=2), hours=7.35),
    ]
    path = _write_log(tmp_path, events)
    summary = weekly_rollups(path, weeks=1, today=week_start + timedelta(days=6))
    week = summary.weeks[0]
    # Unrounded sanity check: these really are repeating/long decimals.
    assert week.meals.avg_kcal_per_logged_day is not None
    assert len(repr(week.meals.avg_kcal_per_logged_day)) > 6
    text = render_rollups(summary)
    assert "1833" in text  # (1000+2000+2500)/3 rounded to nearest int
    assert "1833.3" not in text
    assert "7.2" in text  # (7.1+7.2+7.35)/3 = 7.2166... rounded to 1 decimal
    assert "7.21666" not in text
    for line in text.splitlines():
        if not line.startswith("|"):
            continue  # cells may hold compound values ("7.2/78"), so check
        for num in re.findall(r"\d+\.\d+", line):  # every numeric token
            frac = num.split(".", 1)[1]
            assert len(frac) <= 1, (
                f"unrounded float tail in rollup row: {num!r} in {line!r}"
            )


def _week_start_for(day: date) -> date:
    return day - timedelta(days=day.weekday())


def test_write_today_overwrites(tmp_path: Path) -> None:
    out = tmp_path / "today.md"
    n1 = build_nudge(
        profile=None, goals=None, recent=None, trend=None, today=date(2026, 6, 1)
    )
    n2 = build_nudge(
        profile=None, goals=None, recent=None, trend=None, today=date(2026, 6, 2)
    )
    write_today(n1, out)
    returned = write_today(n2, out)
    assert returned == out
    content = out.read_text(encoding="utf-8")
    assert content == render_nudge(n2)
    assert "2026-06-01" not in content


def test_load_and_build_nudge_missing_profile(tmp_path: Path) -> None:
    path = _write_log(tmp_path, [_ev("weight", TODAY, kg=80.0)])
    nudge = load_and_build_nudge(
        log_path=path,
        profile_path=tmp_path / "nope.md",
        goals_path=tmp_path / "nope2.md",
        today=TODAY,
    )
    assert isinstance(nudge, DailyNudge)
    assert "profile" in nudge.missing
    assert nudge.degraded is True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_nudge_json_as_of(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path, [_ev("weight", TODAY, kg=80.0)])
    rc = main(
        [
            "--log", str(path),
            "--profile", str(tmp_path / "nope.md"),
            "--goals", str(tmp_path / "nope2.md"),
            "--json",
            "--as-of", "2026-06-30",
            "nudge",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["as_of"] == "2026-06-30"


def test_cli_rollup_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_log(tmp_path, [_ev("steps", TODAY, count=5000)])
    rc = main(["--log", str(path), "--as-of", "2026-06-30", "rollup", "--weeks", "2"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Week start" in out


def test_cli_nudge_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_log(tmp_path, [_ev("weight", TODAY, kg=80.0)])
    out = tmp_path / "today.md"
    rc = main(
        [
            "--log", str(path),
            "--profile", str(tmp_path / "nope.md"),
            "--goals", str(tmp_path / "nope2.md"),
            "--as-of", "2026-06-30",
            "nudge", "--write", "--out", str(out),
        ]
    )
    assert rc == 0
    assert out.exists()
    assert "# Today — 2026-06-30" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Phase 5 — adherence summary + sparse nutrition + readiness surfacing
# ---------------------------------------------------------------------------


def test_summarize_week_adherence_summary() -> None:
    events = [
        _ev("adherence", WEEK_START, status="under"),
        _ev("adherence", WEEK_START, status="on-plan"),
        _ev("adherence", WEEK_START + timedelta(days=1), status="under"),
    ]
    a = summarize_week(events, week_start=WEEK_START, today=TODAY).adherence
    assert a.logged_days == 2
    assert a.count == 3
    assert a.by_status == (("under", 2), ("on-plan", 1))


def test_nutrition_sparse_when_few_meal_days() -> None:
    events = [
        _ev("meal", WEEK_START + timedelta(days=i), kcal=2000.0, protein_g=100.0)
        for i in range(3)
    ]
    r = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert r.partial is False
    assert r.nutrition_coverage_days == 3
    assert r.nutrition_sparse is True


def test_adherence_soft_coverage_prevents_sparse() -> None:
    events = [
        _ev("meal", WEEK_START, kcal=2000.0, protein_g=100.0),
        _ev("meal", WEEK_START + timedelta(days=1), kcal=2000.0, protein_g=100.0),
        _ev("adherence", WEEK_START + timedelta(days=2), status="on-plan"),
        _ev("adherence", WEEK_START + timedelta(days=3), status="over"),
    ]
    r = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert r.nutrition_coverage_days == 4  # 2 meal-days ∪ 2 adherence-days
    assert r.nutrition_sparse is False


def test_meal_and_adherence_same_day_union_not_double_counted() -> None:
    events = [
        _ev("meal", WEEK_START, kcal=2000.0, protein_g=100.0),
        _ev("adherence", WEEK_START, status="on-plan"),  # same day as the meal
        _ev("meal", WEEK_START + timedelta(days=1), kcal=2000.0, protein_g=100.0),
    ]
    r = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert r.nutrition_coverage_days == 2  # union, not 3
    assert r.nutrition_sparse is True


def test_partial_week_never_sparse(tmp_path: Path) -> None:
    this_week_start = TODAY - timedelta(days=TODAY.weekday())
    r = summarize_week(
        [_ev("meal", this_week_start, kcal=2000.0, protein_g=100.0)],
        week_start=this_week_start,
        today=TODAY,
    )
    assert r.partial is True
    assert r.nutrition_sparse is False


def test_full_nutrition_week_not_sparse() -> None:
    events = [
        _ev("meal", WEEK_START + timedelta(days=i), kcal=2000.0, protein_g=100.0)
        for i in range(4)
    ]
    r = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert r.nutrition_coverage_days == 4
    assert r.nutrition_sparse is False


def test_render_rollups_shows_sparse_marker_and_footnote(tmp_path: Path) -> None:
    # A completed week with only 1 meal-day -> sparse.
    events = [_ev("meal", WEEK_START, kcal=2000.0, protein_g=100.0)]
    path = _write_log(tmp_path, events)
    summary = weekly_rollups(path, weeks=6, today=TODAY)
    text = render_rollups(summary)
    assert "nutr" in text
    assert "!" in text
    assert _SPARSE_NUTRITION_MSG in text


def test_render_rollups_no_footnote_when_not_sparse(tmp_path: Path) -> None:
    events = [
        _ev("meal", WEEK_START + timedelta(days=i), kcal=2000.0, protein_g=100.0)
        for i in range(4)
    ]
    path = _write_log(tmp_path, events)
    summary = weekly_rollups(path, weeks=1, today=TODAY)
    text = render_rollups(summary)
    assert _SPARSE_NUTRITION_MSG not in text


def test_cli_rollup_json_exposes_sparse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events = [
        _ev("meal", WEEK_START, kcal=2000.0, protein_g=100.0),
        _ev("adherence", WEEK_START + timedelta(days=1), status="on-plan"),
    ]
    path = _write_log(tmp_path, events)
    rc = main(
        [
            "--log", str(path), "--as-of", "2026-06-30",
            "--json", "rollup", "--weeks", "6",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    wk = next(w for w in payload["weeks"] if w["week_start"] == WEEK_START.isoformat())
    assert wk["nutrition_sparse"] is True
    assert wk["nutrition_coverage_days"] == 2  # 1 meal-day ∪ 1 adherence-day
    assert "adherence" in wk
    assert "by_status" in wk["adherence"]


def test_recovery_summary_readiness_latest_and_avg() -> None:
    # Out-of-append-order days prove "latest" is max-by-ts, not last-in-list.
    events = [
        _ev("recovery", WEEK_START + timedelta(days=2), readiness=50),  # latest day
        _ev("recovery", WEEK_START, readiness=60),
        _ev("recovery", WEEK_START + timedelta(days=1), readiness=30),
    ]
    rec = summarize_week(events, week_start=WEEK_START, today=TODAY).recovery
    assert rec.avg_readiness == pytest.approx((60 + 30 + 50) / 3)
    assert rec.latest_readiness == 50


def test_recovery_summary_readiness_absent_is_none() -> None:
    events = [_ev("recovery", WEEK_START, soreness=3, notes="ok")]
    rec = summarize_week(events, week_start=WEEK_START, today=TODAY).recovery
    assert rec.avg_readiness is None
    assert rec.latest_readiness is None


def test_build_nudge_low_readiness_drives_headline() -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    recent = summarize_week(
        [_ev("recovery", week_start, readiness=30)],
        week_start=week_start,
        today=TODAY,
    )
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=None,
        today=TODAY,
    )
    codes = {f.code for f in nudge.flags}
    assert "low_readiness" in codes
    flag = next(f for f in nudge.flags if f.code == "low_readiness")
    assert flag.severity == 3
    assert nudge.flags[0].code == "low_readiness"
    assert nudge.headline == nudge.flags[0].message


def test_build_nudge_low_readiness_beats_other_act_flags() -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    recent = summarize_week(
        [_ev("recovery", week_start, readiness=25)],
        week_start=week_start,
        today=TODAY,
    )
    # ~2 kg loss/week also triggers a sev-3 rate_too_fast flag.
    start = TODAY - timedelta(days=14)
    points = [(start + timedelta(days=i), 84.0 - (4.0 * i / 14)) for i in range(15)]
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=_trend(points),
        today=TODAY,
    )
    codes = {f.code for f in nudge.flags}
    assert {"low_readiness", "rate_too_fast"} <= codes
    assert nudge.flags[0].code == "low_readiness"  # code sort tie-break
    assert nudge.headline == nudge.flags[0].message


def test_build_nudge_readiness_ok_no_flag() -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    recent = summarize_week(
        [_ev("recovery", week_start, readiness=70)],
        week_start=week_start,
        today=TODAY,
    )
    nudge = build_nudge(
        profile=_full_profile(),
        goals=Goals(target_kg=75.0, strategy="cut"),
        recent=recent,
        trend=None,
        today=TODAY,
    )
    assert "low_readiness" not in {f.code for f in nudge.flags}


def test_load_and_build_nudge_low_readiness_end_to_end(tmp_path: Path) -> None:
    week_start = TODAY - timedelta(days=TODAY.weekday())
    path = _write_log(tmp_path, [_ev("recovery", week_start, readiness=30)])
    nudge = load_and_build_nudge(
        log_path=path,
        profile_path=tmp_path / "nope.md",
        goals_path=tmp_path / "nope2.md",
        today=TODAY,
    )
    assert nudge.flags[0].code == "low_readiness"
    assert "back off" in nudge.headline.lower()


# ---------------------------------------------------------------------------
# Corrections supersede (same-(type, ts) last-wins for workout/sleep)
# ---------------------------------------------------------------------------


def test_summarize_week_correction_supersedes_workout() -> None:
    ts_day = WEEK_START
    original = new_event(
        "workout",
        ts=f"{ts_day.isoformat()}T09:23:27",
        kind="cycling",
        duration_min=39.84,
        source="garmin",
    )
    corrected = new_event(
        "workout",
        ts=f"{ts_day.isoformat()}T09:23:27",
        kind="cycling",
        duration_min=39.84,
        moving_min=20.5,
        source="garmin",
    )
    week = summarize_week([original, corrected], week_start=WEEK_START, today=TODAY)
    assert week.workouts.count == 1  # not double-counted
    assert week.workouts.total_minutes == 39.84
    assert week.workouts.total_active_minutes == 20.5


def test_summarize_week_same_ts_meals_both_count() -> None:
    # Meals logged in one batch share a ts and are NOT corrections.
    events = [
        _ev("meal", WEEK_START, kcal=500.0, protein_g=30.0),
        _ev("meal", WEEK_START, kcal=700.0, protein_g=40.0),
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert week.meals.meal_count == 2
    assert week.meals.total_kcal == 1200.0


def test_summarize_week_same_day_recovery_field_groups_both_count() -> None:
    # hrv row + standalone stress_avg row share the noon ts; both must survive.
    ts = f"{WEEK_START.isoformat()}T12:00:00"
    events = [
        new_event("recovery", ts=ts, hrv=52, rhr=47, source="garmin"),
        new_event("recovery", ts=ts, stress_avg=21, source="garmin"),
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert week.recovery.avg_hrv == 52.0
    assert week.recovery.avg_stress_avg == 21.0
    assert week.recovery.logged_days == 1  # one day, two field-groups


def test_summarize_week_recovery_correction_supersedes_per_metric() -> None:
    # A sync before wake-up logged partial rhr + no readiness; the converging
    # correction carries only the changed/missing metrics at the same ts.
    ts = f"{WEEK_START.isoformat()}T12:00:00"
    events = [
        new_event("recovery", ts=ts, hrv=54, rhr=52, body_battery=21, source="garmin"),
        new_event("recovery", ts=ts, stress_avg=25, source="garmin"),
        new_event("recovery", ts=ts, rhr=48, readiness=60, source="garmin"),
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert week.recovery.avg_rhr == 48.0  # not (52 + 48) / 2
    assert week.recovery.avg_hrv == 54.0  # untouched metric survives
    assert week.recovery.avg_stress_avg == 25.0
    assert week.recovery.latest_readiness == 60
    assert week.recovery.logged_days == 1


def test_summarize_week_steps_correction_supersedes() -> None:
    ts = f"{WEEK_START.isoformat()}T12:00:00"
    events = [
        new_event("steps", ts=ts, count=7095, source="garmin"),
        new_event("steps", ts=ts, count=8778, source="garmin"),
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert week.steps.total_steps == 8778
    assert week.steps.logged_days == 1


# ---------------------------------------------------------------------------
# New weekly aggregates: active minutes, sleep score/bedtime, hrv/rhr/stress
# ---------------------------------------------------------------------------


def test_workout_active_minutes_prefer_moving_time() -> None:
    events = [
        new_event(
            "workout",
            ts=f"{WEEK_START.isoformat()}T07:00:00",
            kind="cycling",
            duration_min=91.08,
            moving_min=53.77,
            source="garmin",
        ),
        _ev("workout", WEEK_START + timedelta(days=1), kind="strength",
            duration_min=45.0),
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    assert week.workouts.total_minutes == pytest.approx(136.08)
    assert week.workouts.total_active_minutes == pytest.approx(98.77)  # 53.77 + 45


def test_sleep_summary_score_and_bedtime_stats() -> None:
    days = [WEEK_START + timedelta(days=i) for i in range(5)]
    bedtimes = ["23:20", "23:45", "00:00", "00:40", "23:55"]
    scores = [70, 80, 75, 60, 90]
    events = [
        _ev("sleep", d, hours=7.0, bedtime=b, score=s)
        for d, b, s in zip(days, bedtimes, scores, strict=True)
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    s = week.sleep
    assert s.avg_score == 75.0
    assert s.nights_with_bedtime == 5
    assert s.nights_bedtime_before_midnight == 3  # 23:20, 23:45, 23:55
    assert s.nights_bedtime_in_target == 3  # 23:45, 00:00, 23:55
    assert s.median_bedtime == "23:55"
    # Circular mean: offsets 680,705,720,760,715 -> 716 -> 23:56.
    assert s.avg_bedtime == "23:56"


def test_recovery_summary_hrv_rhr_stress_averages() -> None:
    events = [
        new_event(
            "recovery",
            ts=f"{(WEEK_START + timedelta(days=i)).isoformat()}T12:00:00",
            hrv=50 + i,
            rhr=48 - i,
            source="garmin",
        )
        for i in range(3)
    ] + [
        new_event(
            "recovery",
            ts=f"{(WEEK_START + timedelta(days=i)).isoformat()}T12:00:00",
            stress_avg=20 + 10 * i,
            source="garmin",
        )
        for i in range(3)
    ]
    week = summarize_week(events, week_start=WEEK_START, today=TODAY)
    r = week.recovery
    assert r.avg_hrv == 51.0
    assert r.avg_rhr == 47.0
    assert r.avg_stress_avg == 30.0
    assert r.logged_days == 3


def test_render_rollups_shows_bed_and_hrv_columns(tmp_path: Path) -> None:
    week_start = _week_start_for(TODAY) - timedelta(weeks=1)
    events = [
        _ev("sleep", week_start, hours=7.0, bedtime="23:45", score=80),
        new_event(
            "recovery",
            ts=f"{week_start.isoformat()}T12:00:00",
            hrv=52,
            rhr=47,
            source="garmin",
        ),
        new_event(
            "recovery",
            ts=f"{week_start.isoformat()}T12:00:00",
            stress_avg=21,
            source="garmin",
        ),
    ]
    path = _write_log(tmp_path, events)
    text = render_rollups(weekly_rollups(path, weeks=2, today=TODAY))
    assert "23:45 (1/1 of 1)" in text
    assert "52/47/21" in text
    assert "7.0/80" in text


# ---------------------------------------------------------------------------
# HRV week-over-week change + late-bedtime streak
# ---------------------------------------------------------------------------


def _hrv_events(day_values: list[tuple[date, int]]) -> list[Event]:
    return [
        new_event(
            "recovery", ts=f"{d.isoformat()}T12:00:00", hrv=v, source="garmin"
        )
        for d, v in day_values
    ]


def test_hrv_week_change_detects_drop() -> None:
    prev = [(TODAY - timedelta(days=13 - i), 60) for i in range(7)]
    cur = [(TODAY - timedelta(days=6 - i), 51) for i in range(7)]
    change = hrv_week_change(_hrv_events(prev + cur), today=TODAY)
    assert change is not None
    assert change.current_avg_ms == 51.0
    assert change.previous_avg_ms == 60.0
    assert round(change.change_pct, 1) == -15.0


def test_hrv_week_change_needs_min_days_per_window() -> None:
    prev = [(TODAY - timedelta(days=13), 60), (TODAY - timedelta(days=12), 60)]
    cur = [(TODAY - timedelta(days=6 - i), 50) for i in range(7)]
    assert hrv_week_change(_hrv_events(prev + cur), today=TODAY) is None


def test_hrv_drop_flag_fires_via_build_nudge() -> None:
    nudge = build_nudge(
        profile=None,
        goals=None,
        recent=None,
        trend=None,
        today=TODAY,
        hrv_change=HrvWeekChange(
            current_avg_ms=51.0, previous_avg_ms=60.0, change_pct=-15.0
        ),
    )
    codes = {f.code for f in nudge.flags}
    assert "hrv_drop" in codes
    assert "15%" in next(f for f in nudge.flags if f.code == "hrv_drop").message


def test_hrv_small_drop_no_flag() -> None:
    nudge = build_nudge(
        profile=None,
        goals=None,
        recent=None,
        trend=None,
        today=TODAY,
        hrv_change=HrvWeekChange(
            current_avg_ms=57.0, previous_avg_ms=60.0, change_pct=-5.0
        ),
    )
    assert "hrv_drop" not in {f.code for f in nudge.flags}


def test_late_bedtime_streak_counts_trailing_after_midnight() -> None:
    days = [TODAY - timedelta(days=i) for i in range(5)]  # newest first
    bedtimes = ["00:31", "01:05", "00:01", "23:50", "00:45"]  # streak = 3
    events = [
        _ev("sleep", d, hours=7.0, bedtime=b)
        for d, b in zip(days, bedtimes, strict=True)
    ]
    assert late_bedtime_streak(events, today=TODAY) == 3


def test_late_bedtime_streak_midnight_exactly_is_on_target() -> None:
    events = [
        _ev("sleep", TODAY - timedelta(days=1), hours=7.0, bedtime="00:30"),
        _ev("sleep", TODAY, hours=7.0, bedtime="00:00"),
    ]
    assert late_bedtime_streak(events, today=TODAY) == 0


def test_late_bedtime_streak_missing_bedtime_does_not_break() -> None:
    events = [
        _ev("sleep", TODAY - timedelta(days=2), hours=7.0, bedtime="00:20"),
        _ev("sleep", TODAY - timedelta(days=1), hours=7.0),  # watch uncharged
        _ev("sleep", TODAY, hours=7.0, bedtime="00:10"),
    ]
    assert late_bedtime_streak(events, today=TODAY) == 2


def test_late_bedtime_flag_via_build_nudge() -> None:
    nudge = build_nudge(
        profile=None,
        goals=None,
        recent=None,
        trend=None,
        today=TODAY,
        late_bedtimes=4,
    )
    flag = next(f for f in nudge.flags if f.code == "late_bedtimes")
    assert flag.severity == 2
    assert "4 nights" in flag.message


def test_load_and_build_nudge_wires_hrv_and_bedtime(tmp_path: Path) -> None:
    events = _hrv_events(
        [(TODAY - timedelta(days=13 - i), 60) for i in range(7)]
        + [(TODAY - timedelta(days=6 - i), 48) for i in range(7)]
    ) + [
        _ev("sleep", TODAY - timedelta(days=i), hours=7.5, bedtime="00:30")
        for i in range(3)
    ]
    path = _write_log(tmp_path, events)
    nudge = load_and_build_nudge(
        log_path=path,
        profile_path=tmp_path / "nope.md",
        goals_path=tmp_path / "nope2.md",
        today=TODAY,
    )
    codes = {f.code for f in nudge.flags}
    assert "hrv_drop" in codes and "late_bedtimes" in codes
    assert nudge.hrv_change is not None
    assert nudge.late_bedtime_streak == 3
