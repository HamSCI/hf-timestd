# T6 pilot frequency from radiod's sample rate

Decided 2026-12-02 (Michael), for v3.96.  Ledger: `t6-pilot-frequency-from-rate`.

## The fault

The TS-1 injects its BPSK PPS pilot at 84.225 MHz, above the RX888's Nyquist
limit.  The ADC folds it down to an alias that depends on the ADC rate:

| ADC rate | Alias | Spectrum |
|---|---|---|
| 129.6 Msps | 45.375 MHz | mirrored |
| 64.8 Msps | 19.425 MHz | upright |

The recorder tuned T6 to `[timing.t6_pps] frequency_hz`, written once at setup.
On 2026-12-02 Rob moved the KFS RX888s from 129.6 to 64.8 Msps to save CPU.
KFS-MAIN kept asking radiod for 45.375 MHz, above the new 32.4 MHz Nyquist
edge.  T6 heard nothing and said nothing about why.  More sites may make the
same trade: at 64.8 Msps a station loses 6 m but keeps the PPS.

## The rule

At T6 start the recorder works the pilot out from what radiod reports:

    pilot = alias(tx_hz, input_samprate)

- `input_samprate` comes from radiod's status (`frontend.input_samprate`),
  read by polling a channel the recorder already runs.
- `tx_hz` comes from `[timing.t6_pps] tx_hz`, default 84 225 000 (the fleet's
  TS-1 setting; a TS-1 can be set to other frequencies).
- `frequency_hz`, when present, becomes a declaration.  If it disagrees with
  the derived pilot the recorder logs a WARNING naming both and tunes the
  derived one.
- If radiod cannot be asked, the recorder falls back to `frequency_hz`; with
  neither, to the alias at 129.6 Msps, logged as a guess.

## When the rate changes underneath

Changing the RX888 rate restarts radiod, and sigmond restarts its consumers
after radiod, so the recorder normally resolves afresh.  As a guard, the 60 s
counter-map refresh already reads `input_samprate` for the T6 channel.  When
the alias at that rate differs from the tuned pilot on two refreshes in a row,
the recorder logs an ERROR and stops cleanly; systemd (`Restart=always`)
starts it again, and start-up tunes the new alias.  It does this at most once
per 10 minutes of uptime, so a radiod that cannot be read at start-up can't
drive a restart loop.

## The authority's front-end probe

`timestd-authority-manager` finds the T6 channel by frequency (SSRCs are
hash-assigned; never computed).  It now matches any of: the configured
`frequency_hz`, and the alias of `tx_hz` at 64.8 and at 129.6 Msps.  Only
one of those can exist on a given radiod, because the other sits above
Nyquist.

## Not changed

- The detector, the channel filter and the 96 kHz channel rate.
- `ts1-probe.sh` and `setup-station.sh` still write `frequency_hz`; it now
  serves as the operator's declaration.
- The chain-delay probe tool keeps reading `frequency_hz` (a manual tool, run
  with the operator present).
