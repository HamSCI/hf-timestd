"""The metrology process delay (TIMESTD_METROLOGY_PROCESS_DELAY_SEC).

Every timing decision for a minute -- the window's extraction, its timing,
the registration step with its authority and sibling reads -- stays at
+0.5 s after the minute ends.  Only the signal processing waits.  The wait
counts in the ring's data time, never the host clock."""
import inspect

import pytest

from hf_timestd.core.metrology_service import (
    MetrologyService, PROCESS_DELAY_MAX_SEC, process_delay_sec, process_wait_s,
)


def test_unset_means_no_delay():
    assert process_delay_sec({}) == 0.0


def test_reads_the_env_value():
    assert process_delay_sec({"TIMESTD_METROLOGY_PROCESS_DELAY_SEC": "12.5"}) == 12.5


@pytest.mark.parametrize("raw", ["", "abc", "nan", "inf", "-3"])
def test_bad_values_mean_no_delay(raw):
    assert process_delay_sec({"TIMESTD_METROLOGY_PROCESS_DELAY_SEC": raw}) == 0.0


def test_large_values_clamp_so_the_next_extraction_stays_on_time():
    assert PROCESS_DELAY_MAX_SEC == 40.0
    assert process_delay_sec({"TIMESTD_METROLOGY_PROCESS_DELAY_SEC": "300"}) == 40.0


def test_wait_counts_from_the_minute_end_in_ring_time():
    # minute 600 ends at 660; extracted when the ring head read 660.6
    assert process_wait_s(600, 660.6, 20.0) == pytest.approx(19.4)


def test_no_wait_when_the_ring_is_already_past_the_offset():
    assert process_wait_s(600, 690.0, 20.0) == 0.0
    assert process_wait_s(600, 660.6, 0.0) == 0.0


def _loop_src():
    return inspect.getsource(MetrologyService._run_ringbuffer_mode)


def test_extraction_stays_at_half_a_second():
    src = _loop_src()
    assert "target_end = next_minute + 60.0 + self._RING_BOUNDARY_SETTLE_SEC" in src
    assert MetrologyService._RING_BOUNDARY_SETTLE_SEC == 0.5


def test_registration_runs_before_the_wait_and_processing_after():
    src = _loop_src()
    reg = src.index("buffer_timing = self.apply_registration(")
    wait = src.index("self._wait_process_delay(")
    proc = src.index("success = self._process_minute_data(")
    assert reg < wait < proc
