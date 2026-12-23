"""Archive seams follow the RTP counter within an epoch (v3.101).

docs/superpowers/specs/2026-12-22-archive-seams-on-the-counter-design.md:
the first chunk of a counter epoch gets placed by the label (the round UTC
time through the correction in force), and every later chunk starts exactly
samples_per_chunk counts after the one before it.  The label's drift at each
seam goes into the sidecar as ``seam_label_offset_ns``.  A pair step past
the threshold, an anchor restore and a broken line each start a new epoch.
So does a seam whose drift would pass 50 ms (Michael, 2026-12-23): the label
re-places it, at the cost of one counted drop or lead hole.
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
        # The test writer has no flush thread; empty its queue (4 deep).
        while not w._flush_queue.empty():
            assert w._flush_minute(w._flush_queue.get_nowait())
    return x


# Correction steps of +3, -7 and 0 samples between seams, at SR = 100: all
# under the 50 ms re-seat threshold.
STEPS = [0.0, 0.03, -0.04, -0.04]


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
        0, 30_000_000, -40_000_000, -40_000_000]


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
    C[0] = 0.04
    w.write_samples(_ramp(500, start=10_000), base + 2 * spc + 300)
    chunks = _drain(w)
    assert chunks[-1][2]["start_rtp_timestamp"] == base + 2 * spc
    assert chunks[-1][2]["dropped_before_start"] == 0
    assert chunks[-1][2]["seam_label_offset_ns"] == 40_000_000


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

def _counter_chunk_fields(tmp_path, on_pulse, step=0.03):
    """Chunk 0 by the label, chunk 1 on the counter after a ``step`` (s)
    correction step, with a pulse 5 samples after every raw second.
    Returns the boundary fields recorded at each chunk's open."""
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
    C[0] = step
    w.write_samples(_ramp(300, start=spc + 1), base + spc)
    return w, base, spc, first, w._boundary_fields()


def test_a_counter_cut_says_so_and_keeps_the_anchor_shadow(tmp_path):
    w, base, spc, first, f = _counter_chunk_fields(tmp_path, on_pulse=False)
    assert first["boundary_source"] == "anchor"
    assert w.current_buffer.start_rtp == base + spc
    assert f["boundary_source"] == "counter"
    assert f["boundary_plane"] == "rtp_counter"
    assert f["boundary_rtp"] == base + spc             # the cut made
    # The anchor's own reconversion (label 0.03 s on), computed, not
    # applied.  It truncates as today's placement does, so it may land one
    # sample short of the exact 3.
    assert f["boundary_anchor_rtp"] in (base + spc - 3, base + spc - 4)
    # The pulse against that reconversion, as today: the nearest pulse to
    # it sits at base + spc + 5.
    assert f["boundary_pulse_rtp"] == base + spc + 5
    assert (f["boundary_pulse_minus_anchor_samples"]
            == f["boundary_pulse_rtp"] - f["boundary_anchor_rtp"])
    assert f["boundary_chain_delay_applied"] is False


def test_a_counter_cut_with_the_pulse_flag_on_still_says_counter(tmp_path):
    # The pulse puts chunk 0's cut 50 ms after the round time (5 samples at
    # SR = 100); a -0.03 s step keeps chunk 1 within 50 ms of the label.
    w, base, spc, first, f = _counter_chunk_fields(tmp_path, on_pulse=True,
                                                   step=-0.03)
    assert first["boundary_source"] == "pulse"         # the epoch's first cut
    assert first["boundary_rtp"] == base + 5           # on the pulse
    # Later cuts follow the counter from the first, not the pulse again.
    assert w.current_buffer.start_rtp == base + 5 + spc
    assert f["boundary_source"] == "counter"
    assert f["boundary_rtp"] == base + 5 + spc
    assert f["boundary_anchor_rtp"] in (base + spc + 3, base + spc + 2)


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




def _rebuild(chunks):
    """Each chunk's written samples, in order: its covered runs only, so a
    lead hole adds nothing."""
    parts = []
    for _, data, side in chunks:
        for a, b in side["covered_runs"]:
            parts.append(data[a:b])
    return np.concatenate(parts)


# A steady correction ramp, +/-20 ms per seam: the fourth seam (index 3)
# would sit 60 ms off the counter line, past 50 ms.
RAMP = [0.0, 0.02, 0.04, 0.06]


import pytest


@pytest.mark.parametrize("sign", [+1, -1])
def test_drift_past_50_ms_reseats_by_the_label(tmp_path, caplog, sign):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    with caplog.at_level(logging.WARNING):
        x = _write_chunks(w, base, [sign * c for c in RAMP])
    chunks = _drain(w)
    sides = [s for _, _, s in chunks]
    # A label ahead of the counter moves the re-seated cut earlier, so the
    # ramp's last samples spill into a fifth chunk.
    assert len(chunks) == (5 if sign > 0 else 4)
    offs = [s["seam_label_offset_ns"] for s in sides]
    # Chunks 0-2 sit on the counter; chunk 2 carries 40 ms of drift.
    assert offs[:3] == [0, sign * 20_000_000, sign * 40_000_000]
    starts = [s["start_rtp_timestamp"] for s in sides]
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts[:3], starts[1:3]))
    # Chunk 3 re-placed by the label: within one sample of the round time,
    # on the same slot the counter chose.
    assert abs(offs[3]) <= 10_000_000
    assert sides[3]["minute_boundary"] == sides[2]["minute_boundary"] + 10
    assert w.seam_reseats == 1
    assert w.get_stats()["seam_reseats"] == 1
    warns = _drift(caplog)
    assert len(warns) == 1
    assert "testchan" in warns[0].message
    assert f"{sign * 60:+.1f} ms" in warns[0].message
    assert "re-placed by the label" in warns[0].message
    # Every sample written once, or counted.  A label ahead of the counter
    # (+) leaves a lead hole; a label behind it (-) drops the samples it
    # puts before the new chunk's start.
    lost = sum(s["dropped_before_start"] for s in sides)
    holes = sum(s["hole_samples"] for s in sides)
    if sign > 0:
        assert lost == 0 and holes in (6, 7)
        assert sides[3]["covered_runs"][0][0] == holes
        assert np.array_equal(_rebuild(chunks), x)
    else:
        assert holes == 0 and lost in (5, 6)
        assert w.dropped_before_start == lost
        kept = np.concatenate([x[:3 * spc], x[3 * spc + lost:]])
        assert np.array_equal(_rebuild(chunks), kept)
    assert all(s["overlap_samples"] == 0 for s in sides)


def test_after_a_reseat_the_counter_places_the_next_chunks(tmp_path, caplog):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, 30 * SR, RAMP + [0.08, 0.10])
    chunks = _drain(w)
    sides = [s for _, _, s in chunks]
    assert len(chunks) == 7                            # the last spills over
    starts = [s["start_rtp_timestamp"] for s in sides]
    # The new epoch: chunks 4-6 start whole chunks after chunk 3.  Each
    # opens 6 samples before the ramp's next step, so chunk k carries the
    # correction of step k - 1: drift 0, +20 and +40 ms from chunk 3.
    assert all(((starts[k + 1] - starts[k]) & 0xFFFFFFFF) == spc
               for k in range(3, 6))
    off3 = sides[3]["seam_label_offset_ns"]
    for k, drift in ((4, 0), (5, 20_000_000), (6, 40_000_000)):
        assert abs(sides[k]["seam_label_offset_ns"] - off3 - drift) < 1_000
    assert w.seam_reseats == 1
    assert len(_drift(caplog)) == 1


def test_drift_under_50_ms_stays_quiet(tmp_path, caplog):
    w = _writer(tmp_path)
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, 30 * SR, [0.0, 0.04, 0.04, 0.04])
    chunks = _drain(w)
    assert not _drift(caplog)
    assert w.seam_reseats == 0
    assert [s["seam_label_offset_ns"] for _, _, s in chunks][1:] == [40_000_000] * 3


def test_label_anchor_jump_past_50_ms_reseats(tmp_path, caplog):
    # A label-plane anchor whose plane moves 0.2 s mid-epoch.  Before the
    # 2026-12-23 amendment the counter kept the seam and the sidecar read
    # +200 ms; now the label re-places it and a 20-sample lead hole counts
    # the move.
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
    sides = [s for _, _, s in chunks]
    assert len(chunks) == 3                            # the last 20 spill over
    sides = sides[:2]
    assert abs(sides[-1]["seam_label_offset_ns"]) <= 10_000_000
    assert sides[-1]["start_rtp_timestamp"] in (base + spc - 20, base + spc - 21)
    assert sides[-1]["hole_samples"] == base + spc - sides[-1]["start_rtp_timestamp"]
    assert np.array_equal(_rebuild(chunks), x)
    assert w.seam_reseats == 1
    assert len(_drift(caplog)) == 1


# ------------------------------------------------------- the lead-hole warning

def _lead(caplog):
    return [r for r in caplog.records
            if "unwritten at the start of chunk" in r.message]


def test_lead_hole_warns_for_a_counter_placed_chunk(tmp_path, caplog):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    w.write_samples(_ramp(spc), base)                  # chunk 0, by the label
    with caplog.at_level(logging.WARNING):
        # chunk 1, on the counter: its first write lands 40 samples late
        w.write_samples(_ramp(500, start=spc + 41), base + spc + 40)
    chunks = _drain(w)
    msgs = _lead(caplog)
    assert len(msgs) == 1
    assert f"40 samples unwritten at the start of chunk {chunks[1][2]['minute_boundary']}" \
        in msgs[0].message


def test_no_lead_hole_warning_for_a_chunk_the_label_opened(tmp_path, caplog):
    w = _writer(tmp_path)
    _pair(w)
    with caplog.at_level(logging.WARNING):
        # writer start: the label opens the slot (one second before the
        # pair), and the first write lands 140 samples after it
        w.write_samples(_ramp(500), w._rtp_timesnap + 40)
    chunks = _drain(w)
    assert chunks[0][2]["covered_runs"][0][0] == 140   # the sidecar counts it
    assert chunks[0][2]["hole_samples"] == 140
    assert not _lead(caplog)


def test_no_lead_hole_warning_after_a_break_mid_slot(tmp_path, caplog):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    w.write_samples(_ramp(400), base)
    w.break_line("test")
    with caplog.at_level(logging.WARNING):
        # The label reopens the same slot minutes in: a lead hole by design.
        w.write_samples(_ramp(300, start=1_000), base + 600)
    _drain(w)
    assert not _lead(caplog)


def test_no_lead_hole_warning_from_sample_0_or_for_an_interior_hole(tmp_path, caplog):
    w = _writer(tmp_path)
    spc = w.samples_per_chunk
    base = 30 * SR
    w.write_samples(_ramp(spc), base)
    with caplog.at_level(logging.WARNING):
        w.write_samples(_ramp(100, start=spc + 1), base + spc)          # from 0
        w.write_samples(_ramp(100, start=spc + 201), base + spc + 200)  # hole
    chunks = _drain(w)
    assert chunks[1][2]["hole_samples"] == 100
    assert not _lead(caplog)


# ------------------------------------- re-seat judges the label's movement

def test_a_pulse_cut_far_from_the_label_does_not_reseat_every_seam(tmp_path, caplog):
    # The pulse flag puts the epoch's first cut on a pulse 60 ms after the
    # label's round time.  The label never moves against the counter, so no
    # seam re-seats, though every seam_label_offset_ns reads +60 ms.
    w = _writer(tmp_path)
    w.config.boundary_on_pulse = True
    spc = w.samples_per_chunk
    base = 30 * SR
    w.set_pulse_edge_rtp(base + 6)
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, base, [0.0, 0.0, 0.0, 0.0])
    chunks = _drain(w)
    starts = [s["start_rtp_timestamp"] for _, _, s in chunks]
    assert w.seam_reseats == 0
    assert not _drift(caplog)
    assert starts[0] == base + 6
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))
    assert [s["seam_label_offset_ns"] for _, _, s in chunks] == [60_000_000] * len(chunks)


def test_with_the_pulse_flag_a_walking_label_still_reseats_once(tmp_path, caplog):
    w = _writer(tmp_path)
    w.config.boundary_on_pulse = True
    base = 30 * SR
    w.set_pulse_edge_rtp(base + 2)                     # a pulse 20 ms on
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, base, RAMP)
    _drain(w)
    assert w.seam_reseats == 1
    assert len(_drift(caplog)) == 1
    assert "+60.0 ms" in _drift(caplog)[0].message     # the label's movement


def test_a_reseated_chunks_lead_hole_draws_no_lead_hole_warning(tmp_path, caplog):
    w = _writer(tmp_path)
    with caplog.at_level(logging.WARNING):
        _write_chunks(w, 30 * SR, RAMP)                # label ahead: lead hole
    chunks = _drain(w)
    assert w.seam_reseats == 1
    assert chunks[3][2]["covered_runs"][0][0] > 0      # the hole, counted
    assert not _lead(caplog)
