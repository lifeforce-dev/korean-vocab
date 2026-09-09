"""Real transaction failures, cancellation cleanup, and competing publications."""

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import event, func, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import k_recall.publishing as publishing_module
from k_recall.database import DatabaseResources
from k_recall.models import ContentRevision, PublishedState
from k_recall.schemas import CorpusDocument, PublicationRequest


async def test_competing_expected_heads_commit_once(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    database_resources: DatabaseResources,
) -> None:
    ready = asyncio.Barrier(2)

    async def publish(gloss: str) -> tuple[int, dict[str, object]]:
        corpus = seed_document.model_dump(exclude_unset=True)
        corpus["entries"][0]["gloss"] = gloss
        await ready.wait()
        response = await api_client.post(
            "/api/publishing/publish",
            headers=owner_headers,
            json={
                "expected_revision": seeded_revision,
                "corpus": corpus,
                "message": gloss,
            },
        )
        return response.status_code, response.json()

    results = await asyncio.wait_for(
        asyncio.gather(publish("writer one"), publish("writer two")), timeout=10
    )
    assert sorted(code for code, _ in results) == [201, 409]
    winner = next(body for code, body in results if code == 201)
    loser = next(body for code, body in results if code == 409)
    assert loser["current_revision"] == winner["revision"]
    async with database_resources.session() as session:
        assert await session.scalar(select(func.count(ContentRevision.id))) == 2
        state = await session.get(PublishedState, 1)
        assert state is not None
        assert state.revision_id == winner["revision"]
    assert (await api_client.get("/api/corpus")).json()["revision"] == winner[
        "revision"
    ]


@pytest.mark.parametrize("failure_stage", ["after_insert", "head_update"])
async def test_database_failure_rolls_back_insert_and_head(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    database_resources: DatabaseResources,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    real_add = publishing_module.add_revision
    corpus = seed_document.model_dump(exclude_unset=True)
    corpus["entries"][0]["gloss"] = "rejected write"
    secret = "private-storage-error-detail"

    async def fail_after_insert(
        session: AsyncSession,
        *,
        schema_version: int,
        corpus: dict[str, object],
        message: str,
        restored_from_id: int | None = None,
    ) -> ContentRevision:
        await real_add(
            session,
            schema_version=schema_version,
            corpus=corpus,
            message=message,
            restored_from_id=restored_from_id,
        )
        raise SQLAlchemyError(secret)

    def fail_head_update(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.startswith("UPDATE published_state"):
            raise SQLAlchemyError(secret)

    if failure_stage == "after_insert":
        monkeypatch.setattr(publishing_module, "add_revision", fail_after_insert)
    else:
        event.listen(Engine, "before_cursor_execute", fail_head_update)
    try:
        response = await api_client.post(
            "/api/publishing/publish",
            headers=owner_headers,
            json={
                "expected_revision": seeded_revision,
                "corpus": corpus,
                "message": "failure",
            },
        )
    finally:
        if failure_stage == "head_update":
            event.remove(Engine, "before_cursor_execute", fail_head_update)
    assert response.status_code == 503
    assert secret not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    async with database_resources.session() as session:
        assert await session.scalar(select(func.count(ContentRevision.id))) == 1
        state = await session.get(PublishedState, 1)
        assert state is not None
        assert state.revision_id == seeded_revision
    assert (await api_client.get("/api/corpus")).json()[
        "corpus"
    ] == seed_document.model_dump(exclude_unset=True)


async def test_cancellation_releases_transaction_and_allows_next_writer(
    database_resources: DatabaseResources,
    seeded_revision: int,
    seed_document: CorpusDocument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted = asyncio.Event()
    blocked = asyncio.Event()
    real_add = publishing_module.add_revision
    corpus = seed_document.model_dump(exclude_unset=True)
    corpus["entries"][0]["gloss"] = "cancelled write"
    request = PublicationRequest(
        expected_revision=seeded_revision,
        corpus=CorpusDocument.model_validate(corpus),
        message="cancelled",
    )

    async def block_after_insert(
        session: AsyncSession,
        *,
        schema_version: int,
        corpus: dict[str, object],
        message: str,
        restored_from_id: int | None = None,
    ) -> ContentRevision:
        revision = await real_add(
            session,
            schema_version=schema_version,
            corpus=corpus,
            message=message,
            restored_from_id=restored_from_id,
        )
        inserted.set()
        await blocked.wait()
        return revision

    async with database_resources.session() as session:
        with monkeypatch.context() as patch:
            patch.setattr(publishing_module, "add_revision", block_after_insert)
            task = asyncio.create_task(
                publishing_module.publish_corpus(session, request)
            )
            await asyncio.wait_for(inserted.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not session.in_transaction()
        async with database_resources.session() as observer:
            assert await observer.scalar(select(func.count(ContentRevision.id))) == 1
            state = await observer.get(PublishedState, 1)
            assert state is not None
            assert state.revision_id == seeded_revision
        result = await asyncio.wait_for(
            publishing_module.publish_corpus(session, request), timeout=5
        )
        assert result.unchanged is False
        assert not session.in_transaction()
