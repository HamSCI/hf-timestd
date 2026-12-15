"""SIGTERM must end the core recorder well inside systemd's stop timeout.

AC0G-B4, 2026-12-15: radiod@AC0G-B4 restarted at 02:45:48Z.  The core
recorder got SIGTERM at 02:47:40, did not exit within TimeoutStopSec=90 s,
and systemd SIGKILLed it at 02:49:11: a ~107 s archive gap, and the chunks
it held in RAM were lost with it.

Three waits in the stop path had no bound, and the recorder ran them one
channel at a time:

* ``BinaryArchiveWriter.flush()`` blocked on ``Queue.join()`` with no
  timeout, behind a niced flush worker compressing a full chunk;
* ``CoreRecorderV2._shutdown`` stopped the channels in series, so nine
  channels paid nine compressions back to back, where steady state runs
  them in parallel;
* ``StreamRecorderV2.stop()`` took ``self._lock`` unconditionally, and the
  legacy health monitor holds that lock across ``ensure_channel`` (up to
  20 s per attempt) while it re-creates a channel after a radiod restart.

The stop path now hands every channel's pending chunk to its worker first,
then waits for all of them against one deadline.  What finishes inside the
deadline lands on disk; the rest is reported, and the process exits.
"""
from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import numpy as np

from ka9q import StreamQuality

from hf_timestd.core.binary_archive_writer import BinaryArchiveConfig, BinaryArchiveWriter
from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
from hf_timestd.core.stream_recorder_v2 import (
    StreamRecorderConfig,
    StreamRecorderState,
    StreamRecorderV2,
)


def _writer(tmp_path, name="chan"):
    cfg = BinaryArchiveConfig(
        channel_name=name, frequency_hz=10e6, sample_rate=100,
        output_dir=tmp_path / name / "raw_buffer", file_duration_sec=2)
    w = BinaryArchiveWriter(cfg)
    w._gps_time_unix = 1_000_000.0
    w._gps_time_ns_raw = int(w._gps_time_unix * 1e9)
    w._rtp_timesnap = 0
    w._check_disk_space = lambda *a, **k: True
    return w


def _give_pending_chunk(w):
    """A half-filled chunk in RAM: what a SIGTERM finds mid-chunk."""
    boundary = (int(w._gps_time_unix) // w.file_duration_sec) * w.file_duration_sec
    buf = w._start_new_minute(float(boundary), 0)
    n = w.samples_per_chunk // 2
    buf.samples[:n] = (np.ones(n) * 1e-3).astype(np.complex64)
    buf.write_pos = n
    w.current_buffer = buf
    return buf


def _slow_flush(w, seconds, flushed):
    real = w._flush_one_buffer

    def slow(buffer):
        time.sleep(seconds)
        ok = real(buffer)
        flushed.append(w.config.channel_name)
        return ok
    w._flush_one_buffer = slow


def _wedged_flush(w, release):
    def wedged(buffer):
        release.wait(60)
        return False
    w._flush_one_buffer = wedged


def _recorder(tmp_path, name, writer):
    cfg = StreamRecorderConfig(
        ssrc=None, frequency_hz=10e6, sample_rate=100, preset='iq',
        encoding=4, agc_enable=0, gain=0.0, description=name,
        output_dir=tmp_path, receiver_grid='AA00aa', station_config={},
        archive=False, ring_seconds=0)
    sr = StreamRecorderV2(config=cfg, control=MagicMock())
    sr.archive_writer = writer
    sr.state = StreamRecorderState.RECORDING
    sr._running = True
    return sr


def _bare_core(tmp_path, recorders):
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    cr.control = MagicMock()
    cr.recorders = recorders
    cr.output_dir = tmp_path
    cr.start_time = 0.0
    cr.metrics = MagicMock()
    cr._write_status = MagicMock()
    return cr


def _run_with_limit(fn, limit_s):
    """Run fn in a thread; return (finished, elapsed).  A RED hang stays
    bounded so the suite does not hang with it."""
    done = threading.Event()
    errors = []
    t0 = time.monotonic()

    def body():
        try:
            fn()
        except BaseException as exc:  # surfaced below, not swallowed
            errors.append(exc)
        finally:
            done.set()
    threading.Thread(target=body, daemon=True).start()
    finished = done.wait(limit_s)
    elapsed = time.monotonic() - t0
    if errors:
        raise errors[0]
    return finished, elapsed


# ── BinaryArchiveWriter ─────────────────────────────────────────────────

def test_close_with_a_wedged_flush_worker_returns_by_its_deadline(tmp_path):
    w = _writer(tmp_path)
    release = threading.Event()
    _wedged_flush(w, release)
    _give_pending_chunk(w)
    try:
        finished, elapsed = _run_with_limit(lambda: w.close(timeout=0.5), 5.0)
        assert finished, "close() hung behind a wedged flush worker"
        assert elapsed < 2.0
    finally:
        release.set()


def test_close_inside_its_deadline_still_writes_the_pending_chunk(tmp_path):
    w = _writer(tmp_path)
    _give_pending_chunk(w)
    w.close(timeout=10.0)
    assert list((tmp_path / "chan" / "raw_buffer").rglob("*.json")), \
        "the chunk SIGTERM found in RAM must reach disk"


# ── StreamRecorderV2 ────────────────────────────────────────────────────

def test_stop_does_not_wait_for_the_health_monitor_holding_the_lock(tmp_path):
    """The legacy health monitor holds _lock across ensure_channel while it
    re-creates a channel after a radiod restart."""
    sr = _recorder(tmp_path, "HELD", None)
    release = threading.Event()
    held = threading.Event()

    def health_monitor_in_ensure_channel():
        with sr._lock:
            held.set()
            release.wait(60)
    threading.Thread(target=health_monitor_in_ensure_channel, daemon=True).start()
    held.wait(5)
    try:
        finished, elapsed = _run_with_limit(sr.stop, 10.0)
        assert finished, "stop() waited on a lock the health monitor holds"
        assert elapsed < 6.0
        assert sr._running is False
    finally:
        release.set()


def test_stop_stops_the_legacy_stream(tmp_path):
    """The legacy path read get_quality() and never stopped the RadiodStream,
    so its receive thread kept feeding a writer that was closing."""
    sr = _recorder(tmp_path, "LEGACY", None)
    stream = MagicMock()
    stream.get_quality.return_value = StreamQuality()
    stream.stop.return_value = StreamQuality()
    sr.stream = stream
    sr.stop()
    stream.stop.assert_called_once()
    assert sr.stream is None


# ── CoreRecorderV2._shutdown ────────────────────────────────────────────

def test_shutdown_flushes_every_channel_in_parallel(tmp_path):
    flushed = []
    recs = {}
    for i in range(4):
        w = _writer(tmp_path, f"ch{i}")
        _slow_flush(w, 1.0, flushed)
        _give_pending_chunk(w)
        recs[f"ch{i}"] = _recorder(tmp_path, f"ch{i}", w)
    cr = _bare_core(tmp_path, recs)

    finished, elapsed = _run_with_limit(cr._shutdown, 15.0)

    assert finished
    assert sorted(flushed) == ["ch0", "ch1", "ch2", "ch3"]
    assert elapsed < 2.5, f"channels flushed in series ({elapsed:.1f} s for 4 x 1 s)"


def test_shutdown_with_a_wedged_channel_ends_by_the_budget(tmp_path):
    release = threading.Event()
    flushed = []
    recs = {}
    w_bad = _writer(tmp_path, "wedged")
    _wedged_flush(w_bad, release)
    _give_pending_chunk(w_bad)
    recs["wedged"] = _recorder(tmp_path, "wedged", w_bad)
    w_ok = _writer(tmp_path, "ok")
    _slow_flush(w_ok, 0.2, flushed)
    _give_pending_chunk(w_ok)
    recs["ok"] = _recorder(tmp_path, "ok", w_ok)
    cr = _bare_core(tmp_path, recs)
    cr.SHUTDOWN_FLUSH_BUDGET_S = 1.0
    try:
        finished, elapsed = _run_with_limit(cr._shutdown, 10.0)
        assert finished, "one wedged channel held the whole shutdown"
        assert elapsed < 3.0
        assert flushed == ["ok"], "the healthy channel's chunk must still land"
    finally:
        release.set()


def test_shutdown_does_not_pay_each_busy_channel_in_series(tmp_path):
    """After a radiod restart every legacy health monitor may sit in
    ensure_channel holding its lock at once.  The stop must pay that wait
    once, not once per channel."""
    release = threading.Event()
    recs = {}
    for i in range(4):
        sr = _recorder(tmp_path, f"busy{i}", None)
        held = threading.Event()

        def monitor(sr=sr, held=held):
            with sr._lock:
                held.set()
                release.wait(60)
        threading.Thread(target=monitor, daemon=True).start()
        held.wait(5)
        recs[f"busy{i}"] = sr
    cr = _bare_core(tmp_path, recs)
    try:
        finished, elapsed = _run_with_limit(cr._shutdown, 30.0)
        assert finished
        assert elapsed < 5.0, f"busy channels paid in series ({elapsed:.1f} s)"
    finally:
        release.set()


def test_stop_wakes_a_sleeping_health_monitor(tmp_path):
    """The legacy monitor sleeps 5 s between checks; stop must not wait
    out that sleep on every channel."""
    sr = _recorder(tmp_path, "SLEEPER", None)
    sr._health_check_interval = 30.0
    t = threading.Thread(target=sr._health_monitor_loop, daemon=True)
    sr._health_monitor_thread = t
    t.start()
    time.sleep(0.1)
    finished, elapsed = _run_with_limit(sr.stop, 10.0)
    assert finished
    assert elapsed < 1.0, f"stop waited out the monitor's sleep ({elapsed:.1f} s)"
    assert not t.is_alive()
