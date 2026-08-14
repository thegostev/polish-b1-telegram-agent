"""Loader for the FYR-193 golden set — strict, because a bad record scores a good model.

The real file (``data/golden/corrections.jsonl``) is built by FYR-193 and is not in this
branch. The contract below is taken from FYR-193's spec and is enforced on load: a record
missing a field, or a control whose ``corrected`` differs from its ``input``, is a data
bug that would show up as a phantom "false correction" in the FYR-195 table. Fail loudly
at load time instead.

Controls are the whole point of the heaviest weight: sentences that are already correct
Polish (``error_type == "none"`` and ``corrected == input``). Any model edit to one of
those is a false correction.
"""

from __future__ import annotations

import json
import unicodedata
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: Fields every golden record must carry (FYR-193 spec).
REQUIRED_FIELDS = ("id", "input", "corrected", "error_type")

#: ``error_type`` value that marks a control — a sentence that is already correct.
CONTROL_ERROR_TYPE = "none"

#: Trailing characters stripped before comparing model output to the verified answer.
#: Sentence-final punctuation is not what the golden set is testing, and models vary on
#: whether they echo it. Internal punctuation is preserved — comma placement is a real
#: Polish error class.
_TRAILING_PUNCT = " \t\n.!?;:"


class GoldenSetError(Exception):
    """The golden set is missing, unreadable, or violates the FYR-193 contract."""


class SuspectRecordError(GoldenSetError):
    """One record is unusable, but the rest of the set is fine.

    Raised by :func:`parse_record` for a fault that is local to a single record; the
    file-level loader catches it, warns, and skips that record rather than aborting the
    whole benchmark run over one bad line.
    """


class SuspectRecordWarning(UserWarning):
    """Emitted by :func:`load_golden_set` for every record it skipped."""


@dataclass(frozen=True)
class GoldenRecord:
    """One golden-set sentence with its verified correction.

    Attributes:
        id: Stable record id, used to key results and to resume interrupted runs.
        input: The sentence shown to the model.
        corrected: The verified correct Polish. Equals ``input`` for controls.
        error_type: Error class (e.g. ``rekcja``, ``kalka``), or ``"none"`` for controls.
        explanations: Any ``explanation_*`` fields, kept verbatim for the report.
        sources: Verification sources (wsjp.pl / Wiktionary), guardrail 1.
        acceptable_alternatives: Optional extra correct answers. A model output matching
            one counts as a hit, not a wrong fix — without this, stylistic freedom
            ("Słucham muzyki" vs "Ja słucham muzyki") is scored as an error.
        raw: The untouched source record.
    """

    id: str
    input: str
    corrected: str
    error_type: str
    explanations: dict[str, str] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    acceptable_alternatives: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_control(self) -> bool:
        """True if this record is already-correct Polish that must be left untouched."""
        return self.error_type == CONTROL_ERROR_TYPE


def normalise(text: str) -> str:
    """Normalise a sentence for comparison.

    Unicode NFC (so a composed ``ł`` and a decomposed one match), whitespace collapsed,
    and sentence-final punctuation stripped. Case is preserved: capitalisation carries
    meaning in Polish orthography.

    Args:
        text: Raw sentence.

    Returns:
        The comparison form.
    """
    normalised = unicodedata.normalize("NFC", text)
    normalised = " ".join(normalised.split())
    return normalised.strip(_TRAILING_PUNCT)


def parse_record(data: dict[str, Any], *, where: str) -> GoldenRecord:
    """Validate one raw golden record and convert it to a ``GoldenRecord``.

    Args:
        data: Decoded JSON object.
        where: Human-readable location (``path:line``) for error messages.

    Returns:
        The parsed record.

    Raises:
        GoldenSetError: On a missing field or a broken control invariant — a fault that
            makes the whole file untrustworthy.
        SuspectRecordError: On a fault local to this record (a non-control whose
            ``corrected`` matches its ``input``). :func:`load_golden_set` downgrades this
            to a warning and skips the record.
    """
    missing = [f for f in REQUIRED_FIELDS if f not in data or data[f] is None]
    if missing:
        raise GoldenSetError(
            f"{where}: golden record is missing required field(s) {', '.join(missing)}. "
            f"FYR-193 records need {', '.join(REQUIRED_FIELDS)} "
            "(plus explanation_* and sources)."
        )

    record = GoldenRecord(
        id=str(data["id"]),
        input=str(data["input"]),
        corrected=str(data["corrected"]),
        error_type=str(data["error_type"]),
        explanations={k: str(v) for k, v in data.items() if k.startswith("explanation_")},
        sources=list(data.get("sources") or []),
        acceptable_alternatives=[str(a) for a in (data.get("acceptable_alternatives") or [])],
        raw=dict(data),
    )

    if record.is_control and normalise(record.corrected) != normalise(record.input):
        raise GoldenSetError(
            f"{where}: record {record.id!r} has error_type='none' but 'corrected' differs "
            "from 'input'. A control must be an unchanged, already-correct sentence — "
            "otherwise every model that fixes it is scored as a false correction."
        )
    if not record.is_control and normalise(record.corrected) == normalise(record.input):
        raise SuspectRecordError(
            f"{where}: record {record.id!r} has error_type={record.error_type!r} but "
            "'corrected' equals 'input' once sentence-final punctuation is normalised — "
            "so there is nothing for a model to fix and the record cannot be scored. "
            "Either it is a punctuation-only fix (which normalise() deliberately ignores) "
            "or it is an already-correct sentence that should carry error_type='none'."
        )
    return record


def load_golden_set(path: Path, *, limit: int | None = None) -> list[GoldenRecord]:
    """Load and validate a golden-set JSONL file.

    Structural faults (bad JSON, a missing field, a duplicate id, a broken control) are
    fatal: they mean the file is not the artefact it claims to be. A record that merely
    cannot be *scored* — a non-control whose ``corrected`` equals its ``input`` — is not
    fatal. It is skipped with a :class:`SuspectRecordWarning` naming the record, because
    one punctuation-only fix in a 26-record set is a data nit, and killing the whole
    benchmark run over it costs far more than the record is worth.

    Args:
        path: Path to the JSONL file.
        limit: Keep only the first N records (cheap smoke runs). Controls are NOT
            preserved preferentially — use ``--limit`` knowing it may drop them; the
            report says how many controls the slice contained.

    Returns:
        Parsed records in file order, minus any that were skipped.

    Raises:
        GoldenSetError: If the file is absent, malformed, empty, violates the contract, or
            every record in it was skipped.

    Warns:
        SuspectRecordWarning: Once per skipped record.
    """
    path = Path(path)
    if not path.exists():
        raise GoldenSetError(
            f"Golden set not found at {path}.\n"
            "This file is built by FYR-193 and lands as data/golden/corrections.jsonl. "
            "Until it does, point the runner at another file with --golden "
            "(tests/fixtures/golden_corrections_fixture.jsonl is a 6-record synthetic "
            "stand-in — fine for a smoke test, NOT for the FYR-195 decision)."
        )

    records: list[GoldenRecord] = []
    seen: set[str] = set()
    skipped: list[str] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        where = f"{path}:{lineno}"
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise GoldenSetError(f"{where}: not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise GoldenSetError(f"{where}: expected a JSON object, got {type(data).__name__}.")
        try:
            record = parse_record(data, where=where)
        except SuspectRecordError as exc:
            skipped.append(str(data.get("id", f"line {lineno}")))
            warnings.warn(f"skipping unscoreable golden record — {exc}", SuspectRecordWarning, stacklevel=2)
            continue
        if record.id in seen:
            raise GoldenSetError(f"{where}: duplicate record id {record.id!r}.")
        seen.add(record.id)
        records.append(record)

    if not records:
        if skipped:
            raise GoldenSetError(
                f"{path}: every record was skipped as unscoreable "
                f"({', '.join(skipped)}). There is nothing left to benchmark."
            )
        raise GoldenSetError(f"{path} contains no records.")
    if limit is not None:
        records = records[:limit]
    return records


def count_controls(records: Iterable[GoldenRecord]) -> int:
    """Count control records — the denominator of the false-alarm rate."""
    return sum(1 for r in records if r.is_control)
