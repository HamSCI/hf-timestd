"""T3 with and without WWVB (wwvb_t3_shadow.py): on record, never published.

Truth: input sample ``i`` carries UTC ``U0 + i / F_IN``.  T3's channels, WWVB
and T6 each start their counters at another block, so any raw-RTP shortcut
shows as whole blocks of 20 ms.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hf_timestd.core import core_recorder_v2 as cr
from hf_timestd.core.native_anchor import NativeAnchor
from hf_timestd.core.registration_acquirer import Registration
from hf_timestd.core.registration_store import (
    RegistrationStore, fuse_registrations_with_members)
from hf_timestd.core.t3_shadow_record import T3ShadowRecord
from hf_timestd.core.wwvb_propagation import wwvb_expected_delay
from hf_timestd.core.wwvb_t3_shadow import WwvbT3Shadow, score_rows
from synth_origins import EPOCH_GPS_S, F_IN, ILEN, counter_map_for, olen_for, rtp_at

RX = (38.5, -92.5)                       # fictional, mid-Missouri
DELAY_MS = wwvb_expected_delay(*RX).delay_ms
U0 = 1_800_000_000 - 2                   # UTC of input sample 0, off the minute
WWVB_SR = 4000
WK0, T6K0 = 47, 40
WMAP, T6MAP = counter_map_for(WK0, WWVB_SR), counter_map_for(T6K0, 96_000)
NOW = 1_800_000_100.0


def frame(minute_index=0, err_ms=0.0, seconds_used=60, anchor_block=50):
    """An accepted frame whose mark sits DELAY_MS + err_ms after the minute."""
    minute = 1_800_000_000 + 60 * minute_index
    arrival_idx = (minute + (DELAY_MS + err_ms) / 1e3 - U0) * F_IN
    anchor_block += 3000 * minute_index
    mark = (arrival_idx - anchor_block * ILEN) / F_IN * WWVB_SR
    f = SimpleNamespace(
        boundary_sample=mark, boundary_sigma_ms=0.05, seconds_used=seconds_used,
        frame=SimpleNamespace(
            minute_of_frame=datetime.fromtimestamp(minute, timezone.utc)))
    return f, rtp_at(anchor_block, WK0, olen_for(WWVB_SR))


def t6_anchor(err_ms=0.0):
    idx = 102 * ILEN
    return NativeAnchor(
        anchor_rtp=rtp_at(102, T6K0, olen_for(96_000)),
        anchor_utc_ns=U0 * 10**9 + idx * 10**9 // F_IN + int(err_ms * 1e6),
        sample_rate_hz=96_000, chain_delay_ns=0,
        captured_at_utc_ns=U0 * 10**9, captured_via_tier="T5")


def plane(channel, k0, err_ms, block=130, n_minutes=9, sigma_ms=1.0,
          epoch=EPOCH_GPS_S, verified=True):
    return Registration(
        counter_epoch_id="ep", rtp_ref=rtp_at(block, k0, olen_for(24_000)),
        utc_ref=U0 + block * ILEN / F_IN + err_ms / 1e3, sample_rate=24_000,
        sigma_ms=sigma_ms, n_minutes=n_minutes, channel=channel,
        verified=verified, rtp_domain=channel,
        counter_map=counter_map_for(k0, 24_000, epoch_gps_s=epoch))


class Bench:
    def __init__(self, tmp_path, *planes, state="WITNESS"):
        self.store = RegistrationStore(tmp_path / "reg", tmp_path / "reg.json",
                                       time_fn=lambda: NOW)
        for p in planes:
            self.store.write_channel(p, state, {})
        if planes:
            fused, kept, _ = fuse_registrations_with_members(
                list(planes), planes[0].rtp_ref, planes[0].counter_map,
                planes[0].channel)
            self.store.write_summary(fused, kept, state, {}, writer=kept[0])
        self.dir = tmp_path / "shadow"
        self.shadow = WwvbT3Shadow(T3ShadowRecord("wwvb", self.dir),
                                   self.store, *RX)

    def see(self, minute_index=0, err_ms=0.0, *, wwvb_map=WMAP, t6=True, **kw):
        f, anchor_rtp = frame(minute_index, err_ms, **kw)
        return self.shadow.observe(
            f, anchor_rtp=anchor_rtp, sample_rate=WWVB_SR, wwvb_map=wwvb_map,
            t6_anchor=t6_anchor(), t6_map=T6MAP, t6_authoritative=t6)


def ms(v):
    return pytest.approx(v, abs=2e-3)


def test_wwvb_joins_the_same_fusion_t3_runs(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 1.0), plane("SHARED_10000", 50, 1.4))
    b.see(0, err_ms=0.0)
    row = b.see(1, err_ms=0.0)
    # The mark lands DELAY_MS late, exactly as modelled: WWVB labels truth.
    assert row["wwvb_minus_t6_ms"] == ms(0.0)
    assert row["t3_without_minus_t6_ms"] == ms(1.2)
    assert row["t3_published_minus_t6_ms"] == ms(1.2)
    w = 1 / row["wwvb"]["sigma_ms"] ** 2          # against 1/1 + 1/1
    assert row["t3_with_minus_t6_ms"] == ms(2.4 / (2 + w))
    assert row["with_minus_without_ms"] == ms(2.4 / (2 + w) - 1.2)
    assert row["wwvb_kept"] is True and row["with_basis"] == "fused"
    assert row["wwvb_minus_t3_ms"] == ms(-1.2)
    assert {m["channel"]: m["minus_wwvb_ms"] for m in row["members"]} == {
        "SHARED_5000": ms(1.0), "SHARED_10000": ms(1.4)}


def test_a_late_mark_reads_positive(tmp_path):
    row = Bench(tmp_path, plane("SHARED_5000", 51, 0.0)).see(err_ms=-0.7)
    # An edge that arrives 0.7 ms EARLY: the delay model then labels that
    # sample 0.7 ms later than the truth.
    assert row["wwvb_minus_t6_ms"] == ms(0.7)


def test_from_iq_samples_through_the_real_decoder(tmp_path):
    """Two synthesized minutes, decoded as the recorder does, must land
    within the edge fit's own small constant of the truth."""
    from hf_timestd.core import wwvb_protocol as P
    from hf_timestd.core.wwvb_demod import decode_iq, synthesize_wwvb_iq
    minutes = [datetime.fromtimestamp(1_800_000_000 + 60 * k, timezone.utc)
               for k in range(2)]
    iq = np.concatenate([synthesize_wwvb_iq(P.encode_time_frame(m), WWVB_SR)
                         for m in minutes])
    lead = 1000                                   # samples ahead of the mark
    iq = np.concatenate([iq[-lead:], iq, iq[:lead]])
    rng = np.random.default_rng(1)
    iq = iq + 0.02 * (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size))
    # Sample `lead` arrives DELAY_MS after the minute, to the nearest sample.
    first_idx = (1_800_000_000 + DELAY_MS / 1e3 - U0) * F_IN - lead * F_IN / WWVB_SR
    out = round((first_idx - WMAP.input_ref) * WMAP.olen / WMAP.ilen)
    anchor_rtp = (WMAP.rtp_ref + out) % 2**32
    b = Bench(tmp_path, plane("SHARED_5000", 51, 1.0))
    frames = [f for f in decode_iq(iq.astype(np.complex64),
                                   sample_rate=WWVB_SR).frames
              if f.frame.parity_errors == 0 and f.seconds_used]
    rows = [b.shadow.observe(
        f, anchor_rtp=anchor_rtp, sample_rate=WWVB_SR, wwvb_map=WMAP,
        t6_anchor=t6_anchor(), t6_map=T6MAP, t6_authoritative=True)
        for f in frames]
    assert [r["utc_minute"] for r in rows] == [1_800_000_000, 1_800_000_060]
    for r in rows:
        assert abs(r["wwvb_minus_t6_ms"]) < 0.5
        assert r["t3_without_minus_t6_ms"] == pytest.approx(1.0, abs=2e-3)
    assert abs(rows[1]["t3_with_minus_t6_ms"]) < 1.0


def test_nothing_t3_publishes_changes(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 1.0))
    files = [b.store.summary_path, *b.store.directory.glob("*")]
    before = {p: p.read_bytes() for p in files}
    assert b.see(0) and b.see(1)
    assert {p: p.read_bytes() for p in files} == before
    assert sorted(b.store.directory.glob("*")) == sorted(files[1:])
    assert [p.name for p in b.dir.iterdir()] == ["wwvb-20270115.jsonl"]


def test_a_new_wwvb_waits_like_any_channel(tmp_path):
    """One minute has nothing behind it; the second agrees with the first."""
    b = Bench(tmp_path, plane("SHARED_5000", 51, 1.0))
    first, second = b.see(0), b.see(1)
    assert first["wwvb_kept"] is False and first["with_minus_without_ms"] == ms(0)
    assert second["wwvb_kept"] is True and second["wwvb"]["n_minutes"] == 2
    # A minute 5 ms away agrees with neither.
    assert b.see(2, err_ms=5.0)["wwvb"]["n_minutes"] == 1


def test_far_wwvb_is_refused_by_t3s_own_outlier_rule(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 0.1), plane("SHARED_10000", 50, 0.0))
    b.see(0, err_ms=15.0)
    row = b.see(1, err_ms=15.0)
    assert row["wwvb_minus_t6_ms"] == ms(-15.0)
    assert row["wwvb_kept"] is False and row["with_minus_without_ms"] == ms(0)


def test_wwvb_alone_when_hf_gives_nothing(tmp_path):
    b = Bench(tmp_path)
    assert b.see(0, err_ms=-0.7)["t3_with_minus_t6_ms"] is None
    row = b.see(1, err_ms=-0.7)
    assert row["with_basis"] == "wwvb_alone"
    assert row["t3_with_minus_t6_ms"] == ms(0.7)
    assert row["t3_without_minus_t6_ms"] is None


def test_no_gps_truth_leaves_only_the_difference(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 1.0))
    b.see(0, t6=False)
    row = b.see(1, t6=False)
    assert row["wwvb_minus_t6_ms"] is None and row["t3_with_minus_t6_ms"] is None
    assert row["with_minus_without_ms"] < -0.1


def test_minutes_that_give_no_time_write_no_row(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 0.0))
    assert b.see(0, seconds_used=0) is None                # the edge fit refused
    assert b.see(0, wwvb_map=None) is None                 # no counter map
    assert b.see(0, wwvb_map=counter_map_for(WK0, 24_000)) is None  # wrong rate
    assert not b.dir.exists()
    assert b.see(0) is not None
    assert b.see(0) is None                                # the second pass


def test_a_plane_from_another_radiod_run_never_joins(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 0.0, epoch=EPOCH_GPS_S - 9000))
    row = b.see()
    assert row["members"] == [] and row["t3_published_minus_t6_ms"] is None


def test_unverified_planes_stay_out(tmp_path):
    b = Bench(tmp_path, plane("SHARED_5000", 51, 0.0),
              plane("WWV_20000", 50, 2.0, verified=False))
    assert [m["channel"] for m in b.see()["members"]] == ["SHARED_5000"]


def test_the_module_reads_no_clock_and_no_learned_delay():
    import hf_timestd.core.wwvb_t3_shadow as mod
    src = Path(mod.__file__).read_text()
    code = re.sub(r'""".*?"""|#.*', "", src, flags=re.S)
    for banned in ("time.time", "datetime.now", "chrony", "learned"):
        assert banned not in code


# ── the score ──────────────────────────────────────────────────────

def _row(minute, without, with_, **kw):
    return {"kind": "wwvb", "utc_minute": minute, "wwvb_minus_t6_ms": 0.5,
            "t3_without_minus_t6_ms": without, "t3_with_minus_t6_ms": with_,
            "with_minus_without_ms": (None if None in (without, with_)
                                      else with_ - without),
            "with_basis": "fused", "wwvb_kept": True, **kw}


def test_score_compares_the_same_minutes():
    s = score_rows([_row(0, -1.0, 0.4), _row(60, 1.0, -0.6),
                    _row(120, None, 9.0, with_basis="wwvb_alone"),
                    _row(180, None, 9.0),
                    _row(7200, 0.2, 0.3)])
    assert s[0]["without"] == {"n": 2, "median_ms": 1.0, "p95_ms": 1.0}
    assert s[0]["with"]["median_ms"] == 0.5 and s[0]["with"]["n"] == 2
    assert s[0]["wwvb_alone"]["n"] == 1        # counted apart, never scored in
    assert s[2]["with"]["median_ms"] == 0.3 and s["all"]["rows"] == 5


def test_score_borrows_the_minutes_stream_where_t6_is_absent():
    r = _row(0, None, None, wwvb_minus_t6_ms=None)
    r["with_minus_without_ms"] = -0.5
    minute = {"kind": "minute", "utc_minute": 0, "t4_offset_ms": 0.0,
              "t3_vs_adopted": {"shadow_residual_ns": 2_000_000, "vs_tier": "T4"}}
    s = score_rows([r], [minute])
    assert s["all"]["without"]["median_ms"] == 2.0
    assert s["all"]["with"]["median_ms"] == 1.5


# ── the recorder's wiring ──────────────────────────────────────────

def _recorder(tmp_path, wwvb=None, timing=None, station=None):
    r = cr.CoreRecorderV2.__new__(cr.CoreRecorderV2)
    r.config = {"timing": {"t3_shadow": {"directory": str(tmp_path / "s"),
                                         **(timing or {})}}}
    r.station_config = ({"latitude": RX[0], "longitude": RX[1]}
                        if station is None else station)
    r._wwvb_config = wwvb or {}
    r._wwvb_t3_shadow = None
    listener = SimpleNamespace(seen=[])
    listener.register_channel = listener.seen.append
    r.control = SimpleNamespace(start_status_listener=lambda: listener)
    r.listener = listener
    return r


CI = SimpleNamespace(ssrc=60, sample_rate=WWVB_SR)


def test_the_shadow_runs_without_the_feed_switch(tmp_path):
    r = _recorder(tmp_path)
    r._setup_wwvb_t3_shadow(CI)
    assert r._wwvb_t3_shadow is not None and r.listener.seen == [CI]
    r._wire_wwvb_status(CI)                       # the L1 feed asks too
    assert r.listener.seen == [CI]


@pytest.mark.parametrize("kw", [
    {"wwvb": {"t3_shadow": False}}, {"wwvb": {"t3_shadow": "false"}},
    {"timing": {"enabled": False}}, {"station": {"grid_square": ""}}])
def test_the_shadow_stays_off(tmp_path, kw):
    r = _recorder(tmp_path, **kw)
    r._setup_wwvb_t3_shadow(CI)
    assert r._wwvb_t3_shadow is None


def test_the_recorder_refuses_a_map_from_an_ended_run(tmp_path, monkeypatch):
    r = _recorder(tmp_path)
    calls = []
    r._wwvb_t3_shadow = SimpleNamespace(observe=lambda f, **kw: calls.append(kw))
    r._wwvb_channel_info, r._wwvb_counter_map = CI, WMAP
    r._t6_native_anchor = r._t6_counter_map = None
    good = (int((EPOCH_GPS_S + 100 * ILEN / F_IN) * 1e9),
            rtp_at(100, WK0, olen_for(WWVB_SR)))
    monkeypatch.setattr(cr, "read_anchor_pair", lambda ci: good)
    r._note_wwvb_t3_shadow(object(), 1, WWVB_SR)
    assert len(calls) == 1 and calls[0]["wwvb_map"] is WMAP
    assert calls[0]["t6_authoritative"] is False
    monkeypatch.setattr(cr, "read_anchor_pair",
                        lambda ci: (good[0] + 3600 * 10**9, good[1]))
    r._note_wwvb_t3_shadow(object(), 1, WWVB_SR)
    assert len(calls) == 1


def test_the_minute_tick_learns_wwvbs_counter_map(tmp_path):
    r = _recorder(tmp_path)
    r.recorders, r._t6_channel_info, r._wwvb_channel_info = {}, None, CI
    r._counter_rr, r._counter_mono, r._counter_pub_failing = 0, lambda: 0.0, set()
    asked = []
    r._counter_probe = SimpleNamespace(
        refresh=lambda *a, **kw: asked.append(a) or WMAP)
    r._refresh_counter_maps()
    assert asked == []                            # no shadow, no extra polls
    r._wwvb_t3_shadow = object()
    r._refresh_counter_maps()
    assert asked == [("WWVB", 60, WWVB_SR)] and r._wwvb_counter_map is WMAP


# ── fusion ─────────────────────────────────────────────────────────

def test_fusion_leaves_wwvb_out_by_rule(tmp_path):
    from hf_timestd.core.multi_broadcast_fusion import MultiBroadcastFusion
    for ch in ("SHARED_5000", "WWVB_60"):
        (tmp_path / ch / "clock_offset").mkdir(parents=True)
    f = MultiBroadcastFusion.__new__(MultiBroadcastFusion)
    f.phase2_dir = tmp_path
    assert f._discover_channels() == ["SHARED_5000"]


def test_the_report_reads_what_the_shadow_wrote(tmp_path, capsys, monkeypatch):
    import runpy
    b = Bench(tmp_path, plane("SHARED_5000", 51, 1.0))
    b.see(0), b.see(1)
    script = Path(__file__).parents[2] / "scripts" / "wwvb_t3_shadow_report.py"
    monkeypatch.setattr("sys.argv", [str(script), "--dir", str(b.dir), "--json"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(script), run_name="__main__")
    assert e.value.code == 0
    assert json.loads(capsys.readouterr().out)["all"]["without"]["n"] == 2
