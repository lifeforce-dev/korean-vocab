"""Opt-in real Postgres, HTTP, and Chrome search measurements."""

import asyncio
import json
import re
import sys
import tracemalloc
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from importlib.metadata import version
from threading import Event
from time import perf_counter_ns
from typing import Any, cast
from unittest.mock import patch as mock_patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

import k_recall.search_service as search_service_module
import tests.performance.support as performance_support
from k_recall.config import Settings
from k_recall.database import DatabaseResources
from k_recall.main import create_app
from k_recall.search_repository import SearchHead
from k_recall.search_service import (
    SearchRequest,
    TargetRequest,
    read_search_page,
    read_search_target,
)
from k_recall.service import seed_initial_corpus
from k_recall.templating import ASSET_VERSION
from tests.browser_support import LATE_CANCELLED_RESPONSES, hold_reader_responses
from tests.performance.support import (
    Measurement,
    OwnedBrowserPage,
    distribution,
    elapsed_ms,
    environment_record,
    instrumented_http_server,
    owned_browser_page,
    owned_http_server,
    refresh_browser_process_ids,
    wait_for_process_exit,
    write_artifact,
)
from tests.scale_fixtures import (
    MAX_PUBLICATION_BYTES,
    ScaleFixture,
    build_scale_fixture,
    build_stress_fixture,
    compact_publication_bytes,
    scale_entry_id,
)
from tests.search_support import rank_fixture

pytestmark = pytest.mark.search_performance

_ARTICLE_PATTERN = re.compile(r'data-entry-id="([^"]+)"')
_REVISION_PATTERN = re.compile(r'data-revision="(\d+)"')
_WARMUPS = 20
_MEASURED = 200
_APPEND_LIMIT = 30
_APPEND_PAGES = 20

type Sample = dict[str, Any]
type Registry = dict[str, Sample]


@dataclass(frozen=True, slots=True)
class QueryCase:
    """Describe one class-specific HTTP measurement."""

    name: str
    path: str
    parameters: tuple[tuple[str, str], ...]
    expected_ids: tuple[str, ...]
    kind: str


def _page_ids(size: int, page: int, limit: int = 30) -> tuple[str, ...]:
    ordered = sorted(range(size), key=lambda index: (_group_ordinal(index), index))
    start = (page - 1) * limit
    return tuple(scale_entry_id(index) for index in ordered[start : start + limit])


def _group_ordinal(index: int) -> int:
    return (0, 0, 0, 1, 1, 2, 3, 4, 5, 6, 7)[index % 11]


def _query_cases(fixture: ScaleFixture, size: int) -> tuple[QueryCase, ...]:
    last_page = (size + 29) // 30

    def oracle_ids(query: str, page: int = 1) -> tuple[str, ...]:
        start = (page - 1) * 30
        matches = rank_fixture(query, fixture.document)
        return tuple(match["id"] for match in matches[start : start + 30])

    one_jamo_ids = oracle_ids("\u3131")
    two_jamo_ids = oracle_ids("\u3131\u314f")
    fuzzy_transposition_ids = oracle_ids("abced")
    fuzzy_page_two = oracle_ids("abcdf", page=2)
    return (
        QueryCase("empty-browse", "/", (), _page_ids(size, 1), "direct"),
        QueryCase(
            "exact-spelling",
            "/",
            (("q", "gadeun"),),
            (fixture.exact_id, fixture.substring_id),
            "direct",
        ),
        QueryCase(
            "substring",
            "/",
            (("q", "gade"),),
            (fixture.exact_id, fixture.substring_id),
            "direct",
        ),
        QueryCase("broad", "/", (("q", "a"),), _page_ids(size, 1), "direct"),
        QueryCase("one-unit-jamo", "/", (("q", "\u3131"),), one_jamo_ids, "direct"),
        QueryCase(
            "two-unit-jamo",
            "/",
            (("q", "\u3131\u314f"),),
            two_jamo_ids,
            "direct",
        ),
        QueryCase("no-hit", "/", (("q", "zzzzzzz"),), (), "fuzzy"),
        QueryCase(
            "fuzzy-transposition",
            "/",
            (("q", "abced"),),
            fuzzy_transposition_ids,
            "fuzzy",
        ),
        QueryCase("first-page", "/", (("page", "1"),), _page_ids(size, 1), "direct"),
        QueryCase(
            "final-page",
            "/",
            (("page", str(last_page)),),
            _page_ids(size, last_page),
            "direct",
        ),
        QueryCase(
            "out-of-range-page",
            "/",
            (("page", str(last_page + 1)),),
            (),
            "direct",
        ),
        QueryCase(
            "late-fuzzy-page",
            "/",
            (("q", "abcdf"), ("page", "2")),
            fuzzy_page_two,
            "fuzzy",
        ),
        QueryCase(
            "near-target",
            f"/entries/{fixture.near_target_id}",
            (),
            (fixture.near_target_id,),
            "target",
        ),
        QueryCase(
            "far-target",
            f"/entries/{fixture.far_target_id}",
            (),
            (fixture.far_target_id,),
            "target",
        ),
    )


def _case_resource_bounds(fixture: ScaleFixture, case: QueryCase) -> dict[str, int]:
    entries = {entry.id: entry for entry in fixture.document.entries}
    selected = [entries[entry_id] for entry_id in case.expected_ids]
    reference_count = sum(
        len(entry.notes.related or ()) + len(entry.notes.confusable or ())
        for entry in selected
    )
    return {
        "identity": 31,
        "display_parent": len(selected),
        "alias": sum(len(entry.heardAs) for entry in selected),
        "usage": sum(len(entry.usages) for entry in selected),
        "reference": reference_count,
        "reference_label": reference_count,
    }


def _entry_group_id(fixture: ScaleFixture, entry_id: str) -> str:
    return next(
        entry.group for entry in fixture.document.entries if entry.id == entry_id
    )


async def _request_sample(
    client: httpx.AsyncClient,
    registry: Registry | None,
    case: QueryCase,
    revision: int,
    measurement_id: str,
    resource_bounds: dict[str, int] | None = None,
) -> tuple[Sample, tuple[str, ...]]:
    started = perf_counter_ns()
    response: httpx.Response | None = None
    request_error: str | None = None
    try:
        headers = {"HX-Request": "true"}
        if registry is not None:
            headers["X-Search-Measurement"] = measurement_id
        response = await client.get(
            case.path, params=dict(case.parameters), headers=headers
        )
    except httpx.HTTPError as error:
        request_error = f"{type(error).__name__}: {error}"
    duration_ms = elapsed_ms(started)
    probe = registry.pop(measurement_id, {}) if registry is not None else {}
    statements_value = probe.pop("statements", [])
    statements = tuple(
        str(statement)
        for statement in (
            cast("list[object]", statements_value)
            if isinstance(statements_value, list)
            else []
        )
    )
    errors: list[str] = []
    if request_error is not None:
        errors.append(request_error)
    if response is not None:
        found_ids = tuple(_ARTICLE_PATTERN.findall(response.text))
        revision_match = _REVISION_PATTERN.search(response.text)
        if response.status_code != 200:
            errors.append(f"status {response.status_code}")
        if found_ids != case.expected_ids:
            errors.append(f"entry IDs {found_ids!r}, expected {case.expected_ids!r}")
        if revision_match is None or int(revision_match.group(1)) != revision:
            errors.append("response revision did not match the published head")
        maximum_bytes = 32 * 1024 if case.kind == "target" else 200 * 1024
        if len(response.content) > maximum_bytes:
            errors.append(
                f"response was {len(response.content)} bytes, above {maximum_bytes}"
            )
    select_ceiling = {"target": 6, "direct": 8, "fuzzy": 9}[case.kind]
    if int(probe.get("select_count", 0)) > select_ceiling:
        errors.append(f"SELECT count {probe['select_count']} exceeded {select_ceiling}")
    if int(probe.get("identity_rows", 0)) > 31:
        errors.append(f"selected {probe['identity_rows']} parent identities")
    row_errors = probe.get("resource_row_errors", [])
    if isinstance(row_errors, list):
        errors.extend(str(error) for error in cast("list[object]", row_errors))
    if resource_bounds is not None:
        fetched_value = probe.get("fetched_rows")
        if not isinstance(fetched_value, dict):
            errors.append("diagnostic probe did not record fetched resource rows")
        else:
            fetched_rows = cast("dict[str, object]", fetched_value)
            for resource, ceiling in resource_bounds.items():
                actual = fetched_rows.get(resource)
                if not isinstance(actual, int) or actual < 0:
                    errors.append(f"{resource} row count was {actual!r}")
                elif actual > ceiling:
                    errors.append(f"{resource} rows {actual} exceeded {ceiling}")
    if any("content_revision.corpus" in statement for statement in statements):
        errors.append("request selected content_revision.corpus")
    sample: Sample = {
        "duration_ms": duration_ms,
        "succeeded": not errors,
        "status": response.status_code if response is not None else None,
        "response_bytes": len(response.content) if response is not None else 0,
        "error": "; ".join(errors) if errors else None,
        **probe,
    }
    return sample, statements


def _metric_distribution(samples: list[Sample], field: str) -> dict[str, object]:
    converted = [
        Measurement(
            duration_ms=float(sample.get(field, 0.0)),
            succeeded=bool(sample["succeeded"]),
            status=int(sample["status"]) if sample["status"] is not None else None,
            response_bytes=int(sample["response_bytes"]),
            error=str(sample["error"]) if sample["error"] is not None else None,
        )
        for sample in samples
    ]
    return distribution(converted)


def _summary_number(summary: dict[str, object], name: str) -> float:
    value = summary.get(name)
    return float(value) if isinstance(value, int | float) else float("inf")


async def _measure_http_case(
    client: httpx.AsyncClient,
    registry: Registry | None,
    case: QueryCase,
    revision: int,
) -> tuple[dict[str, object], list[str]]:
    statements: set[str] = set()

    async def sample(phase: str, index: int) -> Sample:
        measurement_id = f"{case.name}-{phase}-{index}"
        result, executed = await _request_sample(
            client, registry, case, revision, measurement_id
        )
        statements.update(executed)
        return result

    first = await sample("first", 0)
    warmups = [await sample("warmup", index) for index in range(_WARMUPS)]
    measured = [await sample("measured", index) for index in range(_MEASURED)]
    summary = _metric_distribution(measured, "duration_ms")
    limits = {
        "direct": (150.0, 300.0),
        "target": (100.0, 200.0),
        "fuzzy": (300.0, 600.0),
    }[case.kind]
    failures: list[str] = []
    if summary.get("errors"):
        failures.append(f"{case.name}: {summary['errors']} measured errors")
    if _summary_number(summary, "p95_ms") > limits[0]:
        failures.append(f"{case.name}: p95 exceeded {limits[0]} ms")
    if _summary_number(summary, "p99_ms") > limits[1]:
        failures.append(f"{case.name}: p99 exceeded {limits[1]} ms")
    return (
        {
            "class": case.name,
            "kind": case.kind,
            "path": case.path,
            "parameters": dict(case.parameters),
            "expected_ids": case.expected_ids,
            "first_request": first,
            "warmups": warmups,
            "measured": measured,
            "http_summary": summary,
            "budgets_ms": {"p95": limits[0], "p99": limits[1]},
        },
        failures,
    )


async def _measure_diagnostic_case(
    client: httpx.AsyncClient,
    registry: Registry,
    case: QueryCase,
    revision: int,
    resource_bounds: dict[str, int],
) -> tuple[dict[str, object], list[str]]:
    samples: list[Sample] = []
    statements: set[str] = set()
    for index in range(20):
        sample, executed = await _request_sample(
            client,
            registry,
            case,
            revision,
            f"diagnostic-{case.name}-{index}",
            resource_bounds,
        )
        samples.append(sample)
        statements.update(executed)
    failures = [
        f"{case.name}: diagnostic request {index} failed: {sample['error']}"
        for index, sample in enumerate(samples)
        if not bool(sample["succeeded"])
    ]
    return (
        {
            "class": case.name,
            "requests": samples,
            "sql_ms": _metric_distribution(samples, "sql_ms"),
            "matching_cpu_ms": _metric_distribution(samples, "matching_cpu_ms"),
            "candidate_stream_wall_ms": _metric_distribution(
                samples, "candidate_stream_wall_ms"
            ),
            "template_ms": _metric_distribution(samples, "template_ms"),
            "maximum_select_count": max(
                int(item.get("select_count", 0)) for item in samples
            ),
            "maximum_candidate_count": max(
                int(item.get("candidate_count", 0)) for item in samples
            ),
            "maximum_identity_rows": max(
                int(item.get("identity_rows", 0)) for item in samples
            ),
            "unique_sql": sorted(statements),
        },
        failures,
    )


async def _five_reader_sample(
    client: httpx.AsyncClient,
    registry: Registry | None,
    revision: int,
    expected_ids: tuple[str, ...],
    *,
    warmup_count: int,
    measured_count: int,
    resource_bounds: dict[str, int] | None = None,
) -> dict[str, object]:
    case = QueryCase(
        "five-reader-exact", "/", (("q", "gadeun"),), expected_ids, "direct"
    )

    async def group(phase: str, group_index: int) -> Sample:
        started = perf_counter_ns()
        results = await asyncio.gather(
            *(
                _request_sample(
                    client,
                    registry,
                    case,
                    revision,
                    f"concurrent-{phase}-{group_index}-{reader_index}",
                    resource_bounds,
                )
                for reader_index in range(5)
            )
        )
        samples = [sample for sample, _ in results]
        return {
            "duration_ms": elapsed_ms(started),
            "concurrency": 5,
            "succeeded": all(bool(sample["succeeded"]) for sample in samples),
            "samples": samples,
        }

    warmups = [await group("warmup", index) for index in range(warmup_count)]
    groups = [await group("measured", index) for index in range(measured_count)]
    durations = [
        Measurement(float(item["duration_ms"]), bool(item["succeeded"]), 200, 0)
        for item in groups
    ]
    reader_samples: list[Sample] = []
    for item in groups:
        reader_samples.extend(cast("list[Sample]", item["samples"]))
    return {
        "class": "exact-spelling",
        "concurrency": 5,
        "warmups": warmups,
        "groups": groups,
        "batch_summary": distribution(durations),
        "reader_summary": _metric_distribution(reader_samples, "duration_ms"),
    }


async def _preflight_cases(
    client: httpx.AsyncClient,
    registry: Registry | None,
    cases: tuple[QueryCase, ...],
    revision: int,
) -> list[Sample]:
    results: list[Sample] = []
    for index, case in enumerate(cases):
        sample, statements = await _request_sample(
            client, registry, case, revision, f"preflight-{index}"
        )
        results.append(
            {"class": case.name, "sample": sample, "sql": sorted(set(statements))}
        )
    return results


async def _after_paint_ms(page: Page) -> float:
    value = await page.evaluate("() => window.__searchMeasurementResult")
    if not isinstance(value, int | float):
        raise TypeError("browser paint duration must be numeric")
    return float(value)


async def _install_browser_timer(page: Page) -> None:
    await page.evaluate(
        """() => {
            window.__searchMeasurementStart = 0;
            document.querySelector('#_reader-search').addEventListener(
                'input',
                () => { window.__searchMeasurementStart = performance.now(); },
                {capture: true},
            );
            document.addEventListener(
                'click',
                event => {
                    if (event.target.closest('a.entry-link')) {
                        window.__searchMeasurementStart = performance.now();
                    }
                },
                {capture: true},
            );
        }"""
    )


async def _arm_browser_completion(
    page: Page, *, query: str | None = None, target_id: str | None = None
) -> None:
    await page.evaluate(
        """({query, targetId}) => {
            window.__searchMeasurementStart = 0;
            window.__searchMeasurementResult = new Promise(resolve => {
                const check = () => {
                    const result = document.querySelector('#_reader-phrasebook-list');
                    const target = targetId ? document.getElementById(targetId) : null;
                    const bar = document.querySelector('.bar');
                    const queryReady = query !== null
                        && result?.dataset.query === query
                        && [...result.querySelectorAll('article[data-entry-id]')]
                            .map(entry => entry.dataset.entryId).join(',') === 'w0,w1';
                    const targetReady = target !== null
                        && result?.dataset.targetId === targetId
                        && target === document.activeElement
                        && target.getBoundingClientRect().top
                            >= bar.getBoundingClientRect().bottom - 1
                        && target.getBoundingClientRect().bottom > 0
                        && target.getBoundingClientRect().top < innerHeight;
                    if (window.__searchMeasurementStart > 0
                            && (queryReady || targetReady)) {
                        requestAnimationFrame(() => requestAnimationFrame(() => {
                            const duration = performance.now()
                                - window.__searchMeasurementStart;
                            resolve(duration);
                        }));
                        return;
                    }
                    requestAnimationFrame(check);
                };
                requestAnimationFrame(check);
            });
        }""",
        {"query": query, "targetId": target_id},
    )


async def _prepare_browser_page(page: Page, near_target_id: str) -> None:
    await page.goto("/")
    await page.wait_for_selector(f"#{near_target_id}")
    await _install_browser_timer(page)


async def _input_action(page: Page) -> Measurement:
    try:
        search = page.locator("#_reader-search")
        if await search.input_value():
            await search.fill("")
            await page.wait_for_function(
                """() => document.querySelector(
                    '#_reader-phrasebook-list'
                ).dataset.query === ''"""
            )
        await _arm_browser_completion(page, query="gadeun")
        await search.fill("gadeun")
        await page.wait_for_function(
            """() => {
                const result = document.querySelector('#_reader-phrasebook-list');
                return result.dataset.query === 'gadeun'
                    && [...result.querySelectorAll('article[data-entry-id]')]
                        .map(entry => entry.dataset.entryId).join(',') === 'w0,w1';
            }"""
        )
        duration_ms = await asyncio.wait_for(_after_paint_ms(page), timeout=30)
        return Measurement(duration_ms, True, 200, 0)
    except (PlaywrightError, TimeoutError) as error:
        return Measurement(0.0, False, None, 0, f"{type(error).__name__}: {error}")


async def _click_action(
    page: Page, near_target_id: str, far_target_id: str
) -> Measurement:
    try:
        await _arm_browser_completion(page, target_id=far_target_id)
        await page.locator(f"#{near_target_id} a.entry-link").click()
        await page.wait_for_function(
            """target => {
                const result = document.querySelector('#_reader-phrasebook-list');
                const entry = document.getElementById(target);
                return result.dataset.targetId === target
                    && entry === document.activeElement;
            }""",
            arg=far_target_id,
        )
        duration_ms = await asyncio.wait_for(_after_paint_ms(page), timeout=30)
        return Measurement(duration_ms, True, 200, 0)
    except (PlaywrightError, TimeoutError) as error:
        return Measurement(0.0, False, None, 0, f"{type(error).__name__}: {error}")


async def _browser_preflight(
    page: Page,
    base_url: str,
    near_target_id: str,
    far_target_id: str,
    revision: int,
    source_group: str,
) -> dict[str, object]:
    releases: list[asyncio.Event] = []
    arrived: asyncio.Queue[asyncio.Event] | None = None
    try:
        await page.add_init_script(LATE_CANCELLED_RESPONSES)
        await page.goto(f"/?group={source_group}")
        await page.wait_for_selector(f"#{near_target_id}")
        arrived = await hold_reader_responses(page, base_url)
        await page.locator("#_reader-search").fill("gade")
        old_response = await asyncio.wait_for(arrived.get(), timeout=10)
        releases.append(old_response)

        await page.locator(f"#{near_target_id} a.entry-link").click()
        target_response = await asyncio.wait_for(arrived.get(), timeout=10)
        releases.append(target_response)
        target_response.set()
        await page.wait_for_function(
            "count => window.readerLoads.length === count", arg=1, timeout=10_000
        )
        accepted = await _accepted_target_state(page)
        _assert_accepted_target_state(accepted, far_target_id, revision)

        old_response.set()
        await page.wait_for_function(
            "count => window.readerLoads.length === count", arg=2, timeout=10_000
        )
        after_old_response = await _accepted_target_state(page)
        assert after_old_response == accepted
        return {
            "succeeded": True,
            "status": 200,
            "response_bytes": 0,
            "duration_ms": 0.0,
            "error": None,
            "accepted_state": accepted,
            "after_old_response": after_old_response,
            "timing_claim": None,
        }
    except (AssertionError, PlaywrightError, TimeoutError) as error:
        return {
            "succeeded": False,
            "status": None,
            "response_bytes": 0,
            "duration_ms": 0.0,
            "error": f"{type(error).__name__}: {error}",
            "timing_claim": None,
        }
    finally:
        for release in releases:
            release.set()
        if arrived is not None:
            while not arrived.empty():
                arrived.get_nowait().set()
        await asyncio.wait_for(page.unroute_all(behavior="wait"), timeout=10)


async def _accepted_target_state(page: Page) -> dict[str, object]:
    return cast(
        "dict[str, object]",
        await page.evaluate(
            """() => {
                const result = document.querySelector('#_reader-phrasebook-list');
                const activeChip = document.querySelector(
                    '.chip[data-group][aria-current="page"]'
                );
                return {
                    resultHtml: result.innerHTML,
                    targetId: result.dataset.targetId ?? null,
                    revision: result.dataset.revision ?? null,
                    query: document.querySelector('#_reader-search').value,
                    group: activeChip?.dataset.group ?? '',
                    resultGroup: result.dataset.group ?? '',
                    path: location.pathname,
                    search: location.search,
                    hash: location.hash,
                    focus: document.activeElement?.id ?? null,
                    busy: result.getAttribute('aria-busy'),
                };
            }"""
        ),
    )


def _assert_accepted_target_state(
    state: dict[str, object], target_id: str, revision: int
) -> None:
    assert state["targetId"] == target_id
    assert state["revision"] == str(revision)
    assert state["query"] == ""
    assert state["group"] == ""
    assert state["resultGroup"] == ""
    assert state["path"] == f"/entries/{target_id}"
    assert parse_qs(str(state["search"]), keep_blank_values=True) == {}
    assert state["hash"] == f"#{target_id}"
    assert state["focus"] == target_id
    assert state["busy"] == "false"


@pytest.mark.parametrize("size", [5_000, 10_000])
async def test_real_http_search_preflight(
    size: int,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(size)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    application = create_app(server_search_settings)
    cases = _query_cases(fixture, size)
    with owned_http_server(application) as base_url:
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60,
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client:
            results = await _preflight_cases(client, None, cases, seeded.revision)
    failures: list[str] = []
    for item in results:
        sample = cast("Sample", item["sample"])
        if not bool(sample["succeeded"]):
            failures.append(f"{item['class']}: {sample['error']}")
    path = write_artifact(
        f"preflight-{size}.json",
        {"size": size, "results": results, "failures": failures},
    )
    if failures:
        pytest.fail(f"{path}: " + "; ".join(failures))


@pytest.mark.parametrize("size", [5_000, 10_000])
async def test_real_http_search_matrix(
    size: int,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(size)
    envelope_bytes = len(
        compact_publication_bytes(fixture.document, expected_revision=1)
    )
    assert envelope_bytes <= MAX_PUBLICATION_BYTES
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    async with database_resources.session() as session:
        postgres_version = await session.scalar(text("SELECT version()"))
    class_results: list[dict[str, object]] = []
    diagnostic_results: list[dict[str, object]] = []
    failures: list[str] = []
    cases = _query_cases(fixture, size)
    application = create_app(server_search_settings)
    with owned_http_server(application) as base_url:
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60,
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client:
            preflight = await _preflight_cases(client, None, cases, seeded.revision)
            preflight_failures: list[str] = []
            for item in preflight:
                preflight_sample = cast("Sample", item["sample"])
                if not bool(preflight_sample["succeeded"]):
                    preflight_failures.append(
                        f"{item['class']}: {preflight_sample['error']}"
                    )
            if preflight_failures:
                path = write_artifact(
                    f"preflight-{size}.json",
                    {
                        "size": size,
                        "results": preflight,
                        "failures": preflight_failures,
                    },
                )
                pytest.fail(f"{path}: " + "; ".join(preflight_failures))
            for case in cases:
                result, case_failures = await _measure_http_case(
                    client, None, case, seeded.revision
                )
                class_results.append(result)
                failures.extend(case_failures)
            concurrency = await _five_reader_sample(
                client,
                None,
                seeded.revision,
                (fixture.exact_id, fixture.substring_id),
                warmup_count=_WARMUPS,
                measured_count=_MEASURED,
            )
    primary_reader_summary = cast("dict[str, object]", concurrency["reader_summary"])
    if primary_reader_summary.get("errors"):
        failures.append(
            f"five-reader primary: {primary_reader_summary['errors']} request errors"
        )

    diagnostic_application = create_app(server_search_settings)
    with instrumented_http_server(diagnostic_application) as (base_url, registry):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60,
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client:
            for case in cases:
                diagnostic, diagnostic_failures = await _measure_diagnostic_case(
                    client,
                    registry,
                    case,
                    seeded.revision,
                    _case_resource_bounds(fixture, case),
                )
                diagnostic_results.append(diagnostic)
                failures.extend(diagnostic_failures)
            diagnostic_concurrency = await _five_reader_sample(
                client,
                registry,
                seeded.revision,
                (fixture.exact_id, fixture.substring_id),
                warmup_count=0,
                measured_count=20,
                resource_bounds=_case_resource_bounds(
                    fixture,
                    QueryCase(
                        "five-reader-exact",
                        "/",
                        (("q", "gadeun"),),
                        (fixture.exact_id, fixture.substring_id),
                        "direct",
                    ),
                ),
            )
    diagnostic_reader_summary = cast(
        "dict[str, object]", diagnostic_concurrency["reader_summary"]
    )
    if diagnostic_reader_summary.get("errors"):
        failures.append(
            "five-reader diagnostic: "
            f"{diagnostic_reader_summary['errors']} request errors"
        )
    artifact = {
        "environment": {
            **environment_record(),
            "postgres": postgres_version,
            "httpx": version("httpx"),
            "uvicorn": version("uvicorn"),
            "workers": 1,
            "pool_size": server_search_settings.database_pool_size,
            "max_overflow": server_search_settings.database_max_overflow,
        },
        "fixture": {
            "size": size,
            "seed": "deterministic ordinal fixture v1",
            "group_count": len(fixture.document.groups),
            "publication_envelope_bytes": envelope_bytes,
            "shape": (
                "uneven interleaved groups, one or two aliases/usages, one to three "
                "Hangul syllables, exact/substring/fuzzy ties, sparse references"
            ),
        },
        "method": {
            "primary_representation": (
                "real loopback HX HTML through one unpatched Uvicorn worker"
            ),
            "diagnostic_representation": (
                "separate sequential server with request-local test instrumentation"
            ),
            "first_requests": 1,
            "warmups_per_class": _WARMUPS,
            "measured_per_class": _MEASURED,
            "quantiles": "nearest-rank over successful measured samples",
            "error_denominator": "all measured attempts",
            "diagnostic_requests_per_class": 20,
            "matching_cpu_timer": "thread_time_ns around each OSA call",
            "candidate_stream_timer": (
                "perf_counter_ns from stream open through consumption and close"
            ),
            "sql_timer": "SQLAlchemy cursor execute events on the measured app engine",
            "template_timer": (
                "perf_counter_ns around actual TemplateResponse rendering"
            ),
        },
        "classes": class_results,
        "diagnostics": diagnostic_results,
        "five_reader_primary": concurrency,
        "five_reader_diagnostic": diagnostic_concurrency,
        "failures": failures,
    }
    path = write_artifact(f"http-{size}.json", artifact)
    if failures:
        pytest.fail(f"{path}: " + "; ".join(failures))


@pytest.mark.parametrize("size", [5_000, 10_000])
async def test_real_http_search_resource_diagnostics(
    size: int,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(size)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    cases = _query_cases(fixture, size)
    diagnostic_results: list[dict[str, object]] = []
    failures: list[str] = []
    application = create_app(server_search_settings)
    with instrumented_http_server(application) as (base_url, registry):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60,
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client:
            for case in cases:
                diagnostic, case_failures = await _measure_diagnostic_case(
                    client,
                    registry,
                    case,
                    seeded.revision,
                    _case_resource_bounds(fixture, case),
                )
                diagnostic_results.append(diagnostic)
                failures.extend(case_failures)
            exact_case = QueryCase(
                "five-reader-exact",
                "/",
                (("q", "gadeun"),),
                (fixture.exact_id, fixture.substring_id),
                "direct",
            )
            concurrency = await _five_reader_sample(
                client,
                registry,
                seeded.revision,
                exact_case.expected_ids,
                warmup_count=0,
                measured_count=20,
                resource_bounds=_case_resource_bounds(fixture, exact_case),
            )
    reader_summary = cast("dict[str, object]", concurrency["reader_summary"])
    if reader_summary.get("errors"):
        failures.append(f"five-reader diagnostic: {reader_summary['errors']} errors")
    path = write_artifact(
        f"resource-diagnostics-fix-01-{size}.json",
        {
            "size": size,
            "diagnostics": diagnostic_results,
            "five_reader_diagnostic": concurrency,
            "failures": failures,
        },
    )
    if failures:
        pytest.fail(f"{path}: " + "; ".join(failures))


@pytest.mark.parametrize("size", [5_000, 10_000])
async def test_real_chrome_search_preflight(
    size: int,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(size)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    application = create_app(server_search_settings)
    with owned_http_server(application) as base_url:
        async with owned_browser_page(base_url) as lifetime:
            result = await _browser_preflight(
                lifetime.page,
                base_url,
                fixture.near_target_id,
                fixture.far_target_id,
                seeded.revision,
                _entry_group_id(fixture, fixture.near_target_id),
            )
    failures = [] if bool(result["succeeded"]) else [str(result["error"])]
    path = write_artifact(
        f"browser-preflight-fix-01-{size}.json",
        {
            "size": size,
            "revision": seeded.revision,
            "result": result,
            "failures": failures,
        },
    )
    if failures:
        pytest.fail(f"{path}: " + "; ".join(failures))


def _browser_artifact(
    *,
    size: int,
    revision: int,
    chrome_version: str | None,
    preflight: dict[str, object],
    input_warmups: list[dict[str, object]],
    input_samples: list[dict[str, object]],
    click_warmups: list[dict[str, object]],
    click_samples: list[dict[str, object]],
    lifecycle_errors: list[dict[str, object]],
    cleanup_records: list[dict[str, object]],
    warmup_count: int,
    measured_count: int,
    complete: bool,
) -> dict[str, object]:
    input_summary = _metric_distribution(input_samples, "duration_ms")
    click_summary = _metric_distribution(click_samples, "duration_ms")
    failures: list[str] = []
    if complete:
        for name, summary, p95, p99 in (
            ("input-to-painted-result", input_summary, 300.0, 500.0),
            ("related-click-to-painted-target", click_summary, 200.0, 350.0),
        ):
            if summary.get("errors"):
                failures.append(f"{name}: {summary['errors']} measured errors")
            if _summary_number(summary, "p95_ms") > p95:
                failures.append(f"{name}: p95 exceeded {p95} ms")
            if _summary_number(summary, "p99_ms") > p99:
                failures.append(f"{name}: p99 exceeded {p99} ms")
    return {
        "environment": {
            **environment_record(),
            "chrome": chrome_version,
            "playwright": version("playwright"),
            "viewport": {"width": 1200, "height": 900},
            "reduced_motion": "no-preference",
        },
        "fixture": {"size": size, "revision": revision},
        "method": {
            "input_start": "capturing input event",
            "click_start": "capturing related-link click event",
            "end": "expected swap and focus followed by two animation frames",
            "input_includes_default_debounce": True,
            "warmups_per_class": warmup_count,
            "measured_per_class": measured_count,
            "quantiles": "nearest-rank over successful measured samples",
            "error_denominator": "all measured attempts",
        },
        "complete": complete,
        "preflight": preflight,
        "input": {
            "warmups": input_warmups,
            "measured": input_samples,
            "summary": input_summary,
            "budgets_ms": {"p95": 300, "p99": 500},
        },
        "related_click": {
            "warmups": click_warmups,
            "measured": click_samples,
            "summary": click_summary,
            "budgets_ms": {"p95": 200, "p99": 350},
        },
        "actual_attempts": {
            "input_warmup": len(input_warmups),
            "input_measured": len(input_samples),
            "click_warmup": len(click_warmups),
            "click_measured": len(click_samples),
        },
        "lifecycle_errors": lifecycle_errors,
        "cleanup_records": cleanup_records,
        "failures": failures,
    }


def _browser_cleanup_record(
    lifetime: OwnedBrowserPage, remaining_process_ids: tuple[int, ...]
) -> dict[str, object]:
    return {
        "browser_process_id": lifetime.browser_process_id,
        "process_ids": lifetime.process_ids,
        "remaining_process_ids": remaining_process_ids,
        "page_closed": lifetime.page_closed,
        "context_closed": lifetime.context_closed,
        "browser_closed": lifetime.browser_closed,
        "playwright_stopped": lifetime.playwright_stopped,
        "cleanup_errors": lifetime.cleanup_errors,
    }


async def run_browser_measurements(
    *,
    size: int,
    fixture: ScaleFixture,
    revision: int,
    server_search_settings: Settings,
    artifact_name: str,
    warmup_count: int,
    measured_count: int,
    fail_preparation_at_click: int | None = None,
    fail_during_teardown: bool = False,
) -> str:
    input_warmups: list[dict[str, object]] = []
    input_samples: list[dict[str, object]] = []
    click_warmups: list[dict[str, object]] = []
    click_samples: list[dict[str, object]] = []
    lifecycle_errors: list[dict[str, object]] = []
    cleanup_records: list[dict[str, object]] = []
    preflight: dict[str, object] = {}
    chrome_version: str | None = None
    current_phase = "resource acquisition"
    current_class: str | None = None
    current_index: int | None = None
    complete = False
    caught_error: BaseException | None = None

    def persist() -> str:
        return str(
            write_artifact(
                artifact_name,
                _browser_artifact(
                    size=size,
                    revision=revision,
                    chrome_version=chrome_version,
                    preflight=preflight,
                    input_warmups=input_warmups,
                    input_samples=input_samples,
                    click_warmups=click_warmups,
                    click_samples=click_samples,
                    lifecycle_errors=lifecycle_errors,
                    cleanup_records=cleanup_records,
                    warmup_count=warmup_count,
                    measured_count=measured_count,
                    complete=complete,
                ),
            )
        )

    application = create_app(server_search_settings)
    try:
        with owned_http_server(application) as base_url:
            current_phase = "preflight"
            preflight_lifetime: OwnedBrowserPage | None = None
            try:
                async with owned_browser_page(base_url) as preflight_lifetime:
                    preflight = await _browser_preflight(
                        preflight_lifetime.page,
                        base_url,
                        fixture.near_target_id,
                        fixture.far_target_id,
                        revision,
                        _entry_group_id(fixture, fixture.near_target_id),
                    )
                    await refresh_browser_process_ids(preflight_lifetime)
            finally:
                if preflight_lifetime is not None:
                    active_error = sys.exception()
                    preflight_remaining = wait_for_process_exit(
                        preflight_lifetime.process_ids
                    )
                    cleanup_records.append(
                        _browser_cleanup_record(preflight_lifetime, preflight_remaining)
                    )
                    lifecycle_errors.extend(
                        {
                            "phase": "preflight teardown",
                            "class": None,
                            "sample_index": None,
                            "exception": error,
                        }
                        for error in preflight_lifetime.cleanup_errors
                    )
                    if preflight_remaining:
                        survivor_error = (
                            "owned Chrome processes remain after preflight cleanup: "
                            f"{preflight_remaining}"
                        )
                        if active_error is None:
                            raise RuntimeError(survivor_error)
                        lifecycle_errors.append(
                            {
                                "phase": "preflight teardown",
                                "class": None,
                                "sample_index": None,
                                "exception": survivor_error,
                            }
                        )
            if not bool(preflight["succeeded"]):
                raise RuntimeError(f"browser preflight failed: {preflight['error']}")
            persist()

            current_phase = "measurement setup"
            lifetime: OwnedBrowserPage | None = None
            try:
                async with owned_browser_page(
                    base_url, raise_after_context_close=fail_during_teardown
                ) as lifetime:
                    chrome_version = lifetime.browser.version
                    await _prepare_browser_page(lifetime.page, fixture.near_target_id)
                    await refresh_browser_process_ids(lifetime)
                    for class_name, samples, count, action in (
                        ("input", input_warmups, warmup_count, _input_action),
                        ("input", input_samples, measured_count, _input_action),
                    ):
                        current_class = class_name
                        for sample_index in range(count):
                            current_index = sample_index
                            current_phase = "action"
                            samples.append(asdict(await action(lifetime.page)))
                            persist()

                    for current_class, samples, count in (
                        ("related_click", click_warmups, warmup_count),
                        ("related_click", click_samples, measured_count),
                    ):
                        for current_index in range(count):
                            current_phase = "preparation"
                            if (
                                current_class == "related_click"
                                and samples is click_samples
                                and fail_preparation_at_click == current_index
                            ):
                                raise RuntimeError(
                                    "injected browser preparation failure"
                                )
                            await _prepare_browser_page(
                                lifetime.page, fixture.near_target_id
                            )
                            current_phase = "action"
                            samples.append(
                                asdict(
                                    await _click_action(
                                        lifetime.page,
                                        fixture.near_target_id,
                                        fixture.far_target_id,
                                    )
                                )
                            )
                            persist()
                    current_phase = "teardown"
            finally:
                if lifetime is not None:
                    active_error = sys.exception()
                    remaining = wait_for_process_exit(lifetime.process_ids)
                    cleanup_records.append(_browser_cleanup_record(lifetime, remaining))
                    lifecycle_errors.extend(
                        {
                            "phase": "teardown",
                            "class": current_class,
                            "sample_index": current_index,
                            "exception": error,
                        }
                        for error in lifetime.cleanup_errors
                    )
                    if remaining:
                        survivor_error = (
                            "owned Chrome processes remain after measurement cleanup: "
                            f"{remaining}"
                        )
                        if active_error is None:
                            raise RuntimeError(survivor_error)
                        lifecycle_errors.append(
                            {
                                "phase": "teardown",
                                "class": current_class,
                                "sample_index": current_index,
                                "exception": survivor_error,
                            }
                        )
            current_phase = "server teardown"
        complete = True
        return persist()
    except BaseException as error:
        caught_error = error
        lifecycle_errors.append(
            {
                "phase": current_phase,
                "class": current_class,
                "sample_index": current_index,
                "exception": f"{type(error).__name__}: {error}",
            }
        )
        raise
    finally:
        try:
            persist()
        except Exception:
            if caught_error is None:
                raise


@pytest.mark.parametrize("size", [5_000, 10_000])
async def test_real_chrome_search_matrix(
    size: int,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(size)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    path = await run_browser_measurements(
        size=size,
        fixture=fixture,
        revision=seeded.revision,
        server_search_settings=server_search_settings,
        artifact_name=f"browser-{size}.json",
        warmup_count=_WARMUPS,
        measured_count=_MEASURED,
    )
    artifact = performance_support.ARTIFACT_ROOT / f"browser-{size}.json"
    payload = cast("dict[str, object]", json.loads(artifact.read_text()))
    failures = cast("list[str]", payload["failures"])
    if failures:
        pytest.fail(f"{path}: " + "; ".join(failures))


@pytest.mark.parametrize("size", [5_000, 10_000])
async def test_scale_publication_restore_and_current_revision(
    size: int,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
    owner_headers: dict[str, str],
) -> None:
    fixture = build_scale_fixture(size)
    original_corpus = fixture.document.model_dump(mode="json", exclude_unset=True)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    application = create_app(server_search_settings)
    statuses: dict[str, object] = {}
    armed = Event()
    head_read = Event()
    release = Event()
    real_get_search_head = search_service_module.get_search_head

    async def hold_one_reader(session: AsyncSession) -> SearchHead | None:
        head = await real_get_search_head(session)
        if not armed.is_set():
            return head
        armed.clear()
        head_read.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise TimeoutError("held reader was not released within 10 seconds")
        return head

    def changed_document(label: str) -> ScaleFixture:
        changed = fixture.document.model_copy(deep=True)
        target = next(
            entry for entry in changed.entries if entry.id == fixture.near_target_id
        )
        reference = next(
            entry for entry in changed.entries if entry.id == fixture.far_target_id
        )
        group = next(item for item in changed.groups if item.id == target.group)
        target.hangul = f"{label} target"
        target.roman = f"{label} roman"
        target.heardAs = [f"{label} alias"]
        target.gloss = f"{label} gloss"
        target.usages[0].label = f"{label} usage"
        target.usages[0].example = f"{label} example"
        target.usages[0].translation = f"{label} translation"
        reference.hangul = f"{label} reference"
        reference.roman = f"{label} reference roman"
        group.name = f"{label} group"
        group.description = f"{label} group description"
        return ScaleFixture(
            document=changed,
            exact_id=fixture.exact_id,
            substring_id=fixture.substring_id,
            near_target_id=fixture.near_target_id,
            far_target_id=fixture.far_target_id,
            late_fuzzy_id=fixture.late_fuzzy_id,
        )

    writer_fixtures = {
        "one": changed_document("one"),
        "two": changed_document("two"),
    }
    validation_fixture = writer_fixtures["one"]
    assert (
        sum(
            before != after
            for before, after in zip(
                fixture.document.groups, validation_fixture.document.groups, strict=True
            )
        )
        == 1
    )
    assert (
        sum(
            before != after
            for before, after in zip(
                fixture.document.entries,
                validation_fixture.document.entries,
                strict=True,
            )
        )
        == 2
    )
    for writer_fixture in writer_fixtures.values():
        assert (
            len(
                compact_publication_bytes(
                    writer_fixture.document, expected_revision=seeded.revision
                )
            )
            <= MAX_PUBLICATION_BYTES
        )

    @contextmanager
    def release_held_reader() -> Generator[None]:
        try:
            yield
        finally:
            release.set()

    with (
        mock_patch.object(search_service_module, "get_search_head", hold_one_reader),
        owned_http_server(application) as base_url,
        release_held_reader(),
    ):
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=120,
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client:
            original_public = (await client.get("/api/corpus")).json()
            assert original_public == {
                "revision": seeded.revision,
                "corpus": original_corpus,
            }
            original_owner_response = await client.get(
                f"/api/publishing/revisions/{seeded.revision}",
                headers=owner_headers,
            )
            assert original_owner_response.status_code == 200
            original_owner_document = original_owner_response.json()
            validation_body = {
                "expected_revision": seeded.revision,
                "corpus": writer_fixtures["one"].document.model_dump(
                    mode="json", exclude_unset=True
                ),
                "message": "scale validation",
            }
            validation = await client.post(
                "/api/publishing/validate", headers=owner_headers, json=validation_body
            )
            assert validation.status_code == 200
            validation_summary = {
                "revision": seeded.revision,
                "added": 0,
                "updated": 3,
                "deleted": 0,
                "unchanged": False,
            }
            assert validation.json() == validation_summary
            assert (await client.get("/api/corpus")).json() == original_public
            owner_after_validation = await client.get(
                f"/api/publishing/revisions/{seeded.revision}",
                headers=owner_headers,
            )
            assert owner_after_validation.json() == original_owner_document
            validation_history = await client.get(
                "/api/publishing/revisions", headers=owner_headers
            )
            assert [
                item["revision"] for item in validation_history.json()["revisions"]
            ] == [seeded.revision]

            old_page_response = await client.get(
                "/",
                params={"revision": seeded.revision},
                headers={"HX-Request": "true"},
            )
            assert old_page_response.status_code == 200
            old_page_html = old_page_response.text

            ready = asyncio.Barrier(2)

            async def compete(
                label: str, writer_fixture: ScaleFixture
            ) -> tuple[str, ScaleFixture, httpx.Response]:
                await ready.wait()
                response = await client.post(
                    "/api/publishing/publish",
                    headers=owner_headers,
                    json={
                        "expected_revision": seeded.revision,
                        "corpus": writer_fixture.document.model_dump(
                            mode="json", exclude_unset=True
                        ),
                        "message": label,
                    },
                )
                return label, writer_fixture, response

            head_read.clear()
            release.clear()
            armed.set()
            held_page_task = asyncio.create_task(
                client.get(
                    "/",
                    params={"revision": seeded.revision},
                    headers={"HX-Request": "true"},
                )
            )
            assert await asyncio.to_thread(head_read.wait, 10)
            try:
                competing = await asyncio.gather(
                    *(
                        compete(label, writer_fixture)
                        for label, writer_fixture in writer_fixtures.items()
                    )
                )
            finally:
                release.set()
            held_page_response = await held_page_task
            assert held_page_response.status_code == 200
            assert held_page_response.text == old_page_html
            assert sorted(item[2].status_code for item in competing) == [201, 409]
            winner_label, winner_fixture, winner = next(
                item for item in competing if item[2].status_code == 201
            )
            published_revision = int(winner.json()["revision"])
            statuses["competing_publish"] = [item[2].status_code for item in competing]

            stale_page = await client.get(
                "/",
                params={"revision": seeded.revision},
                headers={"HX-Request": "true"},
            )
            stale_target = await client.get(
                f"/entries/{fixture.near_target_id}",
                params={"revision": seeded.revision},
                headers={"HX-Request": "true"},
            )
            assert (stale_page.status_code, stale_target.status_code) == (409, 409)
            fresh_target = await client.get(
                f"/entries/{fixture.near_target_id}",
                params={"revision": published_revision},
                headers={"HX-Request": "true"},
            )
            assert fresh_target.status_code == 200
            assert fixture.near_target_id in _ARTICLE_PATTERN.findall(fresh_target.text)
            for expected in (
                f"{winner_label} target",
                f"{winner_label} roman",
                f"{winner_label} alias",
                f"{winner_label} gloss",
                f"{winner_label} usage",
                f"{winner_label} example",
                f"{winner_label} translation",
                f"{winner_label} reference",
                f"{winner_label} reference roman",
                f"{winner_label} group",
                f"{winner_label} group description",
            ):
                assert expected in fresh_target.text

            published_target_html = fresh_target.text
            head_read.clear()
            release.clear()
            armed.set()
            held_target_task = asyncio.create_task(
                client.get(
                    f"/entries/{fixture.near_target_id}",
                    params={"revision": published_revision},
                    headers={"HX-Request": "true"},
                )
            )
            assert await asyncio.to_thread(head_read.wait, 10)

            try:
                restored = await client.post(
                    "/api/publishing/restore",
                    headers=owner_headers,
                    json={
                        "expected_revision": published_revision,
                        "revision": seeded.revision,
                        "message": "restore scale fixture",
                    },
                )
            finally:
                release.set()
            held_target_response = await held_target_task
            assert held_target_response.status_code == 200
            assert held_target_response.text == published_target_html
            assert restored.status_code == 201
            restored_revision = int(restored.json()["revision"])
            assert restored_revision > published_revision
            stale_after_restore = await client.get(
                "/",
                params={"revision": published_revision},
                headers={"HX-Request": "true"},
            )
            stale_target_after_restore = await client.get(
                f"/entries/{fixture.near_target_id}",
                params={"revision": published_revision},
                headers={"HX-Request": "true"},
            )
            assert (
                stale_after_restore.status_code,
                stale_target_after_restore.status_code,
            ) == (409, 409)
            fresh_page = await client.get(
                "/",
                params={"revision": restored_revision},
                headers={"HX-Request": "true"},
            )
            assert fresh_page.status_code == 200
            revision_match = _REVISION_PATTERN.search(fresh_page.text)
            assert revision_match is not None
            assert revision_match.group(1) == str(restored_revision)
            fresh_restored_target = await client.get(
                f"/entries/{fixture.near_target_id}",
                params={"revision": restored_revision},
                headers={"HX-Request": "true"},
            )
            assert fresh_restored_target.status_code == 200
            original_target = next(
                entry
                for entry in fixture.document.entries
                if entry.id == fixture.near_target_id
            )
            original_reference = next(
                entry
                for entry in fixture.document.entries
                if entry.id == fixture.far_target_id
            )
            original_group = next(
                group
                for group in fixture.document.groups
                if group.id == original_target.group
            )
            for expected in (
                original_target.hangul,
                original_target.roman,
                original_target.heardAs[0],
                original_target.gloss,
                original_target.usages[0].label,
                original_target.usages[0].example,
                original_target.usages[0].translation,
                original_reference.hangul,
                original_reference.roman,
                original_group.name,
                original_group.description,
            ):
                assert expected in fresh_restored_target.text
            assert (await client.get("/api/corpus")).json() == {
                "revision": restored_revision,
                "corpus": original_corpus,
            }
            history = await client.get(
                "/api/publishing/revisions", headers=owner_headers
            )
            assert history.status_code == 200
            history_ids = [item["revision"] for item in history.json()["revisions"]]
            assert history_ids == [
                restored_revision,
                published_revision,
                seeded.revision,
            ]
            seed_after = await client.get(
                f"/api/publishing/revisions/{seeded.revision}",
                headers=owner_headers,
            )
            winner_after = await client.get(
                f"/api/publishing/revisions/{published_revision}",
                headers=owner_headers,
            )
            restored_after = await client.get(
                f"/api/publishing/revisions/{restored_revision}",
                headers=owner_headers,
            )
            assert seed_after.json() == original_owner_document
            assert winner_after.json()["corpus"] == winner_fixture.document.model_dump(
                mode="json", exclude_unset=True
            )
            assert winner_after.json()["restored_from_id"] is None
            assert restored_after.json()["corpus"] == original_corpus
            assert restored_after.json()["restored_from_id"] == seeded.revision
            statuses.update(
                {
                    "validation": validation.status_code,
                    "validation_summary": validation_summary,
                    "stale_after_publish": [
                        stale_page.status_code,
                        stale_target.status_code,
                    ],
                    "restore": restored.status_code,
                    "stale_after_restore": [
                        stale_after_restore.status_code,
                        stale_target_after_restore.status_code,
                    ],
                    "history_length": len(history_ids),
                    "held_page_matches_old_html": True,
                    "held_target_matches_published_html": True,
                    "immutable_revision_documents_match": True,
                    "hold_point": (
                        "get_search_head completed; the wrapper waited before "
                        "returning the captured head, so groups, rows, labels, and "
                        "templates ran after release"
                    ),
                }
            )
    async with database_resources.session() as session:
        revision_count = await session.scalar(
            text("SELECT count(*) FROM content_revision")
        )
    assert revision_count == 3
    write_artifact(
        f"publication-fix-01-{size}.json",
        {"size": size, "statuses": statuses, "append_only_revision_count": 3},
    )


async def test_maximum_fields_fanout_allocations_and_query_plans(
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    corpus = build_stress_fixture()
    seeded = await seed_initial_corpus(database_resources.session_factory, corpus)
    statements: list[tuple[str, tuple[object, ...]]] = []

    def capture_statement(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        del connection, cursor, context, executemany
        if statement.lstrip().upper().startswith("SELECT") and isinstance(
            parameters, tuple
        ):
            statements.append((statement, cast("tuple[object, ...]", parameters)))

    tracemalloc.start()
    event.listen(
        database_resources.engine.sync_engine,
        "before_cursor_execute",
        capture_statement,
    )
    try:
        async with database_resources.session() as session:
            page = await read_search_page(
                session, SearchRequest(q="needle", revision=seeded.revision)
            )
            target = await read_search_target(
                session,
                TargetRequest(entry_id=scale_entry_id(0), revision=seeded.revision),
            )
    finally:
        event.remove(
            database_resources.engine.sync_engine,
            "before_cursor_execute",
            capture_statement,
        )
        current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    assert len(page.matches) == 30
    assert page.has_more is True
    assert all(len(match.entry.heardAs) == 100 for match in page.matches)
    assert all(len(match.entry.usages) == 100 for match in page.matches)
    assert all(
        len(match.related) == len(match.confusable) == 100 for match in page.matches
    )
    assert len(target.detail.entry.hangul) == 10_000
    assert len(target.detail.entry.heardAs) == 100
    assert len(target.detail.entry.usages) == 100

    plans: list[dict[str, object]] = []
    async with database_resources.session() as session:
        connection = await session.connection()
        for statement, parameters in statements:
            result = await connection.exec_driver_sql(
                f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {statement}", parameters
            )
            plans.append(
                {
                    "statement": " ".join(statement.split()),
                    "plan": [str(row[0]) for row in result],
                }
            )

    application = create_app(server_search_settings)
    with owned_http_server(application) as base_url:
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60,
            headers={"X-Asset-Version": ASSET_VERSION},
        ) as client:
            response = await client.get(
                "/",
                params={"q": "needle", "revision": seeded.revision},
                headers={"HX-Request": "true"},
            )
            target_response = await client.get(
                f"/entries/{scale_entry_id(0)}",
                params={"revision": seeded.revision},
                headers={"HX-Request": "true"},
            )
    assert response.status_code == target_response.status_code == 200
    assert len(_ARTICLE_PATTERN.findall(response.text)) == 30
    assert response.text.count('class="usage"') == 3_000
    assert response.text.count('class="entry-link"') == 6_000
    assert len(_ARTICLE_PATTERN.findall(target_response.text)) == 1
    assert target_response.text.count('class="usage"') == 100
    assert target_response.text.count('class="entry-link"') == 200
    write_artifact(
        "allocation-and-plans.json",
        {
            "fixture": {
                "entries": len(corpus.entries),
                "maximum_text_characters": 10_000,
                "aliases_per_entry": 100,
                "usages_per_entry": 100,
                "related_per_entry": 100,
                "confusable_per_entry": 100,
            },
            "allocation_probe": {
                "method": "tracemalloc around untimed service page and target reads",
                "current_bytes": current_bytes,
                "peak_bytes": peak_bytes,
            },
            "response_shape": {
                "page_bytes": len(response.content),
                "page_articles": 30,
                "page_usages": 3_000,
                "page_reference_links": 6_000,
                "target_bytes": len(target_response.content),
                "target_articles": 1,
                "target_usages": 100,
                "target_reference_links": 200,
            },
            "plans": plans,
        },
    )


async def test_owned_browser_and_http_server_close_after_injected_failure(
    server_search_settings: Settings,
) -> None:
    application = create_app(server_search_settings)
    lifetime: OwnedBrowserPage | None = None
    with (
        pytest.raises(RuntimeError, match="injected measurement failure"),
        owned_http_server(application) as base_url,
    ):
        async with owned_browser_page(base_url) as lifetime:
            await lifetime.page.goto("/")
            await refresh_browser_process_ids(lifetime)
            assert lifetime.browser_process_id in lifetime.process_ids
            assert len(lifetime.process_ids) > 1
            raise RuntimeError("injected measurement failure")
    assert lifetime is not None
    remaining_process_ids = wait_for_process_exit(lifetime.process_ids)
    cleanup = _browser_cleanup_record(lifetime, remaining_process_ids)
    assert cleanup["page_closed"] is True
    assert cleanup["context_closed"] is True
    assert cleanup["browser_closed"] is True
    assert cleanup["playwright_stopped"] is True
    assert cleanup["cleanup_errors"] == ()
    assert remaining_process_ids == ()
    write_artifact(
        "browser-injected-cleanup-fix-01.json",
        {
            "exception": "RuntimeError: injected measurement failure",
            "cleanup": cleanup,
            "uvicorn_thread_and_listener_closed": True,
        },
    )


@pytest.mark.parametrize("failure_phase", ["preparation", "teardown", "combined"])
async def test_browser_failure_persists_completed_samples_and_cleanup(
    failure_phase: str,
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(5_000)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    artifact_name = f"browser-{failure_phase}-failure-fix-01.json"
    expected_error = {
        "preparation": "injected browser preparation failure",
        "teardown": "injected error after browser context close",
        "combined": "injected browser preparation failure",
    }[failure_phase]
    with pytest.raises(RuntimeError, match=expected_error):
        await run_browser_measurements(
            size=5_000,
            fixture=fixture,
            revision=seeded.revision,
            server_search_settings=server_search_settings,
            artifact_name=artifact_name,
            warmup_count=0,
            measured_count=2,
            fail_preparation_at_click=(
                1 if failure_phase in ("preparation", "combined") else None
            ),
            fail_during_teardown=failure_phase in ("teardown", "combined"),
        )

    artifact_path = performance_support.ARTIFACT_ROOT / artifact_name
    artifact = cast(
        "dict[str, object]", json.loads(artifact_path.read_text(encoding="utf-8"))
    )
    assert artifact["complete"] is False
    attempts = cast("dict[str, int]", artifact["actual_attempts"])
    assert attempts == {
        "input_warmup": 0,
        "input_measured": 2,
        "click_warmup": 0,
        "click_measured": (1 if failure_phase in ("preparation", "combined") else 2),
    }
    input_record = cast("dict[str, object]", artifact["input"])
    input_samples = cast("list[dict[str, object]]", input_record["measured"])
    click_record = cast("dict[str, object]", artifact["related_click"])
    click_samples = cast("list[dict[str, object]]", click_record["measured"])
    assert len(input_samples) == attempts["input_measured"]
    assert len(click_samples) == attempts["click_measured"]
    assert all(sample["succeeded"] is True for sample in input_samples + click_samples)
    assert all(
        isinstance(sample["duration_ms"], int | float)
        and float(sample["duration_ms"]) > 0
        for sample in input_samples + click_samples
    )
    assert cast("dict[str, object]", input_record["summary"])["attempts"] == len(
        input_samples
    )
    assert cast("dict[str, object]", click_record["summary"])["attempts"] == len(
        click_samples
    )
    lifecycle_errors = cast("list[dict[str, object]]", artifact["lifecycle_errors"])
    if failure_phase in ("preparation", "combined"):
        assert any(
            error["phase"] == "preparation"
            and "injected browser preparation failure" in str(error["exception"])
            for error in lifecycle_errors
        )
    if failure_phase in ("teardown", "combined"):
        assert any(
            error["phase"] == "teardown"
            and "injected error after browser context close" in str(error["exception"])
            for error in lifecycle_errors
        )
    cleanup_records = cast("list[dict[str, object]]", artifact["cleanup_records"])
    assert len(cleanup_records) == 2
    assert all(not record["remaining_process_ids"] for record in cleanup_records)
    assert all(record["page_closed"] is True for record in cleanup_records)
    assert all(record["context_closed"] is True for record in cleanup_records)
    assert all(record["browser_closed"] is True for record in cleanup_records)
    assert all(record["playwright_stopped"] is True for record in cleanup_records)


def _page_query_value(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("page", [""])[0]


async def _arm_append_paint(page: Page, expected_entries: int) -> None:
    """Record the paint result two frames after the document contains
    expected_entries entry articles and the append request has started.
    """
    await page.evaluate(
        """expected => {
            window.__requestStart = 0;
            window.__appendResult = null;
            document.addEventListener('htmx:beforeRequest', () => {
                if (!window.__requestStart) {
                    window.__requestStart = performance.now();
                }
            }, {once: true});
            const check = () => {
                const loaded = document.querySelectorAll(
                    'article[data-entry-id]'
                ).length;
                if (loaded >= expected && window.__requestStart > 0) {
                    requestAnimationFrame(() => requestAnimationFrame(() => {
                        window.__appendResult = {
                            revealToPaintMs:
                                performance.now() - window.__appendStart,
                            requestToPaintMs:
                                performance.now() - window.__requestStart,
                            domNodes:
                                document.getElementsByTagName('*').length,
                        };
                    }));
                    return;
                }
                requestAnimationFrame(check);
            };
            requestAnimationFrame(check);
        }""",
        expected_entries,
    )


async def _append_sample(
    page: Page, append_index: int, expected_entries: int
) -> Sample:
    """Reveal the sentinel once and record that append's request and paint."""
    await _arm_append_paint(page, expected_entries)
    async with page.expect_response(
        lambda response: response.request.headers.get("hx-target") == "_reader-more"
    ) as appended:
        await page.evaluate(
            """() => {
                window.__appendStart = performance.now();
                document.querySelector('#_reader-more').scrollIntoView();
            }"""
        )
    response = await appended.value
    await response.finished()
    timing = response.request.timing
    body = await response.body()
    await page.wait_for_function("() => window.__appendResult", timeout=10_000)
    paint = await page.evaluate("() => window.__appendResult")
    if not all(
        isinstance(paint.get(key), int | float)
        for key in ("revealToPaintMs", "requestToPaintMs", "domNodes")
    ):
        raise TypeError("append paint result must hold three numbers")
    timing_recorded = timing["requestStart"] >= 0 and timing["responseEnd"] >= 0
    return {
        "append_index": append_index,
        "page": _page_query_value(response.request.url),
        "status": response.status,
        "succeeded": response.status == 200 and timing_recorded,
        "error": None if timing_recorded else "resource timing unavailable",
        "http_ms": timing["responseEnd"] - timing["requestStart"],
        # Starts at the scroll, so it includes up to one 200 ms poll of htmx's
        # revealed interval before the request leaves the browser.
        "reveal_to_paint_ms": paint["revealToPaintMs"],
        "request_to_paint_ms": paint["requestToPaintMs"],
        "dom_nodes": int(paint["domNodes"]),
        "response_bytes": len(body),
    }


async def _scroll_two_frames_ms(page: Page) -> float:
    value = await page.evaluate(
        """() => new Promise(resolve => {
            window.scrollBy(0, -4000);
            const first = performance.now();
            requestAnimationFrame(() => requestAnimationFrame(
                () => resolve(performance.now() - first)
            ));
        })"""
    )
    if not isinstance(value, int | float):
        raise TypeError("scroll frame duration must be numeric")
    return float(value)


async def test_real_chrome_scroll_append_walk(
    database_resources: DatabaseResources,
    server_search_settings: Settings,
) -> None:
    fixture = build_scale_fixture(5_000)
    seeded = await seed_initial_corpus(
        database_resources.session_factory, fixture.document
    )
    async with database_resources.session() as session:
        postgres_version = await session.scalar(text("SELECT version()"))
    application = create_app(server_search_settings)
    page_errors: list[str] = []
    hx_requests: list[tuple[str, str | None]] = []
    samples: list[Sample] = []
    failures: list[str] = []
    chrome_version: str | None = None
    scroll_two_frames_ms: float | None = None
    lifetime: OwnedBrowserPage | None = None
    try:
        with owned_http_server(application) as base_url:
            async with owned_browser_page(base_url) as lifetime:
                page = lifetime.page
                chrome_version = lifetime.browser.version
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.on(
                    "request",
                    lambda request: (
                        hx_requests.append(
                            (request.url, request.headers.get("hx-target"))
                        )
                        if request.headers.get("hx-request") == "true"
                        else None
                    ),
                )
                await page.goto(f"/?limit={_APPEND_LIMIT}")
                await page.wait_for_function(
                    "expected => document.querySelectorAll("
                    "'article[data-entry-id]').length === expected",
                    arg=_APPEND_LIMIT,
                )
                await page.wait_for_selector("#_reader-more", state="attached")
                await refresh_browser_process_ids(lifetime)
                initial_url = page.url
                history_length = await page.evaluate("history.length")
                for append_index in range(1, _APPEND_PAGES + 1):
                    samples.append(
                        await _append_sample(
                            page, append_index, _APPEND_LIMIT * (append_index + 1)
                        )
                    )
                scroll_two_frames_ms = await _scroll_two_frames_ms(page)
                final_url = page.url
                final_history_length = await page.evaluate("history.length")
                entry_count = await page.locator(".entry").count()
                element_ids = cast(
                    "list[str]",
                    await page.locator("[id]").evaluate_all(
                        "nodes => nodes.map(node => node.id)"
                    ),
                )
                unmerged_groups = cast(
                    "list[str]",
                    await page.evaluate(
                        """() => [...document.querySelectorAll('section.group')]
                            .filter(section => {
                                const next = section.nextElementSibling;
                                return next !== null
                                    && next.matches('section.group')
                                    && next.dataset.group === section.dataset.group;
                            })
                            .map(section => section.id)"""
                    ),
                )

        http_distribution = _metric_distribution(samples, "http_ms")
        p95_ms = _summary_number(http_distribution, "p95_ms")
        p99_ms = _summary_number(http_distribution, "p99_ms")
        expected_entries = _APPEND_LIMIT * (_APPEND_PAGES + 1)
        appended_targets = [target for _, target in hx_requests]
        appended_pages = [_page_query_value(url) for url, _ in hx_requests]
        duplicate_ids = sorted(
            value for value, count in Counter(element_ids).items() if count > 1
        )
        failures.extend(
            f"append {sample['append_index']} request-to-paint "
            f"{sample['request_to_paint_ms']} ms exceeded reveal-to-paint "
            f"{sample['reveal_to_paint_ms']} ms"
            for sample in samples
            if sample["request_to_paint_ms"] > sample["reveal_to_paint_ms"]
        )
        if appended_targets != ["_reader-more"] * _APPEND_PAGES:
            failures.append(f"HX request targets were {appended_targets}")
        if appended_pages != [str(number) for number in range(2, _APPEND_PAGES + 2)]:
            failures.append(f"appended page numbers were {appended_pages}")
        if final_url != initial_url:
            failures.append(f"URL changed from {initial_url} to {final_url}")
        if final_history_length != history_length:
            failures.append(
                f"history length changed from {history_length} "
                f"to {final_history_length}"
            )
        if entry_count != expected_entries:
            failures.append(
                f"{entry_count} entries loaded, expected {expected_entries}"
            )
        if duplicate_ids:
            failures.append(f"duplicate element ids: {duplicate_ids}")
        if unmerged_groups:
            failures.append(f"sections left unmerged after append: {unmerged_groups}")
        if page_errors:
            failures.append(f"page errors: {page_errors}")
        if http_distribution.get("errors"):
            failures.append(f"{http_distribution['errors']} appends did not succeed")
        if p95_ms > 150.0:
            failures.append(f"append HTTP p95 {p95_ms} ms exceeded 150 ms")
        if p99_ms > 300.0:
            failures.append(f"append HTTP p99 {p99_ms} ms exceeded 300 ms")
    finally:
        if lifetime is not None:
            remaining = wait_for_process_exit(lifetime.process_ids)
            if remaining:
                failures.append(f"owned Chrome processes remain: {remaining}")
        path = write_artifact(
            "browser-append-5000.json",
            {
                "size": 5_000,
                "revision": seeded.revision,
                "chrome_version": chrome_version,
                "postgres_version": postgres_version,
                "environment": environment_record(),
                "budgets_ms": {"p95": 150, "p99": 300},
                "method": {
                    "http_clock": (
                        "Playwright ResourceTiming requestStart to responseEnd, "
                        "excluding connect and browser queueing time"
                    ),
                    "appends": _APPEND_PAGES,
                    "warmups": 0,
                    "first_append_cold": True,
                    "quantiles": "nearest-rank over successful appends",
                    "playwright": version("playwright"),
                    "viewport": {"width": 1200, "height": 900},
                },
                "samples": samples,
                "http_distribution": _metric_distribution(samples, "http_ms"),
                "reveal_to_paint_distribution": _metric_distribution(
                    samples, "reveal_to_paint_ms"
                ),
                "request_to_paint_distribution": _metric_distribution(
                    samples, "request_to_paint_ms"
                ),
                "dom_nodes": [sample["dom_nodes"] for sample in samples],
                "scroll_two_frames_ms": scroll_two_frames_ms,
                "failures": failures,
            },
        )
    if failures:
        pytest.fail(f"{path}: " + "; ".join(failures))
