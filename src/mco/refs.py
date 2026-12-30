import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mco.model import RunId, State
from mco.report import Refused


@dataclass(frozen=True, slots=True)
class Ref:
    experiment: str
    trial: str | None = None
    n: int | None = None


def ref_path(ref: Ref) -> str:
    trial = f"/{ref.trial}" if ref.trial is not None else ""
    run = f"/{ref.n:02d}" if ref.n is not None else ""
    return f"{ref.experiment}{trial}{run}"


def parse_ref(text: str) -> Ref:
    parts = text.split("/")
    if not 1 <= len(parts) <= 3 or any(
        not part or part in {".", ".."} for part in parts
    ):
        raise Refused(
            "invalid_ref", f"Expected EXPERIMENT[/TRIAL[/RUN]], got {text!r}.", text
        )
    if len(parts) < 3:
        return Ref(parts[0], parts[1] if len(parts) == 2 else None)
    if not parts[2].isdigit():
        raise Refused("invalid_ref", f"Invalid run ordinal in {text!r}.", text)
    n = int(parts[2])
    return Ref(parts[0], parts[1], n)


def ordinal(name: str) -> int:
    prefix = name.split("_", 1)[0]
    if not prefix.isdigit():
        raise Refused("invalid_trial", f"Trial has no ordinal: {name!r}.", name)
    return int(prefix)


def find_trial(state: State, ref: Ref) -> str:
    if ref.trial is None:
        raise Refused("trial_required", "A trial path is required.", ref_path(ref))
    if ref.trial in state.trials:
        return ref.trial
    if ref.trial.isdigit():
        number = int(ref.trial)
        matches = (name for name in state.trials if ordinal(name) == number)
        if (name := next(matches, None)) is not None:
            return name
    raise Refused(
        "no_such_trial",
        f"No trial {ref.trial!r} in {ref.experiment}.",
        ref_path(ref),
    )


def runs_in(state: State, ref: Ref) -> tuple[RunId, ...]:
    if ref.trial is None:
        return tuple(sorted(state.runs))
    trial = find_trial(state, ref)
    selected = tuple(sorted(run for run in state.runs if run.trial == trial))
    if ref.n is None:
        return selected
    wanted = RunId(ref.n, trial)
    if wanted not in state.runs:
        raise Refused("no_such_run", f"No run {ref_path(ref)}.", ref_path(ref))
    return (wanted,)


def label(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, dict | list):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return str(value)


def trial_name(number: int, hps: Mapping[str, Any]) -> str:
    name = f"{number:04d}"
    if hps:
        name += "_" + "__".join(f"{key}={label(value)}" for key, value in hps.items())
    name = "".join(char if char.isalnum() or char in "._=+-" else "-" for char in name)
    return name.encode()[:200].decode(errors="ignore")


def next_ordinal(state: State) -> int:
    return max((ordinal(name) for name in state.trials), default=-1) + 1
