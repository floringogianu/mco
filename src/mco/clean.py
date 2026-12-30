import argparse
import os
import shlex
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mco import store, text
from mco.model import Ended, Event, RunId, State
from mco.refs import Ref, find_trial, parse_ref, ref_path
from mco.report import Note, Refused, Report
from mco.state import cleanable, clear_abort, mark_cleaning, mark_ready


@dataclass(frozen=True, slots=True)
class CleanPlan:
    root: Path
    experiment: str
    trial: str | None
    state: State
    runs: tuple[RunId, ...]
    as_of: int
    revision: int
    crashed_only: bool
    artifacts: bool
    clears_abort: bool
    detail: Mapping[str, Any]
    bytes: int


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target")
    parser.add_argument("--crashed-only", action="store_true")
    parser.add_argument("--artifacts", action="store_true")
    parser.add_argument("--as-of", type=int)
    parser.add_argument("--do", action="store_true")


def now() -> str:
    return datetime.now(UTC).isoformat()


def experiment_path(plan: CleanPlan) -> Path:
    return plan.root / "results" / plan.experiment


def finish(plan: CleanPlan, state: State):
    event = Event(now(), state.revision, "clean", plan.detail)
    after = mark_ready(state, plan.runs, event)
    after = clear_abort(after, plan.trial, plan.as_of)
    if after != state and after.history == state.history:
        after = replace(after, history=(*state.history, event))
    return after, after


def delete(run: Path) -> None:
    if run.is_symlink():
        raise Refused("run_symlink", f"Refusing to follow run symlink {run}.", str(run))
    if not run.is_dir():
        return
    for path in run.iterdir():
        if path.name == "cfg.yaml":
            continue
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def size(run: Path) -> int:
    if run.is_symlink():
        raise Refused("run_symlink", f"Refusing to follow run symlink {run}.", str(run))
    if not run.is_dir():
        return 0
    total = 0
    for directory, _, files in os.walk(run, followlinks=False):
        total += sum(
            (Path(directory) / name).lstat().st_size
            for name in files
            if name != "cfg.yaml"
        )
    return total


def selected_size(plan: CleanPlan) -> int:
    experiment = experiment_path(plan)
    if not plan.artifacts:
        return 0
    return sum(size(experiment / run.trial / f"{run.n:02d}") for run in plan.runs)


def result(plan: CleanPlan) -> dict[str, Any]:
    name = plan.experiment
    counts: dict[str, int] = {}
    for run in plan.runs:
        value = plan.state.runs[run]
        status = (
            value.outcome if isinstance(value, Ended) else type(value).__name__.upper()
        )
        counts[status] = counts.get(status, 0) + 1
    return {
        "target": f"{name}/{plan.trial}" if plan.trial else name,
        "as_of": plan.as_of,
        "revision": plan.revision,
        "crashed_only": plan.crashed_only,
        "artifacts": plan.artifacts,
        "selected": len(plan.runs),
        "counts": counts,
        "bytes": plan.bytes,
        "clears_abort": plan.clears_abort,
        "runs": [f"{name}/{run.trial}/{run.n:02d}" for run in plan.runs],
        "active_hubs": len(plan.state.hubs),
    }


def apply_command(args, ref, revision: int) -> str:
    parts = ["mco", "clean", ref_path(ref), "--path", str(args.path.resolve())]
    if args.crashed_only:
        parts.append("--crashed-only")
    if args.artifacts:
        parts.append("--artifacts")
    parts += ["--as-of", str(revision), "--do"]
    return shlex.join(parts)


def make_plan(args, ref: Ref, state: State) -> CleanPlan:
    trial = find_trial(state, ref) if ref.trial else None
    revision = args.as_of if args.as_of is not None else state.revision
    runs: tuple[RunId, ...] = cleanable(
        state, trial, args.crashed_only, args.artifacts, revision
    )
    probe = clear_abort(state, trial, revision)
    before = state.control if trial is None else state.trials[trial].control
    after = probe.control if trial is None else probe.trials[trial].control
    detail = {
        "target": "experiment" if trial is None else "trial",
        "trial": trial,
        "crashed_only": args.crashed_only,
        "artifacts": args.artifacts,
        "as_of": revision,
    }
    plan = CleanPlan(
        args.path.resolve(),
        ref.experiment,
        trial,
        state,
        runs,
        revision,
        state.revision,
        args.crashed_only,
        args.artifacts,
        before != after,
        detail,
        0,
    )
    return replace(plan, bytes=selected_size(plan))


def apply(plan: CleanPlan) -> None:
    experiment = experiment_path(plan)
    if plan.artifacts:
        store.transact(
            experiment, lambda state: (mark_cleaning(state, plan.runs), None)
        )
        for run in plan.runs:
            delete(experiment / run.trial / f"{run.n:02d}")
    store.transact(experiment, lambda state: finish(plan, state))


def run(args: argparse.Namespace) -> Report:
    ref = parse_ref(args.target)
    if ref.n is not None:
        raise Refused(
            "invalid_target", "Clean accepts an experiment or trial, not one run."
        )
    experiment = args.path.resolve() / "results" / ref.experiment
    with store.administer(experiment):
        plan = make_plan(args, ref, store.read(experiment))
        changed = bool(plan.runs) or plan.clears_abort
        if args.do and changed:
            apply(plan)
        outcome = "unchanged" if not changed else "applied" if args.do else "planned"
        warnings = tuple(
            Note(
                "trial_still_aborted",
                f"{name} remains aborted; clean or retire it separately.",
                f"{ref.experiment}/{name}",
            )
            for name, value in plan.state.trials.items()
            if plan.trial is None and value.control == "abort"
        )
        next = (apply_command(args, ref, plan.as_of),) if outcome == "planned" else ()
        return Report("clean", outcome, result(plan), warnings, next=next)


def show(result: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    if outcome == "unchanged":
        return paint(
            f"Nothing to clean for {result['target']}", text.outcome_style(outcome)
        )
    verb = paint(
        "Cleaned" if outcome == "applied" else "Would clean",
        text.outcome_style(outcome),
    )
    lines = [
        f"{verb} {result['target']}: {result['selected']} runs selected, {result['bytes']} bytes",
        "",
        text.table(
            ["State", "Runs"],
            [[state, count] for state, count in result["counts"].items()],
            paint,
        ),
        f"  clear abort  {'yes' if result['clears_abort'] else 'no'}",
        f"  as of        revision {result['as_of']}",
    ]
    if outcome == "planned":
        lines += ["", "Dry run: nothing was changed. To apply:"]
    return "\n".join(lines)
