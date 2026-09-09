"""Derive immutable relational rows within the caller's revision transaction."""

from sqlalchemy import insert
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

__all__ = ["MATERIALIZATION_FORMAT_VERSION", "materialize_revision"]

MATERIALIZATION_FORMAT_VERSION = 1


async def materialize_revision(
    session: AsyncSession, revision_id: int, corpus: CorpusDocument
) -> None:
    """Insert derived rows for a validated corpus and an already flushed revision.

    The caller owns rollback and commit. Existing rows fail through constraints;
    this operation neither repairs partial rows nor advances the published head.
    """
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
