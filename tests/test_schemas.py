"""Behavior tests for strict whole-corpus validation."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, cast

import pytest
from pydantic import ValidationError

from k_recall.schemas import (
    CorpusDocument,
    Entry,
    PublicationRequest,
    RestoreRequest,
    Usage,
)

if TYPE_CHECKING:
    from collections.abc import Callable

type JsonObject = dict[str, object]
type Mutation = Callable[[JsonObject], None]

TEXT_PATHS: tuple[tuple[str | int, ...], ...] = (
    ("groups", 0, "name"),
    ("groups", 0, "description"),
    ("entries", 0, "hangul"),
    ("entries", 0, "roman"),
    ("entries", 0, "gloss"),
    ("entries", 0, "heardAs", 0),
    ("entries", 0, "usages", 0, "label"),
    ("entries", 0, "usages", 0, "example"),
    ("entries", 0, "usages", 0, "translation"),
    ("entries", 0, "usages", 0, "aside"),
    ("entries", 0, "notes", "breakdown"),
    ("entries", 0, "notes", "tone"),
    ("entries", 0, "notes", "extra"),
)


@pytest.mark.parametrize("focus", [None, [], [""], [" "], ["missing"], ["\x00"]])
def test_example_focus_rejects_selections_that_cannot_identify_a_word(
    focus: object,
) -> None:
    with pytest.raises(ValidationError):
        Usage.model_validate(
            {
                "label": "reply",
                "example": "right right",
                "translation": "yes",
                "focus": focus,
            }
        )


def _set_text(value: object, path: tuple[str | int, ...], text: str) -> None:
    parent: object = value
    for part in path[:-1]:
        if isinstance(part, int):
            parent = cast("list[object]", parent)[part]
        else:
            parent = cast("JsonObject", parent)[part]
    key = path[-1]
    if isinstance(key, int):
        cast("list[object]", parent)[key] = text
    else:
        cast("JsonObject", parent)[key] = text


@pytest.mark.parametrize("path", TEXT_PATHS)
def test_corpus_text_rejects_nul_at_the_field(
    seed_value: JsonObject, path: tuple[str | int, ...]
) -> None:
    value = deepcopy(seed_value)
    _set_text(value, path, "before\n\x00after\n")

    with pytest.raises(ValidationError) as caught:
        CorpusDocument.model_validate(value)

    assert [error["loc"] for error in caught.value.errors()] == [path]


def test_corpus_text_preserves_non_nul_characters(seed_value: JsonObject) -> None:
    value = deepcopy(seed_value)
    for path in TEXT_PATHS:
        _set_text(value, path, " \ud55c\uae00\t\r\n\x01\x1f\x7f e\u0301 \n")

    corpus = CorpusDocument.model_validate(value)

    assert corpus.model_dump(mode="json", exclude_unset=True) == value


@pytest.mark.parametrize("request_type", [PublicationRequest, RestoreRequest])
@pytest.mark.parametrize("message", ["\x00", "before\x00after", "after\n\x00"])
def test_revision_messages_reject_nul(
    seed_value: JsonObject,
    request_type: type[PublicationRequest] | type[RestoreRequest],
    message: str,
) -> None:
    payload: JsonObject = {"expected_revision": 1, "message": message}
    payload.update(
        {"corpus": seed_value}
        if request_type is PublicationRequest
        else {"revision": 1}
    )

    with pytest.raises(ValidationError) as caught:
        request_type.model_validate(payload)

    assert [error["loc"] for error in caught.value.errors()] == [("message",)]


@pytest.mark.parametrize("request_type", [PublicationRequest, RestoreRequest])
@pytest.mark.parametrize("message", ["", " \ud55c\uae00\n\t\x01\x1f\x7f ", "m" * 500])
def test_revision_messages_preserve_valid_values(
    seed_value: JsonObject,
    request_type: type[PublicationRequest] | type[RestoreRequest],
    message: str,
) -> None:
    payload: JsonObject = {"expected_revision": 1, "message": message}
    payload.update(
        {"corpus": seed_value}
        if request_type is PublicationRequest
        else {"revision": 1}
    )

    result = request_type.model_validate(payload)

    assert result.model_dump(mode="json", exclude_unset=True) == payload


def _entries(value: JsonObject) -> list[JsonObject]:
    return cast("list[JsonObject]", value["entries"])


def _first_entry(value: JsonObject) -> JsonObject:
    return _entries(value)[0]


def _notes(entry: JsonObject) -> JsonObject:
    return cast("JsonObject", entry["notes"])


def _usages(entry: JsonObject) -> list[JsonObject]:
    return cast("list[JsonObject]", entry["usages"])


def _set_boolean_schema(value: JsonObject) -> None:
    value["schema_version"] = True


def _set_float_schema(value: JsonObject) -> None:
    value["schema_version"] = 1.0


def _set_string_schema(value: JsonObject) -> None:
    value["schema_version"] = "1"


def _set_invalid_date(value: JsonObject) -> None:
    _first_entry(value)["added"] = "2026-02-30"


def _set_unknown_group(value: JsonObject) -> None:
    _first_entry(value)["group"] = "missing"


def _duplicate_entry(value: JsonObject) -> None:
    _entries(value).append(deepcopy(_first_entry(value)))


def _duplicate_group(value: JsonObject) -> None:
    groups = cast("list[JsonObject]", value["groups"])
    groups.append(deepcopy(groups[0]))


def _set_self_reference(value: JsonObject) -> None:
    entry = _first_entry(value)
    _notes(entry)["related"] = [entry["id"]]


def _set_dangling_reference(value: JsonObject) -> None:
    _notes(_first_entry(value))["confusable"] = ["missing-entry"]


def _set_empty_heard_as(value: JsonObject) -> None:
    _first_entry(value)["heardAs"] = [""]


def _set_wrong_display_type(value: JsonObject) -> None:
    _first_entry(value)["hangul"] = 3


def _set_unknown_field(value: JsonObject) -> None:
    _first_entry(value)["unknown"] = "rejected"


def _set_null_unconfirmed(value: JsonObject) -> None:
    _first_entry(value)["unconfirmed"] = None


def _set_null_tags(value: JsonObject) -> None:
    _first_entry(value)["tags"] = None


def _set_null_tone(value: JsonObject) -> None:
    _notes(_first_entry(value))["tone"] = None


def _set_null_aside(value: JsonObject) -> None:
    _usages(_first_entry(value))[0]["aside"] = None


def test_seed_has_preserved_shape_and_order(seed_value: JsonObject) -> None:
    corpus = CorpusDocument.model_validate(seed_value)

    assert len(corpus.groups) == 7
    assert len(corpus.entries) == 18
    assert [group.id for group in corpus.groups] == [
        "connectors",
        "reactions",
        "attention",
        "address",
        "pronouns",
        "adverbs",
        "slang",
    ]
    assert corpus.model_dump(mode="json", exclude_unset=True) == seed_value


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (_set_boolean_schema, "integer 1"),
        (_set_float_schema, "integer 1"),
        (_set_string_schema, "integer 1"),
        (_set_invalid_date, "real YYYY-MM-DD"),
        (_set_unknown_group, "unknown group"),
        (_duplicate_entry, "duplicate entry id"),
        (_duplicate_group, "duplicate group id"),
        (_set_self_reference, "references itself"),
        (_set_dangling_reference, "unknown entry"),
        (_set_empty_heard_as, "string_too_short"),
        (_set_wrong_display_type, "string_type"),
        (_set_unknown_field, "extra_forbidden"),
    ],
)
def test_invalid_documents_are_rejected(
    seed_value: JsonObject, mutation: Mutation, message: str
) -> None:
    value = deepcopy(seed_value)
    mutation(value)

    with pytest.raises(ValidationError, match=message):
        CorpusDocument.model_validate(value)


def test_optional_fields_preserve_omission_false_and_empty_values(
    seed_value: JsonObject,
) -> None:
    value = deepcopy(seed_value)
    first_entry = _first_entry(value)
    first_entry["unconfirmed"] = False
    first_entry["tags"] = []
    _notes(first_entry)["confusable"] = []
    _usages(first_entry)[0]["aside"] = ""

    result = cast(
        "JsonObject",
        CorpusDocument.model_validate(value).model_dump(
            mode="json", exclude_unset=True
        ),
    )

    assert result == value
    assert "unconfirmed" not in _entries(result)[1]


@pytest.mark.parametrize(
    "mutation",
    [_set_null_unconfirmed, _set_null_tags, _set_null_tone, _set_null_aside],
)
def test_optional_fields_reject_explicit_null(
    seed_value: JsonObject, mutation: Mutation
) -> None:
    value = deepcopy(seed_value)
    mutation(value)

    with pytest.raises(ValidationError, match="cannot be null"):
        CorpusDocument.model_validate(value)


@pytest.mark.parametrize("tag", [" ", "\t\n", "\u3000"])
def test_tags_reject_labels_that_would_display_as_blank(
    seed_value: JsonObject, tag: str
) -> None:
    value = {**_first_entry(seed_value), "tags": [tag]}

    with pytest.raises(ValidationError, match="nonblank text"):
        Entry.model_validate(value)
