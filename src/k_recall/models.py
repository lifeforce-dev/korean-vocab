"""SQLAlchemy models for immutable corpus revisions and the published head."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

__all__ = [
    "Base",
    "ContentRevision",
    "PublishedState",
    "RevisionAlias",
    "RevisionEntry",
    "RevisionGroup",
    "RevisionMaterialization",
    "RevisionReference",
    "RevisionUsage",
]

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Provide stable names for every generated database constraint."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class ContentRevision(Base):
    """Store one immutable, validated corpus document."""

    __tablename__ = "content_revision"
    __table_args__ = (
        CheckConstraint(
            "schema_version >= 1 AND schema_version <= 2147483647",
            name="schema_version_positive",
        ),
        CheckConstraint("jsonb_typeof(corpus) = 'object'", name="corpus_object"),
        CheckConstraint(
            "corpus ? 'groups' AND jsonb_typeof(corpus -> 'groups') = 'array'",
            name="corpus_groups_array",
        ),
        CheckConstraint(
            "corpus ? 'entries' AND jsonb_typeof(corpus -> 'entries') = 'array'",
            name="corpus_entries_array",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    corpus: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    restored_from_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_revision.id"),
        nullable=True,
        index=True,
    )


class PublishedState(Base):
    """Point the singleton published head at its current revision."""

    __tablename__ = "published_state"
    __table_args__ = (CheckConstraint("id = 1", name="singleton_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_revision.id"),
        nullable=True,
        index=True,
    )


class RevisionMaterialization(Base):
    """Record the format and expected row counts after all derived inserts."""

    __tablename__ = "revision_materialization"
    __table_args__ = (
        CheckConstraint("format_version > 0", name="format_version_positive"),
        CheckConstraint("group_count >= 0", name="group_count_nonnegative"),
        CheckConstraint("entry_count >= 0", name="entry_count_nonnegative"),
        CheckConstraint("alias_count >= 0", name="alias_count_nonnegative"),
        CheckConstraint("usage_count >= 0", name="usage_count_nonnegative"),
        CheckConstraint("reference_count >= 0", name="reference_count_nonnegative"),
    )

    revision_id: Mapped[int] = mapped_column(
        ForeignKey("content_revision.id"), primary_key=True, autoincrement=False
    )
    format_version: Mapped[int] = mapped_column(Integer)
    group_count: Mapped[int] = mapped_column(Integer)
    entry_count: Mapped[int] = mapped_column(Integer)
    alias_count: Mapped[int] = mapped_column(Integer)
    usage_count: Mapped[int] = mapped_column(Integer)
    reference_count: Mapped[int] = mapped_column(Integer)


class RevisionGroup(Base):
    """Preserve group text and source order within one immutable revision."""

    __tablename__ = "revision_group"
    __table_args__ = (
        UniqueConstraint("revision_id", "ordinal"),
        CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )

    revision_id: Mapped[int] = mapped_column(
        ForeignKey("content_revision.id"), primary_key=True
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(10000))
    description: Mapped[str] = mapped_column(String(10000))


class RevisionEntry(Base):
    """Preserve display fields and normalized spelling for a revision's entry."""

    __tablename__ = "revision_entry"
    __table_args__ = (
        ForeignKeyConstraint(
            ["revision_id", "group_id"],
            ["revision_group.revision_id", "revision_group.id"],
        ),
        UniqueConstraint("revision_id", "ordinal"),
        Index("ix_revision_entry_revision_group", "revision_id", "group_id"),
        CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        CheckConstraint(
            "roman_utf16_length >= 0", name="roman_utf16_length_nonnegative"
        ),
    )

    revision_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(64))
    ordinal: Mapped[int] = mapped_column(Integer)
    hangul: Mapped[str] = mapped_column(String(10000))
    roman: Mapped[str] = mapped_column(String(10000))
    gloss: Mapped[str] = mapped_column(String(10000))
    tags: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    added: Mapped[str] = mapped_column(String(10))
    unconfirmed: Mapped[bool | None] = mapped_column(Boolean)
    notes_breakdown: Mapped[str | None] = mapped_column(String(10000))
    notes_tone: Mapped[str | None] = mapped_column(String(10000))
    notes_extra: Mapped[str | None] = mapped_column(String(10000))
    related_present: Mapped[bool] = mapped_column(Boolean)
    confusable_present: Mapped[bool] = mapped_column(Boolean)
    normalized_hangul: Mapped[str] = mapped_column(Text)
    normalized_roman: Mapped[str] = mapped_column(Text)
    normalized_gloss: Mapped[str] = mapped_column(Text)
    normalized_tags: Mapped[str | None] = mapped_column(Text)
    roman_utf16_length: Mapped[int] = mapped_column(Integer)


class RevisionAlias(Base):
    """Keep ordered aliases, including duplicates, and their search values."""

    __tablename__ = "revision_alias"
    __table_args__ = (
        ForeignKeyConstraint(
            ["revision_id", "entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
        ),
        CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        CheckConstraint("utf16_length >= 0", name="utf16_length_nonnegative"),
    )

    revision_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[str] = mapped_column(String(10000))
    normalized_value: Mapped[str] = mapped_column(Text)
    utf16_length: Mapped[int] = mapped_column(Integer)


class RevisionUsage(Base):
    """Keep ordered usage text and searchable fields without normalizing display."""

    __tablename__ = "revision_usage"
    __table_args__ = (
        ForeignKeyConstraint(
            ["revision_id", "entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
        ),
        CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )

    revision_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(String(10000))
    translation: Mapped[str] = mapped_column(String(10000))
    example: Mapped[str] = mapped_column(String(10000))
    aside: Mapped[str | None] = mapped_column(String(10000))
    focus: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    normalized_label: Mapped[str] = mapped_column(Text)
    normalized_translation: Mapped[str] = mapped_column(Text)
    normalized_example: Mapped[str] = mapped_column(Text)


class RevisionReference(Base):
    """Require both ends of each ordered reference to belong to one revision."""

    __tablename__ = "revision_reference"
    __table_args__ = (
        ForeignKeyConstraint(
            ["revision_id", "entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
            name="fk_revision_reference_source_entry",
        ),
        ForeignKeyConstraint(
            ["revision_id", "target_entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
            name="fk_revision_reference_target_entry",
        ),
        Index(
            "ix_revision_reference_revision_target", "revision_id", "target_entry_id"
        ),
        CheckConstraint("kind IN ('related', 'confusable')", name="kind_allowed"),
        CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )

    revision_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_entry_id: Mapped[str] = mapped_column(String(64))
