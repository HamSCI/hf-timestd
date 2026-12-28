#!/usr/bin/env python3
"""find_fold_peaks measures every width in bulk; the peaks must be the ones the
plain walk, one sample at a time, would find."""

import numpy as np
import pytest

from hf_timestd.core import registration_acquirer as ra

SR = 24000


def _plain_walk(profile, sample_rate, band):
    """The definition: strongest first, each walked to half its height."""
    dev = profile - np.median(profile)
    mad = np.median(np.abs(dev)) * 1.4826
    n = len(dev)
    n_eff = max(16.0, n * 2.0 * ra.ENVELOPE_LPF_HZ / sample_rate)
    thr = mad * max(10 ** (ra.ACQ_MIN_FOLD_SNR_DB / 20.0),
                    np.sqrt(2.0 * np.log(n_eff)) + 1.0)
    sep = int(ra.PEAK_MIN_SEPARATION_MS * sample_rate / 1000)
    max_w = int(ra.PEAK_MAX_WIDTH_MS * sample_rate / 1000)
    taken = np.zeros(n, dtype=bool)
    peaks = []
    for idx in np.argsort(dev)[::-1]:
        if dev[idx] < thr:
            break
        if taken[np.arange(idx - sep, idx + sep + 1) % n].any():
            continue
        half, back, fwd = dev[idx] / 2.0, 0, 0
        while dev[(idx - back) % n] > half and back < max_w:
            back += 1
        while dev[(idx + fwd) % n] > half and fwd < max_w:
            fwd += 1
        width = back + fwd
        if width * 1000.0 / sample_rate > ra.PEAK_MAX_WIDTH_MS:
            continue
        onset = (idx - back + 1) % n
        taken[np.arange(onset - sep, onset + width + sep + 1) % n] = True
        peaks.append((onset / sample_rate, float(20 * np.log10(dev[idx] / mad)),
                      width * 1000.0 / sample_rate))
    return sorted(peaks, key=lambda p: -p[1])


def _profile(seed):
    """Noise, ticks (one across the second's edge), and a broad hump."""
    rng = np.random.default_rng(seed)
    t = np.arange(SR)
    p = 1.0 + 0.05 * np.convolve(rng.normal(size=SR), np.ones(30) / 30, "same")
    for k in range(int(rng.integers(0, 5))):
        c = 5 if k == 0 else int(rng.integers(0, SR))
        d = np.minimum((t - c) % SR, (c - t) % SR)
        p += rng.uniform(0.1, 2.0) * np.exp(-0.5 * (d / rng.uniform(20, 90)) ** 2)
    if seed % 2:
        c, w = rng.integers(0, SR), rng.uniform(500, 3000)
        d = np.minimum((t - c) % SR, (c - t) % SR)
        p += rng.uniform(0.1, 1.0) * np.exp(-0.5 * (d / w) ** 2)
    return p


@pytest.mark.parametrize("seed", range(24))
def test_same_peaks_as_the_plain_walk(seed):
    p = _profile(seed)
    got = [(k.position_s, k.snr_db, k.width_ms) for k in ra.find_fold_peaks(p, SR, "wwv")]
    assert got == _plain_walk(p, SR, "wwv")


def test_the_profiles_do_hold_peaks():
    assert sum(len(ra.find_fold_peaks(_profile(s), SR, "wwv")) for s in range(24)) > 20
