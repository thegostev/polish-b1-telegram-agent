"""The TELC writing rubric as data: load it, apply its mechanical rules, check adherence.

Guardrail 5 from the setup doc — *ground the grader in the actual rubric text, not model
memory* — is the reason this module exists at all. Every model on the shortlist has almost
certainly seen the Polish **state** exam's 30-point / 3-criterion rubric in training, and
that rubric is obsolete (T-11). So the criteria text is committed under ``data/`` with
provenance, pasted verbatim into the system prompt, and then the model's answer is checked
against the parts of the rubric that are *mechanical*:

* criterion I is a published lookup from the three ``++ / + / Ø`` marks (mock p. 33);
* off-topic forces all four criteria to zero (mock p. 33 footnote);
* the four criteria sum to the declared total;
* the total maps to B2 / B1 / poniżej B1 by published thresholds (mock p. 37).

A model that breaks one of those broke a rule sitting in its own context window. That is a
grading-from-memory signal, and it needs no human-rated samples to detect — which matters,
because the official mock ships none (see ``data/PROVENANCE.md``).
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent / "data"
CRITERIA_PATH = DATA_DIR / "telc_writing_criteria.md"
PROMPTS_PATH = DATA_DIR / "telc_writing_prompts.json"
CRITERION_I_MAP_PATH = DATA_DIR / "telc_criterion_i_map.json"

#: The published band thresholds (mock p. 37) live in the *same* file as the criterion I
#: lookup: both are small published tables extracted from the same booklet in one pass, and
#: splitting them would mean two provenance headers for one source. This alias exists so
#: the loader below reads a name that says what it is loading.
BAND_THRESHOLDS_PATH = CRITERION_I_MAP_PATH

#: Canonical criterion keys, in telc's order (I-IV).
CRITERION_KEYS = ("wykonanie_zadania", "kompozycja", "poprawnosc", "slownictwo")

#: Human labels for the report.
CRITERION_LABELS = {
    "wykonanie_zadania": "I Wykonanie zadania",
    "kompozycja": "II Kompozycja",
    "poprawnosc": "III Poprawność",
    "slownictwo": "IV Słownictwo",
}

#: Mark strength order, strongest first — the sort key for the criterion I lookup.
_MARK_ORDER = {"++": 0, "+": 1, "Ø": 2}

#: Glyph variants models emit for ``Ø``. Accepting them keeps a cosmetic choice from
#: being scored as a rubric violation; anything else is a genuine malformed mark.
_MARK_ALIASES = {
    "++": "++",
    "+": "+",
    "Ø": "Ø",
    "ø": "Ø",
    "O": "Ø",
    "o": "Ø",
    "0": "Ø",
    "-": "Ø",
    "–": "Ø",
}


class RubricError(Exception):
    """The rubric data files are missing or malformed."""


class RatedSamplesError(Exception):
    """The rated-sample file is missing or malformed."""


@dataclass(frozen=True)
class WritingTask:
    """One official writing prompt with its three guiding points.

    Attributes:
        id: Task id, e.g. ``mock1-A``.
        register: ``semi-official`` or ``informal``.
        prompt: The task text as printed.
        guiding_points: The three ``punkty wytyczne``, in printed order.
    """

    id: str
    register: str
    prompt: str
    guiding_points: tuple[str, ...]


@dataclass(frozen=True)
class RatedSample:
    """A writing script for the grading task, with human scores when they exist.

    Scores are optional on purpose. The official mock ships no rated scripts, so the
    common case at the start of this benchmark is a script with no ground-truth grade —
    still perfectly usable for rubric-adherence scoring, which is what
    ``--grading-mode adherence`` runs on.

    Attributes:
        id: Stable sample id.
        task_id: Which writing task the script answers (``mock1-A`` / ``mock1-B``).
        script: The candidate's text.
        scores: Human-awarded 0-5 per criterion keyed by ``CRITERION_KEYS``, or None.
        rater: Who awarded them (or how the script was produced) — provenance is
            mandatory, see ``PROVENANCE.md``.
        note: Free-text provenance / caveats.
    """

    id: str
    task_id: str
    script: str
    rater: str
    scores: dict[str, int] | None = None
    note: str = ""

    @property
    def is_rated(self) -> bool:
        """True if a human awarded scores for this script."""
        return self.scores is not None

    @property
    def total(self) -> int:
        """Human total out of 20.

        Raises:
            RatedSamplesError: If the sample carries no human scores.
        """
        if self.scores is None:
            raise RatedSamplesError(f"sample {self.id!r} has no human scores.")
        return sum(self.scores[k] for k in CRITERION_KEYS)

    @property
    def band(self) -> str:
        """Human band from the total."""
        return band_for_total(self.total)


def load_criteria_text(path: Path | None = None) -> str:
    """Return the verbatim criteria markdown that gets pasted into the system prompt."""
    target = Path(path) if path else CRITERIA_PATH
    if not target.exists():
        raise RubricError(f"TELC criteria text not found at {target}.")
    return target.read_text(encoding="utf-8")


def load_criterion_i_map(path: Path | None = None) -> dict[str, int]:
    """Load the published ``++/+/Ø`` → criterion I points lookup."""
    target = Path(path) if path else CRITERION_I_MAP_PATH
    if not target.exists():
        raise RubricError(f"Criterion I map not found at {target}.")
    data = json.loads(target.read_text(encoding="utf-8"))
    return {str(k): int(v) for k, v in data["map"].items()}


def load_band_thresholds(path: Path | None = None) -> dict[str, int]:
    """Load the published writing-module band thresholds (mock p. 37).

    The thresholds are stored under ``band_thresholds`` in the criterion I map file
    (:data:`BAND_THRESHOLDS_PATH`, the same file as :func:`load_criterion_i_map` reads) —
    see that constant for why.

    Args:
        path: Override for the data file. Defaults to :data:`BAND_THRESHOLDS_PATH`.

    Returns:
        Threshold name → point value, ignoring the non-numeric ``note`` entry.

    Raises:
        RubricError: If the file is absent — same failure mode, same exception type as
            every other loader in this module.
    """
    target = Path(path) if path else BAND_THRESHOLDS_PATH
    if not target.exists():
        raise RubricError(f"Band thresholds not found at {target}.")
    data = json.loads(target.read_text(encoding="utf-8"))
    return {str(k): int(v) for k, v in data["band_thresholds"].items() if isinstance(v, int)}


def load_writing_tasks(path: Path | None = None) -> list[WritingTask]:
    """Load the official mock's writing prompts."""
    target = Path(path) if path else PROMPTS_PATH
    if not target.exists():
        raise RubricError(f"Writing prompts not found at {target}.")
    data = json.loads(target.read_text(encoding="utf-8"))
    return [
        WritingTask(
            id=str(t["id"]),
            register=str(t["register"]),
            prompt=str(t["prompt"]),
            guiding_points=tuple(str(p) for p in t["guiding_points"]),
        )
        for t in data["tasks"]
    ]


def normalise_mark(mark: str) -> str:
    """Map a model-emitted guiding-point mark onto the official glyph.

    Args:
        mark: Whatever the model wrote (``++``, ``+``, ``Ø``, ``0``, ``O``, ``-``).

    Returns:
        One of ``++``, ``+``, ``Ø``.

    Raises:
        ValueError: If the mark is not recognisable.
    """
    key = unicodedata.normalize("NFC", mark).strip()
    if key in _MARK_ALIASES:
        return _MARK_ALIASES[key]
    raise ValueError(f"unrecognised guiding-point mark {mark!r}")


def criterion_i_from_marks(marks: list[str], *, table: dict[str, int] | None = None) -> int:
    """Apply the published lookup table to three guiding-point marks.

    The table is order-independent (it lists multisets), so the marks are sorted by
    strength before lookup.

    Args:
        marks: Exactly three marks, in any order or glyph variant.
        table: Override the loaded lookup (tests).

    Returns:
        Criterion I points, 0-5.

    Raises:
        ValueError: If there are not exactly three recognisable marks.
    """
    if len(marks) != 3:
        raise ValueError(f"expected exactly 3 guiding-point marks, got {len(marks)}")
    canonical = sorted((normalise_mark(m) for m in marks), key=lambda m: _MARK_ORDER[m])
    key = ",".join(canonical)
    lookup = table if table is not None else load_criterion_i_map()
    try:
        return lookup[key]
    except KeyError as exc:  # pragma: no cover - the published table is exhaustive
        raise ValueError(f"mark combination {key!r} is not in the telc table") from exc


def band_for_total(total: int, *, thresholds: dict[str, int] | None = None) -> str:
    """Map a 0-20 writing total onto the telc band name.

    Args:
        total: Sum of the four criteria.
        thresholds: Override the loaded thresholds (tests).

    Returns:
        ``"B2"``, ``"B1"`` or ``"poniżej B1"``.
    """
    limits = thresholds if thresholds is not None else load_band_thresholds()
    if total >= limits["B2_min"]:
        return "B2"
    if total >= limits["B1_min"]:
        return "B1"
    return "poniżej B1"


def load_writing_samples(path: Path, *, require_scores: bool = False) -> list[RatedSample]:
    """Load writing scripts for the grading task.

    Args:
        path: JSONL file, one sample per line. Required fields: ``id``, ``task_id``,
            ``script``, ``rater``. Optional: ``scores`` (0-5 per criterion), ``note``.
        require_scores: Reject samples with no human scores. Set in agreement mode.

    Returns:
        Parsed samples in file order.

    Raises:
        RatedSamplesError: If the file is missing, malformed, or scores are out of range.
    """
    target = Path(path)
    if not target.exists():
        raise RatedSamplesError(
            f"Writing samples not found at {target}.\n"
            "The official telc mock contains NO rated writing scripts (verified "
            "2026-08-13 — see scripts/benchmark/data/PROVENANCE.md), so this file has to "
            "be assembled by hand: Alex's own practice e-mails answering the committed "
            "mock prompts are enough for --grading-mode adherence; human-awarded scores "
            "are additionally needed for --grading-mode agreement. Format: see "
            "tests/fixtures/telc_writing_samples_fixture.jsonl."
        )
    samples: list[RatedSample] = []
    for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        where = f"{target}:{lineno}"
        try:
            data: dict[str, Any] = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RatedSamplesError(f"{where}: not valid JSON: {exc}") from exc
        for required in ("id", "task_id", "script", "rater"):
            if required not in data:
                raise RatedSamplesError(f"{where}: missing required field {required!r}.")
        raw_scores = data.get("scores")
        scores: dict[str, int] | None = None
        if raw_scores is not None:
            scores = {}
            for key in CRITERION_KEYS:
                if key not in raw_scores:
                    raise RatedSamplesError(f"{where}: scores is missing criterion {key!r}.")
                value = raw_scores[key]
                if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 5:
                    raise RatedSamplesError(
                        f"{where}: score for {key!r} must be an int 0-5, got {value!r}."
                    )
                scores[key] = int(value)
        elif require_scores:
            raise RatedSamplesError(
                f"{where}: sample {data['id']!r} has no human 'scores', but "
                "--grading-mode agreement needs them. Either rate it or run "
                "--grading-mode adherence."
            )
        samples.append(
            RatedSample(
                id=str(data["id"]),
                task_id=str(data["task_id"]),
                script=str(data["script"]),
                rater=str(data["rater"]),
                scores=scores,
                note=str(data.get("note", "")),
            )
        )
    if not samples:
        raise RatedSamplesError(f"{target} contains no samples.")
    return samples
