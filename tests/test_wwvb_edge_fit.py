"""The 60-edge fit, against a synthetic minute whose edge we place ourselves."""

import datetime as dt

import numpy as np
import pytest

from hf_timestd.core.wwvb_demod import decode_iq
from hf_timestd.core.wwvb_edge_fit import fit_second_edges
from hf_timestd.core.wwvb_protocol import encode_time_frame

SR = 4000.0
WHEN = dt.datetime(2026, 12, 26, 12, 48, tzinfo=dt.timezone.utc)


def minute(delay_ms, *, snr_db=None, seed=0, lead_s=5, tail_s=5, drop=True):
    """WWVB as NIST describes it: 17 dB drop on the second, phase flip 100 ms
    later, mixed AM bits, a softened edge, an arbitrary carrier phase."""
    from math import erfc

    bits = [0, 1] * lead_s + encode_time_frame(WHEN) + [1, 0] * tail_s
    bits = bits[lead_s:len(bits) - tail_s]
    n = int(len(bits) * SR)
    t = np.arange(n) / SR
    amp = np.ones(n)
    sign = np.ones(n)
    for k, b in enumerate(bits):
        t0 = k + delay_ms / 1e3
        low_s = (0.2, 0.5, 0.8)[k % 3]
        w = 0.28e-3
        near = np.abs(t - t0) < 2.5e-3
        fall = np.array([0.5 * erfc((t0 - x) / w) for x in t[near]])
        inside = (t >= t0) & (t < t0 + low_s)
        amp[inside & ~near] = 0.141
        amp[near] = 1 - 0.859 * fall
        sign[t >= t0 + 0.1] = -1.0 if b else 1.0
    if not drop:
        amp[:] = 1.0
    iq = amp * sign * np.exp(1j * 1.234)
    if snr_db is not None:
        rng = np.random.default_rng(seed)
        s = 10 ** (-snr_db / 20) / np.sqrt(2)
        iq = iq + s * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return iq.astype(np.complex64), lead_s * SR


@pytest.mark.parametrize("delay_ms", [4.0, 4.07, 4.125, 4.2])
def test_recovers_a_fraction_of_a_sample(delay_ms):
    iq, s0 = minute(delay_ms)
    fit = fit_second_edges(iq, s0 + 16, SR)
    assert (fit.sample - s0) / SR * 1e3 == pytest.approx(delay_ms, abs=0.003)
    assert fit.seconds_used == 60


@pytest.mark.parametrize("off", [-24, -7, 7, 24])
def test_answer_does_not_depend_on_the_coarse_mark(off):
    iq, s0 = minute(4.07, snr_db=13)
    ref = fit_second_edges(iq, s0 + 16, SR).sample
    assert fit_second_edges(iq, s0 + 16 + off, SR).sample == pytest.approx(ref, abs=0.01)


def test_stated_sigma_matches_the_scatter():
    errs, sig = [], []
    for seed in range(30):
        iq, s0 = minute(4.07, snr_db=10, seed=seed)
        fit = fit_second_edges(iq, s0 + 16, SR)
        errs.append((fit.sample - s0) / SR * 1e3 - 4.07)
        sig.append(fit.sigma_ms)
    assert abs(np.mean(errs)) < 0.01
    assert 0.6 < np.std(errs) / np.median(sig) < 1.6


def test_no_edge_no_answer():
    iq, s0 = minute(4.07, snr_db=10, drop=False)
    assert fit_second_edges(iq, s0 + 16, SR) is None
    rng = np.random.default_rng(1)
    noise = (rng.standard_normal(280000) + 1j * rng.standard_normal(280000)).astype(np.complex64)
    assert fit_second_edges(noise, s0, SR) is None


def test_too_short_no_answer():
    iq, s0 = minute(4.07)
    assert fit_second_edges(iq[: int(s0 + 10 * SR)], s0, SR) is None


def test_one_static_crash_does_not_move_the_mark():
    iq, s0 = minute(4.07, snr_db=13)
    ref = fit_second_edges(iq, s0 + 16, SR).sample
    rng = np.random.default_rng(3)
    a, b = int(s0 + 20.85 * SR), int(s0 + 21.01 * SR)
    iq[a:b] += 30 * (rng.standard_normal(b - a) + 1j * rng.standard_normal(b - a))
    assert fit_second_edges(iq, s0 + 16, SR).sample == pytest.approx(ref, abs=0.05)


def test_decoded_frame_carries_the_fitted_mark():
    iq, s0 = minute(4.07, snr_db=13)
    frames = [f for f in decode_iq(iq, SR).frames if f.frame.minute_of_frame == WHEN]
    assert len(frames) == 1
    assert (frames[0].boundary_sample - s0) / SR * 1e3 == pytest.approx(4.07, abs=0.05)
    assert 0 < frames[0].boundary_sigma_ms < 0.05
    assert frames[0].seconds_used == 60
