"""Presentation helpers for safe phrasebook template rendering."""

import re
from itertools import groupby

from k_recall.search_repository import GroupSummary
from k_recall.search_service import SearchMatch

__all__ = ["emphasis_segments", "group_match_runs"]

type EmphasisSegment = tuple[str, bool]
type GroupMatchRun = tuple[GroupSummary, tuple[SearchMatch, ...], str]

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


def group_match_runs(
    groups: tuple[GroupSummary, ...], matches: tuple[SearchMatch, ...]
) -> list[GroupMatchRun]:
    """Group only adjacent ranked matches so their global order remains intact."""
    groups_by_id = {group.id: group for group in groups}
    return [
        (groups_by_id[group_id], tuple(run), f"_group-{group_id}-{index}")
        for index, (group_id, run) in enumerate(
            groupby(matches, key=lambda match: match.entry.group), start=1
        )
    ]
