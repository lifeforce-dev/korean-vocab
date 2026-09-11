"""Safety tests for database URLs and local cluster ownership."""

import json
import os
import shutil
import socket
import stat
import subprocess
from contextlib import closing
from pathlib import Path

import psycopg2
import pytest
from dotenv import dotenv_values
from pydantic import SecretStr

from k_recall.auth import token_digest
from k_recall.config import (
    ConfigurationError,
    Settings,
    as_async_url,
    as_sync_url,
    validate_test_database_url,
)
from k_recall.local import (
    LocalDatabaseError,
    LocalDatabaseManager,
    create_owner_credentials,
)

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
    (data_dir / "PG_VERSION").write_text("18\n", encoding="utf-8")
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


@pytest.mark.parametrize(
    ("operation", "has_cluster"),
    [
        ("init", False),
        ("init", True),
        ("start", True),
        ("status", True),
        ("stop", True),
    ],
)
@pytest.mark.parametrize("binary_name", ["pg_ctl", "initdb", "postgres"])
@pytest.mark.parametrize(
    "failure",
    ["missing", "not_executable", "old", "future", "invalid", "failed", "unreadable"],
)
def test_lifecycle_refuses_invalid_tools_without_modification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    has_cluster: bool,
    binary_name: str,
    failure: str,
) -> None:
    port = _available_port()
    manager = (
        _marked_manager(tmp_path, port)
        if has_cluster
        else LocalDatabaseManager(tmp_path, tmp_path / "postgres", port)
    )
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    for name in ("pg_ctl", "initdb", "postgres"):
        binary = binary_dir / name
        binary.write_bytes(b"fake executable")
        binary.chmod(0o700)
    if failure == "missing":
        (binary_dir / binary_name).unlink()
    elif failure == "not_executable":
        (binary_dir / binary_name).chmod(0o600)
    monkeypatch.setenv("PATH", str(binary_dir))

    def run_version(
        command: list[str], *, check: bool, capture_output: bool, text: bool
    ) -> subprocess.CompletedProcess[str]:
        assert command[1:] == ["--version"], "refused tools must not operate on data"
        name = Path(command[0]).name
        output = f"{name} (PostgreSQL) 18.6\n"
        returncode = 0
        if name == binary_name:
            if failure == "old":
                output = f"{name} (PostgreSQL) 16.15\n"
            elif failure == "future":
                output = f"{name} (PostgreSQL) 19.0\n"
            elif failure == "invalid":
                output = "private-version-output"
            elif failure == "failed":
                returncode = 1
            elif failure == "unreadable":
                raise OSError("private-execution-detail")
        return subprocess.CompletedProcess(
            command, returncode, output, "private-stderr"
        )

    monkeypatch.setattr(subprocess, "run", run_version)
    retained = _snapshot_files(tmp_path)

    with pytest.raises(LocalDatabaseError, match="PostgreSQL") as caught:
        _operate(manager, operation)

    assert "private" not in str(caught.value)
    assert _snapshot_files(tmp_path) == retained


@pytest.mark.parametrize(
    ("operation", "state"),
    [
        ("init", "initializing"),
        ("init", "initialized"),
        ("start", "initialized"),
        ("status", "initialized"),
        ("stop", "initialized"),
    ],
)
@pytest.mark.parametrize(
    "failure",
    [
        "old_marker",
        "old_cluster",
        "old_data",
        "future_data",
        "empty",
        "malformed",
        "non_ascii",
        "symlink",
        "dangling_symlink",
        "directory",
        "unreadable",
    ],
)
def test_lifecycle_refuses_invalid_data_without_process_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    state: str,
    failure: str,
) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        manager = _marked_manager(
            tmp_path,
            port,
            state=state,
            major=16 if failure in {"old_marker", "old_cluster"} else 18,
        )
        version_file = tmp_path / "postgres/PG_VERSION"
        versions = {
            "old_cluster": b"16\n",
            "old_data": b"16\n",
            "future_data": b"19\n",
            "empty": b"",
            "malformed": b"18.6\n",
            "non_ascii": b"\xff\n",
        }
        if failure in versions:
            version_file.write_bytes(versions[failure])
        elif failure in {"symlink", "dangling_symlink", "directory"}:
            version_file.unlink()
            if failure == "directory":
                version_file.mkdir()
            else:
                target = tmp_path / "retained-version"
                if failure == "symlink":
                    target.write_bytes(b"18\n")
                version_file.symlink_to(target)
        elif failure == "unreadable":
            original_read_text = Path.read_text

            def read_text(
                path: Path,
                encoding: str | None = None,
                errors: str | None = None,
                newline: str | None = None,
            ) -> str:
                if path == version_file:
                    raise PermissionError("private-filesystem-detail")
                return original_read_text(path, encoding, errors, newline)

            monkeypatch.setattr(Path, "read_text", read_text)

        def refuse_process(
            command: list[str], *, check: bool, capture_output: bool, text: bool
        ) -> subprocess.CompletedProcess[str]:
            pytest.fail("invalid cluster metadata must fail before process execution")

        monkeypatch.setattr(subprocess, "run", refuse_process)
        retained = _snapshot_files(tmp_path)

        with pytest.raises(LocalDatabaseError) as caught:
            _operate(manager, operation)

        message = str(caught.value)
        assert "private" not in message
        if failure in {"old_marker", "old_cluster", "old_data", "future_data"}:
            assert "separately planned migration" in message
        else:
            assert "PG_VERSION" in message
        assert _snapshot_files(tmp_path) == retained
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass


@pytest.mark.parametrize("operation", ["init", "start", "status", "stop"])
def test_initialized_cluster_requires_pg_version(
    tmp_path: Path, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _marked_manager(tmp_path, _available_port())
    (tmp_path / "postgres/PG_VERSION").unlink()
    retained = _snapshot_files(tmp_path)
    monkeypatch.setenv("PATH", "")

    with pytest.raises(LocalDatabaseError, match="PG_VERSION"):
        _operate(manager, operation)

    assert _snapshot_files(tmp_path) == retained


def test_postgresql18_lifecycle_uses_resolved_siblings_under_mixed_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg_ctl = shutil.which("pg_ctl")
    assert pg_ctl is not None
    other_bin = tmp_path / "other-bin"
    other_bin.mkdir()
    for name in ("initdb", "postgres"):
        binary = other_bin / name
        binary.write_bytes(b"must not execute an unrelated PATH binary")
        binary.chmod(0o700)
    launcher = tmp_path / "launcher"
    launcher.mkdir()
    (launcher / "pg_ctl").symlink_to(Path(pg_ctl).resolve())
    monkeypatch.setenv("PATH", f"{other_bin}:{launcher}:{os.environ['PATH']}")
    port = _available_port()
    assert port not in {5432, 55_432}
    manager = LocalDatabaseManager(tmp_path, tmp_path / "postgres", port)

    try:
        manager.init()
        settings = dotenv_values(tmp_path / ".env")
        database_url = settings["DATABASE_URL"]
        assert database_url is not None
        with (
            closing(psycopg2.connect(database_url)) as connection,
            connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SHOW server_version_num")
            version = cursor.fetchone()
            assert version is not None and 180_000 <= int(version[0]) < 190_000
            cursor.execute(
                "SELECT datcollate, datctype FROM pg_database "
                "WHERE datname = current_database()"
            )
            assert cursor.fetchone() == ("C", "C")
            for setting, expected in {
                "server_encoding": "UTF8",
                "data_checksums": "on",
                "listen_addresses": "127.0.0.1",
                "password_encryption": "scram-sha-256",
            }.items():
                cursor.execute("SELECT current_setting(%s)", (setting,))
                assert cursor.fetchone() == (expected,)
            cursor.execute("SELECT DISTINCT auth_method FROM pg_hba_file_rules")
            assert cursor.fetchall() == [("scram-sha-256",)]
            cursor.execute("CREATE TABLE retained_value (value text NOT NULL)")
            cursor.execute(
                "INSERT INTO retained_value VALUES (%s)", ("retained across restart",)
            )
        retained = {
            name: (tmp_path / name).read_bytes()
            for name in (".env", ".postgres.password", ".postgres.k-recall-owner.json")
        }
        manager.stop()
        assert manager.status() is False
        manager.start()
        manager.init()
        assert manager.status() is True
        with (
            closing(psycopg2.connect(database_url)) as connection,
            connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT value FROM retained_value")
            assert cursor.fetchall() == [("retained across restart",)]
        assert {name: (tmp_path / name).read_bytes() for name in retained} == retained
    finally:
        if (tmp_path / "postgres/PG_VERSION").is_file():
            manager.stop()
    assert manager.status() is False
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


def _marked_manager(
    project: Path, port: int, *, state: str = "initialized", major: int = 18
) -> LocalDatabaseManager:
    data_dir = project / "postgres"
    data_dir.mkdir()
    (data_dir / "PG_VERSION").write_bytes(b"18\n")
    (data_dir / "retained-data").write_bytes(b"retained database contents")
    marker = {
        "project_root": str(project.resolve()),
        "data_dir": str(data_dir.resolve()),
        "postgres_major": major,
        "port": port,
        "state": state,
    }
    (project / ".postgres.k-recall-owner.json").write_text(
        f"{json.dumps(marker)}\n", encoding="utf-8"
    )
    for name in (".env", ".postgres.password", "postgres.log"):
        path = project / name
        path.write_bytes(b"retained private bytes\n")
        path.chmod(0o600)
    return LocalDatabaseManager(project, data_dir, port)


def _snapshot_files(root: Path) -> dict[str, tuple[int, bytes | str | None]]:
    result: dict[str, tuple[int, bytes | str | None]] = {}
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        content = (
            str(path.readlink())
            if stat.S_ISLNK(mode)
            else path.read_bytes()
            if stat.S_ISREG(mode)
            else None
        )
        result[str(path.relative_to(root))] = (mode, content)
    return result


def _operate(manager: LocalDatabaseManager, operation: str) -> bool | None:
    return {
        "init": manager.init,
        "start": manager.start,
        "status": manager.status,
        "stop": manager.stop,
    }[operation]()


@pytest.mark.parametrize("leave_empty_data_dir", [False, True])
def test_init_retries_owned_interrupted_initialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    leave_empty_data_dir: bool,
) -> None:
    port = _available_port()
    assert port not in {5432, 55_432}
    data_dir = tmp_path / "postgres"
    env_file = tmp_path / ".env"
    env_file.write_text("KEEP_EXISTING=true\n", encoding="utf-8")
    manager = LocalDatabaseManager(tmp_path, data_dir, port)

    _interrupt_initdb(manager, data_dir, monkeypatch, leave_empty_data_dir)
    password_file = tmp_path / ".postgres.password"
    password_bytes = password_file.read_bytes()
    env_bytes = env_file.read_bytes()

    try:
        manager.init()

        assert manager.status() is True
        assert password_file.read_bytes() == password_bytes
        assert env_file.read_bytes() == env_bytes
        marker = json.loads(
            (tmp_path / ".postgres.k-recall-owner.json").read_text(encoding="utf-8")
        )
        assert marker["state"] == "initialized"
    finally:
        if (data_dir / "PG_VERSION").is_file():
            manager.stop()


def test_init_refuses_owned_nonempty_partial_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "postgres"
    manager = LocalDatabaseManager(tmp_path, data_dir, _available_port())
    _interrupt_initdb(manager, data_dir, monkeypatch, leave_empty_data_dir=True)
    partial_file = data_dir / "partial-state"
    partial_file.write_bytes(b"retain this state")
    marker_file = tmp_path / ".postgres.k-recall-owner.json"
    password_file = tmp_path / ".postgres.password"
    retained_bytes = (
        marker_file.read_bytes(),
        password_file.read_bytes(),
        partial_file.read_bytes(),
    )

    with pytest.raises(LocalDatabaseError, match="inspect the retained data directory"):
        manager.init()

    assert (
        marker_file.read_bytes(),
        password_file.read_bytes(),
        partial_file.read_bytes(),
    ) == retained_bytes


@pytest.mark.parametrize(
    ("marker_key", "marker_value", "message"),
    [
        ("port", 0, "ownership marker does not match"),
        ("state", "unknown", "ownership marker is invalid"),
        ("state", [], "ownership marker is invalid"),
    ],
)
def test_init_refuses_mismatched_or_unknown_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_key: str,
    marker_value: object,
    message: str,
) -> None:
    data_dir = tmp_path / "postgres"
    manager = LocalDatabaseManager(tmp_path, data_dir, _available_port())
    _interrupt_initdb(manager, data_dir, monkeypatch, leave_empty_data_dir=False)
    marker_file = tmp_path / ".postgres.k-recall-owner.json"
    password_file = tmp_path / ".postgres.password"
    marker = json.loads(marker_file.read_text(encoding="utf-8"))
    marker[marker_key] = marker_value
    marker_file.write_text(f"{json.dumps(marker, sort_keys=True)}\n", encoding="utf-8")
    marker_bytes = marker_file.read_bytes()
    password_bytes = password_file.read_bytes()

    with pytest.raises(LocalDatabaseError, match=message):
        manager.init()

    assert marker_file.read_bytes() == marker_bytes
    assert password_file.read_bytes() == password_bytes


@pytest.mark.parametrize("symlink_password", [False, True])
def test_init_refuses_missing_or_symlink_password(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symlink_password: bool,
) -> None:
    data_dir = tmp_path / "postgres"
    manager = LocalDatabaseManager(tmp_path, data_dir, _available_port())
    _interrupt_initdb(manager, data_dir, monkeypatch, leave_empty_data_dir=False)
    marker_file = tmp_path / ".postgres.k-recall-owner.json"
    password_file = tmp_path / ".postgres.password"
    password_file.unlink()
    target_file = tmp_path / "retained-target"
    if symlink_password:
        target_file.write_bytes(b"do not change")
        password_file.symlink_to(target_file)
    marker_bytes = marker_file.read_bytes()

    expected = "symlink destination" if symlink_password else "password file is missing"
    with pytest.raises(LocalDatabaseError, match=expected):
        manager.init()

    assert marker_file.read_bytes() == marker_bytes
    if symlink_password:
        assert target_file.read_bytes() == b"do not change"


def _available_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    return port


def _interrupt_initdb(
    manager: LocalDatabaseManager,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    leave_empty_data_dir: bool,
) -> None:
    run = subprocess.run

    def fail_initdb(
        command: list[str], *, check: bool, capture_output: bool, text: bool
    ) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).name != "initdb" or command[1:] == ["--version"]:
            return run(command, check=check, capture_output=capture_output, text=text)
        if leave_empty_data_dir:
            data_dir.mkdir()
        return subprocess.CompletedProcess(command, 1, "", "interrupted initdb")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", fail_initdb)
        with pytest.raises(LocalDatabaseError, match="partial state was retained"):
            manager.init()


def test_credentials_command_preserves_settings_and_never_prints_secrets(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    original = (
        b"# Keep database options exactly.\r\n"
        b"DATABASE_URL=retained\r\nCUSTOM='two words'"
    )
    env_file.write_bytes(original)
    result = subprocess.run(
        ["k-recall-local", "credentials"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    client_file = tmp_path / ".local/publish.env"
    client_values = dotenv_values(client_file)
    token = client_values["KRECALL_TOKEN"]
    assert token is not None
    assert len(token) == 43
    digest = token_digest(token)
    assert client_values["KRECALL_URL"] == "http://127.0.0.1:8000"
    assert (
        env_file.read_bytes()
        == original + f"\nPUBLISH_TOKEN_SHA256={digest}\n".encode("ascii")
    )
    assert token not in result.stdout + result.stderr
    assert digest not in result.stdout + result.stderr
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(client_file.stat().st_mode) == 0o600
    saved = (env_file.read_bytes(), client_file.read_bytes())
    create_owner_credentials(tmp_path)
    assert (env_file.read_bytes(), client_file.read_bytes()) == saved


def test_credential_file_is_private_before_first_secret_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_bytes(b"DATABASE_URL=retained\n")
    real_open = os.open
    opened: list[tuple[int, int]] = []

    def observe_open(path: Path, flags: int, mode: int = 0o777) -> int:
        descriptor = real_open(path, flags, mode)
        if path.name == "publish.env":
            metadata = os.fstat(descriptor)
            opened.append((stat.S_IMODE(metadata.st_mode), metadata.st_size))
        return descriptor

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observe_open)
        create_owner_credentials(tmp_path)
    assert opened == [(0o600, 0)]


@pytest.mark.parametrize("target", [".local", ".local/publish.env", ".env"])
def test_credentials_reject_symlink_destinations_without_modifying_targets(
    tmp_path: Path, target: str
) -> None:
    retained = tmp_path / "retained"
    retained.write_bytes(b"untouched")
    destination = tmp_path / target
    destination.parent.mkdir(exist_ok=True)
    destination.symlink_to(retained)
    if target != ".env":
        (tmp_path / ".env").write_bytes(b"DATABASE_URL=retained\n")
    with pytest.raises(LocalDatabaseError, match="symlinks"):
        create_owner_credentials(tmp_path)
    assert retained.read_bytes() == b"untouched"


@pytest.mark.parametrize(
    "failure",
    [
        "missing_client",
        "missing_digest",
        "wrong_digest",
        "invalid_token",
        "duplicate_digest",
        "duplicate_token",
        "unsafe_url",
    ],
)
def test_credentials_refuse_partial_or_mismatched_pairs_without_rotation(
    tmp_path: Path, failure: str
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"DATABASE_URL=retained\n")
    create_owner_credentials(tmp_path)
    client_file = tmp_path / ".local/publish.env"
    server = env_file.read_bytes()
    client = client_file.read_bytes()
    if failure == "missing_client":
        client_file.unlink()
    elif failure == "missing_digest":
        env_file.write_bytes(b"DATABASE_URL=retained\n")
    elif failure == "wrong_digest":
        env_file.write_bytes(b"PUBLISH_TOKEN_SHA256=" + b"a" * 64 + b"\n")
    elif failure == "invalid_token":
        client_file.write_bytes(
            b"KRECALL_TOKEN=invalid\nKRECALL_URL=http://127.0.0.1:8000\n"
        )
    elif failure == "duplicate_digest":
        env_file.write_bytes(server + server)
    elif failure == "duplicate_token":
        client_file.write_bytes(client + client)
    else:
        client_file.write_bytes(
            client.replace(b"http://127.0.0.1:8000", b"http://other.example")
        )
    saved = (
        env_file.read_bytes(),
        client_file.read_bytes() if client_file.exists() else None,
    )
    with pytest.raises(
        LocalDatabaseError, match=r"inspect \.env and \.local/publish\.env"
    ) as caught:
        create_owner_credentials(tmp_path)
    assert (
        env_file.read_bytes(),
        client_file.read_bytes() if client_file.exists() else None,
    ) == saved
    assert "KRECALL_TOKEN=" not in str(caught.value)


@pytest.fixture
def credential_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    for name in tuple(os.environ):
        if name.lower() == "publish_token_sha256":
            monkeypatch.delenv(name)
    return tmp_path


@pytest.mark.parametrize(
    "server_key",
    ["PUBLISH_TOKEN_SHA256", "publish_token_sha256", "Publish_Token_Sha256"],
)
@pytest.mark.parametrize("value_kind", ["valid", "invalid", "empty", "bare"])
def test_credentials_refuse_case_variant_server_only_settings(
    credential_project: Path, owner_token: str, server_key: str, value_kind: str
) -> None:
    digest = {
        "valid": token_digest(owner_token),
        "invalid": "invalid-digest",
        "empty": "",
        "bare": None,
    }[value_kind]
    setting = server_key if digest is None else f"{server_key}={digest}"
    original = f"DATABASE_URL=retained\r\n{setting}\r\n".encode("ascii")
    env_file = credential_project / ".env"
    env_file.write_bytes(original)
    expected = None if digest is None else SecretStr(digest)
    assert Settings().publish_token_sha256 == expected

    with pytest.raises(LocalDatabaseError, match="incomplete or inconsistent"):
        create_owner_credentials(credential_project)

    assert Settings().publish_token_sha256 == expected
    assert env_file.read_bytes() == original
    assert not (credential_project / ".local/publish.env").exists()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("server_key", ["publish_token_sha256", "Publish_Token_Sha256"])
@pytest.mark.parametrize("has_matching_digest", [False, True])
def test_credentials_preserve_case_variant_pairs(
    credential_project: Path, server_key: str, has_matching_digest: bool
) -> None:
    env_file = credential_project / ".env"
    env_file.write_bytes(b"DATABASE_URL=retained\n")
    create_owner_credentials(credential_project)
    client_file = credential_project / ".local/publish.env"
    token = dotenv_values(client_file)["KRECALL_TOKEN"]
    assert token is not None
    digest = token_digest(token) if has_matching_digest else "0" * 64
    server = f"DATABASE_URL=retained\n{server_key}={digest}\n".encode("ascii")
    env_file.write_bytes(server)
    client = client_file.read_bytes()
    expected = SecretStr(digest)
    assert Settings().publish_token_sha256 == expected

    if has_matching_digest:
        create_owner_credentials(credential_project)
    else:
        with pytest.raises(LocalDatabaseError, match="incomplete or inconsistent"):
            create_owner_credentials(credential_project)

    assert Settings().publish_token_sha256 == expected
    assert env_file.read_bytes() == server
    assert client_file.read_bytes() == client
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(client_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("server_key", ["publish_token_sha256", "Publish_Token_Sha256"])
@pytest.mark.parametrize("has_matching_digest", [False, True])
def test_credentials_refuse_case_variant_duplicate_server_keys(
    credential_project: Path, server_key: str, has_matching_digest: bool
) -> None:
    env_file = credential_project / ".env"
    env_file.write_bytes(b"DATABASE_URL=retained\n")
    create_owner_credentials(credential_project)
    client_file = credential_project / ".local/publish.env"
    digest = dotenv_values(env_file)["PUBLISH_TOKEN_SHA256"]
    duplicate_digest = digest if has_matching_digest else "0" * 64
    server = env_file.read_bytes() + f"{server_key}={duplicate_digest}\n".encode(
        "ascii"
    )
    env_file.write_bytes(server)
    client = client_file.read_bytes()

    with pytest.raises(LocalDatabaseError, match="duplicate credential settings"):
        create_owner_credentials(credential_project)

    assert env_file.read_bytes() == server
    assert client_file.read_bytes() == client
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(client_file.stat().st_mode) == 0o600


def test_interrupted_credentials_require_explicit_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"DATABASE_URL=retained\n")

    def fail_sync(descriptor: int) -> None:
        raise OSError("private-filesystem-detail")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(LocalDatabaseError) as caught:
            create_owner_credentials(tmp_path)
    assert "private-filesystem-detail" not in str(caught.value)
    client_file = tmp_path / ".local/publish.env"
    retained = client_file.read_bytes()
    assert env_file.read_bytes() == b"DATABASE_URL=retained\n"
    with pytest.raises(LocalDatabaseError, match="incomplete or inconsistent"):
        create_owner_credentials(tmp_path)
    assert client_file.read_bytes() == retained
