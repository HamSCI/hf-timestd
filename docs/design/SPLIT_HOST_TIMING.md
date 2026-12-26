# Timing when radiod runs on another machine

**Status:** design for review, 2026-12-26.  Stage 1 runs on AC0G-B2 and only writes a log.  Nothing
reads it yet.
**Question (Michael Hauan):** a radiod-only computer feeds clients on a second computer.  What
timing design works there, when the TS-1 works, when it fails, and at a station that has none?

## What we want

At my shack a small N100 computer called Firebat runs one RX888 receiver and nothing else.  A second
computer, B2, records and decodes what Firebat sends.  Every recording needs a UTC label.  Today
B2's timing covers a different receiver, B1A, so the programs that listen to Firebat have none of
their own.

We want one design that gives those programs a UTC label and an honest uncertainty, and that also
serves the ordinary station where everything runs on one machine.

## The principle

**The machine that sees the samples arrive measures.  One judge per radiod decides.  Everything
gets stated on radiod's sample counter.**

radiod numbers every sample the receiver takes.  Suppose we know that sample 1,000,000,000 arrived
at 16:00:00 UTC.  The receiver takes 129,600,000 samples a second, steered by a GPS-disciplined
oscillator (GPSDO), so we know the time of every other sample until radiod restarts or loses some.
We call that one pairing, a sample number and its UTC, the *registration*.  Finding it and checking
it makes up the whole job.

The [measurement model](MEASUREMENT_MODEL.md) already says this: one ruler, one registration.  This
document applies it to two machines.

The client machine's clock plays no part.  Samples cross a network and wait in buffers before they
reach it, so its clock can only say when they turned up.

## Who measures what

```mermaid
flowchart LR
  subgraph R[radiod's machine: measures]
    A[radiod: sample counter, TS-1 edge]
    C[host clock, set by LAN or WAN time]
  end
  subgraph K[client machine: decides and uses]
    J[one judge for this radiod]
    P[clients]
  end
  A -- "edge at sample N" --> J
  C -- "clock read T at sample N" --> J
  A -- "WWV, WWVH, BPM, WWVB samples" --> J
  A -- "samples, each channel tied to the counter" --> P
  J -- registration --> P
```

| Source | What it says | Where the measuring happens | Today |
|---|---|---|---|
| TS-1 pulse (T6) | the edge fell on sample N | radiod | works, in radiod's status |
| GPS time server on the LAN (T4), internet time (T2) | the clock read T at sample N | radiod's machine | only beside a TS-1 report; see step 2 |
| WWV, WWVH, BPM (T3) | a tick arrived at sample N, less its travel time | client machine, from radiod's streams | works on the counter, for one radiod per machine |
| WWVB, HFDL, CODAR chirps | the same | client machine | compare only, until each proves itself |

An HFDL or chirp time must never help set the registration that we then use to test it.

## What already exists

I found more here than I expected, so this design connects parts more than it adds them.

- **radiod reports the TS-1 edge itself.**  Each channel's status also carries an exact tie between
  that channel's RTP timestamps and the sample counter.  B2 receives both over the network.
- **T3 already registers against the counter,** in `core/t3_registration_anchor.py`, with no host
  clock involved.  An older path does not: `authority.json` publishes T3 as a correction to the host
  clock.  METROLOGY.md §4.5 warns that this fails when radiod runs elsewhere.  Clients of a remote
  radiod must not use that number.
- **The judge exists as a library.**  [`src/hf_timestd/estimator/`](STATION-TIMING-ESTIMATOR.md)
  weighs statements of the form "sample N carried UTC T, give or take s", refuses bad ones, and
  reports what it refused.  It reads no host clock.  No service uses it yet.
- **Clients already read a registration file,** `t6-anchor.json`.  It names its radiod, and it holds
  one sample number and its UTC.

## What happens when a source fails

1. **The TS-1 goes quiet and the counter runs on.**  Keep the registration.  Its uncertainty grows
   with age, at a rate set by how well the oscillator holds.  The other sources check it and don't
   replace it.  A LAN clock good to a millisecond has nothing to teach a registration that was good
   to a microsecond an hour ago.
2. **The counter breaks:** radiod restarted, or samples went missing.  radiod marks this with a new
   *input epoch* number.  The old registration dies at once.  The judge starts again from whatever
   sources it has, and weighs each by its demonstrated error, not by its rank.
3. **There never was a TS-1.**  The same as case 2, without the TS-1 row.
4. **Nothing good enough remains.**  The judge says so, publishes no registration, and gives the
   reason.  Clients go on recording and mark the data.  Because the counter and the epoch go into
   the record, a later registration can still label it.
5. **Two sources disagree.**  Report both and move nothing.  We expose a timing fault; we never
   quietly correct one.

A tick or a pulse says where a second begins, and not which second.  Naming it takes a clock good to
better than half a second.  Any network time will do.  A station with no network needs the WWV time
code for that.

## The steps

**Step 1.  Register Firebat from its own TS-1 reports, and log it.**  Built with this document.
`core/pilot_registration.py` holds the arithmetic, and `scripts/radiod_pilot/registration_log.py`
runs it on B2.

**Step 2.  Let radiod's machine state its clock against the counter.**  radiod pairs the two today
only inside a TS-1 report.  The older pair it sends on every channel, GPS_TIME with RTP_TIMESNAP,
does not describe a single moment, and we have measured it many milliseconds off.  A station with no
TS-1 therefore needs a small change to radiod: send the clock reading and the sample count, taken
together, on every channel.  We would offer that to Phil Karn, as with the TS-1 detector.
radiod's machine must also report how good its clock is, which `chronyc` knows.

**Step 3.  Run the judge once per radiod.**  hf-timestd runs once per machine and carries about 47
fixed paths under `/var/lib/timestd`.  So I suggest a small separate service for each radiod, built
on the estimator library, and not a second hf-timestd.  It would run in shadow first and publish
nothing.

**Step 4.  Publish one registration file per radiod.**  Same content as `t6-anchor.json`, one file
for each radiod, on each client machine.  A client looks up the radiod it listens to and refuses a
file that names another.  With several client machines, one judge decides and sends the result to the
others, so they can't disagree.  The client contract (§18.3) already allows this.  We have no
transport for it yet.

**Step 5.  Bring in T3 for a remote radiod.**  The tick code must run against that radiod's WWV
channels.  Test it by withholding the TS-1 from the judge (`withhold_tiers` does this today) and
comparing the answer with the TS-1.

**Step 6.  Move clients over, one at a time.**  chirp-recorder first: it already refuses a T6 anchor
that names another radiod.

HFDL and chirps join as witnesses after that, each on the strength of its own record.

## What step 1 measures

It asks radiod for one channel on the TS-1 pilot, turns the detector on, and logs each report, one
every 30 s.  Three questions:

- **Does the registration hold?**  Each new edge should land where the last one predicts.  A slow
  drift, a sudden step and a lost lock each show in the log under their own names.
- **How good would the LAN clock be, if the TS-1 went away?**  Each report also carries Firebat's
  clock at the edge.  The difference is what T4 would offer there.
- **Does it agree with B1A?**  Both receivers hear the same TS-1 and take their rate from the same
  oscillator.  The two counters start at different moments, so their registrations can't match.
  What we can test is that the difference between them stays constant.

What it can't show: the true delay from the TS-1 to the converter, and any error that both receivers
share.

One trap for whoever joins these parts.  `pilot_registration` names the sample that the converter
took.  `t6-anchor.json` uses an index that sits 17.5 ms away from it on this receiver, for reasons
that `hamsci_dsp/counter_map.py` explains.  Either works alone.  Mixing them puts 17.5 ms into every
label, so step 4 must convert once, in one place, with a test.

## Open questions

- Should the detector's channel belong to radiod's own configuration, or to the client that asks
  for it?  Step 1 asks from B2, so the detector stops when B2 does.
- How fast should the uncertainty grow while we hold a registration without the TS-1?  Step 1's log
  should answer that for Firebat's oscillator.
- Does this fit KFS, where one computer holds the TS-1 and four receivers hear it?  I believe it
  does, with one judge for each radiod.

None of this restores B1B's data at PSWS.  That needs something to record its WWV channels, which is
separate work.
