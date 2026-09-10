"""Measurement records and owned HTTP server support."""

import json
import math
import platform
import socket
import sys
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from os import cpu_count
from pathlib import Path
from threading import Event, Thread
from time import perf_counter_ns, thread_time_ns
from typing import Any, cast
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

import k_recall.search_service as search_service
from k_recall.routers import reader
from k_recall.search_repository import FuzzyCandidate
from tests.search_resource_support import FETCHED_RESOURCES, selected_search_resources

__all__ = [
    "ARTIFACT_ROOT",
    "Measurement",
    "distribution",
    "elapsed_ms",
    "environment_record",
    "instrumented_http_server",
    "owned_http_server",
    "write_artifact",
]

ARTIFACT_ROOT = Path(".local/server-search-measurements")


@dataclass(frozen=True, slots=True)
class Measurement:
    """Store one request or browser action result."""

    duration_ms: float
    succeeded: bool
    status: int | None
    response_bytes: int
    error: str | None = None


def distribution(samples: Sequence[Measurement]) -> dict[str, object]:
    """Summarize successful samples while retaining the error denominator."""
    successful = sorted(sample.duration_ms for sample in samples if sample.succeeded)
    if not successful:
        return {
            "attempts": len(samples),
            "successes": 0,
            "errors": len(samples),
            "error_rate": 1.0 if samples else 0.0,
        }
    return {
        "attempts": len(samples),
        "successes": len(successful),
        "errors": len(samples) - len(successful),
        "error_rate": (len(samples) - len(successful)) / len(samples),
        "p50_ms": _percentile(successful, 0.50),
        "p95_ms": _percentile(successful, 0.95),
        "p99_ms": _percentile(successful, 0.99),
        "maximum_ms": successful[-1],
    }


def _percentile(values: Sequence[float], percentile: float) -> float:
    index = max(0, math.ceil(percentile * len(values)) - 1)
    return values[index]


def environment_record() -> dict[str, object]:
    """Describe the process and machine without reading credentials."""
    return {
        "python": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "logical_cpu_count": cpu_count(),
        "timer": "perf_counter_ns",
        "first_request_cache_state": (
            "PostgreSQL and operating-system caches were not cleared"
        ),
    }


def write_artifact(name: str, payload: Mapping[str, object]) -> Path:
    """Write one UTF-8 JSON artifact with stable formatting."""
    ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
    path = ARTIFACT_ROOT / name
    text = json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


type Probe = dict[str, Any]
type ProbeRegistry = dict[str, Probe]


def _new_probe() -> Probe:
    return {
        "select_count": 0,
        "sql_ms": 0.0,
        "matching_cpu_ms": 0.0,
        "candidate_stream_wall_ms": 0.0,
        "template_ms": 0.0,
        "candidate_count": 0,
        "selected_rows": 0,
        "identity_rows": 0,
        "fetched_rows": dict.fromkeys(FETCHED_RESOURCES, 0),
        "resource_row_errors": [],
        "statements": [],
    }


@contextmanager
def instrumented_http_server(
    application: FastAPI,
) -> Generator[tuple[str, ProbeRegistry]]:
    """Run an owned server with request-local search measurements."""
    current_probe: ContextVar[Probe | None] = ContextVar(
        "search_measurement_probe", default=None
    )
    registry: ProbeRegistry = {}
    query_starts: dict[int, int] = {}

    async def measurement_middleware(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        measurement_id = request.headers.get("X-Search-Measurement")
        if measurement_id is None:
            return await call_next(request)
        probe = _new_probe()
        token = current_probe.set(probe)
        try:
            return await call_next(request)
        finally:
            registry[measurement_id] = probe
            current_probe.reset(token)

    application.middleware("http")(measurement_middleware)

    def before_cursor_execute(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        del connection, cursor, parameters, executemany
        probe = current_probe.get()
        if probe is not None and statement.lstrip().upper().startswith("SELECT"):
            query_starts[id(context)] = perf_counter_ns()

    def after_cursor_execute(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        del connection, parameters, executemany
        probe = current_probe.get()
        started = query_starts.pop(id(context), None)
        if probe is None or started is None:
            return
        probe["select_count"] = int(probe["select_count"]) + 1
        probe["sql_ms"] = float(probe["sql_ms"]) + elapsed_ms(started)
        statements = cast("list[str]", probe["statements"])
        statements.append(" ".join(statement.split()))
        rowcount = getattr(cursor, "rowcount", -1)
        resources = selected_search_resources(context)
        if resources and (not isinstance(rowcount, int) or rowcount < 0):
            row_errors = cast("list[str]", probe["resource_row_errors"])
            row_errors.append(
                f"classified {sorted(resources)!r} returned row count {rowcount!r}"
            )
            return
        if isinstance(rowcount, int) and rowcount > 0:
            probe["selected_rows"] = int(probe["selected_rows"]) + rowcount
        if isinstance(rowcount, int) and rowcount >= 0:
            fetched_rows = cast("dict[str, int]", probe["fetched_rows"])
            for resource in resources:
                fetched_rows[resource] += rowcount
            probe["identity_rows"] = fetched_rows["identity"]

    real_candidates = search_service.stream_fuzzy_candidates
    real_osa_distance = search_service.osa_distance
    real_template_response = reader.templates.TemplateResponse

    async def measured_candidates(
        session: AsyncSession,
        *,
        revision: int,
        query_length: int,
        group: str | None,
    ) -> AsyncGenerator[FuzzyCandidate]:
        probe = current_probe.get()
        started = perf_counter_ns()
        async with aclosing(
            real_candidates(
                session,
                revision=revision,
                query_length=query_length,
                group=group,
            )
        ) as candidates:
            async for candidate in candidates:
                if probe is not None:
                    probe["candidate_count"] = int(probe["candidate_count"]) + 1
                yield candidate
        if probe is not None:
            probe["candidate_stream_wall_ms"] = float(
                probe["candidate_stream_wall_ms"]
            ) + elapsed_ms(started)

    def measured_osa_distance(
        source: str, target: str, *, max_distance: int | None = None
    ) -> int:
        probe = current_probe.get()
        started = thread_time_ns()
        try:
            return real_osa_distance(source, target, max_distance=max_distance)
        finally:
            if probe is not None:
                probe["matching_cpu_ms"] = (
                    float(probe["matching_cpu_ms"])
                    + (thread_time_ns() - started) / 1_000_000
                )

    def measured_template_response(
        request: Request,
        name: str,
        context: dict[str, Any] | None = None,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: BackgroundTask | None = None,
    ) -> Response:
        probe = current_probe.get()
        started = perf_counter_ns()
        try:
            return real_template_response(
                request,
                name,
                context,
                status_code,
                headers,
                media_type,
                background,
            )
        finally:
            if probe is not None:
                probe["template_ms"] = float(probe["template_ms"]) + elapsed_ms(started)

    with (
        patch.object(search_service, "stream_fuzzy_candidates", measured_candidates),
        patch.object(search_service, "osa_distance", measured_osa_distance),
        patch.object(reader.templates, "TemplateResponse", measured_template_response),
        owned_http_server(application) as base_url,
    ):
        resources = application.state.database_resources
        engine: Engine = resources.engine.sync_engine
        event.listen(engine, "before_cursor_execute", before_cursor_execute)
        event.listen(engine, "after_cursor_execute", after_cursor_execute)
        try:
            yield base_url, registry
        finally:
            event.remove(engine, "before_cursor_execute", before_cursor_execute)
            event.remove(engine, "after_cursor_execute", after_cursor_execute)


@contextmanager
def owned_http_server(application: FastAPI) -> Generator[str]:
    """Run Uvicorn on an owned loopback socket and prove final cleanup."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(application, log_level="error", lifespan="on")
    )
    thread = Thread(target=server.run, kwargs={"sockets": [listener]})
    thread.start()
    started = Event()
    try:
        deadline = perf_counter_ns() + 10_000_000_000
        while not server.started and thread.is_alive() and perf_counter_ns() < deadline:
            started.wait(0.01)
        if not server.started:
            raise RuntimeError("owned Uvicorn server did not start within 10 seconds")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        if thread.is_alive():
            raise RuntimeError(f"owned Uvicorn thread on port {port} did not stop")
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                raise RuntimeError(
                    f"owned Uvicorn listener on port {port} remains open"
                )


def elapsed_ms(start_ns: int) -> float:
    """Convert a perf-counter start value to milliseconds."""
    return (perf_counter_ns() - start_ns) / 1_000_000
