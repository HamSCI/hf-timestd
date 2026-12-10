"""t6-anchor.json: the live T6 tie hf-timestd publishes for its clients.

The round-trip test reads the file through hamsci-dsp's own reader, so the
writer produces exactly what the reader accepts.
"""
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "unit"))   # synth_origins

from synth_origins import ILEN, counter_map_for, olen_for, rtp_at  # noqa: E402

from hf_timestd.core.native_anchor import NativeAnchor  # noqa: E402
from hf_timestd.core.t6_anchor_publisher import (  # noqa: E402
    CounterEpochIdHolder, T6AnchorPublisher, build_t6_anchor, write_t6_anchor,
)

F_IN = 64_800_000
U0_NS = 1_800_000_000 * 10**9          # UTC of input sample 0
T6_K0 = 40
O6 = olen_for(96_000)


@pytest.fixture
def fake_map():
    return counter_map_for(T6_K0, 96_000)


@pytest.fixture
def fake_anchor():
    """A 96 kHz anchor 4 ms (384 samples) into input block 102."""
    block = 102
    rtp = (rtp_at(block, T6_K0, O6) + 384) % 2**32
    idx = block * ILEN + 384 * ILEN // O6
    utc = U0_NS + idx * 10**9 // F_IN
    return NativeAnchor(anchor_rtp=rtp, anchor_utc_ns=utc, sample_rate_hz=96_000,
                        chain_delay_ns=0, captured_at_utc_ns=utc,
                        captured_via_tier="T5")


def _kw(fake_anchor, fake_map, **over):
    kw = dict(anchor=fake_anchor, t6_map=fake_map, authoritative=True,
              authority_state="AUTHORITATIVE", sigma_ns=150.0,
              counter_epoch_id="pair-1", radiod_status="b4",
              now_utc_iso="2026-11-19T12:00:00Z")
    kw.update(over)
    return kw


def test_null_index_unless_authoritative(fake_anchor, fake_map):
    d = build_t6_anchor(**_kw(fake_anchor, fake_map, authoritative=False,
                              authority_state="DEGRADED",
                              radiod_status="b4-status.local"))
    assert d["anchor_input_index"] is None and d["t6_authority_state"] == "DEGRADED"


def test_measured_sigma_else_assumed(fake_anchor, fake_map):
    m = build_t6_anchor(**_kw(fake_anchor, fake_map, sigma_ns=150.0))
    assert m["a_level_provenance"] == "measured" and m["u_epoch_ns"] == 150.0
    a = build_t6_anchor(**_kw(fake_anchor, fake_map, sigma_ns=None))
    assert (a["u_epoch_ns"], a["a_level_provenance"]) == (230.0, "assumed")
    assert a["anchor_utc_ns"] == fake_anchor.anchor_utc_ns
    assert isinstance(a["anchor_utc_ns"], int)
    assert (a["k"], a["p"]) == (2.0, None)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0])
def test_corrupt_sigma_withholds_the_index(fake_anchor, fake_map, bad):
    d = build_t6_anchor(**_kw(fake_anchor, fake_map, sigma_ns=bad))
    assert d["anchor_input_index"] is None
    assert (d["u_epoch_ns"], d["a_level_provenance"]) == (230.0, "assumed")


def test_corrupt_sigma_warns_once(tmp_path, fake_anchor, fake_map, caplog):
    pub = T6AnchorPublisher(path=tmp_path / "a.json", mono_fn=iter(range(0, 1000, 61)).__next__)
    kw = _kw(fake_anchor, fake_map, sigma_ns=float("nan"))
    kw.pop("now_utc_iso")
    with caplog.at_level("WARNING"):
        pub.maybe_publish(**kw)
        pub.maybe_publish(**kw)
    assert len([r for r in caplog.records if "corrupt sigma" in r.message]) == 1


def test_status_and_address_kept(fake_anchor, fake_map):
    d = build_t6_anchor(**_kw(fake_anchor, fake_map,
                              radiod_status="b4-status.local",
                              radiod_address="10.0.0.5"))
    assert d["radiod_status"] == "b4-status.local"
    assert d["radiod_address"] == "10.0.0.5"


def test_written_world_readable(tmp_path):
    p = tmp_path / "t6-anchor.json"
    write_t6_anchor({"schema": 1}, p)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o644
    assert json.loads(p.read_text()) == {"schema": 1}
    assert [x.name for x in tmp_path.iterdir()] == ["t6-anchor.json"]


STAMP_S = int(datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc).timestamp())


def test_round_trip_through_the_hamsci_dsp_reader(tmp_path, fake_anchor, fake_map):
    from hamsci_dsp.t6_anchor import read_t6_anchor
    d = build_t6_anchor(**_kw(fake_anchor, fake_map))
    p = tmp_path / "t6-anchor.json"
    write_t6_anchor(d, p)
    a = read_t6_anchor(p, now_ns=(STAMP_S + 30) * 10**9)   # 30 s after the stamp
    assert a is not None
    assert a.utc_ns_at(a.anchor_input_index) == fake_anchor.anchor_utc_ns
    assert (a.radiod_status, a.counter_epoch_id) == ("b4", "pair-1")
    assert (a.input_samprate, a.u_epoch_ns, a.k, a.p) == (F_IN, 150.0, 2.0, None)
    assert a.input_epoch_gps_s == fake_map.input_epoch_gps_s
    assert a.a_level_provenance == "measured"


def test_non_authoritative_reads_as_none(tmp_path, fake_anchor, fake_map):
    from hamsci_dsp.t6_anchor import read_t6_anchor
    d = build_t6_anchor(**_kw(fake_anchor, fake_map, authoritative=False,
                              authority_state="DEGRADED"))
    p = tmp_path / "t6-anchor.json"
    write_t6_anchor(d, p)
    assert read_t6_anchor(p, now_ns=(STAMP_S + 1) * 10**9) is None


def test_publisher_writes_once_a_minute(tmp_path, fake_anchor, fake_map):
    now = [1000.0]
    p = tmp_path / "t6-anchor.json"
    pub = T6AnchorPublisher(path=p, mono_fn=lambda: now[0])
    kw = _kw(fake_anchor, fake_map)
    kw.pop("now_utc_iso")
    assert pub.maybe_publish(**kw) is True
    now[0] += 30
    assert pub.maybe_publish(**kw) is False
    now[0] += 31
    assert pub.maybe_publish(**kw) is True


def test_publisher_write_failure_logs_on_change_only(tmp_path, fake_anchor, fake_map, caplog):
    now = [0.0]
    d = tmp_path / "sub"
    pub = T6AnchorPublisher(path=d / "t6.json", mono_fn=lambda: now[0])
    kw = _kw(fake_anchor, fake_map)
    kw.pop("now_utc_iso")
    with caplog.at_level("INFO"):
        assert pub.maybe_publish(**kw) is False
        n = len(caplog.records)
        assert n == 1 and caplog.records[0].levelname == "WARNING"
        now[0] += 61
        assert pub.maybe_publish(**kw) is False
        assert len(caplog.records) == n          # nothing new
        d.mkdir()
        now[0] += 61
        assert pub.maybe_publish(**kw) is True
        assert caplog.records[-1].levelname == "INFO"
    assert pub.write_failures == 2


def test_epoch_id_held_for_the_run(fake_map):
    h = CounterEpochIdHolder()
    good = {"counter_epoch_id": "pair-9",
            "counter_map": {"input_epoch_gps_s": fake_map.input_epoch_gps_s}}
    first = h.get(fake_map, None, None)             # no summary yet
    assert first.startswith("input-")
    for summ, age in [(good, 10.0), (None, None), (good, 10.0)]:
        assert h.get(fake_map, summ, age) == first  # never flips mid-run


def test_epoch_id_takes_fresh_registration_then_holds(fake_map):
    h = CounterEpochIdHolder()
    good = {"counter_epoch_id": "pair-9",
            "counter_map": {"input_epoch_gps_s": fake_map.input_epoch_gps_s}}
    assert h.get(fake_map, good, 10.0) == "pair-9"
    assert h.get(fake_map, None, None) == "pair-9"
    assert h.get(fake_map, good, 10.0) == "pair-9"


def test_stale_or_other_epoch_summary_is_refused(fake_map):
    good = {"counter_epoch_id": "pair-9",
            "counter_map": {"input_epoch_gps_s": fake_map.input_epoch_gps_s}}
    assert CounterEpochIdHolder().get(fake_map, good, 500.0).startswith("input-")
    other = {"counter_epoch_id": "pair-9",
             "counter_map": {"input_epoch_gps_s": fake_map.input_epoch_gps_s + 3600}}
    assert CounterEpochIdHolder().get(fake_map, other, 10.0).startswith("input-")


def test_new_epoch_gets_its_own_id(fake_map):
    h = CounterEpochIdHolder()
    a = h.get(fake_map, None, None)
    m2 = counter_map_for(T6_K0, 96_000, epoch_gps_s=fake_map.input_epoch_gps_s + 7200)
    b = h.get(m2, None, None)
    assert a != b and h.get(m2, None, None) == b


# ---- publish on change (CODAR diagnosis 2026-12-10, fix step 1) -------------------------
# A reader trusted a withdrawn anchor for up to 120 s: the recorder wrote nothing on
# withdrawal, and wrote at most once a minute.  B4 rows tagged T6 sat 216-352 ms off.

def _pub(tmp_path, now):
    p = tmp_path / "t6-anchor.json"
    return p, T6AnchorPublisher(path=p, mono_fn=lambda: now[0])


def _live(fake_anchor, fake_map, **over):
    kw = _kw(fake_anchor, fake_map, **over)
    kw.pop("now_utc_iso")
    return kw


def test_withdrawal_reaches_the_file_at_once(tmp_path, fake_anchor, fake_map):
    now = [1000.0]
    p, pub = _pub(tmp_path, now)
    assert pub.maybe_publish(**_live(fake_anchor, fake_map)) is True
    now[0] += 2
    assert pub.maybe_publish(**_live(fake_anchor, fake_map, authoritative=False,
                                     authority_state="UNLOCKED")) is True
    assert json.loads(p.read_text())["anchor_input_index"] is None


def test_no_anchor_writes_a_null_document(tmp_path, fake_anchor, fake_map):
    from hamsci_dsp.t6_anchor import read_t6_anchor
    now = [1000.0]
    p, pub = _pub(tmp_path, now)
    assert pub.maybe_publish(**_live(fake_anchor, fake_map)) is True
    now[0] += 2
    assert pub.maybe_publish(**_live(fake_anchor, fake_map, anchor=None, t6_map=None,
                                     authoritative=False, authority_state="UNLOCKED")) is True
    d = json.loads(p.read_text())
    assert d["anchor_input_index"] is None and d["t6_authority_state"] == "UNLOCKED"
    assert read_t6_anchor(p, now_ns=int(datetime.now(timezone.utc).timestamp()) * 10**9) is None


def test_a_new_anchor_is_published_at_once(tmp_path, fake_anchor, fake_map):
    from dataclasses import replace
    now = [1000.0]
    p, pub = _pub(tmp_path, now)
    assert pub.maybe_publish(**_live(fake_anchor, fake_map)) is True
    nxt = replace(fake_anchor, anchor_utc_ns=fake_anchor.anchor_utc_ns + 10**9,
                  captured_at_utc_ns=fake_anchor.captured_at_utc_ns + 10**9)
    now[0] += 5
    assert pub.maybe_publish(**_live(nxt, fake_map)) is True
    assert json.loads(p.read_text())["anchor_utc_ns"] == nxt.anchor_utc_ns


def test_force_publishes_inside_the_minute(tmp_path, fake_anchor, fake_map):
    now = [1000.0]
    p, pub = _pub(tmp_path, now)
    assert pub.maybe_publish(**_live(fake_anchor, fake_map)) is True
    now[0] += 1
    assert pub.maybe_publish(force=True, **_live(fake_anchor, fake_map)) is True


def test_verified_through_names_the_confirming_second(fake_anchor, fake_map):
    d = build_t6_anchor(**_kw(fake_anchor, fake_map))
    assert d["verified_through_utc_ns"] == fake_anchor.captured_at_utc_ns
    d = build_t6_anchor(**_kw(fake_anchor, fake_map, authoritative=False,
                              authority_state="DEGRADED"))
    assert d["verified_through_utc_ns"] is None


def test_generation_holds_while_continuous_and_moves_on_a_break(tmp_path, fake_anchor, fake_map):
    from dataclasses import replace
    now = [1000.0]
    p, pub = _pub(tmp_path, now)
    pub.maybe_publish(**_live(fake_anchor, fake_map))
    g0 = json.loads(p.read_text())["anchor_generation"]
    nxt = replace(fake_anchor, anchor_utc_ns=fake_anchor.anchor_utc_ns + 10**9,
                  captured_at_utc_ns=fake_anchor.captured_at_utc_ns + 10**9)
    now[0] += 10
    pub.maybe_publish(**_live(nxt, fake_map))
    assert json.loads(p.read_text())["anchor_generation"] == g0      # a refresh, same run
    now[0] += 10
    pub.maybe_publish(**_live(nxt, fake_map, anchor=None, t6_map=None, authoritative=False,
                              authority_state="UNLOCKED"))
    now[0] += 10
    pub.maybe_publish(**_live(nxt, fake_map))
    assert json.loads(p.read_text())["anchor_generation"] != g0      # re-acquired after a break


def test_generation_differs_after_a_restart(tmp_path, fake_anchor, fake_map):
    now = [1000.0]
    p1, a = _pub(tmp_path / "a" if (tmp_path / "a").mkdir() is None else tmp_path, now)
    p2, b = _pub(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, now)
    a.maybe_publish(**_live(fake_anchor, fake_map))
    b.maybe_publish(**_live(fake_anchor, fake_map))
    assert json.loads(p1.read_text())["anchor_generation"] != json.loads(p2.read_text())["anchor_generation"]
