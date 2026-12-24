"""T6 client CPU: the coarse matched filter and both folds do O(batch) work
per batch, with results unchanged.

Offline benchmark, 2026-12-24 (devbox, Ryzen 7 5825U, five synthetic 150 s
pilot sets): the two T6 stages cost 5.5-5.9 % of a core on a 48 dB-Hz set,
4.1 % clean.  Most of it went to BpskPpsCalibratorMF re-summing its whole
2N + B window (N = half a second) for B new outputs per batch, a Python loop
over every below-threshold peak, and np.add.at in both folds.

These tests pin the outputs against brute-force references, and guard the
work per batch so the waste cannot come back.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bpsk_pps_calibrator_mf import _make_bpsk_signal  # noqa: E402

import hf_timestd.core.bpsk_edge_fine_stage as fine_mod  # noqa: E402
import hf_timestd.core.bpsk_pps_calibrator_mf as mf_mod  # noqa: E402
from hf_timestd.core.bpsk_edge_fine_stage import BpskEdgeFineStage  # noqa: E402
from hf_timestd.core.bpsk_pps_calibrator_mf import BpskPpsCalibratorMF  # noqa: E402

SR = 8000           # N = 4000: fast, and still several windows per test
EDGE = 3217.4


class _NpSpy:
    """Stands in for a module's `np`, recording cumsum lengths and add.at calls."""

    def __init__(self):
        self.cumsum_lens: list[int] = []
        self.add_at_calls = 0
        spy = self

        class _Add:
            def __getattr__(self, name):
                return getattr(np.add, name)

            def at(self, *a, **k):
                spy.add_at_calls += 1
                return np.add.at(*a, **k)

        self.add = _Add()

    def cumsum(self, a, *args, **kw):
        self.cumsum_lens.append(len(a))
        return np.cumsum(a, *args, **kw)

    def __getattr__(self, name):
        return getattr(np, name)


def _signal(seconds, noise=0.05, seed=3):
    rng = np.random.default_rng(seed)
    sig = _make_bpsk_signal(duration_s=seconds, sample_rate=SR,
                            edge_offset_samples=EDGE)
    sig = sig + noise * (rng.standard_normal(len(sig))
                         + 1j * rng.standard_normal(len(sig)))
    return sig.astype(np.complex64)


def _feed_plan(n_total):
    """Batch sizes: small ones (the fill phase spans several batches), the
    recorder's 1740, one batch larger than the window store, odd sizes."""
    sizes = [100, 300, 700, 1740, 1740, 90_000, 1740, 37, 1, 2500]
    out, pos, k = [], 0, 0
    while pos < n_total:
        b = min(sizes[k % len(sizes)], n_total - pos)
        out.append((pos, b))
        pos += b
        k += 1
    return out


def _oracle_y(I, N):
    """y[p] = sum(I[p+1:p+N+1]) - sum(I[p-N:p]) for p in [N, len(I)-N)."""
    c = np.concatenate(([0.0], np.cumsum(I.astype(np.float64))))
    p = np.arange(N, len(I) - N)
    return (c[p + N + 1] - c[p + 1]) - (c[p] - c[p - N])


class TestCoarseMatchedFilter:
    def _run(self, mf, sig, rtp0=1_000, gap_at=None, gap=0):
        seen_I, seen_rtp, ys, yrtp = [], [], [], []
        orig_append = mf._win_append
        orig_fold = mf._fold_accumulate

        def rec_append(I_batch, rtp_batch):
            seen_I.append(np.array(I_batch, dtype=np.float32))
            seen_rtp.append(np.array(rtp_batch))
            return orig_append(I_batch, rtp_batch)

        def rec_fold(y, rtp):
            ys.append(np.array(y, dtype=np.float64))
            yrtp.append(np.array(rtp))
            return orig_fold(y, rtp)

        mf._win_append = rec_append
        mf._fold_accumulate = rec_fold
        last = []
        for pos, b in _feed_plan(len(sig)):
            r = rtp0 + pos + (gap if gap_at is not None and pos >= gap_at else 0)
            mf.process_samples(sig[pos:pos + b], r)
            last.append((int(mf._rtp_buf[-1]), r + b - 1))
        return (np.concatenate(seen_I), np.concatenate(seen_rtp),
                np.concatenate(ys), np.concatenate(yrtp), last)

    def test_output_matches_brute_force_boxcar(self):
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60)
        sig = _signal(40.0)          # > the window store: compaction runs
        I, rtp, y, yrtp, _ = self._run(mf, sig)
        N = SR // 2
        want = _oracle_y(I, N)
        assert len(y) == len(want)
        np.testing.assert_allclose(y, want, rtol=0, atol=1e-9 * np.max(np.abs(want)))
        np.testing.assert_array_equal(yrtp, rtp[N:len(rtp) - N])

    def test_rtp_gap_keeps_the_window_continuous(self):
        """A gap in RTP does not break the window: the MF runs over the
        samples as delivered, as before."""
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60)
        sig = _signal(12.0)
        I, rtp, y, yrtp, _ = self._run(mf, sig, gap_at=40_000, gap=777)
        N = SR // 2
        np.testing.assert_allclose(y, _oracle_y(I, N), rtol=0,
                                   atol=1e-9 * np.max(np.abs(y)))
        np.testing.assert_array_equal(yrtp, rtp[N:len(rtp) - N])

    def test_reset_starts_a_fresh_window(self):
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60)
        sig = _signal(6.0)
        self._run(mf, sig)
        mf.reset()
        I, rtp, y, yrtp, _ = self._run(mf, sig, rtp0=500_000)
        N = SR // 2
        # Only the post-reset stream counts: the first N outputs need a
        # full window again.
        np.testing.assert_allclose(y[-(len(I) - 2 * N):], _oracle_y(I, N),
                                   rtol=0, atol=1e-9 * np.max(np.abs(y)))

    def test_rtp_buf_last_is_the_newest_rtp(self):
        """core_recorder_v2 reads _t6_calibrator._rtp_buf[-1]."""
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60)
        *_, last = self._run(mf, _signal(20.0))
        assert all(got == want for got, want in last)

    def test_cumsum_touches_only_the_batch(self, monkeypatch):
        spy = _NpSpy()
        monkeypatch.setattr(mf_mod, "np", spy)
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60)
        sig = _signal(10.0)
        for pos in range(0, len(sig), 1740):
            mf.process_samples(sig[pos:pos + 1740], pos)
        assert spy.cumsum_lens, "the MF should still use a prefix sum"
        assert max(spy.cumsum_lens) <= 1740


class TestCoarseFold:
    def _ref(self, mf, y, rtp):
        acc = np.zeros(SR)
        cnt = np.zeros(SR, dtype=np.int32)
        idx = (rtp % SR).astype(np.int64)
        contrib = np.where(((rtp // SR) & 1) == 0, y, -y)
        np.add.at(acc, idx, contrib)
        np.add.at(cnt, idx, 1)
        return acc, cnt

    @pytest.mark.parametrize("start,n,gap", [
        (100, 1740, 0),             # inside one second
        (SR - 500, 1740, 0),        # wraps the fold index
        (SR - 500, 1740, 300),      # RTP gap: np.add.at fallback
    ])
    def test_fold_matches_add_at(self, start, n, gap):
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=600)
        mf._costas_locked = True
        rng = np.random.default_rng(7)
        y = rng.standard_normal(n)
        rtp = np.arange(n, dtype=np.int64) + start
        rtp[n // 2:] += gap
        mf._fold_accumulate(y, rtp)
        acc, cnt = self._ref(mf, y, rtp)
        np.testing.assert_array_equal(mf._fold_acc, acc)
        np.testing.assert_array_equal(mf._fold_cnt, cnt)

    def test_contiguous_batch_skips_add_at(self, monkeypatch):
        spy = _NpSpy()
        monkeypatch.setattr(mf_mod, "np", spy)
        mf = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=600)
        mf._costas_locked = True
        mf._fold_accumulate(np.ones(1740), np.arange(1740, dtype=np.int64) + SR - 100)
        assert spy.add_at_calls == 0


class TestPeakLoop:
    def test_results_same_with_debug_capture_on_and_off(self, tmp_path):
        """With debug off, below-threshold peaks drop before the loop; the
        loop only skipped them, so every result stays the same."""
        sig = _signal(30.0, noise=0.4)
        off = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60)
        on = BpskPpsCalibratorMF(SR, costas_loop_bw_hz=1.0, fold_seconds=60,
                                 debug_dump_path=str(tmp_path / "dbg.npz"),
                                 debug_dump_seconds=1e9)
        for pos in range(0, len(sig), 1740):
            b = sig[pos:pos + 1740]
            assert repr(off.process_samples(b, pos)) == repr(on.process_samples(b, pos))
        assert (off.pps_consecutive, off._last_edge_rtp, off._peak_running) == \
               (on.pps_consecutive, on._last_edge_rtp, on._peak_running)


class TestFineStageFold:
    def _ref(self, chunks_start, chunks):
        acc = np.zeros(SR, complex)
        cnt = np.zeros(SR)
        acc_e, cnt_e = np.zeros(SR, complex), np.zeros(SR)
        acc_o, cnt_o = np.zeros(SR, complex), np.zeros(SR)
        pos = chunks_start
        for c in chunks:
            k = pos + np.arange(len(c))
            idx, sec = k % SR, k // SR
            sign = 1.0 - 2.0 * (sec & 1)
            contrib = c.astype(np.complex128) * sign
            np.add.at(acc, idx, contrib)
            np.add.at(cnt, idx, 1)
            e = sign > 0
            np.add.at(acc_e, idx[e], contrib[e])
            np.add.at(cnt_e, idx[e], 1)
            np.add.at(acc_o, idx[~e], contrib[~e])
            np.add.at(cnt_o, idx[~e], 1)
            pos += len(c)
        return acc, cnt, acc_e, cnt_e, acc_o, cnt_o

    def test_fold_matches_add_at(self):
        st = BpskEdgeFineStage(SR, fold_seconds=30)
        rng = np.random.default_rng(11)
        sizes = [1740, 3, SR - 1000, 2 * SR + 17, 1740, 500]   # one > 1 s
        chunks = [(rng.standard_normal(s) + 1j * rng.standard_normal(s)).astype(np.complex64)
                  for s in sizes]
        pos = 0
        for c in chunks:
            st.process_samples(c, pos)
            pos += len(c)
        assert pos < 30 * SR      # still inside the first fold
        want = self._ref(0, chunks)
        got = (st._acc, st._cnt, st._acc_even, st._cnt_even, st._acc_odd, st._cnt_odd)
        for g, w in zip(got, want):
            np.testing.assert_array_equal(g, w)

    def test_chunks_up_to_a_second_skip_add_at(self, monkeypatch):
        spy = _NpSpy()
        monkeypatch.setattr(fine_mod, "np", spy)
        st = BpskEdgeFineStage(SR, fold_seconds=30)
        sig = _signal(5.0)
        for pos in range(0, len(sig), 1740):
            st.process_samples(sig[pos:pos + 1740], pos)
        assert spy.add_at_calls == 0
