#!/usr/bin/env python3
"""Build IRI's apf107.dat from GFZ Potsdam's Kp_ap_Ap_SN_F107_since_1932.txt.

    python3 -I gfz_apf107.py Kp_ap_Ap_SN_F107_since_1932.txt [--start YYYY-MM-DD] > apf107.dat

update-iri-indices.sh calls this when CHAIN (chain-new.chain-project.net) fails or serves a stale
copy.  Standard library only: it runs as root under `python3 -I`.

Output, one line per UT day, Fortran (3I3, 9I3, I3, 3F5.1):
    YY MM DD, ap1..ap8, Ap, IR, F10.7 daily, F10.7 81-day mean, F10.7 365-day mean
from --start (default 1958-01-01, the first line of CHAIN's file) through the last day on which
GFZ gives all eight ap and F10.7.

How CHAIN builds its file, found by comparing its copy with GFZ's on 2026-11-30, and what this
script does to match:
  - ap1..ap8: GFZ's three-hourly ap, unchanged.
  - Ap: CHAIN computes it from the eight ap, rounding the mean half up, (sum + 4) // 8.  GFZ's own
    Ap column rounds differently and disagrees on about 1 day in 10; it is ignored here.
  - IR: always -11.
  - F10.7 daily: the ADJUSTED flux (F10.7adj, scaled to 1 AU), not the observed one.
  - A missing F10.7 (GFZ writes -1.0) between two known days: CHAIN interpolates linearly; so does
    this script, rounded to 0.1, for a gap of up to MAX_GAP days.
  - 81-day and 365-day means: centred, +-40 and +-182 days, over the daily column as written.
    Where the window runs past the end of the data (the last 40 and 182 days), CHAIN averages the
    days it has; so does this script.  Means round to 0.1, half to even.

Differences that remain (CHAIN copy of 2026-11-30 against GFZ of the same day):
  - 1958-1993: CHAIN's daily F10.7 comes from an older series that differs from GFZ's by up to a
    few percent; this script writes GFZ's values.  The means differ to match.  Before 1958 the
    means take GFZ's earlier days where CHAIN's take its own.
  - 1994 on, daily F10.7 matches except on a few days that CHAIN replaced, e.g. 2024-07-30 (GFZ
    412.9, flare-enhanced; CHAIN 236.1) and 2024-08-26 (GFZ missing; CHAIN 151.2, not a linear
    fill).  The means near those days differ by up to a few s.f.u. / 81.
  - On about 1 day in 2000 a mean differs by 0.1: CHAIN appears to average values carried to more
    than one decimal.
  - 2026: CHAIN kept GFZ's preliminary (nowcast) ap after GFZ revised them, and its last day can
    freeze a nowcast taken before the day ended.  This script writes GFZ's current values.

Missing values: GFZ marks them -1 (ap) and -1.0 (F10.7).  A day that lacks an ap or F10.7 at the
end of the file (GFZ's nowcast of a day not yet complete) ends the output before it.  A missing ap
anywhere earlier, or an F10.7 gap longer than MAX_GAP days inside the output range, is an error.
Any malformed line, a skipped or repeated day, a last line without its newline, or a missing
column header is an error as well.  On every error the script writes nothing to stdout, prints
the reason on stderr, and exits 1.
"""
import argparse
import datetime as dt
import re
import sys
from fractions import Fraction

PROG = "gfz_apf107"
EPOCH = dt.date(1932, 1, 1)
DEFAULT_START = dt.date(1958, 1, 1)
MAX_GAP = 7          # longest run of missing F10.7 days filled by interpolation
IR = -11
COLUMNS = ("#YYY MM DD days days_m Bsr dB Kp1 Kp2 Kp3 Kp4 Kp5 Kp6 Kp7 Kp8 "
           "ap1 ap2 ap3 ap4 ap5 ap6 ap7 ap8 Ap SN F10.7obs F10.7adj D").split()

INT = re.compile(r"-?\d{1,6}\Z")          # bounded: no field of GFZ's needs more
TENTHS = re.compile(r"(-?\d{1,5})\.(\d)\Z")
KP = re.compile(r"-?\d{1,2}\.\d{3}\Z")


class GfzFormatError(Exception):
    pass


def _int(s, what, lineno):
    if not INT.match(s):
        raise GfzFormatError(f"line {lineno}: {what} {s!r} is not an integer")
    return int(s)


def _tenths(s, what, lineno):
    """A one-decimal value as an integer count of tenths, so sums stay exact."""
    m = TENTHS.match(s)
    if not m:
        raise GfzFormatError(f"line {lineno}: {what} {s!r} is not a one-decimal number")
    whole, frac = m.groups()
    t = abs(int(whole)) * 10 + int(frac)
    return -t if whole.startswith("-") else t


def parse(text):
    """Return [(date, [ap1..ap8] or None, F10.7adj in tenths or None)], one per day, in order."""
    if not text.endswith("\n"):
        raise GfzFormatError("file does not end with a newline (truncated?)")
    lines = text.split("\n")[:-1]
    if not any(ln.split() == COLUMNS for ln in lines if ln.startswith("#")):
        raise GfzFormatError("GFZ's column header line (#YYY MM DD days ...) is missing or changed")
    days, prev = [], None
    for lineno, ln in enumerate(lines, 1):
        if ln.startswith("#"):
            if days:
                raise GfzFormatError(f"line {lineno}: comment after the data began")
            continue
        f = ln.split()
        if len(f) != len(COLUMNS):
            raise GfzFormatError(f"line {lineno}: {len(f)} fields, expected {len(COLUMNS)}")
        try:
            day = dt.date(_int(f[0], "year", lineno), _int(f[1], "month", lineno),
                          _int(f[2], "day", lineno))
        except ValueError as e:
            raise GfzFormatError(f"line {lineno}: bad date: {e}") from None
        if _int(f[3], "days", lineno) != (day - EPOCH).days:
            raise GfzFormatError(f"line {lineno}: day count {f[3]} does not match {day}")
        if prev is not None and day != prev + dt.timedelta(days=1):
            raise GfzFormatError(f"line {lineno}: {day} follows {prev}; days must be consecutive")
        prev = day
        for k in f[7:15]:
            if not KP.match(k):
                raise GfzFormatError(f"line {lineno}: Kp {k!r} is malformed")
        ap = [_int(a, "ap", lineno) for a in f[15:23]]
        if any(a < -1 or a > 400 for a in ap):
            raise GfzFormatError(f"line {lineno}: ap out of range: {ap}")
        _int(f[23], "Ap", lineno)
        _int(f[24], "SN", lineno)
        _tenths(f[25], "F10.7obs", lineno)
        fadj = _tenths(f[26], "F10.7adj", lineno)
        if fadj != -10 and not 1 <= fadj <= 9999:     # -1.0 is GFZ's missing marker; 0 is no flux
            raise GfzFormatError(f"line {lineno}: F10.7adj {f[26]} out of range")
        if f[27] not in ("0", "1", "2"):
            raise GfzFormatError(f"line {lineno}: definitive flag {f[27]!r} is not 0, 1 or 2")
        days.append((day, None if -1 in ap else ap, None if fadj == -10 else fadj))
    if not days:
        raise GfzFormatError("no data lines")
    return days


def interpolate(values, max_gap=MAX_GAP):
    """Fill each run of None no longer than max_gap that has a value on both sides, linearly,
    rounded to a whole tenth (half to even).  Longer runs and runs at either end stay None."""
    out = list(values)
    i, n = 0, len(out)
    while i < n:
        if out[i] is not None:
            i += 1
            continue
        j = i
        while j < n and out[j] is None:
            j += 1
        if i > 0 and j < n and j - i <= max_gap:
            lo, hi, span = out[i - 1], out[j], j - i + 1
            for k in range(i, j):
                out[k] = round(lo + Fraction(hi - lo) * (k - i + 1) / span)
        i = j
    return out


def window_means(values, half):
    """Centred mean over values[i-half .. i+half], skipping None and truncated at both ends, as
    an exact Fraction (None where the window holds no value)."""
    n = len(values)
    total, count = [0] * (n + 1), [0] * (n + 1)
    for i, v in enumerate(values):
        total[i + 1] = total[i] + (v or 0)
        count[i + 1] = count[i] + (v is not None)
    out = []
    for i in range(n):
        a, b = max(0, i - half), min(n, i + half + 1)
        c = count[b] - count[a]
        out.append(Fraction(total[b] - total[a], c) if c else None)
    return out


def convert(text, start=DEFAULT_START):
    days = parse(text)
    if days[0][0] > start:
        raise GfzFormatError(f"data begin {days[0][0]}, after the requested start {start}")
    flux = interpolate([f for _, _, f in days])
    # The last complete day ends the output; days after it may be the nowcast of an unfinished day.
    last = max((i for i, (_, ap, _) in enumerate(days) if ap is not None and flux[i] is not None),
               default=-1)
    first = (start - days[0][0]).days
    if last < first:
        raise GfzFormatError(f"no day from {start} on has all eight ap and F10.7")
    for i in range(first, last + 1):
        if days[i][1] is None:
            raise GfzFormatError(f"{days[i][0]}: ap missing inside the data")
        if flux[i] is None:
            raise GfzFormatError(f"{days[i][0]}: F10.7 missing for more than {MAX_GAP} days "
                                 "inside the data")
    flux = flux[:last + 1]
    m81, m365 = window_means(flux, 40), window_means(flux, 182)
    out = []
    for i in range(first, last + 1):
        day, ap, _ = days[i]
        out.append("%3d%3d%3d" % (day.year % 100, day.month, day.day)
                   + "".join("%3d" % a for a in ap)
                   + "%3d%3d" % ((sum(ap) + 4) // 8, IR)
                   + "".join("%5.1f" % (round(v) / 10) for v in (flux[i], m81[i], m365[i]))
                   + "\n")
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog=PROG, description=__doc__.split("\n")[0])
    p.add_argument("gfz_file")
    p.add_argument("--start", type=dt.date.fromisoformat, default=DEFAULT_START)
    args = p.parse_args(argv)
    try:
        with open(args.gfz_file, encoding="ascii") as fh:
            text = fh.read()
        lines = convert(text, args.start)
    except (OSError, ValueError, GfzFormatError) as e:   # ValueError covers UnicodeDecodeError
        print(f"{PROG}: {args.gfz_file}: {e}", file=sys.stderr)
        return 1
    sys.stdout.write("".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
