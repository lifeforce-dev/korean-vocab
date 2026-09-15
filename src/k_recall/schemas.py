"""Strict schema and reference validation for corpus documents."""

from datetime import date, datetime
from typing import Annotated, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

__all__ = [
    "CorpusDocument",
    "CorpusResponse",
    "Entry",
    "Group",
    "HealthResponse",
    "Notes",
    "PublicationRequest",
    "PublicationSummary",
    "RestoreRequest",
    "RevisionHistory",
    "RevisionMetadata",
    "RevisionResponse",
    "Usage",
]

MAX_TEXT_LENGTH = 10_000
MAX_NESTED_ITEMS = 100
MAX_REVISION = 2_147_483_647
NO_NUL = StringConstraints(pattern=r"^[^\x00]*$")

type RevisionId = Annotated[int, Field(gt=0, le=MAX_REVISION)]
type PublicationMessage = Annotated[str, Field(max_length=500), NO_NUL]

type Identifier = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_-]*$",
        strict=True,
    ),
]
type Text = Annotated[
    str, StringConstraints(max_length=MAX_TEXT_LENGTH, strict=True), NO_NUL
]
type RequiredText = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_TEXT_LENGTH, strict=True),
    NO_NUL,
]
type RequiredTextList = Annotated[
    list[RequiredText], Field(min_length=1, max_length=MAX_NESTED_ITEMS)
]
type ReferenceList = Annotated[list[Identifier], Field(max_length=MAX_NESTED_ITEMS)]


class StrictModel(BaseModel):
    """Apply the corpus no-coercion and no-extra-fields contract."""

    model_config = ConfigDict(extra="forbid", strict=True)


def _reject_explicit_nulls(value: object, optional_fields: frozenset[str]) -> object:
    if isinstance(value, dict):
        fields = cast("dict[str, object]", value)
        null_fields = optional_fields.intersection(
            key for key, field_value in fields.items() if field_value is None
        )
        if null_fields:
            names = ", ".join(sorted(null_fields))
            raise ValueError(f"optional fields cannot be null: {names}")
        return fields
    return value


class Group(StrictModel):
    """Describe one ordered corpus group."""

    id: Identifier
    name: RequiredText
    description: RequiredText


class Usage(StrictModel):
    """Describe one distinct use of an entry."""

    label: RequiredText
    example: RequiredText
    translation: RequiredText
    aside: Text | None = None
    focus: RequiredTextList | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_null_optional_fields(cls, value: object) -> object:
        """Reject explicit null while retaining omission information."""
        return _reject_explicit_nulls(value, frozenset({"aside", "focus"}))

    @model_validator(mode="after")
    def validate_focus(self) -> Self:
        """Require selected word forms to occur in the unchanged example text."""
        if self.focus is not None and any(
            not form.strip() or form not in self.example for form in self.focus
        ):
            raise ValueError("each focus form must be nonblank and occur in example")
        return self


class Notes(StrictModel):
    """Store optional explanatory text and entry references."""

    breakdown: Text | None = None
    tone: Text | None = None
    related: ReferenceList | None = None
    confusable: ReferenceList | None = None
    extra: Text | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_null_optional_fields(cls, value: object) -> object:
        """Reject explicit null while retaining omission information."""
        return _reject_explicit_nulls(
            value,
            frozenset({"breakdown", "tone", "related", "confusable", "extra"}),
        )


class Entry(StrictModel):
    """Describe one searchable Korean phrasebook entry."""

    id: Identifier
    hangul: RequiredText
    roman: RequiredText
    heardAs: RequiredTextList
    gloss: RequiredText
    group: Identifier
    usages: Annotated[list[Usage], Field(min_length=1, max_length=MAX_NESTED_ITEMS)]
    notes: Notes
    added: str
    unconfirmed: bool | None = None
    tags: Annotated[list[RequiredText], Field(max_length=MAX_NESTED_ITEMS)] | None = (
        None
    )

    @model_validator(mode="before")
    @classmethod
    def reject_null_optional_fields(cls, value: object) -> object:
        """Reject explicit null while retaining omission information."""
        return _reject_explicit_nulls(value, frozenset({"unconfirmed", "tags"}))

    @field_validator("tags")
    @classmethod
    def require_nonblank_tags(cls, value: list[str] | None) -> list[str] | None:
        """Reject topic labels that would render as blank."""
        if value is not None and any(not tag.strip() for tag in value):
            raise ValueError("tags must contain nonblank text")
        return value

    @model_validator(mode="after")
    def validate_added_date(self) -> Self:
        try:
            parsed = date.fromisoformat(self.added)
        except ValueError as error:
            raise ValueError("added must be a real YYYY-MM-DD date") from error
        if parsed.isoformat() != self.added:
            raise ValueError("added must use YYYY-MM-DD format")
        return self


class CorpusDocument(StrictModel):
    """Validate one complete, ordered corpus and all internal references."""

    schema_version: Literal[1]
    groups: Annotated[list[Group], Field(min_length=1, max_length=100)]
    entries: Annotated[list[Entry], Field(min_length=1, max_length=10_000)]

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_schema_version(cls, value: object) -> object:
        """Reject non-integers before Literal applies numeric equality."""
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("schema_version must be the integer 1")
        return value

    @model_validator(mode="after")
    def validate_references(self) -> Self:
        group_ids = [group.id for group in self.groups]
        duplicate_group_ids = _duplicates(group_ids)
        if duplicate_group_ids:
            raise ValueError(
                f"duplicate group id: {', '.join(sorted(duplicate_group_ids))}"
            )

        entry_ids = [entry.id for entry in self.entries]
        duplicate_entry_ids = _duplicates(entry_ids)
        if duplicate_entry_ids:
            raise ValueError(
                f"duplicate entry id: {', '.join(sorted(duplicate_entry_ids))}"
            )

        known_groups = set(group_ids)
        known_entries = set(entry_ids)
        for entry in self.entries:
            if entry.group not in known_groups:
                raise ValueError(
                    f"entry '{entry.id}' references unknown group '{entry.group}'"
                )
            reference_fields = (
                ("related", entry.notes.related or []),
                ("confusable", entry.notes.confusable or []),
            )
            for field_name, references in reference_fields:
                if entry.id in references:
                    raise ValueError(
                        f"entry '{entry.id}' field notes.{field_name} references itself"
                    )
                unknown = sorted(set(references).difference(known_entries))
                if unknown:
                    raise ValueError(
                        f"entry '{entry.id}' field notes.{field_name} references "
                        f"unknown entry '{unknown[0]}'"
                    )
        return self


class CorpusResponse(StrictModel):
    """Return the current published revision and validated corpus."""

    revision: int = Field(gt=0)
    corpus: CorpusDocument


class HealthResponse(StrictModel):
    """Return database and migration readiness."""

    status: Literal["ok"] = "ok"


class PublicationRequest(StrictModel):
    """Require the editor's base revision and explicit deletion permission."""

    expected_revision: RevisionId
    corpus: CorpusDocument
    message: PublicationMessage
    allow_deletions: bool = False


class RestoreRequest(StrictModel):
    """Select historical content to publish against the current head."""

    expected_revision: RevisionId
    revision: RevisionId
    message: PublicationMessage


class PublicationSummary(StrictModel):
    """Count group and entry changes by stable ID."""

    revision: RevisionId
    added: int = Field(ge=0)
    updated: int = Field(ge=0)
    deleted: int = Field(ge=0)
    unchanged: bool


class RevisionMetadata(StrictModel):
    """Describe one immutable revision for owner inspection."""

    model_config = ConfigDict(extra="forbid", strict=True, from_attributes=True)

    revision: RevisionId
    schema_version: int
    message: PublicationMessage
    created_at: datetime
    restored_from_id: RevisionId | None


class RevisionResponse(RevisionMetadata):
    """Return historical JSON even when its schema is no longer supported."""

    corpus: dict[str, object]


class RevisionHistory(StrictModel):
    """Return a bounded page of newest-first revision metadata."""

    revisions: list[RevisionMetadata]


def _duplicates(values: list[str]) -> set[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return duplicates
