"""v3.96 Plan D, Task 5: one resolver for the station position.

Precise latitude and longitude first, then the grid square's centre, and a
refusal when neither exists.  The config template's placeholders
(latitude = longitude = 0.0, grid_square = "<YOUR_GRID>") count as absent.
"""
import pytest

from hf_timestd.core.station_position import (
    EX_CONFIG,
    StationPosition,
    StationPositionError,
    resolve_station_position,
)
from tests.station_fixture import TEST_GRID, TEST_LAT, TEST_LON


def test_precise_position_wins():
    p = resolve_station_position({"station": {"latitude": TEST_LAT, "longitude": TEST_LON,
                                              "grid_square": "AA00aa"}})
    assert (p.lat, p.lon, p.source, p.grid) == (TEST_LAT, TEST_LON, "precise", TEST_GRID)


def test_template_zeroes_fall_back_to_grid():
    p = resolve_station_position({"station": {"latitude": 0.0, "longitude": 0.0,
                                              "grid_square": TEST_GRID}})
    assert p.source == "grid" and (p.lat, p.lon) == (TEST_LAT, TEST_LON)


def test_grid_only():
    p = resolve_station_position({"station": {"grid_square": TEST_GRID}})
    assert p.source == "grid"


@pytest.mark.parametrize("station", [
    {}, {"latitude": 0.0, "longitude": 0.0, "grid_square": "<YOUR_GRID>"},
    {"latitude": "", "longitude": ""}, {"grid_square": "FN3"}, {"latitude": 95.0, "longitude": 10.0},
])
def test_refuses_without_a_position(station):
    with pytest.raises(StationPositionError) as e:
        resolve_station_position({"station": station})
    assert "grid_square" in str(e.value) and "latitude" in str(e.value)


def test_describe_never_carries_a_coordinate():
    p = resolve_station_position({"station": {"latitude": TEST_LAT, "longitude": TEST_LON}})
    text = p.describe()
    assert f"{p.lat:.2f}" not in text and f"{abs(p.lon):.2f}" not in text
    assert TEST_GRID in text


# Beyond the plan's list: the exact describe() strings, and edge cases the
# resolver must not let through.

def test_describe_text_is_exact():
    precise = resolve_station_position({"station": {"latitude": TEST_LAT, "longitude": TEST_LON}})
    grid = resolve_station_position({"station": {"grid_square": TEST_GRID}})
    assert precise.describe() == "grid FN31pr (precise position held, not logged)"
    assert grid.describe() == "grid FN31pr centre"


def test_four_character_grid_uses_its_centre():
    p = resolve_station_position({"station": {"grid_square": " FN31 "}})
    assert (p.source, p.grid) == ("grid", "FN31")


def test_long_grid_keeps_six_characters():
    p = resolve_station_position({"station": {"grid_square": "FN31pr45"}})
    assert (p.source, p.grid, p.lat, p.lon) == ("grid", TEST_GRID, TEST_LAT, TEST_LON)


@pytest.mark.parametrize("grid", ["ZZ99zz", "FNxx", "12AB", "<FN31>", "FN31p"])
def test_malformed_grid_refuses(grid):
    with pytest.raises(StationPositionError):
        resolve_station_position({"station": {"grid_square": grid}})


@pytest.mark.parametrize("lat,lon", [(True, False), (float("nan"), 10.0), (10.0, 181.0)])
def test_bad_numbers_fall_back_to_grid(lat, lon):
    p = resolve_station_position({"station": {"latitude": lat, "longitude": lon,
                                              "grid_square": TEST_GRID}})
    assert p.source == "grid"


def test_one_zero_coordinate_is_a_real_position():
    p = resolve_station_position({"station": {"latitude": 0.0, "longitude": TEST_LON}})
    assert p.source == "precise"


def test_error_names_no_coordinate():
    with pytest.raises(StationPositionError) as e:
        resolve_station_position({"station": {"latitude": 95.25, "longitude": 10.75}})
    assert "95.25" not in str(e.value) and "10.75" not in str(e.value)


def test_missing_station_section_refuses():
    with pytest.raises(StationPositionError):
        resolve_station_position({})


def test_error_is_a_value_error_and_ex_config_is_78():
    assert issubclass(StationPositionError, ValueError)
    assert EX_CONFIG == 78


def test_position_is_frozen():
    p = StationPosition(lat=1.0, lon=2.0, source="grid", grid="JJ00aa")
    with pytest.raises(Exception):
        p.lat = 3.0  # type: ignore[misc]


# ── Fix round 1 ───────────────────────────────────────────────────────

def test_ten_character_grid_from_the_template_resolves():
    # config/timestd-config.toml.template gives "FN31pr42ab" as its example.
    p = resolve_station_position({"station": {"grid_square": "FN31pr42ab"}})
    assert (p.source, p.grid, p.lat, p.lon) == ("grid", TEST_GRID, TEST_LAT, TEST_LON)


@pytest.mark.parametrize("grid", ["FN31pr42a", "FN31pr42abc", "FN31pr42zz"])
def test_broken_long_grid_refuses(grid):
    with pytest.raises(StationPositionError):
        resolve_station_position({"station": {"grid_square": grid}})


def test_error_names_the_config_path_when_given():
    with pytest.raises(StationPositionError) as e:
        resolve_station_position({}, config_path="/etc/hf-timestd/timestd-config.toml")
    assert "/etc/hf-timestd/timestd-config.toml" in str(e.value)


def test_refusal_names_the_grid_lengths_it_takes():
    with pytest.raises(StationPositionError) as e:
        resolve_station_position({})
    assert "4, 6, 8 or 10 characters" in str(e.value)
