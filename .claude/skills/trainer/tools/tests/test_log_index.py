"""Real tests for the SQLite log index: real log files, real SQLite, no mocks."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import tools.cli as cli
from tools.log import append_event, read_events
from tools.log_index import (
    RECOVERY_METRICS,
    default_log_index_path,
    describe_log_index,
    query_log_index,
    sync_log_index,
)
from tools.report import _supersede_corrections
from tools.schema import new_event


def test_first_sync_builds_index_beside_log(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)
    append_event(new_event("weight", ts="2026-12-02T08:00:00", kg=90.1), log)

    result = sync_log_index(log)

    assert result.index_file == tmp_path / "log_index.db"
    assert result.rebuilt
    assert result.added_events == 2
    columns, rows = query_log_index("SELECT day, kg FROM weight ORDER BY ts", log)
    assert columns == ["day", "kg"]
    assert rows == [("2026-12-01", 90.5), ("2026-12-02", 90.1)]


def test_appended_lines_are_indexed_incrementally(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("steps", ts="2026-12-01T12:00:00", count=9000), log)
    sync_log_index(log)

    append_event(new_event("steps", ts="2026-12-02T12:00:00", count=11000), log)
    result = sync_log_index(log)

    assert not result.rebuilt
    assert result.added_events == 1
    _, rows = query_log_index("SELECT SUM(count) FROM steps", log)
    assert rows == [(20000,)]


def test_unchanged_log_adds_nothing(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("note", ts="2026-12-01T09:00:00", text="hi"), log)
    sync_log_index(log)

    result = sync_log_index(log)

    assert not result.rebuilt
    assert result.added_events == 0


def test_edited_line_triggers_rebuild(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)
    sync_log_index(log)

    log.write_text(log.read_text().replace("90.5", "91.5"))
    result = sync_log_index(log)

    assert result.rebuilt
    _, rows = query_log_index("SELECT kg FROM weight", log)
    assert rows == [(91.5,)]


def test_deleted_index_is_rebuilt(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)
    sync_log_index(log)
    default_log_index_path(log).unlink()

    _, rows = query_log_index("SELECT COUNT(*) FROM events", log)

    assert rows == [(1,)]


def test_unfinished_last_line_waits_for_next_sync(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)
    second = json.dumps({"ts": "2026-12-02T08:00:00", "type": "weight", "kg": 90.0})
    with log.open("a", encoding="utf-8") as fh:
        fh.write(second[:20])

    first = sync_log_index(log)
    assert first.added_events == 1
    assert first.pending_tail_bytes == 20

    with log.open("a", encoding="utf-8") as fh:
        fh.write(second[20:] + "\n")
    finished = sync_log_index(log)

    assert not finished.rebuilt
    assert finished.added_events == 1
    assert finished.pending_tail_bytes == 0
    _, rows = query_log_index("SELECT line, kg FROM weight ORDER BY line", log)
    assert rows == [(1, 90.5), (2, 90.0)]


def test_bad_lines_are_kept_apart_with_line_numbers(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)
    with log.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n")
        fh.write("\n")
        fh.write(json.dumps({"ts": "2026-12-02T08:00:00", "type": "weight"}) + "\n")
    append_event(new_event("weight", ts="2026-12-03T08:00:00", kg=89.9), log)

    _, bad = query_log_index("SELECT line FROM bad_lines ORDER BY line", log)
    _, good = query_log_index("SELECT line FROM events ORDER BY line", log)

    assert bad == [(2,), (4,)]
    assert good == [(1,), (5,)]


def test_correctable_types_keep_last_copy_per_ts(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    ts = "2026-12-10T07:00:00"
    append_event(
        new_event("workout", ts=ts, kind="run", duration_min=40.0, source="garmin"),
        log,
    )
    append_event(
        new_event(
            "workout",
            ts=ts,
            kind="run",
            duration_min=40.0,
            moving_min=36.5,
            source="garmin",
        ),
        log,
    )

    _, rows = query_log_index("SELECT moving_min FROM workout", log)
    _, all_rows = query_log_index(
        "SELECT COUNT(*) FROM events WHERE type = 'workout'", log
    )

    assert rows == [(36.5,)]
    assert all_rows == [(2,)]


def test_meals_sharing_ts_are_not_collapsed(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    ts = "2026-12-10T13:00:00"
    append_event(new_event("meal", ts=ts, kcal=500.0, protein_g=30.0), log)
    append_event(new_event("meal", ts=ts, kcal=300.0, protein_g=20.0), log)

    _, rows = query_log_index("SELECT SUM(kcal) FROM meal", log)

    assert rows == [(800.0,)]


def test_recovery_last_value_per_metric_wins(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    ts = "2026-12-10T12:00:00"
    append_event(
        new_event("recovery", ts=ts, hrv=50, body_battery=40, source="garmin"), log
    )
    append_event(new_event("recovery", ts=ts, stress_avg=30, source="garmin"), log)
    append_event(new_event("recovery", ts=ts, body_battery=72, source="garmin"), log)

    _, rows = query_log_index("SELECT hrv, body_battery, stress_avg FROM recovery", log)

    assert rows == [(50, 72, 30)]


def test_views_match_report_supersede_rules(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    events = [
        new_event("sleep", ts="2026-12-10T12:00:00", hours=6.0, source="garmin"),
        new_event("sleep", ts="2026-12-10T12:00:00", hours=7.2, source="garmin"),
        new_event("steps", ts="2026-12-10T12:00:00", count=4000, source="garmin"),
        new_event("steps", ts="2026-12-10T12:00:00", count=12000, source="garmin"),
        new_event("recovery", ts="2026-12-10T12:00:00", hrv=40, rhr=55),
        new_event("recovery", ts="2026-12-10T12:00:00", rhr=52),
        new_event("recovery", ts="2026-12-11T08:00:00", soreness=2, notes="ok"),
        new_event("weight", ts="2026-12-11T08:00:00", kg=90.0),
        new_event("weight", ts="2026-12-11T08:00:00", kg=90.2),
    ]
    for event in events:
        append_event(event, log)

    kept = _supersede_corrections(read_events(log))
    for etype in ("sleep", "steps", "weight"):
        expected = sorted(ev["ts"] for ev in kept if ev["type"] == etype)
        _, rows = query_log_index(f"SELECT ts FROM {etype} ORDER BY ts", log)
        assert [row[0] for row in rows] == expected
    expected_metrics = {
        (ev["ts"], metric): ev[metric]
        for ev in kept
        if ev["type"] == "recovery"
        for metric in RECOVERY_METRICS
        if metric in ev
    }
    _, rows = query_log_index("SELECT ts, metric, value FROM recovery_metric", log)
    assert {(ts, metric): value for ts, metric, value in rows} == expected_metrics


def test_waist_view_has_cm_column(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("waist", ts="2026-12-21T07:31:00", cm=94.5), log)

    _, rows = query_log_index("SELECT day, cm FROM waist", log)

    assert rows == [("2026-12-21", 94.5)]


def test_index_from_older_schema_is_rebuilt(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)
    index_file = sync_log_index(log).index_file
    conn = sqlite3.connect(index_file)
    with conn:
        conn.execute("UPDATE meta SET value = 'old' WHERE key = 'schema_version'")
    conn.close()

    result = sync_log_index(log)

    assert result.rebuilt
    assert result.added_events == 1


def test_query_connection_is_read_only(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5), log)

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        query_log_index("DELETE FROM events", log)


def test_missing_log_gives_empty_index(tmp_path: Path) -> None:
    info = describe_log_index(tmp_path / "log.jsonl")

    assert info.events_by_type == {}
    assert info.first_ts is None


def test_cli_db_query_reads_home_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRAINER_HOME", str(tmp_path))
    monkeypatch.delenv("TRAINER_LOG_PATH", raising=False)
    append_event(new_event("weight", ts="2026-12-01T08:00:00", kg=90.5))

    code = cli.main(["db", "--json", "query", "SELECT day, kg FROM weight"])

    assert code == 0
    assert json.loads(capsys.readouterr().out) == [{"day": "2026-12-01", "kg": 90.5}]
    assert (tmp_path / "log_index.db").exists()


def test_cli_db_reports_sql_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    log.touch()

    code = cli.main(["db", "--log", str(log), "query", "SELECT nope FROM weight"])

    assert code == 1
    assert "no such column" in capsys.readouterr().err
