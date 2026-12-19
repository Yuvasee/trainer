"""Single dispatcher for the trainer tools — works from any cwd, any agent.

This is the one command the agent (or a human) invokes; it forwards to the
subtools' ``main()`` so paths and flags behave identically no matter where it
runs. Because the tools use absolute ``import tools.*`` imports, the bootstrap
below puts the skill directory on ``sys.path`` first, so running the file
directly (``python3 tools/cli.py ...``) resolves the package without an install
step.

Subcommands:
  cli.py log ...       -> tools.log.main
  cli.py metrics ...   -> tools.metrics.main
  cli.py report ...    -> tools.report.main
  cli.py dashboard ... -> tools.dashboard.main (static HTML dashboard)
  cli.py workout-page ... -> tools.workout_page.main (phone workout sheet)
  cli.py db ...        -> tools.log_index.main (SQL over the log via SQLite index)
  cli.py init          -> create ~/.trainer and seed missing files from templates/
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    # Direct-file execution: make `import tools.*` resolve against the skill dir
    # (the parent of this file's directory), which holds the `tools` package.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import shutil  # noqa: E402

import tools.dashboard as dashboard_tool  # noqa: E402
import tools.log as log_tool  # noqa: E402
import tools.log_index as log_index_tool  # noqa: E402
import tools.metrics as metrics_tool  # noqa: E402
import tools.report as report_tool  # noqa: E402
import tools.workout_page as workout_page_tool  # noqa: E402
from tools.paths import (  # noqa: E402
    LOG_FILENAME,
    ensure_home,
    goals_path,
    log_path,
    plan_path,
    profile_path,
)

# templates/ sits next to the tools/ package inside the skill directory.
TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

USAGE = (
    "usage: cli.py <log|db|metrics|report|dashboard|workout-page|init> ...\n"
    "  log ...       append/query the event log\n"
    "  db ...        SQL over the log: query SQL | schema | info | reindex\n"
    "  metrics ...   targets/trend/rate/projection/report\n"
    "  report ...    rollup/nudge/today\n"
    "  dashboard ... generate the local HTML dashboard\n"
    "  workout-page SESSION.json  render the phone workout sheet\n"
    "  init          create ~/.trainer and seed missing files from templates"
)


def main(argv: list[str] | None = None) -> int:
    """Dispatch ``argv[0]`` to the matching subtool (or run ``init``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(USAGE, file=sys.stderr)
        return 2
    command, rest = args[0], args[1:]
    if command == "log":
        return log_tool.main(rest)
    if command == "db":
        return log_index_tool.main(rest)
    if command == "metrics":
        return metrics_tool.main(rest)
    if command == "report":
        return report_tool.main(rest)
    if command == "dashboard":
        return dashboard_tool.main(rest)
    if command == "workout-page":
        return workout_page_tool.main(rest)
    if command == "init":
        return _cmd_init()
    print(f"error: unknown command {command!r}\n{USAGE}", file=sys.stderr)
    return 2


def _cmd_init() -> int:
    """Create ~/.trainer and copy any missing template; never overwrite user data."""
    home = ensure_home()
    created: list[str] = []
    for src_name, dest in (
        ("profile.md", profile_path()),
        ("goals.md", goals_path()),
        ("plan.md", plan_path()),
    ):
        if dest.exists():
            continue
        src = TEMPLATES_DIR / src_name
        if not src.exists():
            print(f"warning: missing template {src}", file=sys.stderr)
            continue
        shutil.copyfile(src, dest)
        created.append(dest.name)

    log_file = log_path()
    if not log_file.exists():
        log_file.touch()
        created.append(LOG_FILENAME)

    print(f"data home: {home}")
    if created:
        print("created: " + ", ".join(created))
    else:
        print("nothing to create — all files already present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
