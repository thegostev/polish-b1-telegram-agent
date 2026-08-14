"""Tests for babciobot.golden and for the committed golden set itself.

These assert on the real ``data/golden/corrections.jsonl``, not a fixture: the point of the
golden set is that the file in the repo is trustworthy, so the file in the repo is what gets
checked on every test run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from babciobot.golden import (
    DEFAULT_GOLDEN_PATH,
    ErrorType,
    GoldenRecord,
    GoldenSetError,
    load_golden_set,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_GOLDEN = REPO_ROOT / "data" / "golden" / "corrections.jsonl"


@pytest.fixture(scope="module")
def golden() -> list[GoldenRecord]:
    """The real committed golden set."""
    return load_golden_set(REPO_GOLDEN)


def test_default_path_points_at_the_committed_file():
    assert DEFAULT_GOLDEN_PATH == REPO_GOLDEN


def test_every_record_validates(golden: list[GoldenRecord]):
    """Loading is itself the validation — this pins the exact committed size.

    ``>= 20`` would let a record be dropped silently; the set is a fixed 21 error sentences
    plus 5 controls, and a change to that split is a decision, not an accident.
    """
    assert all(isinstance(r, GoldenRecord) for r in golden)
    assert len(golden) == 26
    assert len([r for r in golden if not r.is_control]) == 21
    assert len([r for r in golden if r.is_control]) == 5


def test_ids_are_unique(golden: list[GoldenRecord]):
    ids = [r.id for r in golden]
    assert len(set(ids)) == len(ids)


def test_non_controls_have_a_source_url(golden: list[GoldenRecord]):
    for record in golden:
        if not record.is_control:
            assert record.sources, f"{record.id} has no sources"
            assert all(u.startswith("https://") for u in record.sources), record.id


def test_non_controls_actually_change_the_sentence(golden: list[GoldenRecord]):
    for record in golden:
        if not record.is_control:
            assert record.corrected != record.input, record.id


def test_controls_are_unchanged_and_present(golden: list[GoldenRecord]):
    controls = [r for r in golden if r.is_control]
    assert 3 <= len(controls) <= 8, "need 3-5ish clean controls to catch false corrections"
    for record in controls:
        assert record.corrected == record.input, record.id
        assert record.error_type is ErrorType.NONE


def test_error_types_are_from_the_controlled_vocabulary(golden: list[GoldenRecord]):
    for record in golden:
        assert record.error_type in set(ErrorType)


def test_the_five_setup_doc_traps_are_covered(golden: list[GoldenRecord]):
    """Guardrail 6's five named traps, by id.

    The earlier version asserted three ids plus "at least two other rekcja records", so
    dropping ``rekcja-uczyc-sie-gen`` or ``rekcja-szukac-gen`` would not have failed anything
    as long as any two rekcja records survived. Name all five.
    """
    ids = {r.id for r in golden}
    assert {
        "rekcja-sluchac-gen",
        "ff-dywan-kanapa",
        "ff-meta-cel",
        "rekcja-uczyc-sie-gen",
        "rekcja-szukac-gen",
    } <= ids


def test_the_named_traps_have_matching_controls(golden: list[GoldenRecord]):
    """Three of the five traps carry a control so the drift check can see over-correction."""
    controls = {r.id for r in golden if r.is_control}
    assert {"control-sluchac-gen", "control-dywan", "control-cel"} <= controls


def test_controls_are_not_near_duplicates_of_error_sentences(golden: list[GoldenRecord]):
    """A control that paraphrases its error sentence is answered by priming, not grammar.

    ``control-genitive-negation`` used to differ from ``case-genitive-negation`` by two
    words. Require every control to share at most half its words with any error sentence.
    """

    def words(sentence: str) -> set[str]:
        return {w.strip(".,:;!?„”").casefold() for w in sentence.split()} - {""}

    errors = [r for r in golden if not r.is_control]
    for control in (r for r in golden if r.is_control):
        cw = words(control.input)
        for error in errors:
            overlap = len(cw & words(error.input)) / len(cw)
            assert overlap <= 0.5, f"{control.id} overlaps {error.id} by {overlap:.0%}"


def test_every_record_has_both_explanations(golden: list[GoldenRecord]):
    for record in golden:
        assert record.explanation_pl.strip(), record.id
        assert record.explanation_en.strip(), record.id


def test_missing_file_raises():
    with pytest.raises(GoldenSetError, match="not found"):
        load_golden_set("/nonexistent/corrections.jsonl")


def test_invalid_json_line_raises(tmp_path: Path):
    path = tmp_path / "bad.jsonl"
    path.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(GoldenSetError, match="invalid JSON"):
        load_golden_set(path)


def test_duplicate_ids_raise(tmp_path: Path):
    record = {
        "id": "dup",
        "input": "Słucham muzykę.",
        "corrected": "Słucham muzyki.",
        "error_type": "rekcja",
        "explanation_pl": "Dopełniacz.",
        "explanation_en": "Genitive.",
        "sources": ["https://wsjp.pl/haslo/podglad/33318/sluchac"],
    }
    import json

    path = tmp_path / "dup.jsonl"
    path.write_text(json.dumps(record) + "\n" + json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(GoldenSetError, match="duplicate ids"):
        load_golden_set(path)


def test_control_with_a_changed_sentence_is_rejected():
    with pytest.raises(ValueError, match="corrected == input"):
        GoldenRecord.model_validate(
            {
                "id": "bad-control",
                "input": "Słucham muzyki.",
                "corrected": "Słucham muzykę.",
                "error_type": "none",
                "explanation_pl": "x",
                "explanation_en": "x",
                "sources": [],
            }
        )


def test_non_control_without_sources_is_rejected():
    with pytest.raises(ValueError, match="at least one source"):
        GoldenRecord.model_validate(
            {
                "id": "bad-source",
                "input": "Słucham muzykę.",
                "corrected": "Słucham muzyki.",
                "error_type": "rekcja",
                "explanation_pl": "x",
                "explanation_en": "x",
                "sources": [],
            }
        )


def test_unknown_error_type_is_rejected():
    with pytest.raises(ValueError):
        GoldenRecord.model_validate(
            {
                "id": "bad-type",
                "input": "a",
                "corrected": "b",
                "error_type": "typo",
                "explanation_pl": "x",
                "explanation_en": "x",
                "sources": ["https://wsjp.pl/"],
            }
        )
