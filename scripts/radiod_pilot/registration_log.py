#!/usr/bin/env python3
"""Register a radiod on another machine from its own pilot reports, and log the result.

  registration_log.py --status ac0g-firebat-status.local --iface 192.168.1.60 --out DIR \\
                      [--compare /run/hf-timestd/t6-anchor.json]

Stage 1 of docs/design/SPLIT_HOST_TIMING.md: it logs, and nothing reads it.  It asks radiod for one
channel on the TS-1 pilot with the detector on, polls that channel's status, and feeds each report
to PilotRegistration.  Every command renews the channel's lifetime, so radiod drops the channel by
itself about a minute after this program dies.

DIR/<UTC day>.jsonl gets one row per report (kind "pilot"), one per change of the --compare file
(kind "compare") and one per fault (kind "note").  DIR/latest.json holds the last pilot row.  Row
times come from this machine's clock and only say when the row was written.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from hf_timestd.core.pilot_registration import PilotRegistration, PilotReport

GPS_TO_UNIX_NS = (315964800 - 18) * 10**9   # ka9q-radio timing.h; 18 leap seconds
LIFETIME_FRAMES = 3000                      # 60 s at 20 ms blocks


def report_from_status(st):
    """The status packet's pilot group, or None when it carries none."""
    need = (st.input_epoch, st.pilot_edge_sample, st.pilot_edge_frac, st.pilot_edge_utc_ns,
            st.pilot_host_time_ns, st.pilot_edge_sigma, st.pilot_snr, st.pilot_lock,
            st.pilot_filter_delay)
    if any(v is None for v in need):
        return None
    epoch, sample, frac, utc, host, sigma, snr, lock, delay = need
    return PilotReport(epoch, sample, frac, utc + GPS_TO_UNIX_NS, host + GPS_TO_UNIX_NS,
                       sigma, snr, bool(lock), delay)


class Log:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, kind, row, latest=False):
        now = datetime.now(timezone.utc)
        row = {"kind": kind, "logged_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), **row}
        with open(self.dir / f"{now:%Y%m%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        if latest:
            tmp = self.dir / ".latest.tmp"
            tmp.write_text(json.dumps(row) + "\n", encoding="utf-8")
            os.replace(tmp, self.dir / "latest.json")


def compare_row(path, last):
    """hf-timestd's own T6 anchor for another radiod, when it changed.  Never raises."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        key = (d["anchor_input_index"], d["anchor_utc_ns"], d["t6_authority_state"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, last
    if key == last:
        return None, last
    keep = ("radiod_status", "t6_authority_state", "anchor_input_index", "anchor_utc_ns",
            "input_samprate", "counter_epoch_id", "anchor_generation")
    return {k: d.get(k) for k in keep}, key


class Reader:
    def __init__(self, control, log, *, frequency_hz, sample_rate, encoding, compare=None):
        self.control, self.log, self.compare = control, log, compare
        self.want = dict(frequency_hz=float(frequency_hz), preset="iq", sample_rate=sample_rate,
                         agc_enable=0, gain=0.0, encoding=encoding, lifetime=LIFETIME_FRAMES,
                         low_edge=-25000.0, high_edge=25000.0)
        self.ssrc, self.reg, self._last_compare, self._last_note = None, None, None, None

    def note(self, text):
        """One row per change, not one per poll."""
        if text != self._last_note:
            self._last_note = text
            if text:
                self.log.write("note", {"note": text})

    def poll(self):
        if self.compare:
            row, self._last_compare = compare_row(self.compare, self._last_compare)
            if row:
                self.log.write("compare", row)
        try:
            if self.ssrc is None:
                self.ssrc = self.control.create_channel(**self.want)
                self.control.set_pilot(self.ssrc, True)
            st = self.control.poll_status(self.ssrc, timeout=2.0)
        except Exception as e:      # radiod down, restarting, or its name not resolving
            self.ssrc = None
            self.note(f"no status: {type(e).__name__}: {e}"[:300])
            return
        if not st.pilot_enable:
            self.control.set_pilot(self.ssrc, True)
            self.note("the detector reads off; asked again")
            return
        self.note(None)
        r = report_from_status(st)
        if r is None:
            return
        fs = st.frontend.input_samprate
        if self.reg is None or self.reg.fs != fs:
            if self.reg is not None:
                self.log.write("note", {"note": f"input rate {self.reg.fs} -> {fs}; starting over"})
            self.reg = PilotRegistration(fs)
        row = self.reg.observe(r)
        if row is not None:
            self.log.write("pilot", {**row, "input_samprate": fs, "snr_db": r.snr_db,
                                     "report_sigma_ns": r.sigma_s * 1e9,
                                     "edge_sample": r.edge_sample, "edge_frac": r.edge_frac,
                                     "edge_utc_ns": r.edge_utc_ns, "host_time_ns": r.host_time_ns,
                                     "filter_delay_s": r.filter_delay_s,
                                     "anchor_rtp": st.anchor_rtp,
                                     "anchor_input_sample": st.anchor_input_sample}, latest=True)

    def close(self):
        if self.ssrc is not None:
            self.control.remove_channel(self.ssrc)
            self.ssrc = None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", required=True, help="the radiod's status name or address")
    ap.add_argument("--iface", required=True, help="this machine's address on the radiod's LAN")
    ap.add_argument("--out", required=True, metavar="DIR")
    ap.add_argument("--compare", metavar="FILE", help="a t6-anchor.json to log beside it")
    ap.add_argument("--frequency", type=float, default=45_375_000.0, help="pilot alias, Hz")
    ap.add_argument("--rate", type=int, default=96_000)
    ap.add_argument("--every", type=float, default=5.0, metavar="S")
    a = ap.parse_args(argv)
    from ka9q.control import RadiodControl
    from ka9q.types import Encoding

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    log, reader = Log(a.out), None
    try:
        while True:
            t = time.monotonic()
            if reader is None:
                try:
                    reader = Reader(RadiodControl(a.status, interface=a.iface,
                                                  client_id="pilot-registration"), log,
                                    frequency_hz=a.frequency, sample_rate=a.rate,
                                    encoding=Encoding.S16LE, compare=a.compare)
                except Exception as e:
                    print(f"registration_log: cannot reach {a.status}: {e}", file=sys.stderr, flush=True)
            if reader is not None:
                reader.poll()
            time.sleep(max(0.5, a.every - (time.monotonic() - t)))
    except KeyboardInterrupt:
        return 0
    finally:
        if reader is not None:
            reader.close()


if __name__ == "__main__":
    sys.exit(main())
