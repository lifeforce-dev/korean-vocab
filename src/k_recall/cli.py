"""Management commands for explicit corpus initialization and search backfill."""

import argparse
import asyncio
import json
import sys
from importlib.resources import files

from pydantic import ValidationError

from k_recall.backfill import RevisionBackfillResult, backfill_search
from k_recall.config import ConfigurationError, get_settings
from k_recall.database import create_database_resources
from k_recall.schemas import MAX_REVISION, CorpusDocument
from k_recall.service import CorpusServiceError, seed_initial_corpus

__all__ = ["main"]


async def _seed() -> int:
    try:
        seed_text = files("k_recall").joinpath("seed.json").read_text(encoding="utf-8")
        corpus = CorpusDocument.model_validate(json.loads(seed_text))
    except (OSError, json.JSONDecodeError, ValidationError) as error:
        sys.stderr.write(f"Seed data is invalid: {error}\n")
        return 2

    try:
        resources = create_database_resources(get_settings())
    except ConfigurationError as error:
        sys.stderr.write(f"Configuration error: {error}\n")
        return 2

    try:
        result = await seed_initial_corpus(resources.session_factory, corpus)
    except CorpusServiceError as error:
        sys.stderr.write(f"Seed failed: {error}\n")
        return 1
    finally:
        await resources.dispose()

    state = "initialized" if result.initialized else "already initialized"
    sys.stdout.write(f"Corpus {state} at revision {result.revision}.\n")
    return 0


def _revision_bound(value: str) -> int:
    try:
        revision = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            f"revision must be an integer between 1 and {MAX_REVISION}"
        ) from error
    if not 1 <= revision <= MAX_REVISION:
        raise argparse.ArgumentTypeError(
            f"revision must be between 1 and {MAX_REVISION}"
        )
    return revision


def _report_revision(result: RevisionBackfillResult) -> None:
    action = "materialized" if result.materialized else "verified"
    sys.stdout.write(f"Revision {result.revision} {action}.\n")
    sys.stdout.flush()


async def _backfill(through_revision: int | None, *, verify_only: bool) -> int:
    try:
        resources = create_database_resources(get_settings())
    except ConfigurationError as error:
        sys.stderr.write(f"Configuration error: {error}\n")
        return 2
    try:
        result = await backfill_search(
            resources.session_factory,
            through_revision=through_revision,
            verify_only=verify_only,
            report=_report_revision,
        )
    except CorpusServiceError as error:
        sys.stderr.write(f"Backfill failed: {error}\n")
        return 1
    finally:
        await resources.dispose()
    sys.stdout.write(
        f"Through revision {result.through_revision}: "
        f"{result.materialized} materialized, {result.verified} verified.\n"
    )
    if result.head_revision is not None:
        sys.stdout.write(f"Published head {result.head_revision} verified.\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="k-recall")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("seed", help="Seed an empty published corpus")
    backfill = subparsers.add_parser(
        "backfill-search", help="Materialize or verify historical search rows"
    )
    backfill.add_argument("--through-revision", type=_revision_bound)
    backfill.add_argument("--verify-only", action="store_true")
    return parser


def main() -> int:
    """Run a K-Recall management command."""
    arguments = _parser().parse_args()
    if arguments.command == "seed":
        return asyncio.run(_seed())
    if arguments.command == "backfill-search":
        return asyncio.run(
            _backfill(arguments.through_revision, verify_only=arguments.verify_only)
        )
    raise AssertionError("argparse returned an unknown command")
