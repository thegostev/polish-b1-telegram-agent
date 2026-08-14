"""Renders the actual deliverable: a table a human uses to pick a model.

FYR-194 produces two artefacts. The JSONL is the audit trail; **this markdown is the
thing Alex reads** to make the FYR-195 call, so it is written for that moment, not as a
dump of numbers:

* one row per model per task, ranked, with the score broken into its parts, so a reader
  can see *why* a model lost, not just that it did;
* false alarms and wrong fixes in separate columns — they mean different things and the
  weights differ;
* the weights themselves printed inline, because the ranking is only as defensible as
  the numbers behind it and they should not require opening the source;
* every caveat that would change the decision stated in the report itself: partial runs,
  wrong fixes nobody has adjudicated, grading scored in adherence-only mode, models whose
  id was inferred rather than verified.

Scoring is derived from the JSONL rather than computed inline during the run, so a run
that hit an Ollama Cloud session cap halfway still renders — labelled partial.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from pydantic import ValidationError

from scripts.benchmark import weights as W
from scripts.benchmark.golden import GoldenRecord
from scripts.benchmark.rubric import CRITERION_KEYS, RatedSample
from scripts.benchmark.schemas import RubricGrade
from scripts.benchmark.scoring import (
    AdherenceResult,
    AgreementResult,
    CorrectionScore,
    GradingScore,
    Outcome,
    check_adherence,
    check_agreement,
    classify_correction,
    score_correction,
    score_grading,
)

TASK_CORRECTION = "correction"
TASK_GRADING = "grading"


@dataclass
class ModelTaskDetail:
    """Per-item detail kept for the drill-down section of the report."""

    model: str
    task: str
    item_id: str
    outcome: str
    note: str = ""


@dataclass
class Analysis:
    """Everything the renderer needs, derived from a results JSONL."""

    correction_scores: list[CorrectionScore] = field(default_factory=list)
    grading_scores: list[GradingScore] = field(default_factory=list)
    details: list[ModelTaskDetail] = field(default_factory=list)
    grading_mode: str = "adherence"
    run_ids: list[str] = field(default_factory=list)


def _record_from_meta(item_id: str, meta: dict[str, Any]) -> GoldenRecord:
    """Rebuild the golden record a correction row was produced from."""
    return GoldenRecord(
        id=item_id,
        input=str(meta.get("input", "")),
        corrected=str(meta.get("expected", "")),
        error_type=str(meta.get("error_type", "")),
        acceptable_alternatives=[str(a) for a in (meta.get("acceptable_alternatives") or [])],
    )


def _sample_from_meta(item_id: str, meta: dict[str, Any]) -> RatedSample:
    """Rebuild the rated sample a grading row was produced from."""
    raw_scores = meta.get("human_scores")
    scores = (
        {k: int(raw_scores[k]) for k in CRITERION_KEYS} if isinstance(raw_scores, dict) else None
    )
    return RatedSample(
        id=item_id,
        task_id=str(meta.get("task_id", "")),
        script="",
        rater=str(meta.get("rater", "")),
        scores=scores,
    )


def analyse(
    rows: Iterable[dict[str, Any]],
    *,
    adjudication: dict[str, str] | None = None,
    grading_mode: str = "auto",
) -> Analysis:
    """Score a results file.

    Args:
        rows: Result rows from ``runner.read_results``.
        adjudication: Human verdicts promoting/demoting individual wrong fixes.
        grading_mode: ``"auto"`` picks agreement when every graded sample carries human
            scores, else adherence. ``"adherence"`` / ``"agreement"`` force it.

    Returns:
        The analysis, ready to render.
    """
    by_model_correction: dict[str, list[tuple[Outcome, float | None]]] = {}
    controls_seen: dict[str, set[str]] = {}
    by_model_grading: dict[str, dict[str, Any]] = {}
    details: list[ModelTaskDetail] = []
    run_ids: list[str] = []
    rated_flags: list[bool] = []

    for row in rows:
        run_id = row.get("run_id")
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
        model = row["model"]
        latency = row.get("latency_ms")
        latency_s = latency / 1000.0 if isinstance(latency, (int, float)) else None

        if row["task"] == TASK_CORRECTION:
            record = _record_from_meta(row["item_id"], row.get("meta") or {})
            if record.is_control:
                controls_seen.setdefault(model, set()).add(record.id)
            output = None
            note = row.get("error") or ""
            if row.get("status") == "ok":
                payload = row.get("payload") or {}
                output = payload.get("corrected")
                note = str(output or "")
            outcome = classify_correction(record, output, adjudication=adjudication)
            by_model_correction.setdefault(model, []).append((outcome, latency_s))
            details.append(
                ModelTaskDetail(model, TASK_CORRECTION, record.id, outcome.value, note)
            )

        elif row["task"] == TASK_GRADING:
            bucket = by_model_grading.setdefault(
                model,
                {"adherence": [], "agreement": [], "latencies": [], "failures": 0},
            )
            sample = _sample_from_meta(row["item_id"], row.get("meta") or {})
            rated_flags.append(sample.is_rated)
            if row.get("status") != "ok":
                bucket["failures"] += 1
                details.append(
                    ModelTaskDetail(
                        model, TASK_GRADING, sample.id, "call_failure", str(row.get("error") or "")
                    )
                )
                continue
            try:
                grade = RubricGrade.model_validate(row.get("payload") or {})
            except ValidationError as exc:
                # A row that validated at call time but not now means the schema moved —
                # count it as a failure rather than silently dropping it.
                bucket["failures"] += 1
                details.append(
                    ModelTaskDetail(
                        model, TASK_GRADING, sample.id, "call_failure", f"unparseable payload: {exc}"
                    )
                )
                continue
            adherence = check_adherence(grade)
            bucket["adherence"].append(adherence)
            if latency_s is not None:
                bucket["latencies"].append(latency_s)
            if sample.is_rated:
                bucket["agreement"].append(check_agreement(grade, sample))
            details.append(
                ModelTaskDetail(
                    model,
                    TASK_GRADING,
                    sample.id,
                    "ok" if not adherence.violations else "rubric_violation",
                    "; ".join(adherence.details.values()),
                )
            )

    if grading_mode == "auto":
        resolved_mode = "agreement" if rated_flags and all(rated_flags) else "adherence"
    else:
        resolved_mode = grading_mode

    correction_scores = []
    for model, entries in by_model_correction.items():
        outcomes = [o for o, _ in entries]
        latencies = [l for _, l in entries if l is not None]
        pending = sum(1 for o in outcomes if o is Outcome.WRONG_FIX)
        correction_scores.append(
            score_correction(
                model,
                outcomes,
                latencies,
                n_controls=len(controls_seen.get(model, set())),
                pending_adjudication=pending,
            )
        )

    grading_scores = []
    for model, bucket in by_model_grading.items():
        agreements: Sequence[AgreementResult] = (
            bucket["agreement"] if resolved_mode == "agreement" else []
        )
        adherences: Sequence[AdherenceResult] = bucket["adherence"]
        grading_scores.append(
            score_grading(
                model,
                adherences,
                agreements,
                bucket["latencies"],
                n_call_failures=bucket["failures"],
                mode=resolved_mode,
            )
        )

    return Analysis(
        correction_scores=sorted(correction_scores, key=lambda s: -s.final_score),
        grading_scores=sorted(grading_scores, key=lambda s: -s.final_score),
        details=details,
        grading_mode=resolved_mode,
        run_ids=run_ids,
    )


def to_summary_dict(analysis: Analysis) -> dict[str, Any]:
    """Machine-readable summary, written next to the markdown."""
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_ids": analysis.run_ids,
        "grading_mode": analysis.grading_mode,
        "weights": {
            "false_alarm": W.FALSE_ALARM_PENALTY,
            "wrong_fix": W.WRONG_FIX_PENALTY,
            "call_failure": W.CALL_FAILURE_PENALTY,
            "miss": W.MISS_PENALTY,
            "rubric_violation": W.RUBRIC_VIOLATION_PENALTY,
            "band_mismatch": W.BAND_MISMATCH_PENALTY,
            "overscore_per_point": W.OVERSCORE_PENALTY_PER_POINT,
            "underscore_per_point": W.UNDERSCORE_PENALTY_PER_POINT,
            "latency_free_budget_seconds": W.LATENCY_FREE_BUDGET_SECONDS,
            "latency_points_per_second": W.LATENCY_POINTS_PER_SECOND,
            "latency_max_deduction_points": W.LATENCY_MAX_DEDUCTION_POINTS,
        },
        "correction": [
            {
                "model": s.model,
                "final_score": round(s.final_score, 2),
                "quality": round(s.quality, 2),
                "records": s.n_records,
                "controls": s.n_controls,
                "false_alarms": s.false_alarms,
                "wrong_fixes": s.wrong_fixes,
                "misses": s.misses,
                "hits": s.hits,
                "correct": s.correct,
                "call_failures": s.call_failures,
                "latency_p50_seconds": round(s.latency_p50_seconds, 2),
                "latency_deduction": round(s.latency_deduction, 2),
                "pending_adjudication": s.pending_adjudication,
            }
            for s in analysis.correction_scores
        ],
        "grading": [
            {
                "model": s.model,
                "mode": s.mode,
                "final_score": round(s.final_score, 2),
                "adherence_quality": round(s.adherence_quality, 2),
                "agreement_quality": (
                    None if s.agreement_quality is None else round(s.agreement_quality, 2)
                ),
                "samples": s.n_samples,
                "call_failures": s.n_call_failures,
                "violations": s.violations,
                "band_mismatches": s.band_mismatches,
                "overscore_points": s.overscore_points,
                "underscore_points": s.underscore_points,
                "latency_p50_seconds": round(s.latency_p50_seconds, 2),
                "latency_deduction": round(s.latency_deduction, 2),
            }
            for s in analysis.grading_scores
        ],
    }


def _fmt(value: float) -> str:
    return f"{value:.1f}"


def render_markdown(analysis: Analysis, *, title: str = "FYR-194 model benchmark") -> str:
    """Render the human-readable comparison table.

    Args:
        analysis: From ``analyse``.
        title: Report heading.

    Returns:
        Markdown text.
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [
        f"# {title}",
        "",
        f"Generated {now}. Runs: {', '.join(analysis.run_ids) or '(none)'}.",
        "",
        "Higher score is better; 100 = every item handled correctly, fast enough to be free "
        "of a latency deduction. The two tasks are scored on different scales and are "
        "**deliberately not combined** — T-08 expects them to want different models.",
        "",
    ]

    # --- correction ---
    lines += [
        "## Task 1 — correction (golden set)",
        "",
        "| # | Model | Score | Quality | False alarms | Wrong fixes | Misses | Correct | Call fails | p50 latency | Latency cost |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    if not analysis.correction_scores:
        lines.append("| — | *(no correction results in this file)* | | | | | | | | | |")
    for rank_i, s in enumerate(analysis.correction_scores, start=1):
        lines.append(
            f"| {rank_i} | `{s.model}` | **{_fmt(s.final_score)}** | {_fmt(s.quality)} | "
            f"{s.false_alarms} / {s.n_controls} controls | {s.wrong_fixes} | {s.misses} | "
            f"{s.correct}/{s.n_records} | {s.call_failures} | {s.latency_p50_seconds:.1f}s | "
            f"-{_fmt(s.latency_deduction)} |"
        )
    lines += [
        "",
        "- **False alarms** — the model edited a control sentence the golden set verifies "
        "as already-correct Polish. This is the disqualifying failure: weight "
        f"{W.FALSE_ALARM_PENALTY}, the heaviest on the scale.",
        "- **Wrong fixes** — the model edited a genuinely-broken sentence but not into the "
        f"verified answer (weight {W.WRONG_FIX_PENALTY}). String comparison cannot tell a "
        "new error from an unlisted-but-valid paraphrase; each one is flagged for review "
        "in the detail section below.",
        f"- **Misses** — broken sentence left untouched (weight {W.MISS_PENALTY}). Bad "
        "teaching, but never a wrong assertion.",
        f"- **Call fails** — no valid answer after the client's retry (weight "
        f"{W.CALL_FAILURE_PENALTY}).",
        "",
    ]
    pending = sum(s.pending_adjudication for s in analysis.correction_scores)
    if pending:
        lines += [
            f"> ⚠️ **{pending} wrong fix(es) have not been adjudicated by a human.** Until "
            "someone reads them, the table assumes each is a mediocre rewrite rather than "
            "a new error. Record verdicts in a JSON file (`{\"record-id\": "
            '"false_correction" | "acceptable"}`) and re-render with '
            "`--adjudication`. If several turn out to be new errors, the ranking can "
            "change — check before deciding FYR-195.",
            "",
        ]

    # --- grading ---
    mode_note = (
        "**agreement + adherence** (human-rated samples supplied)"
        if analysis.grading_mode == "agreement"
        else "**adherence only** — no human-rated scripts were supplied, so this measures "
        "whether the model obeys the rubric it was given, NOT whether it rates like a "
        "human examiner"
    )
    lines += [
        "## Task 2 — TELC B1·B2 rubric grading",
        "",
        f"Scoring mode: {mode_note}.",
        "",
        "| # | Model | Score | Adherence | Agreement | Rubric violations | Band misses | Over/under points | Call fails | p50 latency | Latency cost |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    if not analysis.grading_scores:
        lines.append("| — | *(no grading results in this file)* | | | | | | | | | |")
    for rank_i, s in enumerate(analysis.grading_scores, start=1):
        agreement = "n/a" if s.agreement_quality is None else _fmt(s.agreement_quality)
        violations = (
            ", ".join(f"{k}×{v}" for k, v in sorted(s.violations.items())) if s.violations else "0"
        )
        lines.append(
            f"| {rank_i} | `{s.model}` | **{_fmt(s.final_score)}** | {_fmt(s.adherence_quality)} | "
            f"{agreement} | {violations} | {s.band_mismatches} | "
            f"+{s.overscore_points}/-{s.underscore_points} | {s.n_call_failures} | "
            f"{s.latency_p50_seconds:.1f}s | -{_fmt(s.latency_deduction)} |"
        )
    lines += [
        "",
        "- **Rubric violations** — the model broke a rule of the criteria text pasted into "
        "its own prompt: `criterion_i_table` (criterion I disagrees with the published "
        "++/+/Ø lookup), `zero_rule` (off-topic did not zero all four criteria), "
        "`total_sum`, `band_threshold`. Weight "
        f"{W.RUBRIC_VIOLATION_PENALTY} per violation. This is the guardrail-5 signal: a "
        "violation means the model is grading from memory — most likely from the obsolete "
        "30-point state-exam rubric — rather than from the rubric it was handed.",
        f"- **Band misses** — wrong CEFR band vs the human rating (weight "
        f"{W.BAND_MISMATCH_PENALTY}); the band is the only number that answers 'will this "
        "pass'.",
        f"- **Over/under points** — summed per-criterion deviation from the human rating. "
        f"Over-scoring is weighted {W.OVERSCORE_PENALTY_PER_POINT} per point, "
        f"under-scoring {W.UNDERSCORE_PENALTY_PER_POINT}: flattering a learner into "
        "under-preparing is worse than harsh marking.",
        "",
    ]
    if analysis.grading_mode != "agreement":
        lines += [
            "> ⚠️ **No human-rated scripts.** The official telc mock exam contains rating "
            "criteria but **no rated sample performances** (verified against the PDF; see "
            "`scripts/benchmark/data/PROVENANCE.md`). Until someone rates a handful of "
            "scripts, this table can prove a model *follows* the TELC rubric, not that it "
            "*agrees* with a telc examiner. Treat it as a screening filter, not the "
            "grading decision.",
            "",
        ]

    # --- weights ---
    lines += [
        "## How the score is built",
        "",
        "```",
        "quality = 100 * (1 - mean_penalty / worst_case_penalty)",
        "score   = quality - latency_deduction",
        "```",
        "",
        "| Weight | Value | Why |",
        "| --- | --- | --- |",
        f"| False alarm (edited correct Polish) | {W.FALSE_ALARM_PENALTY} | Heaviest by T-08. "
        "Fossilises an error and destroys trust in every correct answer too; the learner "
        "cannot detect it themselves. |",
        f"| Wrong fix (bad rewrite of a broken sentence) | {W.WRONG_FIX_PENALTY} | The input "
        "really was wrong, so acting was right — but the output is still asserted with full "
        "confidence. |",
        f"| Call failure | {W.CALL_FAILURE_PENALTY} | Feature unavailable; unreliability "
        "compounds over a daily habit. Still better than any wrong assertion. |",
        f"| Miss (left a broken sentence alone) | {W.MISS_PENALTY} | Second per T-08. No "
        "teaching, but the learner is not misled and notices the silence. |",
        f"| Latency, per second over {W.LATENCY_FREE_BUDGET_SECONDS:.0f}s p50 | "
        f"{W.LATENCY_POINTS_PER_SECOND} | Third per T-08. |",
        f"| Latency deduction cap | {W.LATENCY_MAX_DEDUCTION_POINTS} | Equal to the cost of "
        "ONE false correction in a 20-record set — so latency can break a tie but can never "
        "outrank correctness. |",
        "",
    ]

    # --- detail ---
    flagged = [
        d
        for d in analysis.details
        if d.outcome in {Outcome.FALSE_ALARM.value, Outcome.WRONG_FIX.value, "rubric_violation", "call_failure"}
    ]
    lines += ["## Items to look at", ""]
    if not flagged:
        lines.append("Nothing flagged — every item was a clean hit, control, or miss.")
    else:
        lines += [
            "| Model | Task | Item | Outcome | Detail |",
            "| --- | --- | --- | --- | --- |",
        ]
        for d in flagged:
            note = d.note.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{d.model}` | {d.task} | {d.item_id} | {d.outcome} | {note[:200]} |")
    lines.append("")
    lines += [
        "## What FYR-195 needs from this",
        "",
        "1. A correction model and a grading model (they may differ — that is the point of "
        "running the tasks separately) plus a fallback for each.",
        "2. A read of the flagged items above: false alarms are disqualifying, wrong fixes "
        "need a human verdict.",
        "3. If nothing passes, T-08's escape hatch applies: point grading at a stronger "
        "endpoint via `--base-url` / `config.toml` and record *that* as the decision.",
        "",
    ]
    return "\n".join(lines)


def write_report(
    analysis: Analysis,
    markdown_path: Path,
    summary_path: Path | None = None,
    *,
    title: str = "FYR-194 model benchmark",
) -> None:
    """Write the markdown table and (optionally) the JSON summary."""
    markdown_path = Path(markdown_path)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.write_text(render_markdown(analysis, title=title), encoding="utf-8")
    if summary_path is not None:
        summary_path = Path(summary_path)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(to_summary_dict(analysis), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
