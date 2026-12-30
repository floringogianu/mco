import argparse
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from mco import envs, procs, store, text
from mco.model import Hub, Ready
from mco.report import Name, Note, Refused, Report

HOST_STYLES = {
    "started": "green",
    "unchanged": "dim",
    "blocked": "red",
    "failed": "red",
}


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("experiment")
    parser.add_argument("--max-procs", type=int, default=1)
    parser.add_argument("--procs-per-gpu", type=int, default=0)
    parser.add_argument("--gpus", type=int, nargs="+", default=[])
    parser.add_argument("--hosts", nargs="+")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--do", action="store_true")


def host_name() -> str:
    return socket.gethostname().split(".")[0]


def available_gpus() -> tuple[int, ...]:
    result = subprocess.run(
        ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise Refused("gpus_unavailable", result.stderr.strip() or "Cannot query GPUs.")
    return tuple(int(line) for line in result.stdout.splitlines() if line.strip())


def check(experiment: Path, state, hub: Hub) -> tuple[Note, ...]:
    notes = []
    trial_set = [trial for trial in state.trials.values() if trial.control != "retire"]
    for source in {trial.source for trial in trial_set}:
        if not (experiment / "src" / source).is_dir():
            notes.append(
                Note("source_missing", f"Source snapshot {source} is missing.", source)
            )
    for id in {trial.env for trial in trial_set}:
        path = experiment.parent.parent / ".venvs" / id
        python = path / "bin/python"
        if not python.is_file():
            notes.append(
                Note("env_missing", f"Environment {id} has no bin/python.", id)
            )
            continue
        result = subprocess.run(
            [python, "-c", ""], capture_output=True, text=True, check=False
        )
        if result.returncode:
            notes.append(
                Note("env_broken", result.stderr.strip() or f"{id} does not start.", id)
            )
            continue
        if path.is_symlink():
            try:
                envs.check(envs.Env(id, path, path.resolve(), True))
            except Refused as error:
                notes.append(error.note)
    for gpu in hub.gpus:
        if gpu not in available_gpus():
            notes.append(Note("no_such_gpu", f"GPU {gpu} does not exist.", str(gpu)))
    return tuple(notes)


def situation(
    state, host: str, processes: tuple[procs.Marked, ...]
) -> Literal["free", "same", "other", "dead"]:
    roots = {process.hub for process in processes if process.run is None}
    for id, hub in state.hubs.items():
        if hub.host == host:
            return "same" if id in roots else "dead"
    return "other" if any(id not in state.hubs for id in roots) else "free"


def pending(state) -> bool:
    return state.control == "run" and any(
        state.trials[run.trial].control == "run" and isinstance(value, Ready)
        for run, value in state.runs.items()
    )


def tail(path: Path) -> str:
    try:
        return path.read_text(errors="replace")[-2000:].strip()
    except OSError:
        return ""


def start(experiment: Path, id: str, hub: Hub) -> None:
    args = [
        sys.executable,
        sys.argv[0],
        "hub",
        experiment.name,
        "--id",
        id,
        "--host",
        hub.host,
        "--max-procs",
        str(hub.max_procs),
        "--procs-per-gpu",
        str(hub.procs_per_gpu),
        *([argument for gpu in hub.gpus for argument in ("--gpus", str(gpu))]),
        "--path",
        str(experiment.parent.parent),
    ]
    log = experiment / ".mco" / "hubs" / f"{id}.log"
    environment = os.environ | {
        "MCO_HUB": id,
        "MCO_EXPERIMENT": str(experiment),
        "SPT_NOENV": "1",
    }
    environment.pop("MCO_RUN", None)
    with log.open("wb") as output:
        popen = subprocess.Popen(
            args,
            stdout=output,
            stderr=subprocess.STDOUT,
            env=environment,
            start_new_session=True,
        )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if (
                id in store.read(experiment).hubs
                or (experiment / ".mco" / "hubs" / f"{id}.json").exists()
            ):
                return
        except OSError:
            pass
        if popen.poll() is not None:
            break
        time.sleep(0.1)
    message = tail(log) or "The hub did not register within 30 seconds."
    raise Refused("hub_start_failed", message, id)


def run(args: argparse.Namespace) -> Report:
    root = args.path.resolve()
    experiment = root / "results" / args.experiment
    state = store.read(experiment)
    if args.max_procs < 1 or args.procs_per_gpu < 0:
        raise Refused("invalid_settings", "Process limits must be positive.")
    gpus = tuple(args.gpus)
    if gpus and not args.procs_per_gpu:
        raise Refused("procs_per_gpu_required", "--gpus requires --procs-per-gpu.")
    if args.procs_per_gpu and not gpus:
        needed = (args.max_procs + args.procs_per_gpu - 1) // args.procs_per_gpu
        gpus = available_gpus()[:needed]
    if args.max_procs > len(gpus) * args.procs_per_gpu and args.procs_per_gpu:
        raise Refused(
            "insufficient_gpus", "--max-procs does not fit on the selected GPUs."
        )
    hub = Hub(host_name(), args.max_procs, args.procs_per_gpu, gpus)
    diagnostics = list(check(experiment, state, hub))
    current = situation(state, hub.host, procs.marked())
    host = hub.host
    id = f"{host}-{secrets.token_hex(2)}"
    gpus_report = list(gpus)
    if diagnostics:
        status = "failed"
        errors = diagnostics
    elif current == "same":
        status = "unchanged"
        errors = ()
    elif current == "dead":
        status = "blocked"
        errors = (
            Note(
                "dead_hub",
                f"A dead hub for {args.experiment} is recorded on {host}.",
                host,
            ),
        )
    elif current == "other" and not args.force:
        status = "blocked"
        errors = (
            Note("other_hub_running", f"Another experiment has a hub on {host}.", host),
        )
    elif not pending(state):
        status = "unchanged"
        errors = ()
    elif args.do:
        start(experiment, id, hub)
        status = "started"
        errors = ()
    else:
        status = "ready"
        errors = ()
    row = {
        "host": host,
        "result": status,
        "hub": id if status == "started" else None,
        "gpus": gpus_report,
        "max_procs": args.max_procs,
    }
    result = {
        "experiment": args.experiment,
        "settings": {"max_procs": args.max_procs, "procs_per_gpu": args.procs_per_gpu},
        "hosts": [row],
    }
    next = ()
    if status == "blocked" and current == "dead":
        next = (f"mco abort {args.experiment} --hosts {host} --path {root} --do",)
    elif status == "blocked" and current == "other":
        next = (
            f"mco go {args.experiment} --max-procs {args.max_procs} --procs-per-gpu {args.procs_per_gpu} --force --path {root} --do",
        )
    outcome: Name
    if status == "started":
        outcome = "applied"
    elif status == "ready":
        outcome = "planned"
    elif status == "unchanged":
        outcome = "unchanged"
    else:
        outcome = "failed"
    return Report("go", outcome, result, errors=tuple(errors), next=next)


def show(result: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    rows = [
        [
            host["host"],
            paint(host["result"], HOST_STYLES.get(host["result"])),
            host["hub"] or "-",
            str(host["max_procs"]),
            ",".join(str(gpu) for gpu in host["gpus"]),
        ]
        for host in result["hosts"]
    ]
    if outcome == "unchanged":
        heading = f"Nothing to do for {result['experiment']}"
    elif outcome == "failed":
        heading = f"Could not start hubs for {result['experiment']}"
    else:
        heading = (
            "Would start" if outcome == "planned" else "Started"
        ) + f" hubs for {result['experiment']}"
    heading = paint(heading, text.outcome_style(outcome))
    table = text.table(["Host", "Result", "Hub", "Procs", "GPUs"], rows, paint)
    return f"{heading}\n\n{table}"
