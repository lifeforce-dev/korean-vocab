"""Small, independent search oracles and shared characterization documents."""

import json
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from k_recall.schemas import CorpusDocument
from k_recall.search import normalize

__all__ = [
    "SearchResult",
    "fixture_corpus",
    "load_search_fixture",
    "osa_oracle",
    "rank_fixture",
]


class SearchResult(TypedDict):
    id: str
    rank: int
    exact: bool
    distance: int


class NormalizationCase(TypedDict):
    name: str
    text: str
    normalized: str
    utf16_length: int


class DistanceCase(TypedDict):
    source: str
    target: str
    distance: int


class SearchCase(TypedDict):
    name: str
    corpus: str
    query: str
    group_id: NotRequired[str | None]
    results: list[SearchResult]


class SearchFixture(TypedDict):
    unicode_version: str
    corpora: dict[str, dict[str, object]]
    normalization: list[NormalizationCase]
    osa: list[DistanceCase]
    osa_sequences: list[str]
    osa_distances: list[list[int]]
    searches: list[SearchCase]


def load_search_fixture() -> SearchFixture:
    """Read the frozen, self-contained JavaScript characterization."""
    path = Path(__file__).parent / "fixtures" / "search-parity.json"
    return cast("SearchFixture", json.loads(path.read_text(encoding="utf-8")))


def fixture_corpus(name: str) -> CorpusDocument:
    """Validate the same content used by Python, JavaScript and browser tests."""
    return CorpusDocument.model_validate(load_search_fixture()["corpora"][name])


def _units(text: str) -> list[int]:
    encoded = text.encode("utf-16-le", errors="surrogatepass")
    return [
        int.from_bytes(encoded[index : index + 2], "little")
        for index in range(0, len(encoded), 2)
    ]


def osa_oracle(source: str, target: str) -> int:
    """Use a full UTF-16 matrix, independent of the production row algorithm."""
    source_units, target_units = _units(source), _units(target)
    distances = [[0] * (len(target_units) + 1) for _ in range(len(source_units) + 1)]
    for index in range(len(source_units) + 1):
        distances[index][0] = index
    for index in range(len(target_units) + 1):
        distances[0][index] = index
    for row, source_unit in enumerate(source_units, 1):
        for column, target_unit in enumerate(target_units, 1):
            distances[row][column] = min(
                distances[row - 1][column] + 1,
                distances[row][column - 1] + 1,
                distances[row - 1][column - 1] + (source_unit != target_unit),
            )
            if (
                row >= 2
                and column >= 2
                and source_unit == target_units[column - 2]
                and target_unit == source_units[row - 2]
            ):
                distances[row][column] = min(
                    distances[row][column], distances[row - 2][column - 2] + 1
                )
    return distances[-1][-1]


def rank_fixture(
    query: str, corpus: CorpusDocument, group_id: str | None = None
) -> list[SearchResult]:
    """Characterize complete small corpora; never use this ranker in requests."""
    query = normalize(query)
    entries = [
        entry for entry in corpus.entries if not group_id or entry.group == group_id
    ]
    matches: list[SearchResult] = []
    for entry in entries:
        if not query:
            matches.append({"id": entry.id, "rank": 0, "exact": False, "distance": 0})
            continue
        ranks = [
            [entry.hangul, entry.roman, *entry.heardAs],
            [entry.gloss],
            [
                field
                for usage in entry.usages
                for field in (usage.label, usage.translation, usage.example)
            ],
        ]
        for rank, fields in enumerate(ranks, 1):
            normalized = [normalize(field) for field in fields]
            if any(query in field for field in normalized):
                matches.append(
                    {
                        "id": entry.id,
                        "rank": rank,
                        "exact": query in normalized,
                        "distance": 0,
                    }
                )
                break
    if not matches and len(_units(query)) >= 3:
        for entry in entries:
            distance = min(
                osa_oracle(query, normalize(field))
                for field in [entry.roman, *entry.heardAs]
            )
            if distance <= 2:
                matches.append(
                    {"id": entry.id, "rank": 4, "exact": False, "distance": distance}
                )
    group_order = {group.id: index for index, group in enumerate(corpus.groups)}
    entry_order = {
        entry.id: (group_order[entry.group], index)
        for index, entry in enumerate(corpus.entries)
    }
    return sorted(
        matches,
        key=lambda result: (
            result["rank"],
            not result["exact"],
            result["distance"],
            *entry_order[result["id"]],
        ),
    )
