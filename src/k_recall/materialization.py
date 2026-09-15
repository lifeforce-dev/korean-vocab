"""Derive immutable relational rows within the caller's revision transaction."""

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from k_recall.models import (
    RevisionAlias,
    RevisionEntry,
    RevisionGroup,
    RevisionMaterialization,
    RevisionReference,
    RevisionUsage,
)
from k_recall.schemas import CorpusDocument, Entry
from k_recall.search import normalize, utf16_length

__all__ = [
    "MATERIALIZATION_FORMAT_VERSION",
    "MaterializationError",
    "materialize_revision",
    "verify_revision_materialization",
]

MATERIALIZATION_FORMAT_VERSION = 1


class MaterializationError(RuntimeError):
    """Reject incomplete or incompatible derived rows without repairing them."""


async def _derived_counts(session: AsyncSession, revision_id: int) -> dict[str, int]:
    statement = select(
        *(
            select(func.count())
            .select_from(model)
            .where(model.revision_id == revision_id)
            .scalar_subquery()
            .label(kind)
            for kind, model in (
                ("group", RevisionGroup),
                ("entry", RevisionEntry),
                ("alias", RevisionAlias),
                ("usage", RevisionUsage),
                ("reference", RevisionReference),
            )
        )
    )
    return dict((await session.execute(statement)).mappings().one())


async def verify_revision_materialization(
    session: AsyncSession, revision_id: int, corpus: CorpusDocument
) -> bool:
    """Verify format and source, recorded, and actual counts without writing.

    Returns:
        False only when neither completion nor derived rows exist.

    Raises:
        MaterializationError: Existing rows require an explicit migration or repair.
    """
    completion = await session.get(RevisionMaterialization, revision_id)
    actual = await _derived_counts(session, revision_id)
    if completion is None:
        if any(actual.values()):
            raise MaterializationError(
                "partial derived rows exist without completion; "
                "inspect the revision and plan an explicit repair"
            )
        return False
    if completion.format_version != MATERIALIZATION_FORMAT_VERSION:
        raise MaterializationError(
            f"materialization format {completion.format_version} is unsupported; "
            f"expected {MATERIALIZATION_FORMAT_VERSION}; use a compatible build "
            "or an explicit migration plan"
        )
    expected = {
        "group": len(corpus.groups),
        "entry": len(corpus.entries),
        "alias": sum(len(entry.heardAs) for entry in corpus.entries),
        "usage": sum(len(entry.usages) for entry in corpus.entries),
        "reference": sum(
            len(entry.notes.related or []) + len(entry.notes.confusable or [])
            for entry in corpus.entries
        ),
    }
    recorded = {
        "group": completion.group_count,
        "entry": completion.entry_count,
        "alias": completion.alias_count,
        "usage": completion.usage_count,
        "reference": completion.reference_count,
    }
    for kind, count in expected.items():
        if recorded[kind] != count or actual[kind] != count:
            raise MaterializationError(
                f"{kind} count mismatch: source={count}, "
                f"completion={recorded[kind]}, actual={actual[kind]}; "
                "inspect the revision and plan an explicit repair"
            )
    return True


async def materialize_revision(
    session: AsyncSession, revision_id: int, corpus: CorpusDocument
) -> None:
    """Stage derived rows inside the caller's revision transaction."""
    if await session.get(RevisionMaterialization, revision_id) is not None:
        raise MaterializationError("completion already exists; verify this revision")
    if any((await _derived_counts(session, revision_id)).values()):
        raise MaterializationError(
            "partial derived rows exist without completion; "
            "inspect the revision and plan an explicit repair"
        )
    groups = [
        {
            "revision_id": revision_id,
            "id": group.id,
            "ordinal": ordinal,
            "name": group.name,
            "description": group.description,
        }
        for ordinal, group in enumerate(corpus.groups)
    ]
    entries = [
        _entry_values(revision_id, ordinal, entry)
        for ordinal, entry in enumerate(corpus.entries)
    ]
    aliases = [
        _alias_values(revision_id, entry.id, ordinal, value)
        for entry in corpus.entries
        for ordinal, value in enumerate(entry.heardAs)
    ]
    usages = [
        {
            "revision_id": revision_id,
            "entry_id": entry.id,
            "ordinal": ordinal,
            "label": usage.label,
            "translation": usage.translation,
            "example": usage.example,
            "aside": usage.aside,
            "focus": usage.focus,
            "normalized_label": normalize(usage.label),
            "normalized_translation": normalize(usage.translation),
            "normalized_example": normalize(usage.example),
        }
        for entry in corpus.entries
        for ordinal, usage in enumerate(entry.usages)
    ]
    references = [
        {
            "revision_id": revision_id,
            "entry_id": entry.id,
            "kind": kind,
            "ordinal": ordinal,
            "target_entry_id": target,
        }
        for entry in corpus.entries
        for kind, targets in (
            ("related", entry.notes.related),
            ("confusable", entry.notes.confusable),
        )
        for ordinal, target in enumerate(targets or [])
    ]

    # Insert every entry before references so forward targets already exist.
    for model, rows in (
        (RevisionGroup, groups),
        (RevisionEntry, entries),
        (RevisionAlias, aliases),
        (RevisionUsage, usages),
        (RevisionReference, references),
    ):
        if rows:
            await session.execute(
                insert(model), rows, execution_options={"render_nulls": True}
            )
    session.add(
        RevisionMaterialization(
            revision_id=revision_id,
            format_version=MATERIALIZATION_FORMAT_VERSION,
            group_count=len(groups),
            entry_count=len(entries),
            alias_count=len(aliases),
            usage_count=len(usages),
            reference_count=len(references),
        )
    )
    await session.flush()


def _entry_values(revision_id: int, ordinal: int, entry: Entry) -> dict[str, object]:
    normalized_roman = normalize(entry.roman)
    return {
        "revision_id": revision_id,
        "id": entry.id,
        "group_id": entry.group,
        "ordinal": ordinal,
        "hangul": entry.hangul,
        "roman": entry.roman,
        "gloss": entry.gloss,
        "tags": entry.tags,
        "added": entry.added,
        "unconfirmed": entry.unconfirmed,
        "notes_breakdown": entry.notes.breakdown,
        "notes_tone": entry.notes.tone,
        "notes_extra": entry.notes.extra,
        "related_present": entry.notes.related is not None,
        "confusable_present": entry.notes.confusable is not None,
        "normalized_hangul": normalize(entry.hangul),
        "normalized_roman": normalized_roman,
        "normalized_gloss": normalize(entry.gloss),
        "normalized_tags": (
            "\n".join(normalize(tag) for tag in entry.tags)
            if entry.tags is not None
            else None
        ),
        "roman_utf16_length": utf16_length(normalized_roman),
    }


def _alias_values(
    revision_id: int, entry_id: str, ordinal: int, value: str
) -> dict[str, object]:
    normalized_value = normalize(value)
    return {
        "revision_id": revision_id,
        "entry_id": entry_id,
        "ordinal": ordinal,
        "value": value,
        "normalized_value": normalized_value,
        "utf16_length": utf16_length(normalized_value),
    }
