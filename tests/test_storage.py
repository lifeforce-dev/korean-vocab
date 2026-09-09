"""Integration tests for atomic initial seed storage."""

import os
import socket
import subprocess

import pytest
from sqlalchemy import create_engine, func, make_url, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import k_recall.service as service_module
from k_recall.config import Settings, as_sync_url
from k_recall.database import DatabaseResources, create_database_resources
from k_recall.models import ContentRevision, PublishedState
from k_recall.repository import add_revision
from k_recall.schemas import CorpusDocument
from k_recall.service import (
    StorageUnavailableError,
    read_published_corpus,
    seed_initial_corpus,
)


async def test_seed_is_repeatable_and_preserves_an_existing_head(
    database_resources: DatabaseResources, seed_document: CorpusDocument
) -> None:
    first = await seed_initial_corpus(database_resources.session_factory, seed_document)
    repeated = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )

    assert first.initialized is True
    assert repeated.initialized is False
    assert repeated.revision == first.revision

    changed_value = seed_document.model_dump(mode="json", exclude_unset=True)
    changed_value["entries"][0]["gloss"] = "owner wording"
    changed_document = CorpusDocument.model_validate(changed_value)
    async with database_resources.session_factory() as session, session.begin():
        revision = await add_revision(
            session,
            schema_version=1,
            corpus=changed_value,
            message="Owner content",
        )
        state = await session.get(PublishedState, 1, with_for_update=True)
        assert state is not None
        state.revision_id = revision.id

    after_owner_content = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )
    async with database_resources.session_factory() as session:
        published = await read_published_corpus(session)
        revision_count = await session.scalar(select(func.count(ContentRevision.id)))

    assert after_owner_content.initialized is False
    assert after_owner_content.revision == revision.id
    assert published.corpus == changed_document
    assert revision_count == 2


async def test_seed_failure_rolls_back_revision_and_head(
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_add_revision = service_module.add_revision

    async def fail_after_insert(
        session: AsyncSession,
        *,
        schema_version: int,
        corpus: dict[str, object],
        message: str,
    ) -> ContentRevision:
        await real_add_revision(
            session,
            schema_version=schema_version,
            corpus=corpus,
            message=message,
        )
        raise SQLAlchemyError("forced storage failure")

    monkeypatch.setattr(service_module, "add_revision", fail_after_insert)

    with pytest.raises(StorageUnavailableError, match="initial seed failed"):
        await seed_initial_corpus(database_resources.session_factory, seed_document)

    async with database_resources.session_factory() as session:
        revision_count = await session.scalar(select(func.count(ContentRevision.id)))
        state = await session.get(PublishedState, 1)

    assert revision_count == 0
    assert state is not None
    assert state.revision_id is None


async def test_standard_sslmode_disable_connects_through_asyncpg(
    test_settings: Settings,
) -> None:
    application_name = "k-recall-async-test"
    database_url = _database_url_with_options(
        test_settings,
        sslmode="disable",
        application_name=application_name,
    )
    resources = create_database_resources(Settings(database_url=database_url))
    try:
        async with resources.session_factory() as session:
            configured_name = await session.scalar(
                text("SELECT current_setting('application_name')")
            )
            assert configured_name == application_name
    finally:
        await resources.dispose()


def test_explicit_asyncpg_ssl_disable_connects_through_psycopg2(
    test_settings: Settings,
) -> None:
    application_name = "k-recall-sync-test"
    explicit_async_url = (
        make_url(
            _database_url_with_options(
                test_settings,
                ssl="disable",
                application_name=application_name,
            )
        )
        .set(drivername="postgresql+asyncpg")
        .render_as_string(hide_password=False)
    )
    engine = create_engine(as_sync_url(explicit_async_url))
    try:
        with engine.connect() as connection:
            configured_name = connection.scalar(
                text("SELECT current_setting('application_name')")
            )
            assert configured_name == application_name
    finally:
        engine.dispose()


def test_seed_cli_sanitizes_bad_password_failure(test_settings: Settings) -> None:
    valid_url = make_url(str(test_settings.database_url))
    assert valid_url.password is not None
    wrong_password = f"{valid_url.password}-incorrect"
    unavailable_url = valid_url.set(password=wrong_password).render_as_string(
        hide_password=False
    )
    environment = os.environ.copy()
    environment["DATABASE_URL"] = unavailable_url

    result = subprocess.run(
        ["k-recall", "seed"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
        env=environment,
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Seed failed: initial seed failed\n"
    assert "Traceback" not in result.stderr
    assert unavailable_url not in result.stderr
    assert wrong_password not in result.stderr


def test_seed_cli_sanitizes_invalid_connection_option(
    test_settings: Settings,
) -> None:
    option_value = "do-not-expose-invalid-option"
    invalid_url = (
        make_url(str(test_settings.database_url))
        .set(query={"unsupported": option_value})
        .render_as_string(hide_password=False)
    )
    environment = os.environ.copy()
    environment["DATABASE_URL"] = invalid_url

    result = subprocess.run(
        ["k-recall", "seed"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
        env=environment,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == (
        "Configuration error: DATABASE_URL contains unsupported connection options\n"
    )
    assert option_value not in result.stderr


def test_seed_cli_sanitizes_closed_port_failure(test_settings: Settings) -> None:
    with socket.socket() as available_port:
        available_port.bind(("127.0.0.1", 0))
        closed_port = available_port.getsockname()[1]
    unavailable_url = (
        make_url(str(test_settings.database_url))
        .set(port=closed_port)
        .render_as_string(hide_password=False)
    )
    environment = os.environ.copy()
    environment["DATABASE_URL"] = unavailable_url

    result = subprocess.run(
        ["k-recall", "seed"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
        env=environment,
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Seed failed: initial seed failed\n"
    assert "Traceback" not in result.stderr
    assert unavailable_url not in result.stderr


def _database_url_with_options(settings: Settings, **options: str) -> str:
    database_url = make_url(str(settings.database_url))
    query = {
        key: value
        for key, value in database_url.query.items()
        if key not in {"application_name", "ssl", "sslmode"}
    }
    query.update(options)
    return database_url.set(query=query).render_as_string(hide_password=False)
