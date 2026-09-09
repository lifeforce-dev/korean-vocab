"""Guarded native PostgreSQL lifecycle commands for local development."""

import argparse
import json
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

import psycopg2
from psycopg2 import sql
from sqlalchemy import URL

__all__ = ["LocalDatabaseError", "LocalDatabaseManager", "main"]

POSTGRES_MAJOR: Final = 16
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
        self._verify_postgres_version()
        self._reject_symlink_components(self._paths.project_root, self._paths.data_dir)
        marker = self._read_marker()
        if self._paths.data_dir.exists() and marker is None:
            raise LocalDatabaseError("refusing an unmarked existing data directory")

        if marker is None:
            if self._port_has_server():
                raise LocalDatabaseError(
                    f"port {self._port} is already in use; choose --port"
                )
            self._paths.data_dir.parent.mkdir(parents=True, exist_ok=True)
            password = secrets.token_urlsafe(32)
            self._write_protected(self._paths.password_file, f"{password}\n")
            self._write_marker("initializing")
            self._initialize_cluster()
            self._write_marker("initialized")
        else:
            self._validate_marker(marker)
            self._validate_password_file()
            state = marker.get("state")
            if not isinstance(state, str) or state not in {
                "initializing",
                "initialized",
            }:
                raise LocalDatabaseError("the cluster ownership marker is invalid")

            has_cluster = (self._paths.data_dir / "PG_VERSION").is_file()
            if state == "initializing" and not has_cluster:
                if self._port_has_server():
                    raise LocalDatabaseError(
                        f"port {self._port} is already in use; choose --port"
                    )
                self._initialize_cluster()
                self._write_marker("initialized")
            elif not has_cluster:
                raise LocalDatabaseError(
                    "marked initialization is incomplete; inspect the retained "
                    "data directory"
                )
            elif state == "initializing":
                self._write_marker("initialized")

        self.start()
        self._create_databases()
        self._write_env_if_absent()

    def start(self) -> None:
        """Start the marked cluster on its recorded loopback port."""
        self._verify_postgres_version()
        marker = self._require_initialized_marker()
        self._validate_marker(marker)
        if self._is_running():
            return
        if self._port_has_server():
            raise LocalDatabaseError(f"port {self._port} is already in use")
        self._run(
            [
                self._binary("pg_ctl"),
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
        marker = self._require_initialized_marker()
        self._validate_marker(marker)
        return self._is_running()

    def stop(self) -> None:
        """Stop only the cluster whose marker matches this project and port."""
        marker = self._require_initialized_marker()
        self._validate_marker(marker)
        if not self._is_running():
            return
        self._run(
            [
                self._binary("pg_ctl"),
                "-D",
                str(self._paths.data_dir),
                "stop",
                "-m",
                "fast",
                "-w",
            ],
            "PostgreSQL failed to stop",
        )

    def _initialize_cluster(self) -> None:
        if self._paths.data_dir.exists() and (
            not self._paths.data_dir.is_dir() or any(self._paths.data_dir.iterdir())
        ):
            raise LocalDatabaseError(
                "marked initialization is incomplete; inspect the retained "
                "data directory"
            )
        self._run(
            [
                self._binary("initdb"),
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
            "postgres_major": POSTGRES_MAJOR,
            "port": self._port,
        }
        if any(marker.get(key) != value for key, value in expected.items()):
            raise LocalDatabaseError("the cluster ownership marker does not match")

    def _require_initialized_marker(self) -> dict[str, object]:
        marker = self._read_marker()
        if marker is None or marker.get("state") != "initialized":
            raise LocalDatabaseError("refusing to operate on an unmarked cluster")
        if not (self._paths.data_dir / "PG_VERSION").is_file():
            raise LocalDatabaseError(
                "the marked PostgreSQL data directory is incomplete"
            )
        return marker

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

    def _verify_postgres_version(self) -> None:
        result = subprocess.run(
            [self._binary("pg_ctl"), "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        match = re.search(r"PostgreSQL\) (\d+)\.", result.stdout)
        if result.returncode != 0 or match is None:
            raise LocalDatabaseError("could not determine the PostgreSQL version")
        if int(match.group(1)) != POSTGRES_MAJOR:
            raise LocalDatabaseError(f"PostgreSQL {POSTGRES_MAJOR} is required")

    def _is_running(self) -> bool:
        result = subprocess.run(
            [self._binary("pg_ctl"), "-D", str(self._paths.data_dir), "status"],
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
    def _binary(name: str) -> str:
        executable = shutil.which(name)
        if executable is None:
            raise LocalDatabaseError(f"required PostgreSQL binary is missing: {name}")
        return executable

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
    parser.add_argument("command", choices=("init", "start", "status", "stop"))
    parser.add_argument("--data-dir", type=Path, default=Path(".local/postgres"))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser


def main() -> int:
    """Run a guarded local PostgreSQL lifecycle command."""
    arguments = _parser().parse_args()
    try:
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
