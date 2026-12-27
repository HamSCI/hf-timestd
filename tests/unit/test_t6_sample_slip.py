"""A single lost ADC sample must be seen, and counted, from the pilot.

The pilot here is built at the channel rate with the slip applied the way the
ADC would: every sample after it is N ADC periods later in the signal, so the
phase steps and the once-per-second edge comes early.
"""
import json
from types import SimpleNamespace

import numpy as np
import pytest

from hf_timestd.core import t6_slip_log
from hf_timestd.core.t6_sample_slip import SampleSlipDetector

SR = 96_000
RATES = {129_600_000: 45_375_000, 64_800_000: 19_425_000}
FULL = 129_600_000


def pilot(seconds, adc=FULL, slips=(), noise=0.007, hz=0.0, seed=0, amp=1.0, block=2 ** 20):
    """``slips``: (time_s, samples_lost) pairs.

    Built ``block`` samples at a time: whole-signal arrays took 4.4 GB for the
    420 s pilot.  The blocks draw the same noise in the same order, so the
    signal does not depend on ``block``."""
    size = int(seconds * SR)
    rng = np.random.default_rng(seed)
    e_re = np.empty(size)                             # all real parts draw first
    for i in range(0, size, block):
        e_re[i:i + block] = rng.standard_normal(min(block, size - i))
    out = np.empty(size, dtype=np.complex64)
    for i in range(0, size, block):
        n = np.arange(i, min(i + block, size), dtype=float)
        lost = np.zeros(n.size)
        for t, count in slips:
            lost[max(int(t * SR) - i, 0):] += count
        when = n / SR + lost / adc
        x = np.mod(when - 0.3137, 1.0)
        side = np.where(np.floor(when - 0.3137).astype(int) % 2 == 0, 1.0, -1.0)
        d = np.where(x < 0.5, x, x - 1.0)             # time from the nearest edge
        rising = np.where(x < 0.5, side, -side)
        data = rising * np.tanh(d * 40_000)           # narrow enough for 96 kHz to carry
        ph = 2 * np.pi * ((RATES[adc] * lost / adc) % 1.0 + hz * n / SR) + 0.7
        e = noise * (e_re[i:i + block] + 1j * rng.standard_normal(n.size))
        out[i:i + block] = amp * (data * np.exp(1j * ph) + e)
    return out


def feed(det, x, rtp=2 ** 32 - 20 * SR):
    events, i, k = [], 0, 0
    while i < x.size:
        n = 1800 if k % 10 == 0 else 1740
        events += det.process(x[i:i + n], (rtp + i) & 0xFFFFFFFF)
        i, k = i + n, k + 1
    return events


def detector(adc=FULL):
    return SampleSlipDetector(SR, RATES[adc], adc)


def kinds(events):
    return [e['kind'] for e in events]


def test_phase_constants():
    a, b = detector(), detector(64_800_000)
    assert (round(a.deg_per_sample), a.period) == (126, 20)
    assert (round(b.deg_per_sample), b.period) == (108, 10)


def test_quiet_pilot_reports_nothing_and_is_watching():
    d = detector()
    assert feed(d, pilot(150)) == []
    s = d.snapshot()
    assert s['watching'] and s['watched_s'] > 135 and s['slips'] == 0


@pytest.mark.parametrize('adc', RATES)
@pytest.mark.parametrize('lost', [1, 2, 3, 10, 13, 1000, 5001, -1])
def test_slip_is_found_at_once_and_counted_exactly(adc, lost):
    d = detector(adc)
    if d.period == 10 and lost in (10,):
        pytest.skip('a whole period at this rate; see the edge-only test')
    ev = feed(d, pilot(190, adc, [(90.123, lost)]))
    assert kinds(ev) == ['slip', 'count']
    at = ((ev[0]['rtp'] - (2 ** 32 - 20 * SR)) & 0xFFFFFFFF) / SR
    assert at == pytest.approx(90.123, abs=0.02)
    assert (ev[1]['verdict'], ev[1]['samples_lost']) == ('exact', lost)
    assert d.snapshot()['samples_lost'] == lost


@pytest.mark.parametrize('adc,lost', [(FULL, 20), (FULL, 100), (64_800_000, 10),
                                      (64_800_000, -20)])
def test_whole_period_slip_is_found_from_the_edge(adc, lost):
    ev = feed(detector(adc), pilot(230, adc, [(90.5, lost)]))
    assert kinds(ev) == ['edge_slip'] and ev[0]['samples_lost'] == lost


def test_slip_on_the_second_edge_is_still_found():
    ev = feed(detector(), pilot(190, slips=[(90.3137, 1)]))
    assert kinds(ev) == ['slip', 'count'] and ev[1]['samples_lost'] == 1


def test_two_slips_before_the_count_add_up():
    ev = feed(detector(), pilot(200, slips=[(90.1, 1), (95.6, 2)]))
    assert kinds(ev) == ['slip', 'slip', 'count'] and ev[2]['samples_lost'] == 3


def test_phase_hit_without_an_edge_shift_is_not_called_a_loss():
    x = pilot(420)
    x[110 * SR:] *= np.exp(1j * np.radians(70))      # fits no small count
    ev = feed(detector(), x)
    assert ev[0]['kind'] == 'slip'
    assert ev[1]['verdict'] == 'unmatched' and ev[1]['samples_lost'] is None


def test_momentary_glitch_is_a_disturbance_not_a_slip():
    x = pilot(60)
    x[40 * SR:int(40.06 * SR)] *= np.exp(1j * 1.5)
    ev = feed(detector(), x)
    assert kinds(ev) == ['disturbance']


def ai6vn_burst(x, at):
    """AI6VN-1, 2026-12-16 03:18:44Z: 0.6 s of growing wobble at 50 Hz, a quiet
    patch inside it, then rapid polarity flips; the phase comes back."""
    x = x.copy()
    t = np.arange(SR) / SR
    wobble = 13.0 * np.minimum(1, t / 0.1) * (1 - (t * 50) % 1)
    wobble[(t > 0.32) & (t < 0.5) | (t > 0.6)] = 0
    flips = np.where((t > 0.64) & (t < 0.95) & ((t * 60) % 1 < 0.5), -1, 1)
    x[int(at * SR):int(at * SR) + SR] *= flips * np.exp(1j * np.radians(wobble))
    return x.astype(np.complex64)


def test_pilot_burst_that_comes_back_is_not_a_slip():
    d = detector()
    ev = feed(d, ai6vn_burst(pilot(80), 40.4))
    assert kinds(ev) == ['disturbance'] and d.watching
    assert d.slips == d.unresolved == d.samples_lost == 0
    assert 'no ADC sample' in t6_slip_log.describe_slip(ev[0])


@pytest.mark.parametrize('at, lost', [(40.7, 1), (41.2, 7), (44.0, 2)])
def test_slip_in_or_after_a_burst_is_still_counted(at, lost):
    d = detector()
    ev = feed(d, ai6vn_burst(pilot(200, slips=[(at, lost)]), 40.4))
    assert kinds(ev)[-2:] == ['slip', 'count']
    assert ev[-1]['verdict'] == 'exact' and d.samples_lost == lost


def polarity_burst(x, at, dwell=0.9, last=0.35):
    """AI6VN-1, 2026-12-16 05:49:16Z: the pilot turns over cleanly, stays so
    long enough to pass for a 10-sample slip, wobbles and turns back."""
    x = x.copy()
    a, b, c = (int(t * SR) for t in (at, at + dwell, at + dwell + last))
    x[a:b] *= -1
    x[b:c] *= np.exp(1j * np.radians(40 * np.sign(np.sin(2 * np.pi * 9 * np.arange(c - b) / SR))))
    return x.astype(np.complex64)


@pytest.mark.parametrize('dwell', [0.5, 0.9, 1.6, 3.0])
def test_polarity_flip_that_turns_back_is_withdrawn(dwell):
    d = detector()
    ev = feed(d, polarity_burst(pilot(120), 60.4, dwell))
    assert kinds(ev)[-1] == 'disturbance' and 'count' not in kinds(ev)
    assert d.slips == d.samples_lost == d.unresolved == 0


@pytest.mark.parametrize('at', [60.7, 61.45, 62.5])
def test_single_sample_lost_in_a_polarity_burst_is_counted(at):
    d = detector()
    ev = feed(d, polarity_burst(pilot(200, slips=[(at, 1)]), 60.4))
    assert (ev[-1]['kind'], ev[-1]['samples_lost'], d.slips) == ('count', 1, 1)


def test_pilot_that_stays_disturbed_is_unresolved():
    x = pilot(60)
    t = np.arange(8 * SR) / SR
    x[40 * SR:48 * SR] *= np.exp(1j * np.radians(60) * np.sin(2 * np.pi * 3 * t))
    assert 'unresolved' in kinds(feed(detector(), x.astype(np.complex64)))


def test_block_zero_filled_by_radiod_is_not_a_slip():
    x = pilot(60)
    x[40 * SR + 700:40 * SR + 700 + 1920] = 0
    d = detector()
    assert feed(d, x) == [] and d.watching


def test_labelled_stream_gap_is_not_a_slip():
    d, x, start = detector(), pilot(60), 1000
    ev = feed(d, x[:40 * SR], start) + feed(d, x[40 * SR + 5000:], start + 40 * SR + 5000)
    assert ev == [] and d.watching


def test_labelled_gap_then_a_new_phase_is_not_a_slip():
    # A channel re-created inside one radiod run (ka9q-radio #331), or a
    # resequencer give-up: the RTP labels count the missing samples, but the
    # new downconverter starts at a new phase.  Nothing was lost before USB.
    d, x, start = detector(), pilot(90), 1000
    cut, back = 40 * SR, 40 * SR + SR // 10
    after = (x[back:] * np.exp(1j * np.deg2rad(50))).astype(np.complex64)
    ev = feed(d, x[:cut], start) + feed(d, after, start + back)
    assert [e for e in ev if e['kind'] in ('slip', 'count', 'edge_slip')] == []
    assert d.slips == 0 and d.unmatched == 0 and d.watching


def test_samples_lost_inside_a_labelled_gap_are_still_found_from_the_edge():
    d = detector()
    x = pilot(230, FULL, [(90.05, 20)])
    cut, back = 90 * SR, 90 * SR + SR // 10
    ev = feed(d, x[:cut], 1000) + feed(d, x[back:], 1000 + back)
    assert kinds(ev) == ['edge_slip'] and ev[0]['samples_lost'] == 20


@pytest.mark.parametrize('kw,reason', [
    (dict(noise=3.0), 'pilot too weak'),
    (dict(hz=0.5), 'pilot off frequency'),
])
def test_bad_pilot_is_not_watching(kw, reason):
    d = detector()
    assert feed(d, pilot(30, **kw)) == []
    assert not d.watching and d.not_watching_reason == reason


def test_noise_alone_never_claims_to_watch():
    d = detector()
    assert feed(d, pilot(60, amp=1.0, noise=1.0) - pilot(60, noise=0)) == []
    assert not d.watching and d.watched_s == 0


def test_pilot_that_stops_is_noticed():
    x = pilot(60)
    rng = np.random.default_rng(3)
    n = x.size - 30 * SR
    x[30 * SR:] = (0.01 * (rng.standard_normal(n) + 1j * rng.standard_normal(n)))
    d = detector()
    feed(d, x)
    assert not d.watching


def test_log_row_and_wording(tmp_path):
    ev = feed(detector(), pilot(190, slips=[(90.1, 1)]))
    p = tmp_path / 'state' / 's.jsonl'
    assert all(t6_slip_log.record_slip(e, p) for e in ev)
    rows = [json.loads(r) for r in p.read_text().splitlines()]
    assert [r['kind'] for r in rows] == ['slip', 'count']
    assert '+1 ADC samples lost' in t6_slip_log.describe_slip(ev[1])
    for e in ev:
        assert 'SLIP' in t6_slip_log.describe_slip(e)


def recorder():
    from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
    r = CoreRecorderV2.__new__(CoreRecorderV2)
    r._t6_slip_said = None
    r._t6_anomaly = None
    return r


def test_recorder_reports_a_dead_detector_as_not_watching():
    r = recorder()
    r._t6_start_slip_detector(SimpleNamespace(
        adc_hz=None, tx_hz=84_225_000, frequency_hz=19_425_000), {'sample_rate': SR})
    assert r._t6_slip.adc_hz == 64_800_000      # rate inferred from the alias
    r._t6_slip.process = lambda *a: 1 / 0
    r._t6_watch_slips(np.ones(10, np.complex64), SimpleNamespace(delivered_rtp_start=0))
    s = r._t6_slip_status()
    assert s['watching'] is False and 'failed' in s['not_watching_reason']


def test_recorder_logs_and_records_a_slip(monkeypatch, caplog):
    from hf_timestd.core import core_recorder_v2 as m
    r, rows = recorder(), []
    monkeypatch.setattr(m, 'record_slip', rows.append)
    r._t6_start_slip_detector(SimpleNamespace(
        adc_hz=FULL, tx_hz=84_225_000, frequency_hz=45_375_000), {'sample_rate': SR})
    x = pilot(20, slips=[(15.2, 1)])
    for i in range(0, x.size, 1920):
        r._t6_watch_slips(x[i:i + 1920], SimpleNamespace(delivered_rtp_start=i))
    assert kinds(rows) == ['slip']
    assert 'T6 SAMPLE SLIP at rtp' in caplog.text
    assert r._t6_slip_status()['slips'] == 1


@pytest.mark.parametrize('adc', RATES)
def test_step_direction_from_adc_samples(adc):
    """From the 84.225 MHz carrier itself: sample it at the ADC rate, lose one
    sample, mix down by sample count as radiod does, and read the step."""
    k = np.arange(400_001)
    rf = np.cos(2 * np.pi * ((84_225_000 * k % adc) / adc) + 0.4)
    got = np.delete(rf, 200_000)                    # what reaches radiod
    n = np.arange(got.size)
    iq = got * np.exp(-2j * np.pi * ((RATES[adc] * n % adc) / adc))
    turn = np.degrees(np.angle(iq[200_000:].mean() * np.conj(iq[:200_000].mean())))
    want = (detector(adc).deg_per_sample + 180) % 360 - 180
    assert turn == pytest.approx(want, abs=0.5)
