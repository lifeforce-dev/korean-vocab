"""Publishing client behavior against real HTTP and guarded PostgreSQL."""

import json
import os
import socket
import stat
import subprocess
from collections.abc import Iterator
from copy import deepcopy
from io import StringIO
from pathlib import Path
from threading import Thread
from typing import Protocol, cast

import httpx
import pytest
import uvicorn

from k_recall.config import Settings
from k_recall.main import create_app
from k_recall.publish_cli import main
from k_recall.schemas import CorpusDocument

type JsonObject = dict[str, object]


class Invoke(Protocol):
    """Invoke the public client entry point with captured output."""

    def __call__(
        self,
        arguments: list[str],
        transport: httpx.BaseTransport | None = None,
    ) -> tuple[int, str, str]: ...


@pytest.fixture
def publishing_url(test_settings: Settings) -> Iterator[str]:
    application = create_app(test_settings)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            application,
            log_level="error",
            lifespan="on",
            access_log=False,
            proxy_headers=False,
        )
    )
    thread = Thread(
        target=server.run,
        kwargs={"sockets": [listener]},
        daemon=True,
    )
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
    listener.close()
    assert not thread.is_alive()


@pytest.fixture
def invoke(
    monkeypatch: pytest.MonkeyPatch, publishing_url: str, owner_token: str
) -> Invoke:
    monkeypatch.setenv("KRECALL_URL", publishing_url)
    monkeypatch.setenv("KRECALL_TOKEN", owner_token)

    def run(
        arguments: list[str], transport: httpx.BaseTransport | None = None
    ) -> tuple[int, str, str]:
        stdout = StringIO()
        stderr = StringIO()
        status = main(
            arguments,
            transport=transport,
            stdout=stdout,
            stderr=stderr,
        )
        return status, stdout.getvalue(), stderr.getvalue()

    return run


def _write_draft(
    path: Path,
    revision: int,
    corpus: CorpusDocument | JsonObject,
    *,
    message: str = "test edit",
    extra: JsonObject | None = None,
) -> bytes:
    corpus_value = (
        corpus.model_dump(mode="json", exclude_unset=True)
        if isinstance(corpus, CorpusDocument)
        else corpus
    )
    value: JsonObject = {
        "expected_revision": revision,
        "corpus": corpus_value,
        "message": message,
    }
    if extra is not None:
        value.update(extra)
    content = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    path.write_bytes(content)
    return content


def _changed_corpus(seed_document: CorpusDocument) -> JsonObject:
    corpus = cast(
        "JsonObject",
        deepcopy(seed_document.model_dump(mode="json", exclude_unset=True)),
    )
    entries = cast("list[JsonObject]", corpus["entries"])
    addition = deepcopy(entries[0])
    addition.update(
        {
            "id": "client-added-entry",
            "hangul": "\ud14c\uc2a4\ud2b8",
            "roman": "teseuteu",
            "heardAs": ["test"],
            "gloss": "test",
            "notes": {},
            "added": "2026-09-09",
        }
    )
    entries.append(addition)
    return corpus


def test_installed_help_needs_no_configuration_or_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("KRECALL_")
        and key not in {"DATABASE_URL", "TEST_DATABASE_URL", "PUBLISH_TOKEN_SHA256"}
    }

    for command in ("fetch", "validate", "publish", "revisions", "restore"):
        result = subprocess.run(
            ["k-recall-publish", command, "--help"],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
        assert result.returncode == 0, result.stderr
        assert "KRECALL_TOKEN" not in result.stdout


def test_fetch_validate_publish_read_history_and_restore_over_real_http(
    invoke: Invoke,
    publishing_url: str,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    draft = tmp_path / "draft.json"
    status, output, error = invoke(["fetch", "--output", str(draft)])
    assert (status, error) == (0, "")
    assert json.loads(output) == {
        "output": str(draft),
        "expected_revision": seeded_revision,
    }
    fetched_bytes = draft.read_bytes()
    assert fetched_bytes.startswith(b"{")
    assert not fetched_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in fetched_bytes
    assert fetched_bytes.endswith(b"\n")

    fetched = cast("JsonObject", json.loads(fetched_bytes))
    fetched["corpus"] = _changed_corpus(seed_document)
    fetched["message"] = "Add one client test phrase"
    changed_bytes = (json.dumps(fetched, ensure_ascii=False, indent=2) + "\n").encode()
    draft.write_bytes(changed_bytes)

    status, output, error = invoke(["validate", str(draft)])
    assert (status, error) == (0, "")
    assert json.loads(output)["added"] == 1
    assert draft.read_bytes() == changed_bytes

    status, output, error = invoke(["publish", str(draft)])
    assert (status, error) == (0, "")
    published_revision = cast("int", json.loads(output)["revision"])
    assert published_revision > seeded_revision
    assert draft.read_bytes() == changed_bytes

    fresh = tmp_path / "fresh.json"
    status, _, error = invoke(["fetch", "--output", str(fresh)])
    assert (status, error) == (0, "")
    fresh_value = cast("JsonObject", json.loads(fresh.read_bytes()))
    entries = cast(
        "list[JsonObject]", cast("JsonObject", fresh_value["corpus"])["entries"]
    )
    assert entries[-1]["id"] == "client-added-entry"

    status, output, error = invoke(["revisions", "--limit", "1"])
    assert (status, error) == (0, "")
    assert json.loads(output)["revisions"][0]["revision"] == published_revision
    status, output, error = invoke(
        ["revisions", "--limit", "1", "--before-id", str(published_revision)]
    )
    assert (status, error) == (0, "")
    assert json.loads(output)["revisions"][0]["revision"] == seeded_revision

    status, output, error = invoke(
        [
            "restore",
            str(seeded_revision),
            "--expected-revision",
            str(published_revision),
            "--message",
            "Restore the seed corpus",
        ]
    )
    assert (status, error) == (0, "")
    restored_revision = json.loads(output)["revision"]
    assert restored_revision > published_revision
    with httpx.Client(base_url=publishing_url, trust_env=False) as client:
        public = client.get("/api/corpus")
        history = client.get(
            "/api/publishing/revisions",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
    assert public.status_code == 200
    assert public.json()["corpus"] == seed_document.model_dump(
        mode="json", exclude_unset=True
    )
    assert history.json()["revisions"][0]["restored_from_id"] == seeded_revision


def test_large_valid_publication_fetches_and_validates_within_request_limit(
    invoke: Invoke,
    publishing_url: str,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    source = seed_document.entries[0].model_dump(mode="json", exclude_unset=True)
    entries: list[JsonObject] = []
    for index in range(2_000):
        entry = cast("JsonObject", deepcopy(source))
        entry["id"] = f"boundary-entry-{index:04d}"
        entry["notes"] = {}
        entries.append(entry)
    corpus: JsonObject = {
        "schema_version": seed_document.schema_version,
        "groups": [
            group.model_dump(mode="json", exclude_unset=True)
            for group in seed_document.groups
        ],
        "entries": entries,
    }
    payload: JsonObject = {
        "expected_revision": seeded_revision,
        "corpus": corpus,
        "message": "Publish a valid corpus near the request boundary",
        "allow_deletions": True,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    assert len(encoded) < 2 * 1024 * 1024
    with httpx.Client(base_url=publishing_url, trust_env=False) as client:
        published = client.post(
            "/api/publishing/publish",
            headers={
                "Authorization": f"Bearer {owner_token}",
                "Content-Type": "application/json",
            },
            content=encoded,
        )
    assert published.status_code == 201, published.text

    draft = tmp_path / "large.json"
    status, _, error = invoke(["fetch", "--output", str(draft)])
    assert (status, error) == (0, "")
    assert draft.stat().st_size <= 2 * 1024 * 1024
    original = draft.read_bytes()
    status, output, error = invoke(["validate", str(draft)])
    assert (status, error) == (0, "")
    assert json.loads(output)["unchanged"] is True
    assert draft.read_bytes() == original


def test_deletion_flag_has_validate_publish_parity_over_real_http(
    invoke: Invoke,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    corpus = seed_document.model_dump(mode="json", exclude_unset=True)
    cast("list[object]", corpus["entries"]).pop()
    draft = tmp_path / "delete.json"
    original = _write_draft(draft, seeded_revision, cast("JsonObject", corpus))

    for command in ("validate", "publish"):
        status, output, error = invoke([command, str(draft)])
        assert status == 4
        assert output == ""
        assert "--allow-deletions" in error
        assert draft.read_bytes() == original

    status, output, error = invoke(["validate", str(draft), "--allow-deletions"])
    assert (status, error) == (0, "")
    assert json.loads(output)["deleted"] == 1
    status, output, error = invoke(["publish", str(draft), "--allow-deletions"])
    assert (status, error) == (0, "")
    assert json.loads(output)["deleted"] == 1
    assert draft.read_bytes() == original


def test_real_http_auth_and_stale_failures_are_sanitized(
    invoke: Invoke,
    monkeypatch: pytest.MonkeyPatch,
    publishing_url: str,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("KRECALL_TOKEN", "wrong-owner-token")
    status, output, error = invoke(["revisions"])
    assert (status, output) == (3, "")
    assert error == "publishing authorization failed\n"
    assert "wrong-owner-token" not in error
    monkeypatch.setenv("KRECALL_TOKEN", owner_token)

    draft = tmp_path / "stale.json"
    original = _write_draft(draft, seeded_revision, seed_document)
    changed = _changed_corpus(seed_document)
    with httpx.Client(base_url=publishing_url, trust_env=False) as client:
        response = client.post(
            "/api/publishing/publish",
            headers={"Authorization": f"Bearer {owner_token}"},
            json={
                "expected_revision": seeded_revision,
                "corpus": changed,
                "message": "Competing edit",
            },
        )
    assert response.status_code == 201
    current_revision = response.json()["revision"]

    status, output, error = invoke(["publish", str(draft)])
    assert (status, output) == (5, "")
    assert str(current_revision) in error
    assert "fetch to a new file" in error
    assert draft.read_bytes() == original


def test_successful_history_redacts_numeric_token_strings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "123456"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KRECALL_URL", "https://example.com")
    monkeypatch.setenv("KRECALL_TOKEN", token)
    requests = 0

    def history(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.headers["Authorization"] == f"Bearer {token}"
        return httpx.Response(
            200,
            json={
                "revisions": [
                    {
                        "revision": 7,
                        "schema_version": 1,
                        "message": f"keep before {token} middle {token} after",
                        "created_at": "2026-09-09T12:00:00Z",
                        "restored_from_id": 3,
                    }
                ]
            },
            request=request,
        )

    stdout = StringIO()
    stderr = StringIO()
    status = main(
        ["revisions"],
        transport=httpx.MockTransport(history),
        stdout=stdout,
        stderr=stderr,
    )

    assert (status, stderr.getvalue(), requests) == (0, "", 1)
    assert token not in stdout.getvalue()
    result = json.loads(stdout.getvalue())
    assert result == {
        "revisions": [
            {
                "revision": 7,
                "schema_version": 1,
                "message": "keep before [REDACTED] middle [REDACTED] after",
                "created_at": "2026-09-09T12:00:00Z",
                "restored_from_id": 3,
            }
        ]
    }


def test_history_redaction_preserves_matching_numeric_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = "123456"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KRECALL_URL", "https://example.com")
    monkeypatch.setenv("KRECALL_TOKEN", token)

    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "revisions": [
                    {
                        "revision": 123456,
                        "schema_version": 1,
                        "message": f"redact {token}",
                        "created_at": "2026-09-09T12:00:00Z",
                        "restored_from_id": None,
                    }
                ]
            },
            request=request,
        )

    stdout = StringIO()
    stderr = StringIO()
    status = main(
        ["revisions"],
        transport=httpx.MockTransport(history),
        stdout=stdout,
        stderr=stderr,
    )

    result = json.loads(stdout.getvalue())
    assert (status, stderr.getvalue()) == (0, "")
    assert result["revisions"][0]["revision"] == 123456
    assert result["revisions"][0]["message"] == "redact [REDACTED]"


@pytest.mark.parametrize(
    "invalid_url",
    [
        "http://example.com",
        "ftp://127.0.0.1",
        "https://user:secret@example.com",
        "https://example.com/path",
        "https://example.com?secret=value",
        "https://lar.example/#secret",
        "https://",
        "https://example.com:invalid",
    ],
)
def test_unsafe_origins_fail_before_transmission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, invalid_url: str
) -> None:
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(500, request=request)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KRECALL_URL", invalid_url)
    status = main(
        ["fetch", "--output", str(tmp_path / "draft.json")],
        transport=httpx.MockTransport(handler),
        stdout=StringIO(),
        stderr=StringIO(),
    )
    assert status == 2
    assert requests == 0


@pytest.mark.parametrize("port", [0, 65536, 99999])
def test_out_of_range_ports_fail_owner_command_before_transmission(
    monkeypatch: pytest.MonkeyPatch,
    seed_document: CorpusDocument,
    tmp_path: Path,
    port: int,
) -> None:
    draft = tmp_path / "draft.json"
    original = _write_draft(draft, 1, seed_document)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KRECALL_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("KRECALL_TOKEN", "owner-token")
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(500, request=request)

    stdout = StringIO()
    stderr = StringIO()
    status = main(
        ["publish", str(draft)],
        transport=httpx.MockTransport(handler),
        stdout=stdout,
        stderr=stderr,
    )

    assert (status, stdout.getvalue(), requests) == (2, "", 0)
    assert stderr.getvalue() == "KRECALL_URL port must be between 1 and 65535\n"
    assert draft.read_bytes() == original


@pytest.mark.parametrize(
    ("origin", "expected_port"),
    [
        ("http://127.0.0.1:1", 1),
        ("http://127.0.0.1:65535", 65535),
        ("http://127.0.0.1", None),
        ("https://example.com", None),
    ],
)
def test_valid_boundary_and_default_ports_reach_owner_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    origin: str,
    expected_port: int | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KRECALL_URL", origin)
    monkeypatch.setenv("KRECALL_TOKEN", "owner-token")
    requests = 0

    def history(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.url.port == expected_port
        return httpx.Response(200, json={"revisions": []}, request=request)

    stdout = StringIO()
    stderr = StringIO()
    status = main(
        ["revisions"],
        transport=httpx.MockTransport(history),
        stdout=stdout,
        stderr=stderr,
    )

    assert (status, stdout.getvalue(), stderr.getvalue(), requests) == (
        0,
        '{"revisions":[]}\n',
        "",
        1,
    )


def test_redirect_and_malicious_error_never_expose_destination_or_token(
    invoke: Invoke,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    draft = tmp_path / "draft.json"
    _write_draft(draft, seeded_revision, seed_document)
    requests: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://credential-target.invalid/private"},
            request=request,
        )

    status, output, error = invoke(
        ["publish", str(draft)], httpx.MockTransport(redirect)
    )
    assert (status, output, len(requests)) == (6, "", 1)
    assert "credential-target.invalid" not in error
    assert owner_token not in error

    def malicious(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "detail": [
                    {
                        "loc": ["body", "corpus", "entries", 0, "gloss"],
                        "msg": f"reflected {owner_token}",
                        "type": "secret_context",
                        "input": owner_token,
                    }
                ]
            },
            request=request,
        )

    status, output, error = invoke(
        ["validate", str(draft)], httpx.MockTransport(malicious)
    )
    assert (status, output) == (4, "")
    assert "body.corpus.entries.0.gloss" in error
    assert owner_token not in error
    assert "reflected" not in error


def test_local_schema_and_restore_message_failures_use_validation_exit(
    invoke: Invoke,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    corpus = seed_document.model_dump(mode="json", exclude_unset=True)
    cast("list[JsonObject]", corpus["entries"])[0]["group"] = owner_token
    draft = tmp_path / "invalid.json"
    original = _write_draft(draft, seeded_revision, cast("JsonObject", corpus))

    status, output, error = invoke(["validate", str(draft)])
    assert (status, output) == (4, "")
    assert "draft validation failed" in error
    assert owner_token not in error
    assert draft.read_bytes() == original

    status, output, error = invoke(
        [
            "restore",
            str(seeded_revision),
            "--expected-revision",
            str(seeded_revision),
            "--message",
            f"{owner_token}\x00",
        ]
    )
    assert (status, output) == (4, "")
    assert error == "draft validation failed at message\n"


def test_malformed_oversized_and_destructive_draft_fields_are_local_failures(
    invoke: Invoke,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    draft = tmp_path / "invalid.json"
    draft.write_bytes(b"{")
    status, output, error = invoke(["validate", str(draft)])
    assert (status, output) == (2, "")
    assert error == "draft is not valid UTF-8 JSON\n"

    draft.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    status, output, error = invoke(["validate", str(draft)])
    assert (status, output) == (2, "")
    assert error == "draft exceeds 2 MiB\n"

    original = _write_draft(
        draft,
        seeded_revision,
        seed_document,
        extra={"allow_deletions": True},
    )
    status, output, error = invoke(["publish", str(draft)])
    assert (status, output) == (4, "")
    assert "use the command flag" in error
    assert draft.read_bytes() == original


@pytest.mark.parametrize(
    "content",
    [
        b'{"expected_revision":' + b"9" * 5_000 + b',"corpus":{},"message":""}',
        b'{"expected_revision":1,"corpus":'
        + b"[" * 10_000
        + b"0"
        + b"]" * 10_000
        + b',"message":""}',
    ],
    ids=["large-integer", "deep-nesting"],
)
def test_json_resource_limits_are_sanitized_local_failures(
    invoke: Invoke, tmp_path: Path, content: bytes
) -> None:
    draft = tmp_path / "invalid.json"
    draft.write_bytes(content)
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(500, request=request)

    status, output, error = invoke(
        ["validate", str(draft)], httpx.MockTransport(handler)
    )

    assert len(content) < 2 * 1024 * 1024
    assert (status, output, requests) == (2, "", 0)
    assert error == "draft is not valid UTF-8 JSON\n"
    assert draft.read_bytes() == content


@pytest.mark.parametrize(
    ("response_status", "content", "expected_status", "expected_error"),
    [
        (
            409,
            b'{"current_revision":' + b"9" * 5_000 + b"}",
            5,
            "revision conflict; fetch to a new file and reconcile\n",
        ),
        (
            422,
            b'{"detail":' + b"[" * 10_000 + b"0" + b"]" * 10_000 + b"}",
            4,
            "server validation failed\n",
        ),
    ],
    ids=["conflict-large-integer", "validation-deep-nesting"],
)
def test_json_resource_limits_in_http_errors_keep_documented_status(
    invoke: Invoke,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
    response_status: int,
    content: bytes,
    expected_status: int,
    expected_error: str,
) -> None:
    draft = tmp_path / "draft.json"
    original = _write_draft(draft, seeded_revision, seed_document)
    requests = 0

    def response(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            response_status,
            content=content,
            headers={"Content-Type": "application/json"},
            request=request,
        )

    status, output, error = invoke(
        ["validate", str(draft)], httpx.MockTransport(response)
    )

    assert len(content) < 2 * 1024 * 1024
    assert (status, output, error, requests) == (
        expected_status,
        "",
        expected_error,
        1,
    )
    assert draft.read_bytes() == original


def test_fetch_needs_no_token_and_rejects_out_of_range_server_revision(
    monkeypatch: pytest.MonkeyPatch,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KRECALL_URL", "http://127.0.0.1:8123")
    monkeypatch.delenv("KRECALL_TOKEN", raising=False)
    requests = 0

    def invalid_revision(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert "Authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "revision": 2**31,
                "corpus": seed_document.model_dump(exclude_unset=True),
            },
            request=request,
        )

    destination = tmp_path / "draft.json"
    stdout = StringIO()
    stderr = StringIO()
    status = main(
        ["fetch", "--output", str(destination)],
        transport=httpx.MockTransport(invalid_revision),
        stdout=stdout,
        stderr=stderr,
    )
    assert (status, stdout.getvalue(), requests) == (6, "", 1)
    assert stderr.getvalue() == "server returned an invalid success response\n"
    assert not destination.exists()


def test_fetch_no_clobber_and_invalid_response_preserve_existing_file(
    invoke: Invoke, seed_document: CorpusDocument, tmp_path: Path
) -> None:
    destination = tmp_path / "draft.json"
    appeared = b"another writer won\n"

    def concurrent_response(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        destination.write_bytes(appeared)
        return httpx.Response(
            200,
            json={
                "revision": 1,
                "corpus": seed_document.model_dump(exclude_unset=True),
            },
            request=request,
        )

    status, output, error = invoke(
        ["fetch", "--output", str(destination)],
        httpx.MockTransport(concurrent_response),
    )
    assert (status, output) == (2, "")
    assert "appeared during fetch" in error
    assert destination.read_bytes() == appeared
    assert not list(tmp_path.glob(".draft.json.*"))


def test_failed_atomic_install_preserves_existing_file_and_removes_temporary(
    invoke: Invoke,
    monkeypatch: pytest.MonkeyPatch,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    destination = tmp_path / "draft.json"
    original = b"preserve these bytes\n"
    destination.write_bytes(original)

    def fail_replace(self: Path, target: Path) -> Path:
        raise OSError("simulated atomic replacement failure")

    monkeypatch.setattr(Path, "replace", fail_replace)

    def success(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "revision": 1,
                "corpus": seed_document.model_dump(exclude_unset=True),
            },
            request=request,
        )

    status, output, error = invoke(
        ["fetch", "--output", str(destination), "--overwrite"],
        httpx.MockTransport(success),
    )
    assert (status, output) == (2, "")
    assert "existing file was preserved" in error
    assert destination.read_bytes() == original
    assert not list(tmp_path.glob(".draft.json.*"))

    def invalid_success(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"revision": 1}, request=request)

    status, output, error = invoke(
        ["fetch", "--output", str(destination), "--overwrite"],
        httpx.MockTransport(invalid_success),
    )
    assert (status, output) == (6, "")
    assert "invalid success response" in error
    assert destination.read_bytes() == original


def test_timeout_after_real_commit_reports_uncertain_without_replay(
    invoke: Invoke,
    publishing_url: str,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    draft = tmp_path / "timeout.json"
    original = _write_draft(draft, seeded_revision, _changed_corpus(seed_document))
    forwarded = 0

    def commit_then_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal forwarded
        forwarded += 1
        with httpx.Client(trust_env=False) as forward:
            committed = forward.request(
                request.method,
                request.url,
                headers=request.headers,
                content=request.content,
            )
        assert committed.status_code == 201
        raise httpx.ReadTimeout(
            f"malicious transport text {owner_token}", request=request
        )

    status, output, error = invoke(
        ["publish", str(draft)], httpx.MockTransport(commit_then_timeout)
    )
    assert (status, output, forwarded) == (7, "", 1)
    assert "outcome is uncertain" in error
    assert "do not resend" in error
    assert "fetch to a new file" in error
    assert "inspect revisions" in error
    assert owner_token not in error
    assert draft.read_bytes() == original

    with httpx.Client(base_url=publishing_url, trust_env=False) as client:
        history = client.get(
            "/api/publishing/revisions",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
    revisions = history.json()["revisions"]
    assert len(revisions) == 2
    assert revisions[0]["revision"] > seeded_revision


def test_invalid_write_success_is_uncertain_and_transport_text_is_sanitized(
    invoke: Invoke,
    owner_token: str,
    seeded_revision: int,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    draft = tmp_path / "draft.json"
    original = _write_draft(draft, seeded_revision, seed_document)

    def invalid_success(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={}, request=request)

    status, output, error = invoke(
        ["publish", str(draft)], httpx.MockTransport(invalid_success)
    )
    assert (status, output) == (7, "")
    assert "outcome is uncertain" in error
    assert draft.read_bytes() == original

    def malicious_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {owner_token}", request=request)

    status, output, error = invoke(
        ["validate", str(draft)], httpx.MockTransport(malicious_transport)
    )
    assert (status, output) == (7, "")
    assert error == "request failed before a response was received\n"
    assert owner_token not in error


def test_protected_settings_file_and_atomic_overwrite(
    monkeypatch: pytest.MonkeyPatch,
    seed_document: CorpusDocument,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KRECALL_URL", raising=False)
    monkeypatch.delenv("KRECALL_TOKEN", raising=False)
    settings_file = tmp_path / ".local" / "publish.env"
    settings_file.parent.mkdir()
    settings_file.write_text(
        "KRECALL_URL=http://127.0.0.1:8123\nKRECALL_TOKEN=owner-token\n",
        encoding="utf-8",
    )
    settings_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    destination = tmp_path / "draft.json"
    destination.write_bytes(b"old bytes\n")

    def success(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "revision": 1,
                "corpus": seed_document.model_dump(exclude_unset=True),
            },
            request=request,
        )

    stdout = StringIO()
    stderr = StringIO()
    status = main(
        ["fetch", "--output", str(destination), "--overwrite"],
        transport=httpx.MockTransport(success),
        stdout=stdout,
        stderr=stderr,
    )
    assert (status, stderr.getvalue()) == (0, "")
    assert destination.read_bytes().startswith(b"{")

    settings_file.chmod(0o644)
    transmitted = 0

    def should_not_run(request: httpx.Request) -> httpx.Response:
        nonlocal transmitted
        transmitted += 1
        return httpx.Response(500, request=request)

    status = main(
        ["fetch", "--output", str(destination), "--overwrite"],
        transport=httpx.MockTransport(should_not_run),
        stdout=StringIO(),
        stderr=StringIO(),
    )
    assert status == 2
    assert transmitted == 0
