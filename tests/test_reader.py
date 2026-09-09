"""Real database tests for the public phrasebook HTML route."""

import json
import re

from httpx import AsyncClient

from k_recall.database import DatabaseResources
from k_recall.materialization import materialize_revision
from k_recall.models import PublishedState
from k_recall.presentation import emphasis_segments
from k_recall.repository import add_revision
from k_recall.schemas import CorpusDocument
from k_recall.service import seed_initial_corpus


async def _publish_fixture(
    resources: DatabaseResources, corpus: CorpusDocument, message: str
) -> int:
    async with resources.session_factory() as session, session.begin():
        state = await session.get(PublishedState, 1, with_for_update=True)
        assert state is not None
        revision = await add_revision(
            session,
            schema_version=corpus.schema_version,
            corpus=corpus.model_dump(mode="json", exclude_unset=True),
            message=message,
        )
        await materialize_revision(session, revision.id, corpus)
        state.revision_id = revision.id
    return revision.id


def _snapshot_from_html(html: str) -> CorpusDocument:
    match = re.search(
        r'<script id="_reader-phrasebook-snapshot" '
        r'type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    return CorpusDocument.model_validate(json.loads(match.group(1)))


async def test_navigation_and_htmx_share_one_published_revision(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )

    full = await api_client.get("/")
    partial = await api_client.get("/", headers={"HX-Request": "true"})

    for response in (full, partial):
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "HX-Request"
        assert response.headers["content-security-policy"].startswith(
            "default-src 'self'; script-src 'self'"
        )
        assert f'data-revision="{seeded.revision}"' in response.text
        assert _snapshot_from_html(response.text) == seed_document
    assert "<!doctype html>" in full.text
    assert '<html lang="en">' in full.text
    assert "<!doctype html>" not in partial.text
    assert '<html lang="en">' not in partial.text
    assert partial.text.count('<div id="_reader-phrasebook"') == 1


async def test_server_render_preserves_all_tiers_and_approved_content(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    response = await api_client.get("/")

    assert response.text.count('class="group"') == 7
    assert response.text.count('class="entry"') == 18
    assert response.text.count('class="entry-gloss"') == 18
    assert response.text.count('class="usages"') == 18
    assert response.text.count('class="notes"') == 18
    assert response.text.count('class="entry-hangul" lang="ko"') == 18
    assert response.text.count('class="usage-example" lang="ko"') > 18
    assert '<span class="entry-flag">best guess</span>' in response.text
    assert "<em>really</em>" in response.text
    assert "Direction 04" not in response.text
    assert "annotation" not in response.text


async def test_content_and_snapshot_escape_markup_and_script_endings(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    entry = changed.entries[0]
    entry.hangul = "<b>literal headword</b>"
    entry.roman = "</script><script>alert(1)</script>"
    entry.gloss = "<img src=x onerror=alert(2)> *literal*"
    entry.usages[
        0
    ].translation = "before *safe* after </script><script>alert(3)</script>"
    await _publish_fixture(database_resources, changed, "Escaping fixture")

    response = await api_client.get("/")

    assert "<b>literal headword</b>" not in response.text
    assert "&lt;b&gt;literal headword&lt;/b&gt;" in response.text
    assert "<img src=x onerror=alert(2)>" not in response.text
    assert "&lt;img src=x onerror=alert(2)&gt; *literal*" in response.text
    assert "<em>safe</em>" in response.text
    assert "</script><script>alert" not in response.text
    assert response.text.count("<script") == 3
    assert _snapshot_from_html(response.text) == changed


def test_emphasis_preserves_unmatched_asterisks() -> None:
    assert emphasis_segments("plain *safe* end") == [
        ("plain ", False),
        ("safe", True),
        (" end", False),
    ]
    assert emphasis_segments("*unfinished") == [("*unfinished", False)]
    assert emphasis_segments("*") == [("*", False)]


async def test_unknown_groups_render_with_the_css_fallback(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    changed.groups.append(
        changed.groups[0].model_copy(
            update={
                "id": "new-group",
                "name": "New group",
                "description": "New words",
            }
        )
    )
    changed.entries.append(
        changed.entries[-1].model_copy(
            deep=True,
            update={"id": "new-entry", "group": "new-group"},
        )
    )
    await _publish_fixture(database_resources, changed, "New group fixture")

    response = await api_client.get("/")
    styles = await api_client.get("/static/css/styles.css")

    assert 'id="_group-new-group" data-group="new-group"' in response.text
    assert 'data-entry-id="new-entry" data-group="new-group"' in response.text
    assert "[data-group]" in styles.text
    assert "--group-hue: var(--hue-fallback);" in styles.text


async def test_reader_errors_keep_refresh_cache_headers(
    api_client: AsyncClient,
) -> None:
    for headers in ({}, {"HX-Request": "true"}):
        response = await api_client.get("/", headers=headers)
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "HX-Request"
        assert response.json() == {"detail": "published corpus is not initialized"}


async def test_vendored_htmx_and_license_are_served(
    api_client: AsyncClient,
) -> None:
    script = await api_client.get("/static/js/vendor/htmx.min.js")
    license_response = await api_client.get("/static/js/vendor/HTMX-LICENSE.txt")

    assert script.status_code == 200
    assert "htmx" in script.text
    assert license_response.status_code == 200
    assert "Zero-Clause BSD" in license_response.text
