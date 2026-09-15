"""Preserve optional example word selections in derived usage rows.

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

__all__ = ["downgrade", "upgrade"]

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Leave existing examples on automatic headword matching."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.add_column(
        "revision_usage",
        sa.Column("focus", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.execute(
        """
        UPDATE revision_usage AS stored
        SET focus = example.document -> 'focus'
        FROM content_revision AS revision
        CROSS JOIN LATERAL jsonb_array_elements(revision.corpus -> 'entries')
            AS entry(document)
        CROSS JOIN LATERAL jsonb_array_elements(entry.document -> 'usages')
            WITH ORDINALITY AS example(document, ordinal)
        WHERE stored.revision_id = revision.id
          AND stored.entry_id = entry.document ->> 'id'
          AND stored.ordinal = example.ordinal - 1
          AND example.document ? 'focus'
        """
    )


def downgrade() -> None:
    """Remove derived word selections while retaining the original corpus JSON."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.drop_column("revision_usage", "focus")
