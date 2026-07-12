"""Real tests for tools/metrics.py — formulas verified against hand-computed values."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from tools.log import append_event
from tools.metrics import (
    _STRATEGY_TDEE_MULT,
    MetricsInputError,
    Profile,
    TrendPoint,
    WeightTrend,
    compute_bmr_tdee,
    compute_macros,
    latest_logged_weight,
    load_goals,
    load_profile,
    main,
    observed_tdee,
    parse_kv_markdown,
    project_to_goal,
    rate_of_change,
    strategy_label,
    weight_trend,
)
from tools.schema import MealEvent, WeightEvent, new_event

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _weight(day: str, kg: float) -> WeightEvent:
    return new_event("weight", ts=f"{day}T07:00:00", kg=kg)  # type: ignore[return-value]


def _meal(day: str, kcal: float, *, estimated: bool = False) -> MealEvent:
    fields: dict[str, object] = {"kcal": kcal, "protein_g": 150.0}
    if estimated:
        fields["estimated"] = True
    return new_event("meal", ts=f"{day}T12:00:00", **fields)  # type: ignore[return-value]


def _meal_days(start: str, n: int, kcal: float) -> list[MealEvent]:
    base = date.fromisoformat(start)
    return [_meal((base + timedelta(days=i)).isoformat(), kcal) for i in range(n)]


def _trend_from(points: list[tuple[str, float]]) -> WeightTrend:
    tps = tuple(
        TrendPoint(day=date.fromisoformat(d), raw_kg=kg, ema_kg=kg) for d, kg in points
    )
    return WeightTrend(
        points=tps,
        span_days=10,
        alpha=2 / 11,
        latest_ema_kg=tps[-1].ema_kg if tps else None,
        latest_day=tps[-1].day if tps else None,
    )


# ---------------------------------------------------------------------------
# BMR / TDEE (§2)
# ---------------------------------------------------------------------------


def test_bmr_tdee_male_moderate() -> None:
    bt = compute_bmr_tdee(
        weight_kg=80, height_cm=180, age=30, sex="male", activity="moderate"
    )
    # 10*80 + 6.25*180 - 5*30 + 5 = 1780; *1.55 = 2759
    assert bt.bmr == pytest.approx(1780.0)
    assert bt.tdee == pytest.approx(2759.0)
    assert bt.activity_factor == 1.55


def test_bmr_tdee_female_light() -> None:
    bt = compute_bmr_tdee(
        weight_kg=65, height_cm=165, age=28, sex="female", activity="light"
    )
    # 650 + 1031.25 - 140 - 161 = 1380.25; *1.375 = 1897.84375
    assert bt.bmr == pytest.approx(1380.25)
    assert bt.tdee == pytest.approx(1897.84375)


# ---------------------------------------------------------------------------
# Macros (§3, §5, §6)
# ---------------------------------------------------------------------------


def test_macros_cut_no_floor() -> None:
    m = compute_macros(weight_kg=80, tdee=2759, bmr=1780, strategy="cut")
    # raw = 2759*0.85 = 2345.15 > BMR
    assert m.bmr_floored is False
    assert m.kcal == pytest.approx(2345.15)
    assert m.protein_g == pytest.approx(160.0)
    assert m.fat_g == pytest.approx(64.0)
    # (2345.15 - 640 - 576) / 4 = 282.2875
    assert m.carbs_g == pytest.approx(282.2875)


def test_macros_bmr_floor_applies() -> None:
    m = compute_macros(weight_kg=100, tdee=2000, bmr=1900, strategy="cut")
    # raw = 1700 < 1900 -> floored to BMR
    assert m.bmr_floored is True
    assert m.kcal == pytest.approx(1900.0)
    # (1900 - 800 - 720) / 4 = 95.0
    assert m.carbs_g == pytest.approx(95.0)


def test_macros_carbs_clamped_at_zero() -> None:
    m = compute_macros(weight_kg=130, tdee=2000, bmr=1900, strategy="cut")
    # protein 1040 + fat 936 = 1976 > 1900 -> carbs clamp 0
    assert m.carbs_g == 0.0


def test_macros_protein_override_replaces_default_and_recomputes_carbs() -> None:
    # Default would be 2.0*80 = 160 g; override to 200 g shifts kcal into protein
    # and away from carbs (fat unchanged at 0.8*80 = 64 g).
    default = compute_macros(weight_kg=80, tdee=2759, bmr=1780, strategy="cut")
    override = compute_macros(
        weight_kg=80, tdee=2759, bmr=1780, strategy="cut", protein_g_override=200.0
    )
    assert default.protein_g == pytest.approx(160.0)
    assert override.protein_g == pytest.approx(200.0)
    assert override.fat_g == pytest.approx(64.0)
    # kcal unchanged; carbs absorb the extra 40 g protein (160 kcal -> 40 g carbs)
    assert override.kcal == pytest.approx(default.kcal)
    assert override.carbs_g == pytest.approx(default.carbs_g - 40.0)


def test_macros_protein_override_none_uses_per_kg_default() -> None:
    m = compute_macros(
        weight_kg=80, tdee=2759, bmr=1780, strategy="cut", protein_g_override=None
    )
    assert m.protein_g == pytest.approx(160.0)


# ---------------------------------------------------------------------------
# EMA weight trend (§1)
# ---------------------------------------------------------------------------


def test_ema_seed_and_recurrence() -> None:
    events = [
        _weight("2026-01-01", 80.0),
        _weight("2026-01-02", 81.0),
        _weight("2026-01-03", 79.0),
    ]
    trend = weight_trend(events)
    a = 2 / 11
    day1 = a * 81 + (1 - a) * 80.0
    day2 = a * 79 + (1 - a) * day1
    assert trend.points[0].ema_kg == pytest.approx(80.0)
    assert trend.points[1].ema_kg == pytest.approx(day1)
    assert trend.latest_ema_kg == pytest.approx(day2)


def test_ema_gap_day_carries_forward() -> None:
    events = [_weight("2026-01-01", 80.0), _weight("2026-01-03", 78.0)]
    trend = weight_trend(events)
    assert len(trend.points) == 3  # grid fills the missing 01-02
    assert trend.points[1].raw_kg is None
    assert trend.points[1].ema_kg == pytest.approx(80.0)  # carried, no decay
    a = 2 / 11
    assert trend.points[2].ema_kg == pytest.approx(a * 78 + (1 - a) * 80.0)


def test_ema_same_day_weigh_ins_averaged() -> None:
    events = [_weight("2026-01-01", 79.8), _weight("2026-01-01", 80.2)]
    trend = weight_trend(events)
    assert len(trend.points) == 1
    assert trend.points[0].raw_kg == pytest.approx(80.0)


def test_trend_empty() -> None:
    trend = weight_trend([])
    assert trend.points == ()
    assert trend.latest_ema_kg is None


# ---------------------------------------------------------------------------
# Rate of change (§4)
# ---------------------------------------------------------------------------


def test_rate_healthy_loss() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    rate = rate_of_change(trend)
    # -1.4 kg / 14d * 7 = -0.7 kg/wk; -0.7/78.6*100 = -0.8906%
    assert rate.kg_per_week == pytest.approx(-0.7)
    assert rate.pct_bw_per_week == pytest.approx(-0.7 / 78.6 * 100)
    assert rate.verdict == "healthy_loss"


def test_rate_too_fast_loss() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 77.0)])
    rate = rate_of_change(trend)
    assert rate.verdict == "too_fast_loss"


def test_rate_fast_gain() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 81.5)])
    rate = rate_of_change(trend)
    assert rate.kg_per_week == pytest.approx(0.75)
    assert rate.verdict == "fast_gain"


def test_rate_maintaining() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 80.05)])
    rate = rate_of_change(trend)
    assert rate.verdict == "maintaining"


def test_rate_insufficient_data() -> None:
    trend = _trend_from([("2026-01-01", 80.0)])
    rate = rate_of_change(trend)
    assert rate.verdict == "insufficient_data"
    assert rate.kg_per_week is None


# ---------------------------------------------------------------------------
# Projection (§1, §4)
# ---------------------------------------------------------------------------


def test_projection_on_track() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    proj = project_to_goal(trend, target_kg=75.0)
    # remaining -5.4 / rate -0.7 = 7.714... weeks
    assert proj.status == "on_track"
    assert proj.eta_weeks == pytest.approx((75.0 - 78.6) / -0.7)
    assert proj.eta_date is not None


def test_projection_already_at_goal() -> None:
    trend = _trend_from([("2026-01-01", 75.2), ("2026-01-15", 75.2)])
    proj = project_to_goal(trend, target_kg=75.0)
    assert proj.status == "already_at_goal"
    assert proj.eta_weeks == 0.0


def test_projection_wrong_direction() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    proj = project_to_goal(trend, target_kg=85.0)  # need to gain, but losing
    assert proj.status == "wrong_direction"
    assert proj.eta_weeks is None


def test_projection_no_trend() -> None:
    trend = _trend_from([("2026-01-01", 80.0)])
    proj = project_to_goal(trend, target_kg=75.0)
    assert proj.status == "no_trend"


# ---------------------------------------------------------------------------
# Markdown parser & loaders
# ---------------------------------------------------------------------------


PROFILE_TEXT = """# Profile
## Identity & body
- Age: 30
- Sex: male
- Height (cm): 180
- Current weight (kg): 80 <!-- also logged -->
- Body-fat estimate (%):
## Activity & training context
- Activity level (sedentary / light / moderate / active / very active): moderate
"""


def test_parse_kv_markdown_skips_empty_and_strips_comments() -> None:
    fields = parse_kv_markdown(PROFILE_TEXT)
    assert fields["age"] == "30"
    assert fields["current weight"] == "80"
    assert fields["activity level"] == "moderate"
    assert "body-fat estimate" not in fields  # empty value skipped


def test_load_profile(tmp_path: Path) -> None:
    p = tmp_path / "profile.md"
    p.write_text(PROFILE_TEXT, encoding="utf-8")
    profile = load_profile(p)
    assert profile == Profile(
        weight_kg=80.0, height_cm=180.0, age=30.0, sex="male", activity="moderate"
    )


def test_load_profile_activity_alias(tmp_path: Path) -> None:
    # The 5 profile words map bijectively onto the 5 Harris-Benedict factors:
    # "active" -> very_active (1.725), "very active" -> extra_active (1.9).
    p_active = tmp_path / "active.md"
    p_active.write_text(
        PROFILE_TEXT.replace("): moderate", "): active"), encoding="utf-8"
    )
    assert load_profile(p_active).activity == "very_active"
    p_very = tmp_path / "very.md"
    p_very.write_text(
        PROFILE_TEXT.replace("): moderate", "): very active"), encoding="utf-8"
    )
    assert load_profile(p_very).activity == "extra_active"


def test_activity_active_differs_from_moderate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (...): cut\n", encoding="utf-8")
    base = ["--profile", str(profile), "--goals", str(goals), "--json"]
    assert main([*base, "--activity", "moderate", "targets"]) == 0
    mod = json.loads(capsys.readouterr().out)
    assert main([*base, "--activity", "active", "targets"]) == 0
    act = json.loads(capsys.readouterr().out)
    assert mod["bmr_tdee"]["activity_factor"] == 1.55
    assert act["bmr_tdee"]["activity_factor"] == 1.725
    assert act["bmr_tdee"]["tdee"] != mod["bmr_tdee"]["tdee"]


def test_load_profile_missing_field(tmp_path: Path) -> None:
    p = tmp_path / "profile.md"
    p.write_text("- Age: 30\n", encoding="utf-8")
    with pytest.raises(MetricsInputError):
        load_profile(p)


def test_load_goals_strategy_alias(tmp_path: Path) -> None:
    g = tmp_path / "goals.md"
    g.write_text(
        "- Target weight (kg): 75\n- Strategy (cut / recomp / lean-bulk): lean-bulk\n",
        encoding="utf-8",
    )
    goals = load_goals(g)
    assert goals.target_kg == 75.0
    assert goals.strategy == "lean_bulk"
    assert goals.protein_g is None  # absent line -> None (use default)


def test_load_goals_protein_target_parsed(tmp_path: Path) -> None:
    g = tmp_path / "goals.md"
    g.write_text(
        "- Strategy (cut / recomp / lean-bulk): cut\n"
        "- Protein target (g/day): 160\n",
        encoding="utf-8",
    )
    assert load_goals(g).protein_g == 160.0


def test_load_goals_blank_protein_target_is_none(tmp_path: Path) -> None:
    g = tmp_path / "goals.md"
    g.write_text(
        "- Strategy (cut / recomp / lean-bulk): cut\n- Protein target (g/day):\n",
        encoding="utf-8",
    )
    assert load_goals(g).protein_g is None


def test_latest_logged_weight_picks_most_recent_by_ts(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    # Written out of chronological order on purpose; latest ts wins.
    append_event(_weight("2026-01-10", 98.0), log)
    append_event(_weight("2026-01-05", 99.5), log)
    append_event(_weight("2026-01-15", 97.2), log)
    assert latest_logged_weight(log) == pytest.approx(97.2)


def test_latest_logged_weight_none_on_empty_or_missing(tmp_path: Path) -> None:
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert latest_logged_weight(empty) is None
    assert latest_logged_weight(tmp_path / "missing.jsonl") is None


# ---------------------------------------------------------------------------
# CLI (file-based, tmp_path)
# ---------------------------------------------------------------------------


def _write_state(tmp_path: Path) -> tuple[Path, Path, Path]:
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text(
        "- Target weight (kg): 75\n- Strategy (cut / recomp / lean-bulk): cut\n",
        encoding="utf-8",
    )
    log = tmp_path / "log.jsonl"
    log.write_text(
        json.dumps(_weight("2026-01-01", 80.0))
        + "\n"
        + json.dumps(_weight("2026-01-15", 78.6))
        + "\n",
        encoding="utf-8",
    )
    return profile, goals, log


def test_cli_targets_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Empty log -> current weight falls back to the profile's 80 kg.
    profile, goals, _ = _write_state(tmp_path)
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(empty_log), "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bmr_tdee"]["tdee"] == pytest.approx(2759.0)
    assert payload["macros"]["kcal"] == pytest.approx(2345.15)


def test_cli_strategy_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile, goals, _ = _write_state(tmp_path)
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(empty_log),
            "--strategy", "lean_bulk", "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    # lean_bulk = TDEE*1.10 = 3034.9, not the file's cut
    assert payload["macros"]["kcal"] == pytest.approx(3034.9)


def test_cli_projection(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    profile, goals, log = _write_state(tmp_path)
    rc = main(
        [
            "--log", str(log), "--profile", str(profile), "--goals", str(goals),
            "--json", "projection",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "on_track"


def test_cli_whatif_works_against_empty_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fully-specified what-if via flags must work even with empty profile/goals.
    profile = tmp_path / "profile.md"
    profile.write_text("", encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--weight", "80", "--height", "180", "--age", "30",
            "--sex", "m", "--activity", "moderate", "--strategy", "cut",
            "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bmr_tdee"]["tdee"] == pytest.approx(2759.0)


def test_cli_whatif_works_with_missing_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Even non-existent profile/goals files: overrides supply everything.
    rc = main(
        [
            "--profile", str(tmp_path / "nope.md"),
            "--goals", str(tmp_path / "nope2.md"),
            "--weight", "80", "--height", "180", "--age", "30",
            "--sex", "m", "--activity", "moderate", "--strategy", "cut",
            "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bmr_tdee"]["tdee"] == pytest.approx(2759.0)


def test_cli_partial_whatif_still_errors_on_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Missing height (not supplied by file or flag) must still raise rc 2.
    profile = tmp_path / "profile.md"
    profile.write_text("", encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (...): cut\n", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--weight", "80", "--age", "30", "--sex", "m",
            "--activity", "moderate", "targets",
        ]
    )
    assert rc == 2
    assert "height" in capsys.readouterr().err


def test_cli_bad_activity_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "profile.md"
    profile.write_text(
        PROFILE_TEXT.replace("): moderate", "): teleporting"), encoding="utf-8"
    )
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (...): cut\n", encoding="utf-8")
    rc = main(["--profile", str(profile), "--goals", str(goals), "targets"])
    assert rc == 2
    assert "error" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# BUG 2 — configurable protein target (CLI)
# ---------------------------------------------------------------------------


def test_cli_targets_protein_from_goals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile, _, _ = _write_state(tmp_path)
    goals = tmp_path / "goals2.md"
    goals.write_text(
        "- Strategy (cut / recomp / lean-bulk): cut\n"
        "- Protein target (g/day): 160\n",
        encoding="utf-8",
    )
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(empty_log), "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["macros"]["protein_g"] == pytest.approx(160.0)


def test_cli_targets_blank_protein_uses_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No protein line -> default 2.0 * profile weight (80) = 160 g.
    profile, goals, _ = _write_state(tmp_path)
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(empty_log), "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["macros"]["protein_g"] == pytest.approx(160.0)


def test_cli_protein_flag_overrides_goals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile, _, _ = _write_state(tmp_path)
    goals = tmp_path / "goals2.md"
    goals.write_text(
        "- Strategy (cut / recomp / lean-bulk): cut\n"
        "- Protein target (g/day): 160\n",
        encoding="utf-8",
    )
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(empty_log), "--protein", "150", "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["macros"]["protein_g"] == pytest.approx(150.0)


# ---------------------------------------------------------------------------
# BUG 3 — TDEE uses latest logged weight, not the stale profile weight
# ---------------------------------------------------------------------------


def test_cli_targets_use_latest_logged_weight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # profile says 99 kg, but a later weigh-in logs 98 kg -> BMR/TDEE use 98.
    profile = tmp_path / "profile.md"
    profile.write_text(
        PROFILE_TEXT.replace("Current weight (kg): 80", "Current weight (kg): 99"),
        encoding="utf-8",
    )
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (...): recomp\n", encoding="utf-8")
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-01-01", 99.0), log)
    append_event(_weight("2026-02-01", 98.0), log)
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(log), "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    # Mifflin male: 10*98 + 6.25*180 - 5*30 + 5 = 1960; vs 1970 at 99 kg.
    assert payload["bmr_tdee"]["bmr"] == pytest.approx(1960.0)
    assert payload["bmr_tdee"]["tdee"] == pytest.approx(1960.0 * 1.55)


def test_cli_weight_flag_beats_logged_weight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "profile.md"
    profile.write_text(
        PROFILE_TEXT.replace("Current weight (kg): 80", "Current weight (kg): 99"),
        encoding="utf-8",
    )
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (...): recomp\n", encoding="utf-8")
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-02-01", 98.0), log)
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(log), "--weight", "80", "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    # 10*80 + 6.25*180 - 5*30 + 5 = 1780
    assert payload["bmr_tdee"]["bmr"] == pytest.approx(1780.0)


def test_cli_no_weight_events_falls_back_to_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile, goals, _ = _write_state(tmp_path)  # profile weight 80
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
            "--log", str(empty_log), "--json", "targets",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bmr_tdee"]["tdee"] == pytest.approx(2759.0)  # uses 80 kg


# ---------------------------------------------------------------------------
# Observed / adaptive TDEE (Phase 4)
# ---------------------------------------------------------------------------


def test_observed_tdee_loss_raises_estimate_above_intake() -> None:
    # 80.0 -> 78.6 over 14 days => delta -1.4 kg. 12 meal days at 2200 kcal.
    # observed = 2200 - (-1.4/14*7700) = 2200 + 770 = 2970.
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    result = observed_tdee(
        _meal_days("2026-01-01", 12, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1000.0,
    )
    assert result.status == "ok"
    assert result.delta_trend_kg == pytest.approx(-1.4)
    assert result.mean_daily_kcal == pytest.approx(2200.0)
    assert result.observed_tdee_kcal == pytest.approx(2970.0)
    assert result.delta_kcal == pytest.approx(2970.0 - 2400.0)
    assert result.suggested_target_kcal == pytest.approx(
        2970.0 * _STRATEGY_TDEE_MULT["cut"]
    )
    assert result.window_days_actual == 14
    assert result.meal_days_logged == 12


def test_observed_tdee_gain_lowers_estimate_below_intake() -> None:
    # 80.0 -> 81.4 over 14 days => delta +1.4 kg. observed = 2200 - 770 = 1430.
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 81.4)])
    result = observed_tdee(
        _meal_days("2026-01-01", 12, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="recomp",
        bmr=1000.0,
    )
    assert result.status == "ok"
    assert result.observed_tdee_kcal == pytest.approx(1430.0)
    assert result.observed_tdee_kcal < result.mean_daily_kcal  # sign not flipped
    assert result.bmr_floored is False


def test_observed_tdee_sparse_meals_refuses() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    result = observed_tdee(
        _meal_days("2026-01-01", 5, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1000.0,
    )
    assert result.status == "insufficient_meal_days"
    assert result.observed_tdee_kcal is None
    assert result.suggested_target_kcal is None
    assert result.meal_days_logged == 5
    assert "10" in result.message and "5" in result.message


def test_observed_tdee_boundary_ten_meal_days_ok() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    result = observed_tdee(
        _meal_days("2026-01-01", 10, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1000.0,
    )
    assert result.status == "ok"  # boundary is inclusive (>= 10, not > 10)
    assert result.meal_days_logged == 10


def test_observed_tdee_estimated_meals_count() -> None:
    # 5 measured + 5 estimated = 10 meal days; estimated kcal counts identically.
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    est_days = [
        _meal(d, 2400.0, estimated=True)
        for d in ("2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-10")
    ]
    meals = _meal_days("2026-01-01", 5, 2000.0) + est_days
    result = observed_tdee(
        meals, trend, formula_tdee_kcal=2400.0, strategy="cut", bmr=1000.0
    )
    assert result.status == "ok"
    assert result.meal_days_logged == 10
    # mean over all 10 days = (5*2000 + 5*2400)/10 = 2200 — estimated included.
    assert result.mean_daily_kcal == pytest.approx(2200.0)


def test_observed_tdee_same_day_meals_summed() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    # 9 single-meal days + one day with two meals (800 + 1400 = 2200).
    meals = _meal_days("2026-01-01", 9, 2200.0)
    meals.append(_meal("2026-01-10", 800.0))
    meals.append(_meal("2026-01-10", 1400.0))
    result = observed_tdee(
        meals, trend, formula_tdee_kcal=2400.0, strategy="cut", bmr=1000.0
    )
    assert result.status == "ok"
    assert result.meal_days_logged == 10  # 2026-01-10 counted once
    assert result.mean_daily_kcal == pytest.approx(2200.0)  # summed to 2200


def test_observed_tdee_meals_outside_window_excluded() -> None:
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    # 12 meal days in-window + 3 days before the window start — excluded.
    meals = _meal_days("2025-12-20", 3, 9999.0) + _meal_days("2026-01-01", 12, 2200.0)
    result = observed_tdee(
        meals, trend, formula_tdee_kcal=2400.0, strategy="cut", bmr=1000.0
    )
    assert result.status == "ok"
    assert result.meal_days_logged == 12
    assert result.mean_daily_kcal == pytest.approx(2200.0)


def test_observed_tdee_single_weigh_in_refuses() -> None:
    trend = _trend_from([("2026-01-01", 80.0)])
    result = observed_tdee(
        _meal_days("2026-01-01", 15, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1000.0,
    )
    assert result.status == "insufficient_weight_trend"
    assert result.window_days_actual is None
    assert result.meal_days_logged == 0
    assert result.bmr_floored is False


def test_observed_tdee_short_trend_refuses() -> None:
    # Two weigh-ins < 7 days apart => not enough span.
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-04", 79.5)])
    result = observed_tdee(
        _meal_days("2026-01-01", 15, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1000.0,
    )
    assert result.status == "insufficient_weight_trend"


def test_observed_tdee_window_clamped_to_data() -> None:
    # 14-day trend, default 28-day window: actual span is clamped to 14.
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 78.6)])
    result = observed_tdee(
        _meal_days("2026-01-01", 12, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1000.0,
        window_days=28,
    )
    assert result.status == "ok"
    assert result.window_days_requested == 28
    assert result.window_days_actual == 14


def test_observed_tdee_suggested_target_floored_at_bmr() -> None:
    # observed = 1430 (as in the gain test); "cut" mult 0.85 => 1215.5 suggested,
    # which is below a high bmr, so the result must be clamped to bmr.
    trend = _trend_from([("2026-01-01", 80.0), ("2026-01-15", 81.4)])
    result = observed_tdee(
        _meal_days("2026-01-01", 12, 2200.0),
        trend,
        formula_tdee_kcal=2400.0,
        strategy="cut",
        bmr=1600.0,
    )
    assert result.status == "ok"
    assert result.observed_tdee_kcal == pytest.approx(1430.0)
    assert result.suggested_target_kcal == pytest.approx(1600.0)
    assert result.bmr_floored is True


# --- CLI ---


def _write_tdee_state(tmp_path: Path) -> tuple[Path, Path, Path]:
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text(
        "- Target weight (kg): 75\n- Strategy (cut / recomp / lean-bulk): cut\n",
        encoding="utf-8",
    )
    log = tmp_path / "log.jsonl"
    weights = [_weight("2026-01-01", 80.0), _weight("2026-01-15", 78.6)]
    events = weights + _meal_days("2026-01-01", 12, 2200.0)
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return profile, goals, log


def test_cli_tdee_observed_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile, goals, log = _write_tdee_state(tmp_path)
    rc = main(
        [
            "--log", str(log), "--profile", str(profile), "--goals", str(goals),
            "--json", "tdee-observed",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["meal_days_logged"] == 12
    assert payload["window_days_actual"] == 14
    obs = payload["observed_tdee_kcal"]
    assert obs is not None
    # Relationships hold regardless of the EMA-smoothed trend value.
    assert payload["delta_kcal"] == pytest.approx(obs - payload["formula_tdee_kcal"])
    assert payload["suggested_target_kcal"] == pytest.approx(
        obs * _STRATEGY_TDEE_MULT["cut"]
    )


def test_cli_tdee_observed_bmr_floor_prints_safety_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Low intake (1600 kcal/day) on a "cut" drives the suggested target below the
    # ~1780 BMR, so it must be clamped and the output must explain *why* in plain
    # language rather than the bare, self-contradictory "[BMR floor]" tag.
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text(
        "- Target weight (kg): 75\n- Strategy (cut / recomp / lean-bulk): cut\n",
        encoding="utf-8",
    )
    log = tmp_path / "log.jsonl"
    events = [_weight("2026-01-01", 80.0), _weight("2026-01-15", 79.4)]
    events += _meal_days("2026-01-01", 12, 1600.0)
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    rc = main(
        ["--log", str(log), "--profile", str(profile), "--goals", str(goals),
         "tdee-observed"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Safety:" in out
    assert "BMR" in out
    assert "[BMR floor]" not in out


def test_cli_tdee_observed_bmr_floor_note_is_strategy_neutral(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The BMR floor is strategy-agnostic (bmr_floored = suggested < bmr), so a
    # recomp/lean-bulk user can also hit it. The Safety note must NOT hardcode
    # cut-only wording ("faster cut") and must render the strategy label without
    # the raw `lean_bulk` underscore token.
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text(
        "- Target weight (kg): 82\n"
        "- Strategy (cut / recomp / lean-bulk): lean-bulk\n",
        encoding="utf-8",
    )
    log = tmp_path / "log.jsonl"
    # Low intake (1400) while gaining weight drives observed TDEE well below the
    # ~1780 BMR; even the 1.10 lean-bulk multiplier stays under BMR -> floored.
    events = [_weight("2026-01-01", 80.0), _weight("2026-01-15", 80.8)]
    events += _meal_days("2026-01-01", 12, 1400.0)
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    rc = main(
        ["--log", str(log), "--profile", str(profile), "--goals", str(goals),
         "tdee-observed"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Safety:" in out
    # Pretty label, not the raw enum token.
    assert "lean-bulk" in out
    assert "lean_bulk" not in out
    # No cut-only wording leaking into a lean-bulk user's note.
    assert "faster cut" not in out


def test_strategy_label_all_strategies() -> None:
    # V-008/S4: every enum value renders without the raw underscore token,
    # including recomp (previously untested).
    assert strategy_label("cut") == "cut"
    assert strategy_label("recomp") == "recomp"
    assert strategy_label("lean_bulk") == "lean-bulk"


def test_cli_targets_pretty_strategy_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # V-008: `metrics targets` must render the human label, not raw `lean_bulk`.
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text(
        "- Target weight (kg): 75\n- Strategy (cut / recomp / lean-bulk): lean-bulk\n",
        encoding="utf-8",
    )
    empty_log = tmp_path / "empty.jsonl"
    empty_log.write_text("", encoding="utf-8")
    rc = main(
        ["--profile", str(profile), "--goals", str(goals),
         "--log", str(empty_log), "targets"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Target (lean-bulk):" in out
    assert "lean_bulk" not in out
    assert "[BMR floor]" not in out


def test_cli_tdee_observed_sparse_meals_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (cut / recomp / lean-bulk): cut\n", encoding="utf-8")
    log = tmp_path / "log.jsonl"
    lines = [
        json.dumps(_weight("2026-01-01", 80.0)),
        json.dumps(_weight("2026-01-15", 78.6)),
    ]
    lines += [json.dumps(m) for m in _meal_days("2026-01-01", 3, 2200.0)]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rc = main(
        ["--log", str(log), "--profile", str(profile), "--goals", str(goals),
         "tdee-observed"]
    )
    assert rc == 2
    assert "error" in capsys.readouterr().err


def test_cli_tdee_observed_no_trend_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    goals = tmp_path / "goals.md"
    goals.write_text("- Strategy (cut / recomp / lean-bulk): cut\n", encoding="utf-8")
    log = tmp_path / "log.jsonl"
    lines = [json.dumps(_weight("2026-01-01", 80.0))]
    lines += [json.dumps(m) for m in _meal_days("2026-01-01", 15, 2200.0)]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rc = main(
        ["--log", str(log), "--profile", str(profile), "--goals", str(goals),
         "tdee-observed"]
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "error" in err and "trend" in err
