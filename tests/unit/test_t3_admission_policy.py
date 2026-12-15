"""T3 admission policy (task A5): route 1, modes, jumps, reasons.

Minutes sit 60 s apart from 0.  With no stability history the clock reads
unmeasured, so the window spans 1800 s (30 minutes), the hold 300 s, and the
fill needs 20 pairs.
"""
import json
import logging

import pytest

from hf_timestd.core.clock_stability import (
    HOLD_MIN_S, WINDOW_MIN_S, ClockStability, PhasePoint)
from hf_timestd.core.t3_admission import AdmissionMode
from hf_timestd.core.t3_admission_policy import (
    FILL_MIN_PAIRS, JUMP_MS, AdmissionDecision, FleetCalibration,
    MinuteEvidence, T3AdmissionPolicy, clock_stability_from_block)
from hf_timestd.core.t3_error_record import T3ErrorRecord
from hf_timestd.core.t3_reference_errors import ReferencePair
from hf_timestd.core.t3_sigma_honesty import SigmaHonesty

_MISSING = object()


def ev(i, e3=0.3, e2=_MISSING, *, ref="T6", phase=None, run_id=1.0,
       unresolved=False, no_pair=False, minute=None, t2_sigma=20.0, e4=None,
       t4_sigma=None):
    """Minute ``i`` (utc_minute = 60 i) with T3 error ``e3`` and T2 error
    ``e2`` (default 0.6; None means the row had no T2 error).  With no
    pair, ``t2_sigma`` None means no T2 at all."""
    e2 = 0.6 if e2 is _MISSING else e2
    m = 60 * i if minute is None else minute
    pair = None if no_pair else ReferencePair(ref, e3, e2, e4)
    ph = None if phase is None else PhasePoint(m, phase, run_id)
    return MinuteEvidence(utc_minute=m, pair=pair, phase=ph, t3_sigma_ms=0.5,
                          t2_sigma_ms=t2_sigma, whole_second_unresolved=unresolved,
                          t4_sigma_ms=t4_sigma)


def run(evidence, mode=AdmissionMode.AUTO):
    p = T3AdmissionPolicy(mode)
    return p, [p.observe(e) for e in evidence]


def first_index(decisions, admitted, offset=0):
    for k, d in enumerate(decisions):
        if d.admitted is admitted:
            return k + offset
    return None


def test_day_admits_after_fill_and_hold():
    _, decisions = run(ev(i) for i in range(40))
    assert first_index(decisions, admitted=True) == 24
    assert decisions[24].reason == "admitted by reference (T6)"
    assert decisions[24].route == "reference"
    assert decisions[24].reference == "T6"
    assert decisions[24].since_utc_minute == 24 * 60
    assert decisions[24].n_pairs == 25
    assert decisions[24].t3_median_ms == pytest.approx(0.3)
    assert decisions[24].t2_p95_ms == pytest.approx(0.6)


def test_filling_and_pending_reasons():
    _, decisions = run(ev(i) for i in range(25))
    assert decisions[0].reason == "withheld: window filling (1 of 20 minutes)"
    assert decisions[18].reason == "withheld: window filling (19 of 20 minutes)"
    assert decisions[19].admitted is False
    # The standing state keeps its reason and names the pending change.
    assert decisions[19].reason == (
        "withheld: window filling (19 of 20 minutes); change pending 0 of 300 s")
    assert decisions[23].reason.endswith("; change pending 240 of 300 s")


def night_series():
    # day 0..59, night 60..89, day again from 90
    return [ev(i, 1.2 if 60 <= i < 90 else 0.3) for i in range(150)]


def test_night_withdraws_after_the_p95_fails_and_the_hold_passes():
    _, decisions = run(night_series())
    assert decisions[60].admitted is True
    assert decisions[61].reason.startswith("admitted by reference (T6); change pending 0 of 300 s")
    assert first_index(decisions[60:], admitted=False, offset=60) == 66
    assert decisions[66].reason.startswith("withheld: T2 tracks T6 better")
    assert decisions[66].route is None


def test_withheld_reason_names_the_statistics():
    _, decisions = run(ev(i, 1.2) for i in range(30))
    assert decisions[-1].reason == (
        "withheld: T2 tracks T6 better (median 1.20 vs 0.60 ms, "
        "p95 1.20 vs 0.60 ms)")


def test_wrong_second_withdraws_at_once_and_refills():
    _, decisions = run(ev(i, 600.0 if i == 40 else 0.3) for i in range(80))
    assert decisions[39].admitted is True
    assert decisions[40].admitted is False
    assert decisions[40].reason == "withdrawn: T3 named the wrong second (600 ms against T6)"
    assert decisions[40].n_pairs == 0
    assert first_index(decisions[41:], admitted=True, offset=41) == 65


def test_a_phase_step_within_a_run_is_a_jump():
    _, decisions = run(ev(i, phase=700.0 if i >= 40 else 0.0) for i in range(50))
    assert decisions[39].admitted is True
    assert decisions[40].admitted is False
    assert decisions[40].reason == "withdrawn: T3 jumped 700 ms"


def test_a_run_change_is_not_a_jump():
    _, decisions = run(ev(i, phase=700.0 if i >= 40 else 0.0,
                          run_id=2.0 if i >= 40 else 1.0) for i in range(50))
    assert decisions[40].admitted is True
    assert all(d.admitted for d in decisions[24:])


def test_a_phase_step_below_the_limit_is_no_jump():
    _, decisions = run(ev(i, phase=499.0 if i >= 40 else 0.0) for i in range(50))
    assert decisions[40].admitted is True
    assert JUMP_MS == 500.0


def test_reference_loss_keeps_t3_on_its_record():
    # Meaning changed 2026-12-15: the grace window went.  When the reference
    # stops, T3 stays admitted by its own record; with no learned hour yet
    # and no T2, uncalibrated.  (With T2 present and no record on either
    # side, T2 wins: test_at_start_up_t2_wins_until_the_records_exist.)
    _, decisions = run([ev(i) for i in range(31)]
                       + [ev(i, no_pair=True, t2_sigma=None) for i in range(31, 70)])
    assert decisions[30].admitted is True
    assert decisions[30].route == "reference"
    assert all(d.admitted for d in decisions[30:])
    assert decisions[31].route == "uncalibrated"
    assert decisions[60].route == "uncalibrated"
    assert decisions[60].reason == (
        "admitted uncalibrated (hour 01Z, sigma 3.00 ms = stated x 3; "
        "no T2)")
    assert decisions[-1].transitions == 1


def test_no_t2_admits_on_the_record_route():
    # Meaning changed 2026-12-15: with no T2 to compare against, nothing
    # has proven better than T3.  The change still waits one hold.
    _, decisions = run(ev(i, e2=None) for i in range(30))
    assert first_index(decisions, admitted=True) == 5
    assert decisions[-1].route == "uncalibrated"
    assert decisions[-1].reason.endswith("; no T2)")
    assert decisions[-1].n_pairs == 0


def test_no_reference_at_all():
    # Meaning changed 2026-12-15: a station that never had a reference
    # runs uncalibrated rather than never at all, when no T2 offers itself.
    # With T2 there and no record on either side, T2 holds (ruling 3).
    _, decisions = run(ev(i, no_pair=True) for i in range(30))
    assert not any(d.admitted for d in decisions)
    assert decisions[-1].reason == (
        "withheld: T2 holds at 00Z until T3 has a record (T2 unmeasured)")
    _, decisions = run(ev(i, no_pair=True, t2_sigma=None) for i in range(30))
    assert first_index(decisions, admitted=True) == 5
    assert decisions[4].reason.endswith("; change pending 240 of 300 s")
    assert decisions[-1].route == "uncalibrated"
    assert decisions[-1].basis == "uncalibrated"
    assert decisions[-1].sigma_ms == pytest.approx(3.0)


def test_whole_second_unresolved_withholds_at_once():
    _, decisions = run(ev(i, unresolved=(i == 40)) for i in range(60))
    assert decisions[39].admitted is True
    assert decisions[40].admitted is False
    assert decisions[40].reason == "withheld: T3 has not named the second"
    # The window survives (minute 40 adds no pair); admission returns after
    # one hold.
    assert decisions[39].n_pairs == 30 and decisions[41].n_pairs == 29
    assert first_index(decisions[41:], admitted=True, offset=41) == 46


def test_off_never_admits_and_on_admits_until_a_jump():
    _, off_decisions = run((ev(i) for i in range(40)), AdmissionMode.OFF)
    assert all(not d.admitted for d in off_decisions)
    assert off_decisions[-1].reason == 'off ([timing.t3] admission = "off")'
    assert off_decisions[-1].mode is AdmissionMode.OFF
    _, on_decisions = run((ev(i, 600.0 if i == 10 else 0.3) for i in range(20)),
                          AdmissionMode.ON)
    assert on_decisions[0].admitted and on_decisions[0].route == "forced"
    assert on_decisions[0].reason == (
        'forced on ([timing.t3] admission = "on"), for testing only')
    # jump at 10: withdrawn 10..14, forced again at 15
    assert [d.admitted for d in on_decisions[10:16]] == [False] * 5 + [True]
    assert on_decisions[12].reason == "withdrawn: T3 named the wrong second (600 ms against T6)"
    assert on_decisions[-1].transitions == 2


def test_initial_decisions():
    auto = AdmissionDecision.initial(AdmissionMode.AUTO)
    assert auto.admitted is False and auto.route is None
    assert auto.reason == f"withheld: window filling (0 of {FILL_MIN_PAIRS} minutes)"
    assert auto.stability.window_s == WINDOW_MIN_S
    assert auto.stability.hold_s == HOLD_MIN_S
    assert auto.transitions == 0 and auto.since_utc_minute is None
    assert AdmissionDecision.initial(AdmissionMode.OFF).admitted is False
    on = AdmissionDecision.initial(AdmissionMode.ON)
    assert on.admitted is True and on.route == "forced"
    assert T3AdmissionPolicy(AdmissionMode.AUTO).decision == auto


def test_a_repeated_minute_adds_no_sample():
    policy = T3AdmissionPolicy(AdmissionMode.AUTO)
    for i in range(9):
        policy.observe(ev(i))
    d1 = policy.observe(ev(10))
    d2 = policy.observe(ev(10))
    assert d2 == d1 and policy.decision.n_pairs == d1.n_pairs
    # An older minute changes nothing either.
    assert policy.observe(ev(5)) == d1


def test_transitions_count_once_each(caplog):
    caplog.set_level(logging.WARNING)
    _, decisions = run(night_series())
    # day -> night -> day
    assert decisions[-1].admitted is True
    assert decisions[-1].transitions == 3
    assert sum("T3 admission" in r.message for r in caplog.records
               if r.levelname == "WARNING") == 3


def test_to_block_is_strict_json():
    _, decisions = run(ev(i) for i in range(30))
    decision = decisions[-1]
    block = decision.to_block()
    json.dumps(block, allow_nan=False)
    assert block["mode"] == "auto"
    assert block["admitted"] is True
    assert set(block) == {
        "mode", "admitted", "route", "reason", "reference", "n_pairs",
        "t3_median_ms", "t3_p95_ms", "t2_median_ms", "t2_p95_ms",
        "stability", "since_utc_minute", "transitions",
        # 2026-12-15: the record's fields.
        "basis", "sigma_ms", "stated_sigma_ms", "corrected_sigma_ms",
        "record_hour_utc", "record_days", "record_age_s", "record_bias_ms",
        "bias_applied", "bias_correction_ms", "t2_sigma_ms", "t2_basis",
        "withheld_references",
        # 2026-12-15, ruling 2: T3 against T4 by measured record.
        "t3_outranks_t4", "t3_t6_sigma_ms", "t4_sigma_ms", "t4_basis",
        "t4_rank_reason"}
    assert set(block["stability"]) == {
        "tau_cross_s", "window_s", "hold_s", "drift_ns_per_s", "n_points"}
    json.dumps(AdmissionDecision.initial(AdmissionMode.ON).to_block(),
               allow_nan=False)


def test_clock_stability_round_trips_through_the_block():
    s = ClockStability(tau_cross_s=3840, window_s=3840, hold_s=960,
                       drift_ns_per_s=2.5, n_points=500)
    d = AdmissionDecision.initial(AdmissionMode.AUTO)
    d = AdmissionDecision(**{**d.__dict__, "stability": s})
    assert clock_stability_from_block(d.to_block()["stability"]) == s
    assert clock_stability_from_block(None) is None
    assert clock_stability_from_block({"window_s": "x"}) is None
    assert clock_stability_from_block({"window_s": True, "hold_s": 300,
                                       "n_points": 0}) is None


def _row(i, e3=0.3, t4=0.0, t2=-0.6, phase=0.0, run_id=1.0, old=False,
         unresolved=None):
    row = {
        "kind": "minute",
        "utc_minute": 60 * i,
        "t3": {"sigma_ms": 0.5, "whole_second_unresolved": unresolved},
        "t3_shadow": {"t3_minus_t6_ms": e3},
        "t4_offset_ms": t4,
        "t2_offset_ms": t2,
        "t2_sigma_ms": 20.0,
    }
    if not old:
        row["t3_phase_ms"] = phase
        row["t3_run_id"] = run_id
        row["t2_vs_adopted"] = None
    return row


def test_from_row_reads_a_minute_row():
    e = MinuteEvidence.from_row(_row(3, unresolved=True))
    assert e.utc_minute == 180
    assert e.pair == ReferencePair("T6", 0.3, pytest.approx(0.6))
    assert e.phase == PhasePoint(180, 0.0, 1.0)
    assert e.t3_sigma_ms == 0.5 and e.t2_sigma_ms == 20.0
    assert e.whole_second_unresolved is True
    assert MinuteEvidence.from_row(_row(3)).whole_second_unresolved is False


@pytest.mark.parametrize("phase,run_id", [
    (None, 1.0), (1.0, None), (float("nan"), 1.0), (1.0, float("inf")),
    (True, 1.0), (1.0, False), ("1.0", 1.0)])
def test_from_row_phase_needs_both_finite_numbers(phase, run_id):
    assert MinuteEvidence.from_row(_row(1, phase=phase, run_id=run_id)).phase is None


@pytest.mark.parametrize("row", [
    None, [], {}, {"utc_minute": "x"}, {"utc_minute": True, "t3": 5},
    {"utc_minute": 60, "t3": {"sigma_ms": float("nan")}, "t2_sigma_ms": True}])
def test_from_row_never_raises(row):
    e = MinuteEvidence.from_row(row)
    assert e.pair is None and e.phase is None
    assert e.t3_sigma_ms is None and e.t2_sigma_ms is None
    assert e.whole_second_unresolved is False


def test_a_malformed_minute_changes_nothing():
    policy = T3AdmissionPolicy(AdmissionMode.AUTO)
    d0 = policy.decision
    assert policy.observe(MinuteEvidence.from_row({"utc_minute": "x"})) == d0


def test_seed_skips_old_rows_and_restores_the_window():
    rows = [_row(i, old=(i < 10)) for i in range(30)]
    policy = T3AdmissionPolicy(AdmissionMode.AUTO)
    assert policy.seed(rows) == 20
    assert policy.decision.n_pairs == 20
    assert policy.seed(iter([None, 5, "x"])) == 0
    assert policy.seed(None) == 0


def test_seed_logs_no_warning(caplog):
    caplog.set_level(logging.INFO)
    policy = T3AdmissionPolicy(AdmissionMode.AUTO)
    assert policy.seed(_row(i) for i in range(40)) == 40
    assert policy.decision.admitted is True
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_honesty_sees_every_pair():
    policy = T3AdmissionPolicy(AdmissionMode.OFF)
    for i in range(30):
        policy.observe(ev(i))
    assert isinstance(policy.honesty, SigmaHonesty)
    assert policy.honesty.by_hour()[0].n == 30


def test_a_sparse_good_pair_during_reference_loss_keeps_t3_on():
    # Meaning changed 2026-12-15: no grace runs out, so a sparse pair
    # neither ends nor stretches one.  T3 stays on throughout.
    _, decisions = run([ev(i) for i in range(31)]
                       + [ev(i, e2=None) if i == 50
                          else ev(i, no_pair=True, t2_sigma=None)
                          for i in range(31, 70)])
    assert all(d.admitted for d in decisions[30:])
    assert decisions[50].route == "uncalibrated"
    assert decisions[60].route == "uncalibrated"


def test_a_jump_during_reference_loss_withdraws_until_the_hold_ends():
    # Meaning changed 2026-12-15: the jump still withdraws at once and for
    # one hold; then the record route readmits after its own change hold.
    loss = dict(no_pair=True, t2_sigma=None)
    _, decisions = run([ev(i) for i in range(31)]
                       + [ev(i, phase=0.0, **loss) for i in range(31, 45)]
                       + [ev(45, phase=700.0, **loss)]
                       + [ev(i, phase=700.0, **loss) for i in range(46, 60)])
    assert decisions[44].admitted is True
    assert not any(d.admitted for d in decisions[45:55])
    assert decisions[45].reason == "withdrawn: T3 jumped 700 ms"
    assert decisions[49].reason == "withdrawn: T3 jumped 700 ms"
    assert decisions[55].admitted is True
    assert decisions[55].route == "uncalibrated"


def test_seed_counts_no_transitions():
    policy = T3AdmissionPolicy(AdmissionMode.AUTO)
    assert policy.seed(_row(i) for i in range(40)) == 40
    d = policy.decision
    assert d.admitted is True and d.n_pairs == 30
    assert d.transitions == 0 and d.since_utc_minute is None
    # Live minutes count from process start.
    d = policy.observe(ev(40, 600.0))
    assert d.admitted is False and d.transitions == 1
    assert d.since_utc_minute == 40 * 60


def test_jump_reasons_name_the_magnitude():
    _, decisions = run(ev(i, phase=-700.0 if i >= 40 else 0.0) for i in range(41))
    assert decisions[40].reason == "withdrawn: T3 jumped 700 ms"
    _, decisions = run(ev(i, -600.0 if i == 40 else 0.3) for i in range(41))
    assert decisions[40].reason == "withdrawn: T3 named the wrong second (600 ms against T6)"


# ── final review I-1: a failing policy closes T3 ─────────────────────


def _break_stability(p):
    def boom():
        raise RuntimeError("stability broke")
    p._estimator.stability = boom
    p._stability_at = None      # recompute on the next minute


def test_a_failing_policy_withdraws_at_once_and_logs_once(caplog):
    caplog.set_level(logging.INFO)
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    decisions = [p.observe(ev(i)) for i in range(30)]
    assert decisions[24].admitted is True and decisions[29].transitions == 1
    real = p._estimator.stability
    _break_stability(p)
    caplog.clear()
    failed = [p.observe(ev(i)) for i in range(30, 60)]
    assert all(not d.admitted for d in failed)
    assert failed[0].reason == "withheld: admission policy failed (RuntimeError)"
    assert failed[0].since_utc_minute == 30 * 60
    assert failed[-1].transitions == 2
    assert sum(r.levelname == "ERROR" for r in caplog.records) == 1
    assert sum(r.levelname == "WARNING" for r in caplog.records) == 1
    # Recovery: the window starts again, as after a jump.
    p._estimator.stability = real
    caplog.clear()
    back = [p.observe(ev(i)) for i in range(60, 100)]
    assert back[0].admitted is False and back[0].n_pairs <= 1
    assert first_index(back, admitted=True) == 24
    # A new failure streak logs again.
    _break_stability(p)
    caplog.clear()
    p.observe(ev(100))
    p.observe(ev(101))
    assert sum(r.levelname == "ERROR" for r in caplog.records) == 1


def test_a_failing_policy_closes_on_too_and_off_stays_off():
    on = T3AdmissionPolicy(AdmissionMode.ON)
    on.observe(ev(0))
    _break_stability(on)
    d = on.observe(ev(1))
    assert d.admitted is False
    assert d.reason == "withheld: admission policy failed (RuntimeError)"
    off = T3AdmissionPolicy(AdmissionMode.OFF)
    _break_stability(off)
    d = off.observe(ev(0))
    assert d.admitted is False
    assert d.reason == 'off ([timing.t3] admission = "off")'


# ── 2026-12-15: T3 stays on when GPS goes (own record, route 2) ──────

DAY = 86400
HOUR = 3600


def learned_record(t3=0.3, t2=0.6, days=3, sigma=0.5):
    """Days 0..days-1, every hour, 40 minutes each.  ``t3``/``t2`` take a
    number or a function of the hour (None: no T2)."""
    rec = T3ErrorRecord()
    for d in range(days):
        for h in range(24):
            e3 = t3(h) if callable(t3) else t3
            e2 = t2(h) if callable(t2) else t2
            for k in range(40):
                rec.add(d * DAY + h * HOUR + 60 * k, e3, sigma, e2)
    return rec


def at(t, e3=0.3, e2=0.6, **kw):
    """Evidence at absolute second ``t`` (a whole minute)."""
    return ev(0, e3, e2, minute=t, **kw)


def policy_with(record, **kw):
    return T3AdmissionPolicy(AdmissionMode.AUTO, record=record, **kw)


def admitted_by_reference(p, t0, minutes=31):
    for k in range(minutes):
        d = p.observe(at(t0 + 60 * k))
    assert d.admitted and d.route == "reference"
    return t0 + 60 * minutes


def test_gps_loss_keeps_t3_admitted_by_day_and_by_night():
    p = policy_with(learned_record())
    t = admitted_by_reference(p, 4 * DAY + 12 * HOUR)
    out = [p.observe(at(t + 60 * k, no_pair=True)) for k in range(24 * 60)]
    assert all(d.admitted for d in out)
    assert all(d.route == "record" for d in out)
    assert out[-1].transitions == 1
    hours = {d.record_hour_utc for d in out}
    assert hours == set(range(24))
    # Hour 12 learned 3 days, and a fourth from the 31 reference minutes.
    d = out[0]
    assert d.basis == "own record" and d.record_days == 4
    assert d.reason.startswith(
        "admitted by own record (hour 12Z, 4 days, age 0 h, sigma ")


def test_gps_loss_at_night_needs_no_daytime_verdict():
    # Route 1 withholds T3 at night (T2 tracks the reference better); when
    # the reference goes, the record decides, and with no T2 T3 stays on.
    p = policy_with(learned_record(t2=None))
    t0 = 4 * DAY + 4 * HOUR
    for k in range(40):
        d = p.observe(at(t0 + 60 * k, e3=1.2, e2=0.6))
    assert d.admitted is False and d.reason.startswith("withheld: T2 tracks")
    t = t0 + 40 * 60
    out = [p.observe(at(t + 60 * k, e2=None, no_pair=True)) for k in range(60)]
    assert out[4].admitted is False and out[5].admitted is True
    assert out[-1].route == "record"


def test_gps_loss_with_no_record_runs_uncalibrated():
    # No T2 either: nothing has proven better, so T3 runs uncalibrated.
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    t = admitted_by_reference(p, 0)
    d = p.observe(at(t, no_pair=True, t2_sigma=None))
    assert d.admitted and d.route == "uncalibrated" and d.basis == "uncalibrated"
    assert d.sigma_ms == pytest.approx(3.0)
    assert d.stated_sigma_ms == pytest.approx(0.5)
    # Hour 00Z holds one day (the 31 reference minutes), not three.
    assert d.record_age_s is None and d.record_days == 1


def test_t2_wins_only_while_measured_better():
    # T2 measured 0.1 ms in hours 00-11 and 1.0 ms in 12-23; T3 0.3 ms.
    rec = learned_record(t2=lambda h: 0.1 if h < 12 else 1.0)
    p = policy_with(rec)
    t0 = 3 * DAY + 12 * HOUR
    for k in range(31):
        p.observe(at(t0 + 60 * k, e2=1.0))
    t = t0 + 31 * 60
    out = {}
    for k in range(24 * 60):
        d = p.observe(at(t + 60 * k, no_pair=True))
        out[t + 60 * k] = d
    for m, d in out.items():
        h = (m // HOUR) % 24
        if (m % HOUR) // 60 < 10:
            continue            # inside a change hold
        assert d.admitted is (h >= 12), (h, d.reason)
        if h < 12:
            assert d.reason.startswith(f"withheld: T2 measured better at {h:02d}Z")
            assert d.t2_basis == "record"
            assert d.t2_sigma_ms < d.sigma_ms


def test_at_start_up_t2_wins_until_the_records_exist():
    # Michael's ruling 3 (2026-12-15): with T2 available and no record on
    # either side, T3 defers to T2, whatever T2 states.
    for t2_sigma in (0.01, 20.0):
        p = T3AdmissionPolicy(AdmissionMode.AUTO)
        out = [p.observe(MinuteEvidence(
            utc_minute=60 * k, pair=None, phase=None, t3_sigma_ms=5.0,
            t2_sigma_ms=t2_sigma, whole_second_unresolved=False))
            for k in range(10)]
        assert not any(d.admitted for d in out)
        assert out[-1].reason == (
            "withheld: T2 holds at 00Z until T3 has a record (T2 unmeasured)")
        assert out[-1].sigma_ms == pytest.approx(15.0)
        assert out[-1].t2_basis is None
    # A T3 admitted by reference that then loses it, with no record yet,
    # yields to T2 after one hold.
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    t = admitted_by_reference(p, 0)
    out = [p.observe(at(t + 60 * k, no_pair=True)) for k in range(10)]
    assert out[4].admitted is True and out[5].admitted is False
    assert out[5].reason.startswith("withheld: T2 holds at 00Z")


def test_with_only_t3_measured_t3_must_beat_t2s_stated_sigma():
    # T3 holds a record (0.3 ms); T2 none.  T2 states 20 ms: T3 stays on.
    p = policy_with(learned_record(t2=None))
    t = admitted_by_reference(p, 4 * DAY, minutes=31)
    out = [p.observe(at(t + 60 * k, e2=None, no_pair=True)) for k in range(10)]
    assert all(d.admitted for d in out)
    assert out[-1].reason.endswith("; T2 states 20.00 ms)")
    # T2 states 0.1 ms: T3's 0.3 ms record does not beat it.
    q = policy_with(learned_record(t2=None))
    t = admitted_by_reference(q, 4 * DAY, minutes=31)
    out = [q.observe(at(t + 60 * k, e2=None, no_pair=True, t2_sigma=0.1))
           for k in range(10)]
    assert out[4].admitted is True and out[5].admitted is False
    assert out[5].reason.startswith("withheld: T2 states 0.10 ms at 00Z")


def test_published_sigma_grows_with_age_during_loss():
    # Error 1.0 ms against a stated 0.5: the record term outgrows the live
    # term (0.5 x rms_z 2 = 1.0 ms) from the first day.
    p = policy_with(learned_record(t3=1.0, t2=None))
    t = admitted_by_reference(p, 3 * DAY)
    sig = {}
    for k in range(3 * 24 * 60):
        m = t + 60 * k
        d = p.observe(at(m, e2=None, no_pair=True))
        if (m // HOUR) % 24 == 6 and (m % HOUR) == 0:
            sig[m // DAY] = (d.sigma_ms, d.record_age_s)
    days = sorted(sig)
    assert len(days) == 3
    sigmas = [sig[k][0] for k in days]
    ages = [sig[k][1] for k in days]
    assert sigmas[0] < sigmas[1] < sigmas[2]
    assert ages[0] < ages[1] < ages[2]
    assert all(d.admitted for d in [p.decision])


def test_the_fleet_is_never_required_and_never_goes_below_rms():
    rec_a, rec_b = learned_record(t2=None), learned_record(t2=None)
    plain, fleet = policy_with(rec_a), policy_with(rec_b)
    t0 = 9 * DAY
    for p in (plain, fleet):
        admitted_by_reference(p, t0)
    t = t0 + 31 * 60
    for k in range(120):
        m = t + 60 * k
        hour = (m // HOUR) % 24
        a = plain.observe(at(m, e2=None, no_pair=True))
        b = fleet.observe(dataclasses_replace(
            at(m, e2=None, no_pair=True),
            fleet=FleetCalibration(hour_utc=hour, utc_minute=m)))
        assert a.admitted and b.admitted
        assert b.sigma_ms <= a.sigma_ms
        assert b.sigma_ms >= rec_b.hour(hour).rms_ms
    assert b.record_age_s == 0 and a.record_age_s > 6 * DAY


def dataclasses_replace(e, **kw):
    import dataclasses
    return dataclasses.replace(e, **kw)


def test_the_bias_is_published_and_applied_only_past_the_threshold():
    big = policy_with(learned_record(t3=1.0, t2=None, days=14))
    small = policy_with(learned_record(t3=0.9, t2=None, days=14))
    t = 14 * DAY + 6 * HOUR + 39 * 60      # one day after the last minute
    for p in (big, small):
        d = p.observe(at(t, e2=None, no_pair=True))
    db, ds = big.decision, small.decision
    assert db.record_bias_ms == pytest.approx(1.0) and db.bias_applied is True
    assert db.bias_correction_ms == pytest.approx(-1.0)
    assert db.corrected_sigma_ms < db.sigma_ms
    assert ds.record_bias_ms == pytest.approx(0.9) and ds.bias_applied is False
    assert ds.bias_correction_ms is None and ds.corrected_sigma_ms is None
    block = db.to_block()
    assert block["bias_applied"] is True
    assert block["bias_correction_ms"] == pytest.approx(-1.0)
    del d


def test_safety_rules_withdraw_on_route_two():
    p = policy_with(learned_record(t2=None))
    t = admitted_by_reference(p, 4 * DAY)
    p.observe(at(t, e2=None, no_pair=True, phase=0.0))
    d = p.observe(at(t + 60, e2=None, no_pair=True, phase=700.0))
    assert d.admitted is False and d.reason == "withdrawn: T3 jumped 700 ms"
    for k in range(2, 12):
        d = p.observe(at(t + 60 * k, e2=None, no_pair=True, phase=700.0))
    assert d.admitted is True and d.route == "record"
    d = p.observe(at(t + 60 * 12, e2=None, no_pair=True, unresolved=True))
    assert d.admitted is False and d.reason == "withheld: T3 has not named the second"
    # A wrong second against a reference that returns, while the record
    # holds T3 on: withdrawn at once.
    for k in range(13, 25):
        d = p.observe(at(t + 60 * k, e2=None, no_pair=True))
    assert d.admitted is True
    d = p.observe(at(t + 60 * 25, 600.0))
    assert d.admitted is False
    assert d.reason == "withdrawn: T3 named the wrong second (600 ms against T6)"


def test_a_withheld_reference_counts_as_none():
    p = T3AdmissionPolicy(AdmissionMode.AUTO, withheld_references={"T6"})
    out = [p.observe(ev(i)) for i in range(40)]
    assert not any(d.route == "reference" for d in out)
    # No record on either side and T2 there: T2 holds (ruling 3).
    assert not any(d.admitted for d in out)
    assert out[-1].reason.startswith("withheld: T2 holds at 00Z")
    assert out[-1].n_pairs == 0
    assert p.record.last_minute is None          # nothing learned
    assert out[-1].withheld_references == ("T6",)
    assert out[-1].to_block()["withheld_references"] == ["T6"]
    # A reference the switch does not name still serves.
    q = T3AdmissionPolicy(AdmissionMode.AUTO, withheld_references={"T6"})
    out = [q.observe(ev(i, ref="T4")) for i in range(30)]
    assert out[-1].route == "reference" and out[-1].reference == "T4"


def test_a_withheld_reference_never_withdraws_on_its_error():
    p = T3AdmissionPolicy(AdmissionMode.AUTO, withheld_references={"T6"})
    # No T2 offers itself, so T3 stands admitted, uncalibrated.
    out = [p.observe(ev(i, 600.0 if i == 20 else 0.3, t2_sigma=None))
           for i in range(30)]
    assert out[20].admitted is True


def test_witness_minutes_teach_the_record():
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    for i in range(30):
        row = _row(i)
        row["t3"]["state"] = "WITNESS"
        p.observe(MinuteEvidence.from_row(row))
    assert p.record.hour(0).n == 30
    assert p.record.last_minute == 29 * 60


def test_untrusted_minutes_teach_the_record_nothing():
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    p.observe(ev(0))
    p.observe(ev(1, unresolved=True))
    p.observe(ev(2, 600.0))                  # wrong second
    p.observe(ev(3))                         # inside the jump's hold
    assert p.record.hour(0).n == 1


def test_seed_record_from_rows():
    rows = ([_row(i) for i in range(20)]
            + [_row(20, unresolved=True), _row(21, e3=600.0), None, {"x": 1}]
            + [_row(i) for i in range(22, 30)])
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    assert p.seed_record(rows) == 28
    assert p.record.hour(0).n == 28
    # Seeding again adds nothing: the record ignores minutes it has seen.
    assert p.seed_record(rows) == 0
    q = T3AdmissionPolicy(AdmissionMode.AUTO, withheld_references={"T6"})
    assert q.seed_record(rows) == 0
    assert T3AdmissionPolicy(AdmissionMode.AUTO).seed_record(None) == 0


def test_the_block_carries_the_record_fields():
    p = policy_with(learned_record())
    t = admitted_by_reference(p, 4 * DAY + 12 * HOUR)
    b = p.observe(at(t, no_pair=True)).to_block()
    json.dumps(b, allow_nan=False)
    assert b["route"] == "record" and b["basis"] == "own record"
    assert b["record_hour_utc"] == 12 and b["record_days"] == 4
    assert b["stated_sigma_ms"] == pytest.approx(0.5)
    assert b["sigma_ms"] >= 0.3
    assert b["t2_basis"] == "record" and b["t2_sigma_ms"] > 0.6 - 1e-9
    assert b["record_bias_ms"] == pytest.approx(0.3)
    assert b["withheld_references"] == []


# ── Michael's ruling 2 (2026-12-15): T3 against T4, by measured record ──


def learned_t6_record(t3=0.3, t4=0.8, days=3, sigma=0.5):
    """Like ``learned_record``, against T6, with T4's error beside T3's.
    ``t3``/``t4`` take a number or a function of the hour."""
    rec = T3ErrorRecord()
    for d in range(days):
        for h in range(24):
            e3 = t3(h) if callable(t3) else t3
            e4 = t4(h) if callable(t4) else t4
            for k in range(40):
                rec.add(d * DAY + h * HOUR + 60 * k, e3, sigma, 0.6,
                        reference="T6", t4_error_ms=e4)
    return rec


def test_the_policy_teaches_t4s_record_from_t6_minutes():
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    for i in range(30):
        p.observe(ev(i, e4=0.8))
    for i in range(30, 40):
        p.observe(ev(i, ref="T5", e4=0.8))     # T5 never scores T4
    h = p.record.hour(0)
    assert h.t4_n == 30 and h.n == 40


def test_t3_outranks_t4_where_its_record_is_better():
    p = policy_with(learned_t6_record(t3=0.3, t4=0.8))
    t = admitted_by_reference(p, 3 * DAY + 12 * HOUR)
    d = p.observe(at(t, e4=0.8, t4_sigma=2.0))
    assert d.admitted and d.t3_outranks_t4 is True
    assert d.t4_basis == "record"
    assert d.t3_t6_sigma_ms < d.t4_sigma_ms
    assert d.t4_rank_reason.startswith("T3 outranks T4 at 12Z")
    b = d.to_block()
    json.dumps(b, allow_nan=False)
    assert b["t3_outranks_t4"] is True


def test_t4_outranks_t3_where_its_record_is_better():
    p = policy_with(learned_t6_record(t3=0.3, t4=0.1))
    t = admitted_by_reference(p, 3 * DAY + 12 * HOUR)
    d = p.observe(at(t, e4=0.1, t4_sigma=2.0))
    assert d.admitted and d.t3_outranks_t4 is False
    assert d.t4_rank_reason.startswith("T4 outranks T3 at 12Z")


def test_t4_keeps_its_rank_without_a_record_against_t6():
    # A T4-only station: T3 learns against T4 itself, which can never show
    # T3 the better.
    p = T3AdmissionPolicy(AdmissionMode.AUTO)
    out = [p.observe(ev(i, ref="T4", t4_sigma=2.0)) for i in range(40)]
    assert out[-1].admitted is True
    assert out[-1].t3_outranks_t4 is False
    assert out[-1].t4_rank_reason == (
        "T4 keeps its rank at 00Z: T3 has no record against T6")


def test_the_t4_verdict_changes_only_after_a_hold():
    # T4 better before 12Z, T3 better from 12Z.
    p = policy_with(learned_t6_record(t3=0.3, t4=lambda h: 0.1 if h < 12 else 0.8))
    t0 = 3 * DAY + 11 * HOUR + 20 * 60
    t = admitted_by_reference(p, t0)            # runs to 11:51Z
    out = [p.observe(at(t + 60 * k, t4_sigma=2.0)) for k in range(20)]
    by_min = {((t + 60 * k) % HOUR) // 60 + (0 if (t + 60 * k) // HOUR % 24 == 12 else -60): d
              for k, d in enumerate(out)}
    assert by_min[-1].t3_outranks_t4 is False      # 11:59Z
    assert by_min[4].t3_outranks_t4 is False       # 12:04Z, hold running
    assert by_min[5].t3_outranks_t4 is True        # 12:05Z


def test_t3_outranks_t4_only_while_admitted():
    p = policy_with(learned_t6_record(t3=0.3, t4=0.8))
    t = admitted_by_reference(p, 3 * DAY + 12 * HOUR)
    assert p.observe(at(t, t4_sigma=2.0)).t3_outranks_t4 is True
    d = p.observe(at(t + 60, 600.0, t4_sigma=2.0))       # wrong second
    assert d.admitted is False and d.t3_outranks_t4 is False
    off = T3AdmissionPolicy(AdmissionMode.OFF, record=learned_t6_record())
    assert off.observe(at(3 * DAY, t4_sigma=2.0)).t3_outranks_t4 is False


def test_from_row_reads_t4s_stated_sigma_and_error():
    row = _row(3)
    row["t4_sigma_ms"] = 2.0
    row["t4_vs_adopted"] = {"shadow_residual_ns": 800_000.0, "vs_tier": "T6"}
    e = MinuteEvidence.from_row(row)
    assert e.t4_sigma_ms == 2.0
    assert e.pair.t4_error_ms == pytest.approx(0.8)
    assert MinuteEvidence.from_row(_row(3)).t4_sigma_ms is None
