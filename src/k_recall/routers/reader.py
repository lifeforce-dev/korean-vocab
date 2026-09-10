"""Public HTML phrasebook routes."""

from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Header, Path, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from k_recall.config import Settings
from k_recall.dependencies import SessionDependency
from k_recall.presentation import emphasis_segments, group_entries, group_match_runs
from k_recall.schemas import MAX_REVISION
from k_recall.search_repository import EntryLabel
from k_recall.search_service import (
    SearchPage,
    SearchRequest,
    SearchTarget,
    TargetRequest,
    read_search_page,
    read_search_target,
)
from k_recall.service import read_published_corpus
from k_recall.templating import templates

__all__ = [
    "READER_HEADERS",
    "is_server_reader_request",
    "reader_error_response",
    "router",
]

READER_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; "
        "style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "Vary": "HX-Request",
}

type HxRequest = Annotated[str | None, Header(alias="HX-Request")]
type QueryRevision = Annotated[int | None, Query(ge=1, le=MAX_REVISION)]
type EntryId = Annotated[
    str,
    Path(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$"),
]

router: APIRouter = APIRouter(tags=["reader"])


@router.get(
    "/",
    name="reader",
    response_model=None,
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
)
async def reader_endpoint(
    request: Request,
    session: SessionDependency,
    hx_request: HxRequest = None,
    q: str = "",
    group: str | None = None,
    page: str = "1",
    limit: str = "30",
    revision: str | None = None,
    refresh: bool = False,
) -> Response:
    """Render the selected legacy or bounded reader representation."""
    if not _server_search_enabled(request):
        return await _legacy_response(request, session, hx_request)
    search_request = _validated_request(
        SearchRequest,
        {
            "q": q,
            "group": group,
            "page": page,
            "limit": limit,
            "revision": revision,
        },
        "query",
        strict=False,
    )
    request.state.reader_request = search_request
    search_page = await read_search_page(
        session, search_request, clear_missing_group=refresh
    )
    context = _page_context(request, search_page)
    template_name = (
        "partials/entry_list.html" if hx_request == "true" else "pages/phrasebook.html"
    )
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        headers=READER_HEADERS,
    )


@router.get(
    "/entries/{entry_id}",
    name="reader_entry",
    response_model=None,
    response_class=HTMLResponse,
    status_code=status.HTTP_200_OK,
)
async def reader_entry_endpoint(
    request: Request,
    session: SessionDependency,
    entry_id: EntryId,
    hx_request: HxRequest = None,
    revision: QueryRevision = None,
) -> Response:
    """Render one current entry through a direct indexed lookup."""
    target_request = _validated_request(
        TargetRequest,
        {"entry_id": entry_id, "revision": revision},
        "path",
    )
    request.state.reader_request = target_request
    target = await read_search_target(session, target_request)
    context = _target_context(request, target)
    template_name = (
        "partials/entry_detail.html"
        if hx_request == "true"
        else "pages/phrasebook.html"
    )
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        headers=READER_HEADERS,
    )


def is_server_reader_request(request: Request) -> bool:
    """Return whether a request uses a bounded reader HTML representation."""
    route = request.scope.get("route")
    route_name = getattr(route, "name", None)
    if route_name == "reader_entry":
        return True
    return route_name == "reader" and _server_search_enabled(request)


def reader_error_response(
    request: Request,
    *,
    status_code: int,
    heading: str,
    message: str,
    current_revision: int | None = None,
) -> HTMLResponse:
    """Render a full or fragment reader error without submitted values."""
    browse_url = request.url_for("reader").path
    retry_url = browse_url
    retry_label = "Refresh words"
    reader_request = getattr(request.state, "reader_request", None)
    if isinstance(reader_request, SearchRequest):
        retry_url = _reader_url(
            request,
            q=reader_request.q,
            group=reader_request.group,
            page=1,
            limit=reader_request.limit,
            refresh=True,
        )
    elif isinstance(reader_request, TargetRequest):
        retry_url = _url(
            request.url_for("reader_entry", entry_id=reader_request.entry_id).path,
            {},
            fragment=reader_request.entry_id,
        )
        retry_label = "Retry phrase"
    context: dict[str, object] = {
        "error_heading": heading,
        "error_message": message,
        "current_revision": current_revision,
        "retry_url": retry_url,
        "retry_label": retry_label,
        "browse_url": browse_url,
    }
    template_name = (
        "partials/reader_error.html"
        if request.headers.get("HX-Request") == "true"
        else "pages/phrasebook.html"
    )
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        status_code=status_code,
        headers=READER_HEADERS,
    )


async def _legacy_response(
    request: Request, session: SessionDependency, hx_request: str | None
) -> Response:
    published = await read_published_corpus(session)
    corpus = published.corpus
    context: dict[str, object] = {
        "legacy_reader": True,
        "revision": published.revision,
        "corpus_snapshot": corpus.model_dump(mode="json", exclude_unset=True),
        "groups_with_entries": group_entries(corpus.groups, corpus.entries),
        "entries_by_id": {entry.id: entry for entry in corpus.entries},
        "emphasis_segments": emphasis_segments,
    }
    template_name = (
        "partials/phrasebook.html" if hx_request == "true" else "pages/phrasebook.html"
    )
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        headers=READER_HEADERS,
    )


def _server_search_enabled(request: Request) -> bool:
    settings = request.app.state.settings
    return isinstance(settings, Settings) and settings.reader_server_search


def _validated_request[RequestModel: SearchRequest | TargetRequest](
    model: type[RequestModel],
    values: dict[str, object],
    location: str,
    *,
    strict: bool = True,
) -> RequestModel:
    try:
        return model.model_validate(values, strict=strict)
    except ValidationError as error:
        errors = [
            {**item, "loc": (location, *item["loc"]), "input": None}
            for item in error.errors()
        ]
        raise RequestValidationError(errors) from error


def _page_context(request: Request, page: SearchPage) -> dict[str, object]:
    reference_labels = {
        label.id: label
        for match in page.matches
        for label in (*match.related, *match.confusable)
    }
    return {
        "revision": page.revision,
        "q": page.q,
        "selected_group": page.group,
        "page": page.page,
        "limit": page.limit,
        "has_more": page.has_more,
        "groups": page.groups,
        "group_runs": group_match_runs(page.groups, page.matches),
        "reference_labels": reference_labels,
        "reference_urls": _reference_urls(request, page.revision, reference_labels),
        "group_urls": {
            group.id: _reader_url(
                request,
                q=page.q,
                group=None if group.id == page.group else group.id,
                page=1,
                limit=page.limit,
            )
            for group in page.groups
        },
        "previous_url": (
            _reader_url(
                request,
                q=page.q,
                group=page.group,
                page=page.page - 1,
                limit=page.limit,
                revision=page.revision,
            )
            if page.page > 1
            else None
        ),
        "next_url": (
            _reader_url(
                request,
                q=page.q,
                group=page.group,
                page=page.page + 1,
                limit=page.limit,
                revision=page.revision,
            )
            if page.has_more and page.page < MAX_REVISION
            else None
        ),
        "first_page_url": _reader_url(
            request,
            q=page.q,
            group=page.group,
            page=1,
            limit=page.limit,
            revision=page.revision,
        ),
        "emphasis_segments": emphasis_segments,
    }


def _target_context(request: Request, target: SearchTarget) -> dict[str, object]:
    detail = target.detail
    reference_labels = {
        label.id: label for label in (*detail.related, *detail.confusable)
    }
    return {
        "revision": target.revision,
        "target_detail": detail,
        "reference_labels": reference_labels,
        "reference_urls": _reference_urls(request, target.revision, reference_labels),
        "browse_url": _reader_url(request, revision=target.revision),
        "emphasis_segments": emphasis_segments,
    }


def _reference_urls(
    request: Request, revision: int, labels: dict[str, EntryLabel]
) -> dict[str, str]:
    return {
        entry_id: _url(
            request.url_for("reader_entry", entry_id=entry_id).path,
            {"revision": revision},
            fragment=entry_id,
        )
        for entry_id in labels
    }


def _reader_url(
    request: Request,
    *,
    q: str = "",
    group: str | None = None,
    page: int = 1,
    limit: int = 30,
    revision: int | None = None,
    refresh: bool = False,
) -> str:
    parameters: dict[str, str | int] = {"page": page, "limit": limit}
    if q:
        parameters["q"] = q
    if group:
        parameters["group"] = group
    if revision is not None:
        parameters["revision"] = revision
    if refresh:
        parameters["refresh"] = "true"
    return _url(request.url_for("reader").path, parameters)


def _url(
    path: str, parameters: dict[str, str | int], *, fragment: str | None = None
) -> str:
    url = f"{path}?{urlencode(parameters)}" if parameters else path
    return f"{url}#{quote(fragment, safe='')}" if fragment is not None else url
