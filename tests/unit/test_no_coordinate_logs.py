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
