# Archive Seams on the Counter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Within one counter epoch, start each archive chunk exactly `samples_per_chunk` counts after the last, so no received sample gets dropped or padded at a seam, and record the label's drift in the sidecar.

**Architecture:** `BinaryArchiveWriter` keeps a seam anchor (the last chunk's round time and start RTP) for the current counter epoch.  Inside an epoch, chunk membership and chunk starts come from the RTP counter alone.  The label (radiod pair + Offset Judge correction, or a label-plane anchor) places only the epoch's first seam and otherwise travels in the sidecar as `seam_label_offset_ns`.

**Tech Stack:** Python 3.11, numpy, pytest (`uv run pytest -o addopts="" ...`); hamsci-physics for one reader test.

**Spec:** `docs/superpowers/specs/2026-12-22-archive-seams-on-the-counter-design.md` (approved 2026-12-23 with decisions 1-3).

## Global Constraints

- Drift and record: no re-seat inside an epoch; WARNING once the absolute `seam_label_offset_ns` passes `SEAM_DRIFT_WARN_NS = 50_000_000` (50 ms).
- Amended by Michael 2026-12-23 03:19Z: re-seat past 50 ms (counted drop or hole), after the final review showed a free-running sample clock drifts ~86 ms/day per ppm.  The line above records the original decision; the writer now re-seats when the label has moved more than 50 ms against the counter since the epoch's first cut (the seam's `seam_label_offset_ns` minus the first cut's, so a pulse-placed first cut does not count as drift).
- The first seam of an epoch: the round UTC time through the correction in force then (today's arithmetic, `place_boundary` included).
- File names keep the round time; the sidecar doc says the name labels the slot.
- A new epoch starts only where the writer flushes and re-adopts a pair today: a pair step past `_anchor_step_threshold_sec` (radiod restart, wrap re-adoption), `restore_timing_mapping`, writer start.  A sub-threshold pair nudge and a label-plane anchor coming or going start NO new epoch, unless it moves the label past 50 ms.
- `seam_label_offset_ns` = label UTC of the chunk's sample 0 minus `minute_boundary`, integer ns, using the correction in force when the chunk opens.
- Never overwrite a written sample; never drop a sample without counting it (existing invariants).
- Time-channel encoding and the timing path (ring buffer, metrology, chrony feed) stay untouched.

## Review Focus

1. A stream gap longer than a chunk (no packets for 20 min): the next chunk must still start on the counter, k chunks on → Task 1 `test_gap_skipping_whole_chunks_stays_on_the_counter`.
2. The 32-bit counter wrap inside an epoch via `roll_seconds` (no flush): seams stay contiguous → Task 1 `test_seams_stay_on_the_counter_across_the_wrap`.
3. A label-plane anchor appearing mid-epoch: the correction jumps, samples stay contiguous, the jump shows in `seam_label_offset_ns`, WARNING past 50 ms → Task 2 `test_label_anchor_jump_is_recorded_not_reseated`.
4. Labels that step backward or get held (existing hold/release paths): still never overwrite → existing `tests/unit/test_archive_writer_label_faults.py` stays green.
5. A reader that resolves UTC from the sidecar must agree with the new field → Task 1 `test_resolve_buffer_timing_agrees_with_seam_label_offset`.

**Ruling (spec deviation, ledgered):** the spec said a label-plane anchor change "should start a new epoch too" if it does not flush today.  It does not flush (`set_label_anchor_provider`, the provider answers per call).  Re-seating there would cost one drop or hole, which decision 1 ("drift and record") forbids; so it records and warns instead.

---

### Task 1: Seams on the counter in the writer

**Files:**
- Modify: `src/hf_timestd/core/binary_archive_writer.py` (`MinuteBuffer` ~185; `__init__` ~403; `_adopt_pair_locked` flush branch ~1080; `restore_timing_mapping` ~1012; `_start_new_minute` ~1200-1300; `_write_samples_inner` chunk choice ~2240-2275; sidecar metadata ~1689-1740)
- Test: `tests/unit/test_archive_seams_on_the_counter.py` (new); modify `tests/unit/test_archive_writer_label_faults.py::test_mapping_nudge_at_the_seam_conserves_every_sample`

**Interfaces:**
- Produces: `BinaryArchiveWriter._seam_anchor: Optional[tuple[int, int]]` — `(minute_boundary, start_rtp)` of the latest chunk opened in this epoch; `None` = no epoch.  `_reset_seam_epoch() -> None` sets it to `None`.  `_counter_chunk_for(rtp: int) -> Optional[tuple[int, int]]` — `(minute_boundary, start_rtp)` of the chunk holding `rtp` within the epoch, else `None`.  `MinuteBuffer.seam_label_offset_ns: Optional[int]`; sidecar key `'seam_label_offset_ns'`.
- Consumes: the fixture helpers `_writer`, `_drain`, `_ramp`, `_gps_ns`, `_pair` (copy them from `test_archive_writer_label_faults.py` or import them).

- [ ] **Step 1: Write the failing tests** in `tests/unit/test_archive_seams_on_the_counter.py` (SR = 100, `dur=10` → `spc = 1000`; set the correction with `w._label_correction_s = lambda verdict: C[0]` and change `C[0]` before each seam):

```python
def test_judge_steps_keep_seams_contiguous_on_the_counter(tmp_path):
    # correction steps of +71, -87, 0 samples between seams (0.71 s, -0.87 s at SR=100)
    # write one continuous ramp of 4*spc samples from base = 30*SR
    chunks = _drain(w)
    starts = [s["start_rtp_timestamp"] for _, _, s in chunks]
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))
    assert all(s["dropped_before_start"] == 0 and s["hole_samples"] == 0 for _, _, s in chunks)
    assert np.array_equal(np.concatenate([d for _, d, _ in chunks]), _ramp(4 * spc))

def test_seam_label_offset_records_the_steps(tmp_path):
    # same writes; c_k = cumulative correction at chunk k's open, c_0 at the first
    assert [s["seam_label_offset_ns"] for _, _, s in chunks] == [0, 710_000_000, -160_000_000, -160_000_000]

def test_first_seam_uses_the_corrected_time(tmp_path):
    # C[0] = 0.25 s before the first write
    assert chunks[0][2]["seam_label_offset_ns"] == 0

def test_gap_skipping_whole_chunks_stays_on_the_counter(tmp_path):
    # chunk 0 full, then 500 samples starting at base + 2*spc + 300 after a +0.4 s correction step
    assert chunks[-1][2]["start_rtp_timestamp"] == base + 2 * spc
    assert chunks[-1][2]["dropped_before_start"] == 0

def test_seams_stay_on_the_counter_across_the_wrap(tmp_path):
    # _writer(tmp_path, timesnap=2**32 - 3*spc // 2); ramp across the wrap; w.roll_pair(...) per the existing wrap test
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))

def test_pair_step_past_threshold_starts_a_new_epoch(tmp_path):
    # a pair step of +5 s (past _anchor_step_threshold_sec) between chunks
    assert chunks[-1][2]["seam_label_offset_ns"] == 0   # re-placed by the new pair

def test_resolve_buffer_timing_agrees_with_seam_label_offset(tmp_path):
    # the sub-threshold nudge scenario below, no judge
    from hf_timestd.core.buffer_timing import resolve_buffer_timing
    t = resolve_buffer_timing(side, sample_rate=SR)
    assert abs((t.sample0_utc - side["minute_boundary"]) * 1e9 - side["seam_label_offset_ns"]) < 1_000
```

  Change the existing nudge test to the new behaviour: `assert lost == 0`, `assert kept == spc - 100 + 300`, and the second chunk's `seam_label_offset_ns == -3 * 10**9 // SR` (the pair moved the raw mapping 3 samples earlier).

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest -o addopts="" tests/unit/test_archive_seams_on_the_counter.py tests/unit/test_archive_writer_label_faults.py -q`
Expected: the new tests FAIL (drops/holes non-zero, `KeyError: 'seam_label_offset_ns'`); the edited nudge test FAILS with `lost == 3`.

- [ ] **Step 3: Implement**
  - `_start_new_minute`: when `_counter_chunk_for(rtp_timestamp)` answers, open the chunk at its `(minute_boundary, start_rtp)` and skip the reconversion; still call `place_boundary` for the shadow record but do not apply its value.  Otherwise (no epoch) place as today.  Either way set `_seam_anchor = (minute_boundary, start_rtp)` and `buffer.seam_label_offset_ns`.
  - `_counter_chunk_for`: `k = floor(signed_delta(rtp, anchor_rtp) / spc)`; `None` when `k < 0` (a label behind the epoch's latest chunk keeps today's drop-and-count path).
  - `_write_samples_inner`: inside an epoch, roll to a new chunk when the counter says so (`rtp - current.start_rtp >= spc`), not when the label's minute changes.  Outside an epoch, unchanged.
  - Call `_reset_seam_epoch()` in the `_adopt_pair_locked` branch that flushes on a step past threshold, in `restore_timing_mapping`, and nowhere else.
  - Sidecar: add `'seam_label_offset_ns': buffer.seam_label_offset_ns`.

- [ ] **Step 4: Run the tests to verify they pass, then the mutation check**

Run: `uv run pytest -o addopts="" tests/unit/test_archive_seams_on_the_counter.py tests/unit/test_archive_writer_label_faults.py tests/unit/test_archive_batch_labels.py tests/test_archive_boundary_wiring.py -q`
Expected: all PASS.  Then temporarily make `_counter_chunk_for` return `None`: `test_judge_steps_keep_seams_contiguous_on_the_counter` must FAIL; restore.

- [ ] **Step 5: Commit**

```bash
git add src/hf_timestd/core/binary_archive_writer.py tests/unit/test_archive_seams_on_the_counter.py tests/unit/test_archive_writer_label_faults.py
git commit -m "archive: seams follow the counter within an epoch; record seam_label_offset_ns"
```

### Task 2: Drift and lead-hole warnings

**Files:**
- Modify: `src/hf_timestd/core/binary_archive_writer.py` (`_start_new_minute`; flush path where `hole_count` gets read, ~1719)
- Test: `tests/unit/test_archive_seams_on_the_counter.py`

**Interfaces:**
- Consumes: `seam_label_offset_ns`, `_seam_anchor` (Task 1).
- Produces: class constant `SEAM_DRIFT_WARN_NS = 50_000_000`.

- [ ] **Step 1: Write the failing tests** (use `caplog` at WARNING):

```python
def test_drift_past_50_ms_warns_once_per_epoch(tmp_path, caplog):
    # correction steps of +0.06 s then +0.01 s
    assert sum("seam label drift" in r.message for r in caplog.records) == 1

def test_drift_under_50_ms_stays_quiet(tmp_path, caplog):
    assert not any("seam label drift" in r.message for r in caplog.records)

def test_label_anchor_jump_is_recorded_not_reseated(tmp_path, caplog):
    # mid-epoch, install set_label_anchor_provider(...) whose plane sits 0.2 s off (or step the correction by 0.2 s)
    assert all(((b - a) & 0xFFFFFFFF) == spc for a, b in zip(starts, starts[1:]))
    assert chunks[-1][2]["seam_label_offset_ns"] == 200_000_000
    assert any("seam label drift" in r.message for r in caplog.records)

def test_lead_hole_warns(tmp_path, caplog):
    # open a chunk with its first write 40 samples after start_rtp
    assert any("unwritten at the start of chunk" in r.message for r in caplog.records)
```

- [ ] **Step 2: Run to verify they fail** — `uv run pytest -o addopts="" tests/unit/test_archive_seams_on_the_counter.py -q -k "drift or anchor_jump or lead_hole"`; Expected: FAIL (no such messages).
- [ ] **Step 3: Implement** — WARNING `"<channel>: seam label drift <x> ms past 50 ms; chunks stay on the counter, the sidecar records it"` once per epoch (flag reset in `_reset_seam_epoch`); WARNING through `_label_fault_log` naming the lead hole's length: `"<channel>: <n> samples unwritten at the start of chunk <boundary>"`.
- [ ] **Step 4: Run to verify they pass** — same command; Expected: PASS.
- [ ] **Step 5: Commit** — `git commit -m "archive: warn on seam drift past 50 ms and on a chunk's lead hole"`

### Task 3: Documentation and full suite

**Files:**
- Modify: `docs/TECHNICAL_REFERENCE.md` (the raw-buffer sidecar fields), `CHANGELOG.md`, spec status line

- [ ] **Step 1:** In `TECHNICAL_REFERENCE.md`, describe `seam_label_offset_ns` (what it measures, sign, a worked ND number: ±2 ms around the epoch's start) and say the file name labels the ten-minute slot, not the exact first sample; exact UTC comes from `resolve_buffer_timing`.  Add a CHANGELOG entry.  Spec status: "BUILT (branch …)".
- [ ] **Step 2: Full suite** — `uv run pytest -o addopts="" -q tests/ > /tmp/claude-1000/seams-suite.txt 2>&1; tail -3 /tmp/claude-1000/seams-suite.txt`; Expected: 0 failed.
- [ ] **Step 3: Commit** — `git commit -m "docs: seam_label_offset_ns and what a chunk's name labels"`

### Task 4: hamsci-physics GRAPE reader carries the field

**Files:**
- Test: `hamsci-physics/tests/test_raw_reader_seam_offset.py` (new); modify `hamsci-physics/src/hamsci_physics/grape/raw_reader.py` only if the test fails

**Interfaces:**
- Consumes: sidecar key `seam_label_offset_ns` (Task 1).

- [ ] **Step 1: Write the test** `test_read_minute_metadata_carries_seam_label_offset`: build a one-chunk raw_buffer day with a sidecar holding `"seam_label_offset_ns": 1_500_000`; `read_minute` of its second minute returns metadata with that value.  The reader does not shift slices (decision: at GRAPE's 10 Hz a ±2 ms drift falls well inside one output sample).
- [ ] **Step 2: Run it** — `uv run pytest -o addopts="" tests/test_raw_reader_seam_offset.py -q`.  If it PASSES as written, the sidecar already passes through: ledger that and skip Step 3.  If it FAILS, Step 3.
- [ ] **Step 3:** pass the sidecar's `seam_label_offset_ns` into the returned metadata; re-run; Expected: PASS.
- [ ] **Step 4: Commit** (hamsci-physics) — `git commit -m "grape: raw reader carries seam_label_offset_ns"`

After the plan: B4 bench 24 h, then ND (ledger `archive-seam-label-move`): `dropped_before_start` and seam lead holes read zero; `resolve_buffer_timing`'s sample-0 times step by 600 s plus the recorded drift.  Release with v3.101.
