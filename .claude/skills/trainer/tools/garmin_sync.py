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

``sync`` pulls the last N days of sleep (hours/score/bedtime/wake), steps, HRV,
resting HR, Body Battery, Training Readiness, and activities, maps them onto
the same event shapes as the CSV importer, and appends through
:func:`tools.log.import_events` — the shared idempotent dedup gate — so daily
re-runs and overlap with manual logging are safe by construction.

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

from typing import Any  # noqa: E402

from tools.garmin import _score_to_quality  # noqa: E402
from tools.log import import_events, resolve_log_path  # noqa: E402
from tools.paths import data_home  # noqa: E402
from tools.schema import SchemaError, normalize_kind, validate_event  # noqa: E402

TOKENSTORE_DIRNAME = ".garmin-tokens"

SOURCE = "garmin"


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
) -> list[dict[str, Any]]:
    """Build the sleep + recovery events for one day from raw API payloads.

    Every extraction is defensive: a missing/renamed key drops that field, it
    never raises. Numbers are round-tripped through int() guards because the
    API mixes ints and floats freely.
    """
    ts = f"{day_iso}T12:00:00"
    events: list[dict[str, Any]] = []

    dto = (sleep or {}).get("dailySleepDTO") or {}
    seconds = _num(dto.get("sleepTimeSeconds"))
    if seconds is not None and seconds > 0:
        sleep_ev: dict[str, Any] = {
            "type": "sleep",
            "ts": ts,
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

    return events


def steps_events(
    daily_steps: list[dict[str, Any]] | None, *, before: str | None = None
) -> list[dict[str, Any]]:
    """Map ``get_daily_steps`` rows -> steps events (rows without data skipped).

    ``before`` (ISO date) excludes that day and later — the sync passes today,
    because today's count is still accumulating and importing the partial
    value would let the ``(type, date)`` dedup block the real total forever.
    Steps is the only synced metric that grows all day; sleep/HRV/RHR/Body
    Battery/readiness are complete by the morning run.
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
        events.append(
            {
                "type": "workout",
                "ts": start.strip().replace(" ", "T"),
                "kind": kind,
                "duration_min": round(seconds / 60.0, 2),
                "source": SOURCE,
            }
        )
    return events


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

    if args.dry_run:
        for ev in valid:
            print(json.dumps(ev, ensure_ascii=False))
        print(f"dry run: {len(valid)} events built, nothing appended", file=sys.stderr)
        return 0

    log = Path(args.log) if args.log else None
    imported, skipped = import_events(valid, path=log)
    print(f"synced {start}..{end}: imported {imported}, skipped {skipped}")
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
