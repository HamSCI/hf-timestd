"""T3's own error record, by UTC hour: what lets T3 stay on when GPS goes.

While a reference (T6, T5 or T4) stands, every trusted minute teaches the
record T3's error against it, and T2's.  The record keeps one cell per UTC
day and UTC hour, and for each hour the newest ``RECORD_DAYS`` days that
hold at least ``DAY_MIN_MINUTES`` minutes.  When the reference stops, the
admission policy asks the record for T3's sigma this hour::

    sigma = max( stated x max(1, rms_z[h]),  sqrt(rms[h]^2 + d[h]^2 x age_days) )

- ``rms[h]``: the RMS error over the hour's days, bias included.
- ``rms_z[h]``: the RMS of error over T3's stated sigma (honesty).  The
  first term keeps tonight's live evidence: sources that disagree raise
  the stated sigma, and the record scales it by how honest it has been.
- ``d[h]``: the scatter of the hour's daily median from day to day, in ms
  per root day, never below ``DAY_SCATTER_FLOOR_MS``.  The second term
  grows like a random walk as the record ages.
- ``age_days``: from the newest minute the hour learned.

Records never expire.  They count for less as they age, through ``d[h]``.
An hour with fewer than ``LEARNED_MIN_DAYS`` days has not learned: T3 then
publishes its stated sigma, floored as the judge floors it, times
``UNCALIBRATED_INFLATION``, and calls itself "uncalibrated".

The bias.  ``bias[h]`` names the median of the hour's daily medians.  The
record knows it to within ``se(age) = d[h] x sqrt(1/days + age_days)``.  The
bias counts as accurate enough to apply once the hour has learned and
``|bias| >= BIAS_APPLY_K x se(age)``: then subtracting it lowers the
expected error (the bias leaves, ``se`` stays), and the margin of three
keeps a bias the record cannot tell from scatter where it lies.  The
record then reports ``bias_correction_ms = -bias`` and the sigma a value
corrected by it would carry.  It changes no value itself.

A published fleet calibration of the hour (T6 stations' transmitter
offsets) may only reset the age, and only when it is newer than the
hour's own record.  It never takes sigma below the hour's own age-zero
term, and nothing here waits for one.

Pure, apart from ``load_record`` and ``save_record``: no clock reads.
Minutes arrive stamped; ``utc_minute`` names minutes and hours.
"""
from __future__ import annotations

import json
import logging
import math
import os
import statistics
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from hf_timestd.core.registration_acquirer import ORIGIN_SIGMA_FLOOR_MS

logger = logging.getLogger(__name__)

#: Days kept per UTC hour (design: 14 days).
RECORD_DAYS = 14
#: An hour has learned after this many days ...
LEARNED_MIN_DAYS = 3
#: ... each holding at least this many minutes.
DAY_MIN_MINUTES = 30
#: Builder's choice (design): the day-to-day scatter never reads below
#: this, in ms per root day, so a quiet fortnight cannot promise too much.
DAY_SCATTER_FLOOR_MS = 0.3
#: No record: the stated sigma (origin-floored) times this, until the
#: GPS-absent test measures the true ratio.
UNCALIBRATED_INFLATION = 3.0
#: The bias applies once |bias| >= BIAS_APPLY_K x its standard error.
BIAS_APPLY_K = 3.0
#: A whole-millisecond error at least this large counts as an outlier: it
#: stays in the record (rms carries it) and the count shows it.
OUTLIER_MS = 5.0

BASIS_RECORD = "own record"
BASIS_UNCALIBRATED = "uncalibrated"

_DAY_S = 86400
_HOUR_S = 3600
_VERSION = 1


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


@dataclass(frozen=True)
class HourRecord:
    hour: int
    n: int                          # T3 minutes kept, counted days or not
    days: int                       # counted days (>= DAY_MIN_MINUTES each)
    bias_ms: Optional[float]        # median of daily medians
    rms_ms: Optional[float]         # bias included
    day_scatter_ms: Optional[float]  # floored, ms per root day
    rms_z: Optional[float]
    n_outliers: int
    learned_until: Optional[int]    # newest minute in a counted day
    learned: bool
    t2_n: int
    t2_days: int
    t2_bias_ms: Optional[float]
    t2_rms_ms: Optional[float]
    t2_day_scatter_ms: Optional[float]
    t2_learned_until: Optional[int]
    t2_learned: bool


@dataclass(frozen=True)
class RecordSigma:
    sigma_ms: Optional[float]       # T3's value as delivered (bias in)
    basis: str                      # "own record" or "uncalibrated"
    hour: int
    days: int
    age_s: Optional[int]
    stated_sigma_ms: Optional[float]
    bias_ms: Optional[float]
    bias_applied: bool
    bias_correction_ms: Optional[float]   # -bias when applied, else None
    corrected_sigma_ms: Optional[float]   # sigma after the correction
    rms_floor_ms: Optional[float]   # the age-zero term no fleet input passes


class _Cell:
    """One UTC day of one UTC hour."""

    __slots__ = ("day", "t3", "z2", "t2", "last")

    def __init__(self, day: int) -> None:
        self.day = day
        self.t3: List[float] = []
        self.z2: List[float] = []      # squared z, minutes with a stated sigma
        self.t2: List[float] = []
        self.last: Optional[int] = None

    def to_dict(self) -> dict:
        return {"day": self.day, "t3": self.t3, "z2": self.z2,
                "t2": self.t2, "last": self.last}

    @classmethod
    def from_dict(cls, d: dict) -> "_Cell":
        c = cls(int(d["day"]))
        for key in ("t3", "z2", "t2"):
            vals = d.get(key, [])
            if not isinstance(vals, list):
                raise ValueError(key)
            fl = [_num(v) for v in vals]
            if any(v is None for v in fl):
                raise ValueError(key)
            setattr(c, key, fl)
        last = d.get("last")
        if last is not None and (isinstance(last, bool) or not isinstance(last, int)):
            raise ValueError("last")
        c.last = last
        return c


def _scatter(medians: List[float]) -> float:
    measured = statistics.stdev(medians) if len(medians) >= 2 else 0.0
    return max(measured, DAY_SCATTER_FLOOR_MS)


class T3ErrorRecord:
    """Hourly record of T3's (and T2's) error against a reference."""

    def __init__(self) -> None:
        self._hours: Dict[int, List[_Cell]] = {h: [] for h in range(24)}
        self._last_minute: Optional[int] = None
        self._cache: Dict[int, HourRecord] = {}

    @property
    def last_minute(self) -> Optional[int]:
        return self._last_minute

    # ---------------------------------------------------------------- learn

    def add(self, utc_minute: int, t3_error_ms: Any, t3_sigma_ms: Any,
            t2_error_ms: Any) -> None:
        """One trusted minute.  The caller vouches for it (a reference, no
        jump, the second resolved).  A minute at or before the newest seen
        adds nothing; a non-finite T3 error adds nothing.  Never raises."""
        try:
            if isinstance(utc_minute, bool) or not isinstance(utc_minute, int):
                return
            e3 = _num(t3_error_ms)
            if e3 is None:
                return
            if self._last_minute is not None and utc_minute <= self._last_minute:
                return
            self._last_minute = utc_minute
            day, hour = utc_minute // _DAY_S, (utc_minute // _HOUR_S) % 24
            cells = self._hours[hour]
            if not cells or cells[-1].day != day:
                cells.append(_Cell(day))
                self._prune(hour)
            cell = cells[-1]
            cell.t3.append(e3)
            s = _num(t3_sigma_ms)
            if s is not None and s > 0:
                cell.z2.append((e3 / s) ** 2)
            e2 = _num(t2_error_ms)
            if e2 is not None:
                cell.t2.append(e2)
            cell.last = utc_minute
            self._cache.pop(hour, None)
        except Exception:  # noqa: BLE001 -- never raise into the policy
            return

    def _prune(self, hour: int) -> None:
        """Keep the open (newest) cell and the newest RECORD_DAYS closed
        cells with enough minutes.  A closed short day goes."""
        cells = self._hours[hour]
        closed, open_cell = cells[:-1], cells[-1]
        full = [c for c in closed if len(c.t3) >= DAY_MIN_MINUTES
                or len(c.t2) >= DAY_MIN_MINUTES]
        self._hours[hour] = full[-RECORD_DAYS:] + [open_cell]

    # ----------------------------------------------------------------- read

    def hour(self, h: int) -> HourRecord:
        h = int(h) % 24
        cached = self._cache.get(h)
        if cached is not None:
            return cached
        cells = self._hours[h]
        t3_cells = [c for c in cells if len(c.t3) >= DAY_MIN_MINUTES][-RECORD_DAYS:]
        t2_cells = [c for c in cells if len(c.t2) >= DAY_MIN_MINUTES][-RECORD_DAYS:]
        n_counted = sum(len(c.t3) for c in t3_cells)
        if t3_cells:
            meds = [statistics.median(c.t3) for c in t3_cells]
            ss = sum(e * e for c in t3_cells for e in c.t3)
            z2 = [z for c in t3_cells for z in c.z2]
            bias, rms = statistics.median(meds), math.sqrt(ss / n_counted)
            scatter = _scatter(meds)
            rms_z = math.sqrt(sum(z2) / len(z2)) if z2 else None
            outliers = sum(1 for c in t3_cells for e in c.t3 if abs(e) >= OUTLIER_MS)
            until = max(c.last for c in t3_cells)
        else:
            bias = rms = scatter = rms_z = until = None
            outliers = 0
        n2 = sum(len(c.t2) for c in t2_cells)
        if t2_cells:
            meds2 = [statistics.median(c.t2) for c in t2_cells]
            t2_bias = statistics.median(meds2)
            t2_rms = math.sqrt(sum(e * e for c in t2_cells for e in c.t2) / n2)
            t2_scatter = _scatter(meds2)
            t2_until = max(c.last for c in t2_cells)
        else:
            t2_bias = t2_rms = t2_scatter = t2_until = None
        rec = HourRecord(
            hour=h, n=sum(len(c.t3) for c in cells), days=len(t3_cells), bias_ms=bias, rms_ms=rms,
            day_scatter_ms=scatter, rms_z=rms_z, n_outliers=outliers,
            learned_until=until, learned=len(t3_cells) >= LEARNED_MIN_DAYS,
            t2_n=n2, t2_days=len(t2_cells), t2_bias_ms=t2_bias,
            t2_rms_ms=t2_rms, t2_day_scatter_ms=t2_scatter,
            t2_learned_until=t2_until,
            t2_learned=len(t2_cells) >= LEARNED_MIN_DAYS)
        self._cache[h] = rec
        return rec

    def sigma_at(self, utc_minute: int, stated_sigma_ms: Any,
                 fleet_utc_minute: Optional[int] = None) -> RecordSigma:
        """T3's sigma for the hour ``utc_minute`` falls in (module doc)."""
        h = (int(utc_minute) // _HOUR_S) % 24
        rec = self.hour(h)
        stated = _num(stated_sigma_ms)
        if stated is not None and stated <= 0:
            stated = None
        if not rec.learned:
            sigma = (None if stated is None else
                     max(stated, ORIGIN_SIGMA_FLOOR_MS) * UNCALIBRATED_INFLATION)
            return RecordSigma(
                sigma_ms=sigma, basis=BASIS_UNCALIBRATED, hour=h, days=rec.days,
                age_s=None, stated_sigma_ms=stated, bias_ms=rec.bias_ms,
                bias_applied=False, bias_correction_ms=None,
                corrected_sigma_ms=None, rms_floor_ms=None)
        since = rec.learned_until
        fleet = _num(fleet_utc_minute)
        if fleet is not None and fleet > since:
            since = int(fleet)
        age_s = max(int(utc_minute) - since, 0)
        age_d = age_s / _DAY_S
        d2 = rec.day_scatter_ms ** 2
        live = (None if stated is None else
                stated * max(1.0, rec.rms_z if rec.rms_z is not None else 1.0))
        floor = rec.rms_ms
        record_term = math.sqrt(rec.rms_ms ** 2 + d2 * age_d)
        sigma = max(record_term, floor, live if live is not None else 0.0)
        se = math.sqrt(d2 * (1.0 / rec.days + age_d))
        applied = abs(rec.bias_ms) >= BIAS_APPLY_K * se
        corrected = correction = None
        if applied:
            corr_floor = math.sqrt(max(rec.rms_ms ** 2 - rec.bias_ms ** 2, 0.0)
                                   + d2 / rec.days)
            corrected = max(math.sqrt(corr_floor ** 2 + d2 * age_d), corr_floor,
                            live if live is not None else 0.0)
            correction = -rec.bias_ms
        return RecordSigma(
            sigma_ms=sigma, basis=BASIS_RECORD, hour=h, days=rec.days,
            age_s=age_s, stated_sigma_ms=stated, bias_ms=rec.bias_ms,
            bias_applied=applied, bias_correction_ms=correction,
            corrected_sigma_ms=corrected, rms_floor_ms=floor)

    def t2_sigma_at(self, utc_minute: int) -> Optional[float]:
        """T2's measured sigma this hour, aged the same way; None when the
        hour has no learned T2 record (T2 has then proven nothing)."""
        rec = self.hour((int(utc_minute) // _HOUR_S) % 24)
        if not rec.t2_learned:
            return None
        age_d = max(int(utc_minute) - rec.t2_learned_until, 0) / _DAY_S
        return math.sqrt(rec.t2_rms_ms ** 2 + rec.t2_day_scatter_ms ** 2 * age_d)

    # ------------------------------------------------------------- persist

    def to_dict(self) -> dict:
        return {"version": _VERSION, "last_minute": self._last_minute,
                "hours": {str(h): [c.to_dict() for c in cells]
                          for h, cells in self._hours.items() if cells}}

    @classmethod
    def from_dict(cls, d: Any) -> "T3ErrorRecord":
        """Raises on anything malformed; ``load_record`` catches."""
        if not isinstance(d, dict) or d.get("version") != _VERSION:
            raise ValueError("not a version-1 record")
        hours = d.get("hours")
        if not isinstance(hours, dict):
            raise ValueError("hours")
        rec = cls()
        for key, cells in hours.items():
            h = int(key)
            if not 0 <= h < 24 or not isinstance(cells, list):
                raise ValueError("hour")
            rec._hours[h] = [_Cell.from_dict(c) for c in cells]
        last = d.get("last_minute")
        if last is not None and (isinstance(last, bool) or not isinstance(last, int)):
            raise ValueError("last_minute")
        rec._last_minute = last
        return rec


def load_record(path: Path) -> Optional[T3ErrorRecord]:
    """The record saved at ``path``; None when missing or malformed (one
    WARNING for a malformed file).  Never raises."""
    try:
        path = Path(path)
        if not path.exists():
            return None
        return T3ErrorRecord.from_dict(json.loads(path.read_text()))
    except Exception as exc:  # noqa: BLE001
        logger.warning("T3 error record at %s unreadable (%r); starting anew",
                       path, exc)
        return None


def save_record(record: T3ErrorRecord, path: Path) -> bool:
    """Write atomically (temp file, then rename).  True on success.  Never
    raises."""
    tmp = None
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".t3_error_record.", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record.to_dict(), fh, separators=(",", ":"), allow_nan=False)
        os.replace(tmp, path)
        tmp = None
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("T3 error record save to %s failed: %r", path, exc)
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
