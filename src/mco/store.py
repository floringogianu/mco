import fcntl
import json
import os
import socket
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager as ContextManager
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from mco.codec import dump, load
from mco.model import State
from mco.report import Refused


@dataclass(frozen=True, slots=True)
class Heartbeat:
    at: str
    revision: int


@contextmanager
def locked(path: Path, blocking: bool = True) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise Refused(
                "busy",
                "Another stage, extend, or clean is running.",
                str(path.parent.parent),
            ) from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def atomic(path: Path, text: str, durable: bool = True) -> None:
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.{socket.gethostname()}.{os.getpid()}.", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w") as file:
            file.write(text)
            file.flush()
            if durable:
                os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = ""
        if durable:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary:
            os.unlink(temporary)


def state_path(experiment: Path) -> Path:
    return experiment / ".mco/state.json"


def read(experiment: Path) -> State:
    try:
        text = state_path(experiment).read_text()
    except FileNotFoundError as error:
        raise Refused(
            "no_such_experiment", f"No experiment at {experiment}.", experiment.name
        ) from error
    return load(text)


def create(experiment: Path, state: State) -> None:
    directory = experiment / ".mco"
    (directory / "hubs").mkdir(parents=True, exist_ok=True)
    if state_path(experiment).exists():
        raise Refused(
            "experiment_exists",
            f"Experiment {experiment.name} exists.",
            experiment.name,
        )
    atomic(state_path(experiment), dump(state))


def transact[T](experiment: Path, change: Callable[[State], tuple[State, T]]) -> T:
    with locked(experiment / ".mco/txn.lock"):
        before = read(experiment)
        draft = replace(before, revision=before.revision + 1)
        after, reply = change(draft)
        if after != draft:
            atomic(state_path(experiment), dump(after))
        return reply


def administer(experiment: Path) -> ContextManager[None]:
    return locked(experiment / ".mco/admin.lock", False)


def beat(experiment: Path, hub: str, heartbeat: Heartbeat) -> None:
    directory = experiment / ".mco/hubs"
    directory.mkdir(parents=True, exist_ok=True)
    atomic(directory / f"{hub}.json", json.dumps(asdict(heartbeat)), False)


def heartbeats(experiment: Path) -> dict[str, Heartbeat]:
    directory = experiment / ".mco/hubs"
    try:
        paths = list(directory.glob("*.json"))
    except FileNotFoundError:
        return {}
    beats = {}
    for path in paths:
        try:
            data = json.loads(path.read_text())
            beats[path.stem] = Heartbeat(at=data["at"], revision=data["revision"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return beats
