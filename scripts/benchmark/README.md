# FYR-194 — benchmark harness (T-08 step 2)

Runs every shortlisted model over the two tasks **separately** — Polish correction against
the golden set, and TELC B1·B2 writing-rubric grading — and renders the comparison table
Alex reads to make the FYR-195 decision (which model corrects, which model grades, and the
fallback for each).

**Status: built and tested offline, not yet run.** There is no `OLLAMA_API_KEY` in the
build environment (human-gated, FYR-185/FYR-186), so no model has been called and no
results exist. Everything below is one command away once the key is in place. Nothing in
this repo contains benchmark results; if you find a `data/benchmark/` directory it is from
your own run.

---

## What Alex runs

All commands from the repo root, with `OLLAMA_API_KEY` set (or in the `.env` that
`config.toml → [secrets] env_path` points at).

```bash
# 0. Confirm the model ids. Two of the four shortlist ids are inferred from T-04's
#    website tags rather than verified against the endpoint — this prints the shortlist
#    and then the ids /v1/models actually serves. Fix data/models.toml if they differ.
.venv/bin/python -m scripts.benchmark --list-models

# 1. Dry run. Builds every prompt, prints the plan and the first prompt, makes NO API
#    calls and spends nothing. Do this first, every time.
.venv/bin/python -m scripts.benchmark --dry-run \
    --samples data/telc/writing_samples.jsonl

# 2. Smoke run — 3 golden records x 4 models = 12 calls, a couple of minutes.
#    Confirms the ids resolve, the key works and the models can emit the JSON.
.venv/bin/python -m scripts.benchmark --task correction --limit 3

# 3. The real correction run — the whole golden set x the shortlist.
.venv/bin/python -m scripts.benchmark --task correction --delay 2

# 4. The real grading run. Needs writing scripts (see "The grading ground truth" below).
.venv/bin/python -m scripts.benchmark --task grading \
    --samples data/telc/writing_samples.jsonl --delay 2

# 5. Re-render the report at any time, without re-calling anything.
.venv/bin/python -m scripts.benchmark --report-only
```

Outputs land in `data/benchmark/` (override with `--output`):

| File | What it is |
| --- | --- |
| `results.jsonl` | One line per call: model, item, latency, raw model output. Appended to; the audit trail. |
| `report.md` | **The deliverable.** Ranked per-model per-task table with the score breakdown, the weights, and the caveats. |
| `summary.json` | The same numbers, machine-readable. |

Every call goes through `LLMClient`, so each attempt (including retries) also lands in the
`llm_calls` SQLite log with tokens, latency and status:

```sql
SELECT model, count(*), avg(latency_ms), sum(total_tokens)
FROM llm_calls WHERE job LIKE 'benchmark:%' GROUP BY model;
```

## Cost and time

Ollama Cloud is a subscription with soft caps, not metered per-token billing (T-04), so
"cost" means *how much of the 5-hour session cap and 7-day weekly cap the run burns*.

| Run | Calls | Wall clock at `--delay 2` | Notes |
| --- | --- | --- | --- |
| Smoke (`--limit 3`, correction) | 12 | ~2 min | Do this before anything big. |
| Full correction (20 golden records x 4 models) | 80 | ~10–15 min | Short prompts, short outputs. |
| Full grading (6 scripts x 4 models) | 24 | ~5–10 min | Long prompts: the whole criteria text (~6k chars) is pasted into every one. |

Caveats worth knowing before you start:

- **`glm-5.2` is a High usage-tier model** — it burns the plan cap fastest of the four.
  If a run is going to hit a cap, it will be that one.
- **No published latency figures exist** for Ollama Cloud (T-04), so the `--dry-run` time
  estimate assumes 6 s/call. Replace that assumption with the measured p50 after the first
  real run.
- **If a run dies against a session cap, just re-run the same command.** Results are
  appended and flushed per call, and a restart skips anything already recorded. Use
  `--no-resume` only if you want to re-measure.
- Raise `--delay` for long runs. The Free plan also allows exactly one concurrent cloud
  model, which is why nothing here runs in parallel.

## The two tasks

### Correction

Loads the golden set (`data/golden/corrections.jsonl`, from FYR-193), sends each sentence
with **the production correction prompt imported from `scripts/correct.py`** — not a copy —
and compares the model's `corrected` field to the verified answer.

The golden set's **controls** (`error_type == "none"`, `corrected == input`) do the heavy
lifting: they are correct Polish, and any model edit to one is a false correction. If the
file is not there yet the runner says so and names FYR-193; `--golden` points it anywhere,
and `tests/fixtures/golden_corrections_fixture.jsonl` is a 6-record **synthetic** stand-in
that is fine for a smoke test and useless for a decision.

### Grading

Grades a writing script against the **TELC B1·B2 Dual** criteria: 4 criteria × 0–5 = 20,
CEFR bands, 3 = upper-B1, 7–14/20 = B1. The state exam's 30-point / 3-criterion rubric and
its 165–175 word counts are obsolete (T-11) and are explicitly disowned in the prompt.

Guardrail 5 — *ground the grader in the actual rubric text, not model memory* — is
implemented literally: the verbatim criteria are committed at
`data/telc_writing_criteria.md` (extracted from the official mock PDF, provenance in
`data/PROVENANCE.md`) and pasted whole into every system prompt.

## The grading ground truth — read this before promising FYR-195 a grading model

**The official telc mock exam contains rating criteria but no rated sample scripts.**
Verified by full-text search of `uebungstest_polnisch.pdf`: the answer key covers the
objective battery only, and the writing module ships the criteria, the ++/+/Ø mapping and
the band tables — and zero benchmarked performances. T-11 found the same thing
independently. So the ground truth FYR-194 was scoped against does not exist as published
material.

The harness therefore scores grading in two modes:

- **`adherence`** (default, needs nothing but scripts). The rubric is partly mechanical:
  criterion I is a published lookup from the three guiding-point marks, off-topic forces
  all four criteria to zero, the four criteria sum to the total, and the total maps to a
  band by published thresholds. A model that breaks one of those broke a rule that was in
  its own context window — that is the guardrail-5 signal, and it needs no human ratings.
  Any Polish e-mail answering one of the two committed mock prompts works as input,
  including Alex's own practice writing.
- **`agreement`** (needs human-awarded scores). Per-criterion and per-band agreement,
  with over-scoring penalised twice as hard as under-scoring.

To unlock agreement mode, add `scores` to each sample. Cheapest path: Alex rates 5–6 of
his own scripts against `data/telc_writing_criteria.md` — he is the HITL for FYR-195
anyway, and a self-rated set is honest as long as the `rater` field says so.

Sample file format (JSONL, one per line; `scores` optional):

```json
{"id": "s1", "task_id": "mock1-A", "script": "Szanowny Panie...", "rater": "alex 2026-08-14",
 "scores": {"wykonanie_zadania": 3, "kompozycja": 3, "poprawnosc": 2, "slownictwo": 3},
 "note": "self-rated against the committed criteria"}
```

`task_id` must be `mock1-A` or `mock1-B` (the two prompts in
`data/telc_writing_prompts.json`) — criterion I is graded against that task's three
guiding points, so the task has to be known.

## Scoring

Full reasoning per weight is in `weights.py`; the report prints the table too, so the
ranking can be defended without opening the source. In short:

```
quality = 100 * (1 - mean_penalty / worst_case_penalty)
score   = quality - latency_deduction
```

| Correction outcome | Weight |
| --- | --- |
| False alarm — edited a control (correct Polish marked wrong) | 5.0 |
| Wrong fix — edited a broken sentence, but not into the verified answer | 3.0 |
| Call failure — no valid answer after the client's retry | 2.0 |
| Miss — left a broken sentence unchanged | 1.0 |
| Hit / accepted alternative / control left alone | 0.0 |

Latency is a *bounded deduction*, capped at 5.0 points — exactly the cost of one false
correction on a 20-record set. That is what "latency third" means here: it breaks ties and
can never outrank correctness.

**False alarm vs wrong fix.** They are counted and weighted separately on purpose. A false
alarm is mechanical and undeniable — the golden set verifies the sentence was already
correct. A wrong fix is a rewrite of a genuinely-broken sentence that does not match the
verified answer; string comparison cannot tell a new error from an unlisted-but-valid
paraphrase, so each one is listed in the report's "Items to look at" and the report says
how many are awaiting a human verdict. Record verdicts in a JSON file and re-render:

```bash
echo '{"g-07": "false_correction", "g-11": "acceptable"}' > data/benchmark/adjudication.json
.venv/bin/python -m scripts.benchmark --report-only \
    --adjudication data/benchmark/adjudication.json
```

`false_correction` promotes that record to the heaviest weight; `acceptable` counts it as
a hit. Adjudication never touches a control — a false alarm on verified-correct Polish is
not up for debate.

## What to hand FYR-195

1. `data/benchmark/report.md` — the ranked table, the weights, and the flagged items.
2. `data/benchmark/results.jsonl` — the audit trail behind it.
3. An explicit statement of which grading mode ran. If it says *adherence only*, the
   evidence supports "this model follows the TELC rubric", **not** "this model grades like
   a telc examiner". Do not name a grading model on adherence evidence alone without
   saying so in the resolution.
4. The `llm_calls` rows for the run (tokens, latency, retries per model).
5. If nothing passes: T-08's escape hatch. Point grading at a stronger endpoint with
   `--base-url` (also how the local Bielik reference runs, at
   `http://localhost:11434/v1`) and record *that* as the decision.

## Layout

| Path | What |
| --- | --- |
| `weights.py` | Every scoring constant with the reasoning. The FYR-195 defence lives here. |
| `scoring.py` | Outcome classification and the score arithmetic. |
| `golden.py` | FYR-193 golden-set loader + contract enforcement. |
| `rubric.py` | TELC rubric data loading, criterion I lookup, bands, sample loading. |
| `prompts.py` | Both prompt builders. |
| `schemas.py` | Pydantic models for the grading JSON. |
| `runner.py` | Planning, execution, resume, results JSONL. |
| `report.py` | Markdown + JSON summary rendering. |
| `cli.py` | The CLI. |
| `data/` | Extracted TELC criteria, prompts, criterion I table, model shortlist. |

Tests: `tests/unit/test_benchmark.py` (fully offline, fake client, no key needed).
