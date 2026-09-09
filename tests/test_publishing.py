"""Real PostgreSQL publication, validation, history, and restore contracts."""

import json
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient, Response

from k_recall.database import DatabaseResources
from k_recall.repository import add_revision
from k_recall.routers.publishing import MAX_BODY_BYTES
from k_recall.schemas import CorpusDocument
from tests.test_materialization import (
    assert_materialized_revision,
    read_materialized_rows,
)


@pytest.mark.parametrize("endpoint", ["validate", "publish"])
@pytest.mark.parametrize(
    "failure",
    [
        "unknown_group",
        "unknown_reference",
        "self_reference",
        "duplicate_id",
        "null_optional",
        "extra_secret",
        "coercion",
        "invalid_date",
        "large_text",
        "large_array",
        "schema_version",
        "message",
        "revision_zero",
        "revision_max",
        "revision_bool",
        "revision_string",
    ],
)
async def test_invalid_batches_leave_head_and_history_unchanged(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    endpoint: str,
    failure: str,
) -> None:
    corpus = seed_document.model_dump(exclude_unset=True)
    payload: dict[str, object] = {
        "expected_revision": seeded_revision,
        "corpus": corpus,
        "message": "test",
    }
    match failure:
        case "unknown_group":
            corpus["entries"][0]["group"] = "unavailable-secret-value"
        case "unknown_reference":
            corpus["entries"][0]["notes"]["related"] = ["unavailable-secret-value"]
        case "self_reference":
            corpus["entries"][0]["notes"]["confusable"] = [corpus["entries"][0]["id"]]
        case "duplicate_id":
            corpus["entries"][1]["id"] = corpus["entries"][0]["id"]
        case "null_optional":
            corpus["entries"][0]["unconfirmed"] = None
        case "extra_secret":
            corpus["entries"][0]["unavailable-secret-value"] = (
                "unavailable-secret-value"
            )
        case "coercion":
            corpus["entries"][0]["roman"] = 123
        case "invalid_date":
            corpus["entries"][0]["added"] = "2026-02-30"
        case "large_text":
            corpus["entries"][0]["gloss"] = "a" * 10001
        case "large_array":
            corpus["entries"][0]["heardAs"] = ["sound"] * 101
        case "schema_version":
            corpus["schema_version"] = 2
        case "message":
            payload["message"] = "a" * 501
        case "revision_zero":
            payload["expected_revision"] = 0
        case "revision_max":
            payload["expected_revision"] = 2**31
        case "revision_bool":
            payload["expected_revision"] = True
        case "revision_string":
            payload["expected_revision"] = str(seeded_revision)
        case _:
            pytest.fail("unknown invalid-batch fixture")
    response = await api_client.post(
        f"/api/publishing/{endpoint}", headers=owner_headers, json=payload
    )
    assert response.status_code == 422
    assert "unavailable-secret-value" not in response.text
    assert all(
        "input" not in detail and "ctx" not in detail and detail["loc"]
        for detail in response.json()["detail"]
    )
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )


@pytest.mark.parametrize("endpoint", ["validate", "publish"])
@pytest.mark.parametrize(
    ("field", "location"),
    [
        ("gloss", ["corpus", "entries", 0, "gloss"]),
        ("tone", ["corpus", "entries", 0, "notes", "tone"]),
        ("heardAs", ["corpus", "entries", 0, "heardAs", 0]),
        ("name", ["corpus", "groups", 0, "name"]),
        ("message", ["message"]),
    ],
)
async def test_nul_values_are_rejected_before_validate_or_publish(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    endpoint: str,
    field: str,
    location: list[str | int],
) -> None:
    corpus = seed_document.model_dump(exclude_unset=True)
    corpus["entries"][0]["gloss"] = "Changed valid corpus for a real insert"
    payload: dict[str, object] = {
        "expected_revision": seeded_revision,
        "corpus": corpus,
        "message": "test",
    }
    invalid_text = "nul-secret-value\x00"
    match field:
        case "gloss":
            corpus["entries"][0]["gloss"] = invalid_text
        case "tone":
            corpus["entries"][0]["notes"]["tone"] = invalid_text
        case "heardAs":
            corpus["entries"][0]["heardAs"][0] = invalid_text
        case "name":
            corpus["groups"][0]["name"] = invalid_text
        case "message":
            payload["message"] = invalid_text
        case _:
            pytest.fail("unknown NUL field fixture")
    history = await api_client.get("/api/publishing/revisions", headers=owner_headers)

    response = await api_client.post(
        f"/api/publishing/{endpoint}", headers=owner_headers, json=payload
    )

    _assert_sanitized_field_error(response, location, owner_token)
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )
    assert (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).json() == history.json()


@pytest.mark.parametrize("has_changed_content", [False, True])
async def test_restore_rejects_nul_message_before_noop_or_insert(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    has_changed_content: bool,
) -> None:
    current_revision = seeded_revision
    if has_changed_content:
        corpus = seed_document.model_dump(exclude_unset=True)
        corpus["entries"][0]["gloss"] = "Changed before restoring"
        changed = await api_client.post(
            "/api/publishing/publish",
            headers=owner_headers,
            json={
                "expected_revision": seeded_revision,
                "corpus": corpus,
                "message": "valid edit",
            },
        )
        assert changed.status_code == 201
        current_revision = changed.json()["revision"]
    current = await api_client.get("/api/corpus")
    history = await api_client.get("/api/publishing/revisions", headers=owner_headers)

    response = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": current_revision,
            "revision": seeded_revision,
            "message": "nul-secret-value\x00",
        },
    )

    _assert_sanitized_field_error(response, ["message"], owner_token)
    assert (await api_client.get("/api/corpus")).json() == current.json()
    assert (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).json() == history.json()


def _assert_sanitized_field_error(
    response: Response, location: list[str | int], owner_token: str
) -> None:
    assert response.status_code == 422
    details = response.json()["detail"]
    assert len(details) == 1
    assert details[0]["loc"] == location
    assert set(details[0]) == {"loc", "type", "msg"}
    assert "nul-secret-value" not in response.text
    assert owner_token not in response.text


@pytest.mark.parametrize("endpoint", ["validate", "publish", "restore"])
@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Type": "application/json", "Origin": "https://other.example"}, 403),
        ({"Content-Type": "application/json", "Origin": "null"}, 403),
    ],
)
async def test_media_and_origin_boundaries_prevent_writes(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    endpoint: str,
    headers: dict[str, str],
    status: int,
) -> None:
    response = await api_client.post(
        f"/api/publishing/{endpoint}", headers=owner_headers | headers, content=b"{}"
    )
    assert response.status_code == status
    assert "Access-Control-Allow-Origin" not in response.headers
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )


@pytest.mark.parametrize("content", [b"", b"{", b'{"corpus": \xff}', b"[]"])
async def test_malformed_json_returns_sanitized_422(
    api_client: AsyncClient, owner_headers: dict[str, str], content: bytes
) -> None:
    response = await api_client.post(
        "/api/publishing/publish",
        headers=owner_headers | {"Content-Type": "application/json"},
        content=content,
    )
    assert response.status_code == 422
    assert "input" not in response.text


@pytest.mark.parametrize("endpoint", ["validate", "publish", "restore"])
@pytest.mark.parametrize(
    "declared_length", [None, "1", str(MAX_BODY_BYTES + 1), "9" * 5000]
)
async def test_body_limit_stops_stream_before_unbounded_deserialization(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    endpoint: str,
    declared_length: str | None,
) -> None:
    chunks_read = 0

    async def oversized() -> AsyncIterator[bytes]:
        nonlocal chunks_read
        for _ in range(3):
            chunks_read += 1
            yield b" " * (MAX_BODY_BYTES // 2)
        pytest.fail("body reader continued past the limit")

    headers = owner_headers | {"Content-Type": "application/json"}
    if declared_length is not None:
        headers["Content-Length"] = declared_length
    response = await api_client.post(
        f"/api/publishing/{endpoint}", headers=headers, content=oversized()
    )
    assert response.status_code == 413
    assert chunks_read == (3 if declared_length in {None, "1"} else 0)
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )


async def test_exact_body_limit_and_max_message_are_accepted(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
) -> None:
    body = json.dumps(
        {
            "expected_revision": seeded_revision,
            "corpus": seed_document.model_dump(exclude_unset=True),
            "message": "a" * 500,
        }
    ).encode("ascii")
    body += b" " * (MAX_BODY_BYTES - len(body))
    response = await api_client.post(
        "/api/publishing/validate",
        headers=owner_headers
        | {"Content-Type": "Application/JSON; charset=utf-8", "Origin": "http://test"},
        content=body,
    )
    assert response.status_code == 200
    assert response.json()["unchanged"] is True
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )


async def test_publish_dry_run_counts_idempotence_stale_head_and_public_refresh(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    database_resources: DatabaseResources,
) -> None:
    async with database_resources.session() as observer:
        before = await read_materialized_rows(observer)
    corpus = seed_document.model_dump(exclude_unset=True)
    corpus["groups"].append(
        {"id": "new-group", "name": "New group", "description": "A new group"}
    )
    corpus["groups"][0]["description"] = " Updated group wording "
    entry = dict(corpus["entries"][0], id="new-entry", group="new-group", notes={})
    corpus["entries"].append(entry)
    corpus["entries"][0]["notes"]["related"] = ["new-entry"]
    corpus["entries"][0]["gloss"] = "  Exact owner wording  "
    payload = {
        "expected_revision": seeded_revision,
        "corpus": corpus,
        "message": "owner edit",
    }
    preview = await api_client.post(
        "/api/publishing/validate", headers=owner_headers, json=payload
    )
    assert preview.status_code == 200
    expected = {
        "revision": seeded_revision,
        "added": 2,
        "updated": 2,
        "deleted": 0,
        "unchanged": False,
    }
    assert preview.json() == expected
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == before
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )

    published = await api_client.post(
        "/api/publishing/publish", headers=owner_headers, json=payload
    )
    assert published.status_code == 201
    new_revision = published.json()["revision"]
    async with database_resources.session() as observer:
        await assert_materialized_revision(
            observer, new_revision, CorpusDocument.model_validate(corpus)
        )
        after_publish = await read_materialized_rows(observer)
    assert published.json() == expected | {"revision": new_revision}
    assert (await api_client.get("/api/corpus")).json() == {
        "revision": new_revision,
        "corpus": corpus,
    }
    assert "Exact owner wording" in (await api_client.get("/")).text
    assert (
        "Exact owner wording"
        in (await api_client.get("/", headers={"HX-Request": "true"})).text
    )

    for endpoint in ("validate", "publish"):
        stale = await api_client.post(
            f"/api/publishing/{endpoint}", headers=owner_headers, json=payload
        )
        assert stale.status_code == 409
        assert stale.json()["current_revision"] == new_revision
    payload["expected_revision"] = new_revision
    payload["message"] = "different message only"
    payload["corpus"] = json.loads(json.dumps(corpus, sort_keys=True))
    unchanged = await api_client.post(
        "/api/publishing/publish", headers=owner_headers, json=payload
    )
    assert unchanged.status_code == 200
    assert unchanged.json() == {
        "revision": new_revision,
        "added": 0,
        "updated": 0,
        "deleted": 0,
        "unchanged": True,
    }
    history = (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).json()["revisions"]
    assert [item["revision"] for item in history] == [new_revision, seeded_revision]
    assert history[0]["message"] == "owner edit"
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == after_publish


@pytest.mark.parametrize(
    "change",
    ["group_order", "entry_order", "nested_order", "optional_absence", "whitespace"],
)
async def test_canonical_equality_preserves_order_absence_and_wording(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    change: str,
) -> None:
    corpus = seed_document.model_dump(exclude_unset=True)
    updated = 0
    match change:
        case "group_order":
            corpus["groups"].reverse()
        case "entry_order":
            corpus["entries"].reverse()
        case "nested_order":
            entry = next(
                entry for entry in corpus["entries"] if len(entry["heardAs"]) > 1
            )
            entry["heardAs"].reverse()
            updated = 1
        case "optional_absence":
            corpus["entries"][0]["unconfirmed"] = False
            updated = 1
        case "whitespace":
            corpus["entries"][0]["gloss"] += " "
            updated = 1
        case _:
            pytest.fail("unknown content-change fixture")
    response = await api_client.post(
        "/api/publishing/publish",
        headers=owner_headers,
        json={
            "expected_revision": seeded_revision,
            "corpus": corpus,
            "message": change,
        },
    )
    assert response.status_code == 201
    assert response.json()["updated"] == updated
    assert response.json()["unchanged"] is False
    assert (await api_client.get("/api/corpus")).json()["corpus"] == corpus


async def test_deletions_require_permission_and_restore_appends_history(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    database_resources: DatabaseResources,
) -> None:
    corpus = seed_document.model_dump(exclude_unset=True)
    corpus["entries"] = [dict(corpus["entries"][0], notes={})]
    corpus["groups"] = [
        group
        for group in corpus["groups"]
        if group["id"] == corpus["entries"][0]["group"]
    ]
    payload = {
        "expected_revision": seeded_revision,
        "corpus": corpus,
        "message": "explicit deletion",
    }
    for endpoint in ("validate", "publish"):
        denied = await api_client.post(
            f"/api/publishing/{endpoint}", headers=owner_headers, json=payload
        )
        assert denied.status_code == 422
        assert denied.json()["detail"][0]["loc"] == ["body", "allow_deletions"]
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )
    deleted = await api_client.post(
        "/api/publishing/publish",
        headers=owner_headers,
        json=payload | {"allow_deletions": True},
    )
    assert deleted.status_code == 201
    assert (
        deleted.json()["deleted"]
        == len(seed_document.entries) + len(seed_document.groups) - 2
    )
    deleted_revision = deleted.json()["revision"]
    restored = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": deleted_revision,
            "revision": seeded_revision,
            "message": "restore original",
        },
    )
    assert restored.status_code == 201
    restored_revision = restored.json()["revision"]
    assert restored_revision > deleted_revision
    assert (await api_client.get("/api/corpus")).json()[
        "corpus"
    ] == seed_document.model_dump(exclude_unset=True)
    old = await api_client.get(
        f"/api/publishing/revisions/{seeded_revision}", headers=owner_headers
    )
    assert old.json()["message"] == "Initial corpus"
    assert old.json()["corpus"] == seed_document.model_dump(exclude_unset=True)
    metadata = await api_client.get(
        f"/api/publishing/revisions/{restored_revision}", headers=owner_headers
    )
    assert metadata.json()["restored_from_id"] == seeded_revision
    assert metadata.json()["created_at"].endswith("Z")
    async with database_resources.session() as observer:
        await assert_materialized_revision(observer, seeded_revision, seed_document)
        await assert_materialized_revision(
            observer, deleted_revision, CorpusDocument.model_validate(corpus)
        )
        await assert_materialized_revision(observer, restored_revision, seed_document)
        after_restore = await read_materialized_rows(observer)
    same = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": restored_revision,
            "revision": seeded_revision,
            "message": "no change",
        },
    )
    assert same.status_code == 200
    assert same.json()["unchanged"] is True
    stale = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": deleted_revision,
            "revision": seeded_revision,
            "message": "stale",
        },
    )
    assert stale.status_code == 409
    async with database_resources.session() as observer:
        assert await read_materialized_rows(observer) == after_restore
    removed_again = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": restored_revision,
            "revision": deleted_revision,
            "message": "restore authorizes deletions",
        },
    )
    assert removed_again.status_code == 201
    assert (await api_client.get("/api/corpus")).json()["corpus"] == corpus


@pytest.mark.parametrize("invalid", ["schema_column", "schema_json", "bad_reference"])
async def test_restore_revalidates_historical_content_before_writes(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    database_resources: DatabaseResources,
    invalid: str,
) -> None:
    corpus = seed_document.model_dump(exclude_unset=True)
    schema_version = 1
    if invalid == "schema_column":
        schema_version = 2
    elif invalid == "schema_json":
        corpus["schema_version"] = 2
    else:
        corpus["entries"][0]["notes"]["related"] = ["missing"]
    async with database_resources.session() as session, session.begin():
        historical = await add_revision(
            session,
            schema_version=schema_version,
            corpus=corpus,
            message="invalid historical fixture",
        )
    before = (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).json()
    response = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": seeded_revision,
            "revision": historical.id,
            "message": "invalid restore",
        },
    )
    assert response.status_code == 409
    assert (await api_client.get("/api/corpus")).json()["revision"] == seeded_revision
    assert (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).json() == before
    inspected = await api_client.get(
        f"/api/publishing/revisions/{historical.id}", headers=owner_headers
    )
    assert inspected.status_code == 200
    assert inspected.json()["corpus"] == corpus
    async with database_resources.session() as observer:
        rows = await read_materialized_rows(observer)
        assert all(
            {row["revision_id"] for row in values} <= {seeded_revision}
            for values in rows.values()
        )


async def test_history_is_bounded_ordered_exclusive_and_owner_only(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    database_resources: DatabaseResources,
) -> None:
    ids = [seeded_revision]
    async with database_resources.session() as session, session.begin():
        for _ in range(101):
            revision = await add_revision(
                session,
                schema_version=1,
                corpus=seed_document.model_dump(exclude_unset=True),
                message="history fixture",
            )
            ids.append(revision.id)
    default = (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).json()["revisions"]
    assert [item["revision"] for item in default] == ids[::-1][:20]
    assert all("corpus" not in item for item in default)
    first = (
        await api_client.get(
            "/api/publishing/revisions?limit=100", headers=owner_headers
        )
    ).json()["revisions"]
    second = (
        await api_client.get(
            f"/api/publishing/revisions?limit=100&before_id={first[-1]['revision']}",
            headers=owner_headers,
        )
    ).json()["revisions"]
    assert [item["revision"] for item in first + second] == ids[::-1]
    for query in (
        "limit=0",
        "limit=101",
        "before_id=0",
        "before_id=2147483648",
        "limit=secret-value",
    ):
        response = await api_client.get(
            f"/api/publishing/revisions?{query}", headers=owner_headers
        )
        assert response.status_code == 422
        assert "secret-value" not in response.text
    missing = await api_client.get(
        "/api/publishing/revisions/2147483647", headers=owner_headers
    )
    assert missing.status_code == 404
    response = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": seeded_revision,
            "revision": 2147483647,
            "message": "missing",
        },
    )
    assert response.status_code == 404
    for revision in ("0", "2147483648", "secret-value"):
        response = await api_client.get(
            f"/api/publishing/revisions/{revision}", headers=owner_headers
        )
        assert response.status_code == 422
        assert "secret-value" not in response.text
    assert (await api_client.get("/api/revisions")).status_code == 404


async def _assert_single_revision(
    client: AsyncClient, headers: dict[str, str], revision: int, corpus: CorpusDocument
) -> None:
    assert (await client.get("/api/corpus")).json() == {
        "revision": revision,
        "corpus": corpus.model_dump(exclude_unset=True),
    }
    history = (await client.get("/api/publishing/revisions", headers=headers)).json()[
        "revisions"
    ]
    assert [item["revision"] for item in history] == [revision]


@pytest.mark.parametrize(
    ("collection", "maximum"), [("groups", 100), ("entries", 10000)]
)
@pytest.mark.parametrize("excess", [0, 1])
async def test_corpus_collection_limits_before_writes(
    api_client: AsyncClient,
    owner_headers: dict[str, str],
    seeded_revision: int,
    seed_document: CorpusDocument,
    collection: str,
    maximum: int,
    excess: int,
) -> None:
    corpus = seed_document.model_dump(exclude_unset=True)
    entry: dict[str, object] = {
        "id": "e",
        "hangul": "a",
        "roman": "a",
        "heardAs": ["a"],
        "gloss": "a",
        "group": "g",
        "usages": [{"label": "a", "example": "a", "translation": "a"}],
        "notes": {},
        "added": "2026-01-01",
    }
    group = {"id": "g", "name": "a", "description": "a"}
    corpus["groups"] = [group]
    corpus["entries"] = [entry]
    if collection == "groups":
        corpus["groups"] += [
            dict(group, id=f"g{index}") for index in range(maximum + excess - 1)
        ]
    else:
        corpus["entries"] += [
            dict(entry, id=f"e{index}") for index in range(maximum + excess - 1)
        ]
    response = await api_client.post(
        "/api/publishing/validate",
        headers=owner_headers,
        json={
            "expected_revision": seeded_revision,
            "corpus": corpus,
            "message": "size boundary",
            "allow_deletions": True,
        },
    )
    assert response.status_code == (422 if excess else 200)
    if excess:
        assert response.json()["detail"][0]["loc"] == ["corpus", collection]
    await _assert_single_revision(
        api_client, owner_headers, seeded_revision, seed_document
    )
