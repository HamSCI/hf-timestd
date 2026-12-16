"""T4 outranks T5: the fallback order follows measured accuracy.

AC0G-B4's authority history, 2026-11-16 to 12-16, holds 83,713 snapshots
with T6 active and T4 and T5 both live.  T4 sat +0.002 ms from T6 (median;
5-95 % within 0.04 ms).  T5 sat -12.9 ms from it.  T5 names the second from
GPS but takes its sub-second value from the host's arrival time, so the old
order stepped the labels by milliseconds whenever T6 dropped.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hf_timestd.core.authority_manager import AuthorityManager, ProbeResult
from hf_timestd.core.offset_judge import BenchReading, OffsetJudge

NOW = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
WALL0 = 1_800_000_000.0


class _Probe:
    def __init__(self, level, result):
        self.t_level = level
        self.result = result

    def poll(self):
        return self.result


def _t4():
    return ProbeResult("T4", True, offset_ms=0.0, sigma_ms=2.0,
                       frame="sysclock")


def _t5():
    return ProbeResult("T5", True, offset_ms=-12.9, sigma_ms=19.65,
                       frame="rtp")


def _t6(**detail):
    return ProbeResult("T6", True, offset_ms=0.001, sigma_ms=0.001,
                       detail=detail, frame="rtp")


def _manager(tmp_path, probes, **kw):
    return AuthorityManager(
        probes=probes, output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A1", upgrade_hysteresis=1,
        now_fn=lambda: NOW, t3_admitted=True, **kw)


def test_the_authority_falls_from_t6_to_t4(tmp_path):
    t6 = _Probe("T6", _t6())
    m = _manager(tmp_path, [t6, _Probe("T5", _t5()), _Probe("T4", _t4())])
    assert m.tick().t_level_active == "T6"
    t6.result = ProbeResult("T6", False, reason="down")
    assert m.tick().t_level_active == "T4"


def test_the_authority_takes_t5_when_t4_is_gone(tmp_path):
    m = _manager(tmp_path, [
        _Probe("T5", _t5()),
        _Probe("T3", ProbeResult("T3", True, offset_ms=0.0, sigma_ms=1.0)),
    ])
    assert m.tick().t_level_active == "T5"


def _judge(tmp_path, gate=None):
    kw = {} if gate is None else {"t3_gate": gate}
    return OffsetJudge(config={"enabled": True}, benches=[],
                       publish_path=tmp_path / "offset_judge.json",
                       time_fn=lambda: WALL0, mono_fn=lambda: 1000.0, **kw)


def _reading(tier, off_ms, sigma_ms):
    return BenchReading(tier=tier, utc=WALL0 + off_ms / 1e3,
                        sigma_ns=sigma_ms * 1e6, mono=1000.0)


def test_the_judge_adopts_t4_over_t5(tmp_path):
    got = _judge(tmp_path)._select_bench_locked(
        [_reading("T5", -12.9, 19.65), _reading("T4", 0.0, 2.0)])
    assert got.tier == "T4"


class _Gate:
    """T3 admitted, with its record better than T4's."""

    def admitted(self):
        return True

    def outranks_t4(self):
        return True


def test_t3_over_t4_leaves_t4_over_t5_in_the_judge(tmp_path):
    j = _judge(tmp_path, gate=_Gate())
    assert (sorted(("T5", "T4", "T3", "T6", "T2"), key=j._tier_rank)
            == ["T6", "T3", "T4", "T5", "T2"])


def test_t3_over_t4_leaves_t4_over_t5_in_the_authority(
        tmp_path, monkeypatch):
    monkeypatch.setattr(AuthorityManager, "t3_decision",
                        SimpleNamespace(t3_outranks_t4=True))
    m = _manager(tmp_path, [])
    assert m._ranked_levels()[:5] == ("T6", "T3", "T4", "T5", "T2")


@pytest.mark.parametrize("t4, lands", [(True, "T4"), (False, "T5")])
def test_a_breached_t6_hands_over_to_the_best_fallback(tmp_path, t4, lands):
    from tests.test_authority_manager import _t6_breached
    probes = [_Probe("T6", _t6_breached()), _Probe("T5", _t5())]
    if t4:
        probes.append(_Probe("T4", _t4()))
    m = _manager(tmp_path, probes, demote_t6_on_breach=True,
                 demote_t6_on_breach_min_cycles=2)
    m.tick()
    s = m.tick()
    assert s.t_level_active == lands
    assert any(f.startswith(f"demote-t6-breach->{lands.lower()}:")
               for f in s.disagreement_flags)


def test_a_wild_t5_keeps_neither_t4_nor_t6_out_at_start_up(tmp_path):
    """T5 reads late by however long the host took to receive the data.
    Ranked below T4 it would sit at the bottom of the trust chain, where a
    reading 200 ms late would refuse every better bench above it."""
    t5, t4, t6 = (_reading("T5", -200.0, 25.0), _reading("T4", 0.0, 0.1),
                  _reading("T6", 0.0, 0.1))
    assert _judge(tmp_path)._select_bench_locked([t5, t4]).tier == "T4"
    assert _judge(tmp_path)._select_bench_locked([t5, t4, t6]).tier == "T6"


def test_t5_still_vouches_for_t6_where_t4_is_absent(tmp_path):
    t5, t6 = _reading("T5", -200.0, 25.0), _reading("T6", 0.0, 0.1)
    assert _judge(tmp_path)._select_bench_locked([t5, t6]).tier == "T5"
