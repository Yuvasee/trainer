"""Daily Garmin Connect -> trainer-log sync (optional tool, needs `garminconnect`).

Unlike the CSV importer (`tools/garmin.py`), this talks to Garmin's *unofficial*
Connect API via the third-party ``garminconnect`` package (v0.3.6+, the
curl_cffi rebuild). It is deliberately kept OUT of ``cli.py`` so the core skill
stays stdlib-only; run it with the dependency provided ad hoc:

    uv run --with garminconnect python3 tools/garmin_sync.py login
    uv run --with garminconnect python3 tools/garmin_sync.py sync [--days N]

``login`` is one-time and interactive (email/password + MFA code); tokens are
cached under ``<data home>/.garmin-tokens`` and auto-refresh on every sync, so
``sync`` runs headless (cron/launchd) until Garmin revokes the refresh token.

``sync`` pulls the last N days of sleep (hours/score/bedtime/wake + stage
minutes), steps, HRV, resting HR, Body Battery, Training Readiness, all-day
stress, and activities (with moving time / distance / avg HR / calories), maps
them onto the same event shapes as the CSV importer, and appends new days
through :func:`tools.log.import_events` — the shared idempotent dedup gate — so
daily re-runs and overlap with manual logging are safe by construction. The
all-day stress average is emitted as its OWN recovery event (not merged into
the HRV/RHR one): the import gate's per-field recovery dedup then lets it land
on historical days that already carry an HRV row, without touching dedup logic.

Every fetched day also *converges*: a run before the user woke or the watch
uploaded the night sees partial values (Body Battery peak, resting HR) or none
yet (HRV, Training Readiness, sleep), and the import gate would freeze that
first copy forever. So when a garmin-sourced recovery metric or sleep/steps
field differs from the logged one (or is missing), ``sync`` appends a same-``ts``
correction — the same machinery as ``backfill`` below. Re-runs with no change
append nothing.

``backfill --since YYYY-MM-DD`` retro-fits history after a schema extension:
days with no event at all are imported as usual, while existing
garmin-sourced events that predate a new field (e.g. workouts without
``moving_min``, sleep without stage minutes) get a *correction* appended — a
full merged copy of the event carrying the new fields, same ``ts``. The log
stays append-only; readers that aggregate (``tools.report``) treat the last
event with an identical ``(type, ts)`` as superseding earlier ones.

Resilience model: this feeds an unattended daily job, so unlike the
all-or-nothing CSV importer a single bad value or failed endpoint must not kill
the run — per-day fetch errors are warned and skipped, schema-invalid events
are warned and dropped, and everything else still lands. API payload shapes
are Garmin's, not ours; the field extraction below is defensive (missing keys
-> field omitted) and ``--dry-run`` prints the built events without appending
so shapes can be eyeballed after any Garmin-side change.

CAVEAT: the unofficial API breaks periodically (it did twice in 2026). The CSV
import path is the always-available fallback.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    # Direct-file execution: make `import tools.*` resolve against the skill dir.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections.abc import Mapping, Sequence  # noqa: E402
from typing import Any  # noqa: E402

from tools.garmin import _score_to_quality  # noqa: E402
from tools.log import (  # noqa: E402
    append_event,
    import_events,
    read_events,
    resolve_log_path,
)
from tools.paths import data_home  # noqa: E402
from tools.schema import SchemaError, normalize_kind, validate_event  # noqa: E402

TOKENSTORE_DIRNAME = ".garmin-tokens"

SOURCE = "garmin"

# Fields added to the schema after the first sync deployments; ``backfill``
# appends a correction for an existing garmin event when the fresh API copy
# carries one of these and the logged copy doesn't.
WORKOUT_ENRICH_FIELDS = (
    "moving_min",
    "distance_km",
    "avg_hr",
    "avg_cadence_spm",
    "kcal",
)
SLEEP_ENRICH_FIELDS = ("deep_min", "rem_min", "light_min", "awake_min")

_NON_DATA_KEYS = frozenset({"type", "ts", "source", "notes"})


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``login`` (one-time, interactive) / ``sync`` / ``status``."""
    parser = argparse.ArgumentParser(
        prog="garmin_sync",
        description="Sync daily Garmin Connect data into the trainer log.",
    )
    parser.add_argument(
        "--tokenstore",
        default=None,
        help="token cache dir (default: <data home>/.garmin-tokens)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="one-time interactive login (MFA ok)")
    p_login.set_defaults(func=_cmd_login)

    p_sync = sub.add_parser("sync", help="pull recent days into the log")
    p_sync.add_argument("--days", type=int, default=7, help="trailing window")
    p_sync.add_argument(
        "--no-activities", action="store_true", help="skip workout import"
    )
    p_sync.add_argument(
        "--activities-since",
        default=None,
        metavar="YYYY-MM-DD",
        help="only import activities from this date on (the day the device "
        "took over workout logging — earlier manual entries have different "
        "timestamps and would duplicate)",
    )
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="print built events as JSON lines; append nothing",
    )
    p_sync.add_argument("--log", default=None, help="log file override")
    p_sync.set_defaults(func=_cmd_sync)

    p_backfill = sub.add_parser(
        "backfill",
        help="retro-fit history: import missing days, append enrichment "
        "corrections for existing garmin events lacking newer fields",
    )
    p_backfill.add_argument(
        "--since", required=True, metavar="YYYY-MM-DD", help="range start (inclusive)"
    )
    p_backfill.add_argument(
        "--activities-since",
        default=None,
        metavar="YYYY-MM-DD",
        help="activity range start (default: --since). Set to the device "
        "handover date — earlier device activities would duplicate their "
        "manually logged twins (different ts, no dedup match)",
    )
    p_backfill.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned imports/corrections as JSON lines; append nothing",
    )
    p_backfill.add_argument("--log", default=None, help="log file override")
    p_backfill.set_defaults(func=_cmd_backfill)

    p_status = sub.add_parser("status", help="check cached-token login")
    p_status.set_defaults(func=_cmd_status)

    args = parser.parse_args(argv)
    return int(args.func(args))


# ---------------------------------------------------------------------------
# Pure mapping: Garmin API payloads -> trainer events (unit-tested)
# ---------------------------------------------------------------------------


def day_events(
    day_iso: str,
    *,
    sleep: dict[str, Any] | None,
    hrv: dict[str, Any] | None,
    rhr: dict[str, Any] | None,
    body_battery: list[dict[str, Any]] | None,
    readiness: list[dict[str, Any]] | None,
    stress: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build the sleep + recovery events for one day from raw API payloads.

    Every extraction is defensive: a missing/renamed key drops that field, it
    never raises. Numbers are round-tripped through int() guards because the
    API mixes ints and floats freely.
    """
    ts = f"{day_iso}T12:00:00"
    events: list[dict[str, Any]] = []

    sleep_ev = sleep_event(day_iso, sleep)
    if sleep_ev is not None:
        events.append(sleep_ev)

    recovery_ev: dict[str, Any] = {"type": "recovery", "ts": ts, "source": SOURCE}
    hrv_avg = _int(((hrv or {}).get("hrvSummary") or {}).get("lastNightAvg"))
    if hrv_avg is not None:
        recovery_ev["hrv"] = hrv_avg
    rhr_value = _rhr_from_payload(rhr)
    if rhr_value is not None:
        recovery_ev["rhr"] = rhr_value
    bb_value = _body_battery_for_day(body_battery, day_iso)
    if bb_value is not None:
        recovery_ev["body_battery"] = bb_value
    readiness_score = _int((readiness or [{}])[0].get("score")) if readiness else None
    if readiness_score is not None:
        recovery_ev["readiness"] = readiness_score
    if len(recovery_ev) > 3:  # more than type+ts+source
        events.append(recovery_ev)

    stress_ev = stress_event(day_iso, stress)
    if stress_ev is not None:
        events.append(stress_ev)

    return events


def sleep_event(day_iso: str, sleep: dict[str, Any] | None) -> dict[str, Any] | None:
    """One day's ``get_sleep_data`` payload -> a sleep event (or ``None``)."""
    dto = (sleep or {}).get("dailySleepDTO") or {}
    seconds = _num(dto.get("sleepTimeSeconds"))
    if seconds is None or seconds <= 0:
        return None
    sleep_ev: dict[str, Any] = {
        "type": "sleep",
        "ts": f"{day_iso}T12:00:00",
        "hours": round(seconds / 3600.0, 2),
        "source": SOURCE,
    }
    score = _int(((dto.get("sleepScores") or {}).get("overall") or {}).get("value"))
    if score is not None:
        sleep_ev["score"] = score
        sleep_ev["quality"] = _score_to_quality(score)
    bedtime = _local_hhmm(dto.get("sleepStartTimestampLocal"))
    if bedtime is not None:
        sleep_ev["bedtime"] = bedtime
    wake = _local_hhmm(dto.get("sleepEndTimestampLocal"))
    if wake is not None:
        sleep_ev["wake_time"] = wake
    for field, key in (
        ("deep_min", "deepSleepSeconds"),
        ("rem_min", "remSleepSeconds"),
        ("light_min", "lightSleepSeconds"),
        ("awake_min", "awakeSleepSeconds"),
    ):
        stage_s = _num(dto.get(key))
        if stage_s is not None and stage_s >= 0:
            sleep_ev[field] = int(round(stage_s / 60.0))
    return sleep_ev


def stress_event(day_iso: str, stress: dict[str, Any] | None) -> dict[str, Any] | None:
    """``get_stress_data`` payload -> a stress-only recovery event (or ``None``).

    Deliberately its own event rather than a field on the HRV/RHR one: the
    import gate's per-field recovery dedup blocks an event only when it shares
    a metric with an already-logged same-day row, so a standalone
    ``stress_avg`` still lands on days whose HRV recovery row predates the
    field. Garmin encodes "no data" as a negative level — mapped to ``None``.
    """
    avg = _int((stress or {}).get("avgStressLevel"))
    if avg is None or avg < 0:
        return None
    return {
        "type": "recovery",
        "ts": f"{day_iso}T12:00:00",
        "stress_avg": avg,
        "source": SOURCE,
    }


def steps_events(
    daily_steps: list[dict[str, Any]] | None, *, before: str | None = None
) -> list[dict[str, Any]]:
    """Map ``get_daily_steps`` rows -> steps events (rows without data skipped).

    ``before`` (ISO date) excludes that day and later — the sync passes today,
    because today's count is still accumulating and importing the partial
    value would let the ``(type, date)`` dedup block the real total forever.
    Night metrics (sleep/HRV/RHR/Body Battery/readiness) are NOT reliably
    complete by the morning run either — they finalize after wake-up and
    upload; ``sync`` handles that by converging recent days, not by skipping.
    """
    events: list[dict[str, Any]] = []
    for row in daily_steps or []:
        day = row.get("calendarDate")
        count = _int(row.get("totalSteps"))
        if not isinstance(day, str) or (before is not None and day >= before):
            continue
        if count is not None and count > 0:
            events.append(
                {
                    "type": "steps",
                    "ts": f"{day}T12:00:00",
                    "count": count,
                    "source": SOURCE,
                }
            )
    return events


def workout_events(
    activities: list[dict[str, Any]] | None, *, since: str | None = None
) -> list[dict[str, Any]]:
    """Map ``get_activities_by_date`` rows -> workout events with real start ts.

    ``activityType.typeKey`` arrives snake_cased (``strength_training``,
    ``indoor_cycling``); underscores become spaces before the shared
    ``normalize_kind`` fold so the same alias table serves CSV and API.

    ``since`` (ISO date, inclusive) drops earlier activities. Workout dedup is
    exact-ts, so a *manually* logged session is never matched to its device
    twin — pin ``since`` to the date the device took over workout logging to
    keep the re-scanning daily job from re-offering pre-handover duplicates.
    """
    events: list[dict[str, Any]] = []
    for row in activities or []:
        start = row.get("startTimeLocal")
        seconds = _num(row.get("duration"))
        type_key = (row.get("activityType") or {}).get("typeKey")
        if not (isinstance(start, str) and seconds is not None and type_key):
            continue
        if since is not None and start.strip()[:10] < since:
            continue
        kind, _known = normalize_kind(str(type_key).replace("_", " "))
        event: dict[str, Any] = {
            "type": "workout",
            "ts": start.strip().replace(" ", "T"),
            "kind": kind,
            "duration_min": round(seconds / 60.0, 2),
            "source": SOURCE,
        }
        # duration_min stays the timer duration for back-compat; moving_min is
        # the honest load number when tracking wasn't stopped after the session.
        moving_s = _num(row.get("movingDuration"))
        if moving_s is not None and moving_s > 0:
            event["moving_min"] = round(moving_s / 60.0, 2)
        distance_m = _num(row.get("distance"))
        if distance_m is not None and distance_m > 0:
            event["distance_km"] = round(distance_m / 1000.0, 2)
        avg_hr = _int(row.get("averageHR"))
        if avg_hr is not None and 25 <= avg_hr <= 250:  # else drop field, not event
            event["avg_hr"] = avg_hr
        # Only the running key: bike cadence is rpm, a different unit.
        cadence = _int(row.get("averageRunningCadenceInStepsPerMinute"))
        if cadence is not None and 60 <= cadence <= 260:
            event["avg_cadence_spm"] = cadence
        kcal = _int(row.get("calories"))
        if kcal is not None and kcal > 0:
            event["kcal"] = kcal
        events.append(event)
    return events


def backfill_plan(
    existing: Sequence[Mapping[str, Any]],
    fresh: Sequence[Mapping[str, Any]],
    *,
    converge_since: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split freshly built events into ``(imports, corrections)`` — pure.

    - **imports**: nothing logged yet for the event's dedup identity (exact
      ``ts`` for workouts, day for sleep/steps, any of its metrics on the day
      for recovery) — routed through the normal :func:`import_events` gate.
    - **corrections**, appended as new same-``ts`` lines that readers treat as
      superseding (``tools.report._supersede_corrections``):

      - *enrichment* (any day): a garmin workout/sleep lacks one of the newer
        fields the fresh copy carries;
      - *convergence* (days ``>= converge_since``; off when ``None``): a
        garmin sleep/steps field or garmin recovery metric differs from the
        fresh value, or the day has no value for it yet.

      Workout/sleep/steps corrections are the logged event merged with the
      fresh one (nothing lost). A recovery correction carries only the
      changed/missing metrics: several recovery rows share the noon ``ts``
      and are superseded per metric.

    Manually logged events, and metrics a manual event already holds for the
    day, are never touched. Recovery outside the convergence window always
    goes to the import gate (its per-field dedup).

    Idempotent by construction: once a correction landed, the latest logged
    copy matches the fresh one and the same plan yields nothing.
    """
    workout_by_ts: dict[str, Mapping[str, Any]] = {}
    daily_by_day: dict[tuple[str, str], Mapping[str, Any]] = {}
    garmin_recovery_by_ts: dict[str, dict[str, Any]] = {}
    recovery_metrics_by_day: dict[str, set[str]] = {}
    for ev in existing:  # sorted oldest-first; later (corrected) copies win
        if ev["type"] == "workout":
            workout_by_ts[ev["ts"]] = ev
        elif ev["type"] in ("sleep", "steps"):
            daily_by_day[(ev["type"], ev["ts"][:10])] = ev
        elif ev["type"] == "recovery":
            metrics = _data_fields(ev)
            recovery_metrics_by_day.setdefault(ev["ts"][:10], set()).update(metrics)
            if ev.get("source") == SOURCE:
                garmin_recovery_by_ts.setdefault(ev["ts"], {}).update(metrics)

    imports: list[dict[str, Any]] = []
    corrections: list[dict[str, Any]] = []
    for ev in fresh:
        day = ev["ts"][:10]
        converge = converge_since is not None and day >= converge_since
        if ev["type"] == "recovery":
            on_day = recovery_metrics_by_day.get(day, set())
            fresh_metrics = _data_fields(ev)
            if not converge or on_day.isdisjoint(fresh_metrics):
                imports.append(dict(ev))
                continue
            logged_metrics = garmin_recovery_by_ts.get(ev["ts"], {})
            delta = {
                metric: value
                for metric, value in fresh_metrics.items()
                if (
                    logged_metrics[metric] != value
                    if metric in logged_metrics
                    else metric not in on_day
                )
            }
            if delta:
                corrections.append(
                    {"type": "recovery", "ts": ev["ts"], "source": SOURCE, **delta}
                )
            continue
        if ev["type"] == "workout":
            logged = workout_by_ts.get(ev["ts"])
            enrich_fields = WORKOUT_ENRICH_FIELDS
            converge = False  # device activities upload complete
        elif ev["type"] in ("sleep", "steps"):
            logged = daily_by_day.get((ev["type"], day))
            enrich_fields = SLEEP_ENRICH_FIELDS if ev["type"] == "sleep" else ()
        else:
            imports.append(dict(ev))
            continue
        if logged is None:
            imports.append(dict(ev))
        elif (
            logged.get("source") == SOURCE
            and logged["ts"] == ev["ts"]
            and (
                any(f in ev and f not in logged for f in enrich_fields)
                or (
                    converge
                    and any(logged.get(f) != v for f, v in _data_fields(ev).items())
                )
            )
        ):
            corrections.append({**logged, **ev})
        # else: manual entry, already enriched, or unchanged — leave it alone
    return imports, corrections


def apply_plan(
    imports: Sequence[Mapping[str, Any]],
    corrections: Sequence[Mapping[str, Any]],
    *,
    path: Path | None = None,
) -> tuple[int, int]:
    """Append a :func:`backfill_plan` result; return ``(imported, skipped)``.

    Imports go through the shared :func:`import_events` dedup gate;
    corrections are appended verbatim (the gate would skip them by design).
    """
    imported, skipped = import_events(
        [validate_event(dict(ev)) for ev in imports], path=path
    )
    for ev in corrections:
        append_event(validate_event(dict(ev)), path=path)
    return imported, skipped


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _cmd_login(args: argparse.Namespace) -> int:
    Garmin = _import_garminconnect()
    if not sys.stdin.isatty():
        print(
            "error: `login` is interactive (email/password/MFA prompts) and "
            "needs a real terminal.\nOpen Terminal.app and run the same "
            "command there — it's one-time; afterwards `sync` is headless.",
            file=sys.stderr,
        )
        return 2
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    client = Garmin(
        email=email,
        password=password,
        prompt_mfa=lambda: input("MFA code: ").strip(),
    )
    tokenstore = _tokenstore(args)
    client.login(str(tokenstore))
    print(f"login ok — tokens cached in {tokenstore}")
    print("`sync` now runs headless until Garmin revokes the refresh token.")
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    client = _restore_client(args)
    if client is None:
        return 2
    today = date.today()
    days = [(today - timedelta(days=i)).isoformat() for i in range(args.days)]
    start, end = days[-1], days[0]

    built: list[dict[str, Any]] = []
    body_battery = _fetch(lambda: client.get_body_battery(start, end), "body battery")
    for day_iso in days:
        built.extend(
            day_events(
                day_iso,
                sleep=_fetch(lambda d=day_iso: client.get_sleep_data(d), "sleep"),
                hrv=_fetch(lambda d=day_iso: client.get_hrv_data(d), "hrv"),
                rhr=_fetch(lambda d=day_iso: client.get_rhr_day(d), "rhr"),
                body_battery=body_battery,
                readiness=_fetch(
                    lambda d=day_iso: client.get_training_readiness(d), "readiness"
                ),
                # Today's all-day stress is still accumulating; importing the
                # partial average would block the complete one forever (same
                # rule as steps).
                stress=(
                    _fetch(lambda d=day_iso: client.get_stress_data(d), "stress")
                    if day_iso != today.isoformat()
                    else None
                ),
            )
        )
    built.extend(
        steps_events(
            _fetch(lambda: client.get_daily_steps(start, end), "steps"),
            before=today.isoformat(),
        )
    )
    if not args.no_activities:
        built.extend(
            workout_events(
                _fetch(lambda: client.get_activities_by_date(start, end), "activities"),
                since=args.activities_since,
            )
        )

    valid = []
    for ev in built:
        try:
            valid.append(validate_event(ev))
        except SchemaError as exc:
            print(f"warning: dropping invalid event {ev!r}: {exc}", file=sys.stderr)

    log = Path(args.log) if args.log else None
    imports, corrections = backfill_plan(
        read_events(path=log), valid, converge_since=start
    )

    if args.dry_run:
        _print_plan(imports, corrections)
        return 0

    imported, skipped = apply_plan(imports, corrections, path=log)
    unchanged = len(valid) - len(imports) - len(corrections) + skipped
    print(
        f"synced {start}..{end}: imported {imported}, "
        f"corrected {len(corrections)}, unchanged {unchanged}"
    )
    print(f"log: {resolve_log_path(log)}")
    return 0


def _cmd_backfill(args: argparse.Namespace) -> int:
    client = _restore_client(args)
    if client is None:
        return 2
    try:
        since = date.fromisoformat(args.since)
    except ValueError:
        print(f"error: --since must be YYYY-MM-DD, got {args.since!r}", file=sys.stderr)
        return 2
    today = date.today()
    if since > today:
        print("error: --since is in the future", file=sys.stderr)
        return 2
    activities_since = args.activities_since or args.since

    days = [
        (since + timedelta(days=i)).isoformat()
        for i in range((today - since).days + 1)
    ]
    fresh: list[dict[str, Any]] = []
    for day_iso in days:
        sleep_ev = sleep_event(
            day_iso, _fetch(lambda d=day_iso: client.get_sleep_data(d), "sleep")
        )
        if sleep_ev is not None:
            fresh.append(sleep_ev)
        if day_iso != today.isoformat():  # today's stress still accumulating
            stress_ev = stress_event(
                day_iso, _fetch(lambda d=day_iso: client.get_stress_data(d), "stress")
            )
            if stress_ev is not None:
                fresh.append(stress_ev)
    fresh.extend(
        workout_events(
            _fetch(
                lambda: client.get_activities_by_date(
                    activities_since, today.isoformat()
                ),
                "activities",
            ),
            since=activities_since,
        )
    )

    valid = []
    for ev in fresh:
        try:
            valid.append(validate_event(ev))
        except SchemaError as exc:
            print(f"warning: dropping invalid event {ev!r}: {exc}", file=sys.stderr)

    log = Path(args.log) if args.log else None
    imports, corrections = backfill_plan(read_events(path=log), valid)

    if args.dry_run:
        _print_plan(imports, corrections)
        return 0

    imported, skipped = apply_plan(imports, corrections, path=log)
    print(
        f"backfilled {args.since}..{today.isoformat()}: imported {imported}, "
        f"skipped {skipped}, corrected {len(corrections)}"
    )
    print(f"log: {resolve_log_path(log)}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    client = _restore_client(args)
    if client is None:
        return 2
    print(f"logged in — tokens at {_tokenstore(args)}")
    return 0


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _import_garminconnect() -> Any:
    """Import the optional dependency with an actionable error message.

    Lazy on purpose: the mapping layer above must stay importable (and
    testable) without the third-party package installed.
    """
    try:
        from garminconnect import Garmin
    except ImportError:
        print(
            "error: the `garminconnect` package is required for API sync.\n"
            "Run via:  uv run --with garminconnect python3 tools/garmin_sync.py ...\n"
            "or install it:  pip install garminconnect",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    return Garmin


def _tokenstore(args: argparse.Namespace) -> Path:
    if args.tokenstore:
        return Path(args.tokenstore).expanduser()
    return data_home() / TOKENSTORE_DIRNAME


def _restore_client(args: argparse.Namespace) -> Any | None:
    """Restore a logged-in client from cached tokens, or explain how to log in."""
    Garmin = _import_garminconnect()
    tokenstore = _tokenstore(args)
    if not tokenstore.exists():
        print(
            f"error: no cached tokens at {tokenstore} — run `login` first:\n"
            "  uv run --with garminconnect python3 tools/garmin_sync.py login",
            file=sys.stderr,
        )
        return None
    client = Garmin()
    try:
        client.login(str(tokenstore))
    except Exception as exc:  # noqa: BLE001 — third-party raises various types
        print(
            f"error: token login failed ({exc}) — re-run `login`.",
            file=sys.stderr,
        )
        return None
    return client


def _print_plan(
    imports: Sequence[Mapping[str, Any]], corrections: Sequence[Mapping[str, Any]]
) -> None:
    for ev in imports:
        print(json.dumps({"plan": "import", **ev}, ensure_ascii=False))
    for ev in corrections:
        print(json.dumps({"plan": "correct", **ev}, ensure_ascii=False))
    print(
        f"dry run: {len(imports)} imports, {len(corrections)} corrections, "
        f"nothing appended",
        file=sys.stderr,
    )


def _fetch(call: Any, label: str) -> Any:
    """Run one API call; on any failure warn and return None (sync continues)."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 — unattended daily job must survive
        print(f"warning: {label} fetch failed: {exc}", file=sys.stderr)
        return None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _int(value: Any) -> int | None:
    num = _num(value)
    return int(round(num)) if num is not None else None


def _data_fields(event: Mapping[str, Any]) -> dict[str, Any]:
    """An event's payload fields — what a correction compares and carries."""
    return {k: v for k, v in event.items() if k not in _NON_DATA_KEYS}


def _local_hhmm(ms_epoch: Any) -> str | None:
    """Garmin's ``*TimestampLocal`` fields are wall-clock time encoded as a UTC
    epoch (ms) — render in UTC to recover the wall time."""
    num = _num(ms_epoch)
    if num is None:
        return None
    return datetime.fromtimestamp(num / 1000.0, tz=UTC).strftime("%H:%M")


def _rhr_from_payload(rhr: dict[str, Any] | None) -> int | None:
    metrics = ((rhr or {}).get("allMetrics") or {}).get("metricsMap") or {}
    series = metrics.get("WELLNESS_RESTING_HEART_RATE") or []
    if series and isinstance(series[0], dict):
        return _int(series[0].get("value"))
    return None


def _body_battery_for_day(
    body_battery: list[dict[str, Any]] | None, day_iso: str
) -> int | None:
    """Max Body Battery level reached on ``day_iso`` (the wake-up peak)."""
    for row in body_battery or []:
        if row.get("date") != day_iso and row.get("calendarDate") != day_iso:
            continue
        levels = [
            _int(pair[1])
            for pair in row.get("bodyBatteryValuesArray") or []
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        ]
        levels = [lv for lv in levels if lv is not None]
        if levels:
            return max(levels)
        return _int(row.get("charged"))
    return None


if __name__ == "__main__":
    raise SystemExit(main())
