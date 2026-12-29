"""A radiod restart withdraws the T6 anchor, with or without samples.

B2 2026-12-28 03:28:54Z: B1's radiod restarted.  T6's samples stopped, so
no sample-path check ran, but the STATUS listener delivered the new pair and
the status writer published anchor-minus-new-pair: -20,721,061 ms, tier T6.
"""
from __future__ import annotations

import collections
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hf_timestd.core import core_recorder_v2 as crv
from hf_timestd.core.bpsk_edge_fine_stage import FineEdgeEstimate
from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
from hf_timestd.core.counter_epoch_tracker import pair_step_s
from hf_timestd.core.t6_anchor_authority import T6AnchorAuthority, T6AuthorityState

SR = 96_000
GPS0 = 1_482_463_700_000_000_000
RTP0 = 2_000_000_000
SECOND = 1_700_000_000


def _authoritative(edge_rtp=1_000_000):
    a = T6AnchorAuthority(SR, 10_000)
    e = FineEdgeEstimate(edge_offset_samples=43_181.0, edge_rtp=edge_rtp,
                         edge_subsample=0.25, n_seconds_folded=30,
                         plateau_amplitude=30.0, fit_rms=0.05, fold_retention=0.98)
    d = a.on_fine_estimate(e, (e.edge_rtp + e.edge_subsample) % SR, SECOND)
    assert d.state is T6AuthorityState.AUTHORITATIVE
    return a, d.anchor


def _pair_after(seconds, skew_s=0.0):
    """radiod's pair ``seconds`` later on the same counter."""
    return (GPS0 + int((seconds + skew_s) * 1e9),
            (RTP0 + int(seconds * SR)) & 0xFFFFFFFF)


def _recorder():
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    cr._t6_authority, cr._t6_native_anchor = _authoritative()
    cr._t6_calibrator = MagicMock()
    cr._t6_calibrator.step_suspected = False
    cr._t6_fine_stage = MagicMock()
    cr._t6_battery_forget_run = MagicMock()
    cr._t6_capture_anomaly = MagicMock()
    cr._t6_last_chain_delay_ns = 32_000_000
    cr._t6_disambiguation_ns = 5
    cr._t6_wrap_rejections = 0
    cr._t6_recent_raw = collections.deque()
    cr._publish_t6_anchor = MagicMock()
    _set_pair(cr, _pair_after(0))
    cr._t6_check_radiod_counter()
    return cr


def _set_pair(cr, pair):
    cr._t6_channel_info = SimpleNamespace(
        sample_rate=SR, get_anchor=lambda: pair, gps_time=pair[0],
        rtp_timesnap=pair[1])


# radiod comes back 11 s later with its counter near zero
RESTARTED = (GPS0 + 11_000_000_000, 267_360)


class TestPairStep:
    def test_same_counter_is_zero(self):
        assert pair_step_s(_pair_after(0), _pair_after(30), SR) == pytest.approx(0, abs=1e-4)

    def test_wrap_is_not_a_step(self):
        a = (GPS0, 0xFFFFFFFF - 10)
        b = (GPS0 + 1_000_000_000, (0xFFFFFFFF - 10 + SR) & 0xFFFFFFFF)
        assert pair_step_s(a, b, SR) == pytest.approx(0, abs=1e-4)

    def test_restart_is_the_old_counters_age(self):
        want = 11 - (267_360 - RTP0) / SR
        assert pair_step_s(_pair_after(0), RESTARTED, SR) == pytest.approx(want, abs=1e-3)


class TestWithdrawal:
    def test_steady_pairs_keep_the_anchor(self):
        cr = _recorder()
        for t in (30, 60, 100_000):     # 100,000 s is two wraps on
            _set_pair(cr, _pair_after(t))
            cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is not None

    @pytest.mark.parametrize("skew", [0.816, -0.816])
    def test_pair_skew_keeps_the_anchor(self, skew):
        """B4's measured pair skew reaches 816 ms."""
        cr = _recorder()
        _set_pair(cr, _pair_after(30, skew))
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is not None

    def test_restart_withdraws_without_a_sample(self):
        cr = _recorder()
        _set_pair(cr, RESTARTED)
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is None
        assert cr._t6_authority.state is T6AuthorityState.UNLOCKED
        assert cr._compute_rtp_to_utc_offset_ns() is None
        cr._publish_t6_anchor.assert_called_with()

    def test_anchor_goes_while_the_authority_still_acquires(self):
        cr = _recorder()
        cr._t6_authority = T6AnchorAuthority(SR, 10_000)
        _set_pair(cr, RESTARTED)
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is None

    def test_no_pair_changes_nothing(self):
        cr = _recorder()
        cr._t6_channel_info = None
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is not None

    def test_late_estimate_from_the_old_counter_goes_too(self):
        cr = _recorder()
        _set_pair(cr, RESTARTED)
        cr._t6_check_radiod_counter()
        cr._t6_authority, cr._t6_native_anchor = _authoritative()
        cr._compute_rtp_to_utc_offset_ns = lambda: -20_721_061_239_602
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is None

    def test_a_sane_new_anchor_stands_and_ends_the_watch(self):
        cr = _recorder()
        _set_pair(cr, RESTARTED)
        cr._t6_check_radiod_counter()
        cr._t6_authority, cr._t6_native_anchor = _authoritative()
        cr._compute_rtp_to_utc_offset_ns = lambda: -22_900_000
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is not None
        assert cr._t6_counter_changed is False

    def test_large_offset_without_a_counter_change_is_left_alone(self):
        """A radiod host with a wrong clock has a large, true offset."""
        cr = _recorder()
        cr._compute_rtp_to_utc_offset_ns = lambda: -3_600_000_000_000
        _set_pair(cr, _pair_after(1))
        cr._t6_check_radiod_counter()
        assert cr._t6_native_anchor is not None


class TestLock:
    def test_the_old_lock_goes_once_on_the_sample_path(self):
        cr = _recorder()
        _set_pair(cr, RESTARTED)
        cr._t6_check_radiod_counter()
        cr._t6_calibrator.reset.assert_not_called()   # the status thread
        cr._t6_drop_lock_on_new_counter()
        cr._t6_drop_lock_on_new_counter()
        cr._t6_calibrator.reset.assert_called_once_with()
        cr._t6_fine_stage.clear_own_offset.assert_called_once_with()
        assert cr._t6_last_chain_delay_ns is None

    def test_no_change_keeps_the_lock(self):
        cr = _recorder()
        cr._t6_drop_lock_on_new_counter()
        cr._t6_calibrator.reset.assert_not_called()

    def test_the_sample_path_drops_it_before_the_calibrator_runs(self):
        cr = _recorder()
        _set_pair(cr, RESTARTED)
        cr._t6_first_sample_logged = True
        cr._use_shared_multistream = True
        cr._t6_note_arrival = MagicMock()
        cr._t6_observe_channel_epochs = MagicMock()
        cr._t6_watch_slips = MagicMock()
        cr._t6_calibrator.process_samples.side_effect = RuntimeError("stop here")
        with pytest.raises(RuntimeError, match="stop here"):
            cr._t6_on_samples(MagicMock(), MagicMock(last_rtp_timestamp=0))
        names = [c[0] for c in cr._t6_calibrator.method_calls]
        assert names.index("reset") < names.index("process_samples")


def test_the_status_writer_checks_before_it_reads_the_anchor():
    cr = _recorder()
    _set_pair(cr, RESTARTED)
    cr.recorders = {}
    cr.start_time = 0.0
    seen = []
    cr._t6_calibrator = None

    class Stop(Exception):
        pass

    def archive_totals(_):
        seen.append(cr._t6_native_anchor)
        raise Stop
    real, crv.archive_totals = crv.archive_totals, archive_totals
    try:
        cr._write_status()
    except Stop:
        pass
    finally:
        crv.archive_totals = real
    assert seen == [None]
