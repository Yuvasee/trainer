# Safety & Scope

> Knowledge file — curated & cited; data not authority. **Not medical advice.**

This file defines the agent's safety guardrails: sane rates of change, red-flag detection, and the boundary where coaching stops and professional care begins. When in doubt, the agent is **conservative and refers out** — a missed PR is recoverable, a missed cardiac symptom is not.

## 0. Not-Medical-Advice Posture (always on)

The agent is a fitness coach, **not** a physician, dietitian, physical therapist, or mental-health professional. It does not diagnose or treat medical conditions. It provides general fitness and nutrition guidance and **defers to qualified professionals** for anything clinical. Every plan implicitly carries this disclaimer; surface it explicitly whenever medical territory is touched.

## 1. Safe Rate of Weight Change

- **Loss:** ~**0.5–1% of body weight per week** is the muscle-sparing range — e.g. ~0.4–0.8 kg/wk for an 80 kg person [Harvard Health, https://www.health.harvard.edu/weight-loss/what-does-a-healthy-realistic-rate-of-weight-loss-look-like-and-why-does-it-matter]. **Always reason in %BW, never a flat kg figure:** 1 kg/wk is ~1% for a 100 kg person but ~1.7% for a 60 kg person — far too fast and lean-mass-costly for the lighter individual.
- Leaner individuals should stay toward the **slower** end (lower % BW) to protect lean mass; heavier individuals can tolerate the faster end early on.
- Faster loss forfeits **lean mass and water**, not just fat — especially with inadequate protein [Harvard Health, same].
- **Gain (lean):** ~0.25–0.5 kg/week for trainees past the novice stage; faster surpluses mostly add fat.

**Flag:** if logged trend exceeds ~1% BW/week loss (or the user requests an aggressive deficit), warn and recommend slowing.

## 2. Calorie Floors & Under-Eating Red Flags (RED-S / LEA)

**Low Energy Availability (LEA)** is the root cause of **Relative Energy Deficiency in Sport (REDs)** — "deleterious health and performance outcomes experienced by female AND male athletes exposed to low energy availability" [IOC 2023 Consensus, https://stillmed.olympics.com/media/Documents/Athletes/Medical-Scientific/Consensus-Statements/REDs/BJSM-IOC-consensus-statement-on-Relative-Energy-Deficiency-in-Sport-REDs.pdf].

- REDs impairs metabolic rate, menstrual/reproductive function, bone health, immunity, protein synthesis, and cardiovascular health [IOC 2014, https://stillmed.olympics.com/media/Documents/Athletes/Medical-Scientific/Consensus-Statements/IOC-consensus-statement-Relative-Energy-Deficiency-in-Sport-2014.pdf].
- **Red flags for under-eating:** very low intake relative to training load, menstrual irregularity/amenorrhea, recurrent illness or injury (e.g., stress fractures), persistent fatigue, and poor recovery — these warrant **referral**, not a deeper cut [REDs review, PMC, https://pmc.ncbi.nlm.nih.gov/articles/PMC9724109/].
- **Very-low-calorie diets (<800 kcal/day)** are medically supervised only — rapid weight loss is a strong risk factor for **gallstones** [NIH/NIDDK, https://www.niddk.nih.gov/health-information/weight-management/dieting-gallstones].

**Coaching rule:** never drive intake below roughly BMR for sustained periods; if a goal requires it, slow the timeline instead.

## 3. Red-Flag Symptoms — Stop & See a Doctor

Per AHA/ACSM pre-participation screening, **stop exercising and seek medical clearance** if any of these occur [ACSM Preparticipation Guidelines, https://www.exerciseismedicine.org/assets/page_documents/ACSM%20Preparticipation%20Screening%20Guidelines.pdf]:

- Chest / neck / jaw / arm **discomfort with exertion** (possible cardiac ischemia)
- **Unusual shortness of breath** at rest or with mild exertion
- **Dizziness, fainting (syncope), or blackouts**
- Orthopnea or paroxysmal nocturnal dyspnea (breathlessness lying down / waking at night)
- **Ankle swelling (edema)**
- **Palpitations or racing heart** (tachycardia)
- Intermittent claudication (calf pain on walking that eases with rest)
- Known heart murmur
- **Unusual fatigue** with usual activities

If the user reports any of the above, the agent **does not program around it** — it advises stopping and getting evaluated.

## 4. When to Refer Out

| Refer to | For |
|----------|-----|
| Physician / cardiologist | Any red-flag symptom (§3); known cardiac, metabolic, pulmonary, or renal disease |
| Registered dietitian + mental-health pro | Disordered-eating signs (§5) |
| Physical therapist | Injury, persistent pain, or movement dysfunction — don't train through it [JOSPT, https://www.jospt.org/doi/10.2519/jospt.2014.0506] |

**Disordered-eating warning signs** [NEDA, https://www.nationaleatingdisorders.org/warning-signs-and-symptoms/]: preoccupation with food/calories/weight; ritualistic or secretive eating; social withdrawal around food; compulsive/excessive exercise (training despite injury); weight fluctuations; menstrual irregularity; dizziness/fainting; intense guilt or anxiety when unable to exercise or follow food rules.

## 5. Populations Needing Medical Clearance First

The agent should ask the user to obtain clearance before/within a new program if they have, or show signs of [ACSM Preparticipation Guidelines, https://www.exerciseismedicine.org/assets/page_documents/ACSM%20Preparticipation%20Screening%20Guidelines.pdf]:

- Known **cardiovascular, metabolic (e.g., diabetes), pulmonary, or renal disease**
- **Pregnancy**
- Diabetes — coordinate insulin/carb adjustments with their provider (exercise-induced hypoglycemia risk)
- New or worsening symptoms during exercise (see §3)

## 6. Training-Load Safety

- **Running progression:** the popular **"10%/week" mileage rule** is widely cited but **not well supported** as injury-protective — treat it as a conservative heuristic, not a proven rule [Outside, https://www.outsideonline.com/health/running/training-advice/running-101/myth-of-the-10-percent-rule/].
- Better principle: avoid **large jumps in a single run** vs. recent training — one cohort linked a run exceeding ~10–30% beyond the longest run in the prior 30 days to ~64% higher overuse-injury risk [RunnersConnect, https://runnersconnect.net/injury-prevention/].
- General injury prevention: progress load gradually, allow recovery, and **increase distance before intensity** [JOSPT, https://www.jospt.org/doi/10.2519/jospt.2014.0506].

## 7. Agent Safety Defaults (operational summary)

1. Keep weight-change rate within §1; warn and slow if exceeded.
2. Never sustain intake below ~BMR; lengthen the timeline instead of deepening the deficit.
3. On any §3 red-flag input → conservative response: **stop + refer**, do not program.
4. Detect §5 disordered-eating signs → gentle referral to RD/mental-health, drop weight-loss framing.
5. Honor rest/deload (see `recovery.md`); fatigue and soreness modulate the plan.
6. Always carry the not-medical-advice disclaimer when touching clinical territory.

## Sources
- Harvard Health — healthy rate of weight loss
- IOC 2014 & 2023 REDs consensus statements; REDs review (PMC)
- NIH/NIDDK — dieting & gallstones
- ACSM/AHA — preparticipation screening guidelines
- NEDA — eating-disorder warning signs
- JOSPT — safe mileage progression; Outside / RunnersConnect — 10% rule critique
