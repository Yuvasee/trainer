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

### Backing up the data home

`~/.trainer/` is the single copy of the user's durable state, so it's worth
keeping under version control as a **private, local git repo**:

```bash
git init ~/.trainer && git -C ~/.trainer add -A \
  && git -C ~/.trainer commit -m "Initial trainer data"
```

Conventions:
- **Local-only by default** — no remote is required; the `.git` directory is
  purely additive and never read by the tools. If the user wants off-machine
  durability, they can add a *private* remote themselves.
- **The tools never auto-commit.** History is captured by the append-only
  `log.jsonl` contract, not by git; committing is a manual, occasional habit
  (e.g. after a check-in or plan adaptation) so the user stays in control of
  what's snapshotted.
- **This repo stays data-free** — the backup repo lives at `~/.trainer/`, wholly
  separate from the skill's source tree.

---

## 2. Event log schema (`log.jsonl`)

One JSON object per line. Every event has a common envelope plus type-specific
fields. Validation lives in `tools/schema.py` (the single source of truth).

**Envelope (all events):**

| Field | Type | Notes |
|-------|------|-------|
| `ts` | string | ISO-8601 timestamp (e.g. `2026-06-09T05:41:00`). Defaults to now on append. |
| `type` | string | One of the 8 types below. |

**Event types** (✓ = required, ○ = optional; unknown fields are rejected).
Value-level rules (ranges, enums) are enforced after the type check:

| `type` | Fields |
|--------|--------|
| `weight` | `kg` ✓ float |
| `workout` | `kind` ✓ string *(normalized — see below)* · `duration_min` ✓ float *(elapsed/timer time — can be inflated when tracking wasn't stopped)* · `moving_min` ○ float *(device moving time — prefer for load)* · `distance_km` ○ float · `avg_hr` ○ int (25–250 bpm) · `kcal` ○ int (0–10000) · `notes` ○ string · `source` ○ string |
| `meal` | `kcal` ✓ float · `protein_g` ✓ float · `notes` ○ string · `estimated` ○ bool *(kcal/protein eyeballed, not measured)* |
| `sleep` | `hours` ✓ float · `quality` ○ int (1–5) · `score` ○ int (0–100, raw device sleep score) · `bedtime` ○ string (24h `HH:MM`) · `wake_time` ○ string (24h `HH:MM`) · `deep_min`/`rem_min`/`light_min`/`awake_min` ○ int (0–1440, device sleep-stage minutes) · `source` ○ string *(provenance, e.g. `garmin`)* |
| `steps` | `count` ✓ int · `source` ○ string |
| `recovery` | `soreness` ○ int (1–5) · `stress` ○ int (1–5, subjective) · `readiness` ○ int (0–100) · `hrv` ○ int (ms, 1–300) · `rhr` ○ int (bpm, 20–150) · `body_battery` ○ int (0–100) · `stress_avg` ○ int (0–100, Garmin all-day average stress) · `notes` ○ string · `source` ○ string — **at least one non-source field required** |
| `adherence` | `status` ✓ string (`on-plan` \| `over` \| `under`) · `notes` ○ string |
| `note` | `text` ✓ string |

**Workout `kind` normalization.** At log time `kind` is lower-cased and mapped
to a canonical vocabulary — `{strength, run, cycling, yoga, swim, mobility,
dance}` — via an alias map (`bike`→`cycling`, `calisthenics`→`strength`,
`core`→`strength`, `jog`→`run`). Unknown kinds are **accepted as-is** with a
stderr warning, so the vocabulary can grow without blocking a log. Historical
rows are stored verbatim; readers may normalize at read time.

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

**`import garmin FILE`** — ingest a Garmin Connect CSV export into `workout`
(Activities.csv: kind + duration + real start time), `sleep` (`hours`,
`quality`/`score`, `bedtime`/`wake_time`), `steps` (`count`), and `recovery`
events tagged `source: "garmin"`. Each daily-sleep row also emits a companion
`recovery` event carrying the overnight health columns (`hrv`, `rhr`,
`body_battery`), so nothing valuable in the export is dropped. Idempotent:
day-granular types skip any `(type, date)` already in the log (from *any*
source); recovery is field-aware (a manual soreness note doesn't block an
incoming hrv/readiness row — only same-metric overlap skips); workouts skip on
exact `(type, ts)` — two same-day sessions (e.g. a two-leg bike commute) both
import, but a *manually* logged twin of a Garmin activity is **not** detected
(different ts). After a successful import the source file is archived to
`<data home>/garmin/` (byte-identical re-archives are skipped; name collisions
get a numeric suffix). An unrecognized-header or invalid export fails loudly
(exit 2) and writes nothing (all-or-nothing).
```bash
python3 tools/cli.py log import garmin ~/Downloads/Activities.csv
```

**`garmin_sync.py` — daily API sync (optional).** Instead of manual CSV
exports, `tools/garmin_sync.py` pulls the last N days straight from Garmin
Connect's *unofficial* API (third-party `garminconnect` package — kept out of
`cli.py` so the core skill stays stdlib-only): sleep (hours/score/bedtime/
wake + deep/REM/light/awake stage minutes), steps, HRV, resting HR, Body
Battery, Training Readiness, all-day stress, and activities (with moving time,
distance, avg HR and calories — `duration_min` stays the timer time for
back-compat; `moving_min` is the honest load number). The all-day stress
average is emitted as its own `recovery` event so the per-field dedup lets it
land on days whose HRV row predates the field. Events flow through the same
`import_events` dedup gate as the CSV importer, so daily re-runs and
manual-log overlap are safe.
```bash
uv run --with garminconnect python3 tools/garmin_sync.py login   # one-time, MFA ok
uv run --with garminconnect python3 tools/garmin_sync.py sync [--days N] [--no-activities] [--dry-run]
uv run --with garminconnect python3 tools/garmin_sync.py backfill --since YYYY-MM-DD [--activities-since YYYY-MM-DD] [--dry-run]
```
`backfill` retro-fits history after a schema extension: days with no logged
event import normally, while existing garmin-sourced workout/sleep events that
predate a new field get a same-`ts` **correction** appended — a merged copy
carrying the new fields. The log stays append-only; `tools/report.py`
aggregation treats the last event with an identical `(type, ts)` as
superseding earlier workout/sleep copies (meals, recovery field-groups and
other legitimately-repeating timestamps are never collapsed). Idempotent:
once corrected, a re-run plans nothing. Pin `--activities-since` to the
device-handover date so pre-handover device activities don't duplicate their
manually logged twins.
Tokens cache in `<data home>/.garmin-tokens` (gitignore it in a data-home
backup repo) and auto-refresh, so `sync` runs headless — schedule it with
cron/launchd. Unattended-job resilience: per-endpoint fetch failures and
schema-invalid events warn + skip instead of aborting; `--dry-run` prints the
built events for shape verification. Caveat: the unofficial API breaks
occasionally (twice in 2026) — the CSV import above is the fallback.
> Verified against real exports (2026-07-12): Activities.csv plus daily-zoom
> Sleep and Steps reports all import (sleep's date column is named after the
> report zoom — the first column is used; not-worn days are all-`--` rows and
> are skipped). **Reports-page exports at a 1-year zoom are weekly
> aggregates** (`Avg *` sleep columns; steps rows 7 days apart) and are
> rejected with a hint to re-export at a daily zoom. Only the readiness
> export remains unverified — if a real export differs, correct the one
> mapping table in `tools/garmin.py` (`_GARMIN_METRICS`).

### 3.2 `metrics` — the numbers (Mifflin-St Jeor, EMA, rate, projection)

Subcommands: `targets` · `trend` · `rate` · `projection` · `tdee-observed` ·
`report` (all of them). "Current weight" resolves as `--weight` → latest logged
weigh-in → `profile.md`.

Parent flags (precede the subcommand): `--json`, `--window-days` (default 28,
used by `tdee-observed`), `--span-days`, and what-if overrides
`--weight --height --age --sex --activity --target --strategy --protein`
(plus `--log/--profile/--goals` path overrides).

```bash
python3 tools/cli.py metrics targets              # calorie + macro targets
python3 tools/cli.py metrics rate                 # observed rate + safety verdict
python3 tools/cli.py metrics projection           # time-to-goal from trend
python3 tools/cli.py metrics tdee-observed        # adaptive TDEE from real intake vs trend
python3 tools/cli.py metrics report --json        # everything, as JSON
# what-if without touching files:
python3 tools/cli.py metrics --weight 80 --activity active --strategy cut targets
```

**`tdee-observed`** — the *adaptive* TDEE: over a trailing `--window-days`
window (default 28, clamped to available data) it computes
`mean(daily kcal on meal-logged days) − (Δ weight-trend kg / days × 7700)`, then
a suggested calorie target (`observed TDEE × strategy multiplier`). It reports
the formula (Mifflin) TDEE alongside it and the delta. Requires **≥ 10
meal-logged days** in the window and a weight trend at both ends; otherwise it
**refuses** (exit 2) with a message naming what's missing, rather than guessing
from sparse data. `--json` returns the full structured result. Use it at
check-ins / plan adaptation to correct a formula TDEE that has drifted from
reality.

### 3.3 `report` — weekly rollups + the daily nudge

```bash
python3 tools/cli.py report rollup --weeks 4   # weekly history summary table
python3 tools/cli.py report nudge              # compute today's "what now?" to stdout
python3 tools/cli.py report today              # same, but (over)writes ~/.trainer/today.md
```

`rollup` reports per-week meal-day coverage and, when a full week has fewer than
4 meal-logged days (meal ∪ adherence events), flags it "too sparse to correlate
with weight trend" instead of silently trusting the intake numbers.
`nudge`/`today` surface the latest `readiness`: below 40 they lead with a
back-off recommendation (recovery overrides training load).

Flags: `--json`, `--as-of YYYY-MM-DD` (default today), `--span-days`.

### 3.4 `dashboard` — the local HTML dashboard

```bash
python3 tools/cli.py dashboard [--out PATH] [--as-of YYYY-MM-DD]
```

Generates `~/.trainer/dashboard.html` — one self-contained offline page (no
server, no network, both themes) visualizing everything in the log: weight
bars + EMA trend + goal line, sleep-stage stacks + a bedtime strip with the
23:30–00:00 target band, recovery minis (HRV, resting HR, all-day stress,
Body Battery, readiness), weekly training minutes stacked by canonical kind,
daily steps, nutrition vs computed targets, and the day's nudge flags. A
range toggle switches "весь период" / "последний месяц"; every chart has a
hover tooltip and a table view. All numbers are computed in Python via
`tools/report.py`/`tools/metrics.py` (corrections superseded, kinds folded,
moving-time preferred) — the page's JS only draws. The daily launchd job
regenerates the file after the Garmin sync, so "refreshing" is just reloading
it in the browser. Template: `tools/dashboard_template.html` (palette
validated for both themes, incl. CVD checks).

### 3.5 Module map

| Module | Role |
|--------|------|
| `tools/schema.py` | Event types + validation (ranges/enums), workout-kind vocabulary — the single source of truth. |
| `tools/log.py` | Append-only writes, typed queries, ts-sorted reads, Garmin import. |
| `tools/garmin.py` | Pure Garmin-CSV → validated events parser (mapping table + duration/score parsers). |
| `tools/metrics.py` | BMR/TDEE, calorie/macro targets, EMA trend, rate + safety, projection. |
| `tools/report.py` | Weekly rollups, history summary, daily-nudge composition. |
| `tools/dashboard.py` | Payload builder + writer for the static HTML dashboard (`dashboard_template.html`). |
| `tools/paths.py` | Resolves `~/.trainer/` (or `$TRAINER_HOME`) and seeds it. |
| `tools/cli.py` | Single dispatcher (`log`/`metrics`/`report`/`dashboard`/`init`). |

---

## 4. Design invariants

- **Mechanical computation** — the model orchestrates and explains; the tools
  compute. No mental math.
- **Append-only history** — `log.jsonl` is never rewritten; corrections are new
  events. Reads are ts-sorted.
- **State outside the prompt** — durable facts live in `~/.trainer/`, not chat.
- **Tools are source of truth** — when prose (e.g. `plan.md`) and a tool disagree,
  the tool wins; encode the intended value in `goals.md` (e.g. protein target).
