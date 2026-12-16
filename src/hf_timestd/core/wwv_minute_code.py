"""Read the minute, the hour and the day from WWV's and WWVH's time code.

Both stations key a 100 Hz tone once a second, and the length of each pulse
carries one bit of the time.  Every pulse starts 30 ms after the second and
lasts 170 ms for a 0, 470 ms for a 1 and 770 ms for a position marker
(seconds 9, 19, 29, 39, 49, 59).  Second 0 carries no pulse at all.  Digits
go out least significant bit first, and the frame names the minute in which
it is sent.

T3 uses the reading as a check.  Ticks repeat every second and the 800 ms
marker repeats every minute, so neither can show a plane that sits wrong by
whole minutes.  ``read_minute_code`` therefore has to be slow to answer: it
returns a reading only when the whole frame stands where the caller says
second 0 is, and None otherwise.  None means "no verdict".

How it decides a bit.  Each second serves as its own reference: the tone
between 40 and 200 ms is on in every second but the first, so the tone
between 230 and 480 ms is compared with that, in five steps of 50 ms.  Most
steps on: a 1.  Every step off: a 0.  Anything else, such as a pulse that
fades out half way through, stays unread, and one unread bit of the minute
or the hour leaves the frame unread.

Measured on recordings of AC0G-B4, AC0G-ND and WB6CXC (September and
November 2026): 5, 10 and 15 MHz read in most minutes of an open band, and
47 of 60 consecutive minutes read right at WB6CXC on 5 MHz.  Two or three of
those 60 read WRONG, each by one bit and never twice by the same amount, so
no single reading should condemn a plane.
"""

from __future__ import annotations

from typing import NamedTuple, Optional

import numpy as np

CODE_TONE_HZ = 100.0
_STEP_MS = 1
# A tone level, as a share of the same second's own reference level.
_ON = 0.6
_OFF = 0.4
# The reference's second half against its first: below this it is fading.
_STEADY = 0.7
# The reference itself must stand this far above the quiet end of the second.
_MIN_LEVEL_OVER_QUIET = 4.0
_MIN_MARKERS = 4
_MARKER_SECONDS = np.array([9, 19, 29, 39, 49])
_NEVER_LONG = np.array([s for s in range(1, 59) if s % 10 != 9])
_MIN_SHORT_SHARE = 0.95
# second -> what a 1 there adds to the minute of the day
_MINUTE_BITS = {10: 1, 11: 2, 12: 4, 13: 8, 15: 10, 16: 20, 17: 40,
                20: 60, 21: 120, 22: 240, 23: 480, 25: 600, 26: 1200}
_DAY_BITS = {30: 1, 31: 2, 32: 4, 33: 8, 35: 10, 36: 20, 37: 40, 38: 80,
             40: 100, 41: 200}
_ALWAYS_ZERO = (14, 18, 24, 27, 28)
_DIGITS = ((10, 11, 12, 13), (20, 21, 22, 23))
_DAY_DIGITS = ((30, 31, 32, 33), (35, 36, 37, 38))


class MinuteCode(NamedTuple):
    minute_of_day: int
    day_of_year: Optional[int]


def read_minute_code(
    audio: np.ndarray, sample_rate: int, second0_s: float
) -> Optional[MinuteCode]:
    """``audio``: the demodulated envelope.  ``second0_s``: where the
    frame's second 0 arrives, in seconds from the first sample, propagation
    delay included.  Returns None unless the whole frame reads there."""
    step = int(round(sample_rate * _STEP_MS / 1000.0))
    n = len(audio) // step
    x = np.asarray(audio[: n * step], dtype=np.float64).reshape(n, step).mean(axis=1)
    if n == 0:
        return None
    x = x - x.mean()
    turns = CODE_TONE_HZ * _STEP_MS / 1000.0 * np.arange(n)
    total = np.concatenate([[0.0], np.cumsum(x * np.exp(-2j * np.pi * turns))])
    starts = int(round(second0_s * 1000.0 / _STEP_MS)) + np.arange(60) * 1000

    def tone(from_ms: int, to_ms: int) -> np.ndarray:
        a, b = starts + from_ms, starts + to_ms
        inside = (a >= 0) & (b < len(total))
        out = np.full(60, np.nan + 0j)
        out[inside] = (total[b[inside]] - total[a[inside]]) / (to_ms - from_ms)
        return out

    ref = tone(40, 200)
    quiet = tone(850, 1000)
    if not np.isfinite(ref[:42]).all():
        return None
    noise = float(np.sqrt(np.nanmean(np.abs(quiet) ** 2)))
    near = float(np.mean(np.abs(ref[1:9])))
    if near <= 0 or abs(ref[0]) >= _OFF * near:
        return None
    level = np.abs(ref)
    level[level == 0] = np.nan
    heard = level > _MIN_LEVEL_OVER_QUIET * noise

    def share(z: np.ndarray) -> np.ndarray:
        return np.real(z * np.conj(ref)) / level ** 2

    late = share(tone(530, 780))
    if np.sum(late[_MARKER_SECONDS] > _ON) < _MIN_MARKERS:
        return None
    rest = late[_NEVER_LONG]
    rest = rest[np.isfinite(rest)]
    if np.mean(rest < _OFF) < _MIN_SHORT_SHARE:
        return None

    steps = np.array([share(tone(a, a + 50)) for a in range(230, 480, 50)])
    bit = np.full(60, -1)
    bit[heard & (np.median(steps, axis=0) > _ON)] = 1
    # A level already falling inside the reference is a fade, not a 0.
    steady = share(tone(120, 200)) > _STEADY * share(tone(40, 120))
    bit[heard & steady & (np.max(steps, axis=0) < _OFF)] = 0

    def total_of(bits, digits) -> Optional[int]:
        if any(bit[s] < 0 for s in bits):
            return None
        if any(sum(int(bit[s]) << i for i, s in enumerate(d)) > 9 for d in digits):
            return None
        return int(sum(w for s, w in bits.items() if bit[s] == 1))

    if any(bit[s] != 0 for s in _ALWAYS_ZERO):
        return None
    minute = total_of(_MINUTE_BITS, _DIGITS)
    if minute is None or minute >= 1440:
        return None
    if sum(w for s, w in _MINUTE_BITS.items() if s < 20 and bit[s] == 1) > 59:
        return None
    day = total_of(_DAY_BITS, _DAY_DIGITS)
    if day is not None and not 1 <= day <= 366:
        day = None
    return MinuteCode(minute, day)
