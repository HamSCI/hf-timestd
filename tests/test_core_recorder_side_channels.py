"""T6's and WWVB's channels are asked for again after radiod restarts.

AC0G-B2 2026-12-28 11:27Z: with the recorder's deadlock fixed, the six archive
channels came back in a second and T6 and WWVB never did."""
from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from hf_timestd.core import core_recorder_v2 as crv
from hf_timestd.core.core_recorder_v2 import CoreRecorderV2

REQ = {'frequency_hz': 45_375_000, 'preset': 'iq'}


@pytest.fixture
def clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(crv.time, 'monotonic', lambda: t[0])
    return t


def _recorder():
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    cr.control = MagicMock()
    cr._watch_side_channel('T6', REQ)
    return cr


def _tick(cr):
    cr._revive_side_channels()
    t = cr._side_channels['T6']['thread']
    if t is not None:
        t.join(5.0)


def test_a_flowing_channel_is_left_alone(clock):
    cr = _recorder()
    for _ in range(100):
        clock[0] += 1
        cr._side_channel_heard('T6')
        _tick(cr)
    cr.control.ensure_channel.assert_not_called()


def test_silence_asks_for_the_same_channel(clock):
    cr = _recorder()
    clock[0] += 14
    _tick(cr)
    cr.control.ensure_channel.assert_not_called()
    clock[0] += 2
    _tick(cr)
    cr.control.ensure_channel.assert_called_once_with(**REQ)


def test_requests_are_spaced_and_do_not_stop(clock):
    cr = _recorder()
    cr.control.ensure_channel.side_effect = TimeoutError("radiod is down")
    clock[0] += 15
    for _ in range(91):
        _tick(cr)
        clock[0] += 1
    assert cr.control.ensure_channel.call_count == 4     # 0, 30, 60, 90 s


def test_a_long_outage_does_not_flood_the_log(clock, caplog):
    cr = _recorder()
    cr.control.ensure_channel.side_effect = TimeoutError("radiod is down")
    with caplog.at_level("WARNING"):
        for _ in range(40):
            clock[0] += 30
            _tick(cr)
    assert len(caplog.records) == 4      # two loud requests, two failures


def test_samples_end_the_episode(clock, caplog):
    cr = _recorder()
    clock[0] += 20
    _tick(cr)
    with caplog.at_level("INFO"):
        cr._side_channel_heard('T6')
        cr._side_channel_heard('T6')
    assert caplog.text.count("samples again") == 1
    _tick(cr)
    cr.control.ensure_channel.assert_called_once()


def test_a_blocked_request_neither_blocks_the_loop_nor_piles_up(clock):
    cr = _recorder()
    gate = threading.Event()
    cr.control.ensure_channel.side_effect = lambda **k: gate.wait(5.0)
    clock[0] += 20
    cr._revive_side_channels()           # returns while the request waits
    clock[0] += 60
    cr._revive_side_channels()
    assert cr.control.ensure_channel.call_count == 1
    gate.set()


def test_both_callbacks_report_their_batches():
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    heard = []

    class Stop(Exception):
        pass

    def note(name):
        heard.append(name)
        raise Stop
    cr._side_channel_heard = note
    for cb in (cr._t6_on_samples, cr._wwvb_on_samples):
        with pytest.raises(Stop):
            cb(MagicMock(), MagicMock())
    assert heard == ['T6', 'WWVB']


def test_wwvb_start_registers_its_request_and_the_main_loop_revives():
    """Both are single lines in long methods that need a live radiod."""
    import inspect
    wwvb = inspect.getsource(CoreRecorderV2._start_wwvb_stream)
    assert "self._watch_side_channel('WWVB', request)" in wwvb
    assert "ensure_channel(**request)" in wwvb
    assert "self._revive_side_channels()" in inspect.getsource(
        CoreRecorderV2.run)
