"""timestd-fusion journal volume (v3.73 row 18).

On AC0G-B4 timestd-fusion wrote 124,000 lines an hour.  The top lines
repeated one condition on every cycle: "Rejecting outlier" for the same
WWVH channel, the Kalman filter's "Mode transition detected", the
cross-frequency failure and the HW calibration UN-CONVERGE line.  Each
now logs when it appears, then as a periodic count (ConditionLog).
"""

import logging
import tempfile
import time
from pathlib import Path

import pytest

from hf_timestd.core.broadcast_kalman_filter import BroadcastKalmanFilter
from hf_timestd.core.condition_log import ConditionLog
from hf_timestd.core.multi_broadcast_fusion import (
    BroadcastMeasurement,
    MultiBroadcastFusion,
)
from tests.station_fixture import TEST_GRID, TEST_LAT, TEST_LON
from hf_timestd.core.station_position import StationPosition

_POSITION = StationPosition(lat=TEST_LAT, lon=TEST_LON, source="grid", grid=TEST_GRID)

FUSION_LOGGER = "hf_timestd.core.multi_broadcast_fusion"
KALMAN_LOGGER = "hf_timestd.core.broadcast_kalman_filter"


class FakeClock:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


def _m(station, freq_mhz, d_clock_ms, mode="1F"):
    return BroadcastMeasurement(
        timestamp=time.time(),
        station=station,
        frequency_mhz=freq_mhz,
        d_clock_ms=d_clock_ms,
        propagation_delay_ms=10.0,
        propagation_mode=mode,
        confidence=0.9,
        snr_db=25.0,
        quality_grade="A",
        channel_name=f"{station}_{freq_mhz}",
        raw_arrival_time_ms=100.0,
        uncertainty_ms=1.0,
        kalman_uncertainty_ms=1.0,
    )


@pytest.fixture
def fusion_and_clock():
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        fusion = MultiBroadcastFusion(receiver_lat=TEST_LAT, receiver_lon=TEST_LON, data_root=Path(td))
        fusion._conditions = ConditionLog(
            logging.getLogger(FUSION_LOGGER), clock=clock
        )
        fusion._kalman_conditions = ConditionLog(
            logging.getLogger(KALMAN_LOGGER), clock=clock
        )
        yield fusion, clock


def _records(caplog, needle, logger=FUSION_LOGGER):
    return [r for r in caplog.records
            if r.name == logger and needle in r.getMessage()]


OUTLIER_SET = [
    _m("WWV", 10.0, 2.0),
    _m("WWV", 15.0, 2.1),
    _m("WWVH", 10.0, 1.9),
    _m("WWVH", 15.0, 50.0),
]


def test_repeated_outlier_logs_once_then_a_count(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    fusion._read_latest_measurements = lambda *a, **k: list(OUTLIER_SET)
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    for _ in range(5):
        clock.t += 8.0
        result = fusion.fuse(skip_write=True)
        assert result.outliers_rejected >= 1  # the filter still rejects
    first = _records(caplog, "Rejecting outlier")
    assert len(first) == 1
    assert first[0].levelno == logging.WARNING
    assert "WWVH_15.0MHz" in first[0].getMessage()

    # 75 cycles of 8 s after the first reach the 600 s summary interval.
    for _ in range(71):
        clock.t += 8.0
        fusion.fuse(skip_write=True)
    assert len([r for r in _records(caplog, "Rejecting outlier")
                if r.getMessage().startswith("Rejecting outlier")]) == 1
    summary = _records(caplog, "still present")
    assert len(summary) == 1
    assert summary[0].levelno == logging.WARNING
    assert "WWVH_15.0MHz" in summary[0].getMessage()
    assert "75 more" in summary[0].getMessage()


def test_outlier_clear_logs_at_warning(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    fusion._read_latest_measurements = lambda *a, **k: list(OUTLIER_SET)
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    fusion.fuse(skip_write=True)
    fusion._read_latest_measurements = lambda *a, **k: list(OUTLIER_SET[:3])
    clock.t += 601.0
    fusion.fuse(skip_write=True)  # a clean cycle sweeps the old condition
    cleared = _records(caplog, "cleared")
    assert len(cleared) == 1
    assert cleared[0].levelno == logging.WARNING
    assert "WWVH_15.0MHz" in cleared[0].getMessage()


def test_cross_frequency_failure_logs_once(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    spread = [_m("WWVH", 10.0, 1.0), _m("WWVH", 15.0, 20.0)]
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    for _ in range(5):
        clock.t += 8.0
        ok, _reason, _dev = fusion._validate_cross_frequency_d_clock(spread)
        assert not ok  # the verdict itself never changes
    failed = [r for r in _records(caplog, "Cross-frequency validation FAILED")
              if r.levelno >= logging.WARNING]
    assert len(failed) == 1


def test_kalman_repeated_mode_transition_logs_once():
    clock = FakeClock()
    kf = BroadcastKalmanFilter("WWVH_10", "WWVH", 10.0)
    kf._conditions = ConditionLog(
        logging.getLogger(KALMAN_LOGGER), clock=clock
    )
    kf.update(0.0, 20.0)
    verdicts = []
    detect = kf.detect_mode_transition
    kf.detect_mode_transition = lambda inn: verdicts.append(detect(inn)) or verdicts[-1]
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    lg = logging.getLogger(KALMAN_LOGGER)
    lg.addHandler(handler)
    old = lg.level
    lg.setLevel(logging.DEBUG)
    try:
        for i in range(40):
            clock.t += 8.0
            kf.update(80.0 if i % 2 == 0 else -80.0, 20.0)
        lines = [r for r in records if "Mode transition" in r.getMessage()]
        # The filter keeps flagging transitions; the journal hears once.
        assert verdicts.count("MODE_CHANGE") > 1
        assert len(lines) == 1
        assert lines[0].levelno == logging.INFO
    finally:
        lg.removeHandler(handler)
        lg.setLevel(old)


# ---------------------------------------------------------------------
# Fix round 1: each feed keeps its own conditions; every call site and
# the Kalman bank's sweep are covered.
# ---------------------------------------------------------------------

CLEAN_SET = OUTLIER_SET[:3]


def _first_lines(caplog, prefix):
    return [r for r in caplog.records
            if r.name == FUSION_LOGGER and r.getMessage().startswith(prefix)]


def test_each_feed_logs_its_own_outlier_and_clear(fusion_and_clock, caplog):
    """L1 and L2 run separate fuse() passes; L2 publishes D_clock.  An L1
    condition must not hide the onset or the clear of the same one on L2."""
    fusion, clock = fusion_and_clock
    fusion._read_latest_measurements = lambda *a, **k: list(OUTLIER_SET)
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    fusion.fuse(force_l1_only=True, skip_write=True)
    fusion.fuse(skip_write=True)
    firsts = _first_lines(caplog, "Rejecting outlier")
    assert len(firsts) == 2
    assert any("(L1)" in r.getMessage() for r in firsts)
    assert any("(L2)" in r.getMessage() for r in firsts)

    # L2 goes clean, L1 keeps its outlier.
    fusion._read_latest_measurements = lambda *a, **k: list(
        OUTLIER_SET if k.get("force_l1_only") else CLEAN_SET
    )
    for _ in range(80):
        clock.t += 8.0
        fusion.fuse(force_l1_only=True, skip_write=True)
        fusion.fuse(skip_write=True)
    cleared = [r.getMessage() for r in _records(caplog, "cleared")]
    assert any(m.startswith("L2 outlier WWVH_15.0MHz") for m in cleared)
    assert not any(m.startswith("L1 outlier") for m in cleared)


def test_outlier_summary_carries_the_worst_deviation(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    fusion._read_latest_measurements = lambda *a, **k: list(OUTLIER_SET)
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    for _ in range(80):
        clock.t += 8.0
        fusion.fuse(skip_write=True)
    summary = _records(caplog, "still present")
    assert len(summary) == 1
    assert "max |dev|" in summary[0].getMessage()


def test_cross_frequency_feeds_keep_separate_keys(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    spread = [_m("WWVH", 10.0, 1.0), _m("WWVH", 15.0, 20.0)]
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    fusion._validate_cross_frequency_d_clock(spread, feed="L1")
    fusion._validate_cross_frequency_d_clock(spread, feed="L2")
    failed = _first_lines(caplog, "Cross-frequency validation FAILED")
    assert len(failed) == 2
    assert {("(L1)" in r.getMessage(), "(L2)" in r.getMessage())
            for r in failed} == {(True, False), (False, True)}


def _seed_converged(fusion, station, freq):
    from hf_timestd.core.multi_broadcast_fusion import BroadcastCalibration
    key = fusion._get_broadcast_key(station, freq)
    fusion.calibration[key] = BroadcastCalibration(
        station=station, frequency_mhz=freq, offset_ms=0.0,
        uncertainty_ms=1.0, n_samples=50, last_updated=time.time(),
        hardware_offset_ms=0.0, hardware_converged=True,
    )
    fusion.calibration_update_count = 1000  # past bootstrap


@pytest.mark.parametrize("d_clock, prefix", [
    (15.0, "HW Calibration UN-CONVERGE FAST"),
    (5.0, "HW Calibration UN-CONVERGE WWV"),
])
def test_unconverge_logs_once_per_broadcast(fusion_and_clock, caplog,
                                            d_clock, prefix):
    fusion, clock = fusion_and_clock
    _seed_converged(fusion, "WWV", 10.0)
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    for _ in range(12):
        clock.t += 8.0
        fusion._update_calibration([_m("WWV", 10.0, d_clock)])
    lines = _first_lines(caplog, prefix)
    assert len(lines) == 1
    assert lines[0].levelno == logging.INFO


def test_kalman_bank_line_names_feed_and_clears_when_off_air(
        fusion_and_clock, caplog):
    """A broadcast that goes off air stops calling update(); fuse() must
    still sweep its condition so the clear line and its count arrive."""
    fusion, clock = fusion_and_clock
    caplog.set_level(logging.DEBUG)
    kf = fusion._get_or_create_broadcast_kalman("WWVH_10", "WWVH", 10.0, "l2")
    kf.update(0.0, 20.0)
    for i in range(10):
        clock.t += 8.0
        kf.update(80.0 if i % 2 == 0 else -80.0, 20.0)
    lines = [r.getMessage() for r in caplog.records
             if r.name == KALMAN_LOGGER and "Mode transition" in r.getMessage()]
    assert lines == ["L2 WWVH_10: Mode transition detected"]

    # Off air: no more updates for this broadcast; fuse() keeps cycling.
    fusion._read_latest_measurements = lambda *a, **k: []
    clock.t += 601.0
    fusion.fuse(skip_write=True)
    cleared = [r for r in caplog.records
               if "mode transitions: cleared" in r.getMessage()]
    assert len(cleared) == 1
    assert cleared[0].getMessage().startswith("L2 WWVH_10 mode transitions")


# ---------------------------------------------------------------------
# v3.74 row 11: after row 18, timestd-fusion still wrote up to 24,000
# lines an hour on AC0G-B4.  Most were the arrival matrix's window line,
# because fusion fed each L1 row to the matrix on every cycle.
# ---------------------------------------------------------------------

from hf_timestd.core.fusion_loop_metrics import FusionLoopMetrics  # noqa: E402
from hf_timestd.core.multi_broadcast_fusion import (  # noqa: E402
    GRADE_CHANGE_HOLDOFF_S,
    cycle_summary_due,
    demote_iri2020_command_line,
)


class CountingMatrix:
    """Stands in for ArrivalPatternMatrix; counts validate_detection()."""

    def __init__(self, verdict=True):
        self.calls = 0
        self.verdict = verdict

    def validate_detection(self, **kwargs):
        self.calls += 1
        return self.verdict, 0.5, "stub"


def _l1_rows(*minutes):
    rows = {}
    for minute in minutes:
        ts = f"2026-10-21T20:{minute:02d}:00Z"
        rows[f"{ts}|WWV"] = {
            "timestamp_utc": ts, "station_id": "WWV",
            "frequency_mhz": 10.0, "raw_toa_ms": 1.0, "snr_db": 20.0,
            "quality_flag": "A", "channel_name": "SHARED_10000",
        }
    return rows


def _reader_fusion(fusion, matrix, rows):
    fusion.arrival_matrix = matrix
    fusion._check_upstream_freshness = lambda: (True, 1.0)
    fusion._read_l1_metrology = lambda lookback: dict(rows())
    fusion._read_l2_physics = lambda lookback: {}


def test_each_l1_row_trains_the_arrival_window_once(fusion_and_clock):
    """Both feeds read the whole lookback every cycle; the matrix must see
    each detection once, or its window line floods the journal."""
    fusion, _clock = fusion_and_clock
    matrix = CountingMatrix()
    rows = {"now": _l1_rows(1, 2)}
    _reader_fusion(fusion, matrix, lambda: rows["now"])
    for _ in range(5):
        assert len(fusion._read_latest_measurements(30, force_l1_only=True)) == 2
        assert len(fusion._read_latest_measurements(30)) == 2
    assert matrix.calls == 2

    # A new row is judged once; a row that left the lookback is forgotten.
    rows["now"] = _l1_rows(2, 3)
    fusion._read_latest_measurements(30)
    fusion._read_latest_measurements(30)
    assert matrix.calls == 3
    assert len(fusion._physics_verdicts) == 2


def test_cached_physics_verdict_still_lowers_confidence(fusion_and_clock):
    fusion, _clock = fusion_and_clock
    matrix = CountingMatrix(verdict=False)
    _reader_fusion(fusion, matrix, lambda: _l1_rows(1))
    first = fusion._read_latest_measurements(30)[0].confidence
    again = fusion._read_latest_measurements(30)[0].confidence
    assert matrix.calls == 1
    assert first == again == pytest.approx(0.25)  # 0.5 fallback, halved


def test_moderate_discontinuity_logs_once_then_a_count(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    for i in range(80):
        clock.t += 8.0
        fusion._update_long_term_stats(
            [_m("WWVH", 10.0, 20.0 if i % 2 else 0.0)])
    firsts = _first_lines(caplog, "Discontinuity detected for WWVH_10")
    assert len(firsts) == 1
    assert firsts[0].levelno == logging.INFO
    summary = _records(caplog, "Discontinuity WWVH_10.00: still present")
    assert len(summary) == 1
    assert "max Δ 20.00 ms" in summary[0].getMessage()


def test_severe_discontinuity_still_logs_every_time(fusion_and_clock, caplog):
    fusion, clock = fusion_and_clock
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    for i in range(6):
        clock.t += 8.0
        fusion._update_long_term_stats(
            [_m("WWVH", 10.0, 80.0 if i % 2 else 0.0)])
    severe = _records(caplog, "SEVERE DISCONTINUITY")
    assert len(severe) == 5
    assert all(r.levelno == logging.WARNING for r in severe)


def test_fusion_metrics_line_info_once_a_minute(tmp_path, caplog):
    clock = FakeClock()
    m = FusionLoopMetrics(watchdog_sec=1e6, path=tmp_path / "m.json",
                          clock=clock)
    caplog.set_level(logging.DEBUG, logger="hf_timestd.core.fusion_loop_metrics")
    for _ in range(10):  # 10 cycles of 8 s: t = 0 .. 72 s
        m.start_cycle()
        m.finalize_and_emit()
        clock.t += 8.0
    levels = [r.levelno for r in caplog.records
              if r.getMessage().startswith("fusion_metrics")]
    assert len(levels) == 10  # every cycle still reaches DEBUG
    assert levels.count(logging.INFO) == 2  # t = 0 and t = 64 s
    assert levels[-1] == logging.DEBUG  # t = 72 s, 8 s after an INFO

    # t = 80 s, 16 s after the last INFO: only the event can make it INFO.
    m.start_cycle()
    m.mark_event("shm_reconnect_l1")
    m.finalize_and_emit()
    assert caplog.records[-1].levelno == logging.INFO


def test_fusion_metrics_slow_cycle_goes_to_info_at_once(
        tmp_path, caplog, monkeypatch):
    """A cycle that spends 25 % of the watchdog budget is close to an
    alarm: it must reach the journal at once, not at the next minute."""
    import hf_timestd.core.fusion_loop_metrics as flm
    clock = FakeClock()
    monkeypatch.setattr(flm.time, "monotonic", clock)
    m = FusionLoopMetrics(watchdog_sec=10.0, path=tmp_path / "m.json",
                          clock=clock)
    caplog.set_level(logging.DEBUG, logger="hf_timestd.core.fusion_loop_metrics")

    def cycle(start_gap_s, loop_s):
        clock.t += start_gap_s
        m.start_cycle()
        clock.t += loop_s
        payload = m.finalize_and_emit()
        return payload["watchdog_consumed_pct"], caplog.records[-1].levelno

    assert cycle(0.0, 1.0)[1] == logging.INFO  # the first cycle
    pct, level = cycle(7.0, 2.0)  # 9 s later, 20 % of the budget
    assert pct == pytest.approx(20.0) and level == logging.DEBUG
    pct, level = cycle(0.0, 3.0)  # 3 s later, 30 % of the budget
    assert pct == pytest.approx(30.0) and level == logging.INFO


def test_cycle_summary_due():
    assert cycle_summary_due(0.0, None, "B", None)
    assert not cycle_summary_due(30.0, 0.0, "B", "B")
    assert cycle_summary_due(60.0, 0.0, "B", "B")
    # A grade change goes out at once.
    assert cycle_summary_due(8.0, 0.0, "D", "B")
    assert cycle_summary_due(8.0, 0.0, "C", "B", last_grade_log_s=None)


def test_grade_flapping_on_a_boundary_stays_quiet():
    """A grade sitting on a boundary flips each cycle.  One-step changes
    log at most once per GRADE_CHANGE_HOLDOFF_S; a move of two or more
    steps logs at once."""
    # A one-step change 8 s after the last grade-change line waits.
    assert not cycle_summary_due(16.0, 8.0, "B", "C", last_grade_log_s=8.0)
    # The holdoff ends, or the minute comes round.
    assert cycle_summary_due(8.0 + GRADE_CHANGE_HOLDOFF_S, 8.0 + 50.0,
                             "B", "C", last_grade_log_s=8.0)
    # Two steps (B to D) go out at once.
    assert cycle_summary_due(16.0, 8.0, "D", "B", last_grade_log_s=8.0)
    # An unknown grade is news.
    assert cycle_summary_due(16.0, 8.0, "X", "B", last_grade_log_s=8.0)


def test_flapping_grade_logs_info_about_once_a_minute():
    """Drive the caller's bookkeeping over 30 cycles of B/C flapping."""
    last_log = last_grade = last_grade_log = None
    info = 0
    for i in range(30):  # 240 s
        now = 8.0 * i
        grade = "B" if i % 2 == 0 else "C"
        if cycle_summary_due(now, last_log, grade, last_grade,
                             last_grade_log_s=last_grade_log):
            info += 1
            if last_grade is not None and grade != last_grade:
                last_grade_log = now
            last_log, last_grade = now, grade
    # Without the holdoff every cycle would log: 30.  With it, about one
    # line per minute plus the occasional grade change.
    assert info <= 8


def test_run_fusion_service_installs_the_iri2020_filter(monkeypatch):
    """The CLI path (cli.py) calls run_fusion_service directly, so the
    filter must be installed there, not only under __main__."""
    import hf_timestd.core.multi_broadcast_fusion as mbf
    root = logging.getLogger()
    monkeypatch.setattr(root, "filters", [])

    class Stop(Exception):
        pass

    def stop(*a, **k):
        raise Stop

    monkeypatch.setattr(mbf, "MultiBroadcastFusion", stop)
    with pytest.raises(Stop):
        mbf.run_fusion_service(data_root=Path("/nonexistent"),
                               enable_chrony=False, position=_POSITION)
    assert demote_iri2020_command_line in root.filters


def test_iri2020_command_line_goes_to_debug():
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.INFO)
    try:
        rec = logging.LogRecord(
            "root", logging.INFO,
            "/venv/lib/python3.11/site-packages/iri2020/base.py", 56,
            "/venv/.../iri2020_driver 2026 10 21", None, None)
        assert demote_iri2020_command_line(rec) is False
        assert rec.levelno == logging.DEBUG
        root.setLevel(logging.DEBUG)
        assert demote_iri2020_command_line(rec) is True
        # Anything else, and iri2020's own warnings, pass unchanged.
        other = logging.LogRecord(
            "root", logging.WARNING,
            "/venv/lib/python3.11/site-packages/iri2020/base.py", 56,
            "IRI failed", None, None)
        assert demote_iri2020_command_line(other) is True
        assert other.levelno == logging.WARNING
    finally:
        root.setLevel(old)
