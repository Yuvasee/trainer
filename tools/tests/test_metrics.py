"""Real tests for tools/metrics.py — formulas verified against hand-computed values."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from tools.metrics import (
    MetricsInputError,
    Profile,
    TrendPoint,
    WeightTrend,
    compute_bmr_tdee,
    compute_macros,
    load_goals,
    load_profile,
    main,
    parse_kv_markdown,
    project_to_goal,
    rate_of_change,
    weight_trend,
)
from tools.schema import WeightEvent, new_event

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _weight(day: str, kg: float) -> WeightEvent:
    return new_event("weight", ts=f"{day}T07:00:00", kg=kg)  # type: ignore[return-value]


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
    profile, goals, _ = _write_state(tmp_path)
    rc = main(
        ["--profile", str(profile), "--goals", str(goals), "--json", "targets"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bmr_tdee"]["tdee"] == pytest.approx(2759.0)
    assert payload["macros"]["kcal"] == pytest.approx(2345.15)


def test_cli_strategy_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile, goals, _ = _write_state(tmp_path)
    rc = main(
        [
            "--profile", str(profile), "--goals", str(goals),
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
