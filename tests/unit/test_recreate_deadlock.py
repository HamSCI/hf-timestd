"""Re-creating a silent channel must not hang on the old stream's last batch.

AC0G-B2 2026-12-28: B1's radiod restarted.  Five of six health monitors sat in
_handle_samples waiting for the _lock they held themselves, reached through
RadiodStream.stop(); the main thread waited in get_stats() until systemd's
watchdog killed the recorder."""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from hf_timestd.core import stream_recorder_v2 as sr2
from hf_timestd.core.stream_recorder_v2 import (
    StreamRecorderConfig, StreamRecorderState, StreamRecorderV2)


class _OldStream:
    """Stops as ka9q-python does: the pending batch goes to the callback on
    the caller's thread."""

    def __init__(self, on_samples):
        self._on = on_samples

    def stop(self):
        q = MagicMock(batch_gaps=[], has_gaps=False, first_rtp_timestamp=0,
                      total_samples_delivered=1800, last_rtp_timestamp=0,
                      delivered_rtp_start=0)
        self._on(np.zeros(1800, np.complex64), q)


def _recorder(monkeypatch):
    info = SimpleNamespace(ssrc=7, multicast_address='239.0.0.1', port=5004,
                           gps_time=1, rtp_timesnap=1)
    control = MagicMock()
    control.ensure_channel.return_value = info
    control.get_capabilities.return_value = {}
    r = StreamRecorderV2(config=StreamRecorderConfig(
        ssrc=None, frequency_hz=5_000_000, sample_rate=24_000, preset='iq',
        encoding=4, agc_enable=0, gain=0.0, description='TEST_5000',
        output_dir=Path('/tmp'), receiver_grid='AA00aa', station_config={},
        archive=False, ring_seconds=0), control=control)
    r._measure_line_after_settle = lambda recreated: None
    monkeypatch.setattr(sr2, 'RadiodStream', MagicMock())
    r.channel_info = info
    r.state = StreamRecorderState.RECORDING
    r._running = True
    r.stream = _OldStream(r._handle_samples)
    return r


def test_the_monitor_recreates_a_silent_channel_and_stats_answer(monkeypatch):
    r = _recorder(monkeypatch)
    r._health_check_interval = 0.01
    restored = threading.Event()
    r._on_stream_restored = lambda ch: (setattr(r, '_running', False), restored.set())
    t = threading.Thread(target=r._health_monitor_loop, daemon=True)
    t.start()
    assert restored.wait(5.0), "the health monitor hung on its own lock"
    t.join(5.0)
    out = []
    s = threading.Thread(target=lambda: out.append(r.get_stats()), daemon=True)
    s.start()
    s.join(5.0)
    assert out, "get_stats() hung"
    # The old stream's last batch is kept, not dropped.
    assert out[0]['samples_received'] == 1800


def test_another_thread_still_waits_for_the_lock(monkeypatch):
    r = _recorder(monkeypatch)
    got = []
    with r._lock:
        t = threading.Thread(target=lambda: got.append(r._lock.acquire(timeout=0.05)))
        t.start()
        t.join()
    assert got == [False]
