"""Follow the phase of WWVB's 60 kHz carrier.

The path from Fort Collins to the station gets shorter by day, when the lower
edge of the ionosphere comes down, and longer at night.  The carrier's phase
shows it: one cycle is 16.7 us, and a tenth of a microsecond stands out.

WWVB also turns its phase over by half a cycle to send its code.  Squaring the
signal undoes that, at a price: the squared signal repeats every *half* cycle
(8.3 us), so a change of a quarter cycle between two readings looks the same as
a change the other way.  We average 10 s before counting.  Over six hours on
AC0G-B4 and AC0G-SIGMA (2026-12-26), through a 34 dB fade at sunrise, the
largest step between 10 s readings was 1.8 us, where 4.2 us would confuse us, and
the two receivers never disagreed by a half cycle.  One-second readings did lose
count.  With noise added at up to four times the signal, the tracker ended its
run and began another where it could not be sure.

What the number means:

- It counts from an arbitrary zero.  Only its changes mean anything.
- It starts again (a new ``run``) when radiod or its channel restarts, when more
  than ``MAX_BRIDGE_S`` of readings are missing, or when noise hides the count.  Two runs can't be joined.
- The receiver's sampling has to follow a GPSDO.  A free-running crystal drifts
  by far more than the ionosphere moves.  Each row carries what gpsdo-monitor
  said, and "absent" means nobody said.

The rows feed no clock and no timing decision.
"""

from __future__ import annotations

import math
from typing import List, Optional

import numpy as np

from .wwvb_demod import extract_pm_bits, second_grid

__all__ = ["WwvbPhaseTracker", "BLOCK_S", "MAX_BRIDGE_S", "WEAK_BELOW"]

#: Seconds averaged into one reading.
BLOCK_S = 10
#: Longest hole in the readings that the count may cross.
MAX_BRIDGE_S = 60.0
#: Agreement among a reading's ten seconds, 0 to 1.  Pure noise gives about
#: 0.3.  Below this the reading still counts, and is marked weak.
WEAK_BELOW = 0.6
#: Each reading counts from a running average of the readings before it, which
#: forgets at this rate (seconds).  One noisy reading then can't carry the
#: count off by half a cycle.
MEMORY_S = 40.0
#: Agreement in that average.  Below this we no longer know which half cycle
#: we are on, so the run ends.
LOST_BELOW = 0.35
#: Power must drop by this share at the second before we believe the seconds.
MIN_DROP = 0.2
#: Keep the old second marks unless the new ones differ by more than this.
EDGE_TOLERANCE_S = 0.005


class WwvbPhaseTracker:
    """Turn successive snapshots of the WWVB sample buffer into readings.

    Each snapshot may overlap the last; every sample is used once.
    """

    def __init__(self, sample_rate: float) -> None:
        self.sample_rate = int(round(sample_rate))
        self._reset()

    def _reset(self) -> None:
        self._anchor: Optional[int] = None      # last snapshot's RTP, unwrapped
        self._edge: Optional[int] = None        # a second mark, modulo one second
        self._next: Optional[int] = None        # first sample not yet used
        self._turns: Optional[float] = None     # the running average, in half cycles
        self._last_end: Optional[int] = None    # where that reading ended
        self._run: Optional[int] = None         # UTC second the run began
        self._avg = 0j                          # running average, doubled phase
        self._avg_size = 0.0                    # and of the size, for agreement

    def process(self, iq: np.ndarray, rtp0: Optional[int], utc_end: float,
                restarted: bool = False) -> List[dict]:
        """Readings from the whole blocks in ``iq`` not used before.

        Args:
            iq: consecutive complex samples.
            rtp0: RTP timestamp of ``iq[0]``; None when unknown.
            utc_end: UTC of the last sample, good to a second.  It labels the
                rows and plays no part in the phase.
            restarted: the stream broke since the last call.
        """
        if restarted or rtp0 is None:
            self._reset()
        if rtp0 is None or iq.size < self.sample_rate:
            return []
        sr = self.sample_rate
        if self._anchor is None:
            self._anchor = int(rtp0)
        else:
            self._anchor += ((int(rtp0) - self._anchor + 2**31) % 2**32) - 2**31
        start = self._anchor
        self._find_seconds(iq, start)
        if self._edge is None:
            return []

        first = start if self._next is None else max(start, self._next)
        tol = int(EDGE_TOLERANCE_S * sr)
        # The first second mark at or after `first`, give or take the tolerance.
        at = first - tol + (self._edge - (first - tol)) % sr
        if at < start:
            at += sr
        rows = []
        while at + BLOCK_S * sr <= start + iq.size:
            row = self._read(iq, at - start, at, utc_end - (start + iq.size - at) / sr)
            if row is not None:
                rows.append(row)
            at += BLOCK_S * sr
            self._next = at
        return rows

    def _find_seconds(self, iq: np.ndarray, start: int) -> None:
        sr = self.sample_rate
        env = np.abs(iq)
        marks = second_grid(env, sr)
        if marks.size == 0:
            return
        n = env.size // sr
        fold = env[:n * sr].reshape(n, sr).mean(axis=0)
        k, w = int(marks[0]) % sr, int(0.1 * sr)
        before = float(np.take(fold, np.arange(k - w, k), mode="wrap").mean())
        after = float(np.take(fold, np.arange(k, k + w), mode="wrap").mean())
        if before <= 0 or (before - after) / before < MIN_DROP:
            return                              # too weak to say; keep what we had
        new = (start + k) % sr
        if self._edge is not None:
            moved = (new - self._edge + sr // 2) % sr - sr // 2
            if abs(moved) <= EDGE_TOLERANCE_S * sr:
                return
        self._edge = new

    def _read(self, iq: np.ndarray, i: int, at: int, utc: float) -> Optional[dict]:
        sr = self.sample_rate
        # The full-power end of each second, one number a second.
        v = extract_pm_bits(iq, i + sr * np.arange(BLOCK_S + 1), sr)
        size = np.abs(v)
        mean = float(size.mean())
        if not math.isfinite(mean) or mean <= 0 or not (size > 0).all():
            return None
        c = complex((v.astype(np.complex128) ** 2 / size).mean())
        turns = _turns(c)
        agree = abs(c) / mean
        end = at + BLOCK_S * sr
        if self._turns is not None and (
                at - self._last_end > MAX_BRIDGE_S * sr
                or abs(self._avg) < LOST_BELOW * self._avg_size):
            self._turns = None
        if self._turns is None:
            if agree < WEAK_BELOW:
                return None                     # don't begin a run on noise
            self._run = int(round(utc))
            self._turns, self._avg, self._avg_size = turns, c, mean
        else:
            keep = math.exp(-(end - self._last_end) / sr / MEMORY_S)
            self._avg = keep * self._avg + (1 - keep) * c
            self._avg_size = keep * self._avg_size + (1 - keep) * mean
            # Follow the average first, then place the reading beside it.
            near = _turns(self._avg)
            self._turns = near + round(self._turns - near)
            turns += round(self._turns - turns)
        self._last_end = end
        mid = utc + BLOCK_S / 2
        return {
            "kind": "phase",
            "utc_minute": int(mid // 60) * 60,
            "t": int(round(mid)),
            "run": self._run,
            # Half cycles to cycles.  A rising number means an earlier arrival.
            "cycles": round(turns / 2, 4),
            "agree": round(agree, 3),
            "weak": bool(agree < WEAK_BELOW),
            "level_db": round(20 * math.log10(mean), 1),
        }


def _turns(c: complex) -> float:
    return math.atan2(c.imag, c.real) / (2 * math.pi)
