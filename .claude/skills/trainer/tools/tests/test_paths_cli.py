"""Real tests for the data-home resolver (tools/paths.py) and dispatcher (cli.py).

No mocks: every test points ``$TRAINER_HOME`` at a ``tmp_path`` and asserts on
the actual files created/written under it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import tools.cli as cli
from tools.log import append_event
from tools.paths import (
    data_home,
    ensure_home,
    goals_path,
    log_path,
    plan_path,
    profile_path,
    today_path,
)
from tools.schema import new_event


def test_data_home_default_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRAINER_HOME", raising=False)
    assert data_home() == Path.home() / ".trainer"
    monkeypatch.setenv("TRAINER_HOME", str(tmp_path / "h"))
    assert data_home() == tmp_path / "h"


def test_home_is_read_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRAINER_HOME", str(tmp_path / "a"))
    assert log_path() == tmp_path / "a" / "log.jsonl"
    monkeypatch.setenv("TRAINER_HOME", str(tmp_path / "b"))
    assert log_path() == tmp_path / "b" / "log.jsonl"


def test_file_paths_under_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRAINER_HOME", str(tmp_path))
    assert profile_path() == tmp_path / "profile.md"
    assert goals_path() == tmp_path / "goals.md"
    assert plan_path() == tmp_path / "plan.md"
    assert today_path() == tmp_path / "today.md"


def test_ensure_home_creates_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "made"
    monkeypatch.setenv("TRAINER_HOME", str(home))
    assert not home.exists()
    assert ensure_home() == home
    assert home.is_dir()


def test_append_event_defaults_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("TRAINER_HOME", str(home))
    monkeypatch.delenv("TRAINER_LOG_PATH", raising=False)
    append_event(new_event("weight", ts="2026-06-06T07:00:00", kg=80.0))
    assert (home / "log.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_cli_init_seeds_missing_then_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("TRAINER_HOME", str(home))
    monkeypatch.delenv("TRAINER_LOG_PATH", raising=False)

    assert cli.main(["init"]) == 0
    for name in ("profile.md", "goals.md", "plan.md", "log.jsonl"):
        assert (home / name).exists()
    first_out = capsys.readouterr().out
    assert "created:" in first_out

    # Pre-existing user data is never overwritten.
    (home / "profile.md").write_text("- Age: 42\n", encoding="utf-8")
    assert cli.main(["init"]) == 0
    assert "nothing to create" in capsys.readouterr().out
    assert (home / "profile.md").read_text(encoding="utf-8") == "- Age: 42\n"


def test_cli_dispatches_log_to_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("TRAINER_HOME", str(home))
    monkeypatch.delenv("TRAINER_LOG_PATH", raising=False)

    assert cli.main(["log", "add", "weight", "--set", "kg=80"]) == 0
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["kg"] == 80
    assert (home / "log.jsonl").exists()

    assert cli.main(["metrics", "--json", "--weight", "80", "--height", "180",
                     "--age", "30", "--sex", "m", "--activity", "active",
                     "--strategy", "cut", "targets"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bmr_tdee"]["activity_factor"] == 1.725


def test_cli_unknown_command_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["bogus"]) == 2
    assert "unknown command" in capsys.readouterr().err
