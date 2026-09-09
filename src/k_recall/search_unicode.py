"""Frozen Unicode 17 normalization and language-neutral lowercase compatibility."""

import unicodedata

__all__ = ["UNICODE_VERSION", "lowercase", "normalize_nfc"]

UNICODE_VERSION = "17.0.0"
if unicodedata.unidata_version not in {"15.1.0", "16.0.0", UNICODE_VERSION}:
    raise RuntimeError(
        f"search requires Unicode 15.1.0, 16.0.0 or {UNICODE_VERSION} stdlib data; "
        f"received {unicodedata.unidata_version}"
    )

# Mapping additions relative to Unicode 15.1.0 come from
# https://www.unicode.org/Public/17.0.0/ucd/UnicodeData.txt.
_LOWERCASE = {
    "\u1c89": "\u1c8a",
    "\ua7cb": "\u0264",
    "\ua7cc": "\ua7cd",
    "\ua7ce": "\ua7cf",
    "\ua7d2": "\ua7d3",
    "\ua7d4": "\ua7d5",
    "\ua7da": "\ua7db",
    "\ua7dc": "\u019b",
}

_DECOMPOSITIONS = {
    "\U000105c9": "\U000105d2\u0307",
    "\U000105e4": "\U000105da\u0307",
    "\U00011383": "\U00011382\U000113c9",
    "\U00011385": "\U00011384\U000113bb",
    "\U0001138e": "\U0001138b\U000113c2",
    "\U00011391": "\U00011390\U000113c9",
    "\U000113c5": "\U000113c2\U000113c2",
    "\U000113c7": "\U000113c2\U000113b8",
    "\U000113c8": "\U000113c2\U000113c9",
    "\U00016121": "\U0001611e\U0001611e",
    "\U00016122": "\U0001611e\U00016129",
    "\U00016123": "\U0001611e\U0001611f",
    "\U00016124": "\U00016129\U0001611f",
    "\U00016125": "\U0001611e\U00016120",
    "\U00016126": "\U00016121\U0001611f",
    "\U00016127": "\U00016122\U0001611f",
    "\U00016128": "\U00016121\U00016120",
    "\U00016d68": "\U00016d67\U00016d67",
    "\U00016d69": "\U00016d63\U00016d67",
    "\U00016d6a": "\U00016d69\U00016d67",
}

_COMBINING_CLASSES = {
    "\u0897": 230,
    "\u1acf": 230,
    "\u1ad0": 230,
    "\u1ad1": 230,
    "\u1ad2": 230,
    "\u1ad3": 230,
    "\u1ad4": 230,
    "\u1ad5": 230,
    "\u1ad6": 230,
    "\u1ad7": 230,
    "\u1ad8": 230,
    "\u1ad9": 230,
    "\u1ada": 230,
    "\u1adb": 230,
    "\u1adc": 230,
    "\u1add": 220,
    "\u1ae0": 230,
    "\u1ae1": 230,
    "\u1ae2": 230,
    "\u1ae3": 230,
    "\u1ae4": 230,
    "\u1ae5": 230,
    "\u1ae6": 220,
    "\u1ae7": 230,
    "\u1ae8": 230,
    "\u1ae9": 230,
    "\u1aea": 230,
    "\u1aeb": 234,
    "\U00010d69": 230,
    "\U00010d6a": 230,
    "\U00010d6b": 230,
    "\U00010d6c": 230,
    "\U00010d6d": 230,
    "\U00010efa": 220,
    "\U00010efb": 220,
    "\U000113ce": 9,
    "\U000113cf": 9,
    "\U000113d0": 9,
    "\U0001612f": 9,
    "\U0001e5ee": 230,
    "\U0001e5ef": 220,
    "\U0001e6e3": 230,
    "\U0001e6e6": 230,
    "\U0001e6ee": 230,
    "\U0001e6ef": 230,
    "\U0001e6f5": 230,
}

_CASED_ADDITIONS = (
    (0x1C89, 0x1C8A),
    (0xA7CB, 0xA7CF),
    (0xA7D2, 0xA7D2),
    (0xA7D4, 0xA7D4),
    (0xA7DA, 0xA7DC),
    (0xA7F1, 0xA7F1),
    (0x10D50, 0x10D65),
    (0x10D70, 0x10D85),
    (0x16EA0, 0x16EB8),
    (0x16EBB, 0x16ED3),
)

# Case_Ignorable also includes punctuation outside Mn, Me, Cf, Lm and Sk.
# https://www.unicode.org/Public/17.0.0/ucd/DerivedCoreProperties.txt.
_IGNORABLE_ADDITIONS = (
    (0x0027, 0x0027),
    (0x002E, 0x002E),
    (0x003A, 0x003A),
    (0x00B7, 0x00B7),
    (0x0387, 0x0387),
    (0x055F, 0x055F),
    (0x05F4, 0x05F4),
    (0x0897, 0x0897),
    (0x1ACF, 0x1ADD),
    (0x1AE0, 0x1AEB),
    (0x2018, 0x2019),
    (0x2024, 0x2024),
    (0x2027, 0x2027),
    (0xA7F1, 0xA7F1),
    (0xFE13, 0xFE13),
    (0xFE52, 0xFE52),
    (0xFE55, 0xFE55),
    (0xFF07, 0xFF07),
    (0xFF0E, 0xFF0E),
    (0xFF1A, 0xFF1A),
    (0x10D4E, 0x10D4E),
    (0x10D69, 0x10D6D),
    (0x10D6F, 0x10D6F),
    (0x10EC5, 0x10EC5),
    (0x10EFA, 0x10EFC),
    (0x113BB, 0x113C0),
    (0x113CE, 0x113CE),
    (0x113D0, 0x113D0),
    (0x113D2, 0x113D2),
    (0x113E1, 0x113E2),
    (0x11B60, 0x11B60),
    (0x11B62, 0x11B64),
    (0x11B66, 0x11B66),
    (0x11DD9, 0x11DD9),
    (0x11F5A, 0x11F5A),
    (0x1611E, 0x16129),
    (0x1612D, 0x1612F),
    (0x16D40, 0x16D42),
    (0x16D6B, 0x16D6C),
    (0x16FF2, 0x16FF3),
    (0x1E5EE, 0x1E5EF),
    (0x1E6E3, 0x1E6E3),
    (0x1E6E6, 0x1E6E6),
    (0x1E6EE, 0x1E6EF),
    (0x1E6F5, 0x1E6F5),
    (0x1E6FF, 0x1E6FF),
)

_COMPOSITIONS = {parts: character for character, parts in _DECOMPOSITIONS.items()}
_NFC_SUPPLEMENT = (
    _DECOMPOSITIONS.keys()
    | _COMBINING_CLASSES.keys()
    | set("".join(_DECOMPOSITIONS.values()))
)
_LOWERCASE.update({chr(code): chr(code + 32) for code in range(0x10D50, 0x10D66)})
_LOWERCASE.update({chr(code): chr(code + 27) for code in range(0x16EA0, 0x16EB9)})


def _combining(character: str) -> int:
    return _COMBINING_CLASSES.get(character, unicodedata.combining(character))


def _decompose(character: str) -> str:
    parts = _DECOMPOSITIONS.get(character)
    if parts is None:
        return character
    return "".join(_decompose(part) for part in parts)


def _canonical_order(text: str) -> str:
    ordered: list[str] = []
    marks: list[str] = []
    for character in text:
        if _combining(character):
            marks.append(character)
            continue
        ordered.extend(sorted(marks, key=_combining))
        marks.clear()
        ordered.append(character)
    ordered.extend(sorted(marks, key=_combining))
    return "".join(ordered)


def normalize_nfc(text: str) -> str:
    """Compose canonically using Unicode 17, including marks unknown to stdlib."""
    if not _NFC_SUPPLEMENT.intersection(text):
        return unicodedata.normalize("NFC", text)
    decomposed = "".join(
        _decompose(character) for character in unicodedata.normalize("NFD", text)
    )
    ordered = _canonical_order(decomposed)
    composed: list[str] = []
    starter: int | None = None
    last_class = 0
    for character in ordered:
        combining_class = _combining(character)
        if starter is not None and (last_class == 0 or last_class < combining_class):
            pair = composed[starter] + character
            composite = _COMPOSITIONS.get(pair)
            if composite is None:
                composite = unicodedata.normalize("NFC", pair)
            if len(composite) == 1:
                composed[starter] = composite
                continue
        if combining_class == 0:
            starter = len(composed)
        composed.append(character)
        last_class = combining_class
    return "".join(composed)


def _is_cased(character: str) -> bool:
    if character == "\u0295":
        return False
    return (
        character.islower()
        or character.isupper()
        or character.istitle()
        or any(first <= ord(character) <= last for first, last in _CASED_ADDITIONS)
    )


def _is_case_ignorable(character: str) -> bool:
    if character == "\U0001171e":
        return False
    return unicodedata.category(character) in {"Mn", "Me", "Cf", "Lm", "Sk"} or any(
        first <= ord(character) <= last for first, last in _IGNORABLE_ADDITIONS
    )


def lowercase(text: str) -> str:
    """Apply default lowercase, with Unicode 17 context for Greek final sigma."""
    if "\u03a3" not in text:
        return "".join(
            _LOWERCASE.get(character, character.lower()) for character in text
        )

    # Final_Sigma is the only language-neutral condition in SpecialCasing.txt.
    # https://www.unicode.org/Public/17.0.0/ucd/SpecialCasing.txt.
    followed_by_cased = [False] * len(text)
    has_cased = False
    for index in range(len(text) - 1, -1, -1):
        followed_by_cased[index] = has_cased
        if not _is_case_ignorable(text[index]):
            has_cased = _is_cased(text[index])

    lowered: list[str] = []
    preceded_by_cased = False
    for index, character in enumerate(text):
        if character == "\u03a3":
            lowered.append(
                "\u03c2"
                if preceded_by_cased and not followed_by_cased[index]
                else "\u03c3"
            )
        else:
            lowered.append(_LOWERCASE.get(character, character.lower()))
        if not _is_case_ignorable(character):
            preceded_by_cased = _is_cased(character)
    return "".join(lowered)
