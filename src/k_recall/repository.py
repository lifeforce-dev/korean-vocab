"""SQLAlchemy queries for corpus revision storage."""

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from k_recall.models import ContentRevision, PublishedState

__all__ = [
    "EXPECTED_ALEMBIC_REVISION",
    "add_revision",
    "get_max_revision_id",
    "get_next_revision_id",
    "get_published_revision",
    "get_published_revision_id",
    "get_revision",
    "is_schema_current",
    "list_revisions",
    "lock_published_state",
    "lock_revision",
]

EXPECTED_ALEMBIC_REVISION = "0002"


async def lock_published_state(session: AsyncSession) -> PublishedState:
    """Lock and return the singleton head for an atomic write decision."""
    statement = select(PublishedState).where(PublishedState.id == 1).with_for_update()
    return (await session.execute(statement)).scalar_one()


async def add_revision(
    session: AsyncSession,
    *,
    schema_version: int,
    corpus: dict[str, object],
    message: str,
    restored_from_id: int | None = None,
) -> ContentRevision:
    """Stage a revision insert without committing its transaction."""
    revision = ContentRevision(
        schema_version=schema_version,
        corpus=corpus,
        message=message,
        restored_from_id=restored_from_id,
    )
    session.add(revision)
    await session.flush()
    return revision


async def get_revision(
    session: AsyncSession, revision_id: int
) -> ContentRevision | None:
    """Read one historical revision without changing it."""
    return await session.get(ContentRevision, revision_id)


async def get_max_revision_id(session: AsyncSession) -> int:
    """Capture a finite boundary without loading historical JSON."""
    return await session.scalar(select(func.max(ContentRevision.id))) or 0


async def get_next_revision_id(
    session: AsyncSession, *, after_id: int, through_id: int
) -> int | None:
    """Read the next committed ID in ascending order through a fixed boundary."""
    return await session.scalar(
        select(ContentRevision.id)
        .where(ContentRevision.id > after_id, ContentRevision.id <= through_id)
        .order_by(ContentRevision.id)
        .limit(1)
    )


async def lock_revision(
    session: AsyncSession, revision_id: int
) -> ContentRevision | None:
    """Serialize historical materialization on its source revision."""
    return await session.scalar(
        select(ContentRevision)
        .where(ContentRevision.id == revision_id)
        .with_for_update()
    )


async def get_published_revision_id(session: AsyncSession) -> int | None:
    """Read the current head ID without locking it or loading its corpus."""
    return await session.scalar(
        select(PublishedState.revision_id).where(PublishedState.id == 1)
    )


async def list_revisions(
    session: AsyncSession, *, before_id: int | None, limit: int
) -> list[ContentRevision]:
    """Read a bounded, deterministic page using the generated revision ID."""
    statement = select(ContentRevision).order_by(ContentRevision.id.desc()).limit(limit)
    if before_id is not None:
        statement = statement.where(ContentRevision.id < before_id)
    return list((await session.scalars(statement)).all())


async def get_published_revision(session: AsyncSession) -> ContentRevision | None:
    """Read the published head and corpus in one query."""
    statement = (
        select(ContentRevision)
        .join(PublishedState, PublishedState.revision_id == ContentRevision.id)
        .where(PublishedState.id == 1)
    )
    return (await session.execute(statement)).scalar_one_or_none()


async def is_schema_current(session: AsyncSession) -> bool:
    """Check required tables and the exact expected Alembic revision."""
    tables = await session.execute(
        text(
            "SELECT to_regclass('content_revision'), to_regclass('published_state'), "
            "to_regclass('alembic_version'), to_regclass('revision_materialization'), "
            "to_regclass('revision_group'), to_regclass('revision_entry'), "
            "to_regclass('revision_alias'), to_regclass('revision_usage'), "
            "to_regclass('revision_reference')"
        )
    )
    if any(table is None for table in tables.one()):
        return False
    revision = await session.execute(text("SELECT version_num FROM alembic_version"))
    return revision.scalar_one_or_none() == EXPECTED_ALEMBIC_REVISION
