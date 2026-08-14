# Provenance of the benchmark data files

## `telc_writing_criteria.md`, `telc_writing_prompts.json`, `telc_criterion_i_map.json`

Source: official telc mock exam `uebungstest_polnisch.pdf` — "Egzamin próbny 1,
telc Język polski B1·B2 Szkoła", © telc GmbH, Frankfurt a. M., 2013 (re-published
in the 2023 ZIP). Free download:
<https://www.telc.net/fileadmin/user_upload/mock_exams/Polnisch/Polnisch_B1_B2_Schule.zip>
(also served as <https://shop.telc.net/media/catalog/product/file/uebungstest_polnisch.pdf>).

Extracted 2026-08-13 (FYR-194) with `pdftotext -layout`, then reflowed by hand.
Booklet pages used: 20 (writing tasks A and B), 33–34 (rating criteria and CEFR
descriptors), 37 (points → band tables), 47 (answer key — checked for rated
writing samples, has none).

Neither the PDF nor the accompanying MP3 is committed to this repo: they are
large (24 MB) and their redistribution licence is unclear. Only the criteria and
prompt text the grader actually needs is quoted here, with this attribution.

## The gap that matters: no rated samples

**The official mock contains no rated writing scripts with awarded scores.** The
answer key covers listening / reading / language elements only; the writing
module ships criteria and band tables but zero benchmarked performances. T-11
reached the same conclusion independently ("No handbook, no rated/annotated
sample writing performances ... UNVERIFIED that any exist").

So the "ground truth" FYR-194 was scoped against **does not exist as published
material**. The benchmark therefore scores grading in two modes:

1. **`adherence` (always available, needs no human ratings).** The rubric is
   partly *mechanical*: criterion I is a published lookup from the three
   `++ / + / Ø` guiding-point marks, the off-topic rule forces all four criteria
   to zero, and the 20-point total maps onto B2 / B1 / below-B1 by a published
   table. A model that pastes-and-ignores the rubric breaks these rules. This
   measures exactly what guardrail 5 cares about — is the model grading from the
   supplied rubric or from memory?
2. **`agreement` (needs `--rated-samples`).** Per-criterion and band agreement
   against human-awarded scores. Enabled only when a rated-sample file is
   supplied; the runner refuses to invent one.

To unlock mode 2, Alex needs human-rated scripts. Options, cheapest first:
Alex rates ~6 scripts himself against the criteria above (he is the HITL for
FYR-195 anyway); or buy the third-party "Egzamin TELC — mówienie i pisanie"
e-book (10 written sample sets, not official); or ask AJP Gdańsk whether the
examiner meeting includes rated samples. File format: see
`tests/fixtures/telc_rated_samples_fixture.jsonl`.

## `tests/fixtures/*`

Both fixture files are **synthetic**, hand-written for FYR-194's offline tests.
They are not exam material, not verified Polish reference data, and carry no
official standing. They exist so `tests/unit/test_benchmark.py` runs without the
real golden set (FYR-193, landing in parallel) and without rated samples.
Never promote a fixture into a real run's inputs.
