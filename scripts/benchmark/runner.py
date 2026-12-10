"""Executes the benchmark: plan → call → append → score.

Three constraints from T-04 shape the execution model, and all three are about not losing
a run:

* **Sequential, with a delay knob.** The Free plan allows exactly one concurrent cloud
  model; Ollama Cloud counts usage against a 5-hour session cap and a 7-day weekly cap.
  Nothing here runs in parallel and ``--delay`` spaces the calls out.
* **Append-as-you-go, resumable.** A capped or interrupted run must not lose the calls it
  already paid for. Every result is appended to the JSONL and flushed immediately, and a
  restart skips ``(task, model, item_id)`` triples already in the file.
* **Every call goes through ``LLMClient``**, so each attempt lands in the ``llm_calls``
  SQLite log with tokens and latency, for free.

The scoring never happens inline — it is derived from the JSONL by ``report.py``, so a
half-finished run still renders a (clearly-labelled partial) comparison table.
"""

from __future__ import annotations

import dataclasses
import json
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from babciobot.config import Config
from babciobot.llm.client import LLMClient, LlmClientError
from babciobot.llm.schemas import Correction

from scripts.benchmark.golden import GoldenRecord, load_golden_set
from scripts.benchmark.prompts import build_correction_messages, build_grading_messages
from scripts.benchmark.rubric import (
    RatedSample,
    WritingTask,
    load_criteria_text,
    load_writing_samples,
    load_writing_tasks,
)
from scripts.benchmark.schemas import RubricGrade

DATA_DIR = Path(__file__).resolve().parent / "data"
MODELS_PATH = DATA_DIR / "models.toml"

TASK_CORRECTION = "correction"
TASK_GRADING = "grading"
TASKS = (TASK_CORRECTION, TASK_GRADING)

#: ``job`` values written to the ``llm_calls`` log. Prefixed so benchmark traffic is
#: trivially separable from the bot's own calls when reading the log later.
JOB_NAMES = {TASK_CORRECTION: "benchmark:correction", TASK_GRADING: "benchmark:grading"}

#: Bumped whenever the result-record shape changes, so old JSONL files fail loudly
#: instead of being silently mis-parsed into a decision table.
SCHEMA_VERSION = 1


class BenchmarkError(Exception):
    """The benchmark cannot run as configured."""


@dataclass(frozen=True)
class ModelSpec:
    """One shortlist entry from ``data/models.toml``."""

    id: str
    label: str
    usage_tier: str
    default: bool
    id_confidence: str
    why: str
    id_note: str = ""


@dataclass(frozen=True)
class RunItem:
    """A single planned call: one model, one task, one input."""

    task: str
    model: str
    item_id: str
    messages: list[dict[str, str]]
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str]:
        """Resume key — the triple that identifies work already done."""
        return (self.task, self.model, self.item_id)


def load_models(path: Path | None = None) -> list[ModelSpec]:
    """Load the shortlist from ``data/models.toml``.

    Returns:
        Every entry in file order, defaults and non-defaults alike.

    Raises:
        BenchmarkError: If the file is missing or malformed.
    """
    target = Path(path) if path else MODELS_PATH
    if not target.exists():
        raise BenchmarkError(f"Model shortlist not found at {target}.")
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise BenchmarkError(f"Invalid TOML in {target}: {exc}") from exc
    entries = raw.get("model") or []
    if not entries:
        raise BenchmarkError(f"{target} lists no [[model]] entries.")
    return [
        ModelSpec(
            id=str(e["id"]),
            label=str(e.get("label", e["id"])),
            usage_tier=str(e.get("usage_tier", "unknown")),
            default=bool(e.get("default", False)),
            id_confidence=str(e.get("id_confidence", "unknown")),
            why=str(e.get("why", "")),
            id_note=str(e.get("id_note", "")),
        )
        for e in entries
    ]


def resolve_models(requested: Sequence[str] | None, specs: Sequence[ModelSpec]) -> list[ModelSpec]:
    """Pick which models to run.

    Args:
        requested: Explicit model ids from ``--models``. None means "the shortlist
            defaults".
        specs: All known specs.

    Returns:
        The specs to run, in shortlist order for defaults or request order for explicit
        ids. An unknown id is accepted (with a synthesised spec) so Alex can benchmark an
        id that ``--list-models`` turned up without editing a file first.
    """
    if not requested:
        chosen = [s for s in specs if s.default]
        if not chosen:
            raise BenchmarkError("No models marked default=true in the shortlist.")
        return chosen
    by_id = {s.id: s for s in specs}
    return [
        by_id.get(
            model_id,
            ModelSpec(
                id=model_id,
                label=model_id,
                usage_tier="unknown",
                default=False,
                id_confidence="ad-hoc",
                why="passed explicitly with --models",
            ),
        )
        for model_id in requested
    ]


def plan_correction_items(
    records: Sequence[GoldenRecord], models: Sequence[ModelSpec]
) -> list[RunItem]:
    """Build one call per (model, golden record)."""
    items: list[RunItem] = []
    for model in models:
        for record in records:
            items.append(
                RunItem(
                    task=TASK_CORRECTION,
                    model=model.id,
                    item_id=record.id,
                    messages=build_correction_messages(record.input),
                    meta={
                        "input": record.input,
                        "expected": record.corrected,
                        "error_type": record.error_type,
                        "is_control": record.is_control,
                        # Carried so the report can re-score from the JSONL alone,
                        # without needing the golden set to still be on disk.
                        "acceptable_alternatives": list(record.acceptable_alternatives),
                    },
                )
            )
    return items


def plan_grading_items(
    samples: Sequence[RatedSample],
    tasks: Sequence[WritingTask],
    models: Sequence[ModelSpec],
    *,
    criteria_text: str | None = None,
) -> list[RunItem]:
    """Build one call per (model, writing sample).

    Raises:
        BenchmarkError: If a sample names a writing task that is not in the committed
            prompts — criterion I cannot be judged without the right guiding points.
    """
    by_id = {t.id: t for t in tasks}
    criteria = criteria_text if criteria_text is not None else load_criteria_text()
    items: list[RunItem] = []
    for model in models:
        for sample in samples:
            task = by_id.get(sample.task_id)
            if task is None:
                raise BenchmarkError(
                    f"Sample {sample.id!r} references writing task {sample.task_id!r}, "
                    f"which is not in the committed prompts ({', '.join(sorted(by_id))}). "
                    "Criterion I is graded against that task's three guiding points, so "
                    "the task must be known."
                )
            items.append(
                RunItem(
                    task=TASK_GRADING,
                    model=model.id,
                    item_id=sample.id,
                    messages=build_grading_messages(task, sample.script, criteria_text=criteria),
                    meta={
                        "task_id": sample.task_id,
                        "rated": sample.is_rated,
                        "human_scores": sample.scores,
                        "rater": sample.rater,
                    },
                )
            )
    return items


def load_adjudication(path: Path | None) -> dict[str, str]:
    """Load a human adjudication file for previously-flagged wrong fixes.

    Args:
        path: JSON object mapping golden-record id → ``"false_correction"`` |
            ``"acceptable"``, or None.

    Returns:
        The mapping, empty when no file is given.

    Raises:
        BenchmarkError: If the file is missing or holds an unknown verdict.
    """
    if path is None:
        return {}
    target = Path(path)
    if not target.exists():
        raise BenchmarkError(f"Adjudication file not found at {target}.")
    data = json.loads(target.read_text(encoding="utf-8"))
    allowed = {"false_correction", "acceptable"}
    for record_id, verdict in data.items():
        if verdict not in allowed:
            raise BenchmarkError(
                f"{target}: verdict {verdict!r} for {record_id!r} is not one of "
                f"{sorted(allowed)}."
            )
    return {str(k): str(v) for k, v in data.items()}


def existing_keys(output_path: Path) -> set[tuple[str, str, str]]:
    """Read the result keys already present in an output file (resume support)."""
    if not output_path.exists():
        return set()
    keys: set[tuple[str, str, str]] = set()
    for line in output_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if row.get("status") == "dry-run":
            continue
        keys.add((row.get("task", ""), row.get("model", ""), row.get("item_id", "")))
    return keys


@dataclass
class RunPlan:
    """What a run is about to do — printed by ``--dry-run`` before anything is spent."""

    run_id: str
    items: list[RunItem]
    models: list[ModelSpec]
    tasks: list[str]
    skipped: int
    delay_seconds: float

    @property
    def n_calls(self) -> int:
        return len(self.items)

    @property
    def estimated_seconds(self) -> float:
        """Rough wall-clock estimate: assumed per-call latency plus the delay."""
        return self.n_calls * (ASSUMED_CALL_SECONDS + self.delay_seconds)


#: Latency assumption used only for the dry-run time estimate. No published Ollama Cloud
#: latency figures exist (T-04), so this is a placeholder to be replaced by the measured
#: p50 after the first real run.
ASSUMED_CALL_SECONDS = 6.0


def build_plan(
    *,
    tasks: Sequence[str],
    models: Sequence[ModelSpec],
    golden_path: Path,
    samples_path: Path | None,
    limit: int | None,
    output_path: Path,
    resume: bool,
    delay_seconds: float,
    require_scores: bool = False,
) -> RunPlan:
    """Assemble every call the run will make, minus anything already recorded.

    Raises:
        BenchmarkError: If a requested task has no input data.
    """
    items: list[RunItem] = []
    if TASK_CORRECTION in tasks:
        records = load_golden_set(golden_path, limit=limit)
        items.extend(plan_correction_items(records, models))
    if TASK_GRADING in tasks:
        if samples_path is None:
            raise BenchmarkError(
                "The grading task needs writing scripts: pass --samples PATH. The official "
                "telc mock has no rated sample scripts (see data/PROVENANCE.md), so this "
                "file is assembled by hand."
            )
        samples = load_writing_samples(samples_path, require_scores=require_scores)
        if limit is not None:
            samples = samples[:limit]
        items.extend(plan_grading_items(samples, load_writing_tasks(), models))

    skipped = 0
    if resume:
        done = existing_keys(output_path)
        if done:
            before = len(items)
            items = [i for i in items if i.key not in done]
            skipped = before - len(items)

    return RunPlan(
        run_id=uuid.uuid4().hex[:12],
        items=items,
        models=list(models),
        tasks=list(tasks),
        skipped=skipped,
        delay_seconds=delay_seconds,
    )


def _result_row(
    plan: RunPlan,
    item: RunItem,
    *,
    status: str,
    latency_ms: int | None = None,
    payload: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": plan.run_id,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "task": item.task,
        "model": item.model,
        "item_id": item.item_id,
        "status": status,
        "latency_ms": latency_ms,
        "payload": payload,
        "error": error,
        "meta": item.meta,
    }


def execute(
    plan: RunPlan,
    client: LLMClient | None,
    output_path: Path,
    *,
    dry_run: bool = False,
    delay_seconds: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> int:
    """Run the plan, appending one JSON line per call as it completes.

    Args:
        plan: The plan from ``build_plan``.
        client: The LLM client. Ignored (and may be None) when ``dry_run`` is set.
        output_path: JSONL results file, appended to.
        dry_run: Record what *would* be sent, make no API calls, spend nothing.
        delay_seconds: Pause between calls, to stay inside the T-04 session/weekly caps.
        sleep: Injected for tests.
        progress: Optional line-printer for CLI progress.

    Returns:
        Number of rows written.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0

    with output_path.open("a", encoding="utf-8") as fh:
        for index, item in enumerate(plan.items, start=1):
            if dry_run:
                row = _result_row(
                    plan,
                    item,
                    status="dry-run",
                    payload={"prompt_chars": sum(len(m["content"]) for m in item.messages)},
                )
            else:
                if client is None:  # pragma: no cover - guarded by the CLI
                    raise BenchmarkError("A live run needs an LLMClient.")
                row = _call_one(plan, item, client)

            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()  # a capped or killed run keeps everything already paid for
            written += 1
            if progress is not None:
                progress(
                    f"[{index}/{len(plan.items)}] {item.task} {item.model} "
                    f"{item.item_id} → {row['status']}"
                )
            if not dry_run and delay_seconds > 0 and index < len(plan.items):
                sleep(delay_seconds)

    return written


def _call_one(plan: RunPlan, item: RunItem, client: LLMClient) -> dict[str, Any]:
    """Make one benchmark call and turn the outcome into a result row.

    Latency is measured around the whole ``LLMClient`` call, so it includes the client's
    own retry — that is the latency a user would actually feel.
    """
    schema = Correction if item.task == TASK_CORRECTION else RubricGrade
    started = time.monotonic()
    try:
        result = client.complete_json(
            JOB_NAMES[item.task], item.messages, schema, model=item.model
        )
    except LlmClientError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return _result_row(
            plan,
            item,
            status="error",
            latency_ms=latency_ms,
            error=f"{type(exc).__name__}: {exc}",
        )
    latency_ms = int((time.monotonic() - started) * 1000)
    return _result_row(
        plan,
        item,
        status="ok",
        latency_ms=latency_ms,
        payload=result.model_dump(mode="json"),
    )


def read_results(path: Path) -> Iterator[dict[str, Any]]:
    """Yield result rows from a JSONL file, skipping dry-run placeholders.

    Raises:
        BenchmarkError: On an unknown ``schema_version``.
    """
    target = Path(path)
    if not target.exists():
        raise BenchmarkError(f"Results file not found at {target}.")
    for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        row = json.loads(stripped)
        version = row.get("schema_version")
        if version != SCHEMA_VERSION:
            raise BenchmarkError(
                f"{target}:{lineno}: result schema_version {version!r} != "
                f"{SCHEMA_VERSION}. Re-run rather than mixing formats in one table."
            )
        if row.get("status") == "dry-run":
            continue
        yield row


def with_base_url(config: Config, base_url: str | None) -> Config:
    """Return a copy of the config pointed at a different endpoint.

    T-08's escape hatch: if no cloud model passes, point grading at a stronger endpoint
    (or at a local Ollama for the Bielik reference run) without touching ``config.toml``,
    which another lane owns.
    """
    if not base_url:
        return config
    return dataclasses.replace(
        config, llm=dataclasses.replace(config.llm, base_url=base_url)
    )
