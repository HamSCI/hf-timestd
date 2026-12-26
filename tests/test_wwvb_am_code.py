"""The AM code as an independent check on the phase code."""

import datetime as dt
import json

import numpy as np
import pytest

from hf_timestd.core.wwvb_am_code import MARKER, parse_am_frame, read_am_minute
from hf_timestd.core.wwvb_demod import decode_extended_iq, decode_iq
from hf_timestd.core.wwvb_extended import symbol_bits
from hf_timestd.core.wwvb_fusion import frame_is_credible
from hf_timestd.core.wwvb_ledger import WwvbLedger
from hf_timestd.core.wwvb_protocol import encode_time_frame

SR = 4000.0
UTC = dt.timezone.utc
WHEN = dt.datetime(2026, 12, 26, 12, 48, tzinfo=UTC)

# 2026-12-26 12:48 is day 360.  Written out by hand from NIST's layout:
# minute 48 = 40+8, hour 12 = 10+2, day 360 = 200+100+40+20, year 26 = 20+4+2.
ONES = {1, 5, 13, 17, 22, 23, 26, 27, 47, 51, 52, 36, 38}
MARKS = {0, 9, 19, 29, 39, 49, 59}
SYMBOLS = [MARKER if k in MARKS else int(k in ONES) for k in range(60)]


def signal(pm_bits, am, *, noise=0.0, seed=0, lead=3, tail=4):
    """Power falls on the second; the phase flips 100 ms later."""
    pm = [0] * lead + list(pm_bits) + [1] * tail
    am = [0] * lead + list(am) + [0] * tail
    n = int(len(pm) * SR)
    amp, sign = np.ones(n), np.ones(n)
    for k, (b, a) in enumerate(zip(pm, am)):
        s = int(k * SR) + 16  # 4 ms of path delay
        amp[s:s + int((0.2, 0.5, 0.8)[a] * SR)] = 0.141
        sign[s + 400:] = -1.0 if b else 1.0
    rng = np.random.default_rng(seed)
    z = amp * sign * np.exp(0.7j)
    z = z + noise * (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / 2 ** 0.5
    return z.astype(np.complex64), lead * SR + 16


def test_layout():
    assert parse_am_frame(SYMBOLS) == WHEN


@pytest.mark.parametrize("k,v", [(9, 0), (12, MARKER), (10, 1)])
def test_a_broken_layout_reads_as_nothing(k, v):
    bad = list(SYMBOLS)
    bad[k] = v
    assert parse_am_frame(bad) is None


@pytest.mark.parametrize("noise", [0.0, 0.5, 2.0])
def test_read_from_signal(noise):
    iq, s0 = signal(encode_time_frame(WHEN), SYMBOLS, noise=noise)
    assert read_am_minute(iq, s0, SR) == WHEN


def test_incomplete_minute():
    iq, s0 = signal(encode_time_frame(WHEN), SYMBOLS)
    assert read_am_minute(iq[: int(50 * SR)], s0, SR) is None


def _frame(pm_when):
    iq, _ = signal(encode_time_frame(pm_when), SYMBOLS, noise=0.2)
    return decode_iq(iq, SR).frames[0]


def test_agreement_needs_no_clock():
    f = _frame(WHEN)
    assert f.am_minute == WHEN
    assert frame_is_credible(f, now=WHEN + dt.timedelta(days=900))


def test_disagreement_condemns_the_frame_even_when_the_clock_likes_it():
    f = _frame(WHEN + dt.timedelta(minutes=1))
    assert not frame_is_credible(f, now=WHEN + dt.timedelta(minutes=1))


def test_unreadable_am_falls_back_on_the_clock():
    import dataclasses
    f = dataclasses.replace(_frame(WHEN), am_minute=None)
    assert frame_is_credible(f, now=WHEN)
    assert not frame_is_credible(f, now=WHEN + dt.timedelta(hours=1))


def test_six_minute_symbol_from_signal_to_ledger(tmp_path):
    iq, s0 = signal(symbol_bits(53), SYMBOLS * 6, noise=1.0, lead=20, tail=20)
    got = decode_extended_iq(iq, SR)
    assert (got.symbol.number, got.symbol.minute_of_day) == (53, 13 * 60 + 10)
    assert got.fit.seconds_used > 300
    assert got.start_sample == pytest.approx(s0, abs=1.0)
    led = WwvbLedger(tmp_path)
    led.record_extended(ts=WHEN, detected=got)
    led.close()
    row = json.loads(next(tmp_path.glob("*.jsonl")).read_text())
    assert (row["kind"], row["symbol"], row["minute_of_day"]) == ("extended", 53, 790)


def test_ordinary_minutes_are_not_a_six_minute_symbol():
    bits = [b for m in range(6) for b in encode_time_frame(WHEN + dt.timedelta(minutes=m))]
    iq, _ = signal(bits, SYMBOLS * 6, noise=0.5, lead=20, tail=20)
    assert decode_extended_iq(iq, SR) is None
