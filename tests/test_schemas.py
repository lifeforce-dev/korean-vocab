"""Behavior tests for strict whole-corpus validation."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, cast

import pytest
from pydantic import ValidationError

from k_recall.schemas import CorpusDocument

if TYPE_CHECKING:
    from collections.abc import Callable

type JsonObject = dict[str, object]
type Mutation = Callable[[JsonObject], None]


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
    [_set_null_unconfirmed, _set_null_tone, _set_null_aside],
)
def test_optional_fields_reject_explicit_null(
    seed_value: JsonObject, mutation: Mutation
) -> None:
    value = deepcopy(seed_value)
    mutation(value)

    with pytest.raises(ValidationError, match="cannot be null"):
        CorpusDocument.model_validate(value)
