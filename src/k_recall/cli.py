"""Management commands for explicit corpus initialization."""

import argparse
import asyncio
import json
import sys
from importlib.resources import files

from pydantic import ValidationError

from k_recall.config import ConfigurationError, get_settings
from k_recall.database import create_database_resources
from k_recall.schemas import CorpusDocument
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="k-recall")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("seed", help="Seed an empty published corpus")
    return parser


def main() -> int:
    """Run a K-Recall management command."""
    arguments = _parser().parse_args()
    if arguments.command == "seed":
        return asyncio.run(_seed())
    raise AssertionError("argparse returned an unknown command")
