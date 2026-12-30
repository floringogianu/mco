import argparse
import shutil
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mco import envs as environments
from mco import grid as grids
from mco import snapshot
from mco import text as text_tools
from mco.cfg import dump_yaml, load_yaml
from mco.envs import Env
from mco.grid import Grid, Variant, combine, trial_key
from mco.model import Event, RunId, State
from mco.refs import ordinal
from mco.report import Note, Refused, Report
from mco.snapshot import Source
from mco.state import Addition, add, more_trials
from mco.store import administer, create, read, state_path

MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)


@dataclass(frozen=True, slots=True)
class StagePlan:
    experiment: str
    root: Path
    source: Source
    env: Env
    entrypoint: str
    options: tuple[str, ...]
    addition: Addition
    at: str
    variants: tuple[Variant, ...]
    grid_files: tuple[str, ...]
    existing: State | None = None
    source_new: bool = True


def experiment_path(plan: StagePlan) -> Path:
    return plan.root / "results" / plan.experiment


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("config", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--name")
    parser.add_argument("--env", type=Path)
    parser.add_argument("--entrypoint", default="train.py")
    parser.add_argument("--group", action="append", default=[])
    parser.add_argument("--extra", action="append", default=[])
    parser.add_argument("--do", action="store_true")


def read_configs(directory: Path):
    directory = directory.resolve()
    working = Path.cwd().resolve()

    def display(path: Path) -> Path:
        try:
            return path.relative_to(working)
        except ValueError:
            return path

    path = directory / "default.yaml"
    if not path.is_file():
        display_directory = display(directory)
        raise Refused(
            "config_missing",
            f"No default.yaml in {display_directory}.",
            str(display_directory),
        )
    default = load_yaml(path.read_text())
    if not isinstance(default, dict):
        raise Refused(
            "invalid_config",
            "Configuration roots must be mappings.",
            str(display(path)),
        )
    paths = [
        *(path for path in (directory / "grid.yaml",) if path.is_file()),
        *sorted(directory.glob("grid_*.yaml"), key=lambda path: path.name),
    ]
    grids = []
    for path in paths:
        values = load_yaml(path.read_text())
        if not isinstance(values, dict):
            raise Refused(
                "invalid_config",
                "Configuration roots must be mappings.",
                str(display(path)),
            )
        grids.append(Grid(display(path), values))
    return default, tuple(grids) or (Grid(None, {}),)


def plan(
    args: argparse.Namespace,
    root: Path,
    now: datetime,
    environment: Env | None = None,
    existing: State | None = None,
):
    root = root.resolve()
    config = args.config.resolve()
    default, grids = read_configs(config)
    variants = combine(default, grids)
    name = args.name or f"{MONTHS[now.month - 1]}{now.day:02d}_{config.name}"
    if not name or "/" in name or name in {".", ".."}:
        raise Refused("invalid_name", f"Invalid experiment name {name!r}.", name)
    if args.runs < 1:
        raise Refused("invalid_runs", "--runs must be at least 1.")
    options = tuple(flag for group in args.group for flag in ("--group", group))
    options += tuple(flag for extra in args.extra for flag in ("--extra", extra))
    source_root = getattr(args, "inbox", None) or Path.cwd()
    source = (
        snapshot.restore(source_root)
        if (source_root / ".mco/source.json").is_file()
        else snapshot.scan(source_root)
    )
    env = environment or environments.identify(source, root, args.env, options)
    entrypoint = snapshot.entrypoint(source, args.entrypoint)
    empty = State(0, args.runs)
    trials = more_trials(empty, variants, source.id, env.id, entrypoint)
    experiment = root / "results" / name

    if state_path(experiment).exists():
        from mco.store import read

        current = read(experiment)
        same_keys = {trial.key for trial in current.trials.values()} == {
            trial.key for trial in trials.values()
        }
        same_runs = current.runs_per_trial == args.runs and all(
            sum(run.trial == trial for run in current.runs) == args.runs
            for trial in current.trials
        )
        if not same_keys or not same_runs:
            raise Refused(
                "experiment_exists",
                f"{name} differs; use extend or --name.",
                name,
            )
        trials = {}
        existing = current
    names = tuple(trials)
    runs = tuple(RunId(n, trial) for trial in names for n in range(args.runs))
    by_key = {
        trial_key(variant.config, source.id, env.id, entrypoint): variant.config
        for variant in variants
    }
    configs = {name: by_key[trial.key] for name, trial in trials.items()}
    addition = Addition(trials, configs, runs, args.runs)
    at = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return StagePlan(
        name,
        root,
        source,
        env,
        entrypoint,
        options,
        addition,
        at,
        variants,
        tuple(str(grid.path) for grid in grids if grid.path),
        existing,
        not (experiment / "src" / source.id).exists(),
    )


def notes(plan: StagePlan) -> tuple[Note, ...]:
    result = []
    if plan.source.size > 50 * 1024 * 1024:
        result.append(
            Note(
                "large_snapshot",
                "The source snapshot is larger than 50 MB.",
                plan.source.id,
            )
        )
    if plan.env.origin is not None and not plan.env.origin.is_relative_to(plan.root):
        result.append(
            Note(
                "env_outside_root",
                "The environment is outside the project root and may not be visible on other hosts.",
                str(plan.env.origin),
            )
        )
    if plan.env.lock is not None:
        result.append(
            Note(
                "lock_generated",
                "No uv.lock existed; a later stage may resolve newer versions.",
                plan.experiment,
            )
        )
    return tuple(result)


def result(plan: StagePlan) -> dict[str, Any]:
    origins = grids.origins(plan.variants, plan.source.id, plan.env.id, plan.entrypoint)
    if plan.existing is None:
        trials = [
            {
                "trial": f"{plan.experiment}/{trial}",
                "hps": value.hps,
                "new": True,
                "new_runs": [run.n for run in plan.addition.runs if run.trial == trial],
                "grid": origins.get(value.key),
            }
            for trial, value in plan.addition.trials.items()
        ]
    else:
        trials = [
            {
                "trial": f"{plan.experiment}/{trial}",
                "hps": value.hps,
                "new": False,
                "new_runs": [],
                "grid": origins.get(value.key),
            }
            for trial, value in plan.existing.trials.items()
        ]
    return {
        "experiment": plan.experiment,
        "path": str(experiment_path(plan)),
        "source": {
            "id": plan.source.id,
            "new": plan.source_new,
            "files": len(plan.source.files),
            "project": plan.source.project.as_posix(),
        },
        "env": {"id": plan.env.id, "new": not plan.env.ready},
        "entrypoint": plan.entrypoint,
        "grids": list(plan.grid_files),
        "totals": {
            "new_trials": len(plan.addition.trials),
            "new_runs": len(plan.addition.runs),
        },
        "trials": trials,
    }


def materialize(
    experiment: Path, addition: Addition, environments: Mapping[str, Path]
) -> None:
    trials = dict(addition.trials)
    if any(run.trial not in trials for run in addition.runs):
        trials = {**read(experiment).trials, **trials}

    def write(run: RunId) -> None:
        trial = trials[run.trial]
        out = experiment / run.trial / f"{run.n:02d}"
        if out.is_symlink() or out.is_file():
            out.unlink()
        elif out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        config = {
            **addition.configs[run.trial],
            "run_id": run.n,
            "out_dir": str(out),
            "src_dir": str(experiment / "src" / trial.source),
            "env_dir": str(environments[trial.env]),
            "hps": trial.hps,
            "entrypoint": trial.entrypoint,
        }
        (out / "cfg.yaml").write_text(dump_yaml(config))

    with ThreadPoolExecutor(max_workers=16) as pool:
        for _ in pool.map(write, addition.runs):
            pass


def apply(plan: StagePlan) -> None:
    experiment = experiment_path(plan)
    with administer(experiment):
        if plan.existing is not None:
            return
        if state_path(experiment).exists():
            raise Refused("experiment_exists", "The experiment changed while staging.")
        snapshot.take(plan.source, experiment / "src" / plan.source.id)
        environments.provide(plan.env, plan.source, plan.options)
        materialize(experiment, plan.addition, {plan.env.id: plan.env.path})
        event = Event(
            plan.at,
            0,
            "stage",
            {
                "source": {
                    "id": plan.source.id,
                    "commit": plan.source.commit,
                    "dirty": plan.source.dirty,
                },
                "env": plan.env.id,
                "entrypoint": plan.entrypoint,
            },
        )
        initial = State(0, plan.addition.runs_per_trial)
        create(experiment, add(initial, plan.addition, event))


def run(args: argparse.Namespace) -> Report:
    current = plan(args, args.path, datetime.now().astimezone())
    next = ()
    if args.do:
        apply(current)
    outcome = (
        "unchanged"
        if current.existing is not None
        else "applied"
        if args.do
        else "planned"
    )
    if args.do and current.existing is None:
        next = (f"mco go {current.experiment} --path {current.root} --do",)
    return Report("stage", outcome, result(current), notes(current), next=next)


def show(data: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    totals = data["totals"]
    if outcome == "unchanged":
        return paint(
            f"Nothing to do: {data['experiment']} already has those trials and runs.",
            text_tools.outcome_style(outcome),
        )
    verb = paint(
        "Staged" if outcome == "applied" else "Would stage",
        text_tools.outcome_style(outcome),
    )
    lines = [
        f"{verb} {data['experiment']}: {totals['new_trials']} trials x {totals['new_runs'] // max(1, totals['new_trials'])} runs = {totals['new_runs']} runs",
        "",
        f"  path         {data['path']}",
        f"  source       {data['source']['id']}  {'new, ' + str(data['source']['files']) + ' files' if data['source']['new'] else 'reused'}",
        f"  environment  {data['env']['id']}  {'new' if data['env']['new'] else 'reused'}",
        f"  entrypoint   {data['entrypoint']}",
        "",
    ]
    keys = list(dict.fromkeys(key for trial in data["trials"] for key in trial["hps"]))
    extended = any("runs_before" in trial for trial in data["trials"])
    header = ["Trial", "Runs", *(["New"] if extended else []), *keys]
    records = []
    for trial in data["trials"]:
        new = trial["new_runs"]
        interval = f"{new[0]:02d}..{new[-1]:02d}" if new else "-"
        count = (
            f"{trial['runs_before']} -> {trial['runs_total']}" if extended else interval
        )
        cells = [
            f"{ordinal(trial['trial'].rsplit('/', 1)[-1]):04d}",
            count,
            *([interval] if extended else []),
            *[str(trial["hps"].get(key, "")) for key in keys],
        ]
        records.append((trial["grid"], cells))
    if tty:
        records = text_tools.shorten(records, 18)
    rows = []
    groups = {}
    previous = None
    for record in records:
        if record is None:
            rows.append(["…"] * len(header))
            continue
        origin, cells = record
        if len(data["grids"]) > 1 and origin is not None and origin != previous:
            groups[len(rows)] = f"{Path(origin).name}:"
        previous = origin
        rows.append(cells)
    rendered = "\n".join([*lines, text_tools.table(header, rows, paint, groups)])
    if outcome == "planned":
        rendered += "\n\nDry run: nothing was changed. To apply:"
    return rendered
