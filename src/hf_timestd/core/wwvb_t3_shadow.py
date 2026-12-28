"""WWVB beside T3: T3's answer with WWVB and without it, both on record.

T3 is the tick registration (``registration_store``): each HF channel names
the UTC of one sample in its own RTP counter, and
``fuse_registrations_with_members`` combines them.  A decoded WWVB minute names
the UTC of a sample too: the fitted on-time mark left the transmitter on the
minute and arrived one propagation delay later.  So WWVB can join that fusion
as one more member.  Whether it should is a question for a record, and this
module keeps the record.

Once a minute it runs the same fusion twice over the same members, once with
WWVB and once without, and writes both answers beside T6's (GPS) when T6
stands.  It publishes nothing.  T3, the judge, the ring and chrony never read
the row; only :func:`score_rows` does.

Three rules keep the comparison fair to a T3 that must stand without GPS:

* No clock enters the arithmetic.  WWVB's counter, T3's and T6's meet through
  each channel's ``CounterMap`` on radiod's input-sample index.
* The delay is the modelled one.  A GPS-learned ``learned_delay_ms`` would
  hand T3 a GPS answer, so the shadow never reads it.
* Nothing gets subtracted.  WWVB's steady offset (receiver filter, edge
  shape, delay model) shows in ``wwvb_minus_t6_ms`` as it stands.

Every difference reads "first minus second", in ms, positive when the first
labels the same sample LATER.
"""
from __future__ import annotations

import logging
import math
import statistics
from collections import deque
from datetime import timezone
from typing import Dict, Iterable, List, Optional, Tuple

from hamsci_dsp.counter_map import CounterMap

from .registration_acquirer import Registration
from .registration_store import (
    ADOPT_MIN_CORROBORATED_MINUTES,
    FUSE_OUTLIER_MS,
    fuse_registrations_with_members,
)
from .t3_reference_errors import reference_errors
from .t3_shadow_comparator import T3ShadowComparator
from .wwvb_propagation import wwvb_expected_delay

logger = logging.getLogger(__name__)

WWVB_MEMBER = "WWVB_60"
STREAM = "wwvb"
# The planes T3 fuses: ACQUIRED, and WITNESS on a T6 station.
MEMBER_STATES = ("ACQUIRED", "WITNESS")
# WWVB earns its corroboration as a channel does, by agreeing with itself:
# earlier minutes count when they fall within this many seconds and land
# within FUSE_OUTLIER_MS of the present one.
HISTORY_S = 600.0


def _map_describes(cmap: CounterMap, sample_rate: float) -> bool:
    """Does ``cmap`` describe a counter ticking at ``sample_rate``?"""
    return int(sample_rate) * cmap.ilen == cmap.olen * cmap.input_samprate


def _finite(v) -> Optional[float]:
    return float(v) if v is not None and math.isfinite(v) else None


class WwvbT3Shadow:
    """Builds and appends one row per decoded WWVB minute.  Never raises."""

    def __init__(self, record, store, rx_lat: float, rx_lon: float):
        self._record = record
        self._store = store
        self._delay = wwvb_expected_delay(rx_lat, rx_lon)
        self._history: deque = deque(maxlen=20)  # (map, input index, utc)
        self._last_minute: Optional[int] = None
        self._failing = False

    def observe(self, frame, *, anchor_rtp: Optional[int], sample_rate: float,
                wwvb_map: Optional[CounterMap], t6_anchor=None,
                t6_map: Optional[CounterMap] = None,
                t6_authoritative: bool = False) -> Optional[dict]:
        """Record one accepted frame.  Returns the row, or None when the
        frame gives no time or its minute is already on record."""
        try:
            row = self._row(frame, anchor_rtp, sample_rate, wwvb_map,
                            t6_anchor, t6_map, t6_authoritative)
            if row is not None:
                self._record.append(row)
            self._failing = False
            return row
        except Exception as e:  # noqa: BLE001 -- a diagnostic, never fatal
            if not self._failing:
                logger.warning(f"WWVB T3 shadow row failed: {e!r} "
                               f"(silent until one succeeds)")
            self._failing = True
            return None

    # ── one minute ──────────────────────────────────────────────────

    def _row(self, frame, anchor_rtp, sample_rate, wwvb_map, t6_anchor,
             t6_map, t6_authoritative) -> Optional[dict]:
        # A minute whose edge fit was refused tells the minute, not the time.
        mark = getattr(frame, "boundary_sample", None)
        if (anchor_rtp is None or mark is None or not math.isfinite(mark)
                or getattr(frame, "seconds_used", 0) == 0):
            return None
        if wwvb_map is None or not _map_describes(wwvb_map, sample_rate):
            return None
        minute_dt = frame.frame.minute_of_frame
        if minute_dt.tzinfo is None:
            minute_dt = minute_dt.replace(tzinfo=timezone.utc)
        minute = int(minute_dt.timestamp())
        # The 90 s buffer shows most minutes to two passes; keep the first.
        if self._last_minute is not None and minute <= self._last_minute:
            return None

        whole = int(round(mark))
        idx = T3ShadowComparator._index_near(wwvb_map, int(anchor_rtp) + whole)
        if idx is None:
            return None
        f_in = float(wwvb_map.input_samprate)
        idx += (mark - whole) / sample_rate * f_in
        utc = minute + self._delay.delay_ms / 1e3
        agreeing = self._note_history(wwvb_map, idx, utc)
        self._last_minute = minute

        edge_ms = _finite(getattr(frame, "boundary_sigma_ms", None))
        sigma_ms = math.hypot(self._delay.sigma_ms, edge_ms or 0.0)
        vs_t6 = (self._minus_t6_ms(idx, utc, wwvb_map, t6_anchor, t6_map)
                 if t6_authoritative else None)
        row = {
            "kind": "wwvb", "utc_minute": minute,
            "wwvb": {
                "edges": int(frame.seconds_used), "edge_sigma_ms": edge_ms,
                "delay_ms": round(self._delay.delay_ms, 4),
                "delay_source": "model", "sigma_ms": round(sigma_ms, 4),
                "n_minutes": agreeing,
            },
            "wwvb_minus_t6_ms": vs_t6,
        }
        row.update(self._answers(idx, utc, wwvb_map, sigma_ms, agreeing, vs_t6))
        return row

    def _note_history(self, cmap, idx: float, utc: float) -> int:
        """How many WWVB minutes, this one included, agree on the plane."""
        f_in = float(cmap.input_samprate)
        # A new radiod run restarts the index: its past says nothing here.
        self._history = deque(
            (h for h in self._history
             if h[0].same_run(cmap, tol_s=2.0)
             and 0 < (idx - h[1]) / f_in <= HISTORY_S),
            maxlen=self._history.maxlen)
        n = 1 + sum(
            1 for _m, i, u in self._history
            if abs(u + (idx - i) / f_in - utc) * 1e3 <= FUSE_OUTLIER_MS)
        self._history.append((cmap, idx, utc))
        return n

    @staticmethod
    def _minus_t6_ms(idx, utc, cmap, t6_anchor, t6_map) -> Optional[float]:
        if t6_anchor is None or t6_map is None:
            return None
        if not T3ShadowComparator._one_run(cmap, t6_map):
            return None
        idx6 = T3ShadowComparator._t6_index(t6_anchor, t6_map)
        if idx6 is None:
            return None
        whole_s, rem_ns = divmod(int(t6_anchor.anchor_utc_ns), 10**9)
        return ((utc - whole_s) - rem_ns / 1e9
                - (idx - idx6) / cmap.input_samprate) * 1e3

    def _answers(self, idx, utc, wwvb_map, sigma_ms, agreeing, vs_t6) -> dict:
        """T3 without WWVB, T3 with it, and T3 as published."""
        summary = self._store.read_summary() or {}
        out = {
            "t3_state": summary.get("state"), "members": [],
            "with_basis": None, "wwvb_kept": None,
            "wwvb_minus_t3_ms": None, "with_minus_without_ms": None,
            "t3_without_minus_t6_ms": None, "t3_with_minus_t6_ms": None,
            "t3_published_minus_t6_ms": None,
        }

        def vs(x_minus_wwvb: Optional[float]) -> Optional[float]:
            return (None if vs_t6 is None or x_minus_wwvb is None
                    else vs_t6 + x_minus_wwvb)

        out["t3_published_minus_t6_ms"] = vs(
            self._published_minus_wwvb_ms(summary, idx, utc, wwvb_map))

        planes = [
            r for r in self._store.read_siblings(states=MEMBER_STATES)
            if r.verified and r.counter_map is not None
            and T3ShadowComparator._one_run(r.counter_map, wwvb_map)]
        if not planes:
            # HF gives T3 nothing this minute.  WWVB alone would carry it.
            if agreeing >= ADOPT_MIN_CORROBORATED_MINUTES:
                out["with_basis"] = "wwvb_alone"
                out["wwvb_kept"] = True
                out["t3_with_minus_t6_ms"] = vs(0.0)
            return out

        # Fuse in one member's counter: the summary's when it is among them.
        at = next((r for r in planes
                   if r.domain == summary.get("rtp_domain")), planes[0])
        at_idx = at.counter_map.input_index(at.rtp_ref)
        utc_at = utc + (at_idx - idx) / float(wwvb_map.input_samprate)
        wwvb = Registration(
            counter_epoch_id=at.counter_epoch_id, rtp_ref=at.rtp_ref,
            utc_ref=utc_at, sample_rate=at.sample_rate, sigma_ms=sigma_ms,
            method="wwvb", n_minutes=agreeing, channel=WWVB_MEMBER,
            stations=("WWVB",), verified=True,
            counter_map=at.counter_map, rtp_domain=at.domain)

        def fuse(regs) -> Tuple[Optional[float], List[str]]:
            fused, kept, _waiting = fuse_registrations_with_members(
                regs, at_rtp=at.rtp_ref, at_map=at.counter_map,
                domain=at.domain)
            return (None if fused is None
                    else (fused.utc_ref - utc_at) * 1e3), kept

        without, kept_without = fuse(planes)
        with_, kept_with = fuse(planes + [wwvb])
        for r in planes:
            c = r.in_domain(at.rtp_ref, at.counter_map, at.domain)
            if c is not None:
                out["members"].append({
                    "channel": r.channel,
                    "minus_wwvb_ms": round((c.utc_ref - utc_at) * 1e3, 4),
                    "sigma_ms": r.sigma_ms, "n_minutes": r.n_minutes,
                    "in_without": r.channel in kept_without,
                    "in_with": r.channel in kept_with})
        out["wwvb_kept"] = WWVB_MEMBER in kept_with
        out["with_basis"] = "fused"
        if without is not None:
            out["wwvb_minus_t3_ms"] = -without
            out["t3_without_minus_t6_ms"] = vs(without)
        if with_ is not None:
            out["t3_with_minus_t6_ms"] = vs(with_)
        if with_ is not None and without is not None:
            out["with_minus_without_ms"] = with_ - without
        return out

    def _published_minus_wwvb_ms(self, summary, idx, utc, wwvb_map
                                 ) -> Optional[float]:
        """The registration T3 publishes, minus WWVB: a check that this
        module's "without" is the answer the station really gave."""
        try:
            if (summary.get("state") not in MEMBER_STATES
                    or self._store.summary_age_s(summary) > self._store.stale_s):
                return None
            t3_map = CounterMap.from_dict(summary.get("counter_map"))
            if t3_map is None or not T3ShadowComparator._one_run(t3_map, wwvb_map):
                return None
            t3_idx = T3ShadowComparator._index_near(t3_map, summary["rtp_ref"])
            if t3_idx is None:
                return None
            return (float(summary["utc_ref"]) - utc
                    - (t3_idx - idx) / float(wwvb_map.input_samprate)) * 1e3
        except (KeyError, TypeError, ValueError):
            return None


# ── reading the record ──────────────────────────────────────────────

def _abs_stats(values: List[float]) -> dict:
    a = sorted(abs(v) for v in values)
    if not a:
        return {"n": 0, "median_ms": None, "p95_ms": None}
    return {"n": len(a), "median_ms": round(statistics.median(a), 3),
            "p95_ms": round(a[min(len(a) - 1, int(0.95 * len(a)))], 3)}


def score_rows(rows: Iterable[dict], minutes: Iterable[dict] = ()) -> dict:
    """Which answer came closer to GPS time, hour by hour (UTC).

    T6 is the truth where the row carries it.  Elsewhere the ``minutes``
    stream supplies T3's error against its best GPS reference for the same
    minute (T5 or T4, ``reference_errors``), and the answer with WWVB sits
    ``with_minus_without_ms`` from it.  Both answers score only on minutes
    that hold both, so neither gains from the minutes the other missed;
    ``wwvb_alone`` counts, apart, the minutes when only WWVB had one."""
    refs: Dict[int, float] = {}
    for m in minutes:
        pair = reference_errors(m)
        if pair is not None:
            refs[int(m["utc_minute"])] = pair.t3_error_ms
    hours: Dict[object, dict] = {}
    for r in rows:
        if r.get("kind") != "wwvb":
            continue
        minute = int(r["utc_minute"])
        without, with_ = r.get("t3_without_minus_t6_ms"), r.get("t3_with_minus_t6_ms")
        if r.get("wwvb_minus_t6_ms") is None and minute in refs:
            shift = r.get("with_minus_without_ms")
            if shift is not None:
                without, with_ = refs[minute], refs[minute] + shift
        for key in (minute // 3600 % 24, "all"):
            h = hours.setdefault(key, {"without": [], "with": [], "alone": [],
                                       "wwvb": [], "refused": 0, "rows": 0})
            h["rows"] += 1
            if r.get("wwvb_kept") is False:
                h["refused"] += 1
            if r.get("wwvb_minus_t6_ms") is not None:
                h["wwvb"].append(r["wwvb_minus_t6_ms"])
            if r.get("with_basis") == "wwvb_alone":
                if with_ is not None:
                    h["alone"].append(with_)
            elif without is not None and with_ is not None:
                h["without"].append(without)
                h["with"].append(with_)
    out = {}
    for key, h in hours.items():
        out[key] = {
            "rows": h["rows"], "wwvb_refused": h["refused"],
            "without": _abs_stats(h["without"]), "with": _abs_stats(h["with"]),
            "wwvb_alone": _abs_stats(h["alone"]),
            "wwvb_offset_ms": (round(statistics.median(h["wwvb"]), 3)
                               if h["wwvb"] else None),
        }
    return out


__all__ = ["WwvbT3Shadow", "score_rows", "WWVB_MEMBER", "STREAM"]
