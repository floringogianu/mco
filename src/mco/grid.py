import hashlib
import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mco.refs import label
from mco.report import Refused

RESERVED = {"run_id", "out_dir", "src_dir", "env_dir", "hps"}


@dataclass(frozen=True, slots=True)
class Grid:
    path: Path | None
    values: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Variant:
    config: Mapping[str, Any]
    hps: Mapping[str, Any]
    grid: Path | None = None


def flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    result = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, Mapping) and all(isinstance(k, str) for k in value):
            result.update(flatten(value, f"{path}."))
        else:
            result[path] = value
    return result


def put(config: Mapping[str, Any], path: Sequence[str], value: Any) -> dict[str, Any]:
    key = path[0]
    child = put(config[key], path[1:], value) if len(path) > 1 else value
    return {**config, key: child}


def get(config: Mapping[str, Any], path: Sequence[str]) -> Any:
    key = path[0]
    return config[key] if len(path) == 1 else get(config[key], path[1:])


def check_keys(data: Mapping[str, Any], root: bool = True) -> None:
    for key, value in data.items():
        if key == "keys" or root and key in RESERVED:
            raise Refused("reserved_config", f"Configuration key {key!r} is reserved.")
        if isinstance(value, Mapping):
            check_keys(value, False)


def expand(default: Mapping[str, Any], grid: Mapping[str, Any]) -> tuple[Variant, ...]:
    check_keys(default)
    check_keys(grid)
    choices = flatten(grid)
    missing = set(choices) - set(flatten(default))
    if missing:
        names = ", ".join(sorted(missing))
        raise Refused(
            "unknown_grid_key", f"Grid keys absent from default.yaml: {names}."
        )
    for key, values in choices.items():
        if not isinstance(values, list):
            raise Refused("invalid_grid", f"Grid value {key!r} must be a list.")
    items = tuple(choices.items())
    variants = []
    for values in itertools.product(*(values for _, values in items)):
        config = default
        for (key, _), value in zip(items, values, strict=True):
            config = put(config, key.split("."), value)
        variants.append(Variant(config, dict(zip(choices, values, strict=True))))
    return tuple(variants)


def combine(default, grids):
    variants = tuple(
        replace(variant, grid=grid.path)
        for grid in grids
        for variant in expand(default, grid.values)
    )
    seen = {}
    for variant in variants:
        canonical = json.dumps(variant.config, sort_keys=True, separators=(",", ":"))
        previous = seen.get(canonical)
        if previous is None:
            seen[canonical] = variant
        elif previous.grid != variant.grid:
            fields = dict.fromkeys((*previous.hps, *variant.hps))
            details = ", ".join(
                f"{key}={label(get(variant.config, key.split('.')))}" for key in fields
            )
            raise Refused(
                "duplicate_grid_config",
                f"Duplicate training config from {previous.grid} and {variant.grid}: {details}",
            )
    return variants


def trial_key(config: Mapping[str, Any], source: str, env: str, entrypoint: str) -> str:
    canonical = json.dumps(
        {"config": config, "source": source, "env": env, "entrypoint": entrypoint},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def origins(variants, source: str, env: str, entrypoint: str):
    return {
        trial_key(variant.config, source, env, entrypoint): (
            str(variant.grid) if variant.grid else None
        )
        for variant in variants
    }
