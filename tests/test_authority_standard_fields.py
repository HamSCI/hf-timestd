"""authority.json publishes the nine standard timing fields beside the T/A labels.

Plan: docs/superpowers/plans/2026-12-13-standard-timing-fields.md, Task 2."""
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone

from hamsci_dsp import timing as dsp_timing
from hamsci_dsp.timing import (
    STANDARD_TIMING_KEYS, AuthorityReader, coast_uncertainty_ns, standard_timing)

from hf_timestd.core import authority_manager as am_mod
from hf_timestd.core.authority_manager import AuthorityManager, ProbeResult, TRUST_SIGMA_MS


class FakeProbe:
    def __init__(self, result):
        self.t_level = result.t_level
        self.result = result

    def poll(self):
        return self.result


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


class Mono:
    """A monotonic clock the test steps by hand."""
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _t6(sigma_ms=0.00004):
    return ProbeResult("T6", True, offset_ms=0.0, sigma_ms=sigma_ms, frame="rtp")


def _trust(t, detail=None):
    return ProbeResult(t, True, offset_ms=0.0, sigma_ms=TRUST_SIGMA_MS[t],
                       frame="sysclock", detail=dict(detail or {}))


def _chain_record(path, sigma_ns):
    path.write_text(json.dumps({
        "schema": 1, "offset_ns": 310.0, "sigma_ns": sigma_ns, "spread_ns": 20.0,
        "n": 50, "n_eff": 40.0, "span_s": 3600.0,
        "learned_from_utc": "2026-12-13T10:00:00Z", "learned_to_utc": "2026-12-13T11:00:00Z",
        "lower_tier": "T4", "state": "confirmed",
        "identity": {"pilot_hz": 10e6}, "history": [],
    }))


def _mgr(tmp_path, probes, clock=None, **kw):
    return AuthorityManager(
        t3_admitted=True, probes=probes, output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A1", upgrade_hysteresis=1,
        now_fn=clock or Clock(), **kw)


def _read(tmp_path):
    return json.loads((tmp_path / "authority.json").read_text())


def test_t6_tick_publishes_chain_delay_floor(tmp_path):
    rec = tmp_path / "t6_chain_delay.json"
    _chain_record(rec, 12.0)
    _mgr(tmp_path, [FakeProbe(_t6())], chain_delay_path=rec,
         a_level_provenance_provider=lambda: "observed").tick()
    data = _read(tmp_path)
    want = standard_timing(t_level="T6", a_level="A1", a_level_provenance="observed",
                           sigma_ns=data["sigma_ns"], chain_delay_sigma_ns=12.0)
    assert data["time_floor_source"] == "chain-delay"
    assert data["time_uncertainty_ns"] == want["time_uncertainty_ns"]
    assert data["time_method"] == "hamsci:injected-pulse-calibration"


def test_unreadable_chain_delay_record_falls_back_and_still_publishes(tmp_path):
    rec = tmp_path / "t6_chain_delay.json"
    rec.write_text("not json")
    _mgr(tmp_path, [FakeProbe(_t6())], chain_delay_path=rec).tick()
    data = _read(tmp_path)
    assert data["time_floor_source"] == "placeholder" and "utc_published" in data
    assert rec.read_text() == "not json"     # the reader never moves the judge's file


def test_t4_on_a_phc_refclock_reads_ptp(tmp_path):
    _mgr(tmp_path, [FakeProbe(_trust("T4", {"reference_id": "PHC0", "stratum": 1}))]).tick()
    assert _read(tmp_path)["time_method"] == "hamsci:ptp-lan"
    _mgr(tmp_path, [FakeProbe(_trust("T4", {"reference_id": "C0A800CB (192.168.0.203)"}))]).tick()
    assert _read(tmp_path)["time_method"] == "hamsci:ntp-lan-stratum1"


def test_t1_after_t4_names_t4_and_grows(tmp_path):
    clock, mono = Clock(), Mono()
    t4 = FakeProbe(_trust("T4"))
    mgr = _mgr(tmp_path, [t4, FakeProbe(_trust("T1"))], clock=clock, mono_fn=mono)
    mgr.tick()
    first = _read(tmp_path)
    assert first["t_level_active"] == "T4"
    t4.result = ProbeResult("T4", False, reason="down")
    clock.t += timedelta(seconds=100)
    mono.t += 100.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] == "T1"
    assert (d["time_method"], d["clock_state"]) == ("hamsci:ntp-lan-stratum1", "holdover")
    assert d["time_uncertainty_ns"] > 2_000_000


def test_t1_first_tick_claims_nothing(tmp_path):
    _mgr(tmp_path, [FakeProbe(_trust("T1"))]).tick()
    d = _read(tmp_path)
    assert d["t_level_active"] == "T1"
    assert (d["time_source"], d["time_uncertainty_ns"]) == ("OTHER", None)


def test_provenance_provider_and_default(tmp_path):
    _mgr(tmp_path, [FakeProbe(_t6())], a_level_provenance_provider=lambda: "attested").tick()
    assert _read(tmp_path)["frequency_provenance"] == "attested"
    _mgr(tmp_path, [FakeProbe(_t6())]).tick()
    assert _read(tmp_path)["frequency_provenance"] == "assumed"


def test_a_raising_derivation_omits_the_fields_not_the_file(tmp_path, monkeypatch):
    def boom(**kw):
        raise RuntimeError("boom")
    monkeypatch.setattr(dsp_timing, "standard_timing", boom)
    monkeypatch.setattr(am_mod, "standard_timing", boom, raising=False)
    _mgr(tmp_path, [FakeProbe(_t6())]).tick()
    d = _read(tmp_path)
    assert "utc_published" in d
    assert not any(k in d for k in STANDARD_TIMING_KEYS)


# --- final-review fixes ---------------------------------------------------------

def test_a_plane_scale_sigma_is_not_a_chain_calibration(tmp_path):
    """The judge's T6-vs-lower-tier record carries a sigma of order ms (B4 was
    seeded at 1.1 ms); that is no injection-chain calibration, so T6 keeps the
    placeholder rather than publishing U in ms."""
    rec = tmp_path / "t6_chain_delay.json"
    _chain_record(rec, 1_100_000.0)
    _mgr(tmp_path, [FakeProbe(_t6())], chain_delay_path=rec).tick()
    d = _read(tmp_path)
    assert d["time_floor_source"] == "placeholder"
    assert d["time_uncertainty_ns"] < 1_000


def test_a_trust_tier_counts_its_floor_once(tmp_path):
    # T4: 1 ms for the method and 20 ms for the processing delay it does not
    # correct.  Counting the floor twice would give about 56.6 ms.
    _mgr(tmp_path, [FakeProbe(_trust("T4"))]).tick()
    assert _read(tmp_path)["time_uncertainty_ns"] == round(2 * (1e6**2 + 20e6**2) ** 0.5)
    _mgr(tmp_path, [FakeProbe(_trust("T2"))]).tick()
    assert _read(tmp_path)["time_uncertainty_ns"] == 50_000_000


def test_an_anchor_grounded_tier_counts_its_measured_sigma(tmp_path):
    grounded = ProbeResult("T5", True, offset_ms=0.0, sigma_ms=0.01, frame="rtp",
                           detail={"rtp_anchor_grounded": True})
    _mgr(tmp_path, [FakeProbe(grounded)]).tick()
    d = _read(tmp_path)
    assert d["sigma_ns"] == 10_000
    assert d["time_uncertainty_ns"] == round(
        2 * (10_000**2 + 500_000**2 + 20_000_000**2) ** 0.5)


def test_a_hamsci_dsp_without_standard_timing_costs_the_fields_not_the_file(tmp_path, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "hamsci_dsp.timing", None)   # import raises ImportError
    _mgr(tmp_path, [FakeProbe(_t6())]).tick()
    d = _read(tmp_path)
    assert "utc_published" in d and "time_uncertainty_ns" not in d


# --- the chain record lives in the station's T6 config (12-13) -------------------

def test_a_configured_measured_chain_says_chain_delay(tmp_path):
    _mgr(tmp_path, [FakeProbe(_t6())], chain_delay_sigma_ns=5.0).tick()
    d = _read(tmp_path)
    assert d["time_floor_source"] == "chain-delay"
    want = standard_timing(t_level="T6", a_level="A1", a_level_provenance="assumed",
                           sigma_ns=d["sigma_ns"], chain_delay_sigma_ns=5.0)
    assert d["time_uncertainty_ns"] == want["time_uncertainty_ns"]


def test_a_configured_model_chain_says_chain_model(tmp_path):
    _mgr(tmp_path, [FakeProbe(_t6())], chain_delay_sigma_ns=15.0,
         chain_delay_source="model").tick()
    assert _read(tmp_path)["time_floor_source"] == "chain-model"


# --- deferred review fixes (12-14) -------------------------------------------

def _coast(tmp_path, a_level="A1", detail=None, **kw):
    """T4 held for a tick, then T4 down and nothing else up, 100 s later."""
    clock, mono = Clock(), Mono()
    t4 = FakeProbe(_trust("T4", detail))
    mgr = AuthorityManager(
        t3_admitted=True, probes=[t4], output_path=tmp_path / "authority.json",
        a_level_provider=lambda: a_level, upgrade_hysteresis=1,
        now_fn=clock, mono_fn=mono, **kw)
    mgr.tick()
    assert _read(tmp_path)["t_level_active"] == "T4"
    t4.result = ProbeResult("T4", False, reason="down")
    return mgr, clock, mono


def test_t1_is_reachable_without_a_t1_probe(tmp_path):
    """No probe in production reports T1 (authority_runner builds T6, T5, T4,
    T3 and T2 probes only), so a coasting station published no tier and the
    holdover fields never appeared.  METROLOGY §4.5: T1 is "coasting on the
    GPSDO": A1 holds and a tier at T2 or above held earlier.  The manager now
    names it itself."""
    mgr, clock, mono = _coast(tmp_path)
    clock.t += timedelta(seconds=100)
    mono.t += 100.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] == "T1"
    want = standard_timing(t_level="T1", a_level="A1", a_level_provenance="assumed",
                           sigma_ns=None, coasting_from="T4", coast_s=100.0,
                           holdover_rate_ppm=0.01)
    assert {k: d[k] for k in STANDARD_TIMING_KEYS} == want
    assert (d["time_source"], d["clock_state"], d["time_method"]) == (
        "GNSS", "holdover", "hamsci:ntp-lan-stratum1")


def test_t1_is_not_claimed_on_a0_or_without_an_earlier_tier(tmp_path):
    """(A0, T1) is invalid by definition (METROLOGY §4.5), and a station
    that never held a tier has nothing to coast on: both stay without a tier."""
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mgr.tick()
    assert _read(tmp_path)["t_level_active"] is None
    _mgr(tmp_path, [FakeProbe(ProbeResult("T4", False, reason="down"))]).tick()
    d = _read(tmp_path)
    assert d["t_level_active"] is None and d["time_uncertainty_ns"] is None


def test_a_manager_named_t1_holds_the_last_offset(tmp_path):
    """T1 is "const offset at snapshot": a coast after T6 keeps T6's offset
    rather than the trust tiers' 0."""
    clock, mono = Clock(), Mono()
    t6 = FakeProbe(ProbeResult("T6", True, offset_ms=0.25, sigma_ms=0.00004, frame="rtp"))
    mgr = AuthorityManager(
        t3_admitted=True, probes=[t6], output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A1", upgrade_hysteresis=1, now_fn=clock, mono_fn=mono)
    mgr.tick()
    assert _read(tmp_path)["rtp_to_utc_offset_ns"] == 250_000
    t6.result = ProbeResult("T6", False, reason="down")
    mono.t += 30.0
    mgr.tick()
    d = _read(tmp_path)
    assert (d["t_level_active"], d["rtp_to_utc_offset_ns"]) == ("T1", 250_000)
    assert (d["time_method"], d["clock_state"]) == ("hamsci:injected-pulse-calibration", "holdover")


def test_t1_ends_when_a_tier_returns(tmp_path):
    mgr, clock, mono = _coast(tmp_path)
    mgr.tick()
    assert _read(tmp_path)["t_level_active"] == "T1"
    mgr.probes[0].result = _trust("T4")
    mgr.tick()
    d = _read(tmp_path)
    assert (d["t_level_active"], d["clock_state"]) == ("T4", "locked")


def test_the_ptp_flag_is_latched_across_the_coast(tmp_path):
    """T4 rode a PHC refclock, then went down: the coast still came from PTP.
    The flag was recomputed each tick from the (now empty) T4 detail, so the
    coast read hamsci:ntp-lan-stratum1."""
    mgr, clock, mono = _coast(tmp_path, detail={"reference_id": "PHC0", "stratum": 1})
    mgr.tick()
    d = _read(tmp_path)
    assert (d["t_level_active"], d["time_method"]) == ("T1", "hamsci:ptp-lan")


def test_the_coast_runs_on_the_monotonic_clock(tmp_path):
    """A host clock stepped back an hour mid-coast must not shrink the coast
    to zero (nor a step forward grow it): 100 s passed on the monotonic clock."""
    mgr, clock, mono = _coast(tmp_path)
    clock.t -= timedelta(hours=1)
    mono.t += 100.0
    mgr.tick()
    d = _read(tmp_path)
    want = standard_timing(t_level="T1", a_level="A1", a_level_provenance="assumed",
                           sigma_ns=None, coasting_from="T4", coast_s=100.0,
                           holdover_rate_ppm=0.01)
    assert d["time_uncertainty_ns"] == want["time_uncertainty_ns"]
    assert d["time_uncertainty_ns"] > 2_000_000


def test_a_nan_sigma_keeps_the_file_and_the_fields_with_no_u(tmp_path):
    """A probe whose sigma is NaN crashed the tick (int(round(nan)) in
    _build_state), so authority.json went stale; past that, standard_timing
    raised and the fields vanished.  Now the file and the fields stand, the
    sigma reads unknown, and U is null."""
    nan = float("nan")
    _mgr(tmp_path, [FakeProbe(_t6(sigma_ms=nan))]).tick()
    d = _read(tmp_path)
    assert d["t_level_active"] == "T6" and d["sigma_ns"] is None
    assert set(STANDARD_TIMING_KEYS) <= set(d)
    assert (d["time_method"], d["clock_state"], d["time_uncertainty_ns"]) == (
        "hamsci:injected-pulse-calibration", "locked", None)
    grounded = ProbeResult("T5", True, offset_ms=0.0, sigma_ms=nan, frame="rtp",
                           detail={"rtp_anchor_grounded": True})
    _mgr(tmp_path, [FakeProbe(grounded)]).tick()
    d = _read(tmp_path)
    assert d["t_level_active"] == "T5"
    assert (d["time_method"], d["time_uncertainty_ns"]) == ("hamsci:host-pps", None)


# --- A0 free-running coast (Michael, 2026-12-14, "Option 2") -------------------
#
# A station with no GPSDO whose last time source fails must not go silent.
# (A0, T1) stays invalid, so no tier is named; the standard fields say
# "holdover on the internal oscillator", the offset holds, and U grows from
# the last good U at k x the oscillator's rate: 2 ppm unmeasured is a standard
# uncertainty, so U (k = 2) grows 14.4 ms an hour (M1, 2026-12-15).

A0_COAST_METHOD = "hamsci:internal-oscillator-coast"


def _u(tier, a_level="A0", sigma_ns=None, **kw):
    return standard_timing(t_level=tier, a_level=a_level, a_level_provenance="assumed",
                           sigma_ns=sigma_ns, **kw)["time_uncertainty_ns"]


def test_a0_coast_publishes_a_holdover_on_the_internal_oscillator(tmp_path):
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    since = clock.t
    clock.t += timedelta(hours=1)
    mono.t += 3600.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] is None            # (A0, T1) stays invalid
    assert d["rtp_to_utc_offset_ns"] == 0          # T4's offset, held
    assert (d["clock_state"], d["time_source"], d["time_method"]) == (
        "holdover", "GNSS", A0_COAST_METHOD)
    assert (d["frequency_source"], d["time_coverage_factor"]) == ("INTERNAL_OSCILLATOR", 2)
    # U = U_last_good + k x 2 ppm x 3600 s = 2 ms + 14.4 ms
    assert d["time_uncertainty_ns"] == _u("T4") + 14_400_000
    assert d["coast"] == {
        "from_tier": "T4",
        "since_utc": am_mod._iso_z(since),
        "elapsed_s": 3600.0,
        "rate_ppm": 2.0,
        "rate_source": "unmeasured",
        "rate_learned_utc": None,
        "rate_age_s": None,
        "u_at_loss_ns": _u("T4"),
    }


def test_a0_coast_u_grows_linearly_with_monotonic_time(tmp_path):
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    seen = []
    for step in (0.0, 100.0, 900.0, 9000.0):
        mono.t += step
        mgr.tick()
        seen.append(_read(tmp_path)["time_uncertainty_ns"])
    base = _u("T4")
    assert seen == [base, base + 400_000, base + 4_000_000, base + 40_000_000]


def test_a0_coast_holds_a_t3_offset(tmp_path):
    clock, mono = Clock(), Mono()
    t3 = FakeProbe(ProbeResult("T3", True, offset_ms=0.8, sigma_ms=0.5, frame="rtp"))
    mgr = AuthorityManager(
        t3_admitted=True, probes=[t3], output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A0", upgrade_hysteresis=1, now_fn=clock, mono_fn=mono)
    mgr.tick()
    u_last = _read(tmp_path)["time_uncertainty_ns"]
    t3.result = ProbeResult("T3", False, reason="down")
    mono.t += 60.0
    mgr.tick()
    d = _read(tmp_path)
    assert (d["t_level_active"], d["rtp_to_utc_offset_ns"]) == (None, 800_000)
    assert d["time_source"] == "TERRESTRIAL_RADIO"
    assert d["time_uncertainty_ns"] == u_last + 240_000


def _t6_with_rate(ppm, sigma_ppm):
    return ProbeResult("T6", True, offset_ms=0.0, sigma_ms=0.00004, frame="rtp",
                       detail={"residual_rate_ppm": ppm, "residual_rate_sigma_ppm": sigma_ppm})


def _t6_then_down(tmp_path, ppm, sigma_ppm, a_levels=("A0",)):
    clock, mono = Clock(), Mono()
    levels = list(a_levels)
    t6 = FakeProbe(_t6_with_rate(ppm, sigma_ppm))
    mgr = AuthorityManager(
        t3_admitted=True, probes=[t6], output_path=tmp_path / "authority.json",
        a_level_provider=lambda: levels[0], upgrade_hysteresis=1,
        now_fn=clock, mono_fn=mono)
    mgr.tick()
    u_last = _read(tmp_path)["time_uncertainty_ns"]
    t6.result = ProbeResult("T6", False, reason="down")
    return mgr, mono, levels, u_last


def test_a0_coast_uses_the_rate_the_station_measured(tmp_path):
    """The T6 residual walk measured the ADC's rate while T6 held.  The labels
    are not rate-corrected, so the coast drifts at the measured rate itself.
    The rate is a standard uncertainty (M1): the RMS drift sqrt(rate^2 +
    sigma^2), and U grows at k = 2 times it, which covers the bias in full."""
    mgr, mono, _, u_last = _t6_then_down(tmp_path, 0.5, 0.01)
    mono.t += 1000.0
    mgr.tick()
    d = _read(tmp_path)
    rate = math.hypot(0.5, 0.01)
    assert d["coast"]["rate_source"] == "measured"
    assert abs(d["coast"]["rate_ppm"] - rate) < 1e-12
    assert d["time_uncertainty_ns"] == coast_uncertainty_ns(u_last, (rate, 1000.0))
    assert d["time_uncertainty_ns"] - u_last >= 0.5e-6 * 1000.0 * 1e9   # the bias, in full
    assert d["time_method"] == A0_COAST_METHOD


def test_a_rate_measured_under_a1_is_not_used_at_a0(tmp_path):
    """A rate measured while a GPSDO governed the ADC describes the GPSDO, not
    the free-running oscillator the station now coasts on."""
    mgr, mono, levels, _ = _t6_then_down(tmp_path, 0.0, 0.0004, a_levels=("A1",))
    levels[0] = "A0"
    mono.t += 1000.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] is None
    assert (d["coast"]["rate_ppm"], d["coast"]["rate_source"]) == (2.0, "unmeasured")


def test_a0_coast_ignores_a_host_clock_step(tmp_path):
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mono.t += 100.0
    clock.t -= timedelta(hours=1)
    mgr.tick()
    d = _read(tmp_path)
    assert d["time_uncertainty_ns"] == _u("T4") + 400_000
    assert d["coast"]["elapsed_s"] == 100.0
    clock.t += timedelta(hours=5)
    mono.t += 100.0
    mgr.tick()
    d2 = _read(tmp_path)
    assert d2["time_uncertainty_ns"] == _u("T4") + 800_000
    assert d2["coast"]["since_utc"] == d["coast"]["since_utc"]


def test_a0_never_held_a_tier_stays_silent(tmp_path):
    mgr = AuthorityManager(
        t3_admitted=True, probes=[FakeProbe(ProbeResult("T4", False, reason="down"))],
        output_path=tmp_path / "authority.json", a_level_provider=lambda: "A0",
        upgrade_hysteresis=1, now_fn=Clock(), mono_fn=Mono())
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] is None and d["rtp_to_utc_offset_ns"] is None
    assert d["time_uncertainty_ns"] is None and d["clock_state"] is None
    assert "coast" not in d


def test_a1_coast_is_unchanged_and_carries_no_a0_block(tmp_path):
    mgr, clock, mono = _coast(tmp_path, a_level="A1")
    mono.t += 100.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] == "T1"
    assert d["time_method"] == "hamsci:ntp-lan-stratum1"
    assert "coast" not in d


def test_a0_coast_ends_when_a_tier_returns(tmp_path):
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mono.t += 100.0
    mgr.tick()
    assert _read(tmp_path)["clock_state"] == "holdover"
    mgr.probes[0].result = _trust("T4")
    mono.t += 100.0
    mgr.tick()
    d = _read(tmp_path)
    assert (d["t_level_active"], d["clock_state"], d["time_method"]) == (
        "T4", "locked", "hamsci:ntp-lan-stratum1")
    assert d["time_uncertainty_ns"] == _u("T4")
    assert "coast" not in d
    # A second loss starts a fresh coast from the new last good tick.
    mgr.probes[0].result = ProbeResult("T4", False, reason="down")
    mono.t += 50.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["coast"]["elapsed_s"] == 50.0
    assert d["time_uncertainty_ns"] == _u("T4") + 200_000


def test_a_nan_or_infinite_measured_rate_falls_back_to_the_stand_in(tmp_path):
    for ppm, sig in ((float("nan"), 0.01), (0.5, float("inf")), (0.5, -0.01),
                     ("0.5", 0.01), (True, 0.01)):
        mgr, mono, _, u_last = _t6_then_down(tmp_path, ppm, sig)
        mono.t += 1000.0
        mgr.tick()
        d = _read(tmp_path)
        assert (d["coast"]["rate_ppm"], d["coast"]["rate_source"]) == (2.0, "unmeasured")
        assert d["time_uncertainty_ns"] == u_last + 4_000_000


def test_a0_coast_after_a_nan_sigma_publishes_the_state_with_no_u(tmp_path):
    """A last good tick whose U was unknown leaves the coast's U unknown, but
    the file and the coast state still stand."""
    clock, mono = Clock(), Mono()
    t6 = FakeProbe(_t6(sigma_ms=float("nan")))
    mgr = AuthorityManager(
        t3_admitted=True, probes=[t6], output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A0", upgrade_hysteresis=1, now_fn=clock, mono_fn=mono)
    mgr.tick()
    t6.result = ProbeResult("T6", False, reason="down")
    mono.t += 100.0
    clock.t += timedelta(seconds=100)
    mgr.tick()
    d = _read(tmp_path)
    assert d["utc_published"] == "2026-12-13T12:01:40.000000Z"
    assert (d["clock_state"], d["time_method"], d["time_uncertainty_ns"]) == (
        "holdover", A0_COAST_METHOD, None)
    assert d["coast"]["u_at_loss_ns"] is None


def test_a0_coast_with_a_broken_monotonic_clock_keeps_the_file(tmp_path):
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mono.t = float("nan")
    mgr.tick()
    d = _read(tmp_path)
    assert d["clock_state"] == "holdover" and d["time_uncertainty_ns"] is None


def test_the_t6_probe_forwards_the_measured_residual_rate(tmp_path):
    """The recorder publishes its residual-rate estimate in t6_pps; the probe
    must carry it to the manager, or the measured rate never reaches the coast."""
    from hf_timestd.core.bpsk_pps_probe import BpskPpsProbe
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    status = tmp_path / "core-recorder-status.json"
    status.write_text(json.dumps({
        "timestamp": now.isoformat(),
        "t6_pps": {"enabled": True, "locked": True, "pps_consecutive": 30,
                   "pps_ok": 1, "pps_noise": 0, "chain_delay_ns": 43_000_000,
                   "local_minus_source_ns": 1_000,
                   "residual_rate_ppm": 0.42, "residual_rate_sigma_ppm": 0.003},
    }))
    r = BpskPpsProbe(status_path=status, now_fn=lambda: now).poll()
    assert r.available, r.reason
    assert (r.detail["residual_rate_ppm"], r.detail["residual_rate_sigma_ppm"]) == (0.42, 0.003)


# --- review fixes (12-14) -------------------------------------------------------

def test_a_zero_sigma_rate_is_not_a_measurement(tmp_path):
    """The recorder rounds the rate to 4 decimals, so a tiny rate arrives as
    (0.0, 0.0).  Latched, it froze U for the whole coast."""
    mgr, mono, _, u_last = _t6_then_down(tmp_path, 0.0, 0.0)
    mono.t += 3600.0
    mgr.tick()
    d = _read(tmp_path)
    assert (d["coast"]["rate_ppm"], d["coast"]["rate_source"]) == (2.0, "unmeasured")
    assert d["time_uncertainty_ns"] == u_last + 14_400_000


def test_a_rate_is_latched_only_under_an_explicit_a0(tmp_path):
    """An unknown A-level coasts as A0, but a rate measured under it may be a
    GPSDO's: only a rate measured under an explicit A0 serves the coast."""
    mgr, mono, _, _ = _t6_then_down(tmp_path, 0.0001, 0.0001, a_levels=("unknown",))
    mono.t += 1000.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["coast"]["rate_source"] == "unmeasured"
    assert d["frequency_source"] == "INTERNAL_OSCILLATOR"


def test_a_gpsdo_returning_mid_coast_does_not_shrink_u(tmp_path):
    """After an A0 coast the RTP origin has free-run, so T1's premise fails:
    the coast continues at its own rate when A1 returns, and U never drops."""
    mgr, mono, levels, u_last = _t6_then_down(tmp_path, 1.0, 0.01)
    mono.t += 3600.0
    mgr.tick()
    u1 = _read(tmp_path)["time_uncertainty_ns"]
    levels[0] = "A1"
    mono.t += 3600.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["t_level_active"] is None
    assert d["time_method"] == A0_COAST_METHOD
    assert d["time_uncertainty_ns"] == u_last + 2 * (u1 - u_last)
    # A real tier ends it; a later loss at A1 is an ordinary T1 coast.
    mgr.probes[0].result = _t6_with_rate(1.0, 0.01)
    mgr.tick()
    mgr.probes[0].result = ProbeResult("T6", False, reason="down")
    mono.t += 10.0
    mgr.tick()
    assert _read(tmp_path)["t_level_active"] == "T1"


def test_a_failing_coast_computation_does_not_leave_an_undeclared_offset(tmp_path):
    """mono_fn raising anything mid-coast must still publish the coast state."""
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    def boom():
        raise RuntimeError("clock gone")
    mgr.mono_fn = boom
    mgr.tick()
    d = _read(tmp_path)
    assert d["clock_state"] == "holdover" and d["time_uncertainty_ns"] is None


# --- Michael's decisions of 2026-12-15 (I3, M1, M3, M5) -------------------------

def test_m1_a0_and_t1_coasts_grow_at_the_same_slope(tmp_path):
    """One convention: the rate is 1 sigma, U grows at k x rate.  With the same
    rate, the A0 coast and T1 add the same U per hour."""
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mono.t += 3600.0
    mgr.tick()
    a0_1h = _read(tmp_path)["time_uncertainty_ns"]
    mono.t += 3600.0
    mgr.tick()
    a0_slope = _read(tmp_path)["time_uncertainty_ns"] - a0_1h
    t1 = [_u("T1", a_level="A1", sigma_ns=0, coasting_from="T4", coast_s=s,
             holdover_rate_ppm=2.0) for s in (3600.0, 7200.0)]
    assert a0_slope == t1[1] - t1[0] == 14_400_000


def test_m1_the_a0_and_t1_coasts_share_the_growth_function(tmp_path, monkeypatch):
    calls = []
    real = dsp_timing.holdover_growth_ns

    def spy(rate_ppm, coast_s):
        calls.append((rate_ppm, coast_s))
        return real(rate_ppm, coast_s)
    monkeypatch.setattr(dsp_timing, "holdover_growth_ns", spy)
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mono.t += 100.0
    mgr.tick()
    assert (2.0, 100.0) in calls
    calls.clear()
    mgr2, _, mono2 = _coast(tmp_path / "t1", a_level="A1")
    mono2.t += 100.0
    mgr2.tick()
    assert _read(tmp_path / "t1")["t_level_active"] == "T1"
    assert any(c[1] == 100.0 for c in calls)


def _t6_rate_then_t3(tmp_path, ppm=0.5, sigma_ppm=0.01):
    """T6 measures a rate, then goes down while T3 carries the station: the
    latched rate ages with no fresh measurement behind it."""
    clock, mono = Clock(), Mono()
    t6 = FakeProbe(_t6_with_rate(ppm, sigma_ppm))
    t3 = FakeProbe(ProbeResult("T3", True, offset_ms=0.8, sigma_ms=0.5, frame="rtp"))
    mgr = AuthorityManager(
        t3_admitted=True, probes=[t6, t3], output_path=tmp_path / "authority.json",
        a_level_provider=lambda: "A0", upgrade_hysteresis=1, now_fn=clock, mono_fn=mono)
    mgr.tick()
    assert _read(tmp_path)["t_level_active"] == "T6"
    learned = clock.t
    t6.result = ProbeResult("T6", False, reason="down")
    return mgr, clock, mono, t3, learned


DAY = 86_400.0


def _go_down(mgr, clock, mono, t3, after_s):
    """T3 holds ``after_s`` seconds past the measurement, then fails."""
    clock.t += timedelta(seconds=after_s)
    mono.t += after_s
    mgr.tick()
    assert _read(mgr.output_path.parent)["t_level_active"] == "T3"
    u_last = _read(mgr.output_path.parent)["time_uncertainty_ns"]
    t3.result = ProbeResult("T3", False, reason="down")
    return u_last


def test_m5_a_young_measured_rate_serves_and_names_its_age(tmp_path):
    mgr, clock, mono, t3, learned = _t6_rate_then_t3(tmp_path)
    u_last = _go_down(mgr, clock, mono, t3, 2 * DAY)
    mono.t += 3600.0
    mgr.tick()
    d = _read(tmp_path)
    rate = math.hypot(0.5, 0.01)
    assert d["coast"]["rate_source"] == "measured"
    assert abs(d["coast"]["rate_ppm"] - rate) < 1e-12
    assert d["coast"]["rate_learned_utc"] == am_mod._iso_z(learned)
    assert d["coast"]["rate_age_s"] == 2 * DAY + 3600.0
    assert d["time_uncertainty_ns"] == coast_uncertainty_ns(u_last, (rate, 3600.0))


def test_m5_a_rate_older_than_seven_days_at_loss_gives_the_stand_in(tmp_path):
    mgr, clock, mono, t3, learned = _t6_rate_then_t3(tmp_path)
    u_last = _go_down(mgr, clock, mono, t3, 8 * DAY)
    mono.t += 3600.0
    mgr.tick()
    d = _read(tmp_path)
    assert (d["coast"]["rate_ppm"], d["coast"]["rate_source"]) == (2.0, "expired")
    assert d["coast"]["rate_learned_utc"] == am_mod._iso_z(learned)
    assert d["coast"]["rate_age_s"] == 8 * DAY + 3600.0
    assert d["time_uncertainty_ns"] == u_last + 14_400_000


def test_m5_a_rate_that_expires_mid_coast_hands_over_to_the_stand_in(tmp_path):
    """Learned 6 days before the loss, the rate serves the coast's first day
    and the stand-in the rest; U stays continuous across the hand-over."""
    mgr, clock, mono, t3, learned = _t6_rate_then_t3(tmp_path)
    u_last = _go_down(mgr, clock, mono, t3, 6 * DAY)
    rate = math.hypot(0.5, 0.01)
    mono.t += DAY - 1.0
    mgr.tick()
    before = _read(tmp_path)
    assert before["coast"]["rate_source"] == "measured"
    assert before["time_uncertainty_ns"] == coast_uncertainty_ns(u_last, (rate, DAY - 1.0))
    mono.t += 1.0 + 3600.0
    mgr.tick()
    d = _read(tmp_path)
    assert (d["coast"]["rate_ppm"], d["coast"]["rate_source"]) == (2.0, "expired")
    assert d["coast"]["rate_age_s"] == 7 * DAY + 3600.0
    assert d["time_uncertainty_ns"] == coast_uncertainty_ns(
        u_last, (rate, DAY), (2.0, 3600.0))


def test_m5_a_fresh_measurement_restarts_the_age(tmp_path):
    mgr, clock, mono, t3, _ = _t6_rate_then_t3(tmp_path)
    clock.t += timedelta(days=6)
    mono.t += 6 * DAY
    mgr.probes[0].result = _t6_with_rate(0.3, 0.01)
    mgr.tick()
    relearned = clock.t
    mgr.probes[0].result = ProbeResult("T6", False, reason="down")
    u_last = _go_down(mgr, clock, mono, t3, 3 * DAY)
    mono.t += 60.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["coast"]["rate_source"] == "measured"
    assert d["coast"]["rate_learned_utc"] == am_mod._iso_z(relearned)
    assert d["coast"]["rate_age_s"] == 3 * DAY + 60.0
    assert d["time_uncertainty_ns"] == coast_uncertainty_ns(
        u_last, (math.hypot(0.3, 0.01), 60.0))


def test_m5_the_age_runs_on_the_monotonic_clock(tmp_path):
    """A host clock stepped forward a week does not expire the rate."""
    mgr, clock, mono, t3, _ = _t6_rate_then_t3(tmp_path)
    _go_down(mgr, clock, mono, t3, DAY)
    clock.t += timedelta(days=7)
    mono.t += 60.0
    mgr.tick()
    d = _read(tmp_path)
    assert d["coast"]["rate_source"] == "measured"
    assert d["coast"]["rate_age_s"] == DAY + 60.0


def test_m3_the_history_row_records_the_coast(tmp_path):
    from hf_timestd.io.authority_snapshot_store import AuthoritySnapshotStore
    db = tmp_path / "authority_history.db"
    store = AuthoritySnapshotStore(db)
    mgr, clock, mono = _coast(tmp_path, a_level="A0", snapshot_store=store)
    since = am_mod._iso_z(clock.t)
    u4 = _u("T4")
    clock.t += timedelta(hours=1)
    mono.t += 3600.0
    mgr.tick()
    store.close()
    conn = sqlite3.connect(db)
    cols = ("t_level_active", "rtp_to_utc_offset_ns", "time_uncertainty_ns",
            "clock_state", "time_method", "coast_from_tier", "coast_since_utc",
            "coast_elapsed_s", "coast_rate_ppm", "coast_rate_source",
            "coast_rate_learned_utc", "coast_rate_age_s", "coast_u_at_loss_ns")
    rows = conn.execute(f"SELECT {','.join(cols)} FROM authority_snapshot "
                        "ORDER BY utc_published").fetchall()
    assert len(rows) == 2
    locked = dict(zip(cols, rows[0]))
    assert (locked["t_level_active"], locked["clock_state"], locked["time_uncertainty_ns"],
            locked["coast_from_tier"]) == ("T4", "locked", u4, None)
    assert dict(zip(cols, rows[1])) == {
        "t_level_active": None, "rtp_to_utc_offset_ns": 0,
        "time_uncertainty_ns": u4 + 14_400_000, "clock_state": "holdover",
        "time_method": A0_COAST_METHOD, "coast_from_tier": "T4",
        "coast_since_utc": since, "coast_elapsed_s": 3600.0, "coast_rate_ppm": 2.0,
        "coast_rate_source": "unmeasured", "coast_rate_learned_utc": None,
        "coast_rate_age_s": None, "coast_u_at_loss_ns": u4,
    }


def test_i3_a_client_applies_the_coast_hf_timestd_publishes(tmp_path):
    """End to end: the file the manager writes during an A0 coast reads as
    usable on the client side, with the coast's U and clock_state."""
    mgr, clock, mono = _coast(tmp_path, a_level="A0")
    mono.t += 3600.0
    mgr.tick()
    snap = AuthorityReader(path=tmp_path / "authority.json", now_fn=clock).read()
    assert snap is not None and snap.coasting and snap.offset_usable
    block = snap.to_timing_authority()
    assert (block["clock_state"], block["time_method"]) == ("holdover", A0_COAST_METHOD)
    assert block["time_uncertainty_ns"] == _u("T4") + 14_400_000
    assert block["coast"]["rate_source"] == "unmeasured"
    # A station that never held a tier publishes nothing a client may apply.
    mgr2 = AuthorityManager(
        t3_admitted=True, probes=[FakeProbe(ProbeResult("T4", False, reason="down"))],
        output_path=tmp_path / "x" / "authority.json", a_level_provider=lambda: "A0",
        upgrade_hysteresis=1, now_fn=clock, mono_fn=Mono())
    mgr2.tick()
    snap2 = AuthorityReader(path=tmp_path / "x" / "authority.json", now_fn=clock).read()
    assert not snap2.offset_usable
