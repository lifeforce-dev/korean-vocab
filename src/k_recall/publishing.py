"""Atomic publication, dry-run validation, and immutable revision inspection."""

from typing import cast

# asyncpg 0.31.0 does not ship type stubs.
from asyncpg import PostgresError  # pyright: ignore[reportMissingTypeStubs]
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from k_recall.materialization import materialize_revision
from k_recall.models import ContentRevision
from k_recall.repository import (
    add_revision,
    get_revision,
    list_revisions,
    lock_published_state,
)
from k_recall.schemas import (
    CorpusDocument,
    PublicationRequest,
    PublicationSummary,
    RestoreRequest,
    RevisionHistory,
    RevisionMetadata,
    RevisionResponse,
)
from k_recall.service import (
    CorpusServiceError,
    StorageUnavailableError,
    UnseededCorpusError,
    UnsupportedCorpusSchemaError,
)

__all__ = [
    "DeletionPermissionError",
    "RevisionConflictError",
    "RevisionNotFoundError",
    "inspect_revision",
    "publish_corpus",
    "read_history",
]


class RevisionConflictError(CorpusServiceError):
    """Require the editor to reconcile against a newer published revision."""

    current_revision: int

    def __init__(self, current_revision: int) -> None:
        super().__init__("expected_revision does not match the published revision")
        self.current_revision = current_revision


class DeletionPermissionError(CorpusServiceError):
    """Reject removal of stable IDs without explicit permission."""


class RevisionNotFoundError(CorpusServiceError):
    """Report a missing historical revision without exposing storage details."""


async def publish_corpus(
    session: AsyncSession,
    request: PublicationRequest | RestoreRequest,
    *,
    validate_only: bool = False,
) -> PublicationSummary:
    """Validate or publish under one head lock, rolling back every failed attempt."""
    try:
        async with session.begin():
            restored_from_id: int | None = None
            if isinstance(request, RestoreRequest):
                restored_from_id = request.revision
                target = await _require_revision(session, restored_from_id)
                corpus = _validated_corpus(target)
                allow_deletions = True
            else:
                corpus = request.corpus
                allow_deletions = request.allow_deletions

            state = await lock_published_state(session)
            if state.revision_id is None:
                raise UnseededCorpusError("published corpus is not initialized")
            if state.revision_id != request.expected_revision:
                raise RevisionConflictError(state.revision_id)
            current = await _require_revision(session, state.revision_id)
            previous = _validated_corpus(current)
            summary = _summarize(current.id, previous, corpus)
            if summary.deleted and not allow_deletions:
                raise DeletionPermissionError(
                    "allow_deletions must be true to remove groups or entries"
                )
            if validate_only or summary.unchanged:
                return summary

            revision = await add_revision(
                session,
                schema_version=corpus.schema_version,
                corpus=cast(
                    "dict[str, object]",
                    corpus.model_dump(mode="json", exclude_unset=True),
                ),
                message=request.message,
                restored_from_id=restored_from_id,
            )
            await materialize_revision(session, revision.id, corpus)
            state.revision_id = revision.id
            summary.revision = revision.id
        return summary
    except (OSError, PostgresError, SQLAlchemyError) as error:
        raise StorageUnavailableError("publication storage is unavailable") from error


async def read_history(
    session: AsyncSession, *, before_id: int | None, limit: int
) -> RevisionHistory:
    """Return owner-only metadata for a bounded page of immutable revisions."""
    try:
        revisions = await list_revisions(session, before_id=before_id, limit=limit)
        return RevisionHistory(
            revisions=[_metadata(revision) for revision in revisions]
        )
    except (OSError, PostgresError, SQLAlchemyError) as error:
        raise StorageUnavailableError("revision history is unavailable") from error


async def inspect_revision(session: AsyncSession, revision_id: int) -> RevisionResponse:
    """Return stored JSON for inspection without treating it as publishable."""
    try:
        revision = await _require_revision(session, revision_id)
        return RevisionResponse(
            **_metadata(revision).model_dump(), corpus=revision.corpus
        )
    except (OSError, PostgresError, SQLAlchemyError) as error:
        raise StorageUnavailableError("revision history is unavailable") from error


async def _require_revision(session: AsyncSession, revision_id: int) -> ContentRevision:
    revision = await get_revision(session, revision_id)
    if revision is None:
        raise RevisionNotFoundError("revision was not found")
    return revision


def _validated_corpus(revision: ContentRevision) -> CorpusDocument:
    try:
        corpus = CorpusDocument.model_validate(revision.corpus)
    except ValidationError as error:
        raise UnsupportedCorpusSchemaError(
            "stored corpus fails current schema validation"
        ) from error
    if corpus.schema_version != revision.schema_version:
        raise UnsupportedCorpusSchemaError("stored corpus uses an unsupported schema")
    return corpus


def _metadata(revision: ContentRevision) -> RevisionMetadata:
    return RevisionMetadata(
        revision=revision.id,
        schema_version=revision.schema_version,
        message=revision.message,
        created_at=revision.created_at,
        restored_from_id=revision.restored_from_id,
    )


def _summarize(
    revision_id: int, previous: CorpusDocument, corpus: CorpusDocument
) -> PublicationSummary:
    before = _items_by_id(previous)
    after = _items_by_id(corpus)
    return PublicationSummary(
        revision=revision_id,
        added=len(after.keys() - before.keys()),
        updated=sum(before[key] != after[key] for key in before.keys() & after.keys()),
        deleted=len(before.keys() - after.keys()),
        unchanged=previous.model_dump(exclude_unset=True)
        == corpus.model_dump(exclude_unset=True),
    )


def _items_by_id(corpus: CorpusDocument) -> dict[tuple[str, str], dict[str, object]]:
    return {
        (kind, item.id): item.model_dump(exclude_unset=True)
        for kind, items in (("group", corpus.groups), ("entry", corpus.entries))
        for item in items
    }
