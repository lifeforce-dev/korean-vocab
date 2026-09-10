"""Transactions and stored-corpus validation for read and seed operations."""

from dataclasses import dataclass
from typing import cast

# asyncpg 0.31.0 does not ship type stubs.
from asyncpg import PostgresError  # pyright: ignore[reportMissingTypeStubs]
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from k_recall.materialization import materialize_revision
from k_recall.models import ContentRevision
from k_recall.repository import (
    add_revision,
    get_published_revision,
    is_schema_current,
    lock_published_state,
)
from k_recall.schemas import CorpusDocument, CorpusResponse

__all__ = [
    "SeedResult",
    "StorageUnavailableError",
    "UnseededCorpusError",
    "UnsupportedCorpusSchemaError",
    "check_health",
    "read_published_corpus",
    "seed_initial_corpus",
    "validate_revision_corpus",
]


class CorpusServiceError(RuntimeError):
    """Base class for failures callers can map without leaking internals."""


class StorageUnavailableError(CorpusServiceError):
    """Report an unavailable database or missing migration."""


class UnseededCorpusError(CorpusServiceError):
    """Report a migrated database whose published head is empty."""


class UnsupportedCorpusSchemaError(CorpusServiceError):
    """Report stored content that this application cannot deserialize."""


@dataclass(frozen=True, slots=True)
class SeedResult:
    """Report whether seed created the initial revision."""

    revision: int
    initialized: bool


async def check_health(session: AsyncSession) -> None:
    """Verify database connectivity, required tables, and Alembic head."""
    try:
        if not await is_schema_current(session):
            raise StorageUnavailableError("database schema is unavailable")
    except (OSError, PostgresError, SQLAlchemyError) as error:
        raise StorageUnavailableError("database schema is unavailable") from error


async def read_published_corpus(session: AsyncSession) -> CorpusResponse:
    """Read and validate the published revision as one consistent value."""
    try:
        revision = await get_published_revision(session)
    except (OSError, PostgresError, SQLAlchemyError) as error:
        raise StorageUnavailableError("published corpus is unavailable") from error
    if revision is None:
        raise UnseededCorpusError("published corpus is not initialized")
    try:
        corpus = CorpusDocument.model_validate(revision.corpus)
    except ValidationError as error:
        raise UnsupportedCorpusSchemaError(
            "published corpus uses an unsupported schema"
        ) from error
    if corpus.schema_version != revision.schema_version:
        raise UnsupportedCorpusSchemaError(
            "published corpus uses an unsupported schema"
        )
    return CorpusResponse(revision=revision.id, corpus=corpus)


def validate_revision_corpus(revision: ContentRevision) -> CorpusDocument:
    """Validate stored JSON against the current schema and revision metadata."""
    try:
        corpus = CorpusDocument.model_validate(revision.corpus)
    except ValidationError as error:
        raise UnsupportedCorpusSchemaError(
            "stored corpus fails current schema validation"
        ) from error
    if corpus.schema_version != revision.schema_version:
        raise UnsupportedCorpusSchemaError("stored corpus uses an unsupported schema")
    return corpus


async def seed_initial_corpus(
    session_factory: async_sessionmaker[AsyncSession],
    corpus: CorpusDocument,
) -> SeedResult:
    """Create the initial revision only while the locked head is empty."""
    corpus_value = cast(
        "dict[str, object]",
        corpus.model_dump(mode="json", exclude_unset=True),
    )
    async with session_factory() as session:
        try:
            async with session.begin():
                state = await lock_published_state(session)
                if state.revision_id is not None:
                    return SeedResult(revision=state.revision_id, initialized=False)
                revision = await add_revision(
                    session,
                    schema_version=corpus.schema_version,
                    corpus=corpus_value,
                    message="Initial corpus",
                )
                await materialize_revision(session, revision.id, corpus)
                state.revision_id = revision.id
            return SeedResult(revision=revision.id, initialized=True)
        except (OSError, PostgresError, SQLAlchemyError) as error:
            await session.rollback()
            raise StorageUnavailableError("initial seed failed") from error
