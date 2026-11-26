"""Where the station stands: one resolver for every process that needs it.

Fusion (and, from Stage 3, the metrology host) computes geometry, IRI and
propagation delays at the station's position.  Before v3.96 fusion built at
a fixed point in Kansas when no position reached it (audit C1, C4, C5).  The
rule now runs in one place:

1. ``[station] latitude`` and ``longitude``: both numbers, in range, and not
   both 0.0 (the config template's placeholder).  ``source="precise"``.
2. Else ``[station] grid_square``: at least 4 characters, not a ``<...>``
   placeholder, a well-formed Maidenhead locator.  Its centre,
   ``source="grid"``.  A 6-character grid centre lies within about 5 km of
   the antenna.
3. Else refuse with ``StationPositionError``.  A process that cannot place
   the station exits ``EX_CONFIG`` (78); it never guesses a place.

Precise coordinates never reach a log line: ``describe()`` and the error
text name the grid and the config keys only.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from hamsci_dsp.geometry import grid_to_latlon, latlon_to_grid

EX_CONFIG = 78
"""sysexits.h EX_CONFIG: "refused for configuration".  Units that can
refuse carry ``RestartPreventExitStatus=78``."""

# Field (A-R), square (0-9), then optional pairs: subsquare (a-x), extended
# square (0-9), extended subsquare (a-x) -- 4, 6, 8 or 10 characters, as in
# the config template's own example "FN31pr42ab".  Only the first 6
# characters set the position.
_GRID_RE = re.compile(
    r"^[A-Ra-r]{2}[0-9]{2}(?:[A-Xa-x]{2}(?:[0-9]{2}(?:[A-Xa-x]{2})?)?)?$")

_HOW_TO_FIX = (
    "set [station] latitude and longitude (decimal degrees), or "
    "[station] grid_square (4, 6, 8 or 10 characters, e.g. FN31pr), in the "
    "hf-timestd config"
)


def grid_for_log(lat: float, lon: float) -> str:
    """The 6-character grid of (lat, lon), for a log line.

    Logs name the grid, never the precise latitude and longitude.  A value
    the grid cannot hold (None, NaN, out of range) gives "<no position>"
    rather than an exception, so a log line never stops a constructor."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return "<no position>"
    # latlon_to_grid wraps a value out of range instead of refusing it.
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return "<no position>"
    return latlon_to_grid(lat, lon, 6)


def km_for_log(distance_km: float) -> int:
    """A transmitter distance rounded to the nearest 10 km, for a log line.

    Distances to WWV, WWVH and BPM to 1 km would place the receiver to a km
    or two, finer than the grid.  Logs only; calculations keep the exact
    distance."""
    return int(round(float(distance_km) / 10.0)) * 10


class StationPositionError(ValueError):
    """The config places the station nowhere.  The message names the config
    keys to set and never a coordinate."""


@dataclass(frozen=True)
class StationPosition:
    lat: float
    lon: float
    source: str  # "precise" | "grid"
    grid: str  # 6 characters (4 when only a 4-character grid was given)

    def describe(self) -> str:
        """For logs: the source and the grid, never a coordinate."""
        if self.source == "precise":
            return f"grid {self.grid} (precise position held, not logged)"
        return f"grid {self.grid} centre"


def _number(value: object) -> float | None:
    """A finite float, or None.  Booleans and strings do not count."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _normalise_grid(grid: str) -> str:
    """Field upper case, subsquare lower case: ``fn31PR`` -> ``FN31pr``."""
    return grid[:2].upper() + grid[2:4] + grid[4:6].lower()


def resolve_station_position(
    config: dict,
    config_path: Optional[Union[str, Path]] = None,
) -> StationPosition:
    """The station's position from the config's ``[station]`` table.

    Raises ``StationPositionError`` when neither a precise position nor a
    usable grid square exists.  ``config_path``, when given, goes into the
    error text (the path only), so a config that could not be read is not
    mistaken for one without a position."""
    station = config.get("station") if isinstance(config, dict) else None
    if not isinstance(station, dict):
        station = {}

    lat = _number(station.get("latitude"))
    lon = _number(station.get("longitude"))
    if (
        lat is not None
        and lon is not None
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
        and not (lat == 0.0 and lon == 0.0)
    ):
        return StationPosition(
            lat=lat, lon=lon, source="precise",
            grid=latlon_to_grid(lat, lon, 6),
        )

    raw = station.get("grid_square")
    grid = raw.strip() if isinstance(raw, str) else ""
    if (
        len(grid) >= 4
        and not (grid.startswith("<") and grid.endswith(">"))
        and _GRID_RE.match(grid)
    ):
        grid = _normalise_grid(grid[:6])
        try:
            glat, glon = grid_to_latlon(grid)
        except ValueError:
            glat = glon = None  # falls through to the refusal
        if glat is not None and glon is not None:
            return StationPosition(lat=glat, lon=glon, source="grid", grid=grid)

    where = (
        f" in {config_path} (a missing or unreadable file reads as empty)"
        if config_path is not None else ""
    )
    raise StationPositionError(
        f"no station position{where}: " + _HOW_TO_FIX
        + ".  A latitude/longitude of 0.0/0.0 and a <...> grid count as unset."
    )
