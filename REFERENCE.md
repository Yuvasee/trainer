# Reference — tools & data schema

Full reference for the trainer's **stored data** and its **deterministic tools**.
For *how the agent behaves*, see `.claude/skills/trainer/SKILL.md`; this document
is the mechanical contract underneath it.

- **Data home:** `~/.trainer/` by default, overridable with `$TRAINER_HOME`.
- **Tools:** Python 3, no third-party dependencies. Run from the skill directory
  (`.claude/skills/trainer/`) or by absolute path to `tools/cli.py`.
- **Invariant:** the model never computes numbers; every figure comes from these
  tools. `log.jsonl` is append-only — corrections are new events, never rewrites.

> Examples below use `python3` (the portable interpreter name; macOS and most
> distros ship `python3`, not `python`). All commands are run from
> `.claude/skills/trainer/`.

---

## 1. Stored data (`~/.trainer/`)

| File | Kind | Purpose |
|------|------|---------|
| `profile.md` | markdown, agent-edited | Durable facts about the user (identity, body, training context, lifestyle). |
| `goals.md` | markdown, agent-edited | What the user is working toward; drives metrics targets. |
| `plan.md` | markdown, agent-edited | The living training + nutrition plan, with an adaptation log. |
| `log.jsonl` | append-only JSONL | The event history — the source of truth for all metrics. |
| `today.md` | generated, do-not-edit | The daily "what now?" nudge; overwritten by `report today`. |

`profile.md` / `goals.md` are parsed by the tools for a small set of keyed
fields (one `- Key: value` line each); free text and comments are ignored.

**`profile.md` fields read by tools:** `Age`, `Sex` (male/female + aliases),
`Height (cm)`, `Current weight (kg)`, `Activity level`
(sedentary / light / moderate / active / very active).
**`goals.md` fields read by tools:** `Target weight (kg)`,
`Strategy` (cut / recomp / lean-bulk), `Target rate of change (kg/week)`,
`Protein target (g/day)` *(optional — overrides the computed default)*.

---

## 2. Event log schema (`log.jsonl`)

One JSON object per line. Every event has a common envelope plus type-specific
fields. Validation lives in `tools/schema.py` (the single source of truth).

**Envelope (all events):**

| Field | Type | Notes |
|-------|------|-------|
| `ts` | string | ISO-8601 timestamp (e.g. `2026-06-09T05:41:00`). Defaults to now on append. |
| `type` | string | One of the 7 types below. |

**Event types** (✓ = required, ○ = optional; unknown fields are rejected):

| `type` | Fields |
|--------|--------|
| `weight` | `kg` ✓ float |
| `workout` | `kind` ✓ string · `duration_min` ✓ float · `notes` ○ string |
| `meal` | `kcal` ✓ float · `protein_g` ✓ float · `notes` ○ string |
| `sleep` | `hours` ✓ float · `quality` ○ int |
| `steps` | `count` ✓ int |
| `recovery` | `soreness` ○ int · `stress` ○ int · `notes` ○ string — **at least one required** |
| `note` | `text` ✓ string |

Example lines:

```json
{"ts": "2026-06-09T05:41:00", "type": "weight", "kg": 98}
{"ts": "2026-06-07T07:13:54", "type": "workout", "kind": "strength", "duration_min": 30, "notes": "Full-body A"}
{"ts": "2026-06-08T10:40:51", "type": "recovery", "stress": 4, "notes": "2nd short night"}
```

Reads are returned **oldest-first by `ts`** regardless of write order, so
back-dated entries don't corrupt trends.

---

## 3. Tools (CLI)

All four tools are dispatched through one launcher, `tools/cli.py`:

```bash
python3 tools/cli.py <log|metrics|report|init> ...
```

`init` creates `~/.trainer/` and seeds any missing files from `templates/`
(never overwrites existing data).

### 3.1 `log` — record & query history

Parent flag `--path/--log FILE` (precedes the subcommand) overrides the log path;
default `~/.trainer/log.jsonl` or `$TRAINER_LOG_PATH`.

```bash
# append one event (one --set per field; values parsed as JSON, else string)
python3 tools/cli.py log add weight   --set kg=82.4
python3 tools/cli.py log add sleep    --set hours=7 --set quality=3
python3 tools/cli.py log add recovery --set soreness=2 --set notes="legs tired"
python3 tools/cli.py log add weight   --set kg=82 --ts 2026-06-08T07:00:00   # back-date

# query
python3 tools/cli.py log list --type weight --since 2026-06-01 --until 2026-06-09
```

### 3.2 `metrics` — the numbers (Mifflin-St Jeor, EMA, rate, projection)

Subcommands: `targets` · `trend` · `rate` · `projection` · `report` (all of them).
"Current weight" resolves as `--weight` → latest logged weigh-in → `profile.md`.

Parent flags (precede the subcommand): `--json`, and what-if overrides
`--weight --height --age --sex --activity --target --strategy --protein`
(plus `--log/--profile/--goals` path overrides).

```bash
python3 tools/cli.py metrics targets              # calorie + macro targets
python3 tools/cli.py metrics rate                 # observed rate + safety verdict
python3 tools/cli.py metrics projection           # time-to-goal from trend
python3 tools/cli.py metrics report --json        # everything, as JSON
# what-if without touching files:
python3 tools/cli.py metrics --weight 80 --activity active --strategy cut targets
```

### 3.3 `report` — weekly rollups + the daily nudge

```bash
python3 tools/cli.py report rollup --weeks 4   # weekly history summary table
python3 tools/cli.py report nudge              # compute today's "what now?" to stdout
python3 tools/cli.py report today              # same, but (over)writes ~/.trainer/today.md
```

Flags: `--json`, `--as-of YYYY-MM-DD` (default today), `--span-days`.

### 3.4 Module map

| Module | Role |
|--------|------|
| `tools/schema.py` | Event types + validation — the single source of truth. |
| `tools/log.py` | Append-only writes, typed queries, ts-sorted reads. |
| `tools/metrics.py` | BMR/TDEE, calorie/macro targets, EMA trend, rate + safety, projection. |
| `tools/report.py` | Weekly rollups, history summary, daily-nudge composition. |
| `tools/paths.py` | Resolves `~/.trainer/` (or `$TRAINER_HOME`) and seeds it. |
| `tools/cli.py` | Single dispatcher (`log`/`metrics`/`report`/`init`). |

---

## 4. Design invariants

- **Mechanical computation** — the model orchestrates and explains; the tools
  compute. No mental math.
- **Append-only history** — `log.jsonl` is never rewritten; corrections are new
  events. Reads are ts-sorted.
- **State outside the prompt** — durable facts live in `~/.trainer/`, not chat.
- **Tools are source of truth** — when prose (e.g. `plan.md`) and a tool disagree,
  the tool wins; encode the intended value in `goals.md` (e.g. protein target).
