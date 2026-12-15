# T3 admission by its own record

2026-12-15.  Code: `core/t3_error_record.py`, `core/t3_admission_policy.py`.  Design and Michael's
rulings: `tasks/t3-admission/2026-12-15-t3-stays-on-design.md` in the ops tree.

Lessons and course check consulted: course check 2026-12-15, findings G1 (the stale pair) and G4
(T5 outranks T4 on a host-clock value).

T3 exists for the day GPS fails.  Until this change, the admission policy withdrew T3 between 30 and
120 minutes after the reference stopped, the very event T3 serves.  Now T3 stays on.  The station
judges it by its own record of how well T3 has done, hour by hour.

## What the record learns

While a reference stands (T6, T5 or T4, all fed by GPS), each minute yields T3's error against it,
and T2's.  The policy hands a minute to the record only when it trusts that minute: a reference
reported, T3 named the second, nothing jumped, and no jump's hold still runs.  Minutes in which T3
rides beside T6 as a witness count too.

The record files each minute under its UTC day and UTC hour.  For each hour it keeps the newest 14
days that hold at least 30 minutes.  An hour has learned once three such days exist.  Errors of 5 ms
or more stay in the record, and a counter shows how many.

For each hour the record keeps:

- the bias, the median of the hour's daily medians;
- the RMS error, bias included;
- the day-to-day scatter `d` of those medians, in ms per root day, never below 0.3;
- the honesty ratio `rms_z`, the RMS of error over T3's stated sigma;
- the same figures for T2;
- for minutes whose reference is T6: T3's error against T6 alone, and T4's error against T6.

The record never expires.  Its numbers count for less as they age.

## What T3 publishes when the reference goes

For the current hour h:

    sigma = max( stated x max(1, rms_z[h]),  sqrt( rms[h]^2 + d[h]^2 x age_days ) )

The first term carries tonight's evidence.  Sources that disagree raise T3's stated sigma, and the
record scales it by how honest that sigma has proven.  The second term carries the record.  Its
scatter grows the sigma like a random walk as the newest learned minute recedes.

An hour with no record yields the stated sigma, raised to the 1 ms origin floor the judge applies,
times three.  The decision then says "uncalibrated".

## Who wins between T3 and T2

Route 1 still decides while the reference reports and its window holds enough pairs: T3 must beat T2
against the reference by the median and the 95th percentile.

The minute the reference stops, the record decides.  Michael ruled on 2026-12-15 that at start-up,
with T2 available, T3 defers to T2 for as long as T2 proves more accurate.  For the current hour:

- No record on either side: T2 wins.  T3 has proven nothing yet, and T2 serves as the incumbent.
- Both have records: the measured sigmas decide.  T3 defers only while T2's sigma lies below T3's.
- Only T3 has a record: T3 must beat T2's stated sigma.
- Only T2 has a record: T2 wins until T3 has one.

With no T2 at all, T3 stays on, uncalibrated if its hour has no record.  Each change waits one hold,
as route 1's changes do.  A T3 that route 1 admitted and that then loses its reference, before its
hour has learned, yields to T2 after one hold.

One more case keeps the start-up deferral.  When a reference and T2 both report
and T3 stands withheld, T3 waits for route 1's window to fill rather than for the record.

The safety rules hold on every route.  A wrong second, a jump of 0.5 s or more, an unresolved second
or a failed minute withdraws T3 at once.

## Who wins between T3 and T4

Until this change T4 outranked T3 by tier.  Michael ruled on 2026-12-15 that the data decide which
source to trust, and that T3 may come to rival T4.  So the choice between them now follows their
measured records, hour by hour.

**What T4's record measures against.**  Only T6 scores T4.  T6 takes its time from the GPS pulse that
the TS-1 injects into the RX888's sample stream, and it owes the host clock nothing.  The record takes
T4's error from the judge's T4 residual when that residual names T6 (`t4_vs_adopted`, `vs_tier`
"T6"), in minutes whose reference is T6.  Three other candidates would close a loop:

- T5 takes its sub-second value from the host clock (course check G4), and chrony steers the host
  clock by T4.  Scored against T5, T4 would be scored against itself.
- A T4 reference scores T4 at zero, by construction.
- An adopted T3 serves as T4's contender, not its truth.

The residual crosses the host/sample link, as every T4 label does, so T4's record holds the error
T4's labels would actually carry.  T3's side of the comparison uses T3's minutes against T6 alone, so
both records answer to the same truth.  A T3 record learned against T4 measures only the distance
T3 minus T4, which can never show which of the two does better.

**The rule.**  For the current hour:

- Both records learned (three days of 30 minutes or more): T3 outranks T4 only where T3's sigma lies
  strictly below T4's.  T3's sigma takes the form above, on its T6 minutes: its live stated sigma
  times its honesty, or its aged record, whichever is larger.  T4's sigma comes from its record
  alone, `sqrt(rms4[h]^2 + d4[h]^2 x age_days)`, aged the same way.  T4 states a tier constant
  (2 ms), not a measurement, so its stated sigma would say nothing about its accuracy.
- Only T3 has a record against T6: T3 must beat T4's stated sigma.
- T3 has no record against T6: T4 keeps its rank.  At a station that never had T6, T4 always keeps
  it, since nothing independent of T4 can show T3 the better.

A change of verdict waits one hold.  The decision publishes `t3_outranks_t4`, true only while T3
holds admission and the standing verdict favors it.  The authority manager then ranks T3 above T4
when it picks the active tier, and the judge does the same through the admission gate
(`T3AdmissionGate.outranks_t4`).  T6 and T5 keep their places; this change does not touch T5's rank
(course check G4 stays open on its own).  The manager's witness cross-check still runs, so a
majority of witnesses that disagree with T3 still takes the rung back.  The judge's upgrade gates
also still run: its cross-bench check, and its precision check, which compares each bench's stated
precision.  The judge may therefore keep T4 where the manager names T3, until the judge takes T3's
sigma from the admission block.

In practice the comparison matters at a T6 station that loses T6 while T4 survives.  With T6 up,
T6 outranks both.

## When the bias counts as accurate enough

The record knows the bias of hour h to within

    se(age) = d[h] x sqrt( 1/days + age_days )

The first part comes from averaging `days` daily medians.  The second grows with the record's age,
since the bias itself wanders.  The bias applies once the hour has learned and

    |bias[h]| >= 3 x se(age)

Subtracting a bias leaves its uncertainty behind, so a correction helps only when the bias stands
clear of that uncertainty.  The factor of three keeps a bias the record cannot tell from scatter where
it lies.  An aging record therefore stops applying its bias by itself.

Once the rule holds, the decision publishes `bias_applied: true`, `bias_correction_ms` (the negative
of the bias) and `corrected_sigma_ms`, the sigma a value carries after the correction.  `sigma_ms`
keeps describing T3's value as delivered, bias included, and every comparison in this note uses it.

Michael ruled on 2026-12-15: publish the bias only, for now.  Nothing applies `bias_correction_ms`
or `corrected_sigma_ms`.  One reason argues for the ruling.  At a T4 or T5 station the record learns
T3's error from the judge's residuals, so a correction applied in the judge would feed back into the
record and erase the bias it measures.

## What published T6 offsets may do

T6 stations may publish a calibration of an hour.  When one arrives newer than the hour's own
record, it resets the age.  It never takes sigma below the hour's age-zero term, the station's own
RMS.  It cannot lift an hour with no record.  Nothing waits for one: in a global outage the fleet
data stop, and the rule runs on the local record unchanged.

## Where the record lives

`/var/lib/timestd/t3_error_record.json`, or `[timing.t3] error_record_path`.  The fusion service
loads it at start.  With no file, it learns the shadow record's days on disk
(`/var/lib/timestd/t3_shadow/minutes-*.jsonl`, 14 days by default).  It saves the record each time
the UTC hour turns.

## What the decision carries

`authority.json`'s `t3_admission` block, and each shadow minute row's `admission`, gain:
`basis` ("reference", "own record", "uncalibrated", "forced"), `sigma_ms`, `stated_sigma_ms`,
`corrected_sigma_ms`, `record_hour_utc`, `record_days`, `record_age_s`, `record_bias_ms`,
`bias_applied`, `bias_correction_ms`, `t2_sigma_ms`, `t2_basis` and `withheld_references`.  For the
T3-against-T4 choice they carry `t3_outranks_t4`, `t3_t6_sigma_ms`, `t4_sigma_ms`, `t4_basis`
("record" or "stated") and `t4_rank_reason`, for example "T3 outranks T4 at 04Z (T3 0.40 vs T4
0.90 ms; records against T6)".  Each minute row also carries `t4_sigma_ms`, T4's stated sigma.

A reason in words names the route, for example:
"admitted by own record (hour 04Z, 11 days, age 6 h, sigma 1.90 ms; T2 2.40 ms)".

## The GPS-absent test switch

    [timing.authority_manager]
    withhold_tiers = ["T6", "T5", "T4"]

The tiers named keep measuring.  None of them holds authority, witnesses, serves T3 as a reference,
teaches the record or gets adopted by the judge.  Each shadow row still carries their offsets and
T3's error against T6, so the test can score T3 afterward.  A withheld T4's chrony probe accepts
chrony's `x`, `-` and `?` states, so a LAN server marked `noselect` still measures.  Only T6, T5
and T4 may appear in the list.
