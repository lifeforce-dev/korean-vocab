"""Reader validation, readiness, revision coherence and exact fuzzy decisions."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncResult, AsyncSession
from sqlalchemy.sql import Executable

import k_recall.search_service as search_service
from k_recall.database import DatabaseResources
from k_recall.models import ContentRevision, PublishedState, RevisionMaterialization
from k_recall.publishing import RevisionConflictError, publish_corpus
from k_recall.schemas import (
    MAX_REVISION,
    MAX_TEXT_LENGTH,
    CorpusDocument,
    PublicationRequest,
)
from k_recall.search import normalize, osa_distance
from k_recall.search_repository import (
    FuzzyCandidate,
    SearchHead,
    get_search_head,
    stream_fuzzy_candidates,
)
from k_recall.search_service import (
    EntryNotFoundError,
    SearchRequest,
    TargetRequest,
    read_search_page,
    read_search_target,
)
from k_recall.service import (
    StorageUnavailableError,
    UnseededCorpusError,
    seed_initial_corpus,
)
from tests.search_support import fixture_corpus
from tests.test_search_repository import capture_reads


@pytest.mark.parametrize("clear_missing_group", [False, True])
async def test_only_explicit_refresh_clears_a_missing_group_before_selection(
    database_resources: DatabaseResources,
    seeded_revision: int,
    clear_missing_group: bool,
) -> None:
    async with database_resources.session() as session:
        page = await read_search_page(
            session,
            SearchRequest(q="exactly", group="removed-group"),
            clear_missing_group=clear_missing_group,
        )
        retained = await read_search_page(
            session,
            SearchRequest(q="exactly", group="reactions"),
            clear_missing_group=True,
        )

    assert page.revision == seeded_revision
    assert page.group == (None if clear_missing_group else "removed-group")
    assert [match.entry.id for match in page.matches] == (
        ["maja", "geureonikka"] if clear_missing_group else []
    )
    assert retained.group == "reactions"
    assert [match.entry.id for match in retained.matches] == ["maja"]


@pytest.mark.parametrize("field", ["page", "limit", "revision"])
@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, "1", MAX_REVISION + 1])
async def test_invalid_numbers_fail_before_sql(
    database_resources: DatabaseResources, field: str, value: object
) -> None:
    def reject_sql(*args: object) -> None:
        pytest.fail("invalid request reached SQL")

    event.listen(
        database_resources.engine.sync_engine, "before_cursor_execute", reject_sql
    )
    try:
        async with database_resources.session() as session:
            with pytest.raises(ValidationError):
                await read_search_page(
                    session, SearchRequest.model_validate({field: value})
                )
            if field == "revision":
                with pytest.raises(ValidationError):
                    await read_search_target(
                        session,
                        TargetRequest.model_validate(
                            {"entry_id": "missing", field: value}
                        ),
                    )
    finally:
        event.remove(
            database_resources.engine.sync_engine, "before_cursor_execute", reject_sql
        )


@pytest.mark.parametrize("field", ["q", "group"])
@pytest.mark.parametrize(
    "value", ["x" * (MAX_TEXT_LENGTH + 1), "a\x00b", "\ud800", 123]
)
def test_invalid_text_is_rejected(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        SearchRequest.model_validate({field: value})


@pytest.mark.parametrize("entry_id", ["", "Bad", "a/b", "a" * 65, "\ud800", "a\x00"])
def test_invalid_target_identifier_is_rejected(entry_id: str) -> None:
    with pytest.raises(ValidationError):
        TargetRequest(entry_id=entry_id)


@pytest.mark.parametrize("missing_singleton", [False, True])
async def test_unseeded_head_is_not_an_empty_page(
    database_resources: DatabaseResources, missing_singleton: bool
) -> None:
    async with database_resources.session() as session:
        if missing_singleton:
            await session.execute(delete(PublishedState))
        for request in (SearchRequest(), TargetRequest(entry_id="missing")):
            with pytest.raises(UnseededCorpusError):
                if isinstance(request, SearchRequest):
                    await read_search_page(session, request)
                else:
                    await read_search_target(session, request)


@pytest.mark.parametrize("broken", ["missing", "format", "schema"])
async def test_unready_head_fails_without_corpus_or_repair(
    database_resources: DatabaseResources, seeded_revision: int, broken: str
) -> None:
    async with database_resources.session() as session:
        if broken == "missing":
            await session.execute(delete(RevisionMaterialization))
        elif broken == "format":
            await session.execute(
                update(RevisionMaterialization).values(format_version=2)
            )
        else:
            await session.execute(update(ContentRevision).values(schema_version=2))
        for request in (SearchRequest(), TargetRequest(entry_id="missing")):
            with pytest.raises(StorageUnavailableError, match="search is unavailable"):
                if isinstance(request, SearchRequest):
                    await read_search_page(session, request)
                else:
                    await read_search_target(session, request)


async def test_missing_target_raises_a_typed_error(
    database_resources: DatabaseResources, seeded_revision: int
) -> None:
    async with database_resources.session() as session:
        with pytest.raises(EntryNotFoundError):
            await read_search_target(session, TargetRequest(entry_id="missing"))


@pytest.mark.parametrize("limit", [101, 10**100])
def test_limit_above_cap_is_rejected(limit: int) -> None:
    with pytest.raises(ValidationError):
        SearchRequest(limit=limit)


@pytest.mark.parametrize("operation", ["page", "target"])
@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("error_type", [OSError, SQLAlchemyError])
async def test_storage_failures_are_sanitized_at_every_read_stage(
    database_resources: DatabaseResources,
    seeded_revision: int,
    seed_document: CorpusDocument,
    operation: str,
    fail_at: int,
    error_type: type[Exception],
) -> None:
    selects = 0
    error = error_type("private connection failure detail")

    def fail_read(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        nonlocal selects
        if statement.startswith("SELECT"):
            selects += 1
            if selects == fail_at:
                raise error

    engine = database_resources.engine.sync_engine
    event.listen(engine, "before_cursor_execute", fail_read)
    try:
        with pytest.raises(StorageUnavailableError) as caught:
            async with database_resources.session() as session:
                if operation == "page":
                    await read_search_page(session, SearchRequest())
                else:
                    await read_search_target(
                        session, TargetRequest(entry_id=seed_document.entries[0].id)
                    )
        assert str(caught.value) == "published search is unavailable"
        assert caught.value.__cause__ is error
    finally:
        event.remove(engine, "before_cursor_execute", fail_read)


@pytest.mark.parametrize("operation", ["page", "target", "fuzzy"])
async def test_publication_between_reads_keeps_one_revision_and_rejects_old_tokens(
    database_resources: DatabaseResources,
    seeded_revision: int,
    seed_document: CorpusDocument,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    changed = seed_document.model_copy(deep=True)
    for group in changed.groups:
        group.name = f"Changed {group.name}"
    for entry in changed.entries:
        entry.hangul = f"Changed {entry.hangul}"
        entry.roman = f"Changed {entry.roman}"
        entry.heardAs = ["Changed alias"]
        entry.gloss = "Changed gloss"
        entry.usages[0].example = "Changed example"
    published_revision: int | None = None

    async def publish_after_head(session: AsyncSession) -> SearchHead | None:
        nonlocal published_revision
        head = await get_search_head(session)
        async with database_resources.session() as writer:
            published = await publish_corpus(
                writer,
                PublicationRequest(
                    expected_revision=seeded_revision,
                    corpus=changed,
                    message="Concurrent publication",
                ),
            )
        published_revision = published.revision
        return head

    with monkeypatch.context() as patch:
        patch.setattr(search_service, "get_search_head", publish_after_head)
        async with database_resources.session() as session:
            if operation == "target":
                target = await read_search_target(
                    session,
                    TargetRequest(
                        entry_id=seed_document.entries[0].id, revision=seeded_revision
                    ),
                )
                assert target.revision == seeded_revision
                entries = [target.detail.entry]
                labels = (*target.detail.related, *target.detail.confusable)
                groups = (target.detail.group,)
            else:
                query = (
                    normalize(seed_document.entries[0].roman) + "z"
                    if operation == "fuzzy"
                    else ""
                )
                page = await read_search_page(
                    session, SearchRequest(q=query, revision=seeded_revision)
                )
                assert page.revision == seeded_revision
                if operation == "fuzzy":
                    assert page.matches and all(
                        match.rank == 4 for match in page.matches
                    )
                entries = [match.entry for match in page.matches]
                labels = tuple(
                    label
                    for match in page.matches
                    for label in (*match.related, *match.confusable)
                )
                groups = page.groups
    original_entries = {entry.id: entry for entry in seed_document.entries}
    original_groups = {group.id: group for group in seed_document.groups}
    for entry in entries:
        assert entry.model_dump(exclude_unset=True) == original_entries[
            entry.id
        ].model_dump(exclude_unset=True)
    for label in labels:
        assert (label.hangul, label.roman) == (
            original_entries[label.id].hangul,
            original_entries[label.id].roman,
        )
    for group in groups:
        assert group.name == original_groups[group.id].name
    assert published_revision is not None
    for request in (
        SearchRequest(revision=seeded_revision),
        TargetRequest(entry_id=seed_document.entries[0].id, revision=seeded_revision),
    ):
        async with (
            database_resources.session() as session,
            capture_reads(database_resources) as reads,
        ):
            with pytest.raises(RevisionConflictError) as caught:
                if isinstance(request, SearchRequest):
                    await read_search_page(session, request)
                else:
                    await read_search_target(session, request)
        assert caught.value.current_revision == published_revision
        assert len(reads) == 1
    async with database_resources.session() as session:
        fresh = await read_search_target(
            session, TargetRequest(entry_id=seed_document.entries[0].id)
        )
    assert fresh.revision == published_revision
    assert fresh.detail.entry.model_dump(exclude_unset=True) == changed.entries[
        0
    ].model_dump(exclude_unset=True)


def fuzzy_corpus(size: int, *, direct: bool = False) -> CorpusDocument:
    """Place the closest spelling last, after many worse but eligible candidates."""
    value = fixture_corpus("seed").model_dump(exclude_unset=True)
    entry = value["entries"][0]
    value["entries"] = [
        {
            **entry,
            "id": f"word-{index}",
            "roman": "abxy",
            "heardAs": ["abxy", "axyd", "z" * MAX_TEXT_LENGTH],
            "notes": {},
        }
        for index in range(size)
    ]
    value["entries"][-1]["roman"] = "abcd" if direct else "abdc"
    value["entries"][-1]["heardAs"] = ["abce", "abce"]
    return CorpusDocument.model_validate(value)


async def test_later_empty_direct_page_does_not_enable_fuzzy_results(
    database_resources: DatabaseResources,
) -> None:
    await seed_initial_corpus(
        database_resources.session_factory, fuzzy_corpus(40, direct=True)
    )
    async with database_resources.session() as session:
        first = await read_search_page(session, SearchRequest(q="abcd", limit=1))
        later = await read_search_page(
            session, SearchRequest(q="abcd", page=2, limit=1)
        )
    assert [match.entry.id for match in first.matches] == ["word-39"]
    assert first.has_more is False
    assert later.matches == ()
    assert later.has_more is False


async def test_fuzzy_stream_has_no_candidate_cap_and_uses_minimum_per_entry(
    database_resources: DatabaseResources,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = fuzzy_corpus(600)
    await seed_initial_corpus(database_resources.session_factory, corpus)
    normalized_queries: list[str] = []
    compared_lengths: list[tuple[int, int]] = []

    def track_normalization(value: str) -> str:
        normalized_queries.append(value)
        return normalize(value)

    def compare(source: str, target: str, *, max_distance: int | None = None) -> int:
        assert abs(len(source) - len(target)) <= 2
        compared_lengths.append((len(source), len(target)))
        return osa_distance(source, target, max_distance=max_distance)

    monkeypatch.setattr(search_service, "normalize", track_normalization)
    monkeypatch.setattr(search_service, "osa_distance", compare)
    for number in (1, 2, 20, 21):
        async with database_resources.session() as session:
            page = await read_search_page(
                session, SearchRequest(q=" A-BCD ", page=number)
            )
        expected_ids = ["word-599", *(f"word-{index}" for index in range(599))]
        assert [match.entry.id for match in page.matches] == expected_ids[
            (number - 1) * 30 : number * 30
        ]
        assert page.has_more is (number < 20)
        assert all(match.rank == 4 and not match.exact for match in page.matches)
        if number == 1:
            assert [match.distance for match in page.matches] == [1, *([2] * 29)]
    assert normalized_queries == [" A-BCD "] * 4
    assert compared_lengths
    assert all(abs(source - target) <= 2 for source, target in compared_lengths)


@pytest.mark.parametrize("outcome", ["complete", "error", "cancel"])
async def test_fuzzy_stream_closes_on_completion_error_and_task_cancellation(
    database_resources: DatabaseResources,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    corpus = fuzzy_corpus(2)
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    streams: list[AsyncResult[tuple[object, ...]]] = []
    real_stream = AsyncSession.stream

    async def record_stream(
        session: AsyncSession,
        statement: Executable,
        *,
        execution_options: dict[str, int],
    ) -> AsyncResult[tuple[object, ...]]:
        result = await real_stream(
            session, statement, execution_options=execution_options
        )
        streams.append(result)
        return result

    monkeypatch.setattr(AsyncSession, "stream", record_stream)

    async def controlled_candidates(
        session: AsyncSession,
        *,
        revision: int,
        query_length: int,
        group: str | None,
    ) -> AsyncGenerator[FuzzyCandidate]:
        async with aclosing(
            stream_fuzzy_candidates(
                session, revision=revision, query_length=query_length, group=group
            )
        ) as candidates:
            try:
                async for candidate in candidates:
                    entered.set()
                    if outcome == "cancel":
                        await release.wait()
                    if outcome == "error":
                        raise OSError("private cursor detail")
                    yield candidate
            finally:
                closed.set()

    monkeypatch.setattr(
        search_service, "stream_fuzzy_candidates", controlled_candidates
    )

    async def read_page() -> None:
        async with database_resources.session() as session:
            await read_search_page(
                session, SearchRequest(q="abcd", revision=seeded.revision)
            )

    task = asyncio.create_task(read_page())
    await asyncio.wait_for(entered.wait(), timeout=5)
    if outcome == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == "error":
        with pytest.raises(
            StorageUnavailableError, match="published search is unavailable"
        ):
            await task
    else:
        await task
    assert closed.is_set()
    assert len(streams) == 1 and streams[0].closed
    async with database_resources.session() as session:
        target = await read_search_target(session, TargetRequest(entry_id="word-0"))
    assert target.revision == seeded.revision


@pytest.mark.parametrize(
    ("roman", "query"),
    [
        ("a" * 9998 + "bc", "a" * 9998 + "cb"),
        ("\ud7a3" * 9999 + "\uac00", "\ud7a3" * 9999 + "\uac01"),
        ("\U0001f600" * 9999 + "a", "\U0001f600" * 9999 + "b"),
    ],
)
async def test_maximum_accepted_query_and_fields_keep_exact_fuzzy_semantics(
    database_resources: DatabaseResources,
    roman: str,
    query: str,
) -> None:
    corpus = fixture_corpus("seed").model_copy(deep=True)
    corpus.entries[0].roman = roman
    corpus.entries[0].heardAs = ["zzzz"]
    await seed_initial_corpus(database_resources.session_factory, corpus)
    async with database_resources.session() as session:
        page = await read_search_page(session, SearchRequest(q=query))
    assert len(page.matches) == 1
    match = page.matches[0]
    assert (match.entry.id, match.rank, match.exact, match.distance) == (
        corpus.entries[0].id,
        4,
        False,
        1,
    )
    assert page.q == query
    assert match.entry.roman == roman
