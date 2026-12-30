import argparse
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mco import go, procs, store, text
from mco.model import Event, Running, State
from mco.refs import find_trial, parse_ref, ref_path
from mco.report import Name, Note, Refused, Report
from mco.state import abort as abort_state
from mco.state import bury, retire, stop_hubs
from mco.store import Heartbeat

Progress = Literal["requested", "stopping", "stopped", "unknown"]


def abort_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target")
    parser.add_argument("--drain", action="store_true")
    parser.add_argument("--hosts", nargs="+")
    parser.add_argument("--assume-dead", action="store_true")
    parser.add_argument("--do", action="store_true")


def retire_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target")
    parser.add_argument("--do", action="store_true")


def now() -> str:
    return datetime.now(UTC).isoformat()


def progress(
    state, hub: str, beat: Heartbeat | None, asked: int, current: str
) -> Progress:
    if hub not in state.hubs:
        return "stopped"
    from mco.stats import is_stale

    if is_stale(beat, current):
        return "unknown"
    return "stopping" if beat and beat.revision >= asked else "requested"


def needs_wait(statuses: Mapping[str, Progress]) -> bool:
    return any(status != "stopped" for status in statuses.values())


def request(experiment: Path, ref, drain: bool, apply: bool) -> tuple[int, State]:
    def change(state):
        if drain:
            targets = [id for id in state.hubs if ref.trial is None]
            after = stop_hubs(state, targets, "drain")
        else:
            trial = find_trial(state, ref) if ref.trial else None
            detail = {
                "target": "experiment" if trial is None else "trial",
                "trial": trial,
                "path": ref_path(ref),
            }
            event = Event(now(), state.revision, "abort", detail)
            after = abort_state(state, trial, event)
        return after, after

    if apply:
        after = store.transact(experiment, change)
        return after.revision, after
    before = store.read(experiment)
    return before.revision + 1, change(before)[0]


def wait(experiment: Path, ref, asked: int, drain: bool):
    if drain:
        return store.read(experiment), "applied", {}
    for _ in range(30):
        state = store.read(experiment)
        beats = store.heartbeats(experiment)
        trial = find_trial(state, ref) if ref.trial else None
        running = any(
            (trial is None or run.trial == trial) and isinstance(value, Running)
            for run, value in state.runs.items()
        )
        if ref.trial is None:
            statuses: dict[str, Progress] = {
                id: progress(state, id, beats.get(id), asked, now())
                for id in [*state.hubs, *beats]
            }
            if not needs_wait(statuses):
                outcome = (
                    "applied"
                    if all(status == "stopped" for status in statuses.values())
                    else "partial"
                )
                return state, outcome, statuses
        elif not running:
            return state, "applied", {}
        time.sleep(1)
    state = store.read(experiment)
    beats = store.heartbeats(experiment)
    statuses = {
        id: progress(state, id, beats.get(id), asked, now()) for id in state.hubs
    }
    return state, "partial", statuses


def run_hosts(args: argparse.Namespace, ref, experiment: Path) -> Report:
    host = go.host_name()
    if ref.trial is not None:
        raise Refused(
            "invalid_target", "--hosts applies to an experiment, not a trial."
        )
    if host not in args.hosts:
        raise Refused(
            "host_required",
            f"Run this command on {host}; it owns processes there.",
            host,
        )
    state = store.read(experiment)
    selected = [id for id, hub in state.hubs.items() if hub.host in args.hosts]
    local = [id for id in selected if state.hubs[id].host == host]
    if not selected:
        return Report(
            "abort", "unchanged", {"target": ref_path(ref), "drain": False, "hubs": []}
        )
    asked = state.revision + 1
    beats = store.heartbeats(experiment)
    if args.assume_dead:
        from mco.stats import is_stale

        alive = [id for id in selected if not is_stale(beats.get(id), now())]
        if alive:
            raise Refused(
                "hub_alive",
                f"Hubs still have fresh heartbeats: {', '.join(alive)}.",
                host,
            )
    if args.do:
        store.transact(
            experiment, lambda state: (stop_hubs(state, selected, "abort"), None)
        )
        for id in local:
            known = procs.registered(experiment, id)
            roots = procs.hub_roots(id)
            if roots and not args.assume_dead:
                deadline = time.monotonic() + 30
                while id in store.read(experiment).hubs and time.monotonic() < deadline:
                    time.sleep(0.1)
            if not args.assume_dead and id in store.read(experiment).hubs:
                procs.signal_all(lambda process, id=id: process.hub == id, 15)
                for process in known:
                    if procs.alive(process.pid):
                        procs.stop_tree(process.pid, 15)
                deadline = time.monotonic() + 10
                while (
                    any(process.hub == id for process in procs.marked())
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.1)
                procs.signal_all(lambda process, id=id: process.hub == id, 9)
                for process in known:
                    if procs.alive(process.pid):
                        procs.stop_tree(process.pid, 9)
            left = (
                []
                if args.assume_dead
                else [
                    process
                    for process in procs.marked()
                    if process.hub == id and procs.alive(process.pid)
                ]
            )
            left += [process for process in known if procs.alive(process.pid)]
            uncertain = (
                sys.platform == "darwin"
                and not roots
                and not known
                and not args.assume_dead
                and id in store.read(experiment).hubs
            )
            if not left and not uncertain and id not in store.read(experiment).hubs:
                continue
            if (not left and not uncertain) or args.assume_dead:
                store.transact(
                    experiment, lambda state, id=id: (bury(state, id, now()), None)
                )
    state = store.read(experiment)
    beats = store.heartbeats(experiment)
    statuses: dict[str, Progress] = {
        id: progress(state, id, beats.get(id), asked, now()) for id in selected
    }
    if not args.do:
        outcome: Name = "planned"
        statuses = {id: "requested" for id in selected}
    else:
        outcome = (
            "applied"
            if all(value == "stopped" for value in statuses.values())
            else "partial"
        )
    errors = (
        ()
        if outcome != "partial"
        else (
            Note(
                "hub_unknown",
                "A hub could not be confirmed dead; its runs were not released.",
                host,
            ),
        )
    )
    result = {
        "target": ref_path(ref),
        "drain": False,
        "hubs": [{"hub": id, "progress": statuses[id]} for id in selected],
    }
    return Report("abort", outcome, result, errors=errors)


def run_abort(args: argparse.Namespace) -> Report:
    ref = parse_ref(args.target)
    experiment = args.path.resolve() / "results" / ref.experiment
    if args.hosts:
        return run_hosts(args, ref, experiment)
    if args.drain and ref.trial is not None:
        raise Refused("invalid_target", "--drain applies to hubs, not a trial.")
    asked, _ = request(experiment, ref, args.drain, args.do)
    _, outcome, statuses = (
        wait(experiment, ref, asked, args.drain)
        if args.do
        else (
            store.read(experiment),
            "planned",
            {id: "requested" for id in store.read(experiment).hubs},
        )
    )
    target = ref_path(ref)
    result = {
        "target": target,
        "drain": args.drain,
        "hubs": [{"hub": id, "progress": value} for id, value in statuses.items()],
    }
    errors = (
        (Note("abort_incomplete", "Some hubs did not stop within 30 seconds.", target),)
        if outcome == "partial"
        else ()
    )
    return Report("abort", outcome, result, errors=errors)


def run_retire(args: argparse.Namespace) -> Report:
    ref = parse_ref(args.target)
    if ref.trial is None or ref.n is not None:
        raise Refused(
            "trial_required", "Retire needs a trial path, such as EXPERIMENT/0000."
        )
    experiment = args.path.resolve() / "results" / ref.experiment

    def change(state):
        trial = find_trial(state, ref)
        event = Event(now(), state.revision, "retire", {"trial": trial})
        before = state.trials[trial].control == "retire"
        return retire(state, trial, event), not before

    outcome: Name = "planned"
    if args.do:
        outcome = "applied" if store.transact(experiment, change) else "unchanged"
    elif not change(store.read(experiment)):
        outcome = "unchanged"
    return Report("retire", outcome, {"trial": ref_path(ref)})


def show_abort(result: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    if outcome == "unchanged":
        return paint(
            f"Nothing to do: {result['target']} is already stopped.",
            text.outcome_style(outcome),
        )
    if result["drain"]:
        verb = "Would drain" if outcome == "planned" else "Draining"
    elif outcome == "planned":
        verb = "Would abort"
    elif outcome == "applied":
        verb = "Aborted"
    else:
        verb = "Abort requested for"
    style = "yellow" if outcome == "applied" else text.outcome_style(outcome)
    lines = [f"{paint(verb, style)} {result['target']}"]
    rows = [[hub["hub"], hub["progress"]] for hub in result["hubs"]]
    if rows:
        lines += ["", text.table(["Hub", "Progress"], rows, paint)]
    return "\n".join(lines)


def show_retire(result: Mapping[str, Any], outcome: str, paint, tty: bool) -> str:
    if outcome == "unchanged":
        return paint(
            f"Nothing to do: {result['trial']} is already retired.",
            text.outcome_style(outcome),
        )
    verb = paint(
        "Retired" if outcome == "applied" else "Would retire",
        text.outcome_style(outcome),
    )
    return f"{verb} {result['trial']}"
