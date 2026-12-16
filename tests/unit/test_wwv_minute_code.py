"""WWV and WWVH broadcast the minute, the hour and the day on a 100 Hz tone.

Ticks repeat every second and the 800 ms marker repeats every minute, so
neither can show a plane wrong by whole minutes.  The time code can.
``read_minute_code`` answers with a reading or with None; None means "no
verdict", never "wrong".
"""

import datetime
from pathlib import Path

import numpy as np
import pytest

from hf_timestd.core.wwv_minute_code import MinuteCode, read_minute_code
from synth_ticks import make_tick_audio

SR = 24000
MIN = 1_800_000_000
REAL = Path(__file__).parents[1] / "fixtures" / "wwv_minute_code" / "real_minutes.npz"


def _coded(minute_utc):
    t = datetime.datetime.fromtimestamp(minute_utc, datetime.timezone.utc)
    return MinuteCode(t.hour * 60 + t.minute, t.timetuple().tm_yday)


def _audio(minute_utc, level=0.5, snr_db=10.0, delay=0.0125, **kw):
    """62 s that start 1 s before ``minute_utc``."""
    return make_tick_audio(62, SR, minute_utc - 1.0, {"WWV": delay}, snr_db=snr_db,
                           code_level=level, **kw)


@pytest.mark.parametrize("minute", [MIN, MIN + 59 * 60, MIN + 17 * 3600 + 420,
                                    MIN + 200 * 86400 + 23 * 3600 + 59 * 60])
def test_it_reads_minute_hour_and_day(minute):
    assert read_minute_code(_audio(minute), SR, 1.0125) == _coded(minute)


def test_no_tone_gives_no_reading():
    assert read_minute_code(_audio(MIN, level=0.0), SR, 1.0125) is None


def test_a_tone_buried_in_noise_gives_no_reading():
    assert read_minute_code(_audio(MIN, level=0.02, snr_db=0.0), SR, 1.0125) is None


def test_a_steady_100_hz_hum_gives_no_reading():
    t = np.arange(62 * SR) / SR
    audio = _audio(MIN, level=0.0) + 0.5 * np.sin(2 * np.pi * 100.0 * t)
    assert read_minute_code(audio, SR, 1.0125) is None


@pytest.mark.parametrize("off_s", [1, -1, 10, -10, 20, 30])
def test_a_frame_that_starts_at_another_second_gives_no_reading(off_s):
    """The position markers sit ten seconds apart, so a plane ten seconds
    off still finds most of them.  The empty second 0 gives it away."""
    audio = make_tick_audio(122, SR, MIN - 31.0, {"WWV": 0.0125}, snr_db=10.0, code_level=0.5)
    assert read_minute_code(audio, SR, 31.0125 + off_s) is None


def test_a_buffer_that_ends_before_the_hour_gives_no_reading():
    assert read_minute_code(_audio(MIN)[: 24 * SR], SR, 1.0125) is None


def test_a_buffer_that_misses_second_0_gives_no_reading():
    assert read_minute_code(_audio(MIN)[2 * SR:], SR, -0.9875) is None


@pytest.mark.parametrize("tau_s", [0.1, 0.15, 0.2, 0.3])
def test_one_second_lost_to_a_fade_gives_no_reading_rather_than_a_zero(tau_s):
    """A "1" that fades after 200 ms looks like a "0"."""
    audio = _audio(MIN + 60, snr_db=30.0)   # minute 1: second 10 carries a 1
    assert read_minute_code(audio, SR, 1.0125) == _coded(MIN + 60)
    a = int(11.0 * SR)
    fade = np.exp(-np.arange(SR) / SR / tau_s)
    audio[a:a + SR] *= fade
    assert read_minute_code(audio, SR, 1.0125) is None


# Real recordings: the demodulated envelope in 1 ms steps, AC0G-B4,
# September 2026.  The label in use then ran 50 to 75 ms late.
def test_a_real_strong_minute_reads_right():
    x = np.load(REAL)["b4_1803"].astype(float)
    assert read_minute_code(x, 1000, 0.075) == MinuteCode(18 * 60 + 3, 249)


def test_a_real_faded_minute_does_not_read_wrong():
    """01:03 UTC on 7 September.  In second 20 the tone fades out half way
    through a "1", and a reader that trusts the neighbouring seconds' level
    reads 00:03."""
    x = np.load(REAL)["b4_0103_faded"].astype(float)
    for off_ms in range(50, 100, 5):
        got = read_minute_code(x, 1000, off_ms / 1000)
        assert got is None or got.minute_of_day == 63


def test_a_real_minute_without_the_tone_gives_no_reading():
    x = np.load(REAL)["b4_20mhz_0101"].astype(float)
    for off_ms in range(0, 1000, 25):
        assert read_minute_code(x, 1000, off_ms / 1000) is None
