import argparse
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mco import store, text
from mco.model import Cleaning, Ended, Ready, Run, RunId, Running, State
from mco.refs import parse_ref, runs_in
from mco.report import Note, Refused, Report
from mco.store import Heartbeat

STATES = ("READY", "RUNNING", "DONE", "FAILED", "ABORTED", "CLEANING")
STATUS_STYLES = {
    "DONE": "green",
    "FAILED": "red",
    "ABORTED": "yellow",
    "CLEANING": "yellow",
}


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target", nargs="?")
    parser.add_argument("--failed", action="store_true")
    parser.add_argument("--stale", action="store_true")
    parser.add_argument("--hosts", nargs="+")


def count(runs: Iterable[Run]) -> dict[str, int]:
    values = tuple(runs)
    return {
        state: sum(
            isinstance(run, Ready)
            if state == "READY"
            else isinstance(run, Running)
            if state == "RUNNING"
            else isinstance(run, Cleaning)
            if state == "CLEANING"
            else isinstance(run, Ended) and run.outcome == state
            for run in values
        )
        for state in STATES
    }


def aggregate(row, state: str, paint):
    value = row["counts"][state]
    return paint(value, STATUS_STYLES.get(state) if value else None)


def stale(value: str, paint):
    return value + paint(" (stale)", "yellow")


def last_seen(row, now: str, paint):
    age = text.ago(row["last_seen"], now) if row["last_seen"] else "-"
    return stale(age, paint) if row["stale"] and row["last_seen"] else age


def columns(rows):
    return (
        *STATES[:2],
        *(state for state in STATES[2:-1] if any(row["counts"][state] for row in rows)),
    )


def is_stale(heartbeat: Heartbeat | None, now: str) -> bool:
    if heartbeat is None:
        return True
    current = datetime.fromisoformat(now)
    previous = datetime.fromisoformat(heartbeat.at)
    return (current - previous).total_seconds() > 60


def active_runs(state: State):
    return (
        run
        for run, value in state.runs.items()
        if state.trials[run.trial].control != "retire"
    )


def row(run: RunId, value: Run, state: State):
    if isinstance(value, Ready):
        return "READY", None
    if isinstance(value, Cleaning):
        return "CLEANING", None
    if isinstance(value, Running):
        return "RUNNING", value
    return value.outcome, value


def stale_runs(state: State, beats, now):
    return sum(
        isinstance(value, Running) and is_stale(beats.get(value.hub), now)
        for value in state.runs.values()
    )


def experiment_row(name: str, state: State, beats, now) -> dict[str, Any]:
    runs = tuple(active_runs(state))
    return {
        "experiment": name,
        "revision": state.revision,
        "control": state.control,
        "trials": sum(trial.control != "retire" for trial in state.trials.values()),
        "retired_trials": sum(
            trial.control == "retire" for trial in state.trials.values()
        ),
        "runs": len(runs),
        "counts": count(state.runs[run] for run in runs),
        "stale_runs": stale_runs(state, beats, now),
    }


def hub_rows(name: str, state: State, beats, now) -> list[dict[str, Any]]:
    return [
        {
            "hub": id,
            "experiment": name,
            "host": hub.host,
            "control": hub.control,
            "running": sum(
                isinstance(run, Running) and run.hub == id
                for run in state.runs.values()
            ),
            "max_procs": hub.max_procs,
            "procs_per_gpu": hub.procs_per_gpu,
            "gpus": list(hub.gpus),
            "last_seen": beats[id].at if id in beats else None,
            "stale": is_stale(beats.get(id), now),
        }
        for id, hub in state.hubs.items()
    ]


def trial_rows(name: str, state: State) -> list[dict[str, Any]]:
    return [
        {
            "trial": f"{name}/{trial}",
            "hps": value.hps,
            "source": value.source,
            "env": value.env,
            "control": value.control,
            "replaces": f"{name}/{value.replaces}" if value.replaces else None,
            "counts": count(run for id, run in state.runs.items() if id.trial == trial),
        }
        for trial, value in state.trials.items()
    ]


def load(root: Path, target: str | None):
    directory = root / "results"
    if not directory.is_dir():
        raise Refused("no_project", f"No results directory under {root}.")
    if target:
        ref = parse_ref(target)
        return {ref.experiment: store.read(directory / ref.experiment)}, ref
    return {
        path.name: store.read(path)
        for path in sorted(directory.iterdir())
        if (path / ".mco/state.json").is_file()
    }, None


def run_records(
    name: str,
    state: State,
    beats,
    now: str,
    root: Path,
    selected: Iterable[RunId],
) -> list[dict[str, Any]]:
    records = []
    for id in selected:
        value = state.runs[id]
        status, current = row(id, value, state)
        stale = isinstance(value, Running) and is_stale(beats.get(value.hub), now)
        trial = state.trials[id.trial]
        records.append(
            {
                "run": f"{name}/{id.trial}/{id.n:02d}",
                "status": status,
                "stale": stale,
                "hub": current.hub if current else None,
                "claimed_at": current.claimed_at if current else None,
                "ended_at": current.ended_at if isinstance(current, Ended) else None,
                "exit": asdict(current.exit) if isinstance(current, Ended) else None,
                "path": str(root / "results" / name / id.trial / f"{id.n:02d}"),
                "hps": trial.hps,
                "source": trial.source,
                "env": trial.env,
            }
        )
    return records


def run(args: argparse.Namespace) -> Report:
    root = args.path.resolve()
    states, ref = load(root, args.target)
    now = datetime.now(UTC).isoformat()
    beats = {name: store.heartbeats(root / "results" / name) for name in states}
    if (args.failed or args.stale) and (ref is None or ref.n is not None):
        raise Refused(
            "invalid_target", "--failed and --stale accept an experiment or trial."
        )
    experiments = [
        experiment_row(name, state, beats[name], now) for name, state in states.items()
    ]
    hubs = [
        row
        for name, state in states.items()
        for row in hub_rows(name, state, beats[name], now)
        if not args.hosts or row["host"] in args.hosts
    ]
    result = {
        "read_at": now,
        "experiments": experiments,
        "hubs": hubs,
        "level": "project"
        if ref is None
        else "experiment"
        if ref.trial is None
        else "run"
        if ref.n is not None
        else "trial",
    }
    if ref is not None and ref.trial is None and not (args.failed or args.stale):
        result["trials"] = [
            row for name, state in states.items() for row in trial_rows(name, state)
        ]
    elif ref is not None:
        state = states[ref.experiment]
        selected = runs_in(state, ref)
        records = run_records(
            ref.experiment, state, beats[ref.experiment], now, root, selected
        )
        if args.failed:
            records = [run for run in records if run["status"] == "FAILED"]
        if args.stale:
            records = [run for run in records if run["stale"]]
        result["runs"] = records
    warnings = []
    next = []
    for row in hubs:
        if row["stale"]:
            warnings.append(
                Note(
                    "hub_stale",
                    f"{row['hub']} is stale. Its {row['running']} runs may no longer be running.",
                    row["hub"],
                )
            )
            if ref:
                next.append(f"mco stats {ref.experiment} --stale")
    failed = sum(row["counts"]["FAILED"] for row in experiments)
    if failed:
        warnings.append(
            Note(
                "runs_failed",
                f"{failed} run(s) failed.",
                ref.experiment if ref else None,
            )
        )
        if ref:
            next.append(f"mco stats {ref.experiment} --failed")
    cleaning = sum(row["counts"]["CLEANING"] for row in experiments)
    if cleaning:
        action = "run is" if cleaning == 1 else "runs are"
        warnings.append(
            Note(
                "runs_cleaning",
                f"{cleaning} {action} unavailable pending artifact cleanup.",
                ref.experiment if ref else None,
            )
        )
    return Report("stats", "ok", result, tuple(warnings), next=tuple(next))


def show(result: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    sections = []
    rows = result["experiments"]
    states = columns(rows)
    header = [
        "Experiment",
        "Trials",
        "Runs",
        *(state.capitalize() for state in states),
    ]
    sections.append(
        text.table(
            header,
            [
                [
                    row["experiment"],
                    row["trials"],
                    row["runs"],
                    *[aggregate(row, state, paint) for state in states],
                ]
                for row in rows
            ],
            paint,
        )
    )
    if result["hubs"]:
        sections.append(
            "Hubs\n"
            + text.table(
                ["Hub", "Control", "Procs", "GPUs", "Last Seen"],
                [
                    [
                        row["hub"],
                        row["control"],
                        f"{row['running']}/{row['max_procs']}",
                        ",".join(map(str, row["gpus"])),
                        last_seen(row, result["read_at"], paint),
                    ]
                    for row in result["hubs"]
                ],
                paint,
            )
        )
    if result.get("trials"):
        keys = list(
            dict.fromkeys(key for row in result["trials"] for key in row["hps"])
        )
        states = columns(result["trials"])
        sections.append(
            "Trials\n"
            + text.table(
                ["Trial", "Control", *(state.capitalize() for state in states), *keys],
                [
                    [
                        row["trial"].split("/")[-1].split("_")[0],
                        row["control"],
                        *[aggregate(row, state, paint) for state in states],
                        *[str(row["hps"].get(key, "")) for key in keys],
                    ]
                    for row in result["trials"]
                ],
                paint,
            )
        )
    if result.get("runs"):
        if result["level"] == "run":
            return run_detail(result, paint)
        sections.append(run_table(result, paint))
    return "\n\n".join(sections)


def run_detail(result: Mapping[str, Any], paint) -> str:
    run = result["runs"][0]
    pieces = [run["run"], ""]
    status = paint(run["status"], STATUS_STYLES.get(run["status"]))
    if run["exit"]:
        code = run["exit"]["code"]
        status += (
            f", exit code {code}"
            if code is not None
            else f", signal {-run['exit']['signal']}"
        )
    if run["stale"]:
        status = stale(status, paint)
    pieces.append(f"  status  {status}")
    if run["ended_at"]:
        pieces.append(f"  time    ended {text.ago(run['ended_at'], result['read_at'])}")
    elif run["claimed_at"]:
        pieces.append(
            f"  time    claimed {text.ago(run['claimed_at'], result['read_at'])}"
        )
    pieces.append(f"  hub     {run['hub'] or '-'}")
    if run["exit"] and run["exit"]["error"]:
        pieces.append(f"  error   {run['exit']['error']}")
    pieces.append(
        "  hps     " + "  ".join(f"{key}={value}" for key, value in run["hps"].items())
    )
    pieces.append(f"  source  {run['source']}")
    pieces.append(f"  env     {run['env']}")
    pieces.append(f"  files   {run['path']}")
    return "\n".join(pieces)


def run_table(result: Mapping[str, Any], paint) -> str:
    experiment = result["experiments"][0]["experiment"]
    rows = []
    for run in result["runs"]:
        trial, number = run["run"][len(experiment) + 1 :].rsplit("/", 1)
        short = f"{trial.split('_', 1)[0]}/{number}"
        exit = run["exit"]
        code = (
            "-"
            if exit is None
            else exit["code"]
            if exit["code"] is not None
            else exit["signal"]
        )
        status = paint(run["status"], STATUS_STYLES.get(run["status"]))
        if run["stale"]:
            status = stale(status, paint)
        rows.append(
            [
                short,
                status,
                run["hub"] or "-",
                str(code),
                text.ago(run["ended_at"], result["read_at"])
                if run["ended_at"]
                else "-",
                exit["error"] or "-" if exit else "-",
            ]
        )
    return "Runs\n" + text.table(
        ["Run", "Status", "Hub", "Exit", "Ended", "Error"], rows, paint
    )
