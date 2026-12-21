"""Tick-table rows carry the time of their samples, not of the write.

``timestamp_utc`` on tick_timing, tick_phase, detection attempts and
all_arrivals used to hold ``datetime.now()`` at write time, a minute or more
after the samples.  Readers that select a minute by ``timestamp_utc``
(hamsci-physics ``_read_tick_phase_minute`` asks for [M, M+59.999]) then got
the previous minute's rows, and a processing delay would move them further.
Now each row takes ``minute_boundary_utc`` (the start of the minute its
samples cover); ``processed_at`` keeps the write time.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

from hf_timestd.core.metrology_service import MetrologyService, sample_time_iso

MINUTE = 1_766_253_600  # 2025-12-20T18:00:00Z, a minute start


class _Rec:
    def __init__(self):
        self.rows = []

    def write_measurement(self, rec):
        self.rows.append(rec)

    def write_measurements_batch(self, batch):
        self.rows.extend(batch)


def _svc():
    svc = MetrologyService.__new__(MetrologyService)  # bypass the heavy __init__
    svc.channel_name = "WWV 10 MHz"
    svc.frequency_hz = 10e6
    svc.minutes_processed = 0
    svc.writer = _Rec()
    svc.tick_writer = None
    svc.tick_phase_writer = _Rec()
    svc.attempts_writer = _Rec()
    svc.all_arrivals_writer = _Rec()
    window = SimpleNamespace(
        window_start_second=10.0, window_end_second=12.0, phase_rad=0.1,
        timing_offset_ms=0.0, timing_uncertainty_ms=0.1, snr_db=20.0,
        correlation_peak=1.0, coherence_quality=1.0, valid_ticks=2)
    attempt = {"station": "WWV", "detected": True, "utc_second": 10,
               "all_arrivals": [{"peak_rank": 0, "arrival_ms": 5.0}]}
    svc.engine = SimpleNamespace(
        process_minute=lambda **kw: [],
        sample_rate=24000,
        _last_edge_results={},
        _last_tick_results={"WWV": SimpleNamespace(window_results=[window])},
        _last_rtp_attempts=[attempt],
    )
    return svc


def test_sample_time_iso_is_the_minute_start_in_stored_format():
    assert sample_time_iso(MINUTE) == datetime.fromtimestamp(
        MINUTE, tz=timezone.utc).isoformat()
    assert sample_time_iso(MINUTE).endswith("+00:00")


def test_tick_rows_carry_the_minute_of_their_samples():
    svc = _svc()
    svc._process_minute_data(MINUTE, None, float(MINUTE), 0, {}, None)
    rows = (svc.tick_phase_writer.rows + svc.attempts_writer.rows
            + svc.all_arrivals_writer.rows)
    assert svc.tick_phase_writer.rows, "tick_phase wrote nothing"
    assert svc.attempts_writer.rows, "attempts wrote nothing"
    assert svc.all_arrivals_writer.rows, "all_arrivals wrote nothing"
    for r in rows:
        assert r["timestamp_utc"] == sample_time_iso(MINUTE)
        assert r["minute_boundary_utc"] == MINUTE


def test_physics_minute_window_finds_this_minutes_rows():
    """hamsci-physics asks for [M, M+59.999] by timestamp_utc."""
    svc = _svc()
    svc._process_minute_data(MINUTE, None, float(MINUTE), 0, {}, None)
    for r in svc.tick_phase_writer.rows:
        ts = datetime.fromisoformat(r["timestamp_utc"]).timestamp()
        assert MINUTE <= ts <= MINUTE + 59.999


def test_no_tick_row_takes_the_write_time():
    import inspect
    src = inspect.getsource(MetrologyService._process_minute_data)
    assert "'timestamp_utc': datetime.now(" not in src
    assert "'timestamp_utc': now_iso" not in src


class _Loose(SimpleNamespace):
    """An engine result with the named fields; any other field reads 1.0."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return 1.0


def _svc_with_edges():
    """Build the tick_timing row and the edge and CLEAN rows too (review I2)."""
    svc = _svc()
    svc.tick_writer = _Rec()
    comp = _Loose(peak_rank=1, timing_error_ms=0.4, corr_snr_db=9.0,
                  relative_amplitude=0.3)
    tick = _Loose(detected=True, utc_second=10, front_edge_sample=120,
                  sec_in_minute=10, clean_arrivals=[comp])
    edge = _Loose(edges=[tick], ensemble_n_edges=5, n_detected=5, n_attempted=6,
                  mean_edge_snr_db=18.0, doppler_hz=None,
                  doppler_uncertainty_hz=None, ensemble_timing_error_ms=0.2,
                  ensemble_uncertainty_ms=0.05)
    svc.engine._last_edge_results = {"WWV": edge}
    return svc


def test_tick_timing_and_edge_rows_carry_the_minute_of_their_samples():
    svc = _svc_with_edges()
    svc._process_minute_data(MINUTE, None, float(MINUTE), 0, {}, None)
    assert svc.tick_writer.rows, "tick_timing wrote nothing"
    methods = {r.get("detection_method") for r in svc.all_arrivals_writer.rows}
    ranks = {r.get("peak_rank") for r in svc.all_arrivals_writer.rows
             if r.get("detection_method") != "rtp"}
    assert "edge_tick" in methods, methods
    assert 1 in ranks, "no CLEAN multipath row"
    for r in svc.tick_writer.rows + svc.all_arrivals_writer.rows:
        assert r["timestamp_utc"] == sample_time_iso(MINUTE), r
        assert r["minute_boundary_utc"] == MINUTE
