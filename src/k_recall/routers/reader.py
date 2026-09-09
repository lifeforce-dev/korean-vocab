"""Public HTML phrasebook route."""

from typing import Annotated

from fastapi import APIRouter, Header, Request, Response, status
from fastapi.responses import HTMLResponse

from k_recall.dependencies import SessionDependency
from k_recall.presentation import emphasis_segments, group_entries
from k_recall.service import read_published_corpus
from k_recall.templating import templates

__all__ = ["READER_HEADERS", "router"]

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
) -> Response:
    """Render one published revision as a full page or HTMX partial."""
    published = await read_published_corpus(session)
    corpus = published.corpus
    context: dict[str, object] = {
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
