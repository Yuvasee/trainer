"""Append-only event log for the trainer agent.

The durable history lives in ``log.jsonl`` under the data home (``~/.trainer``
by default; see :mod:`tools.paths`) as a stream of JSON objects, one per line.
This module is the *only* sanctioned way to write to that file:
every event is validated against :mod:`tools.schema` before a single line is
appended, and existing lines are never rewritten or truncated. Read helpers
return typed events and tolerate the occasional corrupt line so a single bad
write can never make the whole history unreadable.

The read side (:func:`read_events` / :func:`iter_events`) is the foundation the
later metrics and reporting tools build on, so it is parameterised by log path
and supports type + date-range filtering.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Literal, cast

from tools.garmin import GarminParseError, parse_garmin_export
from tools.paths import ensure_home, log_path
from tools.schema import (
    CANONICAL_KINDS,
    EVENT_TYPES,
    Event,
    EventType,
    SchemaError,
    new_event,
    normalize_kind,
    validate_event,
)

ENV_VAR = "TRAINER_LOG_PATH"

DateLike = str | date | datetime
OnError = Literal["skip", "warn", "raise"]


class LogReadError(Exception):
    """Raised when reading the log encounters an unrecoverable bad line."""


# ---------------------------------------------------------------------------
# Public API — write
# ---------------------------------------------------------------------------


def append_event(event: Event, path: Path | None = None) -> Event:
    """Validate ``event`` and append it as one JSON line. Append-only.

    Validation happens *before* the file is opened, so a malformed event raises
    :class:`~tools.schema.SchemaError` and writes nothing. The file is opened in
    ``"a"`` mode, which can only extend it — there is no code path here that
    seeks, truncates or rewrites existing lines.
    """
    validated = validate_event(event)
    target = resolve_log_path(path)
    if path is None and os.environ.get(ENV_VAR) is None:
        ensure_home()
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(validated, ensure_ascii=False)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return validated


def log_event(
    etype: EventType,
    *,
    ts: str | None = None,
    path: Path | None = None,
    **fields: Any,
) -> Event:
    """Build a new event from ``fields`` and append it (defaults ``ts`` to now)."""
    event = new_event(etype, ts=ts, **fields)
    return append_event(event, path=path)


def import_events(
    parsed: Iterable[Event], path: Path | None = None
) -> tuple[int, int]:
    """Append externally-sourced events with idempotent dedup; return counts.

    The shared import gate used by both the CSV import CLI and the API sync
    tool. Dedup rules, per event type:

    - **workout** — exact ``(type, ts)``: multiple workouts per day are normal
      (e.g. a two-leg bike commute), so day-granular dedup would drop real
      sessions; device start times are stable, so re-imports skip. NB: a
      manually logged session has a different ts and is NOT deduped against
      its device twin.
    - **recovery** — field-aware: recovery events are a grab-bag of optional
      metrics (soreness, readiness, hrv, rhr, body_battery, ...), so a
      same-day row only blocks an import when they carry the SAME metric — a
      manual soreness note must not shadow an incoming hrv/readiness row, but
      re-imports (full overlap) skip.
    - everything else — ``(type, YYYY-MM-DD)``, source-agnostic.

    Returns ``(imported, skipped)``.
    """
    existing_events = read_events(path=path)
    existing = _existing_type_date_keys(existing_events)
    recovery_fields = _existing_recovery_fields_by_day(existing_events)
    workout_ts = {ev["ts"] for ev in existing_events if ev["type"] == "workout"}
    imported = skipped = 0
    for ev in parsed:
        day = ev["ts"][:10]
        etype = ev["type"]
        if etype == "workout":
            if ev["ts"] in workout_ts:
                skipped += 1
                continue
        elif etype == "recovery":
            if _recovery_data_fields(ev) & recovery_fields.get(day, set()):
                skipped += 1
                continue
        elif (etype, day) in existing:
            skipped += 1
            continue
        append_event(ev, path=path)  # re-validated on the append path
        existing.add((etype, day))
        if etype == "workout":
            workout_ts.add(ev["ts"])
        if etype == "recovery":
            recovery_fields.setdefault(day, set()).update(_recovery_data_fields(ev))
        imported += 1
    return imported, skipped


# ---------------------------------------------------------------------------
# Public API — read
# ---------------------------------------------------------------------------


def read_events(
    path: Path | None = None,
    *,
    types: str | Iterable[str] | None = None,
    start: DateLike | None = None,
    end: DateLike | None = None,
    on_error: OnError = "skip",
) -> list[Event]:
    """Eager wrapper over :func:`iter_events` returning a list."""
    return list(
        iter_events(path, types=types, start=start, end=end, on_error=on_error)
    )


def iter_events(
    path: Path | None = None,
    *,
    types: str | Iterable[str] | None = None,
    start: DateLike | None = None,
    end: DateLike | None = None,
    on_error: OnError = "skip",
) -> Iterator[Event]:
    """Yield validated events from the log, oldest first, applying filters.

    ``types`` restricts to one or more event types. ``start`` (inclusive) and
    ``end`` (inclusive) bound the ``ts`` field; bare dates expand to the start
    and end of that day respectively. Blank lines are ignored; corrupt or
    schema-invalid lines are handled per ``on_error``.

    Events are returned sorted by ``ts`` ascending (a stable sort, so entries
    sharing a timestamp keep their file order). The log is append-only and
    usually written in chronological order, but a back-logged entry (e.g. a
    meal recorded the next morning) can land out of order on disk; sorting here
    makes "oldest first" hold regardless. Because ordering needs the full set,
    all matching lines are read before the first event is yielded.
    """
    target = resolve_log_path(path)
    if not target.exists():
        return
    type_filter = _normalize_types(types)
    lo = _to_datetime(start, end_of_day=False) if start is not None else None
    hi = _to_datetime(end, end_of_day=True) if end is not None else None
    matched: list[Event] = []
    with target.open(encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            event = _parse_line(line, lineno, target, on_error)
            if event is None:
                continue
            if type_filter is not None and event["type"] not in type_filter:
                continue
            ts = datetime.fromisoformat(event["ts"])
            if lo is not None and ts < lo:
                continue
            if hi is not None and ts > hi:
                continue
            matched.append(event)
    matched.sort(key=lambda ev: datetime.fromisoformat(ev["ts"]))
    yield from matched


def resolve_log_path(path: Path | None = None) -> Path:
    """Resolve the log path: explicit arg, then ``$TRAINER_LOG_PATH``, then home.

    The default lives under the data home (``~/.trainer/log.jsonl``); the
    ``$TRAINER_LOG_PATH`` override is kept as a higher-priority, log-specific
    back-compat hook.
    """
    if path is not None:
        return Path(path)
    env = os.environ.get(ENV_VAR)
    if env:
        return Path(env)
    return log_path()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``add`` appends, ``list`` queries, ``import`` ingests exports."""
    parser = argparse.ArgumentParser(
        prog="log", description="Append-only trainer event log."
    )
    parser.add_argument(
        "--path",
        "--log",
        dest="path",
        default=None,
        help="log file (default: ~/.trainer/log.jsonl or $TRAINER_LOG_PATH)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="validate and append one event")
    p_add.add_argument("type", choices=EVENT_TYPES)
    p_add.add_argument("--ts", default=None, help="ISO-8601 timestamp (default: now)")
    p_add.add_argument(
        "--set",
        action="append",
        metavar="KEY=VALUE",
        help="event field; value parsed as JSON, else kept as string",
    )
    p_add.set_defaults(func=_cmd_add)

    p_list = sub.add_parser("list", help="query events")
    p_list.add_argument("--type", action="append", choices=EVENT_TYPES)
    p_list.add_argument("--since", default=None, help="inclusive start date/datetime")
    p_list.add_argument("--until", default=None, help="inclusive end date/datetime")
    p_list.set_defaults(func=_cmd_list)

    p_import = sub.add_parser(
        "import", help="import an external export into the log"
    )
    p_import.add_argument("provider", choices=["garmin"], help="export source")
    p_import.add_argument("file", help="path to the exported CSV")
    p_import.set_defaults(func=_cmd_import)

    args = parser.parse_args(argv)
    try:
        return cast(int, args.func(args))
    except SchemaError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _cmd_add(args: argparse.Namespace) -> int:
    fields: dict[str, Any] = {}
    for item in args.set or []:
        key, sep, raw = item.partition("=")
        if not sep:
            print(f"error: --set expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return 2
        fields[key] = _coerce(raw)

    # Normalize workout kind to canonical vocabulary before validation/append.
    if args.type == "workout" and isinstance(fields.get("kind"), str):
        normalized, known = normalize_kind(fields["kind"])
        if not known:
            print(
                f"warning: unknown workout kind {fields['kind']!r}; "
                f"logging as-is (canonical kinds: "
                f"{', '.join(sorted(CANONICAL_KINDS))})",
                file=sys.stderr,
            )
        fields["kind"] = normalized

    event = log_event(
        cast(EventType, args.type), ts=args.ts, path=_path_arg(args), **fields
    )
    print(json.dumps(event, ensure_ascii=False))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    events = read_events(
        path=_path_arg(args),
        types=args.type or None,
        start=args.since,
        end=args.until,
    )
    for event in events:
        print(json.dumps(event, ensure_ascii=False))
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    if args.provider != "garmin":  # argparse choices already guard this
        print(f"error: unknown import provider {args.provider!r}", file=sys.stderr)
        return 2
    try:
        parsed = parse_garmin_export(Path(args.file))
    except GarminParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    log = _path_arg(args)
    imported, skipped = import_events(parsed, path=log)
    archived = _archive_import_source(Path(args.file), log)
    print(f"imported {imported}, skipped {skipped}")
    if archived is not None:
        print(f"archived source -> {archived}")
    return 0


def _existing_type_date_keys(events: Iterable[Event]) -> set[tuple[str, str]]:
    """Set of ``(type, YYYY-MM-DD)`` already present, for idempotent import dedup."""
    return {(ev["type"], ev["ts"][:10]) for ev in events}


# Envelope/free-text keys that never participate in recovery field-overlap dedup.
_RECOVERY_NON_DATA_KEYS = frozenset({"ts", "type", "source", "notes"})


def _recovery_data_fields(event: Event) -> set[str]:
    """The metric fields a recovery event actually carries (dedup key)."""
    return set(event) - _RECOVERY_NON_DATA_KEYS


def _existing_recovery_fields_by_day(
    events: Iterable[Event],
) -> dict[str, set[str]]:
    """Map ``YYYY-MM-DD`` -> union of recovery metric fields already on record."""
    by_day: dict[str, set[str]] = {}
    for ev in events:
        if ev["type"] == "recovery":
            by_day.setdefault(ev["ts"][:10], set()).update(_recovery_data_fields(ev))
    return by_day


def _archive_import_source(src: Path, log: Path | None) -> Path | None:
    """Copy an imported export into ``<log dir>/garmin/`` for provenance.

    The archive lives next to the log it fed, so path overrides (tests, custom
    homes) archive alongside their own log rather than in the real data home.
    Identical already-archived content is skipped; a name collision with
    different content gets a numeric suffix. Archiving is best-effort — a copy
    failure warns on stderr but never fails the import itself.
    """
    dest_dir = resolve_log_path(log).parent / "garmin"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        content = src.read_bytes()
        dest = dest_dir / src.name
        counter = 2
        while dest.exists():
            if dest.read_bytes() == content:
                return dest  # already archived, byte-identical
            dest = dest_dir / f"{src.stem}-{counter}{src.suffix}"
            counter += 1
        dest.write_bytes(content)
        return dest
    except OSError as exc:
        print(f"warning: could not archive {src}: {exc}", file=sys.stderr)
        return None


def _path_arg(args: argparse.Namespace) -> Path | None:
    return Path(args.path) if args.path else None


def _coerce(raw: str) -> Any:
    """Parse a CLI value as JSON (numbers, bools), falling back to the raw string."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _normalize_types(types: str | Iterable[str] | None) -> frozenset[str] | None:
    if types is None:
        return None
    names = [types] if isinstance(types, str) else list(types)
    result = frozenset(names)
    unknown = result - set(EVENT_TYPES)
    if unknown:
        raise SchemaError(f"unknown event type(s): {sorted(unknown)}")
    return result


def _to_datetime(value: DateLike, *, end_of_day: bool) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return _day_bound(value, end_of_day=end_of_day)
    text = value.strip()
    day = _try_date(text)
    if day is not None:
        return _day_bound(day, end_of_day=end_of_day)
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise SchemaError(f"invalid date/datetime: {text!r}") from exc


def _try_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _day_bound(day: date, *, end_of_day: bool) -> datetime:
    bound = time.max if end_of_day else time.min
    return datetime.combine(day, bound)


def _parse_line(
    line: str, lineno: int, path: Path, on_error: OnError
) -> Event | None:
    try:
        obj = json.loads(line)
        return validate_event(obj)
    except (json.JSONDecodeError, SchemaError) as exc:
        if on_error == "raise":
            raise LogReadError(f"{path}:{lineno}: {exc}") from exc
        if on_error == "warn":
            print(f"warning: skipping {path}:{lineno}: {exc}", file=sys.stderr)
        return None


if __name__ == "__main__":
    raise SystemExit(main())
