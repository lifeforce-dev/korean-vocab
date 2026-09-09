"""Owner-only JSON routes with bounded reads before deserialization."""

from collections.abc import Mapping, Sequence
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ValidationError

from k_recall.auth import require_owner
from k_recall.dependencies import SessionDependency
from k_recall.publishing import inspect_revision, publish_corpus, read_history
from k_recall.schemas import (
    MAX_REVISION,
    CorpusDocument,
    Entry,
    Group,
    Notes,
    PublicationRequest,
    PublicationSummary,
    RestoreRequest,
    RevisionHistory,
    RevisionResponse,
    Usage,
)

__all__ = ["MAX_BODY_BYTES", "router", "safe_validation_errors"]

MAX_BODY_BYTES = 2 * 1024 * 1024
_FIELD_NAMES = frozenset(
    {"body", "query", "path", "limit", "before_id", "revision_id"}
    | {
        name
        for model in (
            PublicationRequest,
            RestoreRequest,
            CorpusDocument,
            Group,
            Entry,
            Usage,
            Notes,
        )
        for name in model.model_fields
    }
)

router = APIRouter(
    prefix="/api/publishing", tags=["publishing"], dependencies=[Depends(require_owner)]
)


def safe_validation_errors(
    errors: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Keep known field paths and error codes without reflecting submitted values."""
    result: list[dict[str, object]] = []
    for error in errors:
        location = error.get("loc", ())
        path: list[str | int] = []
        if isinstance(location, (list, tuple)):
            for part in cast("Sequence[object]", location):
                if isinstance(part, int):
                    path.append(part)
                elif isinstance(part, str):
                    path.append(part if part in _FIELD_NAMES else "unknown_field")
        result.append(
            {
                "loc": path,
                "type": error["type"],
                "msg": "Invalid value or corpus reference",
            }
        )
    return result


async def _bounded_body(request: Request) -> bytes:
    origins = request.headers.getlist("origin")
    if origins and (
        len(origins) != 1
        or origins[0] != f"{request.url.scheme}://{request.url.netloc}"
    ):
        raise HTTPException(403, "cross-origin publishing is forbidden")
    content_types = request.headers.getlist("content-type")
    if (
        len(content_types) != 1
        or content_types[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        raise HTTPException(415, "Content-Type must be application/json")
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            raise HTTPException(422, "invalid Content-Length")
        normalized = lengths[0].lstrip("0") or "0"
        if len(normalized) > 7 or int(normalized) > MAX_BODY_BYTES:
            raise HTTPException(413, "request body exceeds 2 MiB")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413, "request body exceeds 2 MiB")
        body.extend(chunk)
    return bytes(body)


async def _publication_request(
    request: Request, owner: Annotated[None, Depends(require_owner)]
) -> PublicationRequest:
    return await _parse_body(request, PublicationRequest)


async def _restore_request(
    request: Request, owner: Annotated[None, Depends(require_owner)]
) -> RestoreRequest:
    return await _parse_body(request, RestoreRequest)


async def _parse_body[RequestModel: BaseModel](
    request: Request, model: type[RequestModel]
) -> RequestModel:
    try:
        return model.model_validate_json(await _bounded_body(request))
    except ValidationError as error:
        raise HTTPException(
            422,
            safe_validation_errors(
                error.errors(include_input=False, include_context=False)
            ),
        ) from error


type PublicationBody = Annotated[PublicationRequest, Depends(_publication_request)]
type RestoreBody = Annotated[RestoreRequest, Depends(_restore_request)]


@router.post("/validate", response_model=PublicationSummary, status_code=200)
async def validate_endpoint(
    body: PublicationBody, session: SessionDependency
) -> PublicationSummary:
    """Preview the same revision and deletion checks used by publication."""
    return await publish_corpus(session, body, validate_only=True)


@router.post("/publish", response_model=PublicationSummary, status_code=201)
async def publish_endpoint(
    body: PublicationBody, session: SessionDependency, response: Response
) -> PublicationSummary:
    """Publish one complete batch and report unchanged content without an insert."""
    result = await publish_corpus(session, body)
    response.status_code = 200 if result.unchanged else 201
    return result


@router.post("/restore", response_model=PublicationSummary, status_code=201)
async def restore_endpoint(
    body: RestoreBody, session: SessionDependency, response: Response
) -> PublicationSummary:
    """Append a currently valid historical corpus as a new revision."""
    result = await publish_corpus(session, body)
    response.status_code = 200 if result.unchanged else 201
    return result


@router.get("/revisions", response_model=RevisionHistory, status_code=200)
async def history_endpoint(
    session: SessionDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[int | None, Query(gt=0, le=MAX_REVISION)] = None,
) -> RevisionHistory:
    """Read newest-first history with an exclusive revision cursor."""
    return await read_history(session, before_id=before_id, limit=limit)


@router.get(
    "/revisions/{revision_id}", response_model=RevisionResponse, status_code=200
)
async def revision_endpoint(
    revision_id: Annotated[int, Path(gt=0, le=MAX_REVISION)], session: SessionDependency
) -> RevisionResponse:
    """Inspect one historical corpus without making it public."""
    return await inspect_revision(session, revision_id)
