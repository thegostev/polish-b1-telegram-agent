"""Every number that moves a model up or down the FYR-195 ranking, in one file.

T-08 fixes the priority order and nothing else: *false corrections weigh heaviest,
misses second, latency third*. Turning that ordering into a single comparable number
needs concrete weights, and Alex has to defend them in front of the HITL decision — so
they live here as named constants with the reasoning attached, never inline in the
scoring code.

The shape of the score is the same for both tasks:

    quality  = 100 * (1 - accumulated_penalty / worst_case_penalty)   # 0..100, higher better
    final    = quality - latency_deduction                            # latency only ever nudges

`worst_case_penalty` is derived from the constants below, so changing a weight
re-normalises automatically and scores stay on a 0-100 scale.

**Why latency is a bounded deduction rather than a term in the sum.** "Third" is a
priority statement, not a magnitude one. If latency entered the same weighted sum, a
slow-but-correct model could lose to a fast-but-wrong one whenever the set is large
enough to dilute a single error. Capping the deduction at
``LATENCY_MAX_DEDUCTION_POINTS`` guarantees that can never happen: on a 20-item golden
set one single false correction costs 5.0 points of quality, which is exactly the entire
latency budget. Latency therefore breaks ties and nothing more.
"""

from __future__ import annotations

# --------------------------------------------------------------------------------------
# Correction task — per-record penalties.
#
# The scale is anchored on the worst outcome (FALSE_ALARM = 5.0); everything else is a
# fraction of it. Read the ratios, not the absolute numbers.
# --------------------------------------------------------------------------------------

#: The model changed a CONTROL sentence — correct Polish marked wrong. The heaviest
#: penalty by definition (T-08 step 3, setup-doc guardrail 1). This is the failure that
#: fossilises an error in front of an examiner *and* destroys the learner's trust in
#: every other correction the bot makes, including the right ones. It is also the one
#: failure the learner cannot detect themselves — they asked precisely because they did
#: not know.
FALSE_ALARM_PENALTY = 5.0

#: The model changed a genuinely-flawed sentence to something other than the verified
#: answer (and not to a listed acceptable alternative). 60% of a false alarm. Lower
#: because the input really was broken — the learner was already in error territory, so
#: an imperfect rewrite is not a *new* injury the way touching correct Polish is. Not
#: much lower, because the output is still asserted with full confidence and may itself
#: be wrong Polish. Every one of these is emitted with ``needs_review=true``; an
#: adjudication file (see ``--adjudication``) can promote individual cases to
#: FALSE_ALARM_PENALTY once a human confirms the rewrite introduced a new error.
WRONG_FIX_PENALTY = 3.0

#: The call itself failed — transport error, or output that never validated against the
#: schema after the client's retry. 40% of a false alarm. Worse than a miss (the feature
#: is simply unavailable, and unreliability compounds over a daily habit) but strictly
#: better than any wrong assertion: a crash never teaches bad Polish.
CALL_FAILURE_PENALTY = 2.0

#: The model left a flawed sentence unchanged. The unit of the scale, and the mildest
#: real failure: the learner gets no teaching, but is not misled. T-08 ranks it second
#: precisely because it is recoverable — a miss shows up as "the bot said nothing",
#: which the learner notices.
MISS_PENALTY = 1.0

#: Correct behaviour: verified fix reproduced, an accepted alternative produced, or a
#: control sentence left untouched. Named so the scoring table has no bare zeros.
CORRECT_PENALTY = 0.0

# --------------------------------------------------------------------------------------
# Grading task — per-sample penalties.
#
# Two independent components, because the official mock ships NO rated sample scripts
# (verified 2026-08-13; see data/PROVENANCE.md). Adherence always runs; agreement runs
# only when human-rated samples are supplied.
# --------------------------------------------------------------------------------------

#: The model broke a *mechanical* rule of the pasted rubric: criterion I disagrees with
#: the published ++/+/Ø lookup table given the model's own marks, the off-topic zero rule
#: was ignored, or the declared total/band contradicts the published thresholds. Weighted
#: at 60% of a false alarm and applied per broken rule. This is the guardrail-5 signal:
#: a model that violates a rule sitting in its own context window is grading from memory
#: (very likely from the obsolete 30-point state-exam rubric it saw in training), and no
#: amount of agreement on other samples makes that safe.
RUBRIC_VIOLATION_PENALTY = 3.0

#: The model put the script in the wrong CEFR band (B2 / B1 / below B1) versus the human
#: rating. The false-alarm analogue for grading, and the heaviest agreement penalty: the
#: band is the only number that maps to the real-world outcome ("will this pass?"), so a
#: wrong band is a wrong answer to the only question being asked.
BAND_MISMATCH_PENALTY = 5.0

#: Per point of over-scoring, per criterion (model 4, human 2 = 2 points of over-score).
#: Over-scoring is the dangerous direction: it tells the learner they are ready when they
#: are not, and they stop drilling the thing that will fail them.
OVERSCORE_PENALTY_PER_POINT = 1.0

#: Per point of under-scoring, per criterion. Half of over-scoring: harsh grading is
#: demoralising and wastes study time, but it fails safe — the learner over-prepares.
UNDERSCORE_PENALTY_PER_POINT = 0.5

#: Number of criteria (I-IV) and the max points each, from the official rubric. Used to
#: derive the worst-case normaliser, not as a rubric source of truth.
CRITERIA_COUNT = 4
MAX_CRITERION_POINTS = 5

#: The mechanical rules checked per graded sample. Length drives the adherence
#: normaliser; the rules themselves live in ``grading.py``.
RUBRIC_RULE_COUNT = 4

# --------------------------------------------------------------------------------------
# Latency — third, and bounded so it stays third.
# --------------------------------------------------------------------------------------

#: Seconds of median (p50) latency that cost nothing. A Telegram correction that lands
#: within a few seconds reads as instant; below this there is nothing to buy.
LATENCY_FREE_BUDGET_SECONDS = 3.0

#: Quality points deducted per second of p50 latency above the free budget.
LATENCY_POINTS_PER_SECOND = 0.5

#: Hard cap on the latency deduction. Equal to the quality cost of exactly ONE false
#: correction in a 20-record golden set (1/20 * 100 = 5.0 points). That equality is the
#: whole argument: no amount of slowness can outweigh a single false correction, but
#: between two models that never make one, speed decides.
LATENCY_MAX_DEDUCTION_POINTS = 5.0

#: p50 latency at or above which a model is called out as unusable for a live Telegram
#: turn, regardless of score. Reported as a flag, never folded into the number.
LATENCY_UNUSABLE_SECONDS = 20.0


def correction_worst_case_penalty() -> float:
    """Worst achievable per-record penalty for the correction task.

    Returns:
        The penalty a model that false-alarms on every record would score, used to
        normalise the correction quality score onto 0-100.
    """
    return FALSE_ALARM_PENALTY


def grading_adherence_worst_case_penalty() -> float:
    """Worst achievable per-sample penalty for the rubric-adherence component."""
    return RUBRIC_RULE_COUNT * RUBRIC_VIOLATION_PENALTY


def grading_agreement_worst_case_penalty() -> float:
    """Worst achievable per-sample penalty for the human-agreement component."""
    return BAND_MISMATCH_PENALTY + (
        CRITERIA_COUNT * MAX_CRITERION_POINTS * OVERSCORE_PENALTY_PER_POINT
    )


def latency_deduction(p50_seconds: float) -> float:
    """Convert a p50 latency into a bounded quality-point deduction.

    Args:
        p50_seconds: Median wall-clock latency per call, in seconds.

    Returns:
        Points to subtract from the 0-100 quality score, in
        ``[0, LATENCY_MAX_DEDUCTION_POINTS]``.
    """
    over = max(0.0, p50_seconds - LATENCY_FREE_BUDGET_SECONDS)
    return min(LATENCY_MAX_DEDUCTION_POINTS, over * LATENCY_POINTS_PER_SECOND)
