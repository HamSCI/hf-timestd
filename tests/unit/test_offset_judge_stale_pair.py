"""A radiod status pair carries its age into the Offset Judge.

Course-check finding G1 (ledger offset-judge-stale-pair, 2026-12-15): the
judge reads radiod's clock as ``gps_unix + (mono_now - mono_at_pair)`` and
took every pair as received at the moment of registration.  On a radiod
with no static channels (Firebat) the status group carries only the
replies to the client's 30 s LIFETIME keepalive, so the 60.45 s
revalidation tick registered pairs 0-30 s old and the judge read their age
as radiod's offset: a 0-30 s sawtooth, inherited by the ring anchor.

The recorder now stamps each pair when it reaches this host, on the
monotonic clock, and every registration passes the pair's age.
"""
from __future__ import annotations

import time
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ka9q.discovery import ChannelInfo

from hf_timestd.core import offset_judge as oj
from hf_timestd.core.anchor_pair import MAX_STATUS_PAIR_AGE_S, PairReceipts
from hf_timestd.core.binary_archive_writer import (
    BinaryArchiveConfig, BinaryArchiveWriter,
)
from hf_timestd.core.stream_recorder_v2 import (
    StreamRecorderConfig, StreamRecorderV2,
)

SR = 24_000
STREAM = "firebat-status.local"
SSRC = 0x1234
KEY = (STREAM, SSRC)
WALL0 = 1_790_000_000.0
SNAP0 = 1_000_000
TOL_NS = 1e6          # 1 ms: the judged offset must stay at the ms scale


def unix_to_gps_ns(unix_s: float) -> int:
    guess = int((unix_s - 315964800) * 1e9)
    back = oj.gps_time_ns_to_unix(guess)
    return guess + int(round((unix_s - back) * 1e9))


class FakeClock:
    def __init__(self, wall: float = WALL0, mono: float = 5000.0):
        self.wall = wall
        self.mono_v = mono

    def time(self) -> float:
        return self.wall

    def mono(self) -> float:
        return self.mono_v

    def advance(self, dt: float) -> None:
        self.wall += dt
        self.mono_v += dt


class FakeBench:
    """A truthful T4 bench: true UTC is the fake wall clock."""

    def __init__(self, clock):
        self.clock = clock

    def poll(self):
        return oj.BenchReading(tier="T4", utc=self.clock.wall,
                               sigma_ns=1e5, mono=self.clock.mono_v)


class FakeListener:
    """ka9q StatusListener stand-in: delivers a status the way the real one
    does -- ``update_anchor`` on the registered ChannelInfo, then the
    per-SSRC callbacks."""

    def __init__(self):
        self.channels = {}
        self.callbacks = {}

    def register_channel(self, ci):
        self.channels[ci.ssrc] = ci

    def add_callback(self, ssrc, cb):
        self.callbacks.setdefault(ssrc, []).append(cb)

    def remove_callback(self, ssrc, cb):
        try:
            self.callbacks.get(ssrc, []).remove(cb)
        except ValueError:
            pass

    def deliver(self, ssrc, gps_ns, snap):
        ci = self.channels[ssrc]
        ci.update_anchor(gps_ns, snap)
        for cb in list(self.callbacks.get(ssrc, ())):
            cb(ci)


class FakeRing:
    def __init__(self):
        self.anchors = []
        self.raw = []

    def update_anchor(self, gps_time_ns, rtp_timesnap):
        self.anchors.append((int(gps_time_ns), int(rtp_timesnap)))

    def update_raw_pair(self, gps_time_ns, rtp_timesnap):
        self.raw.append((int(gps_time_ns), int(rtp_timesnap)))


def honest_pair(clock):
    """radiod's truthful pair for the counter as it stands now."""
    snap = (SNAP0 + int(round((clock.wall - WALL0) * SR))) & 0xFFFFFFFF
    return unix_to_gps_ns(clock.wall), snap


def make_ci(gps_ns, snap):
    return ChannelInfo(ssrc=SSRC, preset="iq", sample_rate=SR,
                       frequency=10e6, snr=0.0,
                       multicast_address="239.1.2.3", port=5004,
                       gps_time=gps_ns, rtp_timesnap=snap)


def make_judge(clock, tmp_path):
    return oj.OffsetJudge(
        config={"enabled": True}, benches=[FakeBench(clock)],
        publish_path=tmp_path / "offset_judge.json",
        time_fn=clock.time, mono_fn=clock.mono,
    )


def make_recorder(clock, judge, control=None):
    cfg = StreamRecorderConfig(
        ssrc=None, frequency_hz=10e6, sample_rate=SR, preset="iq",
        encoding=4, agc_enable=0, gain=0.0, description="TEST_10_MHz",
        output_dir=Path("/tmp"), receiver_grid="AA00aa", station_config={},
        archive=False, ring_seconds=0,
    )
    rec = StreamRecorderV2(config=cfg, control=control or MagicMock(),
                           offset_judge=judge, status_stream=STREAM)
    rec._pair_receipts = PairReceipts(mono_fn=clock.mono)
    rec._set_filter_edges = MagicMock()
    return rec


def wire(rec):
    """What ensure_channel's return does: key the judge by (stream, ssrc)."""
    rec.config.ssrc = SSRC
    rec._wire_offset_judge()


def make_writer(tmp_path, clock, judge=None, key=None):
    cfg = BinaryArchiveConfig(
        channel_name="TEST_10_MHz", frequency_hz=10e6, sample_rate=SR,
        output_dir=tmp_path / "raw", compression="none", file_duration_sec=2,
    )
    w = BinaryArchiveWriter(cfg, offset_judge=judge, source_key=key)
    w._mono = clock.mono
    return w


def judged_offset_ns(judge, snap):
    v = judge.offset_for(KEY, snap)
    assert v is not None, "the judge holds no verdict for the source"
    return v.offset_ns


# ── the judge's own contract ─────────────────────────────────────────

def test_register_radiod_pair_has_no_default_age(tmp_path):
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    gps, snap = honest_pair(clock)
    with pytest.raises(TypeError):
        judge.register_radiod_pair(KEY, gps, snap, SR)


# ── the recorder stamps receipt; the tick passes the age ─────────────

def test_pair_registered_30s_after_receipt_judges_zero(tmp_path):
    """The Firebat case: a pair received 30 s before the tick."""
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    rec = make_recorder(clock, judge)
    wire(rec)
    gps, snap = honest_pair(clock)
    rec.channel_info = make_ci(gps, snap)     # received now
    clock.advance(30.0)
    rec.revalidate_radiod_pair()
    judge.tick()
    assert abs(judged_offset_ns(judge, snap)) < TOL_NS


def test_listener_callback_stamps_receipt(tmp_path):
    """A pair refreshed in place by the STATUS listener is aged from the
    listener's delivery, not from the tick."""
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    listener = FakeListener()
    control = MagicMock()
    control.start_status_listener.return_value = listener
    rec = make_recorder(clock, judge, control=control)
    wire(rec)
    rec.channel_info = make_ci(*honest_pair(clock))
    rec._register_with_status_listener()
    clock.advance(12.0)
    gps, snap = honest_pair(clock)
    listener.deliver(SSRC, gps, snap)          # radiod answers a keepalive
    clock.advance(25.0)
    rec.revalidate_radiod_pair()
    judge.tick()
    assert abs(judged_offset_ns(judge, snap)) < TOL_NS


def test_listener_callback_registered_once_per_ssrc(tmp_path):
    clock = FakeClock()
    listener = FakeListener()
    control = MagicMock()
    control.start_status_listener.return_value = listener
    rec = make_recorder(clock, None, control=control)
    rec.channel_info = make_ci(*honest_pair(clock))
    rec._register_with_status_listener()
    rec._register_with_status_listener()       # channel re-created
    assert len(listener.callbacks[SSRC]) == 1


def test_listener_without_add_callback_is_tolerated(tmp_path):
    """A listener that cannot call back leaves in-place pairs unstamped;
    wiring must not raise."""
    clock = FakeClock()
    listener = types.SimpleNamespace(register_channel=lambda ci: None)
    control = MagicMock()
    control.start_status_listener.return_value = listener
    rec = make_recorder(clock, None, control=control)
    rec.channel_info = make_ci(*honest_pair(clock))
    rec._register_with_status_listener()


# ── the bound ────────────────────────────────────────────────────────

def test_pair_older_than_bound_is_not_registered(tmp_path):
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    rec = make_recorder(clock, judge)
    wire(rec)
    rec.channel_info = make_ci(*honest_pair(clock))
    clock.advance(MAX_STATUS_PAIR_AGE_S + 5.0)
    rec.revalidate_radiod_pair()
    assert KEY not in judge._sources


def test_pair_within_bound_is_registered(tmp_path):
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    rec = make_recorder(clock, judge)
    wire(rec)
    rec.channel_info = make_ci(*honest_pair(clock))
    clock.advance(MAX_STATUS_PAIR_AGE_S - 5.0)
    rec.revalidate_radiod_pair()
    assert KEY in judge._sources


def test_unstamped_pair_is_not_registered(tmp_path):
    """A pair changed in place with no receipt on record has no known age."""
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    rec = make_recorder(clock, judge)
    wire(rec)
    ci = make_ci(*honest_pair(clock))
    rec.channel_info = ci
    clock.advance(10.0)
    ci.update_anchor(*honest_pair(clock))     # nobody stamped this one
    rec.revalidate_radiod_pair()
    assert KEY not in judge._sources


def test_bound_covers_one_keepalive_period():
    """Pairs from a radiod with no static channels arrive every 30 s (the
    LIFETIME keepalive); the bound must admit every one of them."""
    from hf_timestd.core.core_recorder_v2 import RADIOD_LIFETIME_FRAMES
    keepalive_s = max(RADIOD_LIFETIME_FRAMES / 50.0 / 4.0, 1.0)
    assert MAX_STATUS_PAIR_AGE_S > keepalive_s


# ── every call site passes a real age ────────────────────────────────

def test_register_with_seed_passes_age(tmp_path):
    """Seed in register_with: the pair is received at ensure_channel's
    return; 20 s pass before the seed (here inside add_channel)."""
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    gps, snap = honest_pair(clock)
    control = MagicMock()
    control.get_capabilities.return_value = {}
    control.ensure_channel.return_value = make_ci(gps, snap)
    rec = make_recorder(clock, judge, control=control)
    multi = MagicMock()
    multi.add_channel.side_effect = lambda **kw: clock.advance(20.0)
    rec.register_with(multi)
    judge.tick()
    assert abs(judged_offset_ns(judge, snap)) < TOL_NS


def test_register_with_seed_through_writer_passes_age(tmp_path):
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    gps, snap = honest_pair(clock)
    control = MagicMock()
    control.get_capabilities.return_value = {}
    control.ensure_channel.return_value = make_ci(gps, snap)
    rec = make_recorder(clock, judge, control=control)
    w = make_writer(tmp_path, clock)
    rec.archive_writer = w
    try:
        multi = MagicMock()
        multi.add_channel.side_effect = lambda **kw: clock.advance(20.0)
        rec.register_with(multi)
        judge.tick()
        assert abs(judged_offset_ns(judge, snap)) < TOL_NS
    finally:
        w.close()


def test_create_channel_seed_passes_age(tmp_path, monkeypatch):
    """Seed in _create_channel (legacy per-channel stream)."""
    import hf_timestd.core.stream_recorder_v2 as srv2
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    gps, snap = honest_pair(clock)
    control = MagicMock()
    control.get_capabilities.return_value = {}
    control.ensure_channel.return_value = make_ci(gps, snap)

    class SlowStream:
        def __init__(self, **kw):
            pass

        def start(self):
            clock.advance(20.0)

        def stop(self):
            pass

    monkeypatch.setattr(srv2, "RadiodStream", SlowStream)
    rec = make_recorder(clock, judge, control=control)
    rec._running = True
    assert rec._create_channel() is True
    judge.tick()
    assert abs(judged_offset_ns(judge, snap)) < TOL_NS


def test_revalidation_seed_through_writer_passes_age(tmp_path):
    """archive=True: the tick seeds a writer that holds no mapping yet."""
    clock = FakeClock()
    rec = make_recorder(clock, None)
    writer = MagicMock()
    writer.evaluate_pair.return_value = None
    rec.archive_writer = writer
    rec.channel_info = make_ci(*honest_pair(clock))
    clock.advance(20.0)
    rec.revalidate_radiod_pair()
    kw = writer.add_timing_snapshot.call_args.kwargs
    assert kw["pair_age_s"] == pytest.approx(20.0)


def test_pair_step_adoption_passes_age(tmp_path):
    clock = FakeClock()
    rec = make_recorder(clock, None)
    writer = MagicMock()
    writer.current_mapping.return_value = honest_pair(clock)
    rec.archive_writer = writer
    gps, snap = honest_pair(clock)
    rec._adopt_pair_step(gps, snap, "persistent", pair_age_s=17.0)
    kw = writer.add_timing_snapshot.call_args.kwargs
    assert kw["pair_age_s"] == pytest.approx(17.0)


def test_writer_relays_age_to_judge(tmp_path):
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    w = make_writer(tmp_path, clock, judge=judge, key=KEY)
    try:
        gps, snap = honest_pair(clock)
        clock.advance(30.0)
        w.add_timing_snapshot(gps_time_ns=gps, rtp_timesnap=snap,
                              pair_age_s=30.0)
        judge.tick()
        assert abs(judged_offset_ns(judge, snap)) < TOL_NS
    finally:
        w.close()


def test_writer_has_no_default_age(tmp_path):
    clock = FakeClock()
    w = make_writer(tmp_path, clock)
    try:
        with pytest.raises(TypeError):
            w.add_timing_snapshot(gps_time_ns=1, rtp_timesnap=2)
    finally:
        w.close()


def test_writer_late_bound_judge_ages_the_adopted_pair(tmp_path):
    """set_offset_judge re-registers a pair the writer adopted earlier;
    its age keeps growing while nobody listens."""
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    w = make_writer(tmp_path, clock)
    try:
        gps, snap = honest_pair(clock)
        clock.advance(5.0)
        w.add_timing_snapshot(gps_time_ns=gps, rtp_timesnap=snap,
                              pair_age_s=5.0)
        clock.advance(25.0)
        w.set_offset_judge(judge, KEY)
        judge.tick()
        assert abs(judged_offset_ns(judge, snap)) < TOL_NS
    finally:
        w.close()


# ── the ring inherits no stale-pair error ────────────────────────────

def test_ring_anchor_carries_no_pair_age(tmp_path):
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    judge.tick()
    gps, snap = honest_pair(clock)
    control = MagicMock()
    control.get_capabilities.return_value = {}
    control.ensure_channel.return_value = make_ci(gps, snap)
    rec = make_recorder(clock, judge, control=control)
    ring = FakeRing()
    rec.ring_buffer = ring
    multi = MagicMock()
    multi.add_channel.side_effect = lambda **kw: clock.advance(20.0)
    rec.register_with(multi)
    judge.tick()
    rec._reanchor_ring_if_offset_drifted()
    ring_gps, ring_snap = ring.anchors[-1]
    assert ring_snap == snap
    assert abs(ring_gps - gps) < TOL_NS


# ── replay: the Firebat sawtooth ─────────────────────────────────────

def test_keepalive_sawtooth_stays_near_zero(tmp_path):
    """Status replies every 30 s (keepalive only), revalidation every
    60.45 s, the judge every 10 s, for two hours: the judged offset stays
    at the ms scale throughout, where it once swept 0-30 s."""
    clock = FakeClock()
    judge = make_judge(clock, tmp_path)
    listener = FakeListener()
    control = MagicMock()
    control.start_status_listener.return_value = listener
    rec = make_recorder(clock, judge, control=control)
    wire(rec)
    rec.channel_info = make_ci(*honest_pair(clock))
    rec._register_with_status_listener()
    judge.tick()

    t0 = clock.wall
    events = []
    events += [(t0 + 30.0 * k + 3.1, "status") for k in range(1, 240)]
    events += [(t0 + 60.45 * k, "tick") for k in range(1, 119)]
    events += [(t0 + 10.0 * k + 0.7, "judge") for k in range(1, 720)]
    events.sort()

    offsets = []
    for t, kind in events:
        clock.advance(t - clock.wall)
        if kind == "status":
            listener.deliver(SSRC, *honest_pair(clock))
        elif kind == "tick":
            rec.revalidate_radiod_pair()
        else:
            judge.tick()
            v = judge.offset_for(KEY, 0)
            if v is not None:
                offsets.append(v.offset_ns)
    assert len(offsets) > 600
    assert max(abs(o) for o in offsets) < TOL_NS


# ── a pair that aged inside ensure_channel ───────────────────────────

def test_pair_that_aged_before_handover_judges_zero(tmp_path, monkeypatch):
    """ka9q-python 3.34.0 reads the pair, checks the channel's settings for
    about 0.3 s, then returns.  The recorder took the pair as received at the
    hand-over, and the judge moved every label by 0.3 s (AC0G-B4 and SIGMA,
    2026-12-31).  The age ka9q-python recorded must count."""
    clock = FakeClock()
    monkeypatch.setattr("ka9q.discovery.time.monotonic", clock.mono)
    judge = make_judge(clock, tmp_path)
    judge.tick()
    rec = make_recorder(clock, judge)
    wire(rec)
    gps, snap = honest_pair(clock)
    ci = make_ci(gps, snap).mark_anchor_received()
    clock.advance(0.32)                        # the settings check
    rec.channel_info = ci                      # ensure_channel returns
    rec._seed_timing_from_channel_info()
    judge.tick()
    assert abs(judged_offset_ns(judge, snap)) < TOL_NS


def test_receipt_falls_back_to_now_without_an_age():
    """A channel that says nothing about its pair's arrival: as before."""
    clock = FakeClock()
    receipts = PairReceipts(mono_fn=clock.mono)
    pair = honest_pair(clock)
    receipts.note(make_ci(*pair))
    clock.advance(2.0)
    assert receipts.age_s(pair) == pytest.approx(2.0)
    receipts.note(types.SimpleNamespace(gps_time=pair[0], rtp_timesnap=pair[1]))
    assert receipts.age_s(pair) == 0.0
