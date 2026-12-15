"""The GPS-absent test switch: ``[timing.authority_manager] withhold_tiers``.

A station that sets ``withhold_tiers = ["T6", "T5", "T4"]`` runs as if GPS
had gone: no withheld tier holds authority, witnesses, serves T3 as a
reference or gets adopted by the judge.  Each one still measures, and the
shadow row keeps its numbers as truth for scoring T3 afterward.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from hf_timestd.core.authority_config import withheld_tiers
from hf_timestd.core.authority_manager import AuthorityManager, ProbeResult
from hf_timestd.core.t3_shadow_record import T3ShadowRecord

M0 = datetime(2026, 12, 15, 12, 0, 5, tzinfo=timezone.utc)


@pytest.mark.parametrize("value,expected", [
    (None, frozenset()),
    ([], frozenset()),
    (["T6", "T5", "T4"], frozenset({"T6", "T5", "T4"})),
    ([" t6 ", "T4"], frozenset({"T6", "T4"})),
])
def test_withheld_tiers_reads_the_config(value, expected):
    am = {} if value is None else {"withhold_tiers": value}
    assert withheld_tiers({"timing": {"authority_manager": am}}) == expected


@pytest.mark.parametrize("value", [["T2"], ["T3"], ["x"], "T6", 5])
def test_withheld_tiers_refuses_anything_but_the_gps_tiers(value, caplog):
    with caplog.at_level(logging.WARNING):
        got = withheld_tiers({"timing": {"authority_manager": {
            "withhold_tiers": value}}})
    assert got == frozenset()
    assert any("withhold_tiers" in r.getMessage() for r in caplog.records)


def test_withheld_tiers_never_raises():
    assert withheld_tiers(None) == frozenset()
    assert withheld_tiers({"timing": "x"}) == frozenset()


class _Clock:
    def __init__(self):
        self.t = M0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t = datetime.fromtimestamp(self.t.timestamp() + s, tz=timezone.utc)


class _Probe:
    def __init__(self, result):
        self.t_level = result.t_level
        self.result = result

    def poll(self):
        return self.result


class _Summary:
    stale_s = 300.0

    def read_summary(self):
        return {"state": "ACQUIRED", "sigma_ms": 0.5,
                "counter_epoch_id": "ep-1", "contributing": ["SHARED_10000"]}

    def summary_age_s(self, s):
        return 1.0


def _manager(tmp_path, withheld, clock):
    probes = [
        _Probe(ProbeResult("T6", True, offset_ms=0.0001, sigma_ms=0.001,
                           frame="rtp")),
        _Probe(ProbeResult("T4", True, offset_ms=0.0, sigma_ms=2.0)),
        _Probe(ProbeResult("T3", True, offset_ms=0.1, sigma_ms=1.0, frame="rtp")),
        _Probe(ProbeResult("T2", True, offset_ms=-0.6, sigma_ms=20.0)),
    ]
    judge = tmp_path / "offset_judge.json"
    judge.write_text(json.dumps({"t3_shadow": {"t3_minus_t6_ms": 0.3}}))
    return AuthorityManager(
        probes=probes, output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A1", upgrade_hysteresis=1, now_fn=clock,
        t3_shadow_record=T3ShadowRecord("minutes", tmp_path / "t3_shadow"),
        judge_status_path=judge, registration_store=_Summary(),
        withheld_tiers=withheld)


def _rows(tmp_path):
    out = []
    for p in sorted((tmp_path / "t3_shadow").glob("minutes-*.jsonl")):
        out += [json.loads(x) for x in p.read_text().splitlines()]
    return [r for r in out if r.get("kind") == "minute"]


def test_without_the_switch_t6_holds_authority(tmp_path):
    clock = _Clock()
    m = _manager(tmp_path, frozenset(), clock)
    assert m.tick().t_level_active == "T6"


def test_the_manager_withholds_gps_tiers_and_keeps_their_truth(tmp_path):
    clock = _Clock()
    m = _manager(tmp_path, frozenset({"T6", "T5", "T4"}), clock)
    states = []
    for _ in range(12):
        states.append(m.tick())
        clock.advance(60)
    assert all(s.t_level_active not in ("T6", "T5", "T4") for s in states)
    assert all("T6" not in s.t_level_witnesses and "T4" not in s.t_level_witnesses
               for s in states)
    rows = _rows(tmp_path)
    # The truth stays in every row.
    assert all(r["t6_offset_ms"] == pytest.approx(0.0001) for r in rows)
    assert all(r["t4_offset_ms"] == pytest.approx(0.0) for r in rows)
    assert all(r["t3_shadow"]["t3_minus_t6_ms"] == pytest.approx(0.3) for r in rows)
    # The policy saw no reference, and learned nothing.
    adm = rows[-1]["admission"]
    assert adm["reference"] is None and adm["n_pairs"] == 0
    assert adm["withheld_references"] == ["T4", "T5", "T6"]
    assert m.t3_policy.record.last_minute is None
    # Michael's ruling 3 (2026-12-15): T2 is there and neither side has a
    # record, so T2 holds the rung and T3 waits for its record.
    assert not m.t3_decision.admitted
    assert m.t3_decision.reason.startswith("withheld: T2 holds at 12Z")
    assert states[-1].t_level_active == "T2"
    pub = json.loads((tmp_path / "authority.json").read_text())
    assert pub["t3_admission"]["withheld_references"] == ["T4", "T5", "T6"]


def _runner(tmp_path, withhold, t4_peers=("lan-gps.local",)):
    from hf_timestd.core.authority_runner import (
        build_authority_runner_from_config)
    cfg = {"timing": {
        "authority_manager": {"withhold_tiers": list(withhold),
                              "t4": {"peers": list(t4_peers)}},
        "t3_shadow": {"directory": str(tmp_path / "t3_shadow")},
        "offset_judge": {"publish_path": str(tmp_path / "j.json")},
        "t3": {"error_record_path": str(tmp_path / "rec.json")}}}
    return build_authority_runner_from_config(
        config=cfg, fusion_status_path=tmp_path / "fusion_status.json",
        authority_output_path=tmp_path / "authority.json")


def test_the_runner_hands_the_switch_to_the_manager_and_the_policy(tmp_path):
    runner = _runner(tmp_path, ["T6", "T5", "T4"])
    m = runner.manager
    assert m.withheld_tiers == frozenset({"T6", "T5", "T4"})
    assert m.t3_decision.withheld_references == ("T4", "T5", "T6")
    t4 = [p for p in m.probes if getattr(p, "t_level", None) == "T4"][0]
    # A noselect LAN server still measures.
    assert set("x-?") <= set(t4.witness_state_chars)


def test_without_the_switch_t4_keeps_its_strict_states(tmp_path):
    m = _runner(tmp_path, []).manager
    assert m.withheld_tiers == frozenset()
    t4 = [p for p in m.probes if getattr(p, "t_level", None) == "T4"][0]
    assert t4.witness_state_chars == ""


def _reading(tier, plane="host"):
    from hf_timestd.core.offset_judge import BenchReading
    return BenchReading(tier=tier, utc=1.8e9, sigma_ns=1e3, mono=0.0,
                        detail={"bench": tier.lower()}, plane=plane)


def test_the_judge_never_adopts_a_withheld_tier(tmp_path):
    from hf_timestd.core.offset_judge import OffsetJudge
    judge = OffsetJudge(config={"withheld_tiers": ["T6", "T4"],
                                "publish_path": str(tmp_path / "j.json")},
                        benches=[])
    assert judge.withheld_tiers == frozenset({"T6", "T4"})
    assert judge._adoptable(_reading("T6")) is False
    assert judge._adoptable(_reading("T4")) is False
    assert judge._adoptable(_reading("T2")) is True
    judge._select_label_anchor_locked([_reading("T6", plane="label")])
    assert judge._label_anchor is None
    plain = OffsetJudge(config={"publish_path": str(tmp_path / "k.json")},
                        benches=[])
    assert plain._adoptable(_reading("T6")) is True
    plain._select_label_anchor_locked([_reading("T6", plane="label")])
    assert plain._label_anchor is not None


def test_the_recorder_names_the_switch_to_the_judge():
    from hf_timestd.core.authority_config import judge_withheld_tiers
    cfg = judge_withheld_tiers({}, {"authority_manager": {
        "withhold_tiers": ["T6", "T5"]}})
    assert cfg["withheld_tiers"] == ["T5", "T6"]
    assert judge_withheld_tiers({}, {})["withheld_tiers"] == []
    # An explicit judge setting wins.
    assert judge_withheld_tiers({"withheld_tiers": ["T4"]}, {
        "authority_manager": {"withhold_tiers": ["T6"]}})["withheld_tiers"] == ["T4"]
