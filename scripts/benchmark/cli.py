"""Command line for the FYR-194 benchmark — one command per thing Alex needs to do.

Design bias: nothing here should be able to spend Ollama Cloud quota by accident. The
default is a plan you can inspect (``--dry-run`` costs nothing and makes no calls),
``--limit`` exists for a cheap smoke run, and a live run always tells you how many calls
it is about to make before it makes them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Run as `python scripts/benchmark/cli.py` without installing: repo root on sys.path.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from babciobot.config import ConfigError, load_config
from babciobot.llm.client import LLMClient

from scripts.benchmark import runner
from scripts.benchmark.golden import GoldenSetError
from scripts.benchmark.report import analyse, write_report
from scripts.benchmark.rubric import RatedSamplesError, RubricError

DEFAULT_OUTPUT_DIR = Path("data/benchmark")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m scripts.benchmark",
        description=(
            "Run the shortlisted models over the correction golden set and the TELC "
            "B1-B2 writing rubric, and render the FYR-195 comparison table."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python -m scripts.benchmark --dry-run\n"
            "  python -m scripts.benchmark --task correction --limit 3\n"
            "  python -m scripts.benchmark --task both --samples data/telc/my_scripts.jsonl\n"
            "  python -m scripts.benchmark --report-only --results data/benchmark/results.jsonl\n"
        ),
    )
    parser.add_argument(
        "--task",
        choices=("correction", "grading", "both"),
        default="both",
        help="Which task(s) to run (default: both — they are scored separately).",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        default=None,
        help="Model ids to run. Default: every default=true entry in data/models.toml.",
    )
    parser.add_argument(
        "--models-file",
        type=Path,
        default=None,
        help="Alternative shortlist TOML (default: scripts/benchmark/data/models.toml).",
    )
    parser.add_argument(
        "--golden",
        type=Path,
        default=Path("data/golden/corrections.jsonl"),
        help="Golden-set JSONL for the correction task (FYR-193 output).",
    )
    parser.add_argument(
        "--samples",
        type=Path,
        default=None,
        help="Writing-script JSONL for the grading task. Required for --task grading/both.",
    )
    parser.add_argument(
        "--grading-mode",
        choices=("auto", "adherence", "agreement"),
        default="auto",
        help=(
            "auto (default): agreement if every sample carries human scores, else "
            "adherence. The official mock has no rated samples — see data/PROVENANCE.md."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Use only the first N golden records / samples — the cheap smoke run.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help=(
            "Seconds to wait between calls (default: 1.0). Ollama Cloud counts usage "
            "against 5-hour session and 7-day weekly caps (T-04); raise this for a long run."
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "results.jsonl",
        help="Results JSONL (appended to, so a capped run can be resumed).",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Markdown comparison table (default: alongside --output as report.md).",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=None,
        help="Machine-readable summary JSON (default: alongside --output as summary.json).",
    )
    parser.add_argument(
        "--adjudication",
        type=Path,
        default=None,
        help=(
            'JSON of human verdicts on wrong fixes: {"record-id": "false_correction" | '
            '"acceptable"}. Re-render with --report-only after filling it in.'
        ),
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Re-run items already present in --output instead of skipping them.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build every prompt and print the plan. Makes no API calls and costs nothing.",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="Skip execution; re-render the report from an existing --output file.",
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="Print the shortlist, then the ids the live endpoint actually serves.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=(
            "Override the endpoint for this run only (T-08 escape hatch; also the way to "
            "benchmark local Bielik at http://localhost:11434/v1)."
        ),
    )
    parser.add_argument("--config", default="config.toml", help="Path to config.toml.")
    return parser


def _tasks_for(choice: str) -> list[str]:
    return list(runner.TASKS) if choice == "both" else [choice]


def _print_models(specs: list[runner.ModelSpec], config, base_url: str | None) -> int:
    """Print the shortlist and, if a key is available, the live model ids."""
    print("Shortlist (scripts/benchmark/data/models.toml):")
    for spec in specs:
        flag = "default" if spec.default else "opt-in"
        print(f"  {spec.id:<42} {flag:<8} tier={spec.usage_tier:<7} id={spec.id_confidence}")
        if spec.id_note:
            print(f"      note: {spec.id_note.strip()}")
    print()
    print(f"Live ids from {config.llm.base_url}:")
    try:
        client = LLMClient(runner.with_base_url(config, base_url))
    except ConfigError as exc:
        print(f"  unavailable — {exc}")
        return 0
    try:
        for model in client._client.models.list().data:  # noqa: SLF001 - read-only probe
            print(f"  {model.id}")
    except Exception as exc:  # pragma: no cover - network path
        print(f"  unavailable — {type(exc).__name__}: {exc}")
    finally:
        client.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point.

    Returns:
        Process exit code: 0 on success, 2 on a configuration/data error.
    """
    args = build_parser().parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    config = runner.with_base_url(config, args.base_url)

    try:
        specs = runner.load_models(args.models_file)
    except runner.BenchmarkError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.list_models:
        return _print_models(specs, config, args.base_url)

    report_path = args.report or args.output.parent / "report.md"
    summary_path = args.summary or args.output.parent / "summary.json"

    try:
        adjudication = runner.load_adjudication(args.adjudication)
    except runner.BenchmarkError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not args.report_only:
        try:
            models = runner.resolve_models(args.models, specs)
            plan = runner.build_plan(
                tasks=_tasks_for(args.task),
                models=models,
                golden_path=args.golden,
                samples_path=args.samples,
                limit=args.limit,
                output_path=args.output,
                resume=not args.no_resume,
                delay_seconds=args.delay,
                require_scores=args.grading_mode == "agreement",
            )
        except (runner.BenchmarkError, GoldenSetError, RatedSamplesError, RubricError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        print(f"run {plan.run_id}: {plan.n_calls} call(s) across {len(models)} model(s)")
        print(f"  tasks   : {', '.join(plan.tasks)}")
        print(f"  models  : {', '.join(m.id for m in models)}")
        print(f"  skipped : {plan.skipped} already in {args.output}")
        print(f"  estimate: ~{plan.estimated_seconds / 60:.0f} min at {args.delay}s delay")
        for spec in models:
            if spec.id_confidence not in {"verified", "ad-hoc"}:
                print(f"  ⚠️  model id {spec.id!r} is {spec.id_confidence} — {spec.id_note.strip()}")

        if plan.n_calls == 0:
            print("nothing to do (everything already in the results file).")
        elif args.dry_run:
            runner.execute(plan, None, args.output, dry_run=True)
            print("dry run: prompts built, no API calls made, nothing spent.")
            for item in plan.items[:1]:
                print("\n--- first prompt ---")
                for message in item.messages:
                    print(f"[{message['role']}] {message['content'][:600]}")
        else:
            client = LLMClient(config)
            try:
                written = runner.execute(
                    plan,
                    client,
                    args.output,
                    delay_seconds=args.delay,
                    progress=lambda line: print(line, flush=True),
                )
            finally:
                client.close()
            print(f"wrote {written} result row(s) to {args.output}")

    if args.dry_run:
        return 0

    try:
        rows = list(runner.read_results(args.output))
    except runner.BenchmarkError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print("no scoreable results yet — nothing to report.")
        return 0

    analysis = analyse(rows, adjudication=adjudication, grading_mode=args.grading_mode)
    write_report(analysis, report_path, summary_path)
    print(f"report : {report_path}")
    print(f"summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
