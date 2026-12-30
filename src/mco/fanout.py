import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from mco import remote, ssh
from mco.report import Name, Note, Refused, Report


def root(args) -> str:
    if args.path is not None:
        return str(args.path)
    _, root = remote.saved()
    if not root:
        raise Refused("path_required", "Pass --path or stage through SSH first.")
    return root


def aliases(hosts: Sequence[str]) -> dict[str, str]:
    def read(host: str) -> tuple[str, str]:
        try:
            result = ssh.run(host, ["hostname", "-s"])
        except Refused:
            return host, ""
        return host, result.stdout.decode().strip() if result.returncode == 0 else ""

    return dict(ThreadPoolExecutor(max_workers=min(16, len(hosts))).map(read, hosts))


def on_each(hosts: Sequence[str], run: Callable[[str], Report]) -> dict[str, Report]:
    with ThreadPoolExecutor(max_workers=min(16, len(hosts))) as pool:
        return dict(zip(hosts, pool.map(run, hosts), strict=True))


def worker(host: str, root: str, launcher: str, args) -> Report:
    command = list(remote.forwarded(sys.argv[1:], root, ()))
    if args.command == "abort":
        command.append("--_worker")
        command += ["--hosts", *args.recorded_names]
    try:
        return ssh.call(host, launcher, command)
    except Refused as error:
        return Report(args.command, "failed", errors=(error.note,))


def actual_rows(host: str, report: Report, max_procs: int) -> list[dict]:
    if report.result and "hosts" in report.result:
        return [{**row, "ssh": host} for row in report.result["hosts"]]
    action = "failed" if report.outcome == "failed" else "unknown"
    return [
        {
            "ssh": host,
            "host": None,
            "result": action,
            "hub": None,
            "gpus": [],
            "max_procs": max_procs,
        }
    ]


def merge(reports: Mapping[str, Report], args, aliases_map) -> Report:
    outcome_by_host_success = {
        host: report.outcome in {"applied", "unchanged", "planned"}
        for host, report in reports.items()
    }
    success = sum(outcome_by_host_success.values())
    outcome: Name
    if all(report.outcome == "unchanged" for report in reports.values()):
        outcome = "unchanged"
    elif success == len(reports) and any(
        report.outcome in {"applied", "unchanged"} for report in reports.values()
    ):
        outcome = "applied"
    elif success == len(reports) and all(
        report.outcome == "planned" for report in reports.values()
    ):
        outcome = "planned"
    else:
        outcome = "failed" if success == 0 else "partial"
    rows = []
    warnings = []
    errors = []
    next_commands = []
    experiment = args.experiment if args.command == "go" else args.target
    for host, report in reports.items():
        if args.command == "go":
            rows.extend(actual_rows(host, report, args.max_procs))
        else:
            hubs = report.result.get("hubs", []) if report.result else []
            for hub in hubs:
                previous = next((row for row in rows if row["hub"] == hub["hub"]), None)
                if previous is None:
                    rows.append(hub)
                elif hub["progress"] == "stopped":
                    previous.update(hub)
        warnings += list(report.warnings)
        errors += list(report.errors)
        next_commands += list(report.next)
    if args.command == "go":
        for host, recorded in aliases_map.items():
            if recorded and host != recorded:
                warnings.append(
                    Note(
                        "host_alias",
                        f"{host} is recorded as {recorded}; --hosts filters use the recorded name.",
                        recorded,
                    )
                )
        result = {
            "experiment": experiment,
            "settings": {
                "max_procs": args.max_procs,
                "procs_per_gpu": args.procs_per_gpu,
            },
            "hosts": rows,
        }
    else:
        result = {"target": experiment, "drain": args.drain, "hubs": rows}
    if (
        args.command == "abort"
        and not args.drain
        and any(report.outcome != "unchanged" for report in reports.values())
        and rows
        and all(row["progress"] == "stopped" for row in rows)
        and all(
            report.outcome in {"applied", "unchanged"}
            or report.errors
            and all(error.code == "hub_unknown" for error in report.errors)
            for report in reports.values()
        )
    ):
        outcome = "applied"
        errors = [error for error in errors if error.code != "hub_unknown"]
    return Report(
        args.command,
        outcome,
        result,
        tuple(warnings),
        tuple(errors),
        tuple(next_commands),
    )


def common_root(hosts: Sequence[str], value: str) -> str:
    with ThreadPoolExecutor(max_workers=min(16, len(hosts))) as pool:
        resolved = tuple(
            pool.map(lambda host: remote.absolute_root(host, value), hosts)
        )
    if len(set(resolved)) != 1:
        paths = ", ".join(
            f"{host}: {path}" for host, path in zip(hosts, resolved, strict=True)
        )
        raise Refused("remote_paths_differ", f"Remote paths differ by target: {paths}.")
    return resolved[0]


def apply(args) -> Report:
    root_value = root(args)
    hosts = ssh.parse_hosts(args.hosts)
    if not hosts:
        raise Refused("hosts_required", "Use --hosts with at least one host.")
    root_path = common_root(hosts, root_value)
    aliases_map = aliases(hosts)
    args.recorded_names = tuple(aliases_map[host] or host for host in hosts)
    if args.hosts != args.recorded_names and args.command == "abort":
        for host in hosts:
            if aliases_map[host] != host:
                sys.stderr.write(f"! {host}: recorded as {aliases_map[host]}\n")

    def execute(host: str) -> Report:
        try:
            launcher = ssh.install(host, root_path)
        except Refused as error:
            return Report(args.command, "failed", errors=(error.note,))
        return worker(host, root_path, launcher, args)

    report = merge(on_each(hosts, execute), args, aliases_map)
    return add_host_options(report, args, hosts)


def add_host_options(report: Report, args, hosts: Sequence[str]) -> Report:
    commands = []
    for command in report.next:
        parts = shlex.split(command)
        if "--hosts" in parts:
            index = parts.index("--hosts")
            del parts[index + 1 :]
            parts += list(hosts)
        commands.append(shlex.join(parts))
    return replace(report, next=tuple(commands))
