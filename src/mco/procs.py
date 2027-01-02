import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from mco import snapshot, store
from mco.cfg import load_yaml
from mco.model import Exit, Finished, RunId
from mco.report import Refused


@dataclass(frozen=True, slots=True)
class Marked:
    pid: int
    hub: str
    experiment: str
    run: str | None


def environment(data: bytes) -> dict[str, str]:
    values = {}
    for item in data.split(b"\0"):
        key, separator, value = item.partition(b"=")
        if separator:
            values[os.fsdecode(key)] = os.fsdecode(value)
    return values


def linux_processes() -> tuple[Marked, ...]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            values = environment((entry / "environ").read_bytes())
        except (OSError, PermissionError):
            continue
        if "MCO_HUB" in values and "MCO_EXPERIMENT" in values:
            found.append(
                Marked(
                    int(entry.name),
                    values["MCO_HUB"],
                    values["MCO_EXPERIMENT"],
                    values.get("MCO_RUN"),
                )
            )
    return tuple(sorted(found, key=lambda process: process.pid))


def ps_tree() -> dict[int, tuple[int, str]]:
    result = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        check=True,
    )
    processes = {}
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            processes[int(fields[0])] = (int(fields[1]), fields[2])
    return processes


def mac_processes() -> tuple[Marked, ...]:
    processes = ps_tree()
    children = {}
    for pid, (parent, _) in processes.items():
        children.setdefault(parent, []).append(pid)
    marked = []
    for pid, (_, command) in processes.items():
        words = command.split()
        if (
            "hub" not in words
            or "--id" not in words
            or not any(word.endswith(("mco", "mco.cli")) for word in words)
        ):
            continue
        index = words.index("--id")
        if index + 1 >= len(words):
            continue
        hub = words[index + 1]
        experiment = words[words.index("hub") + 1]
        marked.append(Marked(pid, hub, experiment, None))
        pending = list(children.get(pid, ()))
        while pending:
            child = pending.pop()
            marked.append(Marked(child, hub, experiment, None))
            pending.extend(children.get(child, ()))
    return tuple(sorted(set(marked), key=lambda process: process.pid))


def marked() -> tuple[Marked, ...]:
    return mac_processes() if sys.platform == "darwin" else linux_processes()


def hub_roots(hub: str) -> tuple[Marked, ...]:
    candidates = tuple(
        process for process in marked() if process.hub == hub and process.run is None
    )
    ids = {process.pid for process in candidates}
    if sys.platform != "darwin":
        return candidates
    parents = ps_tree()
    return tuple(
        process
        for process in candidates
        if parents.get(process.pid, (0, ""))[0] not in ids
    )


def descendants(root: int) -> dict[int, int]:
    processes = ps_tree()
    children = {}
    for pid, (parent, _) in processes.items():
        children.setdefault(parent, []).append(pid)
    levels = {root: 0}
    pending = [root]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, ()):
            levels[child] = levels[parent] + 1
            pending.append(child)
    return levels


def signal_all(select: Callable[[Marked], bool], sig: int) -> int:
    selected = {process for process in marked() if select(process)}
    again = {process for process in marked() if select(process)}
    sent = 0
    for process in selected & again:
        try:
            os.kill(process.pid, sig)
            sent += 1
        except (ProcessLookupError, PermissionError):
            pass
    return sent


def stop_tree(root: int, sig: int = signal.SIGTERM) -> int:
    sent = 0
    for pid, _ in sorted(descendants(root).items(), key=lambda item: -item[1]):
        try:
            os.kill(pid, sig)
            sent += 1
        except (ProcessLookupError, PermissionError):
            pass
    return sent


@dataclass(frozen=True, slots=True)
class Proc:
    popen: subprocess.Popen[bytes]
    claim: int
    gpu: int | None
    out: Path
    stopping: float | None = None


def run_id(out: Path) -> RunId:
    return RunId(int(out.name), out.parent.name)


def registry_path(experiment: Path, hub: str) -> Path:
    return experiment / ".mco" / "pids" / f"{hub}.json"


def remember(proc: Proc, hub: str) -> None:
    if sys.platform != "darwin":
        return
    path = registry_path(proc.out.parent.parent, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {}
    data[str(proc.popen.pid)] = str(proc.out)
    store.atomic(path, json.dumps(data), False)


def forget(proc: Proc) -> None:
    if sys.platform != "darwin":
        return
    directory = proc.out.parent.parent / ".mco" / "pids"
    for path in directory.glob("*.json") if directory.exists() else ():
        try:
            data = json.loads(path.read_text())
            if data.pop(str(proc.popen.pid), None) is None:
                continue
            store.atomic(path, json.dumps(data), False)
        except OSError:
            pass


def registered(experiment: Path, hub: str) -> tuple[Marked, ...]:
    if sys.platform != "darwin":
        return ()
    path = registry_path(experiment, hub)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return ()
    return tuple(
        Marked(int(pid), hub, str(experiment), run) for pid, run in data.items()
    )


def alive(pid: int) -> bool:
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="],
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(result.stdout.strip()) and not result.stdout.startswith("Z")


def command(out: Path) -> tuple[list[str], dict[str, str]]:
    cfg = load_yaml((out / "cfg.yaml").read_text())
    src = Path(cfg["src_dir"])
    env = Path(cfg["env_dir"])
    project = snapshot.training_project(src)
    python_path = [str(project)]
    if (project / "src").is_dir():
        python_path.append(str(project / "src"))
    environment = os.environ | {
        "PATH": f"{env / 'bin'}:{os.environ.get('PATH', '')}",
        "PYTHONPATH": os.pathsep.join(python_path),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SPT_NOENV": "1",
        "CUDA_VISIBLE_DEVICES": "",
    }
    arguments = [
        str(env / "bin/python"),
        str(src / cfg["entrypoint"]),
        str(out / "cfg.yaml"),
    ]
    return arguments, environment


LaunchErrors = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    subprocess.SubprocessError,
    yaml.YAMLError,
    Refused,
)


def launch(out: Path, claim: int, gpu: int | None, hub: str) -> Proc | Finished:
    proc: Proc | None = None
    try:
        arguments, environment = command(out)
        environment |= {
            "CUDA_VISIBLE_DEVICES": "" if gpu is None else str(gpu),
            "MCO_HUB": hub,
            "MCO_EXPERIMENT": str(out.parent.parent),
            "MCO_RUN": str(out),
        }
        with (out / "out").open("wb") as stdout, (out / "err").open("wb") as stderr:
            popen = subprocess.Popen(
                arguments,
                cwd=out,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            proc = Proc(popen, claim, gpu, out)
        remember(proc, hub)
    except LaunchErrors as error:
        if proc is not None:
            try:
                kill_run(proc, signal.SIGKILL)
            except LaunchErrors as cleanup_error:
                # The child may be alive; retain its ownership handle.
                print(
                    f"hub {hub}: {error}; cleanup failed: {cleanup_error}",
                    flush=True,
                )
                return proc
        return Finished(run_id(out), claim, "FAILED", Exit(error=str(error)))
    except BaseException:
        if proc is not None:
            try:
                kill_run(proc, signal.SIGKILL)
            except LaunchErrors as cleanup_error:
                print(f"hub {hub}: cleanup failed: {cleanup_error}", flush=True)
        raise
    return proc


def pick_gpu(gpus: tuple[int, ...], procs: Iterable[Proc]) -> int | None:
    if not gpus:
        return None
    running = tuple(procs)
    counts = {gpu: sum(proc.gpu == gpu for proc in running) for gpu in gpus}
    return min(gpus, key=lambda gpu: (counts[gpu], gpu))


def kill_run(proc: Proc, sig: int) -> None:
    target = str(proc.out)
    signal_all(lambda process: process.run == target, sig)
    stop_tree(proc.popen.pid, sig)


def stop(proc: Proc, now: float) -> Proc:
    if proc.popen.poll() is not None:
        return proc
    if proc.stopping is None:
        kill_run(proc, signal.SIGTERM)
        return replace(proc, stopping=now)
    if now - proc.stopping >= 10:
        kill_run(proc, signal.SIGKILL)
    return proc


def last_error(out: Path) -> str | None:
    try:
        with (out / "err").open("rb") as file:
            file.seek(0, os.SEEK_END)
            size = file.tell()
            file.seek(max(0, size - 4096))
            tail = file.read().decode(errors="replace")
    except OSError:
        return None
    lines = [line for line in tail.splitlines() if line.strip()]
    return lines[-1][-200:] if lines else None


def finish(run: RunId, proc: Proc) -> Finished:
    code = proc.popen.poll()
    if code is None:
        raise RuntimeError("Cannot finish a live process")
    kill_run(proc, signal.SIGKILL)
    forget(proc)
    error = last_error(proc.out) if code else None
    if proc.stopping is not None:
        outcome = "ABORTED"
    elif code == 0:
        outcome = "DONE"
    else:
        outcome = "FAILED"
    return Finished(
        run,
        proc.claim,
        outcome,
        Exit(
            code=code if code >= 0 else None,
            signal=-code if code < 0 else None,
            error=error,
        ),
    )
