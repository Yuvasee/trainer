# Intake & Interview Flow

> A **reusable, re-runnable** interview the trainer agent invokes — not a
> one-time onboarding wizard. Run it for **(a) first-time onboarding**,
> **(b) re-assessment** when something material changes, and **(c) periodic
> check-ins**. It is idempotent: it skips already-known fields, supports partial
> updates, and always confirms before overwriting durable state.

## When to run this flow

> **Onboarding starts with `init`.** Before the first interview, run
> `python3 tools/cli.py init` (from this skill's directory) to create the data
> home `~/.trainer/` and seed `profile.md` / `goals.md` / `plan.md` from the
> bundled templates. The interview then writes those files in place; nothing is
> stored in the repo. Override the location with `$TRAINER_HOME`.

| Mode | Trigger | Scope |
|------|---------|-------|
| **Onboard** | `profile.md` / `goals.md` are mostly empty (no `Onboarded on`). | `cli.py init`, then full profile + goals, then generate `plan.md` + first `today.md`. |
| **Re-assess** | A material change is reported or detected (see triggers below). | Only the affected section(s); confirm + rewrite the changed fields. |
| **Check-in** | Periodic (≈ every 1–2 weeks) or when the user asks "how am I doing?". | Light: confirm a few lifestyle/adherence fields, refresh goals review date. |

### Auto-suggest a re-interview when
- **Goal/strategy drift:** user states a new target weight/shape, or `cli.py metrics rate` flags the observed rate as unsafe or stalled for ≥ 2 weeks.
- **Context change:** new injury/limitation, equipment or training-environment change, schedule change, dietary change.
- **Staleness:** `goals.md` `Last reviewed` or `profile.md` `Last re-assessed` is > 4 weeks old.
- **Big body change:** logged weight has moved a lot vs the profile `Current weight`.
- Never silently rewrite durable state — *suggest* the re-interview and ask before changing fields.

## Operating rules (all modes)

1. **Read before asking.** Load `~/.trainer/profile.md` and `~/.trainer/goals.md` first (run `cli.py init` if the data home doesn't exist yet). Treat any non-empty field as *known* — do not re-ask it; at most confirm it during re-assess/check-in.
2. **Idempotent / partial.** Ask only for empty or changed fields. The user may answer "skip" or "later" — leave the field empty (empty = "not yet known").
3. **One thing at a time, plain language.** Short, conversational questions. Don't dump the whole form. Offer the allowed choices for enum fields (below).
4. **Confirm before overwrite.** Never overwrite a non-empty durable field without showing old → new and getting a yes.
5. **Write through the data contract.** Edit `~/.trainer/profile.md` / `~/.trainer/goals.md` using the **exact bullet keys** below — the Python tools parse `- Key: value` lines, so wording matters. Also append a `weight` event to `~/.trainer/log.jsonl` (via `cli.py log`) when a current weight is captured, so the trend tools see it.
6. **Don't calculate in your head.** After writing fields, call the tools (`cli.py metrics`, `cli.py report`) for any numbers — targets, rate checks, projections.
7. **Safety first.** If an answer trips a `knowledge/safety.md` trigger (red-flag symptom, disordered-eating signal, unsafe target rate), stop the data-gathering and follow the safety posture before continuing. Keep the "not medical advice" stance.

## Graceful degradation — function before the profile is complete

The agent must be useful even with a half-empty profile. Priority order for the
**next most valuable missing datum**:

1. `Current weight (kg)` + `Height (cm)` + `Age` + `Sex` + `Activity level` → unlocks BMR/TDEE & calorie/macro targets (`cli.py metrics targets`).
2. `Target weight (kg)` + `Strategy` → unlocks rate-check + projection ("what now?").
3. `Training environment` + `Equipment available` + `Injuries / limitations` → unlocks a concrete training week in `plan.md`.
4. Everything else (steps, sleep, stress, preferences) → refines, not blocks.

If a field needed for a requested answer is missing, ask for *that one field*
inline, compute, and continue — don't force a full interview.

## Field reference — write these exact keys

These keys must match what the tools parse. Parsing is tolerant (case-insensitive,
parenthetical hints like `(cm)` are dropped), but **keep the template wording**.

### `~/.trainer/profile.md`
```
## Identity & body
- Name:
- Age:                       # number (years)
- Sex:                       # male | female  (aliases: m/f/man/woman ok)
- Height (cm):               # number
- Current weight (kg):       # number — ALSO append a `weight` event to log.jsonl
- Body-fat estimate (%):     # number, optional

## Activity & training context
- Activity level (sedentary / light / moderate / active / very active):
                             # one of those 5 words (→ metrics activity factor)
- Training environment (home / gym / mixed):
- Equipment available:       # free text
- Current weekly activity (sessions/types):
- Running/cardio background:
- Injuries / limitations:    # free text — drives safe substitutions

## Lifestyle
- Typical sleep (hours):
- Typical daily steps:
- Stress level (1-5):
- Dietary preferences / restrictions:

## Metadata
- Onboarded on:              # YYYY-MM-DD, set once on first onboarding
- Last re-assessed:          # YYYY-MM-DD, update every run that changes a field
```

### `~/.trainer/goals.md`
```
## Primary goal
- Target weight (kg):        # number → metrics projection/rate target
- Target shape / composition:
- Target date (optional):

## Approach (set/confirmed with agent)
- Strategy (cut / recomp / lean-bulk):   # cut | recomp | lean-bulk
                                         # (maintain/maintenance → recomp)
- Target rate of change (kg/week):       # safety-checked by metrics tool
- Priority (fat loss / strength / endurance / general health):

## Constraints & preferences
- Time available per week:
- Hard constraints (schedule, equipment, dietary):
- Non-negotiables / things to avoid:

## Metadata
- Set on:                    # YYYY-MM-DD, set once
- Last reviewed:             # YYYY-MM-DD, update every goals touch
```

Allowed enum values (offer these as choices):
- **Sex:** male, female.
- **Activity level:** sedentary, light, moderate, active, very active.
- **Training environment:** home, gym, mixed.
- **Strategy:** cut, recomp, lean-bulk.

## Question sets

### A. Profile set (Onboard; subset on re-assess)
1. Name? (optional)
2. Age, sex, height? *(needed for BMR)*
3. Current weight? *(write field + append `weight` log event)*
4. Body-fat estimate, if known? (optional)
5. Activity level — pick one of the five? *(needed for TDEE)*
6. Training environment + equipment available?
7. Current weekly activity (how many sessions, what types) + running/cardio background?
8. Any injuries or limitations the plan must respect? *(safety-relevant)*
9. Typical sleep hours, daily steps, stress (1–5)?
10. Dietary preferences or restrictions?

### B. Goals set (Onboard + whenever goals change)
1. Target weight, and what "shape" you're after? Optional target date?
2. Strategy — cut, recomp, or lean-bulk? (explain briefly; or recommend one from profile + `knowledge/nutrition.md §7`).
3. Target rate of change (kg/week)? *(then run `cli.py metrics rate` / safety check; flag if unsafe per `knowledge/safety.md §1`).*
4. Priority — fat loss / strength / endurance / general health?
5. Time available per week, hard constraints, and non-negotiables?

### C. Periodic check-in set (light)
1. Quick confirm: still cutting/recomp/bulking toward <target>? (yes/adjust)
2. Anything changed — injuries, equipment, schedule, diet, stress/sleep?
3. Capture a fresh `Current weight` if available (write field + `weight` log event).
4. Bump `Last reviewed` / `Last re-assessed` dates; suggest re-assess if a trigger fired.

> Lightweight check-in logging (append via `cli.py log`, not profile/goals fields):
> a Garmin/Whoop **readiness** score → `recovery` event `readiness` (0–100) — or
> `log import garmin <file>` for a batch; how nutrition went without a full
> breakdown → an `adherence` event (`status` on-plan/over/under). These feed the
> nudge/rollup (low readiness → back-off; enough coverage → trust intake).

## Writing answers — procedure

For each captured answer:
1. If the target field is **empty** → write it.
2. If **non-empty and unchanged** → leave it.
3. If **non-empty and the user changed it** → show `old → new`, confirm, then overwrite.
4. After capturing a `Current weight`, append a `weight` event:
   `python3 tools/cli.py log add weight --set kg=<value>` so the trend tools see it.
5. Update metadata dates (`Onboarded on` once; `Last re-assessed` / `Last reviewed` / `Set on` as appropriate, `YYYY-MM-DD`).

## Log event schema (for reference)

`~/.trainer/log.jsonl` events the agent may append during/after intake (via `cli.py log`):
`weight {kg}`, `workout {kind, duration_min, notes}`, `meal {kcal, protein_g, notes}`,
`sleep {hours, quality}`, `steps {count}`, `recovery {soreness, stress, notes}`,
`note {text}`. The log is **append-only** — never rewrite history.

## After the interview

1. Run `cli.py metrics` (targets/rate/projection) on the now-current profile + goals.
2. (Re)generate `~/.trainer/plan.md` from profile + goals + `knowledge/` (nutrition targets, training week respecting equipment/injuries), and append an entry to its **Adaptation log** explaining why.
3. Run `cli.py report today` to refresh `~/.trainer/today.md`.
4. Give the user one concrete "what now?" action with its justification.
