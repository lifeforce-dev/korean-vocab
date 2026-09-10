"""Search contract tests retained independently of the browser ranker."""

import runpy
import sys
import tracemalloc
import unicodedata
from collections.abc import Callable
from itertools import product
from pathlib import Path
from random import Random
from types import FrameType

import pytest

import k_recall.search_unicode
from k_recall.schemas import MAX_TEXT_LENGTH, CorpusDocument
from k_recall.search import normalize, osa_distance, utf16_length
from k_recall.search_unicode import UNICODE_VERSION
from tests.search_support import (
    fixture_corpus,
    load_search_fixture,
    osa_oracle,
    rank_fixture,
)

type TraceFunction = Callable[[FrameType, str, object], TraceFunction | None]


def test_unknown_unicode_version_fails_before_normalizing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unicodedata, "unidata_version", "99.0.0")
    with pytest.raises(RuntimeError, match=r"99\.0\.0"):
        runpy.run_path(str(Path(k_recall.search_unicode.__file__)))


def test_negative_distance_limit_is_rejected_even_for_equal_or_empty_inputs() -> None:
    for source, target in (("", ""), ("same", "same"), ("", "abc"), ("ab", "ba")):
        with pytest.raises(ValueError, match="nonnegative"):
            osa_distance(source, target, max_distance=-1)


def test_normalization_and_utf16_lengths_match_frozen_expectations() -> None:
    fixture = load_search_fixture()
    assert fixture["unicode_version"] == UNICODE_VERSION == "17.0.0"
    for case in fixture["normalization"]:
        actual = normalize(case["text"])
        assert actual == case["normalized"], case["name"]
        assert utf16_length(actual) == case["utf16_length"], case["name"]


def test_utf16_distances_and_thresholds_match_independent_matrix() -> None:
    fixture = load_search_fixture()
    alphabet = ("a", "b", "\ud800", "\udc00")
    sequences = [
        "".join(sequence)
        for length in range(4)
        for sequence in product(alphabet, repeat=length)
    ]
    assert [text.encode("utf-16-le", "surrogatepass") for text in sequences] == [
        text.encode("utf-16-le", "surrogatepass") for text in fixture["osa_sequences"]
    ]
    pairs = [(source, target) for source in sequences for target in sequences]
    for row, source in enumerate(sequences):
        for column, target in enumerate(sequences):
            assert osa_oracle(source, target) == fixture["osa_distances"][row][column]
    for case in fixture["osa"]:
        assert osa_oracle(case["source"], case["target"]) == case["distance"]
        pairs.append((case["source"], case["target"]))
    for source, target in pairs:
        expected = osa_oracle(source, target)
        assert osa_distance(source, target) == expected, (source, target)
        for limit in range(3):
            assert osa_distance(source, target, max_distance=limit) == min(
                expected, limit + 1
            ), (source, target, limit)


def test_large_inputs_and_limits_preserve_empty_and_length_boundaries() -> None:
    text = "\U0001f600" * MAX_TEXT_LENGTH
    assert utf16_length(text) == 2 * MAX_TEXT_LENGTH
    assert osa_distance(text, "") == 2 * MAX_TEXT_LENGTH
    assert osa_distance("", text) == 2 * MAX_TEXT_LENGTH
    assert osa_distance(text, text, max_distance=0) == 0
    assert osa_distance(text, "x", max_distance=2) == 3
    assert osa_distance("x", text, max_distance=2) == 3
    assert osa_distance("abc", "xyz", max_distance=10**100) == 3
    assert (
        normalize("\ud7a3" * MAX_TEXT_LENGTH) == "\u314e\u3163\u314e" * MAX_TEXT_LENGTH
    )


def test_every_hangul_syllable_uses_the_complete_compatibility_tables() -> None:
    initials = (
        0x3131,
        0x3132,
        0x3134,
        0x3137,
        0x3138,
        0x3139,
        0x3141,
        0x3142,
        0x3143,
        0x3145,
        0x3146,
        0x3147,
        0x3148,
        0x3149,
        0x314A,
        0x314B,
        0x314C,
        0x314D,
        0x314E,
    )
    finals = (
        0,
        0x3131,
        0x3132,
        0x3133,
        0x3134,
        0x3135,
        0x3136,
        0x3137,
        0x3139,
        0x313A,
        0x313B,
        0x313C,
        0x313D,
        0x313E,
        0x313F,
        0x3140,
        0x3141,
        0x3142,
        0x3144,
        0x3145,
        0x3146,
        0x3147,
        0x3148,
        0x314A,
        0x314B,
        0x314C,
        0x314D,
        0x314E,
    )
    for initial, medial, final in product(range(19), range(21), range(28)):
        syllable = chr(0xAC00 + initial * 588 + medial * 28 + final)
        expected = chr(initials[initial]) + chr(0x314F + medial)
        if final:
            expected += chr(finals[final])
        assert normalize(syllable) == expected
        assert normalize(unicodedata.normalize("NFD", syllable)) == expected


def test_full_ordered_result_records_match_frozen_javascript() -> None:
    fixture = load_search_fixture()
    corpora = {
        name: CorpusDocument.model_validate(value)
        for name, value in fixture["corpora"].items()
    }
    for case in fixture["searches"]:
        corpus = corpora[case["corpus"]]
        before = corpus.model_dump()
        actual = rank_fixture(case["query"], corpus, case.get("group_id"))
        assert actual == case["results"], case["name"]
        assert corpus.model_dump() == before, case["name"]


def test_frozen_seed_preserves_original_content(seed_document: CorpusDocument) -> None:
    assert fixture_corpus("seed").model_dump() == seed_document.model_dump()


def test_longer_distance_bands_match_the_full_matrix_at_both_edges() -> None:
    random = Random(604)
    alphabet = "ab\u3131\U0001f600\ud800\udc00"
    for _ in range(100):
        source = "".join(random.choices(alphabet, k=random.randrange(5, 90)))
        index = random.randrange(1, len(source) - 1)
        targets = (
            source[:index] + "xy" + source[index:],
            source[:index] + source[index + 2 :],
            source[:index] + source[index + 1] + source[index] + source[index + 2 :],
            "xy" + source[:-2],
            source[2:] + "xy",
            "".join(random.choices(alphabet, k=len(source))),
        )
        for target in targets:
            expected = osa_oracle(source, target)
            assert osa_distance(source, target) == expected
            for threshold in range(5):
                for left, right in ((source, target), (target, source)):
                    assert osa_distance(left, right, max_distance=threshold) == min(
                        expected, threshold + 1
                    ), (source, target, threshold)


def test_maximum_normalized_fields_use_linear_work_and_memory_at_fixed_threshold() -> (
    None
):
    source = normalize("\ud7a3" * MAX_TEXT_LENGTH)
    target = source[:-2] + source[-1] + source[-2]
    line_events = 0

    def trace(frame: FrameType, event: str, argument: object) -> TraceFunction:
        nonlocal line_events
        if event == "line" and frame.f_code is osa_distance.__code__:
            line_events += 1
            if line_events > 100 * len(source):
                raise AssertionError("fixed-threshold OSA exceeded linear work budget")
        return trace

    previous_trace = sys.gettrace()
    tracemalloc.start()
    try:
        sys.settrace(trace)
        assert osa_distance(source, target, max_distance=2) == 1
        sys.settrace(previous_trace)
        _, peak = tracemalloc.get_traced_memory()
        assert peak < 8 * 1024 * 1024
    finally:
        sys.settrace(previous_trace)
        tracemalloc.stop()
