# Routine: Daily Nudge

The stubbed proactive routine. On a daily cadence the agent reviews the user's
durable state, recomputes metrics with the tools, and writes a fresh
"what now?" nudge to `~/.trainer/today.md`. **MVP delivers nothing externally** —
there is no email/push/Slack. The artifact is the regenerated file; the user (or
a later scheduler) reads it.

This file defines *what the routine does and when*; the math and rendering live
in `tools/report.py` (the routine is orchestration, not calculation). Run the CLI
from this skill's directory (the dir holding `SKILL.md`), or by its absolute path.

## Trigger

- **Cadence:** once per day (target: early morning, before the first session).
- **MVP:** invoked manually / on session start — there is no live scheduler yet.
  See "Wiring real delivery" below for how to make it fire automatically.
- **Idempotent:** safe to run repeatedly. `~/.trainer/today.md` is generated
  output and is fully overwritten each run; running twice in a day just refreshes it.

## Steps

1. **Read state.** Confirm `~/.trainer/profile.md` + `~/.trainer/goals.md` exist
   and are onboarded (a non-empty `Onboarded on`). If not onboarded, the nudge
   degrades gracefully (see step 4) — it does **not** invent data; instead it
   surfaces "run onboarding" as the next action.
2. **Recompute + write** in one call:
   ```bash
   python3 tools/cli.py report today
   ```
   `today` is the alias for `nudge --write`: it loads profile/goals + recent
   `log.jsonl`, reuses the EMA trend / rate-check / projection from
   `tools/metrics.py`, composes a `DailyNudge`, and writes the rendered markdown
   to `~/.trainer/today.md` (override the path with `--out`, pin the date with
   `--as-of YYYY-MM-DD`).
3. **(Optional) weekly context.** On the first run of an ISO week, also refresh
   the rollup for history compaction so the agent never re-reads the full log:
   ```bash
   python3 tools/cli.py report rollup --weeks 8
   ```
4. **Graceful degradation.** `load_and_build_nudge` never raises on missing data:
   absent profile/goals/log are recorded as `missing` and the nudge still emits a
   best-effort headline (e.g. "log a weight" or "complete onboarding"). The
   routine must not fabricate profile/goals/log entries to fill gaps.
5. **No external send.** The routine stops after writing the file. It does not
   email, push, or post anywhere in the MVP.

## Output contract

- Writes only `~/.trainer/today.md` (generated; never hand-edited — see CLAUDE.md
  data contracts).
- Does **not** write events — `log.jsonl` is append-only and only `cli.py log`
  appends to it. The routine is read-only over history.
- Does **not** edit `profile.md` / `goals.md` / `plan.md`; those change through the
  intake flow, not this routine.

## How the agent uses it

When the user asks "what should I do now?", prefer the freshly generated
`~/.trainer/today.md` (or re-run step 2 first if state changed since it was written),
then explain it per SKILL.md's "what now?" format (one concrete action + why +
what to watch for).

## Wiring real delivery (post-MVP, deferred)

The delivery channel is intentionally deferred. To make this routine proactive
later, keep steps 1–4 unchanged and add a final delivery step:

- **Scheduler:** register the command on a daily timer — Claude Code `/schedule`,
  a cron entry, or a launchd/systemd timer running `python3 tools/cli.py report
  today` from the skill directory.
- **Delivery:** after the file is written, read `~/.trainer/today.md` and send it via
  email/push/Slack webhook. This is the only new side effect; the compute path
  stays identical, so the MVP file output remains the source of truth.
