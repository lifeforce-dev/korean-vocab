"""Real PostgreSQL backfill failures, retries, concurrency, and migration cutover."""

import asyncio
import os
import subprocess
from collections.abc import Generator
from contextlib import contextmanager

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, event, insert, make_url, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import k_recall.backfill as backfill_module
from alembic import command
from k_recall.backfill import BackfillError, RevisionBackfillResult, backfill_search
from k_recall.config import Settings, as_sync_url, validate_test_database_url
from k_recall.database import DatabaseResources
from k_recall.models import (
    Base,
    ContentRevision,
    PublishedState,
    RevisionEntry,
    RevisionGroup,
    RevisionMaterialization,
)
from k_recall.publishing import publish_corpus
from k_recall.repository import add_revision
from k_recall.schemas import MAX_REVISION, CorpusDocument, PublicationRequest
from k_recall.service import read_published_corpus
from tests.test_materialization import (
    assert_materialized_revision,
    read_materialized_rows,
)


def _command(settings: Settings, *arguments: str) -> subprocess.CompletedProcess[str]:
    assert settings.database_url is not None
    environment = os.environ.copy()
    environment["DATABASE_URL"] = settings.database_url
    return subprocess.run(
        ["k-recall", "backfill-search", *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


async def _history(
    resources: DatabaseResources, corpus: CorpusDocument, *, count: int = 1
) -> list[int]:
    revisions: list[int] = []
    async with resources.session() as session, session.begin():
        for index in range(count):
            revision = await add_revision(
                session,
                schema_version=1,
                corpus=corpus.model_dump(exclude_unset=True),
                message=f"Historical revision {index}",
                restored_from_id=revisions[0] if revisions else None,
            )
            revisions.append(revision.id)
        state = await session.get(PublishedState, 1)
        assert state is not None
        state.revision_id = revisions[-1]
    return revisions


async def _source_rows(resources: DatabaseResources) -> list[dict[str, object]]:
    async with resources.session() as session:
        result = await session.execute(
            select(ContentRevision.__table__).order_by(ContentRevision.id)
        )
        return [dict(row) for row in result.mappings()]


async def _assert_preserved(
    resources: DatabaseResources,
    source: list[dict[str, object]],
    derived: dict[str, list[dict[str, object]]],
    head: int,
) -> None:
    assert await _source_rows(resources) == source
    async with resources.session() as observer:
        assert await read_materialized_rows(observer) == derived
        assert await observer.scalar(select(PublishedState.revision_id)) == head


async def test_cli_rejects_noncolliding_partial_group_without_changing_any_rows(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    test_settings: Settings,
) -> None:
    [revision_id] = await _history(database_resources, seed_document)
    async with database_resources.session() as session, session.begin():
        session.add(
            RevisionGroup(
                revision_id=revision_id,
                id="extra-group",
                ordinal=len(seed_document.groups),
                name="Partial",
                description="Preserve this noncolliding row",
            )
        )
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)

    result = await asyncio.to_thread(_command, test_settings)

    assert result.returncode == 1
    assert f"revision {revision_id}" in result.stderr
    assert "partial derived rows" in result.stderr
    assert "explicit repair" in result.stderr
    assert result.stdout == ""
    await _assert_preserved(database_resources, source, derived, revision_id)


@pytest.mark.parametrize("corruption", ["metadata", "schema", "invalid_content"])
@pytest.mark.parametrize("verify_only", [False, True])
@pytest.mark.parametrize("is_complete", [False, True])
async def test_unsupported_history_fails_without_reinterpretation(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    test_settings: Settings,
    corruption: str,
    verify_only: bool,
    is_complete: bool,
) -> None:
    [revision_id] = await _history(database_resources, seed_document)
    if is_complete:
        await backfill_search(database_resources.session_factory)
    value = seed_document.model_dump(exclude_unset=True)
    async with database_resources.session() as session, session.begin():
        revision = await session.get(ContentRevision, revision_id)
        assert revision is not None
        if corruption == "metadata":
            revision.schema_version = 2
        else:
            if corruption == "schema":
                value["schema_version"] = 2
            else:
                value["entries"][0]["group"] = "missing-group"
            revision.corpus = value
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)

    arguments = ["--verify-only"] if verify_only else []
    result = await asyncio.to_thread(_command, test_settings, *arguments)

    assert result.returncode == 1
    assert f"revision {revision_id}" in result.stderr
    assert "conversion plan" in result.stderr
    assert "missing-group" not in result.stderr
    await _assert_preserved(database_resources, source, derived, revision_id)


@pytest.mark.parametrize("verify_only", [False, True])
async def test_wrong_format_is_preserved_and_rejected(
    database_resources: DatabaseResources,
    seeded_revision: int,
    verify_only: bool,
) -> None:
    async with database_resources.session() as session, session.begin():
        await session.execute(update(RevisionMaterialization).values(format_version=2))
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)
    with pytest.raises(BackfillError, match=f"revision {seeded_revision}.*format 2"):
        await backfill_search(
            database_resources.session_factory, verify_only=verify_only
        )
    await _assert_preserved(database_resources, source, derived, seeded_revision)


@pytest.mark.parametrize("kind", ["group", "entry", "alias", "usage", "reference"])
@pytest.mark.parametrize("corruption", ["recorded", "actual", "both"])
async def test_every_count_compares_source_marker_and_actual_rows(
    database_resources: DatabaseResources,
    seeded_revision: int,
    seed_document: CorpusDocument,
    kind: str,
    corruption: str,
) -> None:
    async with database_resources.session() as session, session.begin():
        if corruption in {"actual", "both"}:
            table = Base.metadata.tables[f"revision_{kind}"]
            row = (await session.execute(select(table))).mappings().first()
            assert row is not None
            extra = dict(row)
            extra["ordinal"] = 100
            if kind in {"group", "entry"}:
                extra["id"] = "extra-row"
            await session.execute(insert(table).values(extra))
        if corruption in {"recorded", "both"}:
            column = RevisionMaterialization.__table__.c[f"{kind}_count"]
            await session.execute(
                update(RevisionMaterialization).values({column: column + 1})
            )
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)

    with pytest.raises(
        BackfillError, match=f"revision {seeded_revision}.*{kind} count"
    ):
        await backfill_search(database_resources.session_factory)

    await _assert_preserved(database_resources, source, derived, seeded_revision)


@pytest.mark.parametrize("value", ["0", "-1", str(MAX_REVISION + 1), "9" * 5000, "1.5"])
def test_cli_rejects_invalid_bounds_before_loading_settings(
    test_settings: Settings, value: str
) -> None:
    result = _command(
        test_settings.model_copy(update={"database_url": "not-a-database-url"}),
        "--through-revision",
        value,
    )
    assert result.returncode == 2
    assert "revision must be" in result.stderr
    assert "Configuration error" not in result.stderr
    assert "Traceback" not in result.stderr


async def test_verify_only_rejects_incomplete_history_without_writes(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    test_settings: Settings,
) -> None:
    revisions = await _history(database_resources, seed_document, count=2)
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)
    result = await asyncio.to_thread(_command, test_settings, "--verify-only")
    assert result.returncode == 1
    assert f"revision {revisions[0]}" in result.stderr
    assert "completion is missing" in result.stderr
    await _assert_preserved(database_resources, source, derived, revisions[-1])


@pytest.mark.parametrize("head_state", ["missing", "wrong_format", "complete"])
async def test_verify_only_checks_current_head_above_the_boundary(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    seeded_revision: int,
    test_settings: Settings,
    head_state: str,
) -> None:
    [head] = await _history(database_resources, seed_document)
    if head_state != "missing":
        await backfill_search(database_resources.session_factory)
    if head_state == "wrong_format":
        async with database_resources.session() as session, session.begin():
            await session.execute(
                update(RevisionMaterialization)
                .where(RevisionMaterialization.revision_id == head)
                .values(format_version=2)
            )
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)

    result = await asyncio.to_thread(
        _command,
        test_settings,
        "--through-revision",
        str(seeded_revision),
        "--verify-only",
    )

    assert result.returncode == (0 if head_state == "complete" else 1)
    if head_state == "complete":
        assert f"Published head {head} verified" in result.stdout
    else:
        assert f"revision {head}" in result.stderr
    await _assert_preserved(database_resources, source, derived, head)


async def test_repeated_backfill_and_verification_do_not_rewrite_completed_values(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    revisions = await _history(database_resources, seed_document, count=2)
    first = await backfill_search(database_resources.session_factory)
    assert first.materialized == 2
    async with database_resources.session() as session, session.begin():
        await session.execute(
            update(RevisionEntry).values(normalized_roman="preserve-stored-value")
        )
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)

    def reject_write(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        assert statement.split()[0].upper() not in {"INSERT", "UPDATE", "DELETE"}

    engine = database_resources.engine.sync_engine
    event.listen(engine, "before_cursor_execute", reject_write)
    try:
        repeated = await backfill_search(database_resources.session_factory)
        verified = await backfill_search(
            database_resources.session_factory, verify_only=True
        )
    finally:
        event.remove(engine, "before_cursor_execute", reject_write)
    assert repeated.materialized == verified.materialized == 0
    assert repeated.verified == verified.verified == 2
    assert verified.head_revision == revisions[-1]
    await _assert_preserved(database_resources, source, derived, revisions[-1])


async def test_verification_detects_a_new_incomplete_head_during_the_pass(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    seeded_revision: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified_history = asyncio.Event()
    release = asyncio.Event()
    real_verify = backfill_module.verify_revision_materialization

    async def pause_history(
        session: AsyncSession, revision_id: int, corpus: CorpusDocument
    ) -> bool:
        result = await real_verify(session, revision_id, corpus)
        if revision_id == seeded_revision:
            verified_history.set()
            await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(backfill_module, "verify_revision_materialization", pause_history)
        task = asyncio.create_task(
            backfill_search(database_resources.session_factory, verify_only=True)
        )
        try:
            await asyncio.wait_for(verified_history.wait(), timeout=5)
            [head] = await _history(database_resources, seed_document)
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            release.set()
        with pytest.raises(
            BackfillError, match=f"revision {head}.*completion is missing"
        ):
            await asyncio.wait_for(task, timeout=5)
    async with database_resources.session() as observer:
        assert await observer.scalar(select(PublishedState.revision_id)) == head
        rows = await read_materialized_rows(observer)
        assert all(
            row["revision_id"] == seeded_revision
            for values in rows.values()
            for row in values
        )


@contextmanager
def _fail_second_materialization(
    resources: DatabaseResources, *, statement_prefix: str
) -> Generator[None]:
    matching_writes = 0

    def fail_after_write(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        nonlocal matching_writes
        if statement.startswith(statement_prefix):
            matching_writes += 1
            if matching_writes == 2:
                raise SQLAlchemyError("private-storage-detail")

    engine = resources.engine.sync_engine
    event.listen(engine, "after_cursor_execute", fail_after_write)
    try:
        yield
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_write)


@pytest.mark.parametrize("table", ["revision_alias", "revision_materialization"])
async def test_failed_revision_rolls_back_and_retry_keeps_earlier_commits(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    table: str,
) -> None:
    revisions = await _history(database_resources, seed_document, count=3)
    source = await _source_rows(database_resources)
    reports: list[RevisionBackfillResult] = []
    with (
        _fail_second_materialization(
            database_resources, statement_prefix=f"INSERT INTO {table}"
        ),
        pytest.raises(BackfillError, match=f"revision {revisions[1]}") as caught,
    ):
        await backfill_search(database_resources.session_factory, report=reports.append)
    assert "private-storage-detail" not in str(caught.value)
    assert [report.revision for report in reports] == [revisions[0]]
    async with database_resources.session() as observer:
        await assert_materialized_revision(observer, revisions[0], seed_document)
        assert all(
            row["revision_id"] == revisions[0]
            for rows in (await read_materialized_rows(observer)).values()
            for row in rows
        )
        assert (
            await observer.scalar(select(PublishedState.revision_id)) == revisions[-1]
        )
    retry = await backfill_search(database_resources.session_factory)
    assert retry.materialized == 2 and retry.verified == 1
    assert await _source_rows(database_resources) == source
    async with database_resources.session() as observer:
        for revision_id in revisions:
            await assert_materialized_revision(observer, revision_id, seed_document)


async def test_competing_backfills_serialize_while_new_publication_commits(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revisions = await _history(database_resources, seed_document, count=2)
    source = await _source_rows(database_resources)
    inserted = asyncio.Event()
    release = asyncio.Event()
    attempting_lock = asyncio.Event()
    real_materialize = backfill_module.materialize_revision
    real_lock = backfill_module.lock_revision
    waiting_pid: int | None = None

    async def pause_first(
        session: AsyncSession, revision_id: int, corpus: CorpusDocument
    ) -> None:
        await real_materialize(session, revision_id, corpus)
        if revision_id == revisions[0]:
            inserted.set()
            await release.wait()

    async def observe_lock(
        session: AsyncSession, revision_id: int
    ) -> ContentRevision | None:
        nonlocal waiting_pid
        if inserted.is_set() and revision_id == revisions[0]:
            waiting_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            attempting_lock.set()
        return await real_lock(session, revision_id)

    with monkeypatch.context() as patch:
        patch.setattr(backfill_module, "materialize_revision", pause_first)
        patch.setattr(backfill_module, "lock_revision", observe_lock)
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(
                backfill_search(database_resources.session_factory)
            )
            try:
                await asyncio.wait_for(inserted.wait(), timeout=5)
                second = tasks.create_task(
                    backfill_search(database_resources.session_factory)
                )
                await asyncio.wait_for(attempting_lock.wait(), timeout=5)
                assert waiting_pid is not None
                async with (
                    asyncio.timeout(5),
                    database_resources.session() as observer,
                ):
                    while not await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                        {"pid": waiting_pid},
                    ):
                        pass
                    assert all(
                        not rows
                        for rows in (await read_materialized_rows(observer)).values()
                    )
                changed = seed_document.model_copy(deep=True)
                changed.entries[0].gloss = "Publication during backfill"
                async with database_resources.session() as writer:
                    published = await asyncio.wait_for(
                        publish_corpus(
                            writer,
                            PublicationRequest(
                                expected_revision=revisions[-1],
                                corpus=changed,
                                message="Concurrent writer",
                            ),
                        ),
                        timeout=5,
                    )
                assert not first.done() and not second.done()
            finally:
                release.set()
    results = [first.result(), second.result()]
    assert all(result.through_revision == revisions[-1] for result in results)
    assert sum(result.materialized for result in results) == 2
    assert sum(result.verified for result in results) == 2
    assert (await _source_rows(database_resources))[:2] == source
    async with database_resources.session() as observer:
        for revision_id in revisions:
            await assert_materialized_revision(observer, revision_id, seed_document)
        await assert_materialized_revision(observer, published.revision, changed)
        assert (
            await observer.scalar(select(PublishedState.revision_id))
            == published.revision
        )


async def test_cancellation_rolls_back_and_releases_revision_for_retry(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [revision_id] = await _history(database_resources, seed_document)
    source = await _source_rows(database_resources)
    async with database_resources.session() as observer:
        derived = await read_materialized_rows(observer)
    inserted = asyncio.Event()
    blocked = asyncio.Event()
    real_materialize = backfill_module.materialize_revision

    async def pause_after_insert(
        session: AsyncSession, revision_id: int, corpus: CorpusDocument
    ) -> None:
        await real_materialize(session, revision_id, corpus)
        inserted.set()
        await blocked.wait()

    with monkeypatch.context() as patch:
        patch.setattr(backfill_module, "materialize_revision", pause_after_insert)
        task = asyncio.create_task(backfill_search(database_resources.session_factory))
        try:
            await asyncio.wait_for(inserted.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    await _assert_preserved(database_resources, source, derived, revision_id)
    result = await asyncio.wait_for(
        backfill_search(database_resources.session_factory), timeout=5
    )
    assert result.materialized == 1
    async with database_resources.session() as observer:
        await assert_materialized_revision(observer, revision_id, seed_document)


async def test_ascending_gaps_explicit_bounds_and_maximum_revision(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    test_settings: Settings,
) -> None:
    async with database_resources.session() as session, session.begin():
        session.add_all(
            ContentRevision(
                id=revision_id,
                schema_version=1,
                corpus=seed_document.model_dump(exclude_unset=True),
                message="Out of insertion order",
            )
            for revision_id in (7, MAX_REVISION, 1)
        )
        await session.flush()
        await session.execute(update(PublishedState).values(revision_id=7))
    source = await _source_rows(database_resources)
    bounded = await asyncio.to_thread(
        _command, test_settings, "--through-revision", "7"
    )
    assert bounded.returncode == 0
    assert bounded.stdout.splitlines()[:2] == [
        "Revision 1 materialized.",
        "Revision 7 materialized.",
    ]
    async with database_resources.session() as observer:
        assert await observer.get(RevisionMaterialization, MAX_REVISION) is None
    remaining = await asyncio.to_thread(_command, test_settings)
    assert remaining.returncode == 0
    assert remaining.stdout.splitlines()[:3] == [
        "Revision 1 verified.",
        "Revision 7 verified.",
        f"Revision {MAX_REVISION} materialized.",
    ]
    assert f"Through revision {MAX_REVISION}" in remaining.stdout
    verified = await asyncio.to_thread(
        _command,
        test_settings,
        "--through-revision",
        str(MAX_REVISION),
        "--verify-only",
    )
    assert verified.returncode == 0
    assert "Published head 7 verified" in verified.stdout
    assert await _source_rows(database_resources) == source
    async with database_resources.session() as observer:
        assert await observer.scalar(select(PublishedState.revision_id)) == 7


async def test_empty_database_has_no_cutover_ready_head(
    database_resources: DatabaseResources, test_settings: Settings
) -> None:
    empty = await asyncio.to_thread(_command, test_settings)
    assert empty.returncode == 0
    assert "Through revision 0: 0 materialized, 0 verified" in empty.stdout
    verification = await asyncio.to_thread(_command, test_settings, "--verify-only")
    assert verification.returncode == 1
    assert "published head is empty" in verification.stderr
    assert await _source_rows(database_resources) == []


def test_cli_sanitizes_storage_failure(test_settings: Settings) -> None:
    assert test_settings.database_url is not None
    unavailable = make_url(test_settings.database_url).set(
        password="private-test-password"
    )
    settings = test_settings.model_copy(
        update={"database_url": unavailable.render_as_string(hide_password=False)}
    )
    result = _command(settings)
    assert result.returncode == 1
    assert "storage is unavailable" in result.stderr
    assert "private-test-password" not in result.stderr
    assert "Traceback" not in result.stderr


async def _assert_order_and_optional_values(
    resources: DatabaseResources, revision_id: int, corpus: CorpusDocument
) -> None:
    async with resources.session() as observer:
        await assert_materialized_revision(observer, revision_id, corpus)
        groups = await observer.scalars(
            select(RevisionGroup.id)
            .where(RevisionGroup.revision_id == revision_id)
            .order_by(RevisionGroup.ordinal)
        )
        entries = await observer.scalars(
            select(RevisionEntry.id)
            .where(RevisionEntry.revision_id == revision_id)
            .order_by(RevisionEntry.ordinal)
        )
        assert list(groups) == [group.id for group in corpus.groups]
        assert list(entries) == [entry.id for entry in corpus.entries]
        stored = await read_materialized_rows(observer)
        for entry in corpus.entries:
            row = await observer.get(RevisionEntry, (revision_id, entry.id))
            assert row is not None
            assert row.unconfirmed == entry.unconfirmed
            assert row.notes_tone == entry.notes.tone
            assert row.related_present == (entry.notes.related is not None)
            assert row.confusable_present == (entry.notes.confusable is not None)
            for kind, targets in (
                ("related", entry.notes.related),
                ("confusable", entry.notes.confusable),
            ):
                references = [
                    reference["target_entry_id"]
                    for reference in stored["revision_reference"]
                    if reference["revision_id"] == revision_id
                    and reference["entry_id"] == entry.id
                    and reference["kind"] == kind
                ]
                assert references == (targets or [])


async def test_populated_0001_migration_backfill_and_json_compatibility(
    database_resources: DatabaseResources,
    test_settings: Settings,
    database_urls: tuple[str, str],
    migration_config: Config,
    seed_document: CorpusDocument,
) -> None:
    validate_test_database_url(*database_urls)
    await database_resources.dispose()
    command.downgrade(migration_config, "0001")
    try:
        original = seed_document.model_copy(deep=True)
        original.entries[0].notes.related = [original.entries[1].id] * 2
        original.entries[0].notes.confusable = []
        original.entries[0].notes.tone = ""
        original.entries[0].unconfirmed = False
        original.entries[0].usages[0].aside = ""
        reordered = original.model_copy(deep=True)
        reordered.groups.reverse()
        reordered.entries.reverse()
        changed = reordered.model_copy(deep=True)
        changed.entries[0].gloss = "Historical owner wording"
        documents = [original, reordered, changed]
        revisions: list[int] = []
        async with database_resources.session() as session, session.begin():
            for corpus in documents:
                revision = await add_revision(
                    session,
                    schema_version=1,
                    corpus=corpus.model_dump(exclude_unset=True),
                    message="Old writer history",
                    restored_from_id=revisions[0] if revisions else None,
                )
                revisions.append(revision.id)
            await session.execute(
                update(PublishedState).values(revision_id=revisions[-1])
            )
        source = await _source_rows(database_resources)
        before_expansion = await asyncio.to_thread(_command, test_settings)
        assert before_expansion.returncode == 1
        assert "apply all schema migrations" in before_expansion.stderr
        await database_resources.dispose()
        command.upgrade(migration_config, "0002")
        command.upgrade(migration_config, "head")
        async with database_resources.session() as observer:
            assert all(
                not rows for rows in (await read_materialized_rows(observer)).values()
            )
            assert (
                await observer.scalar(select(PublishedState.revision_id))
                == revisions[-1]
            )
        assert await _source_rows(database_resources) == source
        result = await asyncio.to_thread(_command, test_settings)
        assert result.returncode == 0
        assert "3 materialized, 0 verified" in result.stdout
        for revision_id, corpus in zip(revisions, documents, strict=True):
            await _assert_order_and_optional_values(
                database_resources, revision_id, corpus
            )
        assert await _source_rows(database_resources) == source

        # Public JSON reads remain compatible while the writer materializes revisions.
        async with database_resources.session() as reader:
            published = await read_published_corpus(reader)
        assert published.revision == revisions[-1] and published.corpus == changed
        after_rollback = changed.model_copy(deep=True)
        after_rollback.entries[0].gloss = "Compatible writer after reader rollback"
        async with database_resources.session() as writer:
            publication = await publish_corpus(
                writer,
                PublicationRequest(
                    expected_revision=published.revision,
                    corpus=after_rollback,
                    message="Compatible expansion writer",
                ),
            )
        async with database_resources.session() as observer:
            await assert_materialized_revision(
                observer, publication.revision, after_rollback
            )
            assert (
                await observer.scalar(text("SELECT version_num FROM alembic_version"))
                == "0003"
            )
        verification = await asyncio.to_thread(_command, test_settings, "--verify-only")
        assert verification.returncode == 0
        assert f"Published head {publication.revision} verified" in verification.stdout
        assert (await _source_rows(database_resources))[:3] == source
    finally:
        await database_resources.dispose()
        command.upgrade(migration_config, "head")


async def test_failed_0002_migration_preserves_0001_history_and_retries(
    database_resources: DatabaseResources,
    test_settings: Settings,
    database_urls: tuple[str, str],
    migration_config: Config,
    seed_document: CorpusDocument,
) -> None:
    validate_test_database_url(*database_urls)
    await database_resources.dispose()
    engine = create_engine(as_sync_url(database_urls[1]))
    command.downgrade(migration_config, "0001")
    try:
        [revision_id] = await _history(database_resources, seed_document)
        source = await _source_rows(database_resources)
        await database_resources.dispose()
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE revision_entry (preserved integer)"))
            connection.execute(text("INSERT INTO revision_entry VALUES (7)"))
        with pytest.raises(SQLAlchemyError):
            command.upgrade(migration_config, "0002")
        with engine.connect() as observer:
            assert (
                observer.scalar(text("SELECT version_num FROM alembic_version"))
                == "0001"
            )
            assert (
                observer.scalar(text("SELECT to_regclass('revision_materialization')"))
                is None
            )
            assert observer.scalar(text("SELECT to_regclass('revision_group')")) is None
            assert observer.scalar(text("SELECT preserved FROM revision_entry")) == 7
            assert observer.scalar(select(PublishedState.revision_id)) == revision_id
        assert await _source_rows(database_resources) == source
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE revision_entry"))
        await database_resources.dispose()
        command.upgrade(migration_config, "0002")
        command.upgrade(migration_config, "head")
        result = await asyncio.to_thread(_command, test_settings)
        assert result.returncode == 0
        assert await _source_rows(database_resources) == source
        async with database_resources.session() as observer:
            await assert_materialized_revision(observer, revision_id, seed_document)
    finally:
        await database_resources.dispose()
        with engine.begin() as connection:
            if (
                connection.scalar(text("SELECT version_num FROM alembic_version"))
                == "0001"
            ):
                connection.execute(text("DROP TABLE IF EXISTS revision_entry"))
        engine.dispose()
        command.upgrade(migration_config, "head")
