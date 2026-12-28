#!/usr/bin/env python3
"""A minute without a detection hands the service nothing from an earlier one.

The service writes ``_last_rtp_attempts`` and ``_last_tick_results`` after every
minute, stamped with that minute's time.  On KFS-SE's 25 MHz channel, one
detection at 15:41 UTC on 2026-12-28 was written again for the minutes to 16:27.
"""

import numpy as np
import pytest

from hf_timestd.core.buffer_timing import BufferTiming
from hf_timestd.core.metrology_engine import MetrologyEngine

SR = 24000
MINUTE = 1798474200  # 2026-12-28 16:10:00 UTC
STALE = [{"station": "WWV", "utc_second": MINUTE - 1740, "detected": True}]


@pytest.fixture
def engine(tmp_path, monkeypatch):
    e = MetrologyEngine(raw_buffer_dir=tmp_path, output_dir=tmp_path,
                        channel_name="WWV_25000", frequency_hz=25e6,
                        receiver_grid="CM87tj", sample_rate=SR)
    monkeypatch.setattr(
        e, "_measure_tone_at_known_time",
        lambda **kw: {"station": kw["station_name"], "detected": False,
                      "rejection_reason": "corr_snr_low"})
    e._last_rtp_attempts = STALE
    e._last_tick_results = STALE
    e._decoder_comparison_data = STALE
    return e


def _noise_minute(engine, source="rtp_gps"):
    rng = np.random.default_rng(1)
    n = 60 * SR
    iq = 1.0 + 0.1 * (rng.normal(size=n) + 1j * rng.normal(size=n))
    timing = BufferTiming(sample0_utc=float(MINUTE), sample_rate=SR,
                          source=source, n_snapshots_used=1, jitter_ms=0.0)
    return engine.process_minute(iq.astype(np.complex64), float(MINUTE), 0,
                                 buffer_timing=timing)


def test_a_missed_minute_records_its_own_rejected_attempts(engine):
    assert _noise_minute(engine) == []
    attempts = engine._last_rtp_attempts
    assert attempts
    assert not any(a["detected"] for a in attempts)
    assert all(MINUTE <= a["utc_second"] < MINUTE + 60 for a in attempts)


def test_a_missed_minute_leaves_no_earlier_tick_phase(engine):
    assert _noise_minute(engine) == []
    assert engine._last_tick_results is None
    assert engine._decoder_comparison_data is None
