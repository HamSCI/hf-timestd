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
