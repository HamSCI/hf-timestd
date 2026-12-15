"""Does T3 hold admission this minute?  The automatic admission policy (A5).

The authority manager builds one shadow row a minute.  This policy reads
each row as a ``MinuteEvidence`` and returns an ``AdmissionDecision``: whether
T3 may label the station's data, by which route, and why.

Route 1 (a station with a reference, T4, T5 or T6): over a rolling window,
T3 must beat T2 against the reference by the median and by the 95th
percentile of the absolute error (10-30 section 9, criterion 6).  A change
of that verdict takes effect only after it has held for ``hold_s``.  The
station's clock stability (``ClockStabilityEstimator``, fed by T3's own
phase) sets the window and the hold.

Route 2, the station's own record (2026-12-15, Michael's rulings): every
trusted minute with a reference teaches ``T3ErrorRecord`` T3's error and
T2's, by UTC hour.  When the window runs short -- the reference has gone
(GPS lost), or T2 has no error to compare -- the record decides, by day
and by night alike.  T3 publishes the record's sigma for the hour.  With
T2 present, Michael's ruling of 2026-12-15 orders the choice:

- no record on either side for the hour: T2 holds (start-up);
- both measured: T3 defers only while T2's measured sigma beats T3's;
- only T3 measured: T3 must beat T2's stated sigma;
- only T2 measured: T2 holds until T3 has a record.

With no T2 at all, T3 stays admitted, uncalibrated if the hour has no
record (``t3_error_record``).  While a reference and T2 both report and T3
stands withheld, T3 waits for route 1's window to fill.

T3 against T4 (Michael's ruling 2, 2026-12-15).  Each minute the policy
also asks the record which of T3 and T4 measures better this hour, both
against T6 alone (``T3ErrorRecord.t4_versus_t3``).  A change of that
verdict waits one hold, as admission changes do.  The decision publishes
``t3_outranks_t4``, true only while T3 holds admission and the standing
verdict favors it; the authority manager and the judge then rank T3 above
T4.  T5 and T6 keep their places.

``withheld_references`` (the GPS-absent test switch) names references the
policy must treat as absent: their pairs neither judge, nor teach, nor
withdraw.  The shadow rows still carry them as truth.

Safety outranks everything else.  T3 never names the wrong second and never
jumps by 0.5 s or more: such a minute withdraws T3 at once, clears the
window and restarts the fill, in every mode but OFF (criterion 4).  A
minute the policy itself fails on counts the same way: it closes T3 (in
AUTO and ON) and logs one ERROR per failure streak.

Pure: no file I/O and no clock reads.  The only time the policy knows comes
from each minute's ``utc_minute`` stamp, which names minutes and never
enters timing arithmetic.
"""
from __future__ import annotations

import dataclasses
import logging
import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Iterable, NamedTuple, Optional

import numpy as np

from hf_timestd.core.clock_stability import (
    HOLD_MIN_S, WINDOW_MAX_S, WINDOW_MIN_S, ClockStability,
    ClockStabilityEstimator, PhasePoint)
from hf_timestd.core.t3_admission import AdmissionMode
from hf_timestd.core.t3_error_record import (
    BASIS_RECORD, RecordSigma, T3ErrorRecord)
from hf_timestd.core.t3_reference_errors import ReferencePair, reference_errors
from hf_timestd.core.t3_sigma_honesty import SigmaHonesty

logger = logging.getLogger(__name__)

# Builder choice: the fill needs at least this many pairs, and at least one
# per two minutes of the window (need = max(FILL_MIN_PAIRS, window_s // 120)).
FILL_MIN_PAIRS = 20
# Spec (criterion 4): a jump of 0.5 s or more withdraws T3 at once.  Applies
# to |T3 error| against the reference and to a phase step within one run.
JUMP_MS = 500.0
# Builder choice: the policy recomputes ClockStability at most once per
# this many seconds of utc_minute (the estimator's TDEV costs a day of math).
STABILITY_RECOMPUTE_S = 600

# A utc_minute that from_row could not read.  observe() ignores it.
INVALID_MINUTE = -1

ROUTE_REFERENCE = "reference"
ROUTE_RECORD = "record"              # route 2: the station's own record
ROUTE_UNCALIBRATED = "uncalibrated"  # route 2 with no record for the hour
ROUTE_SIGMA = "sigma"          # reserved for fleet calibration; unused
ROUTE_FORCED = "forced"

_BASIS_BY_ROUTE = {ROUTE_REFERENCE: "reference", ROUTE_RECORD: BASIS_RECORD,
                   ROUTE_UNCALIBRATED: "uncalibrated", ROUTE_FORCED: "forced"}

# Reason strings.  Tests and the published block pin them verbatim.
REASON_ADMITTED = "admitted by reference ({ref})"
REASON_T2_BETTER = ("withheld: T2 tracks {ref} better (median {t3:.2f} vs "
                    "{t2:.2f} ms, p95 {t3p:.2f} vs {t2p:.2f} ms)")
REASON_FILLING = "withheld: window filling ({n} of {need} minutes)"
REASON_RECORD = ("admitted by own record (hour {h:02d}Z, {days} days, age {age}, "
                 "sigma {s:.2f} ms; {t2})")
REASON_UNCALIBRATED = ("admitted uncalibrated (hour {h:02d}Z, sigma {s:.2f} ms "
                       "= stated x 3; {t2})")
REASON_T2_MEASURED_BETTER = ("withheld: T2 measured better at {h:02d}Z "
                             "({t2:.2f} vs {t3:.2f} ms)")
# Michael's ruling 3 (2026-12-15): at start-up T3 defers to T2.
REASON_T2_HOLDS = "withheld: T2 holds at {h:02d}Z until T3 has a record ({t2})"
REASON_T2_STATES_BETTER = ("withheld: T2 states {t2:.2f} ms at {h:02d}Z, "
                           "T3's record {t3:.2f} ms")
REASON_NO_SIGMA = "withheld: T3 states no sigma this minute"
REASON_WRONG_SECOND = "withdrawn: T3 named the wrong second ({err:.0f} ms against {ref})"
REASON_JUMPED = "withdrawn: T3 jumped {step:.0f} ms"
REASON_UNRESOLVED = "withheld: T3 has not named the second"
REASON_OFF = 'off ([timing.t3] admission = "off")'
REASON_FORCED = 'forced on ([timing.t3] admission = "on"), for testing only'
REASON_PENDING = "; change pending {s} of {hold} s"
REASON_POLICY_FAILED = "withheld: admission policy failed ({exc})"


def _num(v: Any) -> Optional[float]:
    """A finite number, else None.  A boolean or a NaN counts as missing."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _minute(v: Any) -> int:
    if isinstance(v, bool):
        return INVALID_MINUTE
    if isinstance(v, int):
        return v if v >= 0 else INVALID_MINUTE
    if isinstance(v, float) and math.isfinite(v) and v >= 0 and v == int(v):
        return int(v)
    return INVALID_MINUTE


def _need(window_s: int) -> int:
    return max(FILL_MIN_PAIRS, int(window_s) // 120)


def _unmeasured() -> ClockStability:
    return ClockStability(tau_cross_s=None, window_s=WINDOW_MIN_S,
                          hold_s=HOLD_MIN_S, drift_ns_per_s=None, n_points=0)


def _age_text(age_s: Optional[int]) -> str:
    if age_s is None:
        return "unknown"
    if age_s < 2 * 86400:
        return f"{age_s // 3600} h"
    return f"{age_s / 86400:.1f} d"


@dataclass(frozen=True)
class FleetCalibration:
    """A published calibration of one UTC hour from T6 stations (their
    transmitter offsets), measured at ``utc_minute``.  It may only reset
    the record's age (``T3ErrorRecord.sigma_at``).  Nothing produces one
    yet, and nothing waits for one."""
    hour_utc: int
    utc_minute: int


@dataclass(frozen=True)
class MinuteEvidence:
    utc_minute: int
    pair: Optional[ReferencePair]
    phase: Optional[PhasePoint]
    t3_sigma_ms: Optional[float]
    t2_sigma_ms: Optional[float]
    whole_second_unresolved: bool
    fleet: Optional[FleetCalibration] = None
    t4_sigma_ms: Optional[float] = None

    @classmethod
    def from_row(cls, row: dict) -> "MinuteEvidence":
        """Evidence from one shadow minute row
        (``AuthorityManager._t3_shadow_minute_row``).  Never raises.

        The phase needs both ``t3_phase_ms`` and ``t3_run_id`` as finite,
        non-boolean numbers.  A malformed ``utc_minute`` reads as
        ``INVALID_MINUTE``, which ``observe`` ignores."""
        minute, pair, phase = INVALID_MINUTE, None, None
        t3_sigma = t2_sigma = t4_sigma = None
        unresolved = False
        try:
            if isinstance(row, dict):
                minute = _minute(row.get("utc_minute"))
                pair = reference_errors(row)
                ph, run = _num(row.get("t3_phase_ms")), _num(row.get("t3_run_id"))
                if ph is not None and run is not None and minute != INVALID_MINUTE:
                    phase = PhasePoint(utc_minute=minute, phase_ms=ph, run_id=run)
                t3 = row.get("t3")
                if isinstance(t3, dict):
                    t3_sigma = _num(t3.get("sigma_ms"))
                    unresolved = t3.get("whole_second_unresolved") is True
                t2_sigma = _num(row.get("t2_sigma_ms"))
                t4_sigma = _num(row.get("t4_sigma_ms"))
        except Exception:  # noqa: BLE001 -- a bad row yields empty evidence
            pass
        return cls(utc_minute=minute, pair=pair, phase=phase,
                   t3_sigma_ms=t3_sigma, t2_sigma_ms=t2_sigma,
                   whole_second_unresolved=unresolved, t4_sigma_ms=t4_sigma)


@dataclass(frozen=True)
class AdmissionDecision:
    mode: AdmissionMode
    admitted: bool
    route: Optional[str]           # "reference", "sigma", "forced" or None
    reason: str
    reference: Optional[str]
    n_pairs: int
    t3_median_ms: Optional[float]
    t3_p95_ms: Optional[float]
    t2_median_ms: Optional[float]
    t2_p95_ms: Optional[float]
    stability: ClockStability
    since_utc_minute: Optional[int]   # minute of the last change of admitted
    transitions: int
    # The record's view of this minute (2026-12-15).  ``sigma_ms`` holds
    # T3's sigma as delivered, bias included; ``corrected_sigma_ms`` the
    # sigma after ``bias_correction_ms`` once the bias applies.
    basis: Optional[str] = None
    sigma_ms: Optional[float] = None
    stated_sigma_ms: Optional[float] = None
    corrected_sigma_ms: Optional[float] = None
    record_hour_utc: Optional[int] = None
    record_days: int = 0
    record_age_s: Optional[int] = None
    record_bias_ms: Optional[float] = None
    bias_applied: bool = False
    bias_correction_ms: Optional[float] = None
    t2_sigma_ms: Optional[float] = None
    t2_basis: Optional[str] = None
    withheld_references: tuple = ()
    # T3 against T4 by measured record, both against T6 (ruling 2).
    t3_outranks_t4: bool = False
    t3_t6_sigma_ms: Optional[float] = None
    t4_sigma_ms: Optional[float] = None
    t4_basis: Optional[str] = None
    t4_rank_reason: Optional[str] = None

    @classmethod
    def initial(cls, mode: AdmissionMode) -> "AdmissionDecision":
        """The decision before any minute.  ON admits from the start; AUTO
        and OFF start closed."""
        stab = _unmeasured()
        if mode is AdmissionMode.ON:
            admitted, route, reason = True, ROUTE_FORCED, REASON_FORCED
        elif mode is AdmissionMode.OFF:
            admitted, route, reason = False, None, REASON_OFF
        else:
            admitted, route = False, None
            reason = REASON_FILLING.format(n=0, need=_need(stab.window_s))
        return cls(mode=mode, admitted=admitted, route=route, reason=reason,
                   reference=None, n_pairs=0, t3_median_ms=None,
                   t3_p95_ms=None, t2_median_ms=None, t2_p95_ms=None,
                   stability=stab, since_utc_minute=None, transitions=0)

    def to_block(self) -> dict:
        """``authority.json``'s ``t3_admission`` block and the minute row's
        ``admission`` field.  Strict JSON: a non-finite float reads null.
        ``stability`` keeps ClockStability's field names, so a reader can
        rebuild it (``clock_stability_from_block``)."""
        def clean(v):
            if isinstance(v, float) and not math.isfinite(v):
                return None
            return v
        stab = {k: clean(v) for k, v in dataclasses.asdict(self.stability).items()}
        return {
            "mode": self.mode.value,
            "admitted": bool(self.admitted),
            "route": self.route,
            "reason": self.reason,
            "reference": self.reference,
            "n_pairs": int(self.n_pairs),
            "t3_median_ms": clean(self.t3_median_ms),
            "t3_p95_ms": clean(self.t3_p95_ms),
            "t2_median_ms": clean(self.t2_median_ms),
            "t2_p95_ms": clean(self.t2_p95_ms),
            "stability": stab,
            "since_utc_minute": self.since_utc_minute,
            "transitions": int(self.transitions),
            "basis": self.basis,
            "sigma_ms": clean(self.sigma_ms),
            "stated_sigma_ms": clean(self.stated_sigma_ms),
            "corrected_sigma_ms": clean(self.corrected_sigma_ms),
            "record_hour_utc": self.record_hour_utc,
            "record_days": int(self.record_days),
            "record_age_s": self.record_age_s,
            "record_bias_ms": clean(self.record_bias_ms),
            "bias_applied": bool(self.bias_applied),
            "bias_correction_ms": clean(self.bias_correction_ms),
            "t2_sigma_ms": clean(self.t2_sigma_ms),
            "t2_basis": self.t2_basis,
            "withheld_references": list(self.withheld_references),
            "t3_outranks_t4": bool(self.t3_outranks_t4),
            "t3_t6_sigma_ms": clean(self.t3_t6_sigma_ms),
            "t4_sigma_ms": clean(self.t4_sigma_ms),
            "t4_basis": self.t4_basis,
            "t4_rank_reason": self.t4_rank_reason,
        }


def clock_stability_from_block(d: Any) -> Optional[ClockStability]:
    """Rebuild ``ClockStability`` from a block's ``stability`` dict.  None
    when the dict is missing or malformed.  Never raises."""
    def as_int(v, optional=False):
        if v is None and optional:
            return True, None
        if isinstance(v, bool) or not isinstance(v, int):
            return False, None
        return True, v
    try:
        if not isinstance(d, dict):
            return None
        ok_t, tau = as_int(d.get("tau_cross_s"), optional=True)
        ok_w, window = as_int(d.get("window_s"))
        ok_h, hold = as_int(d.get("hold_s"))
        ok_n, n = as_int(d.get("n_points"))
        drift_raw = d.get("drift_ns_per_s")
        drift = _num(drift_raw)
        ok_d = drift_raw is None or drift is not None
        if not (ok_t and ok_w and ok_h and ok_n and ok_d):
            return None
        return ClockStability(tau_cross_s=tau, window_s=window, hold_s=hold,
                              drift_ns_per_s=drift, n_points=n)
    except Exception:  # noqa: BLE001
        return None


class _Pair(NamedTuple):
    minute: int
    reference: str
    t3: float
    t2: float


class T3AdmissionPolicy:
    """One shadow minute in, one decision out."""

    def __init__(self, mode: AdmissionMode,
                 record: Optional[T3ErrorRecord] = None,
                 withheld_references: Iterable[str] = ()) -> None:
        self._mode = mode
        self._record = record if record is not None else T3ErrorRecord()
        self._withheld = tuple(sorted({str(r) for r in withheld_references}))
        self._estimator = ClockStabilityEstimator()
        self._honesty = SigmaHonesty()
        self._stability = _unmeasured()
        self._stability_at: Optional[int] = None
        # Complete pairs (both errors), kept for WINDOW_MAX_S so a window
        # that grows can use them.  A jump empties it.
        self._pairs: Deque[_Pair] = deque()
        self._last_minute: Optional[int] = None
        self._last_phase: Optional[PhasePoint] = None
        # A jump holds T3 withdrawn until this minute, in every mode.
        self._jump_until: Optional[int] = None
        self._jump_reason: Optional[str] = None
        # Hysteresis: the minute the wanted state began to differ.
        self._pending_since: Optional[int] = None
        # The reason the standing state last stood on its own.
        self._standing_reason: str
        self._seeding = False
        # Inside a failure streak of _observe: one ERROR per streak.
        self._failing = False
        # T3 against T4: the standing verdict and its pending change.
        self._t4_ahead = False
        self._t4_pending_since: Optional[int] = None
        self._decision = dataclasses.replace(
            AdmissionDecision.initial(mode), withheld_references=self._withheld)
        self._standing_reason = self._decision.reason

    @property
    def decision(self) -> AdmissionDecision:
        return self._decision

    @property
    def honesty(self) -> SigmaHonesty:
        return self._honesty

    @property
    def record(self) -> T3ErrorRecord:
        return self._record

    def _usable(self, pair: Optional[ReferencePair]) -> Optional[ReferencePair]:
        """The pair, unless the GPS-absent switch withholds its reference."""
        if pair is not None and pair.reference in self._withheld:
            return None
        return pair

    def seed_record(self, rows: Iterable[dict]) -> int:
        """Teach the record from shadow minute rows, oldest first (the
        shadow files' 14 days, when no saved record exists).  The same
        trust as live minutes, less the phase-step test: a usable pair,
        the second resolved, no wrong second.  Returns the minutes learned;
        the record ignores any it has already seen.  Never raises."""
        used = 0
        try:
            for row in rows:
                try:
                    ev = MinuteEvidence.from_row(row)
                    pair = self._usable(ev.pair)
                    if (pair is None or ev.whole_second_unresolved
                            or ev.utc_minute == INVALID_MINUTE):
                        continue
                    e3 = _num(pair.t3_error_ms)
                    if e3 is None or abs(e3) >= JUMP_MS:
                        continue
                    before = self._record.last_minute
                    self._record.add(ev.utc_minute, e3, ev.t3_sigma_ms,
                                     pair.t2_error_ms, reference=pair.reference,
                                     t4_error_ms=pair.t4_error_ms)
                    if self._record.last_minute != before:
                        used += 1
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001 -- non-iterable input
            pass
        return used

    # ------------------------------------------------------------------ seed

    def seed(self, rows: Iterable[dict]) -> int:
        """Warm-start from shadow minute rows, oldest first.  Returns how
        many rows the policy used.

        A row in the shape written before this change (one lacking the
        ``"t3_phase_ms"`` key) is skipped: it carries no phase, so it would
        teach the policy a window with no stability behind it.  A row whose
        minute repeats or runs backward is not counted.  Changes of
        ``admitted`` during the seed log at INFO, not WARNING: they replay
        history that the previous process already announced.

        The seed restores ``admitted`` and the window, but not the history
        of changes: afterwards ``transitions`` reads 0 and
        ``since_utc_minute`` reads None.  Both count from process start.
        ``since_utc_minute`` None after a seed means "admitted (or
        withheld) since before this process started".  Never raises."""
        used = 0
        self._seeding = True
        try:
            for row in rows:
                try:
                    if not isinstance(row, dict) or "t3_phase_ms" not in row:
                        continue
                    before = self._last_minute
                    self.observe(MinuteEvidence.from_row(row))
                    if self._last_minute != before:
                        used += 1
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001 -- non-iterable input
            pass
        finally:
            self._seeding = False
            self._decision = dataclasses.replace(
                self._decision, transitions=0, since_utc_minute=None)
        return used

    # --------------------------------------------------------------- observe

    def observe(self, ev: MinuteEvidence) -> AdmissionDecision:
        """One minute in, the standing decision out.  Never raises.

        A minute the policy fails on closes T3 in AUTO and ON (final review
        I-1): a failure that persists must not keep an admitted T3 admitted
        with no jump detection.  See ``_fail``."""
        try:
            d = self._observe(ev)
        except Exception as exc:  # noqa: BLE001 -- never raise into the tick
            return self._fail(ev, exc)
        if self._failing:
            logger.info("T3 admission policy works again at utc_minute %r",
                        getattr(ev, "utc_minute", None))
            self._failing = False
        return d

    def _fail(self, ev: Any, exc: Exception) -> AdmissionDecision:
        """Close T3 after a failed minute.  Never raises.

        OFF stays off.  AUTO and ON withhold at once with
        ``REASON_POLICY_FAILED`` (a transition, logged at WARNING, when T3
        was admitted).  The failure counts as a jump: the window empties,
        the reference-loss grace and any pending change end, and a hold
        follows, so the next good minute cannot re-open T3 at once; AUTO
        refills from nothing.  One ERROR marks each failure streak."""
        minute = _minute(getattr(ev, "utc_minute", None))
        if not self._failing:
            logger.error("T3 admission policy failed on minute %r: %r; T3 "
                         "stays withheld until a minute succeeds",
                         getattr(ev, "utc_minute", None), exc)
        else:
            logger.debug("T3 admission policy failed on minute %r: %r",
                         getattr(ev, "utc_minute", None), exc)
        self._failing = True
        if self._mode is AdmissionMode.OFF:
            return self._decision
        reason = REASON_POLICY_FAILED.format(exc=type(exc).__name__)
        try:
            now = minute if minute != INVALID_MINUTE else self._last_minute
            self._pairs.clear()
            self._pending_since = None
            if now is not None:
                self._jump_until = now + int(self._stability.hold_s)
                self._jump_reason = reason
            self._settle(now, False, None, reason, immediate=True)
            self._decision = dataclasses.replace(
                self._decision, n_pairs=0, t3_median_ms=None, t3_p95_ms=None,
                t2_median_ms=None, t2_p95_ms=None)
        except Exception:  # noqa: BLE001 -- close whatever else broke
            self._decision = dataclasses.replace(
                self._decision, admitted=False, route=None, reason=reason)
        return self._decision

    def _observe(self, ev: MinuteEvidence) -> AdmissionDecision:
        now = ev.utc_minute
        if (isinstance(now, bool) or not isinstance(now, int)
                or now == INVALID_MINUTE or now < 0):
            return self._decision
        # The host clock stepped back, or a row repeats: nothing new.
        if self._last_minute is not None and now <= self._last_minute:
            return self._decision
        self._last_minute = now

        # A pair against a withheld reference reads as none (GPS-absent
        # test): it judges, teaches and withdraws nothing.
        pair = self._usable(ev.pair)
        if pair is not ev.pair:
            ev = dataclasses.replace(ev, pair=pair)

        # Evidence feeds, in every mode: the shadow record keeps running.
        if ev.phase is not None:
            self._estimator.add(ev.phase)
        if ev.pair is not None:
            self._honesty.add(now, ev.pair, ev.t3_sigma_ms)
        if (self._stability_at is None
                or now - self._stability_at >= STABILITY_RECOMPUTE_S):
            self._stability = self._estimator.stability()
            self._stability_at = now
        stab = self._stability
        hold = int(stab.hold_s)

        jump = self._jump_reason_for(ev)
        if ev.phase is not None:
            self._last_phase = ev.phase

        # The window takes this minute's pair only when it is complete and
        # trustworthy: not a jump, and not a minute T3 has not named.
        complete = (ev.pair is not None and ev.pair.t2_error_ms is not None
                    and _num(ev.pair.t3_error_ms) is not None
                    and _num(ev.pair.t2_error_ms) is not None)
        # The record learns from minutes the policy trusts: a pair, no jump,
        # the second resolved, and not inside a jump's hold.  Witness
        # minutes (T3 beside T6) count.
        if (ev.pair is not None and jump is None
                and not ev.whole_second_unresolved
                and (self._jump_until is None or now >= self._jump_until)):
            self._record.add(now, ev.pair.t3_error_ms, ev.t3_sigma_ms,
                             ev.pair.t2_error_ms, reference=ev.pair.reference,
                             t4_error_ms=ev.pair.t4_error_ms)
        fleet = ev.fleet
        fleet_at = (fleet.utc_minute if isinstance(fleet, FleetCalibration)
                    and fleet.hour_utc == (now // 3600) % 24 else None)
        rs = self._record.sigma_at(now, ev.t3_sigma_ms, fleet_utc_minute=fleet_at)
        t2s = self._record.t2_sigma_at(now)

        if jump is not None:
            self._pairs.clear()
        elif complete and not ev.whole_second_unresolved:
            self._pairs.append(_Pair(now, ev.pair.reference,
                                     float(ev.pair.t3_error_ms),
                                     float(ev.pair.t2_error_ms)))
        while self._pairs and self._pairs[0].minute <= now - WINDOW_MAX_S:
            self._pairs.popleft()

        window = [p for p in self._pairs if p.minute > now - stab.window_s]
        stats = self._stats(window)
        reference = (window[-1].reference if window
                     else (ev.pair.reference if ev.pair is not None else None))

        if jump is not None:
            self._jump_until = now + hold
            self._jump_reason = jump

        mode = self._mode
        if mode is AdmissionMode.OFF:
            self._settle(now, False, None, REASON_OFF, immediate=True)
        elif self._jump_until is not None and now < self._jump_until:
            # The safety rule outranks the test switch: ON waits out the
            # hold too.  The withdrawal names itself for the whole hold.
            self._settle(now, False, None, self._jump_reason, immediate=True)
        elif ev.whole_second_unresolved:
            # Controller ruling: withhold at once, in AUTO and ON alike
            # (conservative: T3 never names the wrong second).  The window
            # stays (no error was seen), but the minute adds no pair and
            # any pending change restarts.
            self._settle(now, False, None, REASON_UNRESOLVED, immediate=True)
        elif mode is AdmissionMode.ON:
            self._settle(now, True, ROUTE_FORCED, REASON_FORCED, immediate=True)
        else:
            self._auto(now, ev, window, stats, reference, stab, rs, t2s)

        if self._jump_until is not None and now >= self._jump_until:
            self._jump_until = None
            self._jump_reason = None

        v4 = self._record.t4_versus_t3(now, ev.t3_sigma_ms, ev.t4_sigma_ms)
        self._settle_t4(now, v4.t3_ahead, hold)

        d = self._decision
        self._decision = dataclasses.replace(
            d, reference=reference, n_pairs=len(window),
            t3_median_ms=stats[0], t3_p95_ms=stats[1],
            t2_median_ms=stats[2], t2_p95_ms=stats[3], stability=stab,
            basis=_BASIS_BY_ROUTE.get(d.route, rs.basis),
            sigma_ms=rs.sigma_ms, stated_sigma_ms=rs.stated_sigma_ms,
            corrected_sigma_ms=rs.corrected_sigma_ms,
            record_hour_utc=rs.hour, record_days=rs.days,
            record_age_s=rs.age_s, record_bias_ms=rs.bias_ms,
            bias_applied=rs.bias_applied,
            bias_correction_ms=rs.bias_correction_ms,
            t2_sigma_ms=t2s, t2_basis=None if t2s is None else "record",
            withheld_references=self._withheld,
            t3_outranks_t4=bool(d.admitted and self._t4_ahead),
            t3_t6_sigma_ms=v4.t3_sigma_ms, t4_sigma_ms=v4.t4_sigma_ms,
            t4_basis=v4.t4_basis, t4_rank_reason=v4.reason)
        return self._decision

    def _settle_t4(self, now: int, want: bool, hold: int) -> None:
        """The T3-against-T4 verdict changes only after the wanted side has
        held for one hold, so an hour's edge cannot flap the labels."""
        if want == self._t4_ahead:
            self._t4_pending_since = None
            return
        if self._t4_pending_since is None:
            self._t4_pending_since = now
        if now - self._t4_pending_since >= hold:
            self._t4_ahead = want
            self._t4_pending_since = None
            logger.log(logging.INFO if self._seeding else logging.WARNING,
                       "T3 %s T4 from utc_minute %s (measured records "
                       "against T6)", "outranks" if want else "yields to", now)

    def _jump_reason_for(self, ev: MinuteEvidence) -> Optional[str]:
        """The withdrawal reason when this minute jumps, else None."""
        if ev.pair is not None:
            err = _num(ev.pair.t3_error_ms)
            if err is not None and abs(err) >= JUMP_MS:
                return REASON_WRONG_SECOND.format(err=abs(err), ref=ev.pair.reference)
        last = self._last_phase
        if (ev.phase is not None and last is not None
                and ev.phase.run_id == last.run_id):
            # Decision: "consecutive" means the last phase point seen in the
            # same run, however many minutes lie between (a gap cannot hide
            # a step).  A run change starts a new phase origin: no jump.
            step = ev.phase.phase_ms - last.phase_ms
            if math.isfinite(step) and abs(step) >= JUMP_MS:
                return REASON_JUMPED.format(step=abs(step))
        return None

    @staticmethod
    def _stats(window):
        if not window:
            return None, None, None, None
        e3 = np.abs(np.array([p.t3 for p in window], float))
        e2 = np.abs(np.array([p.t2 for p in window], float))
        return (float(np.median(e3)), float(np.percentile(e3, 95)),
                float(np.median(e2)), float(np.percentile(e2, 95)))

    def _auto(self, now, ev, window, stats, reference, stab,
              rs: RecordSigma, t2s: Optional[float]):
        need = _need(stab.window_s)
        n = len(window)
        d = self._decision
        # Route 1 judges only while the reference reports this minute: the
        # minute it stops, route 2 takes over (no grace on old pairs).
        if n >= need and ev.pair is not None:
            t3m, t3p, t2m, t2p = stats
            if t3m < t2m and t3p < t2p:
                self._settle(now, True, ROUTE_REFERENCE,
                             REASON_ADMITTED.format(ref=reference),
                             immediate=False)
            else:
                self._settle(now, False, None, REASON_T2_BETTER.format(
                    ref=reference, t3=t3m, t2=t2m, t3p=t3p, t2p=t2p),
                    immediate=False)
            return
        if (ev.pair is not None and ev.pair.t2_error_ms is not None
                and not d.admitted):
            # Start-up deferral (ruling 1): a reference and T2 both report
            # and T3 stands withheld, so the window will speak soon.  T3
            # waits for it rather than for the record.
            self._settle(now, False, None, REASON_FILLING.format(n=n, need=need),
                         immediate=True)
            return
        self._route_two(now, ev, rs, t2s)

    def _route_two(self, now, ev, rs: RecordSigma, t2s: Optional[float]):
        """The record decides (module doc).  Every change waits one hold,
        as route 1's do, so a minute's noise cannot flap admission."""
        h = rs.hour
        if rs.sigma_ms is None:
            self._settle(now, False, None, REASON_NO_SIGMA, immediate=False)
            return
        # Is T2 there at all?  The pair says, when there is one.
        if ev.pair is not None:
            t2_present = ev.pair.t2_error_ms is not None
        else:
            t2_present = ev.t2_sigma_ms is not None
        measured = rs.basis == BASIS_RECORD
        if not t2_present:
            t2_text = "no T2"
        elif not measured:
            # Ruling 3: T3 has no record this hour, so T2 holds, measured
            # or not.
            self._settle(now, False, None, REASON_T2_HOLDS.format(
                h=h, t2="T2 unmeasured" if t2s is None else f"T2 {t2s:.2f} ms"),
                immediate=False)
            return
        elif t2s is not None:
            # Both measured: T3 defers only while T2 measures strictly better.
            if t2s < rs.sigma_ms:
                self._settle(now, False, None, REASON_T2_MEASURED_BETTER.format(
                    h=h, t2=t2s, t3=rs.sigma_ms), immediate=False)
                return
            t2_text = f"T2 {t2s:.2f} ms"
        else:
            # Only T3 measured: T3 must beat T2's stated sigma.
            stated = ev.t2_sigma_ms
            if stated is not None and not (rs.sigma_ms < stated):
                self._settle(now, False, None, REASON_T2_STATES_BETTER.format(
                    h=h, t2=stated, t3=rs.sigma_ms), immediate=False)
                return
            t2_text = ("T2 states no sigma" if stated is None
                       else f"T2 states {stated:.2f} ms")
        if measured:
            route = ROUTE_RECORD
            reason = REASON_RECORD.format(h=h, days=rs.days, age=_age_text(rs.age_s),
                                          s=rs.sigma_ms, t2=t2_text)
        else:
            route = ROUTE_UNCALIBRATED
            reason = REASON_UNCALIBRATED.format(h=h, s=rs.sigma_ms, t2=t2_text)
        self._settle(now, True, route, reason, immediate=False)

    def _settle(self, now: Optional[int], want: bool, route: Optional[str], reason: str,
                *, immediate: bool) -> None:
        d = self._decision
        if want == d.admitted:
            self._pending_since = None
            self._standing_reason = reason
            self._decision = dataclasses.replace(d, route=route, reason=reason)
            return
        hold = int(self._stability.hold_s)
        if not immediate:
            if self._pending_since is None:
                self._pending_since = now
            elapsed = now - self._pending_since
            if elapsed < hold:
                self._decision = dataclasses.replace(
                    d, reason=self._standing_reason
                    + REASON_PENDING.format(s=elapsed, hold=hold))
                return
        self._pending_since = None
        self._standing_reason = reason
        self._decision = dataclasses.replace(
            d, admitted=want, route=route, reason=reason,
            since_utc_minute=now, transitions=d.transitions + 1)
        level = logging.INFO if self._seeding else logging.WARNING
        logger.log(level, "T3 admission %s at utc_minute %s: %s%s",
                   "granted" if want else "withdrawn", now, reason,
                   " (seed replay)" if self._seeding else "")
