"""Exercise real owner authentication and deterministic failure windows."""

import logging
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from k_recall.auth import FailureLimiter
from k_recall.config import Settings
from k_recall.main import create_app


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/validate"),
        ("POST", "/publish"),
        ("POST", "/restore"),
        ("GET", "/revisions"),
        ("GET", "/revisions/1"),
    ],
)
async def test_every_owner_endpoint_rejects_ambient_credentials(
    api_client: AsyncClient,
    seeded_revision: int,
    owner_token: str,
    owner_headers: dict[str, str],
    method: str,
    path: str,
) -> None:
    before = (await api_client.get("/api/corpus")).json()
    response = await api_client.request(
        method,
        f"/api/publishing{path}",
        headers={
            "Cookie": f"Authorization=Bearer {owner_token}; KRECALL_TOKEN={owner_token}"
        },
        params={"token": owner_token},
        json={"token": owner_token},
    )

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.headers["Cache-Control"] == "no-store"
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]
    assert owner_token not in response.text
    assert (await api_client.get("/api/corpus")).json() == before
    history = await api_client.get("/api/publishing/revisions", headers=owner_headers)
    assert [item["revision"] for item in history.json()["revisions"]] == [
        seeded_revision
    ]


@pytest.mark.parametrize(
    "authorization",
    [
        b"",
        b"Bearer",
        b"Basic invalid",
        b"Bearer wrong",
        b"Bearer a b",
        b"Bearer \xff",
        b"Bearer a,b",
        b"Bearer\ta",
    ],
)
async def test_malformed_credentials_are_sanitized(
    api_client: AsyncClient, authorization: bytes
) -> None:
    response = await api_client.get(
        "/api/publishing/revisions", headers=[(b"authorization", authorization)]
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "owner credentials required"}


async def test_duplicate_valid_headers_are_rejected(
    api_client: AsyncClient, owner_token: str
) -> None:
    response = await api_client.get(
        "/api/publishing/revisions",
        headers=[
            ("Authorization", f"Bearer {owner_token}"),
            ("Authorization", f"Bearer {owner_token}"),
        ],
    )
    assert response.status_code == 401
    assert owner_token not in response.text


@pytest.mark.parametrize("digest", [None, "", "invalid", "z" * 64, "\u00e9" * 64])
async def test_absent_or_invalid_server_credentials_fail_closed(
    test_settings: Settings, owner_headers: dict[str, str], digest: str | None
) -> None:
    settings = test_settings.model_copy(
        update={
            "publish_token_sha256": SecretStr(digest) if digest is not None else None
        }
    )
    application = create_app(settings)
    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as client,
    ):
        response = await client.post(
            "/api/publishing/publish", headers=owner_headers, json={}
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "owner authentication is unavailable"}


async def test_auth_precedes_body_reads(api_client: AsyncClient) -> None:
    async def unread_body() -> AsyncIterator[bytes]:
        pytest.fail("unauthenticated requests must not read the upload")
        yield b""

    response = await api_client.post("/api/publishing/publish", content=unread_body())
    assert response.status_code == 401


async def test_failure_limits_ignore_forwarded_headers_and_reset_on_success(
    test_settings: Settings,
    owner_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logging.getLogger("k_recall.auth"), "disabled", False)
    now = 0.0
    limiter = FailureLimiter(clock=lambda: now)
    application = create_app(test_settings)
    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application, client=("192.0.2.1", 1234)),
            base_url="http://test",
        ) as client,
    ):
        application.state.auth_limiter = limiter
        for attempt in range(19):
            response = await client.get(
                "/api/publishing/revisions",
                headers={
                    "X-Forwarded-For": f"192.0.2.{attempt + 2}",
                    "Forwarded": f"for=192.0.2.{attempt + 2}",
                },
            )
            assert response.status_code == 401
        assert (
            await client.get("/api/publishing/revisions", headers=owner_headers)
        ).status_code == 200
        for _ in range(20):
            assert (await client.get("/api/publishing/revisions")).status_code == 401
        limited = await client.get("/api/publishing/revisions", headers=owner_headers)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "60"
        now = 59.1
        assert (await client.get("/api/publishing/revisions")).headers[
            "Retry-After"
        ] == "1"
        now = 60.0
        assert (
            await client.get("/api/publishing/revisions", headers=owner_headers)
        ).status_code == 200
    assert "authentication limited for source 192.0.2.1" in caplog.text


def test_global_limit_retains_failures_after_peer_success_and_expires() -> None:
    now = 0.0
    limiter = FailureLimiter(clock=lambda: now)
    for _ in range(1000):
        assert limiter.retry_after("source") == 0
        limiter.record_failure("source")
        limiter.record_success("source")
    assert limiter.peer_count == 0
    assert limiter.retry_after("another-source") == 60
    now = 60.0
    assert limiter.retry_after("another-source") == 0


def test_peer_eviction_keeps_recent_peers_and_bounded_state() -> None:
    limiter = FailureLimiter(clock=lambda: 0.0)
    for source in range(1001):
        limiter.record_failure(str(source))
    assert limiter.peer_count == 1000
    limiter.record_success("0")
    assert limiter.peer_count == 1000
    limiter.record_success("1000")
    assert limiter.peer_count == 999


async def test_auth_logs_exclude_tokens_and_digests(
    api_client: AsyncClient,
    owner_token: str,
    owner_headers: dict[str, str],
    test_settings: Settings,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logging.getLogger("k_recall.auth"), "disabled", False)
    caplog.set_level("INFO", logger="k_recall.auth")
    assert (
        await api_client.get("/api/publishing/revisions", headers=owner_headers)
    ).status_code == 200
    assert (
        await api_client.get(
            "/api/publishing/revisions",
            headers={"Authorization": f"Bearer {owner_token}wrong"},
        )
    ).status_code == 401
    assert owner_token not in caplog.text
    assert "authentication succeeded" in caplog.text
    assert "authentication failed" in caplog.text
    assert test_settings.publish_token_sha256 is not None
    assert test_settings.publish_token_sha256.get_secret_value() not in caplog.text
