import json
import shlex
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from mco import ssh
from mco.report import Refused, Report


def saved() -> tuple[str, str]:
    path = Path.cwd() / ".mco/remote.json"
    try:
        data = json.loads(path.read_text())
    except OSError:
        return "", ""
    return data["host"], data["root"]


def remember(root: Path, host: str, remote: str) -> None:
    directory = root / ".mco"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "remote.json").write_text(
        json.dumps({"host": host, "root": remote}, indent=2)
    )


def absolute_root(host: str, value: str) -> str:
    if value.startswith("/"):
        return value
    result = ssh.run(
        host,
        [
            "sh",
            "-c",
            'case "$1" in \\~) printf \'%s\\n\' "$HOME";; \\~/*) printf \'%s/%s\\n\' "$HOME" "${1#\\~/}";; *) printf \'%s/%s\\n\' "$HOME" "$1";; esac',
            "sh",
            value,
        ],
    )
    root = result.stdout.decode().strip()
    if result.returncode or not root.startswith("/"):
        message = (
            result.stderr.decode().strip() or f"Cannot resolve remote root {value}."
        )
        raise Refused("invalid_path", message, host)
    return root


def remote_root(host: str, path: Path | None) -> str:
    value = str(path) if path is not None else saved_root(host)
    return absolute_root(host, value)


def saved_root(host: str) -> str:
    saved_host, root = saved()
    if saved_host != host or not root:
        raise Refused(
            "path_required", f"No saved remote root for {host}; pass --path.", host
        )
    return root


def forwarded(
    arguments: Sequence[str], root: str, hosts: Sequence[str] | None = None
) -> tuple[str, ...]:
    result = []
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value in {"--via", "--path"}:
            index += 2
            continue
        if value == "--hosts" and hosts is not None:
            index += 1
            while index < len(arguments) and not arguments[index].startswith("--"):
                index += 1
            continue
        if value.startswith(("--via=", "--path=", "--hosts=")) and hosts is not None:
            index += 1
            continue
        if value.startswith(("--via=", "--path=")):
            index += 1
            continue
        result.append(value)
        index += 1
    suffix = ("--hosts", *hosts) if hosts is not None and hosts else ()
    return (*result, "--path", root, *suffix)


def forward(host: str, args: Sequence[str]) -> Report:
    path = remote_root(host, None)
    launcher = ssh.install(host, path)
    report = ssh.call(host, launcher, forwarded(args, path))
    return add_via(report, host)


def add_via(report: Report, host: str) -> Report:
    commands = []
    for command in report.next:
        parts = shlex.split(command)
        if len(parts) > 1 and parts[1] == "go":
            if "--hosts" not in parts:
                parts += ["--hosts", host]
        elif "--via" not in parts:
            parts += ["--via", host]
        commands.append(shlex.join(parts))
    return replace(report, next=tuple(commands))


def apply(args, host: str) -> Report:
    root = remote_root(host, args.path)
    launcher = ssh.install(host, root)
    report = ssh.call(
        host,
        launcher,
        forwarded(sys.argv[1:], root, args.hosts if args.command == "abort" else None)
        if args.command != "abort" or not args.hosts
        else forwarded(sys.argv[1:], root, args.hosts) + ("--_worker",),
    )
    return add_via(report, host)
