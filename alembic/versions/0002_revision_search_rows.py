"""Add immutable relational search rows without changing historical JSON.

Revision ID: 0002
Revises: 0001
Create Date: 2026-09-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

__all__ = ["downgrade", "upgrade"]

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create empty derived tables; existing revisions require explicit backfill."""
    op.create_table(
        "revision_materialization",
        sa.Column("revision_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("format_version", sa.Integer(), nullable=False),
        sa.Column("group_count", sa.Integer(), nullable=False),
        sa.Column("entry_count", sa.Integer(), nullable=False),
        sa.Column("alias_count", sa.Integer(), nullable=False),
        sa.Column("usage_count", sa.Integer(), nullable=False),
        sa.Column("reference_count", sa.Integer(), nullable=False),
        sa.CheckConstraint("format_version > 0", name="format_version_positive"),
        sa.CheckConstraint("group_count >= 0", name="group_count_nonnegative"),
        sa.CheckConstraint("entry_count >= 0", name="entry_count_nonnegative"),
        sa.CheckConstraint("alias_count >= 0", name="alias_count_nonnegative"),
        sa.CheckConstraint("usage_count >= 0", name="usage_count_nonnegative"),
        sa.CheckConstraint("reference_count >= 0", name="reference_count_nonnegative"),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            ["content_revision.id"],
            name="fk_revision_materialization_revision_id_content_revision",
        ),
        sa.PrimaryKeyConstraint("revision_id", name="pk_revision_materialization"),
    )
    op.create_table(
        "revision_group",
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(10000), nullable=False),
        sa.Column("description", sa.String(10000), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            ["content_revision.id"],
            name="fk_revision_group_revision_id_content_revision",
        ),
        sa.PrimaryKeyConstraint("revision_id", "id", name="pk_revision_group"),
        sa.UniqueConstraint(
            "revision_id", "ordinal", name="uq_revision_group_revision_id"
        ),
    )
    op.create_table(
        "revision_entry",
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("group_id", sa.String(64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("hangul", sa.String(10000), nullable=False),
        sa.Column("roman", sa.String(10000), nullable=False),
        sa.Column("gloss", sa.String(10000), nullable=False),
        sa.Column("added", sa.String(10), nullable=False),
        sa.Column("unconfirmed", sa.Boolean(), nullable=True),
        sa.Column("notes_breakdown", sa.String(10000), nullable=True),
        sa.Column("notes_tone", sa.String(10000), nullable=True),
        sa.Column("notes_extra", sa.String(10000), nullable=True),
        sa.Column("related_present", sa.Boolean(), nullable=False),
        sa.Column("confusable_present", sa.Boolean(), nullable=False),
        sa.Column("normalized_hangul", sa.Text(), nullable=False),
        sa.Column("normalized_roman", sa.Text(), nullable=False),
        sa.Column("normalized_gloss", sa.Text(), nullable=False),
        sa.Column("roman_utf16_length", sa.Integer(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint(
            "roman_utf16_length >= 0", name="roman_utf16_length_nonnegative"
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "group_id"],
            ["revision_group.revision_id", "revision_group.id"],
            name="fk_revision_entry_revision_id_revision_group",
        ),
        sa.PrimaryKeyConstraint("revision_id", "id", name="pk_revision_entry"),
        sa.UniqueConstraint(
            "revision_id", "ordinal", name="uq_revision_entry_revision_id"
        ),
    )
    op.create_index(
        "ix_revision_entry_revision_group",
        "revision_entry",
        ["revision_id", "group_id"],
    )
    op.create_table(
        "revision_alias",
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("entry_id", sa.String(64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("value", sa.String(10000), nullable=False),
        sa.Column("normalized_value", sa.Text(), nullable=False),
        sa.Column("utf16_length", sa.Integer(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint("utf16_length >= 0", name="utf16_length_nonnegative"),
        sa.ForeignKeyConstraint(
            ["revision_id", "entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
            name="fk_revision_alias_revision_id_revision_entry",
        ),
        sa.PrimaryKeyConstraint(
            "revision_id", "entry_id", "ordinal", name="pk_revision_alias"
        ),
    )
    op.create_table(
        "revision_usage",
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("entry_id", sa.String(64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(10000), nullable=False),
        sa.Column("translation", sa.String(10000), nullable=False),
        sa.Column("example", sa.String(10000), nullable=False),
        sa.Column("aside", sa.String(10000), nullable=True),
        sa.Column("normalized_label", sa.Text(), nullable=False),
        sa.Column("normalized_translation", sa.Text(), nullable=False),
        sa.Column("normalized_example", sa.Text(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.ForeignKeyConstraint(
            ["revision_id", "entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
            name="fk_revision_usage_revision_id_revision_entry",
        ),
        sa.PrimaryKeyConstraint(
            "revision_id", "entry_id", "ordinal", name="pk_revision_usage"
        ),
    )
    op.create_table(
        "revision_reference",
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("entry_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("target_entry_id", sa.String(64), nullable=False),
        sa.CheckConstraint("kind IN ('related', 'confusable')", name="kind_allowed"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.ForeignKeyConstraint(
            ["revision_id", "entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
            name="fk_revision_reference_source_entry",
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "target_entry_id"],
            ["revision_entry.revision_id", "revision_entry.id"],
            name="fk_revision_reference_target_entry",
        ),
        sa.PrimaryKeyConstraint(
            "revision_id", "entry_id", "kind", "ordinal", name="pk_revision_reference"
        ),
    )
    op.create_index(
        "ix_revision_reference_revision_target",
        "revision_reference",
        ["revision_id", "target_entry_id"],
    )


def downgrade() -> None:
    """Remove derived rows while retaining publication history and its head."""
    op.drop_index(
        "ix_revision_reference_revision_target", table_name="revision_reference"
    )
    op.drop_table("revision_reference")
    op.drop_table("revision_usage")
    op.drop_table("revision_alias")
    op.drop_index("ix_revision_entry_revision_group", table_name="revision_entry")
    op.drop_table("revision_entry")
    op.drop_table("revision_group")
    op.drop_table("revision_materialization")
