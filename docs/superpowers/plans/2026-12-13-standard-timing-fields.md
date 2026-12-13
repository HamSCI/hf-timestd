# Standard Timing Fields Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** hf-timestd's `authority.json` publishes the nine standard timing fields beside its T/A labels, one hamsci-dsp function derives them, and the sigmond heartbeat carries the expanded uncertainty U to the board, all in v3.97.

**Architecture:** A pure function `hamsci_dsp.timing.standard_timing(...)` holds the spec's mapping tables and the GUM arithmetic in one place.  hf-timestd's `AuthorityManager._write_state` gathers the inputs the snapshot alone lacks (the T4 reference, the T6 chain-delay record, the A-level provenance, the T1 coast) and merges the function's dict into the payload as additive v1 keys.  hamsci-dsp's `AuthorityReader` reads them back; sigmond's heartbeat passes them through and the timing label gains U.

**Tech Stack:** Python 3.11+, pytest; repos hamsci-dsp, hf-timestd, sigmond (all on `main`).

**Spec:** `docs/superpowers/specs/2026-12-13-standard-timing-fields-design.md` (this repo; approved by Michael 2026-12-13).

## Global Constraints

- Nothing is removed or renamed: T-levels, A-levels, `sigma_ns`, schema `"v1"` all stay.  Every new key is additive; a producer or reader without them behaves as before.
- Field names and values exactly as the spec's table: `time_uncertainty_ns`, `time_coverage_factor` (always `2`), `time_source` ∈ {`GNSS`, `TERRESTRIAL_RADIO`, `NTP`, `INTERNAL_OSCILLATOR`, `OTHER`}, `clock_state` ∈ {`locked`, `holdover`, `free-run`}, `time_method` (the `hamsci:` terms below), `frequency_source` ∈ {`GNSS`, `INTERNAL_OSCILLATOR`}, `frequency_provenance` ∈ {`observed`, `attested`, `assumed`}, `time_floor_source` ∈ {`chain-delay`, `placeholder`, `method`}, `traceability_ref` (null until option D).
- Method terms: `hamsci:injected-pulse-calibration` (T6), `hamsci:host-pps` (T5), `hamsci:ptp-lan` / `hamsci:ntp-lan-stratum1` (T4), `hamsci:broadcast-time-signal` (T3), `hamsci:ntp-internet` (T2), `hamsci:none` (T0).
- Type B floors u_B (standard uncertainty): T5 500 000 ns, T4 1 000 000 ns, T3 1 000 000 ns, T2 25 000 000 ns.  T6: sqrt(u_chain² + u_bias²) with u_bias = 150 / sqrt(3) ns (≈ 86.6 ns) and u_chain = the chain-delay record's `sigma_ns`, else the placeholder 5 ns.
- u_c = sqrt(u_A² + u_B²), u_A = `sigma_ns`; U = 2 · u_c, published as an integer ns (round half up).  No adjudicated tier → `time_uncertainty_ns` null, never a number.
- `authority.json` must never fail to publish because of these fields: any error deriving them omits them for that tick and logs at debug, like the other additive blocks.
- v3.97 scope only: arrival rows (wd30 schema, with Rob), PSWS uploads and `to_timing_authority()`'s record block do not change.

## Rulings made while planning (Michael may overturn)

- **Keyword inputs, not `standard_timing(snapshot)`.**  The spec wrote the function over a snapshot, but the snapshot lacks the T4 reference, the chain-delay sigma and the coast; the function takes those as keywords.  Cost if wrong: one adapter.
- **PTP detection.**  T4 counts as PTP when chrony's selected reference ID (the T4 probe's `detail["reference_id"]`) starts with `PHC` or contains `PTP`, i.e. a PHC refclock; anything else on T4 is `hamsci:ntp-lan-stratum1`.  Cost if wrong: a PTP station reads as NTP until its refclock is named.
- **T1 (holdover).**  `time_source`, `time_method` and the floor come from the last tier the manager held above T1 (T2–T6) in this process; u_B grows linearly as floor + rate × coast time, the rate being hf-timestd's `t6_holdover.unmeasured_rate_sigma_ppm(a_level)` (A1 0.01 ppm, A0 2 ppm, that module's stand-ins).  T1 with no known origin (e.g. started in T1): `time_source = "OTHER"`, `time_method` null, `time_uncertainty_ns` null.
- **`sigma_ns` null with a tier.**  u_A counts as 0, so U is the floor alone.
- **The record block stays.**  `to_timing_authority()` keeps its keys in v3.97; data records gain the fields with migration step 3.

## Review Focus

1. A tier with `sigma_ns` null: U = 2 · floor, not null and not a crash (Task 1 test).
2. The chain-delay record missing, unreadable or malformed: T6 uses the placeholder and says `placeholder`; authority.json still publishes (Task 2 test).
3. T1 reached with no earlier tier in this process: `OTHER`, null method, null U (Task 1 and Task 2 tests).
4. An A-level that is neither `A1` nor `A0` (None, `"unknown"`): `frequency_source` null; a provenance outside the three words: null (Task 1 test).
5. An older authority.json without the fields: `AuthoritySnapshot.standard` is None and the heartbeat label reads exactly as today (Task 1 and Task 3 tests).

---

### Task 1: hamsci-dsp `standard_timing()` and the reader

**Files:**
- Modify: `hamsci-dsp/src/hamsci_dsp/timing.py`
- Modify: `hamsci-dsp/pyproject.toml` (version 0.16.1 → 0.17.0), `hamsci-dsp/CHANGELOG.md` if present
- Test: `hamsci-dsp/tests/test_standard_timing.py` (new), `hamsci-dsp/tests/test_timing.py`

**Interfaces:**
- Produces:
  - `STANDARD_TIMING_KEYS: tuple[str, ...]` — the nine field names, in the spec's table order.
  - `standard_timing(*, t_level: Optional[str], a_level: Optional[str], a_level_provenance: Optional[str], sigma_ns: Optional[float], t4_ptp: bool = False, chain_delay_sigma_ns: Optional[float] = None, coasting_from: Optional[str] = None, coast_s: float = 0.0, holdover_rate_ppm: float = 0.0, traceability_ref: Optional[str] = None) -> dict` — always returns all nine keys.
  - `AuthoritySnapshot.standard: Optional[dict] = None` — the nine keys as read, or None when the file carries no `time_coverage_factor`.

- [ ] **Step 1: Write the failing tests** in `tests/test_standard_timing.py`, one per T-level row plus the Review Focus cases:

```python
import math
from hamsci_dsp.timing import standard_timing, STANDARD_TIMING_KEYS

def st(**kw):
    base = dict(t_level="T6", a_level="A1", a_level_provenance="observed", sigma_ns=40)
    base.update(kw)
    return standard_timing(**base)

def test_every_key_always_present():
    assert set(st(t_level=None)) == set(STANDARD_TIMING_KEYS) and len(STANDARD_TIMING_KEYS) == 9

def test_t6_with_chain_delay_record():
    d = st(chain_delay_sigma_ns=12.0)
    ub = math.sqrt(12.0**2 + (150 / math.sqrt(3))**2)
    assert d["time_uncertainty_ns"] == round(2 * math.sqrt(40**2 + ub**2))
    assert (d["time_source"], d["clock_state"], d["time_method"], d["time_floor_source"]) == \
        ("GNSS", "locked", "hamsci:injected-pulse-calibration", "chain-delay")
    assert d["time_coverage_factor"] == 2

def test_t6_without_record_uses_placeholder():
    d = st(chain_delay_sigma_ns=None)
    ub = math.sqrt(5.0**2 + (150 / math.sqrt(3))**2)
    assert d["time_floor_source"] == "placeholder"
    assert d["time_uncertainty_ns"] == round(2 * math.sqrt(40**2 + ub**2))

def test_t5_t4_t3_t2_t0_rows():
    assert (st(t_level="T5", sigma_ns=0)["time_uncertainty_ns"], st(t_level="T5")["time_method"]) == (1_000_000, "hamsci:host-pps")
    t4 = st(t_level="T4", sigma_ns=0)
    assert (t4["time_source"], t4["time_method"], t4["time_uncertainty_ns"]) == ("GNSS", "hamsci:ntp-lan-stratum1", 2_000_000)
    assert st(t_level="T4", t4_ptp=True)["time_method"] == "hamsci:ptp-lan"
    t3 = st(t_level="T3", sigma_ns=0)
    assert (t3["time_source"], t3["time_method"], t3["time_uncertainty_ns"]) == ("TERRESTRIAL_RADIO", "hamsci:broadcast-time-signal", 2_000_000)
    t2 = st(t_level="T2", sigma_ns=0)
    assert (t2["time_source"], t2["time_method"], t2["time_uncertainty_ns"]) == ("NTP", "hamsci:ntp-internet", 50_000_000)
    t0 = st(t_level="T0")
    assert (t0["time_source"], t0["clock_state"], t0["time_method"], t0["time_uncertainty_ns"], t0["time_floor_source"]) == \
        ("INTERNAL_OSCILLATOR", "free-run", "hamsci:none", None, None)
    assert all(st(t_level=t)["time_floor_source"] == "method" for t in ("T5", "T4", "T3", "T2"))

def test_t1_coasts_on_its_origin_and_grows():
    d = st(t_level="T1", sigma_ns=0, coasting_from="T4", coast_s=100.0, holdover_rate_ppm=2.0)
    assert (d["time_source"], d["clock_state"], d["time_method"], d["time_floor_source"]) == \
        ("GNSS", "holdover", "hamsci:ntp-lan-stratum1", "method")
    assert d["time_uncertainty_ns"] == round(2 * (1_000_000 + 2.0e-6 * 100.0 * 1e9))

def test_t1_with_no_origin_claims_nothing():
    d = st(t_level="T1", coasting_from=None)
    assert (d["time_source"], d["clock_state"], d["time_method"], d["time_uncertainty_ns"]) == ("OTHER", "holdover", None, None)

def test_no_tier_publishes_null_uncertainty():
    d = st(t_level=None)
    assert d["time_uncertainty_ns"] is None and d["time_source"] is None and d["clock_state"] is None

def test_sigma_null_with_a_tier_uses_the_floor_alone():
    assert st(t_level="T2", sigma_ns=None)["time_uncertainty_ns"] == 50_000_000

def test_frequency_fields():
    assert st(a_level="A1")["frequency_source"] == "GNSS"
    assert st(a_level="A0")["frequency_source"] == "INTERNAL_OSCILLATOR"
    assert st(a_level="unknown")["frequency_source"] is None and st(a_level=None)["frequency_source"] is None
    assert st(a_level_provenance="attested")["frequency_provenance"] == "attested"
    assert st(a_level_provenance="guessed")["frequency_provenance"] is None

def test_traceability_ref_passes_through():
    assert st()["traceability_ref"] is None and st(traceability_ref="sf:AC0G-B4")["traceability_ref"] == "sf:AC0G-B4"
```

In `tests/test_timing.py`, add: an authority.json carrying the nine keys reads back with `snap.standard == {those nine}`; one without `time_coverage_factor` reads back with `snap.standard is None` and every other field as before.

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q tests/test_standard_timing.py tests/test_timing.py`
Expected: FAIL — `ImportError: cannot import name 'standard_timing'`.

- [ ] **Step 3: Implement** `STANDARD_TIMING_KEYS`, `standard_timing(...)` and `AuthoritySnapshot.standard` in `src/hamsci_dsp/timing.py`.  Keep the two spec tables as module dicts (`_TIER_SOURCE`, `_TIER_METHOD`, `_TIER_FLOOR_NS`); T1 resolves source/method/floor through `coasting_from` and adds `holdover_rate_ppm · 1e-6 · coast_s · 1e9` to the floor.  `AuthorityReader.read` fills `standard` with `{k: data.get(k) for k in STANDARD_TIMING_KEYS}` when `"time_coverage_factor" in data`.  Bump the version to 0.17.0.

- [ ] **Step 4: Run the suite**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/hamsci_dsp/timing.py tests/test_standard_timing.py tests/test_timing.py pyproject.toml
git commit -m "timing: standard_timing(), the nine standard fields beside the T/A labels; the reader keeps them"
```

---

### Task 2: hf-timestd publishes the fields in authority.json

**Files:**
- Modify: `hf-timestd/src/hf_timestd/core/authority_manager.py` (constructor, tick, `_write_state` at ~1409)
- Modify: `hf-timestd/src/hf_timestd/core/authority_runner.py` (wiring at ~280 and ~528)
- Modify: `hf-timestd/pyproject.toml` (`hamsci-dsp>=0.17.0`)
- Test: `hf-timestd/tests/test_authority_standard_fields.py` (new)

**Interfaces:**
- Consumes: `hamsci_dsp.timing.standard_timing`, `STANDARD_TIMING_KEYS` (Task 1); `ChainDelayStore(path).record` → `Optional[ChainDelayRecord]` with `.sigma_ns`; `t6_holdover.unmeasured_rate_sigma_ppm(a_level) -> float`.
- Produces: `AuthorityManager(..., a_level_provenance_provider: Optional[Callable[[], str]] = None, chain_delay_store: Optional[ChainDelayStore] = None)`; authority.json gains the nine keys on every tick.

- [ ] **Step 1: Write the failing tests**, building an `AuthorityManager` the way the existing authority-manager tests do (fake probes, `tmp_path` output), reading the written JSON:

```python
def test_t6_tick_publishes_chain_delay_floor(tmp_path): ...
    # chain_delay_store whose record has sigma_ns=12.0; active T6, sigma_ns 40
    # -> data["time_floor_source"] == "chain-delay"; data["time_uncertainty_ns"] equals
    #    standard_timing(t_level="T6", ..., chain_delay_sigma_ns=12.0)["time_uncertainty_ns"]
def test_unreadable_chain_delay_record_falls_back_and_still_publishes(tmp_path): ...
    # store path holds "not json" -> data["time_floor_source"] == "placeholder"; utc_published present
def test_t4_on_a_phc_refclock_reads_ptp(tmp_path): ...
    # T4 probe result detail {"reference_id": "PHC0", "stratum": 1} -> "hamsci:ptp-lan";
    # detail {"reference_id": "C0A800CB (192.168.0.203)"} -> "hamsci:ntp-lan-stratum1"
def test_t1_after_t4_names_t4_and_grows(tmp_path): ...
    # tick 1 active T4, tick 2 active T1 with the clock advanced 100 s
    # -> time_method "hamsci:ntp-lan-stratum1", clock_state "holdover", U larger than tick 1's floor
def test_t1_first_tick_claims_nothing(tmp_path): ...
    # first tick active T1 -> time_source "OTHER", time_uncertainty_ns None
def test_provenance_provider_and_default(tmp_path): ...
    # provider returning "attested" -> "attested"; no provider -> "assumed"
def test_a_raising_derivation_omits_the_fields_not_the_file(tmp_path, monkeypatch): ...
    # monkeypatch standard_timing to raise -> file written, none of STANDARD_TIMING_KEYS in it
```

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q --override-ini="addopts=" tests/test_authority_standard_fields.py`
Expected: FAIL — the keys are absent.

- [ ] **Step 3: Implement.**  In the tick, before `_build_state`: record `self._t4_ptp` from `results.get("T4")`'s `detail["reference_id"]` (PTP rule in the rulings above); when `active` is one of T2–T6 set `self._last_good_tier = active` and `self._last_good_utc = self.now_fn()`.  In `_write_state`, after the existing additive blocks, inside its own `try/except Exception` that logs at debug: read `chain_delay_store.record` (any exception → None), compute `coast_s` from `_last_good_utc` when `t_level_active == "T1"`, and `payload.update(standard_timing(...))` with `holdover_rate_ppm=unmeasured_rate_sigma_ppm(state.a_level)` and the provenance from the provider (`"assumed"` when none).  In `authority_runner`, pass `a_level_provenance_provider` = `lambda: "observed"` when `gpsdo_probe` is used, else the provenance from `cli.resolve_a_level(cfg)` (import inside the function if a module-level import would cycle), and `chain_delay_store=ChainDelayStore(<the path cli.py:1003 resolves>)`.  Raise the hamsci-dsp floor to `>=0.17.0`.

- [ ] **Step 4: Run the suite**

Run: `.venv/bin/python -m pytest -q --override-ini="addopts=" -p no:cacheprovider`
Expected: all pass (the suite stood at 5689 passed on 2026-12-13).

- [ ] **Step 5: Commit**

```bash
git add src/hf_timestd/core/authority_manager.py src/hf_timestd/core/authority_runner.py pyproject.toml tests/test_authority_standard_fields.py
git commit -m "authority: publish the standard timing fields beside the T/A labels (additive v1)"
```

---

### Task 3: sigmond heartbeat carries U to the board

**Files:**
- Modify: `sigmond/lib/sigmond/heartbeat.py` (`_map_timing` ~346, `_levels_text` ~403)
- Check: `sigmond/server/heartbeat/fleetboard.py` timing-label regex
- Test: `sigmond/tests/test_heartbeat.py` (or the file that holds `_levels_text` tests)

**Interfaces:**
- Consumes: the authority.json keys from Task 2 (read as plain JSON; sigmond does not import hamsci-dsp here).
- Produces: timing block `data` gains `time_uncertainty_ns`, `time_source`, `clock_state`, `time_method`, `frequency_provenance`; `_levels_text` appends ` · U <value>` when `time_uncertainty_ns` is a number.

- [ ] **Step 1: Write the failing tests**

```python
def test_levels_text_shows_u():
    assert _levels_text({"tier": "T6", "a_level": "A1", "time_uncertainty_ns": 180}).endswith("· U 180 ns")
    assert _levels_text({"tier": "T4", "a_level": "A1", "time_uncertainty_ns": 2_000_000}).endswith("· U 2 ms")
    assert _levels_text({"tier": "T5", "a_level": "A1", "time_uncertainty_ns": 1_500}).endswith("· U 1.5 µs")

def test_levels_text_without_u_is_unchanged():
    d = {"tier": "T6", "a_level": "A1"}
    assert "U " not in _levels_text(d)       # and equals today's text for the same input

def test_map_timing_passes_the_fields_through():
    # raw authority dict with the nine keys -> block data carries the five named above
```

Plus: the fleetboard test that parses the timing label still extracts tier and A-level from a reason carrying ` · U 180 ns`.

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_heartbeat.py -k "levels_text or map_timing"`
Expected: FAIL on the U assertions.

- [ ] **Step 3: Implement** the pass-through and the U suffix: below 1 000 ns print integer `ns`; below 1 000 000 print `µs` with at most one decimal, trailing `.0` dropped; else `ms` the same way.  Adjust the fleetboard regex only if its test fails.

- [ ] **Step 4: Run the suite**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider`
Expected: all pass, except the known order-dependent `test_sink_site_form.py::LeverTests::test_raising_restarts_nothing`, which passes in the full run and fails alone (ledger v397-version).

- [ ] **Step 5: Commit**

```bash
git add lib/sigmond/heartbeat.py tests/ server/heartbeat/fleetboard.py
git commit -m "heartbeat: the timing block carries the standard fields; the label shows U"
```

---

## After the tasks (release ladder, not implementation)

hamsci-dsp tag `v0.17.0` (publishes to PyPI) before hf-timestd's floor matters on a station; then the v3.97 candidate list picks up all three repos' heads.
