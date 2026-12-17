"""authority.json says what pulse-path delay the labels carry.

``chain_delay_ns`` goes with the offset a consumer applies.  It is the delay
the recorder's T6 anchor used, never a re-read of the config, which may have
changed since the recorder started.  Once someone measures a station's antenna
run, old records can be corrected by the difference.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from hf_timestd.core.authority_manager import AuthorityManager, ProbeResult, TRUST_SIGMA_MS
from hf_timestd.core.bpsk_pps_probe import BpskPpsProbe
from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
from hf_timestd.core.t6_anchor_authority import T6AuthorityState


class Probe:
    def __init__(self, result):
        self.t_level, self.result = result.t_level, result

    def poll(self):
        return self.result


def _t6(**detail):
    return ProbeResult("T6", True, offset_ms=0.0, sigma_ms=0.00004, frame="rtp", detail=detail)


ANCHORED = dict(rtp_to_utc_offset_ns=-16_600_000, applied_delay_budget_ns=78)


def _mgr(tmp_path, probes, a_level="A1"):
    m = SimpleNamespace(t=1000.0, utc=datetime(2026, 12, 16, tzinfo=timezone.utc))
    mgr = AuthorityManager(
        t3_admitted=True, probes=probes, output_path=tmp_path / "authority.json",
        a_level_provider=lambda: a_level, upgrade_hysteresis=1,
        now_fn=lambda: m.utc, mono_fn=lambda: m.t)

    def tick(seconds=30):
        m.t += seconds
        m.utc += timedelta(seconds=seconds)
        mgr.tick()
        return json.loads((tmp_path / "authority.json").read_text())
    return tick


def test_t6_states_the_delay_its_labels_carry(tmp_path):
    d = _mgr(tmp_path, [Probe(_t6(**ANCHORED))])()
    assert d["t_level_active"] == "T6"
    assert d["chain_delay_ns"] == 78


def test_a_site_whose_antenna_run_is_longer_reads_negative(tmp_path):
    d = _mgr(tmp_path, [Probe(_t6(**{**ANCHORED, "applied_delay_budget_ns": -210}))])()
    assert d["chain_delay_ns"] == -210


def test_without_a_pulse_it_is_null_and_still_there(tmp_path):
    t4 = ProbeResult("T4", True, offset_ms=0.0, sigma_ms=TRUST_SIGMA_MS["T4"], frame="sysclock")
    d = _mgr(tmp_path, [Probe(t4)])()
    assert d["t_level_active"] == "T4"
    assert "chain_delay_ns" in d and d["chain_delay_ns"] is None


def test_falling_from_t6_to_t4_drops_it(tmp_path):
    """T4's labels carry no pulse-path delay, though T6's probe may still report one."""
    t6 = Probe(_t6(**ANCHORED))
    t4 = Probe(ProbeResult("T4", True, offset_ms=0.0, sigma_ms=TRUST_SIGMA_MS["T4"], frame="sysclock"))
    tick = _mgr(tmp_path, [t6, t4])
    assert tick()["chain_delay_ns"] == 78
    t6.result = ProbeResult("T6", False, reason="down", detail=dict(ANCHORED))
    d = tick()
    assert (d["t_level_active"], d["chain_delay_ns"]) == ("T4", None)


@pytest.mark.parametrize("a_level,tier", [("A1", "T1"), ("A0", None)])
def test_a_coast_after_t6_keeps_it_with_the_offset_it_belongs_to(tmp_path, a_level, tier):
    t6 = Probe(_t6(**ANCHORED))
    tick = _mgr(tmp_path, [t6], a_level=a_level)
    tick()
    t6.result = ProbeResult("T6", False, reason="down")
    d = tick()
    assert (d["t_level_active"], d["clock_state"]) == (tier, "holdover")
    assert (d["rtp_to_utc_offset_ns"], d["chain_delay_ns"]) == (-16_600_000, 78)


def test_a_coast_after_t4_has_none(tmp_path):
    t6 = Probe(_t6(**ANCHORED))
    t4 = Probe(ProbeResult("T4", True, offset_ms=0.0, sigma_ms=TRUST_SIGMA_MS["T4"], frame="sysclock"))
    tick = _mgr(tmp_path, [t6, t4])
    tick()
    t6.result = ProbeResult("T6", False, reason="down")
    tick()
    t4.result = ProbeResult("T4", False, reason="down")
    d = tick()
    assert (d["t_level_active"], d["chain_delay_ns"]) == ("T1", None)


@pytest.mark.parametrize("detail", [
    dict(applied_delay_budget_ns=78),                               # no anchor offset: the labels carry no delay
    dict(rtp_to_utc_offset_ns=-16_600_000),                         # an older recorder
    dict(rtp_to_utc_offset_ns=-16_600_000, applied_delay_budget_ns=True),
    dict(rtp_to_utc_offset_ns=-16_600_000, applied_delay_budget_ns="78"),
])
def test_what_it_cannot_know_stays_null(tmp_path, detail):
    d = _mgr(tmp_path, [Probe(_t6(**detail))])()
    assert d["t_level_active"] == "T6" and d["chain_delay_ns"] is None


def test_the_probe_carries_it_from_the_recorders_status(tmp_path):
    p = tmp_path / "status.json"
    p.write_text(json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "t6_pps": {"enabled": True, "locked": True, "pps_consecutive": 20,
                   "local_minus_source_ns": 2384, "authority_state": "AUTHORITATIVE",
                   "applied_delay_budget_ns": 78}}))
    assert BpskPpsProbe(status_path=p).poll().detail["applied_delay_budget_ns"] == 78


def test_the_recorder_publishes_the_value_its_anchor_used():
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    cr._t6_authority = SimpleNamespace(
        state=T6AuthorityState.AUTHORITATIVE, delay_budget_ns=78, filter_group_delay_ns=0)
    keys = cr._t6_authority_probe_keys(cr._t6_authority_status())
    assert keys == {"authority_state": "AUTHORITATIVE", "authority_violations": [],
                    "applied_delay_budget_ns": 78}
    assert cr._t6_authority_probe_keys(None) == {}
