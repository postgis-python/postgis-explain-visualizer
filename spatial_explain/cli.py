"""Command line interface for the spatial EXPLAIN analyzer."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from rich.console import Console

from . import __version__
from .findings import Report, Severity
from .model import PlanParseError
from .parsers import parse_plan
from .renderers import json_report, markdown, terminal
from .rules import RULES, Thresholds, analyze

#: Exit code returned when --fail-on is satisfied by the findings.
EXIT_FINDINGS = 2
#: Exit code returned when the input could not be parsed or read.
EXIT_INPUT_ERROR = 1


def build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m spatial_explain",
        description=(
            "Diagnose PostGIS-specific problems in a PostgreSQL EXPLAIN plan and print an "
            "annotated, actionable report."
        ),
        epilog=(
            "Capture a plan with: EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) <your query>; "
            "then pipe it in or pass the file path."
        ),
    )
    parser.add_argument(
        "plan",
        nargs="?",
        default="-",
        help="path to an EXPLAIN plan file, or '-' to read stdin (the default)",
    )
    parser.add_argument(
        "--input-format",
        choices=("auto", "json", "text"),
        default="auto",
        help="how to parse the input (default: auto-detect)",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("terminal", "json", "markdown"),
        default="terminal",
        help="output renderer (default: terminal)",
    )
    parser.add_argument(
        "--fail-on",
        choices=("critical", "warning", "info"),
        default=None,
        help=f"exit {EXIT_FINDINGS} when a finding at or above this severity is present",
    )
    parser.add_argument(
        "--no-tree",
        action="store_true",
        help="omit the annotated plan tree and print only the findings",
    )
    parser.add_argument(
        "--disable",
        metavar="RULE_ID",
        action="append",
        default=[],
        help="skip a rule by id; repeatable",
    )
    parser.add_argument(
        "--list-rules",
        action="store_true",
        help="print the registered rules with their ids and severities, then exit",
    )
    parser.add_argument(
        "--misestimation-factor",
        type=float,
        default=Thresholds.misestimation_factor,
        metavar="N",
        help="actual/estimated row ratio that counts as a misestimate (default: %(default)s)",
    )
    parser.add_argument(
        "--recheck-ratio",
        type=float,
        default=Thresholds.recheck_ratio,
        metavar="N",
        help="fraction of index candidates discarded before complaining (default: %(default)s)",
    )
    parser.add_argument(
        "--nested-loop-rows",
        type=float,
        default=Thresholds.nested_loop_rows,
        metavar="N",
        help="outer row count that makes a spatial nested loop notable (default: %(default)s)",
    )
    parser.add_argument(
        "--shared-read-blocks",
        type=int,
        default=Thresholds.shared_read_min_blocks,
        metavar="N",
        help="minimum blocks read from disk before reporting cache misses (default: %(default)s)",
    )
    parser.add_argument("--version", action="version", version=f"spatial-explain {__version__}")
    return parser


def read_input(source: str) -> str:
    """Read the plan text from a file path or stdin.

    Raises:
        PlanParseError: when the path does not exist or cannot be read.
    """
    if source == "-":
        return sys.stdin.read()
    path = Path(source)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise PlanParseError(f"no such plan file: {source}") from exc
    except IsADirectoryError as exc:
        raise PlanParseError(f"{source} is a directory, not a plan file") from exc
    except OSError as exc:
        raise PlanParseError(f"could not read {source}: {exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise PlanParseError(f"{source} is not UTF-8 text: {exc.reason}") from exc


def thresholds_from(args: argparse.Namespace) -> Thresholds:
    """Build the rule thresholds from parsed command line arguments."""
    return Thresholds(
        misestimation_factor=args.misestimation_factor,
        recheck_ratio=args.recheck_ratio,
        nested_loop_rows=args.nested_loop_rows,
        shared_read_min_blocks=args.shared_read_blocks,
    )


def emit(report: Report, args: argparse.Namespace, console: Console) -> None:
    """Render ``report`` in the requested output format."""
    if args.output_format == "json":
        console.print(json_report.render(report), markup=False, highlight=False, soft_wrap=True)
    elif args.output_format == "markdown":
        console.print(
            markdown.render(report, show_tree=not args.no_tree),
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
    else:
        terminal.render(report, console=console, show_tree=not args.no_tree)


def list_rules(console: Console) -> None:
    """Print the rule registry, one line per rule."""
    for entry in sorted(RULES, key=lambda item: (item.severity.rank, item.id)):
        console.print(f"[bold]{entry.id}[/bold]  ({entry.severity.value})  {entry.title}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point. Returns the process exit code."""
    args = build_parser().parse_args(argv)
    console = Console()
    errors = Console(stderr=True)

    if args.list_rules:
        list_rules(console)
        return 0

    try:
        text = read_input(args.plan)
        plan = parse_plan(text, args.input_format)
    except PlanParseError as exc:
        errors.print(f"[bold red]error:[/bold red] {exc}")
        return EXIT_INPUT_ERROR
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        errors.print("[dim]interrupted[/dim]")
        return 130

    report = analyze(plan, thresholds=thresholds_from(args), disabled=set(args.disable))
    emit(report, args, console)

    if args.fail_on and report.exceeds(Severity(args.fail_on)):
        return EXIT_FINDINGS
    return 0
