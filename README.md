# trainer

A personal **fitness & lifestyle coaching agent** that holds an accounting of your
training, nutrition, weight, sleep, steps, recovery and stress — and at any time
tells you **what to do right now** to reach a target weight and shape, justified
by your own logged history.

It is not a standalone app. It's a coaching **harness layered on top of
[Claude Code](https://claude.com/claude-code)**: Claude Code is the agent loop;
this repo supplies the four things a good agent needs around that loop —
**instructions**, **knowledge**, **deterministic tools**, and **durable memory**.

> **Not medical advice.** This is a fitness coach, not a clinician. It defers to
> qualified professionals for anything clinical and stops on red-flag symptoms.

---

## How it works

```
              you ── "what should I do today?" / "logged 7h sleep" ──┐
                                                                     ▼
 ┌──────────────────────── Claude Code (the agent loop) ───────────────────────┐
 │                                                                              │
 │  INSTRUCTIONS (the behavior)            KNOWLEDGE (cited, load-on-demand)     │
 │   .claude/skills/trainer/SKILL.md        knowledge/INDEX.md → training.md     │
 │   .claude/skills/trainer/intake.md       nutrition.md recovery.md safety.md   │
 │   CLAUDE.md  (router → SKILL.md)                                              │
 │                                                                              │
 │  MEMORY (durable state, in git)         TOOLS (deterministic Python)          │
 │   data/profile.md  goals.md  plan.md     tools/schema.py  (event types)       │
 │   data/log.jsonl   (append-only)         tools/log.py     (append + query)    │
 │   data/today.md    (generated)           tools/metrics.py (BMR/TDEE/macros/    │
 │                                           trend/rate/projection)              │
 │  routines/daily_nudge.md (scheduled,     tools/report.py  (rollups + nudge)    │
 │   stubbed — writes today.md, no send)                                         │
 └──────────────────────────────────────────────────────────────────────────────┘
```

**Design principles**

- **Mechanical computation, not model guessing.** Every number (calories, macros,
  BMR/TDEE, weight trend, rate-of-change, projection) comes from tested Python —
  the model never does arithmetic.
- **State in files, not in chat.** Everything the agent "remembers" lives in
  `data/` as git-tracked files, so it survives across sessions.
- **Append-only history.** Corrections are new events; `log.jsonl` is never
  rewritten (enforced in code).
- **Progressive disclosure.** The agent reads a compact knowledge index and opens
  only the relevant cited reference just-in-time.
- **Advisory autonomy.** It coaches and proposes; you act.

---

## Quick start

1. **Open this repo in Claude Code.** The `trainer` skill auto-activates when you
   talk about training, food, weight, sleep, etc.
2. **Onboard.** Say something like *"let's set up"* — the agent runs the intake
   interview (`.claude/skills/trainer/intake.md`) and fills `data/profile.md` and
   `data/goals.md`.
3. **Use it.** Log things (*"logged a 6 km easy run"*, *"weighed 82.4 today"*) and
   ask *"what should I do now?"* — it reads your history, computes with the tools,
   and gives one concrete next action with the reasoning.

The data files ship as **empty templates**; they fill in as you use the agent.

---

## The tools (CLI)

The tools are the agent's hands, but they're plain CLIs you can run yourself.
Run from the repo root with Python 3.11+:

```bash
# log an event (append-only, schema-validated)
python3 -m tools.log add weight --set kg=82.4
python3 -m tools.log add sleep  --set hours=7
python3 -m tools.log list --type weight --since 2026-06-01

# the numbers (Mifflin-St Jeor, EMA trend, safe-rate verdict, projection)
python3 -m tools.metrics --weight 80 --height 180 --age 30 --sex m \
    --activity active --target 75 --strategy cut targets
python3 -m tools.metrics rate          # observed rate of change + safety verdict
python3 -m tools.metrics projection    # time-to-goal from current trend

# reporting
python3 -m tools.report rollup --weeks 4   # weekly history summary
python3 -m tools.report today              # (re)generate data/today.md
```

Event types and fields are defined in `tools/schema.py` (the single source of
truth): `weight`, `workout`, `meal`, `sleep`, `steps`, `recovery`, `note`.

---

## Knowledge base

`knowledge/` holds cited reference files the agent loads on demand:

| File | Covers |
|------|--------|
| `training.md`  | progressive overload, RPE/RIR, volume, splits, deloads, cardio, concurrent training |
| `nutrition.md` | energy balance, BMR/TDEE, calorie/macro/protein targets, cut/recomp/lean-bulk |
| `recovery.md`  | sleep, recovery markers, overtraining, stress, steps/NEAT |
| `safety.md`    | safe rate of change, RED-S/under-eating, red-flag symptoms, refer-out boundaries |
| `INDEX.md`     | compact map for progressive disclosure |

Knowledge supplies the *why* and reference ranges; the numbers still come from the
tools.

---

## Development

```bash
python3 -m pytest tools/tests   # 86 tests
ruff check tools
pyright tools
```

No runtime dependencies; dev tooling (pytest, ruff, pyright) is in
`pyproject.toml` under `optional-dependencies.dev`.

---

## Status & non-goals (MVP)

Working: onboarding, logging, the metrics/reporting engine, the coaching contract,
and a stubbed daily-nudge routine.

Deliberately **out of scope** for this version: external nudge delivery
(email/push), any server/API/database, and wearable integrations (Apple Health,
Strava). Logging is manual. The proactive routine writes `data/today.md` only — it
does not send anything.
