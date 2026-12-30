import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mco.report import Refused

EXCLUDED = {".git", ".mco", ".venv", ".venvs", "__pycache__", "results"}


@dataclass(frozen=True, slots=True)
class Source:
    id: str
    root: Path
    files: tuple[str, ...]
    size: int
    commit: str | None
    dirty: bool
    project: Path = Path(".")


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments], capture_output=True, check=False
    )


def repository(root: Path) -> Path | None:
    result = git(root, "rev-parse", "--show-toplevel")
    if result.returncode or not result.stdout.strip():
        return None
    return Path(os.fsdecode(result.stdout.strip())).resolve()


def tracked(root: Path) -> tuple[str, ...]:
    output = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if output.returncode:
        raise Refused("snapshot_failed", output.stderr.decode().strip())
    names = []
    for raw in output.stdout.split(b"\0"):
        if not raw:
            continue
        relative = os.fsdecode(raw)
        path = root / relative
        if path.is_dir():
            raise Refused("submodule", f"Submodules are not supported: {relative}.")
        if path.is_file() and not set(Path(relative).parts) & EXCLUDED:
            names.append(Path(relative).as_posix())
    return tuple(sorted(names))


def walked(root: Path) -> tuple[str, ...]:
    names = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(
            name for name in subdirectories if name not in EXCLUDED
        )
        base = Path(directory)
        names.extend(
            (base / name).relative_to(root).as_posix()
            for name in files
            if (base / name).is_file()
        )
    return tuple(sorted(names))


def digest(root: Path, files: tuple[str, ...]) -> str:
    hashed = hashlib.sha256()
    for relative in files:
        path = root / relative
        size = path.stat().st_size
        mode = path.stat().st_mode
        name = relative.encode()
        hashed.update(len(name).to_bytes(4, "big"))
        hashed.update(name)
        hashed.update(bytes([bool(mode & 0o111)]))
        hashed.update(size.to_bytes(8, "big"))
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                hashed.update(chunk)
    return hashed.hexdigest()[:8]


def scan(root: Path) -> Source:
    working = root.resolve()
    repository_root = repository(working)
    root = repository_root or working
    if repository_root is None:
        files = walked(root)
        commit = None
        dirty = False
    else:
        files = tracked(root)
        head = git(root, "rev-parse", "HEAD")
        commit = head.stdout.decode().strip() if head.returncode == 0 else None
        status = git(root, "status", "--porcelain", "-z", "--untracked-files=all")
        dirty = bool(status.stdout)
    size = sum((root / file).stat().st_size for file in files)
    project = working.relative_to(root)
    return Source(digest(root, files), root, files, size, commit, dirty, project)


def entrypoint(source: Source, value: str) -> str:
    root = source.root.resolve()
    project = (root / source.project).resolve()
    candidate = Path(value)
    path = (candidate if candidate.is_absolute() else project / candidate).resolve()
    if not path.is_relative_to(project) or not path.is_file():
        raise Refused(
            "invalid_entrypoint",
            f"Entrypoint {value!r} is not a file inside training project {project}.",
            value,
        )
    return path.relative_to(root).as_posix()


def metadata(source: Source) -> dict[str, object]:
    return {
        "id": source.id,
        "commit": source.commit,
        "dirty": source.dirty,
        "project": source.project.as_posix(),
        "files": list(source.files),
    }


def contained(value: object, root: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise Refused(
            "invalid_source", "Source paths must be nonempty strings.", str(root)
        )
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise Refused(
            "invalid_source", f"Source path escapes its bundle: {value}.", str(root)
        )
    return path


def project_directory(root: Path, value: object) -> Path:
    project = contained(value, root)
    path = (root / project).resolve()
    if not path.is_relative_to(root) or not path.is_dir():
        raise Refused(
            "invalid_source", f"Invalid training project: {project}.", str(root)
        )
    return path


def training_project(root: Path) -> Path:
    root = root.resolve()
    descriptor = root / ".mco/source.json"
    if not descriptor.is_file():
        return root
    try:
        data = json.loads(descriptor.read_text())
    except ValueError as error:
        raise Refused("invalid_source", str(error), str(root)) from error
    if not isinstance(data, dict):
        raise Refused("invalid_source", "Invalid source descriptor.", str(root))
    return project_directory(root, data.get("project", "."))


def restore(root: Path) -> Source:
    root = root.resolve()
    descriptor = root / ".mco/source.json"
    project = Path(".")
    if not descriptor.is_file():
        files = walked(root)
        commit = None
        dirty = False
        recorded = digest(root, files)
    else:
        try:
            data = json.loads(descriptor.read_text())
        except ValueError as error:
            raise Refused("invalid_source", str(error), str(root)) from error
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise Refused("invalid_source", "Invalid source descriptor.", str(root))
        recorded = data["id"]
        commit = data.get("commit")
        dirty = bool(data.get("dirty", False))
        legacy_upload = "files" not in data and "project" not in data
        if legacy_upload:
            files = tuple(
                name
                for name in walked(root)
                if name != ".mco-config" and not name.startswith(".mco-config/")
            )
        else:
            if not isinstance(data.get("files"), list):
                raise Refused(
                    "invalid_source", "Source descriptor has no file list.", str(root)
                )
            files = tuple(contained(value, root).as_posix() for value in data["files"])
            if any(".mco" in Path(name).parts for name in files):
                raise Refused(
                    "invalid_source", "Source files cannot include .mco.", str(root)
                )
            project = contained(data.get("project", "."), root)
        actual = digest(root, files)
        if actual != recorded:
            raise Refused(
                "source_transfer",
                f"Source ID {recorded} differs from the archived files ({actual}).",
                str(root),
            )
    project_directory(root, project.as_posix())
    size = sum((root / file).stat().st_size for file in files)
    return Source(recorded, root, files, size, commit, dirty, project)


def take(source: Source, to: Path) -> None:
    if to.exists():
        return
    to.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{to.name}.", dir=to.parent))
    try:
        for relative in source.files:
            target = temporary / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source.root / relative, target)
        information = temporary / ".mco/source.json"
        information.parent.mkdir()
        information.write_text(json.dumps(metadata(source), sort_keys=True))
        temporary.rename(to)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
