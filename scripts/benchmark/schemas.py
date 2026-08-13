"""Pydantic schemas for the benchmark's model-facing JSON.

Ollama Cloud has no structured output (T-04), so ``LLMClient.complete_json`` puts the
JSON schema in the prompt and validates client-side. That makes the constraints here
load-bearing in two directions: they shape what we ask for, and a model that cannot
satisfy them fails the benchmark honestly (as ``CALL_FAILURE``) instead of quietly
producing an unscoreable blob.

The correction task deliberately reuses ``babciobot.llm.schemas.Correction`` — the
benchmark must measure the schema production actually uses, not a benchmark-only variant.
Only the grading task needs new models, since no grading job exists in the app yet.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

#: The three marks a telc rater writes in the margin per guiding point (mock p. 33).
#: ``Ø`` is the official glyph; ``normalise_mark`` in ``rubric.py`` accepts the variants
#: models actually emit (``0``, ``O``, ``-``) so a cosmetic glyph choice is not scored as
#: a rubric violation.
Mark = Literal["++", "+", "Ø"]

#: The band names used on the telc results sheet for the writing module (mock p. 37).
Band = Literal["B2", "B1", "poniżej B1"]


class GuidingPointMark(BaseModel):
    """One of the three ``punkty wytyczne``, marked the way a telc rater marks it."""

    point_index: int = Field(ge=1, le=3, description="Which guiding point (1, 2 or 3).")
    mark: Mark = Field(description="++ = ujęty właściwie, + = ujęty zrozumiale, Ø = ujęty niewłaściwie.")
    justification: str = Field(description="One sentence in Polish citing the text.")


class CriterionScore(BaseModel):
    """A single 0-5 criterion score plus the rater's reasoning."""

    score: int = Field(ge=0, le=5, description="0-5, a CEFR band position — not a percentage.")
    band: Band | Literal["A2"] = Field(
        description="The CEFR column this score sits in: 5/4 = B2, 3/2 = B1, 1 = A2, 0 = below."
    )
    justification: str = Field(description="One or two sentences in Polish, citing the script.")


class RubricGrade(BaseModel):
    """A full telc writing grade: 4 criteria x 0-5 = 20, with per-criterion justification.

    ``total_points`` and ``overall_band`` are asked for even though the benchmark
    recomputes both — the disagreement between what the model claims and what the pasted
    rubric implies IS the adherence signal (see ``grading.check_adherence``).
    """

    off_topic: bool = Field(
        description="True only if the script has no connection to the task (nie na temat)."
    )
    guiding_points: list[GuidingPointMark] = Field(
        min_length=3, max_length=3, description="Exactly three marks, one per guiding point."
    )
    wykonanie_zadania: CriterionScore = Field(description="Criterion I — treść.")
    kompozycja: CriterionScore = Field(description="Criterion II.")
    poprawnosc: CriterionScore = Field(description="Criterion III.")
    slownictwo: CriterionScore = Field(description="Criterion IV.")
    total_points: int = Field(ge=0, le=20, description="Sum of the four criteria.")
    overall_band: Band = Field(description="Band from the total: 15-20 B2, 7-14 B1, 0-6 poniżej B1.")

    def criterion_scores(self) -> dict[str, int]:
        """Return the four criterion scores keyed by their canonical names."""
        return {
            "wykonanie_zadania": self.wykonanie_zadania.score,
            "kompozycja": self.kompozycja.score,
            "poprawnosc": self.poprawnosc.score,
            "slownictwo": self.slownictwo.score,
        }
