"""Real tests for the Garmin CSV importer (tools/garmin.py + log.py import cmd).

These write real CSV fixtures into ``tmp_path`` and exercise the actual parsing
core and the CLI import path — no mocks. They assert the mapping table, sleep
duration parsing, error handling, and the append-only idempotency guarantees
(re-import is a byte-for-byte no-op; dedup is source-agnostic).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.garmin import GarminParseError, parse_garmin_export
from tools.log import append_event, main, read_events
from tools.schema import new_event


def _write(path: Path, text: str) -> Path:
    path.write_text(text.lstrip("\n"), encoding="utf-8")
    return path


def _sleep_csv(path: Path, *, with_score: bool = True) -> Path:
    if with_score:
        return _write(
            path,
            """
Date,Total Sleep,Sleep Score
2026-07-08,7h 30m,82
2026-07-09,6h 45m,64
""",
        )
    return _write(
        path,
        """
Date,Total Sleep
2026-07-08,7h 30m
2026-07-09,6h 45m
""",
    )


def _steps_csv(path: Path, header: str = "Actual") -> Path:
    return _write(
        path,
        f"""
Date,{header}
2026-07-08,10345
2026-07-09,7788
""",
    )


def _readiness_csv(path: Path, scores: tuple[str, str] = ("71", "58")) -> Path:
    return _write(
        path,
        f"""
Date,Score
2026-07-08,{scores[0]}
2026-07-09,{scores[1]}
""",
    )


# ---------------------------------------------------------------------------
# Pure-core tests
# ---------------------------------------------------------------------------


def test_parse_sleep_maps_hours_and_quality(tmp_path: Path) -> None:
    events = parse_garmin_export(_sleep_csv(tmp_path / "sleep.csv"))
    assert len(events) == 2
    first = events[0]
    assert first["type"] == "sleep"
    assert first["hours"] == 7.5  # type: ignore[typeddict-item]
    assert 1 <= first["quality"] <= 5  # type: ignore[typeddict-item]
    assert first["source"] == "garmin"  # type: ignore[typeddict-item]
    assert first["ts"] == "2026-07-08T12:00:00"


def test_parse_sleep_omits_quality_when_no_score_column(tmp_path: Path) -> None:
    events = parse_garmin_export(_sleep_csv(tmp_path / "sleep.csv", with_score=False))
    assert all("quality" not in ev for ev in events)
    assert events[0]["hours"] == 7.5  # type: ignore[typeddict-item]


def test_parse_steps_maps_count(tmp_path: Path) -> None:
    events = parse_garmin_export(_steps_csv(tmp_path / "steps.csv"))
    assert events[0]["type"] == "steps"
    assert events[0]["count"] == 10345  # type: ignore[typeddict-item]
    assert events[0]["ts"] == "2026-07-08T12:00:00"


def test_parse_steps_accepts_steps_header_alias(tmp_path: Path) -> None:
    events = parse_garmin_export(_steps_csv(tmp_path / "steps.csv", header="Steps"))
    assert events[0]["count"] == 10345  # type: ignore[typeddict-item]


def test_parse_readiness_maps_recovery_readiness(tmp_path: Path) -> None:
    events = parse_garmin_export(_readiness_csv(tmp_path / "readiness.csv"))
    assert events[0]["type"] == "recovery"
    assert events[0]["readiness"] == 71  # type: ignore[typeddict-item]


@pytest.mark.parametrize(
    ("text", "expected"),
    [("7:32", round(7 + 32 / 60, 2)), ("7h 32m", round(7 + 32 / 60, 2)),
     ("0h 0m", 0.0), ("8h", 8.0), ("45m", 0.75)],
)
def test_parse_duration_variants(tmp_path: Path, text: str, expected: float) -> None:
    csv_path = _write(
        tmp_path / "sleep.csv",
        f"Date,Total Sleep\n2026-07-08,{text}\n",
    )
    events = parse_garmin_export(csv_path)
    assert events[0]["hours"] == expected  # type: ignore[typeddict-item]


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(GarminParseError):
        parse_garmin_export(tmp_path / "nope.csv")


def test_empty_file_raises(tmp_path: Path) -> None:
    empty = _write(tmp_path / "empty.csv", "")
    with pytest.raises(GarminParseError):
        parse_garmin_export(empty)


def test_unknown_headers_raise(tmp_path: Path) -> None:
    bad = _write(tmp_path / "bad.csv", "Foo,Bar\n1,2\n")
    with pytest.raises(GarminParseError, match="Foo"):
        parse_garmin_export(bad)


def test_blank_padded_row_skipped(tmp_path: Path) -> None:
    csv_path = _write(
        tmp_path / "steps.csv",
        "Date,Actual\n2026-07-08,10345\n2026-07-09,\n",
    )
    events = parse_garmin_export(csv_path)
    assert len(events) == 1
    assert events[0]["ts"][:10] == "2026-07-08"


def test_out_of_range_readiness_rejected(tmp_path: Path) -> None:
    csv_path = _readiness_csv(tmp_path / "readiness.csv", scores=("150", "58"))
    with pytest.raises(GarminParseError):
        parse_garmin_export(csv_path)


def test_bad_duration_raises(tmp_path: Path) -> None:
    csv_path = _write(
        tmp_path / "sleep.csv", "Date,Total Sleep\n2026-07-08,not-a-time\n"
    )
    with pytest.raises(GarminParseError):
        parse_garmin_export(csv_path)


# ---------------------------------------------------------------------------
# CLI import tests (idempotency + append-only)
# ---------------------------------------------------------------------------


def _import(log: Path, csv_path: Path) -> int:
    return main(["--log", str(log), "import", "garmin", str(csv_path)])


def test_import_appends_events_with_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    rc = _import(log, _sleep_csv(tmp_path / "sleep.csv"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "imported 2, skipped 0"
    events = read_events(log)
    assert len(events) == 2
    assert all(ev["type"] == "sleep" for ev in events)
    assert all(ev["source"] == "garmin" for ev in events)  # type: ignore[typeddict-item]


def test_reimport_is_noop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    sleep = _sleep_csv(tmp_path / "sleep.csv")
    assert _import(log, sleep) == 0
    capsys.readouterr()
    before = log.read_bytes()
    assert _import(log, sleep) == 0
    assert capsys.readouterr().out.strip() == "imported 0, skipped 2"
    assert log.read_bytes() == before  # append-only: second run wrote nothing


def test_partial_overlap_imports_only_new_days(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    assert _import(log, _sleep_csv(tmp_path / "sleep.csv")) == 0  # 07-08, 07-09
    capsys.readouterr()
    three_day = _write(
        tmp_path / "sleep3.csv",
        """
Date,Total Sleep,Sleep Score
2026-07-09,6h 45m,64
2026-07-10,8h 00m,90
2026-07-11,7h 15m,77
""",
    )
    assert _import(log, three_day) == 0
    assert capsys.readouterr().out.strip() == "imported 2, skipped 1"
    dates = sorted({ev["ts"][:10] for ev in read_events(log)})
    assert dates == ["2026-07-08", "2026-07-09", "2026-07-10", "2026-07-11"]


def test_dedup_blocks_manual_same_day_any_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    manual = append_event(
        new_event("sleep", ts="2026-07-08T22:00:00", hours=8.0), log
    )
    before = log.read_bytes()
    # Garmin sleep CSV covers 07-08 (blocked) and 07-09 (new).
    assert _import(log, _sleep_csv(tmp_path / "sleep.csv")) == 0
    assert capsys.readouterr().out.strip() == "imported 1, skipped 1"
    assert log.read_bytes().startswith(before)  # manual line untouched
    sleeps = read_events(log, types="sleep")
    assert manual in sleeps
    day_0708 = [ev for ev in sleeps if ev["ts"][:10] == "2026-07-08"]
    assert day_0708 == [manual]  # the manual event, not the garmin one


def test_readiness_import_not_blocked_by_manual_soreness_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A manual same-day recovery log that only carries soreness (no readiness)
    # must not shadow an incoming Garmin readiness row for that day — the
    # plain (type, date) dedup would otherwise silently drop real data.
    log = tmp_path / "log.jsonl"
    manual = append_event(
        new_event("recovery", ts="2026-07-08T08:00:00", soreness=3), log
    )
    rc = _import(log, _readiness_csv(tmp_path / "readiness.csv"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "imported 2, skipped 0"
    recovery_events = read_events(log, types="recovery")
    assert len(recovery_events) == 3  # manual soreness-only + 2 garmin readiness
    assert manual in recovery_events
    day_0708 = [ev for ev in recovery_events if ev["ts"][:10] == "2026-07-08"]
    assert len(day_0708) == 2  # both the manual soreness row and garmin readiness
    assert any(ev.get("readiness") == 71 for ev in day_0708)  # type: ignore[typeddict-item]
    assert any("readiness" not in ev for ev in day_0708)


def test_readiness_reimport_after_manual_soreness_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("recovery", ts="2026-07-08T08:00:00", soreness=3), log)
    readiness_csv = _readiness_csv(tmp_path / "readiness.csv")
    assert _import(log, readiness_csv) == 0
    capsys.readouterr()
    before = log.read_bytes()
    # Re-importing the same Garmin file must now be a no-op: readiness for
    # both days is already on record.
    assert _import(log, readiness_csv) == 0
    assert capsys.readouterr().out.strip() == "imported 0, skipped 2"
    assert log.read_bytes() == before


def test_import_bad_file_writes_nothing(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("note", ts="2026-07-01T07:00:00", text="ok"), log)
    before = log.read_bytes()
    bad = _write(tmp_path / "sleep.csv", "Date,Total Sleep\n2026-07-08,garbage\n")
    assert _import(log, bad) == 2
    assert log.read_bytes() == before  # all-or-nothing: nothing appended


def test_import_missing_file_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    assert _import(log, tmp_path / "nope.csv") == 2
    assert "error:" in capsys.readouterr().err
