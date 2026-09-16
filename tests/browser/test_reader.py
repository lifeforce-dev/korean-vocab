"""Browser tests for local search and HTMX reader refreshes."""

import asyncio
import logging
import re
import socket
from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import asynccontextmanager, contextmanager
from itertools import pairwise
from os import getpid
from threading import Thread
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.async_api import (
    FloatRect,
    Locator,
    Page,
    Route,
    async_playwright,
    expect,
)

from k_recall.config import Settings
from k_recall.database import DatabaseResources
from k_recall.main import create_app
from k_recall.materialization import materialize_revision
from k_recall.models import PublishedState
from k_recall.repository import add_revision
from k_recall.schemas import CorpusDocument, Notes, Usage
from k_recall.service import seed_initial_corpus
from k_recall.templating import ASSET_VERSION
from tests.browser_support import LATE_CANCELLED_RESPONSES, hold_reader_responses

COLLISION_ENTRY_IDS = (
    "phrasebook-snapshot",
    "search",
    "phrasebook",
    "phrasebook-list",
    "refresh-indicator",
    "refresh-status",
    "chips",
    "notifications",
    "group-connectors",
    "shared-id",
    "reader-search",
    "a" * 64,
)
SENTINEL_CONFIRMS = """
window.readerConfirms = 0;
document.addEventListener('htmx:confirm', event => {
  if (event.detail.target?.id === '_reader-more') window.readerConfirms += 1;
});
"""
logger = logging.getLogger(__name__)


@contextmanager
def _browser_server(settings: Settings) -> Generator[str]:
    application = create_app(settings)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(application, log_level="error", lifespan="on")
    )
    thread = Thread(
        target=server.run,
        kwargs={"sockets": [listener]},
        daemon=True,
    )
    thread.start()
    logger.info("Reader verification started: pid=%s port=%s", getpid(), port)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0
        logger.info("Reader verification stopped: pid=%s port=%s", getpid(), port)


@pytest.fixture(scope="module")
def server_browser_url(server_search_settings: Settings) -> Iterator[str]:
    with _browser_server(server_search_settings) as url:
        yield url


@asynccontextmanager
async def _browser_page(
    base_url: str,
    *,
    width: int = 1200,
    height: int = 900,
    reduced_motion: Literal["reduce", "no-preference"] = "no-preference",
    java_script_enabled: bool = True,
) -> AsyncGenerator[Page]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(
            base_url=base_url,
            viewport={"width": width, "height": height},
            reduced_motion=reduced_motion,
            java_script_enabled=java_script_enabled,
        )
        await context.add_init_script(
            "window.__cspViolations = [];"
            "document.addEventListener('securitypolicyviolation', event => "
            "window.__cspViolations.push(event.violatedDirective));"
        )
        try:
            yield await context.new_page()
        finally:
            await context.close()
            await browser.close()


def _record_appends(page: Page) -> list[str]:
    """Collect the URL of every request HTMX sends for the "More phrases" link."""
    appends: list[str] = []
    page.on(
        "request",
        lambda request: (
            appends.append(request.url)
            if request.headers.get("hx-target") == "_reader-more"
            else None
        ),
    )
    return appends


async def _open_reader_without_auto_append(page: Page, url: str) -> list[str]:
    """Open url and prove the "More phrases" link starts below the fold."""
    appends = _record_appends(page)
    await page.goto(url)
    more = page.locator("#_reader-more")
    await expect(more).to_have_count(1)
    await expect(more).not_to_be_in_viewport()
    assert appends == []
    return appends


async def _suppress_reveal(page: Page) -> None:
    """Set HTMX's data-hx-revealed marker so a scroll or focus cannot append."""
    await page.locator("#_reader-more a").evaluate(
        "element => element.setAttribute('data-hx-revealed', 'true')"
    )


async def _assert_keyboard_focus_visible(page: Page, target: Locator) -> None:
    await expect(target).to_have_count(1)
    candidate_controls = page.locator(
        "a[href], button:not([disabled]), input:not([disabled]), "
        "select:not([disabled]), textarea:not([disabled]), "
        "[tabindex]:not([tabindex='-1']), "
        "[contenteditable]:not([contenteditable='false'])"
    )
    maximum_tabs = await candidate_controls.count()
    for _ in range(maximum_tabs):
        await page.keyboard.press("Tab")
        if await target.evaluate("element => element === document.activeElement"):
            break
    else:
        pytest.fail("Keyboard traversal did not reach the requested control")

    await expect(target).to_be_focused()
    assert await target.evaluate("element => element.matches(':focus-visible')")
    await expect(target).to_be_in_viewport()
    outline = await target.evaluate(
        """element => {
            const style = getComputedStyle(element);
            const color = style.outlineColor;
            const alphaText = color.includes("/")
                ? color.slice(color.lastIndexOf("/") + 1)
                : color.startsWith("rgba(")
                    ? color.slice(color.lastIndexOf(",") + 1)
                    : "1";
            return {
                alpha: color === "transparent" ? 0 : Number.parseFloat(alphaText),
                style: style.outlineStyle,
                width: Number.parseFloat(style.outlineWidth),
            };
        }"""
    )
    assert outline["style"] not in {"none", "hidden"}
    assert outline["width"] > 0
    assert outline["alpha"] > 0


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


def _collision_document(seed_document: CorpusDocument) -> CorpusDocument:
    changed = seed_document.model_copy(deep=True)
    changed.groups.append(
        changed.groups[0].model_copy(
            update={
                "id": "shared-id",
                "name": "Collision group",
                "description": "Schema-valid IDs that match reader names.",
            }
        )
    )
    source_entry = changed.entries[-1]
    for entry_id in COLLISION_ENTRY_IDS:
        changed.entries.append(
            source_entry.model_copy(
                deep=True,
                update={
                    "id": entry_id,
                    "group": "shared-id",
                    "roman": entry_id.replace("-", " "),
                    "heardAs": [entry_id],
                    "gloss": f"collision {entry_id}",
                },
            )
        )
    maja = next(entry for entry in changed.entries if entry.id == "maja")
    maja.notes.related = ["phrasebook-snapshot"]
    return CorpusDocument.model_validate(
        changed.model_dump(mode="json", exclude_unset=True)
    )


@pytest.mark.parametrize("width", (1200, 380))
async def test_server_keyboard_focus_indicators_are_visible(
    server_browser_url: str,
    seeded_revision: int,
    width: int,
) -> None:
    async with _browser_page(server_browser_url, width=width) as page:
        await page.goto("/")
        for target in (
            page.locator("#_reader-search"),
            page.locator('.chip[data-group="connectors"]'),
            page.locator("#geureonikka a.entry-link").first,
        ):
            await _assert_keyboard_focus_visible(page, target)


def _boxes_overlap(first: FloatRect, second: FloatRect) -> bool:
    return (
        first["x"] < second["x"] + second["width"]
        and second["x"] < first["x"] + first["width"]
        and first["y"] < second["y"] + second["height"]
        and second["y"] < first["y"] + first["height"]
    )


@pytest.mark.parametrize("width", (1200, 380))
async def test_server_word_count_shares_the_status_row_without_growing_the_bar(
    server_browser_url: str,
    seeded_revision: int,
    width: int,
) -> None:
    async with _browser_page(server_browser_url, width=width) as page:
        await page.goto("/")
        word_count = page.locator("#_reader-word-count")
        await expect(word_count).to_be_visible()
        await expect(word_count).to_have_text("18 words")
        count_box = await word_count.bounding_box()
        pending_box = await page.locator("#_reader-pending").bounding_box()
        row_box = await page.locator(".status-row").bounding_box()
        status_box = await page.locator("#_reader-refresh-status").bounding_box()
        assert count_box is not None
        assert pending_box is not None
        assert row_box is not None
        assert status_box is not None
        assert not _boxes_overlap(count_box, pending_box)
        assert row_box["height"] == status_box["height"]

        measure_bar = "document.querySelector('.bar').offsetHeight"
        shown_height = await page.evaluate(measure_bar)
        await word_count.evaluate(
            "element => element.style.setProperty('display', 'none')"
        )
        hidden_height = await page.evaluate(measure_bar)
        await word_count.evaluate("element => element.style.removeProperty('display')")

        assert hidden_height == shown_height
        await expect(word_count).to_be_visible()


@pytest.mark.parametrize("width", (1200, 380))
async def test_no_javascript_loaded_page_preserves_content_and_layout(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    width: int,
) -> None:
    seeded = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )

    async with _browser_page(
        server_browser_url,
        width=width,
        java_script_enabled=False,
    ) as page:
        await page.goto("/#hoksi")
        assert await page.locator(".entry").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        ) == [entry.id for entry in seed_document.entries]
        await expect(page.locator(".group")).to_have_count(7)
        await expect(page.locator(".entry-gloss")).to_have_count(18)
        await expect(page.locator(".usages")).to_have_count(18)
        await expect(page.locator(".notes")).to_have_count(18)
        await expect(page.locator("#hoksi")).to_be_in_viewport()
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        for selector in (".entry-gloss", ".usages", ".notes"):
            await expect(page.locator(f"#hoksi {selector}")).to_be_visible()
        await page.emulate_media(media="print")
        for selector in (".entry-gloss", ".usages", ".notes"):
            await expect(page.locator(f"#hoksi {selector}")).to_be_visible()

        related = page.locator("#geureonikka a.entry-link").first
        await expect(related).to_have_attribute(
            "href", f"/entries/geuraeseo?revision={seeded.revision}#geuraeseo"
        )
        await related.click()
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator("#geuraeseo")).to_be_visible()
        await expect(page).to_have_url(
            re.compile(rf"/entries/geuraeseo\?revision={seeded.revision}#geuraeseo$")
        )


async def test_server_search_coalesces_ime_and_keeps_caret_keyboard_and_group(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    async with _browser_page(server_browser_url) as page:
        await page.clock.install(time=0)
        await page.clock.pause_at(1000)
        await page.goto("/")
        requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                requests.append(request.url)
                if request.url.startswith(server_browser_url)
                else None
            ),
        )
        search = page.locator("#_reader-search")
        await search.focus()
        await search.evaluate(
            "element => { window.savedSearch = element; "
            "for (const text of ['e', 'exa', 'exactly']) { "
            "element.value = text; element.dispatchEvent(new InputEvent('input', "
            "{bubbles: true})); } element.setSelectionRange(2, 4); }"
        )
        await page.clock.run_for(99)
        assert requests == []
        await page.clock.run_for(1)
        await expect(page.locator(".entry")).to_have_count(2)
        assert len(requests) == 1
        assert await search.evaluate(
            "element => element === window.savedSearch && "
            "element.selectionStart === 2 && element.selectionEnd === 4"
        )
        await expect(search).to_be_focused()
        assert "q=exactly" in page.url

        requests.clear()
        await search.evaluate(
            "element => element.dispatchEvent(new CompositionEvent("
            "'compositionstart', {bubbles: true}))"
        )
        await search.evaluate(
            "element => { element.value = '\\u3131'; "
            "element.dispatchEvent(new InputEvent('input', "
            "{bubbles: true, isComposing: true})); }"
        )
        await search.press("Enter")
        await page.clock.run_for(500)
        assert requests == []
        await search.evaluate(
            "element => { element.value = '\\uadf8\\ub7fc'; "
            "element.dispatchEvent(new CompositionEvent('compositionend', "
            "{bubbles: true})); element.dispatchEvent(new InputEvent('input', "
            "{bubbles: true})); }"
        )
        await page.clock.run_for(100)
        await expect(page.locator(".entry").first).to_have_id("geureom")
        assert len(requests) == 1

        requests.clear()
        await search.fill("exactly")
        await search.press("Enter")
        await expect(page.locator(".entry").first).to_have_id("maja")
        await page.clock.run_for(200)
        assert len(requests) == 1
        reactions = page.locator('.chips .chip[data-group="reactions"]')
        await reactions.click()
        await expect(reactions).to_have_attribute("aria-current", "page")
        await search.focus()
        await search.press("Escape")
        await expect(search).to_have_value("")
        await expect(search).not_to_be_focused()
        await expect(page.locator(".entry")).to_have_count(3)
        await expect(reactions).to_have_attribute("aria-current", "page")
        await page.locator("body").press("/")
        await expect(search).to_be_focused()
        await reactions.click()
        await expect(page.locator(".entry")).to_have_count(18)
        await search.fill("bekjae")
        await page.get_by_role("button", name="Clear search", exact=True).click()
        await expect(search).to_have_value("")
        await page.clock.run_for(100)
        await expect(page.locator(".entry")).to_have_count(18)
        assert await search.evaluate("element => element === window.savedSearch")
        assert (
            await page.locator(
                ".chip-count, .group-count, script[type='application/json']"
            ).count()
            == 0
        )
        assert await page.evaluate("window.__cspViolations") == []


@pytest.mark.parametrize("legacy", [True, False])
async def test_refresh_replaces_old_assets_and_restores_word_colors(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    legacy: bool,
) -> None:
    corpus = seed_document.model_copy(deep=True)
    next(entry for entry in corpus.entries if entry.id == "maja").tags = ["agreement"]
    await seed_initial_corpus(database_resources.session_factory, corpus)
    async with _browser_page(server_browser_url) as page:

        async def old_document(route: Route) -> None:
            response = await route.fetch()
            html = await response.text()
            if legacy:
                html = re.sub(r" hx-headers='[^']*'", "", html)
                html = html.replace(f"?v={ASSET_VERSION}", "")
            else:
                html = html.replace(ASSET_VERSION, "older-build")
            await route.fulfill(response=response, body=html)

        async def old_stylesheet(route: Route) -> None:
            version = parse_qs(urlsplit(route.request.url).query).get("v")
            if version == [ASSET_VERSION]:
                await route.continue_()
            else:
                await route.fulfill(
                    content_type="text/css", body=".example-target { color: inherit; }"
                )

        await page.route(f"{server_browser_url}/?**", old_document, times=1)
        await page.route(f"{server_browser_url}/static/css/styles.css*", old_stylesheet)
        await page.goto("/?q=maja&group=reactions")
        target = page.locator("#maja .example-target").first
        assert await target.evaluate(
            "element => getComputedStyle(element).color === "
            "getComputedStyle(element.parentElement).color"
        )

        await page.get_by_role("button", name="Refresh words").click()
        await page.wait_for_url("**refresh=true**", wait_until="load")

        assert await target.evaluate(
            "element => getComputedStyle(element).color !== "
            "getComputedStyle(element.parentElement).color"
        )
        assert await page.locator(".entry-tags-label").evaluate(
            "element => parseFloat(getComputedStyle(element).marginRight) > 0"
        )
        assert parse_qs(urlsplit(page.url).query)["q"] == ["maja"]
        assert parse_qs(urlsplit(page.url).query)["group"] == ["reactions"]
        async with page.expect_response(
            lambda response: response.request.headers.get("hx-request") == "true"
        ) as refreshed:
            await page.get_by_role("button", name="Refresh words").click()
        response = await refreshed.value
        assert "hx-redirect" not in response.headers
        assert response.request.headers["x-asset-version"] == ASSET_VERSION
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_failures_retain_content_and_refresh_updates_removed_groups(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    initial = await seed_initial_corpus(
        database_resources.session_factory, seed_document
    )
    async with _browser_page(server_browser_url) as page:
        await page.goto("/?q=exactly&group=reactions&limit=1")
        search = page.locator("#_reader-search")
        result = page.locator("#_reader-phrasebook-list")
        word_count = page.locator("#_reader-word-count")
        previous_url = page.url
        await expect(word_count).to_have_text("18 words")
        await page.context.set_offline(True)
        await search.fill("bekjae")
        await expect(page.get_by_role("alert")).to_contain_text("Request failed")
        await expect(page.locator("#maja")).to_be_visible()
        await expect(result).to_have_attribute("data-revision", str(initial.revision))
        await expect(result).to_have_attribute("aria-busy", "false")
        await expect(word_count).to_have_text("18 words")
        assert page.url == previous_url
        await page.context.set_offline(False)
        await page.get_by_role("link", name="Retry request").click()
        await expect(result).to_have_attribute("data-query", "bekjae")
        await expect(page.get_by_role("alert")).to_have_count(0)

        async def unavailable(route: Route) -> None:
            await route.fulfill(
                status=502, content_type="text/plain", body="Gateway error"
            )

        await page.route(f"{server_browser_url}/?**", unavailable, times=1)
        await page.get_by_role("button", name="Refresh words").click()
        await expect(page.get_by_role("alert")).to_contain_text("Request failed")
        await expect(result).to_have_attribute("data-query", "bekjae")
        await expect(result).to_have_attribute("aria-busy", "false")
        await page.get_by_role("link", name="Retry request").click()
        await expect(page.get_by_role("alert")).to_have_count(0)

        await search.fill("exactly")
        await search.press("Enter")
        await expect(page.locator("#maja")).to_be_visible()
        changed = seed_document.model_copy(deep=True)
        changed.groups = [group for group in changed.groups if group.id != "reactions"]
        changed.entries = [
            entry for entry in changed.entries if entry.group != "reactions"
        ]
        remaining_ids = {entry.id for entry in changed.entries}
        for entry in changed.entries:
            if entry.notes.related:
                entry.notes.related = [
                    value for value in entry.notes.related if value in remaining_ids
                ]
            if entry.notes.confusable:
                entry.notes.confusable = [
                    value for value in entry.notes.confusable if value in remaining_ids
                ]
        changed.groups.append(
            changed.groups[0].model_copy(
                update={"id": "new-group", "name": "New group"}
            )
        )
        revision = await _publish_fixture(
            database_resources,
            CorpusDocument.model_validate(changed.model_dump(exclude_unset=True)),
            "Remove selected group",
        )
        await page.evaluate("location.hash = 'geureonikka'")
        await expect(page.get_by_role("alert")).to_contain_text("phrasebook changed")
        await expect(page.locator("#maja")).to_be_visible()
        await expect(search).to_have_value("exactly")
        await expect(
            page.locator('.chips .chip[aria-current="page"]')
        ).to_have_attribute("data-group", "reactions")
        await expect(word_count).to_have_text("18 words")
        await page.get_by_role("button", name="Refresh words").click()
        await expect(result).to_have_attribute("data-revision", str(revision))
        await expect(result).to_have_attribute("data-group", "")
        await expect(word_count).to_have_text("15 words")
        await expect(search).to_have_value("exactly")
        await expect(
            page.locator('.chips .chip[data-group="reactions"]')
        ).to_have_count(0)
        await expect(
            page.locator('.chips .chip[data-group="new-group"]')
        ).to_be_visible()
        await expect(page.locator("#geureonikka")).to_be_visible()
        assert "refresh=" not in page.url and "revision=" not in page.url
        assert "page=1" in page.url and "group=" not in page.url
        await page.evaluate("location.hash = 'maja'")
        await expect(page.get_by_role("alert")).to_contain_text("Phrase not found")
        await expect(page.locator("#geureonikka")).to_be_visible()
        await page.evaluate("location.hash = 'Bad'")
        await expect(page.get_by_role("alert")).to_contain_text("Check this request")
        await expect(page.locator("#geureonikka")).to_be_visible()
        await expect(result).to_have_attribute("aria-busy", "false")


def _large_reader_document(seed_document: CorpusDocument) -> CorpusDocument:
    document = _collision_document(seed_document)
    source = document.entries[-1]
    for index in range(len(document.entries), 5000):
        document.entries.append(
            source.model_copy(
                deep=True,
                update={
                    "id": f"scale-entry-{index}",
                    "group": document.groups[index % len(document.groups)].id,
                    "roman": f"scale spelling {index}",
                    "heardAs": [f"alias {index}"],
                    "gloss": f"scale phrase {index}",
                    "usages": [
                        Usage(
                            label="spoken", example="Example", translation="A *phrase*"
                        )
                    ],
                    "notes": Notes(related=["geureonikka"]),
                },
            )
        )
    document.entries[0].notes.related = [document.entries[-1].id]
    document.entries[-1].group = "shared-id"
    assert len(document.model_dump_json(exclude_unset=True).encode()) < 2 * 1024 * 1024
    return CorpusDocument.model_validate(
        document.model_dump(mode="json", exclude_unset=True)
    )


@pytest.mark.parametrize(
    ("width", "motion"), [(1200, "no-preference"), (380, "reduce")]
)
async def test_server_5000_entry_target_links_hash_history_and_layout(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    width: int,
    motion: Literal["reduce", "no-preference"],
) -> None:
    document = _large_reader_document(seed_document)
    revision = await _publish_fixture(database_resources, document, "Large reader")
    async with _browser_page(
        server_browser_url, width=width, reduced_motion=motion
    ) as page:
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto("/?q=kulonikka&group=connectors&limit=1")
        requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                requests.append(request.url)
                if request.url.startswith(server_browser_url)
                else None
            ),
        )
        await page.locator("#geureonikka a.entry-link").click()
        target = page.locator("#scale-entry-4999")
        await expect(target).to_be_focused()
        assert requests == [
            f"{server_browser_url}/entries/scale-entry-4999?revision={revision}"
        ]
        await expect(page.locator("#_reader-search")).to_have_value("")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator('.chips [aria-current="page"]')).to_have_count(0)
        await expect(target).to_have_class(re.compile(r"\bis-highlighted\b"))
        await page.wait_for_function(
            "() => document.querySelector('#scale-entry-4999')"
            ".getBoundingClientRect().top "
            ">= document.querySelector('.bar').getBoundingClientRect().bottom - 1"
        )
        for selector in (".entry-gloss", ".usages", ".notes"):
            await expect(target.locator(selector)).to_be_visible()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert (
            await target.evaluate(
                "element => getComputedStyle(element)"
                ".getPropertyValue('--group-hue').trim()"
            )
            == "#f2b344"
        )
        if motion == "reduce":
            assert (
                await target.evaluate(
                    "element => getComputedStyle(element).animationName"
                )
                == "none"
            )
            await page.context.set_offline(True)
            await page.locator("#_reader-search").fill("unavailable")
            await expect(page.get_by_role("alert")).to_be_visible()
            await expect(target).not_to_have_class(re.compile(r"\bis-highlighted\b"))
            await page.context.set_offline(False)
        await page.go_back()
        await expect(page.locator("#_reader-search")).to_have_value("kulonikka")
        await expect(page.locator("#geureonikka")).to_be_visible()
        await page.go_forward()
        await expect(target).to_be_focused()
        await page.goto("/#scale-entry-4999")
        await expect(target).to_be_focused()
        await page.evaluate("location.hash = 'phrasebook-snapshot'")
        await expect(page.locator("#phrasebook-snapshot")).to_be_focused()
        ids = await page.locator("[id]").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        )
        assert len(ids) == len(set(ids))
        await page.goto("/entries/geureonikka#geureonikka")
        await page.get_by_role("link", name="Browse all phrases").click()
        await expect(page.locator("#_reader-search")).to_be_visible()
        await page.locator("#_reader-search").fill("kulonikka")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator("#geureonikka em").first).to_be_visible()
        assert errors == []
        assert await page.evaluate("window.__cspViolations") == []


async def _reader_action(page: Page, action: str) -> None:
    match action:
        case "search":
            await page.locator("#_reader-search").fill("exactly")
            await page.locator("#_reader-search").press("Enter")
        case "refresh":
            await page.locator("#_reader-search").fill("kulonikka")
            await page.get_by_role("button", name="Refresh words").click()
        case "target":
            await page.locator("#geureonikka a.entry-link").first.click()
        case "missing":
            await page.evaluate("location.hash = 'missing-phrase'")
        case _:
            pytest.fail(f"Unknown reader action {action}")


async def _assert_reader_controls(
    page: Page, *, query: str, group: str, limit: int, revision: int
) -> None:
    await expect(page.locator("#_reader-phrasebook")).to_have_attribute(
        "data-revision", str(revision)
    )
    for form_name in ("search-form", "refresh-form"):
        form = page.locator(f".{form_name}")
        for name, value in {"q": query, "group": group, "limit": str(limit)}.items():
            await expect(form.locator(f'[name="{name}"]')).to_have_value(value)
    selected = page.locator(".chips .chip[aria-current=page]")
    if group:
        await expect(selected).to_have_attribute("data-group", group)
    else:
        await expect(selected).to_have_count(0)


async def _assert_reader_page(
    page: Page,
    *,
    entry_ids: list[str],
    query: str,
    group: str,
    page_number: int,
    limit: int,
    revision: int,
    has_more: bool,
    url_revision: int | None = None,
) -> None:
    result = page.locator("#_reader-phrasebook-list")
    await expect(result).to_have_attribute("data-page", str(page_number))
    assert await result.evaluate("element => ({...element.dataset})") == {
        "revision": str(revision),
        "query": query,
        "group": group,
        "page": str(page_number),
        "limit": str(limit),
        "hasMore": str(has_more).lower(),
    }
    assert (
        await result.locator("article[data-entry-id]").evaluate_all(
            "entries => entries.map(entry => entry.id)"
        )
        == entry_ids
    )
    await _assert_reader_controls(
        page, query=query, group=group, limit=limit, revision=revision
    )
    address = urlsplit(page.url)
    assert address.path == "/"
    assert address.fragment == ""
    parameters = {"page": [str(page_number)], "limit": [str(limit)]}
    if query:
        parameters["q"] = [query]
    if group:
        parameters["group"] = [group]
    if url_revision is not None:
        parameters["revision"] = [str(url_revision)]
    assert parse_qs(address.query, keep_blank_values=True) == parameters


@pytest.mark.parametrize("link_kind", ["group", "target", "more"])
@pytest.mark.parametrize("click_kind", ["modifier", "middle"])
async def test_server_modified_links_open_native_pages_and_preserve_reader(
    server_browser_url: str,
    seeded_revision: int,
    link_kind: str,
    click_kind: str,
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        appends = await _open_reader_without_auto_append(
            page, "/?group=connectors&limit=1"
        )
        await page.get_by_role("button", name="Refresh words").click()
        await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
            "aria-busy", "false"
        )
        requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                requests.append(request.url)
                if request.headers.get("hx-request") == "true"
                else None
            ),
        )
        # The refresh installed a fresh sentinel, and scrolling to any link
        # below the fold reveals it.
        await _suppress_reveal(page)
        match link_kind:
            case "group":
                link = page.locator('.chips .chip[data-group="reactions"]')
            case "target":
                link = page.locator("#geureonikka a.entry-link").first
            case "more":
                link = page.locator("#_reader-more a")
            case _:
                pytest.fail(f"Unknown link kind {link_kind}")
        await link.evaluate(
            "element => { const label = document.createElement('span'); "
            "label.textContent = element.textContent; element.replaceChildren(label); }"
        )
        original_url = page.url
        original_html = await page.locator("#_reader-phrasebook-list").inner_html()
        original_controls = await page.locator(".bar").inner_html()
        async with page.context.expect_page(timeout=5000) as opened:
            if click_kind == "modifier":
                await link.locator("span").click(modifiers=["ControlOrMeta"])
            else:
                await link.locator("span").click(button="middle")
        opened_page = await opened.value
        try:
            await opened_page.wait_for_load_state("domcontentloaded")
            if link_kind == "target":
                result = opened_page.locator("#_reader-phrasebook-list")
                await expect(result).to_have_attribute("data-target-id", "geuraeseo")
                await expect(result).to_have_attribute(
                    "data-revision", str(seeded_revision)
                )
                assert await result.locator("article").evaluate_all(
                    "entries => entries.map(entry => entry.id)"
                ) == ["geuraeseo"]
                address = urlsplit(opened_page.url)
                assert address.path == "/entries/geuraeseo"
                assert address.fragment == "geuraeseo"
                assert parse_qs(address.query) == {"revision": [str(seeded_revision)]}
            elif link_kind == "more":
                await _assert_reader_page(
                    opened_page,
                    entry_ids=["geuraeseo"],
                    query="",
                    group="connectors",
                    page_number=2,
                    limit=1,
                    revision=seeded_revision,
                    has_more=True,
                    url_revision=seeded_revision,
                )
            else:
                await _assert_reader_page(
                    opened_page,
                    entry_ids=["maja"],
                    query="",
                    group="reactions",
                    page_number=1,
                    limit=1,
                    revision=seeded_revision,
                    has_more=True,
                )
            assert requests == []
            assert page.url == original_url
            assert await page.locator("#_reader-phrasebook-list").inner_html() == (
                original_html
            )
            assert await page.locator(".bar").inner_html() == original_controls
            await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
                "aria-busy", "false"
            )
            assert appends == []
        finally:
            await opened_page.close()


@pytest.mark.parametrize("width", [1200, 380])
async def test_server_keyboard_pagination_focus_and_history(
    server_browser_url: str, seeded_revision: int, width: int
) -> None:
    async with _browser_page(server_browser_url, width=width, height=400) as page:
        appends = await _open_reader_without_auto_append(
            page, "/?q=geu&group=connectors&page=3&limit=1"
        )
        for link_name, page_number, entry_id in (
            ("Previous page", 2, "geuraeseo"),
            ("First page", 1, "geureonikka"),
        ):
            link = page.get_by_role("link", name=link_name, exact=True)
            await link.focus()
            await link.press("Enter")
            await _assert_reader_page(
                page,
                entry_ids=[entry_id],
                query="geu",
                group="connectors",
                page_number=page_number,
                limit=1,
                revision=seeded_revision,
                has_more=True,
            )
            page_status = page.locator("#_reader-page-status")
            await expect(page_status).to_be_focused()
            await expect(page_status).to_have_text(f"Page {page_number}")
            await expect(page_status).to_be_in_viewport()
            assert await page_status.evaluate(
                "element => element.getBoundingClientRect().top >= "
                "document.querySelector('.bar').getBoundingClientRect().bottom"
            )
            await expect(page.locator(".is-highlighted")).to_have_count(0)
        for direction, page_number, entry_id in (
            ("back", 2, "geuraeseo"),
            ("back", 3, "geureom"),
            ("forward", 2, "geuraeseo"),
        ):
            if direction == "back":
                await page.go_back()
            else:
                await page.go_forward()
            await _assert_reader_page(
                page,
                entry_ids=[entry_id],
                query="geu",
                group="connectors",
                page_number=page_number,
                limit=1,
                revision=seeded_revision,
                has_more=True,
            )
        await page.locator('.chips .chip[data-group="reactions"]').click()
        for direction, group, entry_ids, page_number, has_more in (
            ("chip", "reactions", [], 1, False),
            ("back", "connectors", ["geuraeseo"], 2, True),
            ("forward", "reactions", [], 1, False),
        ):
            if direction == "back":
                await page.go_back()
            elif direction == "forward":
                await page.go_forward()
            await _assert_reader_page(
                page,
                entry_ids=entry_ids,
                query="geu",
                group=group,
                page_number=page_number,
                limit=1,
                revision=seeded_revision,
                has_more=has_more,
            )
        assert appends == []
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_held_page_preserves_input_focus_and_selection(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        appends = await _open_reader_without_auto_append(
            page, "/?q=geu&group=connectors&page=2&limit=1"
        )
        await _suppress_reveal(page)
        arrived = await hold_reader_responses(page, server_browser_url)
        previous_page = page.get_by_role("link", name="Previous page")
        await previous_page.focus()
        await previous_page.press("Enter")
        response = await asyncio.wait_for(arrived.get(), timeout=5)
        search = page.locator("#_reader-search")
        try:
            await search.focus()
            await search.evaluate(
                "element => { window.savedSearch = element; "
                "element.setSelectionRange(1, 3); }"
            )
        finally:
            response.set()
        await _assert_reader_page(
            page,
            entry_ids=["geureonikka"],
            query="geu",
            group="connectors",
            page_number=1,
            limit=1,
            revision=seeded_revision,
            has_more=True,
        )
        await expect(search).to_be_focused()
        assert await search.evaluate(
            "element => element === window.savedSearch && "
            "element.selectionStart === 1 && element.selectionEnd === 3"
        )
        await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
            "aria-busy", "false"
        )
        assert arrived.empty()
        assert appends == []


async def test_server_stale_revision_page_retains_focused_link(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    seeded_revision: int,
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        appends = await _open_reader_without_auto_append(
            page, "/?q=geu&group=connectors&page=2&limit=1"
        )
        changed = seed_document.model_copy(deep=True)
        changed.entries[0].gloss = "Updated connector"
        changed.entries.append(
            changed.entries[-1].model_copy(deep=True, update={"id": "extra-entry"})
        )
        await _publish_fixture(database_resources, changed, "Stale keyboard page")
        previous_page = page.get_by_role("link", name="Previous page")
        await previous_page.focus()
        await previous_page.press("Enter")
        await expect(page.get_by_role("alert")).to_be_visible()
        await expect(page.locator("#_reader-word-count")).to_have_text("18 words")
        await _assert_reader_page(
            page,
            entry_ids=["geuraeseo"],
            query="geu",
            group="connectors",
            page_number=2,
            limit=1,
            revision=seeded_revision,
            has_more=True,
        )
        await expect(previous_page).to_be_focused()
        await expect(page.locator("#_reader-page-status")).not_to_be_focused()
        await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
            "aria-busy", "false"
        )
        # The failed page request left the list it did not replace on screen, so
        # that list still appends, and the pinned revision answers with a 409.
        async with page.expect_response(
            lambda response: response.request.headers.get("hx-target") == "_reader-more"
        ) as appended:
            await page.locator("#_reader-more").scroll_into_view_if_needed()
        assert (await appended.value).status == 409
        await expect(page.get_by_role("alert")).to_contain_text("phrasebook changed")
        assert len(appends) == 1


async def test_server_stale_revision_append_keeps_content_and_focus(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    seeded_revision: int,
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        await _open_reader_without_auto_append(page, "/?q=geu&group=connectors&limit=1")
        await _suppress_reveal(page)
        changed = seed_document.model_copy(deep=True)
        changed.entries[0].gloss = "Updated connector"
        changed.entries.append(
            changed.entries[-1].model_copy(deep=True, update={"id": "extra-entry"})
        )
        revision = await _publish_fixture(
            database_resources, changed, "Stale keyboard append"
        )
        result = page.locator("#_reader-phrasebook-list")
        word_count = page.locator("#_reader-word-count")
        sentinel = page.locator("#_reader-more a")
        await sentinel.focus()
        await sentinel.press("Enter")
        await expect(page.get_by_role("alert")).to_contain_text("phrasebook changed")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator(".entry").first).to_have_id("geureonikka")
        await expect(sentinel).to_be_focused()
        await expect(word_count).to_have_text("18 words")
        await expect(result).to_have_attribute("data-revision", str(seeded_revision))
        # Appends never write aria-busy, so the attribute is absent, not "false".
        await expect(result).not_to_have_attribute("aria-busy", "true")
        await page.get_by_role("link", name="Refresh words").click()
        await expect(result).to_have_attribute("data-revision", str(revision))
        await expect(word_count).to_have_text("19 words")
        assert await page.evaluate("window.__cspViolations") == []


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("search", "target"),
        ("refresh", "search"),
        ("refresh", "target"),
        ("missing", "search"),
    ],
)
async def test_server_reverse_responses_cannot_overwrite_a_newer_intent(
    server_browser_url: str,
    seeded_revision: int,
    older: str,
    newer: str,
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        await page.add_init_script(LATE_CANCELLED_RESPONSES)
        appends = await _open_reader_without_auto_append(
            page, "/?group=connectors&limit=1"
        )
        await _suppress_reveal(page)
        arrived = await hold_reader_responses(page, server_browser_url)
        await _reader_action(page, older)
        old_response = await asyncio.wait_for(arrived.get(), timeout=5)
        await _reader_action(page, newer)
        new_response = await asyncio.wait_for(arrived.get(), timeout=5)
        new_response.set()
        await page.wait_for_function("() => window.readerLoads.length === 1")
        result = page.locator("#_reader-phrasebook-list")
        await expect(result).to_have_attribute("aria-busy", "false")
        if newer == "target":
            assert await result.evaluate("element => ({...element.dataset})") == {
                "revision": str(seeded_revision),
                "targetId": "geuraeseo",
                "readerUrl": "/",
                "entryUrl": "/entries/_id_",
            }
            assert await result.locator("article[data-entry-id]").evaluate_all(
                "entries => entries.map(entry => entry.id)"
            ) == ["geuraeseo"]
            await _assert_reader_controls(
                page, query="", group="", limit=1, revision=seeded_revision
            )
            address = urlsplit(page.url)
            assert address.path == "/entries/geuraeseo"
            assert address.fragment == "geuraeseo"
            assert parse_qs(address.query, keep_blank_values=True) == {}
        else:
            await _assert_reader_page(
                page,
                entry_ids=["geureonikka"],
                query={"search": "exactly", "refresh": "kulonikka"}[newer],
                group="connectors",
                page_number=1,
                limit=1,
                revision=seeded_revision,
                has_more=False,
            )
        accepted_html = await result.inner_html()
        accepted_controls = await page.locator(".bar").inner_html()
        accepted_url = page.url
        old_response.set()
        await page.wait_for_function("() => window.readerLoads.length === 2")
        assert await result.inner_html() == accepted_html
        assert await page.locator(".bar").inner_html() == accepted_controls
        assert page.url == accepted_url
        await expect(result).to_have_attribute("aria-busy", "false")
        await expect(page.get_by_role("alert")).to_have_count(0)
        if newer == "target":
            await expect(page.locator("#geuraeseo")).to_be_focused()
        elif newer == "search":
            await expect(page.locator("#_reader-search")).to_be_focused()
        assert appends == []
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_input_invalidates_a_reply_before_debounce_or_composition_end(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    async with _browser_page(server_browser_url, height=400) as page:
        await page.add_init_script(LATE_CANCELLED_RESPONSES)
        await page.clock.install(time=0)
        await page.clock.pause_at(1000)
        appends = await _open_reader_without_auto_append(
            page, "/?group=connectors&limit=1"
        )
        await _suppress_reveal(page)
        arrived = await hold_reader_responses(page, server_browser_url)
        search = page.locator("#_reader-search")
        for is_composition in (False, True):
            before = await page.locator("#_reader-phrasebook-list").inner_html()
            await _reader_action(page, "search")
            old_response = await asyncio.wait_for(arrived.get(), timeout=5)
            if is_composition:
                await search.evaluate(
                    "element => element.dispatchEvent(new CompositionEvent("
                    "'compositionstart', {bubbles: true}))"
                )
                await search.evaluate("element => { element.value = '\\u3131'; }")
            else:
                await search.fill("latest text")
            old_response.set()
            await page.wait_for_function(
                "count => window.readerLoads.length === count",
                arg=2 if is_composition else 1,
            )
            assert await page.locator("#_reader-phrasebook-list").inner_html() == before
            await expect(search).to_have_value(
                "\u3131" if is_composition else "latest text"
            )
            assert arrived.empty()
        await search.evaluate(
            "element => element.dispatchEvent(new CompositionEvent("
            "'compositionend', {bubbles: true}))"
        )
        await page.clock.run_for(100)
        final_response = await asyncio.wait_for(arrived.get(), timeout=5)
        final_response.set()
        await page.wait_for_function("() => window.readerLoads.length === 3")
        await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
            "aria-busy", "false"
        )
        assert appends == []


async def test_server_error_stays_visible_after_scrolling_a_loaded_page(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    async with _browser_page(server_browser_url, width=380) as page:
        await page.goto("/")
        await page.locator(".entry").last.scroll_into_view_if_needed()
        await page.context.set_offline(True)
        await page.get_by_role("button", name="Refresh words").click()
        await expect(page.get_by_role("alert")).to_be_in_viewport()
        await expect(page.locator(".entry")).to_have_count(18)
        await expect(page.get_by_role("link", name="Retry request")).to_be_visible()


@pytest.mark.parametrize(
    ("width", "motion"), [(1200, "no-preference"), (380, "reduce")]
)
async def test_server_scroll_appends_pages_in_order(
    server_browser_url: str,
    seed_document: CorpusDocument,
    seeded_revision: int,
    width: int,
    motion: Literal["reduce", "no-preference"],
) -> None:
    async with _browser_page(
        server_browser_url, width=width, reduced_motion=motion
    ) as page:
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        requests: list[tuple[str | None, str]] = []
        page.on(
            "request",
            lambda request: (
                requests.append((request.headers.get("hx-target"), request.url))
                if request.headers.get("hx-request") == "true"
                else None
            ),
        )
        await page.goto("/?limit=1")
        word_count = page.locator("#_reader-word-count")
        await expect(word_count).to_have_text("18 words")
        initial_url = page.url
        history_length = await page.evaluate("window.history.length")
        sentinel_link = page.locator("#_reader-more a")
        if await sentinel_link.count():
            link_box = await sentinel_link.bounding_box()
            assert link_box is not None
            assert link_box["x"] + link_box["width"] <= await page.evaluate(
                "window.innerWidth"
            )
        for _ in range(len(seed_document.entries) + 1):
            if await page.locator("#_reader-more").count() == 0:
                break
            loaded = await page.locator(".entry").count()
            await page.evaluate(
                "document.querySelector('#_reader-more')"
                "?.scrollIntoView({block: 'end'})"
            )
            await page.wait_for_function(
                "count => document.querySelectorAll('.entry').length > count"
                " || !document.querySelector('#_reader-more')",
                arg=loaded,
            )
        else:
            pytest.fail(
                f"#_reader-more outlasted {len(seed_document.entries) + 1} appends"
            )
        assert await page.locator(".entry").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        ) == [entry.id for entry in seed_document.entries]
        await expect(page.locator(".group")).to_have_count(7)
        ids = await page.locator("[id]").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        )
        assert len(ids) == len(set(ids))
        result = page.locator("#_reader-phrasebook-list")
        await expect(result).to_have_attribute("data-has-more", "false")
        await expect(result).to_have_attribute("data-page", "1")
        pages = len(seed_document.entries)
        assert [target for target, _ in requests] == ["_reader-more"] * (pages - 1)
        assert [parse_qs(urlsplit(url).query)["page"][0] for _, url in requests] == [
            str(number) for number in range(2, pages + 1)
        ]
        assert page.url == initial_url
        assert await page.evaluate("window.history.length") == history_length
        await expect(word_count).to_have_text("18 words")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert errors == []
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_swap_with_visible_sentinel_still_appends(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url) as page:
        appends = _record_appends(page)
        await page.goto("/?group=slang&limit=1")
        await expect(page.locator("#_reader-more")).to_have_count(0)
        await page.locator('.chips .chip[data-group="connectors"]').click()
        await page.wait_for_function(
            "() => document.querySelectorAll('.entry').length >= 2"
        )
        requested = [int(parse_qs(urlsplit(url).query)["page"][0]) for url in appends]
        assert requested[0] == 2
        assert all(earlier < later for earlier, later in pairwise(requested))
        address = urlsplit(page.url)
        assert address.path == "/"
        assert parse_qs(address.query) == {
            "group": ["connectors"],
            "page": ["1"],
            "limit": ["1"],
        }
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_keyboard_append_focuses_first_new_entry(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        appends = await _open_reader_without_auto_append(page, "/?limit=2")
        await _suppress_reveal(page)
        initial_url = page.url
        await expect(page.locator("#_reader-more .pending-spinner")).to_be_hidden()
        await _assert_keyboard_focus_visible(page, page.locator("#_reader-more a"))
        await page.keyboard.press("Enter")
        await expect(page.locator(".entry")).to_have_count(4)
        appended = page.locator("#geureom")
        await expect(appended).to_be_focused()
        await expect(appended).not_to_have_class(re.compile(r"\bis-highlighted\b"))
        assert await appended.evaluate(
            "element => element.getBoundingClientRect().top >= "
            "document.querySelector('.bar').getBoundingClientRect().bottom"
        )
        await expect(page.locator("#_reader-more")).to_have_count(1)
        assert page.url == initial_url
        assert len(appends) == 1
        # An appended entry keeps the HTMX attributes on its related links, so
        # following one swaps the list instead of loading a new document.
        await page.evaluate("window.savedDocument = true")
        await page.locator("#geureom a.entry-link").first.click()
        await expect(page.locator("#geureomyeon")).to_be_focused()
        assert await page.evaluate("window.savedDocument === true")
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_typing_discards_an_append_in_flight(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    async with _browser_page(server_browser_url) as page:
        await page.add_init_script(LATE_CANCELLED_RESPONSES)
        arrived = await hold_reader_responses(page, server_browser_url)
        await page.goto("/?limit=1")
        await expect(page.locator("#_reader-more")).to_be_in_viewport()
        held_append = await asyncio.wait_for(arrived.get(), timeout=5)
        await expect(page.locator("#_reader-more .pending-spinner")).to_be_visible()
        await page.locator("#_reader-search").fill("exactly")
        held_search = await asyncio.wait_for(arrived.get(), timeout=5)
        held_search.set()
        await page.wait_for_function("() => window.readerLoads.length === 1")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator(".entry").first).to_have_id("maja")
        result = page.locator("#_reader-phrasebook-list")
        accepted_html = await result.inner_html()
        held_append.set()
        await page.wait_for_function("() => window.readerLoads.length === 2")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator(".group")).to_have_count(1)
        assert await result.inner_html() == accepted_html
        await expect(result).to_have_attribute("aria-busy", "false")
        await expect(page.get_by_role("alert")).to_have_count(0)
        # The search reply left its own sentinel in view, so app.js re-triggered
        # that reveal; release the append it sent.
        follow_up = await asyncio.wait_for(arrived.get(), timeout=5)
        follow_up.set()
        await page.wait_for_function("() => window.readerLoads.length === 3")
        await expect(page.locator(".entry")).to_have_count(2)


async def test_server_append_does_not_abort_a_search_in_flight(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        await page.add_init_script(LATE_CANCELLED_RESPONSES)
        await page.add_init_script(SENTINEL_CONFIRMS)
        appends = await _open_reader_without_auto_append(
            page, "/?group=connectors&limit=1"
        )
        arrived = await hold_reader_responses(page, server_browser_url)
        await page.locator("#_reader-search").fill("geu")
        held_search = await asyncio.wait_for(arrived.get(), timeout=5)
        await page.locator("#_reader-more").scroll_into_view_if_needed()
        await page.evaluate(
            "window.htmx.trigger(document.querySelector('#_reader-more a'),"
            " 'reader-more')"
        )
        await page.wait_for_function("() => window.readerConfirms >= 1")
        assert arrived.empty()
        assert appends == []
        held_search.set()
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator(".entry").first).to_have_id("geureonikka")
        assert await page.evaluate("window.readerLoads.length") == 1


async def test_server_failed_append_offers_retry_that_appends(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        await _open_reader_without_auto_append(page, "/?limit=1")
        await _suppress_reveal(page)
        initial_url = page.url
        await page.evaluate(
            "window.savedRoot = document.querySelector('#_reader-phrasebook-list')"
        )
        result = page.locator("#_reader-phrasebook-list")
        sentinel = page.locator("#_reader-more a")
        await page.context.set_offline(True)
        await sentinel.focus()
        await sentinel.press("Enter")
        await expect(page.get_by_role("alert")).to_contain_text("Request failed")
        await expect(page.get_by_role("link", name="Retry request")).to_be_visible()
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(result).not_to_have_attribute("aria-busy", "true")
        await page.context.set_offline(False)
        await page.get_by_role("link", name="Retry request").click()
        await expect(page.get_by_role("alert")).to_have_count(0)
        await expect(page.locator(".entry")).to_have_count(2)
        assert await page.evaluate(
            "document.querySelector('#_reader-phrasebook-list') === window.savedRoot"
        )
        assert page.url == initial_url
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_composition_blocks_an_append(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url, height=400) as page:
        await page.add_init_script(SENTINEL_CONFIRMS)
        appends = await _open_reader_without_auto_append(page, "/?limit=1")
        await page.locator("#_reader-search").evaluate(
            "element => element.dispatchEvent(new CompositionEvent("
            "'compositionstart', {bubbles: true}))"
        )
        # A whole-list swap that completes during the composition records the
        # current generation on the root, leaving isComposing as the only gate.
        await page.locator('.chips .chip[data-group="connectors"]').click()
        await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
            "data-group", "connectors"
        )
        await page.locator("#_reader-more").scroll_into_view_if_needed()
        await page.evaluate(
            "window.htmx.trigger(document.querySelector('#_reader-more a'),"
            " 'reader-more')"
        )
        await page.wait_for_function("() => window.readerConfirms >= 1")
        assert appends == []
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator("#_reader-more")).not_to_have_class(
            re.compile(r"\bhtmx-request\b")
        )
