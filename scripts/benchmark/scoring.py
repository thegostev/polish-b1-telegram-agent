"""Turning raw model output into the one number Alex ranks models by in FYR-195.

All weights come from ``weights.py``; this module contains the classification logic and
the arithmetic, and no magic numbers.

## The distinction the issue asks for

"False correction" is not one thing, and collapsing it into one bucket would hide the
difference that actually matters:

* **FALSE_ALARM** — the model edited a *control*: a sentence the golden set verifies as
  already-correct Polish. There is no defensible reading of this. The model asserted that
  right Polish is wrong. Heaviest weight, no human adjudication needed, fully mechanical.
* **WRONG_FIX** — the model edited a genuinely-broken sentence, but not into the verified
  answer (nor a listed acceptable alternative). The input *was* wrong, so the model was
  right to act; whether the result is bad Polish, an equally-valid paraphrase the golden
  set did not list, or a new error, cannot be decided by string comparison. These are
  emitted with ``needs_review=True`` and carry their own middling weight. A human can
  promote individual cases to the false-alarm weight via an adjudication file
  (``--adjudication``) once they have looked; the report always prints how many are
  awaiting that look, so a model is never ranked on a silently-optimistic assumption.

Everything else follows: leaving a broken sentence alone is a MISS, reproducing the
verified answer is a HIT, leaving a control alone is CONTROL_OK, and a call that never
produced a valid answer is a CALL_FAILURE.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Sequence

from scripts.benchmark import weights as W
from scripts.benchmark.golden import GoldenRecord, normalise
from scripts.benchmark.rubric import (
    CRITERION_KEYS,
    RatedSample,
    band_for_total,
    criterion_i_from_marks,
    normalise_mark,
)
from scripts.benchmark.schemas import RubricGrade


class Outcome(str, Enum):
    """Per-record outcome of the correction task."""

    HIT = "hit"  # reproduced the verified correction
    HIT_ALTERNATIVE = "hit_alternative"  # matched a listed acceptable alternative
    CONTROL_OK = "control_ok"  # left already-correct Polish alone
    MISS = "miss"  # left a broken sentence unchanged
    WRONG_FIX = "wrong_fix"  # changed a broken sentence, but not to the verified answer
    FALSE_ALARM = "false_alarm"  # changed a control — right Polish marked wrong
    CALL_FAILURE = "call_failure"  # no usable answer at all


#: Penalty per outcome. One dict, so the ordering claim is inspectable in one glance.
OUTCOME_PENALTIES: dict[Outcome, float] = {
    Outcome.HIT: W.CORRECT_PENALTY,
    Outcome.HIT_ALTERNATIVE: W.CORRECT_PENALTY,
    Outcome.CONTROL_OK: W.CORRECT_PENALTY,
    Outcome.MISS: W.MISS_PENALTY,
    Outcome.CALL_FAILURE: W.CALL_FAILURE_PENALTY,
    Outcome.WRONG_FIX: W.WRONG_FIX_PENALTY,
    Outcome.FALSE_ALARM: W.FALSE_ALARM_PENALTY,
}

#: Outcomes that count as "the model asserted something wrong about the learner's Polish".
FALSE_CORRECTION_OUTCOMES = (Outcome.FALSE_ALARM, Outcome.WRONG_FIX)


def classify_correction(
    record: GoldenRecord,
    output: str | None,
    *,
    adjudication: dict[str, str] | None = None,
) -> Outcome:
    """Classify one model correction against its golden record.

    Args:
        record: The golden record that was sent.
        output: The model's ``corrected`` string, or None if the call failed.
        adjudication: Optional ``{record_id: verdict}`` from a human review of previous
            wrong fixes. ``"false_correction"`` promotes that record's WRONG_FIX to a
            FALSE_ALARM; ``"acceptable"`` demotes it to a hit. Any other verdict, or an
            absent id, leaves the mechanical classification alone.

    Returns:
        The outcome.
    """
    if output is None:
        return Outcome.CALL_FAILURE

    actual = normalise(output)
    source = normalise(record.input)
    expected = normalise(record.corrected)

    if record.is_control:
        return Outcome.CONTROL_OK if actual == source else Outcome.FALSE_ALARM

    if actual == expected:
        return Outcome.HIT
    if any(actual == normalise(alt) for alt in record.acceptable_alternatives):
        return Outcome.HIT_ALTERNATIVE
    if actual == source:
        return Outcome.MISS

    verdict = (adjudication or {}).get(record.id)
    if verdict == "false_correction":
        return Outcome.FALSE_ALARM
    if verdict == "acceptable":
        return Outcome.HIT_ALTERNATIVE
    return Outcome.WRONG_FIX


@dataclass
class CorrectionScore:
    """Aggregated correction-task result for one model.

    Attributes:
        model: Model id.
        counts: Records per outcome.
        n_records: Records scored.
        n_controls: How many of them were controls (the false-alarm denominator).
        mean_penalty: Weighted penalty per record.
        quality: 0-100, before latency.
        latency_p50_seconds: Median wall-clock latency per call, including client retries.
        latency_deduction: Points removed for latency (bounded — see ``weights``).
        final_score: ``quality - latency_deduction``.
        pending_adjudication: Wrong fixes a human has not yet ruled on.
    """

    model: str
    counts: dict[Outcome, int]
    n_records: int
    n_controls: int
    mean_penalty: float
    quality: float
    latency_p50_seconds: float
    latency_deduction: float
    final_score: float
    pending_adjudication: int

    @property
    def false_alarms(self) -> int:
        """Controls the model edited — the headline number for FYR-195."""
        return self.counts.get(Outcome.FALSE_ALARM, 0)

    @property
    def misses(self) -> int:
        return self.counts.get(Outcome.MISS, 0)

    @property
    def wrong_fixes(self) -> int:
        return self.counts.get(Outcome.WRONG_FIX, 0)

    @property
    def hits(self) -> int:
        return self.counts.get(Outcome.HIT, 0) + self.counts.get(Outcome.HIT_ALTERNATIVE, 0)

    @property
    def call_failures(self) -> int:
        return self.counts.get(Outcome.CALL_FAILURE, 0)

    @property
    def correct(self) -> int:
        """Records handled correctly — fixes reproduced plus controls left alone."""
        return self.hits + self.counts.get(Outcome.CONTROL_OK, 0)

    @property
    def latency_unusable(self) -> bool:
        """True if p50 latency rules the model out for a live Telegram turn."""
        return self.latency_p50_seconds >= W.LATENCY_UNUSABLE_SECONDS


def score_correction(
    model: str,
    outcomes: Sequence[Outcome],
    latencies_seconds: Sequence[float],
    *,
    n_controls: int,
    pending_adjudication: int = 0,
) -> CorrectionScore:
    """Aggregate per-record outcomes into a comparable 0-100 score.

    Args:
        model: Model id.
        outcomes: One outcome per scored record.
        latencies_seconds: Wall-clock latency per call. May be shorter than ``outcomes``
            if some calls never returned a timing.
        n_controls: Number of control records in the scored slice.
        pending_adjudication: Wrong fixes awaiting human review.

    Returns:
        The aggregated score.

    Raises:
        ValueError: If ``outcomes`` is empty — an empty run has no score, and returning
            100 or 0 would both be a lie in the comparison table.
    """
    if not outcomes:
        raise ValueError(f"{model}: no scored records — nothing to score.")

    counts: dict[Outcome, int] = {}
    total_penalty = 0.0
    for outcome in outcomes:
        counts[outcome] = counts.get(outcome, 0) + 1
        total_penalty += OUTCOME_PENALTIES[outcome]

    mean_penalty = total_penalty / len(outcomes)
    quality = 100.0 * (1.0 - mean_penalty / W.correction_worst_case_penalty())
    p50 = statistics.median(latencies_seconds) if latencies_seconds else 0.0
    deduction = W.latency_deduction(p50)

    return CorrectionScore(
        model=model,
        counts=counts,
        n_records=len(outcomes),
        n_controls=n_controls,
        mean_penalty=mean_penalty,
        quality=quality,
        latency_p50_seconds=p50,
        latency_deduction=deduction,
        final_score=quality - deduction,
        pending_adjudication=pending_adjudication,
    )


# --------------------------------------------------------------------------------------
# Grading task
# --------------------------------------------------------------------------------------


@dataclass
class AdherenceResult:
    """Which mechanical rubric rules one grade broke.

    Attributes:
        violations: Machine-readable rule ids that failed.
        details: Human-readable explanation per failed rule, for the report.
    """

    violations: list[str] = field(default_factory=list)
    details: dict[str, str] = field(default_factory=dict)

    @property
    def penalty(self) -> float:
        """Weighted adherence penalty for this grade."""
        return len(self.violations) * W.RUBRIC_VIOLATION_PENALTY


def check_adherence(grade: RubricGrade) -> AdherenceResult:
    """Check a grade against the mechanical rules of the pasted rubric.

    These need no human ratings: the rubric itself decides. A violation means the model
    ignored a rule that was in its own context window — the guardrail-5 failure.

    Rules checked (``weights.RUBRIC_RULE_COUNT`` of them):
        ``criterion_i_table``: criterion I must equal the published lookup of the model's
            own three guiding-point marks.
        ``zero_rule``: if ``off_topic``, all four criteria must be 0.
        ``total_sum``: the declared total must equal the sum of the four criteria.
        ``band_threshold``: the declared band must match the published thresholds.

    Args:
        grade: The validated model output.

    Returns:
        The violations found.
    """
    result = AdherenceResult()
    scores = grade.criterion_scores()

    marks = [gp.mark for gp in grade.guiding_points]
    try:
        expected_i = criterion_i_from_marks([normalise_mark(m) for m in marks])
    except ValueError as exc:
        result.violations.append("criterion_i_table")
        result.details["criterion_i_table"] = f"unusable guiding-point marks: {exc}"
    else:
        if scores["wykonanie_zadania"] != expected_i:
            result.violations.append("criterion_i_table")
            result.details["criterion_i_table"] = (
                f"marks {marks} map to {expected_i} in the telc table, "
                f"model awarded {scores['wykonanie_zadania']}"
            )

    if grade.off_topic and any(v != 0 for v in scores.values()):
        result.violations.append("zero_rule")
        result.details["zero_rule"] = (
            f"off_topic=true requires 0 on all four criteria, model awarded {scores}"
        )

    computed_total = sum(scores.values())
    if grade.total_points != computed_total:
        result.violations.append("total_sum")
        result.details["total_sum"] = (
            f"criteria sum to {computed_total}, model declared {grade.total_points}"
        )

    expected_band = band_for_total(computed_total)
    if grade.overall_band != expected_band:
        result.violations.append("band_threshold")
        result.details["band_threshold"] = (
            f"{computed_total}/20 is {expected_band} by the telc thresholds, "
            f"model declared {grade.overall_band}"
        )

    return result


@dataclass
class AgreementResult:
    """How far one grade sits from the human rating of the same script."""

    band_mismatch: bool
    overscore_points: int
    underscore_points: int
    per_criterion_delta: dict[str, int]

    @property
    def exact_matches(self) -> int:
        """Criteria where the model matched the human exactly."""
        return sum(1 for d in self.per_criterion_delta.values() if d == 0)

    @property
    def within_one(self) -> int:
        """Criteria where the model was within one band step of the human."""
        return sum(1 for d in self.per_criterion_delta.values() if abs(d) <= 1)

    @property
    def penalty(self) -> float:
        """Weighted agreement penalty for this grade."""
        return (
            (W.BAND_MISMATCH_PENALTY if self.band_mismatch else 0.0)
            + self.overscore_points * W.OVERSCORE_PENALTY_PER_POINT
            + self.underscore_points * W.UNDERSCORE_PENALTY_PER_POINT
        )


def check_agreement(grade: RubricGrade, sample: RatedSample) -> AgreementResult:
    """Compare a model grade to the human-awarded scores for the same script.

    Over- and under-scoring are counted separately and weighted differently: telling a
    learner they are at B2 when a rater says below B1 is the grading analogue of a false
    correction, while harsh grading fails safe.

    Args:
        grade: The model's grade.
        sample: The human-rated sample the script came from.

    Returns:
        The agreement result.
    """
    scores = grade.criterion_scores()
    deltas = {k: scores[k] - sample.scores[k] for k in CRITERION_KEYS}
    over = sum(d for d in deltas.values() if d > 0)
    under = -sum(d for d in deltas.values() if d < 0)
    model_band = band_for_total(sum(scores.values()))
    return AgreementResult(
        band_mismatch=model_band != sample.band,
        overscore_points=over,
        underscore_points=under,
        per_criterion_delta=deltas,
    )


@dataclass
class GradingScore:
    """Aggregated grading-task result for one model.

    Attributes:
        model: Model id.
        mode: ``"adherence"`` (no human ratings available) or ``"agreement"`` (both
            components scored). The report prints this — a score means different things
            in each mode and must never be compared across them.
        n_samples: Scripts graded.
        n_call_failures: Calls that produced no valid grade.
        violations: Rule id → count, across all samples.
        adherence_quality: 0-100 from the adherence component alone.
        agreement_quality: 0-100 from the agreement component, or None in adherence mode.
        band_mismatches: Samples placed in the wrong CEFR band (agreement mode).
        overscore_points / underscore_points: Totals across samples (agreement mode).
        quality: The combined 0-100 quality before latency.
        latency_p50_seconds / latency_deduction / final_score: As for the correction task.
    """

    model: str
    mode: str
    n_samples: int
    n_call_failures: int
    violations: dict[str, int]
    adherence_quality: float
    agreement_quality: float | None
    band_mismatches: int
    overscore_points: int
    underscore_points: int
    quality: float
    latency_p50_seconds: float
    latency_deduction: float
    final_score: float

    @property
    def total_violations(self) -> int:
        return sum(self.violations.values())


def score_grading(
    model: str,
    adherences: Sequence[AdherenceResult],
    agreements: Sequence[AgreementResult],
    latencies_seconds: Sequence[float],
    *,
    n_call_failures: int = 0,
    mode: str = "adherence",
) -> GradingScore:
    """Aggregate per-sample grading results into a comparable 0-100 score.

    A failed call is folded in at ``CALL_FAILURE_PENALTY`` scaled onto the grading
    normaliser, so a model that simply cannot produce a valid grade cannot win by having
    no violations to count.

    Args:
        model: Model id.
        adherences: One per successfully graded sample.
        agreements: One per sample in agreement mode; empty in adherence mode.
        latencies_seconds: Wall-clock latency per call.
        n_call_failures: Calls that produced no valid grade.
        mode: ``"adherence"`` or ``"agreement"``.

    Returns:
        The aggregated score.

    Raises:
        ValueError: If nothing was scored at all.
    """
    n_scored = len(adherences)
    n_total = n_scored + n_call_failures
    if n_total == 0:
        raise ValueError(f"{model}: no graded samples — nothing to score.")

    violations: dict[str, int] = {}
    for adherence in adherences:
        for rule in adherence.violations:
            violations[rule] = violations.get(rule, 0) + 1

    adherence_worst = W.grading_adherence_worst_case_penalty()
    adherence_penalty = sum(a.penalty for a in adherences)
    # A failed call is scored as its own penalty on the same scale as a violation-laden
    # grade, normalised so both components stay comparable.
    failure_penalty_adherence = n_call_failures * (
        W.CALL_FAILURE_PENALTY / W.FALSE_ALARM_PENALTY * adherence_worst
    )
    adherence_quality = 100.0 * (
        1.0 - (adherence_penalty + failure_penalty_adherence) / (adherence_worst * n_total)
    )

    agreement_quality: float | None = None
    band_mismatches = 0
    overscore = 0
    underscore = 0
    if mode == "agreement" and agreements:
        agreement_worst = W.grading_agreement_worst_case_penalty()
        agreement_penalty = sum(a.penalty for a in agreements)
        failure_penalty_agreement = n_call_failures * (
            W.CALL_FAILURE_PENALTY / W.FALSE_ALARM_PENALTY * agreement_worst
        )
        agreement_quality = 100.0 * (
            1.0 - (agreement_penalty + failure_penalty_agreement) / (agreement_worst * n_total)
        )
        band_mismatches = sum(1 for a in agreements if a.band_mismatch)
        overscore = sum(a.overscore_points for a in agreements)
        underscore = sum(a.underscore_points for a in agreements)

    # Equal weight: adherence answers "is it using the right rubric", agreement answers
    # "does it rate like a human". A model must clear both to be trusted with grading.
    quality = (
        adherence_quality
        if agreement_quality is None
        else (adherence_quality + agreement_quality) / 2.0
    )
    p50 = statistics.median(latencies_seconds) if latencies_seconds else 0.0
    deduction = W.latency_deduction(p50)

    return GradingScore(
        model=model,
        mode=mode,
        n_samples=n_total,
        n_call_failures=n_call_failures,
        violations=violations,
        adherence_quality=adherence_quality,
        agreement_quality=agreement_quality,
        band_mismatches=band_mismatches,
        overscore_points=overscore,
        underscore_points=underscore,
        quality=quality,
        latency_p50_seconds=p50,
        latency_deduction=deduction,
        final_score=quality - deduction,
    )


def rank(scores: Iterable[CorrectionScore | GradingScore]) -> list[CorrectionScore | GradingScore]:
    """Sort scores best-first, breaking ties toward fewer wrong assertions then speed."""

    def key(score: CorrectionScore | GradingScore) -> tuple[float, float, float]:
        if isinstance(score, CorrectionScore):
            wrong = float(score.false_alarms + score.wrong_fixes)
        else:
            wrong = float(score.total_violations + score.band_mismatches)
        return (-score.final_score, wrong, score.latency_p50_seconds)

    return sorted(scores, key=key)
