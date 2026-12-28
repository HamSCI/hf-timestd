#!/usr/bin/env python3
"""Does WWVB bring T3 closer to GPS time?  Reads the shadow record and says.

Usage: wwvb_t3_shadow_report.py [--dir /var/lib/timestd/t3_shadow] [--json]

Reads files only.  Hours are UTC.
"""
import argparse
import json
from pathlib import Path

from hf_timestd.core.wwvb_t3_shadow import STREAM, score_rows


def load(directory: Path, stream: str):
    for path in sorted(directory.glob(f"{stream}-????????.jsonl")):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row


def _cell(v) -> str:
    return "-" if v is None else f"{v:.3f}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", type=Path, default=Path("/var/lib/timestd/t3_shadow"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    scores = score_rows(load(args.dir, STREAM), load(args.dir, "minutes"))
    if args.json:
        print(json.dumps({str(k): v for k, v in scores.items()}, indent=2))
        return 0
    if not scores:
        print(f"No WWVB shadow rows in {args.dir}.")
        return 1
    print("Error against GPS time, ms.  Lower is better.")
    print("hour   both |  without: median    p95 |  with: median    p95 | "
          "WWVB alone  refused  WWVB-T6")
    for key in sorted((k for k in scores if k != "all")) + ["all"]:
        s = scores[key]
        name = key if key == "all" else f"{key:02d}Z"
        print(f"{name:4} {s['without']['n']:6d} | "
              f"{_cell(s['without']['median_ms']):>16} {_cell(s['without']['p95_ms']):>6} | "
              f"{_cell(s['with']['median_ms']):>13} {_cell(s['with']['p95_ms']):>6} | "
              f"{s['wwvb_alone']['n']:10d} {s['wwvb_refused']:8d} "
              f"{_cell(s['wwvb_offset_ms']):>8}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
