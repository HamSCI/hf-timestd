"""An adopted pair must not outlive the signed 32-bit reach of the counter.

B4, 2026-11-28: radiod started at 20:33Z on the 27th and the recorder
adopted one pair.  At 21:24:17Z the counter stood 2**31 samples past it
(24 h 51 m at 24 kHz).  The signed difference turned negative, every
channel labelled its samples 178,957 s early, and the archive lost 302 s
until revalidation adopted radiod's current pair.

The recorder now moves the pair along its own line, by whole seconds,
long before that: the same UTC for every sample, a younger reference.
"""
import threading
import types

import numpy as np
import pytest

from hf_timestd.core.binary_archive_writer import BinaryArchiveConfig, BinaryArchiveWriter
from hf_timestd.core.leap_second import get_current_gps_leap_seconds
from hf_timestd.core.native_anchor import LabelAnchor, NativeAnchor
from hf_timestd.core.offset_judge import OffsetJudge
from hf_timestd.core.ring_buffer_reader import _rtp_delta_signed
from hf_timestd.core.rtp_domain import ROLL_AFTER_SAMPLES
from hf_timestd.core.stream_recorder_v2 import StreamRecorderV2

SR = 24000
HALF = 2**31
TICK = 60 * SR                       # the recorder's revalidation interval
T0 = 1795811580                      # 2026-11-27 20:33Z
KEY = ("hf-status.local", 0xABCD1234)
SNAPS = [1000, 2**32 - 5 * SR]       # the second also crosses the 2**32 seam


def _gps_ns(unix_s):
    return int(round((unix_s - 315964800 + get_current_gps_leap_seconds()) * 1e9))


def _writer(tmp_path):
    w = BinaryArchiveWriter(BinaryArchiveConfig(
        channel_name="roll", frequency_hz=10e6, sample_rate=SR,
        output_dir=tmp_path / "raw_buffer", file_duration_sec=60,
        compression="none"))
    w._check_disk_space = lambda *a, **k: True
    return w


class Ring:
    def __init__(self):
        self.anchor = self.raw = None
        self.writes = 0

    def update_anchor(self, gps_time_ns, rtp_timesnap):
        self.anchor = (gps_time_ns, rtp_timesnap)
        self.writes += 1

    def update_raw_pair(self, gps_time_ns, rtp_timesnap):
        self.raw = (gps_time_ns, rtp_timesnap)


def _unix(pair, rtp):
    return (pair[0] / 1e9 + 315964800 - get_current_gps_leap_seconds()
            + _rtp_delta_signed(rtp, pair[1]) / SR)


def _recorder(writer=None, judge=None, ring=None, provider=None):
    rec = StreamRecorderV2.__new__(StreamRecorderV2)
    rec.config = types.SimpleNamespace(description="roll", sample_rate=SR, ssrc=KEY[1])
    rec.channel_info = None          # no fresh status pair: the roll must not need one
    rec.archive_writer = writer
    rec._offset_judge = judge
    rec._judge_source_key = KEY
    rec.ring_buffer = ring
    rec._ring_anchor_state = None
    rec._ring_label_anchor = None
    rec._label_anchor_provider = provider
    rec._newest_rtp = None
    return rec


def _run(rec, snap, until, each=lambda k, rtp: None):
    """Advance the counter one revalidation tick at a time."""
    for k in range(0, until, TICK):
        rtp = (snap + k) & 0xFFFFFFFF
        each(k, rtp)
        rec._newest_rtp = rtp
        rec.revalidate_radiod_pair()


@pytest.mark.parametrize("snap", SNAPS)
def test_archive_labels_hold_for_four_days(tmp_path, snap):
    w = _writer(tmp_path)
    w.add_timing_snapshot(_gps_ns(T0), snap, pair_age_s=0.0)
    epoch = w.counter_epoch_id
    rec = _recorder(writer=w)
    worst = []
    _run(rec, snap, 2 * 2**32,
         lambda k, rtp: worst.append(abs(w._rtp_to_unix_time(rtp) - (T0 + k / SR))))
    assert max(worst) < 1e-6
    assert w.counter_epoch_id == epoch        # one counter, one epoch
    w.close()


def test_no_samples_lost_across_the_half_period(tmp_path):
    """The field values: the chunk in progress at 2**31 stays whole."""
    import json
    snap = 1000
    w = _writer(tmp_path)
    w.add_timing_snapshot(_gps_ns(T0), snap, pair_age_s=0.0)
    rec = _recorder(writer=w)
    n = SR // 2
    start = HALF - 150 * SR
    start -= (T0 * SR + start) % (60 * SR)    # open on a chunk boundary
    for i in range(300 * 2):
        k = start + i * n
        rtp = (snap + k) & 0xFFFFFFFF
        if i % 120 == 0:
            rec._newest_rtp = rtp
            rec.revalidate_radiod_pair()
        w.write_samples(np.ones(n, np.complex64), rtp)
    w.close()
    sides = [json.loads(p.read_text()) for p in (tmp_path / "raw_buffer").rglob("*.json")]
    sides = [s for s in sides if "completeness_pct" in s]
    assert len(sides) == 5
    assert all(s["completeness_pct"] == 100.0 for s in sides)


def test_a_young_pair_is_left_alone(tmp_path):
    w = _writer(tmp_path)
    w.add_timing_snapshot(_gps_ns(T0), 1000, pair_age_s=0.0)
    before = w.current_mapping()
    rec = _recorder(writer=w)
    rec._newest_rtp = 1000 + ROLL_AFTER_SAMPLES - 1
    rec.revalidate_radiod_pair()
    assert w.current_mapping() == before
    w.close()


@pytest.mark.parametrize("snap", SNAPS)
def test_judge_keeps_its_line_and_its_segment(tmp_path, snap):
    mono = [1000.0]
    judge = OffsetJudge(config={"enabled": True}, benches=[],
                        publish_path=tmp_path / "oj.json",
                        time_fn=lambda: T0 + mono[0], mono_fn=lambda: mono[0])
    judge.register_radiod_pair(KEY, _gps_ns(T0), snap, SR, pair_age_s=0.0)
    st = judge._sources[KEY]
    st.ema_offset_ns = 123.0
    rec = _recorder(judge=judge)
    worst = []

    def each(k, rtp):
        mono[0] = 1000.0 + k / SR
        worst.append(abs(st.radiod_utc_of_rtp(rtp) - (T0 + k / SR)))
        worst.append(abs(st.radiod_utc_now(mono[0]) - (T0 + k / SR)))
    _run(rec, snap, 2**32, each)
    assert max(worst) < 1e-5
    assert st.segment_id == 1 and st.ema_offset_ns == 123.0


@pytest.mark.parametrize("snap", SNAPS)
def test_ring_pairs_follow_with_the_applied_offset(snap):
    ring = Ring()
    rec = _recorder(ring=ring)
    offset_ns = -150_000_000
    rec._ring_anchor_state = (_gps_ns(T0), snap, float(offset_ns))
    rec._current_judge_offset_ns = lambda rtp: float(offset_ns)
    ring.update_raw_pair(_gps_ns(T0), snap)
    ring.update_anchor(_gps_ns(T0) + offset_ns, snap)
    worst = []

    def each(k, rtp):
        worst.append(abs(_unix(ring.raw, rtp) - (T0 + k / SR)))
        worst.append(abs(_unix(ring.anchor, rtp) - (T0 + k / SR + offset_ns / 1e9)))
    _run(rec, snap, 2**32, each)
    assert max(worst) < 1e-5
    assert ring.writes <= 6                   # a roll every ~12 h, not every tick


def test_a_steady_label_plane_re_registers_before_it_ages_out():
    """A plane that never moves would leave its first pair in the ring; the
    roll of radiod's pair rewrites it from the current plane."""
    k_now = [0]

    def provider():
        utc_ns = (T0 + k_now[0] // SR) * 10**9
        return LabelAnchor(
            anchor=NativeAnchor(anchor_rtp=(1000 + k_now[0]) & 0xFFFFFFFF,
                                anchor_utc_ns=utc_ns, sample_rate_hz=SR,
                                chain_delay_ns=0, captured_at_utc_ns=utc_ns,
                                captured_via_tier="T3"),
            epoch_id="ep-1", tier="T3", sigma_ns=1e6)
    ring = Ring()
    rec = _recorder(ring=ring, provider=provider)
    rec._ring_anchor_state = (_gps_ns(T0), 1000, 0.0)
    rec.channel_info = None
    rec._update_ring_anchor(_gps_ns(T0), 1000)
    worst = []

    def each(k, rtp):
        worst.append(abs(_unix(ring.anchor, rtp) - (T0 + k / SR)))
        k_now[0] = k
    _run(rec, 1000, 2**32, each)
    assert max(worst) < 1e-5


def test_the_sample_handler_records_the_newest_counter_value(tmp_path):
    from hf_timestd.core.stream_recorder_v2 import StreamRecorderState
    rec = _recorder()
    rec.state = StreamRecorderState.RECORDING
    rec._lock, rec._tap_lock = threading.Lock(), threading.Lock()
    rec._tap_callbacks = []
    rec.batches_received = rec.samples_received = rec.samples_written = 0
    q = types.SimpleNamespace(batch_gaps=[], has_gaps=False, total_gaps_filled=0,
                              completeness_pct=100.0, delivered_rtp_start=2**32 - 100,
                              last_rtp_timestamp=2**32 - 100)
    rec._handle_samples(np.ones(300, np.complex64), q)
    assert rec._newest_rtp == 200
