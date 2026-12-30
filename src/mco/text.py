import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

Paint = Callable[[object, str | None], str]
STYLES = {"bold": 1, "dim": 2, "red": 31, "green": 32, "yellow": 33}
SGR = re.compile(r"\x1b\[[0-9;]*m")


def painter(enabled: bool) -> Paint:
    def paint(value: object, style: str | None) -> str:
        value = str(value)
        if not enabled or style is None:
            return value
        return f"\033[{STYLES[style]}m{value}\033[0m"

    return paint


def visible_width(value: object) -> int:
    return len(SGR.sub("", str(value)))


def padded(value: str, width: int) -> str:
    return value + " " * (width - visible_width(value))


def colour_enabled(tty: bool, environment: Mapping[str, str]) -> bool:
    return tty and environment.get("TERM") != "dumb" and not environment.get("NO_COLOR")


def outcome_style(outcome: str) -> str | None:
    return {
        "applied": "green",
        "unchanged": "dim",
        "failed": "red",
        "partial": "yellow",
    }.get(outcome)


def table(header, rows, paint: Paint, groups: Mapping[int, str] | None = None) -> str:
    records = [[str(value) for value in row] for row in rows]
    widths = [
        max(
            visible_width(header[index]),
            *(visible_width(row[index]) for row in records),
        )
        if records
        else visible_width(header[index])
        for index in range(len(header))
    ]
    lines = []
    for position, row in enumerate([list(header), *records]):
        if position and groups and position - 1 in groups:
            lines.append(groups[position - 1])
        if position == 0:
            row = [paint(value, "bold") for value in row]
        lines.append(
            "  ".join(
                padded(value, widths[index]) for index, value in enumerate(row)
            ).rstrip()
        )
    return "\n".join(lines)


def shorten(rows: Sequence, limit: int):
    if limit < 4 or len(rows) <= limit:
        return list(rows)
    left = limit // 2
    right = limit - left - 1
    return [*rows[:left], None, *rows[-right:]]


def ago(then: str, now: str) -> str:
    before = datetime.fromisoformat(then)
    current = datetime.fromisoformat(now)
    seconds = max(0, int((current - before).total_seconds()))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"
