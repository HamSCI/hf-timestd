"""PilotRegistration: one radiod's sample counter tied to UTC by radiod's own pilot reports.

radiod can find the TS-1 pulse-per-second edge itself and report it in status (PILOT_*, ka9q-radio
#268).  A report says: the edge fell at this place on my input-sample counter, and this is its UTC
second.  This class turns a run of such reports into a registration: one counter index and the UTC
it names.  Design: docs/design/SPLIT_HOST_TIMING.md.

Pure logic.  It reads no clock, opens no socket and writes no file, so the machine it runs on adds
nothing to the time it reports.  It exposes a fault and never corrects one.

WHICH SAMPLE THE INDEX NAMES.  The one the A/D converter took when the edge arrived: radiod's raw
edge less the channel filter's group delay.  ``t6-anchor.json`` uses hamsci_dsp.CounterMap's index,
which reads (M - 1) / 2 - ilen input samples away from this one (counter_map.py, "WHICH SAMPLE").
Never mix the two without that step.

THE RULES
  * ``confirm`` consecutive locked reports that agree with each other make a registration.
  * A locked report within ``tol_ns`` of the prediction refreshes it.
  * A locked report outside it is counted and never followed.  Only ``confirm`` in a row that agree
    with one another move the registration, and the row then says ``stepped`` and by how much.
  * An unlocked report changes nothing: the registration is held, and its age grows.
  * A new input epoch means radiod restarted or lost samples.  The registration is void at once.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

BILLION = 10**9


@dataclass(frozen=True)
class PilotReport:
    """One PILOT_* group from radiod's status.  Times are Unix-scale UTC nanoseconds."""
    epoch: int
    edge_sample: int
    edge_frac: float
    edge_utc_ns: int
    host_time_ns: int
    sigma_s: float
    snr_db: float
    locked: bool
    filter_delay_s: float


def _elapsed_minus_named_ns(a: PilotReport, b: PilotReport, fs: int) -> float:
    """Counter time from a's edge to b's, less the UTC the two edges name, in ns.
    Whole samples stay integers, so months of counter lose nothing to rounding."""
    whole = (b.edge_sample - a.edge_sample) * BILLION - (b.edge_utc_ns - a.edge_utc_ns) * fs
    part = (b.edge_frac - a.edge_frac) - (b.filter_delay_s - a.filter_delay_s) * fs
    return (whole + part * BILLION) / fs


class PilotRegistration:
    def __init__(self, input_samprate: int, confirm: int = 3, tol_ns: float = 1000.0):
        if input_samprate <= 0 or confirm < 1 or not tol_ns > 0:
            raise ValueError("input_samprate, confirm and tol_ns must be positive")
        self.fs = int(input_samprate)
        self.confirm = confirm
        self.tol_ns = tol_ns
        self._epoch: Optional[int] = None
        self._first: Optional[PilotReport] = None   # where this registration began
        self._ref: Optional[PilotReport] = None     # the last report that agreed
        self._pending: List[PilotReport] = []       # agreeing reports not yet believed
        self._last_edge: Optional[int] = None

    @property
    def registered(self) -> bool:
        return self._ref is not None

    def observe(self, r: PilotReport) -> Optional[dict]:
        """Take one report.  Returns a row for the log, or None for one already seen."""
        event = None
        if r.epoch != self._epoch:
            event = "first_epoch" if self._epoch is None else "new_epoch"
            self._epoch, self._first, self._ref, self._pending = r.epoch, None, None, []
            self._last_edge = None
        if r.edge_sample == self._last_edge:
            return None
        self._last_edge = r.edge_sample

        residual = _elapsed_minus_named_ns(self._ref, r, self.fs) if self._ref else None
        since_first = _elapsed_minus_named_ns(self._first, r, self.fs) if self._first else None
        step = None
        if not r.locked:
            verdict = "unlocked"
            self._pending = []
        elif residual is not None and abs(residual) <= self.tol_ns:
            verdict = "agrees"
            self._ref, self._pending = r, []
        else:
            verdict = "disagrees" if self._ref else "settling"
            if self._pending and abs(_elapsed_minus_named_ns(self._pending[-1], r, self.fs)) > self.tol_ns:
                self._pending = []
            self._pending.append(r)
            if len(self._pending) >= self.confirm:
                verdict = "stepped" if self._ref else "registered"
                step = residual
                self._first, self._ref, self._pending = self._pending[0], r, []
        return {
            "event": event, "verdict": verdict, "residual_ns": residual,
            "since_first_ns": since_first, "step_ns": step,
            "host_minus_edge_ns": self.host_minus_edge_ns(r), **self.solution(),
        }

    @staticmethod
    def host_minus_edge_ns(r: PilotReport) -> float:
        """The radiod machine's clock less UTC by the pilot, at the edge.  Holds the USB and
        scheduling delay too: radiod reads its clock after the samples arrive.  This is what a
        LAN or WAN time source would offer if the pilot went away."""
        return (r.host_time_ns - r.edge_utc_ns) - r.filter_delay_s * BILLION

    def solution(self) -> dict:
        """The registration, or nulls."""
        ref = self._ref
        if ref is None:
            return {"state": "NONE", "input_epoch": self._epoch, "adc_index": None,
                    "adc_index_frac": None, "utc_ns": None, "sigma_ns": None}
        place = ref.edge_frac - ref.filter_delay_s * self.fs
        whole = int(place // 1)
        return {"state": "REGISTERED", "input_epoch": ref.epoch,
                "adc_index": ref.edge_sample + whole, "adc_index_frac": place - whole,
                "utc_ns": ref.edge_utc_ns, "sigma_ns": ref.sigma_s * BILLION}

    def utc_ns_at(self, epoch: int, adc_index: int) -> Optional[int]:
        """UTC of a converter sample, or None: no registration, or another epoch's counter."""
        s = self.solution()
        if s["adc_index"] is None or epoch != s["input_epoch"]:
            return None
        whole = (adc_index - s["adc_index"]) * BILLION
        return s["utc_ns"] + round((whole - s["adc_index_frac"] * BILLION) / self.fs)

    def age_s(self, adc_index: int) -> Optional[float]:
        """Seconds of counter since the pilot last confirmed the registration."""
        s = self.solution()
        return None if s["adc_index"] is None else (adc_index - s["adc_index"]) / self.fs
