"""Explicit, resumable materialization of immutable historical revisions."""

from collections.abc import Callable
from dataclasses import dataclass

# asyncpg 0.31.0 does not ship type stubs.
from asyncpg import PostgresError  # pyright: ignore[reportMissingTypeStubs]
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from k_recall.materialization import (
    MaterializationError,
    materialize_revision,
    verify_revision_materialization,
)
from k_recall.repository import (
    get_max_revision_id,
    get_next_revision_id,
    get_published_revision_id,
    lock_revision,
)
from k_recall.schemas import MAX_REVISION
from k_recall.service import (
    CorpusServiceError,
    UnsupportedCorpusSchemaError,
    validate_revision_corpus,
)

__all__ = [
    "BackfillError",
    "BackfillResult",
    "RevisionBackfillResult",
    "backfill_search",
]


class BackfillError(CorpusServiceError):
    """Report a safe, actionable historical materialization failure."""


@dataclass(frozen=True, slots=True)
class RevisionBackfillResult:
    """Report a revision only after its transaction has committed."""

    revision: int
    materialized: bool


@dataclass(frozen=True, slots=True)
class BackfillResult:
    """Report a finite history boundary and the verified head when requested."""

    through_revision: int
    materialized: int
    verified: int
    head_revision: int | None


async def backfill_search(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    through_revision: int | None = None,
    verify_only: bool = False,
    report: Callable[[RevisionBackfillResult], None] | None = None,
) -> BackfillResult:
    """Process ascending history with one locked transaction per revision.

    The default boundary is the maximum committed ID at invocation. Verification
    also checks the head observed after history, including IDs above the boundary.
    Operators must stop legacy writers before using that check for cutover.

    Raises:
        BackfillError: A bound, revision, or storage check failed; prior commits remain.
    """
    if through_revision is not None and (
        type(through_revision) is not int or not 1 <= through_revision <= MAX_REVISION
    ):
        raise BackfillError(f"through_revision must be between 1 and {MAX_REVISION}")

    revision_id: int | None = None
    try:
        async with session_factory() as session, session.begin():
            boundary = (
                through_revision
                if through_revision is not None
                else await get_max_revision_id(session)
            )

        after_id = 0
        materialized = 0
        verified = 0
        while True:
            async with session_factory() as session, session.begin():
                revision_id = await get_next_revision_id(
                    session, after_id=after_id, through_id=boundary
                )
                if revision_id is None:
                    break
                was_materialized = await _process_revision(
                    session, revision_id, verify_only=verify_only
                )
            after_id = revision_id
            materialized += int(was_materialized)
            verified += int(not was_materialized)
            if report is not None:
                report(RevisionBackfillResult(revision_id, was_materialized))

        head_revision: int | None = None
        if verify_only:
            async with session_factory() as session, session.begin():
                revision_id = await get_published_revision_id(session)
                if revision_id is None:
                    raise BackfillError(
                        "published head is empty; initialize it before reader cutover"
                    )
                await _process_revision(session, revision_id, verify_only=True)
                head_revision = revision_id
        return BackfillResult(boundary, materialized, verified, head_revision)
    except (OSError, PostgresError, SQLAlchemyError) as error:
        context = f"revision {revision_id}: " if revision_id is not None else ""
        raise BackfillError(
            f"{context}backfill storage is unavailable; check connectivity and "
            "apply all schema migrations, then retry"
        ) from error


async def _process_revision(
    session: AsyncSession, revision_id: int, *, verify_only: bool
) -> bool:
    revision = await lock_revision(session, revision_id)
    if revision is None:
        raise BackfillError(f"revision {revision_id}: source revision is missing")
    try:
        corpus = validate_revision_corpus(revision)
        if await verify_revision_materialization(session, revision_id, corpus):
            return False
        if verify_only:
            raise BackfillError(
                f"revision {revision_id}: completion is missing; run backfill-search "
                "without --verify-only before cutover"
            )
        await materialize_revision(session, revision_id, corpus)
        return True
    except UnsupportedCorpusSchemaError as error:
        raise BackfillError(
            f"revision {revision_id}: {error}; an explicit supported conversion "
            "plan is required"
        ) from error
    except MaterializationError as error:
        raise BackfillError(f"revision {revision_id}: {error}") from error
