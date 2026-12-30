import argparse
import os
import signal
import socket
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from mco import procs as processes
from mco import store
from mco.model import Finished, Hub, RunId, Running, State
from mco.report import Refused, Report
from mco.state import claimable, leave, must_stop, register, stop_hubs, sync

Procs = Mapping[RunId, processes.Proc]


def now() -> str:
    return datetime.now(UTC).isoformat()


def tick(
    experiment: Path,
    id: str,
    procs: Procs,
    finished: tuple[Finished, ...],
) -> tuple[Procs, tuple[Finished, ...], bool]:
    state = store.read(experiment)
    settings = state.hubs.get(id)
    if settings is None:
        if procs:
            for proc in procs.values():
                processes.stop(proc, time.monotonic() + 10)
            return {}, finished, True
        return {}, (), False
    store.beat(experiment, id, store.Heartbeat(now(), state.revision))
    current = {
        run: processes.stop(proc, time.monotonic())
        if must_stop(state, id, run, proc.claim)
        else proc
        for run, proc in procs.items()
    }
    ended = {
        run: processes.finish(run, proc)
        for run, proc in current.items()
        if proc.popen.poll() is not None
    }
    current = {run: proc for run, proc in current.items() if run not in ended}
    finished = (*finished, *ended.values())
    if finished or len(current) < settings.max_procs:

        def synchronize(state):
            after, owned = sync(state, id, finished, now())
            return after, (after, owned)

        state, owned = store.transact(experiment, synchronize)
        finished = ()
    else:
        owned = state_sync(state, id)
    current = dict(current)
    for run, running in owned.items():
        if run in current:
            continue
        out = experiment / run.trial / f"{run.n:02d}"
        gpu = processes.pick_gpu(settings.gpus, current.values())
        launched = processes.launch(out, running.claim, gpu, id)
        if isinstance(launched, processes.Proc):
            current[run] = launched
        else:
            finished = (*finished, launched)
    control = state.hubs[id].control if id in state.hubs else "abort"
    stopping = control != "run" or state.control == "abort"
    if not current and not finished and (stopping or not claimable(state, id)):
        store.transact(experiment, lambda state: (leave(state, id), None))
        return {}, (), False
    return current, finished, True


def state_sync(state: State, id: str) -> dict[RunId, Running]:
    from mco.state import assigned

    return assigned(state, id)


def serve(experiment: Path, id: str, hub: Hub) -> None:
    os.environ["MCO_HUB"] = id
    os.environ["MCO_EXPERIMENT"] = str(experiment)
    os.environ.pop("MCO_RUN", None)
    halting = False

    def halt(_number, _frame):
        nonlocal halting
        halting = True

    signal.signal(signal.SIGTERM, halt)
    signal.signal(signal.SIGINT, halt)
    store.transact(experiment, lambda state: (register(state, id, hub), None))
    current = {}
    finished = ()
    running = True
    while running:
        if halting:
            store.transact(
                experiment, lambda state: (stop_hubs(state, [id], "abort"), None)
            )
        started = time.monotonic()
        try:
            current, finished, running = tick(experiment, id, current, finished)
        except OSError as error:
            print(f"hub {id}: {error}", flush=True)
        while running and time.monotonic() - started < 5:
            time.sleep(0.5)
            if any(proc.popen.poll() is not None for proc in current.values()):
                break


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("experiment")
    parser.add_argument("--id", required=True)
    parser.add_argument("--host", default=socket.gethostname().split(".")[0])
    parser.add_argument("--max-procs", type=int, required=True)
    parser.add_argument("--procs-per-gpu", type=int, default=0)
    parser.add_argument("--gpus", type=int, nargs="+", default=[])


def run(args: argparse.Namespace) -> Report:
    if not (args.path / "results").is_dir():
        raise Refused("no_project", f"No results directory under {args.path}.")
    experiment = args.path.resolve() / "results" / args.experiment
    hub = Hub(args.host, args.max_procs, args.procs_per_gpu, tuple(args.gpus))
    serve(experiment, args.id, hub)
    return Report("hub", "ok")
