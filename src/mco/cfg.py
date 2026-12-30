import re
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml


class Cfg(SimpleNamespace):
    """Dot access with `**cfg` unpacking and YAML display."""

    def keys(self):
        return vars(self).keys()

    def __getitem__(self, key: str) -> Any:
        return vars(self)[key]

    def __str__(self) -> str:
        return dump_yaml(to_dict(self))


class Loader(yaml.SafeLoader):
    pass


Loader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^[-+]?[0-9][0-9_]*(\.[0-9_]*)?[eE][-+]?[0-9]+$"),
    list("-+0123456789"),
)


def load(path: str | Path) -> Cfg:
    return to_cfg(load_yaml(Path(path).read_text()))


def load_yaml(text: str) -> dict[str, Any]:
    return yaml.load(text, Loader) or {}


def dump_yaml(data: Mapping[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False)


def to_cfg(data: Any) -> Any:
    if isinstance(data, dict) and all(isinstance(key, str) for key in data):
        return Cfg(**{key: to_cfg(value) for key, value in data.items()})
    return data


def to_dict(cfg: Any) -> Any:
    if isinstance(cfg, Cfg):
        return {key: to_dict(value) for key, value in vars(cfg).items()}
    return cfg


def flat(cfg: Cfg, prefix: str = "") -> dict[str, Any]:
    """Return dotted keys, such as `agent.args.lr`, for loggers."""
    items = {}
    for key, value in vars(cfg).items():
        if isinstance(value, Cfg):
            items |= flat(value, f"{prefix}{key}.")
        else:
            items[prefix + key] = value
    return items
