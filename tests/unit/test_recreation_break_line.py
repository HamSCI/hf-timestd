"""The recorder breaks the writer's line at a re-creation, seeds the new pair
before the new stream starts, and reports how far radiod moved the line.

ka9q-radio #331 (fleet-v3100): a channel re-created within one radiod run
comes back one block (20 ms) off its old line about one time in six (AC0G-B4,
2026-12-21).  See test_one_block_recreation.py for what that does to the
archive without the break.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import hf_timestd.core.stream_recorder_v2 as srm
from hf_timestd.core.stream_recorder_v2 import (
    StreamRecorderConfig, StreamRecorderState, StreamRecorderV2)

IN, OUT, L = 129_600_000, 12_000, 2_592_000


class _Events:
    def __init__(self):
        self.log = []


class _FakeStream:
    events: _Events = None

    def __init__(self, *a, **k):
        pass

    def start(self):
        _FakeStream.events.log.append("stream.start")

    def stop(self):
        _FakeStream.events.log.append("stream.stop")


def _channel_info():
    ci = MagicMock()
    ci.ssrc = 0x1234
    ci.multicast_address = "239.1.2.3"
    ci.port = 5004
    return ci


def _recorder(tmp_path, ev, monkeypatch):
    cfg = StreamRecorderConfig(
        ssrc=None, frequency_hz=10e6, sample_rate=OUT, preset='iq',
        encoding=4, agc_enable=0, gain=0.0, description="CH",
        output_dir=tmp_path, receiver_grid='AA00aa', station_config={},
        archive=False, ring_seconds=0)
    sr = StreamRecorderV2(config=cfg, control=MagicMock())
    sr._control.ensure_channel.side_effect = lambda **kw: _channel_info()
    sr._control.get_capabilities.return_value = {}
    w = MagicMock()
    w.break_line.side_effect = lambda reason: ev.log.append("writer.break_line")
    w.add_timing_snapshot.side_effect = (
        lambda *a, **k: ev.log.append("writer.add_timing_snapshot"))
    sr.archive_writer = w
    sr._status_pair = lambda: (1_000_000_000, 42, 0.0)
    sr._measure_line = MagicMock()
    sr.LINE_SETTLE_S = 0.0
    sr.state = StreamRecorderState.RECORDING
    sr._running = True
    _FakeStream.events = ev
    monkeypatch.setattr(srm, "RadiodStream", _FakeStream)
    monkeypatch.setattr(srm.threading, "Thread", _InlineThread)
    return sr, w


class _InlineThread:
    """Run the measuring thread's target at start(), in this thread."""
    def __init__(self, target=None, args=(), kwargs=None, **_):
        self._t, self._a, self._k = target, args, kwargs or {}

    def start(self):
        self._t(*self._a, **self._k)


def test_first_creation_seeds_before_the_stream_and_breaks_nothing(tmp_path, monkeypatch):
    ev = _Events()
    sr, w = _recorder(tmp_path, ev, monkeypatch)
    assert sr._create_channel() is True
    assert ev.log == ["writer.add_timing_snapshot", "stream.start"]
    sr._measure_line.assert_called_once_with(False)


def test_recreation_breaks_the_line_then_seeds_then_starts(tmp_path, monkeypatch):
    ev = _Events()
    sr, w = _recorder(tmp_path, ev, monkeypatch)
    sr._create_channel()
    ev.log.clear()
    sr._measure_line.reset_mock()
    assert sr._create_channel() is True
    assert ev.log == ["stream.stop", "writer.break_line",
                      "writer.add_timing_snapshot", "stream.start"]
    sr._measure_line.assert_called_once_with(True)


# ------------------------------------------------------------ the report

def _status(input_sample, rtp, epoch=7):
    return SimpleNamespace(
        input_epoch=epoch, anchor_input_sample=input_sample, anchor_rtp=rtp,
        output_samprate=OUT, filter_blocksize=L,
        frontend=SimpleNamespace(input_samprate=IN))


def _measuring_recorder(tmp_path, statuses):
    cfg = StreamRecorderConfig(
        ssrc=0x1234, frequency_hz=10e6, sample_rate=OUT, preset='iq',
        encoding=4, agc_enable=0, gain=0.0, description="CH",
        output_dir=tmp_path, receiver_grid='AA00aa', station_config={},
        archive=False, ring_seconds=0)
    sr = StreamRecorderV2(config=cfg, control=MagicMock())
    sr.config.ssrc = 0x1234
    it = iter(statuses)
    sr._control.poll_status.side_effect = lambda ssrc, timeout=0.5: next(it)
    return sr


def test_report_names_a_one_block_move(tmp_path, caplog):
    before = [_status(10_800_000, 1000)] * 3
    after = [_status(10_800_000 + 9 * L, 1000 + 9 * 240 + 240)] * 3
    sr = _measuring_recorder(tmp_path, before + after)
    sr._measure_line(False)
    with caplog.at_level(logging.WARNING):
        sr._measure_line(True)
    assert sr.line_moves == 1
    assert sr.last_line_move_samples == -240
    assert "-1 block" in caplog.text and "-20.0 ms" in caplog.text


def test_report_stays_quiet_on_the_old_line(tmp_path, caplog):
    before = [_status(10_800_000, 1000)] * 3
    after = [_status(10_800_000 + 9 * L, 1000 + 9 * 240)] * 3
    sr = _measuring_recorder(tmp_path, before + after)
    sr._measure_line(False)
    with caplog.at_level(logging.WARNING):
        sr._measure_line(True)
    assert sr.line_moves == 0 and sr.last_line_move_samples == 0
    assert "block" not in caplog.text


def test_report_takes_the_line_most_replies_agree_on(tmp_path):
    """radiod's anchor pair is not atomic: one reply in three may be torn."""
    torn = _status(10_800_000 + 9 * L, 1000 + 9 * 240 + 77)
    good = _status(10_800_000 + 9 * L, 1000 + 9 * 240)
    sr = _measuring_recorder(tmp_path, [_status(10_800_000, 1000)] * 3 + [torn, good, good])
    sr._measure_line(False)
    sr._measure_line(True)
    assert sr.line_moves == 0


def test_report_after_a_radiod_restart_is_no_move(tmp_path):
    sr = _measuring_recorder(tmp_path, [_status(10_800_000, 1000, epoch=7)] * 3
                             + [_status(5, 77, epoch=8)] * 3)
    sr._measure_line(False)
    sr._measure_line(True)
    assert sr.line_moves == 0 and sr.last_line_move_samples is None


def test_report_never_raises(tmp_path):
    cfg = StreamRecorderConfig(
        ssrc=0x1234, frequency_hz=10e6, sample_rate=OUT, preset='iq',
        encoding=4, agc_enable=0, gain=0.0, description="CH",
        output_dir=tmp_path, receiver_grid='AA00aa', station_config={},
        archive=False, ring_seconds=0)
    sr = StreamRecorderV2(config=cfg, control=MagicMock())
    sr._control.poll_status.side_effect = OSError("no route")
    sr._measure_line(True)
    assert sr.line_moves == 0
