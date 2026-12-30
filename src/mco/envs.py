import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from mco import snapshot
from mco.report import Refused
from mco.snapshot import Source
from mco.store import locked

PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


@dataclass(frozen=True, slots=True)
class Env:
    id: str
    path: Path
    origin: Path | None
    ready: bool
    lock: str | None = None


@dataclass(frozen=True, slots=True)
class LocalSource:
    package: str
    given: str
    path: Path


def packages(env: Path) -> tuple[str, ...]:
    code = (
        "import importlib.metadata as m, platform; "
        "print('python==' + platform.python_version()); "
        "items = sorted((d.metadata['Name'], d.version) for d in m.distributions()); "
        "print('\\n'.join(f'{name}=={version}' for name, version in items))"
    )
    result = subprocess.run(
        [env / "bin/python", "-c", code], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise Refused("env_broken", result.stderr.strip() or f"Cannot run {env}.")
    return tuple(result.stdout.splitlines())


def external_id(origin: Path, installed: tuple[str, ...]) -> str:
    canonical = json.dumps([str(origin), installed])
    return hashlib.sha256(canonical.encode()).hexdigest()[:8]


def check(env: Env) -> None:
    if env.origin is not None and external_id(env.origin, packages(env.path)) != env.id:
        raise Refused(
            "env_changed",
            f"Environment {env.origin} changed; stage it again for new trials.",
            str(env.origin),
        )


def path_sources(source: Source, exported: str = "") -> tuple[LocalSource, ...]:
    root = source.root.resolve()
    project = (root / source.project).resolve()
    manifest_path = project / "pyproject.toml"
    try:
        manifest = tomllib.loads(manifest_path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise Refused(
            "env_failed", f"Invalid {manifest_path}: {error}", str(manifest_path)
        ) from error
    found: list[LocalSource] = []
    seen = set()

    def local(package: str, given: str) -> None:
        candidate = Path(given)
        target = (
            candidate if candidate.is_absolute() else project / candidate
        ).resolve()
        if not target.is_relative_to(root):
            manifest_name = manifest_path.relative_to(root).as_posix()
            raise Refused(
                "external_path_dependency",
                f"{package or target.name} uses {given!r} in {manifest_name}, outside "
                f"source bundle {root}. Use a Git/registry source or keep the checkout in the bundle.",
                given,
            )
        item = LocalSource(package or target.name, given, target)
        if item not in seen:
            seen.add(item)
            found.append(item)

    sources = manifest.get("tool", {}).get("uv", {}).get("sources", {})
    for package, declaration in sources.items():
        declarations = declaration if isinstance(declaration, list) else [declaration]
        for value in declarations:
            if isinstance(value, dict) and isinstance(value.get("path"), str):
                local(package, value["path"])

    dependencies = list(manifest.get("project", {}).get("dependencies", []))
    optional = manifest.get("project", {}).get("optional-dependencies", {})
    for values in optional.values():
        dependencies.extend(values)

    def file_requirement(requirement: str) -> None:
        requirement = requirement.split(" ; ", 1)[0].strip()
        package, separator, url = requirement.partition("@")
        if separator and url.strip().startswith("file:"):
            value = url.strip()
        elif requirement.strip().startswith("file:"):
            package, value = "", requirement.strip()
        else:
            return
        if value.startswith("file://"):
            parsed = urlsplit(value)
            prefix = "" if parsed.netloc in {"", "localhost"} else f"//{parsed.netloc}"
            given = prefix + unquote(parsed.path)
        else:
            given = unquote(value.removeprefix("file:"))
        local(package.strip().split("[", 1)[0], given)

    for requirement in dependencies:
        if isinstance(requirement, str):
            file_requirement(requirement)

    for raw_line in exported.splitlines():
        line = raw_line.strip().split(" ; ", 1)[0].rstrip()
        if line.startswith("-e "):
            line = line[3:].strip()
        if "@" in line or line.startswith("file:"):
            file_requirement(line)
        elif line.startswith((".", "/")):
            local("", line)
    return tuple(found)


def local_identity(source: Source, target: Path) -> str:
    root = source.root.resolve()
    files = (
        snapshot.tracked(target)
        if snapshot.repository(root) == root
        else snapshot.walked(target)
    )
    if target == root and source.project != Path("."):
        prefix = source.project.as_posix() + "/"
        files = tuple(
            name
            for name in files
            if name != source.project.as_posix() and not name.startswith(prefix)
        )
    return snapshot.digest(target, files)


def identity_requirements(source: Source, requirements: str) -> str:
    project = (source.root / source.project).resolve()
    local_sources: dict[Path, LocalSource] = {}
    for item in path_sources(source, requirements):
        local_sources.setdefault(item.path, item)
    identities: dict[Path, str] = {}
    output = []
    for raw_line in requirements.splitlines(keepends=True):
        line, separator, marker = raw_line.strip().partition(" ; ")
        line = line.strip()
        package = ""
        value = line
        if line.startswith("-e "):
            value = line[3:].strip()
        elif "@" in line and line.partition("@")[2].strip().startswith("file:"):
            left, _, right = line.partition("@")
            package = left.strip().split("[", 1)[0]
            value = right.strip()
        elif not line.startswith((".", "/")):
            output.append(raw_line)
            continue
        if value.startswith("file:"):
            if value.startswith("file://"):
                parsed = urlsplit(value)
                prefix = (
                    "" if parsed.netloc in {"", "localhost"} else f"//{parsed.netloc}"
                )
                value = prefix + unquote(parsed.path)
            else:
                value = unquote(value.removeprefix("file:"))
        candidate = Path(value)
        target = (
            candidate if candidate.is_absolute() else project / candidate
        ).resolve()
        item = local_sources[target]
        if item.path not in identities:
            identities[item.path] = local_identity(source, item.path)
        fingerprint = identities[item.path]
        ending = raw_line[len(raw_line.rstrip("\r\n")) :]
        name = package or item.package
        marker_text = f" ; {marker}" if separator else ""
        output.append(f"{name} @ file:mco-local/{fingerprint}{marker_text}{ending}")
    return "".join(output)


def identify(
    source: Source, root: Path, given: Path | None, options: tuple[str, ...]
) -> Env:
    root = root.resolve()
    project = (source.root / source.project).resolve()
    if given is not None:
        if options:
            raise Refused(
                "env_options", "--group and --extra cannot be used with --env."
            )
        if not (given / "bin/python").is_file():
            raise Refused("invalid_env", f"No bin/python in {given}.", str(given))
        origin = given.resolve()
        installed = packages(given)
        id = external_id(origin, installed)
        path = root / ".venvs" / id
        return Env(id, path, origin, path.exists())

    if not (project / "pyproject.toml").is_file():
        raise Refused("env_needed", f"No pyproject.toml in {project}; use --env.")
    lock_used = not (project / "uv.lock").exists()
    if lock_used and any(
        (project / name).exists() for name in ("poetry.lock", "pdm.lock", "pixi.lock")
    ):
        raise Refused(
            "env_needed", "Another package manager's lock file exists; use --env."
        )
    path_sources(source)
    validate(project, options, lock_used)

    def export(directory: Path) -> str:
        return uv(
            directory,
            [
                "export",
                "--frozen",
                "--no-emit-project",
                "--no-header",
                "--no-annotate",
                "--format",
                "requirements-txt",
                *options,
            ],
        ).stdout

    if not lock_used:
        requirements = export(project)
        lock = None
    else:
        with tempfile.TemporaryDirectory(prefix="mco-lock-") as raw:
            directory = copy_source(source, Path(raw) / "source")
            uv(directory, ["lock"])
            requirements = export(directory)
            lock = (directory / "uv.lock").read_text()
    requirements = identity_requirements(source, requirements)
    target = f"{sys.platform}-{platform.machine()}"
    canonical = json.dumps([PYTHON, target, options, requirements])
    id = hashlib.sha256(canonical.encode()).hexdigest()[:8]
    path = root / ".venvs" / id
    return Env(id, path, None, (path / ".complete").exists(), lock)


INSTALL = "curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh"
VERSION = r"uv\s+(\d+\.\d+\.\d+(?:[A-Za-z0-9.+-]*))(?:\s+.*)?"


def missing() -> Refused:
    return Refused(
        "uv_missing",
        "uv is required to construct an environment. Checked PATH, XDG_BIN_HOME, "
        "XDG_DATA_HOME, ~/.local/bin, ~/.cargo/bin, Homebrew and system locations. "
        f"Install it manually with: {INSTALL}; or pass --env DIR.",
    )


def executable() -> str | None:
    given = os.environ.get("MCO_UV")
    if given is None:
        return shutil.which("uv")
    path = Path(given)
    if not path.is_absolute():
        raise Refused("uv_broken", f"MCO_UV must be absolute, not {given!r}.", given)
    if not path.exists() and not path.is_symlink():
        raise Refused("uv_broken", f"Selected uv does not exist: {given}.", given)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise Refused("uv_broken", f"Selected uv is not executable: {given}.", given)
    return given


def invoke(
    tool: str,
    directory: Path,
    arguments: list[str],
    env: dict[str, str] | None = None,
    timeout: float | None = None,
):
    try:
        return subprocess.run(
            [tool, *arguments],
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except OSError as error:
        raise Refused("uv_broken", f"Cannot execute {tool}: {error}.", tool) from error
    except subprocess.TimeoutExpired as error:
        raise Refused(
            "uv_broken", f"{tool} timed out after {timeout:g} seconds.", tool
        ) from error


def failure(command: list[str], result) -> str:
    lines = result.stderr.strip().splitlines()
    detail = lines[-1] if lines else None
    fallback = f"{shlex.join(command)} exited {result.returncode} without diagnostics."
    return detail or fallback


def declared(help_text: str, option: str) -> bool:
    pattern = rf"(?:^|[,\s]){re.escape(option)}(?=$|[,\s=])"
    for line in help_text.splitlines():
        candidate = line.strip()
        if not candidate.startswith("-"):
            continue
        declarations = candidate.split("  ", 1)[0]
        if re.search(pattern, declarations):
            return True
    return False


def validate(directory: Path, options: tuple[str, ...], lock_used: bool) -> None:
    tool = executable()
    if tool is None:
        raise missing()
    version = invoke(tool, directory, ["--version"], timeout=10)
    if version.returncode:
        raise Refused("uv_broken", failure([tool, "--version"], version), tool)
    lines = version.stdout.strip().splitlines()
    match = re.fullmatch(VERSION, lines[0]) if len(lines) == 1 else None
    if match is None:
        output = version.stdout.strip() or "<empty>"
        raise Refused(
            "uv_broken", f"{tool} returned invalid version output: {output}.", tool
        )
    installed = match.group(1)
    requested = tuple(option for option in options if option in {"--group", "--extra"})
    required = {
        "export": (
            "--frozen",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
            "--format",
            *requested,
        ),
        "sync": (
            "--frozen",
            "--no-install-project",
            "--no-editable",
            "--compile-bytecode",
            *requested,
        ),
    }
    if lock_used:
        required["lock"] = ()
    for command, flags in required.items():
        arguments = [command, "--help"]
        help_result = invoke(tool, directory, arguments, timeout=10)
        if help_result.returncode:
            detail = failure([tool, *arguments], help_result)
            raise Refused(
                "uv_unsupported",
                f"uv {installed} does not support {command}: {detail}",
                tool,
            )
        absent = tuple(flag for flag in flags if not declared(help_result.stdout, flag))
        if absent:
            raise Refused(
                "uv_unsupported",
                f"uv {installed} lacks required {command} option(s): {', '.join(absent)}.",
                tool,
            )


def uv(directory: Path, arguments: list[str], env: dict[str, str] | None = None):
    tool = executable()
    if tool is None:
        raise missing()
    result = invoke(tool, directory, arguments, env)
    sys.stderr.write(result.stderr)
    if result.returncode:
        raise Refused("env_failed", failure([tool, *arguments], result), tool)
    return result


def copy_source(source: Source, target: Path) -> Path:
    shutil.copytree(
        source.root,
        target,
        ignore=shutil.ignore_patterns(
            ".git", ".mco", ".venv", ".venvs", "results", "__pycache__"
        ),
    )
    return target / source.project


def provide(env: Env, source: Source, options: tuple[str, ...]) -> None:
    env.path.parent.mkdir(parents=True, exist_ok=True)
    with locked(env.path.with_suffix(".lock")):
        if env.origin is not None:
            if env.path.is_symlink() and env.path.resolve() == env.origin:
                return
            if env.path.exists() or env.path.is_symlink():
                raise Refused(
                    "env_exists", f"Environment path {env.path} already exists."
                )
            env.path.symlink_to(env.origin, target_is_directory=True)
            return
        if (env.path / ".complete").exists():
            return
        if env.path.is_symlink():
            env.path.unlink()
        elif env.path.exists():
            shutil.rmtree(env.path)
        with tempfile.TemporaryDirectory(prefix="mco-env-") as raw:
            directory = source.root / source.project
            if env.lock is not None:
                directory = copy_source(source, Path(raw) / "source")
                (directory / "uv.lock").write_text(env.lock)
            variables = os.environ | {
                "UV_PROJECT_ENVIRONMENT": str(env.path),
                "UV_PYTHON": PYTHON,
                "UV_PYTHON_INSTALL_DIR": str(env.path.parent.parent / ".python"),
                "UV_PYTHON_PREFERENCE": "only-managed",
            }
            uv(
                directory,
                [
                    "sync",
                    "--frozen",
                    "--no-install-project",
                    "--no-editable",
                    "--compile-bytecode",
                    *options,
                ],
                variables,
            )
        if env.lock is not None:
            env.path.with_suffix(".uv.lock").write_text(env.lock)
        (env.path / ".complete").write_text("")
