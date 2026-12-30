# WWVB integration: closing the daytime/nighttime coverage gap

**Status (2026-12-28):** The recorder receives, decodes and logs WWVB.
Six hours of reception at two stations, measured against GPS, back the
decoder (§8).  No timing answer uses WWVB yet.  It is on trial beside T3: the
recorder works out T3 with and without it, and keeps both (§12).

**Companion documents:**
- `METROLOGY.md` §4.5–§4.6 — timing-authority hierarchy and why
  WWVB joins the Fusion source pool (T3) rather than becoming a
  new substrate above it.
- `BPSK-PPS-DETECTION-METHODS.md` — sibling living record for T6,
  whose stream-isolation pattern WWVB's eventual in-process
  consumer borrows from.
- The NIST spec PDF in
  `docs/reference/NIST-Enhanced-WWVB-Broadcast-Format-1_01-2013-11-06.pdf`
  (John Lowe, "Enhanced WWVB Broadcast Format", Rev 1.01,
  2013-11-06) — the authoritative protocol reference for the PM
  time code added in 2012.

---

## 1. Why we did this

CHU (Canadian Time Signal Broadcast, 3.33 / 7.85 / 14.67 MHz,
operated by NRC) goes off-air in **June 2026**.  In hf-timestd's
metrology layer CHU is one of four primary HF time-standard sources
(alongside WWV / WWVH / BPM); losing it drops F2-band coverage by
one source at every receive site.

The four current sources are all HF — they propagate well during
the day via sky-wave hops off the F-layer, but coverage at any
single site is uneven depending on hop geometry, frequency vs MUF,
and other propagation conditions.  Adding **WWVB at 60 kHz** (NIST,
Fort Collins, CO) is asymmetric in a useful way:

- **HF sources** (WWV, WWVH, BPM): good daytime + low-band sky-wave
  reception, intermittent and frequency-dependent at night.
- **WWVB**: a 70 kW LF carrier; **groundwave + skywave both
  contribute, dominantly at night** when the D-layer dissolves and
  stops absorbing.  At a continental US receiver, WWVB is typically
  >20 dB stronger at 02:00 local than at 14:00 local.

The Fusion combiner (multi-broadcast Kalman + WLS) is happiest with
≥ 3 sources at all times.  WWVB's nighttime peak fills exactly the
hole that HF sky-wave leaves around local midnight, and HF fills
WWVB's daytime D-layer dropout.  Together they make CHU's loss
operationally invisible.

**Side benefit:** the live tap (§7) records the AC0G WWVB SNR over
time, which is itself useful reception-science data — characterizing
when LF reception is usable at this site with this antenna chain.

---

## 2. Architecture: where WWVB sits

### Authority hierarchy

The timing-authority invariant (see `METROLOGY.md` §4.5) puts the
chrony feed on whichever tier is healthiest at any given moment:

```
T6  in-shack BPSK PPS (45.375 MHz)        — direct chrony SHM push
T3  Fusion (HF metrology combiner)        ← WWVB joins HERE
T4  chronyc tracking (LAN peers)          — bootstrap only
```

**WWVB does NOT become a new substrate.**  T6 sits *above* Fusion
when GPS+PPS + the in-shack BPSK injector are healthy; when either
fails, the authority drops to T3 — the Fusion product that combines
L2 `broadcast_measurements` rows from the per-station HF metrology
workers.  WWVB extends T3's source pool from `{WWV, WWVH, BPM}`
to `{WWV, WWVH, BPM, WWVB}` (with CHU dropping out in June).

### Service / process shape

WWVB's plumbing is a **hybrid** of the two existing patterns:

| | T6 (in-shack BPSK PPS) | 9 HF metrology channels | **WWVB (new)** |
|---|---|---|---|
| radiod provisioning | `control.ensure_channel(...)` | `control.ensure_channel(...)` | same |
| Stream consumer | dedicated `RadiodStream` + own UDP socket + own reader thread | shared `MultiStream` socket; archive writer + ring buffer | **dedicated `RadiodStream`** (no archive, no ring) |
| Processing | in-process inside core-recorder; `_t6_on_samples` callback feeds `BpskPpsCalibratorMF` | separate `timestd-metrology@<channel>.service` worker per channel reads from ring | **in-process inside core-recorder** (TBD); future `_wwvb_on_samples` calls `wwvb_demod.decode_iq` |
| Output | direct chrony SHM push | L2 `broadcast_measurements` SQLite rows; Fusion combiner reads | **L2 `broadcast_measurements` rows** (Fusion source pool) |
| Archive | none | yes (zstd .bin chunks) | **none** (`archive=false`) |

Why hybrid?  WWVB is the cheap-CPU, single-channel, dedicated-DSP
case — like T6.  Spawning a separate process just to read a ring
buffer to feed one decoder would be silly.  But WWVB's *output*
belongs in the Fusion pool, not the authority feed, so the
metrology workers' L2 schema is the right consumer interface.

---

## 3. Layer 1 — radiod channel (DONE)

A single config-level edit added the channel.  In
`/etc/hf-timestd/timestd-config.toml`:

```toml
[recorder.channel_group.timestd]
preset = "iq"
sample_rate = 24000
agc = 0
gain = 0
encoding = "F32"
archive = true
...
[[recorder.channel_group.timestd.channels]]
frequency_hz = 60000
description = "WWVB_60"
archive = false               # ← per-channel override
```

After `systemctl restart timestd-core-recorder.service`, the
`auto_create_channels=true` setting in `[ka9q]` causes radiod to
provision SSRC 104063118 on multicast `239.78.93.2:5004`.  The
recorder receives the RTP stream into its in-memory ring but
writes nothing to disk (`archive=false`).

By design, no `timestd-metrology@WWVB_60.service` is spawned —
`install.sh`'s `METROLOGY_CHANNELS` array is hardcoded to the 9
HF channels.  WWVB doesn't get a worker process; its decoder is
the eventual in-process consumer.

**Verification (post-edit):**
- `/dev/shm/timestd/raw_buffer/WWVB_60/` directory is **not**
  populated (confirming `archive=false`).
- `control bee1-status.local` shows the channel alive: SSRC
  104063118, IQ 24 kHz, output 239.78.93.2:5004, SNR varies
  diurnally (daytime: −2.4 dB; nighttime: TBD).

---

## 4. Layer 2 — protocol decoder (DONE)

`src/hf_timestd/core/wwvb_protocol.py` (~360 lines).

Pure Python, no DSP, no I/O.  Input: 60-bit frame as a sequence of
{0, 1} ints in transmission order.  Output: a `WwvbTimeFrame`
dataclass with decoded UTC, DST state, leap-second notice, and
parity error flags.

### What's implemented

- **Sync words** (NIST §4.2, Table 3): `SYNC_T_BITS` (time frames)
  and `SYNC_M_BITS` (message frames).  These are literal 13-bit
  constants.
- **26-bit minute counter** (NIST §4.3): counts minutes elapsed
  since 2000-01-01 00:00 UTC, wraps every ~127 years.
  `minute_counter(datetime)` and `from_minute_counter(int)` are
  the conversion helpers.
- **Hamming(31,26) parity + error correction** (NIST §4.3, 5
  explicit parity equations).  `hamming_parity()` computes the
  parity bits; `hamming_decode()` returns `(corrected_time_word,
  errors_detected)` where `errors_detected` is 0 (clean), 1
  (single-bit error corrected), or 2 (multi-bit error detected).
- **Frame bit allocation** (NIST §4, Table 1): the 60-bit PM
  frame includes sync_T at positions 0–12, the 31-bit Hamming
  codeword scattered across positions 13–18, 20–28, 30–38, 40–46,
  the repeated time[0] LSB at position 19 (NIST §4.3), reserved
  bits at 29 and 39, DST/leap-second code at 47/48/50–52,
  notice bit at 49, DST-next code at 53–58, and a literal 0 at 59.
- **DST state decode** (NIST §4.4, Table 5): one of
  `NOT_IN_EFFECT`, `STARTING_TODAY`, `IN_EFFECT`, `ENDING_TODAY`.
- **Leap-second notice** (NIST §4.4, Table 6): `NONE`, `NEGATIVE`,
  `POSITIVE`.
- **DST-next advance** (NIST §4.6, Table 8): raw 6-bit code passed
  through — full table-8 interpretation is left to the consumer
  (most operational consumers only need to know "is there a
  transition coming and when").
- **`sync_score()` correlation helper** for the upstream framing
  layer.

### What's NOT implemented (and why)

- **NIST §7 extended (6-minute) symbols** — 124 PRBS sequences
  derived from a 7-stage LFSR with `g(x) = x⁷ + x⁶ + x⁵ + x² + 1`.
  These broadcast every half-hour at XX:10 and XX:40 UTC with
  ~10× link-budget gain (360-bit sequence vs 60-bit frame) and
  would let us decode at much lower SNR.  Deferred: the PDF
  text-extraction dropped bits from the spec's reference Sequence
  #1 / #2 listings, so we don't have a clean validation source
  for the LFSR convention.  Implement when a clean source is
  available.
- **NIST §5 message frames** (`SYNC_M`, 42-bit payload).  Carries
  emergency notices and operational messages, not time.  Skipped
  pending operational need.
- **AM/PWM legacy time code** — still needed as the *gating
  envelope* per NIST §2.2 (which the DSP layer in §5 handles),
  but the AM data bits themselves (BCD time with markers) are
  redundant with the PM time word and not parsed.

### Test coverage

`tests/test_wwvb_protocol.py`: **72 tests pass**, including the
NIST §6 worked example end-to-end:

- Date: 2012-07-04 17:30:00 UTC
- Minute counter: 6,578,970
- Parity bits: {1, 0, 0, 1, 0} (time_par[4]..time_par[0])
- DST in effect, no leap second
- dst_next code: 27 (Table-8 row 37: 1st Sunday of November,
  02:00 AM local → 01:00 AM local)
- notice bit: 1

The encoder produces the bit pattern; the decoder recovers all
fields.

### Known limitations captured in tests

Hamming(31,26) is a **perfect code** (`n = 2^r − 1 = 31`, `r = 5`):
there are exactly 31 distinct non-zero 5-bit syndromes, one per
single-bit-error position (5 parity + 26 data).  No syndrome is
spare for double-error detection, so every double-bit data error
mis-corrects to a single-bit-error syndrome at some other
position.  This is a property of the code, not a decoder bug — the
NIST claim of "detect up to 2 errors" only holds if a higher layer
adds cross-checks (e.g., the redundant time[0] copy at frame
position 19, or a monotonicity sanity check against the prior
minute).  The test
`test_double_data_bit_errors_always_mis_correct` documents this
explicitly so any future "detect 2 errors" claim must update the
test consciously.

---

## 5. Layer 3 — DSP decoder (DONE; measured on live signal, §8)

`src/hf_timestd/core/wwvb_demod.py` (~360 lines after cleanup).

Pure-numpy / scipy DSP.  Input: complex64 IQ array, centered on
the 60 kHz channel (as radiod delivers).  Output: a `DemodResult`
with carrier offset, per-second IQ, per-second bits, and a list of
`DetectedFrame` (one per minute boundary located).

### Pipeline stages

```
IQ → carrier offset estimate → carrier correction
   → AM envelope smoothing
   → one-second fold, which places every second at once
   → per-second mean IQ over guaranteed-high-amp window
   → BPSK bit clustering (polarity-resolving)
   → sync correlation (sync_T, max 1 error)
   → 60-bit frame extraction → wwvb_protocol.parse_time_frame()
```

### 5.1 Carrier offset estimator — `estimate_carrier_offset()`

WWVB on the 24 kHz IQ stream is nominally at 0 Hz (radiod centers
the channel on the requested frequency), but receiver clock error
(~1 ppm × 60 kHz ≈ 60 mHz) adds a small residual offset.  Over
60 s of integration even 0.01 Hz of uncorrected offset rotates the
phase by > 0.6 cycles and scrambles every bit.

**Direct FFT does not work** on antipodal BPSK — the carrier is
*suppressed* (the ±1 modulation cancels the carrier in expectation)
and energy is spread across the spectrum.

**Solution: square the IQ first.**  Squaring `±1·exp(j2πf·t)`
gives `+1·exp(j4πf·t)` — the BPSK modulation is removed and the
carrier appears at `2f`.  The peak of `|FFT(iq²)|` then reads `2f`,
which we divide by 2.  With 60 s of IQ we get 17 mHz frequency
resolution — far tighter than RX-888 TCXO drift.

### 5.2 AM envelope — `amplitude_envelope()`

A short (~5 ms) boxcar moving average over `|IQ|`.  Suppresses
sample-level noise while preserving the 200/500/800 ms-class
amplitude transitions.

### 5.3 Finding the seconds — `second_grid()`

WWVB drops its power at the start of every second, for 200 ms (AM "0"),
500 ms (AM "1") or 800 ms (marker).  That drop marks the second (NIST
§2.2).  The receiver runs from a GPSDO, so one second always spans the same
number of samples.  We fold the envelope at one second, find the drop once,
and place every second from that single result.  A missed drop can't shift
the bits that follow it.

### 5.3.1 Timing the minute — `fit_second_edges()`

The phase flip that carries the PM bit comes 100 ms after the drop, so the
carrier phase holds steady across the drop itself.  We undo each second's
PM sign, add the minute's 60 drops together, and fit one edge to the sum.
The fit gives its own uncertainty.  When the signal is too weak for a fit
better than 0.15 ms, the minute still tells which minute it is, but it
gives no time and never reaches fusion.

### 5.3.2 A second opinion — `read_am_minute()`

The older AM code spells the same minute with none of the phase code's
bits.  When we can read it, it decides whether to believe the minute.  When
we can't, the decoded minute must lie near the station's own clock.

### 5.3.3 Six-minute symbols — `decode_extended_iq()`

Twice an hour, from minute 10 and minute 40, WWVB sends one six-minute
symbol in place of six ordinary minutes (NIST §7).  `wwvb_extended` holds
all 124 of them.  Each names a time of day and no date.  The recorder logs
them and nothing else uses them.

### 5.4 Per-second PM bit extraction — `extract_pm_bits()`

For each second, average the complex IQ over `[850 ms, 990 ms]`
after the second boundary.  Per NIST §2.2, "receivers extract
[phase] only from the high amplitude portion of the symbol" — the
window we use is always high-amp regardless of AM bit value
(markers extend the AM-low window out to 800 ms; we start at 850 ms
to clear the transient).

Returns a per-second mean IQ array (complex64).

### 5.5 BPSK bit clustering — `phases_to_bits()`

The absolute phase reference is unknown.  We resolve it by squaring
the mean IQ (removes BPSK), taking the angle of the mean of the
squared values (collapses to one cluster), dividing by 2, and using
that as the rotation reference.  Bits are then `real(rotated) < 0`.

Polarity ambiguity (whole stream might be inverted) is resolved at
the sync-correlation step in §5.6.

### 5.6 Sync correlation — `find_sync_positions()`

Sliding 13-bit window against sync_T with up to 1-bit error
tolerance.  Evaluates both upright and inverted; if inverted hits
dominate, the upstream code (`decode_iq`) flips the whole bit
stream once before frame extraction.

### Test coverage

`tests/test_wwvb_demod.py`: **10 tests pass** covering each stage
individually plus end-to-end at clean SNR, with residual carrier
offset, and at +20 dB SNR.  All use synthesized signal (no chunk
files).

### What's NOT done (the limits of the MVP)

- **Costas loop.**  Not needed on these receivers.  Their GPSDO holds the
  carrier steady enough for one phase to serve a whole minute, and for a
  six-minute symbol to decode with no carrier search.
- **Chain-delay calibration.**  Sky-wave propagation delay
  (~3–10 ms, diurnally varying with terminator transitions) is
  the chain-delay analog of T6's fixed value.  Currently the
  decoder emits the bare minute UTC; an absolute timing tier
  needs a calibrated propagation-delay model (likely a learning
  pass during initial deployment, GPS-anchored).
- **Wider-window phase averaging when AM "0" is detected.**  When
  we know the AM bit was "0" (high-amp window is the full 800 ms),
  we could average over `[250, 990] ms` instead of `[850, 990] ms`
  — ~4× more samples, ~6 dB more processing gain on those seconds.
  Optimization; not needed for first cut.

---

## 6. The "no archive" principle

WWVB never gets archived to disk.  Not for production, not for
"testing," not for "characterization."  This is the same operational
discipline T6 follows.

Rationale (paraphrasing the user statement of 2026-05-27):

> WWVB serves the metrology, same as T6 — using the payload of RTP
> streams to align samples with UTC.  If GPS+PPS, and hence T6 (the
> HF PPS), disappear, we have HF time-standard signals from WWVB,
> WWV, WWVH, and possibly BPM to keep accurate timing going until
> GPS+PPS return.

If we ever need IQ for debugging, the path is to use the live tap
(§7) or to subscribe to the running multicast and inspect on the
fly — not to flip `archive=true` even temporarily.

This principle is enforced at three levels:

1. **Config:** `archive = false` on the WWVB_60 channel entry
   in `/etc/hf-timestd/timestd-config.toml` (verified by the
   recorder code at `core_recorder_v2.py:1022–1027`: when False,
   "core-recorder still receives the stream … but writes no IQ
   data to cold storage").
2. **Code:** the protocol module (`wwvb_protocol.py`) and DSP
   module (`wwvb_demod.py`) have no chunk-file dependencies; no
   `load_chunk()` helper, no zstd imports.  Tests are entirely
   synthesized-signal driven.
3. **Tooling:** the validation tap (`scripts/wwvb_live_tap.py`)
   streams directly from radiod multicast, never touches disk.

---

## 7. Operational tooling: the live tap

`scripts/wwvb_live_tap.py` (~190 lines).

A development / validation tool that mirrors the eventual
production consumer's input plumbing — dedicated `RadiodStream`
(same shape as `_start_t6_stream()` for the same reasons:
isolation from any shared-stream socket-buffer pressure), in-process
sample callback into a rolling IQ buffer, periodic `decode_iq`
with stdout output.  No disk writes ever.

### Running it

```bash
cd /opt/git/sigmond/hf-timestd

# Interactive — Ctrl-C to stop
.venv/bin/python scripts/wwvb_live_tap.py

# Or background with output to a log
nohup .venv/bin/python scripts/wwvb_live_tap.py \
    > /tmp/wwvb_tap.log 2>&1 &
```

Options:
- `--radiod <host>`: mDNS status hostname (default
  `bee1-status.local`).
- `--frequency-hz <hz>`: WWVB carrier (default 60000).
- `--sample-rate <sr>`: IQ rate (default 24000).
- `--window-s <s>`: rolling buffer length (default 90).
- `--decode-interval-s <s>`: decode cadence (default 30).
- `--min-buffer-s <s>`: don't attempt decode until buffer ≥ this
  (default 65).
- `-v`: enable INFO logging from ka9q-python.

### Reading the output

Each decode pass prints one summary line, plus one indented line per
detected minute frame:

```
[2026-05-27T22:56:06] iq=75.0s mean|iq|=2.747e-06 carrier_offset=+0.000 Hz secs=45 bits=44 frames=0
[2026-05-28T06:32:15] iq=90.0s mean|iq|=2.144e-04 carrier_offset=-0.012 Hz secs=89 bits=88 frames=1
  → minute=2026-05-28T06:32:00 DST=IN_EFFECT     par_err=0 sync_err=0 pol=OK  vs_wallclock=+0s
```

**Fields:**
- `iq=<s>s` — buffered duration at decode time.
- `mean|iq|=` — magnitude of the IQ, an SNR proxy.  Daytime at AC0G
  is ~2e-6; expect ~1e-4 or higher on a healthy nighttime path.
- `carrier_offset=` — squared-FFT residual; should be sub-Hz.
- `secs=` — second-boundaries detected.  In a 90-s window, should
  be ≈ 89–90 when the signal is clean; lower means AM envelope
  detection is being defeated by noise.
- `bits=` — derived PM bits (= `secs - 1`).
- `frames=` — number of sync_T matches in `bits`.  **≥ 1 means
  we successfully decoded a minute frame.**

**Per-frame line:**
- `minute=` — decoded UTC of the minute.
- `DST=` — decoded DST state.
- `par_err=` — Hamming error count: 0 (clean), 1 (corrected),
  2 (uncorrectable).
- `sync_err=` — bits that disagreed with sync_T (max 1 due to
  `max_errors=1`).
- `pol=` — `OK` if upright, `INV` if the bit stream was inverted.
- `vs_wallclock=` — `(decoded_minute − host_clock_now)` in seconds.
  When GPS+PPS+T6 are healthy this is the difference between WWVB
  UTC (≈ propagation delay) and the host's own UTC.  A few-second
  lag for the propagation path + recovery latency is normal.

### Dual purpose: validation **and** reception monitoring

Running the tap continuously over a 24-hour window does two things
at once:

1. **Validates the decode chain.**  Any successful `frames=1`
   line proves Layers 1–3 work end-to-end on real signal.  If the
   `vs_wallclock` matches host time within seconds (or, once
   propagation-delay calibration is in, within sub-ms), we know
   the timing layer is solid.

2. **Characterizes WWVB reception at AC0G.**  The `mean|iq|` and
   `frames=N` fields plotted over time give a real reception
   profile for this antenna + site.  We learn:
   - When (UTC) does WWVB become decodable each evening?
   - When does daytime D-layer absorption knock it out each morning?
   - How does decodability correlate with solar conditions
     (magnetic indices, X-ray flares)?
   - Is the existing HF antenna chain actually adequate for LF, or
     would a loop antenna meaningfully improve coverage?

This second use is **independent reception-science value** above
and beyond the metrology mission, and it costs us nothing — the
tap is already running.

### What it doesn't do (yet)

- Doesn't write the L2 `broadcast_measurements` rows that Fusion
  consumes.  That's Layer 4 (§9).
- Doesn't apply propagation-delay calibration.  Decoded
  `minute_of_frame` is the *transmitter*-side UTC; for sub-second
  comparison to the host's GPS-disciplined clock you'd need to
  subtract the ~3–10 ms sky-wave delay (variable with terminator).
- Doesn't log SNR/decode-result to a file in a structured format.
  For long-term reception statistics, redirect stdout to a log file
  and post-process; or build a small follow-up tool that reads the
  same stream and writes one row per minute to SQLite.

---

## 8. Diurnal reception monitoring at AC0G

The tap is the simplest practical way to characterize when WWVB is
usable from EM38ww (AC0G's grid).  A continuous log over 24 hours,
post-processed, gives a per-hour decodability map.

**Measured, 2026-12-26, 12:48-18:48 UTC.**  We recorded AC0G-B4 and
AC0G-SIGMA together for six hours, from the end of the night to midday.
Both sit at the same site.  T6 stayed authoritative at both throughout, so
GPS gives the true time of each edge.  No packets were lost.

Every minute that carries an ordinary frame, 286 at each station:

| | B4 | SIGMA |
|---|---|---|
| Right minute decoded | 271 | 285 |
| Wrong minute decoded | 1 | 0 |
| Minutes that also gave a time | 224 | 250 |
| Spread of those times (1 sd) | 72 us | 79 us |
| Six-minute symbols read correctly | 12 of 12 | 12 of 12 |
| Right minute, decoder before this change | 164 | 197 |
| Wrong minute, decoder before this change | 46 | 15 |

The one wrong minute failed its parity check and gave no edge, so it could not
have reached fusion.

What the hours show:

- **Night (12:48-13:00).**  Arrival 4.08 ms after the second, steady to 6 us
  from minute to minute.
- **Sunrise (about 14:00-15:15).**  The signal falls 14 to 17 dB below its
  night level.  B4 gave no usable time from 13:57 to 15:15, and SIGMA
  lost about two thirds of its times between 14:00 and 15:15.  SIGMA still read all but one minute.
  Sunrise reached the receivers near 13:27 and the transmitter near 14:21.
- **Day (16:00-18:48).**  Arrival 4.01 ms, spread 56 us at B4 and
  33 us at SIGMA.  The signal stays 11 to 12 dB below its night level and
  every minute decodes.

The arrival moves about 70 us earlier from night to day, alike at both
stations.  The minute-to-minute scatter does not agree between them
(correlation 0.05).  Noise at each receiver could produce that; a shared change
in the path could not.

The 4 ms holds the path delay, the receiver's filter delay, and the small
constant described in `wwvb_edge_fit`.  We have not separated them.

**What this run leaves open.**  It covers one morning.  It holds only ten
minutes of full night, and no sunset, summer or disturbed day.  The two
stations share a site, so it says nothing about other distances.

In the sunrise fade the AM code misread five minutes at B4 that the phase
code had right.  The recorder would refuse those five.  None had an edge
fit, so refusing them costs no timing.

**What this tells us operationally:**

- **When WWVB could help T3.**  Only in the minutes it gives a time.
  The shadow record (§12) counts them hour by hour, beside the minutes
  when HF gives T3 nothing.
- **Antenna assessment.**  If WWVB never decodes even at deep
  night, the HF antenna chain isn't passing 60 kHz adequately,
  and a tuned loop would be the upgrade path.  If it decodes
  freely at night, the chain is fine and no antenna work needed.
- **CHU loss preview.**  Once we have a few days of WWVB
  decodability data, we can simulate the post-CHU world: count
  per-minute sources in the Fusion pool with CHU removed and WWVB
  added, and confirm the 3-source floor holds across the diurnal
  cycle.

---

## 9. What's not done — the roadmap

In rough dependency order:

1. **Live signal.**  ✅ **DONE (2026-12-26)** for one morning at one site; §8
   says what remains.

2. **Costas loop.**  Dropped.  §5 gives the reason.

3. **Propagation-delay calibration.**  ⏳ **PARTIAL.**  The nominal LF
   delay model (`wwvb_propagation.py`) and a GPS-learned override hook
   (`learned_delay_ms` / `learned_sigma_ms`) landed with §11; what's
   still TODO is to separate the receiver's own delay from the path's.  T3
   must stand without GPS, so it cannot use a delay that GPS taught; it
   could use a receiver constant measured once and stated.  §8 measured
   about 70 us between night and day at EM38ww.

4. **Layer 4: L1 row writer.**  ✅ **DONE (2026-06-15;
   on by default since 2026-12-30) — see §11.**  The decoded frame is turned into an L1
   `metrology_measurements` row (not L2 `broadcast_measurements`: the
   central `timestd-fusion` service reads per-channel **L1** rows, where
   `raw_toa_ms` actually carries `timing_error_ms`; see §11).  `[wwvb]
   arrival_rows = false` turns it off.

5. **In-process consumer in core-recorder.**  ✅ **DONE.**
   `_start_wwvb_stream()` / `_wwvb_on_samples()` / `_wwvb_decode_loop()`
   live in `core_recorder_v2.py`, mirroring the T6 stream, and write the
   reception ledger (`wwvb_ledger.py`).  Layer 4 adds the RTP-anchored
   buffer and the optional L1 writer on top of this consumer.

6. **NIST §7 extended (6-minute) symbols.**  ✅ **DONE.**  §5.3.3.

7. **AM code cross-check.**  ✅ **DONE.**  §5.3.2.

8. **Long-term reception logger** (§8).  Companion tool that
   writes one structured row per decode pass (timestamp, mean|iq|,
   secs, frames, decoded minute, vs_wallclock) to a SQLite
   database for later analysis.

---

## 10. References

### Internal
- `METROLOGY.md` §4.5–§4.6 — timing-authority hierarchy.
- `BPSK-PPS-DETECTION-METHODS.md` — T6 design history; sibling
  living record for the in-shack BPSK PPS pipeline.
- `ARCHITECTURE-FIRST-PRINCIPLES.md` — §18 producer-side contract
  surface; relevant when wiring Layer 4 outputs into the Fusion
  combiner.

### External
- `docs/reference/NIST-Enhanced-WWVB-Broadcast-Format-1_01-2013-11-06.pdf`
  — John Lowe, "Enhanced WWVB Broadcast Format," NIST Time and
  Frequency Services, Rev 1.01, 2013-11-06.  Sections 2.2 (AM
  gating of PM extraction), 4 (1-minute time frame bit allocation),
  4.3 (Hamming(31,26) parity equations), 4.4 (Table 5 DST decode),
  4.6 (Table 8 DST-next), 6 (worked example for 2012-07-04 17:30
  UTC), 7 (extended 6-minute symbols + LFSR).
- NIST Special Publication 432 — "NIST Time and Frequency Services"
  (broader reference for the legacy AM/PWM time code).
- ITU-R TF.460-6 — "Standard-frequency and time-signal emissions."

### Authoritative implementation source files
- `src/hf_timestd/core/wwvb_protocol.py` (Layer 2)
- `src/hf_timestd/core/wwvb_demod.py` (Layer 3; now also exposes
  `DetectedFrame.boundary_sample`)
- `src/hf_timestd/core/wwvb_edge_fit.py` (Layer 3 minute timing)
- `src/hf_timestd/core/wwvb_am_code.py` (Layer 3 AM cross-check)
- `src/hf_timestd/core/wwvb_extended.py` (Layer 3 six-minute symbols)
- `src/hf_timestd/core/wwvb_ledger.py` (Layer 8 reception ledger)
- `src/hf_timestd/core/wwvb_propagation.py` (Layer 4 LF delay model)
- `src/hf_timestd/core/wwvb_fusion.py` (Layer 4 timing arithmetic + L1 row)
- `src/hf_timestd/core/core_recorder_v2.py`
  (`_start_wwvb_stream` / `_wwvb_on_samples` / `_wwvb_decode_loop` /
  `_setup_wwvb_fusion_feed`)
- `scripts/wwvb_live_tap.py` (validation / reception monitoring)
- `tests/test_wwvb_protocol.py` (72 protocol tests)
- `tests/test_wwvb_demod.py` (10 DSP tests, all synthesized)
- `tests/test_wwvb_fusion.py` (13 Layer-4 tests, all synthesized)
- `config/timestd-config.toml.template` (`[wwvb]` section)
- `/etc/hf-timestd/timestd-config.toml` (Layer 1 channel entry + `[wwvb]`)

---

## 11. Layer 4 — Fusion ingestion, as built (2026-06-15)

Layer 4 turns each accepted WWVB minute into an L1 row, unless the station sets
`[wwvb] arrival_rows = false`.  Displays and analysis read the rows.
**No timing answer uses them.**  The D_clock fusion leaves WWVB out by rule,
and T3 does not come from that fusion at all; §12 says where T3 comes from
and how WWVB is on trial there.

Until 2026-12-28 this section said that fusion discovers the rows by itself.
It never did: discovery accepts a folder with a `clock_offset/` directory, and
WWVB's has none.  At AC0G-ND, with the switch on, WWVB entered none of 2,345
fusion answers in a day.

### 11.1 The correction to the original §2 plan

The original design (§2) said WWVB would write "L2 `broadcast_measurements`
rows."  Tracing the real combiner showed otherwise:

- `timestd-fusion.service` runs `multi_broadcast_fusion.py` as **one
  central process**.  It discovers channels by scanning
  `<data_root>/phase2/<channel>` and reads each channel's **L1
  `metrology_measurements`** rows (`_discover_channels`,
  `_read_l1_metrology`).
- In those L1 rows, `raw_toa_ms` is **mislabelled**: per the load-bearing
  comment at `multi_broadcast_fusion.py:2024`, it actually stores
  `timing_error_ms (= arrival − expected_delay)` — i.e. the **D_clock**,
  consumed verbatim.
- `FusionTimingState` is per-worker and in-process; it is *not* the
  cross-process pool.  WWVB therefore cannot call `add_detection` — it
  must **write L1 rows** to the substrate the central service reads.

So Layer 4 writes an **L1 `metrology_measurements` row per accepted
minute** into `<data_root>/phase2/WWVB_60/`.

### 11.2 The timing convention (must match the HF workers)

```
timing_error_ms = (T_arrival_utc − decoded_minute_utc) × 1000
                  − expected_delay_ms
```

- `T_arrival_utc` — receiver UTC of the on-time mark, from the boundary
  sample's RTP timestamp via radiod's **GPSDO snapshot**
  (`GPS_TIME` / `RTP_TIMESNAP`, applied by `resolve_buffer_timing`) — the
  same authoritative basis as `buffer_timing.sample0_utc` and the HF
  workers, **not** the host wall clock (see §11.6).
- `decoded_minute_utc` — transmitter UTC of that minute boundary (exact
  `:00`), from the protocol decode.
- `expected_delay_ms` — modelled WWVB propagation delay.

This equals `(true_prop − expected_prop) + clock_error`, carries the
**same sign** as `metrology_engine.py:1151`
(`timing_error_ms = raw_arrival − expected_delay`), and is written to the
L1 `raw_toa_ms` field exactly as the HF workers do.  Because `T_arrival`
rides the radiod GPSDO snapshot, the residual is already referenced to GPS
truth; the propagation-model error (and any residual constant offset — e.g.
the WWVB antenna-array geometry of §11.5) is what the GPS-learned
calibration absorbs — which is why an **uncalibrated** WWVB source is graded
**MARGINAL** (and thus down-weighted), never GOOD.

### 11.3 Components built

1. **Station identity.**  `WWVB` added to `StationID`
   (`models/measurement.py`) and to the L1/L2/L1-broadcast schema enums;
   `WWVB_*` coordinates (Fort Collins, co-located with WWV) added to
   `wwv_constants.py`.
2. **Propagation model** (`wwvb_propagation.py`).  Great-circle
   light-travel time + a small groundwave secondary-phase excess, with an
   honest 2 ms nominal 1σ covering the groundwave/skywave divergence and
   diurnal reflection-height change.  The HF `40.3/f²` iono term is
   deliberately *not* used (it diverges at 60 kHz).  A
   `learned_delay_ms` / `learned_sigma_ms` override takes precedence once
   a GPS-learned value exists.
3. **RTP-anchored buffer** (`_wwvb_on_samples`).  The rolling IQ buffer
   now tracks `_wwvb_anchor_rtp`, the RTP timestamp of its first sample
   (`last_rtp_timestamp` is the RTP of `samples[0]`, the same convention
   as the T6 calibrator).  An RTP discontinuity (packet loss / SSRC
   reset) **drops the accumulation and re-anchors** so no measurement
   ever spans a gap.
4. **Decoder boundary exposure** (`wwvb_demod.py`).
   `DetectedFrame.boundary_sample` is the on-time-mark sample of the
   frame's minute boundary (`boundaries[start]`).  Sample resolution at
   24 kHz is ~42 µs — already sub-ms; sub-sample interpolation is a future
   tightening that won't change the field's meaning.
5. **Timing arithmetic + row builder** (`wwvb_fusion.py`, pure /
   unit-tested).  `compute_timing_error_ms`, `estimate_snr_db` (a
   documented coherent-SNR proxy), and `build_l1_row`, which returns
   `None` (caller skips) when there's no RTP anchor, no boundary sample,
   no rtp→utc mapping, or the implied clock error exceeds ±500 ms (the
   same sanity gate the HF path uses).
6. **Gated writer** (`core_recorder_v2.py`).  `_setup_wwvb_fusion_feed`
   resolves the receiver location (`[station] latitude/longitude`, else
   `grid_square`), wires the WWVB channel into radiod's STATUS listener
   (keeping `gps_time`/`rtp_timesnap` fresh and restart-aware), builds the
   GPSDO-snapshot rtp→utc closure (§11.6) and the L1
   `make_data_product_writer`, and the decode loop writes one row per
   accepted minute.  `[wwvb] arrival_rows = false` turns it off;
   any setup failure leaves WWVB ledger-only.

### 11.4 Checking it on a station

1. Set `[station] latitude/longitude` (or `grid_square`).
2. Run a nighttime `scripts/wwvb_live_tap.py` session; confirm `frames≥1`
   with `par_err=0` on real signal.
3. Look for L1 rows on channel `WWVB_60`.  They change no timing answer.  Until
   2026-12-30 they needed `[wwvb] feed_fusion = true`.  The recorder no longer reads that
   setting, so a `false` left in a station's config does nothing.
4. Read the T3 shadow report (§12) before asking for more than that.

### 11.5 Receiver-position accuracy and the path-length budget

Receiver position enters timing **only** through the great-circle distance
to Fort Collins → `expected_delay_ms`.  A position error becomes a
path-length error becomes a delay bias.  Worst case (the error points along
the bearing to WWVB) path error maps 1:1 to position error; a perpendicular
offset is second-order (`δ²/2L`).  The conversion is:

> **1 km of path error = 1 / c = 3.34 µs of delay bias.**

| Position source | Worst-case offset | Timing bias |
|---|---|---|
| 4-char grid (`EM38`) — 2°×1° cell | ±~100 km | **±~340 µs** |
| 6-char grid (`EM38ww`) — 5′×2.5′ cell | ±~4 km | **±~14 µs** |
| lat/lon to 0.01° | ±~1 km | ±~3 µs |
| lat/lon to 0.001° | ±~0.1 km | ±~0.4 µs |

(`grid_to_latlon` returns the cell **centre** and ignores chars 7–8, so a
grid can't beat ~4 km — use explicit lat/lon for sub-km.)

**How accurate it needs to be — two regimes:**

- **Uncalibrated** (nominal model, σ = 2 ms): position is nearly
  irrelevant.  Even a coarse 4-char grid's ~340 µs is ~1/6 of σ; a 6-char
  grid (~14 µs) is negligible.
- **Calibrated** (`learned_delay_ms` set): the GPS-learned delay is a
  *measured* total path delay against GPS truth, so it **absorbs the
  constant position-induced bias entirely**.  With a learned value
  `build_l1_row` uses it verbatim and the configured lat/lon no longer
  affects `timing_error_ms` at all — it only feeds the
  `distance_km`/`light_travel_time_ms` reporting fields.  Position re-enters
  only if you relocate (or re-grid) without re-calibrating, or clear the
  learned value.

**Recommendation:** set a **6-character grid, or lat/lon to ~3 decimals**
(≤~14 µs) — out of the budget under any realistic target, including a future
sub-100 µs calibrated source.  Don't keep a bare 4-char grid as the
permanent config: its ~340 µs would become the *dominant* error term once
the calibrated source is pushed toward sub-100 µs.

**Sibling caveat — the transmitter end.**  WWVB is configured as a single
point, but its two antenna arrays are **~13 km apart** (~43 µs of
transmitter-side ambiguity) — larger than a 6-char receiver-grid error.  So
below ~100 µs the WWVB array geometry matters as much as receiver position.
Both are *constant* offsets, so **both are absorbed by the GPS-learned
calibration** — which is the real reason that calibration pass, not raw
position precision, is what unlocks sub-ms WWVB.

### 11.6 Timing-authority accordance (vs ARCHITECTURE-FIRST-PRINCIPLES)

Layer 4 is built to honour the first-principles invariant — *"RTP is the
ruler; wall clock is a derived product, never a source"* (FIRST-PRINCIPLES
§1–2; ARCHITECTURE.md §2).  Concretely:

- **RTP is the substrate.**  Every WWVB measurement is anchored to the RTP
  sample counter: the rolling buffer keeps `_wwvb_anchor_rtp` (RTP of
  sample 0), and the decoder exposes the boundary's sample offset, so the
  on-time mark maps to an exact RTP timestamp.
- **UTC comes from radiod's GPSDO snapshot, not the host clock.**  radiod's
  clock is **independent of this host** (radiod may run on a different
  machine), but its RTP timeline is GPSDO-disciplined.  `T_arrival_utc` is
  computed as `GPS_TIME_unix + (rtp − RTP_TIMESNAP) / sample_rate` via
  `resolve_buffer_timing` — byte-for-byte the same authoritative mapping
  `buffer_timing.sample0_utc` and the HF metrology workers use.  An earlier
  draft of this layer used the host-clock-derived `rtp_to_wallclock`; that
  was a first-principles violation and has been corrected.
- **WWVB is a candidate for T3; it is not a new tier or substrate.**  §12.

**The radiod-discontinuity threat.**  Because radiod owns the clock
independently, a radiod restart, network drop, or SSRC reset is a *timing
threat*: the RTP counter can jump and `RTP_TIMESNAP` can move to a new
counter space.  A measurement that spanned such a discontinuity — or that
paired a post-restart `boundary_rtp` with a pre-restart snapshot — would be
silently wrong.  Three layers defend against it:

1. **Buffer RTP-gap reset** — `_wwvb_on_samples` detects a sample-count
   discontinuity (`expected ≠ observed` next RTP) and drops the
   accumulation, re-anchoring; no decode ever spans the gap.
2. **STATUS-listener re-snap** — the WWVB channel is wired into radiod's
   continuous STATUS listener, so `gps_time`/`rtp_timesnap` are refreshed
   into the new counter space after a restart (the same mechanism T6 uses).
3. **Plausibility backstop** — `build_l1_row` rejects any row whose implied
   clock error exceeds ±500 ms, which a residual counter-space mismatch
   would trivially trip.

This is consistent with how the rest of the pipeline treats radiod
restarts: `buffer_timing` explicitly notes `start_system_time` (host clock)
"can be wrong by seconds or more after a radiod restart" and uses only the
RTP/GPS mapping — and the T6 path keeps Layer-3 recapture as its
restart-recovery net.

---

## 12. WWVB on trial beside T3

**The question.**  Does WWVB bring T3 closer to UTC on a station with no GPS?

**Where T3 comes from.**  Each HF channel finds the UTC of one sample in its
own RTP counter from the ticks it receives.  `registration_store` combines the
channels, and that combined registration is T3.  A decoded WWVB minute gives the same kind
of fact: this sample left Fort Collins on the minute, and arrived one
propagation delay later.  So WWVB can sit in that combination as one more
channel.

**What runs.**  Once a minute the recorder runs T3's own combination twice over
the same channels, without WWVB and with it (`core/wwvb_t3_shadow.py`).  It
writes both answers to `/var/lib/timestd/t3_shadow/wwvb-YYYYMMDD.jsonl`,
beside T6's where T6 stands.  T3 publishes the answer without WWVB, as before.
Nothing in the timing path reads the new file.

It runs wherever WWVB decodes and the station knows its location, whatever
`arrival_rows` says.  `[wwvb] t3_shadow = false` turns it off.

**What keeps the trial fair.**

- WWVB faces T3's own rules: two agreeing minutes before it counts, and no
  vote if it lands more than 3 ms from the median.
- No clock enters.  The counters of WWVB, T3 and T6 meet on radiod's
  input-sample index.
- The delay comes from the model, never from `learned_delay_ms`.  GPS would
  have taught that number, and T3 has to stand without GPS.
- WWVB's steady offset stays in view.  The row shows it as
  `wwvb_minus_t6_ms`; nothing subtracts it.

**Reading it.**

```
python scripts/wwvb_t3_shadow_report.py --dir <copy of t3_shadow>
```

Copy the directory off the station and run it elsewhere, as for the other
T3 shadow records.

For each UTC hour, the report gives the error of both answers against GPS time,
on the same minutes.  It counts apart the minutes when HF gave T3 nothing and WWVB alone
had an answer.  Where T6 is absent it takes T3's error from the `minutes` record,
against T5 or T4.

**What decides it.**  WWVB joins T3 if the answer with it comes closer to GPS
time over several whole days, at more than one distance from Fort Collins, with
sunrise and sunset in the record.  Each row keeps every channel's own value and
sigma, so another weight can be tried on the same record.

**A first estimate.**  The six-hour recording of §8 puts WWVB's mark about
0.15 ms from the modelled delay at EM38ww.  Put that fixed offset into the T3
minutes of 2026-12-28 (00:00-15:22 UTC, 923 minutes at each station) and the
median error falls from 0.57 to 0.53 ms at SIGMA and from 0.50 to 0.46 at B4.  This assumes that WWVB gave a time in every minute at one
fixed offset, which it does not.  The shadow record replaces the assumption.
The gain is small because the delay model claims only 2 ms, so WWVB
carries about a tenth of the weight.

---

## 13. The carrier's phase

**What we want.**  WWVB's minute mark shows the path from Fort Collins to about
10 us.  Its 60 kHz carrier shows changes in that path to a tenth of a
microsecond.  The lower edge of the ionosphere comes down at sunrise and
shortens the path; it rises again at night.  A solar flare should show as a
sudden step by day.

**How it works.**  `core/wwvb_phase.py` reads the decoder's own sample buffer,
so nothing new runs in radiod or on the receive thread.

1. Take the last part of each second, 850 to 990 ms, when WWVB always sends
   full power.
2. Square it.  WWVB turns its phase over by half a cycle to send its code, and
   squaring removes that.
3. Average 10 s, and count cycles from one average to the next.

**The file.**  `<data_root>/wwvb_phase/phase-YYYYMMDD.jsonl`, one row every 10 s,
kept 30 days (`[wwvb] phase_retention_days`).  `[wwvb] phase = false` turns it off.

| Field | Meaning |
|---|---|
| `t` | UTC second at the middle of the 10 s, from the host clock; it labels the row only |
| `cycles` | carrier phase in cycles of 16.667 us; a rising number means an earlier arrival |
| `run` | the second this count began; never compare `cycles` between two runs |
| `agree` | how well the ten seconds agree, 0 to 1; noise alone gives about 0.3 |
| `weak` | `agree` below 0.6 |
| `level_db` | strength of the carrier, against full scale |
| `gpsdo` | what gpsdo-monitor said: `locked`, `holdover`, `unlocked`, or `absent` when nobody said |

**What it can't say.**

- The count starts from an arbitrary zero, so it shows change and never the
  whole delay.
- A new run begins when radiod or its channel restarts, when more than 60 s of
  readings are missing, or when noise hides the count.  Two runs can't be joined.
- Without a GPS-locked receiver the number shows the receiver's crystal, not the
  path.  Read `gpsdo` first.

**The first test.**  We replayed the six-hour recordings of 2026-12-26 from
AC0G-B4 and AC0G-SIGMA, which hold a sunrise and a 34 dB fade.  Both gave 2157
readings in one run and never differed by a half cycle; the phase moved about 16 us between
12:48 and 17:28 UTC.  With noise added at one to four times the
signal's median strength, the tracker ended runs in the fade.  Out of about
17,000 readings, three sat on the wrong half cycle, all marked weak.  Sunset, night
and a live station remain to be tried.
