"""Real database tests for the public phrasebook HTML route."""

import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, event, update
from sqlalchemy.engine import Connection

from k_recall.config import Settings
from k_recall.database import DatabaseResources
from k_recall.main import create_app
from k_recall.materialization import materialize_revision
from k_recall.models import PublishedState, RevisionMaterialization
from k_recall.presentation import emphasis_segments, example_segments
from k_recall.repository import add_revision
from k_recall.schemas import CorpusDocument
from k_recall.service import seed_initial_corpus
from k_recall.templating import ASSET_VERSION, static_asset_version


class _ReaderLinks(HTMLParser):
    links: dict[str, str]
    _href: str | None
    _label: list[str]

    def __init__(self, html: str) -> None:
        super().__init__()
        self.links = {}
        self._href = None
        self._label = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._label = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._label.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links["".join(self._label).strip()] = self._href
            self._href = None


def _assert_reader_headers(response: Response) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["vary"] == "HX-Request, HX-Target, X-Asset-Version"
    policy = {
        words[0]: set(words[1:])
        for directive in response.headers["content-security-policy"].split(";")
        if (words := directive.split())
    }
    for directive in (
        "default-src",
        "script-src",
        "connect-src",
        "form-action",
        "img-src",
    ):
        assert policy[directive] == {"'self'"}
    for directive in ("base-uri", "frame-ancestors"):
        assert policy[directive] == {"'none'"}
    assert policy["style-src"] == {"'self'", "https://fonts.googleapis.com"}
    assert policy["font-src"] == {"https://fonts.gstatic.com"}


async def test_page_hrefs_preserve_filters_limit_and_revision_after_publication(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    document = _expanded_document(seed_document, 65)
    query = 'unique & / "query"'
    for entry in document.entries:
        entry.gloss = query
    group = document.entries[-1].group
    expected_ids = [entry.id for entry in document.entries if entry.group == group]
    revision = await _publish_fixture(database_resources, document, "Link fixture")
    response = await server_search_client.get(
        "/", params={"q": query, "group": group, "page": 2, "limit": 7}
    )
    links = _ReaderLinks(response.text).links

    for label, page in (("More phrases", 3), ("Previous page", 1), ("First page", 1)):
        href = links[label]
        assert parse_qs(urlsplit(href).query) == {
            "q": [query],
            "group": [group],
            "page": [str(page)],
            "limit": ["7"],
            "revision": [str(revision)],
        }
        followed = await server_search_client.get(href)
        assert followed.status_code == 200
        assert (
            _rendered_entry_ids(followed.text)
            == expected_ids[(page - 1) * 7 : page * 7]
        )

    await _publish_fixture(database_resources, document, "Advance head")
    stale = await server_search_client.get(links["More phrases"])
    assert stale.status_code == 409
    _assert_reader_headers(stale)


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
        _assert_reader_headers(response)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "HX-Request, HX-Target, X-Asset-Version"
        assert response.headers["content-security-policy"].startswith(
            "default-src 'self'; script-src 'self'"
        )
        assert f'data-revision="{seeded.revision}"' in response.text
        assert _rendered_entry_ids(response.text) == [
            entry.id for entry in seed_document.entries
        ]
        assert "_reader-phrasebook-snapshot" not in response.text
    assert "<!doctype html>" in full.text
    assert '<html lang="en">' in full.text
    assert "<!doctype html>" not in partial.text
    assert '<html lang="en">' not in partial.text
    assert partial.text.count('id="_reader-phrasebook-list"') == 1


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


async def test_content_escapes_markup_and_script_endings(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    entry = changed.entries[0]
    entry.hangul = "<b>literal headword</b>"
    entry.roman = "</script><script>alert(1)</script>"
    entry.gloss = "<img src=x onerror=alert(2)> *literal*"
    entry.tags = ["<script>alert(4)</script>"]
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
    assert "&lt;script&gt;alert(4)&lt;/script&gt;" in response.text
    assert "<script>alert(4)</script>" not in response.text
    assert "_reader-phrasebook-snapshot" not in response.text


async def test_tag_search_filters_categories_and_tracks_publication_and_restore(
    api_client: AsyncClient,
    seeded_revision: int,
    seed_document: CorpusDocument,
    owner_headers: dict[str, str],
) -> None:
    corpus = seed_document.model_copy(deep=True)
    corpus.entries[0].tags = ["fruit salad"]
    corpus.entries[1].tags = ["Food", "Fruit"]
    corpus.entries[2].tags = ["fr", "uit"]
    corpus.entries[5].tags = ["fruit"]
    payload = {
        "expected_revision": seeded_revision,
        "corpus": corpus.model_dump(mode="json", exclude_unset=True),
        "message": "Add searchable topics",
    }
    published = await api_client.post(
        "/api/publishing/publish", headers=owner_headers, json=payload
    )
    assert published.status_code == 201
    tagged_revision = published.json()["revision"]

    found = await api_client.get("/", params={"q": " FRUIT "})
    assert found.status_code == 200
    assert _rendered_entry_ids(found.text) == [
        corpus.entries[index].id for index in (1, 5, 0)
    ]
    assert "Food, Fruit" in found.text
    group = corpus.entries[0].group
    filtered = await api_client.get("/", params={"q": "fruit", "group": group})
    assert _rendered_entry_ids(filtered.text) == [
        corpus.entries[index].id for index in (1, 0)
    ]
    partial = await api_client.get("/", params={"q": "fru", "group": group})
    assert _rendered_entry_ids(partial.text) == [
        corpus.entries[index].id for index in (0, 1)
    ]
    all_in_group = await api_client.get("/", params={"group": group})
    assert _rendered_entry_ids(all_in_group.text) == [
        entry.id for entry in corpus.entries if entry.group == group
    ]
    stored = await api_client.get("/api/corpus")
    assert stored.json()["corpus"] == payload["corpus"]

    corpus.entries[1].tags = ["food"]
    changed = await api_client.post(
        "/api/publishing/publish",
        headers=owner_headers,
        json={
            **payload,
            "expected_revision": tagged_revision,
            "corpus": corpus.model_dump(mode="json", exclude_unset=True),
        },
    )
    assert changed.status_code == 201
    after_change = await api_client.get("/", params={"q": "fruit", "group": group})
    assert _rendered_entry_ids(after_change.text) == [corpus.entries[0].id]
    restored = await api_client.post(
        "/api/publishing/restore",
        headers=owner_headers,
        json={
            "expected_revision": changed.json()["revision"],
            "revision": tagged_revision,
            "message": "Restore topics",
        },
    )
    assert restored.status_code == 201
    after_restore = await api_client.get("/", params={"q": "fruit", "group": group})
    assert _rendered_entry_ids(after_restore.text) == [
        corpus.entries[index].id for index in (1, 0)
    ]


def test_emphasis_preserves_unmatched_asterisks() -> None:
    assert emphasis_segments("plain *safe* end") == [
        ("plain ", False),
        ("safe", True),
        (" end", False),
    ]
    assert emphasis_segments("*unfinished") == [("*unfinished", False)]
    assert emphasis_segments("*") == [("*", False)]


@pytest.mark.parametrize(
    ("text", "headword", "focus", "targets"),
    [
        ("\ub9de\uc544 \ub9de\uc544!", "\ub9de\uc544", None, ["\ub9de\uc544"] * 2),
        (
            "\uc9c4\uc9dc\ub85c?",
            "\uc9c4\uc9dc / \uc9c4\uc9dc\ub85c",
            None,
            ["\uc9c4\uc9dc\ub85c"],
        ),
        (
            "\uc544 \uadf8\ub2c8\uae4c~",
            "\uadf8\ub7ec\ub2c8\uae4c",
            ["\uadf8\ub2c8\uae4c"],
            ["\uadf8\ub2c8\uae4c"],
        ),
        ("\ub9de\ub2e4!", "\ub9de\uc544", ["\ub9de\ub2e4"], ["\ub9de\ub2e4"]),
        (
            "\ub9de\uc544 / \ub9de\ub2e4",
            "\ub9de\uc544",
            ["\ub9de\ub2e4"],
            ["\ub9de\ub2e4"],
        ),
        (
            "\uadf8\ub7fc\uc694 / \uadf8\ub7fc",
            "\uadf8\ub7fc",
            ["\uadf8\ub7fc", "\uadf8\ub7fc\uc694"],
            ["\uadf8\ub7fc\uc694", "\uadf8\ub7fc"],
        ),
        ("keep [a+] literal", "[a+]", None, ["[a+]"]),
        ("unrelated example", "word", None, []),
    ],
)
def test_example_words_preserve_text_and_select_written_forms(
    text: str, headword: str, focus: list[str] | None, targets: list[str]
) -> None:
    segments = example_segments(text, headword, focus)

    assert "".join(part for part, _ in segments) == text
    assert [part for part, is_target in segments if is_target] == targets


@pytest.mark.parametrize("path", ["/", "/?q=maja", "/entries/maja"])
@pytest.mark.parametrize("is_htmx", [False, True])
async def test_example_word_selections_survive_publication_and_reader_views(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    path: str,
    is_htmx: bool,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    response = await api_client.get(
        path, headers={"HX-Request": "true"} if is_htmx else {}
    )

    assert response.status_code == 200
    assert (
        '<span class="example-target">\ub9de\uc544</span> '
        '<span class="example-target">\ub9de\uc544</span>'
    ) in response.text
    assert '<span class="example-target">\ub9de\uc544\uc694</span>' in response.text
    assert '<span class="example-target">\ub9de\ub2e4</span>!' in response.text


async def test_example_word_selection_keeps_markup_escaped(
    api_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    usage = changed.entries[0].usages[0]
    usage.example = 'before <img src=x onerror="alert(1)"> after'
    usage.focus = ['<img src=x onerror="alert(1)">']
    await _publish_fixture(database_resources, changed, "Example escaping")

    response = await api_client.get("/")

    assert (
        '<span class="example-target">'
        "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;</span>"
    ) in response.text
    assert "<img src=x" not in response.text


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

    assert re.search(
        r'id="_group-new-group-1-\d+" data-group="new-group"', response.text
    )
    assert 'data-entry-id="new-entry" data-group="new-group"' in response.text
    assert "[data-group]" in styles.text
    assert "--group-hue: var(--hue-fallback);" in styles.text


async def test_vendored_htmx_and_license_are_served(
    api_client: AsyncClient,
) -> None:
    script = await api_client.get("/static/js/vendor/htmx.min.js")
    license_response = await api_client.get("/static/js/vendor/HTMX-LICENSE.txt")

    assert script.status_code == 200
    assert "htmx" in script.text
    assert license_response.status_code == 200
    assert "Zero-Clause BSD" in license_response.text


def _rendered_entry_ids(html: str) -> list[str]:
    return re.findall(r'<article class="entry" id="([^"]+)"', html)


def test_asset_version_tracks_contents_instead_of_file_size_or_timestamp(
    tmp_path: Path,
) -> None:
    stylesheet = tmp_path / "styles.css"
    stylesheet.write_bytes(b"old")
    original = static_asset_version(tmp_path)

    stylesheet.write_bytes(b"new")
    assert static_asset_version(tmp_path) != original
    stylesheet.write_bytes(b"old")
    assert static_asset_version(tmp_path) == original


@pytest.mark.parametrize("version", [None, "older-build", ASSET_VERSION])
@pytest.mark.parametrize("url", ["/?q=right&group=reactions", "/entries/maja"])
async def test_outdated_reader_assets_require_full_navigation(
    api_client: AsyncClient,
    seeded_revision: int,
    version: str | None,
    url: str,
) -> None:
    del api_client.headers["X-Asset-Version"]
    headers = {"HX-Request": "true"}
    if version is not None:
        headers["X-Asset-Version"] = version

    response = await api_client.get(url, headers=headers)

    assert response.status_code == 200
    _assert_reader_headers(response)
    if version == ASSET_VERSION:
        assert "HX-Redirect" not in response.headers
        assert "<!doctype html>" not in response.text
        assert 'class="entry"' in response.text
        return
    assert response.headers["HX-Redirect"] == url
    reloaded = await api_client.get(response.headers["HX-Redirect"])
    assert reloaded.status_code == 200
    assert "<!doctype html>" in reloaded.text
    assert f"/static/css/styles.css?v={ASSET_VERSION}" in reloaded.text


def _expanded_document(seed_document: CorpusDocument, size: int) -> CorpusDocument:
    expanded = seed_document.model_copy(deep=True)
    source = expanded.entries[-1]
    for index in range(len(expanded.entries), size):
        expanded.entries.append(
            source.model_copy(deep=True, update={"id": f"page-entry-{index}"})
        )
    return expanded


async def test_bounded_full_and_fragment_pages_share_ids_order_and_revision(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    document = _expanded_document(seed_document, 65)
    revision = await _publish_fixture(database_resources, document, "Paging fixture")

    for page, expected_size in ((1, 30), (2, 30), (3, 5), (4, 0)):
        path = f"/?page={page}&limit=30&revision={revision}"
        full = await server_search_client.get(path)
        partial = await server_search_client.get(path, headers={"HX-Request": "true"})

        assert full.status_code == 200
        assert partial.status_code == 200
        _assert_reader_headers(full)
        _assert_reader_headers(partial)
        assert _rendered_entry_ids(full.text) == _rendered_entry_ids(partial.text)
        assert len(_rendered_entry_ids(full.text)) == expected_size
        assert f'data-revision="{revision}"' in full.text
        assert f'data-revision="{revision}"' in partial.text
        assert "_reader-phrasebook-snapshot" not in full.text
        assert "/static/js/app.js" in full.text
        assert "corpus" not in partial.text
        assert "<!doctype html>" in full.text
        assert '<html lang="en">' in full.text
        result = re.search(r"<main\b.*?</main>", full.text, re.DOTALL)
        assert result is not None
        assert 'id="_reader-search"' in full.text[: result.start()]
        assert "<input" not in result.group()
        assert partial.text.strip().startswith("<main")
        assert partial.text.strip().endswith("</main>")
        assert partial.text.count('id="_reader-phrasebook-list"') == 1
        for forbidden in (
            "<!doctype",
            "<html",
            "<head",
            "<body",
            "<script",
            "<input",
            "<form",
        ):
            assert forbidden not in partial.text

    limit_100 = await server_search_client.get("/?limit=100")
    assert len(_rendered_entry_ids(limit_100.text)) == 65
    assert "_reader-more" not in limit_100.text

    out_of_range = await server_search_client.get(f"/?page=4&revision={revision}")
    assert "This page has no phrases." in out_of_range.text
    assert "Previous page" in out_of_range.text
    assert "First page" in out_of_range.text


@pytest.mark.parametrize(("size", "has_next"), ((30, False), (31, True)))
async def test_page_size_boundary_controls_next_navigation(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    size: int,
    has_next: bool,
) -> None:
    document = _expanded_document(seed_document, size)
    await _publish_fixture(database_resources, document, "Next boundary fixture")

    response = await server_search_client.get("/?limit=30")

    assert len(_rendered_entry_ids(response.text)) == 30
    assert ("More phrases" in response.text) is has_next


async def test_append_fragment_matches_the_full_page_without_the_root(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    document = _expanded_document(seed_document, 65)
    revision = await _publish_fixture(database_resources, document, "Append fixture")
    append_headers = {"HX-Request": "true", "HX-Target": "_reader-more"}
    section_ids: list[str] = []

    for page in (1, 2, 3):
        path = f"/?page={page}&limit=30&revision={revision}"
        full = await server_search_client.get(path)
        fragment = await server_search_client.get(path, headers=append_headers)

        assert full.status_code == 200
        assert fragment.status_code == 200
        _assert_reader_headers(full)
        _assert_reader_headers(fragment)
        assert _rendered_entry_ids(fragment.text) == _rendered_entry_ids(full.text)
        for forbidden in (
            "<main",
            # Entry links target the root by id, so only the root element itself
            # must be absent from an append.
            'id="_reader-phrasebook-list"',
            "<template",
            "<form",
            "<input",
            "<script",
            "_reader-page-status",
            "<!doctype",
        ):
            assert forbidden not in fragment.text
        assert fragment.text.count('id="_reader-more"') == (1 if page < 3 else 0)
        if page < 3:
            next_href = _ReaderLinks(full.text).links["More phrases"]
            assert parse_qs(urlsplit(next_href).query) == {
                "page": [str(page + 1)],
                "limit": ["30"],
                "revision": [str(revision)],
            }
            assert _ReaderLinks(fragment.text).links["More phrases"] == next_href
            assert (
                f'<a rel="next" href="{next_href}" hx-get="{next_href}" '
                'hx-target="#_reader-more" hx-swap="outerHTML"'
                in unescape(fragment.text)
            )
        rendered_sections = re.findall(
            r'<section class="group" id="([^"]+)"', fragment.text
        )
        assert rendered_sections
        assert all(
            re.fullmatch(rf"_group-[a-z0-9-]+-{page}-\d+", section_id)
            for section_id in rendered_sections
        )
        section_ids.extend(rendered_sections)

    assert len(section_ids) == len(set(section_ids))

    for headers in (
        {"HX-Request": "true"},
        {"HX-Request": "true", "HX-Target": "_reader-phrasebook-list"},
    ):
        root = await server_search_client.get(
            f"/?page=1&limit=30&revision={revision}", headers=headers
        )
        assert root.status_code == 200
        assert "<main" in root.text
        assert root.text.count('id="_reader-more"') == 1

    beyond_end = await server_search_client.get(
        f"/?page=4&limit=30&revision={revision}", headers=append_headers
    )
    assert beyond_end.status_code == 200
    assert "This page has no phrases." in beyond_end.text
    assert "_reader-more" not in beyond_end.text

    await _publish_fixture(database_resources, document, "Advance head")
    stale = await server_search_client.get(
        f"/?page=2&limit=30&revision={revision}", headers=append_headers
    )

    assert stale.status_code == 409
    _assert_reader_headers(stale)
    assert stale.text.count('id="_reader-error"') == 1
    assert "<section" not in stale.text


async def test_full_pages_keep_reset_links_above_the_groups_and_more_below(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    first = await server_search_client.get("/?page=1&limit=6")
    second = await server_search_client.get("/?page=2&limit=6")

    assert '<nav class="pagination"' not in first.text
    pagination = second.text.index('<nav class="pagination"')
    assert second.text.index('id="_reader-page-status"') < pagination
    assert pagination < second.text.index("<section")
    assert "Previous page" in second.text
    assert "First page" in second.text
    assert "Next page" not in second.text
    assert second.text.index('id="_reader-more"') > second.text.rindex("</section>")


async def test_enabled_reader_has_no_js_forms_and_encoded_navigation(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    query = 'a&b + / "quoted"'

    response = await server_search_client.get(
        "/", params={"q": query, "group": "connectors", "limit": 31}
    )
    decoded = unescape(response.text)

    assert response.status_code == 200
    assert 'method="get" action="/"' in response.text
    assert '<label class="search-label" for="_reader-search">' in response.text
    assert 'name="q" value="a&amp;b + / &#34;quoted&#34;"' in response.text
    assert re.search(r'<button\b[^>]*type="submit"[^>]*>Search</button>', response.text)
    assert 'type="submit">Refresh words</button>' in response.text
    assert 'hx-get="/"' in response.text
    assert "q=a%26b+%2B+%2F+%22quoted%22" in decoded
    assert 'name="group" value="connectors"' in response.text
    assert "page=1" in decoded
    assert "limit=31" in decoded
    assert 'name="revision"' not in response.text


async def test_direct_target_uses_shared_entry_markup_and_bounded_reference_urls(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )

    full = await server_search_client.get(
        f"/entries/geureonikka?revision={seeded.revision}"
    )
    partial = await server_search_client.get(
        f"/entries/geureonikka?revision={seeded.revision}",
        headers={"HX-Request": "true"},
    )

    for response in (full, partial):
        assert response.status_code == 200
        _assert_reader_headers(response)
        assert _rendered_entry_ids(response.text) == ["geureonikka"]
        assert 'class="entry-gloss"' in response.text
        assert 'class="usages"' in response.text
        assert 'class="notes"' in response.text
        assert "<em>saying</em>" in response.text
        assert (
            f'href="/entries/geuraeseo?revision={seeded.revision}#geuraeseo"'
            in response.text
        )
        assert "Browse all phrases" in response.text
        assert "_reader-phrasebook-snapshot" not in response.text
    assert "/static/js/app.js" in full.text
    assert "/static/js/app.js" not in partial.text
    assert "<!doctype html>" in full.text
    assert "<!doctype html>" not in partial.text
    assert partial.text.count('id="_reader-phrasebook-list"') == 1


async def test_ranked_group_runs_preserve_cross_group_order(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    connectors = [entry for entry in changed.entries if entry.group == "connectors"]
    reaction = next(entry for entry in changed.entries if entry.group == "reactions")
    connectors[0].roman = "unique-needle"
    reaction.gloss = "unique-needle"
    connectors[1].usages[0].label = "unique-needle"
    await _publish_fixture(database_resources, changed, "Ranked runs fixture")

    response = await server_search_client.get("/", params={"q": "unique-needle"})

    assert _rendered_entry_ids(response.text) == [
        connectors[0].id,
        reaction.id,
        connectors[1].id,
    ]
    assert re.findall(r'<section class="group" id="([^"]+)"', response.text) == [
        "_group-connectors-1-1",
        "_group-reactions-1-2",
        "_group-connectors-1-3",
    ]


async def test_enabled_reader_escapes_entry_group_and_reference_label_content(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    changed.groups[0].description = "<b>group</b>"
    source = changed.entries[0]
    source.hangul = "<b>head</b>"
    source.heardAs[0] = "<i>alias</i>"
    source.usages[0].label = "<u>label</u>"
    source.usages[0].example = "<span>example</span>"
    source.usages[0].translation = "<img> *safe*"
    source.usages[0].aside = "<aside>aside</aside>"
    source.notes.breakdown = "<strong>breakdown</strong>"
    target = next(entry for entry in changed.entries if entry.id == "geuraeseo")
    target.hangul = "<mark>target</mark>"
    target.roman = 'target "title"'
    await _publish_fixture(database_resources, changed, "Escaped bounded fixture")

    response = await server_search_client.get("/", params={"q": source.id})

    for raw in (
        "<b>group</b>",
        "<b>head</b>",
        "<i>alias</i>",
        "<u>label</u>",
        "<span>example</span>",
        "<img>",
        "<aside>aside</aside>",
        "<strong>breakdown</strong>",
        "<mark>target</mark>",
    ):
        assert raw not in response.text
    assert "&lt;b&gt;group&lt;/b&gt;" in response.text
    assert "&lt;i&gt;alias&lt;/i&gt;" in response.text
    assert "<em>safe</em>" in response.text
    assert "&lt;mark&gt;target&lt;/mark&gt;" in response.text
    assert "target &#34;title&#34;" in response.text


async def test_enabled_reader_keeps_internal_ids_outside_valid_content_ids(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    changed = seed_document.model_copy(deep=True)
    changed.groups.append(
        changed.groups[0].model_copy(
            update={
                "id": "reader-phrasebook-list",
                "name": "Collision group",
                "description": "Collision fixture",
            }
        )
    )
    changed.entries.append(
        changed.entries[-1].model_copy(
            deep=True,
            update={"id": "reader-error", "group": "reader-phrasebook-list"},
        )
    )
    await _publish_fixture(database_resources, changed, "Collision fixture")

    response = await server_search_client.get(
        "/", params={"group": "reader-phrasebook-list"}
    )

    assert 'id="_reader-phrasebook-list"' in response.text
    assert 'id="_group-reader-phrasebook-list-1-1"' in response.text
    assert '<article class="entry" id="reader-error"' in response.text
    assert 'id="_reader-error"' not in response.text


@pytest.mark.parametrize(
    "path",
    (
        "/?page=0",
        "/?page=2147483648",
        "/?limit=0",
        "/?limit=101",
        "/?revision=0",
        "/?refresh=invalid",
        "/?q=%00",
        "/?group=%00",
        f"/?q={'x' * 10_001}",
        "/entries/Bad",
    ),
    ids=(
        "page-zero",
        "page-overflow",
        "limit-zero",
        "limit-overflow",
        "revision-zero",
        "invalid-refresh",
        "query-nul",
        "group-nul",
        "query-too-long",
        "invalid-target",
    ),
)
async def test_enabled_reader_rejects_malformed_inputs_with_html(
    server_search_client: AsyncClient,
    server_search_resources: DatabaseResources,
    path: str,
) -> None:
    def reject_sql(*args: object) -> None:
        pytest.fail("invalid reader input reached SQL")

    engine = server_search_resources.engine.sync_engine
    event.listen(engine, "before_cursor_execute", reject_sql)
    try:
        responses = [
            await server_search_client.get(path),
            await server_search_client.get(path, headers={"HX-Request": "true"}),
        ]
    finally:
        event.remove(engine, "before_cursor_execute", reject_sql)

    for index, response in enumerate(responses):
        assert response.status_code == 422
        _assert_reader_headers(response)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "HX-Request, HX-Target, X-Asset-Version"
        assert response.text.count('id="_reader-error"') == 1
        assert 'role="alert"' in response.text
        assert "Check the address or search values" in response.text
        assert "<article" not in response.text
        assert ("<!doctype html>" in response.text) is (index == 0)


async def test_enabled_reader_handles_unknown_group_and_missing_target(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    unknown_group = await server_search_client.get("/?group=unknown-group")
    missing_targets = [
        await server_search_client.get("/entries/missing-entry"),
        await server_search_client.get(
            "/entries/missing-entry", headers={"HX-Request": "true"}
        ),
    ]

    assert unknown_group.status_code == 200
    assert "No phrases matched." in unknown_group.text
    assert _rendered_entry_ids(unknown_group.text) == []
    for index, missing_target in enumerate(missing_targets):
        assert missing_target.status_code == 404
        _assert_reader_headers(missing_target)
        assert 'id="_reader-error"' in missing_target.text
        assert "Phrase not found" in missing_target.text
        assert "Browse phrases" in missing_target.text
        assert ("<!doctype html>" in missing_target.text) is (index == 0)


async def test_enabled_reader_unseeded_errors_are_html(
    server_search_client: AsyncClient,
) -> None:
    responses = [
        await server_search_client.get("/"),
        await server_search_client.get("/", headers={"HX-Request": "true"}),
    ]

    for index, response in enumerate(responses):
        assert response.status_code == 503
        _assert_reader_headers(response)
        assert response.headers["cache-control"] == "no-store"
        assert response.text.count('id="_reader-error"') == 1
        assert "published corpus is not initialized" in response.text
        assert ("<!doctype html>" in response.text) is (index == 0)


@pytest.mark.parametrize("materialization_state", ("missing", "wrong-format"))
async def test_enabled_reader_reports_unavailable_search_materialization(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    materialization_state: str,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    async with database_resources.session_factory() as session, session.begin():
        if materialization_state == "missing":
            await session.execute(delete(RevisionMaterialization))
        else:
            await session.execute(
                update(RevisionMaterialization).values(format_version=2)
            )

    responses = [
        await server_search_client.get("/"),
        await server_search_client.get("/", headers={"HX-Request": "true"}),
    ]

    for index, response in enumerate(responses):
        assert response.status_code == 503
        _assert_reader_headers(response)
        assert 'id="_reader-error"' in response.text
        assert "Phrasebook unavailable" in response.text
        assert "Refresh words" in response.text
        assert "_reader-phrasebook-list" not in response.text
        assert ("<!doctype html>" in response.text) is (index == 0)


async def test_enabled_reader_reports_storage_failure_as_html() -> None:
    application = create_app(
        Settings(
            database_url="postgresql://unused:unused@127.0.0.1:1/k_recall_test",
        )
    )
    async with (
        application.router.lifespan_context(application),
        AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://test",
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client,
    ):
        responses = [
            await client.get("/"),
            await client.get("/", headers={"HX-Request": "true"}),
        ]

    for index, response in enumerate(responses):
        assert response.status_code == 503
        _assert_reader_headers(response)
        assert response.headers["cache-control"] == "no-store"
        assert 'id="_reader-error"' in response.text
        assert "published search is unavailable" in response.text
        assert ("<!doctype html>" in response.text) is (index == 0)


@pytest.mark.parametrize(
    ("path", "maximum_selects"),
    (("/?limit=30", 8), ("/entries/geureonikka", 6)),
)
async def test_enabled_reader_uses_bounded_selects_without_corpus_json(
    server_search_client: AsyncClient,
    server_search_resources: DatabaseResources,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    path: str,
    maximum_selects: int,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    statements: list[str] = []

    def capture_sql(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    engine = server_search_resources.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture_sql)
    try:
        response = await server_search_client.get(path)
    finally:
        event.remove(engine, "before_cursor_execute", capture_sql)

    assert response.status_code == 200
    assert statements
    assert len(statements) <= maximum_selects
    assert not any(".corpus" in statement for statement in statements)
    assert "_reader-phrasebook-snapshot" not in response.text


async def test_stale_page_and_target_errors_offer_safe_refresh_actions(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    first_revision = await _publish_fixture(
        database_resources, seed_document, "Initial stale fixture"
    )
    changed = seed_document.model_copy(deep=True)
    changed.entries[0].gloss = "Changed after first request"
    current_revision = await _publish_fixture(
        database_resources, changed, "Current stale fixture"
    )

    stale_page = await server_search_client.get(
        "/",
        params={
            "q": "a&b + /",
            "group": "connectors",
            "page": 2,
            "limit": 31,
            "revision": first_revision,
        },
    )
    stale_target = await server_search_client.get(
        f"/entries/geureonikka?revision={first_revision}",
        headers={"HX-Request": "true"},
    )
    decoded_page = unescape(stale_page.text)

    for response in (stale_page, stale_target):
        assert response.status_code == 409
        _assert_reader_headers(response)
        assert response.headers["cache-control"] == "no-store"
        assert response.text.count('id="_reader-error"') == 1
        assert f'data-current-revision="{current_revision}"' in response.text
        assert "_reader-phrasebook-list" not in response.text
    assert "q=a%26b+%2B+%2F" in decoded_page
    assert "group=connectors" in decoded_page
    assert "page=1" in decoded_page
    assert "limit=31" in decoded_page
    refresh_href = _ReaderLinks(stale_page.text).links["Refresh words"]
    assert "revision=" not in refresh_href
    assert parse_qs(urlsplit(refresh_href).query)["refresh"] == ["true"]
    assert _ReaderLinks(stale_target.text).links["Retry phrase"] == (
        "/entries/geureonikka#geureonikka"
    )


async def test_word_count_follows_the_published_revision_in_every_reader_view(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    full = await server_search_client.get("/")
    fragment = await server_search_client.get("/", headers={"HX-Request": "true"})
    target = await server_search_client.get(
        "/entries/maja", headers={"HX-Request": "true"}
    )
    filtered = await server_search_client.get("/?q=maja")

    assert (
        '<p id="_reader-word-count" class="word-count">'
        '<span class="word-count-number">18</span> words</p>' in full.text
    )
    for fragment_response in (fragment, target):
        assert (
            "<template data-reader-word-count>"
            '<span class="word-count-number">18</span> words</template>'
            in fragment_response.text
        )
    assert len(_rendered_entry_ids(filtered.text)) == 1
    assert '<span class="word-count-number">18</span> words' in filtered.text

    grown = seed_document.model_copy(deep=True)
    grown.entries.append(
        grown.entries[-1].model_copy(deep=True, update={"id": "extra-entry"})
    )
    await _publish_fixture(database_resources, grown, "Nineteenth entry")
    refreshed = await server_search_client.get("/?refresh=true")

    assert '<span class="word-count-number">19</span> words' in refreshed.text

    await _publish_fixture(
        database_resources, _single_entry_document(seed_document), "One entry only"
    )
    singular = await server_search_client.get("/")

    assert len(_rendered_entry_ids(singular.text)) == 1
    assert '<span class="word-count-number">1</span> word</p>' in singular.text


def _single_entry_document(seed_document: CorpusDocument) -> CorpusDocument:
    """Clear notes.related and notes.confusable, which marks them set, so the
    dump must exclude None values or CorpusDocument rejects the stored corpus.
    """
    single = seed_document.model_copy(deep=True)
    single.entries = single.entries[:1]
    single.entries[0].notes.related = None
    single.entries[0].notes.confusable = None
    return CorpusDocument.model_validate(
        single.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    )


async def test_word_count_reports_the_corpus_total_not_the_rendered_page(
    server_search_client: AsyncClient,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    document = _expanded_document(seed_document, 65)
    await _publish_fixture(database_resources, document, "Word count paging fixture")

    whole = await server_search_client.get("/?limit=100")
    second_page = await server_search_client.get("/?page=2&limit=30")
    grouped = await server_search_client.get("/?group=reactions")

    assert len(_rendered_entry_ids(whole.text)) == 65
    assert len(_rendered_entry_ids(second_page.text)) == 30
    assert len(_rendered_entry_ids(grouped.text)) == 3
    for response in (whole, second_page, grouped):
        assert '<span class="word-count-number">65</span> words' in response.text
