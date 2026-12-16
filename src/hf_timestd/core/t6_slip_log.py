"""Say and keep what :mod:`t6_sample_slip` finds.

One JSON object per line in ``state/t6-sample-slips.jsonl``, which the quota
manager leaves alone.  ``rtp`` names the sample; ``seen_at_host`` is the
host's clock when the detector reported it, good to about a second, and is
for finding the event in other logs, never for timing.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SCHEMA = 't6-sample-slip/1'
DEFAULT_PATH = Path('/var/lib/timestd/state/t6-sample-slips.jsonl')
MAX_BYTES = 10 * 1024 ** 2      # a slip storm must not fill the disk

_warned = False


def describe_slip(ev: dict) -> str:
    kind, rtp = ev['kind'], ev['rtp']
    if kind == 'slip':
        fits = ', '.join(f'{n:+d}' for n in ev['candidates']) or 'no whole number of samples'
        return (f"T6 SAMPLE SLIP at rtp {rtp}: the pilot phase stepped "
                f"{ev['step_deg']:+.1f} deg and stayed. By phase alone, ADC samples "
                f"lost: {fits} (negative: extra). Count follows from the edge.")
    if kind == 'disturbance':
        return (f"T6 pilot disturbed at rtp {rtp} for {ev['seconds']:.1f} s; its "
                f"phase came back ({ev['step_deg']:+.1f} deg), so no ADC sample "
                f"was lost. Suspect radiod falling behind (fft thread at 100%)."
                + (" This WITHDRAWS the sample slip just reported."
                   if ev.get('withdrawn') else ""))
    if kind == 'unresolved':
        return (f"T6 SAMPLE SLIP unresolved at rtp {rtp}: the pilot phase was "
                f"disturbed and did not settle into one step (several slips, or "
                f"a pilot or reference glitch).")
    if ev.get('verdict') == 'exact':
        how = ("seen in the edge alone, some time in the second before" if kind == 'edge_slip'
               else f"phase {ev['step_deg']:+.1f} deg")
        return (f"T6 SAMPLE SLIP count at rtp {rtp}: {ev['samples_lost']:+d} ADC "
                f"samples lost ({how}; edge moved {ev['edge_shift']} +/- "
                f"{ev['edge_sigma']}).")
    if ev.get('verdict') == 'unmatched':
        return (f"T6 SAMPLE SLIP at rtp {rtp} is not a sample loss: phase "
                f"{ev['step_deg']:+.1f} deg and edge shift {ev['edge_shift']} +/- "
                f"{ev['edge_sigma']} samples fit no count. Suspect the TS-1 or "
                f"the reference clock.")
    return (f"T6 SAMPLE SLIP count at rtp {rtp} is ambiguous: phase "
            f"{ev['step_deg']:+.1f} deg, candidates {ev['candidates']}.")


def record_slip(ev: dict, path: Path = DEFAULT_PATH) -> bool:
    """Append one event.  Never raises; a failure is logged once."""
    global _warned
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > MAX_BYTES:
            path.replace(path.with_suffix('.jsonl.1'))
        seen = datetime.fromtimestamp(time.time(), timezone.utc)
        row = {'schema': SCHEMA, 'seen_at_host': seen.isoformat(timespec='seconds'), **ev}
        with open(path, 'a') as f:
            f.write(json.dumps(row) + '\n')
        return True
    except (OSError, TypeError, ValueError) as exc:
        if not _warned:
            _warned = True
            logger.warning("T6 sample-slip log %s: cannot write (%s)", path, exc)
        return False
