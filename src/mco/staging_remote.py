import io
import json
import secrets
import shlex
import sys
import tarfile
from argparse import Namespace
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from mco import codec, envs, remote, snapshot, ssh, stage
from mco.envs import Env
from mco.report import Note, Refused, Report


def launcher(host: str, root: str) -> str:
    return ssh.launcher_path(host, root)


def installed(host: str, root: str) -> bool:
    return ssh.run(host, ["test", "-x", launcher(host, root)]).returncode == 0


def archive_file(archive, name: str, path: Path) -> None:
    info = tarfile.TarInfo(name)
    info.size = path.stat().st_size
    info.mode = path.stat().st_mode & 0o777
    with path.open("rb") as content:
        archive.addfile(info, content)


def archive(source: snapshot.Source, config: Path) -> bytes:
    config = config.resolve()
    output = io.BytesIO()
    files = {name: source.root / name for name in source.files}
    for path in config.rglob("*") if config.is_dir() else ():
        if path.is_file():
            relative = (
                path.relative_to(source.root).as_posix()
                if path.is_relative_to(source.root)
                else (
                    Path(".mco/config") / config.name / path.relative_to(config)
                ).as_posix()
            )
            files[relative] = path
    with tarfile.open(fileobj=output, mode="w") as bundle:
        for name in sorted(files):
            archive_file(bundle, name, files[name])
        information = json.dumps(snapshot.metadata(source)).encode()
        info = tarfile.TarInfo(".mco/source.json")
        info.size = len(information)
        bundle.addfile(info, io.BytesIO(information))
    return output.getvalue()


def external_env(host: str, root: str, given: Path) -> Env:
    code = (
        "import importlib.metadata as m, json, os, platform, sys; "
        "items=sorted((d.metadata['Name'],d.version) for d in m.distributions()); "
        "print(json.dumps({'origin':os.path.realpath(sys.argv[1]),"
        "'packages':['python==' + platform.python_version(),"
        "*[name + '==' + version for name,version in items]]}))"
    )
    result = ssh.run(host, [str(given / "bin/python"), "-c", code, str(given)])
    if result.returncode:
        raise Refused("invalid_env", result.stderr.decode().strip(), str(given))
    data = json.loads(result.stdout)
    origin = Path(data["origin"])
    id = envs.external_id(origin, tuple(data["packages"]))
    path = Path(root) / ".venvs" / id
    ready = ssh.run(host, ["test", "-e", str(path)]).returncode == 0
    return Env(id, path, origin, ready)


def remote_state(host: str, root: str, args: Namespace):
    directory = args.config.resolve()
    now = datetime.now().astimezone()
    name = args.name or f"{stage.MONTHS[now.month - 1]}{now.day:02d}_{directory.name}"
    result = ssh.run(host, ["cat", f"{root}/results/{name}/.mco/state.json"])
    return codec.load(result.stdout.decode()) if result.returncode == 0 else None


def preview(args: Namespace, host: str, root: str) -> Report:
    environment = external_env(host, root, args.env) if args.env else None
    existing = remote_state(host, root, args)
    plan = stage.plan(
        args, Path(root), datetime.now().astimezone(), environment, existing
    )
    warnings = (
        Note(
            "mco_will_install", f"mco will be installed on {host} when you apply.", host
        ),
        *stage.notes(plan),
    )
    return Report("stage", "planned", stage.result(plan), warnings)


def transfer(host: str, root: str, inbox: str, data: bytes) -> None:
    parent = f"{inbox}.tar"
    made = ssh.run(host, ["mkdir", "-p", f"{root}/.mco/inbox", inbox])
    if made.returncode:
        raise Refused("transfer_failed", made.stderr.decode().strip(), host)
    sent = ssh.run(host, ["sh", "-c", f"cat > {shlex.quote(parent)}"], data)
    if sent.returncode:
        raise Refused("transfer_failed", sent.stderr.decode().strip(), host)
    unpacked = ssh.run(host, ["tar", "-xf", parent, "-C", inbox])
    if unpacked.returncode:
        raise Refused("transfer_failed", unpacked.stderr.decode().strip(), host)


VALUE_OPTIONS = {
    "--runs",
    "--name",
    "--env",
    "--entrypoint",
    "--group",
    "--extra",
    "--source",
    "--path",
    "--via",
}


def configuration_position(values: list[str], needed: int) -> int | None:
    positionals = []
    skip = False
    positional = False
    for index, value in enumerate(values[1:], 1):
        if skip:
            skip = False
        elif positional:
            positionals.append(index)
        elif value == "--":
            positional = True
        elif value in VALUE_OPTIONS:
            skip = True
        elif not value.startswith("--"):
            positionals.append(index)
    return positionals[needed - 1] if len(positionals) >= needed else None


def remote_arguments(root: str, inbox: str, config: Path) -> tuple[str, ...]:
    values = list(remote.forwarded(sys.argv[1:], root))
    needed = 1 if values[0] == "stage" else 2
    index = configuration_position(values, needed)
    if index is not None:
        values[index] = f"{inbox}/{config}"
    for index, value in enumerate(values):
        if value == "--source" and index + 1 < len(values):
            values[index + 1] = "."
        elif value.startswith("--source="):
            values[index] = "--source=."
    return tuple(values)


def local_report_paths(report: Report, config: Path, relative: Path) -> Report:
    if not report.result or "grids" not in report.result:
        return report
    try:
        displayed = config.relative_to(Path.cwd()).as_posix()
    except ValueError:
        displayed = str(config)
    prefix = relative.as_posix().rstrip("/") + "/"

    def restore(value: str | None) -> str | None:
        if value is None or not value.startswith(prefix):
            return value
        return (Path(displayed) / value.removeprefix(prefix)).as_posix()

    result = {
        **report.result,
        "grids": [restore(value) for value in report.result["grids"]],
    }
    if "trials" in report.result:
        result["trials"] = [
            {**trial, "grid": restore(trial["grid"])} if "grid" in trial else trial
            for trial in report.result["trials"]
        ]
    return replace(report, result=result)


def apply(args: Namespace, host: str) -> Report:
    root = remote.remote_root(host, args.path)
    if args.command == "stage" and not args.do and not installed(host, root):
        return preview(args, host, root)
    launcher = ssh.install(host, root)
    requested_source = getattr(args, "source", None)
    config_value: Path | None = args.config
    if config_value is None:
        if args.command == "extend" and requested_source is None:
            arguments = remote.forwarded(sys.argv[1:], root)
            result = ssh.call(host, launcher, arguments)
            return remote.add_via(result, host)
        raise Refused("config_required", "Provide a configuration directory or --runs.")
    source = snapshot.scan(requested_source or Path.cwd())
    config = config_value.resolve()
    relative = (
        config.relative_to(source.root)
        if config.is_relative_to(source.root)
        else Path(".mco/config") / config.name
    )
    inbox = f"{root}/.mco/inbox/{secrets.token_hex(8)}"
    try:
        transfer(host, root, inbox, archive(source, config))
        result = ssh.call(
            host,
            launcher,
            remote_arguments(root, inbox, relative),
            inbox,
        )
    finally:
        ssh.run(host, ["rm", "-rf", "--", inbox, f"{inbox}.tar"])
    if (
        result.result
        and (args.command == "stage" or requested_source is not None)
        and (
            result.result["source"]["id"] != source.id
            or result.result["source"].get("project", ".") != source.project.as_posix()
        )
    ):
        raise Refused(
            "source_transfer",
            "The remote source hash differs from the local source.",
            host,
        )
    result = local_report_paths(result, config, relative)
    if args.command == "stage" and result.outcome in {"applied", "unchanged"}:
        remote.remember(Path.cwd(), host, root)
    return remote.add_via(result, host)
