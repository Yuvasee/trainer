"""Real tests for the append-only event log (tools/log.py).

These exercise actual file IO against ``tmp_path`` — no mocks. They assert the
core invariants: writes are append-only and validated, history is preserved
byte-for-byte, reads filter correctly, and bad lines degrade gracefully.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from tools.log import (
    ENV_VAR,
    LogReadError,
    append_event,
    iter_events,
    log_event,
    main,
    read_events,
    resolve_log_path,
)
from tools.schema import SchemaError, new_event


def _weight(ts: str, kg: float) -> dict[str, object]:
    return {"ts": ts, "type": "weight", "kg": kg}


def test_append_then_read_round_trip(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    ev = append_event(new_event("weight", ts="2026-06-06T07:00:00", kg=82.4), log)
    events = read_events(log)
    assert events == [ev]
    assert events[0]["kg"] == 82.4  # type: ignore[typeddict-item]


def test_append_is_append_only_preserves_history(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-06-01T07:00:00", kg=83.0), log)
    first_bytes = log.read_bytes()
    append_event(new_event("note", ts="2026-06-02T07:00:00", text="hi"), log)
    after = log.read_bytes()
    # The original line must still be a verbatim prefix of the file.
    assert after.startswith(first_bytes)
    assert len(read_events(log)) == 2


def test_malformed_event_writes_nothing(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("note", ts="2026-06-01T07:00:00", text="ok"), log)
    before = log.read_bytes()
    with pytest.raises(SchemaError):
        # kg as a string is invalid per the schema.
        append_event({"ts": "2026-06-02T07:00:00", "type": "weight", "kg": "x"}, log)  # type: ignore[arg-type]
    assert log.read_bytes() == before  # rejected write left the file untouched


def test_read_missing_file_is_empty(tmp_path: Path) -> None:
    assert read_events(tmp_path / "nope.jsonl") == []


def test_log_event_helper_defaults_timestamp(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    ev = log_event("steps", path=log, count=8000)
    assert ev["type"] == "steps"
    assert "T" in ev["ts"]
    assert read_events(log)[0]["count"] == 8000  # type: ignore[typeddict-item]


def test_filter_by_type(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-06-01T07:00:00", kg=83.0), log)
    append_event(new_event("note", ts="2026-06-01T08:00:00", text="a"), log)
    append_event(new_event("weight", ts="2026-06-02T07:00:00", kg=82.7), log)
    weights = read_events(log, types="weight")
    assert [e["type"] for e in weights] == ["weight", "weight"]
    multi = read_events(log, types=["weight", "note"])
    assert len(multi) == 3


def test_filter_by_date_range_inclusive(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    for d in ("2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"):
        append_event(_weight(f"{d}T07:00:00", 80.0), log)  # type: ignore[arg-type]
    got = read_events(log, start="2026-06-02", end="2026-06-03")
    assert [e["ts"][:10] for e in got] == ["2026-06-02", "2026-06-03"]


def test_end_date_is_end_of_day_inclusive(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-06-03T23:30:00", 80.0), log)  # type: ignore[arg-type]
    # A bare end date must include events later that same day.
    assert len(read_events(log, end="2026-06-03")) == 1
    assert len(read_events(log, end=date(2026, 6, 3))) == 1


def test_filter_accepts_datetime_bounds(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-06-03T07:00:00", 80.0), log)  # type: ignore[arg-type]
    append_event(_weight("2026-06-03T19:00:00", 80.0), log)  # type: ignore[arg-type]
    got = read_events(log, start=datetime(2026, 6, 3, 12, 0, 0))
    assert [e["ts"] for e in got] == ["2026-06-03T19:00:00"]


def test_corrupt_line_skipped_by_default(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-06-01T07:00:00", 80.0), log)  # type: ignore[arg-type]
    with log.open("a", encoding="utf-8") as fh:
        fh.write("{not json}\n")
        fh.write("\n")  # blank line ignored too
    append_event(_weight("2026-06-02T07:00:00", 79.5), log)  # type: ignore[arg-type]
    events = read_events(log)
    assert [e["ts"][:10] for e in events] == ["2026-06-01", "2026-06-02"]


def test_corrupt_line_can_raise(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    with log.open("a", encoding="utf-8") as fh:
        fh.write("{bad}\n")
    with pytest.raises(LogReadError):
        read_events(log, on_error="raise")


def test_read_events_sorted_oldest_first_despite_disk_order(tmp_path: Path) -> None:
    # A meal back-logged the next morning lands out of order on disk; reads must
    # still come back chronological ("oldest first"), as the docstring promises.
    log = tmp_path / "log.jsonl"
    append_event(new_event("weight", ts="2026-06-03T07:00:00", kg=80.0), log)
    append_event(
        new_event("meal", ts="2026-06-02T20:00:00", kcal=600.0, protein_g=40.0), log
    )
    append_event(new_event("weight", ts="2026-06-01T07:00:00", kg=81.0), log)
    events = read_events(log)
    assert [e["ts"] for e in events] == [
        "2026-06-01T07:00:00",
        "2026-06-02T20:00:00",
        "2026-06-03T07:00:00",
    ]


def test_sort_is_stable_for_equal_timestamps(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(new_event("note", ts="2026-06-01T07:00:00", text="first"), log)
    append_event(new_event("note", ts="2026-06-01T07:00:00", text="second"), log)
    texts = [e["text"] for e in read_events(log)]  # type: ignore[typeddict-item]
    assert texts == ["first", "second"]  # equal ts keep file order


def test_date_filter_still_works_with_out_of_order_log(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-06-04T07:00:00", 80.0), log)  # type: ignore[arg-type]
    append_event(_weight("2026-06-01T07:00:00", 81.0), log)  # type: ignore[arg-type]
    append_event(_weight("2026-06-03T07:00:00", 80.5), log)  # type: ignore[arg-type]
    got = read_events(log, start="2026-06-02", end="2026-06-03")
    assert [e["ts"][:10] for e in got] == ["2026-06-03"]


def test_iter_events_is_lazy_generator(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-06-01T07:00:00", 80.0), log)  # type: ignore[arg-type]
    it = iter_events(log)
    first = next(it)
    assert first["type"] == "weight"


def test_unknown_filter_type_rejected(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    append_event(_weight("2026-06-01T07:00:00", 80.0), log)  # type: ignore[arg-type]
    with pytest.raises(SchemaError, match="unknown event type"):
        read_events(log, types="vibes")


def test_resolve_log_path_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("TRAINER_HOME", str(home))
    explicit = tmp_path / "explicit.jsonl"
    assert resolve_log_path(explicit) == explicit
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "env.jsonl"))
    assert resolve_log_path() == tmp_path / "env.jsonl"
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert resolve_log_path() == home / "log.jsonl"


def _add_workout(log: Path, kind: str) -> int:
    return main(
        ["--log", str(log), "add", "workout",
         "--set", f"kind={kind}", "--set", "duration_min=30"]
    )


def test_cli_normalizes_workout_alias(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    assert _add_workout(log, "bike") == 0
    kinds = [e["kind"] for e in read_events(log)]  # type: ignore[typeddict-item]
    assert kinds == ["cycling"]


def test_cli_canonical_kind_passthrough(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    assert _add_workout(log, "strength") == 0
    kinds = [e["kind"] for e in read_events(log)]  # type: ignore[typeddict-item]
    assert kinds == ["strength"]


def test_cli_unknown_kind_warns_but_appends(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    assert _add_workout(log, "crossfit") == 0
    err = capsys.readouterr().err
    assert "warning" in err and "crossfit" in err
    kinds = [e["kind"] for e in read_events(log)]  # type: ignore[typeddict-item]
    assert kinds == ["crossfit"]  # appended unchanged


def test_cli_kind_normalization_is_case_insensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    assert _add_workout(log, "Bike") == 0
    assert "warning" not in capsys.readouterr().err
    kinds = [e["kind"] for e in read_events(log)]  # type: ignore[typeddict-item]
    assert kinds == ["cycling"]


def test_cli_non_workout_event_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "log.jsonl"
    rc = main(["--log", str(log), "add", "note", "--set", "text=hello"])
    assert rc == 0
    assert "warning" not in capsys.readouterr().err
    events = read_events(log)
    assert events[0]["type"] == "note"
