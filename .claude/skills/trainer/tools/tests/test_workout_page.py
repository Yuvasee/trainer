"""Tests for the phone workout sheet generator (tools/workout_page.py).

Real files under ``tmp_path`` through the real CLI dispatcher — no mocks. The
page is checked structurally (session embedded and parseable, marker gone);
browser behavior is a manual concern.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest

import tools.cli as cli
from tools.exercise_drawings import drawing_names, render_drawing
from tools.workout_page import render_html, validate_session


def _session() -> dict[str, Any]:
    return {
        "id": "2026-10-25-gymA",
        "title": "Gym A",
        "blocks": [
            {
                "heading": "Тест",
                "items": [
                    {
                        "id": "ertest",
                        "name": "ER side-lying",
                        "guide": "g-er",
                        "fields": [
                            {"key": "right", "label": "R", "kind": "numeric"},
                            {"key": "left", "label": "L", "kind": "numeric"},
                        ],
                        "ratio": {"of": ["left", "right"], "label": "L/R"},
                    },
                    {"id": "bench", "name": "Bench", "sets": 3, "kg": "17.5"},
                ],
            }
        ],
        "guide": [{"id": "g-er", "title": "How", "steps": ["**left** side </script>"]}],
    }


def test_valid_session_has_no_errors() -> None:
    assert validate_session(_session()) == []


def test_validation_reports_each_problem() -> None:
    session = _session()
    session["id"] = "bad/id"
    items = session["blocks"][0]["items"]
    items[1]["id"] = "ertest"
    items[1]["sets"] = 0
    items[0]["guide"] = "g-missing"
    items[0]["ratio"] = {"of": ["left", "nope"], "label": "L/R"}
    items[0]["fields"][0]["kind"] = "slider"
    errors = validate_session(session)
    assert any(e.startswith("id:") for e in errors)
    assert any("duplicate 'ertest'" in e for e in errors)
    assert any(".sets:" in e for e in errors)
    assert any("no guide entry with id 'g-missing'" in e for e in errors)
    assert any(".ratio.of:" in e for e in errors)
    assert any(".kind:" in e for e in errors)


def test_default_fields_allow_ratio_on_kg_and_reps() -> None:
    session = _session()
    session["blocks"][0]["items"][1]["ratio"] = {"of": ["kg", "reps"], "label": "x"}
    assert validate_session(session) == []
    session["blocks"][0]["items"][1]["weight"] = False
    assert any(".ratio.of:" in e for e in validate_session(session))


def test_render_embeds_session_without_breaking_script() -> None:
    html = render_html(_session())
    assert "__SESSION__" not in html
    blocks = re.findall(
        r'<script id="session" type="application/json">(.*?)</script>', html, re.S
    )
    assert len(blocks) == 1
    assert json.loads(blocks[0]) == _session()
    assert "<title>Тренировочный лист</title>" in html


def test_page_title_is_escaped_into_title_tag() -> None:
    session = _session()
    session["pageTitle"] = "Неделя <26.10>"
    assert validate_session(session) == []
    assert "<title>Неделя &lt;26.10&gt;</title>" in render_html(session)
    session["pageTitle"] = 5
    assert any(e.startswith("pageTitle:") for e in validate_session(session))


def test_cli_writes_page_to_data_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRAINER_HOME", str(tmp_path / "home"))
    src = tmp_path / "s.json"
    src.write_text(json.dumps(_session(), ensure_ascii=False), encoding="utf-8")
    assert cli.main(["workout-page", str(src)]) == 0
    page = tmp_path / "home" / "workout_page.html"
    assert "ER side-lying" in page.read_text(encoding="utf-8")
    assert "sessions/2026-10-25-gymA" in capsys.readouterr().out


def test_cli_rejects_invalid_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"id": "x"}), encoding="utf-8")
    out = tmp_path / "page.html"
    assert cli.main(["workout-page", str(src), "--out", str(out)]) == 2
    assert not out.exists()
    assert "blocks: required" in capsys.readouterr().err


def test_guide_drawing_is_embedded_once_per_name() -> None:
    session = _session()
    session["guide"][0]["drawing"] = "side_lying_rotation"
    assert validate_session(session) == []
    found = re.search(
        r'<script id="drawings" type="application/json">(.*?)</script>',
        render_html(session),
        re.S,
    )
    assert found is not None
    drawings = json.loads(found.group(1))
    assert list(drawings) == ["side_lying_rotation"]
    assert [bool(f["caption"]) for f in drawings["side_lying_rotation"]] == [True, True]


def test_unknown_drawing_and_broken_substitute_are_reported() -> None:
    session = _session()
    session["guide"][0]["drawing"] = "no_such_exercise"
    items = session["blocks"][0]["items"]
    items[0]["substitute"] = {"name": "Push-up", "guide": "g-missing"}
    items[1]["substitute"] = {"guide": "g-er"}
    errors = validate_session(session)
    assert any("unknown drawing 'no_such_exercise'" in e for e in errors)
    assert any(".substitute.guide:" in e for e in errors)
    assert any(".substitute.name:" in e for e in errors)


@pytest.mark.parametrize("name", sorted(drawing_names()))
def test_every_drawing_is_valid_svg_with_two_positions(name: str) -> None:
    frames = render_drawing(name)
    assert len(frames) == 2
    for frame in frames:
        assert ElementTree.fromstring(frame["svg"]).tag == "svg"


def test_links_need_a_label_and_an_https_url() -> None:
    session = _session()
    session["links"] = [{"label": "Low day", "url": "https://example.com/a"}]
    assert validate_session(session) == []
    session["links"] = [{"url": "javascript:void(0)"}]
    errors = validate_session(session)
    assert "links[0].label: required" in errors
    assert "links[0].url: must start with https://" in errors


def test_block_pages_need_unique_names() -> None:
    session = _session()
    session["blockPages"] = True
    assert "blocks[0].page: required, starts with a letter" in validate_session(session)
    session["blocks"][0]["page"] = "low1"
    assert validate_session(session) == []
    session["blocks"].append(
        {**session["blocks"][0], "items": [{"id": "x", "name": "X"}]}
    )
    assert "blocks[1].page: duplicate 'low1'" in validate_session(session)
