"""Atomic read of radiod's (gps_time, rtp_timesnap) anchor pair.

ka9q-python's listener thread refreshes ``ChannelInfo.gps_time`` and
``ChannelInfo.rtp_timesnap`` one at a time.  A reader that fetches the
two attributes separately can land between the writes and hold a pair
that radiod never advertised (observed on AC0G-ND 2026-11-12/13: a ~1 s
re-base of the sample-to-UTC mapping).  ``ChannelInfo.get_anchor()``
returns both halves from one attribute, so every paired read goes
through ``read_anchor_pair``.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional, Tuple

#: radiod answers every command with a STATUS on the client's status
#: group.  On a radiod with no static channels (Firebat) the only STATUS
#: traffic is the reply to CoreRecorderV2's LIFETIME keepalive, sent every
#: RADIOD_LIFETIME_FRAMES / 50 / 4 = 30 s.  That is the slowest cadence at
#: which a healthy status stream refreshes a pair.
STATUS_KEEPALIVE_S = 30.0

#: A status pair older than this is not registered.  Its age is measured,
#: so age alone does not make it wrong; but a pair this old means radiod
#: let a keepalive go unanswered, and the pair no longer says what radiod
#: claims now (it may have restarted).  One keepalive period plus half
#: again for scheduling slack admits every pair a healthy keepalive-only
#: radiod delivers, and refuses one once a reply goes missing.
MAX_STATUS_PAIR_AGE_S = 1.5 * STATUS_KEEPALIVE_S


def read_anchor_pair(ci: Any) -> Optional[Tuple[int, int]]:
    """Return ``(gps_time_ns, rtp_timesnap)`` from ``ci``, or None.

    Prefers ``ci.get_anchor()``; accepts only a genuine 2-tuple with both
    entries set, else reads the legacy attributes.  Returns None when
    ``ci`` is None or either half is missing.  Never raises.
    """
    if ci is None:
        return None
    try:
        getter = getattr(ci, 'get_anchor', None)
        if callable(getter):
            pair = getter()
            if (isinstance(pair, tuple) and len(pair) == 2
                    and pair[0] is not None and pair[1] is not None):
                return int(pair[0]), int(pair[1])
        gps = getattr(ci, 'gps_time', None)
        snap = getattr(ci, 'rtp_timesnap', None)
        if gps is None or snap is None:
            return None
        return int(gps), int(snap)
    except Exception:  # noqa: BLE001 - contract: never raises
        return None


def read_legacy_pair(ci: Any) -> Optional[Tuple[int, int]]:
    """Return ``(gps_time_ns, rtp_timesnap)`` read from the two legacy
    attributes, in that order, or None.

    Field probe only: this pair can tear, so no decision may use it.
    Returns None when ``ci`` is None or either half is missing.  Never raises.
    """
    if ci is None:
        return None
    try:
        gps = getattr(ci, 'gps_time', None)
        snap = getattr(ci, 'rtp_timesnap', None)
        if gps is None or snap is None:
            return None
        return int(gps), int(snap)
    except Exception:  # noqa: BLE001 - contract: never raises
        return None


def _recorded_age_s(ci: Any, pair: Tuple[int, int]) -> float:
    """Seconds since ``pair`` reached this host, by ``ci``'s own record;
    0.0 when ``ci`` keeps none or its record names another pair.  Never
    raises."""
    try:
        got, age = ci.get_anchor_with_age()
        if age is None or tuple(got) != pair:
            return 0.0
        return max(0.0, float(age))
    except Exception:  # noqa: BLE001 - contract: never raises
        return 0.0


class PairReceipts:
    """When the current radiod anchor pair reached this host.

    The Offset Judge reads radiod's clock as ``gps_unix + (mono_now -
    mono_at_pair)``, so it must know how long ago each pair arrived: a
    pair taken as fresh reads its own age as radiod's offset (course-check
    G1, Firebat 2026-12-15: a 0-30 s sawtooth).  The recorder stamps one
    here, on the monotonic clock: when ``ensure_channel`` hands it a
    ChannelInfo, and from the STATUS listener's per-SSRC callback each time
    the listener refreshes the pair.  A pair can already be old at the
    hand-over: ka9q-python 3.34.0 checked the channel's settings after
    reading it, and 0.3 s went into every label (AC0G-B4, 2026-12-31).  So
    the age ka9q-python records (3.32 and later) counts from the start.

    Holds the newest stamp only.  ``age_s`` answers for that pair alone;
    any other pair has no known receipt.
    """

    def __init__(self, mono_fn: Callable[[], float] = time.monotonic):
        self._mono = mono_fn
        self._last: Optional[Tuple[Tuple[int, int], float]] = None

    def note(self, ci: Any) -> None:
        """Stamp ``ci``'s current pair with the time it reached this host:
        now, less the age ``ci`` records.  Never raises."""
        pair = read_anchor_pair(ci)
        if pair is not None:
            self._last = (pair, self._mono() - _recorded_age_s(ci, pair))

    def age_s(self, pair: Optional[Tuple[int, int]]) -> Optional[float]:
        """Seconds since ``pair`` was received, or None when unknown."""
        last = self._last
        if pair is None or last is None or last[0] != tuple(pair):
            return None
        return max(0.0, self._mono() - last[1])
