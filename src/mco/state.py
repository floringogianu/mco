from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from mco.grid import Variant, trial_key
from mco.model import (
    Cleaning,
    Ended,
    Event,
    Exit,
    Finished,
    Hub,
    Ready,
    RunId,
    Running,
    State,
    Trial,
)
from mco.refs import next_ordinal, trial_name
from mco.report import Refused


def register(state: State, id: str, hub: Hub) -> State:
    if state.control == "abort":
        raise Refused("experiment_aborted", "The experiment was aborted.", id)
    if hub.max_procs < 1 or hub.procs_per_gpu < 0:
        raise Refused("invalid_hub", "Hub process limits must be positive.", id)
    if id in state.hubs or any(other.host == hub.host for other in state.hubs.values()):
        raise Refused("hub_exists", f"A hub already exists on {hub.host}.", id)
    return replace(state, hubs={**state.hubs, id: hub})


def assigned(state: State, hub: str) -> dict[RunId, Running]:
    return {
        run: value
        for run in sorted(state.runs)
        if isinstance((value := state.runs[run]), Running) and value.hub == hub
    }


def leave(state: State, id: str) -> State:
    if id not in state.hubs:
        return state
    if assigned(state, id):
        raise Refused("hub_busy", f"Hub {id} still owns running runs.", id)
    return replace(
        state, hubs={key: hub for key, hub in state.hubs.items() if key != id}
    )


def record(state: State, finished: Iterable[Finished], now: str) -> State:
    runs = state.runs
    for done in finished:
        run = runs.get(done.run)
        if isinstance(run, Running) and run.claim == done.claim:
            runs = {
                **runs,
                done.run: Ended(
                    done.outcome,
                    run.hub,
                    run.claim,
                    run.claimed_at,
                    state.revision,
                    now,
                    done.exit,
                ),
            }
    return replace(state, runs=runs)


def claimable(state: State, hub: str) -> list[RunId]:
    current = state.hubs.get(hub)
    if state.control != "run" or current is None or current.control != "run":
        return []
    return sorted(
        run
        for run, value in state.runs.items()
        if state.trials[run.trial].control == "run" and isinstance(value, Ready)
    )


def free(state: State, hub: str) -> int:
    current = state.hubs[hub]
    return max(0, current.max_procs - len(assigned(state, hub)))


def claim(state: State, hub: str, now: str) -> State:
    if hub not in state.hubs:
        return state
    selected = claimable(state, hub)[: free(state, hub)]
    return replace(
        state,
        runs={
            **state.runs,
            **{run: Running(hub, state.revision, now) for run in selected},
        },
    )


def sync(
    state: State, hub: str, finished: Iterable[Finished], now: str
) -> tuple[State, dict[RunId, Running]]:
    state = claim(record(state, finished, now), hub, now)
    return state, assigned(state, hub)


def abort(state: State, trial: str | None, event: Event) -> State:
    if trial is None:
        if state.control == "abort":
            return state
        changed = replace(state, control="abort")
    else:
        current = state.trials[trial]
        if current.control in {"abort", "retire"}:
            return state
        changed = replace(
            state,
            trials={**state.trials, trial: replace(current, control="abort")},
        )
    return replace(
        changed, history=(*state.history, replace(event, revision=state.revision))
    )


def stop_hubs(
    state: State, hubs: Collection[str], how: Literal["drain", "abort"]
) -> State:
    changed = state.hubs
    for id in hubs:
        hub = changed.get(id)
        if hub is not None and hub.control != "abort" and hub.control != how:
            changed = {**changed, id: replace(hub, control=how)}
    return replace(state, hubs=changed)


def retire(state: State, trial: str, event: Event) -> State:
    current = state.trials[trial]
    if current.control == "retire":
        return state
    if any(
        run.trial == trial and isinstance(value, Running | Cleaning)
        for run, value in state.runs.items()
    ):
        raise Refused(
            "trial_busy", f"Trial {trial} has running or cleaning runs.", trial
        )
    return replace(
        state,
        trials={**state.trials, trial: replace(current, control="retire")},
        history=(*state.history, replace(event, revision=state.revision)),
    )


def must_stop(state: State, hub: str, run: RunId, claim: int) -> bool:
    value = state.runs.get(run)
    if not isinstance(value, Running) or value.hub != hub or value.claim != claim:
        return True
    current = state.hubs.get(hub)
    if current is None or current.control == "abort" or state.control == "abort":
        return True
    return state.trials[run.trial].control in {"abort", "retire"}


def bury(state: State, hub: str, now: str) -> State:
    runs = {
        run: Ended(
            "ABORTED",
            hub,
            value.claim,
            value.claimed_at,
            state.revision,
            now,
            Exit(error="hub died"),
        )
        if isinstance(value, Running) and value.hub == hub
        else value
        for run, value in state.runs.items()
    }
    return replace(
        state,
        runs=runs,
        hubs={id: current for id, current in state.hubs.items() if id != hub},
    )


@dataclass(frozen=True, slots=True)
class Addition:
    trials: Mapping[str, Trial]
    configs: Mapping[str, Mapping[str, Any]]
    runs: tuple[RunId, ...]
    runs_per_trial: int


def more_runs(state: State, trials: Collection[str], total: int) -> tuple[RunId, ...]:
    for trial in trials:
        current = (
            max((run.n for run in state.runs if run.trial == trial), default=-1) + 1
        )
        if total < current:
            raise Refused(
                "runs_decreased",
                f"Trial {trial} already has {current} runs; requested {total}.",
                trial,
            )
    return tuple(
        sorted(
            RunId(n, trial)
            for trial in trials
            for n in range(max(0, total))
            if RunId(n, trial) not in state.runs
        )
    )


def new_trial(
    number: int,
    variant: Variant,
    source: str,
    env: str,
    entrypoint: str,
    replaces: str | None = None,
) -> tuple[str, Trial]:
    name = trial_name(number, variant.hps)
    trial = Trial(
        trial_key(variant.config, source, env, entrypoint),
        source,
        env,
        entrypoint,
        variant.hps,
        replaces=replaces,
    )
    return name, trial


def more_trials(
    state: State, variants: Iterable[Variant], source: str, env: str, entrypoint: str
) -> dict[str, Trial]:
    existing = {trial.key for trial in state.trials.values()}
    additions = {}
    for variant in variants:
        name, trial = new_trial(
            next_ordinal(state) + len(additions), variant, source, env, entrypoint
        )
        if trial.key not in existing:
            additions[name] = trial
            existing.add(trial.key)
    return additions


def replacements(
    state: State, variants: Iterable[Variant], source: str, env: str, entrypoint: str
) -> dict[str, Trial]:
    replaced = {trial.replaces for trial in state.trials.values()}
    retired = sorted(
        name
        for name, trial in state.trials.items()
        if trial.control == "retire" and name not in replaced
    )
    additions = {}
    for variant in variants:
        candidates = [name for name in retired if state.trials[name].hps == variant.hps]
        if not candidates:
            continue
        target = candidates[0]
        name, trial = new_trial(
            next_ordinal(state) + len(additions),
            variant,
            source,
            env,
            entrypoint,
            target,
        )
        occupied = {
            current.key for key, current in state.trials.items() if key != target
        }
        occupied |= {current.key for current in additions.values()}
        if trial.key not in occupied:
            additions[name] = trial
            retired.remove(target)
    return additions


def run_ranges(runs: Collection[RunId]) -> dict[str, list[int]]:
    return {
        trial: [
            min(run.n for run in runs if run.trial == trial),
            max(run.n for run in runs if run.trial == trial),
        ]
        for trial in sorted({run.trial for run in runs})
    }


def add(state: State, addition: Addition, event: Event) -> State:
    names = {*state.trials, *addition.trials}
    existing_keys = {trial.key for trial in state.trials.values()}
    if any(
        name in state.trials or trial.key in existing_keys
        for name, trial in addition.trials.items()
    ):
        raise Refused(
            "trial_exists", "A trial with this name or identity already exists."
        )
    if addition.runs_per_trial < state.runs_per_trial:
        raise Refused(
            "runs_decreased", "The experiment's runs per trial cannot decrease."
        )
    for run in addition.runs:
        if run in state.runs or run.trial not in names:
            raise Refused(
                "run_exists", "An added run already exists or has no trial.", str(run)
            )
        if run.trial not in addition.configs:
            raise Refused(
                "config_missing", f"No configuration for {run.trial}.", run.trial
            )
        old = state.trials.get(run.trial)
        if old is not None and old.control == "retire":
            raise Refused("trial_retired", f"Trial {run.trial} is retired.", run.trial)
    if (
        not addition.trials
        and not addition.runs
        and addition.runs_per_trial == state.runs_per_trial
    ):
        return state
    detail = {
        **event.detail,
        "trials": list(addition.trials),
        "runs": run_ranges(addition.runs),
    }
    return replace(
        state,
        trials={**state.trials, **addition.trials},
        runs={**state.runs, **{run: Ready() for run in addition.runs}},
        runs_per_trial=addition.runs_per_trial,
        history=(
            *state.history,
            replace(event, revision=state.revision, detail=detail),
        ),
    )


def cleanable(
    state: State,
    trial: str | None,
    crashed_only: bool,
    artifacts: bool,
    as_of: int | None,
) -> tuple[RunId, ...]:
    scoped = [run for run in state.runs if trial is None or run.trial == trial]
    if not crashed_only and any(isinstance(state.runs[run], Running) for run in scoped):
        raise Refused("run_running", "Clean refuses to reset a running run.", trial)
    selected = []
    for run in sorted(scoped):
        value = state.runs[run]
        current = state.trials[run.trial]
        if isinstance(value, Cleaning):
            selected.append(run)
            continue
        if current.control == "retire" and not artifacts:
            continue
        if trial is None and current.control == "abort":
            continue
        if isinstance(value, Ended):
            crashed = value.outcome in {"FAILED", "ABORTED"}
            recent = as_of is None or value.ended <= as_of
            if recent and (not crashed_only or crashed):
                selected.append(run)
        elif isinstance(value, Ready) and artifacts and not crashed_only:
            selected.append(run)
    return tuple(selected)


def mark_cleaning(state: State, runs: Collection[RunId]) -> State:
    if any(isinstance(state.runs.get(run), Running) for run in runs):
        raise Refused("run_running", "Cannot clean a running run.")
    return replace(state, runs={**state.runs, **{run: Cleaning() for run in runs}})


def mark_ready(state: State, runs: Collection[RunId], event: Event) -> State:
    if any(isinstance(state.runs.get(run), Running) for run in runs):
        raise Refused("run_running", "Cannot reset a running run.")
    changed = {**state.runs, **{run: Ready() for run in runs}}
    if changed == state.runs:
        return state
    detail = {**event.detail, "runs": run_ranges(runs)}
    return replace(
        state,
        runs=changed,
        history=(
            *state.history,
            replace(event, revision=state.revision, detail=detail),
        ),
    )


def clear_abort(state: State, trial: str | None, as_of: int) -> State:
    control = state.control if trial is None else state.trials[trial].control
    if control != "abort":
        return state
    stopping = (
        bool(state.hubs)
        if trial is None
        else any(
            run.trial == trial and isinstance(value, Running)
            for run, value in state.runs.items()
        )
    )
    if stopping:
        raise Refused("still_stopping", "The previous abort has not finished.", trial)
    requested = "experiment" if trial is None else "trial"
    newer = any(
        event.command == "abort"
        and event.revision > as_of
        and event.detail.get("target") == requested
        and (trial is None or event.detail.get("trial") == trial)
        for event in state.history
    )
    if newer:
        return state
    if trial is None:
        return replace(state, control="run")
    return replace(
        state,
        trials={
            **state.trials,
            trial: replace(state.trials[trial], control="run"),
        },
    )
