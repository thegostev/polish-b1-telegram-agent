"""Loader and schema for the golden set of verified Polish corrections.

The golden set (``data/golden/corrections.jsonl``) is the benchmark that picks the grading
model (T-08) and then the monthly drift check (setup-doc guardrail 6). A malformed or
silently-truncated file would make a model look better or worse than it is, so the file is
never read as raw JSON by downstream code — it goes through :func:`load_golden_set`, which
validates every record and refuses to return a partially-valid set.

The controlled vocabulary for ``error_type`` lives here, in :class:`ErrorType`, so a typo in
the data file is a load error rather than a silently-uncounted category.
"""

from __future__ import annotations

import json
from collections import Counter
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field, model_validator

DEFAULT_GOLDEN_PATH = Path(__file__).resolve().parent.parent / "data" / "golden" / "corrections.jsonl"


class GoldenSetError(Exception):
    """Raised when the golden set is missing, malformed, or internally inconsistent."""


class ErrorType(StrEnum):
    """Controlled vocabulary for the single target error in a golden-set sentence.

    ``NONE`` marks a clean control sentence that is already correct Polish and must not be
    changed by a grader; every other member names the one thing wrong with ``input``.
    """

    REKCJA = "rekcja"  # verb/preposition governs the wrong case
    CASE = "case"  # wrong case for a non-government reason (preposition, negation, predicate)
    FALSE_FRIEND = "false_friend"  # wrong lexeme borrowed from Ukrainian/Russian
    ASPECT = "aspect"  # perfective/imperfective misuse
    ORTHOGRAPHY = "orthography"  # rz/ż, ó/u, ch/h and friends
    GENDER = "gender"  # wrong grammatical gender or gender agreement
    NONE = "none"  # clean control — no error


class GoldenRecord(BaseModel):
    """One benchmark sentence with its verified correction.

    Attributes:
        id: Stable slug, unique across the file. Referenced by benchmark results.
        input: The learner sentence, containing exactly one target error (or none, for a
            control).
        corrected: The verified correct Polish. Equal to ``input`` for controls.
        error_type: The single error category, from :class:`ErrorType`.
        tags: Free-form labels, e.g. ``setup-doc-trap``, ``ua-interference``, ``control``.
        explanation_pl: Short B1-level explanation in Polish.
        explanation_en: Short explanation in English.
        sources: URLs actually fetched and checked when verifying the correction.
        notes: Anything ambiguous, contested, or worth knowing about the item.
    """

    id: str = Field(min_length=1, description="Stable unique slug.")
    input: str = Field(min_length=1, description="The learner sentence.")
    corrected: str = Field(min_length=1, description="The verified correct Polish.")
    error_type: ErrorType = Field(description="The single error category.")
    tags: list[str] = Field(default_factory=list, description="Free-form labels.")
    explanation_pl: str = Field(min_length=1, description="Short B1-level Polish explanation.")
    explanation_en: str = Field(min_length=1, description="Short English explanation.")
    sources: list[str] = Field(description="URLs fetched and checked during verification.")
    notes: str = Field(default="", description="Ambiguities and caveats.")

    @property
    def is_control(self) -> bool:
        """True when this record is a clean sentence that must not be corrected."""
        return self.error_type is ErrorType.NONE

    @model_validator(mode="after")
    def _check_control_consistency(self) -> GoldenRecord:
        """Controls must be unchanged; non-controls must change and must cite a source."""
        if self.is_control:
            if self.corrected != self.input:
                raise ValueError(f"{self.id}: control record must have corrected == input")
        else:
            if self.corrected == self.input:
                raise ValueError(
                    f"{self.id}: non-control record has corrected == input; "
                    f"use error_type 'none' if the sentence is already correct"
                )
            if not self.sources:
                raise ValueError(f"{self.id}: non-control record needs at least one source URL")
        for url in self.sources:
            if not url.startswith("https://"):
                raise ValueError(f"{self.id}: source is not an https URL: {url!r}")
        return self


def load_golden_set(path: str | Path = DEFAULT_GOLDEN_PATH) -> list[GoldenRecord]:
    """Load and validate the golden set from a JSONL file.

    Args:
        path: Path to the JSONL file. Defaults to the committed set in the repo.

    Returns:
        The records in file order.

    Raises:
        GoldenSetError: if the file is missing, a line is not valid JSON, a record fails
            schema validation, or ids are not unique.
    """
    golden_path = Path(path).expanduser().resolve()
    if not golden_path.exists():
        raise GoldenSetError(f"Golden set not found: {golden_path}")

    records: list[GoldenRecord] = []
    for lineno, raw in enumerate(golden_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise GoldenSetError(f"{golden_path}:{lineno}: invalid JSON: {exc}") from exc
        try:
            records.append(GoldenRecord.model_validate(payload))
        except ValueError as exc:
            raise GoldenSetError(f"{golden_path}:{lineno}: invalid record: {exc}") from exc

    if not records:
        raise GoldenSetError(f"{golden_path}: no records")

    duplicates = sorted(id_ for id_, n in Counter(r.id for r in records).items() if n > 1)
    if duplicates:
        raise GoldenSetError(f"{golden_path}: duplicate ids: {', '.join(duplicates)}")

    return records
