"""Safety tests for database URLs and local cluster ownership."""

import socket
from pathlib import Path

import pytest

from k_recall.config import (
    ConfigurationError,
    as_async_url,
    as_sync_url,
    validate_test_database_url,
)
from k_recall.local import LocalDatabaseError, LocalDatabaseManager

DEV_URL = "postgresql://k_recall:secret@127.0.0.1:55432/k_recall_dev"
TEST_URL = "postgresql://k_recall:secret@127.0.0.1:55432/k_recall_test"


def test_async_url_translates_standard_sslmode_for_asyncpg() -> None:
    url = as_async_url(f"{DEV_URL}?sslmode=require")

    assert url.drivername == "postgresql+asyncpg"
    assert url.query == {"ssl": "require"}


def test_sync_url_translates_explicit_asyncpg_ssl_for_psycopg2() -> None:
    url = as_sync_url(
        "postgresql+asyncpg://user:p%40ss@db.example:5433/database"
        "?ssl=disable&application_name=k-recall"
    )

    assert url.drivername == "postgresql+psycopg2"
    assert url.username == "user"
    assert url.password == "p@ss"
    assert url.host == "db.example"
    assert url.port == 5433
    assert url.database == "database"
    assert url.query == {"sslmode": "disable", "application_name": "k-recall"}


def test_async_url_preserves_application_name_for_engine_configuration() -> None:
    url = as_async_url(f"{DEV_URL}?sslmode=disable&application_name=k-recall")

    assert url.query == {"ssl": "disable", "application_name": "k-recall"}


def test_url_converters_reject_both_ssl_option_names() -> None:
    value = f"{DEV_URL}?ssl=disable&sslmode=disable"

    with pytest.raises(ConfigurationError, match="both ssl and sslmode"):
        as_async_url(value)
    with pytest.raises(ConfigurationError, match="both ssl and sslmode"):
        as_sync_url(value)


@pytest.mark.parametrize(
    "query",
    [
        "unsupported=do-not-expose-unknown",
        "application_name=do-not-expose-first&application_name=do-not-expose-second",
        "ssl=do-not-expose-invalid",
    ],
)
def test_url_converters_reject_unsupported_duplicate_and_invalid_options(
    query: str,
) -> None:
    for converter in (as_async_url, as_sync_url):
        with pytest.raises(ConfigurationError) as caught:
            converter(f"{DEV_URL}?{query}")

        message = str(caught.value)
        assert "secret" not in message
        assert "do-not-expose" not in message


@pytest.mark.parametrize(
    "test_url",
    [
        DEV_URL,
        "postgresql://k_recall:secret@127.0.0.1:55432/other_test",
        "postgresql://k_recall:different@127.0.0.1:55432/k_recall_test",
        "postgresql://k_recall:secret@localhost:55432/k_recall_test",
        f"{TEST_URL}?host=elsewhere",
        f"{TEST_URL}?dbname=elsewhere",
    ],
)
def test_cleanup_guard_rejects_mismatched_or_redirected_urls(test_url: str) -> None:
    with pytest.raises(ConfigurationError):
        validate_test_database_url(DEV_URL, test_url)


def test_invalid_numeric_port_has_sanitized_error() -> None:
    with pytest.raises(ConfigurationError, match="not a valid database URL") as caught:
        as_async_url("postgresql://user:secret@localhost:not-a-port/database")

    assert "secret" not in str(caught.value)


def test_manager_rejects_data_directory_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(target, target_is_directory=True)

    with pytest.raises(LocalDatabaseError, match="must not use symlinks"):
        LocalDatabaseManager(tmp_path, linked, 55_432)


def test_manager_rejects_symlink_marker(tmp_path: Path) -> None:
    data_dir = tmp_path / "postgres"
    data_dir.mkdir()
    (data_dir / "PG_VERSION").write_text("16\n", encoding="utf-8")
    marker = tmp_path / ".postgres.k-recall-owner.json"
    marker.symlink_to(tmp_path / "missing")
    manager = LocalDatabaseManager(tmp_path, data_dir, 55_432)

    with pytest.raises(LocalDatabaseError, match="symlink destination"):
        manager.status()


def test_init_refuses_non_postgres_port_listener_before_writing(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        manager = LocalDatabaseManager(tmp_path, tmp_path / "postgres", port)

        with pytest.raises(LocalDatabaseError, match="already in use"):
            manager.init()

    assert not (tmp_path / "postgres").exists()
