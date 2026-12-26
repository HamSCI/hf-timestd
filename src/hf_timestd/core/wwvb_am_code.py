"""Read WWVB's older AM time code, as a second opinion on the phase code.

Each second's low-power spell tells one symbol: 200 ms is 0, 500 ms is 1 and
800 ms is a position marker.  The symbols carry minute, hour, day of year and
year in decimal digits (NIST SP 432).  The AM and PM codes share a carrier but
no bits, so a minute both agree on needs no clock to vouch for it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List, Optional

import numpy as np

__all__ = ["am_symbols", "parse_am_frame", "read_am_minute"]

MARKER = 2
_MARKERS = (0, 9, 19, 29, 39, 49, 59)
_ZEROS = (4, 10, 11, 14, 20, 21, 24, 34, 35, 44, 54)
_MINUTE = ((1, 40), (2, 20), (3, 10), (5, 8), (6, 4), (7, 2), (8, 1))
_HOUR = ((12, 20), (13, 10), (15, 8), (16, 4), (17, 2), (18, 1))
_DAY = ((22, 200), (23, 100), (25, 80), (26, 40), (27, 20), (28, 10),
        (30, 8), (31, 4), (32, 2), (33, 1))
_YEAR = ((45, 80), (46, 40), (47, 20), (48, 10), (50, 8), (51, 4), (52, 2), (53, 1))


def am_symbols(iq: np.ndarray, first_edge: float, sample_rate: float) -> Optional[List[int]]:
    """The 60 AM symbols (0, 1 or ``MARKER``) of the minute at ``first_edge``.

    Returns None when the minute doesn't lie wholly inside ``iq``.
    """
    ms = sample_rate / 1000.0
    start = int(round(first_edge))
    if start < 0 or start + int(60 * sample_rate) > iq.size:
        return None

    def mean(k: int, a: float, b: float) -> complex:
        s = start + int(round(k * sample_rate))
        return iq[s + int(a * ms):s + int(b * ms)].mean()

    # Full power always holds over 850-990 ms, and low power over 110-190 ms.
    # Each second's phase is fixed from 100 ms on, so project onto it.
    top = np.array([mean(k, 850, 990) for k in range(60)])
    carrier = np.exp(-0.5j * np.angle((top ** 2).sum()))
    turn = carrier * np.where((top * carrier).real < 0, -1.0, 1.0)
    high = float((top * turn).real.mean())
    low = float(np.mean([(mean(k, 110, 190) * turn[k]).real for k in range(60)]))
    half = 0.5 * (high + low)
    out = []
    for k in range(60):
        if (mean(k, 520, 780) * turn[k]).real < half:
            out.append(MARKER)
        else:
            out.append(int((mean(k, 220, 480) * turn[k]).real < half))
    return out


def parse_am_frame(symbols: List[int]) -> Optional[datetime]:
    """The UTC minute the symbols spell, or None if they break the format."""
    if len(symbols) != 60:
        return None
    if any((s == MARKER) != (k in _MARKERS) for k, s in enumerate(symbols)):
        return None
    if any(symbols[k] for k in _ZEROS):
        return None

    def number(fields) -> int:
        return sum(w for k, w in fields if symbols[k])

    minute, hour, day, year = map(number, (_MINUTE, _HOUR, _DAY, _YEAR))
    if minute > 59 or hour > 23 or not 1 <= day <= 366 or year > 99:
        return None
    when = datetime(2000 + year, 1, 1, hour, minute, tzinfo=timezone.utc) + timedelta(days=day - 1)
    return when if when.year == 2000 + year else None


def read_am_minute(iq: np.ndarray, first_edge: float, sample_rate: float) -> Optional[datetime]:
    """The minute the AM code gives for the frame starting at ``first_edge``."""
    symbols = am_symbols(iq, first_edge, sample_rate)
    return parse_am_frame(symbols) if symbols else None
