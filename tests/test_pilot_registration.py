"""A radiod's counter tied to UTC by its own pilot reports (docs/design/SPLIT_HOST_TIMING.md)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hf_timestd.core.pilot_registration import PilotRegistration, PilotReport

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from radiod_pilot import registration_log as rl  # noqa: E402

FS = 129_600_000
T0 = 1_798_300_000 * 10**9
DELAY = 0.0025


def rep(k, *, shift=0.0, epoch=7, locked=True, second=0, host_ms=0.6, base=10**13):
    """The edge of second 30*k; ``shift`` moves it on the counter, in samples."""
    whole = int(shift // 1)
    utc = T0 + 30 * k * 10**9 + second * 10**9
    return PilotReport(epoch, base + 30 * k * FS + int(DELAY * FS) + whole, shift - whole,
                       utc, utc + int((DELAY * 1e3 + host_ms) * 1e6), 1e-8, 51.0, locked, DELAY)


def feed(reg, *reports):
    return [reg.observe(r)["verdict"] for r in reports]


def test_three_agreeing_reports_register_and_name_the_adc_sample():
    reg = PilotRegistration(FS)
    assert feed(reg, rep(0), rep(1)) == ["settling", "settling"]
    assert not reg.registered and reg.utc_ns_at(7, 10**13) is None
    assert feed(reg, rep(2), rep(3)) == ["registered", "agrees"]
    s = reg.solution()
    assert (s["adc_index"], s["utc_ns"]) == (10**13 + 90 * FS, T0 + 90 * 10**9)  # filter delay out


def test_labels_run_forward_and_back_and_never_cross_an_epoch():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    assert reg.utc_ns_at(7, 10**13) == T0
    assert reg.utc_ns_at(7, 10**13 + 86400 * 90 * FS) == T0 + 86400 * 90 * 10**9
    assert reg.utc_ns_at(8, 10**13) is None
    assert reg.age_s(10**13 + 160 * FS) == pytest.approx(100.0)


def test_fraction_of_a_sample_counts():
    reg = PilotRegistration(FS)
    feed(reg, rep(0, shift=0.5), rep(1, shift=0.5), rep(2, shift=0.5))
    assert reg.solution()["adc_index_frac"] == pytest.approx(0.5)
    assert reg.observe(rep(3, shift=1.5))["residual_ns"] == pytest.approx(1e9 / FS)


def test_an_unlocked_report_holds_the_registration():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    before = reg.solution()
    assert feed(reg, rep(3, shift=5000, locked=False)) == ["unlocked"]
    assert reg.solution() == before


def test_unlocked_reports_never_register():
    reg = PilotRegistration(FS)
    feed(reg, *[rep(k, locked=False) for k in range(6)])
    assert not reg.registered


def test_a_lone_outlier_is_counted_and_not_followed():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    assert feed(reg, rep(3, shift=13000), rep(4), rep(5, shift=13000), rep(6, shift=26000), rep(7)) \
        == ["disagrees", "agrees", "disagrees", "disagrees", "agrees"]


def test_wild_reports_that_disagree_with_each_other_never_move_it():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    before = reg.solution()
    assert feed(reg, *[rep(k, shift=13000 * k) for k in range(3, 8)]) == ["disagrees"] * 5
    assert reg.solution() == before


def test_a_lasting_step_is_named_with_its_size():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    rows = [reg.observe(rep(k, shift=FS / 1000)) for k in (3, 4, 5, 6)]
    assert [r["verdict"] for r in rows] == ["disagrees", "disagrees", "stepped", "agrees"]
    assert rows[2]["step_ns"] == pytest.approx(1e6)
    assert reg.utc_ns_at(7, 10**13 + 180 * FS + FS // 1000) == T0 + 180 * 10**9


def test_a_wrongly_named_second_disagrees():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    row = reg.observe(rep(3, second=1))
    assert row["verdict"] == "disagrees" and row["residual_ns"] == pytest.approx(-1e9)


def test_a_new_epoch_voids_at_once():
    reg = PilotRegistration(FS)
    feed(reg, rep(0), rep(1), rep(2))
    row = reg.observe(rep(3, epoch=8, base=500))
    assert (row["event"], row["verdict"], row["state"]) == ("new_epoch", "settling", "NONE")


def test_slow_drift_shows_in_since_first_though_each_step_agrees():
    reg = PilotRegistration(FS)
    rows = [reg.observe(rep(k, shift=k * 1.0)) for k in range(20)]
    assert rows[-1]["verdict"] == "agrees"
    assert rows[-1]["since_first_ns"] == pytest.approx(19 * 1e9 / FS)


def test_the_same_edge_twice_makes_one_row():
    reg = PilotRegistration(FS)
    assert reg.observe(rep(0)) and reg.observe(rep(0)) is None


def test_host_clock_offset_leaves_out_the_filter_delay():
    assert PilotRegistration.host_minus_edge_ns(rep(0, host_ms=0.6)) == pytest.approx(6e5)


# --- the reader ---

def status(k=None, enable=True, **kw):
    r = rep(k, **kw) if k is not None else None
    g = rl.GPS_TO_UNIX_NS
    return SimpleNamespace(
        input_epoch=7, anchor_rtp=1, anchor_input_sample=2, pilot_enable=enable,
        frontend=SimpleNamespace(input_samprate=FS),
        pilot_edge_sample=r and r.edge_sample, pilot_edge_frac=r and r.edge_frac,
        pilot_edge_utc_ns=r and r.edge_utc_ns - g, pilot_host_time_ns=r and r.host_time_ns - g,
        pilot_edge_sigma=r and r.sigma_s, pilot_snr=r and r.snr_db,
        pilot_lock=r and r.locked, pilot_filter_delay=r and r.filter_delay_s)


class FakeRadiod:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def create_channel(self, **kw):
        self.calls.append("create")
        return 42

    def set_pilot(self, ssrc, on):
        self.calls.append(("pilot", on))

    def poll_status(self, ssrc, timeout):
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def remove_channel(self, ssrc):
        self.calls.append("remove")


def run(tmp_path, replies, **kw):
    radio = FakeRadiod(replies)
    reader = rl.Reader(radio, rl.Log(tmp_path), frequency_hz=45375000, sample_rate=96000,
                       encoding=1, **kw)
    for _ in replies:
        reader.poll()
    files = list(tmp_path.glob("2*.jsonl"))
    rows = [json.loads(x) for f in files for x in f.read_text().splitlines()]
    return radio, reader, rows


def test_reader_logs_reports_and_the_latest(tmp_path):
    _, _, rows = run(tmp_path, [status(), status(0), status(0), status(1), status(2)])
    assert [r["verdict"] for r in rows] == ["settling", "settling", "registered"]
    assert json.loads((tmp_path / "latest.json").read_text())["utc_ns"] == T0 + 60 * 10**9


def test_reader_makes_the_channel_again_after_radiod_goes_away(tmp_path):
    down = TimeoutError("gone")
    radio, _, rows = run(tmp_path, [status(0), down, down, status(1)])
    assert radio.calls.count("create") == 3
    assert [r["kind"] for r in rows] == ["pilot", "note", "pilot"]     # one note, not two


def test_reader_asks_again_when_the_detector_reads_off(tmp_path):
    radio, _, _ = run(tmp_path, [status(0), status(enable=False)])
    assert radio.calls.count(("pilot", True)) == 2


def test_reader_removes_its_channel(tmp_path):
    radio, reader, _ = run(tmp_path, [status(0)])
    reader.close()
    assert radio.calls[-1] == "remove"


def test_compare_file_logs_only_changes_and_survives_a_bad_one(tmp_path):
    f = tmp_path / "t6-anchor.json"
    f.write_text("{")
    assert rl.compare_row(f, None) == (None, None)
    f.write_text(json.dumps({"anchor_input_index": 5.0, "anchor_utc_ns": 9, "t6_authority_state": "X"}))
    row, key = rl.compare_row(f, None)
    assert row["anchor_utc_ns"] == 9
    assert rl.compare_row(f, key) == (None, key)
