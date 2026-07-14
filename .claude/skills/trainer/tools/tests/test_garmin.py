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
# Real-export formats (fixtures sanitized from actual Garmin Connect exports,
# 2026-07-12: BOM, unnamed steps date column, MM/DD/YYYY, "6h 29min", "--",
# weekly-aggregate report shapes, Activities.csv)
# ---------------------------------------------------------------------------


def test_parse_steps_real_format_bom_unnamed_date_us_dates(tmp_path: Path) -> None:
    # Header row is literally ",Actual" behind a UTF-8 BOM; dates MM/DD/YYYY.
    csv_path = tmp_path / "steps.csv"
    csv_path.write_bytes("﻿,Actual\n07/06/2026,7788\n07/07/2026,10345\n".encode())
    events = parse_garmin_export(csv_path)
    assert [ev["ts"] for ev in events] == [
        "2026-07-06T12:00:00",
        "2026-07-07T12:00:00",
    ]
    assert events[0]["count"] == 7788  # type: ignore[typeddict-item]


def test_parse_steps_weekly_totals_rejected(tmp_path: Path) -> None:
    # 1-year report zoom exports weekly totals: same columns, 7-day spacing.
    csv_path = tmp_path / "steps.csv"
    csv_path.write_bytes(
        "﻿,Actual\n06/22/2026,40137\n06/29/2026,44749\n07/06/2026,51612\n".encode()
    )
    with pytest.raises(GarminParseError, match="weekly-totals"):
        parse_garmin_export(csv_path)


def test_parse_sleep_weekly_aggregate_rejected(tmp_path: Path) -> None:
    # Real 1-year sleep report: Avg columns + week-range date labels.
    csv_path = tmp_path / "sleep.csv"
    csv_path.write_bytes(
        "﻿Date,Avg Score,Avg Quality,Avg Duration,Avg Bedtime,Avg Wake Time\n"
        "Jul 6-12,73,Fair,6h 29min,1:15 AM,8:01 AM\n".encode()
    )
    with pytest.raises(GarminParseError, match="[Aa]ggregate"):
        parse_garmin_export(csv_path)


def test_parse_sleep_min_suffix_duration(tmp_path: Path) -> None:
    # Real exports write "6h 29min", not "6h 29m".
    csv_path = _write(tmp_path / "sleep.csv", "Date,Total Sleep\n2026-07-08,6h 29min\n")
    events = parse_garmin_export(csv_path)
    assert events[0]["hours"] == round(6 + 29 / 60, 2)  # type: ignore[typeddict-item]


def test_parse_steps_daily_with_goal_column(tmp_path: Path) -> None:
    # Real daily-zoom re-export adds a "Goal" column; ignored.
    csv_path = tmp_path / "steps.csv"
    csv_path.write_bytes(
        "﻿,Actual,Goal\n06/15/2026,6178,8000\n06/16/2026,2751,8000\n".encode()
    )
    events = parse_garmin_export(csv_path)
    assert [ev["count"] for ev in events] == [6178, 2751]  # type: ignore[typeddict-item]


def test_parse_sleep_daily_real_format(tmp_path: Path) -> None:
    # Real daily sleep export: date column named after the zoom ("Sleep Score
    # 4 Weeks"), plain "Duration"/"Score" columns, extra health columns, and
    # an all-"--" not-worn day that must be skipped.
    csv_path = tmp_path / "sleep.csv"
    csv_path.write_bytes(
        "﻿Sleep Score 4 Weeks,Score,Resting Heart Rate,Body Battery,Pulse Ox,"
        "Respiration,HRV Status,Quality,Duration,Bedtime,Wake Time\n"
        "2026-07-12,64,46,63,--,15.44,54,Fair,6h 6min,1:26 AM,7:34 AM\n"
        "2026-06-22,--,--,--,--,--,--,--,--,--,--\n"
        "2026-07-11,79,50,61,--,14.97,53,Fair,7h 33min,12:59 AM,9:20 AM\n".encode()
    )
    events = parse_garmin_export(csv_path)
    # 2 worn nights x (sleep + companion recovery); not-worn 06-22 row skipped.
    assert [ev["type"] for ev in events] == ["sleep", "recovery", "sleep", "recovery"]
    first = events[0]
    assert first["ts"] == "2026-07-12T12:00:00"
    assert first["hours"] == round(6 + 6 / 60, 2)  # type: ignore[typeddict-item]
    assert first["score"] == 64  # type: ignore[typeddict-item]
    assert 1 <= first["quality"] <= 5  # type: ignore[typeddict-item]
    assert first["bedtime"] == "01:26"  # type: ignore[typeddict-item]
    assert first["wake_time"] == "07:34"  # type: ignore[typeddict-item]
    companion = events[1]
    assert companion["ts"] == "2026-07-12T12:00:00"
    assert companion["hrv"] == 54  # type: ignore[typeddict-item]
    assert companion["rhr"] == 46  # type: ignore[typeddict-item]
    assert companion["body_battery"] == 63  # type: ignore[typeddict-item]
    assert companion["source"] == "garmin"  # type: ignore[typeddict-item]


def _activities_csv(path: Path) -> Path:
    # Column subset + value shapes taken from a real Activities.csv (BOM,
    # datetime start, H:MM:SS duration, "--" for missing).
    path.write_bytes(
        "﻿Activity Type,Date,Favorite,Title,Distance,Calories,Time,Avg HR\n"
        'Cycling,2026-07-12 09:12:08,false,"Cycling","4.72","184","00:20:27","116"\n'
        'Cycling,2026-07-12 18:03:11,false,"Cycling","4.80","190","00:21:02","118"\n'
        'Running,2026-07-10 07:30:00,false,"Morning Run","5.01","390",'
        '"00:30:15","--"\n'
        'Yoga,2026-07-09 19:00:00,false,"Yoga","--","150","01:28:00","95"\n'.encode()
    )
    return path


def test_parse_activities_maps_workouts(tmp_path: Path) -> None:
    events = parse_garmin_export(_activities_csv(tmp_path / "Activities.csv"))
    assert [ev["type"] for ev in events] == ["workout"] * 4
    first = events[0]
    assert first["ts"] == "2026-07-12T09:12:08"  # real start time, not noon
    assert first["kind"] == "cycling"  # type: ignore[typeddict-item]
    assert first["duration_min"] == 20.45  # type: ignore[typeddict-item]
    kinds = [ev["kind"] for ev in events]  # type: ignore[typeddict-item]
    assert kinds == ["cycling", "cycling", "run", "yoga"]  # Running -> run
    assert events[3]["duration_min"] == 88.0  # type: ignore[typeddict-item]


def test_parse_activities_missing_duration_raises(tmp_path: Path) -> None:
    csv_path = tmp_path / "Activities.csv"
    csv_path.write_bytes(
        "﻿Activity Type,Date,Time\nCycling,2026-07-12 09:12:08,--\n".encode()
    )
    with pytest.raises(GarminParseError, match="duration"):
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
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 2, skipped 0"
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
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 0, skipped 2"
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
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 2, skipped 1"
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
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 1, skipped 1"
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
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 2, skipped 0"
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
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 0, skipped 2"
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


def test_import_activities_keeps_two_same_day_workouts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two rides on 07-12 (bike commute) must BOTH import: workout dedup is
    # exact-ts, not per-day.
    log = tmp_path / "log.jsonl"
    log.touch()
    activities = _activities_csv(tmp_path / "Activities.csv")
    assert _import(log, activities) == 0
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 4, skipped 0"
    days = [ev["ts"][:10] for ev in read_events(path=log)]
    assert days.count("2026-07-12") == 2


def test_import_activities_reimport_is_noop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    log.touch()
    activities = _activities_csv(tmp_path / "Activities.csv")
    assert _import(log, activities) == 0
    capsys.readouterr()
    before = log.read_bytes()
    assert _import(log, activities) == 0
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 0, skipped 4"
    assert log.read_bytes() == before


def test_import_activities_not_blocked_by_manual_same_day_workout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A manually logged same-day workout has a different ts, so the Garmin
    # rows still import (documented behavior: no fuzzy manual-vs-device dedup).
    log = tmp_path / "log.jsonl"
    append_event(
        new_event(
            "workout", ts="2026-07-12T21:00:00", kind="strength", duration_min=40
        ),
        log,
    )
    activities = _activities_csv(tmp_path / "Activities.csv")
    assert _import(log, activities) == 0
    assert capsys.readouterr().out.strip().splitlines()[0] == "imported 4, skipped 0"


def test_import_hrv_not_blocked_by_manual_soreness(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Field-aware recovery dedup: a manual soreness-only entry on 07-12 must
    # not shadow the incoming garmin hrv/rhr/body_battery companion — but a
    # re-import (same fields) must skip.
    log = tmp_path / "log.jsonl"
    append_event(
        new_event("recovery", ts="2026-07-12T08:00:00", soreness=3), log
    )
    csv_path = tmp_path / "sleep.csv"
    csv_path.write_bytes(
        "﻿Sleep Score 4 Weeks,Score,Resting Heart Rate,Body Battery,"
        "HRV Status,Duration,Bedtime,Wake Time\n"
        "2026-07-12,64,46,63,54,6h 6min,1:26 AM,7:34 AM\n".encode()
    )
    assert _import(log, csv_path) == 0
    out = capsys.readouterr().out.strip().splitlines()[0]
    assert out == "imported 2, skipped 0"  # sleep + recovery both land
    recs = [ev for ev in read_events(path=log) if ev["type"] == "recovery"]
    assert len(recs) == 2  # manual soreness + garmin hrv companion
    # Re-import: everything skips (sleep by (type,date), recovery by fields).
    capsys.readouterr()
    assert _import(log, csv_path) == 0
    assert (
        capsys.readouterr().out.strip().splitlines()[0] == "imported 0, skipped 2"
    )


def test_parse_sleep_non_numeric_hrv_status_skipped(tmp_path: Path) -> None:
    # Some devices report HRV Status as a word ("Balanced") — the field is
    # dropped, the rest of the companion still imports, nothing aborts.
    csv_path = tmp_path / "sleep.csv"
    csv_path.write_bytes(
        "﻿Sleep Score 4 Weeks,Score,Resting Heart Rate,Body Battery,"
        "HRV Status,Duration\n"
        "2026-07-12,64,46,63,Balanced,6h 6min\n".encode()
    )
    events = parse_garmin_export(csv_path)
    companion = events[1]
    assert "hrv" not in companion
    assert companion["rhr"] == 46  # type: ignore[typeddict-item]


def test_import_archives_source_next_to_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    log.touch()
    csv_path = _steps_csv(tmp_path / "Steps.csv")
    assert _import(log, csv_path) == 0
    out = capsys.readouterr().out
    archived = tmp_path / "garmin" / "Steps.csv"
    assert archived.exists()
    assert archived.read_bytes() == csv_path.read_bytes()
    assert f"archived source -> {archived}" in out
    # Byte-identical re-import: no duplicate archive copy.
    assert _import(log, csv_path) == 0
    assert list((tmp_path / "garmin").iterdir()) == [archived]
    # Same name, different content: gets a numeric suffix, not overwritten.
    csv_path.write_text("Date,Actual\n2026-07-20,1234\n", encoding="utf-8")
    assert _import(log, csv_path) == 0
    names = sorted(p.name for p in (tmp_path / "garmin").iterdir())
    assert names == ["Steps-2.csv", "Steps.csv"]
