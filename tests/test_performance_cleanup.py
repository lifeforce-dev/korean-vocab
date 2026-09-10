"""Protect exceptional cleanup behavior in the search measurement helpers."""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, patch

import pytest

import tests.performance.support as support
import tests.performance.test_search as performance
from k_recall.schemas import CorpusDocument, Entry, Group, Notes, Usage
from tests.performance.support import Measurement, OwnedBrowserPage
from tests.scale_fixtures import ScaleFixture

if TYPE_CHECKING:
    from k_recall.config import Settings


def _fixture() -> ScaleFixture:
    usage = Usage(label="test", example="Use it", translation="A test")
    document = CorpusDocument(
        schema_version=1,
        groups=[Group(id="group", name="Group", description="Test words")],
        entries=[
            Entry(
                id=entry_id,
                hangul="\uac00",
                roman=entry_id,
                heardAs=[entry_id],
                gloss=entry_id,
                group="group",
                usages=[usage],
                notes=Notes(),
                added="2026-01-01",
            )
            for entry_id in ("near", "far")
        ],
    )
    return ScaleFixture(
        document=document,
        exact_id="near",
        substring_id="far",
        near_target_id="near",
        far_target_id="far",
        late_fuzzy_id="far",
    )


def _closed_lifetime(process_id: int) -> OwnedBrowserPage:
    return cast(
        "OwnedBrowserPage",
        SimpleNamespace(
            browser=SimpleNamespace(version="fake boundary"),
            page=object(),
            browser_process_id=process_id,
            process_ids=(process_id,),
            page_closed=True,
            context_closed=True,
            browser_closed=True,
            playwright_stopped=True,
            cleanup_errors=(),
        ),
    )


def _capture_payloads() -> tuple[
    list[dict[str, object]], Callable[[str, Mapping[str, object]], Path]
]:
    payloads: list[dict[str, object]] = []

    def capture(name: str, payload: Mapping[str, object]) -> Path:
        copied = cast("dict[str, object]", json.loads(json.dumps(payload)))
        payloads.append(copied)
        return Path(name)

    return payloads, capture


@pytest.mark.parametrize("original_kind", ["none", "runtime", "cancellation"])
async def test_owned_browser_page_finishes_cleanup_after_task_cancellation(
    original_kind: str,
) -> None:
    calls: list[str] = []
    close_started = asyncio.Event()
    wait_forever = asyncio.Event()
    cleanup_cancellations: list[asyncio.CancelledError] = []
    lifetimes: list[OwnedBrowserPage] = []
    original_error: BaseException | None
    if original_kind == "runtime":
        original_error = RuntimeError("original body failure")
    elif original_kind == "cancellation":
        original_error = asyncio.CancelledError("original cancellation")
    else:
        original_error = None

    async def close_context() -> None:
        calls.append("context.close")
        close_started.set()
        try:
            await wait_forever.wait()
        except asyncio.CancelledError as error:
            cleanup_cancellations.append(error)
            raise

    async def close_browser() -> None:
        calls.append("browser.close")

    async def stop_playwright() -> None:
        calls.append("playwright.stop")

    page = SimpleNamespace(is_closed=lambda: False)
    context = SimpleNamespace(
        new_page=AsyncMock(return_value=page), close=close_context
    )
    browser = SimpleNamespace(
        new_context=AsyncMock(return_value=context),
        close=close_browser,
        is_connected=lambda: False,
    )
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)),
        stop=stop_playwright,
    )

    async def use_browser() -> None:
        async with support.owned_browser_page("http://127.0.0.1:1") as lifetime:
            lifetimes.append(lifetime)
            if original_error is not None:
                raise original_error

    with (
        patch.object(
            support,
            "async_playwright",
            return_value=SimpleNamespace(start=AsyncMock(return_value=playwright)),
        ),
        patch.object(
            support,
            "_browser_process_ids",
            AsyncMock(return_value=(900001, (900001,))),
        ),
    ):
        try:
            task = asyncio.create_task(use_browser())
            propagated_error: BaseException | None = None
            try:
                await asyncio.wait_for(close_started.wait(), timeout=5)
                task.cancel("cleanup cancellation")
                try:
                    await task
                except BaseException as error:
                    propagated_error = error
                else:
                    raise AssertionError("Browser cleanup did not propagate an error")
            finally:
                if not task.done():
                    task.cancel()
                with suppress(RuntimeError, asyncio.CancelledError):
                    await task
        finally:
            wait_forever.set()

    assert len(cleanup_cancellations) == 1
    assert propagated_error is not None
    assert propagated_error is (
        original_error if original_error is not None else cleanup_cancellations[0]
    )
    assert calls == ["context.close", "browser.close", "playwright.stop"]
    assert len(lifetimes) == 1
    assert lifetimes[0].cleanup_errors == (
        "context: CancelledError: cleanup cancellation",
    )
    assert lifetimes[0].browser_closed is True
    assert lifetimes[0].playwright_stopped is True


async def test_measurement_survivor_rejects_completion_and_keeps_samples() -> None:
    payloads, capture = _capture_payloads()
    preflight_lifetime = _closed_lifetime(900010)
    measurement_lifetime = _closed_lifetime(900011)
    lifetimes = iter((preflight_lifetime, measurement_lifetime))

    @asynccontextmanager
    async def browser_page(
        *args: object, **kwargs: object
    ) -> AsyncGenerator[OwnedBrowserPage]:
        yield next(lifetimes)

    sample = Measurement(1.0, True, 200, 0)
    with (
        patch.object(performance, "create_app", return_value=object()),
        patch.object(
            performance,
            "owned_http_server",
            return_value=nullcontext("http://127.0.0.1:1"),
        ),
        patch.object(performance, "owned_browser_page", browser_page),
        patch.object(
            performance,
            "_browser_preflight",
            AsyncMock(return_value={"succeeded": True}),
        ),
        patch.object(performance, "refresh_browser_process_ids", AsyncMock()),
        patch.object(performance, "_prepare_browser_page", AsyncMock()),
        patch.object(performance, "_input_action", AsyncMock(return_value=sample)),
        patch.object(performance, "_click_action", AsyncMock(return_value=sample)),
        patch.object(
            performance,
            "wait_for_process_exit",
            side_effect=[(), (900011,)],
        ),
        patch.object(performance, "write_artifact", side_effect=capture),
        pytest.raises(RuntimeError) as caught,
    ):
        await performance.run_browser_measurements(
            size=5_000,
            fixture=_fixture(),
            revision=1,
            server_search_settings=cast("Settings", object()),
            artifact_name="not-written.json",
            warmup_count=0,
            measured_count=1,
        )

    assert str(caught.value) == (
        "owned Chrome processes remain after measurement cleanup: (900011,)"
    )
    artifact = payloads[-1]
    assert artifact["complete"] is False
    assert artifact["actual_attempts"] == {
        "input_warmup": 0,
        "input_measured": 1,
        "click_warmup": 0,
        "click_measured": 1,
    }
    cleanup_records = cast("list[dict[str, object]]", artifact["cleanup_records"])
    assert cleanup_records[-1]["remaining_process_ids"] == [900011]
    lifecycle_errors = cast("list[dict[str, object]]", artifact["lifecycle_errors"])
    assert lifecycle_errors[-1] == {
        "phase": "teardown",
        "class": "related_click",
        "sample_index": 0,
        "exception": (
            "RuntimeError: owned Chrome processes remain after measurement cleanup: "
            "(900011,)"
        ),
    }


async def test_measurement_survivor_does_not_replace_preparation_error() -> None:
    payloads, capture = _capture_payloads()
    preflight_lifetime = _closed_lifetime(900020)
    measurement_lifetime = _closed_lifetime(900021)
    lifetimes = iter((preflight_lifetime, measurement_lifetime))
    original_error = RuntimeError("original preparation failure")

    @asynccontextmanager
    async def browser_page(
        *args: object, **kwargs: object
    ) -> AsyncGenerator[OwnedBrowserPage]:
        yield next(lifetimes)

    sample = Measurement(1.0, True, 200, 0)
    with (
        patch.object(performance, "create_app", return_value=object()),
        patch.object(
            performance,
            "owned_http_server",
            return_value=nullcontext("http://127.0.0.1:1"),
        ),
        patch.object(performance, "owned_browser_page", browser_page),
        patch.object(
            performance,
            "_browser_preflight",
            AsyncMock(return_value={"succeeded": True}),
        ),
        patch.object(performance, "refresh_browser_process_ids", AsyncMock()),
        patch.object(
            performance,
            "_prepare_browser_page",
            AsyncMock(side_effect=[None, original_error]),
        ),
        patch.object(performance, "_input_action", AsyncMock(return_value=sample)),
        patch.object(performance, "_click_action", AsyncMock(return_value=sample)),
        patch.object(
            performance,
            "wait_for_process_exit",
            side_effect=[(), (900021,)],
        ),
        patch.object(performance, "write_artifact", side_effect=capture),
    ):
        try:
            await performance.run_browser_measurements(
                size=5_000,
                fixture=_fixture(),
                revision=1,
                server_search_settings=cast("Settings", object()),
                artifact_name="not-written.json",
                warmup_count=0,
                measured_count=1,
            )
        except RuntimeError as error:
            propagated_error = error
        else:
            raise AssertionError("The preparation error did not propagate")

    assert propagated_error is original_error
    artifact = payloads[-1]
    assert artifact["complete"] is False
    assert artifact["actual_attempts"] == {
        "input_warmup": 0,
        "input_measured": 1,
        "click_warmup": 0,
        "click_measured": 0,
    }
    cleanup_records = cast("list[dict[str, object]]", artifact["cleanup_records"])
    assert cleanup_records[-1]["remaining_process_ids"] == [900021]
    lifecycle_errors = cast("list[dict[str, object]]", artifact["lifecycle_errors"])
    assert any(
        error["phase"] == "teardown" and "(900021,)" in str(error["exception"])
        for error in lifecycle_errors
    )
    assert lifecycle_errors[-1]["phase"] == "preparation"
    assert lifecycle_errors[-1]["exception"] == (
        "RuntimeError: original preparation failure"
    )


async def test_preflight_failure_keeps_cleanup_error_and_zero_attempts() -> None:
    payloads, capture = _capture_payloads()
    original_error = RuntimeError("original preflight refresh failure")
    calls: list[str] = []

    async def close_context() -> None:
        calls.append("context.close")
        raise RuntimeError("secondary context close failure")

    async def close_browser() -> None:
        calls.append("browser.close")

    async def stop_playwright() -> None:
        calls.append("playwright.stop")

    page = SimpleNamespace(is_closed=lambda: True)
    context = SimpleNamespace(
        new_page=AsyncMock(return_value=page), close=close_context
    )
    browser = SimpleNamespace(
        version="fake boundary",
        new_context=AsyncMock(return_value=context),
        close=close_browser,
        is_connected=lambda: False,
    )
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)),
        stop=stop_playwright,
    )
    with (
        patch.object(
            support,
            "async_playwright",
            return_value=SimpleNamespace(start=AsyncMock(return_value=playwright)),
        ),
        patch.object(
            support,
            "_browser_process_ids",
            AsyncMock(return_value=(900030, (900030,))),
        ),
        patch.object(performance, "create_app", return_value=object()),
        patch.object(
            performance,
            "owned_http_server",
            return_value=nullcontext("http://127.0.0.1:1"),
        ),
        patch.object(
            performance,
            "_browser_preflight",
            AsyncMock(return_value={"succeeded": True}),
        ),
        patch.object(
            performance,
            "refresh_browser_process_ids",
            AsyncMock(side_effect=original_error),
        ),
        patch.object(performance, "wait_for_process_exit", return_value=()),
        patch.object(performance, "write_artifact", side_effect=capture),
    ):
        try:
            await performance.run_browser_measurements(
                size=5_000,
                fixture=_fixture(),
                revision=1,
                server_search_settings=cast("Settings", object()),
                artifact_name="not-written.json",
                warmup_count=0,
                measured_count=1,
            )
        except RuntimeError as error:
            propagated_error = error
        else:
            raise AssertionError("The preflight error did not propagate")

    assert propagated_error is original_error
    assert calls == ["context.close", "browser.close", "playwright.stop"]
    artifact = payloads[-1]
    assert artifact["complete"] is False
    assert artifact["actual_attempts"] == {
        "input_warmup": 0,
        "input_measured": 0,
        "click_warmup": 0,
        "click_measured": 0,
    }
    cleanup_records = cast("list[dict[str, object]]", artifact["cleanup_records"])
    assert len(cleanup_records) == 1
    assert cleanup_records[0]["cleanup_errors"] == [
        "context: RuntimeError: secondary context close failure"
    ]
    lifecycle_errors = cast("list[dict[str, object]]", artifact["lifecycle_errors"])
    assert lifecycle_errors == [
        {
            "phase": "preflight teardown",
            "class": None,
            "sample_index": None,
            "exception": "context: RuntimeError: secondary context close failure",
        },
        {
            "phase": "preflight",
            "class": None,
            "sample_index": None,
            "exception": "RuntimeError: original preflight refresh failure",
        },
    ]
