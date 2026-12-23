"""Archive seams follow the RTP counter within an epoch (v3.101).

docs/superpowers/specs/2026-12-22-archive-seams-on-the-counter-design.md:
the first chunk of a counter epoch gets placed by the label (the round UTC
time through the correction in force), and every later chunk starts exactly
samples_per_chunk counts after the one before it.  The label's drift at each
seam goes into the sidecar as ``seam_label_offset_ns``.  A pair step past
the threshold, an anchor restore and a broken line each start a new epoch.
"""
import numpy as np

from test_archive_writer_label_faults import SR, _drain, _gps_ns, _pair, _ramp, _writer


def _write_chunks(w, base, steps, batch=250):
    """Write len(steps) chunks of one continuous ramp from ``base``.  Before
    chunk k's samples, the correction becomes steps[k] seconds."""
    spc = w.samples_per_chunk
    C = [0.0]
    w._label_correction_s = lambda verdict: C[0]
    x = _ramp(len(steps) * spc)
    for k, c in enumerate(steps):
        C[0] = c
        for j in range(k * spc, (k + 1) * spc, batch):
            w.write_samples(x[j:j + batch], (base + j) & 0xFFFFFFFF)
    return x


# Correction steps of +71, -87 and 0 samples between seams, at SR = 100.
STEPS = [0.0, 0.71, -0.16, -0.16]


def test_judge_steps_keep_seams_contiguous_on_the_counter(tmp_path):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    x = _write_chunks(w, 30 * SR, STEPS)
    chunks = _drain(w)
    starts = [s["start_rtp_timestamp"] for _, _, s in chunks]
    assert len(chunks) == 4
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))
    assert all(s["dropped_before_start"] == 0 and s["hole_samples"] == 0
               for _, _, s in chunks)
    assert np.array_equal(np.concatenate([d for _, d, _ in chunks]), x)


def test_seam_label_offset_records_the_steps(tmp_path):
    w = _writer(tmp_path)
    _write_chunks(w, 30 * SR, STEPS)
    chunks = _drain(w)
    assert [s["seam_label_offset_ns"] for _, _, s in chunks] == [
        0, 710_000_000, -160_000_000, -160_000_000]


def test_first_seam_uses_the_corrected_time(tmp_path):
    w = _writer(tmp_path)
    base = 30 * SR
    w._label_correction_s = lambda verdict: 0.25
    w.write_samples(_ramp(500), base)
    chunks = _drain(w)
    assert chunks[0][2]["seam_label_offset_ns"] == 0
    # Sample 0 sits where the corrected label reads the round time.
    assert chunks[0][2]["start_rtp_timestamp"] == base - 25


def test_gap_skipping_whole_chunks_stays_on_the_counter(tmp_path):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    C = [0.0]
    w._label_correction_s = lambda verdict: C[0]
    w.write_samples(_ramp(spc), base)                  # chunk 0, full
    C[0] = 0.4
    w.write_samples(_ramp(500, start=10_000), base + 2 * spc + 300)
    chunks = _drain(w)
    assert chunks[-1][2]["start_rtp_timestamp"] == base + 2 * spc
    assert chunks[-1][2]["dropped_before_start"] == 0
    assert chunks[-1][2]["seam_label_offset_ns"] == 400_000_000


def test_seams_stay_on_the_counter_across_the_wrap(tmp_path):
    w = _writer(tmp_path, timesnap=2**32 - 3 * 1000 // 2)
    spc = w.samples_per_chunk
    base = (w._rtp_timesnap + spc) & 0xFFFFFFFF        # chunk 0 spans the wrap
    x = _write_chunks(w, base, STEPS)
    assert w.roll_mapping_forward((base + len(x)) & 0xFFFFFFFF) == 0
    chunks = _drain(w)
    starts = [s["start_rtp_timestamp"] for _, _, s in chunks]
    assert len(chunks) == 4
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))
    assert all(s["dropped_before_start"] == 0 and s["hole_samples"] == 0
               for _, _, s in chunks)
    assert np.array_equal(np.concatenate([d for _, d, _ in chunks]), x)


def test_pair_step_past_threshold_starts_a_new_epoch(tmp_path):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    w.write_samples(_ramp(spc), base)                  # chunk 0, full
    # A pair 10 s on whose GPS_TIME reads 5 s later than the line in force.
    snap = (w._rtp_timesnap + 10 * SR) & 0xFFFFFFFF
    assert w.add_timing_snapshot(_gps_ns(w._gps_time_unix + 15), snap, pair_age_s=0.0)
    w.write_samples(_ramp(300, start=10_000), base + spc)
    chunks = _drain(w)
    assert chunks[-1][2]["seam_label_offset_ns"] == 0   # re-placed by the new pair


def test_break_line_starts_a_new_epoch(tmp_path):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    w.write_samples(_ramp(spc), base)                  # chunk 0, full
    w.break_line("test")
    # The re-created channel's line sits 2 samples (20 ms) off the old one,
    # below every threshold.
    snap = (w._rtp_timesnap + 10 * SR) & 0xFFFFFFFF
    assert w.add_timing_snapshot(_gps_ns(w._gps_time_unix + 10.02), snap, pair_age_s=0.0)
    w.write_samples(_ramp(300, start=10_000), base + spc)
    chunks = _drain(w)
    last = chunks[-1][2]
    # Placed by the label afresh, not continued on the old line (which
    # would read +20 ms).  The pair's GPS_TIME is a float of Unix seconds
    # in the writer, good to a few hundred ns.
    assert abs(last["seam_label_offset_ns"]) < 1_000
    assert last["start_rtp_timestamp"] == base + spc - 2


def test_resolve_buffer_timing_agrees_with_seam_label_offset(tmp_path):
    from hf_timestd.core.buffer_timing import resolve_buffer_timing
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    w.write_samples(_ramp(spc - 100), base)
    w.add_timing_snapshot(_gps_ns(w._gps_time_unix), w._rtp_timesnap + 3, pair_age_s=0.0)
    w.write_samples(_ramp(300, start=spc - 99), base + spc - 100)
    chunks = _drain(w)
    side = chunks[-1][2]
    assert side["seam_label_offset_ns"] == -3 * 10**9 // SR
    t = resolve_buffer_timing(side, sample_rate=SR)
    assert abs((t.sample0_utc - side["minute_boundary"]) * 1e9
               - side["seam_label_offset_ns"]) < 1_000


# ------------------------------------------------- the boundary shadow record

def _counter_chunk_fields(tmp_path, on_pulse):
    """Chunk 0 by the label, chunk 1 on the counter after a +0.71 s step,
    with a pulse 5 samples after every raw second.  Returns the boundary
    fields recorded at each chunk's open."""
    w = _writer(tmp_path)
    w.config.boundary_on_pulse = on_pulse
    spc = w.samples_per_chunk
    base = 30 * SR
    w.set_pulse_edge_rtp(base + 5)
    C = [0.0]
    w._label_correction_s = lambda verdict: C[0]
    w.write_samples(_ramp(500), base)
    first = w._boundary_fields()
    w.write_samples(_ramp(spc - 500, start=501), base + 500)
    C[0] = 0.71
    w.write_samples(_ramp(300, start=spc + 1), base + spc)
    return w, base, spc, first, w._boundary_fields()


def test_a_counter_cut_says_so_and_keeps_the_anchor_shadow(tmp_path):
    w, base, spc, first, f = _counter_chunk_fields(tmp_path, on_pulse=False)
    assert first["boundary_source"] == "anchor"
    assert w.current_buffer.start_rtp == base + spc
    assert f["boundary_source"] == "counter"
    assert f["boundary_plane"] == "rtp_counter"
    assert f["boundary_rtp"] == base + spc             # the cut made
    # The anchor's own reconversion (label 0.71 s on), computed, not
    # applied.  It truncates as today's placement does, so it may land one
    # sample short of the exact 71.
    assert f["boundary_anchor_rtp"] in (base + spc - 71, base + spc - 72)
    # The pulse against that reconversion, as today: the nearest pulse to
    # it sits at base + spc - 95.
    assert f["boundary_pulse_rtp"] == base + spc - 95
    assert (f["boundary_pulse_minus_anchor_samples"]
            == f["boundary_pulse_rtp"] - f["boundary_anchor_rtp"])
    assert f["boundary_chain_delay_applied"] is False


def test_a_counter_cut_with_the_pulse_flag_on_still_says_counter(tmp_path):
    w, base, spc, first, f = _counter_chunk_fields(tmp_path, on_pulse=True)
    assert first["boundary_source"] == "pulse"         # the epoch's first cut
    assert first["boundary_rtp"] == base + 5           # on the pulse
    # Later cuts follow the counter from the first, not the pulse again.
    assert w.current_buffer.start_rtp == base + 5 + spc
    assert f["boundary_source"] == "counter"
    assert f["boundary_rtp"] == base + 5 + spc
    assert f["boundary_anchor_rtp"] in (base + spc - 71, base + spc - 72)


# ------------------------------------------------- a label-plane anchor in force

def test_resolve_buffer_timing_agrees_under_a_label_plane_anchor(tmp_path):
    from hf_timestd.core.buffer_timing import resolve_buffer_timing
    from hf_timestd.core.native_anchor import LabelAnchor, NativeAnchor
    w = _writer(tmp_path)
    _pair(w)                                           # a real GPS-epoch pair
    spc = w.samples_per_chunk
    base = 30 * SR
    snap, unix = w._rtp_timesnap, w._gps_time_unix
    off = [0.007]                                      # the anchor sits 7 ms off radiod

    def provider():
        utc_ns = int(round((unix + off[0]) * 1e9))
        return LabelAnchor(
            anchor=NativeAnchor(anchor_rtp=snap, anchor_utc_ns=utc_ns,
                                sample_rate_hz=SR, chain_delay_ns=0,
                                captured_at_utc_ns=utc_ns, captured_via_tier="T6"),
            epoch_id="ep-1", tier="T6", sigma_ns=1.0e3)

    w.set_label_anchor_provider(provider)
    w.write_samples(_ramp(spc - 50), base)
    off[0] = 0.012                                     # the anchor moves 5 ms
    w.write_samples(_ramp(350, start=spc - 49), base + spc - 50)
    chunks = _drain(w)
    assert len(chunks) == 2
    offsets = [s["seam_label_offset_ns"] for _, _, s in chunks]
    # The first cut lands within a sample (10 ms here) of the round time;
    # the second, on the counter, carries the anchor's 5 ms move on top.
    assert abs(offsets[0]) < 10_000_000
    assert abs(offsets[1] - offsets[0] - 5_000_000) < 1_000
    for _, _, side in chunks:
        t = resolve_buffer_timing(side, sample_rate=SR)
        assert abs((t.sample0_utc - side["minute_boundary"]) * 1e9
                   - side["seam_label_offset_ns"]) < 1_000


# ------------------------------------------------------ drift and lead-hole warnings

import logging


def _drift(caplog):
    return [r for r in caplog.records if "seam label drift" in r.message]


def test_drift_past_50_ms_warns_once_per_epoch(tmp_path, caplog):
    w = _writer(tmp_path)
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, 30 * SR, [0.0, 0.06, 0.07, 0.07])
    _drain(w)
    assert len(_drift(caplog)) == 1


def test_drift_under_50_ms_stays_quiet(tmp_path, caplog):
    w = _writer(tmp_path)
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, 30 * SR, [0.0, 0.04, 0.04, 0.04])
    _drain(w)
    assert not _drift(caplog)


def test_label_anchor_jump_is_recorded_not_reseated(tmp_path, caplog):
    # Route used: a label-plane anchor whose plane moves 0.2 s mid-epoch.
    from hf_timestd.core.native_anchor import LabelAnchor, NativeAnchor
    w = _writer(tmp_path)
    _pair(w)
    spc = w.samples_per_chunk
    base = 30 * SR
    snap, unix = w._rtp_timesnap, w._gps_time_unix
    off = [0.0]

    def provider():
        utc_ns = int(round((unix + off[0]) * 1e9))
        return LabelAnchor(
            anchor=NativeAnchor(anchor_rtp=snap, anchor_utc_ns=utc_ns,
                                sample_rate_hz=SR, chain_delay_ns=0,
                                captured_at_utc_ns=utc_ns, captured_via_tier="T6"),
            epoch_id="ep-1", tier="T6", sigma_ns=1.0e3)

    w.set_label_anchor_provider(provider)
    x = _ramp(2 * spc)
    with caplog.at_level(logging.WARNING):
        w.write_samples(x[:spc], base)
        off[0] = 0.2
        w.write_samples(x[spc:], base + spc)
    chunks = _drain(w)
    starts = [s["start_rtp_timestamp"] for _, _, s in chunks]
    assert len(chunks) == 2
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))
    assert abs(chunks[-1][2]["seam_label_offset_ns"] - 200_000_000) < 1_000
    assert _drift(caplog)


def test_lead_hole_warns(tmp_path, caplog):
    w = _writer(tmp_path)
    _pair(w)
    with caplog.at_level(logging.WARNING):
        # first write lands 40 samples after the chunk start (the minute
        # boundary), so its lead is unwritten
        w.write_samples(_ramp(500), w._rtp_timesnap + 40)
    _drain(w)
    assert any("unwritten at the start of chunk" in r.message
               for r in caplog.records)
