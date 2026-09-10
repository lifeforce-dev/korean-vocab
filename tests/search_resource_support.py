"""Classify rows fetched by search queries from selected ORM columns."""

from sqlalchemy.sql import Select
from sqlalchemy.sql.schema import Column

from k_recall.models import (
    RevisionAlias,
    RevisionEntry,
    RevisionReference,
    RevisionUsage,
)

__all__ = ["FETCHED_RESOURCES", "selected_search_resources"]

FETCHED_RESOURCES = (
    "identity",
    "display_parent",
    "alias",
    "usage",
    "reference",
    "reference_label",
)


def selected_search_resources(context: object) -> frozenset[str]:
    """Return fetched search resources identified by top-level ORM columns."""
    compiled = getattr(context, "compiled", None)
    selected = compiled.statement if compiled is not None else None
    if not isinstance(selected, Select):
        return frozenset()
    columns = {
        (column.table.name, column.key)
        for column in selected.selected_columns
        if isinstance(column, Column)
    }
    entry_id = (RevisionEntry.__tablename__, "id")
    is_display_parent = (RevisionEntry.__tablename__, "gloss") in columns
    reference_source_columns = {
        (RevisionReference.__tablename__, "entry_id"),
        (RevisionReference.__tablename__, "kind"),
    }
    label_columns = {
        entry_id,
        (RevisionEntry.__tablename__, "hangul"),
        (RevisionEntry.__tablename__, "roman"),
    }
    has_reference_labels = label_columns <= columns and not is_display_parent
    has_references = reference_source_columns <= columns and (
        (RevisionReference.__tablename__, "target_entry_id") in columns
        or has_reference_labels
    )

    resources: set[str] = set()
    if is_display_parent:
        resources.add("display_parent")
    elif entry_id in columns and not has_reference_labels:
        resources.add("identity")
    if (RevisionAlias.__tablename__, "value") in columns:
        resources.add("alias")
    if (RevisionUsage.__tablename__, "label") in columns:
        resources.add("usage")
    if has_references:
        resources.add("reference")
    if has_reference_labels:
        resources.add("reference_label")
    return frozenset(resources)
