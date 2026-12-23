# Archive seams on the counter, not on the estimate

**Date:** 2026-12-22
**Status:** APPROVED by Michael 2026-12-23 ("Approve with my leanings"), for v3.101.  BUILT (branch archive-seams), awaiting bench.
**Decisions:** (1) drift and record, WARNING past a 50 ms bound, no re-seat, amended by Michael 2026-12-23 03:19Z: re-seat past 50 ms (counted drop or hole), after the final review showed a free-running sample clock drifts ~86 ms/day per ppm; (2) the first seam of an epoch by the corrected time; (3) files keep their round-time names, and the sidecar schema doc says the name labels the slot.
**Ledger:** `archive-seam-label-move`
**Companion:** `docs/design/ARCHIVE_BOUNDARY_ON_THE_EDGE.md` (2026-09-22), which
asks where an epoch's first cut should fall.  This design asks where every
later cut falls, and answers: on the sample counter.

---

## 1. What goes wrong today

The core recorder stores each channel's I/Q in ten-minute chunks.  To start a
chunk, `binary_archive_writer.py` (`_start_new_minute`, ~line 1219) takes the
chunk's round UTC time, subtracts a correction, and converts the result to a
sample number through radiod's anchor, the pair of numbers (`GPS_TIME`,
`RTP_TIMESNAP`) that ties radiod's sample counter to a clock.

On a station with no hardware timing anchor, the correction comes from the
Offset Judge.  The Judge re-estimates radiod's clock offset every minute, and
its estimate wanders by milliseconds.  So each new chunk starts a little
earlier or later than the last one ended.

A batch of samples that straddles the seam carries its tail into the next
chunk, at exactly the sample where the old chunk ended.  Then:

- If the correction moved forward, the new chunk starts past that tail, and
  the writer throws the overlap away.  It logs "N samples labelled before
  chunk X's start; dropped" and counts them in `dropped_before_start`.
- If the correction moved back, the new chunk starts before the tail, and its
  first samples stay empty.  The sidecar counts them in `hole_samples`.  No
  warning appears, so the journal shows only half the effect.

AC0G-ND, channel SHARED_10000 at 24 kHz, 2026-12-22 03:20-07:10Z, 24 seams:

| seam (UTC) | start moved by | dropped | hole |
|---|---|---|---|
| 03:50 | +71 samples | 71 | 0 |
| 04:00 | -28 | 0 | 28 |
| 06:00 | -87 | 0 | 87 |
| 06:10 | +80 | 80 | 0 |

radiod's anchor pair stayed exactly the same for all four hours.  Only the
Judge's correction moved: measured against radiod's anchor, the chunk starts
wandered between 12.3 and 16.5 ms.  The moves average to zero, so over a day
the drops and the holes roughly balance, and every seam still loses or pads
a few milliseconds.  Rob's survey (bus `20261222T174557Z`) found the same
warning 207-438 times a day on KPH1, KPH2, KJ6MKI and AI6VN-1, at 1-24 samples
each.  A radiod restart makes it worse while the Judge settles: 417 samples
(17 ms) at ND's 22:30Z seam on 12-21.

We keep no tolerable loss level.  These samples arrived intact; the writer
discards them for bookkeeping.

## 2. Why the placement need not move

Two different things meet at the seam:

- **The ruler.**  radiod's sample counter advances one count per sample, with
  no gaps and no noise.  Within one counter epoch, the sample that follows the
  last sample of chunk N lies exactly `samples_per_chunk` counts after chunk
  N's first sample.
- **The label.**  The UTC time we attach to a sample: radiod's anchor plus the
  Judge's correction (or, where one exists, a label-plane anchor such as T6).
  The label improves and wanders as the estimate does.

Today the writer lets the label decide where the ruler gets cut.  The fix
turns that round: the ruler decides where to cut, and the label only
describes the cut.  `MEASUREMENT_MODEL.md` already sets this order (one
measurand, one ruler, one registration), and so does our standing rule for
timing faults: expose them, never correct them.

## 3. The design

1. **The first seam of a counter epoch** gets placed as today: the round UTC
   time, through the anchor and the correction that hold at that moment.  (If
   `ARCHIVE_BOUNDARY_ON_THE_EDGE` ships, the pulse places it instead.  The two
   designs compose: that one picks the first cut, this one keeps every later
   cut on the counter.)
2. **Every later seam in the same epoch** starts exactly `samples_per_chunk`
   counts after the previous chunk's start, whatever the correction now says.
   The writer computes the seam from the counter alone and never reconverts a
   UTC time.
3. **The label still travels with every chunk.**  The sidecar keeps the radiod
   pair and the `timing` block with the Judge's `offset_ns`, as now.
   `buffer_timing.resolve_buffer_timing` already computes each chunk's sample-0
   UTC from `start_rtp_timestamp`, the pair and `offset_ns`, so it reports where
   the chunk really starts, now a few ms off the round time.
4. **The sidecar records the drift** in a new field, `seam_label_offset_ns`:
   the label time of sample 0 minus the chunk's nominal round time.  On ND that
   would read between about -2 and +2 ms around the epoch's start value.  A
   reader that wants exact UTC uses it, or `resolve_buffer_timing`, and a
   reader that slices by nominal minute can tell how far off its slice lies.
5. **A new counter epoch starts** only where the writer already flushes and
   re-anchors today: a radiod restart, a pair step past
   `_anchor_step_threshold_sec` and an anchor restore.  Each of those places
   its first seam by rule 1.  The 32-bit counter wrap every 49.7 h keeps
   today's handling.  Not yet checked: whether a label-plane anchor coming or
   going flushes today; if not, it should start a new epoch too.
6. **The drop and hole counters stay**, and from this cause they should read
   zero.  Any drop or hole that still appears then points at a real fault
   (a backward counter jump, a lost batch), not at estimate noise.  The
   WARNING for holes at the start of a chunk becomes worth adding, because it
   would no longer fire every other seam.

## 4. What changes for readers

- **`resolve_buffer_timing` and everything built on it:** nothing changes.
  It already reads the true start from the sidecar.
- **hamsci-physics GRAPE (`grape/raw_reader.py`)** finds a minute by its
  nominal offset inside the chunk.  After this change each slice can sit a
  few ms off the round minute: on ND about the Judge's wander, ±2 ms.  For a
  10 Hz Doppler product that matters little, but the reader should read
  `seam_label_offset_ns` and either shift by it or record it.  Rob's side
  owns nothing here; hamsci-physics needs one small change in the same release.
- **Metrology** reads the live ring buffer, not the archive, so the change
  does not touch the timing path.

## 5. Open questions for Michael

1. **Drift without bound?**  Within one epoch (up to radiod's uptime, weeks),
   the chunk starts follow the counter while the Judge's correction may walk
   further than ND's ±2 ms, say after a host-clock excursion.  Options: (a) let
   it drift and record it, since the label stays exact; (b) re-seat at a seam
   once `|seam_label_offset_ns|` passes a bound (say 50 ms), which costs one
   recorded drop or hole at that seam.  I lean to (a), with a WARNING past
   the bound.  **Decided:** (a), then (1) amended by Michael 2026-12-23 03:19Z: re-seat past 50 ms (counted drop or hole), after the final review showed a free-running sample clock drifts ~86 ms/day per ppm.  So the writer now takes (b).  It measures the label's movement
   against the counter since the epoch's first cut (the seam's
   `seam_label_offset_ns` minus the first cut's), so a first cut placed on
   the pulse does not count as drift.
2. **First seam by the raw pair or by the corrected time?**  Using the raw
   pair takes the estimate out of placement entirely: every chunk then starts
   off the round time by the whole Judge offset (about 15 ms on ND), constant
   and recorded.  Using the corrected time keeps files near round UTC.  I lean
   to the corrected time.
3. **File names.**  Chunks keep their round-time names (`1797891600.bin.zst`).
   The name then labels the slot, not the exact first sample.  Do you want
   that said in the sidecar schema doc, or a different name?

## 6. How we would test it

- Unit tests on the writer: a correction that steps +71, -87 and 0 samples
  between seams leaves the chunks contiguous on the counter, with
  `dropped_before_start = 0`, `hole_samples = 0`, and `seam_label_offset_ns`
  equal to the step.  Mutation check: restore today's reconversion and the
  tests must fail.
- A radiod restart, a pair step and the counter wrap each still start a new
  epoch or wrap cleanly (existing tests, kept green).
- Bench: 24 h on B4, then ND.  Pass: `dropped_before_start` and seam holes read
  zero, and `resolve_buffer_timing`'s sample-0 times step by exactly 600 s plus
  the recorded drift.

## 7. What it costs

- hf-timestd: the seam rule in `_start_new_minute` and the straddling-batch
  path, one sidecar field, tests.  Small.
- hamsci-physics: `raw_reader.py` reads the new field.  Small.
- Gain: no received sample dropped or padded at a seam, on every station; the
  journal's drop warnings then mean real faults.
