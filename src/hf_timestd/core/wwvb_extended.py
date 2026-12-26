"""WWVB's six-minute symbols: the time of day at very low signal strength.

At :10 and :40 of every hour WWVB sets its one-minute frames aside and sends
one 360-bit symbol instead, one bit a second for six minutes.  The symbol holds
no date.  It says which half hour of the day this is, and whether daylight
time applies (NIST Enhanced WWVB Broadcast Format 1.01, section 7).

A symbol has three parts: a 127-bit sequence, a fixed 106-bit timing word, and
the first sequence reversed.  The 124 symbols use the same 127-bit sequence,
rotated by one more bit each time.  We therefore know all 360 bits of every
candidate, and can add six minutes of signal coherently before deciding.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

__all__ = [
    "EXTENDED_BITS",
    "ExtendedSymbol",
    "SYMBOL_COUNT",
    "TIMING_WORD",
    "decode_extended",
    "slot_and_dst",
    "symbol_bits",
]

EXTENDED_BITS = 360
SYMBOL_COUNT = 124

#: Table 12, the fixed 106-bit timing word.
TIMING_WORD: Tuple[int, ...] = tuple(int(c) for c in (
    "1101000111" "0101100101" "1001101110" "0011000010" "1101001110"
    "1001010100" "0010111000" "1011010110" "1101111111" "1000000100" "100100"
))


def _base_sequence() -> Tuple[int, ...]:
    """The 127 bits of symbol 1: x^7+x^6+x^5+x^2+1 started from all ones."""
    bits = [1] * 7
    while len(bits) < 127:
        bits.append(bits[-7] ^ bits[-6] ^ bits[-5] ^ bits[-2])
    return tuple(bits)


_BASE = _base_sequence()


def symbol_bits(number: int) -> Tuple[int, ...]:
    """All 360 bits of symbol ``number`` (1-124), in the order sent."""
    if not 1 <= number <= SYMBOL_COUNT:
        raise ValueError(f"symbol number must be 1-{SYMBOL_COUNT}: {number}")
    turn = number - 1
    first = _BASE[turn:] + _BASE[:turn]
    return first + TIMING_WORD + first[::-1]


#: DST_ON[1], DST_ON[0] pairs, as Table 11 heads its columns.
_OFF, _ON, _BEGINS, _ENDS = (0, 0), (1, 1), (1, 0), (0, 1)


def slot_and_dst(number: int) -> Tuple[int, Tuple[Tuple[int, int], ...]]:
    """What Table 11 says symbol ``number`` means.

    Returns:
        ``(slot, dst)``.  ``slot`` counts half hours from 00:10 UTC, 0-47.
        ``dst`` lists each (DST_ON[1], DST_ON[0]) state the symbol can stand
        for.  From 04:10 to 10:40 the days DST begins or ends have symbols of
        their own (97-124); at other hours they share the ordinary pair.
    """
    if not 1 <= number <= SYMBOL_COUNT:
        raise ValueError(f"symbol number must be 1-{SYMBOL_COUNT}: {number}")
    odd = number % 2 == 1
    if number >= 97:
        return 8 + (number - 97) // 2, ((_BEGINS,) if odd else (_ENDS,))
    slot = (number - 1) // 2
    if slot < 8:
        return slot, ((_OFF, _BEGINS) if odd else (_ON, _ENDS))
    if slot < 22:
        return slot, ((_OFF,) if odd else (_ON,))
    return slot, ((_OFF, _ENDS) if odd else (_ON, _BEGINS))


@dataclass(frozen=True)
class ExtendedSymbol:
    """A six-minute symbol found in the per-second signal."""

    second_index: int
    """Index of the symbol's first second in the per-second array."""

    number: int
    """Symbol number, 1-124 (Table 11)."""

    minute_of_day: int
    """UTC minute of day at which the symbol starts."""

    dst: Tuple[Tuple[int, int], ...]
    score: float
    """Share of the signal's amplitude the symbol explains, 0-1."""

    margin: float
    """Score less that of the best other symbol or start second."""


_SIGNS = 1.0 - 2.0 * np.array(
    [symbol_bits(n) for n in range(1, SYMBOL_COUNT + 1)], dtype=np.float64
)

#: 360 seconds of noise score about 1/sqrt(360) = 0.05 on average.  The best
#: of 124 symbols and 100 start seconds reaches about 0.22.
MIN_SCORE = 0.30
MIN_MARGIN = 0.08


def decode_extended(
    per_second_iq: np.ndarray,
    first: int = 0,
    last: Optional[int] = None,
) -> Optional[ExtendedSymbol]:
    """Find a six-minute symbol in per-second mean IQ.

    The carrier phase must hold over the six minutes, as it does with a
    GPSDO-locked receiver.  Its value doesn't matter, nor does polarity: the
    fixed timing word would break an all-inverted match on its own.

    Args:
        per_second_iq: one complex mean per second, gap-free.
        first, last: range of start indices to try (inclusive).

    Returns:
        The best symbol, or None when nothing stands out.
    """
    z = np.asarray(per_second_iq, dtype=np.complex128)
    end = z.size - EXTENDED_BITS
    if last is not None:
        end = min(end, last)
    if end < first:
        return None
    starts = np.arange(first, end + 1)
    scores = np.zeros((starts.size, SYMBOL_COUNT))
    for i, s in enumerate(starts):
        seg = z[s:s + EXTENDED_BITS]
        total = float(np.abs(seg).sum())
        if total > 0:
            scores[i] = np.abs(_SIGNS @ seg) / total
    i, j = np.unravel_index(int(np.argmax(scores)), scores.shape)
    score = float(scores[i, j])
    scores[i, j] = 0.0
    margin = score - float(scores.max())
    if score < MIN_SCORE or margin < MIN_MARGIN:
        return None
    number = int(j) + 1
    slot, dst = slot_and_dst(number)
    return ExtendedSymbol(
        second_index=int(starts[i]),
        number=number,
        minute_of_day=10 + 30 * slot,
        dst=dst,
        score=score,
        margin=margin,
    )
