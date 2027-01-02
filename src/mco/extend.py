import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mco import envs, snapshot, stage, store
from mco import grid as grids
from mco import text as text_tools
from mco.cfg import load_yaml
from mco.grid import Variant, combine, trial_key
from mco.model import Event, RunId, State
from mco.refs import Ref, find_trial, parse_ref, ref_path
from mco.report import Note, Refused, Report
from mco.state import Addition, add, more_runs, more_trials, replacements


@dataclass(frozen=True, slots=True)
class ExtendPlan:
    root: Path
    experiment: str
    original: State
    addition: Addition
    source: snapshot.Source
    env: envs.Env
    options: tuple[str, ...]
    at: str
    before: Mapping[str, int]
    entrypoint: str = "train.py"
    new_source: bool = False
    new_env: bool = False
    warnings: tuple[Note, ...] = ()
    variants: tuple[Variant, ...] = ()
    grid_files: tuple[str, ...] = ()


def path(plan: ExtendPlan) -> Path:
    return plan.root / "results" / plan.experiment


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target")
    parser.add_argument("config", nargs="?", type=Path)
    parser.add_argument("--runs", type=int)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--entrypoint")
    parser.add_argument("--replace-retired", action="store_true")
    parser.add_argument("--env", type=Path)
    parser.add_argument("--group", action="append", default=[])
    parser.add_argument("--extra", action="append", default=[])
    parser.add_argument("--do", action="store_true")


def experiment(root: Path, ref: Ref) -> Path:
    return root / "results" / ref.experiment


def latest(state: State, experiment: Path) -> tuple[snapshot.Source, envs.Env, str]:
    if not state.trials:
        raise Refused(
            "empty_experiment", "The experiment has no trials.", str(experiment)
        )
    trial = state.trials[max(state.trials)]
    env_path = experiment.parent.parent / ".venvs" / trial.env
    source = snapshot.restore(experiment / "src" / trial.source)
    if source.id != trial.source:
        raise Refused(
            "source_transfer", "Stored source identity differs from its files."
        )
    env = envs.Env(
        trial.env,
        env_path,
        env_path.resolve() if env_path.is_symlink() else None,
        env_path.exists(),
    )
    return source, env, trial.entrypoint


def plan_runs(args: argparse.Namespace, ref: Ref, state: State) -> ExtendPlan:
    root = args.path.resolve()
    target = experiment(root, ref)
    if ref.n is not None:
        raise Refused(
            "invalid_target",
            "Extend a trial or an experiment, not one run.",
            ref_path(ref),
        )
    if ref.trial:
        trials = [find_trial(state, ref)]
    else:
        trials = [
            name for name, trial in state.trials.items() if trial.control != "retire"
        ]
    runs = more_runs(state, trials, args.runs)
    configs = {}
    before = {}
    for name in trials:
        configs[name] = load_yaml((target / name / "00/cfg.yaml").read_text())
        before[name] = sum(run.trial == name for run in state.runs)
    source, env, _ = latest(state, target)
    total = args.runs if ref.trial is None else state.runs_per_trial
    addition = Addition({}, configs, runs, total)
    at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return ExtendPlan(
        root,
        ref.experiment,
        state,
        addition,
        source,
        env,
        (),
        at,
        before,
        entrypoint=latest(state, target)[2],
    )


def plan_trials(args: argparse.Namespace, ref: Ref, state: State) -> ExtendPlan:
    if ref.trial is not None:
        raise Refused(
            "invalid_target", "New trials extend the whole experiment.", ref_path(ref)
        )
    if args.config is None:
        raise Refused("config_required", "Provide a configuration directory or --runs.")
    root = args.path.resolve()
    target = experiment(root, ref)
    options = tuple(flag for group in args.group for flag in ("--group", group))
    options += tuple(flag for extra in args.extra for flag in ("--extra", extra))
    warnings = ()
    if args.source is not None:
        source = (
            snapshot.restore(args.source)
            if (args.source / ".mco/source.json").is_file()
            else snapshot.scan(args.source)
        )
        env = envs.identify(source, root, args.env, options)
        entrypoint = snapshot.entrypoint(source, args.entrypoint or "train.py")
        new_source = not (target / "src" / source.id).exists()
        new_env = not env.ready
    else:
        if args.env or options or args.entrypoint:
            raise Refused("source_required", "Environment options require --source.")
        source, env, entrypoint = latest(state, target)
        local = snapshot.scan(Path.cwd())
        new_source = new_env = False
        if local.id != source.id:
            warnings = (
                Note(
                    "source_changed",
                    f"Local source differs from {source.id}; new trials use the existing snapshot.",
                    ref.experiment,
                ),
            )
    default, loaded = stage.read_configs(args.config.resolve())
    variants = combine(default, loaded)
    create = replacements if args.replace_retired else more_trials
    trials = create(state, variants, source.id, env.id, entrypoint)
    for trial in trials.values():
        if trial.replaces and trial.key == state.trials[trial.replaces].key:
            raise Refused(
                "replacement_identical",
                "A replacement needs changed source, environment, or configuration.",
                trial.replaces,
            )
    configs = {
        trial_key(variant.config, source.id, env.id, entrypoint): variant.config
        for variant in variants
    }
    resolved = {name: configs[trial.key] for name, trial in trials.items()}
    runs = tuple(RunId(n, name) for name in trials for n in range(state.runs_per_trial))
    addition = Addition(trials, resolved, runs, state.runs_per_trial)
    at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return ExtendPlan(
        root,
        ref.experiment,
        state,
        addition,
        source,
        env,
        options,
        at,
        {},
        entrypoint,
        new_source,
        new_env,
        warnings,
        variants,
        tuple(str(grid.path) for grid in loaded if grid.path),
    )


def plan(args: argparse.Namespace) -> ExtendPlan:
    ref = parse_ref(args.target)
    state = store.read(experiment(args.path.resolve(), ref))
    if args.runs is not None:
        if any(
            (
                args.config,
                args.source,
                args.replace_retired,
                args.env,
                args.entrypoint,
                args.group,
                args.extra,
            )
        ):
            raise Refused(
                "mixed_extension",
                "--runs cannot be combined with a new grid or source.",
            )
        return plan_runs(args, ref, state)
    return plan_trials(args, ref, state)


def result(plan: ExtendPlan) -> dict[str, Any]:
    trials = {**plan.original.trials, **plan.addition.trials}
    origins = grids.origins(plan.variants, plan.source.id, plan.env.id, plan.entrypoint)
    selected = sorted(
        {run.trial for run in plan.addition.runs} | set(plan.addition.trials)
    )
    rows = []
    for name in selected:
        new_runs = [run.n for run in plan.addition.runs if run.trial == name]
        rows.append(
            {
                "trial": f"{plan.experiment}/{name}",
                "hps": trials[name].hps,
                "new": name in plan.addition.trials,
                "new_runs": new_runs,
                "runs_before": plan.before.get(name, 0),
                "runs_total": plan.before.get(name, 0) + len(new_runs),
                "grid": origins.get(trials[name].key),
            }
        )
    return {
        "experiment": plan.experiment,
        "path": str(path(plan)),
        "source": {
            "id": plan.source.id,
            "new": plan.new_source,
            "files": len(plan.source.files),
            "project": plan.source.project.as_posix(),
        },
        "env": {"id": plan.env.id, "new": plan.new_env},
        "entrypoint": plan.entrypoint,
        "grids": list(plan.grid_files),
        "totals": {
            "new_trials": len(plan.addition.trials),
            "new_runs": len(plan.addition.runs),
        },
        "trials": rows,
        "active_hubs": len(plan.original.hubs),
    }


def apply(plan: ExtendPlan) -> None:
    with store.administer(path(plan)):
        _apply(plan)


def _apply(plan: ExtendPlan) -> None:
    target = path(plan)
    event = Event(
        plan.at,
        0,
        "extend",
        {"source": plan.source.id, "env": plan.env.id},
    )
    # Reject a stale plan before it can replace any artifacts.
    add(store.read(target), plan.addition, event)
    if plan.new_source:
        snapshot.take(plan.source, target / "src" / plan.source.id)
    if plan.new_env:
        envs.provide(plan.env, plan.source, plan.options)
    used = {run.trial for run in plan.addition.runs}
    all_trials = {**plan.original.trials, **plan.addition.trials}
    environments = {
        trial.env: plan.root / ".venvs" / trial.env
        for name, trial in all_trials.items()
        if name in used
    }
    stage.materialize(target, plan.addition, environments)
    store.transact(target, lambda state: (add(state, plan.addition, event), None))


def run(args: argparse.Namespace) -> Report:
    ref = parse_ref(args.target)
    target = experiment(args.path.resolve(), ref)
    if not store.state_path(target).is_file():
        # Locking must not create .mco/ for a nonexistent experiment.
        store.read(target)
    with store.administer(target):
        current = plan(args)
        changed = bool(current.addition.trials or current.addition.runs)
        changed |= current.addition.runs_per_trial != current.original.runs_per_trial
        if args.do and changed:
            _apply(current)
        outcome = "unchanged" if not changed else "applied" if args.do else "planned"
        next = ()
        if args.do and changed and not current.original.hubs:
            next = (f"mco go {current.experiment} --path {current.root} --do",)
        return Report("extend", outcome, result(current), current.warnings, next=next)


def show(data: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    rendered = stage.show(data, outcome, paint, tty)
    first, *rest = rendered.splitlines()
    if outcome == "unchanged":
        first = paint(
            f"Nothing to do: {data['experiment']} is already extended.",
            text_tools.outcome_style(outcome),
        )
    else:
        totals = data["totals"]
        verb = paint(
            "Extended" if outcome == "applied" else "Would extend",
            text_tools.outcome_style(outcome),
        )
        first = f"{verb} {data['experiment']}: {totals['new_trials']} new trials, {totals['new_runs']} new runs"
    return "\n".join([first, *rest])
