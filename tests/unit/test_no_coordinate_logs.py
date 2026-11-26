"""Fix round 2: no hf-timestd start-up log line carries the station position.

Each class below logs where it stands when it starts.  It names the 6-character
grid instead; the precise latitude and longitude stay in the config.  The
position is the centre of the made-up test grid (tests/station_fixture.py).
"""
import inspect
import logging

import pytest

from tests.station_fixture import TEST_GRID, TEST_LAT, TEST_LON


def _coordinate_texts():
    """Each coordinate rounded and truncated to 2 decimals."""
    out = []
    for v in (TEST_LAT, abs(TEST_LON)):
        out += [f"{v:.2f}", f"{int(v * 100) / 100:.2f}"]
    return out


@pytest.fixture(autouse=True)
def _db_in_tmp(tmp_path, monkeypatch):
    # The SQLite writers default to /var/lib/timestd/phase2/timestd.db.
    import hamsci_dsp.io.sqlite_writer as sw
    monkeypatch.setattr(sw, "DEFAULT_DB_PATH", tmp_path / "timestd.db")


def _l2(tmp_path):
    from hf_timestd.core.l2_calibration_service import L2CalibrationService
    return L2CalibrationService(data_root=tmp_path, receiver_grid=TEST_GRID,
                                receiver_lat=TEST_LAT, receiver_lon=TEST_LON,
                                channels=["WWV 10 MHz"], realtime_iono=False)


def _discriminator(tmp_path):
    from hf_timestd.core.timing_discrimination import TimingDiscriminator
    return TimingDiscriminator(receiver_lat=TEST_LAT, receiver_lon=TEST_LON)


def _station_model(tmp_path):
    from hf_timestd.core.station_model import StationModelFactory
    return StationModelFactory(receiver_lat=TEST_LAT, receiver_lon=TEST_LON)


def _consistency(tmp_path):
    from hf_timestd.core.timing_consistency_validator import TimingConsistencyValidator
    return TimingConsistencyValidator(receiver_lat=TEST_LAT, receiver_lon=TEST_LON)


def _detector(tmp_path):
    from hf_timestd.core.multi_station_detector import MultiStationDetector
    return MultiStationDetector(receiver_lat=TEST_LAT, receiver_lon=TEST_LON,
                                ipc_dir=tmp_path / "ipc")


def _predictor(tmp_path):
    from hf_timestd.core.wwv_geographic_predictor import WWVGeographicPredictor
    return WWVGeographicPredictor(receiver_grid=TEST_GRID)


@pytest.mark.parametrize("build", [_l2, _discriminator, _station_model,
                                   _consistency, _detector, _predictor],
                         ids=lambda f: f.__name__.strip("_"))
def test_start_up_logs_name_the_grid_not_the_coordinates(build, tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        build(tmp_path)
    assert TEST_GRID in caplog.text
    for text in _coordinate_texts():
        assert text not in caplog.text, text


def test_wwvb_feed_line_names_the_grid_not_the_coordinates():
    # The recorder's WWVB set-up needs a live recorder to run; check its
    # source instead.
    from hf_timestd.core import core_recorder_v2
    src = inspect.getsource(core_recorder_v2)
    assert "rx=({self._wwvb_rx_lat" not in src
    assert "WWVB feed_fusion ENABLED" in src


def test_metrology_script_echoes_no_coordinate():
    from pathlib import Path
    sh = (Path(__file__).resolve().parents[2] / "scripts" / "timestd-metrology.sh").read_text()
    for line in sh.splitlines():
        if line.strip().startswith("echo"):
            assert "$LATITUDE" not in line and "${LATITUDE}" not in line, line
            assert "$LONGITUDE" not in line and "${LONGITUDE}" not in line, line


def test_grid_for_log_names_the_grid_and_never_raises():
    from hf_timestd.core.station_position import grid_for_log
    assert grid_for_log(TEST_LAT, TEST_LON) == TEST_GRID
    assert grid_for_log(None, TEST_LON) == "<no position>"
    assert grid_for_log(float("nan"), TEST_LON) == "<no position>"
    assert grid_for_log(95.0, TEST_LON) == "<no position>"


# ── Fix round 3: transmitter distances logged to the nearest 10 km ──────
# Three distances to 1 km from WWV, WWVH and BPM pin the receiver to a
# km or two, finer than the grid.  The log rounds them; the calculations
# keep the exact values.

import re  # noqa: E402

_KM = re.compile(r"(\d+(?:\.\d+)?)\s*km|'(?:WWV|WWVH|BPM)':\s*(\d+(?:\.\d+)?)")


def _exact_km(obj):
    from hf_timestd.core.wwv_geographic_predictor import WWVGeographicPredictor
    if isinstance(obj, WWVGeographicPredictor):
        return [obj._haversine_distance(obj.receiver_lat, obj.receiver_lon, *loc)
                for loc in (obj.WWV_LOCATION, obj.WWVH_LOCATION, obj.BPM_LOCATION)]
    for name in ("distances", "station_distances", "station_distances_km"):
        if hasattr(obj, name):
            return list(getattr(obj, name).values())
    raise AssertionError(f"no distances on {type(obj).__name__}")


def _diff_solver(tmp_path):
    from hf_timestd.core.differential_time_solver import DifferentialTimeSolver
    return DifferentialTimeSolver(receiver_lat=TEST_LAT, receiver_lon=TEST_LON)


@pytest.mark.parametrize("build", [_station_model, _detector, _consistency, _predictor,
                                   _diff_solver],
                         ids=lambda f: f.__name__.strip("_"))
def test_logged_distances_round_to_ten_km(build, tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        obj = build(tmp_path)
    logged = [a or b for a, b in _KM.findall(caplog.text)]
    assert len(logged) >= 3, caplog.text
    for v in logged:
        assert re.fullmatch(r"\d*0", v), (v, caplog.text)
    exact = _exact_km(obj)
    for d in exact:
        if round(d) % 10:
            assert f"{round(d)}" not in caplog.text, d
        assert f"{d:.1f} km" not in caplog.text, d
    # The calculation keeps the exact distances.
    assert any(round(d) % 10 for d in exact)


def test_km_for_log_rounds_to_ten():
    from hf_timestd.core.station_position import km_for_log
    assert km_for_log(2134.6) == 2130
    assert km_for_log(2135.2) == 2140
    assert km_for_log(7.0) == 10
    assert isinstance(km_for_log(11510.4), int)
