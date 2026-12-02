"""T6 tunes the TS-1 pilot from radiod's ADC rate (v3.96).

KFS-MAIN, 2026-12-02: the RX888 moved from 129.6 to 64.8 Msps and the
recorder kept tuning the stored 45.375 MHz, above the new Nyquist edge.  T6
heard nothing and logged nothing about why.  Now: at T6 start the recorder
asks radiod for its rate and tunes the alias; a stale frequency_hz draws a
WARNING.  While it runs, the 60 s counter-map refresh watches the rate; a
changed rate stops the recorder cleanly so systemd restarts it on the new
alias -- at most once per 10 minutes of uptime.
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
from hf_timestd.core.ts1_channel import resolve_t6_pilot

RATE_64, RATE_129 = 64_800_000, 129_600_000


def _cr(*, declared=45_375_000, input_samprate=RATE_64, recorders=True):
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    cr.control = MagicMock()
    status = SimpleNamespace(frontend=SimpleNamespace(input_samprate=input_samprate))
    cr.control.poll_status.return_value = status
    cr.channel_defaults = {'sample_rate': 24_000}
    rec = SimpleNamespace(channel_info=SimpleNamespace(ssrc=0x1234))
    cr.recorders = {'WWV_10000': rec} if recorders else {}
    cr.data_destination = None
    cr._use_shared_multistream = True
    cr._multi = MagicMock()
    cr._t6_calibrator = MagicMock()
    cr._t6_stream = None
    cr._t6_config = {'enabled': True, 'sample_rate': 96_000, 'description': 'BPSK_PPS'}
    if declared is not None:
        cr._t6_config['frequency_hz'] = declared
    cr._t6_channel_info = None
    cr._lifetime_entries = []
    cr._radiod_lifetime_frames = 0
    cr._t6_timing_poll_thread = None
    import threading
    cr._t6_timing_poll_stop = threading.Event()
    cr.running = True
    cr.start_time = time.time() - 3600
    return cr


def _start(cr):
    ci = MagicMock()
    ci.multicast_address = '239.1.2.3'
    ci.ssrc = 0xC0FFEE
    cr.control.ensure_channel.return_value = ci
    with patch.object(CoreRecorderV2, '_wait_for_chrony_settled', lambda self: None), \
         patch('ka9q.RadiodStream', create=True):
        cr._start_t6_stream()
    return cr.control.ensure_channel.call_args.kwargs['frequency_hz']


# ---- start-up ---------------------------------------------------------------

def test_a_stale_declaration_is_overridden_by_radiods_rate(caplog):
    cr = _cr(declared=45_375_000, input_samprate=RATE_64)
    with caplog.at_level('WARNING'):
        assert _start(cr) == 19_425_000
    assert cr._t6_pilot.source == 'radiod'
    assert any('45375000' in r.getMessage() and '19425000' in r.getMessage()
               for r in caplog.records if r.levelname == 'WARNING')
    cr.control.poll_status.assert_called_with(0x1234, timeout=2.0)


def test_a_matching_declaration_tunes_as_before(caplog):
    cr = _cr(declared=45_375_000, input_samprate=RATE_129)
    with caplog.at_level('WARNING'):
        assert _start(cr) == 45_375_000
    assert not [r for r in caplog.records if r.levelname == 'WARNING' and 'frequency_hz' in r.getMessage()]


def test_no_declaration_needed():
    assert _start(_cr(declared=None, input_samprate=RATE_64)) == 19_425_000


def test_radiod_unreadable_keeps_the_declaration():
    cr = _cr(declared=45_375_000)
    cr.control.poll_status.side_effect = TimeoutError("no answer")
    assert _start(cr) == 45_375_000
    assert cr._t6_pilot.source == 'frequency_hz'


def test_no_running_channel_to_ask_keeps_the_declaration():
    cr = _cr(declared=45_375_000, recorders=False)
    assert _start(cr) == 45_375_000


# ---- the rate changes under a running recorder --------------------------------

def _running(cr, rate):
    cr._t6_pilot = resolve_t6_pilot(cr._t6_config, probe=lambda: rate)
    return cr


def _cmap(rate):
    # the guard now takes radiod's rate as polled on the 60 s tick
    return rate


def test_a_changed_rate_seen_twice_stops_the_recorder_for_a_restart(caplog):
    cr = _running(_cr(), RATE_129)
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running                                  # once may be a glitch
    with caplog.at_level('ERROR'):
        cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running is False
    assert any('19425000' in r.getMessage() for r in caplog.records if r.levelname == 'ERROR')


def test_a_steady_rate_never_stops_it():
    cr = _running(_cr(), RATE_64)
    for _ in range(5):
        cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running


def test_one_odd_reading_between_good_ones_resets_the_count():
    cr = _running(_cr(), RATE_129)
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    cr._check_t6_pilot_rate(_cmap(RATE_129))
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running


def test_no_restart_within_ten_minutes_of_start():
    cr = _running(_cr(), RATE_129)
    cr.start_time = time.time() - 300
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running


@pytest.mark.parametrize("cmap", [None, 0, 1, "x"])
def test_no_usable_rate_changes_nothing(cmap):
    cr = _running(_cr(), RATE_129)
    cr._check_t6_pilot_rate(cmap)
    cr._check_t6_pilot_rate(cmap)
    assert cr.running


def test_a_declaration_fallback_is_checked_by_its_alias():
    # started without radiod's answer: tuned the declared 45.375 MHz; radiod
    # then shows 64.8 Msps, where the pilot sits at 19.425 MHz
    cr = _cr(declared=45_375_000)
    cr._t6_pilot = resolve_t6_pilot(cr._t6_config, probe=None)
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running is False


def test_a_declared_pilot_that_is_no_ts1_alias_is_left_alone():
    # an operator's own injector at 5 MHz: no rate makes it a TS-1 alias, so
    # the rate says nothing about where it sits
    cr = _cr(declared=5_000_000)
    cr._t6_pilot = resolve_t6_pilot(cr._t6_config, probe=None)
    for _ in range(3):
        cr._check_t6_pilot_rate(_cmap(RATE_64))
    assert cr.running


# ---- the chain-delay identity carries the tuned pilot --------------------------

def test_t6_start_binds_the_chain_delay_store_to_the_tuned_pilot():
    cr = _cr(declared=45_375_000, input_samprate=RATE_64)
    cr._t6_config.update(low_edge_hz=-25_000, high_edge_hz=25_000)
    store = MagicMock()
    cr._offset_judge = SimpleNamespace(chain_delay_store=store)
    _start(cr)
    store.bind.assert_called_once_with({"t6_frequency_hz": 19_425_000.0,
                                        "t6_sample_rate": 96_000.0,
                                        "low_edge_hz": -25_000.0,
                                        "high_edge_hz": 25_000.0})


def test_no_judge_or_no_store_is_fine():
    cr = _cr()
    cr._offset_judge = None
    _start(cr)
    cr._offset_judge = SimpleNamespace(chain_delay_store=None)
    _start(cr)


def test_an_unreadable_tick_breaks_the_run():
    cr = _running(_cr(), RATE_129)
    cr._check_t6_pilot_rate(RATE_64)
    cr._check_t6_pilot_rate(None)
    cr._check_t6_pilot_rate(RATE_64)
    assert cr.running


def test_the_tick_polls_radiod_not_the_counter_map():
    # after a radiod restart the counter map holds the old rate for hours
    cr = _running(_cr(input_samprate=RATE_64), RATE_129)
    cr._t6_counter_map = SimpleNamespace(input_samprate=RATE_129)
    cr._t6_rate_tick()
    cr._t6_rate_tick()
    assert cr.running is False


def test_the_probe_tries_a_second_channel():
    cr = _cr(declared=45_375_000, input_samprate=RATE_64)
    cr.recorders = {'A': SimpleNamespace(channel_info=SimpleNamespace(ssrc=1)),
                    'B': SimpleNamespace(channel_info=SimpleNamespace(ssrc=2))}
    good = SimpleNamespace(frontend=SimpleNamespace(input_samprate=RATE_64))
    cr.control.poll_status.side_effect = [TimeoutError("slow"), good]
    assert cr._probe_adc_rate() == RATE_64


def test_an_explicit_identity_is_kept():
    cr = _cr(declared=45_375_000, input_samprate=RATE_64)
    store = MagicMock()
    store._identity = {"t6_frequency_hz": 1.0}
    cr._offset_judge = SimpleNamespace(chain_delay_store=store)
    cr._chain_delay_identity_explicit = True
    _start(cr)
    store.bind.assert_called_once_with({"t6_frequency_hz": 1.0})


# ---- __init__ with T6 enabled and no frequency_hz (review 2026-12-02: a
#      leftover freq_hz in a log line crashed every T6 station at start) ------

def test_init_with_t6_and_no_frequency(tmp_path, monkeypatch):
    import ka9q.utils
    import hf_timestd.core.core_recorder_v2 as crv
    import hf_timestd.core.offset_judge as oj
    seen = {}

    class _Dummy:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: None

    class _Judge(_Dummy):
        def __init__(self, *a, **k):
            seen["judge_cfg"] = k.get("config")

    monkeypatch.setattr(oj, "OffsetJudge", _Judge)
    monkeypatch.setattr(ka9q.utils, "resolve_multicast_address", lambda *a, **k: "239.1.1.1")
    monkeypatch.setattr(crv, "RadiodControl", _Dummy)
    monkeypatch.setattr(crv, "CounterMapProbe", _Dummy)
    cr = crv.CoreRecorderV2({
        "output_dir": str(tmp_path / "rec"),
        "ka9q": {"status": "hf-status.local"},
        "recorder": {},
        "timing": {"t6_pps": {"enabled": True, "sample_rate": 96000}}})
    assert cr._t6_calibrator is not None
    assert (seen.get("judge_cfg") or {}).get("chain_delay_defer_load") is True
