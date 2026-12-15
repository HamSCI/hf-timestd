"""Where the authority manager's settings live in the station config.

The authority runner (``build_authority_runner_from_config``) reads them,
and so does every process that follows the manager's output and needs to
know how often it writes (the T3 admission gate).  One reader keeps the
two from disagreeing.  ``load_station_config`` reads the TOML itself, for
both the fusion service and the authority service.  This module imports
nothing heavy, so a recorder, metrology or authority process can use it
without loading fusion.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

#: Where the station config lives in production.
DEFAULT_CONFIG_PATH = Path('/etc/hf-timestd/timestd-config.toml')


def load_station_config(path) -> dict:
    """The TOML at ``path``, or {} when it is missing or unreadable.

    {} fails closed: no anchor closure, and T3 not admitted."""
    try:
        path = Path(path)
        if not path.exists():
            return {}
        import toml
        return toml.load(str(path)) or {}
    except Exception as e:  # noqa: BLE001
        log.warning(f"Could not read config {path}: {e}")
        return {}


#: The manager's tick, when ``[timing.authority_manager] interval_sec``
#: does not say.
DEFAULT_INTERVAL_SEC = 30.0


def authority_manager_section(config: Optional[dict]) -> dict:
    """``[timing.authority_manager]``, else the legacy ``[timing.authority]``
    sub-table when it is a dict, else ``{}``.  Never raises.

    ``[timing] authority`` as a scalar belongs to sigmond (see the runner),
    and reads here as no section."""
    timing: Any = (config or {}).get("timing", {}) if isinstance(config, dict) else {}
    if not isinstance(timing, dict):
        return {}
    section = timing.get("authority_manager", None)
    if isinstance(section, dict):
        return section
    legacy = timing.get("authority", None)
    return legacy if isinstance(legacy, dict) else {}


def authority_interval_sec(config: Optional[dict]) -> float:
    """``interval_sec`` as the runner reads it: ``float()`` of the value,
    default ``DEFAULT_INTERVAL_SEC``.  A value ``float()`` rejects raises,
    as it always has for the runner."""
    return float(authority_manager_section(config).get(
        "interval_sec", DEFAULT_INTERVAL_SEC))


#: The tiers GPS feeds: the only ones the GPS-absent switch may withhold.
GPS_TIERS = frozenset({"T6", "T5", "T4"})


def withheld_tiers(config: Optional[dict]) -> frozenset:
    """``[timing.authority_manager] withhold_tiers``: the GPS-absent test
    switch.  A list naming T6, T5 or T4 (case and space do not matter).
    The tiers it names keep measuring, and the shadow rows keep their
    numbers as truth, but none of them holds authority, witnesses, serves
    T3 as a reference or gets adopted by the judge.  Anything else in the
    list, or a value that is not a list, logs a WARNING and withholds
    nothing it does not name.  Never raises."""
    try:
        value = authority_manager_section(config).get("withhold_tiers")
    except Exception:  # noqa: BLE001
        return frozenset()
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        log.warning("[timing.authority_manager] withhold_tiers = %r is not a "
                    "list; withholding nothing", value)
        return frozenset()
    out = set()
    for item in value:
        name = str(item).strip().upper() if isinstance(item, str) else None
        if name in GPS_TIERS:
            out.add(name)
        else:
            log.warning("[timing.authority_manager] withhold_tiers: %r is not "
                        "T6, T5 or T4; ignored", item)
    return frozenset(out)


def judge_withheld_tiers(judge_cfg: Optional[dict],
                         timing_section: Optional[dict]) -> dict:
    """The offset judge's config with ``withheld_tiers`` filled from the
    authority manager's switch, so the recorder's judge and the fusion
    service's manager withhold the same tiers.  An explicit
    ``[timing.offset_judge] withheld_tiers`` wins."""
    cfg = dict(judge_cfg or {})
    if "withheld_tiers" not in cfg:
        cfg["withheld_tiers"] = sorted(withheld_tiers(
            {"timing": timing_section if isinstance(timing_section, dict) else {}}))
    return cfg
