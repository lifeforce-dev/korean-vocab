"""Real PostgreSQL search parity and parent, child and query bounds."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection

from k_recall.database import DatabaseResources
from k_recall.materialization import materialize_revision
from k_recall.models import PublishedState
from k_recall.repository import add_revision
from k_recall.schemas import MAX_REVISION, CorpusDocument
from k_recall.search_repository import get_search_head, load_entries, select_direct_page
from k_recall.search_service import (
    SearchRequest,
    TargetRequest,
    read_search_page,
    read_search_target,
)
from k_recall.service import seed_initial_corpus
from tests.search_resource_support import selected_search_resources
from tests.search_support import SearchResult, fixture_corpus, load_search_fixture


@dataclass(frozen=True, slots=True)
class QueryRead:
    statement: str
    row_count: int
    resources: frozenset[str]


def _fetched_rows(reads: list[QueryRead], resource: str) -> int:
    return sum(read.row_count for read in reads if resource in read.resources)


@asynccontextmanager
async def capture_reads(
    resources: DatabaseResources,
) -> AsyncGenerator[list[QueryRead]]:
    """Capture returned row counts without changing query execution."""
    reads: list[QueryRead] = []

    def capture(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            row_count = getattr(cursor, "rowcount", None)
            resources = selected_search_resources(context)
            assert isinstance(row_count, int)
            if resources:
                assert row_count >= 0
            reads.append(QueryRead(statement, row_count, resources))

    event.listen(resources.engine.sync_engine, "after_cursor_execute", capture)
    try:
        yield reads
    finally:
        event.remove(resources.engine.sync_engine, "after_cursor_execute", capture)


@pytest.mark.parametrize("name", list(load_search_fixture()["corpora"]))
async def test_all_fixture_pages_match_frozen_ordered_tuples(
    database_resources: DatabaseResources,
    name: str,
) -> None:
    corpus = fixture_corpus(name)
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    cases = [
        case for case in load_search_fixture()["searches"] if case["corpus"] == name
    ]
    for case in cases:
        combined: list[SearchResult] = []
        page_number = 1
        while True:
            async with (
                database_resources.session() as session,
                capture_reads(database_resources) as reads,
            ):
                page = await read_search_page(
                    session,
                    SearchRequest(
                        q=case["query"],
                        group=case.get("group_id"),
                        page=page_number,
                        limit=2,
                        revision=seeded.revision,
                    ),
                )
            assert page.revision == seeded.revision
            assert not any(".corpus" in read.statement for read in reads)
            is_fuzzy = bool(page.matches and page.matches[0].rank == 4)
            assert len(reads) <= (9 if is_fuzzy else 8)
            combined.extend(
                {
                    "id": match.entry.id,
                    "rank": match.rank,
                    "exact": match.exact,
                    "distance": match.distance,
                }
                for match in page.matches
            )
            if not page.has_more:
                break
            page_number += 1
            assert page_number <= len(corpus.entries), case["name"]
        assert combined == case["results"], case["name"]
        async with database_resources.session() as session:
            later = await read_search_page(
                session,
                SearchRequest(
                    q=case["query"],
                    group=case.get("group_id"),
                    page=page_number + 1,
                    limit=2,
                    revision=seeded.revision,
                ),
            )
        assert later.matches == (), case["name"]
        assert later.has_more is False


def fanout_corpus(size: int) -> CorpusDocument:
    """Give every parent the maximum child arrays, including duplicate references."""
    template = fixture_corpus("seed").entries[0].model_dump(exclude_unset=True)
    return CorpusDocument.model_validate(
        {
            "schema_version": 1,
            "groups": [
                {"id": "words", "name": "Words", "description": "Ordered words"}
            ],
            "entries": [
                {
                    **template,
                    "id": f"word-{index}",
                    "group": "words",
                    "roman": "needle",
                    "heardAs": [f"needle {child}" for child in range(100)],
                    "usages": [
                        {
                            "label": "needle",
                            "example": "needle",
                            "translation": "needle",
                        }
                    ]
                    * 100,
                    "notes": {
                        "related": [f"word-{(index + 1) % size}"] * 100,
                        "confusable": [f"word-{(index + 2) % size}"] * 100,
                    },
                }
                for index in range(size)
            ],
        }
    )


@pytest.mark.parametrize("size", [30, 31, 61])
async def test_default_page_bounds_parent_selection_and_high_fanout_children(
    database_resources: DatabaseResources,
    size: int,
) -> None:
    corpus = fanout_corpus(size)
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    async with (
        database_resources.session() as session,
        capture_reads(database_resources) as reads,
    ):
        page = await read_search_page(session, SearchRequest(q="needle"))
    assert [match.entry.id for match in page.matches] == [
        f"word-{index}" for index in range(30)
    ]
    assert page.has_more is (size > 30)
    assert len(page.matches) <= 30
    assert sum(len(match.entry.heardAs) for match in page.matches) <= 3000
    assert sum(len(match.entry.usages) for match in page.matches) <= 3000
    assert (
        sum(len(match.related) + len(match.confusable) for match in page.matches)
        <= 6000
    )
    assert len(reads) <= 8
    assert _fetched_rows(reads, "identity") <= 31
    assert _fetched_rows(reads, "display_parent") <= 30
    assert _fetched_rows(reads, "alias") <= 3000
    assert _fetched_rows(reads, "usage") <= 3000
    assert _fetched_rows(reads, "reference") <= 6000
    assert _fetched_rows(reads, "reference_label") <= 6000
    assert not any(".corpus" in read.statement for read in reads)
    for match in page.matches:
        expected = corpus.entries[int(match.entry.id.removeprefix("word-"))]
        assert match.entry.model_dump(exclude_unset=True) == expected.model_dump(
            exclude_unset=True
        )
        assert len(match.related) == len(match.confusable) == 100
        assert [label.id for label in match.related] == expected.notes.related
    async with (
        database_resources.session() as session,
        capture_reads(database_resources) as reads,
    ):
        target = await read_search_target(
            session,
            TargetRequest(entry_id=f"word-{size - 1}", revision=seeded.revision),
        )
    assert target.detail.entry.model_dump(exclude_unset=True) == corpus.entries[
        -1
    ].model_dump(exclude_unset=True)
    assert len(target.detail.entry.heardAs) <= 100
    assert len(target.detail.entry.usages) <= 100
    assert len(target.detail.related) + len(target.detail.confusable) <= 200
    assert len(reads) <= 6
    assert _fetched_rows(reads, "display_parent") <= 1
    assert _fetched_rows(reads, "alias") <= 100
    assert _fetched_rows(reads, "usage") <= 100
    assert _fetched_rows(reads, "reference") <= 200
    assert _fetched_rows(reads, "reference_label") <= 200
    assert not any(".corpus" in read.statement for read in reads)
    assert not any(
        "strpos" in read.statement or " OFFSET " in read.statement for read in reads
    )
    async with (
        database_resources.session() as session,
        capture_reads(database_resources) as reads,
    ):
        identities = await select_direct_page(
            session,
            revision=seeded.revision,
            query="needle",
            group=None,
            offset=0,
            limit=30,
        )
    assert len(identities) == min(size, 31)
    assert _fetched_rows(reads, "identity") <= 31


async def test_loader_preserves_optional_presence_duplicates_and_skinny_labels(
    database_resources: DatabaseResources,
) -> None:
    value = fixture_corpus("seed").model_dump(exclude_unset=True)
    value["entries"][0]["notes"] = {
        "related": [value["entries"][1]["id"]] * 2,
        "tone": "",
        "confusable": [],
    }
    value["entries"][0]["heardAs"] *= 2
    value["entries"][0]["unconfirmed"] = False
    value["entries"][0]["tags"] = [" fruit ", "food", "fruit"]
    value["entries"][0]["usages"][0]["aside"] = ""
    value["entries"][0]["usages"][0]["focus"] = [
        value["entries"][0]["usages"][0]["example"]
    ]
    value["entries"][1]["notes"] = {}
    value["entries"][1]["tags"] = []
    value["entries"][2]["notes"] = {"related": [], "confusable": [], "extra": ""}
    corpus = CorpusDocument.model_validate(value)
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    async with database_resources.session() as session:
        loaded = await load_entries(
            session, seeded.revision, [entry.id for entry in corpus.entries]
        )
    assert [detail.entry.model_dump(exclude_unset=True) for detail in loaded] == [
        entry.model_dump(exclude_unset=True) for entry in corpus.entries
    ]
    assert [(label.id, label.hangul, label.roman) for label in loaded[0].related] == [
        (corpus.entries[1].id, corpus.entries[1].hangul, corpus.entries[1].roman)
    ] * 2


async def test_maximum_page_offset_and_unknown_text_group_are_bounded_empty_reads(
    database_resources: DatabaseResources,
    seeded_revision: int,
) -> None:
    for query, group in (("", None), ("zzzzz", None), ("", "unknown %_\\")):
        async with (
            database_resources.session() as session,
            capture_reads(database_resources) as reads,
        ):
            page = await read_search_page(
                session,
                SearchRequest(q=query, group=group, page=MAX_REVISION, limit=100),
            )
        assert page.matches == ()
        assert not page.has_more
        assert len(reads) <= 5
        assert not any(".corpus" in read.statement for read in reads)


async def test_head_entry_count_is_the_revision_total_not_the_page_length(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )
    async with database_resources.session() as session:
        head = await get_search_head(session)
        empty_page = await read_search_page(session, SearchRequest(q="zzzzz", limit=2))
        target = await read_search_target(
            session, TargetRequest(entry_id=seed_document.entries[0].id)
        )

    assert head is not None
    assert (head.revision, head.entry_count) == (seeded.revision, 18)
    assert empty_page.matches == ()
    assert empty_page.entry_count == 18
    assert target.entry_count == 18

    grown = seed_document.model_copy(deep=True)
    grown.entries.append(
        grown.entries[-1].model_copy(deep=True, update={"id": "extra-entry"})
    )
    async with (
        database_resources.session_factory() as session,
        session.begin(),
    ):
        state = await session.get(PublishedState, 1, with_for_update=True)
        assert state is not None
        revision = await add_revision(
            session,
            schema_version=grown.schema_version,
            corpus=grown.model_dump(mode="json", exclude_unset=True),
            message="Nineteenth entry",
        )
        await materialize_revision(session, revision.id, grown)
        state.revision_id = revision.id

    async with database_resources.session() as session:
        republished = await get_search_head(session)

    assert republished is not None
    assert (republished.revision, republished.entry_count) == (revision.id, 19)
