"""Keep performance measurements out of routine pytest runs."""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-search-performance",
        action="store_true",
        default=False,
        help="run the real Postgres, HTTP, and Chrome search measurements",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-search-performance"):
        return
    skip = pytest.mark.skip(reason="requires --run-search-performance")
    for item in items:
        if "search_performance" in item.keywords:
            item.add_marker(skip)
