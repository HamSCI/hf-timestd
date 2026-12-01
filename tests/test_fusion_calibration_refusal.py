"""A refused hardware calibration: logged on change, exposed, kept out of the vote.

AC0G-B4 and AC1SN (ledger wwvh25-calibration-refused-b4): the sanity guard
in _update_calibration refused a WWVH 2.5 MHz calibration on every 8 s
cycle and logged each refusal at ERROR, 730-870 lines an hour.  The guard
stays: a candidate past the limit never becomes the stored calibration.
What changed:

- the refusal logs when it starts, when the candidate moves by
  CALIBRATION_REFUSAL_LOG_CHANGE_MS, and once when a calibration inside
  the limit is accepted;
- calibration_refusals() publishes the count and the candidate, so the
  condition stays visible between lines;
- the refused broadcast does not vote in the fused D_clock, while its rows
  still reach the calibration so the refusal can clear.
"""

import json
import logging
import tempfile
import time
from pathlib import Path

import pytest

from hf_timestd.core.fusion_status_writer import FusionStatusWriter
from hf_timestd.core.multi_broadcast_fusion import (
    CALIBRATION_REFUSAL_LOG_CHANGE_MS,
    BroadcastCalibration,
    BroadcastMeasurement,
    MultiBroadcastFusion,
)

FUSION_LOGGER = "hf_timestd.core.multi_broadcast_fusion"
KEY = "WWVH_2.50"


def _m(station, freq_mhz, d_clock_ms):
    return BroadcastMeasurement(
        timestamp=time.time(),
        station=station,
        frequency_mhz=freq_mhz,
        d_clock_ms=d_clock_ms,
        propagation_delay_ms=10.0,
        propagation_mode="1F",
        confidence=0.9,
        snr_db=25.0,
        quality_grade="A",
        channel_name=f"{station}_{freq_mhz}",
        raw_arrival_time_ms=100.0,
        uncertainty_ms=1.0,
        kalman_uncertainty_ms=1.0,
    )


@pytest.fixture
def fusion():
    with tempfile.TemporaryDirectory() as td:
        fu = MultiBroadcastFusion(data_root=Path(td))
        fu.kalman_converged = True      # the ±80 ms limit, as on B4
        yield fu


def _refusal_lines(caplog):
    return [r for r in caplog.records
            if r.name == FUSION_LOGGER
            and "HW CALIBRATION SANITY FAILURE" in r.getMessage()]


def _feed(fusion, d_clock, cycles):
    for _ in range(cycles):
        fusion._update_calibration([_m("WWVH", 2.5, d_clock)])


def test_refusal_logs_once_while_the_candidate_holds(fusion, caplog):
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    _feed(fusion, -250.0, 40)
    lines = _refusal_lines(caplog)
    # History needs 5 rows before the first candidate: 36 refusals, 1 line.
    assert len(lines) == 1
    assert lines[0].levelno == logging.ERROR
    assert "+250.0ms" in lines[0].getMessage()
    state = fusion.calibration_refusals()[KEY]
    assert state["refusals"] == 36
    assert state["candidate_ms"] == pytest.approx(250.0)
    assert state["stored_offset_ms"] is None
    assert state["votes"] is False
    # The guard holds: nothing was stored.
    assert KEY not in fusion.calibration


def test_refusal_logs_again_only_on_a_material_change(fusion, caplog):
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    _feed(fusion, -250.0, 40)
    # Below the threshold: the 30-row mean drifts by under 10 ms.
    small = CALIBRATION_REFUSAL_LOG_CHANGE_MS * 0.5
    _feed(fusion, -250.0 - small, 40)
    assert len(_refusal_lines(caplog)) == 1
    # Past it: one more line, not one per cycle.
    _feed(fusion, -300.0, 40)
    lines = _refusal_lines(caplog)
    assert 2 <= len(lines) <= 6          # one line per >=10 ms of travel
    assert all(r.levelno == logging.ERROR for r in lines)
    assert "still refused" in lines[1].getMessage()
    assert fusion.calibration_refusals()[KEY]["refusals"] == 116


def test_refusal_logs_once_when_it_clears(fusion, caplog):
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    _feed(fusion, -250.0, 10)
    # WWVH 2.5 returns: once the 30-row mean sits inside the limit, a
    # calibration is accepted and the refusal clears, once.
    _feed(fusion, -20.0, 40)
    cleared = [r for r in _refusal_lines(caplog)
               if "cleared" in r.getMessage()]
    assert len(cleared) == 1
    assert cleared[0].levelno == logging.WARNING
    assert KEY not in fusion.calibration_refusals()
    assert abs(fusion.calibration[KEY].hardware_offset_ms) <= 80.0


def test_stored_calibration_survives_and_is_reported(fusion, caplog):
    """B4's case: a stored offset near the limit, candidates past it."""
    fusion.calibration[KEY] = BroadcastCalibration(
        station="WWVH", frequency_mhz=2.5, offset_ms=77.3,
        uncertainty_ms=1.0, n_samples=10477, last_updated="",
        hardware_offset_ms=77.3, hardware_converged=True,
    )
    fusion.calibration_update_count = 1000      # past bootstrap
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    _feed(fusion, -250.0, 40)
    assert len(_refusal_lines(caplog)) == 1
    assert fusion.calibration[KEY].hardware_offset_ms == pytest.approx(77.3)
    state = fusion.calibration_refusals()[KEY]
    assert state["candidate_ms"] == pytest.approx(82.3)
    assert state["stored_offset_ms"] == pytest.approx(77.3)
    assert state["target_ms"] == pytest.approx(250.0)


def test_refused_broadcast_does_not_vote(fusion):
    """Two rows skip the MAD pass, so before this fix the refused,
    uncalibrated WWVH 2.5 row pulled the fused D_clock toward -250 ms."""
    _feed(fusion, -250.0, 10)
    assert KEY in fusion.calibration_refusals()
    rows = [_m("WWV", 10.0, 2.0), _m("WWVH", 2.5, -250.0)]
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    result = fusion.fuse(skip_write=True)
    assert result is not None
    assert result.n_broadcasts == 1
    assert abs(result.d_clock_fused_ms - 2.0) < 1.0
    state = fusion.calibration_refusals()[KEY]
    assert state["measurements_excluded"] >= 1
    # Its row still reached the calibration: one more refusal counted.
    assert state["refusals"] == 7


def test_refused_rows_reach_calibration_when_nothing_votes(fusion):
    _feed(fusion, -250.0, 10)
    fusion._read_latest_measurements = lambda *a, **k: [
        _m("WWVH", 2.5, -250.0)]
    assert fusion.fuse(skip_write=True) is None
    assert fusion.calibration_refusals()[KEY]["refusals"] == 7


def test_status_file_publishes_refusals(fusion):
    _feed(fusion, -250.0, 10)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "fusion_status.json"
        writer = FusionStatusWriter(path=path, cycle_interval_sec=8.0)
        writer.update(result=None, chrony_fed=False, skip_reasons=[],
                      fuse_retired=True,
                      calibration_refusals=fusion.calibration_refusals())
        data = json.loads(path.read_text())
        assert data["calibration_refusals"][KEY]["refusals"] == 6
        assert data["calibration_refusals"][KEY]["votes"] is False
        writer.update(result=None, chrony_fed=False, skip_reasons=[])
        assert json.loads(path.read_text())["calibration_refusals"] == {}
    assert "calibration_refusals" in fusion.get_status()
