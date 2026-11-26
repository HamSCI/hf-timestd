"""v3.96 Plan D, Task 6: fusion computes at the station's own position, or
refuses to start (exit 78, EX_CONFIG).

Before v3.96 every station's fusion ran its geometry, IRI and propagation
models at 39.0 N, 98.0 W whenever no position reached it (audit C1, C4, C5).
"""
import logging
import subprocess
import sys
from pathlib import Path

import pytest

import hf_timestd.core.multi_broadcast_fusion as mbf
from hf_timestd.core.multi_broadcast_fusion import (
    MultiBroadcastFusion,
    resolve_fusion_position,
)
from hf_timestd.core.station_position import (
    StationPosition,
    StationPositionError,
)
from tests.station_fixture import TEST_GRID, TEST_LAT, TEST_LON


def test_fusion_refuses_without_position(tmp_path):
    with pytest.raises(ValueError, match="position"):
        MultiBroadcastFusion(data_root=tmp_path)


@pytest.mark.parametrize("kw", [{"receiver_lat": TEST_LAT}, {"receiver_lon": TEST_LON}])
def test_fusion_refuses_half_a_position(tmp_path, kw):
    with pytest.raises(ValueError, match="position"):
        MultiBroadcastFusion(data_root=tmp_path, **kw)


def test_fusion_uses_the_given_position(tmp_path):
    f = MultiBroadcastFusion(data_root=tmp_path, receiver_lat=TEST_LAT, receiver_lon=TEST_LON)
    assert (f.receiver_lat, f.receiver_lon) == (TEST_LAT, TEST_LON)
    assert (f.global_solver.receiver_lat, f.global_solver.receiver_lon) == (TEST_LAT, TEST_LON)


def test_main_exits_ex_config_without_position(tmp_path):
    cfg = tmp_path / "c.toml"; cfg.write_text('[station]\ncallsign = "X1X"\n')
    r = subprocess.run([sys.executable, "-m", "hf_timestd.core.multi_broadcast_fusion",
                        "--config", str(cfg), "--data-root", str(tmp_path)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 78
    assert "grid_square" in r.stderr


def test_position_helper_never_logs_a_coordinate(tmp_path, caplog):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f"[station]\nlatitude = {TEST_LAT}\nlongitude = {TEST_LON}\n")
    with caplog.at_level(logging.INFO):
        pos = resolve_fusion_position(cfg)
    assert pos.source == "precise"
    assert f"{TEST_LAT:.2f}" not in caplog.text and f"{abs(TEST_LON):.2f}" not in caplog.text
    assert TEST_GRID in caplog.text


# Beyond the plan's list.

def test_position_helper_logs_the_start_line(tmp_path, caplog):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[station]\ngrid_square = "{TEST_GRID}"\n')
    with caplog.at_level(logging.INFO):
        resolve_fusion_position(cfg)
    assert f"Fusion station position: grid {TEST_GRID} centre" in caplog.text


def test_position_helper_refuses_a_missing_config(tmp_path):
    with pytest.raises(StationPositionError):
        resolve_fusion_position(tmp_path / "absent.toml")


def test_run_fusion_service_builds_at_the_given_position(monkeypatch, tmp_path):
    seen = {}

    class _Stop(Exception):
        pass

    def _fake(data_root, **kw):
        seen.update(kw)
        raise _Stop

    monkeypatch.setattr(mbf, "MultiBroadcastFusion", _fake)
    pos = StationPosition(lat=TEST_LAT, lon=TEST_LON, source="grid", grid=TEST_GRID)
    with pytest.raises(_Stop):
        mbf.run_fusion_service(tmp_path, enable_chrony=False, position=pos,
                               config_path=tmp_path / "absent.toml")
    assert (seen["receiver_lat"], seen["receiver_lon"]) == (TEST_LAT, TEST_LON)


def test_cli_calibrate_exits_ex_config_without_position(tmp_path, monkeypatch):
    from hf_timestd import cli
    cfg = tmp_path / "c.toml"
    cfg.write_text('[station]\ncallsign = "X1X"\n')

    def _never(*a, **k):
        raise AssertionError("run_fusion_service must not run without a position")

    monkeypatch.setattr(mbf, "run_fusion_service", _never)
    monkeypatch.setattr(sys, "argv", ["hf-timestd", "calibrate", "--config", str(cfg),
                                      "--data-root", str(tmp_path),
                                      "--calib-file", str(tmp_path / "calib.json")])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 78


def _coordinate_texts():
    """Each coordinate rounded and truncated to 2 decimals: the plan's
    rounded check alone misses "41.729..." printed in full."""
    out = []
    for v in (TEST_LAT, abs(TEST_LON)):
        out += [f"{v:.2f}", f"{int(v * 100) / 100:.2f}"]
    return out


def test_no_start_log_line_carries_a_coordinate(tmp_path, caplog):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f"[station]\nlatitude = {TEST_LAT}\nlongitude = {TEST_LON}\n")
    with caplog.at_level(logging.DEBUG):
        resolve_fusion_position(cfg)
    for text in _coordinate_texts():
        assert text not in caplog.text


def test_differential_solver_logs_the_grid_not_the_coordinates(caplog):
    from hf_timestd.core.differential_time_solver import GlobalDifferentialSolver
    with caplog.at_level(logging.INFO):
        GlobalDifferentialSolver(receiver_lat=TEST_LAT, receiver_lon=TEST_LON)
    assert TEST_GRID in caplog.text
    for text in _coordinate_texts():
        assert text not in caplog.text


def test_refusal_names_the_config_path(tmp_path):
    cfg = tmp_path / "absent.toml"
    with pytest.raises(StationPositionError) as e:
        resolve_fusion_position(cfg)
    assert str(cfg) in str(e.value)


# ── Fix round 1: building fusion at the station logs no coordinate ─────

def test_building_fusion_logs_no_coordinate(tmp_path, caplog):
    # Fusion builds hamsci-dsp's HFPropagationModel and ArrivalPatternMatrix
    # and hf-timestd's GlobalDifferentialSolver; each logs where it stands.
    with caplog.at_level(logging.DEBUG):
        MultiBroadcastFusion(data_root=tmp_path, receiver_lat=TEST_LAT, receiver_lon=TEST_LON)
    assert TEST_GRID in caplog.text
    for text in _coordinate_texts():
        assert text not in caplog.text, text


# ── Fix round 4: fusion's journal carries no exact transmitter distance ─

def test_building_fusion_logs_distances_to_ten_km(tmp_path, caplog):
    import re
    with caplog.at_level(logging.DEBUG):
        f = MultiBroadcastFusion(data_root=tmp_path, receiver_lat=TEST_LAT, receiver_lon=TEST_LON)
    exact = list(f.global_solver.distances.values())
    if getattr(f, "arrival_matrix", None) is not None:
        exact += list(f.arrival_matrix.great_circle_distances.values())
    # Every distance logged beside a station name is a multiple of 10 km ...
    logged = re.findall(r"\b(?:WWVB?|WWVH|CHU|BPM)\b\D{0,20}?(\d+(?:\.\d+)?)\s*km",
                        caplog.text)
    assert len(logged) >= 3, caplog.text
    assert all(re.fullmatch(r"\d*0", v) for v in logged), logged
    # ... no exact distance appears ...
    for d in exact:
        for form in (f"{d:.0f} km", f"{d:.1f} km"):
            if not re.fullmatch(r"\d*0 km", form):
                assert form not in caplog.text, form
    # ... and the solver still computes with the exact distances.
    assert any(round(d) % 10 for d in exact)
