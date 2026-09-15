"""Real database tests for health and public corpus HTTP behavior."""

import socket
from copy import deepcopy
from unittest.mock import Mock

import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, make_url, select, text

from alembic import command
from k_recall.config import Settings
from k_recall.database import DatabaseResources, create_database_resources
from k_recall.main import create_app
from k_recall.models import ContentRevision, PublishedState
from k_recall.schemas import CorpusDocument
from k_recall.service import StorageUnavailableError, check_health, seed_initial_corpus


async def test_health_succeeds_before_seed_and_corpus_is_unavailable(
    api_client: AsyncClient,
) -> None:
    health = await api_client.get("/healthz")
    corpus = await api_client.get("/api/corpus")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert corpus.status_code == 503
    assert corpus.headers["cache-control"] == "no-store"
    assert corpus.json() == {"detail": "published corpus is not initialized"}


@pytest.mark.parametrize(
    "rename_statement",
    [
        "ALTER TABLE content_revision RENAME TO missing_content_revision",
        "ALTER TABLE published_state RENAME TO missing_published_state",
        "ALTER TABLE alembic_version RENAME TO missing_alembic_version",
        "ALTER TABLE revision_materialization RENAME TO missing_materialization",
        "ALTER TABLE revision_group RENAME TO missing_revision_group",
        "ALTER TABLE revision_entry RENAME TO missing_revision_entry",
        "ALTER TABLE revision_alias RENAME TO missing_revision_alias",
        "ALTER TABLE revision_usage RENAME TO missing_revision_usage",
        "ALTER TABLE revision_reference RENAME TO missing_revision_reference",
        "UPDATE alembic_version SET version_num = '0001'",
        "UPDATE alembic_version SET version_num = '0003'",
    ],
)
async def test_health_requires_every_table_at_current_migration(
    database_resources: DatabaseResources,
    api_client: AsyncClient,
    rename_statement: str,
) -> None:
    async with database_resources.session() as session:
        try:
            await session.execute(text(rename_statement))
            with pytest.raises(
                StorageUnavailableError, match="database schema is unavailable"
            ):
                await check_health(session)
        finally:
            await session.rollback()
    assert (await api_client.get("/healthz")).status_code == 200


async def test_health_requires_migration_0002(
    test_settings: Settings, migration_config: Config
) -> None:
    command.downgrade(migration_config, "0001")
    application = create_app(test_settings)
    try:
        async with (
            application.router.lifespan_context(application),
            AsyncClient(
                transport=ASGITransport(app=application), base_url="http://test"
            ) as client,
        ):
            health = await client.get("/healthz")
    finally:
        command.upgrade(migration_config, "head")
    assert health.status_code == 503
    assert health.json() == {"detail": "database schema is unavailable"}


async def test_corpus_returns_exact_seed_without_optional_nulls(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    seed_value: dict[str, object],
) -> None:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )

    response = await api_client.get("/api/corpus")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"revision": seeded.revision, "corpus": seed_value}


async def test_unsupported_stored_schema_returns_conflict(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_value: dict[str, object],
) -> None:
    unsupported = deepcopy(seed_value)
    unsupported["schema_version"] = 2
    async with database_resources.session_factory() as session, session.begin():
        revision = ContentRevision(
            schema_version=2,
            corpus=unsupported,
            message="Unsupported schema",
            restored_from_id=None,
        )
        session.add(revision)
        await session.flush()
        state = await session.get(PublishedState, 1, with_for_update=True)
        assert state is not None
        state.revision_id = revision.id

    response = await api_client.get("/api/corpus")

    assert response.status_code == 409
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": "published corpus uses an unsupported schema"}


async def test_missing_schema_returns_sanitized_unavailable(
    test_settings: Settings, migration_config: Config
) -> None:
    command.downgrade(migration_config, "base")
    application = create_app(test_settings)
    try:
        async with (
            application.router.lifespan_context(application),
            AsyncClient(
                transport=ASGITransport(app=application), base_url="http://test"
            ) as client,
        ):
            health = await client.get("/healthz")
            corpus = await client.get("/api/corpus")
    finally:
        command.upgrade(migration_config, "head")

    assert health.status_code == 503
    assert health.json() == {"detail": "database schema is unavailable"}
    assert corpus.status_code == 503
    assert corpus.headers["cache-control"] == "no-store"
    assert corpus.json() == {"detail": "published corpus is unavailable"}


async def test_closed_port_returns_sanitized_unavailable(
    test_settings: Settings,
) -> None:
    with socket.socket() as available_port:
        available_port.bind(("127.0.0.1", 0))
        closed_port = available_port.getsockname()[1]
    unavailable_url = (
        make_url(str(test_settings.database_url))
        .set(port=closed_port)
        .render_as_string(hide_password=False)
    )
    application = create_app(Settings(database_url=unavailable_url))

    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as client,
    ):
        health = await client.get("/healthz")
        corpus = await client.get("/api/corpus")

    assert health.status_code == 503
    assert health.json() == {"detail": "database schema is unavailable"}
    assert corpus.status_code == 503
    assert corpus.headers["cache-control"] == "no-store"
    assert corpus.json() == {"detail": "published corpus is unavailable"}
    assert unavailable_url not in f"{health.text}{corpus.text}"


async def test_bad_password_returns_sanitized_unavailable_and_disposes_resources(
    test_settings: Settings,
) -> None:
    valid_url = make_url(str(test_settings.database_url))
    assert valid_url.password is not None
    wrong_password = f"{valid_url.password}-incorrect"
    unavailable_url = valid_url.set(password=wrong_password).render_as_string(
        hide_password=False
    )
    application = create_app(Settings(database_url=unavailable_url))
    disposed = Mock()

    async with application.router.lifespan_context(application):
        resources = application.state.database_resources
        assert isinstance(resources, DatabaseResources)
        event.listen(resources.engine.sync_engine, "engine_disposed", disposed)
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as client:
            health = await client.get("/healthz")
            corpus = await client.get("/api/corpus")

    assert health.status_code == 503
    assert health.json() == {"detail": "database schema is unavailable"}
    assert corpus.status_code == 503
    assert corpus.headers["cache-control"] == "no-store"
    assert corpus.json() == {"detail": "published corpus is unavailable"}
    assert unavailable_url not in f"{health.text}{corpus.text}"
    assert wrong_password not in f"{health.text}{corpus.text}"
    disposed.assert_called_once()

    valid_resources = create_database_resources(test_settings)
    try:
        async with valid_resources.session_factory() as session:
            assert await session.scalar(select(1)) == 1
    finally:
        await valid_resources.dispose()


async def test_invalid_connection_option_returns_sanitized_configuration_failure(
    test_settings: Settings,
) -> None:
    option_value = "do-not-expose-invalid-option"
    invalid_url = (
        make_url(str(test_settings.database_url))
        .set(query={"unsupported": option_value})
        .render_as_string(hide_password=False)
    )
    application = create_app(Settings(database_url=invalid_url))

    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as client,
    ):
        health = await client.get("/healthz")
        corpus = await client.get("/api/corpus")

    assert health.status_code == 503
    assert health.json() == {"detail": "database configuration is unavailable"}
    assert corpus.status_code == 503
    assert corpus.headers["cache-control"] == "no-store"
    assert corpus.json() == {"detail": "database configuration is unavailable"}
    assert option_value not in f"{health.text}{corpus.text}"


async def test_lifespan_disposes_engine_after_failed_request(
    test_settings: Settings,
) -> None:
    application = create_app(test_settings)
    disposed = Mock()

    async with application.router.lifespan_context(application):
        resources = application.state.database_resources
        assert isinstance(resources, DatabaseResources)
        event.listen(resources.engine.sync_engine, "engine_disposed", disposed)
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as client:
            response = await client.get("/api/corpus")
            assert response.status_code == 503

    disposed.assert_called_once()
