"""Static local dashboard: one self-contained HTML page from the trainer data.

Reads the event log + profile/goals through the same modules the agent uses
(:mod:`tools.report` / :mod:`tools.metrics` — every number on the page is
computed here in Python, never in the browser), injects the resulting JSON
payload into ``dashboard_template.html`` (next to this file), and writes a
fully offline ``dashboard.html`` into the data home. The page needs no server
and no network: regenerating it *is* the refresh mechanism — the daily launchd
job runs it after the Garmin sync, or run it by hand:

    python3 tools/cli.py dashboard [--out PATH]

Chart data is day-gridded (contiguous days, ``None`` for gaps) so the
client-side range toggle can slice "last 30 days" without date math in JS.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

if __package__ in (None, ""):
    # Direct-file execution: make `import tools.*` resolve against the skill dir.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from typing import Any, cast  # noqa: E402

from tools.log import read_events  # noqa: E402
from tools.paths import data_home, ensure_home  # noqa: E402
from tools.report import (  # noqa: E402
    DailyNudge,
    _supersede_corrections,
    load_and_build_nudge,
)
from tools.schema import Event, normalize_kind  # noqa: E402

TEMPLATE_PATH = Path(__file__).resolve().parent / "dashboard_template.html"
DASHBOARD_FILENAME = "dashboard.html"

# Fixed legend order for the weekly training chart; everything else folds into
# the trailing bucket. Colors are assigned by this order in the template and
# must never be cycled or re-ranked.
KIND_SLOTS = ("cycling", "strength", "yoga", "run")
KIND_OTHER = "другое"


class DashboardError(Exception):
    """Caller-facing failure (missing template, unwritable output)."""


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: build the payload and write ``dashboard.html``."""
    parser = argparse.ArgumentParser(
        prog="dashboard", description="Generate the local trainer dashboard."
    )
    parser.add_argument("--log", default=None, help="event log override")
    parser.add_argument("--profile", default=None, help="profile.md override")
    parser.add_argument("--goals", default=None, help="goals.md override")
    parser.add_argument("--out", default=None, help="output HTML path")
    parser.add_argument("--as-of", default=None, help="YYYY-MM-DD (default: today)")
    args = parser.parse_args(argv)
    try:
        payload = build_payload(
            log_path=Path(args.log) if args.log else None,
            profile_path=Path(args.profile) if args.profile else None,
            goals_path=Path(args.goals) if args.goals else None,
            today=date.fromisoformat(args.as_of) if args.as_of else None,
        )
        out = write_dashboard(payload, Path(args.out) if args.out else None)
    except DashboardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {out}")
    return 0


def build_payload(
    *,
    log_path: Path | None = None,
    profile_path: Path | None = None,
    goals_path: Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Compose everything the page shows into one JSON-ready dict.

    All aggregation happens here; the template's JS only slices, scales and
    draws. Missing profile/goals degrade the affected blocks to ``None`` the
    same way the nudge does.
    """
    today = today or date.today()
    nudge = load_and_build_nudge(
        log_path=log_path,
        profile_path=profile_path,
        goals_path=goals_path,
        today=today,
    )
    events = _supersede_corrections(read_events(path=log_path))

    return {
        "generated": today.isoformat(),
        "tiles": _tiles(nudge),
        "flags": [
            {"severity": f.severity, "code": f.code, "message": f.message}
            for f in nudge.flags
        ],
        "headline": nudge.headline,
        "weight": _weight_series(nudge),
        "waist": _waist_series(events),
        "sleep": _sleep_series(events, today),
        "recovery": _recovery_series(events, today),
        "steps": _steps_series(events, today),
        "workouts": _workout_weeks(events, today),
        "nutrition": _nutrition_series(events, today, nudge),
    }


def render_html(payload: dict[str, Any]) -> str:
    """Inject the payload into the bundled template."""
    try:
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise DashboardError(f"cannot read template {TEMPLATE_PATH}: {exc}") from exc
    marker = "__DATA__"
    if marker not in template:
        raise DashboardError(f"template {TEMPLATE_PATH} lacks the {marker} marker")
    return template.replace(marker, json.dumps(payload, ensure_ascii=False))


def write_dashboard(payload: dict[str, Any], out: Path | None = None) -> Path:
    """Render and write the page (default: ``<data home>/dashboard.html``)."""
    if out is None:
        ensure_home()
        out = data_home() / DASHBOARD_FILENAME
    html = render_html(payload)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html, encoding="utf-8")
    except OSError as exc:
        raise DashboardError(f"cannot write {out}: {exc}") from exc
    return out


# ---------------------------------------------------------------------------
# Series builders (pure: events -> JSON-ready dicts)
# ---------------------------------------------------------------------------


def _tiles(nudge: DailyNudge) -> dict[str, Any]:
    trend = nudge.trend
    latest_raw = None
    latest_raw_day = None
    if trend is not None:
        for point in reversed(trend.points):
            if point.raw_kg is not None:
                latest_raw, latest_raw_day = point.raw_kg, point.day.isoformat()
                break
    return {
        "ema": round(trend.latest_ema_kg, 2)
        if trend is not None and trend.latest_ema_kg is not None
        else None,
        "raw": latest_raw,
        "raw_day": latest_raw_day,
        "rate": _asdict_or_none(nudge.rate),
        "projection": _asdict_or_none(nudge.projection),
        "hrv_change": _asdict_or_none(nudge.hrv_change),
        "late_bedtime_streak": nudge.late_bedtime_streak,
    }


def _weight_series(nudge: DailyNudge) -> dict[str, Any] | None:
    if nudge.trend is None:
        return None
    target = None
    if nudge.projection is not None:
        target = nudge.projection.target_kg
    return {
        "grid": [
            {
                "d": p.day.isoformat(),
                "raw": p.raw_kg,
                "ema": round(p.ema_kg, 3) if p.ema_kg is not None else None,
            }
            for p in nudge.trend.points
        ],
        "target": target,
    }


def _waist_series(events: list[Event]) -> list[dict[str, Any]]:
    by_day: dict[date, float] = {}
    for ev in events:
        if ev["type"] == "waist":
            by_day[_day(ev)] = ev["cm"]  # events are ts-sorted: latest per day wins
    return [{"d": day.isoformat(), "cm": cm} for day, cm in sorted(by_day.items())]


def _sleep_series(events: list[Event], today: date) -> dict[str, Any]:
    by_day: dict[date, dict[str, Any]] = {}
    for ev in events:
        if ev["type"] != "sleep":
            continue
        day = _day(ev)
        night: dict[str, Any] = {"hours": ev.get("hours")}
        for key in ("score", "quality", "deep_min", "rem_min", "light_min",
                    "awake_min", "bedtime"):
            night[key] = ev.get(key)
        by_day[day] = night  # events are ts-sorted: latest per day wins
    days = []
    for day in _day_grid(by_day, today):
        night = by_day.get(day, {})
        bedtime = night.get("bedtime")
        days.append(
            {
                "d": day.isoformat(),
                "hours": night.get("hours"),
                "score": night.get("score"),
                "deep": night.get("deep_min"),
                "rem": night.get("rem_min"),
                "light": night.get("light_min"),
                "awake": night.get("awake_min"),
                "bed_off": _bedtime_offset(bedtime),
                "bedtime": bedtime,
            }
        )
    return {"days": days}


def _recovery_series(events: list[Event], today: date) -> dict[str, Any]:
    by_day: dict[date, dict[str, Any]] = {}
    for ev in events:
        if ev["type"] != "recovery":
            continue
        slot = by_day.setdefault(_day(ev), {})
        for key in ("hrv", "rhr", "stress_avg", "body_battery", "readiness"):
            if (value := ev.get(key)) is not None:
                slot[key] = value
    days = [
        {
            "d": day.isoformat(),
            "hrv": by_day.get(day, {}).get("hrv"),
            "rhr": by_day.get(day, {}).get("rhr"),
            "stress": by_day.get(day, {}).get("stress_avg"),
            "bb": by_day.get(day, {}).get("body_battery"),
            "readiness": by_day.get(day, {}).get("readiness"),
        }
        for day in _day_grid(by_day, today)
    ]
    return {"days": days}


def _steps_series(events: list[Event], today: date) -> dict[str, Any]:
    by_day: dict[date, int] = {}
    for ev in events:
        if ev["type"] == "steps":
            by_day[_day(ev)] = int(cast(int, ev.get("count", 0)))
    days = [
        {"d": day.isoformat(), "count": by_day.get(day)}
        for day in _day_grid(by_day, today)
    ]
    return {"days": days}


def _workout_weeks(events: list[Event], today: date) -> dict[str, Any]:
    """Active minutes per ISO week, split by canonical kind (fixed slots)."""
    weeks: dict[date, dict[str, float]] = {}
    for ev in events:
        if ev["type"] != "workout":
            continue
        week = _week_start(_day(ev))
        kind, _known = normalize_kind(str(ev.get("kind", "")))
        slot = kind if kind in KIND_SLOTS else KIND_OTHER
        moving = ev.get("moving_min")
        minutes = float(cast(float, moving if moving is not None
                             else ev.get("duration_min", 0.0)))
        weeks.setdefault(week, {})[slot] = weeks.get(week, {}).get(slot, 0.0) + minutes
    if not weeks:
        return {"weeks": [], "kinds": [*KIND_SLOTS, KIND_OTHER]}
    first = min(weeks)
    last = _week_start(today)
    grid = []
    week = first
    while week <= last:
        by_kind = weeks.get(week, {})
        grid.append(
            {
                "start": week.isoformat(),
                "by_kind": {k: round(v, 1) for k, v in by_kind.items()},
                "total": round(sum(by_kind.values()), 1),
            }
        )
        week += timedelta(days=7)
    return {"weeks": grid, "kinds": [*KIND_SLOTS, KIND_OTHER]}


def _nutrition_series(
    events: list[Event], today: date, nudge: DailyNudge
) -> dict[str, Any]:
    by_day: dict[date, dict[str, float]] = {}
    for ev in events:
        if ev["type"] != "meal":
            continue
        slot = by_day.setdefault(_day(ev), {"kcal": 0.0, "protein": 0.0})
        slot["kcal"] += float(cast(float, ev.get("kcal", 0.0)))
        slot["protein"] += float(cast(float, ev.get("protein_g", 0.0)))
    days = [
        {
            "d": day.isoformat(),
            "kcal": round(by_day[day]["kcal"]) if day in by_day else None,
            "protein": round(by_day[day]["protein"]) if day in by_day else None,
        }
        for day in _day_grid(by_day, today)
    ]
    macros = nudge.macros
    return {
        "days": days,
        "kcal_target": round(macros.kcal) if macros is not None else None,
        "protein_target": round(macros.protein_g) if macros is not None else None,
    }


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _day(event: Event) -> date:
    return date.fromisoformat(event["ts"][:10])


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _day_grid(by_day: dict[date, Any], today: date) -> list[date]:
    """Contiguous days from the series' first datum through today."""
    if not by_day:
        return []
    first = min(by_day)
    return [first + timedelta(days=i) for i in range((today - first).days + 1)]


def _bedtime_offset(bedtime: Any) -> int | None:
    """Bedtime ``HH:MM`` -> minutes since noon (23:30 -> 690, 00:30 -> 750)."""
    if not isinstance(bedtime, str) or ":" not in bedtime:
        return None
    hours, minutes = bedtime.split(":")
    return (int(hours) * 60 + int(minutes) - 720) % 1440


def _asdict_or_none(obj: Any) -> dict[str, Any] | None:
    if obj is None:
        return None
    return {
        k: (v.isoformat() if isinstance(v, date) else v)
        for k, v in asdict(obj).items()
    }


if __name__ == "__main__":
    raise SystemExit(main())
