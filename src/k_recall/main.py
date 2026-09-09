"""FastAPI application factory and read-only corpus routes."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from k_recall.config import ConfigurationError, Settings, get_settings
from k_recall.database import DatabaseResources, create_database_resources
from k_recall.dependencies import SessionDependency
from k_recall.routers import reader_router
from k_recall.routers.reader import READER_HEADERS
from k_recall.schemas import CorpusResponse, HealthResponse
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


async def storage_unavailable_handler(
    request: Request, error: Exception
) -> JSONResponse:
    """Map storage failures to a sanitized unavailable response."""
    detail = (
        str(error)
        if isinstance(error, StorageUnavailableError)
        else "database is unavailable"
    )
    return _error_response(request, status.HTTP_503_SERVICE_UNAVAILABLE, detail)


async def unseeded_corpus_handler(request: Request, error: Exception) -> JSONResponse:
    """Map an empty published head to a retryable unavailable response."""
    detail = (
        str(error)
        if isinstance(error, UnseededCorpusError)
        else "published corpus is not initialized"
    )
    return _error_response(request, status.HTTP_503_SERVICE_UNAVAILABLE, detail)


async def unsupported_corpus_handler(
    request: Request, error: Exception
) -> JSONResponse:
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
        try:
            resources = create_database_resources(settings or get_settings())
        except ConfigurationError:
            resources = None
        application.state.database_resources = resources
        try:
            yield
        finally:
            if resources is not None:
                await resources.dispose()

    application = FastAPI(title="K-Recall", lifespan=lifespan)
    application.mount(
        "/static",
        StaticFiles(directory=STATIC_DIRECTORY),
        name="static",
    )
    application.include_router(reader_router)
    application.include_router(health_router)
    application.include_router(corpus_router)
    application.add_exception_handler(
        StorageUnavailableError, storage_unavailable_handler
    )
    application.add_exception_handler(UnseededCorpusError, unseeded_corpus_handler)
    application.add_exception_handler(
        UnsupportedCorpusSchemaError, unsupported_corpus_handler
    )
    return application


def _error_response(request: Request, status_code: int, detail: str) -> JSONResponse:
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
