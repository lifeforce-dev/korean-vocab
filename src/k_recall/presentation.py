"""Presentation helpers for safe phrasebook template rendering."""

import re

from k_recall.schemas import Entry, Group

__all__ = ["emphasis_segments", "group_entries"]

type EmphasisSegment = tuple[str, bool]

_EMPHASIS_PATTERN = re.compile(r"(\*[^*]+\*)")


def emphasis_segments(text: str) -> list[EmphasisSegment]:
    """Split asterisk-delimited spans without producing HTML."""
    return [
        (part[1:-1], True)
        if _EMPHASIS_PATTERN.fullmatch(part) is not None
        else (part, False)
        for part in _EMPHASIS_PATTERN.split(text)
        if part
    ]


def group_entries(
    groups: list[Group], entries: list[Entry]
) -> list[tuple[Group, list[Entry]]]:
    """Pair groups with their entries while preserving corpus order."""
    entries_by_group: dict[str, list[Entry]] = {group.id: [] for group in groups}
    for entry in entries:
        entries_by_group[entry.group].append(entry)
    return [(group, entries_by_group[group.id]) for group in groups]
