"""A plane wrong by several seconds, or by whole minutes, must not stand.

The host clock names T3's whole second after a radiod restart.  Until these
checks the marker search looked 1.5 s either side of the label, so an error
of 2 s or more passed as verified, and an error of exactly one minute looked
perfect.  Both checks refuse the plane and say by how much; neither moves it.
"""

import logging

import numpy as np
import pytest

from hf_timestd.core import registration_acquirer as ra
from hf_timestd.core.registration_acquirer import (
    RegistrationAcquirer, marker_anywhere, residuals_for_verify)
from synth_ticks import label_timing, make_tick_audio

SR = 24000
MIN = 1_800_000_000
D = {"WWV": 0.0125}


def _live(k, late_s, **kw):
    """The live ring's minute k: 60 s that start on the LABEL's minute,
    when the label runs ``late_s`` late."""
    t0 = MIN + 60 * k - late_s
    kw.setdefault("snr_db", 20.0)
    return make_tick_audio(60, SR, t0, D, seed=7 + k, **kw), t0


class _Run:
    def __init__(self):
        self.acq = RegistrationAcquirer("SHARED_10000", SR)
        self.trail = []          # per minute: (plane error s or None, verified)

    def minute(self, k, late_s, edit=None, **kw):
        audio, t0 = _live(k, late_s, **kw)
        if edit is not None:
            audio = edit(audio, t0)
        rtp, m = 1_000_000 + k * 60 * SR, MIN + 60 * k
        acq = self.acq
        acq.offer_minute(audio, label_timing(t0, late_s, SR), rtp, m, D, "ep-1")
        res = residuals_for_verify(acq.measure_minute(audio, rtp, m, D))
        if acq.registration is not None and res:
            (acq.corroborate if acq.registration.verified else acq.verify)(res)
        reg = acq.registration
        self.trail.append((None, False) if reg is None else
                          (reg.sample0_utc_for(rtp) - t0, reg.verified))
        return self

    def minutes(self, n, late_s, start=0, **kw):
        for k in range(start, start + n):
            self.minute(k, late_s, **kw)
        return self


def _loud(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING and "refused" in r.getMessage()]


# ── check 1: the marker, anywhere in the minute ────────────────────
@pytest.mark.parametrize("late_s", [2.0, -2.0, 3.0, 10.0, -10.0, 29.0, 40.0])
def test_a_marker_elsewhere_in_the_minute_refuses_the_plane(late_s, caplog):
    caplog.set_level(logging.INFO)
    run = _Run().minutes(12, late_s)
    assert all(t[0] is None for t in run.trail[6:]), run.trail
    said = _loud(caplog)
    assert len(said) == 1, said
    shown = (late_s + 30) % 60 - 30
    assert f"{shown:+.0f} s" in said[0] and "minute marker" in said[0]
    # Expose, never correct: no plane ever moved towards the truth.
    assert all(abs(t[0] - late_s) < 0.1 for t in run.trail if t[0] is not None)


@pytest.mark.parametrize("late_s", [0.0, 0.25, 0.9, 1.4])
def test_small_label_errors_still_acquire_the_true_plane(late_s, caplog):
    run = _Run().minutes(6, late_s, code_level=0.5)
    err, verified = run.trail[-1]
    assert verified and abs(err) < 0.002
    assert not _loud(caplog)


def test_no_marker_heard_is_no_verdict():
    run = _Run().minutes(8, 0.0, marker=False)
    assert run.trail[-1][1] is True


def _harmonic(audio, t0):
    """WWV's 500 Hz tone, seconds 1 to 45, comes out of an envelope
    detector with a 1000 Hz harmonic; WWV blanks it around each tick."""
    t = np.arange(len(audio)) / SR
    utc = t0 + t
    s = np.floor(utc) % 60
    f = utc % 1.0
    on = (s >= 1) & (s < 45) & (f > 0.040) & (f < 0.990)
    return audio + 0.6 * on * np.cos(2 * np.pi * 1000.0 * t)


def test_a_long_tone_is_not_a_marker():
    audio, t0 = _live(0, 0.0, marker=False)
    env = ra.band_envelopes(_harmonic(audio, t0), SR)[ra.BAND_OF_STATION["WWV"]]
    assert marker_anywhere(env, SR) is None


def test_a_true_plane_survives_a_long_tone_with_the_marker_faded(caplog):
    run = _Run().minutes(4, 0.0)
    for k in range(4, 10):
        run.minute(k, 0.0, edit=_harmonic, marker=False)
    assert run.trail[-1][1] is True
    assert not _loud(caplog)


def test_one_minute_of_a_stray_marker_refuses_nothing(caplog):
    def stray(audio, t0):
        i = int((20.0125 - (t0 % 60)) % 60 * SR)
        t = np.arange(int(0.8 * SR)) / SR
        audio[i:i + len(t)] += np.cos(2 * np.pi * 1000.0 * t)
        return audio

    run = _Run().minutes(4, 0.0)
    run.minute(4, 0.0, edit=stray, marker=False)
    run.minute(5, 0.0, marker=False)
    run.minute(6, 0.0, edit=stray, marker=False)
    assert run.trail[-1][1] is True
    assert not _loud(caplog)


@pytest.mark.parametrize("at_s", [0.2, 1.0, 5.0, 33.0, 57.0, 59.1])
def test_marker_anywhere_finds_the_onset(at_s):
    audio = make_tick_audio(60, SR, MIN - at_s, {"WWV": 0.0}, snr_db=20.0)
    env = ra.band_envelopes(audio, SR)[ra.BAND_OF_STATION["WWV"]]
    onset_s, snr_db = marker_anywhere(env, SR)
    assert onset_s == pytest.approx(at_s, abs=0.003)
    assert snr_db > 20


# ── check 2: the time code ─────────────────────────────────────────
@pytest.mark.parametrize("late_s,says", [
    (60.0, "+1 min"), (-60.0, "-1 min"), (3600.0, "+60 min"),
    (86400.0, "+1440 min"),
])
def test_a_code_that_names_another_minute_refuses_the_plane(late_s, says, caplog):
    run = _Run().minutes(12, late_s, code_level=0.5)
    assert all(t[0] is None for t in run.trail[7:]), run.trail
    said = _loud(caplog)
    assert len(said) == 1, said
    assert says in said[0] and "time code" in said[0]
    assert all(abs(t[0] - late_s) < 0.1 for t in run.trail if t[0] is not None)


def test_a_minute_and_a_second_off_ends_refused(caplog):
    """The marker condemns the odd second first; the code then condemns the
    minute, and the refusal must hold across the second's repair."""
    run = _Run().minutes(20, 61.0, code_level=0.5)
    assert all(t[0] is None for t in run.trail[12:]), run.trail
    assert len(_loud(caplog)) == 1


def test_without_a_readable_code_a_whole_minute_passes_as_before():
    run = _Run().minutes(8, 60.0)
    assert run.trail[-1][1] is True


def _scripted(monkeypatch, offsets):
    """The reader's answer each time it is asked, as minutes from the true
    one; None for no reading.  After the script: no reading."""
    from hf_timestd.core.wwv_minute_code import MinuteCode
    import datetime
    it = iter(offsets)
    now = {}

    def read(audio, sr, second0_s):
        off = next(it, None)
        if off is None:
            return None
        t = datetime.datetime.fromtimestamp(now["m"] + 60 * off, datetime.timezone.utc)
        return MinuteCode(t.hour * 60 + t.minute, t.timetuple().tm_yday)

    monkeypatch.setattr(ra, "read_minute_code", read)
    return now


@pytest.mark.parametrize("readings,refused", [
    ([-60, -60, -60], True),
    ([-60, None, -60, None, -60], True),          # silence breaks nothing
    ([-60, -60, None, None, None], False),        # two are not enough
    ([-60, -60, 0, -60, -60], False),             # a match starts again
    ([-60, 480, -60, 1, -60], False),             # misreads scatter
])
def test_three_like_readings_and_no_match_between(readings, refused, monkeypatch):
    run = _Run().minutes(4, 0.0)
    assert run.trail[-1][1] is True
    now = _scripted(monkeypatch, readings)
    for k in range(4, 4 + len(readings)):
        now["m"] = MIN + 60 * k
        run.minute(k, 0.0)
    assert (run.acq.registration is None) is refused


# ── the refusal's life ─────────────────────────────────────────────
def test_a_refusal_ends_when_the_label_moves():
    run = _Run().minutes(8, 10.0)
    assert run.trail[-1][0] is None
    run.minutes(6, 0.0, start=8)
    err, verified = run.trail[-1]
    assert verified and abs(err) < 0.002


def test_a_false_code_refusal_ends_when_the_code_agrees(monkeypatch):
    run = _Run().minutes(4, 0.0, code_level=0.5)
    real = ra.read_minute_code
    now = _scripted(monkeypatch, [-60, -60, -60])
    for k in range(4, 7):
        now["m"] = MIN + 60 * k
        run.minute(k, 0.0, code_level=0.5)
    assert run.acq.registration is None
    monkeypatch.setattr(ra, "read_minute_code", lambda *a: None)
    run.minutes(4, 0.0, start=7, code_level=0.5)
    assert run.acq.registration is None, "silence must not lift a refusal"
    monkeypatch.setattr(ra, "read_minute_code", real)
    run.minutes(4, 0.0, start=11, code_level=0.5)
    assert run.trail[-1][1] is True


def test_a_siblings_plane_on_the_refused_spot_is_refused_too():
    run = _Run().minutes(8, 10.0)
    acq, rtp = run.acq, 1_000_000 + 8 * 60 * SR
    t0 = MIN + 480 - 10.0

    def plane(err):
        return ra.Registration(counter_epoch_id="ep-1", rtp_ref=rtp, utc_ref=t0 + err,
                               sample_rate=SR, sigma_ms=1.0)

    assert acq.refuses(plane(10.0), rtp) is True
    assert acq.refuses(plane(0.0), rtp) is False
    assert RegistrationAcquirer("X", SR).refuses(plane(10.0), rtp) is False


def test_a_day_off_stays_refused_while_the_day_goes_unread(monkeypatch):
    """The clock digits match on a plane exactly one day off.  Only a
    reading that includes the day may end that refusal."""
    run = _Run().minutes(8, 86400.0, code_level=0.5)
    assert run.acq.refused_by == "time code"
    real = ra.read_minute_code

    def no_day(*a):
        code = real(*a)
        return None if code is None else code._replace(day_of_year=None)

    monkeypatch.setattr(ra, "read_minute_code", no_day)
    run.minutes(6, 86400.0, start=8, code_level=0.5)
    assert run.acq.registration is None
    assert run.acq.refused_by == "time code"


def test_a_refusal_outlasts_the_counters_signed_reach(monkeypatch):
    """25 hours at 24 kHz is past 2**31 samples.  A channel that hears
    nothing that long must still know the plane it refused."""
    run = _Run().minutes(8, 10.0)
    acq = run.acq
    assert acq.refused_by == "minute marker"
    monkeypatch.setattr(acq, "_try_acquire", lambda delays: None)  # no tick heard
    silent = np.zeros(SR)
    last = 8 + 25 * 60
    for k in range(8, last, 30):
        rtp = (1_000_000 + k * 60 * SR) % 2**32
        t0 = MIN + 60 * k - 10.0
        acq.offer_minute(silent, label_timing(t0, 10.0, SR), rtp, MIN + 60 * k, D, "ep-1")
    rtp = (1_000_000 + last * 60 * SR) % 2**32
    plane = ra.Registration(counter_epoch_id="ep-1", rtp_ref=rtp,
                            utc_ref=MIN + 60 * last, sample_rate=SR, sigma_ms=1.0)
    assert acq.refuses(plane, rtp) is True
