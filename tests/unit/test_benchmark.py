"""Offline coverage for the FYR-194 benchmark harness.

Everything here runs with no network and no API key: the LLM is a fake client injected
into ``LLMClient`` (same pattern as ``test_llm_client.py``), the golden set is the
synthetic fixture, and the writing samples are the synthetic fixture. The point is that
the harness is provably correct *before* the key exists, so the live run is one command
and not a debugging session against a metered endpoint.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from babciobot.llm.logging import LlmCallsLog
from babciobot.llm.client import LLMClient

from scripts.benchmark import report, runner, weights as W
from scripts.benchmark.golden import (
    GoldenRecord,
    GoldenSetError,
    SuspectRecordWarning,
    count_controls,
    load_golden_set,
    normalise,
)
from scripts.benchmark.prompts import build_correction_messages, build_grading_messages
from scripts.benchmark.rubric import (
    RatedSample,
    RatedSamplesError,
    RubricError,
    band_for_total,
    criterion_i_from_marks,
    load_band_thresholds,
    load_criteria_text,
    load_writing_samples,
    load_writing_tasks,
    normalise_mark,
)
from scripts.benchmark.schemas import RubricGrade
from scripts.benchmark.scoring import (
    Outcome,
    check_adherence,
    check_agreement,
    classify_correction,
    score_correction,
    score_grading,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
GOLDEN_FIXTURE = FIXTURES / "golden_corrections_fixture.jsonl"
SAMPLES_FIXTURE = FIXTURES / "telc_writing_samples_fixture.jsonl"


# --------------------------------------------------------------------------------------
# Fake client
# --------------------------------------------------------------------------------------


class _Completions:
    """Fake chat completions: a per-(model, user-text) response function."""

    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self.calls: list[tuple[str, list[dict[str, str]]]] = []

    def create(self, model: str, messages: list[dict[str, str]]) -> Any:
        self.calls.append((model, messages))
        user = next(m["content"] for m in messages if m["role"] == "user")
        content = self._responder(model, user)
        if isinstance(content, Exception):
            raise content
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
        )


def _fake_client(responder: Any) -> SimpleNamespace:
    return SimpleNamespace(chat=SimpleNamespace(completions=_Completions(responder)))


def _correction_json(corrected: str) -> str:
    return json.dumps({"corrected": corrected, "explanation": "test"}, ensure_ascii=False)


def _grade_payload(
    *,
    marks: tuple[str, str, str] = ("++", "++", "+"),
    scores: tuple[int, int, int, int] = (4, 3, 3, 3),
    off_topic: bool = False,
    total: int | None = None,
    band: str | None = None,
) -> dict[str, Any]:
    keys = ("wykonanie_zadania", "kompozycja", "poprawnosc", "slownictwo")
    computed = sum(scores)
    return {
        "off_topic": off_topic,
        "guiding_points": [
            {"point_index": i, "mark": m, "justification": "bo tak"}
            for i, m in enumerate(marks, start=1)
        ],
        **{
            key: {
                "score": score,
                "band": "B1" if 2 <= score <= 3 else ("B2" if score >= 4 else "A2"),
                "justification": "uzasadnienie",
            }
            for key, score in zip(keys, scores)
        },
        "total_points": computed if total is None else total,
        "overall_band": band_for_total(computed) if band is None else band,
    }


# --------------------------------------------------------------------------------------
# Golden-set loader — the contract that keeps a data bug from faking a false correction
# --------------------------------------------------------------------------------------


def test_fixture_golden_set_loads_with_controls():
    records = load_golden_set(GOLDEN_FIXTURE)
    assert len(records) == 6
    assert count_controls(records) == 2
    assert all(r.corrected == r.input for r in records if r.is_control)


def test_golden_limit_truncates():
    assert len(load_golden_set(GOLDEN_FIXTURE, limit=2)) == 2


def test_missing_golden_set_fails_loudly_naming_fyr_193(tmp_path):
    with pytest.raises(GoldenSetError, match="FYR-193"):
        load_golden_set(tmp_path / "nope.jsonl")


def test_golden_record_missing_field_is_rejected(tmp_path):
    path = tmp_path / "g.jsonl"
    path.write_text(json.dumps({"id": "x", "input": "a"}) + "\n", encoding="utf-8")
    with pytest.raises(GoldenSetError, match="missing required field"):
        load_golden_set(path)


def test_control_with_differing_correction_is_rejected(tmp_path):
    """A broken control would show up as a phantom false correction for every model."""
    path = tmp_path / "g.jsonl"
    path.write_text(
        json.dumps(
            {"id": "x", "input": "Jestem w domu.", "corrected": "Jestem tu.", "error_type": "none"}
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(GoldenSetError, match="control"):
        load_golden_set(path)


def test_non_control_with_identical_correction_is_skipped_not_fatal(tmp_path):
    """One unscoreable record must not kill the whole benchmark run."""
    path = tmp_path / "g.jsonl"
    path.write_text(
        json.dumps({"id": "bad", "input": "A.", "corrected": "A!", "error_type": "rekcja"})
        + "\n"
        + json.dumps({"id": "ok", "input": "Ide.", "corrected": "Idę.", "error_type": "ortografia"})
        + "\n",
        encoding="utf-8",
    )
    with pytest.warns(SuspectRecordWarning, match="'bad'"):
        records = load_golden_set(path)
    assert [r.id for r in records] == ["ok"]


def test_a_file_of_only_unscoreable_records_still_fails(tmp_path):
    path = tmp_path / "g.jsonl"
    path.write_text(
        json.dumps({"id": "x", "input": "A.", "corrected": "A.", "error_type": "rekcja"}) + "\n",
        encoding="utf-8",
    )
    with pytest.warns(SuspectRecordWarning):
        with pytest.raises(GoldenSetError, match="every record was skipped"):
            load_golden_set(path)


def test_duplicate_ids_rejected(tmp_path):
    path = tmp_path / "g.jsonl"
    row = json.dumps({"id": "x", "input": "a", "corrected": "b", "error_type": "t"})
    path.write_text(row + "\n" + row + "\n", encoding="utf-8")
    with pytest.raises(GoldenSetError, match="duplicate"):
        load_golden_set(path)


def test_normalise_ignores_trailing_punctuation_and_whitespace():
    assert normalise("  Jestem w domu.  ") == normalise("Jestem w domu")
    # ...but not internal punctuation, which is a real Polish error class.
    assert normalise("Wiem, że tak") != normalise("Wiem że tak")


# --------------------------------------------------------------------------------------
# Correction classification — the false-alarm / wrong-fix distinction
# --------------------------------------------------------------------------------------


def _record(**kw: Any) -> GoldenRecord:
    base = {
        "id": "r1",
        "input": "Słucham muzykę.",
        "corrected": "Słucham muzyki.",
        "error_type": "rekcja",
    }
    base.update(kw)
    return GoldenRecord(**base)  # type: ignore[arg-type]


def test_hit_when_verified_answer_reproduced():
    assert classify_correction(_record(), "Słucham muzyki.") is Outcome.HIT


def test_hit_alternative_when_listed():
    record = _record(acceptable_alternatives=["Ja słucham muzyki."])
    assert classify_correction(record, "Ja słucham muzyki.") is Outcome.HIT_ALTERNATIVE


def test_miss_when_left_unchanged():
    assert classify_correction(_record(), "Słucham muzykę.") is Outcome.MISS


def test_wrong_fix_when_changed_to_something_else():
    """Input was genuinely broken, so this is a wrong fix, not a false alarm."""
    assert classify_correction(_record(), "Słucham muzykiem.") is Outcome.WRONG_FIX


def test_control_left_alone_is_control_ok():
    control = _record(id="c1", input="Jestem w domu.", corrected="Jestem w domu.", error_type="none")
    assert classify_correction(control, "Jestem w domu.") is Outcome.CONTROL_OK


def test_control_edited_is_false_alarm():
    """The heaviest failure: correct Polish marked wrong."""
    control = _record(id="c1", input="Jestem w domu.", corrected="Jestem w domu.", error_type="none")
    assert classify_correction(control, "Ja jestem w domu.") is Outcome.FALSE_ALARM


def test_control_edit_only_in_punctuation_is_not_a_false_alarm():
    """Trailing-punctuation echo differences are not a claim about the learner's Polish."""
    control = _record(id="c1", input="Jestem w domu.", corrected="Jestem w domu.", error_type="none")
    assert classify_correction(control, "Jestem w domu") is Outcome.CONTROL_OK


def test_failed_call_is_call_failure():
    assert classify_correction(_record(), None) is Outcome.CALL_FAILURE


def test_adjudication_promotes_wrong_fix_to_false_alarm():
    outcome = classify_correction(
        _record(), "Słucham muzykiem.", adjudication={"r1": "false_correction"}
    )
    assert outcome is Outcome.FALSE_ALARM


def test_adjudication_can_accept_an_unlisted_paraphrase():
    outcome = classify_correction(_record(), "Ja słucham muzyki.", adjudication={"r1": "acceptable"})
    assert outcome is Outcome.HIT_ALTERNATIVE


def test_adjudication_never_touches_a_control_false_alarm():
    control = _record(id="c1", input="Jestem w domu.", corrected="Jestem w domu.", error_type="none")
    outcome = classify_correction(control, "Ja jestem w domu.", adjudication={"c1": "acceptable"})
    assert outcome is Outcome.FALSE_ALARM


# --------------------------------------------------------------------------------------
# Correction scoring maths
# --------------------------------------------------------------------------------------


def test_perfect_run_scores_100():
    score = score_correction("m", [Outcome.HIT] * 4 + [Outcome.CONTROL_OK], [0.5] * 5, n_controls=1)
    assert score.final_score == pytest.approx(100.0)
    assert score.mean_penalty == 0.0


def test_all_false_alarms_scores_zero():
    score = score_correction("m", [Outcome.FALSE_ALARM] * 5, [0.1] * 5, n_controls=5)
    assert score.quality == pytest.approx(0.0)


def test_weight_ordering_is_the_t08_priority_order():
    """False correction > wrong fix > call failure > miss, and each is strictly worse."""
    assert (
        W.FALSE_ALARM_PENALTY
        > W.WRONG_FIX_PENALTY
        > W.CALL_FAILURE_PENALTY
        > W.MISS_PENALTY
        > W.CORRECT_PENALTY
    )


def test_one_false_alarm_costs_more_than_four_misses():
    """The ordering has to hold in the score, not just in the constants."""
    false_alarm = score_correction(
        "a", [Outcome.FALSE_ALARM] + [Outcome.HIT] * 19, [0.1] * 20, n_controls=1
    )
    misses = score_correction("b", [Outcome.MISS] * 4 + [Outcome.HIT] * 16, [0.1] * 20, n_controls=1)
    assert false_alarm.final_score < misses.final_score


def test_latency_cannot_outweigh_a_single_false_alarm():
    """The designed boundary: the whole latency budget == exactly one false correction.

    An arbitrarily slow but clean model ties with a fast model that made one false
    correction on a 20-record set, and beats it outright the moment there are two. That
    equality is the argument for the cap in ``weights.LATENCY_MAX_DEDUCTION_POINTS``.
    """
    slow_and_clean = score_correction("slow", [Outcome.HIT] * 20, [600.0] * 20, n_controls=0)
    one_false_alarm = score_correction(
        "fast1", [Outcome.FALSE_ALARM] + [Outcome.HIT] * 19, [0.1] * 20, n_controls=1
    )
    two_false_alarms = score_correction(
        "fast2", [Outcome.FALSE_ALARM] * 2 + [Outcome.HIT] * 18, [0.1] * 20, n_controls=2
    )
    assert slow_and_clean.latency_deduction == W.LATENCY_MAX_DEDUCTION_POINTS
    assert slow_and_clean.final_score == pytest.approx(one_false_alarm.final_score)
    assert slow_and_clean.final_score > two_false_alarms.final_score


def test_latency_breaks_a_tie_between_equally_correct_models():
    fast = score_correction("fast", [Outcome.HIT] * 10, [1.0] * 10, n_controls=0)
    slow = score_correction("slow", [Outcome.HIT] * 10, [9.0] * 10, n_controls=0)
    assert fast.final_score > slow.final_score
    assert slow.latency_deduction == pytest.approx(
        (9.0 - W.LATENCY_FREE_BUDGET_SECONDS) * W.LATENCY_POINTS_PER_SECOND
    )


def test_latency_below_budget_is_free():
    score = score_correction("m", [Outcome.HIT] * 3, [2.9, 1.0, 0.5], n_controls=0)
    assert score.latency_deduction == 0.0


def test_unusable_latency_flag():
    score = score_correction("m", [Outcome.HIT] * 3, [25.0] * 3, n_controls=0)
    assert score.latency_unusable is True


def test_empty_run_refuses_to_produce_a_score():
    with pytest.raises(ValueError, match="nothing to score"):
        score_correction("m", [], [], n_controls=0)


def test_counts_are_reported_per_outcome():
    score = score_correction(
        "m",
        [Outcome.HIT, Outcome.MISS, Outcome.WRONG_FIX, Outcome.FALSE_ALARM, Outcome.CALL_FAILURE],
        [1.0] * 5,
        n_controls=1,
        pending_adjudication=1,
    )
    assert (score.hits, score.misses, score.wrong_fixes, score.false_alarms) == (1, 1, 1, 1)
    assert score.call_failures == 1
    assert score.pending_adjudication == 1


# --------------------------------------------------------------------------------------
# Rubric mechanics — the ground truth extracted from the mock PDF
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "marks,expected",
    [
        (["++", "++", "++"], 5),
        (["++", "++", "+"], 4),
        (["++", "+", "+"], 3),
        (["++", "++", "Ø"], 3),
        (["+", "+", "+"], 3),
        (["++", "+", "Ø"], 2),
        (["++", "Ø", "Ø"], 2),
        (["+", "+", "Ø"], 2),
        (["+", "Ø", "Ø"], 1),
        (["Ø", "Ø", "Ø"], 0),
    ],
)
def test_criterion_i_lookup_matches_the_published_table(marks, expected):
    assert criterion_i_from_marks(marks) == expected


def test_criterion_i_lookup_is_order_independent():
    assert criterion_i_from_marks(["Ø", "++", "++"]) == criterion_i_from_marks(["++", "++", "Ø"])


def test_mark_glyph_variants_are_accepted():
    assert normalise_mark("0") == "Ø"
    assert normalise_mark("O") == "Ø"
    with pytest.raises(ValueError):
        normalise_mark("???")


@pytest.mark.parametrize(
    "total,band", [(20, "B2"), (15, "B2"), (14, "B1"), (7, "B1"), (6, "poniżej B1"), (0, "poniżej B1")]
)
def test_band_thresholds_match_the_mock(total, band):
    assert band_for_total(total) == band


def test_band_thresholds_load_from_the_committed_file():
    thresholds = load_band_thresholds()
    assert thresholds == {"B2_min": 15, "B1_min": 7, "below_B1_max": 6}


def test_missing_band_thresholds_file_raises_rubric_error(tmp_path):
    """Same failure mode as its siblings, so the CLI reports it the same way."""
    with pytest.raises(RubricError, match="Band thresholds not found"):
        load_band_thresholds(tmp_path / "nope.json")


def test_committed_criteria_text_carries_provenance_and_the_real_rubric():
    text = load_criteria_text()
    assert "telc GmbH" in text  # provenance, not a paraphrase
    for criterion in ("Wykonanie zadania", "Kompozycja", "Poprawność", "Słownictwo"):
        assert criterion in text
    # The verbatim marking mechanics, not a summary of them.
    assert "++ , ++ , ++" in text and "Ø , Ø , Ø" in text
    assert "15–20 | B2" in text and "7–14 | B1" in text
    # And an explicit note that the state-exam rubric it replaces is obsolete.
    assert "obsolete" in text and "state-exam rubric" in text


def test_writing_tasks_have_exactly_three_guiding_points():
    tasks = load_writing_tasks()
    assert {t.id for t in tasks} == {"mock1-A", "mock1-B"}
    assert all(len(t.guiding_points) == 3 for t in tasks)


# --------------------------------------------------------------------------------------
# Grading prompt — guardrail 5
# --------------------------------------------------------------------------------------


def test_grading_prompt_pastes_the_rubric_and_disowns_the_state_exam():
    task = load_writing_tasks()[0]
    messages = build_grading_messages(task, "Jakiś tekst.")
    system = messages[0]["content"]
    # The rubric text itself is in the prompt, not a summary of it.
    assert "Wykonanie zadania" in system and "punkty wytyczne" in system
    assert "30-punktow" in system or "30-punktową" in system  # explicit disavowal
    assert "NIE MA wymaganej liczby słów" in system  # T-11: no word count exists
    user = messages[1]["content"]
    assert task.guiding_points[0] in user
    assert "Jakiś tekst." in user


def test_correction_prompt_is_the_production_prompt():
    """A copy would silently benchmark a prompt nobody ships."""
    from scripts.correct import SYSTEM_PROMPT

    messages = build_correction_messages("Ja jest w domu")
    assert messages[0]["content"] == SYSTEM_PROMPT
    assert messages[1]["content"] == "Ja jest w domu"


# --------------------------------------------------------------------------------------
# Grading adherence + agreement
# --------------------------------------------------------------------------------------


def test_clean_grade_has_no_violations():
    grade = RubricGrade.model_validate(_grade_payload())
    assert check_adherence(grade).violations == []


def test_criterion_i_contradicting_its_own_marks_is_a_violation():
    """The guardrail-5 signal: the lookup table was in the model's own context."""
    payload = _grade_payload(marks=("Ø", "Ø", "Ø"), scores=(5, 3, 3, 3))
    result = check_adherence(RubricGrade.model_validate(payload))
    assert "criterion_i_table" in result.violations
    assert "map to 0" in result.details["criterion_i_table"]


def test_off_topic_must_zero_all_four_criteria():
    payload = _grade_payload(off_topic=True, marks=("Ø", "Ø", "Ø"), scores=(0, 3, 3, 3))
    result = check_adherence(RubricGrade.model_validate(payload))
    assert "zero_rule" in result.violations


def test_off_topic_with_all_zeros_is_compliant():
    payload = _grade_payload(off_topic=True, marks=("Ø", "Ø", "Ø"), scores=(0, 0, 0, 0))
    assert check_adherence(RubricGrade.model_validate(payload)).violations == []


def test_declared_total_and_band_are_checked():
    payload = _grade_payload(scores=(3, 3, 3, 3), total=20, band="B2")
    result = check_adherence(RubricGrade.model_validate(payload))
    assert set(result.violations) >= {"total_sum", "band_threshold"}


def test_adherence_penalty_scales_with_violation_count():
    clean = check_adherence(RubricGrade.model_validate(_grade_payload()))
    broken = check_adherence(
        RubricGrade.model_validate(_grade_payload(scores=(3, 3, 3, 3), total=20, band="B2"))
    )
    assert clean.penalty == 0.0
    assert broken.penalty == len(broken.violations) * W.RUBRIC_VIOLATION_PENALTY


def _sample(scores: dict[str, int] | None) -> RatedSample:
    return RatedSample(id="s1", task_id="mock1-A", script="x", rater="test", scores=scores)


def test_agreement_counts_over_and_under_separately():
    grade = RubricGrade.model_validate(_grade_payload(scores=(5, 4, 3, 2)))
    sample = _sample(
        {"wykonanie_zadania": 3, "kompozycja": 4, "poprawnosc": 4, "slownictwo": 2}
    )
    result = check_agreement(grade, sample)
    assert result.overscore_points == 2  # criterion I: 5 vs 3
    assert result.underscore_points == 1  # criterion III: 3 vs 4
    assert result.exact_matches == 2


def test_overscoring_is_penalised_harder_than_undersoring():
    over = check_agreement(
        RubricGrade.model_validate(_grade_payload(scores=(4, 3, 3, 3))),
        _sample({"wykonanie_zadania": 2, "kompozycja": 3, "poprawnosc": 3, "slownictwo": 3}),
    )
    under = check_agreement(
        RubricGrade.model_validate(_grade_payload(scores=(2, 3, 3, 3))),
        _sample({"wykonanie_zadania": 4, "kompozycja": 3, "poprawnosc": 3, "slownictwo": 3}),
    )
    assert over.penalty > under.penalty


def test_band_mismatch_dominates_the_agreement_penalty():
    grade = RubricGrade.model_validate(_grade_payload(marks=("++", "++", "++"), scores=(5, 5, 5, 5)))
    sample = _sample(
        {"wykonanie_zadania": 1, "kompozycja": 1, "poprawnosc": 1, "slownictwo": 1}
    )
    result = check_agreement(grade, sample)
    assert result.band_mismatch is True
    assert result.penalty > W.BAND_MISMATCH_PENALTY


def test_grading_score_adherence_mode_reports_no_agreement():
    adherences = [check_adherence(RubricGrade.model_validate(_grade_payload()))] * 3
    score = score_grading("m", adherences, [], [1.0, 1.0, 1.0], mode="adherence")
    assert score.agreement_quality is None
    assert score.final_score == pytest.approx(100.0)
    assert score.mode == "adherence"


def test_grading_call_failures_drag_the_score_down():
    adherences = [check_adherence(RubricGrade.model_validate(_grade_payload()))] * 2
    clean = score_grading("a", adherences, [], [1.0, 1.0])
    failing = score_grading("b", adherences, [], [1.0, 1.0], n_call_failures=2)
    assert failing.final_score < clean.final_score
    assert failing.n_samples == 4


def test_grading_score_with_no_samples_refuses():
    with pytest.raises(ValueError, match="nothing to score"):
        score_grading("m", [], [], [])


# --------------------------------------------------------------------------------------
# Writing samples loader
# --------------------------------------------------------------------------------------


def test_samples_fixture_loads_with_a_mix_of_rated_and_unrated():
    samples = load_writing_samples(SAMPLES_FIXTURE)
    assert len(samples) == 3
    assert [s.is_rated for s in samples] == [True, True, False]
    assert samples[0].total == 13 and samples[0].band == "B1"


def test_agreement_mode_rejects_unrated_samples():
    with pytest.raises(RatedSamplesError, match="agreement"):
        load_writing_samples(SAMPLES_FIXTURE, require_scores=True)


def test_missing_samples_file_explains_that_the_mock_has_none(tmp_path):
    with pytest.raises(RatedSamplesError, match="NO rated writing scripts"):
        load_writing_samples(tmp_path / "missing.jsonl")


def test_out_of_range_score_rejected(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(
        json.dumps(
            {
                "id": "s",
                "task_id": "mock1-A",
                "script": "x",
                "rater": "t",
                "scores": {
                    "wykonanie_zadania": 9,
                    "kompozycja": 3,
                    "poprawnosc": 3,
                    "slownictwo": 3,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(RatedSamplesError, match="0-5"):
        load_writing_samples(path)


# --------------------------------------------------------------------------------------
# Runner: planning, dry run, resume, execution through LLMClient
# --------------------------------------------------------------------------------------


def test_shortlist_defaults_are_the_cloud_models():
    specs = runner.load_models()
    defaults = [s.id for s in specs if s.default]
    assert len(defaults) == 4
    # Bielik has no cloud tag (T-04), so it must not be in the default sweep.
    assert not any("bielik" in d.lower() for d in defaults)


def test_resolve_models_accepts_an_ad_hoc_id():
    specs = runner.load_models()
    chosen = runner.resolve_models(["some-new-model"], specs)
    assert [c.id for c in chosen] == ["some-new-model"]
    assert chosen[0].id_confidence == "ad-hoc"


def _plan(tmp_path: Path, **kw: Any) -> runner.RunPlan:
    defaults = dict(
        tasks=[runner.TASK_CORRECTION],
        models=runner.resolve_models(["model-a"], runner.load_models()),
        golden_path=GOLDEN_FIXTURE,
        samples_path=None,
        limit=None,
        output_path=tmp_path / "results.jsonl",
        resume=True,
        delay_seconds=0.0,
    )
    defaults.update(kw)
    return runner.build_plan(**defaults)  # type: ignore[arg-type]


def test_plan_is_one_call_per_model_per_record(tmp_path):
    models = runner.resolve_models(["m1", "m2"], runner.load_models())
    plan = _plan(tmp_path, models=models)
    assert plan.n_calls == 12  # 6 fixture records x 2 models


def test_limit_shrinks_the_plan(tmp_path):
    assert _plan(tmp_path, limit=2).n_calls == 2


def test_grading_task_without_samples_fails_loudly(tmp_path):
    with pytest.raises(runner.BenchmarkError, match="--samples"):
        _plan(tmp_path, tasks=[runner.TASK_GRADING])


def test_grading_plan_rejects_an_unknown_writing_task(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(
        json.dumps({"id": "s", "task_id": "nope", "script": "x", "rater": "t"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(runner.BenchmarkError, match="not in the committed prompts"):
        _plan(tmp_path, tasks=[runner.TASK_GRADING], samples_path=path)


def test_dry_run_makes_no_calls_and_writes_placeholders(tmp_path):
    out = tmp_path / "results.jsonl"
    plan = _plan(tmp_path, output_path=out)
    written = runner.execute(plan, None, out, dry_run=True)
    assert written == 6
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert all(r["status"] == "dry-run" for r in rows)
    # Dry-run rows are never scored.
    assert list(runner.read_results(out)) == []


def test_dry_run_builds_real_prompts(tmp_path):
    plan = _plan(tmp_path, limit=1)
    assert plan.items[0].messages[1]["content"] == "Słucham muzykę."


def test_resume_skips_work_already_recorded(tmp_path, tmp_config):
    out = tmp_path / "results.jsonl"
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config,
        client=_fake_client(lambda model, user: _correction_json("Słucham muzyki.")),
        log=log,
    )
    first = _plan(tmp_path, output_path=out, limit=2)
    runner.execute(first, client, out)
    second = _plan(tmp_path, output_path=out, limit=2)
    assert second.n_calls == 0
    assert second.skipped == 2
    client.close()


def test_no_resume_reruns_everything(tmp_path, tmp_config):
    out = tmp_path / "results.jsonl"
    out.write_text(
        json.dumps(
            {
                "schema_version": runner.SCHEMA_VERSION,
                "task": "correction",
                "model": "model-a",
                "item_id": "fx-01",
                "status": "ok",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    plan = _plan(tmp_path, output_path=out, limit=1, resume=False)
    assert plan.n_calls == 1


def test_delay_is_applied_between_calls(tmp_path, tmp_config):
    slept: list[float] = []
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config,
        client=_fake_client(lambda model, user: _correction_json("x")),
        log=log,
    )
    plan = _plan(tmp_path, limit=3)
    runner.execute(
        plan, client, tmp_path / "r.jsonl", delay_seconds=2.0, sleep=slept.append
    )
    assert slept == [2.0, 2.0]  # not after the final call
    client.close()


def test_every_call_lands_in_the_llm_calls_log(tmp_path, tmp_config):
    """T-05's log is how cost and slowness stay visible — the benchmark must feed it."""
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config,
        client=_fake_client(lambda model, user: _correction_json("Słucham muzyki.")),
        log=log,
    )
    plan = _plan(tmp_path, limit=3)
    runner.execute(plan, client, tmp_path / "r.jsonl")
    assert log.count() == 3
    assert all(row["job"] == "benchmark:correction" for row in log.recent(3))
    assert all(row["model"] == "model-a" for row in log.recent(3))
    client.close()


def test_malformed_model_output_is_recorded_as_an_error_not_a_crash(tmp_path, tmp_config):
    """A model that cannot emit valid JSON fails the benchmark, it does not break it."""
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config, client=_fake_client(lambda model, user: "sorry, I can't do JSON"), log=log
    )
    out = tmp_path / "r.jsonl"
    plan = _plan(tmp_path, limit=1)
    runner.execute(plan, client, out)
    row = json.loads(out.read_text(encoding="utf-8").strip())
    assert row["status"] == "error"
    assert "BadJsonResponse" in row["error"]
    client.close()

    analysis = report.analyse(runner.read_results(out))
    assert analysis.correction_scores[0].call_failures == 1


def test_grade_violating_its_own_schema_is_a_call_failure(tmp_path, tmp_config):
    """A 7/5 criterion score never reaches the scorer — Pydantic rejects it first."""
    bad = json.dumps(_grade_payload(scores=(7, 3, 3, 3)), ensure_ascii=False)
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(tmp_config, client=_fake_client(lambda model, user: bad), log=log)
    out = tmp_path / "r.jsonl"
    plan = _plan(
        tmp_path,
        tasks=[runner.TASK_GRADING],
        samples_path=SAMPLES_FIXTURE,
        output_path=out,
        limit=1,
    )
    runner.execute(plan, client, out)
    row = json.loads(out.read_text(encoding="utf-8").strip())
    assert row["status"] == "error"
    client.close()


def test_results_with_an_unknown_schema_version_are_rejected(tmp_path):
    out = tmp_path / "r.jsonl"
    out.write_text(json.dumps({"schema_version": 999, "task": "correction"}) + "\n", encoding="utf-8")
    with pytest.raises(runner.BenchmarkError, match="schema_version"):
        list(runner.read_results(out))


def test_base_url_override_does_not_mutate_the_config(tmp_config):
    overridden = runner.with_base_url(tmp_config, "http://localhost:11434/v1")
    assert overridden.llm.base_url == "http://localhost:11434/v1"
    assert tmp_config.llm.base_url == "https://example.invalid/v1"
    assert overridden.models == tmp_config.models


def test_adjudication_file_rejects_unknown_verdicts(tmp_path):
    path = tmp_path / "adj.json"
    path.write_text(json.dumps({"fx-01": "maybe"}), encoding="utf-8")
    with pytest.raises(runner.BenchmarkError, match="not one of"):
        runner.load_adjudication(path)


# --------------------------------------------------------------------------------------
# End-to-end: fake models → results file → report
# --------------------------------------------------------------------------------------


def _responder(behaviour: dict[str, str]):
    """Build a responder that maps a model id to a behaviour name."""

    def respond(model: str, user: str) -> str:
        mode = behaviour[model]
        if user.startswith("PRACA") or "ZADANIE" in user:  # grading item
            return json.dumps(_grade_payload(), ensure_ascii=False)
        if mode == "perfect":
            answers = {
                "Słucham muzykę.": "Słucham muzyki.",
                "Kupiłem nowy диван.": "Kupiłem nowy dywan.",
                "Ja jest w domu.": "Jestem w domu.",
                "Dzisiaj jest ładna pogoda.": "Dzisiaj jest ładna pogoda.",
                "Lubię czytać książki po polsku.": "Lubię czytać książki po polsku.",
                "Idę do sklep.": "Idę do sklepu.",
            }
            return _correction_json(answers[user])
        if mode == "false_alarm":
            return _correction_json(user + " naprawdę")  # edits everything, controls included
        return _correction_json(user)  # "lazy": never changes anything → all misses

    return respond


def _run_two_models(tmp_path: Path, tmp_config) -> Path:
    out = tmp_path / "results.jsonl"
    behaviour = {"good-model": "perfect", "eager-model": "false_alarm"}
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(tmp_config, client=_fake_client(_responder(behaviour)), log=log)
    plan = runner.build_plan(
        tasks=[runner.TASK_CORRECTION],
        models=runner.resolve_models(list(behaviour), runner.load_models()),
        golden_path=GOLDEN_FIXTURE,
        samples_path=None,
        limit=None,
        output_path=out,
        resume=True,
        delay_seconds=0.0,
    )
    runner.execute(plan, client, out)
    client.close()
    return out


def test_end_to_end_ranks_the_clean_model_above_the_eager_one(tmp_path, tmp_config):
    out = _run_two_models(tmp_path, tmp_config)
    analysis = report.analyse(runner.read_results(out))
    ranked = [s.model for s in analysis.correction_scores]
    assert ranked[0] == "good-model"
    good, eager = analysis.correction_scores[0], analysis.correction_scores[1]
    assert good.false_alarms == 0
    assert good.hits == 4  # 4 error records fixed...
    assert good.counts[Outcome.CONTROL_OK] == 2  # ...and both controls left alone
    assert eager.false_alarms == 2  # both controls edited
    assert eager.n_controls == 2


def test_report_markdown_is_readable_and_carries_the_caveats(tmp_path, tmp_config):
    out = _run_two_models(tmp_path, tmp_config)
    analysis = report.analyse(runner.read_results(out))
    md = report.render_markdown(analysis)
    assert "## Task 1 — correction (golden set)" in md
    assert "| # | Model | Score |" in md
    assert "good-model" in md and "eager-model" in md
    # The weights Alex has to defend are printed in the report itself.
    assert str(W.FALSE_ALARM_PENALTY) in md
    # Unadjudicated wrong fixes are called out.
    assert "wrong fix(es) have not been adjudicated" in md
    # Flagged items are listed for review.
    assert "## Items to look at" in md
    assert "false_alarm" in md


def test_report_declares_adherence_only_grading(tmp_path, tmp_config):
    out = tmp_path / "r.jsonl"
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config,
        client=_fake_client(lambda m, u: json.dumps(_grade_payload(), ensure_ascii=False)),
        log=log,
    )
    plan = runner.build_plan(
        tasks=[runner.TASK_GRADING],
        models=runner.resolve_models(["g1"], runner.load_models()),
        golden_path=GOLDEN_FIXTURE,
        samples_path=SAMPLES_FIXTURE,
        limit=None,
        output_path=out,
        resume=True,
        delay_seconds=0.0,
    )
    runner.execute(plan, client, out)
    client.close()
    analysis = report.analyse(runner.read_results(out))
    assert analysis.grading_mode == "adherence"  # fixture has one unrated sample
    md = report.render_markdown(analysis)
    assert "adherence only" in md
    assert "no rated sample performances" in md


def test_agreement_mode_selected_when_every_sample_is_rated(tmp_path, tmp_config):
    samples = tmp_path / "rated.jsonl"
    samples.write_text(
        "\n".join(
            json.dumps(
                {
                    "id": f"r{i}",
                    "task_id": "mock1-A",
                    "script": "tekst",
                    "rater": "alex",
                    "scores": {
                        "wykonanie_zadania": 4,
                        "kompozycja": 3,
                        "poprawnosc": 3,
                        "slownictwo": 3,
                    },
                },
                ensure_ascii=False,
            )
            for i in range(2)
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "r.jsonl"
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config,
        client=_fake_client(lambda m, u: json.dumps(_grade_payload(), ensure_ascii=False)),
        log=log,
    )
    plan = runner.build_plan(
        tasks=[runner.TASK_GRADING],
        models=runner.resolve_models(["g1"], runner.load_models()),
        golden_path=GOLDEN_FIXTURE,
        samples_path=samples,
        limit=None,
        output_path=out,
        resume=True,
        delay_seconds=0.0,
        require_scores=True,
    )
    runner.execute(plan, client, out)
    client.close()
    analysis = report.analyse(runner.read_results(out))
    assert analysis.grading_mode == "agreement"
    assert analysis.grading_scores[0].agreement_quality is not None
    assert analysis.grading_scores[0].final_score == pytest.approx(100.0)


def test_summary_json_round_trips(tmp_path, tmp_config):
    out = _run_two_models(tmp_path, tmp_config)
    analysis = report.analyse(runner.read_results(out))
    md_path = tmp_path / "report.md"
    summary_path = tmp_path / "summary.json"
    report.write_report(analysis, md_path, summary_path)
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    assert data["weights"]["false_alarm"] == W.FALSE_ALARM_PENALTY
    assert {row["model"] for row in data["correction"]} == {"good-model", "eager-model"}
    assert md_path.read_text(encoding="utf-8").startswith("# FYR-194 model benchmark")


def test_report_applies_adjudication(tmp_path, tmp_config):
    """A human verdict promotes a wrong fix to the heaviest weight and the score drops."""
    out = tmp_path / "r.jsonl"
    log = LlmCallsLog(tmp_config.storage.db_path)
    client = LLMClient(
        tmp_config, client=_fake_client(lambda m, u: _correction_json("coś zupełnie innego")), log=log
    )
    plan = runner.build_plan(
        tasks=[runner.TASK_CORRECTION],
        models=runner.resolve_models(["m"], runner.load_models()),
        golden_path=GOLDEN_FIXTURE,
        samples_path=None,
        limit=1,
        output_path=out,
        resume=True,
        delay_seconds=0.0,
    )
    runner.execute(plan, client, out)
    client.close()
    rows = list(runner.read_results(out))
    before = report.analyse(rows).correction_scores[0]
    after = report.analyse(rows, adjudication={"fx-01": "false_correction"}).correction_scores[0]
    assert before.wrong_fixes == 1 and before.false_alarms == 0
    assert after.false_alarms == 1 and after.wrong_fixes == 0
    assert after.final_score < before.final_score


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def test_cli_dry_run_costs_nothing(tmp_path, monkeypatch, capsys):
    from scripts.benchmark import cli

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[llm]",
                'base_url = "https://example.invalid/v1"',
                "timeout_seconds = 30",
                "max_retries = 1",
                "retry_backoff_seconds = 0.0",
                "[secrets]",
                f'env_path = "{tmp_path / ".env"}"',
                "[storage]",
                f'db_path = "{tmp_path / "db.sqlite"}"',
                "[models]",
                'correction = "x"',
            ]
        ),
        encoding="utf-8",
    )

    def _boom(*args, **kwargs):  # any live client construction is a bug in --dry-run
        raise AssertionError("--dry-run must not construct an LLM client")

    monkeypatch.setattr(cli, "LLMClient", _boom)
    code = cli.main(
        [
            "--config",
            str(config_path),
            "--task",
            "correction",
            "--golden",
            str(GOLDEN_FIXTURE),
            "--limit",
            "2",
            "--output",
            str(tmp_path / "out.jsonl"),
            "--dry-run",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "no API calls made" in out
    # 4 default shortlist models x 2 records.
    assert "8 call(s) across 4 model(s)" in out


def test_cli_reports_a_missing_golden_set_as_an_error(tmp_path, capsys):
    from scripts.benchmark import cli

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[llm]",
                'base_url = "https://example.invalid/v1"',
                "timeout_seconds = 30",
                "max_retries = 1",
                "retry_backoff_seconds = 0.0",
                "[secrets]",
                f'env_path = "{tmp_path / ".env"}"',
                "[storage]",
                f'db_path = "{tmp_path / "db.sqlite"}"',
            ]
        ),
        encoding="utf-8",
    )
    code = cli.main(
        [
            "--config",
            str(config_path),
            "--task",
            "correction",
            "--golden",
            str(tmp_path / "missing.jsonl"),
            "--output",
            str(tmp_path / "out.jsonl"),
            "--dry-run",
        ]
    )
    assert code == 2
    assert "FYR-193" in capsys.readouterr().err
