"""Find ADC samples that went missing before radiod could count them.

radiod, USB and the FX3 each count their own losses.  Two places have no
counter: the bus from the ADC to the FX3, and the ADC sampling clock.  A
single sample lost there relabels every later sample by one and leaves no
other trace.

The TS-1 pilot shows it.  radiod's oscillator runs on the sample count, so
when N samples vanish the pilot, at ``f`` in the sampled band, jumps by
``+360 * f * N / fs`` degrees and stays there: 126 degrees for one sample at
129.6 Msps, 108 at 64.8.  Its once-per-second edge also arrives N samples
early.

* **The phase says a slip happened, within a quarter of a second.**  The
  steps are multiples of about 18 degrees (36 at 64.8 Msps); the pilot's own
  phase moves about a degree.
* **The phase repeats** every 20 samples (10 at 64.8 Msps), so alone it gives
  the count only within that period.  The edge, averaged before and after,
  picks the period.  That takes about a minute on a strong pilot; a count
  that stays ambiguous is reported as ambiguous.
* A slip of a whole number of periods leaves the phase (nearly) where it was.
  Only the edge shows it, so those are found a minute or two late.

The step is NOT read from the calibrator's Costas loop: that loop works
modulo 180 degrees, so it cannot see a 10-sample slip (179.6 degrees), and
its 1 Hz bandwidth smears the others.  Here the known once-per-second flip
is removed instead, which keeps the phase modulo 360.

The pilot can also be disturbed and come back: seen when radiod's
fft thread fell behind and its input was overwritten before it was read.  Lost samples never come back, so
nothing is decided until the pilot is calm again, and a phase that returned is
a ``disturbance``, not a slip.

⚠ A step proves the sample count and the pilot disagree.  It does not say
which moved: a TS-1 or reference-clock phase hit looks the same until its
edge shift fails to match.  And when the pilot is weak, absent or off
frequency the detector is NOT WATCHING; it must never read as "no slips".
A small pilot phase hit can pass for a loss of a few samples while the edge
average is still coarse; ``edge_shift`` and ``edge_sigma`` say how coarse.
"""
from __future__ import annotations

import logging
import math
from collections import deque
from typing import Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

__all__ = ['SampleSlipDetector']

BLOCKS_PER_S = 200          # 5 ms phase averages
CHUNK_BLOCKS = 20           # work in 100 ms chunks
WIN = 10                    # blocks each side of a candidate step (50 ms)
SETTLE = 50                 # blocks after a step before it is believed (250 ms)
CALM = 200                  # blocks of calm that end a disturbance (1 s)
HISTORY = 500               # blocks kept, to look back past a trouble's start
CALM_LIMIT_S = 6.0          # a disturbance longer than this is given up on
SAME_TROUBLE_S = 10.0       # steps this close together are judged as one
MAX_HOLE_S = 0.2            # blocks missing inside a comparison, at most
MIN_THRESHOLD_DEG = 6.0
MAX_THRESHOLD_DEG = 9.0     # half of the smallest real step, 18 degrees
NOISE_SIGMAS = 6.0
MAX_BIAS_DEG = 3.0          # steady slope: pilot and ADC on different clocks
BASELINE_S = 5              # noise must be known before we claim to watch
MIN_COHERENCE = 0.9
STALE_S = 0.5               # no usable block for this long: not watching
EDGE_HALF = 64              # samples each side of the edge kept for timing
EDGE_CORE = 12              # samples each side that carry the timing
EDGE_REACH = 40             # largest edge shift followed, in output samples
EDGE_MISFIT = 0.25          # share of the edge's power left over: not our edge
EDGE_LEVEL = 2400           # samples each side that set the two levels
EDGE_HISTORY = 600
EDGE_TEMPLATE_N = 10
COUNT_AT_EDGES = (30, 60, 120, 300, 600)
EDGE_ONLY_N = 60


def _wrap(deg):
    return (deg + 180.0) % 360.0 - 180.0


class SampleSlipDetector:
    """Feed every pilot batch to :meth:`process`; it returns events.

    An event dict has ``kind``: ``"slip"`` the moment a step is confirmed,
    ``"count"`` once its size is settled (or given up as ambiguous),
    ``"edge_slip"`` for a whole-period slip that only the edge shows.
    ``"unresolved"`` is a phase disturbance that did not settle into one step.
    ``"disturbance"`` is one that came back; ``withdrawn`` is how many slips
    already reported it takes back.
    """

    def __init__(self, sample_rate: int, pilot_hz: float, adc_hz: float) -> None:
        if sample_rate % BLOCKS_PER_S:
            raise ValueError(f"sample rate {sample_rate} is not a multiple of "
                             f"{BLOCKS_PER_S}")
        self.sr = int(sample_rate)
        self.block = self.sr // BLOCKS_PER_S
        self.adc_hz = float(adc_hz)
        self.deg_per_sample = 360.0 * ((float(pilot_hz) / self.adc_hz) % 1.0)
        self.adc_per_out = self.adc_hz / self.sr
        self.period = next((k for k in range(1, 1000)
                            if abs(_wrap(k * self.deg_per_sample)) < 3.0), 1000)
        # totals since start
        self.slips = 0
        self.edge_slips = 0
        self.unresolved = 0
        self.disturbances = 0
        self.samples_lost = 0           # sum of settled counts (negative: extra)
        self.ambiguous = 0
        self.unmatched = 0
        self.watched_s = 0.0
        self.unwatched_s = 0.0
        self.resets = 0
        self._last_reason = 'starting'
        self._expected: Optional[int] = None
        self._rtp = 0
        self._reset('starting')

    # ------------------------------------------------------------ lifecycle
    def _reset(self, reason: str) -> None:
        self._reason = reason
        self._buf = np.empty(0, np.complex64)
        self._buf_rtp = 0               # rtp of _buf[0]
        self._raw = np.empty(0, np.complex64)
        self._raw_rtp = 0
        self._acq: deque = deque(maxlen=4 * BLOCKS_PER_S)
        self._edge: Optional[int] = None        # rtp of a known edge
        self._edge_rough: Optional[int] = None
        self._next_edge: Optional[int] = None
        self._edge_misses = 0
        self._z = np.empty(0, complex)          # usable blocks, flip removed
        self._zr = np.empty(0, np.int64)        # their centre rtp
        self._tested = 0                        # blocks of _z already compared
        self._noise: deque = deque(maxlen=60 * BLOCKS_PER_S // WIN)
        self._sigma = float('inf')
        self._bias = 0.0
        self._last_good = self._rtp             # last usable block
        self._pending_step: Optional[int] = None
        self._fresh_rtp = -1                    # phase before this is out of date
        self._upset: Optional[dict] = None      # waiting for the pilot to calm down
        self._forget_edges()
        self._counting: Optional[dict] = None

    def _abandon(self, reason: str) -> List[dict]:
        """Reset in mid-run; a slip still being counted ends ambiguous."""
        events: List[dict] = []
        if self._counting is not None:
            self._finish(events, self._counting, [], None, None, 'ambiguous')
        self.resets += 1
        self._reset(reason)
        return events

    def _break_phase(self) -> None:
        """Forget the phase history at a stream gap; keep edges and noise."""
        self._raw = np.empty(0, np.complex64)   # edge windows need contiguous samples
        self._z = np.empty(0, complex)
        self._zr = np.empty(0, np.int64)
        self._tested = 0
        self._pending_step = None
        self._upset = None
        self._fresh_rtp = self._rtp
        if self._counting is not None:
            self._counting['ref'] = None        # its phase reference is gone

    def _forget_edges(self) -> None:
        self._template = None
        self._snips: list = []
        self._edges: deque = deque(maxlen=EDGE_HISTORY)  # (rtp, shift in ADC samples, waveform)

    @property
    def threshold_deg(self) -> float:
        return max(MIN_THRESHOLD_DEG, NOISE_SIGMAS * self._sigma)

    @property
    def watching(self) -> bool:
        return self.not_watching_reason is None

    @property
    def not_watching_reason(self) -> Optional[str]:
        if self._edge is None:
            return self._reason
        if self._rtp - self._last_good > STALE_S * self.sr:
            return 'pilot faded'
        if len(self._noise) < BASELINE_S * BLOCKS_PER_S // WIN:
            return 'measuring pilot noise'
        if self.threshold_deg > MAX_THRESHOLD_DEG:
            return 'pilot too weak'
        if abs(self._bias) > MAX_BIAS_DEG:
            return 'pilot off frequency'
        return None

    # ----------------------------------------------------------------- feed
    def process(self, samples, rtp: Optional[int]) -> List[dict]:
        """One batch, labelled with the RTP timestamp of its first sample."""
        x = np.asarray(samples)
        if rtp is None or x.ndim != 1 or x.size == 0:
            return []
        rtp = int(rtp) & 0xFFFFFFFF
        dropped: List[dict] = []
        if self._expected is not None:
            jump = (rtp - self._expected) & 0xFFFFFFFF
            if jump >= 1 << 31:
                jump -= 1 << 32
            self._rtp += jump
            if jump < 0 or jump > self.sr:
                dropped = self._abandon('stream restarted')
            elif jump:
                # A labelled gap: the count is right, but the phase need not
                # carry over.  A channel re-created inside one radiod run
                # (ka9q-radio #331), or a resequencer give-up, starts a new
                # downconverter at a new phase.  Break the phase history and
                # keep the edge: a sample lost in the gap still moves it.
                self._buf = np.empty(0, np.complex64)
                self._break_phase()
        else:
            self._rtp = rtp
        if not self._buf.size:
            self._buf_rtp = self._rtp
        self._buf = np.concatenate((self._buf, x.astype(np.complex64, copy=False)))
        self._rtp += x.size
        self._expected = (rtp + x.size) & 0xFFFFFFFF

        events = dropped
        chunk = CHUNK_BLOCKS * self.block
        skip = -self._buf_rtp % self.block
        if skip and self._buf.size > skip:
            self._buf = self._buf[skip:]
            self._buf_rtp += skip
        while self._buf_rtp % self.block == 0 and self._buf.size >= chunk:
            part, self._buf = self._buf[:chunk], self._buf[chunk:]
            start, self._buf_rtp = self._buf_rtp, self._buf_rtp + chunk
            self._chunk(part, start, events)
            if self.watching:
                self.watched_s += chunk / self.sr
            else:
                self.unwatched_s += chunk / self.sr
        return events

    def _chunk(self, x: np.ndarray, start: int, events: List[dict]) -> None:
        if not np.isfinite(x).all():
            x = np.where(np.isfinite(x), x, 0)
        if self._raw.size and self._raw_rtp + self._raw.size == start:
            self._raw = np.concatenate((self._raw[-3 * x.size:], x))
        else:
            self._raw = x.copy()
        self._raw_rtp = start + x.size - self._raw.size

        blocks = x.reshape(-1, self.block)
        z = blocks.mean(1).astype(complex)
        centre = start + self.block // 2 + self.block * np.arange(len(z))
        # A block holding exact zeros is (partly) radiod's stand-in for a drop.
        ok = (blocks == 0).sum(1) < 2
        if self._edge is None:
            self._acquire(z, centre, ok)
            return
        self._time_edges(events)
        if self._edge is None:
            return
        self._phase(z, centre, ok, events)

    # ---------------------------------------------------------- acquisition
    def _acquire(self, z, centre, ok) -> None:
        if self._edge_rough is not None:
            self._refine_edge()
            return
        self._reason = 'looking for the pilot'
        for v, c, good in zip(z, centre, ok):
            if self._acq and c - self._acq[-1][1] != self.block:
                self._acq.clear()
            self._acq.append((v if good else 0j, int(c)))
        if len(self._acq) < self._acq.maxlen:
            return
        v = np.array([a[0] for a in self._acq])
        c = np.array([a[1] for a in self._acq])
        amp = np.abs(v)
        if np.median(amp) <= 0:
            return
        turn = np.abs(np.angle(v[2:] * np.conj(v[:-2])))
        flips = np.where((turn > 2.5) & (amp[2:] > 0) & (amp[:-2] > 0))[0] + 1
        if not 3 <= len(flips) <= 10:
            return
        place = (flips - flips[0] + BLOCKS_PER_S // 2) % BLOCKS_PER_S - BLOCKS_PER_S // 2
        if np.ptp(place) > 2:
            return
        self._edge_rough = int(c[flips[-1]])

    def _window(self, centre: int, half: int) -> Optional[np.ndarray]:
        a = centre - half - self._raw_rtp
        if a < 0 or a + 2 * half > self._raw.size:
            return None
        return self._raw[a:a + 2 * half]

    def _refine_edge(self) -> None:
        end = self._raw_rtp + self._raw.size
        half = EDGE_LEVEL + 2 * self.block
        k = (end - half - self._edge_rough) // self.sr
        guess = self._edge_rough + k * self.sr
        w = self._window(guess, half) if k >= 0 else None
        if w is None:
            if end - self._edge_rough > 5 * self.sr:
                self._reset('looking for the pilot')
            return
        a, b = w[:EDGE_LEVEL].mean(), w[-EDGE_LEVEL:].mean()
        line = ((w - (a + b) / 2) * np.exp(-1j * np.angle(b - a))).real
        # Most likely change point of a -1/+1 step: least cumulative sum.
        at = int(np.argmin(np.cumsum(line)[EDGE_LEVEL:-EDGE_LEVEL]))
        self._edge = guess - half + EDGE_LEVEL + at + 1
        self._next_edge = self._edge + self.sr

    # ---------------------------------------------------------------- phase
    def _phase(self, z, centre, ok, events) -> None:
        off = (centre - self._edge + self.sr // 2) % self.sr - self.sr // 2
        ok = ok & (np.abs(off) > self.block)
        if self._z.size:
            ok &= np.abs(z) > 0.5 * np.median(np.abs(self._z))
        sign = 1 - 2 * (((centre - self._edge) // self.sr) & 1)
        self._z = np.concatenate((self._z, (z * sign)[ok]))
        self._zr = np.concatenate((self._zr, centre[ok]))
        if ok.any():
            self._last_good = int(centre[ok][-1])

        if self._upset is not None:
            self._wait_calm(events)
        elif self._pending_step is None:
            first = max(self._tested, WIN)
            last = self._z.size - WIN
            if last > first:
                d = self._compare(first, last)
                use = np.isfinite(d)
                for i, v in zip(range(first, last), d):
                    if i % WIN == 0 and math.isfinite(v):
                        self._noise.append(v)
                self._learn_noise()
                self._tested = last
                if self.watching:
                    hit = np.where(use & (np.abs(_wrap(d - self._bias))
                                          > self.threshold_deg))[0]
                    if hit.size:
                        self._pending_step = first + int(hit[0])
        if (self._upset is None and self._pending_step is not None
                and self._z.size >= self._pending_step + 2 * WIN + SETTLE):
            self._settle(self._pending_step, events)
            if self._upset is None:
                self._pending_step = None

        # keep only what later comparisons need
        if self._pending_step is None and self._tested > HISTORY + WIN:
            cut = self._tested - HISTORY
            cut -= cut % WIN
            self._z, self._zr = self._z[cut:], self._zr[cut:]
            self._tested -= cut

    def _compare(self, first: int, last: int) -> np.ndarray:
        """Phase after minus before, in degrees, at each block boundary;
        NaN where the comparison would span too long a hole."""
        c = np.concatenate(([0], np.cumsum(self._z)))
        i = np.arange(first, last)
        after, before = c[i + WIN] - c[i], c[i] - c[i - WIN]
        span = self._zr[i + WIN - 1] - self._zr[i - WIN]
        d = np.degrees(np.angle(after * np.conj(before)))
        d[span > 2 * WIN * self.block + MAX_HOLE_S * self.sr] = np.nan
        return d

    def _learn_noise(self) -> None:
        v = np.array(self._noise)
        if v.size:
            self._bias = float(np.median(v))
            self._sigma = float(1.4826 * np.median(np.abs(v - self._bias)))

    def _settle(self, hit: int, events) -> None:
        """Measure the step near block ``hit`` and decide what it was."""
        d = self._compare(hit, hit + 2 * WIN)
        at = hit + int(np.nanargmax(np.abs(_wrap(d - self._bias))))
        z = self._z
        # Leave out the blocks next to the boundary: one may hold the slip.
        before, after = z[at - WIN:at - 1], z[at + 1:at + 1 + WIN]

        def coherent(v):
            return abs(v.sum()) > MIN_COHERENCE * np.abs(v).sum()

        def turn(u, v):
            return float(np.degrees(np.angle(v.sum() * np.conj(u.sum()))))

        rtp = int(self._zr[at])
        step = turn(before, after)
        # A clean step that fits a small count is called at once.  Anything
        # else may be the start of a disturbance, or the middle of one.
        if not (coherent(before) and coherent(after) and self._phase_only(step)
                and self._calm(at + 1 + WIN, at + 1 + SETTLE - WIN)):
            # Look back two seconds: trouble begins below the alarm level.
            self._upset = {'rtp': rtp, 'ref': self._reference(hit)}
            self._tested = at + WIN
            return
        ref = self._reference(hit)
        self._tested = at + SETTLE
        self._fresh_rtp = int(self._zr[at + 1])
        if self._open_trouble(rtp) is not None:
            self._judge(rtp, rtp, slice(at + 1, at + 1 + WIN), None, events)
        else:
            self._slip(rtp, rtp, step, ref, events)

    def _reference(self, hit: int):
        """Phase from up to two seconds before block ``hit``, and its time."""
        a = max(hit - HISTORY, int(np.searchsorted(self._zr, self._fresh_rtp)))
        b = max(min(a + HISTORY // 5, hit - 1), a + 1)
        return self._z[a:b].sum(), float(self._zr[a:b].mean())

    def _open_trouble(self, rtp: int) -> Optional[dict]:
        """The slip being counted, if it began only moments before ``rtp``."""
        c = self._counting
        if c is not None and c['ref'] is not None \
                and rtp - c['rtp'] < SAME_TROUBLE_S * self.sr:  # rtp-plain: unwrapped internal count
            return c
        return None

    def _judge(self, rtp: int, calm_rtp: int, after: slice, ref, events) -> None:
        """Lost samples, or a phase that came back?

        A polarity flip in a disturbance looks just like a 10-sample slip
        until it flips back.  So a step soon after a slip is measured from
        before BOTH, and if the phase is back there the slip is withdrawn."""
        c = self._open_trouble(rtp)
        was, was_rtp = ref if c is None else c['ref']
        gap = float(self._zr[after].mean()) - was_rtp
        step = float(_wrap(np.degrees(np.angle(self._z[after].sum() * np.conj(was)))
                           - self._bias * gap / (WIN * self.block)))
        if abs(step) >= self.threshold_deg:
            self._slip(rtp, calm_rtp, step, (was, was_rtp), events)
            return
        withdrawn = 0
        if c is not None:
            rtp, withdrawn = c['rtp'], c['steps']
            self.slips -= withdrawn
            self._counting = None
        self.disturbances += 1
        events.append(self._event(
            'disturbance', rtp, step_deg=round(step, 1),
            seconds=round((calm_rtp - rtp) / self.sr, 2), withdrawn=withdrawn))  # rtp-plain: unwrapped internal count

    def _calm(self, first: int, last: int) -> bool:
        d = self._compare(first, last)
        limit = max(MIN_THRESHOLD_DEG / 2, 4.0 * self._sigma)
        return bool(d.size and (np.abs(_wrap(d - self._bias)) < limit).all())

    def _wait_calm(self, events) -> None:
        """After a disturbance: did the phase come back, or did it step?"""
        u = self._upset
        last = self._z.size - WIN
        first = last - CALM
        if first >= self._tested and self._calm(first, last):
            calm_rtp = int(self._zr[first])
            self._upset = self._pending_step = None
            self._tested = last
            self._fresh_rtp = calm_rtp
            self._judge(u['rtp'], calm_rtp, slice(first, None), u['ref'], events)
        elif self._rtp - u['rtp'] > CALM_LIMIT_S * self.sr:  # rtp-plain: unwrapped internal count
            self._upset = self._pending_step = None
            self._tested = max(WIN, last)
            self._fresh_rtp = int(self._zr[-1])
            self.unresolved += 1
            c = self._open_trouble(u['rtp'])
            if c is not None:       # its step can no longer be trusted
                self._finish(events, c, [], None, None, 'ambiguous')
            events.append(self._event('unresolved', u['rtp']))

    def _slip(self, rtp: int, last_rtp: int, step: float, ref, events) -> None:
        merged, rtp_first, steps = self._counting, rtp, 1
        if merged is not None:
            rtp_first, steps = merged['rtp'], merged['steps']
            if self._open_trouble(rtp) is None:
                # A second slip before the first was counted: they add up.
                step, steps, ref = float(_wrap(step + merged['step_deg'])), steps + 1, None
        # In the same trouble ``step`` is from before both, and replaces the first.
        if merged is None or ref is None:
            self.slips += 1
        events.append(self._event(
            'slip', rtp, step_deg=round(step, 1), candidates=self._phase_only(step)))
        self._start_count(rtp_first, last_rtp, step, ref=ref, steps=steps)

    def _phase_only(self, step: float) -> List[int]:
        """Counts within one period whose phase fits; negative is extra samples."""
        half = self.period // 2
        return [n for n in range(-half, half + 1)
                if n and abs(_wrap(step - n * self.deg_per_sample)) < self._phase_tol()]

    def _phase_tol(self) -> float:
        return min(MAX_THRESHOLD_DEG, max(4.0, 4.0 * self._sigma))

    # ----------------------------------------------------------------- edge
    def _time_edges(self, events) -> None:
        end = self._raw_rtp + self._raw.size
        while self._next_edge is not None and self._next_edge + EDGE_LEVEL <= end:
            e, self._next_edge = self._next_edge, self._next_edge + self.sr
            w = self._window(e, EDGE_LEVEL)
            if w is None:
                continue
            if (w == 0).sum() > 1:
                continue
            a, b = w[:-EDGE_HALF - EDGE_LEVEL].mean(), w[EDGE_LEVEL + EDGE_HALF:].mean()
            height = abs(b - a) / 2
            # A missing flip: the code stopped, the pilot faded, or a slip
            # landed on the edge.
            good = height > 0.7 * float(np.median(np.abs(self._z))) if self._z.size else True
            if good and height > 0:
                s = w[EDGE_LEVEL - EDGE_HALF:EDGE_LEVEL + EDGE_HALF]
                s = ((s - (a + b) / 2) * np.exp(-1j * np.angle(b - a))).real / height
                good = self._note_edge(e, s)
            else:
                good = False
            if not good:
                self._edge_misses += 1
                if self._edge_misses >= 5:      # not our pilot any more
                    events += self._abandon('pilot flips lost')
                    return
                continue
            self._edge_misses = 0
            self._count_tick(events)
            self._edge_only()

    def _note_edge(self, rtp: int, snip: np.ndarray) -> bool:
        """Time one edge.  False when it is not where the pilot's edge was."""
        if self._template is None:
            self._snips.append((rtp, snip))
            if len(self._snips) >= EDGE_TEMPLATE_N:
                self._template = np.median([s for _, s in self._snips], axis=0)
                waiting, self._snips = self._snips, []
                for r, s in waiting:
                    self._note_edge(r, s)
            return True
        shift = self._shift(snip, self._template)
        if shift is None:
            return False
        self._edges.append((rtp, shift, snip.astype(np.float32)))
        return True

    def _shift(self, snip, template) -> Optional[float]:
        """How many ADC samples EARLY the edge is, against the template."""
        mid = np.arange(EDGE_HALF - EDGE_CORE, EDGE_HALF + EDGE_CORE)
        early = 0.0
        # The edge may have left the middle: find it to a whole sample first.
        miss = [float(np.sum((snip[mid - k] - template[mid]) ** 2))
                for k in range(-EDGE_REACH, EDGE_REACH + 1)]
        k = int(np.argmin(miss)) - EDGE_REACH
        mid = mid - k
        early = float(k)
        for _ in range(4):
            model = self._moved(template, early)
            slope = (self._moved(template, early + 0.05)
                     - self._moved(template, early - 0.05)) / 0.1
            left = snip[mid] - model[mid]
            g = slope[mid]
            move = float(left @ g) / float(g @ g)
            early += max(-0.5, min(0.5, move))
            if abs(move) < 1e-4:
                break
        left = snip[mid] - self._moved(template, early)[mid]
        # Allow for the noise a weak pilot has anyway, judged away from the edge.
        quiet = np.diff(snip[:EDGE_HALF - EDGE_REACH - EDGE_CORE])
        if float(left @ left) / (2 * EDGE_CORE) > EDGE_MISFIT + 2 * float(np.var(quiet)):
            return None
        return early * self.adc_per_out

    @staticmethod
    def _moved(template, early: float) -> np.ndarray:
        """The template with its edge ``early`` samples sooner."""
        whole = math.floor(early + 0.5)
        # Kaiser window, centred on the fraction: a plain Hamming one puts the
        # edge up to 0.01 samples (13 ADC samples) out.
        k = np.arange(-24, 25) + early - whole
        h = np.sinc(k) * np.i0(8.0 * np.sqrt(1 - (k / 25) ** 2))
        t = np.convolve(np.pad(template, EDGE_REACH + 20, 'edge'), h / h.sum(), 'same')
        a = EDGE_REACH + 20 + whole
        return t[a:a + 2 * EDGE_HALF]

    def _start_count(self, first: int, last: int, step: float,
                     edge_only: bool = False, ref=None, steps: int = 1) -> None:
        guard = self.sr // 10
        self._counting = {
            'rtp': first, 'after_rtp': last + guard, 'step_deg': step,
            'edge_only': edge_only, 'looks': 0, 'ref': ref, 'steps': steps,
            'tol': self.threshold_deg if edge_only else self._phase_tol(),
            'before': [e for e in self._edges if e[0] < first - guard]}

    def _edge_move(self, before, after):
        """(ADC samples the edge moved early, its standard error).

        The averaged waveforms are compared, not the per-edge shifts: those
        share the noise of a template made from a few edges, which no longer
        cancels once the edge has moved a good part of a sample."""
        sd = [np.std([e[1] for e in v], ddof=1) for v in (before, after)]
        sem = math.hypot(sd[0] / math.sqrt(len(before)), sd[1] / math.sqrt(len(after)))
        move = self._shift(np.mean([e[2] for e in after], axis=0, dtype=float),
                           np.mean([e[2] for e in before], axis=0, dtype=float))
        return move, max(sem, 0.5)

    def _fit(self, step: float, move: float, sem: float, tol: float) -> List[int]:
        return [n for n in range(math.ceil(move - 4 * sem), math.floor(move + 4 * sem) + 1)
                if n and abs(_wrap(step - n * self.deg_per_sample)) < tol]

    def _count_tick(self, events) -> None:
        c = self._counting
        if c is None:
            return
        after = [e for e in self._edges if e[0] > c['after_rtp']]
        if len(after) < COUNT_AT_EDGES[c['looks']]:
            return
        c['looks'] += 1
        final = c['looks'] == len(COUNT_AT_EDGES)
        # Use equal stretches either side, so slow edge wander cancels best.
        before = c['before'][-max(len(after), 30):]
        move = None
        if len(before) >= 5:
            move, sem = self._edge_move(before, after)
        if move is None:
            if final:
                self._finish(events, c, [], None, None, 'ambiguous')
            return
        sharp = 4 * sem < self.period / 2
        fit = self._fit(c['step_deg'], move, sem, c['tol']) if sharp or final else []
        if sharp and len(fit) == 1 and abs(move - fit[0]) < 3 * sem:
            self._finish(events, c, fit, move, sem, 'exact')
        elif sharp and not fit:
            self._finish(events, c, fit, move, sem, 'unmatched')
        elif final:
            self._finish(events, c, fit, move, sem, 'ambiguous')

    def _finish(self, events, c, fit, move, sem, verdict) -> None:
        n = fit[0] if verdict == 'exact' else None
        if n is not None:
            self.samples_lost += n
        elif verdict == 'ambiguous':
            self.ambiguous += 1
        else:
            self.unmatched += 1
        if c['edge_only']:
            self.edge_slips += 1
        events.append(self._event(
            'edge_slip' if c['edge_only'] else 'count', c['rtp'],
            step_deg=round(c['step_deg'], 1), verdict=verdict,
            samples_lost=n, candidates=fit[:10],
            edge_shift=None if move is None else round(move, 1),
            edge_sigma=None if sem is None else round(sem, 1)))
        self._counting = None
        self._forget_edges()

    def _edge_only(self) -> None:
        """A whole-period slip: the phase is where it was, the edge is not."""
        if (self._counting is not None or self._pending_step is not None
                or len(self._edges) < 2 * EDGE_ONLY_N or not self.watching):
            return
        recent = list(self._edges)[-2 * EDGE_ONLY_N:]
        v = np.array([e[1] for e in recent])
        sem = math.sqrt(2 / EDGE_ONLY_N) * np.std(np.diff(v)) / math.sqrt(2)
        move = v[EDGE_ONLY_N:].mean() - v[:EDGE_ONLY_N].mean()
        if abs(move) < max(6 * sem, 0.6 * self.period):
            return
        at = int(np.argmax(np.abs(np.cumsum(v - v.mean()))[:-1])) + 1
        self._start_count(recent[at][0], recent[at - 1][0], 0.0, edge_only=True)

    # -------------------------------------------------------------- reports
    def _event(self, kind: str, rtp: int, **fields) -> dict:
        return {'kind': kind, 'rtp': int(rtp) & 0xFFFFFFFF, 'adc_hz': self.adc_hz,
                'noise_deg': round(self._sigma, 2), **fields}

    def snapshot(self) -> Dict[str, object]:
        """Counters for status.  ``watching`` false means zero proves nothing."""
        finite = math.isfinite(self._sigma)
        return {
            'watching': self.watching,
            'not_watching_reason': self.not_watching_reason,
            'watched_s': round(self.watched_s, 1),
            'unwatched_s': round(self.unwatched_s, 1),
            'slips': self.slips,
            'edge_slips': self.edge_slips,
            'unresolved': self.unresolved,
            'disturbances': self.disturbances,
            'samples_lost': self.samples_lost,
            'ambiguous': self.ambiguous,
            'unmatched': self.unmatched,
            'resets': self.resets,
            'noise_deg': round(self._sigma, 3) if finite else None,
            'threshold_deg': round(self.threshold_deg, 2) if finite else None,
            'degrees_per_sample': round(self.deg_per_sample, 2),
            'phase_period_samples': self.period,
        }
