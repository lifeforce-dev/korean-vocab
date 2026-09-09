"""Browser tests for local search and HTMX reader refreshes."""

import json
import re
import socket
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from threading import Thread
from typing import Literal

import pytest
import uvicorn
from playwright.async_api import Page, async_playwright, expect

from k_recall.config import Settings
from k_recall.database import DatabaseResources
from k_recall.main import create_app
from k_recall.materialization import materialize_revision
from k_recall.models import PublishedState
from k_recall.repository import add_revision
from k_recall.schemas import CorpusDocument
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


@pytest.fixture(scope="module")
def browser_base_url(test_settings: Settings) -> Iterator[str]:
    application = create_app(test_settings)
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
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
    listener.close()
    assert not thread.is_alive()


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
