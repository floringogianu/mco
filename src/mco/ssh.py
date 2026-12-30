import hashlib
import io
import json
import re
import shlex
import subprocess
import sys
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import yaml

import mco
from mco.report import Name, Note, Refused, Report


def package_files(package: str, root: Path):
    for path in root.rglob("*.py"):
        yield f"{package}/{path.relative_to(root).as_posix()}", path.read_bytes()


def bundle() -> tuple[str, bytes]:
    files = [
        *package_files("mco", Path(mco.__file__).parent),
        *package_files("yaml", Path(yaml.__file__).parent),
    ]
    files.append(("__main__.py", b"from mco.cli import main\nmain()\n"))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files):
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    data = output.getvalue()
    return hashlib.sha256(data).hexdigest()[:16], data


@dataclass(frozen=True, slots=True)
class Discovery:
    status: Literal["valid", "missing", "broken"]
    path: str | None = None
    error: str | None = None
    version: str | None = None


def run(
    host: str,
    arguments: Sequence[str],
    input: bytes | None = None,
    timeout: float | None = None,
):
    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                host,
                shlex.join(arguments),
            ],
            input=input,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise Refused(
            "probe_timeout", f"Remote probe timed out after {timeout:g} seconds.", host
        ) from error
    if result.returncode == 255:
        message = result.stderr.decode(errors="replace").strip()
        raise Refused(
            "unreachable", message=message or f"Cannot reach {host}.", target=host
        )
    return result


PROBE = r"""
selected=$(command -v uv 2>/dev/null) || selected=
PATH=/usr/bin:/bin
export PATH
LC_ALL=C
export LC_ALL
tmp=$(mktemp -d "${TMPDIR:-/tmp}/mco-uv.XXXXXXXX") || exit 1
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
seen='
'
hex() { od -An -v -tx1 | tr -d ' \n'; }
inspect() {
    candidate=$1
    case "$seen" in *"
$candidate
"*) return 0;; esac
    seen="$seen$candidate
"
    case "$candidate" in
        /*) ;;
        *) candidate=$(CDPATH= cd -P "$(dirname "$candidate")" 2>/dev/null && pwd -P)/$(basename "$candidate");;
    esac
    if [ -e "$candidate" ] || [ -L "$candidate" ]; then
        "$candidate" --version >"$tmp/out" 2>"$tmp/err"
        status=$?
        present=1
    else
        : >"$tmp/out"
        : >"$tmp/err"
        status=127
        present=0
    fi
    printf '%s\t%s\t%s\t%s\t%s\n' "$present" "$status" \
        "$(printf '%s' "$candidate" | hex)" "$(hex <"$tmp/out")" "$(hex <"$tmp/err")"
}
if [ -n "$selected" ]; then
    inspect "$selected"
    exit 0
fi
if [ -n "${1-}" ]; then inspect "$1"; fi
case "${XDG_BIN_HOME-}" in /*) inspect "$XDG_BIN_HOME/uv";; esac
case "${XDG_DATA_HOME-}" in /*) inspect "$XDG_DATA_HOME/../bin/uv";; esac
if [ -n "${HOME-}" ]; then
    inspect "$HOME/.local/bin/uv"
    inspect "$HOME/.cargo/bin/uv"
fi
inspect /opt/homebrew/bin/uv
inspect /usr/local/bin/uv
inspect /usr/bin/uv
exit 0
"""


def parse_probe(output: bytes) -> Discovery:
    broken = None
    records = 0
    for line in output.splitlines():
        fields = line.split(b"\t")
        if len(fields) != 5:
            continue
        present, status, raw_path, raw_stdout, raw_stderr = fields
        try:
            path = bytes.fromhex(raw_path.decode()).decode()
            stdout = bytes.fromhex(raw_stdout.decode()).decode(errors="replace").strip()
            stderr = bytes.fromhex(raw_stderr.decode()).decode(errors="replace").strip()
        except ValueError:
            continue
        records += 1
        if present == b"0":
            continue
        parts = stdout.splitlines()
        match = (
            re.fullmatch(r"uv\s+(\d+\.\d+\.\d+(?:[A-Za-z0-9.+-]*))(?:\s+.*)?", parts[0])
            if len(parts) == 1
            else None
        )
        if status == b"0" and match is not None:
            return Discovery("valid", path, version=match.group(1))
        if status == b"0":
            detail = f"{path} --version returned invalid output: {stdout or '<empty>'}."
        else:
            code = int(status)
            detail = f"{path} --version exited {code}"
            detail += f": {stderr}" if stderr else " without diagnostics."
        if broken is None:
            broken = Discovery("broken", path, detail)
    if broken is not None:
        return broken
    if records:
        return Discovery("missing")
    return Discovery("broken", error="uv discovery returned no usable result.")


def discover(host: str, cached: str | None = None) -> Discovery:
    result = run(host, ["sh", "-c", PROBE, "sh", cached or ""], timeout=15)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        return Discovery(
            "broken", cached, detail or f"uv discovery exited {result.returncode}."
        )
    return parse_probe(result.stdout)


def command_failure(command: str, result) -> str:
    detail = result.stderr.decode(errors="replace").strip()
    message = f"{command} exited {result.returncode}"
    return f"{message}: {detail}" if detail else f"{message} without diagnostics."


def select_python(host: str, root: str, tool: Discovery) -> str:
    if tool.status == "valid" and tool.path is not None:
        root_python = f"{root}/.python"
        installed = run(
            host,
            [
                "env",
                f"UV_PYTHON_INSTALL_DIR={root_python}",
                tool.path,
                "python",
                "install",
                "3.12",
            ],
        )
        if installed.returncode:
            raise Refused(
                "python_missing",
                command_failure(f"{tool.path} python install 3.12", installed),
                host,
            )
        found = run(
            host,
            [
                "env",
                f"UV_PYTHON_INSTALL_DIR={root_python}",
                "UV_PYTHON_PREFERENCE=only-managed",
                tool.path,
                "python",
                "find",
                "3.12",
            ],
        )
        if found.returncode or not found.stdout.strip():
            detail = command_failure(f"{tool.path} python find 3.12", found)
            if found.returncode == 0:
                detail = f"{tool.path} python find 3.12 returned no interpreter."
            raise Refused("python_missing", detail, host)
        return found.stdout.decode().strip()
    found = run(
        host,
        [
            "python3",
            "-c",
            "import sys; assert sys.version_info >= (3, 12); print(sys.executable)",
        ],
    )
    if found.returncode or not found.stdout.strip():
        message = (
            found.stderr.decode(errors="replace").strip()
            or "Remote mco needs Python 3.12 or later."
        )
        if tool.error:
            message = f"{message} {tool.error}"
        raise Refused("python_missing", message, host)
    return found.stdout.decode().strip()


def interpreter(host: str, root: str) -> str:
    return select_python(host, root, discover(host))


def render_launcher(python: str, bundle: str, uv: str | None, valid: bool) -> str:
    metadata = json.dumps({"python": python, "uv": uv}, separators=(",", ":"))
    lines = ["#!/bin/sh", f"# mco: {metadata}"]
    if uv is not None:
        lines += [f"MCO_UV={shlex.quote(uv)}", "export MCO_UV"]
        if valid:
            directory = uv.rsplit("/", 1)[0] or "/"
            lines += [f'PATH={shlex.quote(directory)}:"${{PATH-}}"', "export PATH"]
    lines.append(f'exec {shlex.quote(python)} {shlex.quote(bundle)} "$@"')
    return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class Controller:
    python: str
    uv: str | None


def launcher_path(host: str, root: str) -> str:
    id, _ = bundle()
    target = hashlib.sha256(host.encode()).hexdigest()[:12]
    return f"{root}/.mco/bin/mco-{id}-{target}"


METADATA = r"""
{
    IFS= read -r first &&
    IFS= read -r second &&
    [ "$first" = '#!/bin/sh' ] || exit 1
    case "$second" in
        '# mco: '*) printf '%s\n' "${second#"# mco: "}";;
        *) exit 1;;
    esac
} <"$1"
"""


WRITE = r"""
directory=${1%/*}
name=${1##*/}
tmp=$(mktemp "$directory/.$name.XXXXXXXX") || exit 1
trap 'rm -f "$tmp"' EXIT HUP INT TERM
cat >"$tmp" || exit 1
chmod "$2" "$tmp" && mv "$tmp" "$1"
"""


def cached_controller(host: str, launcher: str) -> Controller | None:
    result = run(host, ["sh", "-c", METADATA, "sh", launcher])
    if result.returncode:
        return None
    try:
        data = json.loads(result.stdout)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or set(data) != {"python", "uv"}:
        return None
    python = data["python"]
    uv = data["uv"]
    if not isinstance(python, str) or not python.startswith("/"):
        return None
    if uv is not None and (not isinstance(uv, str) or not uv.startswith("/")):
        return None
    return Controller(python, uv)


def write_remote(host: str, path: str, content: bytes, mode: str) -> None:
    result = run(host, ["sh", "-c", WRITE, "sh", path, mode], content)
    if result.returncode:
        raise Refused("install_failed", command_failure(f"write {path}", result), host)


def prepare_directory(host: str, directory: str) -> None:
    made = run(host, ["mkdir", "-p", directory])
    if made.returncode:
        raise Refused(
            "install_failed", command_failure(f"mkdir -p {directory}", made), host
        )


def check_controller(host: str, launcher: str):
    return run(host, [launcher, "--version"])


def install(host: str, root: str) -> str:
    id, data = bundle()
    directory = f"{root}/.mco/bin"
    zip_path = f"{directory}/mco-{id}.pyz"
    launcher = launcher_path(host, root)
    cached = cached_controller(host, launcher)
    if cached is not None:
        tool = discover(host, cached.uv)
        checked = check_controller(host, launcher)
        if checked.returncode:
            prepare_directory(host, directory)
            write_remote(host, zip_path, data, "644")
            retried = check_controller(host, launcher)
            if retried.returncode == 0:
                checked = retried
            else:
                failed_repair = command_failure(f"{launcher} --version", retried)
                python = select_python(host, root, tool)
                script = render_launcher(
                    python, zip_path, tool.path, tool.status == "valid"
                )
                write_remote(host, launcher, script.encode(), "755")
                final = check_controller(host, launcher)
                if final.returncode:
                    detail = command_failure(f"{launcher} --version", final)
                    raise Refused("install_failed", f"{failed_repair}; {detail}", host)
                return launcher
        if checked.returncode == 0 and tool.path == cached.uv:
            return launcher
        script = render_launcher(
            cached.python,
            zip_path,
            tool.path if tool.status != "missing" else None,
            tool.status == "valid",
        )
        write_remote(host, launcher, script.encode(), "755")
        changed = check_controller(host, launcher)
        if changed.returncode:
            raise Refused(
                "install_failed",
                command_failure(f"{launcher} --version", changed),
                host,
            )
        return launcher

    tool = discover(host)
    python = select_python(host, root, tool)
    prepare_directory(host, directory)
    if run(host, ["test", "-f", zip_path]).returncode != 0:
        write_remote(host, zip_path, data, "644")
    script = render_launcher(
        python,
        zip_path,
        tool.path if tool.status != "missing" else None,
        tool.status == "valid",
    )
    write_remote(host, launcher, script.encode(), "755")
    checked = check_controller(host, launcher)
    if checked.returncode:
        raise Refused(
            "install_failed", command_failure(f"{launcher} --version", checked), host
        )
    return launcher


def parse_hosts(items: Sequence[str]) -> tuple[str, ...]:
    hosts = []
    for item in items:
        left, dots, right = item.partition("..")
        cut = len(left)
        while cut and left[cut - 1].isdigit():
            cut -= 1
        start = left[cut:]
        if dots and start.isdigit() and right.isdigit():
            first, last = int(start), int(right)
            if first > last:
                raise Refused("invalid_hosts", f"Descending host range: {item}.")
            width = max(len(start), len(right))
            names = [f"{left[:cut]}{n:0{width}d}" for n in range(first, last + 1)]
        elif dots:
            raise Refused("invalid_hosts", f"Invalid host range: {item}.")
        elif item:
            names = [item]
        else:
            raise Refused("invalid_hosts", "Host names cannot be empty.")
        hosts.extend(names)
    return tuple(dict.fromkeys(hosts))


def call(
    host: str, launcher: str, args: Sequence[str], cwd: str | None = None
) -> Report:
    result = run(
        host,
        [
            "sh",
            "-c",
            f"cd {shlex.quote(cwd)} && {shlex.join([launcher, *args, '--json'])}",
        ]
        if cwd
        else [launcher, *args, "--json"],
    )
    message = result.stderr.decode(errors="replace")
    if message:
        sys.stderr.write(message)
    try:
        data = json.loads(result.stdout)
        if set(data) != {
            "schema",
            "command",
            "outcome",
            "result",
            "warnings",
            "errors",
            "next",
        }:
            raise ValueError("unexpected JSON shape")
        return Report(
            data["command"],
            cast(Name, data["outcome"]),
            data["result"],
            tuple(Note(**note) for note in data["warnings"]),
            tuple(Note(**note) for note in data["errors"]),
            tuple(data["next"]),
        )
    except (ValueError, KeyError, TypeError) as error:
        lines = message.strip().splitlines()
        note = lines[-1] if lines else result.stdout.decode(errors="replace").strip()
        return Report(
            args[0] if args else "mco",
            "failed",
            errors=(Note("invalid_remote_output", note or str(error), host),),
        )
