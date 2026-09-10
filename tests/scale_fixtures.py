"""Deterministic corpus fixtures for search scale verification."""

import json
from dataclasses import dataclass

from k_recall.schemas import CorpusDocument, Entry, Group, Notes, Usage

__all__ = [
    "MAX_PUBLICATION_BYTES",
    "ScaleFixture",
    "build_scale_fixture",
    "build_stress_fixture",
    "compact_publication_bytes",
    "scale_entry_id",
]

MAX_PUBLICATION_BYTES = 2 * 1024 * 1024
_GROUP_COUNT = 8
_FUZZY_TIE_START = 10
_FUZZY_TIE_STOP = 74
_GROUP_PATTERN = (0, 0, 0, 1, 1, 2, 3, 4, 5, 6, 7)
_ROMAN_STEMS = ("nari", "dorin", "mureon", "sodami", "pureona")


@dataclass(frozen=True, slots=True)
class ScaleFixture:
    """Pair a validated corpus with stable probe entry identifiers."""

    document: CorpusDocument
    exact_id: str
    substring_id: str
    near_target_id: str
    far_target_id: str
    late_fuzzy_id: str


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    encoded = ""
    while value:
        value, remainder = divmod(value, 36)
        encoded = digits[remainder] + encoded
    return encoded or "0"


def _roman(index: int) -> str:
    if index == 0:
        return "gadeun"
    if index == 1:
        return "gadeun suffix"
    if _FUZZY_TIE_START <= index < _FUZZY_TIE_STOP:
        suffix = _base36(index - _FUZZY_TIE_START).rjust(2, "0")
        return f"ab{suffix}f"
    return f"{_ROMAN_STEMS[index % len(_ROMAN_STEMS)]}{_base36(index)}"


def build_scale_fixture(size: int) -> ScaleFixture:
    """Build a validated varied corpus at one approved measurement size."""
    if size not in (5_000, 10_000):
        raise ValueError(f"scale fixture size must be 5000 or 10000, received {size}")

    groups = [
        Group(id=f"g{index}", name=f"Group {index}", description=f"Words {index}")
        for index in range(_GROUP_COUNT)
    ]
    entries = [_entry(index, size) for index in range(size)]
    document = CorpusDocument(schema_version=1, groups=groups, entries=entries)
    envelope_size = len(compact_publication_bytes(document, expected_revision=1))
    if envelope_size > MAX_PUBLICATION_BYTES:
        raise AssertionError(
            f"{size}-entry publication is {envelope_size} bytes, above 2 MiB"
        )
    return ScaleFixture(
        document=document,
        exact_id="w0",
        substring_id="w1",
        near_target_id="w2",
        far_target_id=scale_entry_id(size - 2),
        late_fuzzy_id=scale_entry_id(size - 1),
    )


def build_stress_fixture(size: int = 31) -> CorpusDocument:
    """Build valid maximum-child rows with one maximum-length display field."""
    if size < 31:
        raise ValueError(f"stress fixture needs at least 31 entries, received {size}")
    entries: list[Entry] = []
    for index in range(size):
        next_id = scale_entry_id((index + 1) % size)
        second_id = scale_entry_id((index + 2) % size)
        entries.append(
            Entry(
                id=scale_entry_id(index),
                hangul="\uac00" * (10_000 if index == 0 else 1),
                roman=f"stress{index}",
                heardAs=["needle"] * 100,
                gloss=f"stress word {index}",
                group="stress",
                usages=[Usage(label="needle", example="Use it", translation="A reply")]
                * 100,
                notes=Notes(
                    related=[next_id] * 100,
                    confusable=[second_id] * 100,
                ),
                added="2026-01-01",
            )
        )
    return CorpusDocument(
        schema_version=1,
        groups=[Group(id="stress", name="Stress", description="Bounded allocations")],
        entries=entries,
    )


def _entry(index: int, size: int) -> Entry:
    entry_id = scale_entry_id(index)
    roman = "abcde" if index == size - 1 else _roman(index)
    references: list[str] | None = None
    if index == 2:
        references = [scale_entry_id(size - 2)]
    elif index == size - 2:
        references = ["w2"]
    elif index > 0 and index % 100 == 0:
        references = [scale_entry_id(index - 1)]
    notes = Notes(related=references) if references else Notes()
    aliases = [f"a{_base36(index)}"]
    if index % 12 == 0:
        aliases.append(f"h{_base36(index)}")
    usages = [Usage(label="daily", example="Say it", translation="A reply")]
    if index % 20 == 0:
        usages.append(Usage(label="reply", example="Ask now", translation="An answer"))
    hangul_base = ("\uac00", "\ub098", "\ub2e4", "\ub77c")[index % 4]
    return Entry(
        id=entry_id,
        hangul=hangul_base * (1 + index % 3),
        roman=roman,
        heardAs=aliases,
        gloss=f"w {_base36(index)}",
        group=f"g{_GROUP_PATTERN[index % len(_GROUP_PATTERN)]}",
        usages=usages,
        notes=notes,
        added="2026-01-01",
    )


def compact_publication_bytes(
    document: CorpusDocument, *, expected_revision: int
) -> bytes:
    """Serialize the complete compact publication envelope."""
    request = {
        "expected_revision": expected_revision,
        "corpus": document.model_dump(mode="json", exclude_unset=True),
        "message": "scale verification",
    }
    return json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def scale_entry_id(index: int) -> str:
    """Return the stable ID assigned to a fixture entry ordinal."""
    if index < 0:
        raise ValueError(f"entry index must be nonnegative, received {index}")
    return f"w{_base36(index)}"
