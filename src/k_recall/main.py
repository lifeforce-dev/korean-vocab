"""FastAPI application factory, HTTP errors, and public corpus routes."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, Response, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from k_recall.auth import FailureLimiter
from k_recall.config import ConfigurationError, Settings, get_settings
from k_recall.database import DatabaseResources, create_database_resources
from k_recall.dependencies import SessionDependency
from k_recall.publishing import (
    DeletionPermissionError,
    RevisionConflictError,
    RevisionNotFoundError,
)
from k_recall.routers import publishing_router, reader_router
from k_recall.routers.publishing import safe_validation_errors
from k_recall.routers.reader import (
    READER_HEADERS,
    is_server_reader_request,
    reader_error_response,
)
from k_recall.schemas import CorpusResponse, HealthResponse
from k_recall.search_service import EntryNotFoundError
from k_recall.service import (
    StorageUnavailableError,
    UnseededCorpusError,
    UnsupportedCorpusSchemaError,
    check_health,
    read_published_corpus,
)
from k_recall.templating import STATIC_DIRECTORY

__all__ = ["app", "create_app"]


health_router = APIRouter(tags=["health"])
corpus_router = APIRouter(prefix="/api", tags=["corpus"])


class PublishingHeadersMiddleware:
    """Disable caching and active content on every publishing API response."""

    _app: ASGIApp

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/publishing"):
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Content-Security-Policy"] = (
                    "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
                )
            await send(message)

        await self._app(scope, receive, send_with_headers)


async def publication_error_handler(request: Request, error: Exception) -> Response:
    """Map publication failures without returning submitted values or storage errors."""
    if isinstance(error, RevisionConflictError):
        if is_server_reader_request(request):
            return reader_error_response(
                request,
                status_code=status.HTTP_409_CONFLICT,
                heading="The phrasebook changed",
                message="Refresh words to use the current published revision.",
                current_revision=error.current_revision,
            )
        return JSONResponse(
            status_code=409,
            content={"detail": str(error), "current_revision": error.current_revision},
        )
    if isinstance(error, DeletionPermissionError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {
                        "loc": ["body", "allow_deletions"],
                        "msg": str(error),
                        "type": "deletion_permission",
                    }
                ]
            },
        )
    return JSONResponse(status_code=404, content={"detail": "revision was not found"})


async def validation_error_handler(request: Request, error: Exception) -> Response:
    """Remove submitted path/query values from owner API validation failures."""
    if not isinstance(error, RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": "invalid request"})
    if request.url.path.startswith("/api/publishing"):
        return JSONResponse(
            status_code=422, content={"detail": safe_validation_errors(error.errors())}
        )
    if is_server_reader_request(request):
        return reader_error_response(
            request,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            heading="Check this request",
            message="Check the address or search values, then try again.",
        )
    return await request_validation_exception_handler(request, error)


@health_router.get(
    "/healthz",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
)
async def health_endpoint(session: SessionDependency) -> HealthResponse:
    """Return readiness only when the expected database schema is available."""
    await check_health(session)
    return HealthResponse()


@corpus_router.get(
    "/corpus",
    response_model=CorpusResponse,
    response_model_exclude_unset=True,
    status_code=status.HTTP_200_OK,
)
async def corpus_endpoint(
    response: Response, session: SessionDependency
) -> CorpusResponse:
    """Return one current published corpus with caching disabled."""
    response.headers["Cache-Control"] = "no-store"
    return await read_published_corpus(session)


async def storage_unavailable_handler(request: Request, error: Exception) -> Response:
    """Map storage failures to a sanitized unavailable response."""
    detail = (
        str(error)
        if isinstance(error, StorageUnavailableError)
        else "database is unavailable"
    )
    return _error_response(request, status.HTTP_503_SERVICE_UNAVAILABLE, detail)


async def unseeded_corpus_handler(request: Request, error: Exception) -> Response:
    """Map an empty published head to a retryable unavailable response."""
    detail = (
        str(error)
        if isinstance(error, UnseededCorpusError)
        else "published corpus is not initialized"
    )
    return _error_response(request, status.HTTP_503_SERVICE_UNAVAILABLE, detail)


async def unsupported_corpus_handler(request: Request, error: Exception) -> Response:
    """Map unsupported stored JSON to a conflict response."""
    detail = (
        str(error)
        if isinstance(error, UnsupportedCorpusSchemaError)
        else "published corpus uses an unsupported schema"
    )
    return _error_response(request, status.HTTP_409_CONFLICT, detail)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create an application whose resources are configurable for tests."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        resources: DatabaseResources | None
        application_settings = settings or get_settings()
        application.state.settings = application_settings
        application.state.auth_limiter = FailureLimiter()
        try:
            resources = create_database_resources(application_settings)
        except ConfigurationError:
            resources = None
        application.state.database_resources = resources
        try:
            yield
        finally:
            if resources is not None:
                await resources.dispose()

    application = FastAPI(title="K-Recall", lifespan=lifespan)
    application.add_middleware(PublishingHeadersMiddleware)
    application.mount(
        "/static",
        StaticFiles(directory=STATIC_DIRECTORY),
        name="static",
    )
    application.include_router(reader_router)
    application.include_router(health_router)
    application.include_router(corpus_router)
    application.include_router(publishing_router)
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    for error_type in (
        RevisionConflictError,
        DeletionPermissionError,
        RevisionNotFoundError,
    ):
        application.add_exception_handler(error_type, publication_error_handler)
    application.add_exception_handler(
        StorageUnavailableError, storage_unavailable_handler
    )
    application.add_exception_handler(UnseededCorpusError, unseeded_corpus_handler)
    application.add_exception_handler(
        UnsupportedCorpusSchemaError, unsupported_corpus_handler
    )
    application.add_exception_handler(EntryNotFoundError, entry_not_found_handler)
    return application


async def entry_not_found_handler(request: Request, error: Exception) -> Response:
    """Map an absent direct reader target to an accessible page or fragment."""
    return reader_error_response(
        request,
        status_code=status.HTTP_404_NOT_FOUND,
        heading="Phrase not found",
        message="This phrase is not in the current published phrasebook.",
    )


def _error_response(request: Request, status_code: int, detail: str) -> Response:
    if is_server_reader_request(request):
        return reader_error_response(
            request,
            status_code=status_code,
            heading="Phrasebook unavailable",
            message=f"{detail}. Refresh words or try again.",
        )
    headers: dict[str, str] | None = None
    if request.url.path == "/api/corpus":
        headers = {"Cache-Control": "no-store"}
    elif request.url.path == "/":
        headers = READER_HEADERS
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail},
        headers=headers,
    )


app = create_app()
