"""A channel re-created within one radiod run may come back one block off its RTP line.

ka9q-radio #329/#331 (on the fleet-v3100 basis) starts a new output at the newest
completed block.  On AC0G-B4, 2026-12-21 (ops releases/v3.100/331-bench-test.md,
Part A), 11 of 60 re-creations within one run came back exactly one block (20 ms)
off the channel's old line; none further.  hf-timestd re-creates a channel after
10 s of silence (StreamRecorderV2._silence_threshold) and re-seeds the archive
writer from the new channel's pair.

radiod's GPS_TIME is its clock when it builds the status packet, and RTP_TIMESNAP
is the channel's output counter at that moment.  So the pair from the re-created
channel moves with the line: it places the new samples right.  What these tests
ask is whether each sample still reaches the archive at its true UTC when the
step is 20 ms, far below the writer's flush threshold (0.25 s) and the counter
epoch's (0.5 s).

Without help it does not: inside a chunk the writer placed the new samples by
RTP count from the buffer's start, under the old line, and the rest of the
chunk (up to 600 s) sat 20 ms off.  So the recorder now breaks the writer's
line at every re-creation (``BinaryArchiveWriter.break_line``): the chunk in
progress closes under its own mapping, and the new samples open a segment
under the re-created channel's pair.

The sample values carry the truth: a sample taken at true time T0 + k/SR holds
k + 1.  The reader returns each chunk aligned to its boundary, so the sample at
index i is labelled boundary + i/SR.
"""
import time

import numpy as np
import pytest

from hf_timestd.core.binary_archive_writer import (
    BinaryArchiveConfig, BinaryArchiveReader, BinaryArchiveWriter)
from hf_timestd.core.counter_epoch_tracker import CounterEpochTracker
from hf_timestd.core.leap_second import get_current_gps_leap_seconds

SR = 100                      # 20 ms = 2 samples
BLOCK = 2                     # one radiod block (20 ms) at SR
DUR = 10                      # chunk length, s
GPS_MINUS_UNIX_S = 315964800 - get_current_gps_leap_seconds()


def _writer(tmp_path):
    """A writer whose pair puts RTP 0 at T0, a chunk boundary 50 s ago."""
    cfg = BinaryArchiveConfig(
        channel_name="testchan", frequency_hz=10e6, sample_rate=SR,
        output_dir=tmp_path / "raw_buffer", file_duration_sec=DUR,
        compression="none")
    w = BinaryArchiveWriter(cfg)
    w._flush_stop.set()
    w._flush_queue.put(None)
    w._flush_thread.join(timeout=5)
    t0 = float((int(time.time()) // DUR) * DUR - 5 * DUR)
    w.add_timing_snapshot(_gps_ns(t0), 0, pair_age_s=0.0)
    w._check_disk_space = lambda *a, **k: True
    return w, t0


def _gps_ns(unix_s):
    return int(round((unix_s - GPS_MINUS_UNIX_S) * 1e9))


def _truth(k0, n):
    """Samples taken at true indices k0 .. k0+n-1 (true time T0 + k/SR)."""
    return (np.arange(k0, k0 + n) + 1).astype(np.complex64)


def _drain(w):
    bufs = []
    while not w._flush_queue.empty():
        bufs.append(w._flush_queue.get_nowait())
    if w.current_buffer is not None:
        bufs.append(w.current_buffer)
        w.current_buffer = None
    for buf in bufs:
        assert w._flush_minute(buf)


def _label_errors_ms(tmp_path, t0):
    """{true index: label - truth in ms} for every sample the archive holds."""
    r = BinaryArchiveReader(tmp_path / "raw_buffer", "testchan")
    out = {}
    days = sorted(p.name for p in (tmp_path / "raw_buffer" / "testchan").iterdir())
    for day in days:
        for boundary in r.get_available_minutes(day):
            x, _ = r.read_chunk(boundary)
            for i in np.flatnonzero(x):
                k = int(round(x[i].real)) - 1
                label = boundary + i / SR
                out[k] = round((label - (t0 + k / SR)) * 1e3, 6)
    return out


def _recreate(w, t0, k_first, shift, *, break_line=True):
    """The channel comes back with its RTP line moved by ``shift`` samples:
    the sample taken at true index k now carries RTP k + shift.  The recorder
    breaks the writer's line, then seeds the re-created channel's first pair,
    which names the first new sample: radiod's clock then, and the output
    counter then (lateness 0 here)."""
    if break_line:
        w.break_line("channel re-created")
    w.add_timing_snapshot(_gps_ns(t0 + k_first / SR), k_first + shift,
                          pair_age_s=0.0)


@pytest.mark.parametrize("shift", [-BLOCK, BLOCK])
def test_recreation_inside_a_chunk_labels_every_sample_at_its_true_utc(tmp_path, shift):
    """Gap and re-creation inside one chunk: samples before the gap sit on the
    old line, samples after it on the new one, in the same buffer."""
    w, t0 = _writer(tmp_path)
    base = 10 * SR                                   # a chunk boundary
    w.write_samples(_truth(base, 300), base)         # 3 s on the old line
    k1 = base + 600                                  # 3 s of silence
    _recreate(w, t0, k1, shift)
    w.write_samples(_truth(k1, 300), k1 + shift)     # 3 s on the new line
    _drain(w)
    errs = _label_errors_ms(tmp_path, t0)
    assert len(errs) == 600
    wrong = {k: e for k, e in errs.items() if e != 0}
    assert not wrong, (
        f"{len(wrong)} of 600 samples labelled off their true UTC by "
        f"{sorted(set(wrong.values()))} ms (shift {shift:+d} samples)")


@pytest.mark.parametrize("shift", [-BLOCK, BLOCK])
def test_recreation_across_a_chunk_boundary_labels_every_sample_at_its_true_utc(
        tmp_path, shift):
    """The recorder's real gap (~12 s) carries the new line into a later chunk."""
    w, t0 = _writer(tmp_path)
    base = 10 * SR
    w.write_samples(_truth(base, 300), base)
    k1 = base + 300 + 12 * SR
    _recreate(w, t0, k1, shift)
    w.write_samples(_truth(k1, 300), k1 + shift)
    _drain(w)
    errs = _label_errors_ms(tmp_path, t0)
    assert len(errs) == 600
    wrong = {k: e for k, e in errs.items() if e != 0}
    assert not wrong, (
        f"{len(wrong)} of 600 samples labelled off their true UTC by "
        f"{sorted(set(wrong.values()))} ms (shift {shift:+d} samples)")


@pytest.mark.parametrize("shift", [-BLOCK, BLOCK])
def test_one_block_move_keeps_the_writers_counter_epoch(tmp_path, shift):
    """20 ms sits below COUNTER_EPOCH_STEP_S: no new epoch opens.  Anything
    registered in the epoch (T3, T6 anchors) is carried across the move."""
    w, t0 = _writer(tmp_path)
    before = w.counter_epoch_id
    _recreate(w, t0, 20 * SR, shift)
    assert w.counter_epoch_id == before


@pytest.mark.parametrize("shift", [-BLOCK, BLOCK])
def test_one_block_move_keeps_the_ring_trackers_epoch(shift):
    tr = CounterEpochTracker()
    t0 = 1_800_000_000.0
    first = tr.observe(_gps_ns(t0), 0, SR)
    assert tr.observe(_gps_ns(t0 + 20.0), 20 * SR + shift, SR) == first


@pytest.mark.parametrize("shift", [-BLOCK, BLOCK])
def test_without_a_line_break_the_rest_of_the_chunk_sits_one_block_off(tmp_path, shift):
    """The defect the line break removes: kept here so the test above keeps
    its teeth."""
    w, t0 = _writer(tmp_path)
    base = 10 * SR
    w.write_samples(_truth(base, 300), base)
    k1 = base + 600
    _recreate(w, t0, k1, shift, break_line=False)
    w.write_samples(_truth(k1, 300), k1 + shift)
    _drain(w)
    wrong = {e for e in _label_errors_ms(tmp_path, t0).values() if e != 0}
    assert wrong and all(abs(abs(e) - 20.0) < 0.01 for e in wrong)


def test_line_break_counts_and_accepts_a_repeated_pair(tmp_path):
    """The next pair is adopted even when radiod repeats the old snap."""
    w, t0 = _writer(tmp_path)
    w.write_samples(_truth(10 * SR, 100), 10 * SR)
    w.break_line("channel re-created")
    assert w.get_stats()["line_breaks"] == 1
    assert w.current_buffer is None
    assert w.add_timing_snapshot(_gps_ns(t0), 0, pair_age_s=0.0) is True
