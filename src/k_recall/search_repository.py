"""Revision-scoped ranking and bounded display reads without corpus JSON."""

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    case,
    desc,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from k_recall.models import (
    ContentRevision,
    PublishedState,
    RevisionAlias,
    RevisionEntry,
    RevisionGroup,
    RevisionMaterialization,
    RevisionReference,
    RevisionUsage,
)
from k_recall.schemas import Entry

__all__ = [
    "EntryLabel",
    "FuzzyCandidate",
    "GroupSummary",
    "LoadedEntry",
    "MatchIdentity",
    "SearchHead",
    "get_search_head",
    "has_direct_match",
    "load_entries",
    "load_groups",
    "select_direct_page",
    "stream_fuzzy_candidates",
]


@dataclass(frozen=True, slots=True)
class SearchHead:
    revision: int | None
    schema_version: int | None
    format_version: int | None
    entry_count: int | None


@dataclass(frozen=True, slots=True)
class MatchIdentity:
    id: str
    rank: int
    exact: bool
    distance: int = 0


@dataclass(frozen=True, slots=True)
class GroupSummary:
    id: str
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class EntryLabel:
    id: str
    hangul: str
    roman: str


@dataclass(frozen=True, slots=True)
class LoadedEntry:
    entry: Entry
    group: GroupSummary
    related: tuple[EntryLabel, ...]
    confusable: tuple[EntryLabel, ...]


@dataclass(frozen=True, slots=True)
class FuzzyCandidate:
    id: str
    group_ordinal: int
    ordinal: int
    value: str
    utf16_length: int


async def get_search_head(session: AsyncSession) -> SearchHead | None:
    """Resolve the published head with one statement and no second SELECT."""
    row = (
        await session.execute(
            select(
                PublishedState.revision_id,
                ContentRevision.schema_version,
                RevisionMaterialization.format_version,
                RevisionMaterialization.entry_count,
            )
            .outerjoin(
                ContentRevision, ContentRevision.id == PublishedState.revision_id
            )
            .outerjoin(
                RevisionMaterialization,
                RevisionMaterialization.revision_id == PublishedState.revision_id,
            )
            .where(PublishedState.id == 1)
        )
    ).one_or_none()
    return SearchHead(*row) if row is not None else None


def _child_match(
    model: type[RevisionAlias] | type[RevisionUsage], predicate: ColumnElement[bool]
) -> ColumnElement[bool]:
    return (
        select(1)
        .where(
            model.revision_id == RevisionEntry.revision_id,
            model.entry_id == RevisionEntry.id,
            predicate,
        )
        .correlate(RevisionEntry)
        .exists()
    )


def _direct_matches(
    revision: int, query: str, group: str | None
) -> Select[tuple[str, int, bool]]:
    if not query:
        rank, exact = literal(0), literal(False)
    else:
        bound_query = literal(query)
        spelling_fields = (
            RevisionEntry.normalized_hangul,
            RevisionEntry.normalized_roman,
        )
        usage_fields = (
            RevisionUsage.normalized_label,
            RevisionUsage.normalized_translation,
            RevisionUsage.normalized_example,
        )
        spelling = or_(
            *(func.strpos(field, bound_query) > 0 for field in spelling_fields),
            _child_match(
                RevisionAlias,
                func.strpos(RevisionAlias.normalized_value, bound_query) > 0,
            ),
        )
        gloss = func.strpos(RevisionEntry.normalized_gloss, bound_query) > 0
        normalized_tags = func.coalesce(RevisionEntry.normalized_tags, "")
        tags = func.strpos(normalized_tags, bound_query) > 0
        meaning = or_(gloss, tags)
        usage = _child_match(
            RevisionUsage,
            or_(*(func.strpos(field, bound_query) > 0 for field in usage_fields)),
        )
        spelling_exact = or_(
            *(field == bound_query for field in spelling_fields),
            _child_match(RevisionAlias, RevisionAlias.normalized_value == bound_query),
        )
        usage_exact = _child_match(
            RevisionUsage, or_(*(field == bound_query for field in usage_fields))
        )
        tags_exact = (
            func.strpos(
                literal("\n") + normalized_tags + literal("\n"),
                literal("\n") + bound_query + literal("\n"),
            )
            > 0
        )
        rank = case((spelling, 1), (meaning, 2), (usage, 3), else_=0)
        exact = case(
            (spelling, spelling_exact),
            (
                meaning,
                or_(RevisionEntry.normalized_gloss == bound_query, tags_exact),
            ),
            (usage, usage_exact),
            else_=False,
        )
    statement = select(
        RevisionEntry.id, rank.label("rank"), exact.label("exact")
    ).where(RevisionEntry.revision_id == revision)
    if group:
        statement = statement.where(RevisionEntry.group_id == group)
    if query:
        statement = statement.where(rank > 0)
    return statement


async def select_direct_page(
    session: AsyncSession,
    *,
    revision: int,
    query: str,
    group: str | None,
    offset: int,
    limit: int,
) -> tuple[MatchIdentity, ...]:
    """Select at most limit + 1 identities in the complete direct rank order."""
    statement = (
        _direct_matches(revision, query, group)
        .join(RevisionGroup, _entry_group_join())
        .order_by(
            "rank",
            desc("exact"),
            RevisionGroup.ordinal,
            RevisionEntry.ordinal,
            RevisionEntry.id,
        )
        .offset(offset)
        .limit(limit + 1)
    )
    return tuple(MatchIdentity(*row) for row in await session.execute(statement))


async def has_direct_match(
    session: AsyncSession, *, revision: int, query: str, group: str | None
) -> bool:
    """Distinguish an empty later page from an empty filtered direct set."""
    return bool(
        await session.scalar(select(_direct_matches(revision, query, group).exists()))
    )


def _entry_group_join() -> ColumnElement[bool]:
    return and_(
        RevisionGroup.revision_id == RevisionEntry.revision_id,
        RevisionGroup.id == RevisionEntry.group_id,
    )


async def load_groups(session: AsyncSession, revision: int) -> tuple[GroupSummary, ...]:
    """Load the schema-bounded group metadata in source order."""
    rows = await session.execute(
        select(RevisionGroup.id, RevisionGroup.name, RevisionGroup.description)
        .where(RevisionGroup.revision_id == revision)
        .order_by(RevisionGroup.ordinal)
        .limit(100)
    )
    return tuple(GroupSummary(*row) for row in rows)


async def load_entries(
    session: AsyncSession, revision: int, entry_ids: Sequence[str]
) -> tuple[LoadedEntry, ...]:
    """Batch only selected display rows, ordered children and skinny target labels."""
    if not entry_ids:
        return ()
    rows = (
        await session.execute(
            select(RevisionEntry, RevisionGroup)
            .join(RevisionGroup, _entry_group_join())
            .where(
                RevisionEntry.revision_id == revision, RevisionEntry.id.in_(entry_ids)
            )
            .options(
                load_only(
                    RevisionEntry.id,
                    RevisionEntry.group_id,
                    RevisionEntry.hangul,
                    RevisionEntry.roman,
                    RevisionEntry.gloss,
                    RevisionEntry.tags,
                    RevisionEntry.added,
                    RevisionEntry.unconfirmed,
                    RevisionEntry.notes_breakdown,
                    RevisionEntry.notes_tone,
                    RevisionEntry.notes_extra,
                    RevisionEntry.related_present,
                    RevisionEntry.confusable_present,
                    raiseload=True,
                )
            )
        )
    ).all()
    if not rows:
        return ()
    selected_ids = [entry.id for entry, _ in rows]
    aliases: dict[str, list[str]] = {entry_id: [] for entry_id in selected_ids}
    for entry_id, value in await session.execute(
        select(RevisionAlias.entry_id, RevisionAlias.value)
        .where(
            RevisionAlias.revision_id == revision,
            RevisionAlias.entry_id.in_(selected_ids),
        )
        .order_by(RevisionAlias.entry_id, RevisionAlias.ordinal)
    ):
        aliases[entry_id].append(value)
    usages: dict[str, list[dict[str, object]]] = {
        entry_id: [] for entry_id in selected_ids
    }
    for usage in await session.scalars(
        select(RevisionUsage)
        .where(
            RevisionUsage.revision_id == revision,
            RevisionUsage.entry_id.in_(selected_ids),
        )
        .order_by(RevisionUsage.entry_id, RevisionUsage.ordinal)
        .options(
            load_only(
                RevisionUsage.label,
                RevisionUsage.translation,
                RevisionUsage.example,
                RevisionUsage.aside,
                RevisionUsage.focus,
                raiseload=True,
            )
        )
    ):
        usages[usage.entry_id].append(
            {
                key: value
                for key, value in (
                    ("label", usage.label),
                    ("translation", usage.translation),
                    ("example", usage.example),
                    ("aside", usage.aside),
                    ("focus", usage.focus),
                )
                if value is not None
            }
        )
    references: dict[tuple[str, str], list[EntryLabel]] = {
        (entry_id, kind): []
        for entry_id in selected_ids
        for kind in ("related", "confusable")
    }
    for entry_id, kind, target_id, hangul, roman in await session.execute(
        select(
            RevisionReference.entry_id,
            RevisionReference.kind,
            RevisionEntry.id,
            RevisionEntry.hangul,
            RevisionEntry.roman,
        )
        .join(
            RevisionEntry,
            and_(
                RevisionEntry.revision_id == RevisionReference.revision_id,
                RevisionEntry.id == RevisionReference.target_entry_id,
            ),
        )
        .where(
            RevisionReference.revision_id == revision,
            RevisionReference.entry_id.in_(selected_ids),
        )
        .order_by(
            RevisionReference.entry_id,
            RevisionReference.kind,
            RevisionReference.ordinal,
        )
    ):
        references[entry_id, kind].append(EntryLabel(target_id, hangul, roman))
    loaded = {
        row.id: LoadedEntry(
            entry=_display_entry(row, aliases[row.id], usages[row.id], references),
            group=GroupSummary(group.id, group.name, group.description),
            related=tuple(references[row.id, "related"]),
            confusable=tuple(references[row.id, "confusable"]),
        )
        for row, group in rows
    }
    return tuple(loaded[entry_id] for entry_id in entry_ids if entry_id in loaded)


def _display_entry(
    row: RevisionEntry,
    aliases: list[str],
    usages: list[dict[str, object]],
    references: dict[tuple[str, str], list[EntryLabel]],
) -> Entry:
    notes: dict[str, object] = {
        key: value
        for key, value in (
            ("breakdown", row.notes_breakdown),
            ("tone", row.notes_tone),
            ("extra", row.notes_extra),
        )
        if value is not None
    }
    for kind, present in (
        ("related", row.related_present),
        ("confusable", row.confusable_present),
    ):
        if present:
            notes[kind] = [label.id for label in references[row.id, kind]]
    return Entry.model_validate(
        {
            "id": row.id,
            "hangul": row.hangul,
            "roman": row.roman,
            "gloss": row.gloss,
            "group": row.group_id,
            "added": row.added,
            "heardAs": aliases,
            "usages": usages,
            "notes": notes,
            **({"tags": row.tags} if row.tags is not None else {}),
            **({"unconfirmed": row.unconfirmed} if row.unconfirmed is not None else {}),
        }
    )


async def stream_fuzzy_candidates(
    session: AsyncSession, *, revision: int, query_length: int, group: str | None
) -> AsyncGenerator[FuzzyCandidate]:
    """Stream all length-eligible spellings grouped by entry in content order.

    The caller must close this iterator if iteration stops before exhaustion.
    """
    roman = (
        select(
            RevisionEntry.id,
            RevisionGroup.ordinal.label("group_ordinal"),
            RevisionEntry.ordinal,
            RevisionEntry.normalized_roman.label("value"),
            RevisionEntry.roman_utf16_length.label("utf16_length"),
        )
        .join(RevisionGroup, _entry_group_join())
        .where(
            RevisionEntry.revision_id == revision,
            RevisionEntry.roman_utf16_length.between(
                query_length - 2, query_length + 2
            ),
        )
    )
    aliases = (
        select(
            RevisionEntry.id,
            RevisionGroup.ordinal.label("group_ordinal"),
            RevisionEntry.ordinal,
            RevisionAlias.normalized_value.label("value"),
            RevisionAlias.utf16_length,
        )
        .join(RevisionGroup, _entry_group_join())
        .join(
            RevisionAlias,
            and_(
                RevisionAlias.revision_id == RevisionEntry.revision_id,
                RevisionAlias.entry_id == RevisionEntry.id,
            ),
        )
        .where(
            RevisionEntry.revision_id == revision,
            RevisionAlias.utf16_length.between(query_length - 2, query_length + 2),
        )
    )
    if group:
        roman = roman.where(RevisionEntry.group_id == group)
        aliases = aliases.where(RevisionEntry.group_id == group)
    result = await session.stream(
        roman.union_all(aliases).order_by("group_ordinal", "ordinal", "id"),
        execution_options={"yield_per": 256},
    )
    try:
        async for row in result:
            yield FuzzyCandidate(*row)
    finally:
        await result.close()
