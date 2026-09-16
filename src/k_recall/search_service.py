"""Validated current-revision pages and direct entry lookup."""

from contextlib import aclosing
from dataclasses import dataclass

# asyncpg 0.31.0 does not ship type stubs.
from asyncpg import PostgresError  # pyright: ignore[reportMissingTypeStubs]
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from k_recall.materialization import MATERIALIZATION_FORMAT_VERSION
from k_recall.publishing import RevisionConflictError
from k_recall.schemas import MAX_REVISION, Entry, Identifier, Text
from k_recall.search import normalize, osa_distance, utf16_length
from k_recall.search_repository import (
    EntryLabel,
    GroupSummary,
    LoadedEntry,
    MatchIdentity,
    get_search_head,
    has_direct_match,
    load_entries,
    load_groups,
    select_direct_page,
    stream_fuzzy_candidates,
)
from k_recall.service import (
    CorpusServiceError,
    StorageUnavailableError,
    UnseededCorpusError,
)

__all__ = [
    "EntryNotFoundError",
    "SearchMatch",
    "SearchPage",
    "SearchRequest",
    "SearchTarget",
    "TargetRequest",
    "read_search_page",
    "read_search_target",
]


class SearchRequest(BaseModel):
    """Validate reader inputs before normalization or SQL."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    q: Text = ""
    group: Text | None = None
    page: int = Field(default=1, gt=0, le=MAX_REVISION)
    limit: int = Field(default=30, gt=0, le=100)
    revision: int | None = Field(default=None, gt=0, le=MAX_REVISION)

    @field_validator("q", "group")
    @classmethod
    def require_utf8(cls, value: str | None) -> str | None:
        """Reject lone surrogates before PostgreSQL's UTF-8 boundary."""
        if value is not None:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as error:
                raise ValueError("text must encode as UTF-8") from error
        return value


class TargetRequest(BaseModel):
    """Validate a stable entry ID and optional current-head precondition."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    entry_id: Identifier
    revision: int | None = Field(default=None, gt=0, le=MAX_REVISION)


class EntryNotFoundError(CorpusServiceError):
    """Report an absent stable ID in the current revision."""


@dataclass(frozen=True, slots=True)
class SearchMatch:
    entry: Entry
    rank: int
    exact: bool
    distance: int
    related: tuple[EntryLabel, ...]
    confusable: tuple[EntryLabel, ...]


@dataclass(frozen=True, slots=True)
class SearchPage:
    revision: int
    q: str
    group: str | None
    page: int
    limit: int
    has_more: bool
    groups: tuple[GroupSummary, ...]
    matches: tuple[SearchMatch, ...]
    entry_count: int


@dataclass(frozen=True, slots=True)
class SearchTarget:
    revision: int
    detail: LoadedEntry
    entry_count: int


@dataclass(frozen=True, slots=True)
class ResolvedHead:
    revision: int
    entry_count: int


async def _resolve_head(session: AsyncSession, expected: int | None) -> ResolvedHead:
    head = await get_search_head(session)
    if head is None or head.revision is None:
        raise UnseededCorpusError("published corpus is not initialized")
    if expected is not None and expected != head.revision:
        raise RevisionConflictError(head.revision)
    # Every materialization row stores a NOT NULL entry_count; the None check
    # narrows the outer join.
    if (
        head.schema_version != 1
        or head.format_version != MATERIALIZATION_FORMAT_VERSION
        or head.entry_count is None
    ):
        raise StorageUnavailableError("published search is unavailable")
    return ResolvedHead(revision=head.revision, entry_count=head.entry_count)


async def read_search_page(
    session: AsyncSession,
    request: SearchRequest,
    *,
    clear_missing_group: bool = False,
) -> SearchPage:
    """Return one bounded page pinned to the initially resolved published head.

    Raises:
        RevisionConflictError: The supplied revision is no longer current.
        UnseededCorpusError: No published revision exists.
        StorageUnavailableError: Search storage is unavailable or incompatible.
    """
    query = normalize(request.q)
    group = request.group or None
    offset = (request.page - 1) * request.limit
    try:
        head = await _resolve_head(session, request.revision)
        revision = head.revision
        groups = await load_groups(session, revision)
        if clear_missing_group and not any(item.id == group for item in groups):
            group = None
        identities = await select_direct_page(
            session,
            revision=revision,
            query=query,
            group=group,
            offset=offset,
            limit=request.limit,
        )
        if (
            not identities
            and utf16_length(query) >= 3
            and (
                not offset
                or not await has_direct_match(
                    session,
                    revision=revision,
                    query=query,
                    group=group,
                )
            )
        ):
            identities = await _fuzzy_page(
                session,
                revision=revision,
                query=query,
                group=group,
                offset=offset,
                limit=request.limit,
            )
        selected = identities[: request.limit]
        entries = await load_entries(
            session, revision, [match.id for match in selected]
        )
        if len(entries) != len(selected):
            raise StorageUnavailableError("published search is unavailable")
        return SearchPage(
            revision=revision,
            q=request.q,
            group=group,
            page=request.page,
            limit=request.limit,
            has_more=len(identities) > request.limit,
            groups=groups,
            matches=tuple(
                SearchMatch(
                    entry=detail.entry,
                    rank=identity.rank,
                    exact=identity.exact,
                    distance=identity.distance,
                    related=detail.related,
                    confusable=detail.confusable,
                )
                for identity, detail in zip(selected, entries, strict=True)
            ),
            entry_count=head.entry_count,
        )
    except (OSError, PostgresError, SQLAlchemyError, ValidationError) as error:
        raise StorageUnavailableError("published search is unavailable") from error


async def read_search_target(
    session: AsyncSession, request: TargetRequest
) -> SearchTarget:
    """Read one current entry by ID through the same selected-entry loader.

    Raises:
        EntryNotFoundError: The current revision has no entry with this ID.
        RevisionConflictError: The supplied revision is no longer current.
        UnseededCorpusError: No published revision exists.
        StorageUnavailableError: Search storage is unavailable or incompatible.
    """
    try:
        head = await _resolve_head(session, request.revision)
        entries = await load_entries(session, head.revision, [request.entry_id])
        if not entries:
            raise EntryNotFoundError("entry was not found")
        return SearchTarget(
            revision=head.revision, detail=entries[0], entry_count=head.entry_count
        )
    except (OSError, PostgresError, SQLAlchemyError, ValidationError) as error:
        raise StorageUnavailableError("published search is unavailable") from error


async def _fuzzy_page(
    session: AsyncSession,
    *,
    revision: int,
    query: str,
    group: str | None,
    offset: int,
    limit: int,
) -> tuple[MatchIdentity, ...]:
    # Content-ordered candidates need only each distance's prefix through this page.
    by_distance: tuple[list[MatchIdentity], ...] = ([], [], [])
    end = offset + limit + 1
    entry_id = ""
    distance = 3

    def retain_match() -> None:
        if entry_id and distance <= 2 and len(by_distance[distance]) < end:
            by_distance[distance].append(MatchIdentity(entry_id, 4, False, distance))

    async with aclosing(
        stream_fuzzy_candidates(
            session,
            revision=revision,
            query_length=utf16_length(query),
            group=group,
        )
    ) as candidates:
        async for candidate in candidates:
            if candidate.id != entry_id:
                retain_match()
                entry_id, distance = candidate.id, 3
            distance = min(
                distance, osa_distance(query, candidate.value, max_distance=2)
            )
    retain_match()
    return tuple(match for bucket in by_distance for match in bucket)[offset:end]
