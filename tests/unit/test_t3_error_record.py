"""T3's hourly error record: what it learns, and the sigma it hands out.

Minutes carry ``utc_minute`` in Unix seconds.  ``learn`` fills one UTC hour
on chosen days with a constant error, so each day's median equals it.
"""
import json
import math

import pytest

from hf_timestd.core.t3_error_record import (
    BIAS_APPLY_K, DAY_MIN_MINUTES, DAY_SCATTER_FLOOR_MS, LEARNED_MIN_DAYS,
    OUTLIER_MS, RECORD_DAYS, UNCALIBRATED_INFLATION, T3ErrorRecord,
    load_record, save_record)

DAY = 86400
HOUR = 3600


def minute(day, hour, k=0):
    return day * DAY + hour * HOUR + 60 * k


def learn(rec, hour, errors_by_day, *, t2=None, sigma=0.5, n=40):
    """Hour ``hour`` on day d gets ``n`` minutes of error errors_by_day[d]."""
    for d, e in enumerate(errors_by_day):
        for k in range(n):
            rec.add(minute(d, hour, k), e, sigma,
                    None if t2 is None else t2[d])


def test_an_hour_learns_after_three_days_of_thirty_minutes():
    assert LEARNED_MIN_DAYS == 3 and DAY_MIN_MINUTES == 30
    rec = T3ErrorRecord()
    learn(rec, 4, [0.3, 0.3], n=40)
    assert rec.hour(4).learned is False
    # A third day of 29 minutes does not count.
    for k in range(29):
        rec.add(minute(2, 4, k), 0.3, 0.5, None)
    assert rec.hour(4).days == 2 and rec.hour(4).learned is False
    rec.add(minute(2, 4, 29), 0.3, 0.5, None)
    assert rec.hour(4).days == 3 and rec.hour(4).learned is True
    assert rec.hour(5).learned is False and rec.hour(5).n == 0


def test_bias_is_the_median_of_daily_medians():
    rec = T3ErrorRecord()
    learn(rec, 4, [0.2, 0.9, 1.0, 1.1, 5.0])
    h = rec.hour(4)
    assert h.bias_ms == pytest.approx(1.0)
    assert h.days == 5 and h.n == 200


def test_rms_counts_the_bias():
    rec = T3ErrorRecord()
    learn(rec, 4, [1.0, 1.0, 1.0])
    assert rec.hour(4).rms_ms == pytest.approx(1.0)


def test_day_scatter_takes_its_floor():
    assert DAY_SCATTER_FLOOR_MS == 0.3
    rec = T3ErrorRecord()
    learn(rec, 4, [0.5, 0.5, 0.5])
    assert rec.hour(4).day_scatter_ms == pytest.approx(0.3)
    rec = T3ErrorRecord()
    learn(rec, 6, [0.0, 2.0, 4.0])
    assert rec.hour(6).day_scatter_ms == pytest.approx(2.0)   # sample std


def test_sigma_grows_with_age():
    rec = T3ErrorRecord()
    learn(rec, 4, [0.5, 0.5, 0.5])        # rms 0.5, d floored at 0.3
    last = minute(2, 4, 39)
    young = rec.sigma_at(last + 60, 0.1)
    one_day = rec.sigma_at(last + DAY, 0.1)
    ten_days = rec.sigma_at(last + 10 * DAY, 0.1)
    assert young.basis == "own record"
    assert young.sigma_ms == pytest.approx(math.sqrt(0.25 + 0.09 * 60 / DAY))
    assert one_day.sigma_ms == pytest.approx(math.sqrt(0.25 + 0.09))
    assert ten_days.sigma_ms == pytest.approx(math.sqrt(0.25 + 0.9))
    assert young.sigma_ms < one_day.sigma_ms < ten_days.sigma_ms
    assert ten_days.age_s == 10 * DAY and ten_days.hour == 4
    assert ten_days.days == 3


def test_live_sigma_times_honesty_wins_when_larger():
    rec = T3ErrorRecord()
    # error 1.0 against a stated 0.5: rms_z = 2
    learn(rec, 4, [1.0, 1.0, 1.0], sigma=0.5)
    s = rec.sigma_at(minute(3, 4), 3.0)
    assert rec.hour(4).rms_z == pytest.approx(2.0)
    assert s.sigma_ms == pytest.approx(6.0)


def test_no_record_reads_uncalibrated_times_three():
    assert UNCALIBRATED_INFLATION == 3.0
    rec = T3ErrorRecord()
    # The stated sigma first takes the origin floor (1 ms), as the judge
    # takes it: with no record, nothing has measured T3's accuracy.
    s = rec.sigma_at(minute(0, 4), 0.5)
    assert s.basis == "uncalibrated"
    assert s.sigma_ms == pytest.approx(3.0)
    assert rec.sigma_at(minute(0, 4), 2.0).sigma_ms == pytest.approx(6.0)
    assert s.days == 0 and s.age_s is None and s.bias_ms is None
    assert rec.sigma_at(minute(0, 4), None).sigma_ms is None


def test_outliers_count_and_stay():
    assert OUTLIER_MS == 5.0
    rec = T3ErrorRecord()
    learn(rec, 4, [0.0, 0.0, 0.0])
    rec.add(minute(2, 4, 50), 20.0, 0.5, None)
    h = rec.hour(4)
    assert h.n_outliers == 1 and h.n == 121
    assert h.rms_ms == pytest.approx(math.sqrt(400.0 / 121))


def test_a_repeated_minute_adds_nothing():
    rec = T3ErrorRecord()
    rec.add(minute(0, 4, 1), 0.3, 0.5, None)
    rec.add(minute(0, 4, 1), 9.0, 0.5, None)
    rec.add(minute(0, 4, 0), 9.0, 0.5, None)
    for bad in (float("nan"), None, True, "x"):
        rec.add(minute(0, 4, 2), bad, 0.5, None)
    assert rec.hour(4).n == 1
    assert rec.last_minute == minute(0, 4, 1)


def test_fourteen_days_per_hour():
    assert RECORD_DAYS == 14
    rec = T3ErrorRecord()
    learn(rec, 4, [9.0] * 6 + [0.5] * 14)
    h = rec.hour(4)
    assert h.days == 14 and h.bias_ms == pytest.approx(0.5)


def test_t2_learns_beside_t3():
    rec = T3ErrorRecord()
    learn(rec, 4, [0.3] * 3, t2=[0.6] * 3)
    h = rec.hour(4)
    assert h.t2_learned and h.t2_rms_ms == pytest.approx(0.6)
    assert rec.t2_sigma_at(minute(2, 4, 39) + DAY) == pytest.approx(
        math.sqrt(0.36 + 0.09))
    assert T3ErrorRecord().t2_sigma_at(minute(0, 4)) is None


def test_bias_applies_only_past_the_threshold():
    assert BIAS_APPLY_K == 3.0
    rec = T3ErrorRecord()
    # d floored at 0.3; 14 days; one day old: se = 0.3 sqrt(1/14 + 1)
    learn(rec, 4, [0.9] * 14)
    rec6 = T3ErrorRecord()
    learn(rec6, 6, [1.0] * 14)
    se = 0.3 * math.sqrt(1 / 14 + 1)
    assert 3 * se == pytest.approx(0.9316, abs=1e-4)
    small = rec.sigma_at(minute(13, 4, 39) + DAY, 0.1)
    big = rec6.sigma_at(minute(13, 6, 39) + DAY, 0.1)
    assert small.bias_ms == pytest.approx(0.9) and small.bias_applied is False
    assert small.bias_correction_ms is None and small.corrected_sigma_ms is None
    assert big.bias_applied is True
    assert big.bias_correction_ms == pytest.approx(-1.0)
    # Corrected: the bias leaves, its uncertainty stays.
    assert big.corrected_sigma_ms == pytest.approx(math.sqrt(
        0.0 + 0.09 / 14 + 0.09))
    # The delivered value still carries the bias.
    assert big.sigma_ms == pytest.approx(math.sqrt(1.0 + 0.09))


def test_bias_threshold_rises_with_age():
    rec = T3ErrorRecord()
    learn(rec, 6, [1.0] * 14)
    assert rec.sigma_at(minute(13, 6, 39) + DAY, 0.1).bias_applied is True
    assert rec.sigma_at(minute(13, 6, 39) + 2 * DAY, 0.1).bias_applied is False


def test_an_unlearned_hour_never_applies_a_bias():
    rec = T3ErrorRecord()
    learn(rec, 6, [9.0] * 2)
    s = rec.sigma_at(minute(1, 6, 39) + 60, 0.1)
    assert s.basis == "uncalibrated" and s.bias_applied is False


def test_fleet_resets_age_but_never_goes_below_rms():
    rec = T3ErrorRecord()
    learn(rec, 4, [0.5] * 3)
    late = minute(2, 4, 39) + 10 * DAY
    plain = rec.sigma_at(late, 0.1)
    fleet = rec.sigma_at(late, 0.1, fleet_utc_minute=late)
    assert fleet.age_s == 0
    assert fleet.sigma_ms < plain.sigma_ms
    assert fleet.sigma_ms >= rec.hour(4).rms_ms
    assert fleet.sigma_ms == pytest.approx(0.5)
    # A fleet input can never lift an hour with no record of its own.
    bare = T3ErrorRecord().sigma_at(late, 0.1, fleet_utc_minute=late)
    assert bare.basis == "uncalibrated" and bare.sigma_ms == pytest.approx(3.0)


def test_fleet_older_than_the_record_changes_nothing():
    rec = T3ErrorRecord()
    learn(rec, 4, [0.5] * 3)
    late = minute(2, 4, 39) + 2 * DAY
    assert rec.sigma_at(late, 0.1, fleet_utc_minute=minute(0, 4)) == \
        rec.sigma_at(late, 0.1)


def test_round_trip_through_a_file(tmp_path):
    rec = T3ErrorRecord()
    learn(rec, 4, [0.2, 0.9, 1.0, 1.1], t2=[0.5] * 4)
    for k in range(7):          # an open cell, part-filled
        rec.add(minute(4, 4, k), 0.4, 0.5, 0.6)
    path = tmp_path / "rec.json"
    assert save_record(rec, path) is True
    json.loads(path.read_text())
    back = load_record(path)
    assert back is not None
    assert back.to_dict() == rec.to_dict()
    assert back.hour(4) == rec.hour(4)
    t = minute(4, 4, 30) + DAY
    assert back.sigma_at(t, 0.5) == rec.sigma_at(t, 0.5)
    # It keeps learning where it left off.
    back.add(minute(4, 4, 6), 99.0, 0.5, None)
    assert back.hour(4).n == rec.hour(4).n


@pytest.mark.parametrize("text", ["", "{", "[]", '{"version": 99}',
                                  '{"version": 1, "hours": "x"}'])
def test_a_bad_file_loads_as_none(tmp_path, text):
    path = tmp_path / "rec.json"
    path.write_text(text)
    assert load_record(path) is None
    assert load_record(tmp_path / "missing.json") is None


def test_save_never_raises(tmp_path):
    rec = T3ErrorRecord()
    assert save_record(rec, tmp_path / "no" / "such" / "dir" / "r.json") is True
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert save_record(rec, blocker / "r.json") is False


# ── 2026-12-15: T4's record, and T3 against T4 (Michael's ruling 2) ──
#
# T4's error is learned against T6 only (t3_reference_errors._t4_vs_t6_ms).
# T3's comparison with T4 uses T3's minutes against T6 alone, so both
# records answer to the same truth.


def learn_t6(rec, hour, t3_by_day, t4_by_day=None, *, sigma=0.5, n=40,
             reference="T6"):
    for d, e in enumerate(t3_by_day):
        for k in range(n):
            rec.add(minute(d, hour, k), e, sigma, None, reference=reference,
                    t4_error_ms=None if t4_by_day is None else t4_by_day[d])


def test_t4_learns_against_t6_only():
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.3] * 3, [0.8] * 3)
    h = rec.hour(4)
    assert h.t4_learned and h.t4_days == 3
    assert h.t4_rms_ms == pytest.approx(0.8) and h.t4_bias_ms == pytest.approx(0.8)
    assert h.t3_t6_learned and h.t3_t6_rms_ms == pytest.approx(0.3)
    # A T4 error offered against another reference teaches nothing.
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.3] * 3, [0.8] * 3, reference="T5")
    h = rec.hour(4)
    assert h.t4_n == 0 and not h.t4_learned and not h.t3_t6_learned
    assert h.learned          # T3's own record still learns against T5


def test_t3_outranks_t4_only_where_its_record_is_better():
    rec = T3ErrorRecord()
    # Minutes arrive in time order: day by day, hour 04 then hour 05.
    for d in range(3):
        for h, e3, e4 in ((4, 0.3, 0.8), (5, 1.0, 0.2)):
            for k in range(40):
                rec.add(minute(d, h, k), e3, 0.5, None, reference="T6",
                        t4_error_ms=e4)
    at4 = rec.t4_versus_t3(minute(3, 4), 0.1, 2.0)
    at5 = rec.t4_versus_t3(minute(3, 5), 0.1, 2.0)
    assert at4.t3_ahead is True and at4.t4_basis == "record"
    assert at4.t3_sigma_ms < at4.t4_sigma_ms
    assert at5.t3_ahead is False and at5.t4_basis == "record"
    assert at5.t4_sigma_ms < at5.t3_sigma_ms
    assert at4.reason.startswith("T3 outranks T4 at 04Z")
    assert at5.reason.startswith("T4 outranks T3 at 05Z")


def test_t4s_record_speaks_not_its_tier_constant():
    # T4 states its tier's 2 ms; its record says 0.2 ms.  The record
    # decides, so T3 at 0.3 ms stays behind.
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.3] * 3, [0.2] * 3)
    v = rec.t4_versus_t3(minute(2, 4, 39) + 60, 0.1, 2.0)
    assert v.t3_ahead is False
    assert v.t4_sigma_ms == pytest.approx(0.2, abs=1e-3)


def test_t4_sigma_ages_like_t3s():
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.3] * 3, [0.5] * 3)
    last = minute(2, 4, 39)
    one = rec.t4_versus_t3(last + DAY, 0.1, 2.0)
    ten = rec.t4_versus_t3(last + 10 * DAY, 0.1, 2.0)
    assert one.t4_sigma_ms == pytest.approx(math.sqrt(0.25 + 0.09))
    assert ten.t4_sigma_ms == pytest.approx(math.sqrt(0.25 + 0.9))
    assert one.t3_sigma_ms == pytest.approx(math.sqrt(0.09 + 0.09))


def test_t4_keeps_its_rank_until_t3_has_a_record_against_t6():
    # T3 learned against T4 itself: that measures T3 - T4, never which of
    # the two is better, so T4 keeps its rank.
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.05] * 3, reference="T4")
    assert rec.hour(4).learned
    v = rec.t4_versus_t3(minute(3, 4), 0.1, 2.0)
    assert v.t3_ahead is False and v.t3_sigma_ms is None
    assert v.reason == "T4 keeps its rank at 04Z: T3 has no record against T6"
    assert T3ErrorRecord().t4_versus_t3(minute(0, 4), 0.1, 2.0).t3_ahead is False


def test_with_no_t4_record_t3_must_beat_t4s_stated_sigma():
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.3] * 3)                 # T4 absent while T6 taught
    v = rec.t4_versus_t3(minute(3, 4), 0.1, 2.0)
    assert v.t3_ahead is True and v.t4_basis == "stated"
    assert v.t4_sigma_ms == pytest.approx(2.0)
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [3.0] * 3)
    assert rec.t4_versus_t3(minute(3, 4), 0.1, 2.0).t3_ahead is False
    # A T4 that states nothing keeps its rank.
    v = T3ErrorRecord()
    learn_t6(v, 4, [0.3] * 3)
    assert v.t4_versus_t3(minute(3, 4), 0.1, None).t3_ahead is False


def test_the_t4_record_round_trips_and_an_older_file_still_loads(tmp_path):
    rec = T3ErrorRecord()
    learn_t6(rec, 4, [0.3] * 3, [0.8] * 3)
    path = tmp_path / "rec.json"
    assert save_record(rec, path) is True
    back = load_record(path)
    assert back.hour(4) == rec.hour(4)
    assert back.t4_versus_t3(minute(3, 4), 0.1, 2.0) == \
        rec.t4_versus_t3(minute(3, 4), 0.1, 2.0)
    # A file saved before T4's record existed has no such keys.
    old = rec.to_dict()
    for cells in old["hours"].values():
        for c in cells:
            c.pop("t3_t6", None)
            c.pop("t4", None)
    path.write_text(json.dumps(old))
    back = load_record(path)
    assert back is not None and back.hour(4).learned
    assert back.hour(4).t4_n == 0
