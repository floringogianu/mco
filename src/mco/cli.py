import argparse
import os
import shlex
import sys
import traceback
from collections.abc import Callable, Mapping
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any

from mco import __version__, control, fanout, remote, staging_remote
from mco import clean as clean_command
from mco import extend as extend_command
from mco import go as go_command
from mco import hub as hub_command
from mco import stage as stage_command
from mco import stats as stats_command
from mco import text as text_tools
from mco.report import Note, Refused, Report, exit_code, to_json
from mco.text import Paint

Runner = Callable[[argparse.Namespace], Report]
Show = Callable[[Mapping[str, Any], str, Paint, bool], str]


def empty(result, outcome, paint: Paint, tty: bool) -> str:
    return ""


COMMANDS = {
    "stats": (stats_command.arguments, stats_command.run, stats_command.show),
    "stage": (stage_command.arguments, stage_command.run, stage_command.show),
    "extend": (extend_command.arguments, extend_command.run, extend_command.show),
    "hub": (hub_command.arguments, hub_command.run, empty),
    "go": (go_command.arguments, go_command.run, go_command.show),
    "abort": (control.abort_arguments, control.run_abort, control.show_abort),
    "retire": (control.retire_arguments, control.run_retire, control.show_retire),
    "clean": (clean_command.arguments, clean_command.run, clean_command.show),
}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="mco")
    root.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = root.add_subparsers(dest="command", required=True)
    for name, (add_arguments, run, show) in COMMANDS.items():
        command = commands.add_parser(
            name, help=argparse.SUPPRESS if name == "hub" else None
        )
        command.add_argument("--json", action="store_true")
        command.add_argument("--path", type=Path)
        if name in {"stage", "extend", "stats", "abort", "retire", "clean"}:
            command.add_argument("--via")
        command.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
        command.set_defaults(run=run, show=show)
        add_arguments(command)
    return root


def note_text(note: Note, paint: Paint, warning: bool = False) -> str:
    prefix = "! " if warning else "error: "
    target = f"{note.target}: " if note.target else ""
    return paint(f"{prefix}{target}{note.message}", "yellow" if warning else "red")


def text(report: Report, paint: Paint, tty: bool) -> str:
    show = COMMANDS[report.command][2]
    sections = (
        [show(report.result, report.outcome, paint, tty)]
        if report.result is not None
        else []
    )
    notes = [note_text(note, paint, True) for note in report.warnings]
    notes += [note_text(note, paint) for note in report.errors]
    commands = [paint(command, "dim") for command in report.next]
    return "\n\n".join([*sections, "\n".join([*notes, *commands])]).strip()


def parse() -> argparse.Namespace:
    errors = StringIO()
    try:
        with redirect_stderr(errors):
            return parser().parse_args()
    except SystemExit as error:
        if error.code == 2 and "--json" in sys.argv:
            command = (
                sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in COMMANDS else "mco"
            )
            print(
                to_json(
                    Report(
                        command,
                        "failed",
                        errors=(Note("invalid_arguments", errors.getvalue().strip()),),
                    )
                )
            )
        elif message := errors.getvalue():
            sys.stderr.write(message)
        raise


def dispatch(args: argparse.Namespace) -> Report:
    if getattr(args, "_worker", False):
        return args.run(args)
    host = getattr(args, "via", None)
    if host and (args.command == "stage" or (args.command == "extend" and args.config)):
        return staging_remote.apply(args, host)
    if host:
        return remote.apply(args, host)
    if args.command in {"go", "abort"} and getattr(args, "hosts", None):
        return fanout.apply(args)
    if args.path is None:
        args.path = Path.cwd()
    return args.run(args)


def main() -> None:
    args = parse()
    try:
        report = dispatch(args)
    except Refused as error:
        report = Report(args.command, "failed", errors=(error.note,))
    except Exception as error:
        if not args.json:
            raise
        traceback.print_exc()
        report = Report(
            args.command,
            "failed",
            errors=(Note("internal_error", str(error)),),
        )
    if report.outcome == "planned" and not report.next:
        command = shlex.join(["mco", *sys.argv[1:], "--do"])
        report = replace(report, next=(*report.next, command))
    if args.json:
        print(to_json(report))
    else:
        tty = sys.stdout.isatty()
        paint = text_tools.painter(text_tools.colour_enabled(tty, os.environ))
        print(text(report, paint, tty))
    raise SystemExit(exit_code(report))


if __name__ == "__main__":
    main()
