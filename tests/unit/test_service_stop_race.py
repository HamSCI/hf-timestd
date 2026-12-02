"""A stop signal must not close a writer under the minute in flight.

AC0G-B4, 2026-12-01 22:44:21 UTC, during ``systemctl restart``:
``timestd-metrology-SHARED_5000`` logged "Error processing minute
1796164980: 'NoneType' object has no attribute 'execute'".  SIGTERM
arrived while the main thread sat inside ``_process_minute_data``.
Python runs a signal handler on the main thread, between bytecodes, so
the handler ran in the middle of that minute.  The handler called
``stop()``, and ``stop()`` closed every writer (the SQLite writer sets
``_conn = None``).  When the handler returned, the minute went on to
``writer.write_measurement`` and hit the closed connection.  The minute
was lost and logged as an ERROR.

L2CalibrationService had the same handler: SIGTERM -> ``stop()`` ->
close every L2 writer, under ``_process_channel``'s writes.

These tests deliver the signal from inside the in-flight work (the
same point in the main thread a real SIGTERM reaches) and require that
the work completes, its rows reach the writer, and the writers close
only after the loop exits.
"""
import signal
from types import SimpleNamespace

import numpy as np

from hf_timestd.core import l2_calibration_service as l2s
from hf_timestd.core import metrology_service as ms


class ClosingWriter:
    """Mimics hamsci_dsp's SqliteDataProductWriter: close() drops the
    connection, and a write after close fails the way B4's did."""

    def __init__(self):
        self._conn = []          # stands in for the sqlite3 connection
        self.rows = []
        self.closed_after_rows = None

    def write_measurement(self, rec):
        self._conn.append(rec)   # AttributeError once closed, as on B4
        self.rows.append(rec)

    def close(self):
        if self._conn is not None:
            self.closed_after_rows = len(self.rows)
        self._conn = None


class _Result:
    def __init__(self, station):
        self.station = station

    def model_dump(self, mode='json'):
        return {'station_id': self.station, 'minute': 1796164980}


# ── metrology ──────────────────────────────────────────────────────────


def _metrology(monkeypatch):
    svc = object.__new__(ms.MetrologyService)
    svc.running = True
    svc.channel_name = 'SHARED_5000'
    svc.frequency_hz = 5_000_000
    svc._ring_reader = None
    svc._iono_service = None
    svc._resource_guardian = None
    svc.writer = ClosingWriter()
    for attr in ('test_signal_writer', 'tick_writer', 'attempts_writer',
                 'tick_phase_writer', 'all_arrivals_writer'):
        setattr(svc, attr, None)
    svc.minutes_processed = 0
    svc.processed_minutes = set()
    svc._write_status = lambda *a, **k: None
    svc._write_test_signal = lambda *a, **k: None
    svc.feed_back_ensembles = lambda *_: None

    class SignalMidMinuteEngine:
        """The engine's work is where the main thread spends a minute;
        SIGTERM lands here."""
        sample_rate = 24000
        edge_results_this_minute = None
        _last_edge_results = {}
        _last_leap_second_notice = {}

        def process_minute(self, **kwargs):
            svc._handle_signal(signal.SIGTERM, None)
            return [_Result('WWV'), _Result('WWVH')]

    svc.engine = SignalMidMinuteEngine()
    # run() installs real handlers; keep the test process's own.
    monkeypatch.setattr(ms.signal, 'signal', lambda *a, **k: None)
    return svc


def _one_minute(svc):
    return svc._process_minute_data(
        minute_boundary=1796164980,
        iq_samples=np.zeros(16, dtype=np.complex64),
        system_time=1796164980.0,
        rtp_timestamp=0,
        metadata={},
        buffer_timing=SimpleNamespace(source='rtp', sample0_utc=1796164980.0),
    )


def test_metrology_signal_mid_minute_keeps_the_minute(monkeypatch):
    svc = _metrology(monkeypatch)
    writer = svc.writer
    assert _one_minute(svc) is True
    assert [r['station_id'] for r in writer.rows] == ['WWV', 'WWVH']
    # The signal asked the loop to stop; it did not close the writer
    # under the minute.
    assert svc.running is False
    assert writer._conn is not None


def test_metrology_run_closes_writers_after_the_minute(monkeypatch):
    svc = _metrology(monkeypatch)
    writer = svc.writer
    outcomes = []

    def loop():
        while svc.running:
            outcomes.append(_one_minute(svc))

    monkeypatch.setattr(svc, '_run_ringbuffer_mode', loop)
    svc.run()
    assert outcomes == [True]
    assert len(writer.rows) == 2
    assert writer.closed_after_rows == 2      # closed, and only after the rows


# ── L2 calibration ─────────────────────────────────────────────────────


def _l2(monkeypatch):
    svc = l2s.L2CalibrationService.__new__(l2s.L2CalibrationService)
    svc.running = False
    svc.channels = ['SHARED_5000', 'WWV_10000']
    svc.realtime_iono = False
    svc.poll_interval = 0.0
    svc.l2_writers = {ch: ClosingWriter() for ch in svc.channels}
    svc._seed_last_processed = lambda: None
    processed = []

    def process_channel(channel):
        processed.append(channel)
        if len(processed) == 1:
            svc._handle_signal(signal.SIGTERM, None)
        svc.l2_writers[channel].write_measurement({'channel': channel})

    svc._process_channel = process_channel
    monkeypatch.setattr(l2s.signal, 'signal', lambda *a, **k: None)
    monkeypatch.setattr(l2s, 'SYSTEMD_AVAILABLE', False)
    monkeypatch.setattr(l2s.time, 'sleep', lambda *_: None)
    return svc, processed


def test_l2_signal_mid_channel_keeps_the_write_and_closes_after(monkeypatch):
    svc, processed = _l2(monkeypatch)
    svc.start()
    first = svc.l2_writers['SHARED_5000']
    # The channel in flight finished its write; the loop then stopped
    # before the next channel, and start() closed the writers on exit.
    assert processed == ['SHARED_5000']
    assert first.rows == [{'channel': 'SHARED_5000'}]
    assert first.closed_after_rows == 1
    assert svc.l2_writers['WWV_10000']._conn is None
