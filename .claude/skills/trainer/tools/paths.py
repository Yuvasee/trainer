"""Central data-home resolver for the trainer agent.

All durable user state (profile, goals, plan, the append-only log, and the
generated daily nudge) lives under a single *data home* directory so the skill
package itself ships data-free and works identically from any working directory
or agent. The default home is ``~/.trainer``; set ``$TRAINER_HOME`` to relocate
it.

Resolution happens at **call time** (the environment is read on every call) so
tests can point the whole tree at a temporary directory with
``monkeypatch.setenv("TRAINER_HOME", ...)`` and have every helper follow.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_HOME = "TRAINER_HOME"

LOG_FILENAME = "log.jsonl"
PROFILE_FILENAME = "profile.md"
GOALS_FILENAME = "goals.md"
PLAN_FILENAME = "plan.md"
TODAY_FILENAME = "today.md"


def data_home() -> Path:
    """Resolve the data-home directory: ``$TRAINER_HOME`` or ``~/.trainer``.

    Read fresh on every call and expanded (``~`` and env vars), so changing the
    environment mid-process — as tests do — takes effect immediately.
    """
    raw = os.environ.get(ENV_HOME)
    base = Path(raw) if raw else Path.home() / ".trainer"
    return base.expanduser()


def log_path() -> Path:
    """Path to the append-only event log under the data home."""
    return data_home() / LOG_FILENAME


def profile_path() -> Path:
    """Path to ``profile.md`` under the data home."""
    return data_home() / PROFILE_FILENAME


def goals_path() -> Path:
    """Path to ``goals.md`` under the data home."""
    return data_home() / GOALS_FILENAME


def plan_path() -> Path:
    """Path to ``plan.md`` under the data home."""
    return data_home() / PLAN_FILENAME


def today_path() -> Path:
    """Path to the generated ``today.md`` under the data home."""
    return data_home() / TODAY_FILENAME


def ensure_home() -> Path:
    """Create the data-home directory if absent and return it."""
    home = data_home()
    home.mkdir(parents=True, exist_ok=True)
    return home
