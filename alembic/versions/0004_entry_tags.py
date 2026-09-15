"""Store searchable subcategories alongside each published entry.

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

__all__ = ["downgrade", "upgrade"]

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Preserve untagged historical entries with absent optional values."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.add_column(
        "revision_entry",
        sa.Column("tags", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.add_column(
        "revision_entry", sa.Column("normalized_tags", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """Remove derived tags while retaining the original revision documents."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.drop_column("revision_entry", "normalized_tags")
    op.drop_column("revision_entry", "tags")
