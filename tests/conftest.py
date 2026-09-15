"""Real PostgreSQL fixtures guarded against non-test database cleanup."""

import json
import secrets
from collections.abc import AsyncIterator, Iterator
from importlib.resources import files
from typing import cast

import pytest
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, text

from alembic import command
from k_recall.auth import token_digest
from k_recall.config import Settings, as_sync_url, validate_test_database_url
from k_recall.database import DatabaseResources, create_database_resources
from k_recall.main import create_app
from k_recall.models import (
    RevisionAlias,
    RevisionEntry,
    RevisionGroup,
    RevisionMaterialization,
    RevisionReference,
    RevisionUsage,
)
from k_recall.schemas import CorpusDocument
from k_recall.service import seed_initial_corpus
from k_recall.templating import ASSET_VERSION

type JsonObject = dict[str, object]


@pytest.fixture(scope="session")
def database_urls() -> tuple[str, str]:
    settings = Settings()
    if settings.database_url is None or settings.test_database_url is None:
        pytest.fail("DATABASE_URL and TEST_DATABASE_URL are required for tests")
    validate_test_database_url(settings.database_url, settings.test_database_url)
    return settings.database_url, settings.test_database_url


@pytest.fixture(scope="session")
def owner_token() -> str:
    return secrets.token_urlsafe(32)


@pytest.fixture
def owner_headers(owner_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {owner_token}"}


@pytest.fixture(scope="session")
def test_settings(database_urls: tuple[str, str], owner_token: str) -> Settings:
    _, test_database_url = database_urls
    return Settings(
        database_url=test_database_url,
        test_database_url=test_database_url,
        publish_token_sha256=SecretStr(token_digest(owner_token)),
    )


@pytest.fixture(scope="session")
def migration_config(database_urls: tuple[str, str]) -> Config:
    _, test_database_url = database_urls
    config = Config("alembic.ini")
    config.attributes["database_url"] = test_database_url
    return config


@pytest.fixture(scope="session", autouse=True)
def migrated_database(
    database_urls: tuple[str, str], migration_config: Config
) -> Iterator[None]:
    validate_test_database_url(*database_urls)
    engine = create_engine(as_sync_url(database_urls[1]))
    try:
        with engine.connect() as connection:
            version = connection.scalar(text("SHOW server_version_num"))
            if not isinstance(version, str) or not 180_000 <= int(version) < 190_000:
                pytest.fail("tests require a PostgreSQL 18 server before migrations")
    finally:
        engine.dispose()
    command.downgrade(migration_config, "base")
    command.upgrade(migration_config, "head")
    yield


@pytest.fixture(autouse=True)
def clean_database(
    database_urls: tuple[str, str], migrated_database: None
) -> Iterator[None]:
    _, test_database_url = database_urls
    validate_test_database_url(*database_urls)
    engine = create_engine(as_sync_url(test_database_url))

    def clean() -> None:
        with engine.begin() as connection:
            connection.execute(text("UPDATE published_state SET revision_id = NULL"))
            for model in (
                RevisionReference,
                RevisionUsage,
                RevisionAlias,
                RevisionEntry,
                RevisionGroup,
                RevisionMaterialization,
            ):
                connection.execute(delete(model))
            connection.execute(text("DELETE FROM content_revision"))

    clean()
    yield
    clean()
    engine.dispose()


@pytest.fixture
def seed_value() -> JsonObject:
    loaded: object = json.loads(
        files("k_recall").joinpath("seed.json").read_text(encoding="utf-8")
    )
    if not isinstance(loaded, dict):
        pytest.fail("packaged seed must be a JSON object")
    return cast("JsonObject", loaded)


@pytest.fixture
def seed_document(seed_value: JsonObject) -> CorpusDocument:
    return CorpusDocument.model_validate(seed_value)


@pytest.fixture
async def database_resources(
    test_settings: Settings,
) -> AsyncIterator[DatabaseResources]:
    resources = create_database_resources(test_settings)
    try:
        yield resources
    finally:
        await resources.dispose()


@pytest.fixture
async def seeded_revision(
    database_resources: DatabaseResources, seed_document: CorpusDocument
) -> int:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )
    return seeded.revision


@pytest.fixture
async def api_client(test_settings: Settings) -> AsyncIterator[AsyncClient]:
    application = create_app(test_settings)
    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://test",
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client,
    ):
        yield client


@pytest.fixture(scope="session")
def server_search_settings(test_settings: Settings) -> Settings:
    return test_settings


@pytest.fixture
async def server_search_application(
    server_search_settings: Settings,
) -> AsyncIterator[FastAPI]:
    application = create_app(server_search_settings)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
def server_search_resources(
    server_search_application: FastAPI,
) -> DatabaseResources:
    resources = server_search_application.state.database_resources
    if not isinstance(resources, DatabaseResources):
        pytest.fail("server search database resources are required")
    return resources


@pytest.fixture
async def server_search_client(
    server_search_application: FastAPI,
) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=server_search_application),
        base_url="http://test",
        headers={"X-Asset-Version": ASSET_VERSION},
    ) as client:
        yield client
