#!/usr/bin/env python3
"""The geometry key binds: an arrival no station could have produced is no L1 row.

On SHARED_2500 noise peaks reached L1 labelled WWVH with residuals of
-200..-430 ms.  Absolute arrival = the label's expected delay + residual, so
they sat 180-400 ms BEFORE transmission.  The 5-sigma physics gate admitted
them because the propagation model's WWVH 2.5 sigma reads 71-130 ms, and they
drove a false +236 ms WWVH_2.50 hardware-offset calibration on B4 and AC1SN.

These tests pin the ruling: reject only what NO station window admits
(scatter tail included, ineligible stations included), and fail open whenever
geometry cannot speak.
"""

import logging

import numpy as np
import pytest

import hf_timestd.core.metrology_engine as me
from hf_timestd.core.metrology_engine import MetrologyEngine
from hf_timestd.core.station_arrival_gate import StationWindow, arrival_windows
from hf_timestd.core.wwv_constants import MAX_CALIBRATION_OFFSET_MS as GUARD_MS

# Modelled delays and free-space floors near EM38ww on 2.5 MHz.
DELAYS = {"WWV": 4.24, "WWVH": 22.96, "BPM": 39.66}
FLOORS = {"WWV": 3.73, "WWVH": 22.02, "BPM": 38.37}
# Earliest window lower bound at sigma 0.5 ms: WWV's floor less 3 x 0.5.
EARLIEST = FLOORS["WWV"] - 1.5
# The rule binds only this far before it: fusion's calibration guard
# measures and exposes ruler offsets up to MAX_CALIBRATION_OFFSET_MS.
BOUND = EARLIEST - GUARD_MS


# ---------------------------------------------------------------------
# The pure helper
# ---------------------------------------------------------------------

def _windows(stations=("WWV", "WWVH", "BPM")):
    return arrival_windows({s: DELAYS[s] for s in stations},
                           reference_sigma_ms=0.5,
                           floors_ms={s: FLOORS[s] for s in stations})


def test_an_arrival_before_every_floor_is_impossible():
    from hf_timestd.core.station_arrival_gate import geometrically_impossible
    out = geometrically_impossible({0: -250.0, 1: 22.9}, _windows())
    assert out == {0}


def test_an_arrival_in_a_scatter_tail_is_possible():
    from hf_timestd.core.station_arrival_gate import geometrically_impossible
    w = _windows()
    a = 30.0                     # past WWVH's direct modes, before BPM's floor
    assert not w["WWVH"].contains(a) and w["WWVH"].admits(a)
    assert geometrically_impossible({0: a}, w) == set()


def test_no_windows_means_nothing_is_impossible():
    from hf_timestd.core.station_arrival_gate import geometrically_impossible
    """Geometry that cannot speak rejects nothing."""
    assert geometrically_impossible({0: -250.0}, {}) == set()
    assert geometrically_impossible({0: -250.0}, None) == set()


def test_overlapping_windows_still_rule_out_the_impossible():
    """build_windows skips the overlap refusal; the union still speaks."""
    from hf_timestd.core.station_arrival_gate import (
        build_windows, geometrically_impossible)
    kw = dict(reference_sigma_ms=12.0, floors_ms=FLOORS)
    with pytest.raises(ValueError):
        arrival_windows(DELAYS, **kw)
    w = build_windows(DELAYS, **kw)
    assert geometrically_impossible({0: -250.0, 1: 10.0, 2: 60.0}, w) == {0}


def test_arrival_windows_still_refuses_overlap_unchanged():
    from hf_timestd.core.station_arrival_gate import build_windows
    w = arrival_windows(DELAYS, reference_sigma_ms=0.5, floors_ms=FLOORS)
    assert w == build_windows(DELAYS, reference_sigma_ms=0.5, floors_ms=FLOORS)


def test_only_an_arrival_past_the_guard_before_the_earliest_floor_is_impossible():
    """Before any station could arrive, by more than a ruler fault fusion
    exposes.  Later than every window, or in a gap the model leaves, is the
    model's word, not physics."""
    from hf_timestd.core.station_arrival_gate import geometrically_impossible
    w = _windows()
    lo = min(x.min_ms for x in w.values())
    hi = max(x.scatter_max_ms for x in w.values())
    arrivals = {"past_guard": lo - GUARD_MS - 0.01,
                "inside_guard": lo - GUARD_MS + 0.01,
                "just_before_floor": lo - 0.01,
                "after": hi + 30.0}
    assert geometrically_impossible(arrivals, w) == {"past_guard"}


def test_an_arrival_in_a_gap_between_windows_is_possible():
    from hf_timestd.core.station_arrival_gate import geometrically_impossible
    w = {"WWV": StationWindow("WWV", 2.2, 8.7, 8.7),
         "WWVH": StationWindow("WWVH", 20.5, 27.5, 27.5)}
    assert geometrically_impossible({0: 14.0}, w) == set()


def test_a_non_finite_arrival_is_not_judged():
    from hf_timestd.core.station_arrival_gate import geometrically_impossible
    assert geometrically_impossible({0: float("nan")}, _windows()) == set()


# ---------------------------------------------------------------------
# Through process_minute: what reaches L1
# ---------------------------------------------------------------------

# 2026-12-01 12:00 UTC: BPM is on air on 2.5 MHz (off only 01-07Z).
T_BPM_ON = 1796126400.0
# 2026-12-01 03:00 UTC: BPM is off on 2.5 MHz -- ineligible.
T_BPM_OFF = 1796094000.0


def _make_engine(tmp_path, monkeypatch, channel_name, frequency_hz):
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    out.mkdir()
    eng = MetrologyEngine(
        raw_buffer_dir=raw, output_dir=out, channel_name=channel_name,
        frequency_hz=frequency_hz, receiver_grid="EM38ww",
        precise_lat=38.9, precise_lon=-92.1)
    # Isolate the geometry key: with no arrival matrix the 5-sigma gate
    # never runs, so whatever is dropped here was dropped by geometry.
    eng.arrival_matrix = None
    eng.timing_validator = None
    eng._station_freespace_ms = dict(FLOORS)
    monkeypatch.setattr(me, "_live_station_names",
                        lambda: ["WWV", "WWVH", "BPM"])
    monkeypatch.setattr(
        eng, "_predict_geometric_delay",
        lambda station, system_time=None: (DELAYS.get(station, 0.0), 1000.0, 1.0))
    monkeypatch.setattr(me, "_judge_reference", lambda: (0.5, "T6"))
    return eng


@pytest.fixture
def engine(tmp_path, monkeypatch):
    return _make_engine(tmp_path, monkeypatch, "SHARED_2500", 2_500_000)


@pytest.fixture
def wwv_engine(tmp_path, monkeypatch):
    """WWV-only channel: one window, nothing later to claim a late arrival."""
    return _make_engine(tmp_path, monkeypatch, "WWV_20000", 20_000_000)


def _feed(eng, monkeypatch, errors):
    """Make the legacy detector report ``errors[station]`` residuals."""
    def fake(audio_signal, expected_delay_ms, tone_freq_hz,
             tone_duration_sec, station_name, search_window_ms=None):
        if station_name not in errors:
            return None
        err = errors[station_name]
        return {
            'station': station_name, 'frequency_hz': tone_freq_hz,
            'arrival_ms': expected_delay_ms + err,
            'expected_delay_ms': expected_delay_ms,
            'timing_error_ms': err, 'snr_db': 5.0, 'corr_snr_db': 5.0,
            'detected': True,
        }
    monkeypatch.setattr(eng, "_measure_tone_at_known_time", fake)


def _run(eng, t):
    rng = np.random.default_rng(0)
    iq = (rng.standard_normal(24000 * 60) * 0.01).astype(np.complex64)
    return eng.process_minute(iq, t, rtp_timestamp=1_000_000)


def _stations(results):
    return sorted(getattr(r.station_id, "value", r.station_id) for r in results)


def test_wwvh_before_transmission_never_reaches_l1(engine, monkeypatch):
    # WWVH at -250 ms absolute; WWV at its true path delay.
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV"]


def test_wwvh_in_a_scatter_tail_is_kept(engine, monkeypatch):
    # 30 ms absolute: WWVH's scatter tail, not its direct modes.
    _feed(engine, monkeypatch, {"WWV": 0.1, "WWVH": 30.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]


def test_overlapping_windows_still_reject_the_impossible(engine, monkeypatch,
                                                         caplog):
    """Overlap is a discrimination failure, not a geometry failure.

    AC1SN (T2, sigma ~12 ms): the WWV and WWVH windows overlap, so the gate
    abstains every minute, while its noise sits at -220..-264 ms -- outside
    the union of every window.
    """
    import logging
    monkeypatch.setattr(me, "_judge_reference", lambda: (12.0, "T2"))
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    with caplog.at_level(logging.INFO, logger="hf_timestd.core.metrology_engine"):
        assert _stations(_run(engine, T_BPM_ON)) == ["WWV"]
    assert "ARRIVAL GATE abstains" in caplog.text     # the gate still refuses


def test_overlapping_windows_keep_an_arrival_inside_the_union(engine,
                                                              monkeypatch):
    monkeypatch.setattr(me, "_judge_reference", lambda: (12.0, "T2"))
    # +40 ms on WWVH's label: 63 ms absolute, inside the widened union.
    _feed(engine, monkeypatch, {"WWV": 0.1, "WWVH": 40.0})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]


def test_a_label_with_no_expected_delay_is_not_judged(engine, monkeypatch):
    """No delay for the detection's own label: geometry cannot place it."""
    monkeypatch.setattr(
        engine, "_predict_geometric_delay",
        lambda station, system_time=None: (
            0.0 if station == "WWVH" else DELAYS.get(station, 0.0), 1000.0, 1.0))
    _feed(engine, monkeypatch, {"WWV": 0.1, "WWVH": -273.0})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]


def test_unknown_reference_sigma_rejects_nothing(engine, monkeypatch):
    """No judge and no sidecar sigma: the ruler is unknown, so fail open."""
    monkeypatch.setattr(me, "_judge_reference", lambda: (None, None))
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]


def test_a_failing_check_rejects_nothing(engine, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(me, "_judge_reference", boom)
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]


def test_inside_an_ineligible_stations_window_is_kept(engine, monkeypatch):
    """BPM off its schedule is no candidate, but its window still says
    the arrival is physically possible -- so geometry does not reject it."""
    # 03Z: BPM off on 2.5 MHz.  A WWVH-labelled peak lands at BPM's delay.
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": DELAYS["BPM"] - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_OFF)) == ["WWV", "WWVH"]


def test_ineligible_window_does_not_rescue_the_impossible(engine, monkeypatch):
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_OFF)) == ["WWV"]


def test_the_rejection_is_logged(engine, monkeypatch, caplog):
    import logging
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    with caplog.at_level(logging.INFO, logger="hf_timestd.core.metrology_engine"):
        _run(engine, T_BPM_ON)
    assert ("SHARED_2500: Geometry REJECTED: WWVH arrival=-250.0ms "
            "earlier than any station could arrive") in caplog.text


def test_late_arrival_on_a_wwv_only_channel_is_kept(wwv_engine, monkeypatch):
    """30 ms later than the only window: a ruler or chain-delay fault looks
    like this, and dropping the rows would hide it.  Exposed, not dropped."""
    from hf_timestd.core.station_arrival_gate import arrival_windows as aw
    w = aw({"WWV": DELAYS["WWV"]}, reference_sigma_ms=0.5,
           floors_ms={"WWV": FLOORS["WWV"]})["WWV"]
    late = w.scatter_max_ms + 30.0
    _feed(wwv_engine, monkeypatch, {"WWV": late - DELAYS["WWV"]})
    assert _stations(_run(wwv_engine, T_BPM_ON)) == ["WWV"]


def test_an_arrival_between_wwv_and_wwvh_is_kept(engine, monkeypatch):
    # 14 ms absolute: past WWV's direct modes, before WWVH's floor.
    _feed(engine, monkeypatch, {"WWV": 0.1, "WWVH": 14.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]


def test_just_inside_the_bound_is_kept(engine, monkeypatch):
    # WWV floor 3.73 less 3 x 0.5 ms slack = 2.23 ms, less the 80 ms guard
    # = -77.77 ms; -77.70 ms is inside.
    _feed(engine, monkeypatch, {"WWV": BOUND + 0.07 - DELAYS["WWV"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV"]


def test_just_past_the_bound_is_rejected(engine, monkeypatch):
    _feed(engine, monkeypatch, {"WWV": BOUND - 0.08 - DELAYS["WWV"]})
    assert _stations(_run(engine, T_BPM_ON)) == []


def test_a_ruler_fault_inside_the_guard_reaches_fusion(engine, monkeypatch):
    """40 ms before the earliest floor: a ruler running early looks like
    this, and fusion's guard is what exposes it -- so the row must reach it."""
    _feed(engine, monkeypatch, {"WWV": EARLIEST - 40.0 - DELAYS["WWV"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV"]


def test_beyond_the_guard_is_rejected(engine, monkeypatch):
    _feed(engine, monkeypatch, {"WWV": EARLIEST - 85.0 - DELAYS["WWV"]})
    assert _stations(_run(engine, T_BPM_ON)) == []


# ---------------------------------------------------------------------
# Review fixes: expose a sustained rejection; the check's own guard; NaN
# ---------------------------------------------------------------------

def _warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "geometry" in r.getMessage()]


def test_a_minute_of_only_rejections_raises_the_condition_once(engine,
                                                               monkeypatch,
                                                               caplog):
    """A ruler running early past the bound rejects EVERY row.  Missing rows
    hide that; a condition with onset exposes it -- once, not per minute."""
    # Both labels land past the bound, as a large early ruler shift would.
    _feed(engine, monkeypatch, {"WWV": -300.0 - DELAYS["WWV"],
                                "WWVH": -300.0 - DELAYS["WWVH"]})
    with caplog.at_level(logging.INFO, logger="hf_timestd.core.metrology_engine"):
        assert _stations(_run(engine, T_BPM_ON)) == []
        assert _stations(_run(engine, T_BPM_ON + 60)) == []
    warns = _warnings(caplog)
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "SHARED_2500" in msg and "2/2" in msg and "-300.0" in msg
    st = engine.geometry_rejection_status()
    assert st["total"] == 4 and st["last_minute"] == 2
    assert st["condition_active"] is True


def test_one_noise_rejection_among_real_rows_raises_nothing(engine,
                                                            monkeypatch,
                                                            caplog):
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    with caplog.at_level(logging.INFO, logger="hf_timestd.core.metrology_engine"):
        assert _stations(_run(engine, T_BPM_ON)) == ["WWV"]
    assert _warnings(caplog) == []
    st = engine.geometry_rejection_status()
    assert st["total"] == 1 and st["last_minute"] == 1
    assert st["condition_active"] is False


def test_status_json_publishes_the_geometry_count(tmp_path):
    """The per-channel status.json carries the running count."""
    import json
    from types import SimpleNamespace
    from hf_timestd.core.metrology_service import MetrologyService
    stub = SimpleNamespace(
        channel_name="SHARED_2500", minutes_processed=3,
        status_file=tmp_path / "status.json",
        engine=SimpleNamespace(geometry_rejection_status=lambda: {
            "total": 7, "last_minute": 2, "last_minute_detections": 2,
            "condition_active": True}))
    MetrologyService._write_status(stub, 1796126400, [])
    st = json.loads((tmp_path / "status.json").read_text())
    assert st["geometry_rejections"]["total"] == 7
    assert st["geometry_rejections"]["condition_active"] is True


def test_a_failing_geometry_check_keeps_the_row_and_the_gate(engine,
                                                             monkeypatch,
                                                             caplog):
    """The check's OWN guard: the geometry helper raising fails open, and
    the log-only gate after it still runs.  (Patching build_windows would
    also break arrival_windows, which calls it, and so the gate.)"""
    import hf_timestd.core.station_arrival_gate as sag

    def boom(*a, **k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(sag, "geometrically_impossible", boom)
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    with caplog.at_level(logging.INFO, logger="hf_timestd.core.metrology_engine"):
        assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]
    assert "SHARED_2500: ARRIVAL GATE assigned=" in caplog.text


def test_a_nan_reference_sigma_rejects_nothing(engine, monkeypatch):
    """json.load accepts NaN; a NaN sigma is no measurement of the ruler."""
    monkeypatch.setattr(me, "_judge_reference",
                        lambda: (float("nan"), "T6"))
    _feed(engine, monkeypatch,
          {"WWV": 0.1, "WWVH": -250.0 - DELAYS["WWVH"]})
    assert _stations(_run(engine, T_BPM_ON)) == ["WWV", "WWVH"]
