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
