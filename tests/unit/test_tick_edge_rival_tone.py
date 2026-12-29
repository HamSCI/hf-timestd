"""A shared-channel tick carries a station's name only where that station's
own tone answers.

2026-12-28: on every station checked that hears WWV well, the WWVH rows were
WWV's own tick, 8-9 dB down and about 2.6 ms late, where the path says 19 ms.
A 5 ms burst is about 200 Hz wide, so the 1200 Hz template answers a 1000 Hz
tick in two side lobes, and the +/-20 ms search for WWVH reaches back to them.
"""
from __future__ import annotations

import numpy as np
import pytest

from hf_timestd.core.buffer_timing import BufferTiming
from hf_timestd.core.tick_edge_detector import TickEdgeDetector

SR = 24000
MINUTE = 1_800_000_000
# Path delays in ms: the Midwest, then the California coast.
MIDWEST = {'WWV': 3.7, 'WWVH': 21.4}
COAST = {'WWV': 12.5, 'WWVH': 21.3}
TONE = {'WWV': 1000.0, 'WWVH': 1200.0}


def _minute(levels, delays, noise=0.1, seed=3):
    rng = np.random.default_rng(seed)
    audio = noise * rng.standard_normal(62 * SR)
    t = np.arange(int(0.005 * SR)) / SR
    for sec in range(1, 60):
        if sec in (29, 59):
            continue
        for st, level in levels.items():
            i = int(round((sec + delays[st] / 1000.0) * SR))
            audio[i:i + len(t)] += level * np.sin(2 * np.pi * TONE[st] * t)
    return audio


def _detect(audio, station, delays, dedicated=False):
    timing = BufferTiming(sample0_utc=MINUTE, sample_rate=SR, source='rtp_gps',
                          n_snapshots_used=1, jitter_ms=0.0)
    return TickEdgeDetector(SR).detect_edges(
        audio, station, 5, timing, delays[station] / 1000.0,
        is_dedicated_channel=dedicated)


@pytest.mark.parametrize('noise', [0.02, 0.1, 0.5, 1.0])
@pytest.mark.parametrize('delays', [MIDWEST, COAST], ids=['midwest', 'coast'])
@pytest.mark.parametrize('sender,absent', [('WWV', 'WWVH'), ('WWVH', 'WWV')])
def test_one_station_alone_never_times_the_other(sender, absent, delays, noise):
    res = _detect(_minute({sender: 1.0}, delays, noise), absent, delays)
    ok, _ = TickEdgeDetector.timing_admissible(res)
    assert not (ok and res.n_detected >= 5), (
        f"{absent} reported at {res.ensemble_timing_error_ms:+.1f} ms "
        f"from {sender} alone")


@pytest.mark.parametrize('delays', [MIDWEST, COAST], ids=['midwest', 'coast'])
@pytest.mark.parametrize('level', [1.0, 0.32, 0.1])
@pytest.mark.parametrize('weak,strong', [('WWVH', 'WWV'), ('WWV', 'WWVH')])
def test_the_weaker_station_is_found_where_it_is(weak, strong, level, delays):
    """Down to 20 dB below its rival, below where the side lobe sits."""
    audio = _minute({strong: 1.0, weak: level}, delays, noise=0.03)
    res = _detect(audio, weak, delays)
    assert res.n_detected >= 50
    assert abs(res.ensemble_timing_error_ms) < 0.5
    assert TickEdgeDetector.timing_admissible(res)[0]


@pytest.mark.parametrize('station', ['WWV', 'WWVH'])
def test_a_station_alone_loses_no_ticks(station):
    """The check costs a lone, noisy station nothing it had before."""
    audio = _minute({station: 1.0}, MIDWEST, noise=1.0)
    checked = _detect(audio, station, MIDWEST)
    unchecked = _detect(audio, station, MIDWEST, dedicated=True)
    assert checked.n_detected >= unchecked.n_detected - 2
    assert abs(checked.ensemble_timing_error_ms) < 0.5


def test_a_dedicated_channel_is_not_checked(monkeypatch):
    """No WWVH on 20 and 25 MHz: nothing to tell apart, nothing changes."""
    def boom(*_a, **_k):
        raise AssertionError('checked a dedicated channel')
    monkeypatch.setattr(TickEdgeDetector, '_own_tone_mask', boom)
    res = _detect(_minute({'WWV': 1.0}, MIDWEST), 'WWV', MIDWEST, dedicated=True)
    assert res.n_detected >= 50


# --- the shared ruler -------------------------------------------------------

class _Ticks:
    def __init__(self, station, err, snr=20.0, n=50, sigma=0.5):
        self.station, self.ensemble_timing_error_ms = station, err
        self.mean_edge_snr_db, self.n_detected = snr, n
        self.sigma_single_ms = sigma


def _row(station, err):
    return {'station': station, 'timing_error_ms': err}


@pytest.fixture
def shared_engine(tmp_path):
    from hf_timestd.core.metrology_engine import MetrologyEngine
    return MetrologyEngine(
        raw_buffer_dir=tmp_path / "raw", output_dir=tmp_path / "out",
        channel_name="SHARED_5000", frequency_hz=5_000_000,
        receiver_grid="EM38", precise_lat=38.9, precise_lon=-92.1)


def _names(rows):
    return [r['station'] for r in rows]


def test_a_row_the_stronger_station_contradicts_is_withheld(shared_engine):
    """WWV's tone coming back on after its tick, read as WWVH (AC0G-ND)."""
    ticks = {'WWV': _Ticks('WWV', -0.5, 33.0), 'WWVH': _Ticks('WWVH', 14.9, 8.7)}
    rows = [_row('WWV', -0.5), _row('WWVH', 14.9)]
    assert _names(shared_engine._drop_rows_off_the_shared_ruler(rows, ticks)) == ['WWV']
    assert set(ticks) == {'WWV'}        # nor does the tick table get it


def test_the_reference_is_the_stronger_station_not_wwv(shared_engine):
    ticks = {'WWV': _Ticks('WWV', 15.0, 9.0), 'WWVH': _Ticks('WWVH', 0.3, 28.0)}
    rows = [_row('WWV', 15.0), _row('WWVH', 0.3)]
    assert _names(shared_engine._drop_rows_off_the_shared_ruler(rows, ticks)) == ['WWVH']


def test_the_steadier_station_outranks_the_louder(shared_engine):
    """KFS-OMNI, 2026-12-27 13:00Z: smeared energy 0.7 dB above WWVH."""
    ticks = {'WWV': _Ticks('WWV', 7.5, 13.8, sigma=4.6),
             'WWVH': _Ticks('WWVH', -4.5, 13.1, sigma=0.7)}
    rows = [_row('WWV', 7.5), _row('WWVH', -4.5)]
    assert _names(shared_engine._drop_rows_off_the_shared_ruler(rows, ticks)) == ['WWVH']


@pytest.mark.parametrize('fault_ms', [0.0, 40.0, -70.0])
def test_a_clock_fault_moves_both_and_hides_neither(shared_engine, fault_ms):
    ticks = {'WWV': _Ticks('WWV', fault_ms, 30.0),
             'WWVH': _Ticks('WWVH', fault_ms + 3.0, 15.0)}
    rows = [_row('WWV', fault_ms), _row('WWVH', fault_ms + 3.0)]
    assert _names(shared_engine._drop_rows_off_the_shared_ruler(rows, ticks)) == ['WWV', 'WWVH']
    assert set(ticks) == {'WWV', 'WWVH'}


@pytest.mark.parametrize('ref', [_Ticks('WWV', 0.0, n=5), _Ticks('WWV', 0.0, sigma=11.0)],
                         ids=['too few ticks', 'scatter like noise'])
def test_without_trustworthy_ticks_nothing_is_withheld(shared_engine, ref):
    rows = [_row('WWV', 0.0), _row('WWVH', 30.0)]
    assert shared_engine._drop_rows_off_the_shared_ruler(rows, {'WWV': ref}) == rows


# --- offsets learned from the side lobe --------------------------------------

def _write_state(root, checked):
    import json
    import time
    cal = {k: dict(station=k.split('_')[0], frequency_mhz=5.0, offset_ms=v,
                   uncertainty_ms=0.1, n_samples=9000, last_updated=time.time(),
                   hardware_offset_ms=v, hardware_converged=True)
           for k, v in (('WWV_5.00', 0.4), ('WWVH_5.00', 15.6))}
    if checked:
        cal['_tick_tone_check'] = True
    (root / 'state').mkdir()
    (root / 'state' / 'broadcast_calibration.json').write_text(json.dumps(cal))


@pytest.mark.parametrize('checked,kept', [(False, {'WWV_5.00'}),
                                          (True, {'WWV_5.00', 'WWVH_5.00'})])
def test_old_wwvh_offsets_are_dropped_once(tmp_path, checked, kept):
    import json
    from hf_timestd.core.broadcast_kalman_filter import BroadcastKalmanFilter
    from hf_timestd.core.multi_broadcast_fusion import MultiBroadcastFusion
    _write_state(tmp_path, checked)
    probe = MultiBroadcastFusion(receiver_lat=38.9, receiver_lon=-92.1,
                                 data_root=tmp_path / 'probe')
    rel = probe.broadcast_kalman_state_dir.relative_to(tmp_path / 'probe')
    for st in ('WWV', 'WWVH'):
        BroadcastKalmanFilter(f'{st}_5.00', st, 5.0).save_state(tmp_path / rel / 'l1')

    fu = MultiBroadcastFusion(receiver_lat=38.9, receiver_lon=-92.1, data_root=tmp_path)
    assert set(fu.calibration) == kept
    left = {p.name.split('_kalman')[0] for p in (tmp_path / rel / 'l1').glob('*.json')}
    assert left == kept
    fu._save_calibration()
    saved = json.loads((tmp_path / 'state' / 'broadcast_calibration.json').read_text())
    assert saved['_tick_tone_check'] is True
