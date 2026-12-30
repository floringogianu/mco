from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

Outcome = Literal["DONE", "FAILED", "ABORTED"]
ExperimentControl = Literal["run", "abort"]
TrialControl = Literal["run", "abort", "retire"]
HubControl = Literal["run", "drain", "abort"]


@dataclass(frozen=True, order=True, slots=True)
class RunId:
    """Sorts in claim order: run 00 of every trial comes before any run 01."""

    n: int
    trial: str


@dataclass(frozen=True, slots=True)
class Exit:
    code: int | None = None
    signal: int | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Ready:
    pass


@dataclass(frozen=True, slots=True)
class Running:
    hub: str
    claim: int
    claimed_at: str


@dataclass(frozen=True, slots=True)
class Ended:
    outcome: Outcome
    hub: str
    claim: int
    claimed_at: str
    ended: int
    ended_at: str
    exit: Exit


@dataclass(frozen=True, slots=True)
class Cleaning:
    pass


Run = Ready | Running | Ended | Cleaning


@dataclass(frozen=True, slots=True)
class Trial:
    key: str
    source: str
    env: str
    entrypoint: str
    hps: Mapping[str, Any]
    control: TrialControl = "run"
    replaces: str | None = None


@dataclass(frozen=True, slots=True)
class Hub:
    host: str
    max_procs: int
    procs_per_gpu: int
    gpus: tuple[int, ...]
    control: HubControl = "run"


@dataclass(frozen=True, slots=True)
class Event:
    at: str
    revision: int
    command: str
    detail: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class State:
    revision: int
    runs_per_trial: int
    control: ExperimentControl = "run"
    trials: Mapping[str, Trial] = field(default_factory=dict)
    runs: Mapping[RunId, Run] = field(default_factory=dict)
    hubs: Mapping[str, Hub] = field(default_factory=dict)
    history: tuple[Event, ...] = ()


@dataclass(frozen=True, slots=True)
class Finished:
    run: RunId
    claim: int
    outcome: Outcome
    exit: Exit
