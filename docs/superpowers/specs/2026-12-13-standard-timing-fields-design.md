# Standard timing fields beside the T-levels (option A, migration step 2)

2026-12-13.  Approved by Michael 2026-12-13 (decisions at the end).  Decision: option A now, growing into D (Michael, 2026-12-13; shared doc
"HamSCI Data Products Inventory", Preliminary plan, Timing).  This spec says what hf-timestd publishes
so that every product can describe its timing in standard terms.

## What changes, in one paragraph

hf-timestd keeps its T-levels and A-levels for operators.  Beside them, its authority snapshot
(`/run/hf-timestd/authority.json`, schema v1, additive) publishes six standard fields: an
uncertainty with its coverage factor, an IEEE 1588 time source, a clock state, a method term, a
frequency source with how it is known, and a reference to the station's traceability record.
One shared function in hamsci-dsp derives them, so hf-timestd, the arrival rows, the heartbeat
and later the PSWS uploads all say the same thing the same way.  Nothing is removed.

## The fields

| Field | Values | Meaning |
|---|---|---|
| `time_uncertainty_ns` | number | Expanded uncertainty U of the published UTC for this record or snapshot (GUM), in ns |
| `time_coverage_factor` | 2 | k; U = k · u_c, about 95 % coverage |
| `time_source` | IEEE 1588-2019 `timeSource` names: `GNSS`, `TERRESTRIAL_RADIO`, `NTP`, `INTERNAL_OSCILLATOR`, `OTHER` | Where the time ultimately comes from, not how it reached the host |
| `clock_state` | `locked`, `holdover`, `free-run` | Whether the clock follows its source now (ITU-T G.8275 wording) |
| `time_method` | HamSCI terms (below) | How the time reached the station and how the station took it |
| `frequency_source` | `GNSS`, `INTERNAL_OSCILLATOR` | What clocks the sample rate (today's A1 / A0) |
| `frequency_provenance` | `observed`, `attested`, `assumed` | How the station knows `frequency_source` (today's `a_level_provenance`) |
| `time_floor_source` | `chain-delay`, `chain-model`, `placeholder`, `method` | Where the Type B floor came from: the station's own measured chain record (T6), a chain modelled from typical values plus its reported cables (T6), a placeholder, or the method's table value |
| `traceability_ref` | string or null | The station-facts record of its timing chain (option D); null until that dataset exists |

Beside these nine, the snapshot carries `chain_delay_ns` (2026-12-16, Michael): the pulse-path delay its
labels already contain, or null.  It comes from the recorder, not from `standard_timing()`, because only the
recorder knows what its anchor applied.

## The mapping from today's labels

| T-level | `time_source` | `clock_state` | `time_method` | Type B floor in u_c |
|---|---|---|---|---|
| T6 | GNSS | locked | `hamsci:injected-pulse-calibration` | per station, below |
| T5 | GNSS | locked | `hamsci:host-pps` | 20 ms: 0.5 ms (USB delivery) and the uncorrected processing delay, below |
| T4 | GNSS (the LAN server's source) | locked | `hamsci:ptp-lan` where PTP is present, else `hamsci:ntp-lan-stratum1` | 20 ms: 1 ms and the uncorrected processing delay, below |
| T3 | TERRESTRIAL_RADIO | locked | `hamsci:broadcast-time-signal` | 1 ms |
| T2 | NTP | locked | `hamsci:ntp-internet` | 25 ms |
| T1 | the source it coasts on | holdover | the method it coasts on | grows: floor + drift × time since last good |
| none at A0, coasting (2026-12-14) | the source of the last good tier | holdover | `hamsci:internal-oscillator-coast` | grows: U_last + k × rate × time since last good |
| T0 | INTERNAL_OSCILLATOR | free-run | `hamsci:none` | null (no uncertainty claimed) |

**The processing delay (2026-12-16).**  radiod stamps each block after it has processed the block, so its labels
run late.  T6 measures that delay and corrects it.  T3 reads its offset from the broadcasts in the samples, so it
does not carry the delay.  T5 and T4 correct nothing: until this date they claimed a U of 1 ms and 2 ms over
labels that ran 11 to 21 ms late (station medians).  Their floor now adds 20 ms in quadrature, the rms of the
delay over six stations (12-02 to 12-16; station rms 11.5 to 33.3 ms), and U comes to 40 ms.  U at T2, 50 ms,
already exceeds that.  The delay follows the machine and its load, so no one constant corrects it.  The next step
lets a station apply its own last T6-measured delay when it leaves T6, which would narrow U again.

| A-level | `frequency_source` |
|---|---|
| A1 | GNSS |
| A0 | INTERNAL_OSCILLATOR |

T6's floor comes from each station's own chain-delay record: u_B = sqrt(u_chain² + u_bias²).
u_chain is the uncertainty of the station's analog chain correction, `delay_budget_ns =
d_mod − d_ant_to_inj` in `[timing.t6_pps]`: d_mod is the TS-1's delay from its PPS to the phase
flip at the injection point, and d_ant_to_inj the antenna run before injection.  Under the content
labeling convention only this path enters a T6 label; cable after the injection point is common to
signal and pulse and cancels, and radiod's filter latency is not part of the label.  A station that
has not measured its chain runs on the 78 ns default for d_mod (the TS-1 designer measured it on several
units, +/-5 ns; 2026-12-13, replacing "under 200 ns") and subtracts no antenna run, so it uses the placeholder u_chain = 100 ns and its snapshot says so
(`time_floor_source = "placeholder"`, else `"chain-delay"`).  (Amended 2026-12-13, Michael: the
first draft's 5 ns placeholder claimed a calibration no station has.  Reviewed 2026-12-16 with the 78 ns
default: it stays, since the antenna run, about 5 ns a metre, is still unsubtracted.)  u_bias = 150 ns / sqrt(3)
≈ 87 ns covers the pulse reader's known sub-sample bias of up to ±150 ns (uniform), whose fix
(hf-timestd c8f9d03e) has shipped but has not been measured on live data; a live measurement retires
or resizes the term.  So an unmeasured T6 station publishes u_B ≈ 132 ns, and a measured one about
90 ns until the reader bias is measured.  A bench method for measuring both terms was proposed 2026-12-13.  The record lives in `[timing.t6_pps]` as `delay_budget_sigma_ns` and `delay_budget_source`
("measured" → `chain-delay`, "model" → `chain-model`; added 2026-12-13, Michael: most stations will
be modelled from a few bench measurements, never measured themselves).

The other floors read the shared doc's "uncertainty today" column as a roughly 95 % bound (the upper end
where it gives a range) and halve it, so each sits as a standard uncertainty: T6 10 ns, T5 1 ms,
T4 2 ms, T3 2 ms and T2 50 ms become 5 ns, 0.5 ms, 1 ms, 1 ms and 25 ms.  They are placeholders until each method's
budget is written down (option D's per-link GUM budget replaces them).

## How the uncertainty is formed

u_c = sqrt(u_A² + u_B²), where u_A is the statistical part hf-timestd already estimates (`sigma_ns`,
which it widens on a witness disagreement) and u_B is the method's floor above.  U = 2 · u_c.  A
snapshot with no adjudicated tier publishes `time_uncertainty_ns = null`, never a number, with one
exception: the A0 coast below.

**The A0 coast (Michael, 2026-12-14, "Option 2").**  (A0, T1) stays invalid, so an A0 station
whose last source fails names no tier.  It still publishes, once a tier at T2 or above has held in
this process.  The offset holds at its last value.  `clock_state` reads `holdover`: in G.8275 /
G.781 terms the clock lost its reference and runs on what it learned while locked, while
`free-run` means it learned nothing, which fits T0.  `frequency_source = INTERNAL_OSCILLATOR` sets
it apart from T1's holdover on a GPSDO.  U starts from the last good U and grows linearly:
U = U_last + k × rate × (monotonic time since the last good tick), k = 2.  The rate comes from the
station's own T6 residual-walk measurement under A0 when one exists, sqrt(rate² + σ²), else the
2 ppm datasheet stand-in (14.4 ms of U an hour).  The rate is the RX888 ADC crystal's: the labels
count its samples.  A measured rate serves for seven days from when it was learned (monotonic
clock); then the stand-in takes over, and a coast that crosses the expiry uses each rate for its
own span.  No timer ends the coast; the growing U carries the limit.  Only a tier at T2 or above ends it:
a GPSDO that returns mid-coast does not make it T1, since the RTP origin ran free meanwhile.  An additive
`coast` block in `authority.json` gives the tier it coasts from, `since_utc`, the elapsed seconds,
the rate, whether the station measured it (`rate_source`: `measured`, `expired` or `unmeasured`),
when it learned the rate (`rate_learned_utc`) and the rate's age (`rate_age_s`).  The snapshot
history keeps the same fields in `coast_*` columns.  Clients apply the coasted offset (hamsci-dsp
`offset_usable`), and their timing blocks carry the coast's U, `clock_state` and `coast` block.

**One growth convention (Michael, 2026-12-15).**  A drift rate is a standard uncertainty (1σ), and
U grows at k × rate, k = 2.  T1 adds the growth to its floor u_B and doubles u_c, so its U also
rises at 2 × rate; the A0 coast adds k × growth to its U at loss.  Both use hamsci-dsp's
`holdover_growth_ns`.  With the 2 ppm stand-in that is 7.2 ms of u and 14.4 ms of U an hour.

Caution recorded for the review: `sigma_ns` at T6 has measured pulse-arrival scatter, which is not the
whole uncertainty of the label (MEASUREMENT_MODEL notes this).  The floor term is what covers the
rest until the per-link budget exists.

## Where the fields appear, in order

1. `authority.json` (hf-timestd authority manager), additive v1 fields.
2. hamsci-dsp `timing.py`: `standard_timing(snapshot) -> dict` (the mapping above, one place), used
   by `AuthorityReader`; a test per T-level row.
3. sigmondb arrival rows (codar-sounder, chirp-recorder): the four new string fields and
   `time_uncertainty_ns` alongside the existing `delay_sigma_ns`, `a_level` and
   `a_level_provenance`; a wd30 schema change with Rob.
4. The heartbeat's timing block data, so the board can show U beside "T6 · A1".
5. GRAPE and magnetometer uploads, once UA's ingest accepts the fields (migration step 3).

## Decisions (Michael, 2026-12-13)

1. `time_source` names the ultimate source.  T4 is `GNSS`; PTP when present, otherwise NTP, goes in
   `time_method` (`hamsci:ptp-lan` / `hamsci:ntp-lan-stratum1`).  T2 stays `NTP`: an internet
   server's ultimate source is unknown.
2. T6's floor is per station, from the chain-delay study, combined with the reader-bias term until a
   live measurement retires it (above).
3. Method terms live under `hamsci:` until the SPASE pilot.  Before each goes upstream, check SPASE
   and the IVS vocabulary for an existing term (VLBI's "phase calibration" / "pulse calibration"
   for the injected pulse) and map to it where it fits.
