# T3 admission by its own record

2026-12-15.  Code: `core/t3_error_record.py`, `core/t3_admission_policy.py`.  Design and Michael's
rulings: `tasks/t3-admission/2026-12-15-t3-stays-on-design.md` in the ops tree.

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
- the same figures for T2.

The record never expires.  Its numbers count for less as they age.

## What T3 publishes when the reference goes

For the current hour h:

    sigma = max( stated x max(1, rms_z[h]),  sqrt( rms[h]^2 + d[h]^2 x age_days ) )

The first term carries tonight's evidence.  Sources that disagree raise T3's stated sigma, and the
record scales it by how honest that sigma has proven.  The second term carries the record.  Its
scatter grows the sigma like a random walk as the newest learned minute recedes.

An hour with no record yields the stated sigma, raised to the 1 ms origin floor the judge applies,
times three.  The decision then says "uncalibrated".

## Who wins

Route 1 still decides while the reference reports and its window holds enough pairs: T3 must beat T2
against the reference by the median and the 95th percentile.

The minute the reference stops, the record decides.  T3 defers to T2 only while T2's measured sigma
for the hour beats T3's.  A T2 with no record for the hour has measured nothing, so it never wins.
With no T2 at all, T3 stays on.  Each change waits one hold, as route 1's changes do.

One case keeps the start-up deferral of Michael's first ruling.  When a reference and T2 both report
and T3 stands withheld, T3 waits for route 1's window to fill rather than for the record.

The safety rules hold on every route.  A wrong second, a jump of 0.5 s or more, an unresolved second
or a failed minute withdraws T3 at once.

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
keeps describing T3's value as delivered, bias included.  No consumer subtracts the bias yet: at a T4
or T5 station the record learns T3's error from the judge's residuals, so a correction applied in the
judge would feed back into the record and erase the bias it measures.  That step needs its own
design.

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
`bias_applied`, `bias_correction_ms`, `t2_sigma_ms`, `t2_basis` and `withheld_references`.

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
