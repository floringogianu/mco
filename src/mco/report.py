import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

Name = Literal["ok", "planned", "applied", "unchanged", "failed", "partial"]


@dataclass(frozen=True, slots=True)
class Note:
    code: str
    message: str
    target: str | None = None


@dataclass(frozen=True, slots=True)
class Report:
    command: str
    outcome: Name
    result: Mapping[str, Any] | None = None
    warnings: tuple[Note, ...] = ()
    errors: tuple[Note, ...] = ()
    next: tuple[str, ...] = ()


class Refused(Exception):
    def __init__(
        self,
        note: Note | str,
        message: str | None = None,
        target: str | None = None,
    ) -> None:
        self.note = (
            note if isinstance(note, Note) else Note(note, message or note, target)
        )
        super().__init__(self.note.message)


def exit_code(report: Report) -> int:
    return {"failed": 1, "partial": 3}.get(report.outcome, 0)


def to_json(report: Report) -> str:
    return json.dumps(
        {
            "schema": 1,
            "command": report.command,
            "outcome": report.outcome,
            "result": report.result,
            "warnings": [asdict(note) for note in report.warnings],
            "errors": [asdict(note) for note in report.errors],
            "next": list(report.next),
        },
        indent=2,
    )
