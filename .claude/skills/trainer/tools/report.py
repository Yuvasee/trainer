"""Weekly rollups + daily 'what now?' nudge for the trainer agent.

Composition layer over :mod:`tools.log` (events) and :mod:`tools.metrics`
(math). Two jobs: summarize history into per-ISO-week rollups (also used for
context compaction so the agent never re-reads the full log), and compose
profile/goals/log/metrics into a :class:`DailyNudge` rendered to ``today.md``
under the data home (``~/.trainer`` by default; see :mod:`tools.paths`).

Pure functions return frozen dataclasses; markdown rendering is a separate,
side-effect-free function of those dataclasses, so rollup math and nudge
composition are unit-testable and the agent/routine consume structured data
rather than scraping prose. This module owns aggregation, nudge composition and
rendering only — it never writes events (:mod:`tools.log`) nor re-derives metric
formulas (:mod:`tools.metrics`). The single side-effecting write is
:func:`write_today`.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import cast

from tools.log import _recovery_data_fields, read_events
from tools.metrics import (
    BmrTdee,
    Goals,
    MacroTargets,
    MetricsInputError,
    Profile,
    Projection,
    RateCheck,
    WeightTrend,
    bmr_floor_note,
    compute_bmr_tdee,
    compute_macros,
    load_goals,
    load_profile,
    project_to_goal,
    rate_of_change,
    strategy_label,
    weight_trend,
)
from tools.paths import ensure_home, today_path
from tools.schema import Event, WeightEvent

DEFAULT_ROLLUP_WEEKS = 8
DEFAULT_SPAN_DAYS = 10

_PROTEIN_LOW_FRAC = 0.85  # flag when avg protein < 85% of target
_SLEEP_LOW_HOURS = 7.0
_HIGH_SORENESS = 4.0
_LOW_MEAL_DAYS = 2
_SPARSE_MEAL_DAYS = 4  # < 4 covered days/week => nutrition too sparse to correlate
_LOW_READINESS = 40  # latest readiness below this => back-off headline
_SPARSE_NUTRITION_MSG = "nutrition data too sparse to correlate with weight trend"

# Bedtimes are clock times around midnight, so averaging raw HH:MM breaks
# (23:50 vs 00:10). All bedtime math runs on minutes-since-noon offsets:
# 12:00 -> 0, 23:30 -> 690, midnight -> 720, 03:00 -> 900 — monotonic across
# the midnight boundary for any realistic bedtime.
_MIDNIGHT_OFFSET_MIN = 720
_BEDTIME_TARGET_START_OFFSET_MIN = 690  # 23:30, the client's bedtime KPI window
_HRV_DROP_PCT = 10.0  # 7-day avg HRV down more than this vs prior week => flag
_HRV_MIN_DAYS = 3  # need at least this many HRV days in each week to compare
_LATE_BEDTIME_STREAK = 3  # consecutive after-midnight bedtimes => flag


class ReportError(Exception):
    """Caller-facing failure (e.g. cannot write today.md)."""


# ---------------------------------------------------------------------------
# Public result types — per-type weekly aggregates
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WeightSummary:
    logged_days: int
    avg_kg: float | None
    start_ema_kg: float | None
    end_ema_kg: float | None
    ema_delta_kg: float | None


@dataclass(frozen=True)
class MealSummary:
    logged_days: int
    total_kcal: float
    total_protein_g: float
    avg_kcal_per_logged_day: float | None
    avg_protein_per_logged_day: float | None
    meal_count: int


@dataclass(frozen=True)
class WorkoutSummary:
    count: int
    total_minutes: float  # elapsed/timer minutes (inflated when not stopped)
    total_active_minutes: float  # moving_min when tracked, else duration_min
    by_kind: tuple[tuple[str, int], ...]
    minutes_by_kind: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class SleepSummary:
    logged_nights: int
    avg_hours: float | None
    avg_quality: float | None
    avg_score: float | None  # 0-100 device sleep score
    avg_bedtime: str | None  # "HH:MM" (circular mean around midnight)
    median_bedtime: str | None  # "HH:MM"
    nights_bedtime_before_midnight: int
    nights_bedtime_in_target: int  # bedtime in 23:30-00:00 (the client KPI)
    nights_with_bedtime: int  # denominator for the two counts above


@dataclass(frozen=True)
class StepsSummary:
    logged_days: int
    avg_steps: float | None
    total_steps: int


@dataclass(frozen=True)
class RecoverySummary:
    logged_days: int
    avg_soreness: float | None
    avg_stress: float | None  # subjective 1-5
    avg_readiness: float | None
    avg_hrv: float | None  # overnight HRV, ms
    avg_rhr: float | None  # resting HR, bpm
    avg_stress_avg: float | None  # Garmin all-day stress, 0-100
    latest_readiness: int | None  # most-recent-by-ts readiness in the week


@dataclass(frozen=True)
class AdherenceSummary:
    logged_days: int
    count: int
    by_status: tuple[tuple[str, int], ...]  # (status, count), busiest first


@dataclass(frozen=True)
class WeeklyRollup:
    iso_year: int
    iso_week: int
    week_start: date
    week_end: date
    partial: bool
    days_with_any_event: int
    weight: WeightSummary
    meals: MealSummary
    workouts: WorkoutSummary
    sleep: SleepSummary
    steps: StepsSummary
    recovery: RecoverySummary
    adherence: AdherenceSummary
    nutrition_coverage_days: int  # |meal-days ∪ adherence-days|
    nutrition_sparse: bool  # non-partial & coverage < _SPARSE_MEAL_DAYS
    notes: tuple[str, ...]


@dataclass(frozen=True)
class HistorySummary:
    weeks: tuple[WeeklyRollup, ...]
    first_week_start: date | None
    last_week_start: date | None


# ---------------------------------------------------------------------------
# Public result types — daily nudge
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NudgeFlag:
    """One actionable observation. ``severity`` drives ordering/emphasis."""

    code: str
    severity: int  # 1 info, 2 watch, 3 act
    message: str


@dataclass(frozen=True)
class HrvWeekChange:
    """7-day average overnight HRV vs the 7 days before that."""

    current_avg_ms: float
    previous_avg_ms: float
    change_pct: float  # negative = HRV dropped


@dataclass(frozen=True)
class DailyNudge:
    as_of: date
    headline: str
    bmr_tdee: BmrTdee | None
    macros: MacroTargets | None
    trend: WeightTrend | None
    rate: RateCheck | None
    projection: Projection | None
    recent_week: WeeklyRollup | None
    flags: tuple[NudgeFlag, ...]
    missing: tuple[str, ...]
    degraded: bool
    hrv_change: HrvWeekChange | None = None
    late_bedtime_streak: int = 0  # trailing logged nights with bedtime past 00:00


# ---------------------------------------------------------------------------
# Public API — rollups (pure)
# ---------------------------------------------------------------------------


def summarize_week(
    events: Sequence[Event],
    *,
    week_start: date,
    today: date | None = None,
    trend: WeightTrend | None = None,
) -> WeeklyRollup:
    """Aggregate one ISO week (Mon..Sun starting ``week_start``) into a rollup.

    ``events`` may span more than the week; only events whose ``ts`` date falls
    in ``[week_start, week_start + 6]`` are counted. ``trend`` (optional)
    supplies EMA for :class:`WeightSummary`; if omitted the EMA fields are
    ``None`` but ``avg_kg`` is still computed. ``partial`` is ``True`` when the
    week reaches today or beyond.
    """
    today = today or date.today()
    week_end = week_start + timedelta(days=6)
    in_week = _supersede_corrections(
        [ev for ev in events if week_start <= _event_day(ev) <= week_end]
    )

    by_type: dict[str, list[Event]] = defaultdict(list)
    for ev in in_week:
        by_type[ev["type"]].append(ev)

    iso_year, iso_week, _ = week_start.isocalendar()
    days_with_event = len({_event_day(ev) for ev in in_week})
    partial = week_end >= today

    # Nutrition coverage = meal-days OR adherence-days (adherence is SOFT
    # coverage: an adherence-logged day counts even without a full meal, and a
    # day carrying both counts once). Sparse only makes sense for a completed
    # week, so partial weeks are never flagged.
    meal_days = {_event_day(ev) for ev in by_type["meal"]}
    adherence_days = {_event_day(ev) for ev in by_type["adherence"]}
    coverage_days = len(meal_days | adherence_days)
    nutrition_sparse = (not partial) and coverage_days < _SPARSE_MEAL_DAYS

    return WeeklyRollup(
        iso_year=iso_year,
        iso_week=iso_week,
        week_start=week_start,
        week_end=week_end,
        partial=partial,
        days_with_any_event=days_with_event,
        weight=_weight_summary(by_type["weight"], week_start, week_end, trend),
        meals=_meal_summary(by_type["meal"]),
        workouts=_workout_summary(by_type["workout"]),
        sleep=_sleep_summary(by_type["sleep"]),
        steps=_steps_summary(by_type["steps"]),
        recovery=_recovery_summary(by_type["recovery"]),
        adherence=_adherence_summary(by_type["adherence"]),
        nutrition_coverage_days=coverage_days,
        nutrition_sparse=nutrition_sparse,
        notes=tuple(str(ev["text"]) for ev in by_type["note"]),  # type: ignore[typeddict-item]
    )


def weekly_rollups(
    path: Path | None = None,
    *,
    weeks: int = DEFAULT_ROLLUP_WEEKS,
    today: date | None = None,
    events: Sequence[Event] | None = None,
    span_days: int = DEFAULT_SPAN_DAYS,
) -> HistorySummary:
    """Last ``weeks`` ISO weeks as a contiguous oldest->newest summary.

    Reads via :func:`tools.log.read_events` when ``events`` is ``None``,
    date-bounded to the window so the whole log is not scanned. Empty
    intervening weeks are emitted as zero-count rollups (no holes), giving the
    regular grid that context compaction wants.
    """
    if weeks < 1:
        raise ReportError("weeks must be >= 1")
    today = today or date.today()
    last_week_start = _week_start(today)
    first_week_start = last_week_start - timedelta(weeks=weeks - 1)

    if events is None:
        events = read_events(
            path=path, start=first_week_start, end=last_week_start + timedelta(days=6)
        )

    weight_events = [cast(WeightEvent, ev) for ev in events if ev["type"] == "weight"]
    trend = weight_trend(weight_events, span_days=span_days) if weight_events else None

    rollups = tuple(
        summarize_week(
            events,
            week_start=first_week_start + timedelta(weeks=i),
            today=today,
            trend=trend,
        )
        for i in range(weeks)
    )
    return HistorySummary(
        weeks=rollups,
        first_week_start=first_week_start,
        last_week_start=last_week_start,
    )


def hrv_week_change(
    events: Sequence[Event], *, today: date | None = None
) -> HrvWeekChange | None:
    """Compare avg overnight HRV over the last 7 days vs the 7 before (pure).

    Averages the ``hrv`` field of recovery events in ``[today-6, today]``
    against ``[today-13, today-7]``. Returns ``None`` unless both windows have
    at least ``_HRV_MIN_DAYS`` values — a two-point "trend" is noise.
    """
    today = today or date.today()
    current_lo = today - timedelta(days=6)
    previous_lo = today - timedelta(days=13)
    current: list[float] = []
    previous: list[float] = []
    for ev in _supersede_corrections(events):
        if ev["type"] != "recovery" or (hrv := ev.get("hrv")) is None:
            continue
        day = _event_day(ev)
        if current_lo <= day <= today:
            current.append(float(hrv))
        elif previous_lo <= day < current_lo:
            previous.append(float(hrv))
    if len(current) < _HRV_MIN_DAYS or len(previous) < _HRV_MIN_DAYS:
        return None
    current_avg = sum(current) / len(current)
    previous_avg = sum(previous) / len(previous)
    return HrvWeekChange(
        current_avg_ms=current_avg,
        previous_avg_ms=previous_avg,
        change_pct=(current_avg - previous_avg) / previous_avg * 100.0,
    )


def late_bedtime_streak(
    events: Sequence[Event], *, today: date | None = None, lookback_days: int = 14
) -> int:
    """Trailing run of logged nights with bedtime strictly after midnight (pure).

    Walks logged sleep nights (latest per day) backwards from the most recent
    within ``lookback_days``; the streak ends at the first night with a bedtime
    of 00:00 or earlier. Nights without a bedtime don't extend the streak but
    also don't break it — a watch left uncharged shouldn't reset the signal.
    """
    today = today or date.today()
    by_day: dict[date, str | None] = {}
    for ev in _supersede_corrections(events):  # ts-ascending: latest per day wins
        if ev["type"] != "sleep":
            continue
        day = _event_day(ev)
        if today - timedelta(days=lookback_days) <= day <= today:
            by_day[day] = ev.get("bedtime")
    streak = 0
    for day in sorted(by_day, reverse=True):
        bedtime = by_day[day]
        if bedtime is None:
            continue
        if _bedtime_offset_min(bedtime) > _MIDNIGHT_OFFSET_MIN:
            streak += 1
        else:
            break
    return streak


def history_summary(
    path: Path | None = None,
    *,
    weeks: int = DEFAULT_ROLLUP_WEEKS,
    today: date | None = None,
) -> HistorySummary:
    """Thin alias of :func:`weekly_rollups` for the compaction call-site name."""
    return weekly_rollups(path, weeks=weeks, today=today)


# ---------------------------------------------------------------------------
# Public API — nudge (pure composition)
# ---------------------------------------------------------------------------


def build_nudge(
    *,
    profile: Profile | None,
    goals: Goals | None,
    recent: WeeklyRollup | None,
    trend: WeightTrend | None,
    today: date | None = None,
    missing: Sequence[str] = (),
    hrv_change: HrvWeekChange | None = None,
    late_bedtimes: int = 0,
) -> DailyNudge:
    """Compose a :class:`DailyNudge` from already-loaded inputs.

    Pure: no I/O and no clock except the ``today`` default. Any ``None`` input
    degrades gracefully — missing prerequisites are recorded in ``missing``
    instead of raising.
    """
    today = today or date.today()
    missing_set = list(missing)

    bmr_tdee: BmrTdee | None = None
    macros: MacroTargets | None = None
    strategy = goals.strategy if goals is not None else "recomp"
    protein_override = goals.protein_g if goals is not None else None
    if profile is not None:
        # Prefer the latest logged weight (trend EMA's latest raw day) over the
        # possibly-stale profile weight for BMR/TDEE and the protein default.
        weight_kg = _current_weight(profile, trend)
        bmr_tdee = compute_bmr_tdee(
            weight_kg=weight_kg,
            height_cm=profile.height_cm,
            age=profile.age,
            sex=profile.sex,
            activity=profile.activity,
        )
        macros = compute_macros(
            weight_kg=weight_kg,
            tdee=bmr_tdee.tdee,
            bmr=bmr_tdee.bmr,
            strategy=strategy,
            protein_g_override=protein_override,
        )
    elif "profile" not in missing_set:
        missing_set.append("profile")

    rate: RateCheck | None = None
    projection: Projection | None = None
    if trend is not None:
        rate = rate_of_change(trend)
        if goals is not None and goals.target_kg is not None:
            projection = project_to_goal(trend, target_kg=goals.target_kg)
        elif "goals.target_kg" not in missing_set:
            missing_set.append("goals.target_kg")
    elif "log:weight" not in missing_set:
        missing_set.append("log:weight")

    flags = _derive_flags(
        macros=macros,
        rate=rate,
        projection=projection,
        recent=recent,
        hrv_change=hrv_change,
        late_bedtimes=late_bedtimes,
    )
    headline = _headline(
        flags=flags,
        projection=projection,
        macros=macros,
        missing=missing_set,
    )
    return DailyNudge(
        as_of=today,
        headline=headline,
        bmr_tdee=bmr_tdee,
        macros=macros,
        trend=trend,
        rate=rate,
        projection=projection,
        recent_week=recent,
        flags=flags,
        missing=tuple(missing_set),
        degraded=bool(missing_set),
        hrv_change=hrv_change,
        late_bedtime_streak=late_bedtimes,
    )


def load_and_build_nudge(
    *,
    log_path: Path | None = None,
    profile_path: Path | None = None,
    goals_path: Path | None = None,
    today: date | None = None,
    span_days: int = DEFAULT_SPAN_DAYS,
) -> DailyNudge:
    """I/O wrapper: load profile/goals/log, compute trend + most-recent week.

    Each load failure is caught and recorded in ``missing`` rather than raised,
    so a half-onboarded user still gets a nudge.
    """
    today = today or date.today()
    missing: list[str] = []

    profile: Profile | None = None
    try:
        profile = load_profile(profile_path)
    except MetricsInputError:
        missing.append("profile")

    goals: Goals | None = None
    try:
        goals = load_goals(goals_path)
    except MetricsInputError:
        missing.append("goals")

    events = read_events(path=log_path)
    weight_events = [cast(WeightEvent, ev) for ev in events if ev["type"] == "weight"]
    trend = weight_trend(weight_events, span_days=span_days) if weight_events else None

    recent = summarize_week(
        events, week_start=_week_start(today), today=today, trend=trend
    )
    return build_nudge(
        profile=profile,
        goals=goals,
        recent=recent,
        trend=trend,
        today=today,
        missing=missing,
        hrv_change=hrv_week_change(events, today=today),
        late_bedtimes=late_bedtime_streak(events, today=today),
    )


# ---------------------------------------------------------------------------
# Public API — rendering (pure: dataclass -> str)
# ---------------------------------------------------------------------------


def render_nudge(nudge: DailyNudge) -> str:
    """Render a :class:`DailyNudge` as the markdown body for ``today.md``."""
    lines = [
        f"# Today — {nudge.as_of.isoformat()}",
        "> Generated by tools/report.py. Overwritten each run; do not edit by hand.",
        "",
        f"**What now?** {nudge.headline}",
        "",
        "## Targets",
    ]
    if nudge.macros is not None and nudge.bmr_tdee is not None:
        m, bt = nudge.macros, nudge.bmr_tdee
        lines.append(
            f"- Calories: {m.kcal:.0f} kcal "
            f"(TDEE {bt.tdee:.0f}, {strategy_label(m.strategy)})"
        )
        if m.bmr_floored:
            lines.append(f"- {bmr_floor_note(m.kcal, m.strategy)}")
        lines.append(
            f"- Protein {m.protein_g:.0f} g · Fat {m.fat_g:.0f} g · "
            f"Carbs {m.carbs_g:.0f} g"
        )
    else:
        lines.append(
            f"- Targets unavailable — profile incomplete ({_join(nudge.missing)})."
        )

    lines += ["", "## Trend & rate"]
    if nudge.trend is not None and nudge.trend.latest_ema_kg is not None:
        lines.append(
            f"- Weight (EMA): {nudge.trend.latest_ema_kg:.1f} kg "
            f"as of {nudge.trend.latest_day}"
        )
    else:
        lines.append("- Weight (EMA): no weigh-ins logged yet.")
    if nudge.rate is not None and nudge.rate.kg_per_week is not None:
        lines.append(
            f"- Rate: {nudge.rate.kg_per_week:+.2f} kg/wk "
            f"({nudge.rate.pct_bw_per_week:+.2f}%/wk) — {nudge.rate.verdict}"
        )
    if nudge.projection is not None:
        eta = f" (ETA {nudge.projection.eta_date})" if nudge.projection.eta_date else ""
        lines.append(f"- Projection: {nudge.projection.status}{eta}")

    lines += ["", _render_recent(nudge.recent_week), "", "## Flags"]
    if nudge.flags:
        labels = {1: "info", 2: "watch", 3: "act"}
        lines += [
            f"- [{labels.get(f.severity, 'info')}] {f.message}" for f in nudge.flags
        ]
    else:
        lines.append("- No flags — keep going.")
    return "\n".join(lines) + "\n"


def render_rollups(summary: HistorySummary) -> str:
    """Render a :class:`HistorySummary` as a compact markdown table."""
    header = (
        "# Weekly history\n\n"
        "| Week start | Wt(EMA Δ) | kcal/d | prot/d | workouts(act min) | "
        "sleep | bed | hrv/rhr/strs | steps | sore/stress | nutr |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|"
    )
    rows = [_rollup_row(w) for w in summary.weeks]
    legend = (
        "\n\n> workouts(act min) = sessions (active minutes: moving time when "
        "tracked, else logged duration) · sleep = avg h/score · bed = median "
        "bedtime (nights before 00:00 / nights in the 23:30-00:00 target, of "
        "nights with bedtime data) · hrv/rhr/strs = weekly avg overnight HRV "
        "(ms) / resting HR (bpm) / all-day stress (0-100)."
    )
    body = "\n".join([header, *rows]) + legend
    if any(w.nutrition_sparse for w in summary.weeks):
        body += f"\n> `!` = {_SPARSE_NUTRITION_MSG}."
    return body + "\n"


def write_today(nudge: DailyNudge, path: Path | None = None) -> Path:
    """Render and overwrite ``today.md`` (the only write this module does).

    Defaults to ``~/.trainer/today.md`` and creates the data home first.
    """
    if path is None:
        ensure_home()
        target = today_path()
    else:
        target = path
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_nudge(nudge), encoding="utf-8")
    except OSError as exc:
        raise ReportError(f"cannot write {target}: {exc}") from exc
    return target


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``rollup`` / ``nudge`` / ``today``."""
    parser = argparse.ArgumentParser(
        prog="report", description="Trainer weekly rollups + daily nudge."
    )
    parser.add_argument(
        "--log", default=None, help="event log (default ~/.trainer/log.jsonl)"
    )
    parser.add_argument("--profile", default=None, help="default ~/.trainer/profile.md")
    parser.add_argument("--goals", default=None, help="default ~/.trainer/goals.md")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--span-days", type=int, default=DEFAULT_SPAN_DAYS)
    parser.add_argument("--as-of", default=None, help="YYYY-MM-DD (default: today)")

    sub = parser.add_subparsers(dest="cmd", required=True)
    p_rollup = sub.add_parser("rollup", help="weekly history summary")
    p_rollup.add_argument("--weeks", type=int, default=DEFAULT_ROLLUP_WEEKS)
    p_rollup.set_defaults(func=_cmd_rollup)

    p_nudge = sub.add_parser("nudge", help="daily 'what now?' nudge")
    p_nudge.add_argument(
        "--write", action="store_true", help="overwrite ~/.trainer/today.md"
    )
    p_nudge.add_argument("--out", default=None, help="output path for --write")
    p_nudge.set_defaults(func=_cmd_nudge)

    p_today = sub.add_parser("today", help="alias for nudge --write")
    p_today.add_argument("--out", default=None)
    p_today.set_defaults(func=_cmd_today)

    args = parser.parse_args(argv)
    try:
        return cast(int, args.func(args))
    except (ReportError, MetricsInputError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------------------
# Internals — per-type aggregation
# ---------------------------------------------------------------------------


def _weight_summary(
    events: Sequence[Event], start: date, end: date, trend: WeightTrend | None
) -> WeightSummary:
    daily: dict[date, list[float]] = defaultdict(list)
    for ev in events:
        daily[_event_day(ev)].append(float(ev["kg"]))  # type: ignore[typeddict-item]
    day_means = [sum(v) / len(v) for v in daily.values()]
    avg_kg = _mean(day_means)

    start_ema = end_ema = delta = None
    if trend is not None and trend.points:
        in_week = [p for p in trend.points if start <= p.day <= end]
        if in_week:
            start_ema = in_week[0].ema_kg
            end_ema = in_week[-1].ema_kg
            delta = end_ema - start_ema
    return WeightSummary(
        logged_days=len(daily),
        avg_kg=avg_kg,
        start_ema_kg=start_ema,
        end_ema_kg=end_ema,
        ema_delta_kg=delta,
    )


def _meal_summary(events: Sequence[Event]) -> MealSummary:
    days = {_event_day(ev) for ev in events}
    total_kcal = sum(float(ev["kcal"]) for ev in events)  # type: ignore[typeddict-item]
    total_protein = sum(float(ev["protein_g"]) for ev in events)  # type: ignore[typeddict-item]
    n_days = len(days)
    return MealSummary(
        logged_days=n_days,
        total_kcal=total_kcal,
        total_protein_g=total_protein,
        avg_kcal_per_logged_day=total_kcal / n_days if n_days else None,
        avg_protein_per_logged_day=total_protein / n_days if n_days else None,
        meal_count=len(events),
    )


def _workout_summary(events: Sequence[Event]) -> WorkoutSummary:
    counts: dict[str, int] = defaultdict(int)
    minutes: dict[str, float] = defaultdict(float)
    total_min = 0.0
    total_active_min = 0.0
    for ev in events:
        kind = str(ev["kind"])  # type: ignore[typeddict-item]
        dur = float(ev["duration_min"])  # type: ignore[typeddict-item]
        moving = ev.get("moving_min")
        counts[kind] += 1
        minutes[kind] += dur
        total_min += dur
        # Active minutes prefer device moving time: elapsed duration lies when
        # tracking wasn't stopped after the session.
        total_active_min += float(moving) if moving is not None else dur
    by_kind = tuple(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    minutes_by_kind = tuple(sorted(minutes.items(), key=lambda kv: (-kv[1], kv[0])))
    return WorkoutSummary(
        count=len(events),
        total_minutes=total_min,
        total_active_minutes=total_active_min,
        by_kind=by_kind,
        minutes_by_kind=minutes_by_kind,
    )


def _sleep_summary(events: Sequence[Event]) -> SleepSummary:
    # `hours` is required on sleep events, but `quality` is optional (Garmin
    # imports and lightweight manual logs omit it), so read it defensively and
    # average only the values actually present. _mean([]) is None, so a
    # quality-less week degrades to "no data" rather than crashing on KeyError.
    hours = [float(ev["hours"]) for ev in events]  # type: ignore[typeddict-item]
    quality = [float(q) for ev in events if (q := ev.get("quality")) is not None]
    score = [float(s) for ev in events if (s := ev.get("score")) is not None]
    offsets = [
        _bedtime_offset_min(b) for ev in events if (b := ev.get("bedtime")) is not None
    ]
    return SleepSummary(
        logged_nights=len(events),
        avg_hours=_mean(hours),
        avg_quality=_mean(quality),
        avg_score=_mean(score),
        avg_bedtime=_offset_to_hhmm(sum(offsets) / len(offsets)) if offsets else None,
        median_bedtime=_offset_to_hhmm(statistics.median(offsets)) if offsets else None,
        nights_bedtime_before_midnight=sum(
            1 for o in offsets if o < _MIDNIGHT_OFFSET_MIN
        ),
        nights_bedtime_in_target=sum(
            1
            for o in offsets
            if _BEDTIME_TARGET_START_OFFSET_MIN <= o <= _MIDNIGHT_OFFSET_MIN
        ),
        nights_with_bedtime=len(offsets),
    )


def _steps_summary(events: Sequence[Event]) -> StepsSummary:
    counts = [int(ev["count"]) for ev in events]  # type: ignore[typeddict-item]
    return StepsSummary(
        logged_days=len(events),
        avg_steps=_mean([float(c) for c in counts]),
        total_steps=sum(counts),
    )


def _recovery_summary(events: Sequence[Event]) -> RecoverySummary:
    # soreness/stress/readiness are optional on recovery events (schema requires
    # only one of soreness/stress/readiness/notes), so read them defensively and
    # average only the values actually present. _mean([]) is None, so a metric no
    # event carried stays None rather than crashing on a missing key.
    soreness = [float(s) for ev in events if (s := ev.get("soreness")) is not None]
    stress = [float(s) for ev in events if (s := ev.get("stress")) is not None]
    hrv = [float(v) for ev in events if (v := ev.get("hrv")) is not None]
    rhr = [float(v) for ev in events if (v := ev.get("rhr")) is not None]
    stress_avg = [float(v) for ev in events if (v := ev.get("stress_avg")) is not None]
    readiness = [
        (str(ev["ts"]), int(r))
        for ev in events
        if (r := ev.get("readiness")) is not None
    ]
    latest_readiness = (
        max(readiness, key=lambda tv: tv[0])[1] if readiness else None
    )
    return RecoverySummary(
        logged_days=len({_event_day(ev) for ev in events}),
        avg_soreness=_mean(soreness),
        avg_stress=_mean(stress),
        avg_readiness=_mean([float(v) for _, v in readiness]),
        avg_hrv=_mean(hrv),
        avg_rhr=_mean(rhr),
        avg_stress_avg=_mean(stress_avg),
        latest_readiness=latest_readiness,
    )


def _adherence_summary(events: Sequence[Event]) -> AdherenceSummary:
    days = {_event_day(ev) for ev in events}
    counts: dict[str, int] = defaultdict(int)
    for ev in events:
        counts[str(ev["status"])] += 1  # type: ignore[typeddict-item]
    by_status = tuple(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return AdherenceSummary(
        logged_days=len(days),
        count=len(events),
        by_status=by_status,
    )


# ---------------------------------------------------------------------------
# Internals — nudge derivation
# ---------------------------------------------------------------------------


def _derive_flags(
    *,
    macros: MacroTargets | None,
    rate: RateCheck | None,
    projection: Projection | None,
    recent: WeeklyRollup | None,
    hrv_change: HrvWeekChange | None = None,
    late_bedtimes: int = 0,
) -> tuple[NudgeFlag, ...]:
    flags: list[NudgeFlag] = []
    if hrv_change is not None and hrv_change.change_pct <= -_HRV_DROP_PCT:
        flags.append(
            NudgeFlag(
                "hrv_drop",
                2,
                f"7-day avg HRV {hrv_change.current_avg_ms:.0f} ms is "
                f"{-hrv_change.change_pct:.0f}% below the previous week "
                f"({hrv_change.previous_avg_ms:.0f} ms) — under-recovery "
                f"signal: keep sessions easy and protect sleep (recovery.md).",
            )
        )
    if late_bedtimes >= _LATE_BEDTIME_STREAK:
        flags.append(
            NudgeFlag(
                "late_bedtimes",
                2,
                f"{late_bedtimes} nights in a row in bed after midnight — "
                f"tonight, hit the 23:30-00:00 window (recovery.md).",
            )
        )
    if rate is not None:
        if rate.verdict == "too_fast_loss":
            flags.append(NudgeFlag("rate_too_fast", 3, rate.message))
        elif rate.verdict == "fast_gain":
            flags.append(NudgeFlag("rate_fast_gain", 2, rate.message))
    if projection is not None and projection.status == "wrong_direction":
        flags.append(NudgeFlag("wrong_direction", 3, projection.message))

    if recent is not None:
        # Readiness fires regardless of `partial` — a low score today is
        # actionable immediately (recovery overrides load). Severity 3 + a
        # low-sorting code makes it win the headline over other act-band flags.
        readiness = recent.recovery.latest_readiness
        if readiness is not None and readiness < _LOW_READINESS:
            flags.append(
                NudgeFlag(
                    "low_readiness",
                    3,
                    f"Readiness {readiness}/100 is low — back off today: drop "
                    f"intensity/volume or take a recovery day "
                    f"(recovery.md; recovery overrides load).",
                )
            )
        meals = recent.meals
        if (
            macros is not None
            and meals.avg_protein_per_logged_day is not None
            and meals.avg_protein_per_logged_day < macros.protein_g * _PROTEIN_LOW_FRAC
        ):
            flags.append(
                NudgeFlag(
                    "protein_low",
                    2,
                    f"Protein averaging {meals.avg_protein_per_logged_day:.0f} g/day, "
                    f"below the {macros.protein_g:.0f} g target (nutrition.md §5).",
                )
            )
        if not recent.partial and meals.logged_days <= _LOW_MEAL_DAYS:
            flags.append(
                NudgeFlag(
                    "low_meal_logging",
                    1,
                    "Few meals logged this week — log intake so targets can adapt.",
                )
            )
        if recent.weight.logged_days == 0:
            flags.append(
                NudgeFlag(
                    "no_weigh_in",
                    2,
                    "No weigh-ins this week — can't track a trend without them.",
                )
            )
        avg_hours = recent.sleep.avg_hours
        if avg_hours is not None and avg_hours < _SLEEP_LOW_HOURS:
            flags.append(
                NudgeFlag(
                    "sleep_low",
                    1,
                    f"Sleep averaging {recent.sleep.avg_hours:.1f} h — aim for 7-9 h "
                    f"(recovery.md).",
                )
            )
        if (
            recent.recovery.avg_soreness is not None
            and recent.recovery.avg_soreness >= _HIGH_SORENESS
        ):
            flags.append(
                NudgeFlag(
                    "high_soreness",
                    2,
                    "Soreness is high — consider a lighter session or rest day.",
                )
            )
    return tuple(sorted(flags, key=lambda f: (-f.severity, f.code)))


def _headline(
    *,
    flags: tuple[NudgeFlag, ...],
    projection: Projection | None,
    macros: MacroTargets | None,
    missing: Sequence[str],
) -> str:
    if flags:
        return flags[0].message
    if projection is not None and projection.status == "on_track":
        return projection.message
    if "profile" in missing or "goals.target_kg" in missing:
        return f"Let's finish setup: I still need {_join(missing)}."
    return "On track — keep logging weight, meals and training."


# ---------------------------------------------------------------------------
# Internals — rendering helpers
# ---------------------------------------------------------------------------


def _render_recent(week: WeeklyRollup | None) -> str:
    if week is None:
        return "## Recent week\n- No data yet."
    tag = ", partial" if week.partial else ""
    header = f"## Recent week ({week.week_start}..{week.week_end}{tag})"
    logged = (
        f"- Logged: weight {week.weight.logged_days}d · "
        f"meals {week.meals.logged_days}d · "
        f"workouts {week.workouts.count} "
        f"({week.workouts.total_active_minutes:.0f} active min) · "
        f"sleep {week.sleep.logged_nights}n"
    )
    ready = week.recovery.latest_readiness
    ready_str = f" · readiness {ready}/100" if ready is not None else ""
    hrv = week.recovery.avg_hrv
    hrv_str = f" · HRV {hrv:.0f} ms" if hrv is not None else ""
    stress_avg = week.recovery.avg_stress_avg
    stress_str = f" · stress {stress_avg:.0f}/100" if stress_avg is not None else ""
    avg = (
        f"- Avg: {_fmt(week.meals.avg_kcal_per_logged_day, '.0f')} kcal/"
        f"{_fmt(week.meals.avg_protein_per_logged_day, '.0f')} g protein · "
        f"sleep {_fmt(week.sleep.avg_hours, '.1f')} h · "
        f"steps {_fmt(week.steps.avg_steps, '.0f')}"
        f"{ready_str}{hrv_str}{stress_str}"
    )
    lines = [header, logged, avg]
    if week.sleep.nights_with_bedtime:
        lines.append(
            f"- Bedtime: median {week.sleep.median_bedtime} · "
            f"{week.sleep.nights_bedtime_in_target}/"
            f"{week.sleep.nights_with_bedtime} nights in the 23:30-00:00 target"
        )
    return "\n".join(lines)


def _rollup_row(w: WeeklyRollup) -> str:
    delta = w.weight.ema_delta_kg
    wt = _fmt(delta, "+.1f") if delta is not None else "—"
    nutr = f"{w.nutrition_coverage_days}{'!' if w.nutrition_sparse else ''}"
    soreness = _fmt(w.recovery.avg_soreness, ".1f")
    stress = _fmt(w.recovery.avg_stress, ".1f")
    sleep = f"{_fmt(w.sleep.avg_hours, '.1f')}/{_fmt(w.sleep.avg_score, '.0f')}"
    bed = (
        f"{w.sleep.median_bedtime} "
        f"({w.sleep.nights_bedtime_before_midnight}/"
        f"{w.sleep.nights_bedtime_in_target} of {w.sleep.nights_with_bedtime})"
        if w.sleep.median_bedtime is not None
        else "—"
    )
    hrv_rhr_strs = (
        f"{_fmt(w.recovery.avg_hrv, '.0f')}/{_fmt(w.recovery.avg_rhr, '.0f')}/"
        f"{_fmt(w.recovery.avg_stress_avg, '.0f')}"
    )
    return (
        f"| {w.week_start}{'*' if w.partial else ''} | {wt} | "
        f"{_fmt(w.meals.avg_kcal_per_logged_day, '.0f')} | "
        f"{_fmt(w.meals.avg_protein_per_logged_day, '.0f')} | "
        f"{w.workouts.count}({w.workouts.total_active_minutes:.0f}) | "
        f"{sleep} | {bed} | {hrv_rhr_strs} | "
        f"{_fmt(w.steps.avg_steps, '.0f')} | "
        f"{soreness}/{stress} | "
        f"{nutr} |"
    )


def _fmt(value: float | None, spec: str) -> str:
    return format(value, spec) if value is not None else "—"


def _join(items: Sequence[str]) -> str:
    return ", ".join(items) if items else "more data"


# ---------------------------------------------------------------------------
# Internals — CLI helpers
# ---------------------------------------------------------------------------


def _cmd_rollup(args: argparse.Namespace) -> int:
    summary = weekly_rollups(
        _opt_path(args.log),
        weeks=args.weeks,
        today=_opt_date(args.as_of),
        span_days=args.span_days,
    )
    if args.json:
        print(json.dumps(asdict(summary), default=str, ensure_ascii=False))
    else:
        print(render_rollups(summary))
    return 0


def _cmd_nudge(args: argparse.Namespace) -> int:
    nudge = load_and_build_nudge(
        log_path=_opt_path(args.log),
        profile_path=_opt_path(args.profile),
        goals_path=_opt_path(args.goals),
        today=_opt_date(args.as_of),
        span_days=args.span_days,
    )
    if args.write:
        path = write_today(nudge, _opt_path(args.out))
        print(f"wrote {path}")
    elif args.json:
        print(json.dumps(asdict(nudge), default=str, ensure_ascii=False))
    else:
        print(render_nudge(nudge))
    return 0


def _cmd_today(args: argparse.Namespace) -> int:
    args.write = True
    args.json = False
    return _cmd_nudge(args)


def _opt_path(value: str | None) -> Path | None:
    return Path(value) if value else None


def _opt_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


# ---------------------------------------------------------------------------
# Internals — misc
# ---------------------------------------------------------------------------


def _event_day(event: Event) -> date:
    return date.fromisoformat(event["ts"][:10])


# Types where a same-``ts`` twin can only be a correction. Device events carry
# a unique device timestamp (workout) or the canonical noon stamp with a
# one-per-day import gate (sleep, steps). Everything else legitimately repeats
# a timestamp — meals logged in one batch — and must never be collapsed.
# Recovery is the exception handled per metric: several field-groups share the
# noon stamp (hrv row + stress_avg row), so a later copy supersedes only the
# metrics it carries.
_CORRECTABLE_TYPES = frozenset({"workout", "sleep", "steps"})


def _supersede_corrections(events: Sequence[Event]) -> list[Event]:
    """Collapse corrections: of workout/sleep/steps events sharing
    ``(type, ts)``, the last wins; for recovery, the last value of each metric
    at a ``ts`` wins.

    The log is append-only, so an enrichment/correction (e.g. a backfilled
    workout gaining ``moving_min``, a synced Body Battery converging on its
    final value) is a NEW line with the same ``ts`` as the event it
    supersedes. Aggregating both would double-count, so every reader in this
    module funnels events through here first. Input order is the read-side
    order (ts-ascending, file order within a ts), making "last" the most
    recently appended. A recovery event stripped of every metric is dropped.
    """
    latest: dict[tuple[str, str], int] = {}
    latest_metric: dict[tuple[str, str], int] = {}
    keep: list[Event | None] = []
    for ev in events:
        if ev["type"] == "recovery":
            for metric in _recovery_data_fields(ev):
                key = (ev["ts"], metric)
                if key in latest_metric:
                    keep[latest_metric[key]] = _drop_recovery_metric(
                        keep[latest_metric[key]], metric
                    )
                latest_metric[key] = len(keep)
            keep.append(ev)
            continue
        if ev["type"] not in _CORRECTABLE_TYPES:
            keep.append(ev)
            continue
        key = (ev["type"], ev["ts"])
        if key in latest:
            keep[latest[key]] = None  # superseded by this later copy
        latest[key] = len(keep)
        keep.append(ev)
    return [ev for ev in keep if ev is not None]


def _drop_recovery_metric(event: Event | None, metric: str) -> Event | None:
    if event is None:
        return None
    remaining = cast(Event, {k: v for k, v in event.items() if k != metric})
    return remaining if _recovery_data_fields(remaining) else None


def _bedtime_offset_min(hhmm: str) -> int:
    """Bedtime ``HH:MM`` -> minutes since noon (23:30 -> 690, 00:30 -> 750)."""
    hours, minutes = hhmm.split(":")
    return (int(hours) * 60 + int(minutes) - _MIDNIGHT_OFFSET_MIN) % 1440


def _offset_to_hhmm(offset_min: float) -> str:
    """Inverse of :func:`_bedtime_offset_min` (rounds to the minute)."""
    total = (int(round(offset_min)) + _MIDNIGHT_OFFSET_MIN) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _current_weight(profile: Profile, trend: WeightTrend | None) -> float:
    """Resolve current weight: latest logged weigh-in, else the profile weight.

    The trend lays weigh-ins on a daily grid, so the most recent point whose
    ``raw_kg`` is set is the latest actual logged weight; gap days (raw_kg None)
    are skipped. Falls back to the (possibly stale) profile weight when nothing
    has been logged.
    """
    if trend is not None:
        for point in reversed(trend.points):
            if point.raw_kg is not None:
                return point.raw_kg
    return profile.weight_kg


if __name__ == "__main__":
    raise SystemExit(main())
