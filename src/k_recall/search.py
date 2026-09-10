"""Shared Korean search normalization and UTF-16 optimal string alignment."""

from struct import iter_unpack

from k_recall.search_unicode import lowercase, normalize_nfc

__all__ = ["normalize", "osa_distance", "utf16_length"]

_INITIALS = (
    "\u3131\u3132\u3134\u3137\u3138\u3139\u3141\u3142\u3143\u3145"
    "\u3146\u3147\u3148\u3149\u314a\u314b\u314c\u314d\u314e"
)
_MEDIALS = "".join(chr(code) for code in range(0x314F, 0x3164))
_FINALS = (
    "",
    *"\u3131\u3132\u3133\u3134\u3135\u3136\u3137\u3139\u313a\u313b"
    "\u313c\u313d\u313e\u313f\u3140\u3141\u3142\u3144\u3145\u3146"
    "\u3147\u3148\u314a\u314b\u314c\u314d\u314e",
)
# ECMAScript whitespace excludes U+0085 and U+001C..U+001F, and includes U+FEFF.
_SEPARATORS = str.maketrans(
    "",
    "",
    "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff'\u2019-",
)


def normalize(text: str) -> str:
    """Normalize spelling with Unicode 17 NFC, lowercase and compatibility jamo."""
    normalized = lowercase(normalize_nfc(text)).translate(_SEPARATORS)
    result: list[str] = []
    for character in normalized:
        code = ord(character)
        if not 0xAC00 <= code <= 0xD7A3:
            result.append(character)
            continue
        initial, remainder = divmod(code - 0xAC00, 588)
        medial, final = divmod(remainder, 28)
        result.append(_INITIALS[initial] + _MEDIALS[medial] + _FINALS[final])
    return "".join(result)


def utf16_length(text: str) -> int:
    """Count JavaScript string units, retaining lone surrogates for helper callers."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def osa_distance(source: str, target: str, *, max_distance: int | None = None) -> int:
    """Compute exact UTF-16 OSA using three rows.

    Returns:
        The distance, or max_distance + 1 when the distance exceeds that limit.
    Raises:
        ValueError: max_distance is negative.
    """
    if max_distance is not None and max_distance < 0:
        raise ValueError("max_distance must be nonnegative")
    if source == target:
        return 0
    source_length, target_length = utf16_length(source), utf16_length(target)
    if max_distance is not None and abs(source_length - target_length) > max_distance:
        return max_distance + 1
    if not source_length or not target_length:
        distance = source_length + target_length
        return distance if max_distance is None else min(distance, max_distance + 1)
    if source_length < target_length:
        source, target = target, source
        source_length, target_length = target_length, source_length
    source_units = [
        unit
        for (unit,) in iter_unpack("<H", source.encode("utf-16-le", "surrogatepass"))
    ]
    target_units = [
        unit
        for (unit,) in iter_unpack("<H", target.encode("utf-16-le", "surrogatepass"))
    ]
    band = max(source_length, target_length) if max_distance is None else max_distance
    unreachable = source_length + target_length + 1
    previous_previous = [unreachable] * (target_length + 1)
    previous = [
        column if column <= band else unreachable for column in range(target_length + 1)
    ]
    current = [unreachable] * (target_length + 1)
    for row, source_unit in enumerate(source_units, 1):
        start, end = max(1, row - band), min(target_length, row + band)
        current[start - 1] = row if start == 1 and row <= band else unreachable
        if end < target_length:
            current[end + 1] = unreachable
        # A path costing at most band cannot leave this diagonal, even by transposition.
        for column in range(start, end + 1):
            target_unit = target_units[column - 1]
            current[column] = min(
                previous[column] + 1,
                current[column - 1] + 1,
                previous[column - 1] + (source_unit != target_unit),
            )
            if (
                row > 1
                and column > 1
                and source_unit == target_units[column - 2]
                and source_units[row - 2] == target_unit
            ):
                current[column] = min(
                    current[column], previous_previous[column - 2] + 1
                )
        previous_previous, previous, current = previous, current, previous_previous
    distance = previous[-1]
    return distance if max_distance is None else min(distance, max_distance + 1)
