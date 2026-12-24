"""BPSK PPS calibrator — matched-filter implementation.

The T6 calibrator.  A textbook signal-processing chain replaced the
per-sample-Δφ heuristic inherited from Scott Newell's wd-record port
(that legacy calibrator, selected by ``use_matched_filter = false``,
retired 2026-09-04 — RESIDUE_AUDIT §3.4):

  1. Single-shot Costas-style carrier phase recovery per batch
     (square-and-halve-angle, low-pass filtered across batches as the
     loop filter — LB-1421 → TS1 → RX-888 are reference-locked through
     a common 27 MHz GPSDO clock chain, so residual carrier offset is
     sub-Hz; a slow loop is plenty).
  2. Boxcar matched filter — y[n] = Σ I_rot[n+1:n+N+1] − Σ I_rot[n−N:n]
     where N = sample_rate/2. For a polarity-flip-once-per-second BPSK
     signal this is the optimal MF: the signal is rectangular within
     each half-second, so a rectangular template maximises SNR. The
     output peaks at each PPS transition with magnitude N·A.
  3. Peak detection via three-point local-max test on |y|.
  4. Parabolic sub-sample interpolation around the peak — Cramér-Rao-
     limited timing precision in the band-limited-step regime.

Avoids the cascade / amplitude-gate / acquisition-vs-tracking state
machinery in the legacy calibrator: the matched filter integrates
noise out coherently rather than relying on tolerance windows around
an evolving reference, so noise-edge classification is unnecessary.

Costas lock-quality gate (Layer A of the TSL3 Costas-drift fix, see
docs/TSL3_COSTAS_DRIFT_2026-05-18.md): the carrier-recovery loop makes
intermittent ~10-15 s phase excursions during which the matched filter
throws strong phantom peaks.  ``_update_costas_lock`` tracks whether the
loop is quiescent; once acquired, edge acceptance is gated on it, so an
excursion makes the calibrator coast on the last-good chain delay (a
brief holdover) instead of re-locking against a phantom.

Recommended radiod channel configuration: ±25 kHz filter at 96 kHz
sample rate. See sweep_bpsk_filter_widths.py for the verification
(σ_t scales as 1/B in the band-limited-step regime; wider is better
up to the receiver / aliasing limit).

Expected timing precision at the recommended config: per-edge raw
σ_t ~30 ns; chrony-combined ~5–10 ns (below LB-1421's PPS jitter
floor, so we end up measuring the GPSDO).

The output dataclass ``PpsCalibrationResult`` lives here; it kept the
shape it had in the legacy module so downstream consumers saw no change.

Requires: numpy
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import List, Optional

import numpy as np

from dataclasses import dataclass

from hf_timestd.core.rtp_domain import RtpUnwrapper


logger = logging.getLogger(__name__)

__all__ = ['BpskPpsCalibratorMF', 'PpsCalibrationResult']


@dataclass
class PpsCalibrationResult:
    """Result from a successful PPS calibration measurement."""
    chain_delay_ns: int        # Measured chain delay (nanoseconds)
    chain_delay_samples: float # Measured chain delay (fractional samples)
    pps_ok: int                # Cumulative valid edge count
    pps_noise: int             # Cumulative noise/rejected edge count
    pps_consecutive: int       # Current consecutive valid edge streak
    locked: bool               # True when consecutive >= lock threshold


# Costas lock-quality detector — Layer A of the TSL3 Costas-drift fix
# (see docs/TSL3_COSTAS_DRIFT_2026-05-18.md).  The LB-1421 → TS1 → RX-888
# chain shares one GPSDO, so the residual carrier offset is sub-Hz and a
# healthy Costas phase is near-stationary; any *sustained* phase motion
# is a carrier-recovery excursion, during which the matched filter throws
# phantom peaks that can corrupt the PPS lock.
#
# Thresholds are derived from the 2026-05-08 debug capture
# (/var/lib/timestd/debug/bpsk_mf_capture.npz, 3287 batches, one
# excursion): in normal operation the per-batch |Δφ| EMA is ≪1e-3 rad and
# φ tracks its EMA to ~1e-4 rad; through the excursion the |Δφ| EMA sat at
# ~0.012-0.015 rad and φ swung >5 rad off.  The two regimes are separated
# by 5-10×, so the exact values are not critical — a sweep across them all
# reproduced the same clean separation.  They are physically motivated
# (sub-Hz carrier ⇒ stationary phase), not operator knobs, so they are
# module constants rather than config; Layer B may revisit them.
# The φ-EMA tracks legitimate sub-Hz drift but is frozen while the loop
# is in motion, so it cannot chase φ into an excursion (see
# _update_costas_lock).
COSTAS_TAU_PHASE_EMA_S = 10.0   # φ-EMA time constant (s).
COSTAS_TAU_DPHASE_EMA_S = 0.5   # |Δφ|-EMA time constant (s).
# 2026-05-21: raised from 0.004 → 0.008 → 0.020 in two passes.
#
# The original 0.004 was set against a single observed excursion that
# sat at 0.012-0.015, giving 3-4× separation from the real-event band.
# Later bee1 runs found the carrier-recovery loop's steady-state |Δφ|
# EMA had drifted into 0.005-0.009 — well below any real excursion
# but enough to repeatedly trip the gate.  An intermediate 0.008
# step cut the false-positive rate but the regime kept climbing into
# 0.008-0.009 and the gate flapped again within minutes.
#
# 2026-05-21 (fourth pass) raised to 0.050.  Even 0.030 was tripping —
# observed peaks reached 0.0309 within minutes of deploy.  The
# dphase test is now essentially a *redundant* detector since real
# excursions are reliably caught by the BAND test (they swing |φ| > 5
# rad, far above any sane band threshold).  0.050 means the dphase
# test only fires on truly aggressive loop motion (faster than any
# observed steady-state regime) while otherwise staying out of the way.
COSTAS_DPHASE_MAX_RAD = 0.050   # |Δφ| EMA above this ⇒ loop in motion.
# 2026-05-21 (second pass) raised 1.0 → 2.0.  Steady-state |φ - φ_EMA|
# observed at 1.02 — just over the previous threshold.  Real excursions
# per the original characterisation swing |φ| > 5 rad — 2.5× above the
# new threshold, so we still catch them reliably.  Chain_delay during
# every borderline band trip has stayed stable to ±100 ns, confirming
# that what the gate is rejecting is NOT a measurement-quality event.
# This is the primary detector for real excursions; tune it conservatively.
COSTAS_PHASE_BAND_RAD = 2.0     # |φ − φ_EMA| above this ⇒ φ wandered off.
COSTAS_RELOCK_S = 0.5           # φ quiescent this long (s) before re-lock.


# Genuine chain-delay step detection — TSL3 displaced-reference fix
# (see docs/TSL3_COSTAS_DRIFT_2026-05-18.md).  Once acquired, an
# off-position edge is treated as a phantom and held inert; the lock is
# never moved by a transient.  A *real* chain-delay step (an RF/DSP
# change — a cable, a radiod filter reconfig) is rare and moves the true
# edge to a new fixed sample-of-second; it is distinguished from a
# phantom burst purely by persistence.  Only after this many consecutive
# off-position edges all agree on one new position does the calibrator
# re-home its lock.  At 1 PPS this is ~60 s — comfortably longer than the
# ~10-15 s Costas excursions, so excursion phantoms can never be mistaken
# for a step.
STEP_CONFIRM_EDGES = 60
# A step is SUSPECTED long before it is confirmed.  Five off-position edges
# a second apart, agreeing on one new position with no edge at the old one,
# cannot be a phantom burst (an accepted on-position edge clears the run);
# they mean the counter moved under the lock — samples were lost or added.
# The lock is held until the step is confirmed, but the anchor it carries
# must not be vouched for meanwhile (B4 2026-11-10: a VM snapshot cost
# radiod ~116 ms of samples and T6 published the stale anchor ~110 s).
STEP_SUSPECT_EDGES = 5


class BpskPpsCalibratorMF:
    """Matched-filter BPSK PPS calibrator.

    Parameters
    ----------
    sample_rate : int
        Sample rate of the BPSK IQ channel (Hz).
    consecutive_required : int
        Number of consecutive valid edges required before declaring
        lock. Default 10 matches the legacy calibrator.
    edge_tolerance_samples : int
        Maximum deviation (samples) of a detected edge from the
        previous edge's position within the second. Default 10.
    costas_loop_bw_hz : float
        Loop bandwidth of the carrier-phase tracking filter, in Hz.
        Default 1.0 — slow because the GPSDO topology means residual
        offset is sub-Hz; setting this too high lets noise into the
        phase estimate.
    """

    def __init__(
        self,
        sample_rate: int,
        consecutive_required: int = 10,
        edge_tolerance_samples: int = 10,
        costas_loop_bw_hz: float = 3.0,
        debug_dump_path: Optional[str] = None,
        debug_dump_seconds: float = 60.0,
        debug_dump_subthreshold_factor: float = 0.2,
        phase_log_period_batches: int = 0,
        use_magnitude_correlation: bool = False,
        fold_seconds: int = 60,
        fold_min_snr: float = 12.0,
    ):
        """
        Args:
            fold_seconds: coherent fold length for the COARSE stage, in
                seconds; 0 disables it.  The per-edge detector integrates
                one half-second per edge and falls off a stochastic lock
                cliff near 58 dB-Hz (2026-08-28); AC0G-B4's pilot sits at
                48-57 dB-Hz after dark and the detector floods with noise
                edges.  Folding the matched-filter output modulo the sample
                rate over K seconds, sign-alternated per second, gains
                10*log10(K) dB (17.8 dB at K = 60).  A fold whose triangle
                stands ``fold_min_snr`` above its residual grants the same
                lock a run of ``consecutive_required`` edges would.
            fold_min_snr: apex amplitude over residual sigma a fold must
                reach to count.  Pure noise folds to ~4-5 sigma, but live
                noise folds have reached 8.3 (UACNJ 2026-11-04, a false
                lock at 494 ms), 8.4 and 11.8 (K3LR); the weakest real
                fold on a healthy station read 44 (ND).  12 sits above
                the noise seen and well below the signal.
            use_magnitude_correlation: If True, peak-pick on |MF(s_rot)|
                (complex matched filter, take magnitude) instead of
                MF(Re(s_rot)) (legacy).  Costas is still used to remove
                residual carrier *frequency* — without that derotation
                a sub-Hz offset accumulates >N·ω·Δt phase rotation over
                the N=SR/2 boxcar window and the sums cancel toward
                zero; a 2026-05-22 deploy that tried to drop Costas
                entirely walked chain_delay to a 185 ms sidelobe within
                seconds.  What we DO drop is the costas_locked GATE —
                |MF(s_rot)| is rotation-invariant to any small residual
                phase error θ (|e^(jθ)|=1), so we no longer need to
                refuse edges during brief Costas excursions.  This
                eliminates the per-restart chain_delay disambiguation
                drift inherent to the Re(s_rot) path's amplitude
                dependence on θ.  See docs/HF-PPS-CHRONY-TUNING.md §5.2.
        """
        if sample_rate < 8000:
            raise ValueError(
                f"sample_rate must be ≥ 8000 Hz "
                f"(MF needs SR/2 ≥ 4000 samples per half-second); "
                f"got {sample_rate}"
            )
        self.sample_rate = int(sample_rate)
        self.consecutive_required = int(consecutive_required)
        self.edge_tolerance_samples = int(edge_tolerance_samples)
        self._N = self.sample_rate // 2

        # Costas state. Loop coefficient α = 1 - exp(-2π·BW·dt), where
        # dt is per-batch; we don't know the batch size until the
        # first call, so α is pinned lazily there.
        self._costas_loop_bw_hz = float(costas_loop_bw_hz)
        self._phase: float = 0.0
        self._phase_initialized = False
        self._alpha: Optional[float] = None
        # Unwrapped raw-phase accumulator — for Wiener-tuning analysis.
        # Each batch accumulates the full per-batch ``delta`` (the
        # π-wrapped raw phase error) instead of the α-scaled loop
        # increment.  Differentiating ``_phi_raw_unwrapped`` over time
        # yields the *input* phase-noise rate spectrum the Costas loop
        # sees — independent of the loop's own filtering — which is
        # what a proper Wiener bandwidth derivation needs.  Logged in
        # phase_log so a high-rate capture can compute the input PSD
        # offline.  See ``docs/TSL3_COSTAS_DRIFT_2026-05-18.md`` "Layer
        # B" for the rationale.
        self._phi_raw_unwrapped: float = 0.0

        # Costas lock-quality state (Layer A TSL3 fix — see
        # _update_costas_lock and the COSTAS_* module constants).  The
        # EMA coefficients and the relock-debounce length are pinned
        # lazily alongside _alpha (they depend on the per-batch dt).
        # _phase_ema is the band reference; it is frozen whenever the
        # loop is in motion so it cannot chase phase into an excursion.
        self._costas_phase_ema_alpha: Optional[float] = None
        self._costas_dphase_ema_alpha: Optional[float] = None
        self._costas_relock_batches: Optional[int] = None
        self._phase_ema: Optional[float] = None
        self._dphase_ema: float = 0.0
        self._costas_locked: bool = False
        self._costas_relock_counter: int = 0

        self._use_magnitude_correlation = bool(use_magnitude_correlation)

        # Real-path window (Costas-rotated real signal): a prefix sum and
        # its RTPs, kept by _win_append.  Used when
        # use_magnitude_correlation == False.
        # Complex-path z buffer (raw IQ).  Used when
        # use_magnitude_correlation == True; lets the MF integrate the
        # COMPLEX signal so the polarity-flip energy is preserved
        # regardless of where Costas thinks the phase is.
        self._z_buf = np.zeros(0, dtype=np.complex64)
        self._rtp_buf = np.zeros(0, dtype=np.int64)
        self._win_ready = False

        self._last_edge_rtp: Optional[int] = None
        self._last_y_tail = np.zeros(0, dtype=np.float64)
        self._last_rtp_tail = np.zeros(0, dtype=np.int64)

        # Adaptive peak-height tracker — bootstrapped from the largest
        # |y| in the first y-eligible batch and updated thereafter
        # toward observed peaks. Threshold = 0.5 × _peak_running.
        # Median-based thresholds don't work here: a clean triangular-
        # wave MF output has median ≈ half-peak (the median is on the
        # ramp, not in noise), so 3×median > peak. Real noisy data
        # happens to make median-based work because the noise dominates
        # the median, but the synthetic case breaks it.
        self._peak_running: Optional[float] = None
        # Coarse coherent fold (see fold_seconds in the docstring).
        self.fold_seconds = int(fold_seconds)
        self.fold_min_snr = float(fold_min_snr)
        self.fold_locks = 0
        self.fold_evaluations = 0
        self.fold_last_snr: Optional[float] = None
        self._fold_acc = np.zeros(self.sample_rate, dtype=np.float64)
        self._fold_cnt = np.zeros(self.sample_rate, dtype=np.int32)
        self._fold_first_rtp: Optional[int] = None
        self._fold_last_rtp: Optional[int] = None
        self._fold_step_estimate: Optional[float] = None
        # The fold's edge estimate in force (samples mod SR).  While set, it
        # is the reference the per-edge detector measures against and the
        # chain delay it publishes; a single noisy edge no longer re-bases
        # either (the reference used to random-walk edge by edge).
        self._fold_ref: Optional[float] = None

        self.pps_ok: int = 0
        self.pps_noise: int = 0
        # Off-position edges seen while acquired (phantoms — see
        # _detect_and_record_peaks).  Diagnostic only: a phantom is inert,
        # it does not touch the lock.
        self.pps_phantom: int = 0
        self.pps_consecutive: int = 0
        # ACQUIRING (False): every detected edge walks ``_last_edge_rtp``
        # so the bootstrap converges on whatever offset it can find
        # consistently.  TRACKING (True — set once ``pps_consecutive``
        # first reaches ``consecutive_required``, never cleared without
        # ``reset()``): the true PPS edge is GPSDO-pinned to a fixed
        # sample-of-second, so an edge more than ``edge_tolerance_samples``
        # off is a phantom and is held inert (it cannot reset the lock or
        # move the reference).  Only a persistent run of off-position
        # edges — a genuine chain-delay step — re-homes the lock; see
        # ``_note_step_candidate`` and ``STEP_CONFIRM_EDGES``.
        self._acquired: bool = False
        self._chain_delay_samples: Optional[float] = None
        # Genuine-step candidate tracker (TSL3 displaced-reference fix):
        # the RTP of the most recent off-position edge and how many
        # consecutive off-position edges have agreed on that position.
        self._step_candidate_rtp: Optional[int] = None
        self._step_candidate_count: int = 0
        # Confirmed re-homes since construction, and when the latest
        # happened (time.monotonic()).  The offset judge reads them as
        # a T6 health signal; a re-home moves the chain delay.
        self.rehome_count: int = 0
        self.last_rehome_mono: Optional[float] = None
        # One continuous counter domain (see rtp_domain).  Deliberately
        # NOT cleared by reset(): a re-lock after reset must land in
        # the same domain as the lock it replaces, and the fine stage
        # watching the same stream must agree on the epoch — the 2^32
        # seam otherwise shifts every mod-SR phase by 2^32 % SR
        # (23,296 samples = 242.667 ms at 96 kHz) once per ~12.4 h,
        # which is what wedged T6 on AC0G-B4 2026-08-23/24.
        self._rtp_unwrapper = RtpUnwrapper()

        # Diagnostic capture (opt-in via TOML).  When enabled, records
        # the matched-filter output ``y`` and every sub/above-threshold
        # peak the detector finds, then dumps a single NPZ when the
        # capture window closes.  Used to diagnose why the calibrator
        # sometimes re-locks against a candidate ~60 samples (= 2 ×
        # edge_tolerance_samples at 96 kHz) away from the original PPS
        # edge — the cluster pattern visible in production logs hints
        # at a deterministic phantom peak whose source we don't yet
        # know (Costas π-flip, MF sidelobe, multipath, dual-source).
        # Captured fields per batch: y_full slice, rtp_at_y slice, the
        # Costas phase, and a wall-clock timestamp.  Per peak: rtp,
        # |y|, sign, threshold, peak_running, accept/reject reason.
        self._debug_path: Optional[Path] = (
            Path(debug_dump_path) if debug_dump_path else None
        )
        self._debug_dump_seconds: float = float(debug_dump_seconds)
        self._debug_subthreshold_factor: float = float(
            debug_dump_subthreshold_factor
        )
        self._debug_started_wall: Optional[float] = None
        self._debug_done: bool = False
        self._debug_y_chunks: List[np.ndarray] = []
        self._debug_rtp_chunks: List[np.ndarray] = []
        self._debug_phase_per_batch: List[float] = []
        self._debug_batch_wall: List[float] = []
        # Each peak record: (batch_idx, peak_rtp, peak_rtp_frac, ay,
        # threshold, peak_running, sign_y, classification, gap_to_last,
        # offset_d, last_edge_rtp_at_eval).
        # classification: 0=accepted, 1=rejected_offset, 2=skip_short_gap,
        # 3=below_threshold (sub-threshold debug capture only),
        # 4=costas_unlocked (peak seen while the Costas-lock gate was
        # coasting — no lock state was touched).
        self._debug_peaks: List[tuple] = []

        # Periodic Costas-phase log emit (Phase 1 of the 2026-05-08
        # Costas-drift investigation).  When non-zero, every Nth batch
        # the calibrator emits a one-line ``logger.info`` with the
        # current Costas phase, peak_running, pps state, and batch_max
        # |y| so that a 24+ hour journal can be parsed offline to look
        # for periodicity, time-of-day correlation, or coupling to
        # other system events around the ~13-second phase excursions
        # seen in the diagnostic dump.
        self._phase_log_period_batches: int = int(phase_log_period_batches)
        self._phase_log_counter: int = 0
        self._phase_log_last_pps_noise: int = 0
        self._phase_log_last_pps_ok: int = 0

    @property
    def locked(self) -> bool:
        return self.pps_consecutive >= self.consecutive_required

    @property
    def costas_locked(self) -> bool:
        """True when the Costas carrier-recovery loop is quiescent — phase
        near-stationary and within band of its slow EMA.  False during a
        carrier-recovery excursion (see ``_update_costas_lock``).  Once
        ``_acquired``, edge acceptance is gated on this so an excursion
        coasts on the last-good chain delay (Layer A TSL3 fix)."""
        return self._costas_locked

    def reset(self) -> None:
        self._phase = 0.0
        self._phase_initialized = False
        self._phi_raw_unwrapped = 0.0
        self._phase_ema = None
        self._dphase_ema = 0.0
        self._costas_locked = False
        self._costas_relock_counter = 0
        self._z_buf = np.zeros(0, dtype=np.complex64)
        self._rtp_buf = np.zeros(0, dtype=np.int64)
        self._win_ready = False
        self._last_edge_rtp = None
        self._last_y_tail = np.zeros(0, dtype=np.float64)
        self._last_rtp_tail = np.zeros(0, dtype=np.int64)
        self._peak_running = None
        self._fold_reset_window()
        self._fold_step_estimate = None
        self._fold_ref = None
        self.fold_last_snr = None
        self.pps_ok = 0
        self.pps_noise = 0
        self.pps_phantom = 0
        self.pps_consecutive = 0
        self._acquired = False
        self._chain_delay_samples = None
        self._step_candidate_rtp = None
        self._step_candidate_count = 0
        self._phase_log_counter = 0
        self._phase_log_last_pps_noise = 0
        self._phase_log_last_pps_ok = 0

    def _win_reset(self, cap: int = 0) -> None:
        """Allocate the real-path window stores, empty.

        The window holds the prefix sum of the Costas-rotated real signal,
        _win_P[p0 + i] = sum of the window's first i samples (plus a base),
        and each sample's RTP in _win_R.  Room for at least 4N + 64 Ki
        samples, so compaction runs about once per 64 Ki samples.
        """
        cap = max(cap, 4 * self._N + 65536)
        self._win_P = np.zeros(cap + 1, dtype=np.float64)
        self._win_R = np.zeros(cap, dtype=np.int64)
        self._win_p0 = 0   # store index of the window's first prefix entry
        self._win_n = 0    # samples in the window (prefix entries: n + 1)
        self._win_ready = True

    def _win_append(self, I_batch: np.ndarray, rtp_batch: np.ndarray) -> None:
        """Append one batch to the window: O(batch).

        The matched filter used to re-sum the whole 2N + B window for B new
        outputs (N = half a second): 56x the needed work at 96 kHz in
        1740-sample batches, plus two 2N-sample copies per batch.  Now the
        prefix sum carries across batches.  When the store fills, the
        window moves to the front and its prefix rebases to zero, which
        also bounds the prefix's magnitude and so its rounding.
        ``_rtp_buf`` stays a view of the window's RTPs; core_recorder_v2
        reads ``_rtp_buf[-1]``.
        """
        if not self._win_ready:
            self._win_reset()
        B = len(I_batch)
        p0, n = self._win_p0, self._win_n
        if p0 + n + B + 1 > len(self._win_P):
            # Compact to the front and rebase the prefix to zero, which
            # also bounds its magnitude (and so its rounding).
            P_keep = self._win_P[p0:p0 + n + 1] - self._win_P[p0]
            R_keep = self._win_R[p0:p0 + n].copy()
            if n + B + 1 > len(self._win_P):
                self._win_reset(2 * (n + B))
            self._win_P[:n + 1] = P_keep
            self._win_R[:n] = R_keep
            self._win_p0 = p0 = 0
            self._win_n = n
        end = p0 + n
        c = np.cumsum(I_batch, dtype=np.float64)
        c += self._win_P[end]
        self._win_P[end + 1:end + 1 + B] = c
        self._win_R[end:end + B] = rtp_batch
        self._win_n = n + B
        self._rtp_buf = self._win_R[p0:p0 + self._win_n]

    def process_samples(
        self, iq_samples: np.ndarray, rtp_timestamp: int,
    ) -> Optional[PpsCalibrationResult]:
        if len(iq_samples) == 0:
            return None
        # Enter the continuous counter domain immediately: everything
        # below (edge tracking, chain-delay phase, the buffers) does
        # mod-SR arithmetic that breaks at the 32-bit wrap otherwise.
        rtp_timestamp = self._rtp_unwrapper.unwrap(rtp_timestamp)
        s = iq_samples.astype(np.complex64)
        batch_size = len(s)

        # ---- #7: batch-labelling audit ----
        # Below, every sample is labelled
        #     rtp_batch = arange(batch_size) + rtp_timestamp
        # which ASSUMES each batch is contiguous with the previous one and
        # that rtp_timestamp names its first sample.  Every downstream
        # timestamp -- the MF peak, chain_delay, the chrony SHM reference
        # time -- inherits that assumption.  Measure it instead: the
        # expected first-sample RTP is (previous declared + previous
        # length).  A non-zero discrepancy is a genuine stream gap or a
        # labelling error, and cumulative_drift is the quantity that would
        # show up downstream as a chain-delay step.
        #
        # Motivation (AC0G-B4 2026-08-08): captured MF dumps show batches
        # arriving at 1740/1800 samples rather than the nominal 1920, and
        # 1200 RTP discontinuities of -59/+61 samples per 120 s -- the two
        # batch sizes differ by exactly 60.  Meanwhile the calibrator
        # adopted a chain-delay step of exactly 7680 samples (80.000 ms =
        # 4 radiod blocks).  This audit tests whether the labelling drifts.
        try:
            _decl = int(rtp_timestamp) & 0xFFFFFFFF
            _exp = getattr(self, '_lbl_expected_rtp', None)
            _sizes = getattr(self, '_lbl_sizes', None)
            if _sizes is None:
                _sizes = self._lbl_sizes = {}
            _sizes[batch_size] = _sizes.get(batch_size, 0) + 1
            if _exp is not None:
                _d = (_decl - _exp) & 0xFFFFFFFF
                if _d >= (1 << 31):
                    _d -= (1 << 32)
                self._lbl_batches = getattr(self, '_lbl_batches', 0) + 1
                _hist = getattr(self, '_lbl_hist', None)
                if _hist is None:
                    _hist = self._lbl_hist = {}
                if _d:
                    self._lbl_mismatch = getattr(self, '_lbl_mismatch', 0) + 1
                    self._lbl_drift = getattr(self, '_lbl_drift', 0) + _d
                    _hist[_d] = _hist.get(_d, 0) + 1
                _now = time.monotonic()
                if (_now - getattr(self, '_lbl_last_log', 0.0)) > 60.0:
                    self._lbl_last_log = _now
                    _drift = getattr(self, '_lbl_drift', 0)
                    _mm = getattr(self, '_lbl_mismatch', 0)
                    _nb = max(self._lbl_batches, 1)
                    logger.warning(
                        "T6 LABEL AUDIT: batches=%d mismatched=%d (%.2f%%) "
                        "cumulative_drift=%+d samples (%+.3f ms) | "
                        "discrepancies=%s | batch_sizes=%s",
                        self._lbl_batches, _mm, 100.0 * _mm / _nb,
                        _drift, _drift / self.sample_rate * 1e3,
                        sorted(_hist.items(), key=lambda kv: -kv[1])[:5],
                        sorted(_sizes.items(), key=lambda kv: -kv[1])[:5],
                    )
            self._lbl_expected_rtp = (_decl + batch_size) & 0xFFFFFFFF
        except Exception:
            pass
        # ---- end batch-labelling audit ----

        if self._alpha is None:
            dt = batch_size / self.sample_rate
            self._alpha = float(
                1.0 - np.exp(-2.0 * np.pi * self._costas_loop_bw_hz * dt)
            )
            # Costas lock-quality coefficients — pinned here because they
            # depend on the per-batch dt, exactly like _alpha.
            self._costas_phase_ema_alpha = float(
                1.0 - np.exp(-dt / COSTAS_TAU_PHASE_EMA_S)
            )
            self._costas_dphase_ema_alpha = float(
                1.0 - np.exp(-dt / COSTAS_TAU_DPHASE_EMA_S)
            )
            self._costas_relock_batches = max(
                1, int(np.ceil(COSTAS_RELOCK_S / dt))
            )

        # Costas: square + halve-angle gives carrier phase modulo π.
        sq_mean = np.mean(s.astype(np.complex128) ** 2)
        phi_estimate = float(0.5 * np.angle(sq_mean))
        if not self._phase_initialized:
            self._phase = phi_estimate
            self._phi_raw_unwrapped = phi_estimate
            self._phase_initialized = True
            phase_increment = 0.0
            delta = 0.0
        else:
            # Wrap delta to [-π/2, π/2) — the squaring leaves a π
            # ambiguity, so phi_estimate may flip by π between batches
            # if the BPSK polarity at the batch boundary differs.
            delta = ((phi_estimate - self._phase) + np.pi / 2) % np.pi - np.pi / 2
            phase_increment = self._alpha * delta
            self._phase += phase_increment
            # Unwrapped raw phase: same wrap-correction (π-ambiguity
            # removal) as the loop's ``delta`` — but accumulated WITHOUT
            # the α attenuation.  Diff of this is the raw input phase
            # rate per batch.
            self._phi_raw_unwrapped += delta

        # Costas lock-quality update (Layer A TSL3 fix).  Runs every
        # batch — including the buffer-fill phase — so the detector is
        # warm by the time edge acceptance starts gating on it.
        self._update_costas_lock(phase_increment)

        rtp_batch = (np.arange(batch_size, dtype=np.int64)
                     + np.int64(rtp_timestamp))
        if self._use_magnitude_correlation:
            self._rtp_buf = np.concatenate([self._rtp_buf, rtp_batch])
            # MAGNITUDE-CORRELATION PATH.  Keep the Costas rotation
            # (needed to remove residual carrier *frequency* so the
            # half-second boxcar integrates coherently — without it,
            # any sub-Hz offset accumulates >N·ω·Δt phase rotation
            # over N=SR/2 samples, the sums cancel toward zero, and a
            # carrier-induced sidelobe wins peak-pick at the wrong
            # position — observed live 2026-05-22 01:48 UTC: chain_delay
            # walked to a sidelobe 185 ms off true).  Drop only the
            # final ``Re()`` projection and the costas_locked gate:
            # |MF(s_rot)| is rotation-invariant to any small residual
            # phase error θ — |e^(jθ)| = 1 — so it stays robust through
            # Costas excursions without gating edges.  This is the
            # narrow fix to the Re-path's failure modes (per-restart
            # chain_delay disambiguation drift, threshold treadmill)
            # while keeping Costas's actual essential job (frequency
            # tracking).
            s_rot = s * np.exp(-1j * self._phase)
            self._z_buf = np.concatenate(
                [self._z_buf, s_rot.astype(np.complex64)]
            )
            if len(self._z_buf) < 2 * self._N + 1:
                return self._maybe_result()
            N = self._N
            csum = np.concatenate(
                ([0.0 + 0.0j], np.cumsum(self._z_buf, dtype=np.complex128))
            )
            idx = np.arange(N, len(self._z_buf) - N)
            y_complex = ((csum[idx + N + 1] - csum[idx + 1])
                         - (csum[idx] - csum[idx - N]))
            # Take magnitude: preserves all signal energy regardless of
            # residual phase, downstream code already operates on |y|.
            y = np.abs(y_complex).astype(np.float64)
            rtp_at_y = self._rtp_buf[idx]
        else:
            # REAL-PATH (legacy) — Costas rotates s into the frame
            # where the signal is real, then MF on Re(s_rot).
            s_rot = s * np.exp(-1j * self._phase)
            I_batch = s_rot.real.astype(np.float32)
            self._win_append(I_batch, rtp_batch)
            W = self._win_n
            if W < 2 * self._N + 1:
                return self._maybe_result()

            # MF: y[i] = sum(buf[i+1:i+N+1]) - sum(buf[i-N:i]), from a
            # prefix sum carried across batches: O(batch) per batch.
            N = self._N
            p0 = self._win_p0
            P = self._win_P[p0:p0 + W + 1]
            y = ((P[2 * N + 1:W + 1] - P[N + 1:W - N + 1])
                 - (P[N:W - N] - P[0:W - 2 * N]))
            rtp_at_y = self._win_R[p0 + N:p0 + W - N].copy()

        # Splice carryover from previous batch so peaks straddling the
        # boundary aren't lost (three-point peak detection needs 1
        # sample on each side of the candidate).
        if len(self._last_y_tail) > 0:
            y_full = np.concatenate([self._last_y_tail, y])
            rtp_full = np.concatenate([self._last_rtp_tail, rtp_at_y])
        else:
            y_full = y
            rtp_full = rtp_at_y

        # Diagnostic capture: snapshot the per-batch y / rtp / phase
        # before peak detection (so the captured signal is exactly what
        # the detector saw).  Per-batch y has no overlap with previous
        # batches; the analyzer can simply concatenate by batch order.
        if (self._debug_path is not None
                and not self._debug_done
                and len(y) > 0):
            now = time.time()
            if self._debug_started_wall is None:
                self._debug_started_wall = now
                logger.info(
                    f"BPSK MF debug capture started: path={self._debug_path}, "
                    f"window={self._debug_dump_seconds:.1f}s, "
                    f"subthreshold_factor={self._debug_subthreshold_factor}"
                )
            self._debug_y_chunks.append(y.copy())
            self._debug_rtp_chunks.append(rtp_at_y.copy())
            self._debug_phase_per_batch.append(float(self._phase))
            self._debug_batch_wall.append(now)
            if (now - self._debug_started_wall) >= self._debug_dump_seconds:
                self._flush_debug()

        self._fold_accumulate(y, rtp_at_y)
        if len(y_full) >= 3:
            self._detect_and_record_peaks(y_full, rtp_full)

        # Carry over the trailing 2 samples for next call.
        if len(y) >= 2:
            self._last_y_tail = y[-2:].copy()
            self._last_rtp_tail = rtp_at_y[-2:].copy()

        # Slide buffer: keep last 2*N samples for next batch.
        if self._use_magnitude_correlation:
            self._z_buf = self._z_buf[-2 * N:]
            self._rtp_buf = self._rtp_buf[-2 * N:]
        else:
            # Keep the last 2N samples: advance the window start.
            self._win_p0 += self._win_n - 2 * N
            self._win_n = 2 * N
            self._rtp_buf = self._win_R[self._win_p0:self._win_p0 + self._win_n]

        # Periodic phase log (Phase 1 of Costas-drift investigation).
        # Emitted at the end of process_samples so peak_running and
        # pps counters reflect any peaks detected this batch.
        if self._phase_log_period_batches > 0:
            self._phase_log_counter += 1
            if self._phase_log_counter >= self._phase_log_period_batches:
                self._phase_log_counter = 0
                d_noise = self.pps_noise - self._phase_log_last_pps_noise
                d_ok = self.pps_ok - self._phase_log_last_pps_ok
                self._phase_log_last_pps_noise = self.pps_noise
                self._phase_log_last_pps_ok = self.pps_ok
                batch_max_y = float(np.max(np.abs(y))) if len(y) > 0 else 0.0
                logger.info(
                    f"T6 MF phase_log: phase_rad={self._phase:+.4f} "
                    f"phase_deg={self._phase * 180.0 / np.pi:+.2f} "
                    f"phi_raw={self._phi_raw_unwrapped:+.4f} "
                    f"peak_running={self._peak_running or 0:.2f} "
                    f"batch_max_y={batch_max_y:.2f} "
                    f"pps_consec={self.pps_consecutive} "
                    f"acquired={int(self._acquired)} "
                    f"costas_locked={int(self._costas_locked)} "
                    f"dphase_ema={self._dphase_ema:.5f} "
                    f"pps_phantom={self.pps_phantom} "
                    f"step_cand={self._step_candidate_count} "
                    f"d_ok={d_ok} d_noise={d_noise} "
                    f"chain_delay_ns={self._chain_delay_samples * 1e9 / self.sample_rate if self._chain_delay_samples else 0:.0f}"
                )

        return self._maybe_result()

    def _update_costas_lock(self, phase_increment: float) -> None:
        """Update the Costas lock-quality state from this batch's realised
        phase increment, and log any locked⇄unlocked transition.

        Two tests (see the COSTAS_* module constants and
        docs/TSL3_COSTAS_DRIFT_2026-05-18.md):

          motion — the |Δφ| EMA stays below ``COSTAS_DPHASE_MAX_RAD``.  A
            healthy loop barely moves (sub-Hz carrier); an excursion
            slews it.
          band   — φ stays within ``COSTAS_PHASE_BAND_RAD`` of
            ``_phase_ema``, a slow EMA of φ that is *frozen whenever the
            motion test fails*, so it cannot follow φ into an excursion
            and silently re-validate a wandered phase.

        ``_costas_locked`` is motion ∧ band, with a ``COSTAS_RELOCK_S``
        debounce on the unlocked→locked edge so edge acceptance only
        resumes once φ is fully settled.  Unlock is immediate — it is the
        protective direction.
        """
        self._dphase_ema += self._costas_dphase_ema_alpha * (
            abs(phase_increment) - self._dphase_ema
        )
        motion_ok = self._dphase_ema <= COSTAS_DPHASE_MAX_RAD

        # Band reference: track φ only while the loop is quiescent, so an
        # excursion cannot drag _phase_ema along with it.
        if self._phase_ema is None:
            self._phase_ema = self._phase
        elif motion_ok:
            self._phase_ema += self._costas_phase_ema_alpha * (
                self._phase - self._phase_ema
            )
        band_ok = abs(self._phase - self._phase_ema) <= COSTAS_PHASE_BAND_RAD

        quiescent = motion_ok and band_ok
        was_locked = self._costas_locked
        if self._costas_locked:
            if not quiescent:
                self._costas_locked = False
                self._costas_relock_counter = 0
        elif quiescent:
            self._costas_relock_counter += 1
            if self._costas_relock_counter >= self._costas_relock_batches:
                self._costas_locked = True
        else:
            self._costas_relock_counter = 0

        if was_locked and not self._costas_locked:
            logger.warning(
                "T6 Costas UNLOCKED (carrier-recovery excursion): "
                f"phase_rad={self._phase:+.4f} "
                f"dphase_ema={self._dphase_ema:.5f} "
                f"phase_ema={self._phase_ema:+.4f} "
                f"acquired={int(self._acquired)} — edge acceptance gated, "
                "coasting on last-good chain delay"
            )
        elif not was_locked and self._costas_locked:
            logger.info(
                f"T6 Costas re-locked: phase_rad={self._phase:+.4f} "
                f"dphase_ema={self._dphase_ema:.5f} — edge acceptance resumed"
            )

    @property
    def step_suspected(self) -> bool:
        """Evidence that the input counter moved under the lock in force.

        True while a coarse fold places the edge away from the lock and no
        agreeing fold has yet confirmed it, or while at least
        ``STEP_SUSPECT_EDGES`` consecutive off-position edges agree on one new
        position.  The lock itself still waits for confirmation; this says
        only that the anchor built on it can no longer be trusted.
        """
        return bool(self._acquired and (
            self._fold_step_estimate is not None
            or self._step_candidate_count >= STEP_SUSPECT_EDGES))

    def _note_step_candidate(self, edge_rtp_int: int) -> bool:
        """Track a run of off-position edges to tell a genuine chain-delay
        step from a transient phantom burst (TSL3 displaced-reference fix).

        Each off-position edge seen while acquired is fed here.  If it
        agrees (within ``edge_tolerance_samples``) with the running
        candidate's within-second position, the run extends; otherwise
        the run restarts at this edge.  Returns ``True`` once the run
        reaches ``STEP_CONFIRM_EDGES`` — the caller then re-homes the lock
        to the new position.  An accepted on-position edge clears the
        candidate (done by the caller), so a phantom burst — which is
        interleaved with real edges — can never reach the threshold; only
        a true step, where the old edge is simply gone, can.
        """
        if self._step_candidate_rtp is not None:
            # Only edges a second apart can make a run.  A phantom never
            # walks _last_edge_rtp, so the short-gap test stops guarding
            # once 0.99 s pass without an accepted edge; every ripple peak
            # on the flat apex then lands here, a few samples from the
            # last.  Counted, sixty of them confirmed a "step" inside one
            # window (UACNJ 2026-11-03: a re-home every 1.8 s).
            gap = (edge_rtp_int - self._step_candidate_rtp) & 0xFFFFFFFF
            if gap > 0x7FFFFFFF:
                gap -= 0x100000000
            if abs(gap) < int(0.99 * self.sample_rate):
                return False
            cur_off = edge_rtp_int % self.sample_rate
            cand_off = self._step_candidate_rtp % self.sample_rate
            dc = (cur_off - cand_off) % self.sample_rate
            if dc >= self.sample_rate // 2:
                dc -= self.sample_rate
            if abs(dc) <= self.edge_tolerance_samples:
                self._step_candidate_count += 1
                self._step_candidate_rtp = edge_rtp_int
                return self._step_candidate_count >= STEP_CONFIRM_EDGES
        # First off-position edge, or one inconsistent with the running
        # candidate — (re)start the run here.
        self._step_candidate_rtp = edge_rtp_int
        self._step_candidate_count = 1
        return False

    # ------------------------------------------------------------------
    # Coarse coherent fold
    # ------------------------------------------------------------------
    @property
    def fold_ref_samples(self) -> Optional[float]:
        """The fold's edge estimate in force, samples modulo SR, or None."""
        return self._fold_ref

    def _fold_reset_window(self) -> None:
        self._fold_acc = np.zeros(self.sample_rate, dtype=np.float64)
        self._fold_cnt = np.zeros(self.sample_rate, dtype=np.int32)
        self._fold_first_rtp = None
        self._fold_last_rtp = None

    def _fold_accumulate(self, y: np.ndarray, rtp_at_y: np.ndarray) -> None:
        """Add this batch's matched-filter output to the fold, modulo the
        sample rate.  In the Re-projection mode the PPS polarity flips each
        second, so the MF output at the edge alternates sign second by
        second; multiplying by (-1)^second (of the unwrapped counter) makes
        every second add coherently.  Magnitude mode is sign-free already.
        The fold pauses while the Costas loop is out of lock: a wandering
        phase flips the sign of y and would cancel the sum."""
        if self.fold_seconds <= 0 or len(y) == 0:
            return
        if not self._use_magnitude_correlation and not self._costas_locked:
            return
        sr = self.sample_rate
        idx = (rtp_at_y % sr).astype(np.int64)
        if self._use_magnitude_correlation:
            contrib = y
        else:
            parity = (rtp_at_y // sr) & 1
            contrib = np.where(parity == 0, y, -y)
        n = len(idx)
        if n <= sr and (n == 1 or bool(np.all(np.diff(rtp_at_y) == 1))):
            # Contiguous RTP: indices run r0 % sr upward, wrapping at
            # most once, each once -- slice adds give np.add.at's sums.
            # An RTP gap falls back to np.add.at.
            a = int(idx[0])
            k = min(n, sr - a)
            self._fold_acc[a:a + k] += contrib[:k]
            self._fold_cnt[a:a + k] += 1
            if k < n:
                self._fold_acc[:n - k] += contrib[k:]
                self._fold_cnt[:n - k] += 1
        else:
            np.add.at(self._fold_acc, idx, contrib)
            np.add.at(self._fold_cnt, idx, 1)
        if self._fold_first_rtp is None:
            self._fold_first_rtp = int(rtp_at_y[0])
        self._fold_last_rtp = int(rtp_at_y[-1])
        if self._fold_last_rtp - self._fold_first_rtp >= self.fold_seconds * sr:
            self._fold_evaluate()

    def _fold_evaluate(self) -> None:
        """Judge the fold: apex over the residual of a triangle-wave fit.
        A passing fold registers (or confirms) the coarse edge."""
        sr = self.sample_rate
        seconds = max(1, int(round((self._fold_last_rtp - self._fold_first_rtp) / sr)))
        self.fold_evaluations += 1
        # Per-index mean, not sum: the MF emits nothing for its first
        # half-second, zero-fill gaps and Costas pauses drop batches, so
        # the indices are not visited equally.  An unequal count put a
        # one-apex step at index SR/2 and the argmax on it.
        cnt = self._fold_cnt
        acc = np.where(cnt > 0, self._fold_acc / np.maximum(cnt, 1), 0.0)
        k = int(np.argmax(np.abs(acc)))
        apex = float(acc[k])
        amp = abs(apex)
        if not np.isfinite(amp) or amp <= 0.0:
            self.fold_last_snr = 0.0
            self._fold_reset_window()
            return
        # The MF of a 1 Hz polarity flip with half-second boxcars is a
        # triangle wave of period TWO seconds: +-A at the edges, zero at
        # the half-seconds.  Sign-alternated and folded modulo one second
        # every edge lands at +A and the half-second point at zero, so the
        # folded shape is a triangle from A at the apex down to 0 half a
        # second away.  Fit that at the apex and measure what is left.
        # Distance is linear, not circular: the sign-alternated fold keeps
        # the raw MF's ramp across the second, so the shape wraps with a
        # step at the rtp second boundary, not a mirrored slope.
        d = np.abs(np.arange(sr) - k)
        template = np.sign(apex) * amp * (1.0 - 2.0 * d / sr)
        resid = acc - template
        mad = float(np.median(np.abs(resid - np.median(resid))))
        sigma = 1.4826 * mad if mad > 0 else float(np.std(resid))
        snr = amp / sigma if sigma > 0 else float('inf')
        self.fold_last_snr = float(snr)
        if snr < self.fold_min_snr:
            logger.info(
                f"T6 coarse fold: no edge in {seconds} s (apex/sigma {snr:.1f} < "
                f"{self.fold_min_snr:.1f}); acquired={int(self._acquired)}")
            self._fold_reset_window()
            return
        # Parabolic sub-sample refinement on |acc| around the apex.
        a0, a1, a2 = abs(acc[(k - 1) % sr]), amp, abs(acc[(k + 1) % sr])
        denom = a0 - 2.0 * a1 + a2
        delta = (a0 - a2) / (2.0 * denom) if denom != 0 else 0.0
        if not (-1.0 < delta < 1.0):
            delta = 0.0
        estimate = float((k + delta) % sr)
        last_rtp = int(self._fold_last_rtp)
        edge_rtp = last_rtp - ((last_rtp - k) % sr)
        if not self._acquired:
            self._chain_delay_samples = estimate
            self._fold_ref = estimate
            self._last_edge_rtp = int(edge_rtp)
            self._acquired = True
            self.pps_consecutive = max(self.pps_consecutive, self.consecutive_required)
            self.fold_locks += 1
            self._fold_step_estimate = None
            logger.warning(
                f"T6 coarse fold LOCK: chain_delay={estimate * 1e9 / sr:.0f} ns "
                f"({estimate:.1f} samples) from {seconds} s folded, apex/sigma {snr:.1f}; "
                f"per-edge detector had ok={self.pps_ok} noise={self.pps_noise}")
        else:
            cur = float(self._chain_delay_samples) if self._chain_delay_samples is not None else estimate
            off = (estimate - cur) % sr
            if off >= sr / 2:
                off -= sr
            if abs(off) <= self.edge_tolerance_samples:
                # The fold agrees with the lock in force: hold it through
                # a noisy stretch that yields no per-edge acceptances.
                self.pps_consecutive = max(self.pps_consecutive, self.consecutive_required)
                self._last_edge_rtp = int(edge_rtp)
                self._chain_delay_samples = estimate
                self._fold_ref = estimate
                self._fold_step_estimate = None
            else:
                prev = self._fold_step_estimate
                agree = (prev is not None
                         and abs(((estimate - prev) % sr + sr / 2) % sr - sr / 2)
                         <= self.edge_tolerance_samples)
                if agree:
                    logger.warning(
                        f"T6 coarse fold: two consecutive folds place the edge "
                        f"{off * 1e6 / sr:+.1f} us from the lock in force; re-homing "
                        f"(chain_delay {cur * 1e9 / sr:.0f} -> {estimate * 1e9 / sr:.0f} ns, "
                        f"apex/sigma {snr:.1f})")
                    self._chain_delay_samples = estimate
                    self._fold_ref = estimate
                    self._last_edge_rtp = int(edge_rtp)
                    self._fold_step_estimate = None
                    self._step_candidate_rtp = None
                    self._step_candidate_count = 0
                else:
                    logger.warning(
                        f"T6 coarse fold disagrees with the lock in force by "
                        f"{off * 1e6 / sr:+.1f} us (apex/sigma {snr:.1f}); holding, one "
                        f"more agreeing fold re-homes")
                    self._fold_step_estimate = estimate
        self._fold_reset_window()

    def _detect_and_record_peaks(
        self, y: np.ndarray, rtp_at_y: np.ndarray,
    ) -> None:
        ay = np.abs(y)
        # Local-max test: ≥ on the left side, > on the right. The
        # asymmetry handles flat-top peaks (where a polarity flip
        # falls exactly between integer samples, the discrete MF can
        # report identical |y| at two adjacent samples) by picking
        # the leading edge of the flat region.
        is_peak = (ay[1:-1] >= ay[:-2]) & (ay[1:-1] > ay[2:])
        peak_idx = np.where(is_peak)[0] + 1
        if len(peak_idx) == 0:
            return

        # Costas-lock gate (Layer A TSL3 fix).  Once acquired, a
        # carrier-recovery excursion must never corrupt the lock: while
        # the Costas loop is unlocked the matched filter throws phantom
        # peaks (see docs/TSL3_COSTAS_DRIFT_2026-05-18.md), so we accept
        # no edges and touch none of _last_edge_rtp / pps_* /
        # _chain_delay_samples / _peak_running.  The calibrator coasts on
        # the last-good chain delay — T6 / HPPS holds, like a leap-
        # second hold — until the loop re-locks.  The gate is inert
        # during acquisition (_acquired False) so the bootstrap can
        # still walk the reference toward a consistent offset.
        #
        # 2026-05-31 update — gate now applies in MAGNITUDE-CORRELATION
        # mode too.  An earlier comment claimed |y_complex| was
        # Costas-invariant and bypassed the gate, but live data on
        # bee1 disproved that: magnitude is invariant to PHASE error
        # (|e^(jθ)| = 1) but NOT to FREQUENCY error accumulating across
        # the half-second integration.  During a Costas excursion the
        # loop briefly mistracks frequency; the half-second sum loses
        # coherence and a sidelobe peak wins.  Observed live 2026-05-31
        # 01:39:13 UTC: chain_delay snapped 423 ms → 369 ms in a single
        # batch where dphase_ema spiked 7× and pps_phantom jumped 284,
        # leading to a step-recovery cycle and biased re-lock.  Re-
        # enabling the gate restores the documented coast-through-
        # excursion behaviour.
        if self._acquired and not self._costas_locked:
            # Still record the phantoms for the debug capture (Layer B
            # analysis) — but mutate no lock state.  Uses the frozen
            # _peak_running / threshold from before the excursion.
            if (self._debug_path is not None
                    and not self._debug_done
                    and self._debug_started_wall is not None
                    and self._peak_running is not None):
                batch_idx = len(self._debug_y_chunks) - 1
                debug_threshold = (
                    self._debug_subthreshold_factor * self._peak_running
                )
                frozen_threshold = 0.5 * self._peak_running
                for pi in peak_idx:
                    if ay[pi] >= debug_threshold:
                        self._debug_peaks.append((
                            batch_idx, int(rtp_at_y[pi]), 0.0,
                            float(ay[pi]), float(frozen_threshold),
                            float(self._peak_running),
                            float(np.sign(y[pi])),
                            4,  # costas_unlocked
                            0, 0, self._last_edge_rtp or 0,
                            self.pps_consecutive,
                        ))
            return

        # Adaptive threshold from running peak estimate. Bootstrap on
        # the first observation (which may overshoot a real edge if
        # we hit one mid-batch); subsequent batches adapt slowly.
        batch_max = float(ay[peak_idx].max())
        # NaN-guard. If the upstream MF output is NaN-poisoned (e.g.
        # from a radiod gap or an RTP-wrap-math glitch) some |y|
        # values come back NaN, ay[peak_idx].max() returns NaN, and
        # an unguarded IIR update permanently corrupts _peak_running
        # — the threshold check `ay[pi] < threshold` then fails on
        # every subsequent batch, no PPS detections are accepted, and
        # TSL3 goes dark until the watchdog restarts the process.
        # Treat NaN as "no observation this batch" and additionally
        # self-heal if _peak_running itself is currently non-finite
        # (so a future clean batch can recover without a restart).
        if not np.isfinite(batch_max):
            return
        if self._peak_running is None or not np.isfinite(self._peak_running):
            self._peak_running = batch_max
        else:
            # IIR toward batch_max but clamped from below by 0.99×
            # previous (so a quiet batch doesn't drop the threshold).
            self._peak_running = max(
                self._peak_running * 0.99,
                self._peak_running * 0.95 + batch_max * 0.05,
            )
        threshold = 0.5 * self._peak_running
        debug_active = (
            self._debug_path is not None
            and not self._debug_done
            and self._debug_started_wall is not None
        )
        debug_threshold = (
            self._debug_subthreshold_factor * self._peak_running
            if debug_active else None
        )
        batch_idx = len(self._debug_y_chunks) - 1 if debug_active else -1
        if not debug_active:
            # Below-threshold peaks only feed the debug capture.
            peak_idx = peak_idx[~(ay[peak_idx] < threshold)]

        for pi in peak_idx:
            # CLASSIFICATION constants:
            #   0 accepted, 1 rejected_offset, 2 skip_short_gap,
            #   3 below_threshold, 4 costas_unlocked.
            if ay[pi] < threshold:
                if debug_active and ay[pi] >= debug_threshold:
                    self._debug_peaks.append((
                        batch_idx, int(rtp_at_y[pi]), 0.0,
                        float(ay[pi]), float(threshold),
                        float(self._peak_running),
                        float(np.sign(y[pi])),
                        3,  # below_threshold
                        0, 0, self._last_edge_rtp or 0,
                        self.pps_consecutive,
                    ))
                continue

            # Parabolic sub-sample interp on |y|.
            denom = ay[pi - 1] - 2.0 * ay[pi] + ay[pi + 1]
            if denom == 0:
                delta = 0.0
            else:
                delta = (ay[pi - 1] - ay[pi + 1]) / (2.0 * denom)
                if not (-1.0 < delta < 1.0):
                    delta = 0.0  # parabola didn't fit; fall back to integer

            edge_rtp_int = int(rtp_at_y[pi])
            edge_rtp_frac = float(delta)
            gap_dbg = 0
            d_dbg = 0
            last_edge_at_eval = self._last_edge_rtp or 0

            if self._last_edge_rtp is not None:
                gap = (edge_rtp_int - self._last_edge_rtp) & 0xFFFFFFFF
                if gap > 0x7FFFFFFF:
                    gap -= 0x100000000
                gap_dbg = int(gap)
                # Reject sidelobes / spurious peaks <0.99 s away.
                if abs(gap) < int(0.99 * self.sample_rate):
                    if debug_active:
                        self._debug_peaks.append((
                            batch_idx, edge_rtp_int, edge_rtp_frac,
                            float(ay[pi]), float(threshold),
                            float(self._peak_running),
                            float(np.sign(y[pi])),
                            2,  # skip_short_gap
                            gap_dbg, 0, last_edge_at_eval,
                            self.pps_consecutive,
                        ))
                    continue

                cur_off = edge_rtp_int % self.sample_rate
                prev_off = (self._fold_ref if self._fold_ref is not None
                            else self._last_edge_rtp % self.sample_rate)
                d = (cur_off - prev_off) % self.sample_rate
                if d >= self.sample_rate // 2:
                    d -= self.sample_rate
                d_dbg = int(d)
                if abs(d) > self.edge_tolerance_samples:
                    if not self._acquired:
                        # ACQUIRING — no lock to protect yet; walk the
                        # reference freely so the bootstrap converges.
                        self.pps_noise += 1
                        self.pps_consecutive = 0
                        self._last_edge_rtp = edge_rtp_int
                        if debug_active:
                            self._debug_peaks.append((
                                batch_idx, edge_rtp_int, edge_rtp_frac,
                                float(ay[pi]), float(threshold),
                                float(self._peak_running),
                                float(np.sign(y[pi])),
                                1,  # rejected_offset
                                gap_dbg, d_dbg, last_edge_at_eval,
                                self.pps_consecutive,
                            ))
                        continue

                    # ACQUIRED — the true PPS edge is GPSDO-pinned to a
                    # fixed sample-of-second and cannot physically drift,
                    # so an edge this far off is a phantom (a Costas /
                    # matched-filter sidelobe on the ~100 ms grid), not
                    # the true edge.  A phantom is INERT: it does not
                    # reset ``pps_consecutive`` and does not walk
                    # ``_last_edge_rtp``, so a phantom burst can neither
                    # break the lock nor hop it to another grid cell —
                    # the calibrator coasts on its last-good chain delay.
                    # Only a persistent run of off-position edges that
                    # agree on one new position is a genuine chain-delay
                    # step; ``_note_step_candidate`` confirms that and the
                    # edge then falls through to be accepted at the new
                    # operating point.
                    self.pps_phantom += 1
                    # With a fold reference in force the fold owns step
                    # detection (two agreeing folds re-home, moving
                    # _fold_ref, the chain delay and the reference
                    # together).  A per-edge re-home would move only the
                    # reference, leave the fold's chain delay behind, and
                    # make every later edge look off-position again.
                    # The run is tracked either way: it is also the early
                    # evidence behind ``step_suspected``.
                    run_done = self._note_step_candidate(edge_rtp_int)
                    stepped = self._fold_ref is None and run_done
                    if debug_active:
                        self._debug_peaks.append((
                            batch_idx, edge_rtp_int, edge_rtp_frac,
                            float(ay[pi]), float(threshold),
                            float(self._peak_running),
                            float(np.sign(y[pi])),
                            1,  # rejected_offset (phantom — lock held)
                            gap_dbg, d_dbg, last_edge_at_eval,
                            self.pps_consecutive,
                        ))
                    if not stepped:
                        continue
                    self.rehome_count += 1
                    self.last_rehome_mono = time.monotonic()
                    logger.warning(
                        f"T6 BPSK chain-delay step adopted: lock re-homed "
                        f"{d_dbg:+d} samples "
                        f"({d_dbg * 1e6 / self.sample_rate:+.1f} us) after "
                        f"{STEP_CONFIRM_EDGES} consistent off-position "
                        f"edges — a genuine RF/DSP chain-delay change"
                    )

            self.pps_ok += 1
            self.pps_consecutive += 1
            # An on-position edge (or a just-confirmed step) means the
            # lock is sound — clear any pending step candidate.
            self._step_candidate_rtp = None
            self._step_candidate_count = 0
            if (not self._acquired
                    and self.pps_consecutive >= self.consecutive_required):
                self._acquired = True

            edge_rtp_full = edge_rtp_int + edge_rtp_frac
            # chain_delay = "where in the second the edge arrived,"
            # in [0, SR) sample units. We deliberately don't wrap to
            # [-SR/2, SR/2) — chain_delay is a latency (always ≥0), and
            # at SR=96 kHz with a ±25 kHz channel the actual radiod
            # filter group delay can exceed 500 ms, which the legacy
            # symmetric wrap would silently flip to a negative value
            # and confuse the downstream subtraction. Downstream's
            # disambiguation logic anchors the absolute reference; the
            # calibrator's job is to report the raw modular position.
            chain_delay_samples = edge_rtp_full % self.sample_rate
            if self._fold_ref is None:
                # Legacy: each accepted edge is the chain delay.  With a
                # fold reference in force the fold publishes; a single
                # edge only confirms it.
                self._chain_delay_samples = float(chain_delay_samples)
            self._last_edge_rtp = edge_rtp_int
            if debug_active:
                self._debug_peaks.append((
                    batch_idx, edge_rtp_int, edge_rtp_frac,
                    float(ay[pi]), float(threshold),
                    float(self._peak_running),
                    float(np.sign(y[pi])),
                    0,  # accepted
                    gap_dbg, d_dbg, last_edge_at_eval,
                    self.pps_consecutive,
                ))

    def _flush_debug(self) -> None:
        """Write the captured y / peaks / phase to NPZ, then disable
        further capture for this process."""
        if self._debug_path is None or self._debug_done:
            return
        try:
            self._debug_path.parent.mkdir(parents=True, exist_ok=True)
            # Concatenate per-batch arrays.  Per-batch y and rtp_at_y
            # have no overlap, so straight concat gives a clean
            # continuous signal.
            y_concat = (np.concatenate(self._debug_y_chunks)
                        if self._debug_y_chunks else np.zeros(0))
            rtp_concat = (np.concatenate(self._debug_rtp_chunks)
                          if self._debug_rtp_chunks
                          else np.zeros(0, dtype=np.int64))
            # Per-batch indexing into the concatenated arrays.
            chunk_lens = np.array(
                [len(c) for c in self._debug_y_chunks], dtype=np.int64
            )
            batch_starts = np.concatenate(
                [[0], np.cumsum(chunk_lens)[:-1]]
            ) if len(chunk_lens) else np.zeros(0, dtype=np.int64)
            phase_per_batch = np.array(
                self._debug_phase_per_batch, dtype=np.float64
            )
            batch_wall = np.array(self._debug_batch_wall, dtype=np.float64)
            # Peaks as 2-D float64 array (lossy on rtp ints — keep the
            # int columns separate to preserve full precision).
            if self._debug_peaks:
                peaks_arr = np.array(
                    [
                        [
                            r[0], r[1], r[2], r[3], r[4], r[5], r[6],
                            r[7], r[8], r[9], r[10], r[11],
                        ]
                        for r in self._debug_peaks
                    ],
                    dtype=np.float64,
                )
            else:
                peaks_arr = np.zeros((0, 12), dtype=np.float64)
            np.savez_compressed(
                self._debug_path,
                y=y_concat,
                rtp=rtp_concat,
                batch_starts=batch_starts,
                phase_per_batch=phase_per_batch,
                batch_wall=batch_wall,
                peaks=peaks_arr,
                sample_rate=np.int64(self.sample_rate),
                edge_tolerance_samples=np.int64(self.edge_tolerance_samples),
                consecutive_required=np.int64(self.consecutive_required),
                # Column legend for `peaks` (for offline analyzers):
                # 0 batch_idx (into batch_starts/phase_per_batch),
                # 1 peak_rtp_int, 2 peak_rtp_frac (sub-sample),
                # 3 ay, 4 threshold, 5 peak_running, 6 sign_y,
                # 7 classification (0 acc, 1 rej_offset,
                #   2 skip_short_gap, 3 below_threshold,
                #   4 costas_unlocked),
                # 8 gap_to_last (samples), 9 offset_d (samples,
                #   within-second), 10 last_edge_rtp_at_eval,
                # 11 pps_consecutive_post.
                peaks_columns=np.array(
                    [
                        'batch_idx', 'peak_rtp_int', 'peak_rtp_frac',
                        'ay', 'threshold', 'peak_running', 'sign_y',
                        'classification', 'gap_to_last', 'offset_d',
                        'last_edge_rtp_at_eval', 'pps_consecutive_post',
                    ],
                    dtype=object,
                ),
            )
            logger.warning(
                f"BPSK MF debug capture COMPLETE: file={self._debug_path}, "
                f"batches={len(self._debug_y_chunks)}, "
                f"y_samples={len(y_concat)}, peaks={len(self._debug_peaks)}"
            )
        except Exception as e:
            logger.error(f"BPSK MF debug flush failed: {e}", exc_info=True)
        finally:
            # Drop references regardless so we don't keep megabytes of
            # arrays around if write failed mid-way.
            self._debug_y_chunks = []
            self._debug_rtp_chunks = []
            self._debug_phase_per_batch = []
            self._debug_batch_wall = []
            self._debug_peaks = []
            self._debug_done = True

    def _maybe_result(self) -> Optional[PpsCalibrationResult]:
        if self.locked and self._chain_delay_samples is not None:
            delay_seconds = self._chain_delay_samples / self.sample_rate
            delay_ns = int(round(delay_seconds * 1_000_000_000))
            return PpsCalibrationResult(
                chain_delay_ns=delay_ns,
                chain_delay_samples=self._chain_delay_samples,
                pps_ok=self.pps_ok,
                pps_noise=self.pps_noise,
                pps_consecutive=self.pps_consecutive,
                locked=True,
            )
        return None
