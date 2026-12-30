import json
from dataclasses import asdict
from typing import Any

from mco.model import (
    Cleaning,
    Ended,
    Event,
    Exit,
    Hub,
    Ready,
    Run,
    RunId,
    Running,
    State,
    Trial,
)
from mco.report import Refused

SCHEMA = 1


def encode_run(run: Run) -> dict[str, Any]:
    match run:
        case Ready():
            return {"status": "READY"}
        case Cleaning():
            return {"status": "CLEANING"}
        case Running(hub=hub, claim=claim, claimed_at=claimed_at):
            return {
                "status": "RUNNING",
                "hub": hub,
                "claim": claim,
                "claimed_at": claimed_at,
            }
        case Ended() as ended:
            return {
                "status": ended.outcome,
                "hub": ended.hub,
                "claim": ended.claim,
                "claimed_at": ended.claimed_at,
                "ended": ended.ended,
                "ended_at": ended.ended_at,
                "exit": asdict(ended.exit),
            }


def decode_run(data: dict[str, Any]) -> Run:
    status = data["status"]
    match status:
        case "READY":
            return Ready()
        case "CLEANING":
            return Cleaning()
        case "RUNNING":
            return Running(data["hub"], data["claim"], data["claimed_at"])
        case "DONE" | "FAILED" | "ABORTED":
            return Ended(
                status,
                data["hub"],
                data["claim"],
                data["claimed_at"],
                data["ended"],
                data["ended_at"],
                Exit(**data["exit"]),
            )
        case _:
            raise Refused("unknown_run", f"Unknown run state {status!r}.")


def run_name(run: RunId) -> str:
    return f"{run.trial}/{run.n:02d}"


def decode_run_name(name: str) -> RunId:
    trial, separator, raw_n = name.rpartition("/")
    if not separator or not trial:
        raise Refused("invalid_run", f"Invalid run path {name!r}.", name)
    try:
        return RunId(int(raw_n), trial)
    except ValueError as error:
        raise Refused("invalid_run", f"Invalid run path {name!r}.", name) from error


def dump(state: State) -> str:
    return json.dumps(
        {
            "schema": SCHEMA,
            "revision": state.revision,
            "control": state.control,
            "runs_per_trial": state.runs_per_trial,
            "trials": {name: asdict(trial) for name, trial in state.trials.items()},
            "runs": {
                run_name(name): encode_run(run) for name, run in state.runs.items()
            },
            "hubs": {name: asdict(hub) for name, hub in state.hubs.items()},
            "history": [asdict(event) for event in state.history],
        },
        indent=1,
    )


def load(text: str) -> State:
    data = json.loads(text)
    if data.get("schema") != SCHEMA:
        raise Refused(
            "unknown_schema",
            f"Expected state schema {SCHEMA}, found {data.get('schema')!r}.",
        )
    return State(
        revision=data["revision"],
        runs_per_trial=data["runs_per_trial"],
        control=data["control"],
        trials={name: Trial(**trial) for name, trial in data["trials"].items()},
        runs={
            decode_run_name(name): decode_run(run) for name, run in data["runs"].items()
        },
        hubs={
            name: Hub(**{**hub, "gpus": tuple(hub["gpus"])})
            for name, hub in data["hubs"].items()
        },
        history=tuple(Event(**event) for event in data["history"]),
    )
