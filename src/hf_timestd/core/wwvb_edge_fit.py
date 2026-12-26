"""Time a WWVB minute from every second's leading edge, not from one.

WWVB drops its power at the start of every second, whatever the second's AM
bit.  The phase flip that carries the PM bit comes 100 ms later (NIST Enhanced
WWVB Broadcast Format 1.01, section 2.2), so the carrier phase stays constant
across the drop.  That lets us undo each second's PM sign, add the 60 edges
together, and fit one edge to the sum.

Samples come from a GPSDO-locked receiver, so one second is ``sample_rate``
samples and the 60 edges line up without a rate search.

The returned time is the half-way point of the drop.  It sits a constant
fraction of a millisecond after the true start of the drop; the per-site
learned delay absorbs that constant.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

import numpy as np

__all__ = ["EdgeFit", "fit_second_edges"]

#: Width of the drop in the erfc model.  Measured on AC0G-B4 (0.30 ms) and
#: AC0G-SIGMA (0.27 ms), 2026-12-26, 4 kS/s channel.
EDGE_WIDTH_MS = 0.28

#: Steady high power before the edge: gives each second's phase and the noise.
_HIGH_MS = (-140.0, -10.0)
#: Steady low power after the edge, before the phase may flip at +100 ms.
_LOW_MS = (10.0, 90.0)
#: Span around the coarse mark in which we look for the edge.
_SEARCH_MS = 8.0
#: Fewest usable seconds, and shallowest drop, that count as a WWVB edge.
MIN_SECONDS = 20
MIN_DROP = 0.3
#: Refuse a fit poorer than this.  Choosing each second's sign to suit leaves
#: some power even in pure noise, and that fits an "edge" with a sigma near
#: 0.7 ms; real minutes on B4 and SIGMA give about 0.01 ms.
MAX_SIGMA_MS = 0.15


@dataclass(frozen=True)
class EdgeFit:
    """One fitted on-time mark."""

    sample: float
    """Fractional sample index of second 0's edge."""

    sigma_ms: float
    """1-sigma from the noise in the summed signal.  Covers receiver noise
    only: propagation and the constant edge-shape offset are not in it."""

    seconds_used: int
    drop: float
    """Depth of the drop as a fraction of full power's amplitude."""


def _erfc(x: np.ndarray) -> np.ndarray:
    return np.array([math.erfc(v) for v in x])


def fit_second_edges(
    iq: np.ndarray,
    coarse_sample: float,
    sample_rate: float,
    n_seconds: int = 60,
) -> Optional[EdgeFit]:
    """Fit the leading edge common to ``n_seconds`` seconds.

    Args:
        iq: carrier-corrected complex IQ.
        coarse_sample: approximate edge of second 0, within ~8 ms.
        sample_rate: samples per second.
        n_seconds: seconds to use, starting at second 0.

    Returns:
        The fit, or None when the data hold no usable edge there.
    """
    per_ms = sample_rate / 1000.0
    pre = int(round(-_HIGH_MS[0] * per_ms))
    post = int(round(_LOW_MS[1] * per_ms))
    high_end = pre + int(round(_HIGH_MS[1] * per_ms))
    low_start = pre + int(round(_LOW_MS[0] * per_ms))
    half = int(round(_SEARCH_MS * per_ms))
    width = EDGE_WIDTH_MS * per_ms
    centre = int(round(coarse_sample))

    # Two rounds: the first finds the edge, the second refits centred on it,
    # so the answer doesn't depend on how the coarse mark fell.
    for _ in range(2):
        segs = []
        for k in range(n_seconds):
            edge = centre + int(round(k * sample_rate))
            if edge - pre < 0 or edge + post > iq.size:
                continue
            segs.append(iq[edge - pre:edge + post])
        if len(segs) < MIN_SECONDS:
            return None
        raw = np.asarray(segs)
        # One carrier phase serves the whole minute; each second differs from
        # it only by the PM bit's sign.  Squaring removes the sign.
        phasors = raw[:, :high_end].mean(axis=1)
        carrier = np.exp(-0.5j * np.angle((phasors ** 2).sum()))
        sign = np.where((phasors * carrier).real < 0, -1.0, 1.0)
        stack = (raw * carrier).real.astype(np.float64) * sign[:, None]
        # A static crash in one second would pull the mean; drop the noisiest.
        noise = stack[:, :high_end].std(axis=1)
        keep = noise <= 3.0 * np.median(noise)
        summed = stack[keep].mean(axis=0)

        high = summed[:high_end].mean()
        low = summed[low_start:].mean()
        if high <= 0 or (high - low) / high < MIN_DROP:
            return None
        t = np.arange(-half, half + 1, dtype=np.float64)
        y = (summed[pre - half:pre + half + 1] - low) / (high - low)
        best = _fit_step(t, y, width)
        if best is None:
            return None
        shift = int(round(best))
        if shift == 0:
            break
        centre += shift
        best -= shift

    sigma_sample = (summed[:high_end].std() / (high - low)) / math.sqrt(
        float((_slope(t, best, width) ** 2).sum())
    )
    sigma_ms = float(sigma_sample / per_ms)
    if sigma_ms > MAX_SIGMA_MS:
        return None
    return EdgeFit(
        sample=centre + best,
        sigma_ms=sigma_ms,
        seconds_used=int(keep.sum()),
        drop=float((high - low) / high),
    )


def _slope(t: np.ndarray, t0: float, width: float) -> np.ndarray:
    """Derivative of the model drop with respect to its time."""
    return np.exp(-(((t - t0) / width) ** 2)) / (width * math.sqrt(math.pi))


def _fit_step(t: np.ndarray, y: np.ndarray, width: float) -> Optional[float]:
    """Least-squares time of a 1 -> 0 erfc drop in ``y``."""
    grid = np.arange(t[0] + 2 * width, t[-1] - 2 * width, 0.25)
    cost = [float(((y - 0.5 * _erfc((t - g) / width)) ** 2).sum()) for g in grid]
    i = int(np.argmin(cost))
    if i in (0, len(grid) - 1):
        return None  # edge at the rim of the search span: not found
    t0 = float(grid[i])
    for _ in range(8):
        resid = y - 0.5 * _erfc((t - t0) / width)
        s = _slope(t, t0, width)
        step = float((resid * s).sum() / (s * s).sum())
        t0 += max(-0.5, min(0.5, step))
        if abs(step) < 1e-5:
            break
    return t0
