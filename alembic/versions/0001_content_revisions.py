"""Create immutable corpus revisions and the published singleton.

Revision ID: 0001
Revises:
Create Date: 2026-09-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the initial content storage schema and empty head."""
    op.create_table(
        "content_revision",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("corpus", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("message", sa.String(length=500), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("restored_from_id", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "corpus ? 'entries' AND jsonb_typeof(corpus -> 'entries') = 'array'",
            name="ck_content_revision_corpus_entries_array",
        ),
        sa.CheckConstraint(
            "corpus ? 'groups' AND jsonb_typeof(corpus -> 'groups') = 'array'",
            name="ck_content_revision_corpus_groups_array",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(corpus) = 'object'",
            name="ck_content_revision_corpus_object",
        ),
        sa.CheckConstraint(
            "schema_version >= 1 AND schema_version <= 2147483647",
            name="ck_content_revision_schema_version_positive",
        ),
        sa.ForeignKeyConstraint(
            ["restored_from_id"],
            ["content_revision.id"],
            name="fk_content_revision_restored_from_id_content_revision",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_content_revision"),
    )
    op.create_index(
        "ix_content_revision_restored_from_id",
        "content_revision",
        ["restored_from_id"],
        unique=False,
    )
    op.create_table(
        "published_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("revision_id", sa.Integer(), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_published_state_singleton_id"),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            ["content_revision.id"],
            name="fk_published_state_revision_id_content_revision",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_published_state"),
    )
    op.create_index(
        "ix_published_state_revision_id",
        "published_state",
        ["revision_id"],
        unique=False,
    )
    op.execute(
        sa.text("INSERT INTO published_state (id, revision_id) VALUES (1, NULL)")
    )


def downgrade() -> None:
    """Remove the initial content storage schema."""
    op.drop_index("ix_published_state_revision_id", table_name="published_state")
    op.drop_table("published_state")
    op.drop_index("ix_content_revision_restored_from_id", table_name="content_revision")
    op.drop_table("content_revision")
