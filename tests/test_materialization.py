"""PostgreSQL integrity, source preservation, and atomic revision derivation."""

import pytest
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from k_recall.database import DatabaseResources
from k_recall.materialization import MaterializationError, materialize_revision
from k_recall.models import (
    Base,
    ContentRevision,
    PublishedState,
    RevisionEntry,
    RevisionGroup,
    RevisionMaterialization,
)
from k_recall.publishing import publish_corpus
from k_recall.repository import add_revision
from k_recall.schemas import MAX_TEXT_LENGTH, CorpusDocument, PublicationRequest
from k_recall.service import seed_initial_corpus

DERIVED_TABLES = (
    "revision_materialization",
    "revision_group",
    "revision_entry",
    "revision_alias",
    "revision_usage",
    "revision_reference",
)


async def read_materialized_rows(
    session: AsyncSession,
) -> dict[str, list[dict[str, object]]]:
    """Read all derived values to detect durable changes after rejected writes."""
    rows: dict[str, list[dict[str, object]]] = {}
    for name in DERIVED_TABLES:
        table = Base.metadata.tables[name]
        result = await session.execute(
            select(table).order_by(*table.primary_key.columns)
        )
        rows[name] = [dict(row) for row in result.mappings()]
    return rows


async def assert_materialized_revision(
    session: AsyncSession, revision_id: int, corpus: CorpusDocument
) -> None:
    """Check durable source JSON, completion totals, and every derived row count."""
    source = await session.get(ContentRevision, revision_id)
    assert source is not None
    assert source.corpus == corpus.model_dump(mode="json", exclude_unset=True)
    completion = await session.get(RevisionMaterialization, revision_id)
    assert completion is not None
    assert completion.format_version == 1
    counts = (
        len(corpus.groups),
        len(corpus.entries),
        sum(len(entry.heardAs) for entry in corpus.entries),
        sum(len(entry.usages) for entry in corpus.entries),
        sum(
            len(entry.notes.related or []) + len(entry.notes.confusable or [])
            for entry in corpus.entries
        ),
    )
    assert (
        completion.group_count,
        completion.entry_count,
        completion.alias_count,
        completion.usage_count,
        completion.reference_count,
    ) == counts
    for name, expected in zip(DERIVED_TABLES[1:], counts, strict=True):
        table = Base.metadata.tables[name]
        assert (
            await session.scalar(
                select(func.count())
                .select_from(table)
                .where(table.c.revision_id == revision_id)
            )
            == expected
        )


@pytest.fixture
def materialization_document() -> CorpusDocument:
    return CorpusDocument.model_validate(
        {
            "schema_version": 1,
            "groups": [
                {"id": "first", "name": " First ", "description": "First description"},
                {
                    "id": "second",
                    "name": "Second",
                    "description": " Second description ",
                },
            ],
            "entries": [
                {
                    "id": "source",
                    "group": "second",
                    "hangul": "\uac01",
                    "roman": " A-\U0001f600\u0130 ",
                    "gloss": "Mixed CASE",
                    "heardAs": [" A-\U0001f600\u0130 ", " A-\U0001f600\u0130 ", " -' "],
                    "usages": [
                        {
                            "label": "One-Use",
                            "translation": "*HELLO*",
                            "example": "\uac01",
                            "aside": "",
                        },
                        {"label": "Two", "translation": "Next", "example": "After"},
                    ],
                    "notes": {
                        "related": ["target", "target"],
                        "confusable": ["target"],
                        "tone": "",
                        "extra": " Extra ",
                    },
                    "unconfirmed": False,
                    "added": "0001-01-01",
                },
                {
                    "id": "target",
                    "group": "first",
                    "hangul": "Target",
                    "roman": " -' ",
                    "gloss": "Target",
                    "heardAs": ["Target"],
                    "usages": [
                        {"label": "Use", "translation": "Meaning", "example": "Example"}
                    ],
                    "notes": {},
                    "added": "9999-12-31",
                },
                {
                    "id": "empty",
                    "group": "second",
                    "hangul": "Empty",
                    "roman": "Empty",
                    "gloss": "Empty",
                    "heardAs": ["Empty"],
                    "usages": [
                        {
                            "label": "Use",
                            "translation": "Meaning",
                            "example": "Example",
                            "aside": " Aside ",
                        }
                    ],
                    "notes": {"related": [], "confusable": [], "breakdown": ""},
                    "unconfirmed": True,
                    "added": "2026-09-09",
                },
            ],
        }
    )


@pytest.mark.parametrize("existing", ["partial", "complete"])
async def test_existing_rows_fail_without_repair_or_new_completion(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
    existing: str,
) -> None:
    corpus = materialization_document
    async with database_resources.session() as session, session.begin():
        revision = await add_revision(
            session,
            schema_version=1,
            corpus=corpus.model_dump(exclude_unset=True),
            message="Existing rows",
        )
        if existing == "complete":
            await materialize_revision(session, revision.id, corpus)
        else:
            session.add(
                RevisionGroup(
                    revision_id=revision.id,
                    id=corpus.groups[0].id,
                    ordinal=0,
                    name="Partial",
                    description="Preserve me",
                )
            )
    async with database_resources.session() as observer:
        before = await read_materialized_rows(observer)
    with pytest.raises(MaterializationError):
        async with database_resources.session() as session, session.begin():
            await materialize_revision(session, revision.id, corpus)
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == before
        state = await observer.get(PublishedState, 1)
        assert state is not None and state.revision_id is None


@pytest.mark.parametrize("table_name", DERIVED_TABLES[1:])
async def test_duplicate_ordinals_are_rejected(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
    table_name: str,
) -> None:
    await seed_initial_corpus(
        database_resources.session_factory, materialization_document
    )
    table = Base.metadata.tables[table_name]
    async with database_resources.session() as observer:
        before = await read_materialized_rows(observer)
    row = dict(before[table_name][0])
    if table_name in {"revision_group", "revision_entry"}:
        row["id"] = "different-id"
    with pytest.raises(IntegrityError):
        async with database_resources.session() as session, session.begin():
            await session.execute(insert(table), row)
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == before


@pytest.mark.parametrize(
    ("table_name", "column", "value"),
    [
        ("revision_materialization", "format_version", 0),
        *(
            ("revision_materialization", f"{kind}_count", -1)
            for kind in ("group", "entry", "alias", "usage", "reference")
        ),
        *((name, "ordinal", -1) for name in DERIVED_TABLES[1:]),
        ("revision_entry", "roman_utf16_length", -1),
        ("revision_alias", "utf16_length", -1),
        ("revision_reference", "kind", "unknown"),
    ],
)
async def test_invalid_counts_lengths_ordinals_and_kinds_are_rejected(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
    table_name: str,
    column: str,
    value: object,
) -> None:
    await seed_initial_corpus(
        database_resources.session_factory, materialization_document
    )
    table = Base.metadata.tables[table_name]
    async with database_resources.session() as observer:
        before = await read_materialized_rows(observer)
    with pytest.raises(IntegrityError):
        async with database_resources.session() as session, session.begin():
            row = before[table_name][0]
            await session.execute(
                update(table)
                .where(*(key == row[key.name] for key in table.primary_key.columns))
                .values({column: value})
            )
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == before


@pytest.mark.parametrize(
    ("table_name", "column", "value"),
    [
        ("revision_entry", "group_id", "first"),
        ("revision_alias", "entry_id", "target"),
        ("revision_usage", "entry_id", "target"),
        ("revision_reference", "entry_id", "target"),
        ("revision_reference", "target_entry_id", "target"),
    ],
)
async def test_group_and_child_links_cannot_use_another_revisions_rows(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
    table_name: str,
    column: str,
    value: str,
) -> None:
    original = await seed_initial_corpus(
        database_resources.session_factory, materialization_document
    )
    changed = materialization_document.model_dump(exclude_unset=True)
    changed["groups"] = [changed["groups"][1]]
    changed["entries"] = [changed["entries"][0]]
    changed["entries"][0]["notes"] = {}
    current = CorpusDocument.model_validate(changed)
    async with database_resources.session() as session:
        published = await publish_corpus(
            session,
            PublicationRequest(
                expected_revision=original.revision,
                corpus=current,
                message="Remove target",
                allow_deletions=True,
            ),
        )
    async with database_resources.session() as observer:
        before = await read_materialized_rows(observer)
    table = Base.metadata.tables[table_name]
    with pytest.raises(IntegrityError):
        async with database_resources.session() as session, session.begin():
            if table_name == "revision_reference":
                row = {
                    "revision_id": published.revision,
                    "entry_id": "source",
                    "kind": "related",
                    "ordinal": 0,
                    "target_entry_id": "source",
                    column: value,
                }
                await session.execute(insert(table), row)
            else:
                await session.execute(
                    update(table)
                    .where(table.c.revision_id == published.revision)
                    .values({column: value})
                )
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == before


async def test_revision_deletion_does_not_cascade_to_derived_history(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
) -> None:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, materialization_document
    )
    with pytest.raises(IntegrityError):
        async with database_resources.session() as session, session.begin():
            await session.execute(update(PublishedState).values(revision_id=None))
            await session.execute(
                delete(ContentRevision).where(ContentRevision.id == seeded.revision)
            )
    async with database_resources.session() as observer:
        state = await observer.get(PublishedState, 1)
        assert state is not None and state.revision_id == seeded.revision
        await assert_materialized_revision(
            observer, seeded.revision, materialization_document
        )


async def test_materialization_preserves_source_order_optional_values_and_forward_links(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
) -> None:
    corpus = materialization_document
    async with database_resources.session() as session, session.begin():
        revision = await add_revision(
            session,
            schema_version=1,
            corpus=corpus.model_dump(exclude_unset=True),
            message="Materialize only",
        )
        await materialize_revision(session, revision.id, corpus)
        await assert_materialized_revision(session, revision.id, corpus)
        async with database_resources.session() as observer:
            assert await observer.get(ContentRevision, revision.id) is None
            assert all(
                not rows for rows in (await read_materialized_rows(observer)).values()
            )
    async with database_resources.session() as observer:
        await assert_materialized_revision(observer, revision.id, corpus)
        stored = await read_materialized_rows(observer)
        state = await observer.get(PublishedState, 1)
        assert state is not None and state.revision_id is None
    groups = sorted(stored["revision_group"], key=lambda row: int(str(row["ordinal"])))
    assert [
        {key: row[key] for key in ("id", "name", "description")} for row in groups
    ] == [group.model_dump() for group in corpus.groups]
    entries = sorted(stored["revision_entry"], key=lambda row: int(str(row["ordinal"])))
    assert [(row["id"], row["group_id"], row["ordinal"]) for row in entries] == [
        ("source", "second", 0),
        ("target", "first", 1),
        ("empty", "second", 2),
    ]
    for row, entry in zip(entries, corpus.entries, strict=True):
        assert [
            row[key] for key in ("hangul", "roman", "gloss", "added", "unconfirmed")
        ] == [entry.hangul, entry.roman, entry.gloss, entry.added, entry.unconfirmed]
        assert [row[f"notes_{key}"] for key in ("breakdown", "tone", "extra")] == [
            entry.notes.breakdown,
            entry.notes.tone,
            entry.notes.extra,
        ]
        aliases = [
            alias for alias in stored["revision_alias"] if alias["entry_id"] == entry.id
        ]
        assert [alias["value"] for alias in aliases] == entry.heardAs
        usages = [
            usage for usage in stored["revision_usage"] if usage["entry_id"] == entry.id
        ]
        assert [
            {
                key: usage[key]
                for key in ("label", "translation", "example", "aside", "focus")
                if usage[key] is not None
            }
            for usage in usages
        ] == [usage.model_dump(exclude_unset=True) for usage in entry.usages]
        for kind in ("related", "confusable"):
            targets = [
                reference["target_entry_id"]
                for reference in stored["revision_reference"]
                if reference["entry_id"] == entry.id and reference["kind"] == kind
            ]
            assert targets == (getattr(entry.notes, kind) or [])
    assert [(row["related_present"], row["confusable_present"]) for row in entries] == [
        (True, True),
        (False, False),
        (True, True),
    ]
    source = entries[0]
    assert source["normalized_hangul"] == "\u3131\u314f\u3131"
    assert source["normalized_roman"] == "a\U0001f600i\u0307"
    assert source["roman_utf16_length"] == 5
    assert source["normalized_gloss"] == "mixedcase"
    assert entries[1]["normalized_roman"] == ""
    assert entries[1]["roman_utf16_length"] == 0
    aliases = [row for row in stored["revision_alias"] if row["entry_id"] == "source"]
    assert [(row["normalized_value"], row["utf16_length"]) for row in aliases] == [
        ("a\U0001f600i\u0307", 5),
        ("a\U0001f600i\u0307", 5),
        ("", 0),
    ]
    usage = next(
        row
        for row in stored["revision_usage"]
        if row["entry_id"] == "source" and row["ordinal"] == 0
    )
    assert [
        usage[f"normalized_{key}"] for key in ("label", "translation", "example")
    ] == ["oneuse", "*hello*", "\u3131\u314f\u3131"]


async def test_maximum_display_values_can_expand_without_text_indexes(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
) -> None:
    value = materialization_document.model_dump(exclude_unset=True)
    entry = value["entries"][0]
    entry["hangul"] = "\uac01" * MAX_TEXT_LENGTH
    entry["roman"] = "\u0130" * MAX_TEXT_LENGTH
    entry["gloss"] = "\uac01" * MAX_TEXT_LENGTH
    entry["heardAs"] = ["\U0001f600" * MAX_TEXT_LENGTH]
    entry["usages"][0].update(
        label=entry["hangul"], translation=entry["roman"], example=entry["gloss"]
    )
    corpus = CorpusDocument.model_validate(value)
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    async with database_resources.session() as observer:
        stored = await read_materialized_rows(observer)
        source = await observer.get(RevisionEntry, (seeded.revision, "source"))
        assert source is not None
        assert source.hangul == entry["hangul"]
        assert source.normalized_hangul == "\u3131\u314f\u3131" * MAX_TEXT_LENGTH
        assert source.normalized_gloss == source.normalized_hangul
        assert source.normalized_roman == "i\u0307" * MAX_TEXT_LENGTH
        assert source.roman_utf16_length == 2 * MAX_TEXT_LENGTH
        alias = next(
            row for row in stored["revision_alias"] if row["entry_id"] == "source"
        )
        assert alias["value"] == alias["normalized_value"] == entry["heardAs"][0]
        assert alias["utf16_length"] == 2 * MAX_TEXT_LENGTH
        usage = next(
            row
            for row in stored["revision_usage"]
            if row["entry_id"] == "source" and row["ordinal"] == 0
        )
        assert usage["normalized_label"] == source.normalized_hangul
        assert usage["normalized_translation"] == source.normalized_roman
        assert usage["normalized_example"] == source.normalized_gloss


async def test_maximum_entry_batch_and_nested_ordinals_survive_chunked_inserts(
    database_resources: DatabaseResources,
    materialization_document: CorpusDocument,
) -> None:
    value = materialization_document.model_dump(exclude_unset=True)
    template = dict(value["entries"][1], notes={})
    value["groups"] = [
        {"id": f"group-{ordinal}", "name": "Group", "description": "Description"}
        for ordinal in range(100)
    ]
    value["entries"] = [
        dict(template, id=f"e{ordinal:063d}", group=f"group-{ordinal % 100}")
        for ordinal in range(10_000)
    ]
    first = value["entries"][0]
    first["heardAs"] = first["heardAs"] * 100
    first["usages"] = first["usages"] * 100
    first["notes"] = {
        "related": [value["entries"][-1]["id"]] * 100,
        "confusable": [value["entries"][-1]["id"]] * 100,
    }
    corpus = CorpusDocument.model_validate(value)
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    async with database_resources.session() as observer:
        await assert_materialized_revision(observer, seeded.revision, corpus)
        last = await observer.get(
            RevisionEntry, (seeded.revision, corpus.entries[-1].id)
        )
        assert last is not None and last.ordinal == 9999
        for name in ("revision_alias", "revision_usage", "revision_reference"):
            table = Base.metadata.tables[name]
            rows = (
                (
                    await observer.execute(
                        select(table).where(
                            table.c.revision_id == seeded.revision,
                            table.c.entry_id == corpus.entries[0].id,
                        )
                    )
                )
                .mappings()
                .all()
            )
            assert {row["ordinal"] for row in rows} == set(range(100))
