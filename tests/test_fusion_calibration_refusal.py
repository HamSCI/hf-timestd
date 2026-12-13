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
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.station_fixture import TEST_LAT, TEST_LON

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
        fu = MultiBroadcastFusion(receiver_lat=TEST_LAT, receiver_lon=TEST_LON, data_root=Path(td))
        fu.kalman_converged = True      # the ±80 ms limit, as on B4
        yield fu


def _refusal_lines(caplog):
    return [r for r in caplog.records
            if r.name == FUSION_LOGGER
            and "HW CALIBRATION SANITY FAILURE" in r.getMessage()]


def _refused(fusion):
    return {k for k, v in fusion.calibration_refusals().items()
            if v["state"] == "refused"}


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
    assert KEY not in _refused(fusion)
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
    assert KEY in _refused(fusion)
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


# ── Review round 1: the guard judges the target and can repair itself ──

def _store(fusion, offset_ms, converged=True):
    fusion.calibration[KEY] = BroadcastCalibration(
        station="WWVH", frequency_mhz=2.5, offset_ms=offset_ms,
        uncertainty_ms=1.0, n_samples=10477,
        last_updated=datetime.now(timezone.utc).isoformat(),
        hardware_offset_ms=offset_ms, hardware_converged=converged,
    )


def _votes_wwvh25(fusion):
    rows = [_m("WWV", 10.0, 2.0), _m("WWV", 15.0, 2.1),
            _m("WWVH", 2.5, 2.05)]
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    result = fusion.fuse(skip_write=True)
    return result is not None and result.n_broadcasts == 3


def test_reviewer_stuck_sequence_ends_voting_again(fusion):
    """stuck.py: stored +77.3, a restart (unconverged), 12 updates at
    -250 ms, then converged; then clean rows at 0 ms."""
    _store(fusion, 77.3)
    fusion.calibration_update_count = 1000
    fusion.kalman_converged = False
    _feed(fusion, -250.0, 12)
    assert fusion.calibration[KEY].hardware_offset_ms == pytest.approx(77.3)
    fusion.kalman_converged = True
    _feed(fusion, -250.0, 12)
    assert KEY in _refused(fusion)
    _feed(fusion, 0.0, 500)
    assert KEY not in _refused(fusion)
    # Repair ended inside the calibration: a full window of clean rows,
    # stored offset within the bound of the target.
    assert KEY not in fusion.calibration_refusals()
    assert abs(fusion.calibration[KEY].hardware_offset_ms) <= 3.0
    assert _votes_wwvh25(fusion)


@pytest.mark.parametrize("stored", [None, 77.3])
def test_no_outward_walk_in_the_unconverged_window(fusion, stored):
    """Before: the limit tripled to 240 ms while unconverged, and two
    passes a cycle walked a stored 77.3 to 117.3 in 12 updates."""
    if stored is not None:
        _store(fusion, stored)
        fusion.calibration_update_count = 1000
    fusion.kalman_converged = False
    for _ in range(12):
        _feed(fusion, -150.0, 2)         # L1 and L2 passes
    cal = fusion.calibration.get(KEY)
    if stored is None:
        assert cal is None
    else:
        assert cal.hardware_offset_ms == pytest.approx(stored)
    assert fusion.calibration_refusals()[KEY]["target_ms"] == \
        pytest.approx(150.0)


def test_load_past_the_limit_starts_refused_and_repairs(caplog):
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    with tempfile.TemporaryDirectory() as td:
        first = MultiBroadcastFusion(receiver_lat=TEST_LAT, receiver_lon=TEST_LON, data_root=Path(td))
        _store(first, 117.3)
        first.calibration["WWV_10.00"] = BroadcastCalibration(
            station="WWV", frequency_mhz=10.0, offset_ms=1.0,
            uncertainty_ms=1.0, n_samples=100,
            last_updated=datetime.now(timezone.utc).isoformat(),
            hardware_offset_ms=1.0, hardware_converged=True)
        first._save_calibration()

        fu = MultiBroadcastFusion(receiver_lat=TEST_LAT, receiver_lon=TEST_LON, data_root=Path(td))
        fu.kalman_converged = True
        # Kept, not corrected; refused and exposed.
        assert fu.calibration[KEY].hardware_offset_ms == pytest.approx(117.3)
        state = fu.calibration_refusals()[KEY]
        assert state["stored_offset_ms"] == pytest.approx(117.3)
        assert state["target_ms"] is None
        assert state["votes"] is False
        assert len(_refusal_lines(caplog)) == 1
        # Clean data repair it at the fast rate and the vote returns.
        _feed(fu, 0.0, 40)
        assert KEY not in _refused(fu)
        assert fu.calibration[KEY].hardware_offset_ms <= 80.0


def test_half_noise_mix_still_calibrates(fusion):
    """Refused rows skip the MAD pass; the limit-wide filter about the
    voting median keeps the clean half so the refusal can clear."""
    _feed(fusion, -250.0, 10)
    assert KEY in _refused(fusion)
    rows = [_m("WWV", 10.0, 2.0), _m("WWV", 15.0, 2.1),
            _m("WWVH", 2.5, -18.0), _m("WWVH", 2.5, -250.0)]
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    for _ in range(80):
        result = fusion.fuse(skip_write=True)
    assert fusion.calibration[KEY].hardware_offset_ms == pytest.approx(
        18.0, abs=3.0)
    # A full window of clean rows since the clear: repaired, voting.
    assert KEY not in fusion.calibration_refusals()
    result = fusion.fuse(skip_write=True)
    assert result.n_broadcasts == 3


def test_exclusion_can_leave_a_single_station(fusion):
    """WWV + WWVH only: refusing WWVH leaves one station, so fusion runs
    single-station and stays unconverged."""
    _feed(fusion, -250.0, 10)
    rows = [_m("WWV", 10.0, 2.0), _m("WWV", 15.0, 2.1),
            _m("WWVH", 2.5, -250.0)]
    fusion.kalman_converged = False
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    result = fusion.fuse(skip_write=True)
    assert result.single_station_mode is True
    assert result.n_stations == 1
    assert fusion.kalman_converged is False


def test_target_move_logs_even_when_the_candidate_holds(fusion, caplog):
    _store(fusion, 77.3)
    fusion.calibration_update_count = 1000
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    _feed(fusion, -250.0, 40)
    assert len(_refusal_lines(caplog)) == 1
    _feed(fusion, -290.0, 40)            # candidate stays +82.3
    assert fusion.calibration_refusals()[KEY]["candidate_ms"] == \
        pytest.approx(82.3)
    assert len(_refusal_lines(caplog)) >= 2


def test_hysteresis_no_flip_at_the_edge(fusion, caplog):
    caplog.set_level(logging.DEBUG, logger=FUSION_LOGGER)
    _feed(fusion, -82.0, 35)
    assert KEY in _refused(fusion)
    # 78 ms is inside the limit but not inside limit - margin: stays.
    _feed(fusion, -78.0, 35)
    assert KEY in _refused(fusion)
    assert not [r for r in _refusal_lines(caplog)
                if "cleared" in r.getMessage()]
    _feed(fusion, -70.0, 35)
    assert KEY not in _refused(fusion)


def test_never_refused_target_at_78_stores(fusion):
    _feed(fusion, -78.0, 10)
    assert KEY not in _refused(fusion)
    assert fusion.calibration[KEY].hardware_offset_ms == pytest.approx(78.0)


# ── Review round 2: repair does not vote; common-mode faults go dark ──

def test_two_row_repair_never_votes_the_wrong_offset(fusion):
    """repair2.py: with two rows the MAD pass never runs, so a repairing
    broadcast that voted put its stale +75 ms into the fused D_clock."""
    _store(fusion, 77.3)
    fusion.calibration_update_count = 1000
    _feed(fusion, -250.0, 30)
    assert KEY in _refused(fusion)
    fusion._read_latest_measurements = lambda *a, **k: [
        _m("WWV", 10.0, 2.0), _m("WWVH", 2.5, 0.0)]
    voted_at = None
    for i in range(400):
        result = fusion.fuse(skip_write=True)
        assert abs(result.d_clock_fused_ms - 2.0) <= 3.0, i
        if result.n_broadcasts == 2 and voted_at is None:
            voted_at = i
            # It votes only once repair has ended, near its target.
            assert KEY not in fusion.calibration_refusals()
            assert abs(fusion.calibration[KEY].hardware_offset_ms) <= 3.0
        if voted_at is None and KEY in fusion.calibration_refusals():
            assert fusion.calibration_refusals()[KEY]["votes"] is False
    assert voted_at is not None


def test_common_mode_fault_goes_dark_and_recovers(fusion):
    rows = {("WWV", 10.0): 1.0, ("WWV", 15.0): 1.5,
            ("WWVH", 10.0): 2.0, ("WWVH", 15.0): 2.5}
    step = [0.0]
    fusion._read_latest_measurements = lambda *a, **k: [
        _m(s_, f_, d + step[0]) for (s_, f_), d in rows.items()]
    for _ in range(40):
        assert fusion.fuse(skip_write=True) is not None
    step[0] = 150.0                      # the host label steps 150 ms
    results = [fusion.fuse(skip_write=True) for _ in range(60)]
    assert results[-1] is None           # fusion dark: exposed, not absorbed
    state = fusion.calibration_refusals()
    assert {k for k, v in state.items() if v["state"] == "refused"} == {
        "WWV_10.00", "WWV_15.00", "WWVH_10.00", "WWVH_15.00"}
    for v in state.values():
        assert v["votes"] is False
        assert abs(v["observed_target_ms"] + 150.0) < 5.0   # live
    for k, c in fusion.calibration.items():
        assert abs(c.hardware_offset_ms) <= 80.0
    step[0] = 0.0                        # the fault clears
    results = [fusion.fuse(skip_write=True) for _ in range(150)]
    assert results[-1] is not None
    assert fusion.calibration_refusals() == {}
    assert results[-1].n_broadcasts == 4


def test_refused_again_while_repairing_shows_the_refusal(fusion):
    """Review round 3: a refusal during repair must reach the status
    file, with its live target and counts, not the stale repair."""
    _feed(fusion, -250.0, 30)
    n = 0
    while KEY not in fusion._calibration_repairing and n < 100:
        _feed(fusion, 0.0, 1)
        n += 1
    assert KEY in fusion._calibration_repairing
    _feed(fusion, -250.0, 30)
    assert KEY in fusion._calibration_refusals
    assert KEY not in fusion._calibration_repairing
    state = fusion.calibration_refusals()[KEY]
    assert state["state"] == "refused"
    assert state["votes"] is False
    assert state["target_ms"] > 80.0
    assert state["refusals"] >= 2


def test_refusal_wins_in_the_published_state(fusion):
    """Second guard: if both dicts ever hold a key, refused is shown."""
    _feed(fusion, -250.0, 10)
    fusion._calibration_repairing[KEY] = {
        'stored_offset_ms': 0.0, 'target_ms': 0.0, 'since_monotonic': 0.0,
        'rows': 0, 'measurements_excluded': 0}
    assert fusion.calibration_refusals()[KEY]["state"] == "refused"


def _rows(station, freq_mhz, d_clock_ms, n):
    """n rows a minute apart, as metrology writes them; the Kalman stage
    drops rows that share a timestamp."""
    out = []
    for i in range(n):
        m = _m(station, freq_mhz, d_clock_ms)
        m.timestamp -= 60.0 * (n - i)
        out.append(m)
    return out


def _store_wwv10(fusion, offset_ms=0.0):
    fusion.calibration["WWV_10.00"] = BroadcastCalibration(
        station="WWV", frequency_mhz=10.0, offset_ms=offset_ms,
        uncertainty_ms=1.0, n_samples=10477,
        last_updated=datetime.now(timezone.utc).isoformat(),
        hardware_offset_ms=offset_ms, hardware_converged=True,
    )


def test_first_cycle_after_restart_does_not_vote_a_far_target(fusion):
    """AC0G-B4 12-01 11:04Z: stored +77.26 sits inside the limit, so the
    load seed passed it; history was empty, so the guard had not judged
    it; the first fuse() voted eight -236 ms rows at +77.26 and logged
    -157.6 ms.  The target must be judged before the broadcast votes."""
    _store(fusion, 77.26)
    _store_wwv10(fusion)
    rows = [_m("WWV", 10.0, 2.0)] + _rows("WWVH", 2.5, -236.0, 8)
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    result = fusion.fuse(skip_write=True)
    assert result is not None
    assert result.n_broadcasts == 1
    assert abs(result.d_clock_fused_ms - 2.0) < 1.0
    state = fusion.calibration_refusals()[KEY]
    assert state["state"] == "refused"
    assert state["target_ms"] == pytest.approx(236.0)
    assert state["votes"] is False


def test_first_cycle_alone_publishes_nothing(fusion):
    _store(fusion, 77.26)
    fusion._read_latest_measurements = lambda *a, **k: _rows(
        "WWVH", 2.5, -236.0, 8)
    assert fusion.fuse(skip_write=True) is None
    assert KEY in _refused(fusion)


def test_too_few_rows_to_judge_still_vote(fusion):
    """Under five rows the guard cannot judge a target either; such a
    broadcast votes on its stored offset, as before."""
    _store(fusion, 0.0)
    _store_wwv10(fusion)
    rows = [_m("WWV", 10.0, 2.0), _m("WWVH", 2.5, 2.2)]
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    result = fusion.fuse(skip_write=True)
    assert result.n_broadcasts == 2
    assert KEY not in fusion.calibration_refusals()


def test_in_limit_target_votes_on_the_first_cycle(fusion):
    _store(fusion, 0.0)
    _store_wwv10(fusion)
    rows = [_m("WWV", 10.0, 2.0)] + _rows("WWVH", 2.5, 2.2, 8)
    fusion._read_latest_measurements = lambda *a, **k: list(rows)
    result = fusion.fuse(skip_write=True)
    assert result.n_broadcasts == 9     # rows, not broadcasts
    assert KEY not in fusion.calibration_refusals()


def test_a_noise_minority_is_not_refused_before_the_vote(fusion):
    """The pre-vote judgment takes the median: three noise rows among
    five clean ones leave the target inside the limit."""
    _store(fusion, 0.0)
    rows = _rows("WWVH", 2.5, 2.2, 5) + _rows("WWVH", 2.5, -236.0, 3)
    fusion._refuse_far_targets_before_vote(rows)
    assert KEY not in fusion.calibration_refusals()


def test_pre_vote_and_guard_never_disagree(fusion):
    """Median past the limit but mean inside it: the guard would accept the
    target, so the pre-vote judgment must not refuse, or the broadcast would
    cycle refused -> repairing -> voting -> refused (review finding 4)."""
    _store(fusion, 0.0)
    rows = _rows("WWVH", 2.5, -90.0, 3) + _rows("WWVH", 2.5, -10.0, 2)
    fusion._refuse_far_targets_before_vote(rows)
    assert KEY not in fusion.calibration_refusals()
