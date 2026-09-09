"""SQLAlchemy models for immutable corpus revisions and the published head."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

__all__ = ["Base", "ContentRevision", "PublishedState"]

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
