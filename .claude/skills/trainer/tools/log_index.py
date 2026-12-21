"""SQLite index over the append-only event log, for ad-hoc SQL reads.

``log.jsonl`` stays the source of truth. The index is derived from it: every
``cli.py db`` command first brings it up to date, and the file can be deleted at
any time — the next command rebuilds it. Writers never touch the index, so the
append path and its invariants are unchanged.

Sync is incremental because the log only grows at the end: the index stores how
many bytes it has read and a SHA-256 of that prefix. If the prefix still
matches, only the new complete lines are parsed; if it does not (a line was
edited by hand, the file was replaced), the whole index is rebuilt. A last line
without a newline is a write in progress and waits for the next sync.

Lines are parsed like :func:`tools.log.iter_events` — JSON plus schema
validation — and bad lines go to ``bad_lines`` instead of ``events``. The
per-type views apply the correction rules of
:func:`tools.report._supersede_corrections`: for workout/sleep/steps the last
copy sharing a ``ts`` wins; for recovery the last value of each metric at a
``ts`` wins.

    cli.py db [--log FILE] [--index FILE] [--json] query "SELECT ..."
    cli.py db [--log FILE] [--index FILE] sync | reindex | info | schema
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.log import _RECOVERY_NON_DATA_KEYS, resolve_log_path
from tools.report import _CORRECTABLE_TYPES
from tools.schema import (
    EVENT_TYPES,
    EventType,
    SchemaError,
    event_field_names,
    validate_event,
)

RECOVERY_METRICS = tuple(
    name
    for name in event_field_names("recovery")
    if name not in _RECOVERY_NON_DATA_KEYS
)

OBJECT_DESCRIPTIONS = {
    "events": "every valid log line as raw JSON (body); line = append order",
    "bad_lines": "log lines that failed JSON or schema validation",
    "meta": "sync state: indexed bytes, prefix hash, schema hash",
    "recovery_metric": "one row per (ts, metric), last value wins",
    "recovery": "recovery metrics pivoted to one row per ts",
}


@dataclass(frozen=True)
class IndexSyncResult:
    index_file: Path
    rebuilt: bool
    added_events: int
    added_bad_lines: int
    pending_tail_bytes: int


@dataclass(frozen=True)
class IndexInfo:
    index_file: Path
    log_file: Path
    index_bytes: int
    events_by_type: dict[str, int]
    first_ts: str | None
    last_ts: str | None
    bad_lines: int
    pending_tail_bytes: int
    synced_at: str


def sync_log_index(
    log_file: Path | None = None,
    index_file: Path | None = None,
    *,
    rebuild: bool = False,
) -> IndexSyncResult:
    """Bring the index up to date with the log; rebuild it when it can't resume."""
    source = resolve_log_path(log_file)
    target = index_file if index_file is not None else default_log_index_path(source)
    log_bytes = source.read_bytes() if source.exists() else b""
    resume = None if rebuild else _find_resume_point(target, source, log_bytes)
    rebuilt = resume is None
    if resume is None:
        _remove_index_files(target)
        resume = _ResumePoint(byte_offset=0, next_line=1)

    newline_at = log_bytes.rfind(b"\n", resume.byte_offset)
    complete_end = newline_at + 1 if newline_at >= 0 else resume.byte_offset
    rows, bad_rows, next_line = _map_log_chunk_to_rows(
        log_bytes[resume.byte_offset : complete_end], resume.next_line
    )

    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, isolation_level=None)
    try:
        conn.execute("BEGIN")
        if rebuilt:
            for statement in _build_schema_sql():
                conn.execute(statement)
        conn.executemany(
            "INSERT INTO events (line, ts, day, type, source, body)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.executemany(
            "INSERT INTO bad_lines (line, error, raw) VALUES (?, ?, ?)", bad_rows
        )
        _write_meta(
            conn,
            {
                "schema_version": _schema_version(),
                "log_path": str(source.resolve()),
                "indexed_bytes": str(complete_end),
                "indexed_sha256": hashlib.sha256(log_bytes[:complete_end]).hexdigest(),
                "next_line": str(next_line),
                "synced_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return IndexSyncResult(
        index_file=target,
        rebuilt=rebuilt,
        added_events=len(rows),
        added_bad_lines=len(bad_rows),
        pending_tail_bytes=len(log_bytes) - complete_end,
    )


def query_log_index(
    sql: str,
    log_file: Path | None = None,
    index_file: Path | None = None,
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Sync, then run one statement on a read-only connection."""
    result = sync_log_index(log_file, index_file)
    conn = _connect_read_only(result.index_file)
    try:
        cursor = conn.execute(sql)
        columns = [column[0] for column in cursor.description or ()]
        return columns, cursor.fetchall()
    finally:
        conn.close()


def describe_log_index(
    log_file: Path | None = None, index_file: Path | None = None
) -> IndexInfo:
    result = sync_log_index(log_file, index_file)
    conn = _connect_read_only(result.index_file)
    try:
        events_by_type = dict(
            conn.execute(
                "SELECT type, COUNT(*) FROM events GROUP BY type ORDER BY COUNT(*) DESC"
            ).fetchall()
        )
        first_ts, last_ts = conn.execute(
            "SELECT MIN(ts), MAX(ts) FROM events"
        ).fetchone()
        bad_lines = conn.execute("SELECT COUNT(*) FROM bad_lines").fetchone()[0]
        meta = _read_meta(conn)
    finally:
        conn.close()
    return IndexInfo(
        index_file=result.index_file,
        log_file=Path(meta["log_path"]),
        index_bytes=result.index_file.stat().st_size,
        events_by_type=events_by_type,
        first_ts=first_ts,
        last_ts=last_ts,
        bad_lines=bad_lines,
        pending_tail_bytes=result.pending_tail_bytes,
        synced_at=meta["synced_at"],
    )


def describe_index_objects(
    log_file: Path | None = None, index_file: Path | None = None
) -> list[tuple[str, str, list[str]]]:
    """Every table and view as ``(kind, name, columns)``, tables first."""
    result = sync_log_index(log_file, index_file)
    conn = _connect_read_only(result.index_file)
    try:
        objects = conn.execute(
            "SELECT type, name FROM sqlite_master"
            " WHERE type IN ('table', 'view') ORDER BY type, name"
        ).fetchall()
        return [
            (
                kind,
                name,
                [row[1] for row in conn.execute(f"PRAGMA table_info({name})")],
            )
            for kind, name in objects
        ]
    finally:
        conn.close()


def default_log_index_path(log_file: Path) -> Path:
    """``log.jsonl`` -> ``log_index.db`` beside it, so each log gets its own index."""
    return log_file.with_name(f"{log_file.stem}_index.db")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cli.py db", description="SQL over the trainer event log"
    )
    parser.add_argument("--log", default=None, help="default ~/.trainer/log.jsonl")
    parser.add_argument(
        "--index", default=None, help="default log_index.db beside the log"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_query = sub.add_parser("query", help="run one read-only SQL statement")
    p_query.add_argument("sql")
    sub.add_parser("sync", help="index new log lines")
    sub.add_parser("reindex", help="rebuild the index from scratch")
    sub.add_parser("info", help="counts, period, sync state")
    sub.add_parser("schema", help="tables and views with their columns")
    args = parser.parse_args(argv)

    log_file = Path(args.log).expanduser() if args.log else None
    index_file = Path(args.index).expanduser() if args.index else None
    try:
        if args.cmd == "query":
            columns, rows = query_log_index(args.sql, log_file, index_file)
            print(_map_rows_to_output(columns, rows, as_json=args.json))
        elif args.cmd in ("sync", "reindex"):
            result = sync_log_index(log_file, index_file, rebuild=args.cmd == "reindex")
            print(_map_sync_result_to_text(result))
        elif args.cmd == "info":
            print(_map_index_info_to_text(describe_log_index(log_file, index_file)))
        else:
            print(
                _map_index_objects_to_text(describe_index_objects(log_file, index_file))
            )
    except sqlite3.Error as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


@dataclass(frozen=True)
class _ResumePoint:
    byte_offset: int
    next_line: int


def _find_resume_point(
    target: Path, source: Path, log_bytes: bytes
) -> _ResumePoint | None:
    """Where incremental sync can continue, or ``None`` when a rebuild is needed."""
    if not target.exists():
        return None
    try:
        conn = _connect_read_only(target)
        try:
            meta = _read_meta(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    try:
        indexed_bytes = int(meta["indexed_bytes"])
        next_line = int(meta["next_line"])
    except (KeyError, ValueError):
        return None
    if (
        meta.get("schema_version") != _schema_version()
        or meta.get("log_path") != str(source.resolve())
        or len(log_bytes) < indexed_bytes
        or hashlib.sha256(log_bytes[:indexed_bytes]).hexdigest()
        != meta.get("indexed_sha256")
    ):
        return None
    return _ResumePoint(byte_offset=indexed_bytes, next_line=next_line)


def _map_log_chunk_to_rows(
    chunk: bytes, first_line: int
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], int]:
    """Complete log lines -> event rows, bad-line rows, and the next line number."""
    rows: list[tuple[Any, ...]] = []
    bad_rows: list[tuple[Any, ...]] = []
    line_number = first_line
    for raw in chunk.split(b"\n")[:-1]:
        text = raw.decode("utf-8", errors="replace").strip()
        if text:
            try:
                event = validate_event(json.loads(text))
            except (json.JSONDecodeError, SchemaError) as exc:
                bad_rows.append((line_number, str(exc), text))
            else:
                rows.append(
                    (
                        line_number,
                        event["ts"],
                        event["ts"][:10],
                        event["type"],
                        event.get("source"),
                        json.dumps(event, ensure_ascii=False),
                    )
                )
        line_number += 1
    return rows, bad_rows, line_number


def _schema_version() -> str:
    """Hash of the DDL, so a new event type or field rebuilds old indexes."""
    return hashlib.sha256("\n".join(_build_schema_sql()).encode()).hexdigest()[:16]


def _build_schema_sql() -> list[str]:
    return [
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE events (line INTEGER PRIMARY KEY, ts TEXT NOT NULL,"
        " day TEXT NOT NULL, type TEXT NOT NULL, source TEXT, body TEXT NOT NULL)",
        "CREATE INDEX events_type_ts ON events (type, ts)",
        "CREATE INDEX events_day ON events (day)",
        "CREATE TABLE bad_lines (line INTEGER PRIMARY KEY,"
        " error TEXT NOT NULL, raw TEXT NOT NULL)",
        *(
            _build_event_type_view_sql(etype)
            for etype in EVENT_TYPES
            if etype != "recovery"
        ),
        _build_recovery_metric_view_sql(),
        _build_recovery_view_sql(),
    ]


def _build_event_type_view_sql(etype: EventType) -> str:
    """One view per event type, its fields as columns; corrections collapsed."""
    field_columns = ", ".join(
        f"json_extract(body, '$.{name}') AS {name}" for name in event_field_names(etype)
    )
    if etype in _CORRECTABLE_TYPES:
        rows = (
            "(SELECT *, ROW_NUMBER() OVER (PARTITION BY ts ORDER BY line DESC)"
            f" AS copy_rank FROM events WHERE type = '{etype}') WHERE copy_rank = 1"
        )
    else:
        rows = f"events WHERE type = '{etype}'"
    return f"CREATE VIEW {etype} AS SELECT line, ts, day, {field_columns} FROM {rows}"


def _build_recovery_metric_view_sql() -> str:
    metrics = ", ".join(f"'{name}'" for name in RECOVERY_METRICS)
    return (
        "CREATE VIEW recovery_metric AS"
        " SELECT line, ts, day, metric, value, source FROM ("
        " SELECT e.line, e.ts, e.day, e.source, j.key AS metric, j.value AS value,"
        " ROW_NUMBER() OVER (PARTITION BY e.ts, j.key ORDER BY e.line DESC)"
        " AS copy_rank"
        " FROM events AS e, json_each(e.body) AS j"
        f" WHERE e.type = 'recovery' AND j.key IN ({metrics})"
        ") WHERE copy_rank = 1"
    )


def _build_recovery_view_sql() -> str:
    metric_columns = ", ".join(
        f"MAX(CASE WHEN metric = '{name}' THEN value END) AS {name}"
        for name in RECOVERY_METRICS
    )
    return (
        f"CREATE VIEW recovery AS SELECT ts, day, {metric_columns}"
        " FROM recovery_metric GROUP BY ts, day"
    )


def _write_meta(conn: sqlite3.Connection, values: dict[str, str]) -> None:
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        values.items(),
    )


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT key, value FROM meta").fetchall())


def _connect_read_only(index_file: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{index_file.resolve().as_uri()}?mode=ro", uri=True)


def _remove_index_files(target: Path) -> None:
    for path in (target, target.with_name(target.name + "-journal")):
        path.unlink(missing_ok=True)


def _map_rows_to_output(
    columns: list[str], rows: list[tuple[Any, ...]], *, as_json: bool
) -> str:
    if as_json:
        return json.dumps(
            [dict(zip(columns, row, strict=True)) for row in rows],
            ensure_ascii=False,
            indent=2,
        )
    if not columns:
        return "(no result set)"
    cells = [
        ["" if value is None else str(value).replace("\n", " ") for value in row]
        for row in rows
    ]
    widths = [
        max([len(name), *(len(row[i]) for row in cells)])
        for i, name in enumerate(columns)
    ]
    lines = [
        "  ".join(
            name.ljust(width) for name, width in zip(columns, widths, strict=True)
        ),
        "  ".join("-" * width for width in widths),
        *(
            "  ".join(
                cell.ljust(width) for cell, width in zip(row, widths, strict=True)
            )
            for row in cells
        ),
        f"({len(rows)} row{'s' if len(rows) != 1 else ''})",
    ]
    return "\n".join(line.rstrip() for line in lines)


def _map_sync_result_to_text(result: IndexSyncResult) -> str:
    action = "rebuilt" if result.rebuilt else "synced"
    text = (
        f"{action} {result.index_file}: +{result.added_events} events,"
        f" +{result.added_bad_lines} bad lines"
    )
    if result.pending_tail_bytes:
        text += f"; {result.pending_tail_bytes} bytes of an unfinished last line wait"
    return text


def _map_index_info_to_text(info: IndexInfo) -> str:
    total = sum(info.events_by_type.values())
    lines = [
        f"index:  {info.index_file} ({info.index_bytes // 1024} KB)",
        f"log:    {info.log_file}",
        f"events: {total} from {info.first_ts} to {info.last_ts}",
        *(f"  {etype:10} {count}" for etype, count in info.events_by_type.items()),
        f"bad lines: {info.bad_lines}",
        f"synced at: {info.synced_at}",
    ]
    if info.pending_tail_bytes:
        lines.append(f"unfinished last line: {info.pending_tail_bytes} bytes")
    return "\n".join(lines)


def _map_index_objects_to_text(objects: list[tuple[str, str, list[str]]]) -> str:
    lines: list[str] = []
    for kind, name, columns in objects:
        description = OBJECT_DESCRIPTIONS.get(name)
        if description is None and kind == "view":
            description = (
                f"{name} events, last copy per ts wins"
                if name in _CORRECTABLE_TYPES
                else f"{name} events"
            )
        lines.append(f"{kind} {name}: {', '.join(columns)}")
        if description:
            lines.append(f"  -- {description}")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
