"""WWVB's carrier phase: the count, its breaks, and the recorder's part."""
import json
import math
import threading
from collections import deque
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from hf_timestd.core import core_recorder_v2 as crv
from hf_timestd.core.core_recorder_v2 import CoreRecorderV2
from hf_timestd.core.t3_shadow_record import T3ShadowRecord
from hf_timestd.core.wwvb_phase import BLOCK_S, WwvbPhaseTracker

FS = 4000
T0 = 1_798_290_000


def wwvb(seconds, cycles=lambda t: 0.0 * t, noise=0.0, lead=0.37, seed=1):
    """WWVB as it arrives: power drops on the second for 0.2, 0.5 or 0.8 s, the
    phase turns over 100 ms later for a 1, and the path adds ``cycles(t)``."""
    rng = np.random.default_rng(seed)
    n = int(seconds * FS)
    t = np.arange(n) / FS
    s = np.floor(t - lead).astype(int)
    into = t - lead - s
    low = rng.choice([0.2, 0.5, 0.8], s.max() + 2)[s]
    bit = rng.integers(0, 2, s.max() + 2)
    turned = np.where(into >= 0.1, bit[s], bit[s - 1])
    x = np.where(into < low, 0.14, 1.0) * np.exp(1j * (np.pi * turned + 2 * np.pi * cycles(t)))
    x = x + noise * (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / math.sqrt(2)
    return (1e-5 * x).astype(np.complex64)


def feed(tracker, x, rtp0=0, window=400, every=30, first=65):
    rows = []
    for end in range(first * FS, x.size + 1, every * FS):
        a = max(0, end - window * FS)
        rows += tracker.process(x[a:end], (rtp0 + a) % 2**32, T0 + end / FS)
    return rows


def test_every_ten_seconds_once_and_the_code_leaves_no_mark():
    rows = feed(WwvbPhaseTracker(FS), wwvb(605))
    t = [r["t"] for r in rows]
    assert set(np.diff(t)) == {BLOCK_S} and len(rows) >= 58
    assert np.ptp([r["cycles"] for r in rows]) < 1e-3
    assert {r["run"] for r in rows} == {rows[0]["run"]}
    assert not any(r["weak"] for r in rows) and min(r["agree"] for r in rows) > 0.99
    json.dumps(rows, allow_nan=False)
    assert abs(t[0] - (T0 + 0.37 + 5)) <= 1.0
    assert all(r["utc_minute"] % 60 == 0 and 0 <= r["t"] - r["utc_minute"] <= 60 for r in rows)


def test_the_count_carries_on_past_one_cycle_and_rises_for_an_earlier_arrival():
    """Sunrise: the path shortens by 1.5 cycles in half an hour."""
    rows = feed(WwvbPhaseTracker(FS), wwvb(1800, lambda t: 1.5 * t / 1800))
    rise = rows[-1]["cycles"] - rows[0]["cycles"]
    assert rise == pytest.approx(1.5 * (rows[-1]["t"] - rows[0]["t"]) / 1800, abs=0.003)


def test_the_rtp_counter_may_wrap():
    rows = feed(WwvbPhaseTracker(FS), wwvb(605), rtp0=2**32 - 200 * FS)
    assert set(np.diff([r["t"] for r in rows])) == {BLOCK_S}
    assert len({r["run"] for r in rows}) == 1 and np.ptp([r["cycles"] for r in rows]) < 1e-3


def test_a_restart_begins_a_new_run():
    tr = WwvbPhaseTracker(FS)
    a = tr.process(wwvb(65), 1000, T0 + 65)
    b = tr.process(wwvb(65, lambda t: 0.2 + 0 * t), 77, T0 + 165, restarted=True)
    assert a and b and a[0]["run"] != b[0]["run"]


def test_a_short_loss_keeps_the_count_and_a_long_one_does_not():
    x = wwvb(400, lambda t: 0.3 + t / 4000)
    for hole, runs in ((30, 1), (120, 2)):
        tr = WwvbPhaseTracker(FS)
        rows = tr.process(x[:100 * FS], 0, T0 + 100)
        at = (100 + hole) * FS
        rows += tr.process(x[at:at + 100 * FS], at, T0 + 200 + hole)
        assert len({r["run"] for r in rows}) == runs
        if runs == 1:
            assert rows[-1]["cycles"] - rows[0]["cycles"] == pytest.approx(
                (rows[-1]["t"] - rows[0]["t"]) / 4000, abs=0.002)


def test_noise_alone_gives_nothing():
    rng = np.random.default_rng(3)
    x = (rng.standard_normal(600 * FS) + 1j * rng.standard_normal(600 * FS)).astype(np.complex64)
    assert feed(WwvbPhaseTracker(FS), x) == []


def test_a_fade_into_noise_ends_the_run_rather_than_guess():
    x = wwvb(1500, noise=0.3)
    quiet = slice(500 * FS, 900 * FS)
    x[quiet] = wwvb(400, noise=0.3, seed=5) - wwvb(400, noise=0.0, seed=5)
    rows = feed(WwvbPhaseTracker(FS), x)
    assert len({r["run"] for r in rows if r["t"] < T0 + 480}) == 1
    after = {r["run"] for r in rows if r["t"] > T0 + 960}
    assert len(after) == 1 and after != {rows[0]["run"]}


def test_no_rtp_no_reading():
    tr = WwvbPhaseTracker(FS)
    assert tr.process(wwvb(65), None, T0) == []


# ── the recorder ──

def recorder(tmp_path, **cfg):
    cr = CoreRecorderV2.__new__(CoreRecorderV2)
    cr._wwvb_config = {"sample_rate": FS, **cfg}
    cr.output_dir = tmp_path
    cr._wwvb_buf, cr._wwvb_buf_samples = deque(), 0
    cr._wwvb_buf_lock = threading.Lock()
    cr._wwvb_anchor_rtp, cr._wwvb_first_sample_logged = None, True
    cr._wwvb_phase_broke = False
    cr._setup_wwvb_phase(FS)
    return cr


def rows_in(tmp_path):
    return [json.loads(line) for f in sorted((tmp_path / "wwvb_phase").glob("phase-*.jsonl"))
            for line in f.read_text().splitlines()]


def test_the_recorder_writes_the_rows_with_the_gpsdo_state(tmp_path):
    cr = recorder(tmp_path)
    cr._wwvb_phase_gpsdo = SimpleNamespace(discipline=lambda: ("locked", []))
    cr._note_wwvb_phase(wwvb(65), 5, datetime.fromtimestamp(T0 + 65, timezone.utc), False)
    rows = rows_in(tmp_path)
    assert len(rows) == 6 and {r["gpsdo"] for r in rows} == {"locked"}


def test_the_switch_turns_it_off(tmp_path):
    cr = recorder(tmp_path, phase=False)
    cr._note_wwvb_phase(wwvb(65), 5, datetime.fromtimestamp(T0 + 65, timezone.utc), False)
    assert not (tmp_path / "wwvb_phase").exists()


def test_a_failure_in_the_tracker_stays_there(tmp_path):
    cr = recorder(tmp_path)
    cr._wwvb_phase.process = lambda *a: 1 / 0
    cr._note_wwvb_phase(None, 5, datetime.now(timezone.utc), False)


@pytest.mark.parametrize("jump,broke", [(0, False), (400, False), (5 * FS, True), (-9000, True)])
def test_a_lost_packet_is_not_a_restart(tmp_path, monkeypatch, jump, broke):
    monkeypatch.setattr(crv, "resolve_batch_rtp", lambda q: q)
    cr = recorder(tmp_path)
    cr._side_channel_heard = lambda name: None
    cr._wwvb_on_samples(np.zeros(200, np.complex64), 10_000)
    cr._wwvb_on_samples(np.zeros(200, np.complex64), 10_200 + jump)
    assert cr._wwvb_phase_broke is broke


def test_the_decode_loop_hands_over_the_break_once(tmp_path):
    """The flag goes with the first snapshot after the break, and only that one."""
    cr = recorder(tmp_path)
    cr._wwvb_config.update(decode_interval_s=0.0, min_buffer_s=1.0)
    cr._wwvb_buf.append(np.zeros(2 * FS, np.complex64))
    cr._wwvb_buf_samples, cr._wwvb_anchor_rtp, cr._wwvb_phase_broke = 2 * FS, 0, True
    seen, stop = [], threading.Event()
    cr._wwvb_decode_stop, cr._wwvb_ledger, cr._wwvb_l1_writer = stop, None, None

    def note(iq, rtp, now, broke):
        seen.append(broke)
        if len(seen) == 2:
            stop.set()
    cr._note_wwvb_phase = note
    cr._wwvb_decode_loop()
    assert seen == [True, False]
