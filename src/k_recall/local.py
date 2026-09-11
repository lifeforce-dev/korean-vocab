"""Guarded native PostgreSQL lifecycle commands for local development."""

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Final, cast

import psycopg2
from dotenv.parser import parse_stream
from psycopg2 import sql
from sqlalchemy import URL

from k_recall.auth import token_digest

__all__ = [
    "LocalDatabaseError",
    "LocalDatabaseManager",
    "create_owner_credentials",
    "main",
]

POSTGRES_MAJOR: Final = 18
DEFAULT_PORT: Final = 55_432
DATABASE_USER: Final = "k_recall"
DATABASE_NAMES: Final = ("k_recall_dev", "k_recall_test")


class LocalDatabaseError(RuntimeError):
    """Report a guarded local database command failure."""


@dataclass(frozen=True, slots=True)
class LocalPaths:
    """Name every file owned by one project-local PostgreSQL cluster."""

    project_root: Path
    data_dir: Path
    marker_file: Path
    password_file: Path
    log_file: Path
    env_file: Path


class LocalDatabaseManager:
    """Manage only a marked PostgreSQL cluster below the project directory."""

    _paths: LocalPaths
    _port: int

    def __init__(self, project_root: Path, data_dir: Path, port: int) -> None:
        root = project_root.resolve()
        original_data_dir = data_dir if data_dir.is_absolute() else root / data_dir
        self._reject_symlink_components(root, original_data_dir)
        resolved_data_dir = original_data_dir.resolve(strict=False)
        if not resolved_data_dir.is_relative_to(root):
            raise LocalDatabaseError("the data directory must be inside the project")
        if not 1 <= port <= 65_535:
            raise LocalDatabaseError("the PostgreSQL port must be between 1 and 65535")

        parent = resolved_data_dir.parent
        self._paths = LocalPaths(
            project_root=root,
            data_dir=resolved_data_dir,
            marker_file=parent / f".{resolved_data_dir.name}.k-recall-owner.json",
            password_file=parent / f".{resolved_data_dir.name}.password",
            log_file=parent / f"{resolved_data_dir.name}.log",
            env_file=root / ".env",
        )
        self._port = port

    def init(self) -> None:
        """Initialize, start, and create both project databases without resets."""
        self._reject_symlink_components(self._paths.project_root, self._paths.data_dir)
        marker = self._read_marker()
        if self._paths.data_dir.exists() and marker is None:
            raise LocalDatabaseError("refusing an unmarked existing data directory")

        has_cluster = False
        if marker is not None:
            self._validate_marker(marker)
            self._validate_password_file()
            state = marker.get("state")
            if not isinstance(state, str) or state not in {
                "initializing",
                "initialized",
            }:
                raise LocalDatabaseError("the cluster ownership marker is invalid")
            has_cluster = self._validate_data_version(
                allow_missing=state == "initializing"
            )

        binary_dir = self._verify_postgres_version()
        if marker is None:
            if self._port_has_server():
                raise LocalDatabaseError(
                    f"port {self._port} is already in use; choose --port"
                )
            self._paths.data_dir.parent.mkdir(parents=True, exist_ok=True)
            password = secrets.token_urlsafe(32)
            self._write_protected(self._paths.password_file, f"{password}\n")
            self._write_marker("initializing")
            self._initialize_cluster(binary_dir)
            self._write_marker("initialized")
        else:
            state = marker.get("state")
            if state == "initializing" and not has_cluster:
                if self._port_has_server():
                    raise LocalDatabaseError(
                        f"port {self._port} is already in use; choose --port"
                    )
                self._initialize_cluster(binary_dir)
                self._write_marker("initialized")
            elif state == "initializing":
                self._write_marker("initialized")

        self.start()
        self._create_databases()
        self._write_env_if_absent()

    def start(self) -> None:
        """Start the marked cluster on its recorded loopback port."""
        self._require_initialized_marker()
        binary_dir = self._verify_postgres_version()
        if self._is_running(binary_dir):
            return
        if self._port_has_server():
            raise LocalDatabaseError(f"port {self._port} is already in use")
        self._run(
            [
                str(binary_dir / "pg_ctl"),
                "-D",
                str(self._paths.data_dir),
                "-l",
                str(self._paths.log_file),
                "-o",
                f"-p {self._port} -h 127.0.0.1",
                "start",
                "-w",
            ],
            "PostgreSQL failed to start; inspect the project-local log",
        )

    def status(self) -> bool:
        """Return whether the marked project cluster is running."""
        self._require_initialized_marker()
        binary_dir = self._verify_postgres_version()
        return self._is_running(binary_dir)

    def stop(self) -> None:
        """Stop only the cluster whose marker matches this project and port."""
        self._require_initialized_marker()
        binary_dir = self._verify_postgres_version()
        if not self._is_running(binary_dir):
            return
        self._run(
            [
                str(binary_dir / "pg_ctl"),
                "-D",
                str(self._paths.data_dir),
                "stop",
                "-m",
                "fast",
                "-w",
            ],
            "PostgreSQL failed to stop",
        )

    def _initialize_cluster(self, binary_dir: Path) -> None:
        if self._paths.data_dir.exists() and (
            not self._paths.data_dir.is_dir() or any(self._paths.data_dir.iterdir())
        ):
            raise LocalDatabaseError(
                "marked initialization is incomplete; inspect the retained "
                "data directory"
            )
        self._run(
            [
                str(binary_dir / "initdb"),
                "-D",
                str(self._paths.data_dir),
                "--username",
                DATABASE_USER,
                "--auth-host",
                "scram-sha-256",
                "--auth-local",
                "scram-sha-256",
                "--pwfile",
                str(self._paths.password_file),
                "--encoding",
                "UTF8",
                "--no-locale",
                "--no-clean",
            ],
            "PostgreSQL initialization failed; partial state was retained",
        )
        self._validate_data_version()

    def _validate_password_file(self) -> None:
        self._reject_symlink_file(self._paths.password_file)
        if not self._paths.password_file.is_file():
            raise LocalDatabaseError("the marked cluster password file is missing")

    def _create_databases(self) -> None:
        password = self._paths.password_file.read_text(encoding="utf-8").strip()
        try:
            connection = psycopg2.connect(
                host="127.0.0.1",
                port=self._port,
                user=DATABASE_USER,
                password=password,
                dbname="postgres",
            )
        except psycopg2.Error as error:
            raise LocalDatabaseError(
                "could not connect to the project database"
            ) from error
        try:
            connection.autocommit = True
            with connection.cursor() as cursor:
                for database_name in DATABASE_NAMES:
                    cursor.execute(
                        "SELECT 1 FROM pg_database WHERE datname = %s",
                        (database_name,),
                    )
                    if cursor.fetchone() is None:
                        cursor.execute(
                            sql.SQL("CREATE DATABASE {}").format(
                                sql.Identifier(database_name)
                            )
                        )
        except psycopg2.Error as error:
            raise LocalDatabaseError("could not create project databases") from error
        finally:
            connection.close()

    def _write_env_if_absent(self) -> None:
        if self._paths.env_file.exists():
            return
        password = self._paths.password_file.read_text(encoding="utf-8").strip()
        urls = [
            URL.create(
                "postgresql",
                username=DATABASE_USER,
                password=password,
                host="127.0.0.1",
                port=self._port,
                database=database_name,
            ).render_as_string(hide_password=False)
            for database_name in DATABASE_NAMES
        ]
        content = f"DATABASE_URL={urls[0]}\nTEST_DATABASE_URL={urls[1]}\n"
        self._write_protected(self._paths.env_file, content)

    def _read_marker(self) -> dict[str, object] | None:
        self._reject_symlink_file(self._paths.marker_file)
        if not self._paths.marker_file.exists():
            return None
        try:
            loaded: object = json.loads(
                self._paths.marker_file.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as error:
            raise LocalDatabaseError(
                "the cluster ownership marker is invalid"
            ) from error
        if not isinstance(loaded, dict):
            raise LocalDatabaseError("the cluster ownership marker is invalid")
        marker = cast("dict[object, object]", loaded)
        if not all(isinstance(key, str) for key in marker):
            raise LocalDatabaseError("the cluster ownership marker is invalid")
        return {key: value for key, value in marker.items() if isinstance(key, str)}

    def _validate_marker(self, marker: dict[str, object]) -> None:
        expected = {
            "project_root": str(self._paths.project_root),
            "data_dir": str(self._paths.data_dir),
            "port": self._port,
        }
        if any(marker.get(key) != value for key, value in expected.items()):
            raise LocalDatabaseError("the cluster ownership marker does not match")
        if marker.get("postgres_major") != POSTGRES_MAJOR:
            raise LocalDatabaseError(
                f"the ownership marker must record PostgreSQL {POSTGRES_MAJOR}; "
                "major versions require a separately planned migration"
            )

    def _require_initialized_marker(self) -> None:
        self._reject_symlink_components(self._paths.project_root, self._paths.data_dir)
        marker = self._read_marker()
        if marker is None or marker.get("state") != "initialized":
            raise LocalDatabaseError("refusing to operate on an unmarked cluster")
        self._validate_marker(marker)
        self._validate_data_version()

    def _validate_data_version(self, *, allow_missing: bool = False) -> bool:
        version_file = self._paths.data_dir / "PG_VERSION"
        failure = (
            "PG_VERSION must be a readable regular file containing a PostgreSQL "
            "major version; "
            "inspect the retained data directory"
        )
        try:
            metadata = version_file.lstat()
        except FileNotFoundError as error:
            if allow_missing:
                return False
            raise LocalDatabaseError(failure) from error
        except OSError as error:
            raise LocalDatabaseError(failure) from error
        if not stat.S_ISREG(metadata.st_mode):
            raise LocalDatabaseError(failure)
        try:
            version = version_file.read_text(encoding="ascii")
        except (OSError, UnicodeError) as error:
            raise LocalDatabaseError(failure) from error
        if re.fullmatch(r"[0-9]+\n?", version) is None:
            raise LocalDatabaseError(failure)
        if version.removesuffix("\n") != str(POSTGRES_MAJOR):
            raise LocalDatabaseError(
                f"PG_VERSION must record PostgreSQL {POSTGRES_MAJOR}; "
                "major versions require a separately planned migration"
            )
        return True

    def _write_marker(self, state: str) -> None:
        marker = {
            "project_root": str(self._paths.project_root),
            "data_dir": str(self._paths.data_dir),
            "postgres_major": POSTGRES_MAJOR,
            "port": self._port,
            "state": state,
        }
        self._write_protected(
            self._paths.marker_file,
            f"{json.dumps(marker, sort_keys=True)}\n",
        )

    def _verify_postgres_version(self) -> Path:
        executable = shutil.which("pg_ctl")
        if executable is None:
            raise LocalDatabaseError("required PostgreSQL binary is missing: pg_ctl")
        try:
            binary_dir = Path(executable).resolve(strict=True).parent
        except OSError as error:
            raise LocalDatabaseError("could not resolve PostgreSQL pg_ctl") from error
        for name in ("pg_ctl", "initdb", "postgres"):
            binary = binary_dir / name
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise LocalDatabaseError(
                    f"required PostgreSQL binary is missing or not executable: {name}; "
                    f"put the complete PostgreSQL {POSTGRES_MAJOR} bin directory "
                    "first on PATH"
                )
            try:
                result = subprocess.run(
                    [str(binary), "--version"],
                    check=False,
                    capture_output=True,
                    text=True,
                )
            except (OSError, UnicodeError) as error:
                raise LocalDatabaseError(
                    f"could not determine the PostgreSQL version for {name}"
                ) from error
            match = re.search(r"PostgreSQL\) ([0-9]+)\.", result.stdout)
            if result.returncode != 0 or match is None:
                raise LocalDatabaseError(
                    f"could not determine the PostgreSQL version for {name}"
                )
            if match.group(1) != str(POSTGRES_MAJOR):
                raise LocalDatabaseError(
                    f"PostgreSQL {POSTGRES_MAJOR} is required for {name}; "
                    "put its complete bin directory first on PATH"
                )
        return binary_dir

    def _is_running(self, binary_dir: Path) -> bool:
        result = subprocess.run(
            [str(binary_dir / "pg_ctl"), "-D", str(self._paths.data_dir), "status"],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    def _port_has_server(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self._port), timeout=0.25):
                return True
        except OSError:
            return False

    @staticmethod
    def _reject_symlink_components(project_root: Path, data_dir: Path) -> None:
        try:
            relative = data_dir.relative_to(project_root)
        except ValueError as error:
            raise LocalDatabaseError(
                "the data directory must be inside the project"
            ) from error
        current = project_root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise LocalDatabaseError(
                    "the data directory path must not use symlinks"
                )

    @staticmethod
    def _reject_symlink_file(path: Path) -> None:
        if path.is_symlink():
            raise LocalDatabaseError(f"refusing symlink destination: {path.name}")

    @staticmethod
    def _run(command: list[str], failure_message: str) -> None:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise LocalDatabaseError(failure_message)

    @staticmethod
    def _write_protected(path: Path, content: str) -> None:
        LocalDatabaseManager._reject_symlink_file(path)
        path.write_text(content, encoding="utf-8", newline="\n")
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="k-recall-local")
    parser.add_argument(
        "command", choices=("init", "start", "status", "stop", "credentials")
    )
    parser.add_argument("--data-dir", type=Path, default=Path(".local/postgres"))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser


def create_owner_credentials(project_root: Path) -> None:
    """Create a protected local token/digest pair once, preserving database settings."""
    root = project_root.resolve()
    local_dir = root / ".local"
    client_file = local_dir / "publish.env"
    env_file = root / ".env"
    for path in (local_dir, client_file, env_file):
        if path.is_symlink():
            raise LocalDatabaseError("credential paths must not use symlinks")
    if not env_file.is_file():
        raise LocalDatabaseError("run k-recall-local init before creating credentials")
    try:
        local_dir.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(env_file, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r+b") as server:
            _protect_credential_file(server.fileno())
            existing = server.read()
            server_values = _credential_values(
                existing, frozenset({"PUBLISH_TOKEN_SHA256"})
            )
            if client_file.exists() or server_values:
                _validate_credential_pair(client_file, server_values)
                return

            token = secrets.token_urlsafe(32)
            client_descriptor = os.open(
                client_file, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(client_descriptor, "wb") as client:
                _protect_credential_file(client.fileno())
                client.write(
                    f"KRECALL_URL=http://127.0.0.1:8000\nKRECALL_TOKEN={token}\n".encode(
                        "ascii"
                    )
                )
                client.flush()
                os.fsync(client.fileno())
            separator = b"" if not existing or existing.endswith(b"\n") else b"\n"
            server.write(
                separator
                + f"PUBLISH_TOKEN_SHA256={token_digest(token)}\n".encode("ascii")
            )
            server.flush()
            os.fsync(server.fileno())
    except (OSError, UnicodeError) as error:
        raise LocalDatabaseError(
            "credential files could not be read or written; "
            "inspect .env and .local/publish.env"
        ) from error


def _protect_credential_file(descriptor: int) -> None:
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != os.getuid()
    ):
        raise LocalDatabaseError(
            "credential paths must be regular files owned only by the current user"
        )
    os.fchmod(descriptor, 0o600)


def _credential_values(content: bytes, names: frozenset[str]) -> dict[str, str | None]:
    values: dict[str, str | None] = {}
    for binding in parse_stream(StringIO(content.decode("utf-8"))):
        if binding.error:
            raise LocalDatabaseError(
                "credential environment files must contain valid dotenv settings"
            )
        name = binding.key
        if name is not None and name.lower() == "publish_token_sha256":
            name = "PUBLISH_TOKEN_SHA256"
        if name in names:
            if name in values:
                raise LocalDatabaseError(
                    "duplicate credential settings; inspect .env and .local/publish.env"
                )
            values[name] = binding.value
    return values


def _validate_credential_pair(
    client_file: Path, server_values: dict[str, str | None]
) -> None:
    failure = (
        "credential pair is incomplete or inconsistent; inspect .env and "
        ".local/publish.env before explicit rotation"
    )
    if not client_file.is_file() or "PUBLISH_TOKEN_SHA256" not in server_values:
        raise LocalDatabaseError(failure)
    descriptor = os.open(client_file, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as client:
        _protect_credential_file(client.fileno())
        client_values = _credential_values(
            client.read(), frozenset({"KRECALL_URL", "KRECALL_TOKEN"})
        )
    token = client_values.get("KRECALL_TOKEN")
    digest = server_values.get("PUBLISH_TOKEN_SHA256")
    if (
        token is None
        or re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None
        or digest is None
        or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None
        or client_values.get("KRECALL_URL") != "http://127.0.0.1:8000"
        or not secrets.compare_digest(token_digest(token), digest.lower())
    ):
        raise LocalDatabaseError(failure)


def main() -> int:
    """Run a guarded local PostgreSQL lifecycle command."""
    arguments = _parser().parse_args()
    try:
        if arguments.command == "credentials":
            create_owner_credentials(Path.cwd())
            sys.stdout.write(
                "Owner credentials are ready in .local/publish.env; "
                "restart the application to load the server digest.\n"
            )
            return 0
        manager = LocalDatabaseManager(Path.cwd(), arguments.data_dir, arguments.port)
        if arguments.command == "init":
            manager.init()
            sys.stdout.write("Project PostgreSQL is initialized and running.\n")
        elif arguments.command == "start":
            manager.start()
            sys.stdout.write("Project PostgreSQL is running.\n")
        elif arguments.command == "status":
            is_running = manager.status()
            state = "running" if is_running else "stopped"
            sys.stdout.write(f"Project PostgreSQL is {state}.\n")
            return 0 if is_running else 1
        else:
            manager.stop()
            sys.stdout.write("Project PostgreSQL is stopped.\n")
    except LocalDatabaseError as error:
        sys.stderr.write(f"Local database error: {error}\n")
        return 1
    return 0
