"""Phone workout sheet: one session JSON -> one HTML page for a claude.ai Artifact.

The page lists the session's exercises with tappable set chips and input fields
(weights picked, reps, pain, notes) and a how-to guide below. It is published as
an Artifact with the ``db`` capability; what the user enters is saved to the
artifact's database at ``sessions/<session id>`` so the agent reads it back with
the ArtifactData tool and logs the workout. Without the viewer runtime the page
still works and keeps entries in the phone's local storage.

    python3 tools/cli.py workout-page SESSION.json [--out PATH]

Session JSON shape (see ``validate_session`` for the exact rules):

    {"id": "2026-10-25-gymA", "eyebrow": "...", "title": "...", "lede": "...",
     "pageTitle": "...", "notesPrompt": "...", "guideHeading": "...",
     "guideLink": "...", "setWord": "...", "countLabel": "...",
     "blocks": [{"heading": "...", "note": "...", "items": [
         {"id": "bench", "name": "...", "target": "3x10 @ 17.5", "sets": 3,
          "kg": "17.5", "weightLabel": "...", "weight": false, "setLabel": "60 s",
          "repsPlaceholder": "...", "guide": "g-bench",
          "fields": [{"key": "pain", "label": "...", "kind": "pain", "wide": true}],
          "ratio": {"of": ["left", "right"], "label": "Left vs right"}}]}],
     "guide": [{"id": "g-bench", "title": "...", "kind": "rule", "tag": "...",
                "drawing": "bulgarian", "text": ["..."], "steps": ["..."],
                "bullets": ["..."], "warn": "...", "after": ["..."]}]}

``drawing`` names a start/end drawing from ``tools/exercise_drawings.py``. With
``"guideInCards": true`` an exercise's guide opens inside its own card instead of
below the list, and an item may carry ``"substitute": {"name": "...",
"target": "...", "guide": "g-..."}`` for when the machine is taken.

``"links": [{"label": "...", "url": "https://..."}]`` puts buttons to other pages
under the title.

With ``"blockPages": true`` the page opens on a start view with a button per
block and shows one block at a time; each block then needs a unique ``page``
name (its ``#name`` in the URL). A guide rule with ``"startOnly": true`` stays on
the start view.

``pageTitle`` names the browser tab / Artifact (default "Тренировочный лист");
keep it fixed per Artifact URL. The same page doubles as a week plan: blocks
are days, items are tasks with ``"sets": 1`` and a ``setLabel``.
``**bold**`` is the only markup the guide text understands; everything else is
escaped by the page.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from html import escape as html_escape
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    # Direct-file execution: make `import tools.*` resolve against the skill dir.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.exercise_drawings import drawing_names, render_drawing  # noqa: E402
from tools.paths import data_home, ensure_home  # noqa: E402

TEMPLATE_PATH = Path(__file__).resolve().parent / "workout_page_template.html"
PAGE_FILENAME = "workout_page.html"
MARKER = "__SESSION__"
TITLE_MARKER = "__TITLE__"
DRAWINGS_MARKER = "__DRAWINGS__"
DEFAULT_TITLE = "Тренировочный лист"
FIELD_KINDS = ("decimal", "numeric", "text", "pain")
# The id becomes one segment of the artifact db path `sessions/<id>`.
_ID_RE = re.compile(r"^[A-Za-z0-9_\-.~:@+]{1,200}$")
_DOM_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


class WorkoutPageError(Exception):
    """Caller-facing failure (bad session, missing template, unwritable output)."""


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: validate the session JSON and write the page."""
    parser = argparse.ArgumentParser(
        prog="workout-page",
        description="Render a phone workout sheet from a session JSON file.",
    )
    parser.add_argument("session", help="session JSON file")
    parser.add_argument("--out", default=None, help="output HTML path")
    args = parser.parse_args(argv)
    try:
        session = load_session(Path(args.session))
        out = write_page(session, Path(args.out) if args.out else None)
    except WorkoutPageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {out}  (db doc: sessions/{session['id']})")
    return 0


def load_session(path: Path) -> dict[str, Any]:
    """Read and validate a session JSON file."""
    try:
        session = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise WorkoutPageError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise WorkoutPageError(f"{path} is not valid JSON: {exc}") from exc
    errors = validate_session(session)
    if errors:
        raise WorkoutPageError("invalid session:\n  " + "\n  ".join(errors))
    return session


def validate_session(session: Any) -> list[str]:
    """Return every problem with ``session``; an empty list means it renders."""
    if not isinstance(session, dict):
        return ["session must be a JSON object"]
    errors: list[str] = []
    sid = session.get("id")
    if not isinstance(sid, str) or not _ID_RE.match(sid):
        errors.append("id: required, letters/digits/_-.~:@+ only (db path segment)")
    for key in ("pageTitle", "guideHeading", "guideLink", "setWord", "countLabel"):
        if key in session and not isinstance(session[key], str):
            errors.append(f"{key}: must be a string")
    if not isinstance(session.get("guideInCards", False), bool):
        errors.append("guideInCards: must be true or false")
    errors.extend(_validate_links(session.get("links", [])))
    blocks = session.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        errors.append("blocks: required non-empty list")
        blocks = []
    guide = session.get("guide", [])
    if not isinstance(guide, list):
        errors.append("guide: must be a list")
        guide = []
    guide_ids = {g.get("id") for g in guide if isinstance(g, dict)}
    for gi, g in enumerate(guide):
        where = f"guide[{gi}]"
        if not isinstance(g, dict):
            errors.append(f"{where}: must be an object")
            continue
        if not isinstance(g.get("id"), str) or not _DOM_ID_RE.match(g["id"]):
            errors.append(f"{where}.id: required, starts with a letter")
        if not isinstance(g.get("title"), str) or not g["title"]:
            errors.append(f"{where}.title: required")
        if "drawing" in g and g["drawing"] not in drawing_names():
            errors.append(f"{where}.drawing: unknown drawing {g['drawing']!r}")
    if session.get("blockPages"):
        errors.extend(_validate_block_pages(blocks))
    seen: set[str] = set()
    for bi, block in enumerate(blocks):
        where = f"blocks[{bi}]"
        if not isinstance(block, dict):
            errors.append(f"{where}: must be an object")
            continue
        if not isinstance(block.get("heading"), str) or not block["heading"]:
            errors.append(f"{where}.heading: required")
        items = block.get("items")
        if not isinstance(items, list) or not items:
            errors.append(f"{where}.items: required non-empty list")
            continue
        for ii, item in enumerate(items):
            errors.extend(_validate_item(item, f"{where}.items[{ii}]", seen, guide_ids))
    return errors


def render_html(session: dict[str, Any]) -> str:
    """Inject the session into the bundled template."""
    try:
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise WorkoutPageError(f"cannot read template {TEMPLATE_PATH}: {exc}") from exc
    markers = (MARKER, TITLE_MARKER, DRAWINGS_MARKER)
    if any(marker not in template for marker in markers):
        raise WorkoutPageError(f"template {TEMPLATE_PATH} lacks its markers")
    names = {g["drawing"] for g in session.get("guide", []) if "drawing" in g}
    drawings = {name: render_drawing(name) for name in sorted(names)}
    title = html_escape(str(session.get("pageTitle") or DEFAULT_TITLE))
    return (
        template.replace(TITLE_MARKER, title, 1)
        .replace(DRAWINGS_MARKER, _map_data_to_script_json(drawings))
        .replace(MARKER, _map_data_to_script_json(session))
    )


def write_page(session: dict[str, Any], out: Path | None = None) -> Path:
    """Render and write the page (default: ``<data home>/workout_page.html``)."""
    if out is None:
        ensure_home()
        out = data_home() / PAGE_FILENAME
    html = render_html(session)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html, encoding="utf-8")
    except OSError as exc:
        raise WorkoutPageError(f"cannot write {out}: {exc}") from exc
    return out


def _map_data_to_script_json(data: Any) -> str:
    # Inside <script>, "</" would end the block early.
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


def _validate_block_pages(blocks: list[Any]) -> list[str]:
    errors: list[str] = []
    pages: set[str] = set()
    for index, block in enumerate(blocks):
        page = block.get("page") if isinstance(block, dict) else None
        if not isinstance(page, str) or not _DOM_ID_RE.match(page):
            errors.append(f"blocks[{index}].page: required, starts with a letter")
        elif page in pages:
            errors.append(f"blocks[{index}].page: duplicate {page!r}")
        else:
            pages.add(page)
    return errors


def _validate_links(links: Any) -> list[str]:
    if not isinstance(links, list):
        return ["links: must be a list"]
    errors: list[str] = []
    for index, link in enumerate(links):
        fields = link if isinstance(link, dict) else {}
        if not isinstance(fields.get("label"), str) or not fields["label"]:
            errors.append(f"links[{index}].label: required")
        if not str(fields.get("url", "")).startswith("https://"):
            errors.append(f"links[{index}].url: must start with https://")
    return errors


def _validate_item(
    item: Any, where: str, seen: set[str], guide_ids: set[Any]
) -> list[str]:
    if not isinstance(item, dict):
        return [f"{where}: must be an object"]
    errors: list[str] = []
    iid = item.get("id")
    if not isinstance(iid, str) or not _DOM_ID_RE.match(iid):
        errors.append(f"{where}.id: required, starts with a letter")
    elif iid in seen:
        errors.append(f"{where}.id: duplicate {iid!r}")
    else:
        seen.add(iid)
    if not isinstance(item.get("name"), str) or not item["name"]:
        errors.append(f"{where}.name: required")
    sets = item.get("sets")
    if sets is not None and (
        not isinstance(sets, int) or isinstance(sets, bool) or not 1 <= sets <= 10
    ):
        errors.append(f"{where}.sets: integer 1-10 when present")
    guide = item.get("guide")
    if guide is not None and guide not in guide_ids:
        errors.append(f"{where}.guide: no guide entry with id {guide!r}")
    substitute = item.get("substitute")
    if substitute is not None:
        if not isinstance(substitute, dict) or not substitute.get("name"):
            errors.append(f"{where}.substitute.name: required")
        elif substitute.get("guide") not in guide_ids:
            errors.append(f"{where}.substitute.guide: no such guide entry")
    keys: set[str] = set()
    fields = item.get("fields")
    if fields is not None:
        if not isinstance(fields, list):
            errors.append(f"{where}.fields: must be a list")
            fields = []
        for fi, field in enumerate(fields):
            errors.extend(_validate_field(field, f"{where}.fields[{fi}]", keys))
    else:
        keys = {"reps", "note"}
        if item.get("weight") is not False:
            keys.add("kg")
    ratio = item.get("ratio")
    if ratio is not None:
        of = ratio.get("of") if isinstance(ratio, dict) else None
        if (
            not isinstance(of, list)
            or len(of) != 2
            or not all(isinstance(k, str) and k in keys for k in of)
        ):
            errors.append(f"{where}.ratio.of: two field keys of this item")
        if not isinstance(ratio, dict) or not isinstance(ratio.get("label"), str):
            errors.append(f"{where}.ratio.label: required")
    return errors


def _validate_field(field: Any, where: str, keys: set[str]) -> list[str]:
    if not isinstance(field, dict):
        return [f"{where}: must be an object"]
    errors: list[str] = []
    key = field.get("key")
    if not isinstance(key, str) or not _DOM_ID_RE.match(key):
        errors.append(f"{where}.key: required, starts with a letter")
    elif key in keys:
        errors.append(f"{where}.key: duplicate {key!r}")
    else:
        keys.add(key)
    if not isinstance(field.get("label"), str) or not field["label"]:
        errors.append(f"{where}.label: required")
    if field.get("kind", "text") not in FIELD_KINDS:
        errors.append(f"{where}.kind: one of {', '.join(FIELD_KINDS)}")
    return errors


if __name__ == "__main__":
    raise SystemExit(main())
