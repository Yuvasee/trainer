"""Deterministic fitness metrics for the trainer agent.

Pure, side-effect-free computation built on top of the durable log
(:mod:`tools.log`) and the markdown profile/goals state (``profile.md`` /
``goals.md`` under the data home; see :mod:`tools.paths`). Everything here is a
deterministic function of its inputs:
no randomness, no clock reads inside the math, no network. That makes the
numbers reproducible and unit-testable against hand-computed fixtures, and lets
``report.py`` and the agent's recommendation layer trust them.

What this module owns (formulas/thresholds cited from ``knowledge/nutrition.md``):
  * BMR & TDEE — Mifflin-St Jeor + activity factor            (§2)
  * Goal calorie targets + macro split                        (§3, §5, §6, §10)
  * Weight-trend EMA smoothing over logged weight events      (§1)
  * Observed rate of loss/gain + safety check                 (§4)
  * Time-to-goal projection from the current trend            (§1, §4)

What it does NOT own: writing events (:mod:`tools.log`), formatting prose
reports (``report.py``), or making recommendations (the agent skill). Results
are returned as frozen dataclasses so callers compose them instead of
re-deriving numbers.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from tools.log import read_events
from tools.paths import goals_path, profile_path
from tools.schema import MealEvent, WeightEvent

Sex = Literal["male", "female"]
Activity = Literal["sedentary", "light", "moderate", "very_active", "extra_active"]
Strategy = Literal["cut", "recomp", "lean_bulk"]

RateVerdict = Literal[
    "too_fast_loss",
    "healthy_loss",
    "slow_loss",
    "maintaining",
    "lean_gain",
    "fast_gain",
    "insufficient_data",
]
ProjectionStatus = Literal[
    "on_track",
    "already_at_goal",
    "wrong_direction",
    "no_trend",
]
ObservedTdeeStatus = Literal[
    "ok",
    "insufficient_meal_days",
    "insufficient_weight_trend",
]

DEFAULT_SPAN_DAYS = 10
DEFAULT_WINDOW_DAYS = 28
MIN_OBSERVED_TDEE_MEAL_DAYS = 10
KCAL_PER_KG = 7700  # energy-balance constant: kcal per kg of body-mass change
RATE_FLAT_BAND_PCT = 0.15
PROJECTION_TOLERANCE_KG = 0.3
_RATE_EPSILON_KG = 1e-3


class MetricsInputError(ValueError):
    """Raised when profile/goals/CLI inputs are missing or unparseable."""


# ---------------------------------------------------------------------------
# Public result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BmrTdee:
    bmr: float
    tdee: float
    activity: Activity
    activity_factor: float


@dataclass(frozen=True)
class MacroTargets:
    strategy: Strategy
    kcal: float
    protein_g: float
    fat_g: float
    carbs_g: float
    bmr_floored: bool


@dataclass(frozen=True)
class TrendPoint:
    day: date
    raw_kg: float | None
    ema_kg: float


@dataclass(frozen=True)
class WeightTrend:
    points: tuple[TrendPoint, ...]
    span_days: int
    alpha: float
    latest_ema_kg: float | None
    latest_day: date | None


@dataclass(frozen=True)
class RateCheck:
    kg_per_week: float | None
    pct_bw_per_week: float | None
    window_days: int
    verdict: RateVerdict
    message: str


@dataclass(frozen=True)
class Projection:
    target_kg: float
    current_kg: float | None
    kg_remaining: float | None
    eta_weeks: float | None
    eta_date: date | None
    status: ProjectionStatus
    message: str


@dataclass(frozen=True)
class ObservedTdee:
    status: ObservedTdeeStatus
    message: str
    strategy: Strategy
    formula_tdee_kcal: float
    observed_tdee_kcal: float | None
    delta_kcal: float | None
    suggested_target_kcal: float | None
    mean_daily_kcal: float | None
    delta_trend_kg: float | None
    window_days_requested: int
    window_days_actual: int | None
    meal_days_logged: int
    bmr_floored: bool


@dataclass(frozen=True)
class Profile:
    weight_kg: float
    height_cm: float
    age: float
    sex: Sex
    activity: Activity


@dataclass(frozen=True)
class Goals:
    target_kg: float | None
    strategy: Strategy
    protein_g: float | None = None


# ---------------------------------------------------------------------------
# Public API — computation
# ---------------------------------------------------------------------------


def compute_bmr_tdee(
    *,
    weight_kg: float,
    height_cm: float,
    age: float,
    sex: Sex,
    activity: Activity,
) -> BmrTdee:
    """BMR (Mifflin-St Jeor) and TDEE = BMR x activity factor (nutrition.md §2)."""
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    bmr = base + 5 if sex == "male" else base - 161
    factor = _ACTIVITY_FACTORS[activity]
    return BmrTdee(
        bmr=bmr, tdee=bmr * factor, activity=activity, activity_factor=factor
    )


def compute_macros(
    *,
    weight_kg: float,
    tdee: float,
    bmr: float,
    strategy: Strategy,
    protein_g_override: float | None = None,
) -> MacroTargets:
    """Goal calorie + macro targets (nutrition.md §3, §5, §6, §10).

    Calories never drop below BMR (§3 floor). Protein defaults to 2.0 g/kg, fat
    0.8 g/kg, carbs take the remaining kcal (clamped at 0). When
    ``protein_g_override`` is given it is used as the absolute daily protein
    target instead of the per-kg default, and carbs recompute from the leftover
    kcal as usual.
    """
    raw_kcal = tdee * _STRATEGY_TDEE_MULT[strategy]
    bmr_floored = raw_kcal < bmr
    kcal = bmr if bmr_floored else raw_kcal

    protein_g = (
        protein_g_override if protein_g_override is not None else 2.0 * weight_kg
    )
    fat_g = 0.8 * weight_kg
    carbs_g = max(0.0, (kcal - protein_g * 4 - fat_g * 9) / 4)
    return MacroTargets(
        strategy=strategy,
        kcal=kcal,
        protein_g=protein_g,
        fat_g=fat_g,
        carbs_g=carbs_g,
        bmr_floored=bmr_floored,
    )


def weight_trend(
    events: Sequence[WeightEvent], *, span_days: int = DEFAULT_SPAN_DAYS
) -> WeightTrend:
    """EMA-smoothed weight trend over logged weight events (nutrition.md §1).

    Weigh-ins are bucketed by calendar day (multiple same-day entries averaged),
    laid on a continuous daily grid, then smoothed with a span-``span_days`` EMA.
    Gap days carry the previous EMA forward with no decay so the smoothing
    horizon stays calendar-accurate despite irregular weigh-ins.
    """
    if span_days < 1:
        raise MetricsInputError("span_days must be >= 1")
    alpha = 2 / (span_days + 1)
    buckets = _bucket_by_day(events)
    if not buckets:
        return WeightTrend(
            points=(),
            span_days=span_days,
            alpha=alpha,
            latest_ema_kg=None,
            latest_day=None,
        )

    points = _ema_grid(buckets, alpha)
    last = points[-1]
    return WeightTrend(
        points=points,
        span_days=span_days,
        alpha=alpha,
        latest_ema_kg=last.ema_kg,
        latest_day=last.day,
    )


def rate_of_change(
    trend: WeightTrend, *, window_days: int = DEFAULT_WINDOW_DAYS
) -> RateCheck:
    """Observed rate of weight change + safety verdict (nutrition.md §4).

    Measured from the EMA over a trailing ``window_days`` window. Needs at least
    7 days of span and 2 distinct logged days, else ``insufficient_data``.
    """
    win = _trend_window(trend, window_days)
    if win is None:
        return _insufficient_rate(window_days)

    oldest, newest, actual_days = win
    delta_kg = newest.ema_kg - oldest.ema_kg
    kg_per_week = delta_kg / actual_days * 7
    pct_bw_per_week = kg_per_week / newest.ema_kg * 100
    verdict, message = _classify_rate(pct_bw_per_week)
    return RateCheck(
        kg_per_week=kg_per_week,
        pct_bw_per_week=pct_bw_per_week,
        window_days=actual_days,
        verdict=verdict,
        message=message,
    )


def project_to_goal(
    trend: WeightTrend,
    *,
    target_kg: float,
    tolerance_kg: float = PROJECTION_TOLERANCE_KG,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> Projection:
    """Time-to-goal projection from the current trend (nutrition.md §1, §4)."""
    current = trend.latest_ema_kg
    if current is None or trend.latest_day is None:
        return _projection(target_kg, None, None, "no_trend", "Not enough data yet.")

    remaining = target_kg - current
    if abs(remaining) <= tolerance_kg:
        return _projection(
            target_kg,
            current,
            remaining,
            "already_at_goal",
            "You're within tolerance of your target.",
            eta_weeks=0.0,
            eta_date=trend.latest_day,
        )

    rate = rate_of_change(trend, window_days=window_days).kg_per_week
    if rate is None or abs(rate) < _RATE_EPSILON_KG:
        return _projection(
            target_kg,
            current,
            remaining,
            "no_trend",
            "Your weight trend is flat — no projection at this rate.",
        )

    if (remaining > 0) != (rate > 0):
        return _projection(
            target_kg,
            current,
            remaining,
            "wrong_direction",
            "Your weight is moving away from your target.",
        )

    eta_weeks = remaining / rate
    eta_date = trend.latest_day + timedelta(weeks=eta_weeks)
    return _projection(
        target_kg,
        current,
        remaining,
        "on_track",
        f"On track: about {eta_weeks:.1f} weeks to target.",
        eta_weeks=eta_weeks,
        eta_date=eta_date,
    )


def observed_tdee(
    meal_events: Sequence[MealEvent],
    trend: WeightTrend,
    *,
    formula_tdee_kcal: float,
    strategy: Strategy,
    bmr: float,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_meal_days: int = MIN_OBSERVED_TDEE_MEAL_DAYS,
) -> ObservedTdee:
    """Adaptive/observed TDEE reconciled from logged intake vs. the actual
    weight trend (nutrition.md §2, §4).

    ``TDEE_obs = mean(daily kcal on meal-logged days in the window) -
    (delta_trend_kg / window_days_actual * KCAL_PER_KG)``. A *loss*
    (``delta_trend_kg < 0``) subtracts a negative number, so it *raises*
    TDEE_obs above mean intake — more energy was burned than eaten. A gain
    lowers it below mean intake.

    The window is anchored to the weight trend exactly like
    :func:`rate_of_change` (trailing ``window_days``, clamped to the data span
    via :func:`_trend_window`): needs >= 7 days of span and 2+ distinct
    weigh-ins, else ``status="insufficient_weight_trend"``. Independently needs
    >= ``min_meal_days`` distinct meal-logged days inside that *same* window,
    else ``status="insufficient_meal_days"``. Either failure leaves every
    numeric field ``None`` and sets an explanatory ``message`` — the CLI wrapper
    turns that into ``MetricsInputError`` (exit code 2).

    ``bmr`` (the same BMR :func:`compute_bmr_tdee` computes for the caller's
    profile — never re-derived here) floors ``suggested_target_kcal`` exactly
    like :func:`compute_macros` floors its calorie target: a suggested target
    below BMR is clamped to BMR and ``bmr_floored`` is set on the result.
    """
    win = _trend_window(trend, window_days)
    if win is None:
        return ObservedTdee(
            status="insufficient_weight_trend",
            message=(
                "Need a weight trend spanning >= 7 days with 2+ distinct "
                "weigh-ins inside the window to measure observed TDEE."
            ),
            strategy=strategy,
            formula_tdee_kcal=formula_tdee_kcal,
            observed_tdee_kcal=None,
            delta_kcal=None,
            suggested_target_kcal=None,
            mean_daily_kcal=None,
            delta_trend_kg=None,
            window_days_requested=window_days,
            window_days_actual=None,
            meal_days_logged=0,
            bmr_floored=False,
        )

    oldest, newest, actual_days = win
    daily_kcal = _daily_kcal_totals(meal_events, start=oldest.day, end=newest.day)
    meal_days_logged = len(daily_kcal)
    if meal_days_logged < min_meal_days:
        return ObservedTdee(
            status="insufficient_meal_days",
            message=(
                f"Need >= {min_meal_days} meal-logged days in the "
                f"{actual_days}-day window, got {meal_days_logged}."
            ),
            strategy=strategy,
            formula_tdee_kcal=formula_tdee_kcal,
            observed_tdee_kcal=None,
            delta_kcal=None,
            suggested_target_kcal=None,
            mean_daily_kcal=None,
            delta_trend_kg=None,
            window_days_requested=window_days,
            window_days_actual=actual_days,
            meal_days_logged=meal_days_logged,
            bmr_floored=False,
        )

    mean_daily_kcal = sum(daily_kcal.values()) / meal_days_logged
    delta_trend_kg = newest.ema_kg - oldest.ema_kg
    observed = mean_daily_kcal - (delta_trend_kg / actual_days * KCAL_PER_KG)
    suggested_target = observed * _STRATEGY_TDEE_MULT[strategy]
    bmr_floored = suggested_target < bmr
    if bmr_floored:
        suggested_target = bmr
    return ObservedTdee(
        status="ok",
        message=(
            f"Observed TDEE ~{observed:.0f} kcal/day from {meal_days_logged} "
            f"meal-logged days over {actual_days}d."
        ),
        strategy=strategy,
        formula_tdee_kcal=formula_tdee_kcal,
        observed_tdee_kcal=observed,
        delta_kcal=observed - formula_tdee_kcal,
        suggested_target_kcal=suggested_target,
        mean_daily_kcal=mean_daily_kcal,
        delta_trend_kg=delta_trend_kg,
        window_days_requested=window_days,
        window_days_actual=actual_days,
        meal_days_logged=meal_days_logged,
        bmr_floored=bmr_floored,
    )


# ---------------------------------------------------------------------------
# Public API — durable-state loading
# ---------------------------------------------------------------------------


def parse_kv_markdown(text: str) -> dict[str, str]:
    """Extract ``- Key: value`` bullet lines into ``{normalized_key: value}``.

    Tolerant by design: ignores headers, prose, blockquotes, and empty-value
    lines. Strips inline ``<!-- ... -->`` comments. Keys are lowercased with any
    parenthetical hint dropped, so ``Height (cm)`` -> ``height``.
    """
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("- ") or ":" not in line:
            continue
        key_part, _, value_part = line[2:].partition(":")
        value = _strip_comment(value_part).strip()
        if not value:
            continue
        result[_normalize_key(key_part)] = value
    return result


def load_profile(path: Path | None = None) -> Profile:
    """Read and validate the profile (``~/.trainer/profile.md``) into a Profile."""
    fields = parse_kv_markdown(_read_text(path or profile_path()))
    return Profile(
        weight_kg=_to_float(fields.get("current weight"), "current weight"),
        height_cm=_to_float(fields.get("height"), "height"),
        age=_to_float(fields.get("age"), "age"),
        sex=cast(Sex, _to_enum(fields.get("sex"), _SEX_ALIASES, "sex")),
        activity=cast(
            Activity,
            _to_enum(fields.get("activity level"), _ACTIVITY_ALIASES, "activity level"),
        ),
    )


def latest_logged_weight(log_path: Path | None = None) -> float | None:
    """Return the kg of the most recent WEIGHT event, or None if there are none.

    Used as the "current weight" source for BMR/TDEE and the protein default in
    preference to the (often stale) profile weight. A missing or empty log
    yields None so what-ifs against empty data still fall back cleanly.
    """
    events = read_events(path=log_path, types="weight")
    if not events:
        return None
    # read_events returns events sorted by ts ascending, so the last weight
    # event is the most recent one.
    return float(cast(WeightEvent, events[-1])["kg"])


def load_goals(path: Path | None = None) -> Goals:
    """Read and validate the goals (``~/.trainer/goals.md``) into a Goals."""
    fields = parse_kv_markdown(_read_text(path or goals_path()))
    raw_target = fields.get("target weight")
    raw_protein = fields.get("protein target")
    return Goals(
        target_kg=_to_float(raw_target, "target weight") if raw_target else None,
        strategy=cast(
            Strategy, _to_enum(fields.get("strategy"), _STRATEGY_ALIASES, "strategy")
        ),
        protein_g=_to_float(raw_protein, "protein target") if raw_protein else None,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: targets / trend / rate / projection / report."""
    parser = argparse.ArgumentParser(
        prog="metrics", description="Deterministic trainer metrics."
    )
    parser.add_argument(
        "--log", default=None, help="weight log (default ~/.trainer/log.jsonl)"
    )
    parser.add_argument("--profile", default=None, help="default ~/.trainer/profile.md")
    parser.add_argument("--goals", default=None, help="default ~/.trainer/goals.md")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--weight", type=float, default=None)
    parser.add_argument("--height", type=float, default=None)
    parser.add_argument("--age", type=float, default=None)
    parser.add_argument("--sex", default=None)
    parser.add_argument("--activity", default=None)
    parser.add_argument("--target", type=float, default=None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument(
        "--protein",
        type=float,
        default=None,
        help="absolute daily protein target in g (overrides goals/default)",
    )
    parser.add_argument("--span-days", type=int, default=DEFAULT_SPAN_DAYS)
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)

    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, func in (
        ("targets", _cmd_targets),
        ("trend", _cmd_trend),
        ("rate", _cmd_rate),
        ("projection", _cmd_projection),
        ("report", _cmd_report),
        ("tdee-observed", _cmd_tdee_observed),
    ):
        sub.add_parser(name).set_defaults(func=func)

    args = parser.parse_args(argv)
    try:
        return cast(int, args.func(args))
    except MetricsInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------------------
# Internals — constants
# ---------------------------------------------------------------------------

_ACTIVITY_FACTORS: dict[Activity, float] = {
    "sedentary": 1.2,
    "light": 1.375,
    "moderate": 1.55,
    "very_active": 1.725,
    "extra_active": 1.9,
}

_STRATEGY_TDEE_MULT: dict[Strategy, float] = {
    "cut": 0.85,
    "recomp": 1.00,
    "lean_bulk": 1.10,
}

def strategy_label(strategy: Strategy) -> str:
    """Return the human-facing label for a strategy enum value.

    Avoids printing the raw ``lean_bulk`` underscore token in user text.
    """
    return strategy.replace("_", "-")


def bmr_floor_note(target_kcal: float, strategy: Strategy) -> str:
    """One-line plain-language explanation for a BMR-floored calorie target.

    Shared by every surface that prints a floored target (``metrics targets``,
    ``metrics tdee-observed``, ``report nudge``/``today``) so the safety wording
    stays consistent and strategy-neutral.
    """
    return (
        f"Safety: the {strategy_label(strategy)} math wanted less than your "
        f"BMR, but eating below BMR is unsafe, so your target was raised to "
        f"BMR ({target_kcal:.0f} kcal/day)."
    )

_SEX_ALIASES: dict[str, str] = {
    "male": "male",
    "m": "male",
    "man": "male",
    "female": "female",
    "f": "female",
    "woman": "female",
}

# profile.md wording uses sedentary/light/moderate/active/very active, but the
# §2 factor table is sedentary/light/moderate/very_active/extra_active. Map the
# 5 profile words bijectively onto the 5 standard factors (sedentary 1.2, light
# 1.375, moderate 1.55, active -> very_active 1.725, very active -> extra_active
# 1.9) and also accept the canonical enum names directly.
_ACTIVITY_ALIASES: dict[str, str] = {
    "sedentary": "sedentary",
    "light": "light",
    "moderate": "moderate",
    "active": "very_active",
    "very active": "extra_active",
    "very_active": "very_active",
    "extra active": "extra_active",
    "extra_active": "extra_active",
}

_STRATEGY_ALIASES: dict[str, str] = {
    "cut": "cut",
    "recomp": "recomp",
    "maintenance": "recomp",
    "maintain": "recomp",
    "lean-bulk": "lean_bulk",
    "lean bulk": "lean_bulk",
    "lean_bulk": "lean_bulk",
    "bulk": "lean_bulk",
}


# ---------------------------------------------------------------------------
# Internals — trend math
# ---------------------------------------------------------------------------


def _trend_window(
    trend: WeightTrend, window_days: int
) -> tuple[TrendPoint, TrendPoint, int] | None:
    """Trailing ``window_days`` slice of ``trend``, clamped to available data.

    Shared by :func:`rate_of_change` and :func:`observed_tdee`: both need "the
    oldest and newest EMA point inside a trailing window" and the same
    minimum-data bar (>= 7 days of span, 2+ distinct logged days). Returns
    ``(oldest, newest, actual_days)`` or ``None`` when that bar isn't met.
    """
    points = trend.points
    if len(points) < 2:
        return None
    newest = points[-1]
    cutoff = newest.day - timedelta(days=window_days)
    window = [p for p in points if p.day >= cutoff]
    oldest = window[0]
    logged_days = sum(1 for p in window if p.raw_kg is not None)
    actual_days = (newest.day - oldest.day).days
    if actual_days < 7 or logged_days < 2:
        return None
    return oldest, newest, actual_days


def _daily_kcal_totals(
    events: Sequence[MealEvent], *, start: date, end: date
) -> dict[date, float]:
    """Sum meal ``kcal`` per calendar day within ``[start, end]`` (inclusive).

    Unlike :func:`_bucket_by_day` (which *averages* same-day weigh-ins, since
    they're repeated measurements of one quantity), meals on the same day are
    additive, so same-day kcal is summed. ``estimated`` meals are included
    identically to measured ones — eyeballed intake is still a real data point
    about what was eaten.
    """
    totals: dict[date, float] = defaultdict(float)
    for ev in events:
        day = date.fromisoformat(ev["ts"][:10])
        if start <= day <= end:
            totals[day] += ev["kcal"]
    return dict(totals)


def _bucket_by_day(events: Sequence[WeightEvent]) -> dict[date, float]:
    sums: dict[date, float] = defaultdict(float)
    counts: dict[date, int] = defaultdict(int)
    for ev in events:
        day = date.fromisoformat(ev["ts"][:10])
        sums[day] += ev["kg"]
        counts[day] += 1
    return {day: sums[day] / counts[day] for day in sums}


def _ema_grid(buckets: dict[date, float], alpha: float) -> tuple[TrendPoint, ...]:
    first, last = min(buckets), max(buckets)
    points: list[TrendPoint] = []
    prev_ema: float | None = None
    day = first
    while day <= last:
        raw = buckets.get(day)
        if prev_ema is None:
            ema = raw if raw is not None else 0.0  # first day always has data
        elif raw is None:
            ema = prev_ema
        else:
            ema = alpha * raw + (1 - alpha) * prev_ema
        points.append(TrendPoint(day=day, raw_kg=raw, ema_kg=ema))
        prev_ema = ema
        day += timedelta(days=1)
    return tuple(points)


def _classify_rate(pct: float) -> tuple[RateVerdict, str]:
    if pct < -1.0:
        return "too_fast_loss", (
            "Losing faster than 1%/wk — ease the deficit and check that protein "
            "and training are intact (nutrition.md §4)."
        )
    if pct <= -0.5:
        return "healthy_loss", "Loss is in the 0.5-1%/wk sweet spot (§4)."
    if pct < -RATE_FLAT_BAND_PCT:
        return "slow_loss", "Losing slowly (< 0.5%/wk)."
    if pct <= RATE_FLAT_BAND_PCT:
        return "maintaining", "Weight is essentially stable."
    if pct <= 0.5:
        return "lean_gain", "Gaining within the lean-gain range (<= 0.5%/wk) (§4)."
    return "fast_gain", (
        "Gaining faster than 0.5%/wk — for a trained lifter this is mostly fat; "
        "novices/underweight can run higher (§4)."
    )


def _insufficient_rate(window_days: int) -> RateCheck:
    return RateCheck(
        kg_per_week=None,
        pct_bw_per_week=None,
        window_days=window_days,
        verdict="insufficient_data",
        message="Need at least ~1 week of weigh-ins across 2+ days to judge a trend.",
    )


def _projection(
    target_kg: float,
    current_kg: float | None,
    remaining: float | None,
    status: ProjectionStatus,
    message: str,
    *,
    eta_weeks: float | None = None,
    eta_date: date | None = None,
) -> Projection:
    return Projection(
        target_kg=target_kg,
        current_kg=current_kg,
        kg_remaining=remaining,
        eta_weeks=eta_weeks,
        eta_date=eta_date,
        status=status,
        message=message,
    )


# ---------------------------------------------------------------------------
# Internals — parsing
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MetricsInputError(f"cannot read {path}: {exc}") from exc


def _strip_comment(value: str) -> str:
    start = value.find("<!--")
    if start == -1:
        return value
    end = value.find("-->", start)
    tail = value[end + 3 :] if end != -1 else ""
    return value[:start] + tail


def _normalize_key(raw: str) -> str:
    key = raw.lower()
    paren = key.find("(")
    if paren != -1:
        key = key[:paren]
    return key.strip()


def _to_float(raw: str | None, field: str) -> float:
    if raw is None:
        raise MetricsInputError(f"missing required field: {field}")
    try:
        return float(raw.split()[0])
    except (ValueError, IndexError) as exc:
        raise MetricsInputError(f"{field} is not a number: {raw!r}") from exc


def _to_enum(raw: str | None, mapping: dict[str, str], field: str) -> str:
    if raw is None:
        raise MetricsInputError(f"missing required field: {field}")
    key = raw.strip().lower()
    if key not in mapping:
        valid = ", ".join(sorted(set(mapping.values())))
        raise MetricsInputError(f"unknown {field}: {raw!r} (expected one of: {valid})")
    return mapping[key]


# ---------------------------------------------------------------------------
# Internals — CLI helpers
# ---------------------------------------------------------------------------


def _resolve_profile(args: argparse.Namespace) -> Profile:
    """Merge CLI overrides over ``profile.md``, raising only on still-missing fields.

    CLI flags take precedence and are read *before* any file field is required,
    so a fully-specified what-if (``--weight --height --age --sex --activity``)
    works even against an empty or partial ``profile.md``.
    """
    fields = _read_state_fields(_opt_path(args.profile) or profile_path())
    return Profile(
        weight_kg=_float_or(
            args.weight, fields.get("current weight"), "current weight"
        ),
        height_cm=_float_or(args.height, fields.get("height"), "height"),
        age=_float_or(args.age, fields.get("age"), "age"),
        sex=cast(Sex, _enum_or(args.sex, fields.get("sex"), _SEX_ALIASES, "sex")),
        activity=cast(
            Activity,
            _enum_or(
                args.activity,
                fields.get("activity level"),
                _ACTIVITY_ALIASES,
                "activity level",
            ),
        ),
    )


def _resolve_goals(args: argparse.Namespace) -> Goals:
    """Merge CLI overrides over ``goals.md``; strategy is required, target optional.

    Protein target precedence: ``--protein`` flag > goals.md value > unset
    (None, meaning ``compute_macros`` uses its per-kg default).
    """
    fields = _read_state_fields(_opt_path(args.goals) or goals_path())
    raw_target = fields.get("target weight")
    file_target = (
        _to_float(raw_target, "target weight") if raw_target else None
    )
    raw_protein = fields.get("protein target")
    file_protein = (
        _to_float(raw_protein, "protein target") if raw_protein else None
    )
    return Goals(
        target_kg=args.target if args.target is not None else file_target,
        strategy=cast(
            Strategy,
            _enum_or(
                args.strategy, fields.get("strategy"), _STRATEGY_ALIASES, "strategy"
            ),
        ),
        protein_g=args.protein if args.protein is not None else file_protein,
    )


def _read_state_fields(path: Path) -> dict[str, str]:
    """Parse a profile/goals markdown file into raw kv fields (empty if absent).

    A missing file yields ``{}`` so CLI overrides can fully supply the values; an
    unreadable-but-present file still surfaces its error.
    """
    if not path.exists():
        return {}
    return parse_kv_markdown(_read_text(path))


def _float_or(cli: float | None, raw: str | None, field: str) -> float:
    if cli is not None:
        return cli
    return _to_float(raw, field)


def _enum_or(
    cli: str | None, raw: str | None, mapping: dict[str, str], field: str
) -> str:
    return _to_enum(cli if cli is not None else raw, mapping, field)


def _resolve_current_weight(args: argparse.Namespace, profile: Profile) -> float:
    """Pick the weight used for BMR/TDEE and the protein default.

    Precedence: explicit ``--weight`` > latest logged WEIGHT event > the
    profile's (possibly stale) weight. ``--weight`` is already folded into
    ``profile.weight_kg`` by ``_resolve_profile``, so it wins automatically; the
    logged weight is only consulted when no flag was supplied.
    """
    if args.weight is not None:
        return args.weight
    logged = latest_logged_weight(_opt_path(args.log))
    return logged if logged is not None else profile.weight_kg


def _read_weight_events(args: argparse.Namespace) -> list[WeightEvent]:
    events = read_events(path=_opt_path(args.log), types="weight")
    return [cast(WeightEvent, ev) for ev in events]


def _read_meal_events(args: argparse.Namespace) -> list[MealEvent]:
    events = read_events(path=_opt_path(args.log), types="meal")
    return [cast(MealEvent, ev) for ev in events]


def _opt_path(value: str | None) -> Path | None:
    return Path(value) if value else None


def _emit(args: argparse.Namespace, payload: dict[str, Any], text: str) -> int:
    if args.json:
        print(json.dumps(payload, default=str, ensure_ascii=False))
    else:
        print(text)
    return 0


def _cmd_targets(args: argparse.Namespace) -> int:
    profile = _resolve_profile(args)
    goals = _resolve_goals(args)
    weight_kg = _resolve_current_weight(args, profile)
    bt = compute_bmr_tdee(
        weight_kg=weight_kg,
        height_cm=profile.height_cm,
        age=profile.age,
        sex=profile.sex,
        activity=profile.activity,
    )
    macros = compute_macros(
        weight_kg=weight_kg,
        tdee=bt.tdee,
        bmr=bt.bmr,
        strategy=goals.strategy,
        protein_g_override=goals.protein_g,
    )
    text = (
        f"BMR {bt.bmr:.0f} kcal/day   TDEE {bt.tdee:.0f} kcal/day "
        f"({bt.activity} x{bt.activity_factor})\n"
        f"Target ({strategy_label(macros.strategy)}): {macros.kcal:.0f} kcal/day\n"
        f"  Protein {macros.protein_g:.0f} g · Fat {macros.fat_g:.0f} g · "
        f"Carbs {macros.carbs_g:.0f} g"
    )
    if macros.bmr_floored:
        text += f"\n{bmr_floor_note(macros.kcal, macros.strategy)}"
    return _emit(args, {"bmr_tdee": asdict(bt), "macros": asdict(macros)}, text)


def _cmd_trend(args: argparse.Namespace) -> int:
    trend = weight_trend(_read_weight_events(args), span_days=args.span_days)
    latest = (
        f"{trend.latest_ema_kg:.1f} kg on {trend.latest_day}"
        if trend.latest_ema_kg is not None
        else "no weigh-ins logged"
    )
    text = f"Weight trend (EMA span {trend.span_days}d): {latest}"
    return _emit(args, asdict(trend), text)


def _cmd_rate(args: argparse.Namespace) -> int:
    trend = weight_trend(_read_weight_events(args), span_days=args.span_days)
    rate = rate_of_change(trend, window_days=args.window_days)
    if rate.kg_per_week is None:
        text = f"Rate: {rate.verdict} — {rate.message}"
    else:
        text = (
            f"Rate: {rate.kg_per_week:+.2f} kg/wk "
            f"({rate.pct_bw_per_week:+.2f}%/wk) over {rate.window_days}d "
            f"-> {rate.verdict}\n  {rate.message}"
        )
    return _emit(args, asdict(rate), text)


def _cmd_projection(args: argparse.Namespace) -> int:
    goals = _resolve_goals(args)
    if goals.target_kg is None:
        raise MetricsInputError("projection needs a target weight (goals or --target)")
    trend = weight_trend(_read_weight_events(args), span_days=args.span_days)
    proj = project_to_goal(
        trend, target_kg=goals.target_kg, window_days=args.window_days
    )
    eta = f", ETA {proj.eta_date}" if proj.eta_date is not None else ""
    text = f"Projection: {proj.status}{eta}\n  {proj.message}"
    return _emit(args, asdict(proj), text)


def _cmd_report(args: argparse.Namespace) -> int:
    profile = _resolve_profile(args)
    goals = _resolve_goals(args)
    weight_kg = _resolve_current_weight(args, profile)
    bt = compute_bmr_tdee(
        weight_kg=weight_kg,
        height_cm=profile.height_cm,
        age=profile.age,
        sex=profile.sex,
        activity=profile.activity,
    )
    macros = compute_macros(
        weight_kg=weight_kg,
        tdee=bt.tdee,
        bmr=bt.bmr,
        strategy=goals.strategy,
        protein_g_override=goals.protein_g,
    )
    trend = weight_trend(_read_weight_events(args), span_days=args.span_days)
    rate = rate_of_change(trend, window_days=args.window_days)
    proj = (
        project_to_goal(trend, target_kg=goals.target_kg, window_days=args.window_days)
        if goals.target_kg is not None
        else None
    )
    payload: dict[str, Any] = {
        "bmr_tdee": asdict(bt),
        "macros": asdict(macros),
        "trend": asdict(trend),
        "rate": asdict(rate),
        "projection": asdict(proj) if proj is not None else None,
    }
    latest = (
        f"{trend.latest_ema_kg:.1f} kg" if trend.latest_ema_kg is not None else "n/a"
    )
    text = (
        f"TDEE {bt.tdee:.0f} | target {macros.kcal:.0f} kcal "
        f"(P{macros.protein_g:.0f}/F{macros.fat_g:.0f}/C{macros.carbs_g:.0f})\n"
        f"Trend {latest} | rate {rate.verdict}"
        + (f" | projection {proj.status}" if proj is not None else "")
    )
    return _emit(args, payload, text)


def _cmd_tdee_observed(args: argparse.Namespace) -> int:
    profile = _resolve_profile(args)
    goals = _resolve_goals(args)
    weight_kg = _resolve_current_weight(args, profile)
    bt = compute_bmr_tdee(
        weight_kg=weight_kg,
        height_cm=profile.height_cm,
        age=profile.age,
        sex=profile.sex,
        activity=profile.activity,
    )
    trend = weight_trend(_read_weight_events(args), span_days=args.span_days)
    result = observed_tdee(
        _read_meal_events(args),
        trend,
        formula_tdee_kcal=bt.tdee,
        strategy=goals.strategy,
        bmr=bt.bmr,
        window_days=args.window_days,
    )
    if result.status != "ok":
        raise MetricsInputError(result.message)

    text = (
        f"Observed TDEE {result.observed_tdee_kcal:.0f} kcal/day "
        f"(formula {result.formula_tdee_kcal:.0f}, {result.delta_kcal:+.0f} delta)\n"
        f"Suggested target ({strategy_label(result.strategy)}): "
        f"{result.suggested_target_kcal:.0f} kcal/day\n"
        f"Coverage: {result.meal_days_logged}/{result.window_days_actual} "
        f"meal-logged days"
    )
    if result.bmr_floored:
        text += f"\n{bmr_floor_note(result.suggested_target_kcal, result.strategy)}"
    return _emit(args, asdict(result), text)


if __name__ == "__main__":
    raise SystemExit(main())
