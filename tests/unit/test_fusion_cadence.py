"""v3.96 Plan D, Task 7: fusion runs one witness cycle a minute.

The helper schedules work only; no timing value comes from it.  The loop
sleeps for what remains of the interval after the cycle's own work.
"""
import ast
import inspect
import textwrap

import hf_timestd.core.multi_broadcast_fusion as mbf
from hf_timestd.core.multi_broadcast_fusion import seconds_until_next_cycle


def test_next_cycle_subtracts_work_time():
    assert seconds_until_next_cycle(60.0, loop_start=100.0, now=112.5) == 47.5


def test_next_cycle_never_negative():
    assert seconds_until_next_cycle(60.0, loop_start=100.0, now=175.0) == 0.0


# Beyond the plan's list: the loop uses the helper, and pets the watchdog
# just before it sleeps.

def _loop_source() -> str:
    return textwrap.dedent(inspect.getsource(mbf.run_fusion_service))


def test_loop_sleeps_by_the_helper_not_the_full_interval():
    src = _loop_source()
    assert "seconds_until_next_cycle(" in src
    tree = ast.parse(src)
    full_sleeps = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and ast.unparse(n.func) == "time.sleep"
        and ast.unparse(n.args[0]) == "interval_sec"
    ]
    assert full_sleeps == []


def test_loop_pets_the_watchdog_just_before_it_sleeps():
    src = _loop_source()
    i = src.index("seconds_until_next_cycle(")
    before = src[:i]
    last_pet = before.rindex("WATCHDOG=1")
    # No heavy work between the last pet and the sleep: only the schedule.
    between = before[last_pet:]
    assert "fuse(" not in between and "collect()" not in between


def test_sleep_stops_early_when_shutdown_arrives():
    slept = []
    state = {"running": True}

    def fake_sleep(sec):
        slept.append(sec)
        if len(slept) == 3:
            state["running"] = False

    mbf._sleep_while_running(47.5, lambda: state["running"], sleep=fake_sleep)
    assert slept == [1.0, 1.0, 1.0]


def test_sleep_runs_the_whole_wait_in_slices():
    slept = []
    mbf._sleep_while_running(2.5, lambda: True, sleep=slept.append)
    assert slept == [1.0, 1.0, 0.5]


# ── Fix round 1: the no-data alarm keeps its elapsed-time schedule ─────
# At 8 s a cycle the cycle counts meant: warn after ~40 s, CRITICAL after
# ~120 s, a reminder every ~240 s.  At 60 s a cycle the same counts would
# mean 5, 15 and 30 minutes, so the alarm now counts seconds.

from hf_timestd.core.multi_broadcast_fusion import DataFreshnessAlarm  # noqa: E402
import logging  # noqa: E402


def _levels(events):
    return [lvl for lvl, _ in events]


def test_alarm_warns_on_the_first_empty_minute_and_errors_by_two():
    a = DataFreshnessAlarm(now=0.0)
    assert _levels(a.observe(False, now=60.0)) == [logging.WARNING]
    assert _levels(a.observe(False, now=120.0)) == [logging.ERROR]
    assert a.observe(False, now=180.0) == []


def test_alarm_thresholds_are_the_old_elapsed_times():
    assert DataFreshnessAlarm.WARN_AFTER_S == 40.0
    assert DataFreshnessAlarm.ERROR_AFTER_S == 120.0
    assert DataFreshnessAlarm.REPEAT_S == 240.0


def test_alarm_counts_time_not_cycles():
    # Eight-second cycles: nothing until 40 s, then one warning.
    a = DataFreshnessAlarm(now=0.0)
    out = [a.observe(False, now=8.0 * k) for k in range(1, 5)]
    assert all(e == [] for e in out)
    assert _levels(a.observe(False, now=40.0)) == [logging.WARNING]


def test_alarm_reminds_every_four_minutes():
    a = DataFreshnessAlarm(now=0.0)
    a.observe(False, now=60.0)
    a.observe(False, now=120.0)
    levels = [_levels(a.observe(False, now=120.0 + 60.0 * k)) for k in range(1, 9)]
    assert levels.count([logging.ERROR]) == 2      # at 360 s and 600 s
    assert levels[3] == [logging.ERROR] and levels[7] == [logging.ERROR]


def test_alarm_says_restored_and_starts_over():
    a = DataFreshnessAlarm(now=0.0)
    a.observe(False, now=60.0)
    assert _levels(a.observe(True, now=120.0)) == [logging.INFO]
    assert a.observe(False, now=150.0) == []        # 30 s since the data
    assert _levels(a.observe(False, now=180.0)) == [logging.WARNING]


def test_alarm_silent_while_data_flows():
    a = DataFreshnessAlarm(now=0.0)
    assert all(a.observe(True, now=60.0 * k) == [] for k in range(1, 10))


def test_loop_uses_the_time_based_alarm():
    src = _loop_source()
    assert "DataFreshnessAlarm(" in src and "EMPTY_CYCLE_ERROR_THRESHOLD" not in src


def _cycles(alarm, data_work_s=25.0, empty_work_s=2.0, n_empty=8):
    """One data cycle at t=0 that takes ``data_work_s``, then empty cycles
    that start on the 60 s grid and finish faster.  Returns the levels
    each empty cycle logs."""
    alarm.observe(True, now=data_work_s, cycle_start=0.0)
    return [_levels(alarm.observe(False, now=60.0 * k + empty_work_s,
                                  cycle_start=60.0 * k))
            for k in range(1, n_empty + 1)]


def test_alarm_errors_on_the_second_empty_cycle_when_empty_cycles_run_fast():
    # Review fix round 2: measured observe() to observe(), the second empty
    # cycle read 122 - 25 = 97 s and the ERROR slipped to the third.
    levels = _cycles(DataFreshnessAlarm(now=0.0))
    assert levels[0] == [logging.WARNING]
    assert levels[1] == [logging.ERROR]


def test_alarm_repeat_lands_four_minutes_after_the_error_cycle():
    levels = _cycles(DataFreshnessAlarm(now=0.0), empty_work_s=0.5)
    # ERROR at the 120 s cycle, again at the 360 s and 600 s cycles.
    assert [i for i, l in enumerate(levels) if l == [logging.ERROR]] == [1, 5]
    assert levels[4] == []


def test_alarm_repeat_not_late_when_the_error_cycle_ran_slow():
    a = DataFreshnessAlarm(now=0.0)
    a.observe(True, now=25.0, cycle_start=0.0)
    a.observe(False, now=61.0, cycle_start=60.0)
    assert _levels(a.observe(False, now=150.0, cycle_start=120.0)) == [logging.ERROR]
    for k in (3, 4, 5):
        a.observe(False, now=60.0 * k + 1.0, cycle_start=60.0 * k)
    assert _levels(a.observe(False, now=361.0, cycle_start=360.0)) == [logging.ERROR]


def test_loop_passes_the_cycle_start_to_the_alarm():
    src = _loop_source()
    assert "cycle_start=loop_start_mono" in src


def test_alarm_second_repeat_not_late_when_the_first_repeat_ran_slow():
    a = DataFreshnessAlarm(now=0.0)
    a.observe(True, now=25.0, cycle_start=0.0)
    for k in (1, 2, 3, 4, 5):
        a.observe(False, now=60.0 * k + 1.0, cycle_start=60.0 * k)
    assert _levels(a.observe(False, now=390.0, cycle_start=360.0)) == [logging.ERROR]
    for k in (7, 8, 9):
        a.observe(False, now=60.0 * k + 1.0, cycle_start=60.0 * k)
    assert _levels(a.observe(False, now=601.0, cycle_start=600.0)) == [logging.ERROR]
