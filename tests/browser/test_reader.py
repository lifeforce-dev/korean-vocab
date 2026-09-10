"""Browser tests for local search and HTMX reader refreshes."""

import asyncio
import json
import logging
import re
import socket
from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import asynccontextmanager, contextmanager
from os import getpid
from threading import Thread
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.async_api import Page, Route, async_playwright, expect

from k_recall.config import Settings
from k_recall.database import DatabaseResources
from k_recall.main import create_app
from k_recall.materialization import materialize_revision
from k_recall.models import PublishedState
from k_recall.repository import add_revision
from k_recall.schemas import CorpusDocument, Notes, Usage
from k_recall.service import seed_initial_corpus
from tests.search_support import fixture_corpus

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
def browser_base_url(test_settings: Settings) -> Iterator[str]:
    with _browser_server(test_settings) as url:
        yield url


@pytest.fixture(scope="module")
def server_browser_url(server_search_settings: Settings) -> Iterator[str]:
    with _browser_server(server_search_settings) as url:
        yield url


@asynccontextmanager
async def _browser_page(
    base_url: str,
    *,
    width: int = 1200,
    reduced_motion: Literal["reduce", "no-preference"] = "no-preference",
    java_script_enabled: bool = True,
) -> AsyncGenerator[Page]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(
            base_url=base_url,
            viewport={"width": width, "height": 900},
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


async def _snapshot_from_page(page: Page) -> CorpusDocument:
    snapshot_text = await page.locator("#_reader-phrasebook-snapshot").text_content()
    assert snapshot_text is not None
    return CorpusDocument.model_validate(json.loads(snapshot_text))


async def test_local_search_chips_keyboard_and_related_links_make_no_requests(
    browser_base_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    async with _browser_page(browser_base_url) as page:
        await page.goto("/")
        await expect(page.locator(".entry")).to_have_count(18)
        await expect(page.locator(".group")).to_have_count(7)
        await expect(page.locator(".entry-gloss")).to_have_count(18)
        await expect(page.locator(".usages")).to_have_count(18)
        await expect(page.locator(".notes")).to_have_count(18)

        same_origin_requests: list[str] = []

        def record_request(request_url: str) -> None:
            if request_url.startswith(f"{browser_base_url}/"):
                same_origin_requests.append(request_url)

        page.on("request", lambda request: record_request(request.url))
        search = page.locator("#_reader-search")
        for query, entry_id in (
            ("kulonikka", "geureonikka"),
            ("kudayso", "geuraeseo"),
            ("hak si dee", "hwaksilhi"),
            ("kuelyum", "geureom"),
            ("bekjae", "baejjae"),
        ):
            await search.fill(query)
            await expect(page.locator(".entry").first).to_have_id(entry_id)
        await expect(page.locator("#baejjae .entry-flag")).to_have_text("best guess")

        geureom_query = next(
            entry.hangul for entry in seed_document.entries if entry.id == "geureom"
        )
        await search.fill(geureom_query)
        assert await page.locator(".entry").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        ) == ["geureom", "geureomyeon"]

        await search.fill("kingdoms")
        await expect(page.locator(".empty")).to_have_text(
            "No match for 'kingdoms'. Try a different spelling of how it sounded."
        )

        await search.fill("exactly")
        await expect(page.locator(".entry")).to_have_count(2)
        assert await page.locator(".entry").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        ) == ["maja", "geureonikka"]
        await expect(page.locator("#maja .entry-group")).to_have_text("Reactions")
        await expect(
            page.locator('.chip[data-group="reactions"] .chip-count')
        ).to_have_text("1")
        await expect(
            page.locator('.chip[data-group="connectors"] .chip-count')
        ).to_have_text("1")

        await search.fill("")
        reactions = page.locator('.chip[data-group="reactions"]')
        await reactions.click()
        await expect(reactions).to_have_attribute("aria-pressed", "true")
        await expect(page.locator(".entry")).to_have_count(3)
        await reactions.click()
        await expect(page.locator(".entry")).to_have_count(18)

        await page.locator("body").press("/")
        await expect(search).to_be_focused()
        await search.fill("kulonikka")
        await search.press("Escape")
        await expect(search).to_have_value("")
        await expect(search).not_to_be_focused()

        await search.fill("kulonikka")
        await page.locator('#geureonikka a[href="#geuraeseo"]').click()
        await expect(search).to_have_value("")
        await expect(page.locator(".chip[aria-pressed=true]")).to_have_count(0)
        await expect(page.locator("#geuraeseo")).to_have_class(
            re.compile(r"\bis-highlighted\b")
        )

        await search.focus()
        assert (
            await search.evaluate("element => getComputedStyle(element).outlineWidth")
            == "2px"
        )
        await page.keyboard.press("Tab")
        await page.keyboard.press("Tab")
        connectors = page.locator('.chip[data-group="connectors"]')
        await expect(connectors).to_be_focused()
        assert (
            await connectors.evaluate(
                "element => getComputedStyle(element).outlineWidth"
            )
            == "2px"
        )
        for _ in range(7):
            await page.keyboard.press("Tab")
        first_link = page.locator('#geureonikka a[href="#geuraeseo"]')
        await expect(first_link).to_be_focused()
        assert (
            await first_link.evaluate(
                "element => getComputedStyle(element).outlineWidth"
            )
            == "2px"
        )

        assert same_origin_requests == []
        assert await page.evaluate("window.__cspViolations") == []


async def test_filtered_fuzzy_counts_separator_browse_and_unknown_hash(
    browser_base_url: str,
    database_resources: DatabaseResources,
) -> None:
    await seed_initial_corpus(
        database_resources.session_factory, fixture_corpus("filtered-fuzzy")
    )

    async with _browser_page(browser_base_url) as page:
        await page.goto("/#missing-entry")
        await expect(page.locator(".entry")).to_have_count(2)
        same_origin_requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                same_origin_requests.append(request.url)
                if request.url.startswith(f"{browser_base_url}/")
                else None
            ),
        )
        search = page.locator("#_reader-search")
        later = page.locator('.chip[data-group="later"]')
        await search.fill("needle")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator(".entry")).to_have_id("direct")
        await later.click()
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator(".entry")).to_have_id("fuzzy")
        await expect(later).to_have_attribute("aria-pressed", "true")
        await expect(later.locator(".chip-count")).to_have_text("0")
        await expect(
            page.locator('.chip[data-group="earlier"] .chip-count')
        ).to_have_text("1")

        await page.evaluate("window.location.hash = 'another-missing-entry'")
        await expect(page).to_have_url(re.compile(r"/#another-missing-entry$"))
        await expect(search).to_have_value("needle")
        await expect(later).to_have_attribute("aria-pressed", "true")
        await expect(page.locator(".entry")).to_have_id("fuzzy")
        await expect(page.locator(".is-highlighted")).to_have_count(0)

        separators = " -'\u2019"
        await search.fill(separators)
        await expect(search).to_have_value(separators)
        await expect(later).to_have_attribute("aria-pressed", "true")
        await expect(page.locator(".results")).to_have_count(0)
        await expect(page.locator(".group")).to_have_count(1)
        await expect(page.locator(".entry")).to_have_id("fuzzy")
        await expect(later.locator(".chip-count")).to_have_text("1")
        await expect(page.locator(".group-count")).to_have_text("1")
        assert same_origin_requests == []
        assert await page.evaluate("window.__cspViolations") == []


async def test_schema_valid_collision_ids_keep_reader_behavior_and_public_hashes(
    browser_base_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    initial = _collision_document(seed_document)
    await _publish_fixture(database_resources, initial, "Initial collision fixture")

    async with _browser_page(browser_base_url) as page:
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        await page.goto("/#phrasebook-snapshot")

        target = page.locator("#phrasebook-snapshot")
        await expect(target).to_have_class(re.compile(r"\bis-highlighted\b"))
        target_top = await target.evaluate(
            "element => element.getBoundingClientRect().top"
        )
        bar_bottom = await page.locator(".bar").evaluate(
            "element => element.getBoundingClientRect().bottom"
        )
        assert target_top >= bar_bottom - 1
        rendered_ids = await page.locator("[id]").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        )
        assert len(rendered_ids) == len(set(rendered_ids))
        assert await _snapshot_from_page(page) == initial

        same_origin_requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                same_origin_requests.append(request.url)
                if request.url == f"{browser_base_url}/"
                else None
            ),
        )
        search = page.locator("#_reader-search")
        shared_group = page.locator('.chip[data-group="shared-id"]')
        await search.fill("collision")
        await expect(page.locator(".entry")).to_have_count(len(COLLISION_ENTRY_IDS))
        await expect(shared_group.locator(".chip-count")).to_have_text(
            str(len(COLLISION_ENTRY_IDS))
        )
        await shared_group.click()
        await expect(shared_group).to_have_attribute("aria-pressed", "true")
        await expect(page.locator(".entry")).to_have_count(len(COLLISION_ENTRY_IDS))

        await search.fill("exactly")
        await page.locator('.chip[data-group="reactions"]').click()
        await expect(page.locator("#maja")).to_be_visible()
        await page.locator('#maja a[href="#phrasebook-snapshot"]').click()
        await expect(search).to_have_value("")
        await expect(page.locator(".chip[aria-pressed=true]")).to_have_count(0)
        await expect(target).to_be_visible()
        await expect(target).to_have_class(re.compile(r"\bis-highlighted\b"))
        target_top = await target.evaluate(
            "element => element.getBoundingClientRect().top"
        )
        bar_bottom = await page.locator(".bar").evaluate(
            "element => element.getBoundingClientRect().bottom"
        )
        assert target_top >= bar_bottom - 1
        assert same_origin_requests == []

        await search.fill("collision")
        await shared_group.click()
        refreshed = initial.model_copy(deep=True)
        refreshed_target = next(
            entry for entry in refreshed.entries if entry.id == "phrasebook-snapshot"
        )
        refreshed_target.gloss = "collision snapshot refreshed"
        refreshed = CorpusDocument.model_validate(
            refreshed.model_dump(mode="json", exclude_unset=True)
        )
        refreshed_revision = await _publish_fixture(
            database_resources, refreshed, "Refreshed collision fixture"
        )

        await page.locator(".refresh-button").click()
        await expect(page.locator("#_reader-phrasebook")).to_have_attribute(
            "data-revision", str(refreshed_revision)
        )
        await expect(page.locator("#_reader-search")).to_have_value("collision")
        await expect(page.locator('.chip[data-group="shared-id"]')).to_have_attribute(
            "aria-pressed", "true"
        )
        assert await _snapshot_from_page(page) == refreshed

        refreshed_again = refreshed.model_copy(deep=True)
        refreshed_again_target = next(
            entry
            for entry in refreshed_again.entries
            if entry.id == "phrasebook-snapshot"
        )
        refreshed_again_target.gloss = "collision snapshot refreshed twice"
        refreshed_again = CorpusDocument.model_validate(
            refreshed_again.model_dump(mode="json", exclude_unset=True)
        )
        repeated_revision = await _publish_fixture(
            database_resources, refreshed_again, "Repeated collision fixture"
        )

        await page.locator(".refresh-button").click()
        await expect(page.locator("#_reader-phrasebook")).to_have_attribute(
            "data-revision", str(repeated_revision)
        )
        assert await _snapshot_from_page(page) == refreshed_again
        await page.locator("#_reader-search").fill("snapshot refreshed twice")
        await expect(page.locator(".entry")).to_have_count(1)
        await expect(page.locator("#phrasebook-snapshot .entry-gloss")).to_have_text(
            "collision snapshot refreshed twice"
        )
        await page.locator("#_reader-search").fill("")
        await page.locator('.chip[data-group="shared-id"]').click()
        rendered_ids = await page.locator("[id]").evaluate_all(
            "nodes => nodes.map(node => node.id)"
        )
        assert len(rendered_ids) == len(set(rendered_ids))
        assert same_origin_requests == [f"{browser_base_url}/"] * 2
        assert page_errors == []
        assert await page.evaluate("window.__cspViolations") == []

    async with _browser_page(
        browser_base_url,
        java_script_enabled=False,
    ) as page:
        await page.goto("/#phrasebook-snapshot")
        await expect(page.locator("#phrasebook-snapshot")).to_be_in_viewport()
        await page.goto("/#hoksi")
        await expect(page.locator("#hoksi")).to_be_in_viewport()
        await page.goto("/")
        await page.locator('#maja a[href="#phrasebook-snapshot"]').click()
        await expect(page).to_have_url(re.compile(r"/#phrasebook-snapshot$"))
        await expect(page.locator("#phrasebook-snapshot")).to_be_in_viewport()


async def test_hash_mobile_layout_and_reduced_motion(
    browser_base_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    async with _browser_page(
        browser_base_url,
        width=380,
        reduced_motion="reduce",
    ) as page:
        await page.goto("/#hoksi")
        target = page.locator("#hoksi")
        await expect(target).to_have_class(re.compile(r"\bis-highlighted\b"))
        assert (
            await target.evaluate("element => getComputedStyle(element).animationName")
            == "none"
        )
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        first_usage = page.locator(".usage").first
        assert (
            await first_usage.evaluate("element => getComputedStyle(element).display")
            == "grid"
        )
        for selector in (".entry-gloss", ".usages", ".notes"):
            await expect(page.locator(f"#hoksi {selector}")).to_be_visible()
        await expect(target).not_to_have_class(
            re.compile(r"\bis-highlighted\b"), timeout=3000
        )
        assert await page.evaluate("window.__cspViolations") == []


async def test_refresh_replaces_html_and_snapshot_and_recovers_from_failure(
    browser_base_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)

    async with _browser_page(browser_base_url) as page:
        await page.goto("/")
        search = page.locator("#_reader-search")
        reactions = page.locator('.chip[data-group="reactions"]')
        await search.fill("exactly")
        await reactions.click()

        changed = seed_document.model_copy(deep=True)
        maja = next(entry for entry in changed.entries if entry.id == "maja")
        maja.gloss = "right, exactly, updated"
        first_revision = await _publish_fixture(
            database_resources, changed, "First browser refresh"
        )

        same_origin_requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                same_origin_requests.append(request.url)
                if request.url == f"{browser_base_url}/"
                else None
            ),
        )
        refresh = page.locator(".refresh-button")
        await refresh.click()
        await expect(page.locator("#_reader-phrasebook")).to_have_attribute(
            "data-revision", str(first_revision)
        )
        await expect(page.locator("#_reader-search")).to_have_value("exactly")
        await expect(page.locator('.chip[data-group="reactions"]')).to_have_attribute(
            "aria-pressed", "true"
        )
        await expect(page.locator("#maja .entry-gloss")).to_have_text(
            "right, exactly, updated"
        )
        snapshot = await _snapshot_from_page(page)
        snapshot_maja = next(entry for entry in snapshot.entries if entry.id == "maja")
        assert snapshot_maja.gloss == "right, exactly, updated"

        await page.route(
            f"{browser_base_url}/",
            lambda route: route.abort(),
            times=1,
        )
        await page.locator(".refresh-button").click()
        await expect(page.locator("#_reader-refresh-status")).to_have_text(
            "Refresh failed. The current words are still available."
        )
        await expect(page.locator("#maja .entry-gloss")).to_have_text(
            "right, exactly, updated"
        )
        await expect(page.locator(".refresh-button")).to_be_enabled()

        changed_again = changed.model_copy(deep=True)
        maja_again = next(
            entry for entry in changed_again.entries if entry.id == "maja"
        )
        maja_again.gloss = "right, exactly, refreshed twice"
        second_revision = await _publish_fixture(
            database_resources, changed_again, "Second browser refresh"
        )
        await page.locator(".refresh-button").click()
        await expect(page.locator("#_reader-phrasebook")).to_have_attribute(
            "data-revision", str(second_revision)
        )
        await expect(page.locator("#maja .entry-gloss")).to_have_text(
            "right, exactly, refreshed twice"
        )

        await page.locator("#_reader-search").fill("bekjae")
        await page.locator('.chip[data-group="slang"]').click()
        without_slang = changed_again.model_copy(deep=True)
        without_slang.groups = [
            group for group in without_slang.groups if group.id != "slang"
        ]
        without_slang.entries = [
            entry for entry in without_slang.entries if entry.group != "slang"
        ]
        removed_revision = await _publish_fixture(
            database_resources, without_slang, "Remove active browser group"
        )
        await page.locator(".refresh-button").click()
        await expect(page.locator("#_reader-phrasebook")).to_have_attribute(
            "data-revision", str(removed_revision)
        )
        await expect(page.locator("#_reader-search")).to_have_value("bekjae")
        await expect(page.locator('.chip[data-group="slang"]')).to_have_count(0)
        await expect(page.locator(".chip[aria-pressed=true]")).to_have_count(0)
        await expect(page.locator(".empty")).to_have_text(
            "No match for 'bekjae'. Try a different spelling of how it sounded."
        )

        assert same_origin_requests == [f"{browser_base_url}/"] * 4
        assert await page.evaluate("window.__cspViolations") == []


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
        previous_url = page.url
        await page.context.set_offline(True)
        await search.fill("bekjae")
        await expect(page.get_by_role("alert")).to_contain_text("Request failed")
        await expect(page.locator("#maja")).to_be_visible()
        await expect(result).to_have_attribute("data-revision", str(initial.revision))
        await expect(result).to_have_attribute("aria-busy", "false")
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
        await page.get_by_role("button", name="Refresh words").click()
        await expect(result).to_have_attribute("data-revision", str(revision))
        await expect(result).to_have_attribute("data-group", "")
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
        case "page":
            await page.get_by_role("link", name="Next page").click()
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


@pytest.mark.parametrize("link_kind", ["group", "page", "target"])
@pytest.mark.parametrize("click_kind", ["modifier", "middle"])
async def test_server_modified_links_open_native_pages_and_preserve_reader(
    server_browser_url: str,
    seeded_revision: int,
    link_kind: str,
    click_kind: str,
) -> None:
    async with _browser_page(server_browser_url) as page:
        await page.goto("/?group=connectors&limit=1")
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
        match link_kind:
            case "group":
                link = page.locator('.chips .chip[data-group="reactions"]')
            case "page":
                link = page.get_by_role("link", name="Next page")
            case "target":
                link = page.locator("#geureonikka a.entry-link").first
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
            else:
                await _assert_reader_page(
                    opened_page,
                    entry_ids=["maja" if link_kind == "group" else "geuraeseo"],
                    query="",
                    group="reactions" if link_kind == "group" else "connectors",
                    page_number=1 if link_kind == "group" else 2,
                    limit=1,
                    revision=seeded_revision,
                    has_more=True,
                    url_revision=seeded_revision if link_kind == "page" else None,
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
        finally:
            await opened_page.close()


@pytest.mark.parametrize("width", [1200, 380])
async def test_server_keyboard_pagination_focus_and_history(
    server_browser_url: str, seeded_revision: int, width: int
) -> None:
    async with _browser_page(server_browser_url, width=width) as page:
        await page.goto("/?q=geu&group=connectors&page=1&limit=1")
        for link_name, page_number, entry_id in (
            ("Next page", 2, "geuraeseo"),
            ("Previous page", 1, "geureonikka"),
            ("Next page", 2, "geuraeseo"),
            ("Next page", 3, "geureom"),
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
            ("back", 3, "geureom"),
            ("back", 2, "geuraeseo"),
            ("forward", 3, "geureom"),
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
        assert await page.evaluate("window.__cspViolations") == []


_LATE_CANCELLED_RESPONSES = """
window.readerLoads = [];
const open = XMLHttpRequest.prototype.open;
const abort = XMLHttpRequest.prototype.abort;
const cancelled = new WeakSet();
XMLHttpRequest.prototype.open = function(method, url, ...args) {
  this.addEventListener('loadend', () => window.readerLoads.push(url));
  return open.call(this, method, url, ...args);
};
// Notify cancellation while allowing the real HTTP reply to arrive afterward.
XMLHttpRequest.prototype.abort = function() {
  if (this.readyState > 0 && this.readyState < 4) {
    if (!cancelled.has(this)) {
      cancelled.add(this);
      this.onabort?.(new ProgressEvent('abort'));
    }
  } else abort.call(this);
};
"""


async def _hold_reader_responses(
    page: Page, base_url: str
) -> asyncio.Queue[asyncio.Event]:
    arrived: asyncio.Queue[asyncio.Event] = asyncio.Queue()

    async def hold_response(route: Route) -> None:
        if route.request.headers.get("hx-request") != "true":
            await route.continue_()
            return
        response = await route.fetch()
        release = asyncio.Event()
        await arrived.put(release)
        await release.wait()
        await route.fulfill(response=response)

    await page.route(f"{base_url}/**", hold_response)
    return arrived


async def test_server_held_page_preserves_input_focus_and_selection(
    server_browser_url: str, seeded_revision: int
) -> None:
    async with _browser_page(server_browser_url) as page:
        await page.goto("/?q=geu&group=connectors&page=1&limit=1")
        arrived = await _hold_reader_responses(page, server_browser_url)
        next_page = page.get_by_role("link", name="Next page")
        await next_page.focus()
        await next_page.press("Enter")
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
            entry_ids=["geuraeseo"],
            query="geu",
            group="connectors",
            page_number=2,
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


async def test_server_stale_revision_page_retains_focused_link(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
    seeded_revision: int,
) -> None:
    async with _browser_page(server_browser_url) as page:
        await page.goto("/?q=geu&group=connectors&page=1&limit=1")
        changed = seed_document.model_copy(deep=True)
        changed.entries[0].gloss = "Updated connector"
        await _publish_fixture(database_resources, changed, "Stale keyboard page")
        next_page = page.get_by_role("link", name="Next page")
        await next_page.focus()
        await next_page.press("Enter")
        await expect(page.get_by_role("alert")).to_be_visible()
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
        await expect(next_page).to_be_focused()
        await expect(page.locator("#_reader-page-status")).not_to_be_focused()
        await expect(page.locator("#_reader-phrasebook-list")).to_have_attribute(
            "aria-busy", "false"
        )


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("search", "target"),
        ("refresh", "search"),
        ("page", "refresh"),
        ("target", "page"),
        ("page", "search"),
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
    async with _browser_page(server_browser_url) as page:
        await page.add_init_script(_LATE_CANCELLED_RESPONSES)
        await page.goto("/?group=connectors&limit=1")
        arrived = await _hold_reader_responses(page, server_browser_url)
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
                entry_ids=["geuraeseo" if newer == "page" else "geureonikka"],
                query={"search": "exactly", "refresh": "kulonikka", "page": ""}[newer],
                group="connectors",
                page_number=2 if newer == "page" else 1,
                limit=1,
                revision=seeded_revision,
                has_more=newer == "page",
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
        assert await page.evaluate("window.__cspViolations") == []


async def test_server_input_invalidates_a_reply_before_debounce_or_composition_end(
    server_browser_url: str,
    database_resources: DatabaseResources,
    seed_document: CorpusDocument,
) -> None:
    await seed_initial_corpus(database_resources.session_factory, seed_document)
    async with _browser_page(server_browser_url) as page:
        await page.add_init_script(_LATE_CANCELLED_RESPONSES)
        await page.clock.install(time=0)
        await page.clock.pause_at(1000)
        await page.goto("/?group=connectors&limit=1")
        arrived = await _hold_reader_responses(page, server_browser_url)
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
