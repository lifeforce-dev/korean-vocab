"""HTTP client for safe, revision-aware corpus publishing."""

import argparse
import ipaddress
import json
import logging
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO, cast

import httpx
from pydantic import BaseModel, Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic_settings.exceptions import SettingsError

from k_recall.schemas import (
    MAX_REVISION,
    CorpusResponse,
    PublicationRequest,
    PublicationSummary,
    RestoreRequest,
    RevisionHistory,
)

__all__ = ["main"]

logger = logging.getLogger(__name__)

_DEFAULT_SETTINGS_FILE = Path(".local/publish.env")
_MAX_DRAFT_BYTES = 2 * 1024 * 1024
_TIMEOUT_SECONDS = 10.0
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9\-._~+/]+=*")
_KNOWN_FIELDS = frozenset(
    {
        "allow_deletions",
        "aside",
        "body",
        "confusable",
        "corpus",
        "description",
        "entries",
        "expected_revision",
        "extra",
        "focus",
        "gloss",
        "group",
        "groups",
        "hangul",
        "heardAs",
        "id",
        "label",
        "message",
        "notes",
        "related",
        "roman",
        "schema_version",
        "tone",
        "translation",
        "unconfirmed",
        "usages",
    }
)


class ClientError(Exception):
    """Report a sanitized command failure with its stable exit status."""

    exit_code: int

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class ClientSettings(BaseSettings):
    """Load only publishing-client settings from environment and its env file."""

    model_config = SettingsConfigDict(
        env_file=_DEFAULT_SETTINGS_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    url: str | None = Field(default=None, validation_alias="KRECALL_URL")
    token: SecretStr | None = Field(
        default=None, validation_alias="KRECALL_TOKEN", repr=False
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="k-recall-publish")
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch = subparsers.add_parser("fetch", help="Fetch a complete editable draft")
    fetch.add_argument("--output", type=Path, required=True)
    fetch.add_argument("--overwrite", action="store_true")

    for name in ("validate", "publish"):
        command = subparsers.add_parser(name, help=f"{name.title()} a draft")
        command.add_argument("file", type=Path)
        command.add_argument("--allow-deletions", action="store_true")

    revisions = subparsers.add_parser("revisions", help="List publication history")
    revisions.add_argument("--limit", type=_history_limit, metavar="N", default=20)
    revisions.add_argument("--before-id", type=_revision_id, metavar="N")

    restore = subparsers.add_parser("restore", help="Publish a historical revision")
    restore.add_argument("revision", type=_revision_id, metavar="REVISION")
    restore.add_argument(
        "--expected-revision",
        type=_revision_id,
        metavar="N",
        required=True,
    )
    restore.add_argument("--message", required=True)
    return parser


def _bounded_integer(value: str, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if not minimum <= parsed <= maximum:
        raise argparse.ArgumentTypeError(f"must be between {minimum} and {maximum}")
    return parsed


def _revision_id(value: str) -> int:
    return _bounded_integer(value, minimum=1, maximum=MAX_REVISION)


def _history_limit(value: str) -> int:
    return _bounded_integer(value, minimum=1, maximum=100)


def _load_settings(path: Path, *, needs_token: bool) -> tuple[httpx.URL, str | None]:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        pass
    except OSError as error:
        raise ClientError("client settings file could not be inspected", 2) from error
    else:
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ClientError("client settings file must be a regular file", 2)
        if metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ClientError(
                "client settings file must have owner-only permissions", 2
            )

    try:
        settings = ClientSettings()
    except (OSError, UnicodeError, SettingsError, ValidationError) as error:
        raise ClientError("client settings are invalid", 2) from error

    url = _safe_origin(settings.url)
    if not needs_token:
        return url, None
    if settings.token is None:
        raise ClientError("KRECALL_TOKEN is required for this command", 2)
    token = settings.token.get_secret_value()
    if _TOKEN_PATTERN.fullmatch(token) is None or not token.isascii():
        raise ClientError("KRECALL_TOKEN must be one valid ASCII bearer value", 2)
    return url, token


def _safe_origin(value: str | None) -> httpx.URL:
    if value is None or not value:
        raise ClientError("KRECALL_URL is required", 2)
    try:
        url = httpx.URL(value)
        port = url.port
    except (httpx.InvalidURL, ValueError) as error:
        raise ClientError("KRECALL_URL is invalid", 2) from error
    if port is not None and not 1 <= port <= 65535:
        raise ClientError("KRECALL_URL port must be between 1 and 65535", 2)
    if url.scheme not in {"http", "https"}:
        raise ClientError("KRECALL_URL must use HTTP or HTTPS", 2)
    if not url.host or url.userinfo or url.query or url.fragment:
        raise ClientError("KRECALL_URL must be an origin without credentials", 2)
    if url.path not in {"", "/"}:
        raise ClientError("KRECALL_URL must not contain a path", 2)
    if url.scheme == "http" and not _is_loopback(url.host):
        raise ClientError("HTTP is allowed only for a loopback KRECALL_URL", 2)
    return url.copy_with(path="", port=port)


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _read_draft(path: Path) -> tuple[PublicationRequest, bytes]:
    try:
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ClientError("draft must be a regular file", 2)
        if metadata.st_size > _MAX_DRAFT_BYTES:
            raise ClientError("draft exceeds 2 MiB", 2)
        original = path.read_bytes()
    except ClientError:
        raise
    except OSError as error:
        raise ClientError("draft could not be read", 2) from error
    if len(original) > _MAX_DRAFT_BYTES:
        raise ClientError("draft exceeds 2 MiB", 2)
    try:
        loaded: object = json.loads(original)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ClientError("draft is not valid UTF-8 JSON", 2) from error
    if not isinstance(loaded, dict):
        raise ClientError("draft validation failed at body", 4)
    draft = cast("dict[str, object]", loaded)
    if "allow_deletions" in draft:
        raise ClientError(
            "draft must not contain allow_deletions; use the command flag", 4
        )
    try:
        request = PublicationRequest.model_validate_json(original)
    except ValidationError as error:
        raise ClientError(_local_validation_message(error), 4) from error
    return request, original


def _local_validation_message(error: ValidationError) -> str:
    paths = _validation_paths(error.errors(include_input=False, include_context=False))
    suffix = f" at {', '.join(paths)}" if paths else ""
    return f"draft validation failed{suffix}"


def _validation_paths(errors: Sequence[Mapping[str, object]]) -> list[str]:
    paths: list[str] = []
    for error in errors:
        location = error.get("loc")
        if not isinstance(location, (list, tuple)):
            continue
        parts = [
            str(part)
            for part in cast("Sequence[object]", location)
            if isinstance(part, int)
            or (isinstance(part, str) and part in _KNOWN_FIELDS)
        ]
        if parts:
            paths.append(".".join(parts))
    return list(dict.fromkeys(paths))


def _request_payload(
    request: PublicationRequest, *, allow_deletions: bool
) -> dict[str, object]:
    payload = request.model_dump(mode="json", exclude_unset=True)
    payload["allow_deletions"] = allow_deletions
    return payload


def _send(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    token: str | None = None,
    json_body: object | None = None,
    params: Mapping[str, str | int] | None = None,
    is_write: bool = False,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else None
    try:
        response = client.request(
            method,
            path,
            headers=headers,
            json=json_body,
            params=params,
        )
    except httpx.RequestError as error:
        if is_write:
            raise ClientError(_uncertain_write_message(), 7) from error
        raise ClientError("request failed before a response was received", 7) from error
    if response.is_redirect:
        raise ClientError("server redirect was refused", 6)
    if not response.is_success:
        raise _http_error(response)
    return response


def _http_error(response: httpx.Response) -> ClientError:
    if response.status_code in {401, 403}:
        return ClientError("publishing authorization failed", 3)
    if response.status_code == 409:
        revision = _current_revision(response)
        current = f"; current revision is {revision}" if revision is not None else ""
        return ClientError(
            f"revision conflict{current}; fetch to a new file and reconcile", 5
        )
    if response.status_code in {400, 413, 415, 422}:
        paths = _response_validation_paths(response)
        suffix = f" at {', '.join(paths)}" if paths else ""
        deletion = (
            "; pass --allow-deletions to both validate and publish only when intended"
            if any(path.endswith("allow_deletions") for path in paths)
            else ""
        )
        return ClientError(f"server validation failed{suffix}{deletion}", 4)
    return ClientError(f"server returned HTTP {response.status_code}", 6)


def _response_json(response: httpx.Response) -> dict[str, object] | None:
    try:
        value: object = response.json()
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def _current_revision(response: httpx.Response) -> int | None:
    payload = _response_json(response)
    value = payload.get("current_revision") if payload is not None else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _response_validation_paths(response: httpx.Response) -> list[str]:
    payload = _response_json(response)
    details = payload.get("detail") if payload is not None else None
    if not isinstance(details, list):
        return []
    errors: list[Mapping[str, object]] = []
    for item in cast("list[object]", details):
        if isinstance(item, dict):
            errors.append(cast("Mapping[str, object]", item))
    return _validation_paths(errors)


def _parse_success[ResponseModel: BaseModel](
    response: httpx.Response,
    model: type[ResponseModel],
    *,
    is_write: bool = False,
) -> ResponseModel:
    try:
        return model.model_validate_json(response.content)
    except (ValidationError, UnicodeDecodeError, json.JSONDecodeError) as error:
        if is_write:
            raise ClientError(_uncertain_write_message(), 7) from error
        raise ClientError("server returned an invalid success response", 6) from error


def _uncertain_write_message() -> str:
    return (
        "write outcome is uncertain; do not resend it; fetch to a new file and "
        "inspect revisions before reconciling"
    )


def _prepare_destination(path: Path, *, overwrite: bool) -> None:
    if not path.parent.is_dir():
        raise ClientError("draft destination parent does not exist", 2)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise ClientError("draft destination could not be inspected", 2) from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ClientError("draft destination must be a regular file", 2)
    if not overwrite:
        raise ClientError("draft destination exists; pass --overwrite to replace it", 2)


def _install_draft(path: Path, content: str, *, overwrite: bool) -> None:
    temporary_path: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary_path = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        if overwrite:
            try:
                metadata = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
                    raise ClientError("draft destination must be a regular file", 2)
            temporary_path.replace(path)
            temporary_path = None
            return
        try:
            path.hardlink_to(temporary_path)
        except FileExistsError as error:
            raise ClientError(
                "draft destination appeared during fetch and was preserved", 2
            ) from error
    except ClientError:
        raise
    except OSError as error:
        raise ClientError(
            "draft could not be installed; existing file was preserved", 2
        ) from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _redact_server_strings(value: object, token: str) -> object:
    if isinstance(value, str):
        return value.replace(token, "[REDACTED]")
    if isinstance(value, list):
        items = cast("list[object]", value)
        return [_redact_server_strings(item, token) for item in items]
    if isinstance(value, dict):
        items = cast("dict[object, object]", value)
        return {key: _redact_server_strings(item, token) for key, item in items.items()}
    return value


def _json_stdout(value: object, stdout: TextIO, *, token: str | None = None) -> None:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if token is not None:
        value = _redact_server_strings(value, token)
    stdout.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")


def _execute(
    arguments: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    stdout: TextIO,
) -> None:
    command = cast("str", arguments.command)
    needs_token = command != "fetch"
    if command == "fetch":
        _prepare_destination(arguments.output, overwrite=arguments.overwrite)
    url, token = _load_settings(_DEFAULT_SETTINGS_FILE, needs_token=needs_token)
    with httpx.Client(
        base_url=url,
        timeout=httpx.Timeout(_TIMEOUT_SECONDS),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    ) as client:
        if command == "fetch":
            response = _send(client, "GET", "/api/corpus")
            corpus = _parse_success(response, CorpusResponse)
            try:
                draft = PublicationRequest(
                    expected_revision=corpus.revision,
                    corpus=corpus.corpus,
                    message="",
                )
                content = draft.model_dump_json(exclude_unset=True) + "\n"
                PublicationRequest.model_validate_json(content)
            except ValidationError as error:
                raise ClientError(
                    "server returned an invalid success response", 6
                ) from error
            _install_draft(arguments.output, content, overwrite=arguments.overwrite)
            _json_stdout(
                {
                    "output": str(arguments.output),
                    "expected_revision": corpus.revision,
                },
                stdout,
            )
            return

        if command in {"validate", "publish"}:
            request, _ = _read_draft(arguments.file)
            endpoint = f"/api/publishing/{command}"
            response = _send(
                client,
                "POST",
                endpoint,
                token=token,
                json_body=_request_payload(
                    request, allow_deletions=arguments.allow_deletions
                ),
                is_write=command == "publish",
            )
            result = _parse_success(
                response, PublicationSummary, is_write=command == "publish"
            )
            _json_stdout(result, stdout, token=token)
            return

        if command == "revisions":
            params: dict[str, int] = {"limit": arguments.limit}
            if arguments.before_id is not None:
                params["before_id"] = arguments.before_id
            response = _send(
                client,
                "GET",
                "/api/publishing/revisions",
                token=token,
                params=params,
            )
            _json_stdout(_parse_success(response, RevisionHistory), stdout, token=token)
            return

        if command == "restore":
            try:
                request = RestoreRequest(
                    expected_revision=arguments.expected_revision,
                    revision=arguments.revision,
                    message=arguments.message,
                )
            except ValidationError as error:
                raise ClientError(_local_validation_message(error), 4) from error
            response = _send(
                client,
                "POST",
                "/api/publishing/restore",
                token=token,
                json_body=request.model_dump(mode="json", exclude_unset=True),
                is_write=True,
            )
            _json_stdout(
                _parse_success(response, PublicationSummary, is_write=True),
                stdout,
                token=token,
            )
            return
    raise AssertionError("argparse returned an unknown command")


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run a K-Recall publishing command."""
    output = stdout or sys.stdout
    diagnostics = stderr or sys.stderr
    arguments = _parser().parse_args(argv)
    try:
        _execute(
            arguments,
            transport=transport,
            stdout=output,
        )
    except ClientError as error:
        diagnostics.write(f"{error}\n")
        return error.exit_code
    return 0
