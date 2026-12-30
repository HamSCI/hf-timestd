#!/usr/bin/env python3
"""
HF Time Standard Core Recorder V2 - Using ka9q-python RadiodStream

ACTIVE IMPLEMENTATION (v3.11+, Dec 2025)
This is the primary recorder implementation, replacing the legacy `CoreRecorder` (v1)
and `RTPReceiver`.

Simplified recorder that uses ka9q-python's RadiodStream for RTP handling.
This eliminates custom RTPReceiver and PacketResequencer code.

Responsibilities:
1. Discover/create channels in radiod via ka9q-python
2. Create RadiodStream for each channel
3. Receive decoded IQ samples via callback
4. Write to Phase 1 archive and queue for Phase 2/3

ka9q-python handles:
- RTP packet reception
- Packet resequencing
- Gap detection and filling
- Sample decoding
- Quality metrics
"""

import hashlib
import logging
from hf_timestd.core.station_position import grid_for_log
import signal
import sys
import os
import time
import json
import threading
import subprocess
import socket
import math
import numpy as np
from collections import deque
from pathlib import Path
from typing import Dict, Optional, List, Tuple
from dataclasses import dataclass
from datetime import datetime, timezone

# Systemd watchdog support
try:
    from systemd import daemon as systemd_daemon
    SYSTEMD_AVAILABLE = True
except ImportError:
    SYSTEMD_AVAILABLE = False
    logger = logging.getLogger(__name__)
    logger.warning("systemd-python not available, watchdog disabled")

from ka9q import discover_channels, RadiodControl, ChannelInfo, StreamQuality, Encoding, parse_encoding

from .stream_recorder_v2 import StreamRecorderV2, StreamRecorderConfig
from .batch_rtp import resolve_batch_rtp  # noqa: F401  (re-exported; tests import it here)
from .binary_archive_writer import DEFAULT_ARCHIVE_DTYPE
from .quality_snapshot import QualitySnapshotWriter
from .counter_map_probe import CounterMapProbe
from .ts1_channel import (
    FLEET_ADC_RATES_HZ,
    MIN_PLAUSIBLE_ADC_HZ, adc_rate_from_status, nyquist_alias_hz, pilot_candidates_hz,
    resolve_t6_pilot,
)
from hf_timestd.core.t6_sample_slip import SampleSlipDetector
from hf_timestd.core.t6_slip_log import describe_slip, record_slip
from .anchor_pair import read_anchor_pair
from hamsci_dsp.counter_map import CounterMap
# Module scope: the coast bound is a class attribute, evaluated
# at import time, and must stay tied to the precision field's
# saturation point rather than drifting from it.
from .t6_shm_pair import PRECISION_CEILING
# NOTE (2026-02-03): Bootstrap functionality migrated into MetrologyEngine.
# The recorder now always archives immediately. MetrologyEngine's fusion_state
# handles timing lock internally using wider search windows until locked.

logger = logging.getLogger(__name__)

# How long an accepted TS-1 edge stays usable after the last acceptance.
# One chunk (300 s): an edge older than the chunk it would place has no
# business placing it, while anything shorter throws away a good phase over
# a single refused fold block.  See _feed_pulse_edge_to_writers.
PULSE_EDGE_STALE_AFTER_S = 300.0

# radiod auto-destruct timer for our channels (units: radiod main-loop
# frames, ~50 Hz at default 20 ms blocktime → 6000 frames ≈ 120 s).
# Without this, channels we allocated stay live in radiod forever after
# the python process exits — radiod has no way to know we're gone, so
# it keeps streaming bandwidth that nobody consumes. CoreRecorderV2
# starts a keepalive thread that refreshes this every ~30 s while
# we're running; on clean exit + crash the channel auto-destructs in
# at most LIFETIME / 50 seconds.
RADIOD_LIFETIME_FRAMES = 6000


def get_host_ip() -> str:
    """Detect main network interface IP."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 1))
        IP = s.getsockname()[0]
    except Exception as e:
        logger.debug(f"Caught exception: {e}")
        IP = '127.0.0.1'
    finally:
        s.close()
    return IP

def allocate_stable_ssrc(freq_hz: float, preset: str, sample_rate: int) -> int:
    """
    Allocate a stable, deterministic SSRC using SHA-256.
    
    This matches the specific parameters we care about for uniqueness:
    Frequency, Preset, and Sample Rate.
    """
    # Create unique string key
    key = f"{int(freq_hz)}:{preset.lower()}:{int(sample_rate)}"
    
    # Hash it using SHA-256 for stability across processes/machines
    # (Python's hash() is randomized and changes per process)
    sha = hashlib.sha256(key.encode('utf-8')).digest()
    
    # Take first 4 bytes as integer
    val = int.from_bytes(sha[:4], byteorder='big')
    
    # Ensure it's a valid positive 31-bit SSRC (0 to 0x7FFFFFFF)
    # This avoids signed/unsigned issues and reserved ranges
    return val & 0x7FFFFFFF





# One PPS period.  The MF reports chain delay as a modular position in
# [0, SR) -- see bpsk_pps_calibrator_mf, which deliberately does NOT wrap and
# delegates absolute resolution to the disambiguation logic here.
_T6_PPS_PERIOD_NS = 1_000_000_000

# Where in its second a PPS edge may fall and still be physical: the
# TS-1 -> coax -> RX888 -> radiod chain spans milliseconds to ~150 ms
# (docs/TSL3_COSTAS_DRIFT_2026-05-18.md, "Layer B").
_T6_PLACEMENT_MAX_NS = 250_000_000


def format_native_anchor_log(anchor, tier) -> str:
    """The one anchor-capture log shape, shared by every capture path.

    ``scripts/t6_origin_spread.py`` derives origins from these lines and
    needs rtp, utc_ns AND sr from each.  Two of the three capture sites
    used to hand-roll a shorter form — the external-reference lines
    omitted sr, and its "already aligned" variant omitted utc_ns too —
    so those anchors were invisible to the tool.  Formatting in one
    place, pinned by a test against the tool's own regex, keeps producer
    and consumer from drifting apart again.
    """
    return (f"native_anchor: rtp={anchor.anchor_rtp}, "
            f"utc_ns={anchor.anchor_utc_ns}, "
            f"sr={anchor.sample_rate_hz}, tier={tier}")


def archive_totals(channels: Dict[str, dict]) -> Dict[str, int]:
    """Sum the archive writers' placed and lost samples over the channels.

    A channel whose ``archive`` is not a dict archives nothing and adds
    nothing."""
    placed = lost = 0
    for ch in channels.values():
        a = ch.get('archive')
        if isinstance(a, dict):
            placed += a.get('samples_placed', 0)
            lost += a.get('samples_lost', 0)
    return {'total_archive_samples_placed': placed,
            'total_archive_samples_lost': lost}


def newest_sample_rtp(quality) -> Optional[int]:
    """RTP label of the sample just past the newest DELIVERED one.

    ``quality.last_rtp_timestamp`` is the last RECEIVED packet's header,
    stamped before the resequencer runs; ka9q-python added
    ``delivered_rtp_start`` specifically to replace that use for sample
    labelling ("the latter ... desynchronizes from delivered samples
    under loss", stream_quality.py) after the T6 origin slips of
    2026-08-11.  The delivered batch runs from ``delivered_rtp_start``
    for ``batch_samples_delivered`` samples, so its leading edge -- the
    newest sample we actually hold -- is their sum.

    Falls back to the received header when the producer predates the
    field, which is the pre-fix behavior.
    """
    start = getattr(quality, "delivered_rtp_start", None)
    n = getattr(quality, "batch_samples_delivered", 0) or 0
    if start is None:
        last = getattr(quality, "last_rtp_timestamp", None)
        return None if last is None else int(last) & 0xFFFFFFFF
    return (int(start) + int(n)) & 0xFFFFFFFF


def resolve_chain_delay_calib_s(t6_config) -> float:
    """The coarse-path chain delay actually asserted, per the convention.

    ``chain_delay_calib_s`` is the fine stage's ``filter_group_delay_ns``
    in seconds, on the NMEA-named coarse path — the same millisecond-class
    constant, asserted from configuration.  Under CONTENT-time labels the
    only delay between antenna and sample is the µs-class analog path
    (``delay_budget_ns``), so this is not applied; under ``legacy`` it is,
    unchanged.

    Retiring one without the other would be worse than retiring neither:
    the fine stage would label content-true while the coarse stage kept
    labelling 16.6 ms later, so the two planes would disagree by exactly
    the constant the convention exists to remove.
    """
    configured = float((t6_config or {}).get("chain_delay_calib_s", 0.0))
    convention = str(
        (t6_config or {}).get("labeling_convention", "content")
    ).strip().lower()
    return configured if convention == "legacy" else 0.0


# ``labeling_convention`` (legacy | content) selects the reference plane of
# docs/design/MEASUREMENT_MODEL.md §1 — §8 names the two planes
# ``measurand_plane`` and ``calibration_plane`` — and nothing else.  It is
# not a mode.  Every branch on it in this file makes that one choice.


def t6_chain_delay_uncalibrated(t6_config) -> bool:
    """True when T6 is enabled but asserts a zero RF chain delay.

    ``chain_delay_calib_s`` is asserted, never derived
    (T6_ORIGIN_ASSERTION_DESIGN §5), and defaults to 0.0.  Unset, it
    claims the TS-1 BPSK modulator -> coax -> RX-888 ADC -> radiod DSP
    -> RTP path takes exactly no time, so the anchor pins to the integer
    second and every label is early by the whole chain delay (B4
    2026-08-15: -16.098 ms against T4, with the capture log recording
    the +15.863 ms it had just measured and discarded).

    Reporting only -- deriving the value here is precisely what the
    assertion design removed.
    """
    if not t6_config.get("enabled", False):
        return False
    convention = str(
        t6_config.get("labeling_convention", "content")).strip().lower()
    if convention != "legacy":
        # Under content labels an unset chain delay is CORRECT — warning
        # about it would train operators to set the retired constant.
        return False
    return float(t6_config.get("chain_delay_calib_s", 0.0)) == 0.0


def _t6_pps_edge_phase_keys(chain_delay_ns) -> dict:
    """Publish where the recovered edge falls inside the named second.

    The number reads about 0.5955 s and measures the coarse cascade's naming
    of the second.  No analogue path in this station spans half a second, so
    the old name `chain_delay_ns` described nothing it held — and it collided
    with the client contract's `RADIOD_<id>_CHAIN_DELAY_NS`, a real per-radiod
    path delay that every timing-critical client subtracts from its UTC.
    Nothing publishes that fact yet, so the collision stays latent; an
    implementer wiring the mechanism as written and reaching for the matching
    name would move every client by 596 ms.

    Both keys go out for one release.  `core-recorder-status.json` serves as a
    published surface, so the old name earns a deprecation window even though
    no consumer outside hf-timestd reads it today.  See
    docs/design/TIMING_PROVENANCE_MODEL.md §4.5.  A release here means an
    `smd` bless of an image carrying this rename (mjh, 2026-09-04): the old
    key retires one bless after that, read from the bless ledger, not the
    calendar.
    """
    return {
        'edge_phase_in_named_second_ns': chain_delay_ns,
        # DEPRECATED — retire one smd bless after a blessed image carries
        # the rename (first shipped 2026-09-01).
        'chain_delay_ns': chain_delay_ns,
    }


def t6_refusal_status_keys(refusal: Optional[dict]) -> dict:
    """The ``t6_pps.acquisition_refusal_*`` keys hpps-watchdog greps.

    Flat, because the watchdog reads the file with grep rather than a
    JSON parser, and present with null values while no refusal is
    current, so a reader can tell "none" from "older producer".
    """
    refusal = refusal or {}
    return {f'acquisition_refusal_{k}': refusal.get(k)
            for k in ('reason', 'since_utc', 'duration_s', 'refusals',
                      'placement_ms', 'placed_by', 't4_reference',
                      'restart_cures')}


def wrap_chain_delay_ns(effective_ns: int) -> int:
    """Fold a chain delay onto the representative nearest zero.

    ``effective = raw + disambiguation_shift`` is modular in the PPS period,
    but the disambiguation shift is bounded to +/-0.5 s by construction
    (``offset_sec = wall - round(wall)``).  So ``effective`` can only reach
    ``raw +/- 500 ms`` while the plausibility guard demands +/-250 ms -- those
    intersect only for ``raw <= 750 ms``.  Above that the guard could never be
    satisfied and T6 refused every locked cycle indefinitely (B4, 2026-08-14:
    raw pinned at 843.4 ms by an RTP-epoch re-base after a radiod restart,
    zero anchors for 4+ hours).

    Folding first makes the guard test the physical quantity it means to test.
    Values already inside the band are returned unchanged.
    """
    half = _T6_PPS_PERIOD_NS // 2
    return ((int(effective_ns) + half) % _T6_PPS_PERIOD_NS) - half


def label_plane_measure_for(timing_section: dict) -> bool:
    """May the judge MEASURE the label→host plane offset?

    Only when the two planes actually differ — i.e. under content-time
    labels.  Under the legacy convention the anchor folds the pipeline
    latency into the label, so the planes coincide; whatever the tracker
    measured there would be T6's own residual, and correcting by it would
    cancel the disagreement the cross-bench gate exists to detect.
    Derived from the labelling convention rather than configured
    separately, so the two cannot drift apart.  The convention selects the
    reference plane of MEASUREMENT_MODEL.md §1 and nothing else.
    """
    t6 = (timing_section or {}).get('t6_pps', {}) or {}
    convention = str(t6.get('labeling_convention', 'content')).strip().lower()
    return convention != 'legacy'


def chain_delay_identity_for(timing_section: dict) -> dict:
    """The parts of the T6 chain that config can change, for the judge's
    stored chain delay (spec 2026-10-27 §2).

    A stored record whose identity differs from this one is set aside and
    learned again.  Read from ``[timing.t6_pps]``, falling back to the
    legacy ``[timing.l6_pps]``; a missing key reads as 0.0.
    """
    section = timing_section or {}
    t6 = section.get('t6_pps')
    if t6 is None:
        t6 = section.get('l6_pps')
    t6 = t6 or {}

    def _f(key: str) -> float:
        try:
            return float(t6.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    return {
        't6_frequency_hz': _f('frequency_hz'),
        't6_sample_rate': _f('sample_rate'),
        'low_edge_hz': _f('low_edge_hz'),
        'high_edge_hz': _f('high_edge_hz'),
    }


# Channel gain policy (Michael, 2026-10-23): no AGC, 0 dB, F32 carries range.
AGC_POLICY_ENABLE = 0
AGC_POLICY_GAIN_DB = 0.0


#: Buffer long enough to hold a whole six-minute WWVB symbol when a decode pass
#: runs up to 30 s after it ends.  About 13 MB at 4 kS/s.
WWVB_EXTENDED_WINDOW_S = 400.0
#: Samples missing for longer than this mean radiod restarted; its oscillator then
#: starts at a new phase, and the WWVB phase count begins again.
WWVB_PHASE_MAX_LOSS_S = 3.0


class CoreRecorderV2:
    """
    Core recorder V2: Uses ka9q-python RadiodStream and RadiodControl.
    
    Design principles:
    - Leverage ka9q-python for RTP and channel management
    - Minimal custom code
    - Anti-hijacking: only modify channels with our destination
    - Optimized for reliability
    """
    
    def __init__(self, config: dict):
        """
        Initialize core recorder.
        
        Args:
            config: Configuration dict with:
                - output_dir: Base directory for archives
                - station: Station metadata (callsign, grid, instrument_id)
                - channels: List of channel configs
                - channel_defaults: Default parameters for channels
                - status_address: Radiod status address
        """
        self.config = config
        # A-axis observer; see attach_a_level_provider (#41).
        self._a_level_provider = None
        # Cross-channel counter calibration for ledger v2 (#42/#43).
        self._t6_epoch = None
        self._peer_epoch = None
        self._peer_rate_hz = None
        self._t6_epoch_last_obs = None
        self._t6_last_fine_est = None
        # T6's self-consistency battery (T6_ACCEPTANCE_CRITERIA.md §4)
        # and its most recent verdict.  The battery is built lazily on
        # first acquisition, because its fold_seconds comes from the
        # estimate the fine stage actually produced, not from config.
        self._t6_battery = None
        self._t6_last_verdict = None
        # Failing criteria on a RUNNING T6 (spec §5.1).  Empty when
        # healthy.  Set by ``_t6_note_verdict``; never demotes -- see
        # that method's docstring.
        self._t6_suspect = ()
        # Pre-trigger IQ ring; off unless configured (#43).
        self._t6_anomaly = None
        # T6-channel block-drop counter: this channel is not
        # archived, so nothing else counts its losses.
        self._t6_zero_fill = None
        self._t6_zero_fill_logged = 0.0
        # Single-ADC-sample slips, read from the pilot's phase.  Built once
        # T6 has resolved its pilot, because it needs radiod's ADC rate.
        self._t6_slip = None
        self._t6_slip_off_reason = 'T6 not started'
        self._t6_slip_said = None
        self.output_dir = Path(config['output_dir'])
        self.output_dir.mkdir(parents=True, exist_ok=True)
        
        # Determine engine type: check ka9q.source first, then recorder.engine
        ka9q_section = config.get('ka9q', {})
        self.recorder_config = config.get('recorder', {})
        # Fail at startup, not at the first chunk flush, on a bad archive_dtype.
        from .binary_archive_writer import f16_compression_warning, validate_archive_dtype
        validate_archive_dtype(self.recorder_config.get('archive_dtype', DEFAULT_ARCHIVE_DTYPE))
        # One warning per process, not one per channel's writer.
        f16_warning = f16_compression_warning(
            self.recorder_config.get('archive_dtype', DEFAULT_ARCHIVE_DTYPE),
            self.recorder_config.get('compression', 'none'))
        if f16_warning:
            logger.warning(f16_warning)
        self.engine_type = (
            ka9q_section.get('source')
            or self.recorder_config.get('engine', 'radiod')
        )
        if self.engine_type not in ('radiod', 'phase-engine'):
            logger.warning(f"Unknown engine type '{self.engine_type}', defaulting to 'radiod'")
            self.engine_type = 'radiod'

        # Resolve the status/control address.
        # When source is 'phase-engine', use its status multicast address
        # (from ka9q.phase_engine_status or the well-known default 239.99.1.1)
        # instead of the radiod status address.
        # The radiod's status name as configured, kept before discovery
        # rewrites ``status_address`` (to an IP, or to the phase-engine's
        # 239.99.1.1).  t6-anchor.json carries it so a client can refuse an
        # anchor that belongs to another radiod.
        from ..config_utils import resolve_ka9q_status as _cfg_status
        self._configured_status_name = (
            config.get('status_address')
            or _cfg_status({'ka9q': ka9q_section}) or '')
        if self.engine_type == 'phase-engine':
            self.status_address = ka9q_section.get(
                'phase_engine_status', '239.99.1.1'
            )
            logger.info(f"Engine type is phase-engine, using status address: {self.status_address}")
        else:
            self.status_address = config.get('status_address')
            if not self.status_address:
                # Prefer new `status` field (RADIOD-IDENTIFICATION.md
                # §3.1); fall back to legacy `status_address` with
                # DeprecationWarning via resolve_ka9q_status.
                from ..config_utils import resolve_ka9q_status
                self.status_address = resolve_ka9q_status(
                    {'ka9q': ka9q_section}) or None

        if not self.status_address:
            raise ValueError("Configuration missing 'status_address' in [ka9q] section")

        # Try to resolve status address, falling back to discovery if needed
        from ka9q.utils import resolve_multicast_address
        try:
            resolve_multicast_address(self.status_address, timeout=2.0)
        except Exception:
            logger.warning(f"Failed to resolve configured address '{self.status_address}', attempting auto-discovery...")
            from ka9q.discovery import discover_radiod_services

            services = discover_radiod_services(timeout=5.0)
            if not services:
                logger.error("Discovery failed: No radiod services found!")
            else:
                logger.info(f"Discovered {len(services)} radiod services: {[s['name'] for s in services]}")
                selected = None
                for s in services:
                    if self.status_address.replace('.local', '') in s['name'] or self.status_address in s['name']:
                        selected = s
                        break
                if not selected:
                    selected = services[0]
                if selected:
                    logger.warning(f"Redirecting to discovered service: '{selected['name']}' at {selected['address']}")
                    self.status_address = selected['address']

        # client_id makes ka9q-python derive a per-(client, radiod)
        # multicast destination (CONTRACT v0.3 §7) so hf-timestd's
        # channels never share a multicast group with peer clients on
        # the same radiod.  Requires ka9q-python ≥ 3.14.0; with older
        # ka9q-python the kwarg is silently ignored.
        self.control = RadiodControl(self.status_address,
                                      client_id="hf-timestd")

        # Each channel's own counter map, learned from its status pair
        # (ka9q-radio e5f790dd: every channel starts its own RTP counter).
        self._counter_probe = CounterMapProbe(self.control)
        self._counter_maps: Dict[str, CounterMap] = {}   # by channel description
        self._t6_counter_map: Optional[CounterMap] = None
        self._counter_rr = 0
        self._counter_pub_failing: set = set()
        self._counter_mono = time.monotonic

        # Station config
        self.station_config = config.get('station', {})

        # Contract v0.3 §7: ka9q-python owns data-multicast derivation.
        # Clients do not compute or pass destination=; ka9q-python assigns
        # it deterministically and returns the resolved address in
        # ChannelInfo.  Deprecated override keys are warned about but
        # still honored for rollback (remove in v8.0.0).
        ka9q_cfg = config.get('ka9q', {}) or {}
        deprecated_override = (ka9q_cfg.get('data_destination')
                               or config.get('radiod_multicast_group'))
        if deprecated_override:
            logger.warning(
                "config key [ka9q].data_destination / radiod_multicast_group "
                "is deprecated under contract v0.3 §7; ka9q-python now "
                "derives the multicast group.  Ignoring override "
                f"{deprecated_override!r}."
            )
        self.data_destination = None  # filled from ChannelInfo at runtime
        
        # Channel specs and defaults
        # Channels can be at top level or in recorder section
        self.channel_specs = config.get('channels', []) or self.recorder_config.get('channels', [])
        self.channel_defaults = config.get('channel_defaults', {}) or self.recorder_config.get('channel_defaults', {
            'preset': 'iq',
            'sample_rate': 20000, # Keeping this one as a safe fallback for the dict itself if completely missing, but code below will enforce logic.

            'agc': 0,
            'gain': 0.0,
            'encoding': Encoding.F32
        })
        
        # Channel info from discovery (ssrc -> ChannelInfo)
        self.channel_infos: Dict[int, ChannelInfo] = {}
        
        # Per-channel recorders (ssrc -> StreamRecorderV2)
        self.recorders: Dict[str, StreamRecorderV2] = {}

        # (multi_or_control, ssrc) pairs — populated as channels are
        # provisioned, used by the keep-alive thread to refresh radiod's
        # LIFETIME timer so the channels self-destruct after we exit.
        self._lifetime_entries: list = []
        self._lifetime_thread: Optional[threading.Thread] = None
        
        logger.info(f"CoreRecorderV2: {len(self.channel_specs)} channels configured")
        logger.info(f"  Defaults: preset={self.channel_defaults.get('preset')}, "
                   f"sample_rate={self.channel_defaults.get('sample_rate')}")
        
        # NTP status cache
        self.ntp_status = {'offset_ms': None, 'synced': False, 'last_update': 0}

        # Shared-MultiStream rollout flag (plan: tasks/todo.md).  When
        # true, _initialize_channels() registers every archive channel
        # on a single MultiStream that owns one UDP socket for the
        # whole service, instead of every StreamRecorderV2 owning its
        # own RadiodStream + socket.  Default false during the
        # step-by-step rollout; the flag flips once steps 1-6 land
        # and step-7 verification on bee1 confirms the timing chain
        # is preserved.  Operator can keep it false to roll back.
        self._use_shared_multistream = bool(
            self.recorder_config.get('shared_multistream', False)
        )
        # Populated in _initialize_channels when shared mode is on.
        self._multi = None

        # T6 BPSK PPS chain-delay calibrator
        # Uses a bare RadiodStream (no archive writer) — the BPSK channel
        # exists only to feed the calibrator, not for storage.
        # NOTE: the public terminology was renamed L6→T6 (T-level authority
        # tier; see authority_manager.T_LEVELS_RANKED). The config section
        # is canonically ``[timing.t6_pps]``; older deployed configs using
        # the historical ``[timing.l6_pps]`` key still load with a
        # one-time deprecation warning (see config-key backward-compat
        # block in __init__).  Status JSON key is ``t6_pps``.
        self._t6_calibrator = None
        self._t6_stream = None  # RadiodStream for BPSK channel
        # T6 channel's ChannelInfo — saved during _start_t6_stream so that
        # rtp_to_wallclock can compute wall-time of detected edges for the
        # TSL3 SHM feed below.
        self._t6_channel_info = None
        # SHM unit 2 (TSL3): direct BPSK PPS feed to chrony.  Bypasses
        # fusion's tick-detection uncertainty so chrony can see BPSK
        # precision at its own quantization-limited floor (~31 us at
        # 16 kHz) rather than the HF-fusion floor (~150 us).
        self._t6_shm = None
        self._t6_last_pushed_rtp = None

        # Count of HPPS SHM pushes.  The periodic "T6 SHM diag" log line
        # that once paired with it sat inside the diff-sidecar (HFPS)
        # block, so it never ran on any station; it went with that
        # block on 2026-09-04 (RESIDUE_AUDIT §3.4).
        self._t6_shm_push_count = 0
        # Residual published by the cascade as T6's local_minus_source_ns
        # (the value chrony sees as TSL3 offset, computed at every SHM
        # update site).  Pattern B publication channel per
        # docs/TIMING-PIPELINE-WIRING.md §9 step 1.  None until first
        # SHM push.  Stored in ns to match `rtp_to_utc_offset_ns`
        # convention.
        self._t6_last_local_minus_source_ns = None
        # Rolling window of recent chain_delay_ns values (one per
        # accepted PPS edge, ~1 Hz).  std-dev across the window is the
        # observed BPSK matched-filter jitter — the dominant physical
        # uncertainty contribution to TSL3.  Published in the status
        # JSON as t6_pps.chain_delay_ns_std_ns; BpskPpsProbe converts
        # it to authority.t6_sigma_ms (floored at sigma_floor_ms so we
        # don't under-claim during calm windows).  60 samples ≈ 1 min
        # of recent history — long enough to average out per-PPS noise,
        # short enough that a real degradation shows up within 1 min.
        self._t6_chain_delay_history = deque(maxlen=60)
        # Kept alongside for diagnostics: std of the residual we push
        # to chrony.  In normal operation this is near-zero (the
        # integer-second-residual stays inside one ns quantum when
        # chrony has the local clock well-disciplined and the anchor
        # is the frozen ChannelInfo); it is NOT the right authority
        # σ signal but stays visible in the probe.detail block for
        # debugging.
        self._t6_local_minus_source_history = deque(maxlen=60)
        # hf-timestd-native (RTP, UTC) anchor — the single source of
        # truth for T6 RTP→UTC labelling.  Captured once at first
        # BPSK PPS lock by pairing the matched-filter edge RTP with
        # the LB-1421 USB-NMEA UTC second.  Pure arithmetic from this
        # anchor onward — no host-clock-derived projection, no
        # rtp_to_wallclock chain.  See
        # ``hf_timestd.core.native_anchor`` and the §1 substrate
        # principle in ``docs/ARCHITECTURE-FIRST-PRINCIPLES.md``.
        #
        # Lifecycle: None at startup until either (a) the v2 store
        # restores it or (b) first-lock disambig captures it.
        # Invalidated (set back to None) when the calibrator unlocks
        # or the GPSDO drops to A0 — the next first-lock recaptures.
        # No continuous drift-monitor feedback; the anchor is either
        # valid or it isn't.
        self._t6_native_anchor = None
        # Spec §11 (2026-09-07): the T3 label-plane anchor — the station's
        # own VERIFIED registration, expressed as a NativeAnchor exactly
        # as T6 expresses its own.  It carries the whole-second role on a
        # T6-less station: "imagine there is no host clock at all, but
        # ONLY FUSION" (mjh).  None while T6 is authoritative or no
        # verified registration exists.  Re-derived on the 60 s
        # revalidation tick; see ``_refresh_t3_native_anchor``.
        self._t3_native_anchor = None
        self._t3_anchor_holder = None
        # Wrap-rejection guard: the BPSK calibrator algorithm has a known
        # cascade where a noise edge near the half-second mark from a real
        # edge displaces the reference and causes chain_delay to wrap by
        # ~half a second (62.5 us natural sample wobble vs 322 ms wrap).
        # We track the last accepted chain_delay and reject jumps > 1 ms,
        # keeping the previously-good correction in place. Reset to None
        # on calibrator restart so the first stable lock is always accepted.
        self._t6_last_chain_delay_ns = None
        self._t6_wrap_rejections = 0
        # Initial-accept plausibility refusals: consecutive locked cycles
        # where the disambiguated effective chain_delay exceeded the Layer B
        # physical-plausibility bound and the lock was refused.  Used only
        # to rate-limit the refusal warning; reset on every accept.
        self._t6_initial_accept_rejections = 0
        # Wall clock (monotonic) of the last disambiguation walk attempted
        # while in refusal state — throttles the retry loop to
        # T6_DISAMBIG_RETRY_INTERVAL_SEC (initial-accept otherwise re-runs
        # per sample batch, ~25 Hz, each walk shelling out to chronyc).
        self._t6_last_disambig_walk_wall = None
        # Step-recovery: track recent rejected raw chain_delays so a
        # genuine permanent step (chain_delay actually moved, not a
        # transient noise wrap) can be detected and re-disambiguated.
        # See T6_STEP_RECOVERY_WINDOW / T6_STEP_RECOVERY_TIGHT_NS for the
        # cluster criteria.
        self._t6_recent_raw = deque(maxlen=self.T6_STEP_RECOVERY_WINDOW)
        # Stuck-recovery: wall-clock time of the most recent
        # ``result.locked = True`` cycle.  If samples flow but lock
        # is never re-asserted (cascade gate keeps pps_consecutive at
        # 0 because the operating point has actually moved), reset
        # the calibrator after T6_STUCK_TIMEOUT_SEC so it re-acquires
        # at the current peak position.  Set to None until the first
        # samples arrive so we don't reset during cold start.
        self._t6_last_locked_wall = None
        # Has the matched filter ever reported ``locked``?  Gates
        # stuck-recovery, which must not fire on a station that has not
        # locked yet.  Separate from ``_t6_last_chain_delay_ns`` because
        # that variable now latches only once an anchor is CAPTURED --
        # about 90 s after first lock -- and stuck-recovery needs the
        # earlier fact.
        self._t6_mf_ever_locked = False
        # Set at first stable lock from system-clock comparison; constant
        # offset added to every calibrator chain_delay report so all
        # measurements share a common disambiguated reference frame.
        self._t6_disambiguation_ns = 0
        # Physical chain_delay calibration — initialized to 0 here;
        # re-read from self._t6_config after that attribute is assigned
        # just below.
        self._t6_chain_delay_calib_s = 0.0
        # Chain-delay persistence retired on the T6 path (anchor
        # inversion spec §6): under the inversion no ms-scale fitted
        # state exists to persist — the fine stage + authority re-derive
        # the anchor from scratch in ~fine_fold_seconds after every
        # re-lock.  The store module (bpsk_chain_delay_store) went on
        # 2026-09-04 with the diff-detector sidecar, its last user
        # (RESIDUE_AUDIT §3.4).  A leftover store file from a
        # pre-inversion build is ignored (logged once at INFO, not
        # silently — see _t6_on_samples).
        # Durable anchor ledger (t6_anchor_ledger): every captured native
        # anchor, with its raw components, so recalibrating the asserted
        # chain-delay terms later is arithmetic over the ledger instead
        # of a lost cause (journal lines rotate).
        from .t6_anchor_ledger import T6AnchorLedger
        self._t6_anchor_ledger = T6AnchorLedger()
        # T5 disambiguation reference (LB-1421 GPSDO NMEA over USB-CDC).
        # When wired, gives an integer-GPS-second reference for the
        # BPSK PPS disambiguation that bypasses chrony's discipline
        # noise entirely — closes the architectural detour where the
        # GPSDO drives TS-1 to produce the PPS we measure, but we
        # then asked chrony (disciplined by a LAN GPS NTP server) for
        # the integer second.  Instantiate via lb1421_t5_probe.py and
        # pass into this object via attach_lb1421_probe; absent
        # injection, T5 is unavailable and the disambig falls through
        # to T4 chronyc tracking as before.
        self._lb1421_probe = None
        # A device that NAMES a second but cannot PLACE one.
        #
        # An LBE-mini streams GPS time-of-day over USB and has no PPS at all,
        # so it is not a T5 source — but naming the integer second needs only
        # ±0.5 s (see `_t6_name_integer_second`), which it clears by orders of
        # magnitude.  Held in its own slot, deliberately: `_lb1421_probe` also
        # lights the T5 BENCH (`_t5_lbe1421_product`, whose docstring reads
        # "lb1421_enabled=true alone ... is sufficient to light the T5 bench"),
        # and putting a PPS-less device there would recreate exactly the ND
        # defect the capability work removed — a T5 that reports enabled and
        # never yields a reading.
        #
        # Only the naming path consults this (via `_t6_naming_probe`).  Nothing
        # else may, and a test enforces that.
        self._t6_second_namer = None
        # Config-key backward-compat: the canonical key is
        # [timing.t6_pps] (matching the T-tier authority hierarchy).
        # Older deployed configs still use [timing.l6_pps] (the
        # historical "Level 6" name); accept either, prefer t6_pps,
        # warn once on the legacy form so operators can migrate at
        # their own cadence.
        _timing_section = config.get('timing', {})

        # Task 17a: is the T3 registration anchor closure in force?
        # Resolved ONCE here, from this process's own config, and handed
        # to every piece that needs it — the judge (§18 and the FUSE
        # feed), the T3 anchor holder (the ring and the sidecar), and the
        # provider below.  Reading the file per call would put I/O on the
        # judge's tick thread and the writer's hot path, and would let
        # two components of one process disagree about the regime.
        from .anchor_closure import anchor_closure_enabled
        self._anchor_closure = anchor_closure_enabled(config)
        # Task A7: ``[timing.t3] admission`` resolves once here, and this
        # process builds ONE admission gate from it.  The gate follows the
        # decision the fusion service's authority manager publishes in
        # authority.json; the 60 s revalidation tick refreshes it (in
        # ``_refresh_t3_native_anchor``); the T3 anchor holder, the offset
        # judge and the judge's T3 bench ask it.
        from .t3_admission import t3_admission_mode
        from .t3_admission_gate import T3AdmissionGate, gate_stale_s
        self._t3_admission_mode = t3_admission_mode(config)
        self._t3_gate = T3AdmissionGate(self._t3_admission_mode,
                                        stale_s=gate_stale_s(config))

        # ── Offset Judge (docs/OFFSET-JUDGE-SPEC-2026-08-05.md, P1) ──
        # One judge per core-recorder process (spec §11: no new daemon).
        # It measures radiod's advertised epoch against the best bench
        # (T4/T2 chrony, T3 FUSE), publishes the per-source offset trend
        # to /run/hf-timestd/offset_judge.json, and supplies the
        # correction that BinaryArchiveWriter applies to labels.
        # Failure to construct/start is NON-FATAL: recording continues
        # with raw radiod mappings (pre-judge behavior).
        self._offset_judge = None
        _oj_cfg = dict(_timing_section.get('offset_judge', {}) or {})
        # The judge may only MEASURE the label→host plane offset when the
        # two planes actually differ — i.e. under content-time labels.
        # Under the legacy convention the anchor folds the pipeline latency
        # into the label, the planes coincide, and whatever the tracker
        # measured would be T6's own residual; correcting by it would
        # cancel the disagreement the cross-bench gate exists to detect.
        # Derived here rather than configured separately so the two cannot
        # drift apart.
        if 'label_plane_measure' not in _oj_cfg:
            _oj_cfg['label_plane_measure'] = label_plane_measure_for(
                _timing_section)
        # The T6 chain-delay record names the chain it was learned on;
        # a record from a different chain is set aside (spec 2026-10-27
        # §2).  Read straight from [timing.t6_pps] here because
        # self._t6_config is assigned only after the judge exists.
        self._chain_delay_identity_explicit = 'chain_delay_identity' in _oj_cfg
        if not self._chain_delay_identity_explicit:
            _oj_cfg['chain_delay_identity'] = chain_delay_identity_for(
                _timing_section)
        # T6 resolves its pilot from radiod's ADC rate at start, and binds
        # the chain-delay store to that frequency then (_bind_chain_delay_
        # identity); the store must not load against a stale frequency_hz.
        # The same section choice as chain_delay_identity_for.
        _t6_sec = (_timing_section or {}).get('t6_pps')
        if _t6_sec is None:
            _t6_sec = (_timing_section or {}).get('l6_pps')
        if (_t6_sec or {}).get('enabled', False):
            _oj_cfg.setdefault('chain_delay_defer_load', True)
        # The GPS-absent test switch reaches the judge from the authority
        # manager's section, so the two withhold the same tiers.
        from .authority_config import judge_withheld_tiers
        _oj_cfg = judge_withheld_tiers(_oj_cfg, _timing_section)
        if _oj_cfg.get('enabled', True):
            try:
                from .offset_judge import OffsetJudge
                # The judge asks the process's one T3 admission gate at
                # decision time; the 60 s revalidation tick refreshes it.
                self._offset_judge = OffsetJudge(
                    config=_oj_cfg, anchor_closure=self._anchor_closure,
                    t3_gate=self._t3_gate)
                self._offset_judge.start()
            except Exception as e:
                logger.error(
                    f"OffsetJudge init failed (recording continues with "
                    f"raw radiod mappings): {e}", exc_info=True,
                )
                self._offset_judge = None
        else:
            logger.info("OffsetJudge disabled by [timing.offset_judge] config")

        # ── T5 RTP pairing (P2, audit G5b) ──────────────────────────
        # Pairs the LB-142x NMEA integer second against the RTP counter
        # observed on the T6 stream, producing t5_lbe1421.anchor_offset_ns
        # (the field LbeT5DirectProbe consumes — previously never
        # emitted, so the T6↔T5 cross-check compared against a
        # hardcoded 0).  Exists independently of the judge because the
        # AuthorityRunner path consumes it via the status file.
        try:
            from .t5_rtp_pairing import T5RtpPairing
            self._t5_pairing = T5RtpPairing(source="t6")
        except Exception as e:
            logger.error(f"T5RtpPairing init failed (T5 stays Phase-2A): {e}")
            self._t5_pairing = None
        # HfAcquiredBench provider state (T3, task 9): (arrival_rtp,
        # arrival_mono, arrival_sample_rate) of the most recently arrived
        # sample, recorded ONLY from the generic per-archive-channel tap
        # (_wire_t5_fallback_arrival's _note_arrival_tap) — the same
        # channel/counter domain RegistrationAcquirer runs on.  Fix round
        # 1 (task 9 review F1/F2): the WWVB (4 kHz) and T6 (96 kHz)
        # streams are DIFFERENT RTP counter domains from the 24 kHz
        # archive channel the registration's rtp_ref was stamped
        # against, so neither may feed this — the carried sample_rate
        # lets HfAcquiredBench refuse a domain mismatch outright rather
        # than publish a wrong utc.  Keyed by channel (each radiod channel
        # starts its own counter); empty until an archive batch arrives.
        self._hf_arrivals: Dict[str, Tuple[int, float, int]] = {}
        # Fix 1: one least-delayed-arrival floor per archive channel's
        # counter, fed by the same tap (``_wire_t5_fallback_arrival``).
        self._hf_arrival_floors: Dict[str, object] = {}
        # P5 decoupling (2026-08-05, AC0G-B4: lb1421_enabled=true with
        # [timing.t6_pps] off left the judge stuck at T4 because the T5
        # bench only ever grounded on the T6 stream): every archive
        # stream carries its own per-stream pairing, fed from the
        # recorder's tap; _t5_bench_state prefers the T6 stream when
        # present (densest arrival cadence) and falls back to these.
        # description -> (T5RtpPairing, StreamRecorderV2)
        self._t5_fallback_pairings = {}
        self._t5_grounding_source = None    # last grounding, for the log

        # ── T6 residual-walk rate estimator (P3) ────────────────────
        # Differentiates the per-edge PPS residual (local_minus_source)
        # into an ADC-clock ppm — the judge's SECOND, independent rate
        # observable (the first is the offset-series slope).  Fed at
        # the SHM push site; reset on every native-anchor (re)capture.
        # MEASURED AND RECORDED ONLY — never resampled, never fed back
        # into labels (spec §11, audit G7).
        try:
            from .offset_judge import T6ResidualRateEstimator
            self._t6_rate_est = T6ResidualRateEstimator()
        except Exception as e:
            logger.error(f"T6ResidualRateEstimator init failed: {e}")
            self._t6_rate_est = None

        # Least-delayed-arrival filter for the T6 bench hand-off.  Fed
        # from the delivery callback (~55/s), read on the judge's tick.
        # Without it the bench publishes the stream transport latency as
        # clock error: measured -27.7 ms on B4 2026-08-14/15.
        try:
            from .t6_arrival_floor import ArrivalFloorTracker
            self._t6_arrival_floor = ArrivalFloorTracker()
        except Exception as e:
            logger.error(f"ArrivalFloorTracker init failed: {e}")
            self._t6_arrival_floor = None

        # ── T6/T5 substrate benches for the Offset Judge (P2) ───────
        # T6: NativeAnchor projection (pure counter arithmetic when a
        # valid anchor exists).  T5: the pairing product above.  Both
        # ride providers with getattr guards because the anchor and the
        # lb1421 probe materialise after __init__.
        if self._offset_judge is not None:
            try:
                from .offset_judge import (
                    NativeAnchorBench, LbeT5Bench, HfAcquiredBench,
                )
                self._offset_judge.add_bench(
                    NativeAnchorBench(
                        provider=self._t6_bench_state,
                        health_provider=self._t6_health_state,
                        precision_provider=self._t6_edge_sigma_ns))
                self._offset_judge.add_bench(
                    LbeT5Bench(provider=self._t5_bench_state))
                self._offset_judge.add_bench(
                    HfAcquiredBench(provider=self._hf_acquired_bench_state,
                                    clock_provider=self._t3_gate.clock))
                logger.info("OffsetJudge: T6 (NativeAnchor) + T5 (LB-142x "
                            "pairing) + T3 (hf_acquired) benches wired")
            except Exception as e:
                logger.error(
                    f"OffsetJudge T6/T5 bench wiring failed (judge "
                    f"continues on P1 benches): {e}", exc_info=True,
                )
            # Task 14a: §18's utc_anchor_ns comes from the label-plane
            # anchor when one is in force.  Its own guard — a wiring
            # failure here must leave the judge publishing the legacy
            # judged pair rather than nothing.
            try:
                if not self._anchor_closure:
                    # Task 17a: nothing installed at all, so §18 reads
                    # exactly as it did at c7b2106.
                    logger.info(
                        "OffsetJudge: label-plane anchor NOT wired — the "
                        "registration anchor closure is off; §18 keeps "
                        "radiod's judged pair (task 17a)")
                else:
                    self._offset_judge.set_label_anchor_provider(
                        self._label_anchor_state)
                    logger.info("OffsetJudge: label-plane anchor wired — §18 "
                                "utc_anchor_ns states the anchor's own UTC "
                                "(task 14a)")
            except Exception as e:
                logger.error(
                    f"OffsetJudge label-anchor wiring failed (§18 keeps "
                    f"the judged radiod pair): {e}")
            # Task 14 (T3 foundations): T3 against T6 in the sample plane,
            # published as offset_judge.json ``t3_shadow``.  Own guard: a
            # wiring failure costs only the shadow block.
            try:
                self._offset_judge.set_t3_shadow_provider(self._t3_shadow_state)
                logger.info("OffsetJudge: T3-vs-T6 sample-plane shadow "
                            "wired (task 14)")
            except Exception as e:
                logger.error(f"OffsetJudge t3 shadow wiring failed: {e}")
            # P3: the T6 residual-walk rate observable rides its own
            # guard — bench failure above must not cost the rate feed.
            if self._t6_rate_est is not None:
                try:
                    self._offset_judge.set_t6_rate_provider(
                        self._t6_rate_est.current)
                    logger.info("OffsetJudge: T6 residual-walk rate "
                                "observable wired (P3)")
                except Exception as e:
                    logger.error(
                        f"OffsetJudge T6 rate wiring failed (judge "
                        f"keeps offset-slope only): {e}")

        _t6_cfg = _timing_section.get('t6_pps')
        _legacy_cfg = _timing_section.get('l6_pps')
        if _t6_cfg is not None:
            self._t6_config = _t6_cfg
        elif _legacy_cfg is not None:
            logger.warning(
                "[timing.l6_pps] config key is deprecated — rename to "
                "[timing.t6_pps] to match the T-tier authority "
                "hierarchy.  Continuing to accept the legacy key for "
                "now; future releases will require [timing.t6_pps]."
            )
            self._t6_config = _legacy_cfg
        else:
            self._t6_config = {}
        # Apply chain_delay calibration knob now that _t6_config is set.
        self._t6_chain_delay_calib_s = resolve_chain_delay_calib_s(
            self._t6_config)
        if t6_chain_delay_uncalibrated(self._t6_config):
            logger.warning(
                "T6 enabled with chain_delay_calib_s unset (0.000 ms): the "
                "native anchor will pin to the integer second and every "
                "sample label will be EARLY by the whole RF chain delay. "
                "Measure it against an independent bench — the judge's "
                "shadow_residual for T6 vs T4 is exactly this quantity — "
                "and set [timing.t6_pps] chain_delay_calib_s. Asserted, "
                "never derived (T6_ORIGIN_ASSERTION_DESIGN §5)."
            )
        if self._t6_config.get('enabled', False):
            # The pilot frequency is resolved at T6 start from radiod's ADC rate
            # (ts1_channel.resolve_t6_pilot); frequency_hz, when present, is the
            # operator's declaration, checked against it.  None is fine.
            sr = int(self._t6_config.get('sample_rate',
                     self.channel_defaults.get('sample_rate', 24000)))
            # The matched-filter calibrator (textbook Costas +
            # integrate-and-dump MF).  It expects a wider channel
            # filter (±25 kHz at 96 kHz SR) for full benefit.  The
            # `use_matched_filter` switch and the legacy per-sample-Δφ
            # calibrator behind its `false` value retired 2026-09-04
            # (RESIDUE_AUDIT §3.4): the template, B4 and ND all ran
            # `true`, and the fine stage only ever rode this path.
            from hf_timestd.core.bpsk_pps_calibrator_mf import BpskPpsCalibratorMF
            self._t6_calibrator = BpskPpsCalibratorMF(
                sample_rate=sr,
                consecutive_required=self._t6_config.get('consecutive_required', 10),
                edge_tolerance_samples=self._t6_config.get('edge_tolerance_samples', 30),
                costas_loop_bw_hz=self._t6_config.get('costas_loop_bw_hz', 1.0),
                # Coarse coherent fold (2026-09-05): the per-edge detector
                # fell off its lock cliff every night on AC0G-B4
                # (48-57 dB-Hz).  K = 60 s buys 17.8 dB.  0 disables.
                fold_seconds=int(self._t6_config.get('coarse_fold_seconds', 60)),
                fold_min_snr=float(self._t6_config.get('coarse_fold_min_snr', 12.0)),
                # Diagnostic capture (opt-in).  When
                # debug_dump_path is set, the MF calibrator
                # records the matched-filter output ``y``,
                # detected peak metadata, and Costas phase per
                # batch to a single NPZ for offline analysis.
                # Used to investigate the cascade re-lock
                # against secondary candidates ~60 samples
                # away from the real PPS edge.
                debug_dump_path=self._t6_config.get('debug_dump_path'),
                debug_dump_seconds=self._t6_config.get('debug_dump_seconds', 60.0),
                debug_dump_subthreshold_factor=self._t6_config.get(
                    'debug_dump_subthreshold_factor', 0.2
                ),
                # Periodic Costas-phase log (0 disables).
                # Default off; enable in TOML for investigation
                # of the ~13-second phase excursions.
                phase_log_period_batches=self._t6_config.get(
                    'phase_log_period_batches', 0
                ),
                # Magnitude-correlation detection (opt-in).
                # When True the matched filter runs on the
                # COMPLEX signal and peak-picks on |y| — no
                # Costas dependency.  Eliminates the
                # carrier-recovery instability and the
                # per-restart chain_delay disambiguation drift
                # that the Re(s_rot) path inherits from
                # Costas's choice of operating point.  See
                # docs/HF-PPS-CHRONY-TUNING.md §5.2.
                use_magnitude_correlation=self._t6_config.get(
                    'use_magnitude_correlation', False
                ),
            )
            logger.info(f"T6 BPSK PPS calibrator (matched-filter) initialized: "
                        f"sr={sr} (pilot frequency resolved at T6 start)")

            # ── T6 anchor inversion (spec: docs/design/
            # T6_ANCHOR_INVERSION_DESIGN.md) ────────────────────
            # Fine-stage sub-sample edge localisation + the
            # anchor-authority state machine.
            fine_cfg = self._t6_fine_settings(self._t6_config)
            # Recorded in every ledger row: its absence is
            # exactly what made the 2026-08-25 15:00-15:07
            # content window indistinguishable afterwards.
            self._t6_labeling_convention = fine_cfg.get(
                'labeling_convention')
            self._t6_fine_stage = None
            self._t6_authority = None
            self._t6_authority_last_decision = None
            if fine_cfg['fine_stage_enabled']:
                from hf_timestd.core.bpsk_edge_fine_stage import (
                    BpskEdgeFineStage,
                )
                from hf_timestd.core.t6_anchor_authority import (
                    T6AnchorAuthority,
                )
                self._t6_fine_stage = BpskEdgeFineStage(
                    sr, fold_seconds=fine_cfg['fine_fold_seconds'])
                self._t6_authority = T6AnchorAuthority(
                    sr,
                    fine_cfg['delay_budget_ns'],
                    filter_group_delay_ns=fine_cfg[
                        'filter_group_delay_ns'],
                    edge_period_tolerance_ns=fine_cfg[
                        'edge_period_tolerance_ns'],
                    fine_coarse_max_ms=fine_cfg['fine_coarse_max_ms'],
                    degraded_unlock_after_sec=fine_cfg[
                        'degraded_unlock_after_sec'],
                    # Liveness: the authority needs to know the
                    # expected estimate cadence to tell "quiet"
                    # from "dead" (spec §6).
                    fine_fold_seconds=fine_cfg['fine_fold_seconds'],
                )
                logger.info(
                    "T6 anchor inversion armed: fold=%ds "
                    "delay_budget=%d ns filter_group_delay=%d ns "
                    "(asserted chain delay %.3f ms; spec: "
                    "docs/design/T6_ANCHOR_INVERSION_DESIGN.md)",
                    fine_cfg['fine_fold_seconds'],
                    fine_cfg['delay_budget_ns'],
                    fine_cfg['filter_group_delay_ns'],
                    (fine_cfg['delay_budget_ns']
                     + fine_cfg['filter_group_delay_ns']) / 1e6,
                )

            # Init TSL3 SHM feed (unit 2). Failure is non-fatal —
            # calibration still drives chain_delay_correction_ns.
            try:
                from hf_timestd.core.chrony_shm import ChronySHM
                self._t6_shm = ChronySHM(unit=2)
                if self._t6_shm.connect():
                    logger.info("T6 HPPS SHM feed enabled (unit=2)")
                else:
                    logger.warning("T6 HPPS SHM unit=2 connect failed; "
                                   "TSL3 disabled (chain_delay_correction "
                                   "still applied to channels)")
                    self._t6_shm = None
            except Exception as e:
                logger.warning(f"T6 HPPS SHM init failed: {e}")
                self._t6_shm = None

        # --- WWVB consumer state ---
        # Dedicated RadiodStream + decode worker, plumbed exactly like T6
        # (own UDP socket, own reader thread) but with no chrony feed, no
        # ring buffer, no archive.  Output goes to the JSONL ledger only
        # (Layer A+B per docs/WWVB-INTEGRATION.md §9 items 4-5; Layer C
        # Fusion ingest is a follow-up).
        self._wwvb_config = config.get('wwvb', {})
        self._wwvb_stream = None
        self._wwvb_channel_info = None
        self._wwvb_buf: deque = deque()
        self._wwvb_buf_samples: int = 0
        self._wwvb_buf_lock = threading.Lock()
        # RTP timestamp of the buffer's first (oldest) sample, kept in
        # lock-step with the deque so any sample offset maps to an RTP
        # timestamp, hence (via rtp_to_wallclock) to receiver UTC.  None until
        # the first packet, or after an RTP discontinuity clears the buffer.
        self._wwvb_anchor_rtp: Optional[int] = None
        # Layer 4 (Fusion source-pool feed) — populated by
        # _setup_wwvb_fusion_feed unless [wwvb] arrival_rows = false;
        # None / defaults keep WWVB ledger-only and out of the chrony path.
        self._wwvb_l1_writer = None
        self._wwvb_rtp_to_utc_s = None
        self._wwvb_rx_lat: Optional[float] = None
        self._wwvb_rx_lon: Optional[float] = None
        self._wwvb_processing_version = "wwvb-layer4"
        self._wwvb_learned_delay_ms = None
        self._wwvb_learned_sigma_ms = None
        self._wwvb_decode_thread: Optional[threading.Thread] = None
        self._wwvb_decode_stop = threading.Event()
        self._wwvb_first_sample_logged = False
        self._wwvb_ledger = None  # created lazily in _start_wwvb_stream
        # T3 with and without WWVB, on record only (wwvb_t3_shadow.py).
        self._wwvb_t3_shadow = None
        self._wwvb_counter_map: Optional[CounterMap] = None
        self._wwvb_status_wired = False
        # The 60 kHz carrier's phase, on record only (wwvb_phase.py).
        self._wwvb_phase = None                 # WwvbPhaseTracker
        self._wwvb_phase_record = None          # its daily files
        self._wwvb_phase_gpsdo = None           # GpsdoProbe
        self._wwvb_phase_broke = False          # stream restarted since last read

        self.ntp_status_lock = threading.Lock()

        # NOTE (2026-02-03): Bootstrap functionality migrated into MetrologyEngine.
        # The recorder now always archives immediately. MetrologyEngine's fusion_state
        # handles timing lock internally using wider search windows until locked.
        # The bootstrap_enabled config option is now ignored.
        
        # Status tracking
        self.start_time = time.time()
        # Watchdog and freshness counters — initialized here so _data_is_flowing()
        # and _check_data_freshness() never see an AttributeError on first call.
        self._wd_last_written: int = 0
        self._wd_last_advance: float = self.start_time
        self._freshness_last_written: int = 0
        self._freshness_last_advance: float = self.start_time
        # Per-channel write progress tracking — detects single-channel stalls
        # where RTP data arrives but archive writes stop (no GPS_TIME, disk full, etc.)
        self._per_channel_last_written: Dict[str, int] = {}
        self._per_channel_last_advance: Dict[str, float] = {}
        self.status_file = self.output_dir / 'status' / 'core-recorder-status.json'
        self.status_file.parent.mkdir(parents=True, exist_ok=True)
        
        # Graceful shutdown
        self.running = False
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)
    
    def _register_started_recorder(self, key, recorder):
        """Wire a just-started recorder into the lifetime keepalive + calibrator.
        Factored out so the initial pass and the deferred-retry path register
        channels identically."""
        if recorder.config.ssrc:
            self._lifetime_entries.append((self.control, recorder.config.ssrc))
        else:
            logger.warning(f"Recorder {recorder.config.description} started but has no SSRC")

    def _start_deferred_recorder_retry(self, deferred, max_attempts=30, interval_s=20.0):
        """Retry channels that did not start on the first pass (radiod slow to
        create under load) in a background daemon thread, so the daemon comes up
        promptly with the channels it got instead of crashing on the first slow
        one.  Each success is wired in like a normal start."""
        def _loop():
            pending = list(deferred)
            for attempt in range(1, max_attempts + 1):
                if not pending:
                    return
                time.sleep(interval_s)
                still = []
                for key, recorder in pending:
                    try:
                        recorder.start()
                    except Exception as e:
                        logger.debug(
                            f"{recorder.config.description}: deferred start "
                            f"attempt {attempt} failed: {e}")
                        still.append((key, recorder))
                        continue
                    logger.info(
                        f"{recorder.config.description}: deferred channel started "
                        f"(attempt {attempt})")
                    self._register_started_recorder(key, recorder)
                pending = still
            if pending:
                logger.error(
                    f"{len(pending)} channel(s) never started after "
                    f"{max_attempts} retries: "
                    f"{[r.config.description for _, r in pending]}")
        threading.Thread(
            target=_loop, daemon=True, name="timestd-deferred-start").start()

    def _drain_hot_buffer(self) -> None:
        """Move finished chunks a pre-v3.96 recorder left in RAM to disk."""
        if not self.recorder_config.get('tiered_storage', False):
            return
        from . import tiered_storage
        hot_root = Path(self.recorder_config.get('hot_buffer_root', '/dev/shm/timestd'))
        try:
            result = tiered_storage.drain_hot_buffer(
                hot_root / 'raw_buffer', Path(self.output_dir) / 'raw_buffer')
        except Exception:
            try:
                left = tiered_storage.pending_stems(hot_root / 'raw_buffer')
            except Exception:
                left = 'an unknown number of'
            logger.exception(
                "Hot buffer drain FAILED: %s finished chunk stem(s) may remain in RAM "
                "under %s; continuing", left, hot_root / 'raw_buffer')
            return
        if result.refused:
            logger.warning(
                "Hot buffer drain: moved %d chunk stem(s), refused %d "
                "(the RAM files of a refused stem stay; its sidecar may already be on disk)",
                result.moved, result.refused)
        else:
            logger.info("Hot buffer drain: moved %d chunk stem(s), refused 0", result.moved)

    def run(self):
        """Main run loop."""
        self.running = True
        
        logger.info("Starting hf-timestd core recorder v2 (using ka9q-python RadiodStream)")
        
        # NOTE (2026-02-03): Bootstrap functionality migrated into MetrologyEngine.
        # Recorder always archives immediately. MetrologyEngine handles timing lock.
        logger.info("Archiving mode: IMMEDIATE (MetrologyEngine handles timing lock)")
        
        # Clear finished chunks an older recorder left in RAM, before any
        # channel opens a chunk on disk.
        self._drain_hot_buffer()

        # Ensure channels exist and get ChannelInfo
        if not self._initialize_channels():
            logger.error("Failed to initialize channels - exiting")
            return
        
        logger.info(f"Channels initialized: {len(self.channel_specs)} specs, {len(self.recorders)} recorders")
        self.running = True
        
        # Start all recorders.  In shared-MultiStream mode, channels
        # were already provisioned in _initialize_channels() via
        # register_with() — skip the per-channel start path.  Calibrator
        # SSRC registration also moved into _initialize_channels for
        # shared mode (it needs ssrc to be populated, which register_with
        # does).  The legacy path is preserved verbatim below for
        # rollback safety.
        if not self._use_shared_multistream:
            deferred = []
            for key, recorder in self.recorders.items():
                try:
                    recorder.start()
                except Exception as e:
                    # radiod's channel-CREATE latency climbs with its channel
                    # count, so on a busy shared radiod a create can exceed the
                    # verify timeout.  A slow create must NOT crash the whole
                    # recorder: defer this channel to a background retry and keep
                    # going, so the daemon comes up with the channels it got and
                    # fills the rest in as radiod catches up.
                    logger.error(
                        f"{recorder.config.description}: initial channel start "
                        f"failed ({e}); deferring to background retry"
                    )
                    deferred.append((key, recorder))
                    continue
                logger.info(f"Started recorder for {recorder.config.frequency_hz/1e6:.3f} MHz ({recorder.config.description})")
                self._register_started_recorder(key, recorder)
            if deferred:
                logger.warning(
                    f"{len(deferred)}/{len(self.recorders)} channel(s) did not "
                    f"start on the first pass (radiod create-rate under load); "
                    f"retrying in background: "
                    f"{[r.config.description for _, r in deferred]}"
                )
                self._start_deferred_recorder_retry(deferred)
        
        # Start T6 BPSK PPS stream (bare RadiodStream, no archive).  In
        # shared mode this just adds the channel to self._multi; the
        # actual receive loop kicks off below in self._multi.start().
        if self._t6_calibrator is not None:
            self._start_t6_stream()

        # Start WWVB consumer (dedicated RadiodStream, no archive, no
        # ring) — gated on [wwvb] enabled = true.
        if self._wwvb_config.get('enabled', False):
            self._start_wwvb_stream()

        # Begin receiving on the shared MultiStream for the archive
        # channels.  T6 is intentionally NOT on this MultiStream — it
        # uses its own dedicated socket so the archive flush can't
        # stall its packet reads.  See _start_t6_stream docstring.
        if self._use_shared_multistream and self._multi is not None:
            try:
                self._multi.start()
                logger.info(
                    f"Shared MultiStream started: 1 UDP socket serving "
                    f"{len(self.recorders)} SSRC-demuxed archive channels "
                    f"(T6 on its own dedicated stream)"
                )
            except Exception as e:
                logger.error(
                    f"Failed to start shared MultiStream: {e}", exc_info=True,
                )
                return

        # Start the LIFETIME keepalive thread now that every channel
        # (archive + T6) has been provisioned and its SSRC is in
        # self._lifetime_entries. Without this, channels self-destruct
        # ~120 s after start; the keepalive refreshes every ~30 s.
        self._start_lifetime_keepalive()

        logger.info("Core recorder running. Press Ctrl+C to stop.")

        # Notify systemd we're ready
        if SYSTEMD_AVAILABLE:
            systemd_daemon.notify('READY=1')
            logger.info("Notified systemd: READY")
        
        # Write initial status
        self._write_status()
        
        # Quality snapshot writer — surfaces per-recorder StreamQuality
        # to /run/hf-timestd/quality.json for sigmond's `hf-timestd
        # quality --json` CLI to read.  Intentionally driven from the
        # main loop (not a thread) so a hung loop produces a stale
        # snapshot, which sigmond uses as a daemon-health signal.
        quality_writer = QualitySnapshotWriter(self.recorders)

        # Main loop
        last_status_time = 0
        last_health_check = 0
        last_quality_tick = 0
        # P2 radiod-pair revalidation: first tick 60 s in (channels are
        # freshly seeded at startup, nothing to revalidate earlier).
        last_pair_revalidate = time.time()

        try:
            while self.running:
                time.sleep(1)
                now = time.time()
                self._revive_side_channels()

                # Update NTP status (every 10 seconds)
                if now - last_status_time >= 10:
                    self._update_ntp_status()
                    self._write_status()
                    last_status_time = now
                    
                    # Notify systemd watchdog — conditional on data flow.
                    # Only pet the watchdog if samples have been written
                    # recently.  If the recorder is alive but no data is
                    # flowing, systemd will kill and restart us after
                    # WatchdogSec expires (180s).  During the first 5 min
                    # of startup we always pet (channels are initializing).
                    if SYSTEMD_AVAILABLE:
                        uptime = now - self.start_time
                        if uptime < 300 or self._data_is_flowing():
                            systemd_daemon.notify('WATCHDOG=1')
                
                # Periodic status logging (every 60 seconds)
                if int(now) % 60 == 0:
                    self._log_status()
                
                # Health monitoring (every 30 seconds)
                if now - last_health_check >= 30:
                    self._monitor_health()
                    last_health_check = now
                
                # Quality snapshot for sigmond (every 5 seconds)
                if now - last_quality_tick >= 5:
                    quality_writer.tick()
                    last_quality_tick = now

                # P2 per-source radiod-pair revalidation (every 60 s):
                # re-observe each channel's advertised pair from its
                # own listener-refreshed ChannelInfo (spec §7 scope —
                # never global discovery) so a changed pair is adopted,
                # and a wrong-but-steady one keeps being re-judged,
                # within ~60 s of steady state.  Runs in both dedicated
                # and shared-MultiStream modes (the shared mode has no
                # per-recorder health thread to piggyback on).
                if now - last_pair_revalidate >= 60:
                    # Spec §11 (2026-09-07): re-derive the T3 label-plane
                    # anchor from the registration BEFORE the recorders
                    # act on it, so a re-fused plane reaches the ring
                    # within one revalidation tick.
                    self._refresh_t3_native_anchor()
                    self._publish_t6_anchor()
                    for _rec in list(self.recorders.values()):
                        _rec.revalidate_radiod_pair()
                    self._refresh_counter_maps()
                    self._t6_rate_tick()
                    last_pair_revalidate = now
        
        except KeyboardInterrupt:
            logger.info("Received interrupt signal")
        
        finally:
            self._shutdown()
    
    COUNTER_REFRESH_BUDGET_S = 5.0

    #: Upper bound on the shutdown's wait for every channel's buffered chunk
    #: to reach disk.  systemd SIGKILLs the unit TimeoutStopSec (default
    #: 90 s) after SIGTERM; the main loop's current tick, the T6 and WWVB
    #: stream stops (5 s joins each) and the rest of the teardown need room
    #: inside that, so the flush gets 45 s.  A chunk still compressing then
    #: is reported lost; a SIGKILL would lose it and every other one.
    SHUTDOWN_FLUSH_BUDGET_S = float(
        os.environ.get("TIMESTD_SHUTDOWN_FLUSH_BUDGET_S", "45"))

    def _refresh_counter_maps(self) -> None:
        """Re-learn every channel's counter map and publish it to its ring.

        Runs on the 60 s tick.  A channel whose map is unavailable publishes
        None, so readers see no map rather than a stale one.  The pass stops
        after COUNTER_REFRESH_BUDGET_S so a silent radiod cannot stall the
        loop; channels it skipped go first next tick (round-robin).
        """
        try:
            items = list(self.recorders.items())
            if self._t6_channel_info is not None:
                items.append(("T6", None))
            if getattr(self, "_wwvb_t3_shadow", None) is not None:
                items.append(("WWVB", None))
            n = len(items)
            if not n:
                return
            start = self._counter_rr % n
            t0 = self._counter_mono()
            done = 0
            for k in range(n):
                left = self.COUNTER_REFRESH_BUDGET_S - (self._counter_mono() - t0)
                if k and left <= 0:
                    break
                desc, rec = items[(start + k) % n]
                done += 1
                try:
                    self._refresh_one_counter_map(desc, rec, max(left, 0.0))
                    self._counter_pub_failing.discard(desc)
                except Exception as exc:
                    if desc not in self._counter_pub_failing:
                        self._counter_pub_failing.add(desc)
                        logger.error("counter map refresh failed for %s: %s "
                                     "(silent until it recovers)", desc, exc)
            self._counter_rr = (start + done) % n
        except Exception:
            logger.exception("counter map refresh failed")

    def _refresh_one_counter_map(self, desc, rec, time_left_s: float) -> None:
        if desc == "WWVB" and rec is None:
            ci = self._wwvb_channel_info
            self._wwvb_counter_map = self._counter_probe.refresh(
                "WWVB", ci.ssrc, ci.sample_rate, time_left_s=time_left_s)
            return
        if rec is None:
            ci = self._t6_channel_info
            self._t6_counter_map = self._counter_probe.refresh(
                "T6", ci.ssrc, ci.sample_rate, time_left_s=time_left_s)
            return
        ci = getattr(rec, "channel_info", None)
        ssrc = getattr(ci, "ssrc", None)
        if ssrc is None:
            return
        # the rate radiod granted, as for T6; the request may differ
        rate = getattr(ci, "sample_rate", None) or rec.config.sample_rate
        cmap = self._counter_probe.refresh(desc, ssrc, rate, time_left_s=time_left_s)
        if cmap is None:
            self._counter_maps.pop(desc, None)
        else:
            self._counter_maps[desc] = cmap
        rec.publish_counter_map(cmap)

    def _signal_handler(self, signum, frame):
        """Handle shutdown signals."""
        logger.info(f"Received signal {signum}, shutting down...")
        self._wwvb_decode_stop.set()
        self.running = False

    def _start_lifetime_keepalive(self) -> None:
        """Refresh radiod's LIFETIME on every active SSRC at frames/4 cadence.

        No-op when no channels were provisioned with a lifetime. Failure
        to refresh (network blip, radiod restart) must not crash the
        recorder — log and continue; on radiod recovery the channel will
        be re-provisioned via the normal ensure/add path.
        """
        if not self._lifetime_entries:
            return
        # Refresh every quarter of the lifetime — gives 4× safety margin
        # against radiod self-destruct if a single refresh is missed.
        # Floor at 1 s so absurd configs don't busy-loop.
        interval = max(RADIOD_LIFETIME_FRAMES / 50.0 / 4.0, 1.0)
        logger.info(
            "lifetime keepalive: %d channels, %d frames, refresh every %.1fs",
            len(self._lifetime_entries),
            RADIOD_LIFETIME_FRAMES,
            interval,
        )
        self._lifetime_thread = threading.Thread(
            target=self._lifetime_loop,
            args=(interval,),
            daemon=True,
            name="lifetime",
        )
        self._lifetime_thread.start()

    def _lifetime_loop(self, interval_sec: float) -> None:
        while self.running:
            time.sleep(interval_sec)
            if not self.running:
                break
            for owner, ssrc in self._lifetime_entries:
                try:
                    owner.set_channel_lifetime(ssrc, RADIOD_LIFETIME_FRAMES)
                except Exception as exc:
                    logger.warning(
                        "lifetime keepalive failed (ssrc=%s): %s", ssrc, exc,
                    )

    @staticmethod
    def _resolve_encoding(encoding_val) -> int:
        """The config's encoding as a ka9q number; F32 when the name is
        unknown.  "No encoding" would leave radiod on its S16 preset."""
        try:
            return parse_encoding(encoding_val)
        except ValueError as e:
            logger.warning("%s; asking for f32", e)
            return Encoding.F32LE

    def _warn_agc_policy_once(self) -> None:
        """Warn once if config sets agc or a non-zero gain.

        Policy (Michael, 2026-10-23): every channel request sends
        agc_enable=0 and gain 0 dB.  The config keys stay readable so old
        files load, but they have no effect.  One warning per start.
        """
        offenders = []
        sources = [('channel_defaults', self.channel_defaults or {})]
        sources += [(f"channel {c.get('frequency_hz', '?')}", c)
                    for c in (self.channel_specs or [])]
        for name, d in sources:
            try:
                if int(d.get('agc', 0) or 0):
                    offenders.append(f"{name}: agc={d.get('agc')}")
                if float(d.get('gain', 0.0) or 0.0) != 0.0:
                    offenders.append(f"{name}: gain={d.get('gain')}")
            except (TypeError, ValueError):
                offenders.append(f"{name}: unparseable agc/gain")
        t6 = getattr(self, '_t6_config', None) or {}
        try:
            if float(t6.get('gain_db', 0.0) or 0.0) != 0.0:
                offenders.append(f"t6: gain_db={t6.get('gain_db')}")
        except (TypeError, ValueError):
            offenders.append("t6: unparseable gain_db")
        if offenders:
            logger.warning(
                "Config sets AGC or gain, which policy ignores: every channel "
                "request sends agc_enable=0, gain=0.0 dB (%d key(s): %s)",
                len(offenders), "; ".join(offenders[:6]))

    def _initialize_channels(self) -> bool:
        """
        Initialize all channels via a single unified path.

        Every [[recorder.channels]] entry is provisioned through
        ensure_channel() and archived to disk
        via StreamRecorderV2.
        """
        try:
            if not self.channel_specs:
                logger.warning("No channels configured")
                return False

            self._warn_agc_policy_once()

            expanded_specs = []
            if self.engine_type == 'phase-engine':
                logger.info("PhaseEngine mode enabled: expanding SHARED channels into WWV, WWVH, BPM")
                for spec in self.channel_specs:
                    freq = int(spec['frequency_hz'])
                    desc = spec.get('description', '')
                    # If this is a SHARED channel (or one of the standard shared frequencies)
                    # We create 3 separate recorders for PhaseEngine
                    if freq in [2500000, 5000000, 10000000, 15000000] and desc.startswith('SHARED'):
                        for target in ['WWV', 'WWVH', 'BPM']:
                            new_spec = spec.copy()
                            new_spec['description'] = f"{target}_{freq//1000}"
                            new_spec['target'] = target
                            expanded_specs.append(new_spec)
                    else:
                        expanded_specs.append(spec)
            else:
                expanded_specs = self.channel_specs
                
            self.channel_specs = expanded_specs

            logger.info(f"Initializing {len(self.channel_specs)} configured channels...")

            # Ring depth comes from metrology's requirement (see
            # ring_buffer.RING_DEFAULT_MINUTES), NOT from the archive's
            # chunk policy. Overriding: `ring_minutes` in [recorder].
            #
            # The old comment here claimed "nothing reads from it yet" —
            # stale since at least 2026-08: each channel's ring is mapped by
            # exactly two processes, this recorder writing and that
            # channel's timestd-metrology@<channel> service reading.
            file_duration_sec = int(self.recorder_config.get('file_duration_sec', 600))
            ring_enabled = bool(self.recorder_config.get('ring_buffer', True))
            if ring_enabled:
                from .ring_buffer import (
                    RING_DEFAULT_MINUTES, RING_MIN_MINUTES, RING_WINDOW_SEC,
                )
                ring_minutes = max(
                    RING_MIN_MINUTES,
                    int(self.recorder_config.get('ring_minutes',
                                                 RING_DEFAULT_MINUTES)),
                )
                ring_seconds = ring_minutes * 60
                logger.info(
                    f"Ring buffer enabled: {ring_minutes} minutes "
                    f"({ring_seconds}s) per channel × {len(self.channel_specs)} "
                    f"channels — sized for metrology's {RING_WINDOW_SEC}s window, "
                    f"independent of the archive chunk duration"
                )
            else:
                ring_seconds = 0
                logger.info("Ring buffer disabled (recorder.ring_buffer = false)")

            for ch_spec in self.channel_specs:
                freq = int(ch_spec['frequency_hz'])

                # Merge per-channel overrides with defaults
                preset      = ch_spec.get('preset',    self.channel_defaults.get('preset', 'iq'))
                sample_rate = ch_spec.get('sample_rate', self.channel_defaults.get('sample_rate'))
                if sample_rate is None:
                    raise ValueError(f"No sample_rate for {freq} and no default")
                encoding = self._resolve_encoding(
                    ch_spec.get('encoding', self.channel_defaults.get('encoding', Encoding.F32))
                )
                # Policy (Michael, 2026-10-23): no per-channel AGC, 0 dB gain.
                # Config values are ignored; see _warn_agc_policy_once().
                agc_val  = AGC_POLICY_ENABLE
                gain_val = AGC_POLICY_GAIN_DB
                low_edge  = ch_spec.get('low_edge',  self.channel_defaults.get('low_edge'))
                high_edge = ch_spec.get('high_edge', self.channel_defaults.get('high_edge'))
                description = ch_spec.get('description', f"{freq/1e6:.3f} MHz")
                logger.info(f"Provisioning {description} ({freq/1e6:.3f} MHz) "
                            f"preset={preset} sr={sample_rate}")

                # Per-channel archive control: defaults to group/global setting,
                # overridable per-channel.  When False, core-recorder still
                # receives the stream (for metrology hot-buffer, T6 calibration,
                # tap consumers) but writes no IQ data to cold storage.
                archive = ch_spec.get('archive',
                                      self.recorder_config.get('archive', True))

                rec_config = StreamRecorderConfig(
                    ssrc=None,
                    frequency_hz=freq,
                    encoding=encoding,
                    agc_enable=agc_val,
                    gain=gain_val,
                    description=description,
                    preset=preset,
                    sample_rate=sample_rate,
                    output_dir=self.output_dir,
                    receiver_grid=self.station_config.get('grid_square', ''),
                    station_config=self.station_config,
                    raw_buffer_file_duration_sec=3600,
                    tiered_storage=self.recorder_config.get('tiered_storage', False),
                    hot_buffer_root=Path(self.recorder_config.get('hot_buffer_root'))
                        if self.recorder_config.get('hot_buffer_root') else None,
                    compression=self.recorder_config.get('compression', 'none'),
                    compression_level=self.recorder_config.get('compression_level', 3),
                    archive_dtype=self.recorder_config.get('archive_dtype', DEFAULT_ARCHIVE_DTYPE),
                    file_duration_sec=self.recorder_config.get('file_duration_sec', 600),
                    use_digital_rf=self.recorder_config.get('save_digital_rf', False),
                    destination=self.data_destination,
                    low_edge=float(low_edge) if low_edge is not None else None,
                    high_edge=float(high_edge) if high_edge is not None else None,
                    reception_mode=ch_spec.get('reception_mode'),
                    target=ch_spec.get('target'),
                    null_targets=ch_spec.get('null_targets'),
                    combining_method=ch_spec.get('combining_method'),
                    archive=archive,
                    ring_seconds=ring_seconds,
                )
                recorder = StreamRecorderV2(
                    config=rec_config,
                    control=self.control,
                    offset_judge=self._offset_judge,
                    status_stream=self.status_address,
                )
                self.recorders[description] = recorder
                # TIMING_PROVENANCE_MODEL §3.1: the archive writer publishes
                # the registration in force per chunk.  Best-effort; the
                # legacy timing block stays if wiring fails.
                try:
                    from hamsci_dsp.timing import AuthorityReader
                    _tm_reader = AuthorityReader()   # /run/hf-timestd/authority.json, 60 s freshness
                    _auth_cfg = ((self.config.get('timing', {}) or {})
                                 .get('authority_manager', {}) or {})
                    recorder.wire_time_map(
                        context_fn=self.time_map_context,
                        snapshot_fn=_tm_reader.read,
                        a_level_config=str(_auth_cfg.get('a_level', 'A0')),
                    )
                except Exception as _tm_exc:  # noqa: BLE001
                    logger.warning(f"{description}: time map wiring skipped: {_tm_exc}")
                # P5: per-stream T5 pairing fallback — this stream can
                # ground the LB-142x NMEA-vs-RTP pairing when the T6
                # stream is absent (never raises; wiring failure just
                # leaves this stream out of the fallback set).
                self._wire_t5_fallback_arrival(description, recorder, sample_rate)
                # Spec §11 (2026-09-07): on a T6-less station the verified
                # registration IS the anchor, and the ring — which
                # metrology, authority.json §18 and every subscriber
                # resolve UTC from — carries it directly rather than
                # radiod's host-stamped pair with a correction bolted on.
                # Task 17a: only when the station opted into the closure.
                # Off, nothing is installed and the ring and sidecar keep
                # radiod's pair with the judge's correction.  getattr,
                # because `_init_channels` is also reached on a recorder
                # built without `__init__` (the fast-path completeness
                # test), and an unknown regime is the off one.
                if getattr(self, '_anchor_closure', False):
                    recorder.set_label_anchor_provider(
                        self._label_anchor_state)
                # Revalidation lets the GPSDO decide a pair step while T6
                # is authoritative (2026-11-13 ND torn read).  Unlike the
                # label anchor this is not opt-in: silence from the
                # provider leaves the two-tick persistence rule.
                recorder.set_t6_reference_provider(
                    self._t6_pair_step_reference)

            logger.info(f"✓ Initialized {len(self.recorders)} archive recorders")

            # Shared-MultiStream wiring (recorder.shared_multistream = true):
            # build one MultiStream that all archive channels register on
            # via register_with(), so the kernel only clones each radiod
            # multicast packet ONCE for this service instead of N times.
            # multi.start() is intentionally deferred — the T6 BPSK PPS
            # channel will also be added (by _start_t6_stream() in shared
            # mode) and the parent run() flow starts the multi after both
            # additions complete, per ka9q-python's add-before-start
            # API contract.
            if self._use_shared_multistream:
                from ka9q import MultiStream
                # samples_per_packet=200 / resequence_buffer_size=128 match
                # the legacy per-channel RadiodStream construction in
                # stream_recorder_v2._create_channel and _start_t6_stream.
                # Mismatch here would skew the resequencer's gap-detection
                # heuristics on hf-timestd's 24 kHz IQ channels.
                self._multi = MultiStream(
                    control=self.control,
                    samples_per_packet=200,
                    resequence_buffer_size=128,
                )
                for description, recorder in self.recorders.items():
                    try:
                        recorder.register_with(self._multi)
                        logger.info(
                            f"Registered {description} on shared MultiStream "
                            f"(SSRC {recorder.config.ssrc:08x})"
                        )
                        if recorder.config.ssrc:
                            self._lifetime_entries.append(
                                (self._multi, recorder.config.ssrc)
                            )
                    except Exception as e:
                        logger.error(
                            f"Failed to register {description} on shared "
                            f"MultiStream: {e}", exc_info=True,
                        )
                        return False
                logger.info(
                    f"✓ {len(self.recorders)} channels registered on shared "
                    f"MultiStream (multi.start deferred)"
                )

            return True
        except Exception as e:
            logger.error(f"Failed to initialize channels: {e}", exc_info=True)
            return False

    #: Silence after which T6's or WWVB's channel is asked for again.
    SIDE_CHANNEL_SILENCE_S = 15.0
    #: At least this long between two requests for one channel.
    SIDE_CHANNEL_RETRY_S = 30.0

    def _watch_side_channel(self, name: str, request: dict) -> None:
        """Remember how to ask radiod for ``name``'s channel again."""
        watch = getattr(self, '_side_channels', None)
        if watch is None:
            watch = self._side_channels = {}
        watch[name] = {'request': request, 'last': time.monotonic(),
                       'tried': None, 'attempts': 0, 'thread': None}

    def _side_channel_heard(self, name: str) -> None:
        """A batch arrived on ``name``.  Hot path; never raises."""
        w = (getattr(self, '_side_channels', None) or {}).get(name)
        if w is None:
            return
        w['last'] = time.monotonic()
        if w['attempts']:
            logger.info("%s: samples again after %d channel request(s)",
                        name, w['attempts'])
            w['attempts'] = 0

    def _revive_side_channels(self) -> None:
        """Ask radiod again for a T6 or WWVB channel that went silent.

        A restarted radiod has forgotten both.  The archive channels have a
        health monitor each; these two had none, and came back only because
        the recorder itself hung and was killed (AC0G-B2 2026-12-28).

        The stream's socket still listens on the same group for the same
        SSRC, and the STATUS listener refreshes the ChannelInfo in place, so
        the request is all that is missing.  It runs on its own thread:
        ensure_channel waits up to 30 s for a radiod that is down."""
        now = time.monotonic()
        for name, w in (getattr(self, '_side_channels', None) or {}).items():
            if now - w['last'] < self.SIDE_CHANNEL_SILENCE_S:
                continue
            if w['thread'] is not None and w['thread'].is_alive():
                continue
            if (w['tried'] is not None
                    and now - w['tried'] < self.SIDE_CHANNEL_RETRY_S):
                continue
            w['tried'] = now
            w['attempts'] += 1
            # Once as it starts, then about every 10 min while it lasts.
            loud = w['attempts'] % 20 == 1
            if loud:
                logger.warning(
                    "%s: no samples for %.0f s; asking radiod for its channel "
                    "again (request %d; radiod may have restarted)",
                    name, now - w['last'], w['attempts'])
            w['thread'] = threading.Thread(
                target=self._request_side_channel,
                args=(name, w['request'], loud),
                name=f"Revive-{name}", daemon=True)
            w['thread'].start()

    def _request_side_channel(self, name: str, request: dict,
                              loud: bool) -> None:
        try:
            self.control.ensure_channel(**request)
        except Exception as exc:  # noqa: BLE001 -- the next tick retries
            if loud:
                logger.warning("%s: channel request failed: %s", name, exc)

    def _start_t6_stream(self):
        """Provision the BPSK PPS channel (no archive) on a dedicated
        RadiodStream, isolated from the archive channels.

        T6 ALWAYS owns its own UDP socket and reader thread, even when
        the archive channels share a MultiStream.  Rationale: archive
        channels do a synchronous zstd + fsync flush on the receive
        thread every ``file_duration_sec`` (default 10 min) which takes
        seconds while ~10 channels' worth of compressed data is written
        to disk.  When T6 rode the same MultiStream socket, those
        flushes blocked the receive loop, the kernel UDP buffer
        overflowed, T6 dropped samples, the Costas loop unlocked, and
        chrony saw TSL3 ``?`` (reach=0) every 10 minutes.  A dedicated
        T6 socket and thread reads packets continuously regardless of
        what the archive thread is doing.

        V1 fix layer 1: block on _wait_for_chrony_settled before
        registering the T6 channel, so the anchor captured by
        ka9q-python at add_channel time inherits a near-zero
        discipline error.  See docs/TIMING-PIPELINE-WIRING.md §10.3.
        """
        # V1 fix layer 1 — settled-capture gate.
        self._wait_for_chrony_settled()

        from ka9q import RadiodStream, Encoding

        t6 = self._t6_config
        self._t6_pilot = resolve_t6_pilot(t6, probe=self._probe_adc_rate)
        self._t6_rate_mismatches = 0
        self._log_t6_pilot(self._t6_pilot)
        self._t6_start_slip_detector(self._t6_pilot, t6)
        self._bind_chain_delay_identity(self._t6_pilot)
        freq_hz = self._t6_pilot.frequency_hz
        sr = int(t6.get('sample_rate',
                        self.channel_defaults.get('sample_rate', 24000)))
        desc = t6.get('description', 'BPSK_PPS')
        # Optional channel filter overrides — None means use the iq
        # preset's defaults (±5 kHz). The matched-filter calibrator
        # benefits from a wider channel filter (±25 kHz) since σ_t
        # scales as 1/B for a band-limited polarity-flip step. Requires
        # ka9q-python ≥3.11 for low_edge/high_edge plumbing through
        # add_channel / ensure_channel.
        low_edge_hz = t6.get('low_edge_hz')
        high_edge_hz = t6.get('high_edge_hz')
        # AGC off and 0 dB gain on every channel, T6 included (policy,
        # Michael 2026-10-23).  F32 carries the dynamic range, and the T6
        # detector judges normalised measures (apex/sigma, a relative peak
        # threshold), so the absolute level does not matter.  The config
        # key `gain_db` is ignored; see _warn_agc_policy_once().
        gain_db = AGC_POLICY_GAIN_DB

        # Dedicated RadiodStream + per-channel UDP socket.
        try:
            request = dict(
                frequency_hz=freq_hz,
                preset='iq',
                sample_rate=sr,
                encoding=Encoding.F32,
                agc_enable=AGC_POLICY_ENABLE,
                gain=gain_db,
                low_edge=low_edge_hz,
                high_edge=high_edge_hz,
                # Same wider-timeout rationale as the shared-MultiStream
                # branch above.
                timeout=30.0,
                # Self-destruct timer; CoreRecorderV2 keeps it refreshed.
                lifetime=RADIOD_LIFETIME_FRAMES,
            )
            channel_info = self.control.ensure_channel(**request)
            self._t6_channel_info = channel_info
            if channel_info is not None and getattr(channel_info, 'ssrc', 0):
                self._lifetime_entries.append((self.control, channel_info.ssrc))
            # Wire continuous STATUS listener (ka9q-python ≥3.16.0).
            # Refreshes channel_info.gps_time / .rtp_timesnap in place on
            # every radiod STATUS broadcast (sub-second), bounding T6
            # SHM-push wallclock drift to a few µs vs the legacy ~30 s
            # anchor-staleness window that drove HPPS/HFPS to drift at
            # the host slew rate (~3.8 µs/s on bee1).  Layer 3 recapture
            # remains in place as a safety net for radiod restarts.
            self._register_t6_with_status_listener(channel_info)
            if self.data_destination is None and channel_info is not None:
                self.data_destination = getattr(channel_info, 'multicast_address', None)
                logger.info(
                    f"ka9q-python assigned data_destination "
                    f"{self.data_destination} for T6 channel"
                )
            self._t6_stream = RadiodStream(
                channel=channel_info,
                on_samples=self._t6_on_samples,
                samples_per_packet=200,
                # 256 packets ≈ 3.2 s at T6's 80 pkt/sec, half-fill at
                # 1.6 s.  The resequencer declares a packet lost when the
                # buffer reaches half-full without the next-expected
                # sequence arriving (resequencer.py _handle_lost_packet).
                # The default 128 gave 0.8 s tolerance — long enough for
                # normal jitter but tight under transient CPU contention
                # (observed on bee1 2026-05-21: a single archive-rollover
                # burst momentarily starved the T6 reader thread, the
                # resequencer over-eagerly declared a packet "lost",
                # filled 480 ms with zeros, and the BPSK Costas loop
                # unlocked downstream from the resulting phantom-edge
                # storm).  Doubling the buffer doubles the wait window
                # without affecting steady-state latency.
                resequence_buffer_size=256,
            )
            self._watch_side_channel('T6', request)
            self._t6_stream.start()
            logger.info(f"T6 BPSK PPS stream started: {desc} at {freq_hz/1e6:.6f} MHz")
        except Exception as e:
            logger.error(f"Failed to start T6 BPSK PPS stream: {e}", exc_info=True)
            self._t6_stream = None

    def _start_wwvb_stream(self):
        """Provision the WWVB_60 channel on a dedicated RadiodStream and
        spawn the periodic decode worker.

        Architecture per docs/WWVB-INTEGRATION.md §2: in-process consumer
        (T6-style dedicated socket + reader thread, isolated from the
        shared archive MultiStream) feeding the JSONL ledger.  No archive
        writer, no ring buffer attachment, no STATUS listener — WWVB
        decodes at minute cadence, so neither sub-second timing-anchor
        refresh nor the chrony-settled gate apply.
        """
        from ka9q import RadiodStream, Encoding
        from .wwvb_ledger import WwvbLedger

        cfg = self._wwvb_config
        freq_hz = int(cfg.get('frequency_hz', 60_000))
        sr = int(cfg.get('sample_rate', 24_000))
        desc = cfg.get('description', 'WWVB_60')
        ledger_dir = Path(cfg.get('ledger_dir', str(self.output_dir / 'wwvb')))

        try:
            request = dict(
                frequency_hz=freq_hz,
                preset='iq',
                sample_rate=sr,
                encoding=Encoding.F32,
                agc_enable=AGC_POLICY_ENABLE,
                gain=AGC_POLICY_GAIN_DB,
                timeout=30.0,
                lifetime=RADIOD_LIFETIME_FRAMES,
            )
            channel_info = self.control.ensure_channel(**request)
            self._wwvb_channel_info = channel_info
            if channel_info is not None and getattr(channel_info, 'ssrc', 0):
                self._lifetime_entries.append((self.control, channel_info.ssrc))

            self._wwvb_ledger = WwvbLedger(ledger_dir)

            # T3 with and without WWVB, side by side on record.  Feeds
            # nothing, so it runs wherever WWVB decodes.
            try:
                self._setup_wwvb_t3_shadow(channel_info)
            except Exception as exc:
                logger.warning(f"WWVB T3 shadow setup failed; no shadow rows: {exc}")

            # The carrier's phase, on record.  Feeds nothing either.
            try:
                self._setup_wwvb_phase(sr)
            except Exception as exc:
                logger.warning(f"WWVB phase setup failed; no phase rows: {exc}")

            # Layer 4: L1 rows, on unless [wwvb] arrival_rows = false.
            # Best-effort; failure leaves WWVB ledger-only.
            from .wwvb_fusion import arrival_rows_wanted
            if arrival_rows_wanted(cfg):
                try:
                    self._setup_wwvb_fusion_feed(channel_info, desc)
                except Exception as exc:
                    logger.warning(
                        f"WWVB arrival rows: setup failed; staying ledger-only: "
                        f"{exc}"
                    )

            self._wwvb_stream = RadiodStream(
                channel=channel_info,
                on_samples=self._wwvb_on_samples,
                samples_per_packet=200,
                # Same value as T6 — 256-packet resequencer gives ~3.2 s
                # jitter tolerance at 80 pkt/sec, well clear of any
                # archive-rollover stalls on the shared MultiStream.
                resequence_buffer_size=256,
            )
            self._watch_side_channel('WWVB', request)
            self._wwvb_stream.start()

            self._wwvb_decode_stop.clear()
            self._wwvb_decode_thread = threading.Thread(
                target=self._wwvb_decode_loop,
                name="WwvbDecode",
                daemon=True,
            )
            self._wwvb_decode_thread.start()

            logger.info(
                f"WWVB stream started: {desc} at {freq_hz/1e3:.3f} kHz "
                f"sr={sr} ledger={ledger_dir}"
            )
        except Exception as exc:
            logger.error(f"Failed to start WWVB stream: {exc}", exc_info=True)
            self._wwvb_stream = None
            if self._wwvb_ledger is not None:
                self._wwvb_ledger.close()
                self._wwvb_ledger = None

    def _wwvb_receiver_location(self):
        """``(lat, lon)`` for the WWVB path, or None when unknown.
        Explicit lat/lon wins, else the Maidenhead grid."""
        from hamsci_dsp.geometry import grid_to_latlon
        lat = self.station_config.get('latitude')
        lon = self.station_config.get('longitude')
        if not lat or not lon:  # None or 0.0 placeholder
            grid = (self.station_config.get('grid_square') or '').strip()
            if len(grid) >= 4:
                lat, lon = grid_to_latlon(grid)
        return (float(lat), float(lon)) if lat and lon else None

    def _wire_wwvb_status(self, channel_info) -> None:
        """Keep the WWVB channel's GPS_TIME / RTP_TIMESNAP pair fresh, and
        restart-aware, through radiod's STATUS listener, as T6 does.  The
        shadow and the L1 feed both need it; the first caller wires it."""
        if getattr(self, '_wwvb_status_wired', False):
            return
        control = getattr(self, 'control', None)
        start_fn = getattr(control, 'start_status_listener', None) if control else None
        if start_fn is None or not getattr(channel_info, 'ssrc', 0):
            return
        try:
            start_fn().register_channel(channel_info)
            self._wwvb_status_wired = True
            logger.info(
                f"WWVB channel SSRC {channel_info.ssrc:08x} wired to radiod "
                f"STATUS listener — gps_time/rtp_timesnap refresh per broadcast"
            )
        except Exception as exc:
            logger.warning(f"WWVB STATUS-listener wiring failed: {exc}")

    def _setup_wwvb_t3_shadow(self, channel_info) -> None:
        """Build the with-and-without-WWVB record of T3 ([wwvb] t3_shadow,
        default on; [timing.t3_shadow] names the directory and retention,
        and its enabled = false turns this off too)."""
        timing = self.config.get('timing') or {}
        t3s = timing.get('t3_shadow') if isinstance(timing.get('t3_shadow'), dict) else {}
        for table, value in (('wwvb', self._wwvb_config.get('t3_shadow', True)),
                             ('timing.t3_shadow', t3s.get('enabled', True))):
            if value is False or str(value).strip().lower() == 'false':
                logger.info(f"[{table}] turns the WWVB T3 shadow off")
                return
        where = self._wwvb_receiver_location()
        if where is None:
            logger.warning(
                "WWVB T3 shadow needs the receiver location (set [station] "
                "latitude/longitude or grid_square); no shadow rows")
            return
        from .registration_store import RegistrationStore
        from .t3_shadow_record import T3ShadowRecord
        from .wwvb_t3_shadow import STREAM, WwvbT3Shadow
        self._wire_wwvb_status(channel_info)
        self._wwvb_t3_shadow = WwvbT3Shadow(
            T3ShadowRecord(
                STREAM, Path(t3s.get('directory') or T3ShadowRecord.DEFAULT_DIR),
                int(t3s.get('retention_days', 14))),
            RegistrationStore(), *where)
        logger.info("WWVB T3 shadow on: T3 with and without WWVB, on record "
                    "only; T3 publishes the answer without it")

    def _note_wwvb_t3_shadow(self, frame, anchor_rtp, sample_rate: float) -> None:
        """Hand one accepted WWVB minute to the shadow.  Never raises."""
        shadow = getattr(self, '_wwvb_t3_shadow', None)
        if shadow is None:
            return
        try:
            from .counter_epoch_tracker import map_fits_raw_pair
            gps, snap = read_anchor_pair(self._wwvb_channel_info) or (None, None)
            cmap = getattr(self, '_wwvb_counter_map', None)
            # The map refreshes once a minute, the raw pair follows radiod at
            # once: a map that does not fit it belongs to an ended run.
            if not map_fits_raw_pair(cmap, gps, snap):
                return
            anchor = getattr(self, '_t6_native_anchor', None)
            shadow.observe(
                frame, anchor_rtp=anchor_rtp, sample_rate=sample_rate,
                wwvb_map=cmap, t6_anchor=anchor,
                t6_map=self._t6_map_for_anchor(
                    anchor, getattr(self, '_t6_counter_map', None)),
                t6_authoritative=self._t6_anchor_is_authoritative())
        except Exception as exc:  # noqa: BLE001 — never disturb recording
            logger.debug(f"WWVB T3 shadow skipped a minute: {exc!r}")

    def _setup_wwvb_phase(self, sample_rate: int) -> None:
        """Build the record of WWVB's carrier phase ([wwvb] phase, on by
        default).  Its own folder: disk trims empty ``wwvb/`` after a day or
        two on a short disk, and the curve wants weeks."""
        cfg = self._wwvb_config
        if not cfg.get('phase', True):
            logger.info("[wwvb] phase = false: no carrier-phase record")
            return
        from .gpsdo_probe import GpsdoProbe
        from .t3_shadow_record import T3ShadowRecord
        from .wwvb_phase import WwvbPhaseTracker
        where = Path(cfg.get('phase_dir') or self.output_dir / 'wwvb_phase')
        self._wwvb_phase_record = T3ShadowRecord(
            'phase', where, int(cfg.get('phase_retention_days', 30)))
        self._wwvb_phase_gpsdo = GpsdoProbe()
        self._wwvb_phase = WwvbPhaseTracker(sample_rate)
        logger.info(f"WWVB carrier phase on record in {where}")

    def _note_wwvb_phase(self, iq, anchor_rtp, now, restarted: bool) -> None:
        """Hand the decode loop's snapshot to the phase tracker.  Never raises."""
        tracker = getattr(self, '_wwvb_phase', None)
        if tracker is None:
            return
        try:
            rows = tracker.process(iq, anchor_rtp, now.timestamp(), restarted)
            if not rows:
                return
            gpsdo = self._wwvb_phase_gpsdo.discipline()[0]
            for row in rows:
                self._wwvb_phase_record.append({**row, "gpsdo": gpsdo})
        except Exception as exc:  # noqa: BLE001 -- a record must not stop decoding
            logger.debug(f"WWVB phase skipped a pass: {exc!r}")

    def _setup_wwvb_fusion_feed(self, channel_info, channel_name):
        """Wire the L1 metrology writer + RTP->UTC closure so accepted WWVB
        minutes reach the station's L1 rows (Layer 4).

        Writes ``L1_metrology_measurements`` rows into the phase2 channel
        directory (``<data_root>/phase2/<channel_name>``), where displays and
        analysis read them.  ``timestd-fusion`` leaves WWVB out by rule
        (``_discover_channels``) until the T3 shadow shows it helps.
        ``raw_toa_ms`` carries the WWVB ``timing_error_ms``
        (D_clock); see ``wwvb_fusion.build_l1_row`` for the timing convention.

        Raises on misconfiguration; the caller treats any failure as
        "stay ledger-only".
        """
        from hf_timestd import __version__ as hf_version
        from hf_timestd.io import make_data_product_writer
        # Absolute, not relative: this module lives at hf_timestd/data_product_registry.py,
        # so `from .` would resolve to hf_timestd.core.* and raise. The caller treats any
        # exception here as "stay ledger-only", so a relative import made these rows
        # impossible to enable while logging only a warning (AC0G-B4, 2026-08-19).
        from hf_timestd.data_product_registry import DataProductRegistry

        where = self._wwvb_receiver_location()
        if where is None:
            logger.warning(
                "WWVB arrival rows: receiver location unknown "
                "(set [station] latitude/longitude or grid_square); staying "
                "ledger-only"
            )
            return
        self._wwvb_rx_lat, self._wwvb_rx_lon = where

        # radiod's clock is independent of this host (radiod may run on another
        # machine) but its RTP timeline is GPSDO-disciplined.  Keep the
        # channel's GPS_TIME / RTP_TIMESNAP snapshot fresh — and restart-aware —
        # by wiring it into the continuous STATUS listener, exactly as T6 does.
        # The listener picks up a new snapshot whenever radiod restarts or
        # re-snaps, which is what keeps the RTP->UTC mapping in the correct
        # counter space across a discontinuity.
        self._wire_wwvb_status(channel_info)

        # RTP -> receiver UTC seconds via radiod's GPSDO snapshot, NOT the host
        # wall clock.  Per ARCHITECTURE.md §2 / ARCHITECTURE-FIRST-PRINCIPLES
        # §1–2 the authoritative mapping is
        #     utc = GPS_TIME_unix + (rtp − RTP_TIMESNAP) / sample_rate
        # — the same formula buffer_timing.sample0_utc and the HF metrology
        # workers ride.  resolve_buffer_timing applies it with leap-second
        # correctness and radiod-restart counter-space handling.  Returns None
        # when the snapshot is missing so build_l1_row skips the row.  A
        # radiod-side sample-count discontinuity is a timing THREAT, defended at
        # three layers: (1) the buffer's RTP-gap reset drops any accumulation
        # spanning the jump; (2) the STATUS listener re-snaps gps_time/
        # rtp_timesnap into the new counter space; (3) the ±500 ms plausibility
        # gate in build_l1_row rejects any residual counter-space mismatch.
        from .buffer_timing import resolve_buffer_timing

        # Fallback must match the shipped template: a WWVB channel wider than
        # a few kHz admits noise only and silently stops all decoding.
        # See config/timestd-config.toml.template [wwvb].
        sr = int(self._wwvb_config.get('sample_rate', 4_000))

        def _rtp_to_utc_s(rtp, _ci=channel_info, _sr=sr):
            gps_time, rtp_snap = read_anchor_pair(_ci) or (None, None)
            if gps_time is None or rtp_snap is None:
                return None
            bt = resolve_buffer_timing(
                {
                    'start_rtp_timestamp': int(rtp) & 0xFFFFFFFF,
                    'gps_time_ns': int(gps_time),
                    'rtp_timesnap': int(rtp_snap),
                },
                sample_rate=_sr,
            )
            if bt.source == 'no_timing':
                return None
            return bt.sample0_utc

        self._wwvb_rtp_to_utc_s = _rtp_to_utc_s

        channel_dir = self.output_dir / 'phase2' / channel_name
        writer_output_dir = DataProductRegistry.get_data_dir(
            channel_dir=channel_dir,
            product_level="L1",
            product_name="metrology_measurements",
            create=True,
        )
        self._wwvb_processing_version = f"wwvb-layer4/{hf_version}"
        self._wwvb_l1_writer = make_data_product_writer(
            output_dir=writer_output_dir,
            product_level="L1",
            product_name="metrology_measurements",
            channel=channel_name,
            version="v1",
            processing_version=self._wwvb_processing_version,
            station_metadata=self.station_config,
            storage_config=self.config.get('storage', {}) or {},
        )
        self._wwvb_learned_delay_ms = self._wwvb_config.get('learned_delay_ms')
        self._wwvb_learned_sigma_ms = self._wwvb_config.get('learned_sigma_ms')
        logger.info(
            f"WWVB arrival rows on: writer={writer_output_dir} "
            f"rx={grid_for_log(self._wwvb_rx_lat, self._wwvb_rx_lon)} "
            f"learned_delay_ms={self._wwvb_learned_delay_ms}"
        )

    def _wwvb_on_samples(self, samples, quality):
        """RTP sample callback — append to rolling IQ buffer.

        Bounded by window_s × sample_rate; oldest packets get dropped
        from the front when the buffer overflows.  Decode runs on a
        separate thread so an FFT in the demod path can never stall the
        RTP receive loop.
        """
        self._side_channel_heard('WWVB')
        cfg = self._wwvb_config
        sample_rate = int(cfg.get('sample_rate', 24_000))
        # Six-minute symbols need WWVB_EXTENDED_WINDOW_S; the one-minute
        # decode reads only the newest window_s of this.
        window_s = max(float(cfg.get('window_s', 90.0)), WWVB_EXTENDED_WINDOW_S)
        window_samples = int(window_s * sample_rate)

        if not self._wwvb_first_sample_logged:
            logger.info(
                f"WWVB first samples: len={len(samples)}, "
                f"dtype={getattr(samples, 'dtype', None)}, "
                f"last_rtp_timestamp={getattr(quality, 'last_rtp_timestamp', None)}"
            )
            self._wwvb_first_sample_logged = True

        rtp0 = resolve_batch_rtp(quality)
        with self._wwvb_buf_lock:
            # Maintain the RTP anchor (RTP of buffer sample 0).
            # last_rtp_timestamp is the RTP of samples[0] for this batch — the
            # same convention the T6 calibrator relies on
            # (bpsk_pps_calibrator_mf.py:415, rtp_batch = arange + rtp).
            if rtp0 is None:
                # No RTP provenance this batch -> can't anchor; invalidate so
                # the decode loop falls back to ledger-only (no Fusion timing).
                self._wwvb_anchor_rtp = None
                self._wwvb_phase_broke = True
            else:
                rtp0 = int(rtp0) & 0xFFFFFFFF
                # NOTE (fix round 1, task 9 review F1/F2): this stream is
                # WWVB at a DIFFERENT configured sample rate (4 kHz) than
                # the 24 kHz archive channels RegistrationAcquirer runs
                # on — its RTP counter is a different domain and must
                # NOT feed HfAcquiredBench.  self._hf_arrivals is now fed
                # exclusively from the generic per-archive-channel tap
                # in _wire_t5_fallback_arrival, which runs on the same
                # channel/counter domain the registration was acquired
                # against (and carries its own sample_rate so the bench
                # can refuse a domain mismatch outright).
                # ---- hf-timestd#23 probe ----
                # Does RTP advance by the number of samples we were
                # actually handed?  The continuity check below assumes
                # so; on B4 it is short by a constant ~45% of the batch
                # at every sample rate tried.  Rate-limited to 1/30 s --
                # the failing path logs several times a second and the
                # last run put ~365 lines/minute into the journal.
                _prev = getattr(self, '_wwvb_prev_batch', None)
                _rep = self._wwvb_rtp_advance_report(
                    _prev[0] if _prev else None,
                    _prev[1] if _prev else None,
                    rtp0,
                )
                if _rep is not None:
                    _now_m = time.monotonic()
                    if (_now_m - getattr(
                            self, '_wwvb_probe_last_log', 0.0)) > 30.0:
                        self._wwvb_probe_last_log = _now_m
                        logger.warning(
                            "WWVB RTP advance probe: previous batch "
                            "delivered %d samples but RTP advanced %d "
                            "(deficit %d, ratio %.4f). Equal ⇒ the RTP "
                            "clock is fine and buf_samples is "
                            "over-counted; ~0.55 ⇒ RTP does not count "
                            "delivered samples 1:1. hf-timestd#23",
                            _rep["sample_len"], _rep["rtp_delta"],
                            _rep["deficit"], _rep["ratio"],
                        )
                self._wwvb_prev_batch = (rtp0, int(len(samples)))
                # ---- end probe ----
                if self._wwvb_buf_samples == 0 or self._wwvb_anchor_rtp is None:
                    self._wwvb_anchor_rtp = rtp0
                else:
                    expected = (self._wwvb_anchor_rtp
                                + self._wwvb_buf_samples) & 0xFFFFFFFF
                    if rtp0 != expected:
                        # RTP discontinuity (packet loss / SSRC reset): drop the
                        # accumulation so no timing measurement spans the gap —
                        # a spanned gap would silently corrupt the boundary->UTC
                        # mapping.  The DSP already assumes a contiguous buffer.
                        logger.warning(
                            f"WWVB RTP discontinuity: expected {expected}, got "
                            f"{rtp0}; dropping {self._wwvb_buf_samples} buffered "
                            f"samples and re-anchoring"
                        )
                        # A lost packet leaves the carrier's phase alone.  A
                        # restarted radiod begins at a new one.
                        lost = (rtp0 - expected) & 0xFFFFFFFF
                        if lost > WWVB_PHASE_MAX_LOSS_S * sample_rate:
                            self._wwvb_phase_broke = True
                        self._wwvb_buf.clear()
                        self._wwvb_buf_samples = 0
                        self._wwvb_anchor_rtp = rtp0
            self._wwvb_buf.append(samples)
            self._wwvb_buf_samples += len(samples)
            while (self._wwvb_buf_samples > window_samples
                   and len(self._wwvb_buf) > 1):
                dropped = len(self._wwvb_buf[0])
                self._wwvb_buf_samples -= dropped
                self._wwvb_buf.popleft()
                if self._wwvb_anchor_rtp is not None:
                    self._wwvb_anchor_rtp = (self._wwvb_anchor_rtp
                                             + dropped) & 0xFFFFFFFF

    def _wwvb_decode_loop(self):
        """Periodic decode worker — snapshots the buffer and calls
        wwvb_demod.decode_iq, writing results to the ledger.

        Wakes every ``decode_interval_s`` seconds.  Skips the decode if
        the buffer hasn't yet accumulated ``min_buffer_s`` worth of
        samples (a minute frame plus a few seconds of headroom).
        """
        from .wwvb_demod import decode_extended_iq, decode_iq
        from .wwvb_fusion import (
            build_l1_row,
            estimate_snr_db,
            frame_is_credible,
        )

        cfg = self._wwvb_config
        sample_rate = float(cfg.get('sample_rate', 24_000))
        decode_interval_s = float(cfg.get('decode_interval_s', 30.0))
        min_buffer_s = float(cfg.get('min_buffer_s', 65.0))
        min_decode_samples = int(min_buffer_s * sample_rate)
        frame_samples = int(float(cfg.get('window_s', 90.0)) * sample_rate)
        last_extended = None  # when we last logged a six-minute symbol

        logger.info(
            f"WWVB decode loop started: interval={decode_interval_s}s "
            f"min_buffer={min_buffer_s}s"
        )

        while not self._wwvb_decode_stop.is_set():
            if self._wwvb_decode_stop.wait(decode_interval_s):
                break
            now = datetime.now(timezone.utc)
            with self._wwvb_buf_lock:
                have = self._wwvb_buf_samples
                if have < min_decode_samples:
                    logger.debug(
                        f"WWVB buffering {have / sample_rate:.1f}s / "
                        f"{min_buffer_s:.0f}s"
                    )
                    continue
                long_iq = np.concatenate(list(self._wwvb_buf))
                # RTP timestamp of iq[0]; None if the buffer isn't anchored
                # (no RTP provenance / post-discontinuity).  Captured under the
                # lock so it stays consistent with the concatenated samples.
                anchor_rtp = self._wwvb_anchor_rtp
                phase_broke = getattr(self, '_wwvb_phase_broke', False)
                self._wwvb_phase_broke = False

            self._note_wwvb_phase(long_iq, anchor_rtp, now, phase_broke)

            # A six-minute symbol stays in the buffer for a pass or two after
            # it ends; log it once.
            try:
                ext = decode_extended_iq(long_iq, sample_rate)
            except Exception as exc:
                logger.warning(f"WWVB six-minute decode failed: {exc}")
                ext = None
            if ext is not None and (
                last_extended is None
                or time.monotonic() - last_extended > 600.0
            ):
                last_extended = time.monotonic()
                logger.info(
                    f"WWVB six-minute symbol {ext.symbol.number}: "
                    f"{ext.symbol.minute_of_day // 60:02d}:"
                    f"{ext.symbol.minute_of_day % 60:02d} UTC "
                    f"score={ext.symbol.score:.2f}"
                )
                if self._wwvb_ledger is not None:
                    self._wwvb_ledger.record_extended(ts=now, detected=ext)

            skip = max(0, long_iq.size - frame_samples)
            iq = long_iq[skip:]
            have = int(iq.size)
            if anchor_rtp is not None:
                anchor_rtp = (anchor_rtp + skip) & 0xFFFFFFFF

            mean_amp = float(np.abs(iq).mean())
            try:
                result = decode_iq(iq, sample_rate=sample_rate)
            except Exception as exc:
                logger.warning(f"WWVB decode failed: {exc}")
                continue

            # Noise discrimination, layer 1 — parity.  The premise from the
            # AC0G 2026-05-30 dusk validation run was that every false-positive
            # frame had par >= 1 (Hamming "corrected" a noise time word) and
            # every real frame had par == 0.
            #
            # That premise is FALSIFIED.  Over 2026-08-17..19 on B4, 5 of the
            # 18 frames this gate accepted decoded minutes in 2053 or 2097 —
            # 28% garbage — and one of them had par == 0 AND sync == 0.  Parity
            # alone is necessary, not sufficient.
            parity_ok = [f for f in result.frames if f.frame.parity_errors == 0]
            rejected = [f for f in result.frames if f.frame.parity_errors != 0]

            # Layer 2 — a second opinion.  If the older AM code spells the same
            # minute, the frame stands on its own.  If it can't be read, the
            # decoded minute must be near the time this receiver thinks it is.
            # Cheap, and decisive against the failure above.  The ±500 ms gate
            # in build_l1_row cannot serve here: it needs an RTP
            # anchor, so it only runs when the L1 rows are on, which left a
            # ledger-only configuration undefended.
            accepted, implausible = [], []
            for _f in parity_ok:
                target = (
                    accepted
                    if frame_is_credible(_f, now=now)
                    else implausible
                )
                target.append(_f)

            if self._wwvb_ledger is not None:
                self._wwvb_ledger.record_pass(
                    ts=now,
                    buffer_s=have / sample_rate,
                    mean_amp=mean_amp,
                    carrier_offset_hz=result.carrier_offset_hz,
                    seconds_detected=result.seconds_detected,
                    bits=int(result.bits.size),
                    frames=len(accepted),
                    frames_implausible=len(implausible),
                    # The one field that separates a blind pass from a working
                    # one; every other field in this record reads the same
                    # either way (see wwvb_ledger.record_pass).
                    snr_db=estimate_snr_db(result.per_second_iq),
                )
                for f, _plausible in (
                    [(x, True) for x in accepted]
                    + [(x, False) for x in implausible]
                ):
                    self._wwvb_ledger.record_frame(
                        ts=now,
                        minute_of_frame=f.frame.minute_of_frame,
                        dst_state=(
                            f.frame.dst_state.name
                            if f.frame.dst_state is not None else None
                        ),
                        leap_second=(
                            f.frame.leap_second.name
                            if f.frame.leap_second is not None else None
                        ),
                        parity_errors=f.frame.parity_errors,
                        sync_errors=f.sync_errors,
                        inverted_polarity=f.inverted_polarity,
                        mean_amp=mean_amp,
                        plausible=_plausible,
                        am_agrees=(
                            None if f.am_minute is None
                            else f.am_minute == f.frame.minute_of_frame
                        ),
                        edge_sigma_ms=f.boundary_sigma_ms,
                        edges_used=f.seconds_used,
                    )

            # T3 with and without this minute, on record only.
            for f in accepted:
                self._note_wwvb_t3_shadow(f, anchor_rtp, sample_rate)

            # --- Layer 4: accepted minutes become L1 rows ---
            # Each accepted frame becomes an L1 metrology row whose raw_toa_ms
            # carries timing_error_ms (D_clock).  Gated: writer is None when
            # [wwvb] arrival_rows = false or its setup failed.
            if self._wwvb_l1_writer is not None and accepted:
                for f in accepted:
                    # A WWVB minute frame spans 60 one-second symbols starting
                    # at f.second_index; use them for the coherent-SNR proxy.
                    snr_db = estimate_snr_db(
                        result.per_second_iq[f.second_index:f.second_index + 60]
                    )
                    confidence = 1.0 if f.sync_errors == 0 else 0.9
                    try:
                        row = build_l1_row(
                            detected_frame=f,
                            anchor_rtp=anchor_rtp,
                            rtp_to_utc_s=self._wwvb_rtp_to_utc_s,
                            rx_lat=self._wwvb_rx_lat,
                            rx_lon=self._wwvb_rx_lon,
                            snr_db=snr_db,
                            confidence=confidence,
                            processing_version=self._wwvb_processing_version,
                            sample_rate=sample_rate,
                            learned_delay_ms=self._wwvb_learned_delay_ms,
                            learned_sigma_ms=self._wwvb_learned_sigma_ms,
                        )
                    except Exception as exc:
                        logger.warning(f"WWVB L1 row build failed: {exc}")
                        continue
                    if row is None:
                        logger.debug(
                            "WWVB L1 row skipped (no RTP anchor / implausible "
                            f"timing) minute="
                            f"{f.frame.minute_of_frame.isoformat()}"
                        )
                        continue
                    try:
                        self._wwvb_l1_writer.write_measurement(row)
                        logger.info(
                            f"WWVB->Fusion minute="
                            f"{f.frame.minute_of_frame.isoformat()} "
                            f"timing_error={row['raw_toa_ms']:+.3f}ms "
                            f"snr~{snr_db:.1f}dB grade={row['quality_flag']}"
                        )
                    except Exception as exc:
                        logger.warning(f"WWVB L1 write failed: {exc}")

            for f in rejected:
                logger.info(
                    f"WWVB noise frame rejected: par={f.frame.parity_errors} "
                    f"sync={f.sync_errors} minute={f.frame.minute_of_frame.isoformat()}"
                )
            for f in implausible:
                logger.info(
                    "WWVB frame rejected as implausible (cleared parity): "
                    f"par={f.frame.parity_errors} sync={f.sync_errors} "
                    f"minute={f.frame.minute_of_frame.isoformat()}"
                )

            if accepted:
                logger.info(
                    f"WWVB decode: mean|iq|={mean_amp:.3e} "
                    f"carrier_off={result.carrier_offset_hz:+.3f}Hz "
                    f"secs={result.seconds_detected} "
                    f"accepted={len(accepted)} rejected={len(rejected)}"
                )

        logger.info("WWVB decode loop stopped")

    # Step-recovery thresholds for the wrap-rejector.  The wrap-rejector
    # locks in the first stable chain_delay after disambiguation; if the
    # underlying (raw) chain_delay later steps to a new value (because the
    # calibrator re-locked at a different edge after a glitch, sample-rate
    # excursion, or stream restart), every subsequent measurement gets
    # rejected forever and TSL3's SHM samples drift to the stale value —
    # chrony filters them out and reach falls to 0.  Recovery rule: when
    # the rejector has seen ``T6_STEP_RECOVERY_WINDOW`` consecutive raw
    # values that cluster within ``T6_STEP_RECOVERY_TIGHT_NS`` of each
    # other, treat that as a real step and reset the lock so the next
    # cycle re-runs initial-accept (re-disambiguating against the highest
    # available timing tier).  Tight cluster discriminates a real new
    # operating point from chaotic noise excursions.
    T6_STEP_RECOVERY_WINDOW = 60
    T6_STEP_RECOVERY_TIGHT_NS = 1_000_000

    # T5-sanity threshold for step-recovery: when T5 (LB-1421 NMEA) is
    # available and step-recovery is about to admit a 60-rejection
    # cluster as a "genuine new operating point," reject the candidate
    # if T5 says the physical chain_delay hasn't really moved.  5 ms is
    # well above legitimate slow physical drift (temperature, etc.) and
    # well below the half-second-wrap sidelobe distance (500 ms) that
    # caused the 2026-05-23 phantom-step incident.
    # What T5 is entitled to adjudicate about T6.
    #
    # T6 is the better marker of WHERE the second falls: the TS-1 flips
    # carrier phase on the GPS edge and we localise it to ~150 ns.  T5's
    # job is to name WHICH second (an integer choice, which cannot inject
    # sub-second error) and to catch GROSS MISLOCK -- the matched filter
    # latching the boxcar sidelobe at ±0.5 s, or a phantom in a
    # zero-filled gap, and then measuring the wrong feature beautifully.
    # It is NOT entitled to grade T6's sub-second placement.
    #
    # This was 5 ms until 2026-08-25, which did exactly that: the T5
    # bench publishes its own sigma as 25 ms, and fifteen consecutive
    # t5_implied values on AC0G-B4 spanned 147.68-153.46 ms -- a 5.78 ms
    # scatter.  The threshold was TIGHTER THAN THE SCATTER OF THE
    # INSTRUMENT IT ARBITRATES WITH, so it fired on T5 noise and, worse,
    # could not tell "wrong feature" from "chain delay differs by tens of
    # ms".  B4 sat in that gap -- 76.8 ms, too big for T5 noise, far too
    # small for a sidelobe -- rejecting at ~1 Hz for hours with no way
    # out.
    #
    # 150 ms sits between the two real incidents, ~70 ms clear of each:
    #
    #   B4   2026-08-25  Δ =  76.8 ms  stale lock  -> must ACCEPT
    #   bee1 2026-05-23  Δ = 217.4 ms  phantom     -> must REJECT
    #
    # and is 6x T5's own 25 ms sigma, well under the 500 ms sidelobe.
    T6_STEP_RECOVERY_T5_SANITY_NS = 150_000_000

    # How often the LOCK itself is re-validated against GPS.  Only
    # reached on the wrap-rejection path (something is already wrong
    # with the lock), and _t5_implied_effective_chain_delay() costs an
    # rtp_to_utc, so this stays off the per-batch hot path.
    T6_STALE_LOCK_EVAL_PERIOD_S = 30.0

    # Stuck-recovery timeout for the calibrator.  The MF cascade-
    # tolerance gate (in BpskPpsCalibratorMF) intentionally prevents
    # ``_last_edge_rtp`` from moving on far-out noise edges so a
    # transient Costas-loop excursion doesn't shift the lock.  But if
    # the underlying signal genuinely settles at a new operating point
    # (Costas walks to a different π-stable lock, or a multi-second
    # carrier shift), the calibrator stays unlocked indefinitely
    # (``pps_consecutive`` never climbs back) and the wrap-rejection
    # branch never fires (it requires ``result.locked``), so the
    # earlier step-recovery cannot trigger.  Observed on bee1
    # 2026-05-08: phase walked ~5.9π over 8 hours, calibrator stuck
    # with chain_delay frozen at the original lock and TSL3 reach=0.
    # Recovery: when the calibrator has been unlocked for more than
    # this many seconds, reset it (drops _last_edge_rtp, _acquired)
    # and clear the disambiguation state so the next cycle hits
    # initial-accept and locks at whatever the current operating point
    # is.  60 s is wider than any single Costas-excursion we've
    # observed (~13 s) so transient cascades don't trigger needless
    # resets.
    T6_STUCK_TIMEOUT_SEC = 60.0
    # Minimum spacing between disambiguation re-walks while initial accept
    # is refusing implausible values (see the Layer B guard at initial
    # accept).  References (chronyc sigma) move on second timescales;
    # walking per sample batch is pure chronyc-subprocess + log churn.
    T6_DISAMBIG_RETRY_INTERVAL_SEC = 5.0
    # Cadence for the T6 timing-anchor refresh thread.  Used to be
    # 5 s / 2 s but the SHM-push code reverted to `rtp_to_wallclock`
    # with the frozen ChannelInfo (the comment at the push site
    # documents this; option-2 fresh-anchor produced jittery Δ in
    # 2026-05-11 testing).  The poll thread's *only* remaining
    # consumers are Signal A (anchor consistency check, threshold
    # measured in deciseconds — gradual drift) and Layer 3 recapture
    # trigger (debounced by hysteresis).  Neither needs sub-30 s
    # reaction time.  30 s sleep + 0.5 s listen cuts discover_channels
    # invocations by ~12× and the listen window by 4× vs the old
    # cadence, eliminating most of the per-T6-poll multicast overhead
    # while keeping discontinuity detection well within
    # T6_DRIFT_SUSTAINED_SEC (60 s).
    # V1 fix layer 1 (settled-capture gate) per
    # docs/TIMING-PIPELINE-WIRING.md §10.3.  Block _start_t6_stream's
    # discover_channels call until chrony has been settled for
    # T6_SETTLE_REQUIRED_CYCLES consecutive readings, where "settled"
    # means |Last offset| <= T6_SETTLE_MAX_OFFSET_S.  Polling cadence
    # is T6_SETTLE_POLL_SEC.  If chrony hasn't settled within
    # T6_SETTLE_TIMEOUT_SEC seconds we proceed degraded (loudly logged)
    # rather than block forever — fits comfortably within
    # TimeoutStartSec=300 in the systemd unit.
    #
    # Capturing the anchor when chrony's discipline error ε_0 ≈ 0
    # means subsequent TSL3 Δ values track chrony's *current*
    # discipline error rather than carry a permanent baseline shift.
    # Without this gate, a startup race produces the silent +237 ms
    # failure documented in the 2026-05-11 incident.
    T6_SETTLE_MAX_OFFSET_S = 0.0001        # 100 µs
    T6_SETTLE_REQUIRED_CYCLES = 3
    T6_SETTLE_POLL_SEC = 5.0
    T6_SETTLE_TIMEOUT_SEC = 60.0

    def attach_a_level_provider(self, provider) -> None:
        """Inject a callable returning the A-level ("A1" / "A0").

        The A-axis (docs/design/TIMING_AUTHORITY_TWO_AXIS.md) is whether a
        GPSDO disciplines the ADC clock.  It governs *rate*, so it decides
        how fast a frozen anchor goes stale — see hf-timestd#41.

        ``GpsdoProbe.poll`` has exactly this signature and is the intended
        provider: it reads gpsdo-monitor's published JSON, freshness-gates
        it, and returns "A0" on its own when the device goes away.  Not
        attaching one leaves the A-level UNKNOWN, which is deliberately
        treated as undisciplined rather than assumed disciplined.
        """
        self._a_level_provider = provider

    def _t6_a_level(self):
        """Current A-level, or None when nothing observes it.

        Never falls back to a configured value: a config assertion is not
        an observation, and the whole point of #41 is that quoting an
        A1-grade uncertainty on an unobserved ruler is how a station
        claims precision it does not have.  `hf-timestd validate` warns
        separately when the A-level is asserted rather than probed.
        """
        provider = getattr(self, '_a_level_provider', None)
        if provider is None:
            return None
        try:
            return provider()
        except Exception:  # noqa: BLE001 — a probe fault is not a coast fault
            return None

    def attach_lb1421_probe(self, probe) -> None:
        """Inject an Lb1421T5Probe for use by T5 disambiguation.

        Called once at startup by the entrypoint, after the probe has
        been instantiated and started.  Stored as a member; consulted
        by the BPSK PPS disambiguation path *before* the T4/T3 hierarchy.
        Pass None (or never call) to disable T5 — the disambig will
        fall through to the existing chronyc-tracking path.
        """
        self._lb1421_probe = probe

    def attach_second_namer(self, probe) -> None:
        """Inject a device that can NAME a second but not place one.

        The T-axis question "which integer second is this?" needs ±0.5 s.
        The T5 question "where exactly is the second boundary?" needs
        microseconds and a PPS.  An LBE-mini answers the first and cannot
        answer the second, so collapsing both onto ``lb1421_enabled`` left
        stations able to name a second refusing to.

        ⛔ Do NOT route this to :meth:`attach_lb1421_probe`.  That slot also
        feeds the T5 bench and the T5 disambiguation path; a PPS-less device
        there reports a T5 that never yields a reading — the ND defect.

        Ignored when a real T5 probe is attached: that device both names and
        places, so it wins on its own merits.
        """
        self._t6_second_namer = probe

    #: Default period for `_t6_say_once`. Matches ACQUIRING_WARN_PERIOD_SEC
    #: in t6_anchor_authority so the throttled surfaces speak in step.
    T6_REPEAT_PERIOD_SEC = 300.0


    def _feed_pulse_edge_to_writers(self, est) -> None:
        """Hand the accepted T6 edge to each archive writer, in ITS counters.

        ARCHIVE_BOUNDARY_ON_THE_EDGE.md step 2.  With `boundary_on_pulse`
        off — the default and the fleet's state — this changes no stored
        boundary.  It only lets each writer record where the pulse WOULD have
        put the cut, which is the shadow measurement the design rests on.

        ⛔ Only an ACCEPTED estimate comes here.  Feeding a rejected one would
        write a bad edge into the very measurement meant to judge the anchor.

        ⛔ The transfer is arithmetic on counters and never touches gps_time.
        Measured on B4 2026-09-22: ``snap_24k - snap_96k/4`` held constant to
        0.00 samples over 35 status rounds while the two channels' gps_times
        wandered ±1.9 ms.  gps_time enters here only as a FRESHNESS CHECK on
        the two snaps, never as a quantity we compute with.

        ⚠ Fails to None, never to a guess.  A writer given no edge reports no
        shadow, which reads as "not measured" — an absent measurement must
        never masquerade as agreement.
        """
        from hf_timestd.core.archive_boundary import transfer_edge

        # ⛔ A refused fold block does not invalidate the edge we already have.
        #
        # The first version passed None on every non-AUTHORITATIVE decision,
        # which ERASED a good edge recorded 30 s earlier.  Chunks close every
        # 5 minutes, so whichever estimate happened to be last before the cut
        # decided whether that chunk carried a shadow at all — one refusal in
        # ten wiped the lot.  Measured on B4 2026-09-23: 6 of 42 sidecars,
        # 14 %.
        #
        # So hold the last accepted edge and drop it only when it goes STALE.
        # The authority itself works this way, with a dwell before demoting
        # rather than a drop on one bad block.  A refusal means we learned
        # nothing new, not that what we knew became wrong.
        #
        # ⚡ The edge is a PHASE — where the second begins — and the ADC is
        # GPSDO-disciplined, so that phase is stable to well under a sample
        # across minutes.  place_boundary reduces it modulo the second
        # anyway.  One chunk's worth of staleness is conservative.
        now = time.monotonic()
        if est is not None:
            self._last_good_pulse_est = est
            self._last_good_pulse_at = now
        else:
            last_at = getattr(self, '_last_good_pulse_at', None)
            if (last_at is not None
                    and (now - last_at) <= PULSE_EDGE_STALE_AFTER_S):
                # Still fresh: leave every writer holding what it has.
                return
            est = None

        src_ci = getattr(self, '_t6_channel_info', None)
        edge_rtp = getattr(est, 'edge_rtp', None) if est is not None else None
        src_gps, src_snap = read_anchor_pair(src_ci) or (None, None)
        src_rate = getattr(src_ci, 'sample_rate', None) if src_ci else None

        # ⚠ Honest note: removing this guard changes no behaviour.  A None
        # estimate reaches transfer_edge as int(None), raises, and the except
        # below sets the edge to None regardless — mutation testing showed
        # the guard is not load-bearing.  It stays because reaching the right
        # answer through an exception is not the same as intending it, and a
        # genuine failure should be distinguishable from the ordinary
        # "no estimate this block" path.
        usable = None not in (edge_rtp, src_snap, src_rate) and int(src_rate or 0) > 0

        for desc, recorder in self.recorders.items():
            writer = getattr(recorder, 'archive_writer', None)
            if writer is None or not hasattr(writer, 'set_pulse_edge_rtp'):
                continue
            if not usable:
                writer.set_pulse_edge_rtp(None)
                continue
            dst_ci = getattr(recorder, 'channel_info', None)
            dst_gps, dst_snap = read_anchor_pair(dst_ci) or (None, None)
            dst_rate = getattr(dst_ci, 'sample_rate', None) if dst_ci else None
            if None in (dst_snap, dst_rate) or int(dst_rate or 0) <= 0:
                writer.set_pulse_edge_rtp(None)
                continue
            # The two snaps must describe the same moment; they are what
            # aligns the counter spaces.  Measured spread between channels is
            # ~2 ms, so 50 ms is generous and still excludes a stale reading.
            if (src_gps is not None and dst_gps is not None
                    and abs(int(src_gps) - int(dst_gps)) > 50_000_000):
                writer.set_pulse_edge_rtp(None)
                continue
            try:
                writer.set_pulse_edge_rtp(transfer_edge(
                    int(edge_rtp), src_rate=int(src_rate), dst_rate=int(dst_rate),
                    src_timesnap=int(src_snap), dst_timesnap=int(dst_snap)))
            except Exception:  # noqa: BLE001 — never disturb recording
                writer.set_pulse_edge_rtp(None)


    def _t6_say_once(self, key: str, period: float = None) -> bool:
        """True at most once per `period` for this `key`.

        ⛔ FOURTH instance of one defect class in this codebase, all found on
        2026-09-18 by reading a station's journal: a71781a (radiod health,
        8,640/day), 93293c1 (the T6 lock message, 99,127 per 30 min),
        0b454e3 (estimate_stale, 3,105/min), and the three DISAMBIG surfaces
        this gates (3 lines every 5 s on DASI-009.AI6VN).

        The shape is always the same — a condition that PERSISTS, logged from
        a path that runs per batch or per cycle. The cost is never disk: each
        time, the flood buried the diagnostics we were trying to read, and
        each fix made the next fault legible. Route new persistent-condition
        logging through here rather than adding a fifth private timestamp.
        """
        period = self.T6_REPEAT_PERIOD_SEC if period is None else float(period)
        now = time.monotonic()
        seen = getattr(self, '_t6_say_once_at', None)
        if seen is None:
            seen = self._t6_say_once_at = {}
        last = seen.get(key)
        if last is not None and (now - last) < period:
            return False
        seen[key] = now
        return True

    # §5.3 — a functional T6 becomes the bench.  Half a second is the
    # whole question the namer answers, so a disagreement past it means
    # the NAMER picked the wrong second, not that T6 found the wrong
    # edge.  T6 holds the better registration by orders of magnitude
    # once the battery passes.
    T6_ORDINAL_DISAGREEMENT_ALARM_SEC = 0.5

    def _t6_check_named_second(self, edge_rtp, named_second):
        """Check the namer's answer against T6's own anchor.

        Spec §5.3, the judge inverted.  T6 extrapolates its anchor to
        this edge; the namer answers independently; they describe the
        same edge, so they compare directly.  A disagreement past
        ``T6_ORDINAL_DISAGREEMENT_ALARM_SEC`` indicts the NAMER.

        ⛔ Reads no wall clock.  CLAUDE.md keeps the host clock a
        derived product and never a source in the timing path, and this
        check needs only the anchor and an RTP difference.  Do not add a
        call to the wall-clock module here for convenience.

        Mirrors ``authority_manager._witness_drives_consequences``,
        which already shields a GPS-disciplined rtp-frame tier from
        sysclock-frame witnesses: they flag, they never demote.

        Returns the disagreement in seconds, or None when either side is
        unavailable.
        """
        anchor = getattr(self, '_t6_native_anchor', None)
        if anchor is None or named_second is None:
            return None
        try:
            sr = float(anchor.sample_rate_hz)
            if sr <= 0:
                return None
            # ``anchor.anchor_rtp`` is MASKED to 32 bits at every
            # construction site (t6_anchor_authority.py, and this file's
            # NativeAnchor(...) calls) — ``NativeAnchor`` documents the
            # field as a 32-bit RTP timestamp.  ``edge_rtp`` (the fine
            # stage's ``FineEdgeEstimate.edge_rtp``) is CONTINUOUS —
            # bpsk_edge_fine_stage.py: "consumers that hand this to
            # 32-bit RTP interfaces mask at their own boundary."  A raw
            # subtraction of the two is correct only until the continuous
            # counter first passes 2**32 (~12.4 h at 96 kHz); past that
            # they differ by a multiple of 2**32 (~44,739 s) and every
            # check would alarm forever against a namer that is working
            # fine.  Wrap the difference into signed 32 bits before
            # converting to seconds — same technique as
            # bpsk_edge_fine_stage._wrapped_signed, reimplemented locally
            # rather than reaching across a module boundary for three
            # lines.  The resulting +/-2**31 window is +/-6.2 hours; T6's
            # holdover decays at 1.44 us/hr (measured), so even the far
            # edge of that window costs ~8.6 us against the 0.5 s alarm
            # threshold, and an anchor older than that is a liveness
            # problem the authority already owns, not something this
            # check should paper over.
            raw_delta = int(edge_rtp) - int(anchor.anchor_rtp)
            masked = raw_delta & 0xFFFFFFFF
            signed_delta = masked - (1 << 32) if masked >= (1 << 31) else masked
            elapsed_sec = signed_delta / sr
            t6_utc_sec = anchor.anchor_utc_ns / 1e9 + elapsed_sec
            disagreement = t6_utc_sec - float(named_second)
        except (TypeError, ValueError, ZeroDivisionError, AttributeError):
            return None
        if abs(disagreement) > self.T6_ORDINAL_DISAGREEMENT_ALARM_SEC:
            # ⛔ ONE MAGNITUDE MEANS SOMETHING ELSE ENTIRELY.  The signed
            # 32-bit wrap above holds a +-2**31 sample window, +-6.2 h at
            # 96 kHz.  Past that the sign flips and the elapsed time
            # comes out short by exactly 2**32 / sample_rate seconds --
            # 44,739.24 s at 96 kHz -- or a multiple of it.  The
            # disagreement is then an ALIASING CONSTANT, not a naming
            # error, and the real fault is that T6 has not been
            # authoritative for over six hours.  Sending the operator to
            # the NMEA reading and the radiod pair for that wastes the
            # first hour of the investigation.  Say so in the same line;
            # a separate log would be a second persistent-condition
            # surface to throttle.
            wrap_sec = (1 << 32) / sr
            k = round(abs(disagreement) / wrap_sec) if wrap_sec > 0 else 0
            stale = (k >= 1 and abs(abs(disagreement) - k * wrap_sec) < 1.0)
            if self._t6_say_once('named_second_disagrees'):
                logger.warning(
                    "NAMED SECOND DISAGREES with T6 by %+.3f s (T6 "
                    "extrapolates %.3f from its anchor; the namer says "
                    "%d).  T6 holds the better registration by orders of "
                    "magnitude and KEEPS its own count -- this indicts "
                    "the naming cascade, not T6.  Check the T5 NMEA "
                    "reading and the radiod pair.%s  (Repeated at most "
                    "every %.0f s.)",
                    disagreement, t6_utc_sec, int(named_second),
                    ("" if not stale else
                     f"  ⛔ BUT READ THIS ONE AS A STALE T6 ANCHOR FIRST: "
                     f"the magnitude is {k}x the 32-bit RTP wrap period "
                     f"({wrap_sec:.0f} s at {sr:.0f} Hz), which is what "
                     f"an anchor older than {(1 << 31) / sr / 3600.0:.1f} "
                     f"h aliases to, not anything the namer did.  Check "
                     f"the T6 authority state and the anchor's age "
                     f"BEFORE the naming cascade."),
                    self.T6_REPEAT_PERIOD_SEC)
        return disagreement

    def _t6_naming_probe(self):
        """The probe the NAMING path may use — T5 first, namer second.

        The only sanctioned reader of ``_t6_second_namer``.
        """
        return (getattr(self, '_lb1421_probe', None)
                or getattr(self, '_t6_second_namer', None))

    # ── Offset Judge bench providers (P2) ────────────────────────────
    # Both run on the judge's tick thread; every attribute access is
    # getattr-guarded because unit tests bypass __init__ via __new__
    # and the underlying state (anchor, probe, channel_info)
    # materialises asynchronously at runtime.

    def _t6_rate_reset(self, cause: str) -> None:
        """Restart the P3 residual-walk rate window (never raises).

        Called at every native-anchor (re)capture/restore: the residual
        reference frame moves with the anchor, so regressing across the
        change would fabricate a rate step (spec §5 honesty)."""
        floor = getattr(self, '_t6_arrival_floor', None)
        if floor is not None:
            try:
                # Offsets are relative to the anchor: the frame moves
                # with it, so the old window is a different frame.
                floor.reset(cause)
            except Exception as e:  # noqa: BLE001 — never fatal
                logger.debug(f"T6 arrival floor reset failed: {e}")
        est = getattr(self, '_t6_rate_est', None)
        if est is None:
            return
        try:
            est.reset(cause)
        except Exception as e:  # noqa: BLE001 — metadata path, never fatal
            logger.debug(f"T6 rate estimator reset failed: {e}")

    def _t6_note_arrival(self, quality) -> None:
        """Record the T6 stream arrival point: label + transport floor.

        Two things happen per delivered batch (~55/s on B4):

        * the T5 pairing gets the arrival label -- now the END of the
          delivered batch (``newest_sample_rtp``) rather than the last
          RECEIVED packet's pre-resequencer header;
        * the arrival floor tracker gets this batch's (label_utc - mono)
          offset, so the bench can later answer from the LEAST delayed
          arrival instead of whichever one happened to land last.

        The floor must be fed here, on the delivery path, and not from
        the bench poll: the judge ticks every 10 s, so a poll-fed window
        would hold one arrival and filter nothing.

        Hot path -- never raises.
        """
        _pairing = getattr(self, '_t5_pairing', None)
        if _pairing is None:
            return
        rtp = newest_sample_rtp(quality)
        if rtp is None:
            return
        _pairing.note_arrival(rtp)

        tracker = getattr(self, '_t6_arrival_floor', None)
        anchor = getattr(self, '_t6_native_anchor', None)
        if tracker is None or anchor is None:
            return
        try:
            from .native_anchor import utc_ns_at_rtp
            mono = _pairing.now_mono()
            utc_s = utc_ns_at_rtp(rtp, anchor) / 1e9
            tracker.note(utc_s - mono, mono)
        except Exception as e:  # noqa: BLE001 — diagnostics never fatal
            logger.debug(f"T6 arrival floor note failed: {e}")

    def _t6_edge_sigma_ns(self) -> Optional[float]:
        """The fold's edge uncertainty for the judge's precision clause,
        while T6 is AUTHORITATIVE; None otherwise, and the judge falls
        back to the arrival floor."""
        authority = getattr(self, '_t6_authority', None)
        if authority is None or authority.state.name != "AUTHORITATIVE":
            return None
        return authority.edge_sigma_ns

    def _t6_health_state(self) -> Optional[Dict]:
        """T6 health for the judge: authority state, how long it has held
        that state, and the age of the calibrator's last re-home.
        None when no authority exists."""
        authority = getattr(self, '_t6_authority', None)
        if authority is None:
            return None
        try:
            now = time.monotonic()
            name = authority.state.name
            last = getattr(self, '_t6_health_last', None)
            if last is None or last[0] != name:
                last = (name, now)
                self._t6_health_last = last
            cal = getattr(self, '_t6_calibrator', None)
            rehome_mono = getattr(cal, 'last_rehome_mono', None)
            verdict = getattr(self, '_t6_last_verdict', None)
            named = getattr(self, '_t6_block_named', None)
            return {
                "authority_state": name,
                "state_for_s": round(now - last[1], 1),
                "rehome_age_s": (None if rehome_mono is None
                                 else round(now - rehome_mono, 1)),
                # T6's own credentials, which the judge weighs before a
                # T2 with a fault of its own may refuse it.
                "battery_passed": bool(getattr(verdict, 'passed', False)),
                "second_named": bool(named is not None
                                     and named[1] is not None),
            }
        except Exception as e:  # noqa: BLE001 — diagnostics never fatal
            logger.debug(f"T6 health state failed: {e}")
            return None

    def _t6_bench_state(self):
        """NativeAnchorBench provider: (anchor, arrival_rtp, arrival_mono,
        floor).

        Only answers while a valid T6 native anchor exists AND the T6
        stream is delivering samples (the arrival point grounds the
        bench's 'now' hand-off; NativeAnchorBench enforces freshness).

        ``floor`` is the least-delayed arrival seen recently (see
        ``t6_arrival_floor``).  It is the element that keeps the bench
        from publishing the transport latency as clock error; None until
        the window has filled, in which case the bench falls back to the
        conservative transport bound.
        """
        anchor = getattr(self, '_t6_native_anchor', None)
        pairing = getattr(self, '_t5_pairing', None)
        if anchor is None or pairing is None:
            return None
        arrival = pairing.latest_arrival
        if arrival is None:
            return None
        floor = None
        tracker = getattr(self, '_t6_arrival_floor', None)
        if tracker is not None:
            try:
                floor = tracker.estimate(pairing.now_mono())
            except Exception as e:  # noqa: BLE001 — bench must not die
                logger.debug(f"T6 arrival floor estimate failed: {e}")
        return (anchor, arrival[0], arrival[1], floor)

    def _hf_acquired_bench_state(self):
        """HfAcquiredBench provider (T3): a copy of ``_hf_arrivals``,
        ``{channel: (arrival_rtp, arrival_mono, arrival_sample_rate,
        counter_map, floor)}``, or None before any archive batch arrives.
        ``counter_map`` is the channel's live map when it fits the
        channel's raw radiod pair, else None.  ``floor`` is the channel's
        least-delayed arrival at this one, ``(lead_s, FloorEstimate)`` from
        ``CounterArrivalFloor.lead``, or None while its window is empty.

        Each radiod channel starts its own RTP counter, so an arrival means
        something only in its own channel's counter.  The bench picks the
        channel its summary's ``rtp_domain`` names; this method never
        collapses the dict to "the newest".

        Fix round 1 (review F1/F2): sourced EXCLUSIVELY from
        ``_hf_arrivals``, fed by the generic per-archive-channel tap in
        ``_wire_t5_fallback_arrival`` — the same 24 kHz channel/counter
        domain ``RegistrationAcquirer`` runs on.  Deliberately NOT the
        WWVB stream (4 kHz) or the T6-grounded ``_t5_pairing`` (96 kHz):
        both are different RTP counter domains from the registration's
        ``rtp_ref``, and ``cross_channel_rtp.py`` documents that
        relating one counter domain to another needs a *measured* epoch
        offset this bench does not have. Silence beats a wrong ``utc``.
        """
        arrivals = getattr(self, '_hf_arrivals', None)
        if not arrivals:
            return None
        # Final review I-5 (2026-10-30): each arrival also names its run,
        # as the channel's live counter map, so the bench can refuse a
        # summary from another run.  The map refreshes on the 60 s tick
        # while the channel's raw pair follows radiod at once; a map that
        # does not fit the raw pair is the old run's and vouches for
        # nothing, so it goes as None.
        from .counter_epoch_tracker import map_fits_raw_pair
        maps = getattr(self, '_counter_maps', None) or {}
        recorders = getattr(self, 'recorders', None) or {}
        out = {}
        for desc, arrival in arrivals.items():
            cmap = maps.get(desc)
            ci = getattr(recorders.get(desc), 'channel_info', None)
            ci_gps, ci_snap = read_anchor_pair(ci) or (None, None)
            if not map_fits_raw_pair(cmap, ci_gps, ci_snap):
                cmap = None
            # Fix 1: the channel's least-delayed-arrival floor at this
            # arrival, ``(lead_s, FloorEstimate)`` or None.  Read here, once
            # per judge tick for every channel, so each floor's sigma
            # history keeps the judge's cadence whichever channel the
            # summary names this minute.
            lead = None
            floor = (getattr(self, '_hf_arrival_floors', None) or {}).get(desc)
            if floor is not None:
                try:
                    lead = floor.lead(arrival[0], arrival[1], time.monotonic())
                except Exception as e:  # noqa: BLE001 — bench must not die
                    logger.debug(f"T3 arrival floor estimate failed for {desc}: {e}")
            out[desc] = (*tuple(arrival)[:3], cmap, lead)
        return out

    # ── T3 against T6 in the sample plane (T3 foundations, task 14) ──

    def _t6_map_for_anchor(self, anchor, current: Optional[CounterMap]
                           ) -> Optional[CounterMap]:
        """The T6 counter map held at the anchor's own RTP.

        The 60 s refresh keeps ``_t6_counter_map`` near the live counter,
        while the anchor stays where first lock put it.  At 96 kHz the two
        drift out of ``COUNTER_MAP_REACH`` (2**30 samples) in about 3 h, and
        past 2**31 a map read at the anchor would alias by a whole wrap.  So
        the first refreshed map that lies within reach of the anchor rolls
        to ``anchor_rtp`` and stays pinned there for that anchor.

        The pin remembers its radiod run (``input_epoch_gps_s``).  After a
        radiod restart the old anchor's RTP belongs to the OLD counter.
        Every channel restarts its counter near 2**32 - olen, so that RTP
        often lies within reach of the new run's map by chance; reading it
        there would publish a number off by hours.  So an unchanged anchor
        whose live map names another run gets None, and keeps getting None
        until a new anchor replaces it.  Never a re-pin to the new run.

        First sight of an anchor pins only when its capture does not
        predate the live map's run (in UTC, through GPS-UTC, less the 2 s
        skew allowance): such an anchor belongs to an earlier run whatever
        its RTP says.  Until a map within reach exists, the live map goes
        through and the comparator refuses it.
        """
        if anchor is None or current is None:
            return None
        from .counter_epoch_tracker import COUNTER_EPOCH_SKEW_ALLOWANCE_S
        from .offset_judge import gps_time_ns_to_unix
        from .registration_acquirer import COUNTER_MAP_REACH, _rtp_gap
        pin = getattr(self, '_t3_shadow_t6_pin', None)
        if pin is not None and pin[0] == anchor:
            if pin[1].same_run(current, tol_s=COUNTER_EPOCH_SKEW_ALLOWANCE_S):
                return pin[1]
            return None          # the anchor's run has ended; wait for a new one
        run_start_utc_s = gps_time_ns_to_unix(
            int(round(current.input_epoch_gps_s * 1e9)))
        if (anchor.captured_at_utc_ns / 1e9
                < run_start_utc_s - COUNTER_EPOCH_SKEW_ALLOWANCE_S):
            return None
        if _rtp_gap(anchor.anchor_rtp, current.rtp_ref) <= COUNTER_MAP_REACH:
            pinned = current.rolled_forward(anchor.anchor_rtp)
            self._t3_shadow_t6_pin = (anchor, pinned)
            return pinned
        return current

    def _t3_shadow_state(self) -> Optional[dict]:
        """OffsetJudge ``t3_shadow`` provider: T3's registration summary
        against T6's native anchor, through both channels' counter maps.

        Reads the summary from the registration store, takes
        ``_t6_native_anchor`` and the T6 counter map, and carries the
        judge's learned chain delay in ms beside the raw difference.  None
        when neither a summary nor an anchor exists."""
        from .registration_store import RegistrationStore
        from .t3_shadow_comparator import T3ShadowComparator
        store = getattr(self, '_t3_shadow_store', None)
        if store is None:
            store = self._t3_shadow_store = RegistrationStore()
        summary = store.read_summary()
        anchor = getattr(self, '_t6_native_anchor', None)
        if summary is None and anchor is None:
            return None
        t6_map = self._t6_map_for_anchor(
            anchor, getattr(self, '_t6_counter_map', None))
        chain_ms = None
        judge = getattr(self, '_offset_judge', None)
        cstore = getattr(judge, 'chain_delay_store', None)
        record = getattr(cstore, 'record', None)
        if record is not None:
            chain_ms = float(record.offset_ns) / 1e6
        return T3ShadowComparator.block(summary, anchor, t6_map, chain_ms)

    # ── T3 label-plane anchor (spec §11, 2026-09-07) ─────────────────

    def _t6_anchor_is_authoritative(self) -> bool:
        """Does a T6 native anchor currently own the station's plane?

        Same predicate ``time_map_context`` calls lock_credible: an
        anchor exists AND the authority says AUTHORITATIVE with no
        violations.  ``_t6_native_anchor is not None`` alone is NOT
        enough — the coarse cascade re-captures one from the same MF edge
        while the carrier is still lost (hf-timestd#14)."""
        if getattr(self, '_t6_native_anchor', None) is None:
            return False
        try:
            auth = self._t6_authority_status() or {}
        except Exception:  # noqa: BLE001
            return False
        return (auth.get('state') == 'AUTHORITATIVE'
                and not (auth.get('violations') or []))

    def _publish_t6_anchor(self, force: bool = False) -> None:
        """Write /run/hf-timestd/t6-anchor.json: from the 60 s tick, and with
        ``force`` from every authority decision, so a withdrawal or a fresh
        anchor reaches readers at once (CODAR diagnosis 2026-12-10).

        Never raises: a failed write logs one warning and the recorder
        goes on.  With T6 configured but no anchor or no counter map, it
        writes a null-index document; a station without T6 writes nothing.
        """
        try:
            publisher = getattr(self, '_t6_anchor_publisher', None)
            if publisher is None:
                from .t6_anchor_publisher import T6AnchorPublisher
                publisher = self._t6_anchor_publisher = T6AnchorPublisher()
            anchor = getattr(self, '_t6_native_anchor', None)
            t6_map = self._t6_map_for_anchor(
                anchor, getattr(self, '_t6_counter_map', None))
            auth = self._t6_authority_status() or {}
            radiod = dict(
                radiod_status=getattr(self, '_configured_status_name', '') or '',
                radiod_address=str(getattr(self, 'status_address', '') or ''))
            if anchor is None or t6_map is None:
                if getattr(self, '_t6_authority', None) is None:
                    return
                publisher.maybe_publish(
                    force=force, anchor=None, t6_map=None, authoritative=False,
                    authority_state=str(auth.get('state') or 'UNKNOWN'), **radiod)
                return
            holder = getattr(self, '_t6_epoch_id_holder', None)
            if holder is None:
                from .t6_anchor_publisher import CounterEpochIdHolder
                holder = self._t6_epoch_id_holder = CounterEpochIdHolder()
            summary = age = None
            try:
                store = getattr(self, '_t3_shadow_store', None)
                if store is not None:
                    summary = store.read_summary()
                    if summary is not None:
                        age = store.summary_age_s(summary)
            except Exception:  # noqa: BLE001
                summary = age = None
            counter_epoch_id = holder.get(t6_map, summary, age)
            # Same predicate as _t6_anchor_is_authoritative, from one read.
            authoritative = (auth.get('state') == 'AUTHORITATIVE'
                             and not (auth.get('violations') or []))
            publisher.maybe_publish(
                force=force, anchor=anchor, t6_map=t6_map,
                authoritative=authoritative,
                authority_state=str(auth.get('state') or 'UNKNOWN'),
                sigma_ns=auth.get('sigma_ns'),
                counter_epoch_id=counter_epoch_id, **radiod)
        except Exception as exc:  # noqa: BLE001 - never disturb recording
            logger.warning(f"t6-anchor publish failed: {exc}")

    def _refresh_t3_native_anchor(self) -> None:
        """Re-derive the T3 anchor from the verified registration.

        Called on the 60 s revalidation tick, which is also the cadence
        the registration re-fuses at.  Never raises: a station with no
        registration simply has no T3 anchor, and the ring keeps the
        pre-amendment judged-pair behaviour.
        """
        try:
            # Task A7: this tick is the gate's refresh, so the holder below
            # asks a decision at most one tick old.  No gate (a recorder
            # built without __init__) reads closed in the holder.
            gate = getattr(self, '_t3_gate', None)
            if gate is not None:
                gate.refresh()
            holder = getattr(self, '_t3_anchor_holder', None)
            if holder is None:
                from .t3_registration_anchor import T3RegistrationAnchor
                holder = T3RegistrationAnchor(
                    anchor_closure=getattr(self, '_anchor_closure', False),
                    gate=gate)
                self._t3_anchor_holder = holder
            holder.refresh(
                t6_authoritative=self._t6_anchor_is_authoritative()
            )
            self._t3_native_anchor = holder.anchor
        except Exception as exc:  # noqa: BLE001 — never disturb recording
            logger.debug(f"T3 anchor refresh failed: {exc}")

    def _t3_label_anchor_state(self):
        """The T3 registration as a :class:`LabelAnchor`, or None."""
        holder = getattr(self, '_t3_anchor_holder', None)
        return None if holder is None else holder.state()

    def _t6_label_anchor_state(self):
        """T6's native anchor as a :class:`LabelAnchor`, or None.

        Only while the authority says AUTHORITATIVE with no violations —
        the same predicate that stands T3 down.  Sigma is T6's own
        published value (live or holdover); before the publish path has
        run once there is no honest number, so the transport bound
        NativeAnchorBench falls back to is used rather than a claim
        nobody measured.
        """
        if not self._t6_anchor_is_authoritative():
            return None
        anchor = getattr(self, '_t6_native_anchor', None)
        if anchor is None:
            return None
        try:
            from .native_anchor import LabelAnchor
            from .offset_judge import NativeAnchorBench
            sigma = None
            try:
                sigma = (self._t6_authority_status() or {}).get('sigma_ns')
            except Exception:  # noqa: BLE001
                sigma = None
            if not isinstance(sigma, (int, float)):
                sigma = NativeAnchorBench.LATENCY_SIGMA_FLOOR_NS
            return LabelAnchor(
                anchor=anchor,
                # T6's anchor carries no registration epoch id; its
                # identity IS the (rtp, utc) pairing, which is frozen for
                # the anchor's whole life and replaced (never mutated) at
                # the next first-lock.
                epoch_id=f"t6-{int(anchor.anchor_rtp)}-"
                         f"{int(anchor.anchor_utc_ns)}",
                tier="T6",
                sigma_ns=float(sigma),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"T6 label anchor unavailable: {exc}")
            return None

    def _t6_pair_step_reference(self):
        """T6's anchor and counter map for pair-step arbitration
        (``StreamRecorderV2.set_t6_reference_provider``), while the T6
        authority holds AUTHORITATIVE; None otherwise.  Never raises."""
        try:
            from hf_timestd.core.t6_anchor_authority import T6AuthorityState
            from hf_timestd.core.pair_step_arbiter import T6Reference
            decision = getattr(self, '_t6_authority_last_decision', None)
            if (decision is None
                    or decision.state is not T6AuthorityState.AUTHORITATIVE):
                return None
            anchor = getattr(self, '_t6_native_anchor', None)
            cmap = getattr(self, '_t6_counter_map', None)
            if anchor is None or cmap is None:
                return None
            return T6Reference(anchor, cmap)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"T6 pair-step reference unavailable: {exc}")
            return None

    def _label_anchor_state(self):
        """THE label-plane anchor provider (task 14 ruling).

        One object, consumed by all three published surfaces — the ring
        (``StreamRecorderV2``), authority.json §18 (through the judge's
        snapshot) and the archive writer's sidecar — so they cannot drift
        apart (audit G6).  T6 first when it is authoritative, else the T3
        registration; None when neither stands.

        Cached state only, no I/O: safe to call from the judge's tick
        thread and from the writer's hot path.  Each consumer applies its
        own counter-domain guard, because an anchor is a ruler for ONE
        domain — T6's anchor lives in the 96 kHz BPSK counter and cannot
        label a 24 kHz archive channel (``cross_channel_rtp.py``,
        ``time_map_context``).

        Task 17a: silent while the anchor closure is off, for T6 as well
        as T3.  At c7b2106 NO label-plane anchor existed and all three
        surfaces resolved UTC from radiod's pair with the judge's
        correction; standing only the T3 arm down would leave a T6
        station on a path that commit never ran.  "Off" has to mean the
        c7b2106 behaviour on every station, not on T6-less ones only.
        """
        if not getattr(self, '_anchor_closure', False):
            return None
        return self._t6_label_anchor_state() or self._t3_label_anchor_state()

    def _wire_t5_fallback_arrival(self, description: str, recorder,
                                   sample_rate: int) -> None:
        """Give an archive stream its own T5 pairing arrival tracker, AND
        (fix round 1, task 9 review F1/F2) feed HfAcquiredBench's
        ``_hf_arrivals`` from the same tap.

        P5 decoupling: the NMEA-vs-RTP pairing behind the judge's T5
        bench only needs SOME live stream's (gps_time, rtp_timesnap,
        sample_rate) mapping plus arrival tracking.  Historically only
        the T6 BPSK stream fed it, so disabling [timing.t6_pps]
        silently killed the T5 bench (AC0G-B4 2026-08-05:
        lb1421_enabled=true, judge stuck at T4).  Each archive stream
        now carries a per-stream pairing fed from the recorder's tap —
        the same (samples, quality) callback shape the T6 stream's
        arrival note uses (see ``_t6_on_samples``).  The tap runs after
        the archive write, so a flush-delayed batch notes a late
        arrival; the pairing's latency sigma floor and MAD spread carry
        that honestly.  Never raises.

        This is also the ONLY site that writes ``self._hf_arrivals``: it
        is called once per archive channel, unconditionally, regardless
        of [wwvb]/[timing.t6_pps] config, so it is the one hook that
        actually runs on a T6-less, WWVB-less station — and it is the
        same 24 kHz channel/counter domain ``RegistrationAcquirer`` runs
        on (``metrology_service.py``), unlike the WWVB (4 kHz) or T6
        (96 kHz) streams.  The channel's own ``sample_rate`` rides along
        in the stored triple so ``HfAcquiredBench`` can still refuse a
        rate mismatch.  The triple is stored under the channel's name:
        each channel's counter has its own origin, so the arrivals of two
        channels never replace one another.  The label itself comes from
        ``newest_sample_rtp`` -- the END of the DELIVERED batch, the same
        quantity ``_t6_note_arrival`` uses -- not from the last received
        packet's pre-resequencer header (final review, I1).
        """
        fallbacks = getattr(self, '_t5_fallback_pairings', None)
        if fallbacks is None:
            # __new__-bypassed instance (unit tests) — start the map.
            self._t5_fallback_pairings = fallbacks = {}
        try:
            from .t5_rtp_pairing import T5RtpPairing
            pairing = T5RtpPairing(source=f"stream:{description}")
        except Exception as e:  # noqa: BLE001 — bench feed, never fatal
            logger.debug(
                f"T5 fallback pairing init failed for {description}: {e}")
            return

        def _note_arrival_tap(samples, quality, _p=pairing,
                               _sr=int(sample_rate), _desc=description):
            rtp = getattr(quality, 'last_rtp_timestamp', None)
            if rtp is not None:
                _p.note_arrival(rtp)
            # I1 (final review): label the arrival from the DELIVERED
            # stream, not from `last_rtp_timestamp + len(samples)`.
            # last_rtp_timestamp is the last RECEIVED packet's header,
            # stamped before the resequencer runs, and it desynchronizes
            # from delivered samples under loss -- the root cause of the T6
            # origin slips of 2026-08-11 (see resolve_batch_rtp and
            # newest_sample_rtp above).  HfAcquiredBench pairs this label
            # with time.monotonic() and projects the registration onto it,
            # so a loss-driven slip lands straight on the bench's utc.
            newest = newest_sample_rtp(quality)
            if newest is not None:
                arrivals = getattr(self, '_hf_arrivals', None)
                if arrivals is None:  # __new__-bypassed instance
                    self._hf_arrivals = arrivals = {}
                mono = time.monotonic()
                arrivals[_desc] = (newest, mono, _sr)
                # Fix 1: the least-delayed arrival of this channel's
                # counter, fed here on the delivery path as T6's floor is
                # (``_t6_note_arrival``): the judge's 10 s tick would hold
                # one arrival per window and filter nothing.
                floors = getattr(self, '_hf_arrival_floors', None)
                if floors is None:  # __new__-bypassed instance
                    self._hf_arrival_floors = floors = {}
                floor = floors.get(_desc)
                if floor is None:
                    from .counter_arrival_floor import CounterArrivalFloor
                    floors[_desc] = floor = CounterArrivalFloor(_sr)
                try:
                    floor.note(newest, mono)
                except Exception as e:  # noqa: BLE001 — bench feed, never fatal
                    logger.debug(f"T3 arrival floor note failed for {_desc}: {e}")

        try:
            recorder.add_tap(_note_arrival_tap)
        except Exception as e:  # noqa: BLE001
            logger.debug(
                f"T5 fallback tap wiring failed for {description}: {e}")
            return
        fallbacks[description] = (pairing, recorder)

    def _t5_bench_state(self):
        """LbeT5Bench provider: current T5PairingProduct or None.

        Grounding preference (P5 decoupling): the dedicated T6 BPSK
        stream when present (densest arrival cadence), else the best
        archive stream carrying its own per-stream pairing (highest
        sample rate first).  The product's ``source`` field names the
        grounding stream so sigma accounting stays honest.  Result:
        lb1421_enabled=true alone — with the T6 stream disabled — is
        sufficient to light the T5 bench.
        """
        probe = getattr(self, '_lb1421_probe', None)
        if probe is None:
            return None
        reading = probe.get_latest()
        if reading is None:
            return None
        # Preferred grounding: the dedicated T6 stream.
        pairing = getattr(self, '_t5_pairing', None)
        ci = getattr(self, '_t6_channel_info', None)
        if pairing is not None and ci is not None:
            gps_time, rtp_snap = read_anchor_pair(ci) or (None, None)
            if gps_time is not None and rtp_snap is not None:
                cal = getattr(self, '_t6_calibrator', None)
                sr = getattr(cal, 'sample_rate', None) if cal is not None else None
                if not sr:
                    sr = getattr(ci, 'sample_rate', None)
                if sr:
                    product = pairing.compute(
                        reading, gps_time, rtp_snap, int(sr))
                    if product is not None:
                        self._note_t5_grounding(product.source)
                        return product
        return self._t5_bench_state_fallback(reading)

    def _t5_bench_state_fallback(self, reading):
        """T5 pairing grounded by the best available archive stream.

        Candidate streams need a fresh arrival, a listener-refreshed
        (gps_time, rtp_timesnap) ChannelInfo and a sample rate; the
        densest substrate (highest sample rate) is tried first, name
        order breaking ties for determinism.
        """
        fallbacks = getattr(self, '_t5_fallback_pairings', None)
        if not fallbacks:
            return None
        candidates = []
        for desc, (pairing, recorder) in list(fallbacks.items()):
            if pairing.latest_arrival is None:
                continue
            ci = getattr(recorder, 'channel_info', None)
            if ci is None:
                continue
            gps_time, rtp_snap = read_anchor_pair(ci) or (None, None)
            if gps_time is None or rtp_snap is None:
                continue
            cfg = getattr(recorder, 'config', None)
            sr = getattr(cfg, 'sample_rate', None) if cfg is not None else None
            if not sr:
                sr = getattr(ci, 'sample_rate', None)
            if not sr:
                continue
            candidates.append((int(sr), desc, pairing, gps_time, rtp_snap))
        candidates.sort(key=lambda c: (-c[0], c[1]))
        for sr, desc, pairing, gps_time, rtp_snap in candidates:
            product = pairing.compute(reading, gps_time, rtp_snap, sr)
            if product is not None:
                self._note_t5_grounding(product.source)
                return product
        return None

    def _note_t5_grounding(self, source: str) -> None:
        """Log once per grounding-source change (T5 bench pedigree)."""
        if source != getattr(self, '_t5_grounding_source', None):
            self._t5_grounding_source = source
            logger.info(f"T5 bench pairing grounded by {source}")

    def _compute_rtp_to_utc_offset_ns(self) -> Optional[int]:
        """Pattern B: the offset that bridges ka9q's host-clock-derived
        ``rtp_to_wallclock`` to the hf-timestd-native anchor.

        For any RTP timestamp ``r``::

            rtp_to_wallclock(r, channel) + offset_ns/1e9 == utc_ns_at_rtp(r, anchor)/1e9

        The two sides are equal because the rate component is identical
        (both ride the GPSDO-disciplined sample rate); only the *anchor*
        differs, and that difference is constant across RTP samples,
        equal to::

            offset_ns = anchor.anchor_utc_ns − rtp_to_wallclock(anchor.anchor_rtp) × 1e9

        Recomputed every status write because radiod's anchor refreshes
        on its own cadence (sub-second under the v3.16 STATUS listener,
        otherwise frozen at SSRC discovery).  Returns None when the
        native anchor isn't captured yet or rtp_to_wallclock fails.
        """
        if (self._t6_native_anchor is None
                or self._t6_channel_info is None):
            return None
        try:
            from ka9q.rtp_recorder import rtp_to_utc
            wall = rtp_to_utc(
                int(self._t6_native_anchor.anchor_rtp) & 0xFFFFFFFF,
                self._t6_channel_info,
            )
        except Exception:
            return None
        if wall is None:
            return None
        return int(self._t6_native_anchor.anchor_utc_ns - int(wall * 1e9))

    def _t6_check_stale_lock(self) -> None:
        """Re-validate the LOCK against GPS; drop it if it is stale.

        Step-recovery guards each CANDIDATE (see t6_stale_lock for why
        that is right and must stay).  Nothing guarded the lock, so on
        AC0G-B4 2026-08-25 a 225,754,278 ns lock stood against T5's
        ~149,000,000 ns for hours while the station ran 26 ms wrong on a
        coarse fallback anchor.

        Escapes only on a contradiction too large to be T5 noise and too
        small to be the ±0.5 s sidelobe, sustained past the dwell.  The
        action is exactly step-recovery's accept: drop the lock and the
        disambiguation so the next cycle re-references against the
        timing-tier hierarchy.
        """
        if getattr(self, '_t6_last_chain_delay_ns', None) is None:
            return
        clock = getattr(self, '_t6_stale_lock_clock', None) or time.monotonic
        now = float(clock())
        last = getattr(self, '_t6_stale_lock_last_eval', None)
        if (last is not None
                and (now - last) < self.T6_STALE_LOCK_EVAL_PERIOD_S):
            return
        self._t6_stale_lock_last_eval = now
        watch = getattr(self, '_t6_stale_lock_watch', None)
        if watch is None:
            from hf_timestd.core.t6_stale_lock import StaleLockWatch
            watch = self._t6_stale_lock_watch = StaleLockWatch()
        t5_implied = self._t5_implied_effective_chain_delay()
        delta = None
        if t5_implied is not None:
            delta = wrap_chain_delay_ns(
                int(t5_implied - self._t6_last_chain_delay_ns))
        if not watch.observe(delta, now):
            return
        from hf_timestd.core.t6_stale_lock import STALE_LOCK_DWELL_S
        logger.critical(
            "T6 STALE LOCK ABANDONED: GPS (T5) contradicted the locked "
            "chain_delay %d ns by %+d ns for more than %.0f s — too "
            "large to be T5 noise, too small to be the matched filter's "
            "±0.5 s sidelobe, so the LOCK is the stale one, not the "
            "candidate. Dropping lock and disambiguation; the next cycle "
            "re-references against the timing-tier hierarchy. "
            "(hf-timestd: B4 2026-08-25 held a 76.8 ms contradiction for "
            "hours with no way out.)",
            self._t6_last_chain_delay_ns, int(delta), STALE_LOCK_DWELL_S,
        )
        self._t6_capture_anomaly("stale-lock-abandoned")
        if getattr(self, '_t6_authority', None) is not None:
            self._t6_apply_authority_decision(
                self._t6_authority.on_mf_unlock())
        if getattr(self, '_t6_fine_stage', None) is not None:
            self._t6_fine_stage.reset()
            # reset() alone is not an escape: it keeps the stage's own
            # tracking offset (by design — it runs at every fold-block
            # boundary).  This site has just repudiated the position, so
            # say so, or the stage goes on localising exactly where the
            # abandoned lock put it and re-installs it within one fold
            # block.  See BpskEdgeFineStage.clear_own_offset.
            self._t6_fine_stage.clear_own_offset()
        self._t6_battery_forget_run("stale lock abandoned")
        self._t6_last_chain_delay_ns = None
        self._t6_disambiguation_ns = 0
        self._t6_wrap_rejections = 0
        self._t6_recent_raw.clear()

    def _t5_implied_effective_chain_delay(self) -> Optional[float]:
        """Return T5-derived effective chain_delay (ns) for the current
        matched-filter edge, or None if T5 is unavailable.

        Used by step-recovery's sanity check: when a 60-rejection
        cluster looks like a new physical operating point, this helper
        computes what the chain_delay *would* be if we disambiguated
        the new lock against GPS truth right now.  If that value
        differs from the existing locked chain_delay by more than a
        few ms, the "step" is almost certainly phantom (packet-loss
        zero-fill, MF sidelobe at ±0.5 s) and step-recovery should
        refuse to clear the lock.

        Does NOT modify any state.  Returns None on any of:
          - T5 probe not attached
          - No fresh / valid NMEA reading
          - Calibrator has no recent edge
          - rtp_to_wallclock returns None
          - Host-clock anchor and NMEA disagree by more than ±0.5 s
            (pairing too ambiguous to trust)
        """
        # Defensive: some unit tests bypass __init__ via __new__, so
        # _lb1421_probe may not be defined.  Treat absence as "not wired".
        probe = getattr(self, '_lb1421_probe', None)
        if probe is None:
            return None
        reading = probe.get_latest()
        if reading is None:
            return None
        last_edge_rtp = getattr(self._t6_calibrator, '_last_edge_rtp', None)
        if last_edge_rtp is None or self._t6_channel_info is None:
            return None
        try:
            self._t6_channel_info.chain_delay_correction_ns = None
            from ka9q.rtp_recorder import rtp_to_utc
            raw_wall_time_sec = rtp_to_utc(
                last_edge_rtp, self._t6_channel_info
            )
            if raw_wall_time_sec is None:
                return None
            # Same integer-second alignment as the production T5
            # disambig site — see ``_t6_disambiguate_via_t5_lb1421``
            # for the rationale.  The sanity check here uses only the
            # sub-second residual, which is the physical chain_delay.
            delta_sec = raw_wall_time_sec - reading.pps_utc_sec
            integer_offset = int(round(delta_sec))
            effective_pps_utc_sec = (
                int(reading.pps_utc_sec) + integer_offset
            )
            residual_sec = raw_wall_time_sec - effective_pps_utc_sec
            if abs(residual_sec) > 0.5:
                return None
            return residual_sec * 1e9
        except Exception:
            return None

    # A fine-stage edge is the last edge of the fold block that just
    # completed, so it is at most ~1 s behind the batch that closed the
    # block.  An edge further than this from the paired arrival means
    # the stream or the RTP counter moved under us — refuse the NMEA
    # pairing rather than name a second by extrapolation.
    T6_NAMING_MAX_EDGE_AGE_SEC = 60.0

    def _t6_name_second_via_nmea(self, edge_rtp: int) -> Optional[float]:
        """NMEA-derived UTC of a fine-stage edge, or None.

        Mirrors the epoch pairing of
        :meth:`_t6_disambiguate_via_t5_lb1421` /
        :meth:`_compute_lb1421_residual_ns`: the LB-1421 reading carries
        its own capture epoch (``host_monotonic_at_read``, and a
        ``valid_fix`` that is only True when gpsdo-monitor's published
        NMEA second and the host clock agree at the integer-second
        level), and ``T5RtpPairing`` carries the RTP counter observed at
        a known monotonic instant.  Between them the edge's UTC follows
        from counter arithmetic:

            arrival_wall = now_wall − (now_mono − arrival_mono)
            edge_utc     = arrival_wall + (edge_rtp − arrival_rtp)/SR

        The integer-second AUTHORITY is NMEA's ``pps_utc_sec``; the host
        clock only indexes *which* second, the sanctioned sub-second
        indexing role documented in ``_t6_disambiguate_via_t5_lb1421``
        and ``t5_rtp_pairing``.  Critically, ``rtp_to_wallclock`` — the
        radiod GPS-pair estimate whose >0.5 s excursions are exactly
        what the inversion exists to bypass — is not consulted at all.

        Returns the (fractional) UTC of the edge; the caller rounds.
        """
        from .t5_rtp_pairing import T5RtpPairing
        from .offset_judge import _rtp_delta_signed

        # NAMING, so a device that only names a second qualifies — see
        # `_t6_naming_probe`.  `_t5_pairing` is built unconditionally in
        # __init__, so it is available even where T5 is not.
        why = self._t6_naming_why_list()
        probe = self._t6_naming_probe()
        pairing = getattr(self, '_t5_pairing', None)
        if probe is None or pairing is None:
            why.append("nmea: no %s" % (
                "naming device" if probe is None else "T5 pairing"))
            return None
        reading = probe.get_latest()
        if reading is None:
            why.append("nmea: no current reading")
            return None
        arrival = pairing.latest_arrival
        if arrival is None:
            why.append("nmea: no T6-stream arrival yet")
            return None
        sr = self._t6_sample_rate()
        if not sr:
            why.append("nmea: no T6 sample rate")
            return None
        arrival_rtp, arrival_mono = arrival
        age = pairing.now_mono() - arrival_mono
        if age < 0.0 or age > T5RtpPairing.ARRIVAL_MAX_AGE_S:
            why.append("nmea: last arrival %.2f s old (limit %.1f s)"
                       % (age, T5RtpPairing.ARRIVAL_MAX_AGE_S))
            return None
        arrival_wall = pairing.now_wall() - age
        # NMEA attestation window — same guard T5RtpPairing.compute uses.
        # Outside it, host and GPS truth disagree beyond what the reading
        # attests and the pairing would be poisoned.
        nmea_delay = arrival_wall - float(reading.pps_utc_sec)
        if not (T5RtpPairing.NMEA_DELAY_MIN_S
                <= nmea_delay
                <= T5RtpPairing.NMEA_DELAY_MAX_S):
            why.append("nmea: arrival %.3f s after the reading's second "
                       "(window %.2f..%.2f s)" % (
                           nmea_delay, T5RtpPairing.NMEA_DELAY_MIN_S,
                           T5RtpPairing.NMEA_DELAY_MAX_S))
            return None
        delta_s = _rtp_delta_signed(
            int(edge_rtp) & 0xFFFFFFFF, int(arrival_rtp)) / float(sr)
        if abs(delta_s) > self.T6_NAMING_MAX_EDGE_AGE_SEC:
            why.append("nmea: edge %+.1f s from the last arrival" % delta_s)
            return None
        return arrival_wall + delta_s

    def _t6_sample_rate(self) -> Optional[int]:
        """T6 channel sample rate from whichever T6 object is wired."""
        for obj in (getattr(self, '_t6_fine_stage', None),
                    getattr(self, '_t6_calibrator', None)):
            sr = getattr(obj, 'sample_rate', None)
            try:
                sr = int(sr)
            except (TypeError, ValueError):
                continue
            if sr > 0:
                return sr
        return None

    def _t6_naming_why_list(self) -> list:
        """This naming attempt's refusal reasons (reset per attempt)."""
        why = getattr(self, '_t6_naming_why', None)
        if why is None:
            why = self._t6_naming_why = []
        return why

    def _t6_name_integer_second(self, edge_rtp: int) -> Optional[int]:
        """Name the edge's second, and report a naming outage.

        The cascade below returns None quietly, and the authority then
        reads only ``naming_unavailable``.  On B4 2026-11-03 that came
        2-3 s after a 10-minute mark, 15 times in 7 h, each costing T6
        the authority for about 1.5 minutes, with nothing to say which
        source refused.  Log once when naming fails, with every
        branch's reason, and once when it names again.
        """
        self._t6_naming_why = []
        named = self._t6_name_integer_second_cascade(edge_rtp)
        refused = getattr(self, '_t6_naming_refused_blocks', 0)
        if named is None:
            if refused == 0:
                logger.warning(
                    "T6 naming: could not name the edge's UTC second "
                    "(rtp %d) -- %s.  Logged once; the recovery is "
                    "logged too.", int(edge_rtp) & 0xFFFFFFFF,
                    "; ".join(self._t6_naming_why) or "no reason recorded")
            self._t6_naming_refused_blocks = refused + 1
        elif refused:
            logger.warning(
                "T6 naming: named the second again via %s after %d "
                "refused block(s).", getattr(self, '_t6_naming_source',
                                             None), refused)
            self._t6_naming_refused_blocks = 0
        return named

    def _t6_name_integer_second_cascade(
            self, edge_rtp: int) -> Optional[int]:
        """Name the integer UTC second of a fine-stage edge (spec §2).

        The coarse cascade (T5 NMEA or a second-namer first, then a
        qualified T4, then the radiod-pair wall estimate as the last
        resort) only NAMES the second — it needs ±0.5 s accuracy
        and its noise cannot enter the sub-second value.  Residual
        beyond ±0.4 s (margin inside the cell) → None (invariant 3).

        The NMEA branch derives the second from the LB-1421 reading and
        the RTP-substrate arrival pairing, NOT from
        ``rtp_to_wallclock``.  The previous implementation added
        ``round(wall − pps_utc_sec)`` back onto an integer
        ``pps_utc_sec``, which is identically ``round(wall)`` — NMEA
        contributed nothing and a radiod-pair wall error beyond ±0.5 s
        (seen repeatedly in fleet history) named the wrong second with
        no signal at all.  ``wall`` is now only the fallback source, and
        its disagreement with the NMEA-derived second is *reported*
        (spec §6 invariant 5), never used to correct or to veto.
        """
        edge_utc = self._t6_name_second_via_nmea(edge_rtp)
        wall = None
        try:
            from ka9q.rtp_recorder import rtp_to_utc
            wall = rtp_to_utc(
                int(edge_rtp) & 0xFFFFFFFF, self._t6_channel_info)
        except Exception:
            wall = None

        if edge_utc is not None:
            # Same probe `_t6_name_second_via_nmea` just used; re-read
            # rather than plumb it through, and treat a race as no naming.
            _probe = self._t6_naming_probe()
            reading = _probe.get_latest() if _probe is not None else None
            if reading is None:
                # Raced with a probe expiry between the two reads.
                self._t6_naming_why.append("nmea: reading expired")
                edge_utc = None
            else:
                # NMEA holds the integer-second authority; the host
                # clock only says which second (see helper docstring).
                named = (int(reading.pps_utc_sec)
                         + int(round(edge_utc - reading.pps_utc_sec)))
                if abs(edge_utc - named) > 0.4:
                    self._t6_naming_why.append(
                        "nmea: edge %.3f s from an integer" % abs(
                            edge_utc - named))
                    return None
                self._t6_report_naming_vs_radiod_pair(wall, edge_utc)
                self._t6_naming_source = 'nmea'
                return self._t6_reconcile_naming(named, edge_rtp)

        # A qualified T4 next, ahead of radiod's pair (mjh, 2026-11-01:
        # the host clock may name the second at startup).  AC0G-ND's
        # LBE-Mini publishes no PPS second, so ND named from the pair
        # alone, and after the 2026-10-27 RX888 stall the pair came up
        # 0.3-0.5 s off: past 0.4 s naming gave up, and past ~0.58 s it
        # would round to the WRONG second with no signal.  Same gates
        # and pairing as the T4 placement (t4_reference.py); T5, when it
        # reads, keeps the first word.
        _via_t4 = getattr(self, '_t6_edge_utc_via_t4', None)
        if _via_t4 is not None:
            t4_utc, t4_info = _via_t4(edge_rtp)
            self._t6_naming_t4_refusal = (t4_info or {}).get('refused')
            if t4_utc is None:
                self._t6_naming_why.append(
                    "T4: %s" % (self._t6_naming_t4_refusal or "no reading"))
            else:
                named = int(round(t4_utc))
                if abs(t4_utc - named) > 0.4:
                    self._t6_naming_why.append(
                        "T4: edge %.3f s from an integer" % abs(
                            t4_utc - named))
                    return None
                self._t6_report_naming_t4_vs_radiod_pair(wall, t4_utc, named)
                self._t6_naming_source = 'T4'
                return self._t6_reconcile_naming(named, edge_rtp)

        if wall is None:
            self._t6_naming_why.append("radiod pair: no estimate")
            return None
        named = int(round(wall))
        if abs(wall - named) > 0.4:
            self._t6_naming_why.append(
                "radiod pair: edge %.3f s from an integer" % abs(
                    wall - named))
            return None
        self._t6_naming_source = 'radiod_pair'
        return self._t6_reconcile_naming(named, edge_rtp)

    #: T4 and radiod's pair may differ by the arrival's transport latency
    #: (tens of ms) and the pair's own non-atomicity.  Past the chain
    #: delay's physical bound the pair alone would already put T6's edge
    #: somewhere impossible, so that is where a disagreement becomes news.
    T6_NAMING_T4_DISAGREE_S = 0.25

    def _t6_report_naming_t4_vs_radiod_pair(
        self, wall: Optional[float], t4_utc: float, named: int
    ) -> None:
        """Report T4-versus-pair disagreement; never correct, never veto.

        The NMEA counterpart (``_t6_report_naming_vs_radiod_pair``)
        throttles per period.  This one logs per EPISODE instead: once
        when the two part by more than ``T6_NAMING_T4_DISAGREE_S``, once
        when they agree again.  The namer runs once per fold block, and
        on ND the pair stayed off for 4.5 days.
        """
        if wall is None:
            return
        delta = wall - t4_utc
        self._t6_naming_vs_radiod_pair_s = delta
        apart = abs(delta) > self.T6_NAMING_T4_DISAGREE_S
        was_apart = getattr(self, '_t6_naming_t4_apart', False)
        if apart and not was_apart:
            logger.warning(
                "T6 naming: radiod-pair wall estimate disagrees with T4 by "
                "%+.3f s (> %.2f s) -- radiod's RTP->UTC tie is off.  "
                "Naming %d from T4; the pair alone would have %s.  "
                "Reported only, no correction applied.  Logged once; the "
                "end is logged too.", delta, self.T6_NAMING_T4_DISAGREE_S,
                named,
                ("refused to name it" if abs(wall - round(wall)) > 0.4
                 else f"named {int(round(wall))}, the WRONG second"
                 if int(round(wall)) != named
                 else "named the same second"))
        elif was_apart and not apart:
            logger.warning(
                "T6 naming: radiod-pair wall estimate agrees again with "
                "T4 (%+.3f s).", delta)
        self._t6_naming_t4_apart = apart

    def _t6_reconcile_naming(self, named: int, edge_rtp: int) -> int:
        """Remove a whole-second slip from the integer-second naming.

        The rounding above cannot detect its own off-by-one: when it tips,
        ``named`` moves with it and ``abs(edge_utc - named)`` is small
        again.  The RTP counter can — it is GPSDO-disciplined and
        continuous, so the previous anchor carried forward by ΔRTP/f_s
        predicts where this edge must fall, and that prediction does not
        move with the answer.

        Measured on AC0G-B4: three whole-second excursions across 2,176
        consecutive anchor pairs, two of them under the legacy convention.
        Each lasted one anchor (~30 s) and self-corrected, so it was
        invisible unless something sampled inside the window.
        """
        try:
            from .t6_naming_continuity import reconcile_named_second
            fixed, slip = reconcile_named_second(
                named, edge_rtp, getattr(self, '_t6_native_anchor', None),
                self._t6_sample_rate(),
            )
        except Exception:  # noqa: BLE001 — a guard must not break naming
            return named
        if slip:
            self._t6_naming_slips = getattr(self, '_t6_naming_slips', 0) + 1
            logger.warning(
                "T6 naming slip CORRECTED: the integer second was named "
                "%+d s from where the RTP counter puts this edge (%d -> "
                "%d). The counter is GPSDO-disciplined and continuous, so "
                "the naming is the error, not the ruler. Slips this run: "
                "%d.", slip, named, fixed, self._t6_naming_slips,
            )
        return fixed

    # Throttle for the cross-tier naming disagreement report.
    T6_NAMING_DISAGREE_LOG_PERIOD_SEC = 300.0

    def _t6_report_naming_vs_radiod_pair(
        self, wall: Optional[float], edge_utc: float
    ) -> None:
        """Spec §6 invariant 5: T6-vs-radiod-pair disagreement is
        REPORTED, never corrective.  A radiod-pair wall estimate more
        than half a second from the NMEA-derived edge UTC would have
        named the wrong second under the old rounding — say so, loudly
        but throttled, and carry on with the NMEA answer."""
        if wall is None:
            return
        delta = wall - edge_utc
        self._t6_naming_vs_radiod_pair_s = delta
        if abs(delta) <= 0.5:
            return
        now = time.monotonic()
        last = getattr(self, '_t6_naming_disagree_log_wall', None)
        if (last is not None
                and now - last < self.T6_NAMING_DISAGREE_LOG_PERIOD_SEC):
            return
        self._t6_naming_disagree_log_wall = now
        logger.warning(
            "T6 naming: radiod-pair wall estimate disagrees with the "
            "NMEA-derived edge UTC by %+.3f s (> 0.5 s) — the radiod "
            "GPS pair would have named the WRONG integer second. "
            "Naming from NMEA (T5) as designed; reported only, no "
            "correction applied (spec §6 invariant 5).",
            delta,
        )

    # Throttle for the derived-residual diagnostic.
    T6_RESIDUAL_REPORT_PERIOD_SEC = 300.0

    @staticmethod
    def _t6_resolve_chain_delay_ns(
        residual_sec: float, chain_delay_calib_s: float
    ) -> tuple[int, int]:
        """Return ``(asserted_ns, reported_residual_ns)``.

        Stage 1 of ``docs/design/T6_ORIGIN_ASSERTION_DESIGN.md`` §5: the
        chain delay is ASSERTED from configuration and never derived
        from radiod's advertised wall clock.  Deriving it made the
        correction to radiod's RTP→UTC mapping a function of that same
        mapping, and re-deriving it at every authority UNLOCK (58 in one
        night on AC0G-B4) produced a different origin each time.

        The derived residual is returned alongside for REPORTING only.
        """
        return (int(round(chain_delay_calib_s * 1e9)),
                int(round(residual_sec * 1e9)))

    def _t6_ref_tracker(self):
        """The learned-reference gate, or None when it is switched off.

        OPT-IN, default off: this changes which locks T6 accepts, so it
        must not alter a deployed station's behaviour until a config bump
        explicitly asks for it.

        Why it exists: the Layer B guard below bounds |chain_delay| at
        ±250 ms, which is WIDER than the first sidelobe cluster it cites
        (200 ms), so it cannot reject that one.  Measured on B4 2026-08-28,
        1572 locks landed in 27 clusters spanning +53..+993 ms and lock
        quality did not discriminate between them.  A learned per-station
        reference does: B4's true chain delay is ~15-16 ms, and everything
        else is a phantom.

        ⛔ The reference is never a shipped constant — it is a property of one
        installation's cable, hardware revision and channel filter, so the
        fingerprint below drops the latch whenever the channel config moves.
        """
        if not self._t6_config.get('reference_gate_enabled', False):
            return None
        fingerprint = "{}/{}/{}".format(
            self._t6_config.get('sample_rate'),
            self._t6_config.get('low_edge_hz'),
            self._t6_config.get('high_edge_hz'),
        )
        tracker = getattr(self, '_t6_ref_tracker_obj', None)
        if tracker is None:
            from hf_timestd.core.t6_reference_resolver import T6ReferenceTracker
            tracker = T6ReferenceTracker(
                tolerance_ns=int(self._t6_config.get(
                    'reference_tolerance_ns', 5_000_000)),
                min_attestations=int(self._t6_config.get(
                    'reference_min_attestations', 20)),
                config_fingerprint=fingerprint,
            )
            self._t6_ref_tracker_obj = tracker
            logger.info(
                "T6 reference gate ENABLED: tolerance ±%.3f ms, "
                "min_attestations %d, config %s",
                tracker.tolerance_ns / 1e6, tracker.min_attestations,
                fingerprint,
            )
        elif tracker.set_config_fingerprint(fingerprint):
            logger.warning(
                "T6 reference gate: channel config changed to %s — latched "
                "reference DROPPED (chain delay moves with the filter's "
                "group delay); relearning from scratch",
                fingerprint,
            )
        return tracker

    def _t6_reference_gate_rejects(self, reported_residual_ns: int) -> bool:
        """Feed the NMEA-attested residual to the tracker, then gate on it.

        ``reported_residual_ns`` is radiod wall-clock minus the NMEA integer
        second, i.e. attested by the LB-1421 GPSDO — independent of T6's own
        estimator, which is what makes it usable as a reference.  Observe
        BEFORE gating so the tracker learns from the full attested
        population rather than only from what it already agrees with; the
        modular centre plus the support requirement carry the robustness.

        Returns True when the caller should refuse this lock.
        """
        tracker = self._t6_ref_tracker()
        if tracker is None:
            return False
        tracker.observe(attested_ns=reported_residual_ns)
        if tracker.reference_ns is None:
            return False          # still learning — never refuse on no reference
        outcome = tracker.gate(candidate_ns=reported_residual_ns)
        if outcome.accepted:
            return False
        logger.warning(
            "T6 reference gate REFUSED chain_delay %+.3f ms: %+.3f ms from "
            "the learned reference %+.3f ms (tolerance ±%.3f ms). Holding "
            "last-good and falling back to T4 — this is the phantom the "
            "±250 ms plausibility bound admits.",
            reported_residual_ns / 1e6, (outcome.delta_ns or 0) / 1e6,
            tracker.reference_ns / 1e6, tracker.tolerance_ns / 1e6,
        )
        return True

    def _t6_report_derived_residual(
        self, feed: str, reported_ns: int, asserted_ns: int
    ) -> None:
        """Spec §6 invariant 5 pattern: report, never correct.

        The derived residual is the diagnostic that produced
        T6_ORIGIN_ASSERTION_DESIGN.  It keeps being measured and
        surfaced; it simply stops steering the anchor.
        """
        self._t6_derived_residual_ns = reported_ns
        now = time.monotonic()
        last = getattr(self, '_t6_residual_report_wall', None)
        if (last is not None
                and now - last < self.T6_RESIDUAL_REPORT_PERIOD_SEC):
            return
        self._t6_residual_report_wall = now
        logger.warning(
            "T6 %s: derived residual %+.3f ms (radiod wall-clock minus "
            "NMEA integer second) — REPORTED ONLY, not corrective; "
            "chain_delay asserted as %+.3f ms from chain_delay_calib_s "
            "(T6_ORIGIN_ASSERTION_DESIGN §5)",
            feed, reported_ns / 1e6, asserted_ns / 1e6,
        )

    def _t6_dissent_sigma_floor_ns(self):
        """The sigma floor the witnesses currently impose, or None.

        hf-timestd#29's actuator.  The shadow channel has been right and
        ignored for days at a time because ``cross_bench_conflict`` gates
        tier ADVANCEMENT and T6 is already top tier.  This is the other
        direction: when independent witnesses AGREE WITH EACH OTHER that
        the adopted bench is wrong, chrony is told how wrong, in the one
        field it actually weighs.

        Widening precision is deliberately weaker than withdrawal — it
        lets chrony demote HPPS on the evidence rather than taking the
        feed dark, and going dark is us doing chrony's job badly
        (t6_holdover).
        """
        judge = getattr(self, '_offset_judge', None)
        d = getattr(judge, '_dissent', None) if judge is not None else None
        if d is None:
            return None
        try:
            return float(d.sigma_floor_ns)
        except (TypeError, ValueError):
            return None

    def _t6_capture_anomaly(self, reason: str) -> None:
        """Dump the pre-trigger T6 IQ window, budget permitting.

        A ledger row is the matched filter's OUTPUT; raw samples are the
        only way to re-run the filter on an event where it may have been
        wrong.  Rate limiting lives inside ``AnomalyCapture`` and is not
        optional — the 2026-08-25 livelock re-entered its failure branch
        at ~1 Hz for hours.
        """
        cap = getattr(self, '_t6_anomaly', None)
        if cap is None:
            return
        try:
            cap.trigger(reason)
        except Exception:  # noqa: BLE001 — diagnostics never break capture
            pass

    def _t6_start_slip_detector(self, pilot, t6_cfg) -> None:
        """Build the sample-slip detector for the resolved pilot."""
        self._t6_slip = None
        if not t6_cfg.get('sample_slip_enabled', True):
            self._t6_slip_off_reason = 'turned off in config'
            return
        try:
            adc_hz = pilot.adc_hz or next(
                (r for r in FLEET_ADC_RATES_HZ
                 if nyquist_alias_hz(pilot.tx_hz, r) == pilot.frequency_hz), None)
            if adc_hz is None:
                self._t6_slip_off_reason = 'ADC rate unknown'
            else:
                self._t6_slip = SampleSlipDetector(
                    int(t6_cfg.get('sample_rate', 96_000)),
                    pilot.frequency_hz, adc_hz)
        except Exception as exc:  # noqa: BLE001 -- never costs T6 its start
            self._t6_slip_off_reason = f'failed to start: {exc}'
        if self._t6_slip is None:
            logger.warning("T6 SAMPLE SLIP: NOT WATCHING (%s)",
                           self._t6_slip_off_reason)

    def _t6_watch_slips(self, samples, quality) -> None:
        """Run the slip detector; log and record what it finds.

        A detector that fails is dropped and says so: "no slips" may only
        ever be read from one that is watching.
        """
        det = getattr(self, '_t6_slip', None)
        if det is None:
            return
        try:
            events = det.process(samples, resolve_batch_rtp(quality))
            why = det.not_watching_reason
        except Exception as exc:  # noqa: BLE001 -- never breaks the sample path
            self._t6_slip = None
            self._t6_slip_off_reason = f'failed: {exc}'
            logger.exception("T6 SAMPLE SLIP: NOT WATCHING, the detector failed")
            return
        if why != self._t6_slip_said:
            now = time.monotonic()
            if why is None or now - getattr(self, '_t6_slip_said_at', -1e9) > 60.0:
                self._t6_slip_said, self._t6_slip_said_at = why, now
                if why is None:
                    logger.info("T6 SAMPLE SLIP: watching (pilot phase noise "
                                "%.2f deg, alarm at %.1f deg)",
                                det.snapshot()['noise_deg'], det.threshold_deg)
                else:
                    logger.warning("T6 SAMPLE SLIP: NOT WATCHING (%s)", why)
        for ev in events:
            quiet = ev['kind'] == 'disturbance'     # nothing was lost
            (logger.warning if ev.get('withdrawn') else
             logger.info if quiet else logger.critical)(describe_slip(ev))
            record_slip(ev)
            if ev['kind'] != 'count' and not quiet:
                self._t6_capture_anomaly(f"sample-{ev['kind']}")

    def _t6_slip_status(self) -> dict:
        det = getattr(self, '_t6_slip', None)
        if det is None:
            return {'watching': False, 'not_watching_reason':
                    getattr(self, '_t6_slip_off_reason', 'not started')}
        return det.snapshot()

    def _t6_observe_channel_epochs(self, mono_now=None) -> None:
        """Feed one (GPS_TIME, RTP_TIMESNAP) pair per channel to the
        least-late epoch estimators (see ``cross_channel_rtp``).

        Throttled to ~1 Hz.  The offset being estimated is CONSTANT within
        a radiod session — both counters come off the same ADC clock — so
        this only ever sharpens, and the minimum converges within minutes
        despite ms-class pair noise.  Cheap enough for the sample path:
        two attribute reads and a comparison.
        """
        now = time.monotonic() if mono_now is None else float(mono_now)
        last = getattr(self, '_t6_epoch_last_obs', None)
        if last is not None and (now - last) < 1.0:
            return
        self._t6_epoch_last_obs = now
        from .cross_channel_rtp import ChannelEpoch, PairObservation

        def _obs(ci):
            try:
                gps, snap = read_anchor_pair(ci)
                sr = int(getattr(ci, 'sample_rate', None))
            except (TypeError, ValueError):
                return None
            if not sr or not gps or not snap:
                return None
            return PairObservation(gps_time_ns=gps, rtp_timesnap=snap,
                                   sample_rate_hz=sr)

        o6 = _obs(getattr(self, '_t6_channel_info', None))
        if o6 is not None:
            if getattr(self, '_t6_epoch', None) is None:
                self._t6_epoch = ChannelEpoch()
            self._t6_epoch.observe(o6)

        # Any metrology channel will do: B4 measured the six 24 kHz
        # channels sharing ONE counter space to 1.937 ms, which is the
        # pair non-atomicity rather than an origin difference.
        for rec in (getattr(self, 'recorders', {}) or {}).values():
            ci = getattr(rec, 'channel_info', None)
            op = _obs(ci)
            if op is None or op.sample_rate_hz == getattr(
                    o6, 'sample_rate_hz', None):
                continue
            if getattr(self, '_peer_epoch', None) is None:
                self._peer_epoch = ChannelEpoch()
                self._peer_rate_hz = op.sample_rate_hz
            if op.sample_rate_hz == self._peer_rate_hz:
                self._peer_epoch.observe(op)
            break

    def _t6_peer_rtp(self, anchor):
        """The anchor's instant in the metrology channels' counter space.

        Returns ``(peer_rtp, peer_rate_hz)`` or ``(None, None)``.  Without
        this a reader holding the ledger and the metrology IQ cannot
        connect them: the T6 channel's 96 kHz space does not relate to the
        24 kHz channels by scaling (B4: 362,095,021 samples ≈ 3772 s).
        """
        e6 = getattr(self, '_t6_epoch', None)
        ep = getattr(self, '_peer_epoch', None)
        rate = getattr(self, '_peer_rate_hz', None)
        if (e6 is None or ep is None or not rate
                or e6.epoch_s is None or ep.epoch_s is None):
            return None, None
        try:
            from .cross_channel_rtp import rtp_in_other_channel
            return rtp_in_other_channel(
                int(anchor.anchor_rtp), e6.epoch_s,
                int(anchor.sample_rate_hz), ep.epoch_s, int(rate),
                float(anchor.anchor_utc_ns) / 1e9,
            ), int(rate)
        except Exception:  # noqa: BLE001 — provenance must not break capture
            return None, None

    def _t6_ledger_append(self, anchor, authority_state=None) -> None:
        """Record a captured native anchor in the durable ledger.

        The anchor tuple is the minimal durable record of T6: with the
        raw components stored separately, any future recalibration of
        the asserted chain-delay terms is pure arithmetic over the
        ledger (see t6_anchor_ledger).  getattr-guarded like the
        chain-delay stores — test harnesses build the recorder via
        ``__new__`` — and the ledger itself never raises.
        """
        ledger = getattr(self, '_t6_anchor_ledger', None)
        if ledger is None:
            return
        from hf_timestd.core.t6_holdover import (
            audited_label_drift as _audited_label_drift)
        auth = getattr(self, '_t6_authority', None)
        cal = getattr(self, '_t6_calibrator', None)
        est = getattr(self, '_t6_last_fine_est', None)
        quality = None
        if est is not None:
            quality = {
                "plateau_amplitude": getattr(est, 'plateau_amplitude', None),
                "fit_rms": getattr(est, 'fit_rms', None),
                "n_seconds_folded": getattr(est, 'n_seconds_folded', None),
                "edge_subsample": getattr(est, 'edge_subsample', None),
                # --- battery evidence (T6_ACCEPTANCE_CRITERIA.md §4) ---
                #
                # ⛔ These are here so the evidence can be TRENDED, not
                # merely thresholded.  The battery publishes only which
                # criterion failed (`t6_suspect_criteria`), so before this
                # the underlying numbers reached no reader at all: they were
                # computed per block and discarded.  That mattered most for
                # split_half, which gained sub-sample resolution on
                # 2026-09-20 precisely so a wandering apex could be watched
                # BEFORE it trips a bound -- the ~270 tier transitions a day
                # on B4 are what it exists to catch, and a pass/fail bit
                # cannot show an apex drifting toward the edge of its budget.
                #
                # Names follow the field's MEANING, not the dataclass: the
                # shape statistic is a residual where low is good, and
                # `peak_prominence` kept its old name only for dataclass
                # contract stability (see FineEdgeEstimate).  A ledger read
                # years from now should not have to know that history.
                "fold_retention": getattr(est, 'fold_retention', None),
                "split_half_delta_samples": getattr(
                    est, 'split_half_delta_samples', None),
                "triangle_residual": getattr(est, 'peak_prominence', None),
                "apex_distance_samples": getattr(
                    est, 'apex_distance_samples', None),
                "transition_width_samples": getattr(
                    est, 'transition_width_samples', None),
            }
        # peer_rtp is WITHHELD pending hf-timestd#37.  It was derived
        # from channel_info.rtp_timesnap, and B4 2026-08-25 shows that
        # counter is NOT the stream's: one WWV_20000 sidecar carries
        # start_rtp_timestamp=2,189,978,643 beside rtp_timesnap=
        # 1,931,544,192 -- 258 M samples (3 h) apart for the same
        # channel at the same moment.  An offline reader holds STREAM
        # rtp, so the mapped value would be unusable, and a wrong number
        # here is worse than an absent one: the whole point of this
        # schema is that a field means what it says.
        peer_rtp, peer_rate = None, None
        ledger.append(
            anchor,
            authority_state=authority_state,
            delay_budget_ns=getattr(auth, 'delay_budget_ns', None),
            filter_group_delay_ns=getattr(auth, 'filter_group_delay_ns', None),
            labeling_convention=getattr(
                self, '_t6_labeling_convention', None),
            peer_rtp=peer_rtp,
            peer_rate_hz=peer_rate,
            quality=quality,
            # An audit that has run and seen no mismatch has MEASURED
            # zero; only an audit that has not run is unknown.  _lbl_drift
            # is created lazily on the first mismatch, so its absence
            # alone cannot distinguish the two -- _lbl_batches can.
            zero_fill=(_zf.snapshot()
                       if (_zf := getattr(self, '_t6_zero_fill', None))
                       else None),
            label_drift_samples=_audited_label_drift(cal),
        )

    def _t6_check_counter_step(self) -> None:
        """Withdraw the T6 anchor the moment the calibrator suspects a step.

        A step in the input counter (samples lost or added) makes the
        anchor label every later sample wrong by the step.  The calibrator
        holds its lock until the step is confirmed, which takes one or two
        60 s folds; the anchor must not be vouched for meanwhile.  Edge-
        triggered: one decision as suspicion rises, so a clean estimate can
        re-acquire while the lock waits for confirmation.

        B4 2026-11-10 01:36Z: a Proxmox snapshot froze the VM, radiod lost
        ~116 ms of samples with no USB error, and T6 published the stale
        anchor for ~110 s — AUTHORITATIVE, then coasting DEGRADED.
        """
        cal = getattr(self, '_t6_calibrator', None)
        authority = getattr(self, '_t6_authority', None)
        if cal is None or authority is None:
            return
        suspected = getattr(cal, 'step_suspected', False) is True
        was = getattr(self, '_t6_step_suspected', False)
        self._t6_step_suspected = suspected
        if suspected and not was:
            logger.critical(
                "T6 COUNTER STEP SUSPECTED: the pilot edge has left the lock "
                "in force, so the input counter moved (samples lost or "
                "added).  Withdrawing the T6 anchor now; the T5/T4 cascade "
                "carries the station until the fold confirms the step and "
                "T6 re-acquires.  Look for a radiod STEPPED line or a VM "
                "pause near this time.")
            self._t6_apply_authority_decision(authority.on_counter_step())

    #: After a counter change, an offset larger than this comes from an
    #: anchor still in the old counter.  The offset is radiod's clock error,
    #: milliseconds in service; the two counters differ by the old one's age.
    T6_OLD_COUNTER_OFFSET_NS = 30_000_000_000

    def _t6_check_radiod_counter(self) -> None:
        """Withdraw the T6 anchor when radiod starts a new RTP counter.

        The anchor maps the OLD counter to UTC, so paired with the new
        counter it gives an offset wrong by hours.  B2 2026-12-28: B1's
        radiod restarted at 03:28:54Z, T6's samples stopped, and 6 s later
        the status writer published -20,721 s as an AUTHORITATIVE T6 offset;
        two recorders labelled their slots 5 h 45 min early.

        ``_t6_check_counter_step`` cannot catch that: it runs on samples and
        there were none.  So this reads radiod's pair, which the STATUS
        listener refreshes with or without samples, and runs from the status
        writer as well as the sample path.  It only withdraws; the sample
        path drops the old lock (``_t6_drop_lock_on_new_counter``).

        A step of radiod's own clock by more than the 2 s allowance looks
        the same and costs one re-acquisition."""
        from .counter_epoch_tracker import (
            COUNTER_EPOCH_SKEW_ALLOWANCE_S, pair_step_s)
        ci = getattr(self, '_t6_channel_info', None)
        rate = getattr(ci, 'sample_rate', None)
        pair = read_anchor_pair(ci)
        if pair is None or not isinstance(rate, int) or rate <= 0:
            return
        prev = getattr(self, '_t6_last_pair', None)
        self._t6_last_pair = pair
        if prev is not None:
            step_s = pair_step_s(prev, pair, rate)
            if abs(step_s) > COUNTER_EPOCH_SKEW_ALLOWANCE_S:
                self._t6_counter_changed = True
                self._t6_lock_is_old_counter = True
                self._t6_withdraw_old_counter_anchor(
                    "radiod's (GPS_TIME, RTP_TIMESNAP) pair moved %+.3f s "
                    "off its own line" % step_s)
                return
        if getattr(self, '_t6_counter_changed', False):
            # An estimate folded before the change can land after it.
            offset_ns = self._compute_rtp_to_utc_offset_ns()
            if offset_ns is None:
                return
            if abs(offset_ns) > self.T6_OLD_COUNTER_OFFSET_NS:
                self._t6_lock_is_old_counter = True
                self._t6_withdraw_old_counter_anchor(
                    "an anchor captured since puts the offset at %+.3f s"
                    % (offset_ns / 1e9))
            else:
                self._t6_counter_changed = False

    def _t6_withdraw_old_counter_anchor(self, why: str) -> None:
        """Drop the anchor now: no DEGRADED dwell and no coast, which both
        assume the counter the anchor was captured in."""
        if getattr(self, '_t6_native_anchor', None) is None:
            return
        logger.critical(
            "T6 ANCHOR WITHDRAWN: radiod started a new RTP counter (%s).  "
            "The anchor names the old one, so no T6 offset is published "
            "until T6 acquires on the new counter.", why)
        authority = getattr(self, '_t6_authority', None)
        if authority is not None:
            self._t6_apply_authority_decision(authority.on_counter_step())
        # Also an anchor the coarse cascade captured, or one held while the
        # authority was still acquiring.
        self._t6_native_anchor = None

    def _t6_drop_lock_on_new_counter(self) -> None:
        """Sample path only: forget a lock folded on the old counter, so the
        cascade cannot disambiguate an old edge against the new pair."""
        if not getattr(self, '_t6_lock_is_old_counter', False):
            return
        self._t6_lock_is_old_counter = False
        self._t6_forget_lock("radiod started a new RTP counter")
        self._t6_last_locked_wall = time.monotonic()

    def _t6_forget_lock(self, reason: str) -> None:
        """Reset the calibrator, authority, fine stage and disambiguation."""
        self._t6_calibrator.reset()
        if getattr(self, '_t6_authority', None) is not None:
            self._t6_apply_authority_decision(
                self._t6_authority.on_mf_unlock())
        if getattr(self, '_t6_fine_stage', None) is not None:
            self._t6_fine_stage.reset()
            # Repudiate the tracked position too — reset() spares it.
            self._t6_fine_stage.clear_own_offset()
        self._t6_battery_forget_run(reason)
        self._t6_last_chain_delay_ns = None
        # Re-arm.  Leaving this True would re-fire the stuck reset every
        # T6_STUCK_TIMEOUT_SEC for as long as the MF stays unlocked -- a
        # persistent condition logging on a timer.  One reset per lock.
        self._t6_mf_ever_locked = False
        self._t6_disambiguation_ns = 0
        self._t6_wrap_rejections = 0
        self._t6_recent_raw.clear()

    def _t6_apply_authority_decision(self, decision) -> None:
        """Install/invalidate the T6 anchor per the authority decision.
        Every state transition is loud (expose-don't-correct)."""
        from hf_timestd.core.t6_anchor_authority import T6AuthorityState
        prev = decision.previous_state
        if decision.state is not prev:
            # Carry the MEASURED magnitudes, not just the violation
            # names: a bare "fine_coarse" cannot tell a 5.1 ms breach
            # from a 500 ms one, and this transition is what gates the
            # station's highest timing tier.
            _metrics = getattr(
                getattr(self, '_t6_authority', None),
                'last_check_metrics', None,
            ) or {}
            _measured = " ".join(
                # Only the measured magnitudes get 3 decimals; a flag
                # such as fine_coarse_unverified rendered as "=1.000"
                # reads as a measurement it is not.
                (f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}")
                for k, v in sorted(_metrics.items())
            )
            logger.warning(
                "T6 anchor authority: %s → %s%s%s",
                prev.value, decision.state.value,
                (f" (violations: {', '.join(decision.violations)})"
                 if decision.violations else ""),
                (f" [measured: {_measured}]" if _measured else ""),
            )
        self._t6_authority_last_decision = decision
        if (decision.state is not T6AuthorityState.AUTHORITATIVE
                and prev is T6AuthorityState.AUTHORITATIVE):
            # Losing authority is the event whose cause is in the past —
            # exactly what the pre-trigger ring holds.
            self._t6_capture_anomaly(f"authority-{decision.state.value}")
        if decision.state is T6AuthorityState.AUTHORITATIVE:
            self._t6_native_anchor = decision.anchor
            self._t6_ledger_append(
                decision.anchor, authority_state=decision.state.value)
            if decision.state is not prev:
                self._t6_rate_reset("native anchor captured via T6")
            # Log the anchor in the shape scripts/t6_origin_spread.py
            # parses.  Post-inversion THIS is the anchor -- the coarse
            # capture is logged and then superseded seconds later -- so
            # without this the origin-spread tool could only ever see
            # the anchor that stopped being used.  Throttled: the fine
            # stage refreshes per fold block, and every state change is
            # logged regardless.
            _now = time.monotonic()
            _last = getattr(self, '_t6_anchor_log_wall', None)
            if (decision.state is not prev or _last is None
                    or _now - _last >= self.T6_RESIDUAL_REPORT_PERIOD_SEC):
                self._t6_anchor_log_wall = _now
                logger.info(
                    "T6 anchor authority AUTHORITATIVE; %s",
                    format_native_anchor_log(decision.anchor, "T6"),
                )
        elif decision.state is T6AuthorityState.UNLOCKED and prev in (
                T6AuthorityState.AUTHORITATIVE, T6AuthorityState.DEGRADED):
            # Invalidate so the legacy cascade re-captures via T5 —
            # loud fallback, never a silently stale T6 anchor.
            self._t6_native_anchor = None
            # Also reopen the legacy cascade's own gate.  The T5/T4
            # cascade in _t6_on_samples only re-runs disambiguation
            # when _t6_last_chain_delay_ns is None (first-lock branch);
            # an authority-only unlock (e.g. DEGRADED dwell timeout
            # while the MF itself is still locked) leaves that gate
            # closed forever otherwise, and the HPPS/chrony feed goes
            # dead until the fine stage independently re-acquires.
            # Harmless double-set on the stuck-recovery path, which
            # already clears these itself.
            self._t6_last_chain_delay_ns = None
            self._t6_disambiguation_ns = 0
            recent_raw = getattr(self, '_t6_recent_raw', None)
            if recent_raw is not None:
                recent_raw.clear()
        # DEGRADED: hold the last good anchor (GPSDO coasting) — the
        # legacy cascade gate stays closed; coasting must not
        # re-trigger a fresh disambiguation walk.
        # Every decision reaches t6-anchor.json now, not at the next 60 s
        # tick: readers trusted a withdrawn anchor up to 120 s (B4 rows
        # tagged T6 216-352 ms off, CODAR diagnosis 2026-12-10).  The
        # publisher writes at once when the document changed, else nothing.
        self._publish_t6_anchor()

    # Coast for as long as we can honestly STATE how bad we are.
    #
    # chrony adjudicates, so the feed's obligation is to stay available
    # and carry a truthful sigma -- not to go dark, which is us doing
    # chrony's job badly and which makes hpps-watchdog report a stale feed
    # and tempts a restart of the recorder, destroying the very anchor the coast rests on.  The one
    # thing we must never do is publish a claim we cannot express: the
    # SHM precision field saturates at PRECISION_CEILING, so beyond
    # 2**PRECISION_CEILING seconds the pushed precision would UNDERSTATE
    # the uncertainty.  That, not a timer and not a quality target, is
    # where a coast has to stop.
    #
    # An earlier 5 ms bound was wrong twice over: it ended coasts that
    # were still perfectly honest, and it refused a coarse-cascade
    # anchor (25 ms) outright — which is exactly the case where staying
    # available matters most.
    T6_HOLDOVER_MAX_SIGMA_NS = 2.0 ** PRECISION_CEILING * 1e9  # 62.5 ms


    def _t6_floor_snapshot(self):
        """(FloorEstimate|None, mono_now, wall_now) — never raises.

        ``mono_now`` and ``wall_now`` are read ADJACENTLY: that pair is
        the CLOCK_MONOTONIC→CLOCK_REALTIME offset, and everything the
        coast publishes is expressed through it.

        ``record=False``: this is not the judge, and folding these
        reads into the floor's fixed-length sigma history would shorten
        the horizon the bench publishes.
        """
        pairing = getattr(self, '_t5_pairing', None)
        tracker = getattr(self, '_t6_arrival_floor', None)
        try:
            mono_now = pairing.now_mono() if pairing is not None else 0.0
            wall_now = time.time()
        except Exception:  # noqa: BLE001 — gate must never die
            return None, 0.0, time.time()
        if tracker is None:
            return None, mono_now, wall_now
        try:
            floor = tracker.estimate(mono_now, record=False)
        except Exception:  # noqa: BLE001
            floor = None
        return floor, mono_now, wall_now

    def _t6_publish_mode(self, floor, mono_now):
        """(mode, sigma_ns, reason) — mode is "live", "holdover" or None.

        Losing carrier lock stops us LEARNING; it does not invalidate
        the anchor.  The anchor is a (rtp, utc) pair and the RTP counter
        is GPSDO-disciplined, so a frozen anchor keeps labelling
        correctly and only our uncertainty about the RATE grows —
        measured on AC0G-B4 at 0.0004 ppm, i.e. 1.44 us/hour.  A
        six-hour storm costs 8.6 us.  Going dark through that throws
        away a good clock, so we coast and say what it is worth.

        ⚠ This is NOT a return to hf-timestd#14.  That coast kept
        deriving fresh chain delays from noise and publishing them, so
        each re-lock landed somewhere new and chrony saw a 203 ms
        standard deviation.  This one admits NO new measurement: the
        anchor is frozen at the last validated edge, the second is
        named from the anchor rather than from an edge detected during
        the outage, and the coast is abandoned outright if the RTP
        counter is re-based underneath it.
        """
        from hf_timestd.core.t6_anchor_authority import T6AuthorityState
        from hf_timestd.core.t6_holdover import (
            audited_label_drift, coast_ruler_intact,
            coast_ruler_intact_by_drift, coast_sigma0_ns, holdover_sigma_ns,
            unmeasured_rate_sigma_ppm,
            may_coast,
        )

        cal = getattr(self, '_t6_calibrator', None)
        costas = getattr(cal, 'costas_locked', None)
        auth = getattr(self, '_t6_authority', None)
        state = getattr(auth, 'state', None)
        # ``costas_locked is None`` means the legacy (non-MF)
        # calibrator, which has no Costas loop — stay permissive.
        healthy = costas is not False and (
            state is None or state is T6AuthorityState.AUTHORITATIVE
        )
        if healthy:
            self._t6_holdover_since = None
            self._t6_holdover_sigma0_ns = None
            self._t6_holdover_floor0_s = None
            self._t6_holdover_drift0 = None
            self._t6_holdover_anchor_id = None
            return "live", None, "ok"

        # The freeze reference is ANCHOR-SCOPED.  Arrival-floor offsets
        # are expressed relative to the anchor and ``_t6_rate_reset``
        # deliberately clears the floor on every recapture, so a
        # reference taken against one anchor says nothing about the
        # next.  Comparing across generations reported every ordinary
        # recapture as an RTP re-base: on B4 overnight 2026-08-17 all 9
        # withdrawals said "the ruler was re-based" when nothing had
        # been, the coast refused, HPPS went dark, and hpps-watchdog
        # asked for 7 recorder restarts -- each restart would recapture the
        # anchor and invalidate the reference again.
        anchor = getattr(self, '_t6_native_anchor', None)
        anchor_id = None if anchor is None else (
            getattr(anchor, 'anchor_rtp', None),
            getattr(anchor, 'anchor_utc_ns', None),
            getattr(anchor, 'captured_via_tier', None),
        )
        if floor is not None and (
                getattr(self, '_t6_holdover_since', None) is None
                or getattr(self, '_t6_holdover_anchor_id', None)
                != anchor_id):
            self._t6_holdover_since = float(mono_now)
            self._t6_holdover_sigma0_ns = coast_sigma0_ns(
                floor.sigma_ns, getattr(anchor, 'captured_via_tier', None)
            )
            self._t6_holdover_floor0_s = float(floor.offset_s)
            self._t6_holdover_drift0 = audited_label_drift(cal)
            self._t6_holdover_anchor_id = anchor_id

        since = getattr(self, '_t6_holdover_since', None)
        sigma0 = getattr(self, '_t6_holdover_sigma0_ns', None)
        floor0 = getattr(self, '_t6_holdover_floor0_s', None)
        rate = getattr(getattr(self, '_t6_rate_est', None), 'current', None)

        elapsed = 0.0 if since is None else max(0.0, float(mono_now) - since)
        # hf-timestd#41: the unmeasured-rate stand-in depends on the
        # A-axis.  Guessing A1 on a free-running TCXO would coast for
        # days on an oscillator drifting milliseconds per hour.
        sigma_ns = holdover_sigma_ns(
            sigma0 or 0.0, getattr(rate, 'sigma_ppm', None), elapsed,
            unmeasured_ppm=unmeasured_rate_sigma_ppm(self._t6_a_level()),
        )
        cause = "authority %s, costas %s" % (
            "unknown" if state is None else state.value,
            "unlocked" if costas is False else "locked",
        )
        # Distinguish "no reference yet" from "the ruler moved".  Both
        # refuse, but only one of them means a radiod restart, and
        # reporting the wrong one sends an operator hunting a phantom
        # (observed on B4 2026-08-17 right after a deploy).
        if floor is None:
            return None, sigma_ns, (
                "no arrival-floor estimate yet — nothing to coast "
                "against (%s)" % cause
            )
        # Counter continuity, measured rather than inferred.  The
        # calibrator audits every batch's declared RTP against
        # (previous declared + previous length); that accumulated
        # discrepancy IS the ruler.  The arrival-floor offset is an
        # arrival-LATENCY estimate and only ever stood in for it --
        # on B4 2026-08-25 it reported a re-base 7.8 s before the
        # audit reported 0 mismatched batches out of 1,620,545.
        # Fall back to the old proxy only when the audit is absent.
        drift0 = getattr(self, '_t6_holdover_drift0', None)
        ruler_ok = coast_ruler_intact_by_drift(
            audited_label_drift(cal), drift0,
            getattr(cal, 'sample_rate', 0) or 0)
        if ruler_ok is None:
            ruler_ok = coast_ruler_intact(floor.offset_s, floor0)
        ok, reason = may_coast(
            anchor_frozen=anchor is not None,
            rtp_continuous=ruler_ok,
            sigma_ns=sigma_ns,
            max_sigma_ns=self.T6_HOLDOVER_MAX_SIGMA_NS,
        )
        if ok:
            # A permitted coast reports WHY it is coasting, not that the
            # preconditions passed ("ok" tells an operator nothing).
            return "holdover", sigma_ns, cause
        # A refused one carries both: the precondition that blocked the
        # coast, and the state that got us here.
        return None, sigma_ns, "%s (%s)" % (reason, cause)

    @staticmethod
    def _wwvb_rtp_advance_report(prev_rtp, prev_len, rtp0):
        """Compare RTP advance between batches against samples delivered.

        Diagnostic for hf-timestd#23.  The WWVB continuity check assumes
        RTP advances one tick per delivered sample::

            expected = anchor_rtp + buf_samples

        On AC0G-B4 the arriving RTP falls short of that by a CONSTANT
        fraction of the batch, at both rates tested -- 1620/3600 = 0.450
        at 24 kHz, 1200/2640 = 0.455 at 12 kHz -- so the mismatch is
        proportional, not a delivery boundary precessing against radiod's
        block (changing the sample rate did not move it).

        One of the two terms must therefore be wrong by a fixed factor.
        Comparing consecutive batches separates the cases: if RTP
        advances by exactly the PREVIOUS batch's length then the RTP
        clock is fine and ``buf_samples`` is being over-counted (e.g.
        duplicated or overlapping buffers); if it advances by ~0.55 of
        it, RTP is not counting delivered samples 1:1 and the check
        needs to be made rate-aware.

        Returns None when they agree (the common case, nothing to say),
        else a dict of the numbers that discriminate.  Pure; never
        raises.
        """
        if prev_rtp is None or prev_len is None:
            return None
        rtp_delta = (int(rtp0) - int(prev_rtp)) & 0xFFFFFFFF
        prev_len = int(prev_len)
        if rtp_delta == prev_len:
            return None
        return {
            "sample_len": prev_len,
            "rtp_delta": rtp_delta,
            # Positive => RTP advanced LESS than samples delivered.
            "deficit": prev_len - rtp_delta,
            "ratio": (rtp_delta / prev_len) if prev_len else float("nan"),
        }

    def _t6_hpps_publish_status(self) -> dict:
        """What we BELIEVE about the HPPS feed, for external watchers.

        ``hpps-watchdog`` files a restart request when chrony stops
        sampling HPPS; sigmond-recorder-watchdog records it and does not
        act on it.  A restart would cure a wedge — the push gate stops
        firing while the calibrator still reports ``acquired=1``, so
        everything looks fine in the journal while chrony sees reach=0 —
        and would harm an honest withdrawal, because a restart destroys
        the anchor a coast rests on and forces a fresh acquisition.

        Only the recorder can tell those apart, so it says so here:

        * ``publishing`` true + chrony dark  ⇒ WEDGE, restart would help
        * ``publishing`` false               ⇒ we know we are not
          feeding, and why; restarting fixes nothing and costs the anchor

        Never raises: watchers call this on a status path.
        """
        mode = getattr(self, '_t6_publish_mode_last', None)
        sigma = getattr(self, '_t6_holdover_sigma_ns', None)
        return {
            "mode": mode,
            "publishing": mode is not None,
            "sigma_ns": None if sigma is None else float(sigma),
        }

    def _t6_push_holdover(self) -> None:
        """Feed chrony from the FROZEN anchor, with no edge at all.

        A coast has no validated edge to name a second from, and must
        not borrow an unvalidated one — accepting edges detected during
        the outage is what made hf-timestd#14 a 203 ms falseticker.
        The frozen anchor plus the arrival floor are sufficient: the
        floor maps monotonic into the anchor's label space, so the most
        recent second boundary can be named directly and located on the
        host clock by the same inversion the live path uses.

        Once per named second, so chrony sees a normal 1 Hz refclock
        rather than a stalled one.  Never raises — the caller is the
        sample hot path.
        """
        from hf_timestd.core.t6_holdover import holdover_named_second
        from hf_timestd.core.t6_shm_pair import (
            precision_from_sigma_ns, t6_shm_system_time,
        )
        try:
            floor, mono_now, wall_now = self._t6_floor_snapshot()
            anchor = getattr(self, '_t6_native_anchor', None)
            if floor is None or anchor is None:
                return
            named = holdover_named_second(
                floor.offset_s, mono_now, anchor.chain_delay_ns
            )
            if named == getattr(self, '_t6_holdover_last_second', None):
                return
            pair = t6_shm_system_time(
                edge_label_utc_s=float(named),
                floor=floor,
                mono_now=mono_now,
                wall_now=wall_now,
                fallback_system_time=wall_now,
            )
            # The coast's own sigma, not the floor's: the floor cannot
            # see how long we have been extrapolating.
            sigma_ns = getattr(self, '_t6_holdover_sigma_ns', None)
            _s = pair.sigma_ns if sigma_ns is None else sigma_ns
            _floor = self._t6_dissent_sigma_floor_ns()
            if _floor is not None and _floor > _s:
                _s = _floor          # hf-timestd#29
            precision = precision_from_sigma_ns(_s)
            self._t6_shm.update(
                reference_time=float(named),
                system_time=pair.system_time,
                precision=precision,
            )
            self._t6_holdover_last_second = named
            self._t6_shm_push_count = getattr(
                self, '_t6_shm_push_count', 0) + 1
        except Exception as e:  # noqa: BLE001 — hot path, never fatal
            if not getattr(self, '_t6_holdover_warned', False):
                self._t6_holdover_warned = True
                logger.warning(f"T6 holdover push failed: {e}")

    def _t6_hpps_publishable(self) -> bool:
        """Whether the HPPS chrony-SHM refclock may be fed right now.

        A push is a claim: "when the host clock read ``system_time``,
        true UTC was ``reference_time``".  Two states have no grounds
        for that claim:

        * the Costas loop is in a phase excursion — the calibrator is
          coasting on the last-good chain delay and accepting no edges
          (see ``bpsk_pps_calibrator_mf``: "edge acceptance gated");
        * the anchor authority is DEGRADED or UNLOCKED — the anchor is
          stale, or was withdrawn and re-derived by the coarse cascade
          from an MF edge detected *during* the outage.

        Publishing anyway is strictly worse than going quiet.  chrony
        copes with a refclock that DISAPPEARS far better than with one
        that lies: a source that stops updating drops out of the
        selection algorithm and the cascade falls to T5/T4, whereas a
        wandering one burns reach, distorts the falseticker logic, and
        can be *selected* during a quiet interval — at which point a
        wrong offset disciplines the host clock.

        Measured on AC0G-B4 2026-08-16 under thunderstorm sferics:
        pushes continued through DEGRADED and UNLOCKED windows with
        per-push ``offset_to_chrony`` scattered over -37..+54 ms;
        chrony sourcestats reported Std Dev 177 ms and marked HPPS a
        falseticker.  See HamSCI/hf-timestd#14.

        Transitions are logged once each way — never per push.
        """
        floor, mono_now, _wall = self._t6_floor_snapshot()
        mode, sigma_ns, reason = self._t6_publish_mode(floor, mono_now)
        # The push path reads these: which construction to use, and what
        # the coast is currently worth.
        prev_mode = getattr(self, '_t6_publish_mode_last', "live")
        self._t6_publish_mode_last = mode
        self._t6_holdover_sigma_ns = sigma_ns
        # Entering or leaving a coast is a state change, not a detail:
        # the station stops publishing a MEASURED time and starts
        # publishing an EXTRAPOLATED one.  Say so, once per transition.
        if mode != prev_mode:
            if mode == "holdover":
                logger.warning(
                    "T6 HPPS: COASTING on the frozen anchor — %s. The "
                    "RTP counter is GPSDO-disciplined, so the anchor "
                    "still labels correctly; sigma %.3f ms and growing "
                    "at the measured residual rate. This is holdover, "
                    "not a measurement — no new edges are accepted.",
                    reason, (sigma_ns or 0.0) / 1e6,
                )
            elif prev_mode == "holdover" and mode == "live":
                logger.warning(
                    "T6 HPPS: coast ended — carrier locked and anchor "
                    "authority AUTHORITATIVE; measured edges again"
                )
        ok = mode is not None
        # Default True, not None: publishing is the healthy steady state,
        # so a clean first call has nothing to "resume" and must stay
        # silent.  A first call that is already faulted still says so.
        if ok is not getattr(self, '_t6_hpps_publishing', True):
            self._t6_hpps_publishing = ok
            if ok:
                logger.warning(
                    "T6 HPPS: RESUMED — carrier locked and anchor "
                    "authority AUTHORITATIVE; SHM pushes restart"
                )
            else:
                logger.warning(
                    "T6 HPPS: WITHDRAWN from chrony — %s. The T5/T4 "
                    "cascade carries the station until this clears; a "
                    "coasted chain delay is not a timing measurement "
                    "(hf-timestd#14).",
                    reason,
                )
        return ok

    def time_map_context(self, channel_name: str) -> dict:
        """What this recorder knows about a channel's registration, for the
        archive writer's TimeMap (TIMING_PROVENANCE_MODEL §3.1).

        The anchor belongs to the T6 channel only — registration transfer to
        another counter space is its own measurement (MEASUREMENT_MODEL §3)
        and Phase 1 does not perform it.  The BPSK PPS channel is provisioned
        with no archive, so in Phase 1 every archived chunk registers the
        sysclock chain; the T6 branch waits for the day that stream is
        archived.  Lock credibility is the anchor authority's verdict:
        AUTHORITATIVE with no violations (MEASUREMENT_MODEL §6.4).
        Never raises."""
        stream = getattr(self, 'status_address', None) or 'radiod'
        ctx = {
            'anchor_rtp': None, 'anchor_utc_ns': None, 'anchor_sigma_ns': None,
            'lock_credible': False,
            'counter_space': f"{stream}/{channel_name}",
        }
        anchor = getattr(self, '_t6_native_anchor', None)
        t6_name = (getattr(self, '_t6_config', None) or {}).get('description', 'BPSK_PPS')
        if anchor is None or channel_name != t6_name:
            return ctx
        try:
            auth = self._t6_authority_status() or {}
        except Exception:  # noqa: BLE001
            auth = {}
        ctx['anchor_rtp'] = int(anchor.anchor_rtp)
        ctx['anchor_utc_ns'] = int(anchor.anchor_utc_ns)
        sigma = auth.get('sigma_ns')
        ctx['anchor_sigma_ns'] = int(sigma) if isinstance(sigma, (int, float)) else None
        ctx['lock_credible'] = (auth.get('state') == 'AUTHORITATIVE'
                                and not (auth.get('violations') or []))
        return ctx

    def _t6_authority_status(self) -> Optional[dict]:
        """T6 authority block for the status JSON (spec §6 invariant 5:
        cross-tier disagreement is REPORTED here, never corrects the
        anchor)."""
        auth = getattr(self, '_t6_authority', None)
        if auth is None:
            return None
        decision = getattr(self, '_t6_authority_last_decision', None)
        anchor = getattr(self, '_t6_native_anchor', None)
        offset_ns = None
        try:
            offset_ns = self._compute_rtp_to_utc_offset_ns()
        except Exception:
            pass
        fine = getattr(self, '_t6_fine_stage', None)
        sigma = getattr(self, '_t6_holdover_sigma_ns', None)
        return {
            'state': auth.state.value,
            'violations': (list(decision.violations)
                           if decision is not None else []),
            # The published T6 sigma (live or holdover), for the TimeMap's
            # u_epoch_ns (TIMING_PROVENANCE_MODEL §3.1).  None until the
            # publish path has run.
            'sigma_ns': None if sigma is None else float(sigma),
            'delay_budget_ns': auth.delay_budget_ns,
            'filter_group_delay_ns': auth.filter_group_delay_ns,
            # The configured budget being applied — an assertion, not a
            # measurement, and never the contract's analogue path delay.
            # `asserted_chain_delay_ns` rides along for one release so any
            # reader outside this repo can move.  A release = one `smd`
            # bless of an image carrying the rename (mjh, 2026-09-04).  See
            # docs/design/TIMING_PROVENANCE_MODEL.md §4.5.
            'applied_delay_budget_ns': (
                auth.delay_budget_ns + auth.filter_group_delay_ns),
            'asserted_chain_delay_ns': (  # DEPRECATED — use applied_delay_budget_ns
                auth.delay_budget_ns + auth.filter_group_delay_ns),
            'anchor_tier': (anchor.captured_via_tier
                            if anchor is not None else None),
            'blocks_discarded': (fine.blocks_discarded
                                 if fine is not None else 0),
            't6_vs_radiod_pair_ms': (offset_ns / 1e6
                                     if offset_ns is not None else None),
            # Naming-time cross-tier diagnostic: radiod-pair wall
            # estimate minus the NMEA-derived edge UTC, latched by
            # _t6_report_naming_vs_radiod_pair.  |value| > 0.5 s means
            # the radiod pair would have named the WRONG integer second
            # (spec §6 invariant 5: reported, never corrective).  None
            # until the NMEA naming path has run at least once.
            'naming_vs_radiod_pair_s': getattr(
                self, '_t6_naming_vs_radiod_pair_s', None),
        }

    @staticmethod
    def _t6_authority_probe_keys(auth: Optional[dict]) -> dict:
        """The flat ``t6_pps`` keys that carry the authority block to the
        probe, and so to authority.json.  Empty while there is no authority."""
        if auth is None:
            return {}
        return {
            'authority_state': auth['state'],
            'authority_violations': auth['violations'],
            'applied_delay_budget_ns': auth['applied_delay_budget_ns'],
        }

    def _t6_disambiguate_via_t5_lb1421(self, result) -> bool:
        """Disambiguate against T5 (LB-1421 GPSDO NMEA over USB-CDC).

        Returns True on success, False if T5 is unavailable, the
        latest reading is stale or has no fix, or the host-clock
        anchor is so divergent from NMEA that PPS-edge pairing would
        be unsafe (>±0.5 s).  On success sets
        ``self._t6_disambiguation_ns`` such that
        ``raw + disambig = (raw_wall_time_at_edge − NMEA_UTC) * 1e9``,
        i.e., the physical RF chain_delay derived without consulting
        the host system clock as a timing source.

        Unlike the integer-sample-shift path, this is a *direct
        measurement*: NMEA tells us the GPS second of the most-recent
        PPS edge, the MF tells us the RTP-position of that edge, and
        their wall-time difference IS the chain_delay.  No
        ``round(disagreement * sr)`` step, hence no inherited
        reference noise.
        """
        # Defensive lazy-init: some unit tests bypass __init__ via __new__.
        probe = getattr(self, '_lb1421_probe', None)
        if probe is None:
            return False
        reading = probe.get_latest()
        if reading is None:
            logger.debug(
                "T6 T5 disambig: no fresh LB-1421 NMEA reading "
                "(stale, no fix, or device closed)"
            )
            return False
        try:
            last_edge_rtp = getattr(self._t6_calibrator, '_last_edge_rtp', None)
            if last_edge_rtp is None or self._t6_channel_info is None:
                return False
            self._t6_channel_info.chain_delay_correction_ns = None
            from ka9q.rtp_recorder import rtp_to_utc
            raw_wall_time_sec = rtp_to_utc(
                last_edge_rtp, self._t6_channel_info
            )
            if raw_wall_time_sec is None:
                return False
            # Pair the matched-filter edge with the right integer GPS
            # second.  ``reading.pps_utc_sec`` is the integer GPS
            # second of the *latest* RMC observed by gpsdo-monitor —
            # which is NMEA's attestation that GPSDO lock is active
            # right now.  ``raw_wall_time_sec`` is the host-clock view
            # of when the MF detected its edge sample — which can be
            # several seconds in the past when the calibrator has
            # rejected edges through a step-recovery burst, leaving
            # ``_last_edge_rtp`` stale.
            #
            # The naive ``raw_wall − pps_utc_sec`` delta is therefore
            # NOT chain_delay — it carries an integer-second offset
            # equal to "how many full seconds the MF edge precedes the
            # latest NMEA observation."  Round that integer offset out
            # before extracting the sub-second residual.  The integer
            # part is recovered structurally; only the sub-second
            # residual = the physical chain_delay.
            #
            # Architecture compliance: the integer-second AUTHORITY
            # remains NMEA's ``pps_utc_sec`` (the GPS-truth attestation).
            # Wall-clock arithmetic on ``delta_sec`` is used only to
            # INDEX which past integer second the MF edge belongs to —
            # a sub-second indexing operation that the host clock,
            # chrony-disciplined to within ms of GPS UTC, can do
            # unambiguously.  ``ARCHITECTURE-FIRST-PRINCIPLES.md`` §1
            # forbids the host clock as a *timing reference for the
            # science product*; using it as a sub-second indexing
            # signal at a one-shot anchor-capture moment is in scope.
            delta_sec = raw_wall_time_sec - reading.pps_utc_sec
            integer_offset = int(round(delta_sec))
            effective_pps_utc_sec = (
                int(reading.pps_utc_sec) + integer_offset
            )
            residual_sec = raw_wall_time_sec - effective_pps_utc_sec
            if abs(residual_sec) > 0.5:
                # Structurally unreachable when the rounding above is
                # used correctly — kept as a defence against an
                # off-by-one in the rounding or a host-clock vs GPS
                # disagreement larger than 0.5 s (which would imply
                # chrony has lost the network NTP source AND GPSDO
                # discipline simultaneously).
                logger.warning(
                    f"T6 T5 disambig: post-alignment residual "
                    f"{residual_sec:+.3f} s exceeds ±0.5 s "
                    f"(raw_wall={raw_wall_time_sec:.3f}, "
                    f"reading.pps_utc_sec={reading.pps_utc_sec}, "
                    f"integer_offset={integer_offset:+d}); "
                    f"falling back to T4."
                )
                return False
            # Physical chain_delay = sub-second residual after the
            # integer-second alignment above.
            effective_chain_delay_ns, reported_residual_ns = (
                self._t6_resolve_chain_delay_ns(
                    residual_sec, self._t6_chain_delay_calib_s))
            self._t6_report_derived_residual(
                "HPPS", reported_residual_ns, effective_chain_delay_ns)
            # Layer B physical-plausibility guard.  The RF chain
            # delay from TS-1 BPSK modulator → coax → RX-888 ADC →
            # radiod DSP is bounded by hardware geometry: typical
            # in-shack RF paths land in 10-100 ms, with the upstream
            # radiod filter group-delay being the dominant
            # contribution (up to ~150 ms at narrow filter widths).
            # A *captured* chain_delay much larger than that is a
            # sidelobe / phantom peak, not a physical signal.  Layer
            # B analysis on bee1 2026-05-31 12:08 UTC showed the MF
            # producing 8 distinct chain_delay clusters spread across
            # 0-980 ms during signal-degraded periods (peak_running
            # ~67 vs healthy 94); capturing into any of the 4 sidelobe
            # clusters at 200/466/808/955 ms freezes the anchor at a
            # wrong value that no amount of MF jitter can shake out.
            # Refuse the capture and fall through to T4; the next
            # first-lock will retry.  See
            # docs/TSL3_COSTAS_DRIFT_2026-05-18.md §"Layer B".
            T6_PHYSICAL_CHAIN_DELAY_MAX_NS = 250_000_000  # 250 ms
            if abs(reported_residual_ns) > T6_PHYSICAL_CHAIN_DELAY_MAX_NS:
                logger.warning(
                    f"T6 T5 disambig: implied chain_delay "
                    f"{reported_residual_ns/1e6:+.1f} ms exceeds "
                    f"physical-plausibility bound ±"
                    f"{T6_PHYSICAL_CHAIN_DELAY_MAX_NS/1e6:.0f} ms — "
                    f"sidelobe / phantom-peak capture.  Falling back "
                    f"to T4."
                )
                return False
            # Layer B is necessary but not sufficient: ±250 ms is wider than
            # the 200 ms sidelobe cluster it cites, so the tight gate is the
            # learned per-station reference.  Opt-in; a no-op when off or
            # while still learning.
            #
            # FAILS OPEN, deliberately.  This is an opt-in *tightening* of a
            # path that already works, so if it cannot run — a partial object,
            # a future refactor, a bug in the tracker — the correct outcome is
            # the pre-existing behaviour, never a silent demotion to T4.  The
            # enclosing try/except would otherwise swallow any error here and
            # fall back, which is exactly the "guard breaks the thing it
            # guards" failure.  Caught by
            # test_core_recorder_t6_origin_assertion's deliberately minimal
            # stub, which carries no reference-gate attribute at all.
            _ref_gate = getattr(self, '_t6_reference_gate_rejects', None)
            if _ref_gate is not None:
                try:
                    if _ref_gate(reported_residual_ns):
                        return False
                except Exception as exc:      # pragma: no cover - defensive
                    logger.warning(
                        "T6 reference gate errored (%s); ignoring it and "
                        "keeping the Layer B verdict", exc)
            # Back-derive disambig shift: effective = raw + disambig.
            self._t6_disambiguation_ns = (
                effective_chain_delay_ns - result.chain_delay_ns
            )
            # Capture the hf-timestd-native (RTP, UTC) anchor for the
            # T6 channel.  This is the moment everything in the
            # native-anchor architecture pivots around — the only
            # time the science path consults rtp_to_wallclock, and
            # only to pair the matched-filter edge RTP with the
            # NMEA-attested integer UTC second.  After this point the
            # anchor lives in self._t6_native_anchor and all RTP→UTC
            # labelling on the T6 path uses pure arithmetic against
            # it.  See hf_timestd.core.native_anchor.
            from .native_anchor import NativeAnchor
            sr = int(self._t6_calibrator.sample_rate)
            self._t6_native_anchor = NativeAnchor(
                anchor_rtp=int(last_edge_rtp) & 0xFFFFFFFF,
                anchor_utc_ns=(
                    int(effective_pps_utc_sec) * 1_000_000_000
                    + effective_chain_delay_ns
                ),
                sample_rate_hz=sr,
                chain_delay_ns=int(effective_chain_delay_ns),
                captured_at_utc_ns=(
                    int(effective_pps_utc_sec) * 1_000_000_000
                ),
                captured_via_tier="T5",
            )
            self._t6_rate_reset("native anchor captured via T5")
            # Provenance, same shape as the external-reference path's.
            self._t6_acquisition_reference = {
                'second_named_by': 'nmea', 'placed_by': 'T5',
                'anchor_tier': 'T5', 'battery_plausibility': None,
                'placement_t4': None}
            # getattr'd: test harnesses borrow this method onto bare
            # fakes that have neither the helper nor a ledger.
            _led = getattr(self, '_t6_ledger_append', None)
            if _led is not None:
                _led(self._t6_native_anchor)
            logger.info(
                f"T6 chain_delay disambiguated against T5 (LB-1421 NMEA): "
                f"raw={result.chain_delay_ns} ns, "
                f"raw_wall_time={raw_wall_time_sec:.6f}, "
                f"NMEA_PPS_UTC={reading.pps_utc_sec} "
                f"(integer-aligned to {effective_pps_utc_sec}, "
                f"offset={integer_offset:+d} s), "
                f"residual={residual_sec*1000:+.3f} ms, "
                f"effective_chain_delay={effective_chain_delay_ns} ns "
                f"(no integer-sample-shift step — direct GPS reference); "
                f"{format_native_anchor_log(self._t6_native_anchor, 'T5')}"
            )
            return True
        except Exception as e:
            logger.warning(
                f"T6 T5 disambig: unexpected error ({e}); "
                f"falling back to T4"
            )
            return False

    def _t6_evaluate_battery(self, est, result) -> None:
        """Judge the fold's self-consistency — once per FOLD BLOCK.

        ⛔ This must not live in the acquisition path, and the reason is
        arithmetic rather than taste.  Criteria 2 (ruler) and 3
        (unimodality) need ``HISTORY_REQUIRED_BLOCKS`` consecutive block
        edges exactly one fold apart.  But
        ``_t6_disambiguate_via_external_reference`` runs only while
        ``_t6_last_chain_delay_ns is None`` — that gate closes on the
        first call the plausibility guard does not refuse — so in
        production it is called ONCE per first-lock, or repeatedly
        against the SAME ``_t6_last_fine_est``.  A battery evaluated
        there sees one block, or N copies of one block, and can never
        satisfy those two criteria: measured, one call gives
        ``blocks=1`` and failures ``('ruler', 'unimodality')``, six
        calls against one estimate give ``blocks=6`` and ``('ruler',)``.
        Never an anchor.

        Fold blocks arrive HERE, at the fine stage's own cadence, so the
        run the battery judges is assembled here and acquisition merely
        consults the standing verdict.  Acquisition therefore waits
        about three folds (90 s at K=30) for the battery to earn an
        opinion.  That wait is the honest answer: one block cannot
        evidence self-consistency.
        """
        # ⛔ The battery is an ADVISORY gate and must never take the
        # fine stage down with it.  This runs inside the fine-stage
        # block, whose own comment says failures there must not affect
        # the calibrator/disambiguation path -- and a raise here would
        # skip the authority call that follows, which is the route by
        # which T6 actually asserts (see _t6_apply_authority_decision).
        # Fail CLOSED: drop the verdict so acquisition holds, say so
        # once, and let the authority carry on.
        try:
            if getattr(self, '_t6_battery', None) is None:
                from .t6_battery import T6Battery
                self._t6_battery = T6Battery(
                    sample_rate=int(self._t6_calibrator.sample_rate),
                    fold_seconds=int(est.n_seconds_folded),
                )
            # Criterion 7 wants where in its second this edge fell.  Two
            # cases, and neither ever reads radiod's raw counter phase:
            #
            #   * Before acquisition (the gate open): the best PLACEMENT
            #     available -- T5, then a qualified T4, then the named
            #     second with radiod's per-channel pair.  See
            #     ``_t6_pre_acquisition_placement``.  With none, NaN, and
            #     the refusal stands and says so.
            #   * After acquisition: the raw delay plus the committed
            #     disambiguation, which IS a placement (the one acquisition
            #     accepted), or the last accepted one when the MF has no
            #     estimate this block.
            #
            # ⛔ WHY NOT THE RAW PHASE.  The matched filter's raw delay
            # reads the edge's position in radiod's RTP counter
            # (``idx = rtp % sr``), and radiod draws that counter's origin
            # afresh at each start.  It equals the chain delay only by
            # luck.  AC0G-ND read -462.6, +438.4, -284.0, +473.4 ms
            # (2026-10-27..31) and WB6CXC-7 read 203.7, 430.0, 341.1 ms
            # (2026-11-01) on sound edges; criterion 7 refused them all,
            # while T6's labels -- built by the authority from the named
            # second -- were right.
            #
            # ⛔ NaN, not a plausible-looking stand-in.  Evidence the
            # station could not compute must never read as evidence that
            # it is healthy; ``T6Battery._fails`` treats any non-finite
            # input as an automatic failure.
            raw_ns = getattr(result, 'chain_delay_ns', None)
            if getattr(self, '_t6_last_chain_delay_ns', None) is None:
                _place = getattr(self, '_t6_pre_acquisition_placement', None)
                placed_ns, info = (
                    _place(est) if _place is not None
                    else (None, {'reference': None,
                                 'refused': "no placement path"}))
                self._t6_battery_placement = info
                self._t6_battery_plausibility_ref = info.get('reference')
                implied_ns = (float('nan') if placed_ns is None
                              else float(placed_ns))
                if placed_ns is None:
                    if self._t6_say_once('criterion7_no_placement'):
                        logger.warning(
                            "T6 criterion 7 has no placement to judge: %s.  "
                            "It never judges radiod's raw counter phase, so "
                            "the battery refuses and T6 does not assert.  "
                            "(Repeated at most every %.0f s.)",
                            info.get('refused'), self.T6_REPEAT_PERIOD_SEC)
                elif abs(placed_ns) > _T6_PLACEMENT_MAX_NS:
                    # Loud, and published for hpps-watchdog: the placement
                    # rests on radiod's tie (or T4), which a recorder
                    # restart does not redraw.
                    _note = getattr(
                        self, '_t6_note_acquisition_refusal', None)
                    if _note is not None:
                        _note(int(placed_ns), info.get('t4_refused'),
                              reference=info.get('reference'))
            elif raw_ns is not None:
                self._t6_battery_plausibility_ref = 'acquired'
                implied_ns = float(wrap_chain_delay_ns(
                    int(raw_ns) + int(self._t6_disambiguation_ns)))
            else:
                self._t6_battery_plausibility_ref = 'acquired'
                implied_ns = float(self._t6_last_chain_delay_ns)
            # ⛔ NaN, never 0.0, when the sigma is unavailable.  ``or 0.0``
            # made criterion 5 inert below two history samples (0.0 clears
            # every ceiling) and swallowed a legitimate 0.0 besides.  §4.7
            # already rules that non-finite evidence fails its criterion, so
            # this reuses that convention instead of inventing a second one.
            sigma = self._t6_reported_sigma_ms()
            self._t6_last_verdict = self._t6_battery.evaluate(
                est,
                implied_chain_delay_ns=implied_ns,
                reported_sigma_ms=(float('nan') if sigma is None else sigma),
                # The C/N0 reading lives in frontend_probe, not here, and the
                # sigma ceiling's absolute floor governs from 77 dB-Hz down
                # to ~36 — the whole operating range — so plumbing it across
                # modules would change no verdict.  See §4.3.
                cn0_db_hz=None,
                search_mode=(getattr(
                    getattr(self, '_t6_fine_stage', None),
                    '_last_search_mode', None) or 'bootstrap'),
            )
        except Exception as e:  # noqa: BLE001
            self._t6_last_verdict = None
            if self._t6_say_once('battery_evaluate_failed'):
                logger.warning(
                    "T6 self-consistency battery could not be evaluated "
                    "(%s); no verdict stands, so T6 holds acquisition. "
                    "(Repeated at most every %.0f s.)",
                    e, self.T6_REPEAT_PERIOD_SEC)
            return
        # ⛔ Isolated from the ``try`` above on purpose.  That block's
        # ``except`` means "the battery could not be evaluated", and
        # nulls the verdict accordingly.  A raise from
        # ``_t6_note_verdict`` means something different -- the battery
        # DID produce a verdict, only the suspect-marking of it failed --
        # so it must not be reported as, or have the side effects of,
        # "no verdict stands".  A verdict that was successfully computed
        # keeps standing either way; only the suspect mark is skipped.
        try:
            self._t6_note_verdict(self._t6_last_verdict)
        except Exception as e:  # noqa: BLE001
            if self._t6_say_once('note_verdict_failed'):
                logger.warning(
                    "T6 suspect-marking raised (%s) while noting the "
                    "self-consistency verdict; the verdict itself still "
                    "stands and T6 continues to assert unaffected. "
                    "(Repeated at most every %.0f s.)",
                    e, self.T6_REPEAT_PERIOD_SEC)

    def _t6_note_verdict(self, verdict) -> None:
        """Record a battery verdict for a T6 that has already acquired.

        Spec §5.1: a failed guardrail does NOT demote.  Demoting would
        reproduce the problem this design removes -- a transient trip
        handing the station back to a tier two orders of magnitude
        worse.  T6 keeps asserting, marked suspect, and alarms; the
        operator decides.

        ⛔ Spec §5.2: this path is for a T6 that is PRODUCING estimates
        and failing them.  An ABSENT estimate never comes here.  The
        authority's liveness invariant degrades loudly on absence, and
        blurring the two would hide a dead detector behind a warning
        about a live one.
        """
        if getattr(self, '_t6_native_anchor', None) is None:
            return  # not running yet; acquisition owns the refusal
        if verdict.passed:
            # Throttled like the warning it answers.  A criterion that
            # FLAPS trips 'battery_suspect' and this line alternately,
            # and the warning is throttled while this was not -- so a
            # flapping station logged a restoration every fold block
            # (every 30 s at K=30) with the matching fault line
            # suppressed, which reads as a healthy T6 rather than an
            # unstable one.  Persistent conditions go through
            # _t6_say_once; this is one.
            if getattr(self, '_t6_suspect', ()) and self._t6_say_once(
                    'battery_restored'):
                logger.info(
                    "T6 self-consistency restored (%s cleared); the "
                    "assertion is no longer marked suspect.  (Repeated "
                    "at most every %.0f s.)",
                    ", ".join(self._t6_suspect), self.T6_REPEAT_PERIOD_SEC)
            self._t6_suspect = ()
            return
        # ⛔ "STILL ACCUMULATING" IS NOT "SUSPECT".  Criteria 2 and 3
        # cannot report until HISTORY_REQUIRED_BLOCKS blocks are in hand,
        # and criterion 5 cannot state the fold's scatter below two
        # retained positions -- while the authority captures its anchor
        # on block 1.  So every cold start used to emit
        # "T6 SUSPECT: ruler, unimodality" and stamp
        # t6_suspect_criteria into the authority snapshot for two blocks.
        # The acquisition log already distinguishes this case (see the
        # 'battery_refused' line in _t6_disambiguate_via_external_
        # reference); this path did not.  An alarm that fires on every
        # healthy start teaches the operator to ignore alarms.
        #
        # Any OTHER failing criterion -- retention, shape, split-half,
        # plausibility, or a finite sigma over its ceiling -- still marks
        # suspect immediately, accumulating or not.
        from .t6_battery import is_still_accumulating
        if is_still_accumulating(verdict):
            logger.debug(
                "T6 battery still accumulating its run (%s not yet "
                "reportable at %d block(s)); not marked suspect.",
                ", ".join(verdict.failures),
                verdict.criteria.get('blocks', 0))
            return
        self._t6_suspect = tuple(verdict.failures)
        if self._t6_say_once('battery_suspect'):
            logger.warning(
                "T6 SUSPECT: self-consistency battery failed on %s while "
                "T6 is asserting.  The anchor is KEPT and T6 continues to "
                "publish, marked suspect -- a timing fault gets exposed, "
                "never silently corrected.  Operator judgement required.  "
                "(Repeated at most every %.0f s.)",
                ", ".join(verdict.failures), self.T6_REPEAT_PERIOD_SEC)

    def _t6_battery_forget_run(self, why: str) -> None:
        """Drop the battery's block history when the stage position dies.

        Criteria 2 (ruler) and 3 (unimodality) judge a RUN of fold
        blocks.  After a repudiation the next block belongs to a
        different acquisition, so the inter-block gap the ruler measures
        spans the outage -- arbitrarily far from one fold period -- and
        the battery would refuse a perfectly good new lock on the
        strength of the old one's last block.

        Absence of history is reported as 'not yet' (both criteria fail
        until HISTORY_REQUIRED_BLOCKS accumulate again), which is the
        honest answer.  A stale run is not.
        """
        bat = getattr(self, '_t6_battery', None)
        if bat is None:
            return
        bat.reset()
        self._t6_last_verdict = None
        logger.debug("T6 battery: block history dropped (%s)", why)

    def _t6_reported_sigma_ms(self) -> Optional[float]:
        """The scatter criterion 5 judges, in ms, or None.

        ⛔ WHAT THIS QUANTITY IS: the FOLD'S OWN REPEATABILITY, block to
        block.  It is NOT the tier's published uncertainty.  The status
        payload's ``t6_sigma_ms`` (``chain_delay_ns_std_ns``) is a
        different statistic over a different population and stays
        untouched; nothing here changes what T6 publishes.

        ⛔ WHY THE FOLD AND NOT THE CHAIN-DELAY HISTORY.  The history is
        appended to ONLY inside the SHM-push branch below, which requires
        ``_t6_native_anchor is not None``.  Before acquisition it is
        empty, so this returned None, ``_t6_evaluate_battery`` turned
        that into NaN, and ``T6Battery._fails`` failed criterion 5 on it.
        The battery needed an anchor; the anchor needed the battery.
        Measured 2026-09-19: three healthy blocks against an empty deque
        gave ``failures=('sigma',), sigma=nan`` and no anchor, forever --
        and on a station with no chrony SHM configured the old route
        never supplied a value at all.

        So prefer the battery's own retained block positions, which exist
        the moment two fold blocks have landed and require no anchor.
        Fall back to the chain-delay history only when the battery holds
        too little of its own.  §4.3 of T6_ACCEPTANCE_CRITERIA.md already
        records that criterion 5 compares two DIFFERENT quantities and
        guards gross breakage only; this makes the comparison
        self-consistent -- a model of block scatter against a measurement
        of block scatter -- rather than circular.  It does not turn
        criterion 5 into a precision check.

        None below two readings on both routes: a standard deviation of
        one reading is not a small uncertainty, it is no uncertainty at
        all.
        """
        bat = getattr(self, '_t6_battery', None)
        if bat is not None:
            try:
                fold_sigma = bat.block_position_sigma_ms()
            except Exception:  # noqa: BLE001
                fold_sigma = None
            if isinstance(fold_sigma, (int, float)) and math.isfinite(
                    fold_sigma):
                return float(fold_sigma)
        hist = list(getattr(self, '_t6_chain_delay_history', ()) or ())
        if len(hist) < 2:
            return None
        return float(np.std(hist, ddof=1)) / 1e6

    def _t6_edge_utc_via_t4(self, edge_rtp: int):
        """UTC of a T6 edge as a qualified T4 host clock places it.

        Returns ``(edge_utc_sec, info)``.  On refusal ``edge_utc_sec`` is
        None and ``info['refused']`` says why, in a clause fit to log.

        The pairing mirrors ``_t6_name_second_via_nmea``: the T6 stream's
        latest arrival gives an RTP counter value seen at a known
        monotonic instant, and counter arithmetic carries it to the edge.
        Here the judge's chrony reading supplies the UTC of that instant
        (``BenchReading.utc_at``) where NMEA supplied the integer second
        there.  radiod's ``(GPS_TIME, RTP_TIMESNAP)`` pair and its RTP
        origin enter nowhere.

        The arrival lands one transport latency after its sample, so the
        answer reads late by that much; ``T5RtpPairing.SIGMA_FLOOR_NS``
        (25 ms) carries it, combined with the host's sigma.  Tens of
        milliseconds settle a ±250 ms question and nothing finer, so the
        T6 authority's own anchor supersedes this capture.

        ⛔ T5 names the second before T4 does.  Its second comes from GPS
        itself, where T4's comes from the host clock, so while a T5 reading
        exists this refuses, and T4 never overrules a GPS-direct answer,
        including a T5 refusal.  This order concerns the whole second
        alone.  Below the second T4 measures better, and there it outranks
        T5 (``authority_manager.T_LEVELS_RANKED``).
        """
        from .offset_judge import _rtp_delta_signed
        from .t4_reference import t4_reference_refusal
        from .t5_rtp_pairing import T5RtpPairing
        probe = getattr(self, '_lb1421_probe', None)
        if probe is not None and probe.get_latest() is not None:
            return None, {'refused': "T5 is live, and T5 names the second first"}
        judge = getattr(self, '_offset_judge', None)
        read_host = getattr(judge, 'latest_host_clock_reading', None)
        if read_host is None:
            return None, {'refused': "no offset judge, so no host-clock "
                                     "reading"}
        pairing = getattr(self, '_t5_pairing', None)
        if pairing is None:
            return None, {'refused': "no T6 arrival pairing"}
        mono_now = pairing.now_mono()
        reading = read_host()
        why = t4_reference_refusal(reading, mono_now)
        if why is not None:
            return None, {'refused': why}
        arrival = pairing.latest_arrival
        if arrival is None:
            return None, {'refused': "no T6 arrival recorded yet"}
        arrival_rtp, arrival_mono = arrival
        age = mono_now - arrival_mono
        if age < 0.0 or age > T5RtpPairing.ARRIVAL_MAX_AGE_S:
            return None, {'refused': f"latest T6 arrival is {age:.1f} s "
                                     f"old (stream stalled)"}
        sr = getattr(self._t6_calibrator, 'sample_rate', None)
        if not sr:
            return None, {'refused': "no T6 sample rate"}
        delta_s = _rtp_delta_signed(
            int(edge_rtp) & 0xFFFFFFFF, int(arrival_rtp)) / float(sr)
        max_age = getattr(self, 'T6_NAMING_MAX_EDGE_AGE_SEC', 60.0)
        if abs(delta_s) > max_age:
            return None, {'refused': f"edge lies {delta_s:+.1f} s from the "
                                     f"latest arrival"}
        host_sigma_ns = float(reading.sigma_ns)
        return float(reading.utc_at(arrival_mono)) + delta_s, {
            'tier': 'T4',
            'host_sigma_ns': host_sigma_ns,
            'sigma_ns': math.hypot(host_sigma_ns,
                                   T5RtpPairing.SIGMA_FLOOR_NS),
            'reference_id': (reading.detail or {}).get('reference_id'),
            'stratum': (reading.detail or {}).get('stratum'),
            'arrival_age_s': round(age, 3),
        }

    def _t6_implied_chain_delay_via_t4(self, edge_rtp: int,
                                       edge_subsample: float):
        """``(implied_ns, info)``: where T4 puts the edge in its second.

        The same quantity ``_t6_disambiguate_via_external_reference``
        forms from radiod's pair -- edge UTC less its nearest integer
        second, folded onto ±0.5 s -- with T4 placing the edge.
        ``implied_ns`` is None when T4 refuses; ``info`` then says why.
        """
        edge_utc, info = self._t6_edge_utc_via_t4(edge_rtp)
        if edge_utc is None:
            return None, info
        sr = float(self._t6_calibrator.sample_rate)
        t = edge_utc + float(edge_subsample) / sr
        named = int(round(t))
        info = dict(info, named_second=named)
        return wrap_chain_delay_ns(int(round((t - named) * 1e9))), info

    def _t6_pre_acquisition_placement(self, est):
        """Where in its second the fold's edge fell, before acquisition.

        Returns ``(placement_ns, info)``; ``placement_ns`` is None when no
        reference can place the edge, and ``info['refused']`` says why.
        ``info['reference']`` names what placed it:

        * ``'T4'``: a qualified T4 host clock through the T6 arrival
          pairing (``_t6_implied_chain_delay_via_t4``).  It refuses while
          T5 reads, so T5 keeps the first word.
        * ``'T5'``: radiod's per-channel (GPS_TIME, RTP_TIMESNAP) pair
          against the second T5's NMEA named -- the residual the T5 path
          computes.
        * ``'namer_pair'``: the pair against the second a GPS second-namer
          (an LBE-Mini) named.
        * ``'radiod_pair'``: the pair against the second the pair itself
          named, the cascade's last resort.

        The pair's GPS_TIME reads the host clock when radiod created the
        channel (MEASUREMENT_MODEL.md §0.3), so this places the edge to
        the host clock's accuracy then, plus the pair's own slack.  That
        settles a ±250 ms question; a pair worse than that refuses, and
        says so.  Never the raw counter phase.
        """
        sr = float(self._t6_calibrator.sample_rate)
        edge_rtp = int(est.edge_rtp)
        sub = float(est.edge_subsample)
        t4_refused = None
        _via_t4 = getattr(self, '_t6_implied_chain_delay_via_t4', None)
        if _via_t4 is not None:
            t4_ns, t4_info = _via_t4(edge_rtp, sub)
            if t4_ns is not None:
                return int(t4_ns), {
                    'reference': 'T4', 'placement_ms': round(t4_ns / 1e6, 3),
                    't4': {k: t4_info.get(k) for k in (
                        'host_sigma_ns', 'sigma_ns', 'reference_id',
                        'stratum', 'arrival_age_s')}}
            t4_refused = (t4_info or {}).get('refused')
        cached = getattr(self, '_t6_block_named', None)
        if cached is not None and cached[0] == edge_rtp:
            named = cached[1]
        else:
            named = self._t6_name_integer_second(edge_rtp)
        if named is None:
            return None, {'reference': None, 't4_refused': t4_refused,
                          'refused': "no source named the edge's second"}
        try:
            from ka9q.rtp_recorder import rtp_to_utc
            self._t6_channel_info.chain_delay_correction_ns = None
            wall = rtp_to_utc(edge_rtp & 0xFFFFFFFF, self._t6_channel_info)
        except Exception:  # noqa: BLE001 — no pair is an answer, not a crash
            wall = None
        if wall is None:
            return None, {'reference': None, 't4_refused': t4_refused,
                          'refused': "radiod's RTP->UTC pair is unavailable"}
        placed = wrap_chain_delay_ns(
            int(round((float(wall) + sub / sr - int(named)) * 1e9)))
        source = getattr(self, '_t6_naming_source', None)
        probe = getattr(self, '_lb1421_probe', None)
        if source == 'nmea':
            t5 = probe is not None and probe.get_latest() is not None
            reference = 'T5' if t5 else 'namer_pair'
        elif source == 'radiod_pair':
            reference = 'radiod_pair'
        else:
            reference = f"{source}_pair"
        return placed, {'reference': reference, 'named_second': int(named),
                        'placement_ms': round(placed / 1e6, 3),
                        't4_refused': t4_refused}

    def _t6_refusal_record(self):
        rec = getattr(self, '_t6_acquisition_refusal', None)
        if rec is None:
            from .t6_acquisition_refusal import T6AcquisitionRefusal
            rec = self._t6_acquisition_refusal = T6AcquisitionRefusal()
        return rec

    def _t6_note_acquisition_refusal(self, effective_ns,
                                     t4_why: Optional[str],
                                     reference: Optional[str] = None
                                     ) -> None:
        """Record an implausible placement; log on entry only.

        ``effective_ns`` names where the best available reference put the
        edge in its second -- a placement, not a delay.  This line answers
        the operator's next question once: will anything clear it on its
        own?
        """
        from .t6_acquisition_refusal import REFUSAL_PLACEMENT_IMPLAUSIBLE
        rec = self._t6_refusal_record()
        if rec.note(REFUSAL_PLACEMENT_IMPLAUSIBLE, effective_ns,
                    time.monotonic(), time.time(), t4_why, reference):
            logger.warning(
                "T6 acquisition REFUSED and a recorder restart cannot "
                "cure it: %s places the edge %+.1f ms from its second, "
                "outside the +-%.0f ms physical bound.  Without T5 or a "
                "qualified T4 that placement rests on radiod's "
                "RTP->UTC pair, which outlives the recorder (T4: %s).  "
                "radiod redrawing its tie, a live T5, or a qualified T4 "
                "clears it.  Published as t6_pps.acquisition_refusal_* "
                "so hpps-watchdog stops requesting a recorder restart for it.  "
                "Logged once; the exit is logged too.",
                reference or "the pair", (effective_ns or 0) / 1e6,
                _T6_PLACEMENT_MAX_NS / 1e6, t4_why or "not consulted")

    def _t6_clear_acquisition_refusal(self, why: str) -> None:
        """Close the refusal record; log on exit only."""
        summary = self._t6_refusal_record().clear(time.monotonic())
        if summary is not None:
            logger.warning(
                "T6 acquisition refusal CLEARED after %.0f s and %d "
                "refusals: %s.", summary['duration_s'] or 0.0,
                summary['refusals'], why)

    def _t6_acquisition_refusal_status(self) -> Optional[dict]:
        """The current refusal for the status file, or None.

        A refusal nothing has refreshed for ``CURRENT_FOR_S`` has ended
        without an acquisition (the MF unlocked, the battery holds for
        another reason); close it here, once, so the watchdog stops
        deferring to it.
        """
        rec = self._t6_refusal_record()
        mono = time.monotonic()
        summary = rec.expire(mono)
        if summary is not None:
            logger.warning(
                "T6 acquisition refusal LAPSED after %.0f s and %d "
                "refusals: no refusal for %.0f s, though T6 has not "
                "acquired either.", summary['duration_s'] or 0.0,
                summary['refusals'], rec.CURRENT_FOR_S)
        return rec.current(mono)

    def _t6_disambiguate_via_external_reference(self, result) -> bool:
        """Acquire the T6 anchor on T6's own edge (acceptance criteria §3).

        Two questions, and they used to be asked at one threshold.

        * WHICH second — ``_t6_name_integer_second``, the coarse cascade
          already in this file.  It needs ±0.5 s and grants its source
          nothing further (§3.1).
        * MAY IT ASSERT — the self-consistency battery (§4), not a lesser
          tier's nod.

        What this replaces: a gate that demanded a non-T6 reference at
        sigma < 10 µs.  Nothing at these stations supplies it, so
        DASI-009.AI6VN never completed acquisition and sat at T2 while
        its edge landed on one sample position 128 seconds running.

        With chain-delay persistence retired (anchor inversion spec §6)
        this runs at every initial accept.
        """
        try:
            if (getattr(self._t6_calibrator, '_last_edge_rtp', None) is None
                    or self._t6_channel_info is None):
                return
            est = getattr(self, '_t6_last_fine_est', None)
            if est is None:
                if self._t6_say_once('no_fine_estimate'):
                    logger.info(
                        "T6 acquisition: the matched filter accepted a "
                        "chain delay but the fold has produced no fine "
                        "estimate yet, and the fold now locates the edge "
                        "this anchor registers.  Waiting for one.  "
                        "(Repeated at most every %.0f s.)",
                        self.T6_REPEAT_PERIOD_SEC)
                return

            # §4 — the functional test that replaced the reference test.
            # CONSULTED here, never evaluated here: this path runs once
            # per first-lock and a single block cannot evidence
            # self-consistency, so a battery evaluated here could never
            # satisfy criteria 2 and 3.  See _t6_evaluate_battery, which
            # runs at the fold-block cadence where the run is assembled.
            verdict = getattr(self, '_t6_last_verdict', None)
            if verdict is None:
                if self._t6_say_once('battery_no_verdict'):
                    logger.info(
                        "T6 acquisition holding: the self-consistency "
                        "battery has not yet seen a fold block, so it "
                        "has no opinion to offer.  It needs about three "
                        "folds; this resolves itself as blocks arrive.  "
                        "(Repeated at most every %.0f s.)",
                        self.T6_REPEAT_PERIOD_SEC)
                return
            if not verdict.passed:
                if self._t6_say_once('battery_refused'):
                    logger.info(
                        "T6 acquisition holding: self-consistency "
                        "battery failed on %s (%d blocks seen).  T6 does "
                        "not assert; the station runs its fallback.  "
                        "'ruler' and 'unimodality' alone mean the "
                        "battery is still accumulating its run and will "
                        "clear on its own.  (Repeated at most every "
                        "%.0f s.)", ", ".join(verdict.failures),
                        verdict.criteria.get('blocks', 0),
                        self.T6_REPEAT_PERIOD_SEC)
                return

            # ⛔ ONE edge answers every question below, and it is the
            # FOLD's.  The whole point of this task is that the fold
            # locates the edge better than the matched filter does, so
            # naming the second from one edge and reading the wall time
            # off another would throw that away.  The two genuinely can
            # differ: the MF is the demoted coarse witness, and on
            # 2026-09-04 B4's MF sat on a 20.000 ms lattice position
            # away from the true apex while the fold did not.
            edge_rtp = int(est.edge_rtp)

            # §3.1 — the ordinal.  The namer already in this file
            # resolves which UTC second the edge belongs to: T5 NMEA
            # preferred, radiod-pair wall as fallback, refusing a
            # residual beyond ±0.4 s.  It needs half a second where the
            # retired gate demanded 10 µs.
            named_second = self._t6_name_integer_second(edge_rtp)
            if named_second is None:
                if self._t6_say_once('ordinal_unnamed'):
                    logger.warning(
                        "T6 acquisition: could not name the edge's UTC "
                        "second — neither the T5 NMEA reading nor the "
                        "radiod-pair wall estimate landed within ±0.4 s "
                        "of an integer.  T6 does not assert; the station "
                        "runs its fallback.  (Repeated at most every "
                        "%.0f s.)", self.T6_REPEAT_PERIOD_SEC)
                return
            # Recorded on the anchor as its provenance: the second was
            # NAMED by the cascade; nothing else about it was believed.
            ref_tier = 'namer'

            # Compute raw wall-time of the fold's edge WITHOUT ka9q
            # applying chain_delay (kept None on ChannelInfo so the
            # subtraction inside rtp_to_wallclock is a no-op).  Masked to
            # 32 bits because ``_t6_name_integer_second`` masks before it
            # reads the same mapping, and the two must describe one edge.
            self._t6_channel_info.chain_delay_correction_ns = None
            from ka9q.rtp_recorder import rtp_to_utc
            raw_wall_time_sec = rtp_to_utc(
                edge_rtp & 0xFFFFFFFF, self._t6_channel_info)
            if raw_wall_time_sec is None:
                return

            # §3.2 — where in the second.  NO PHASE COMPARISON APPEARS
            # HERE, and that is the point.
            #
            # A pulse-per-second fires ON an integer UTC second.  The
            # namer above says which one.  So the sub-second question is
            # never "what phase does some other domain report" but "how
            # far does the firing instant sit from the second it was
            # named for" — and that deviation is the whole error.
            #
            # ⛔ Never difference a fold-domain position against a
            # UTC-domain one.  ``est.edge_offset_samples`` is indexed
            # from the fold buffer's origin, i.e.
            # ``(edge_rtp − registration) mod p`` with a registration
            # re-derived per block from the declared RTP of that block's
            # first sample (BpskEdgeFineStage's module docstring says so
            # at length).  That origin is arbitrary and moves on every
            # stage reset, so subtracting a wall-clock phase from it
            # carries the origin straight into the anchor.
            # ``edge_rtp % sample_rate`` is no better — that is the RTP
            # counter's own phase, a third origin again.  The fold's
            # contribution here is a PRECISE ``edge_rtp`` at which to
            # evaluate the mapping, not a phase to compare against
            # anything.
            sr_local = self._t6_calibrator.sample_rate
            # ``edge_rtp`` is already an integer (the fine stage stores
            # ``int(round(edge_rtp_float))``), and ``edge_subsample`` is
            # the fraction it rounded away, in (-0.5, +0.5] samples.
            # rtp_to_utc can only be evaluated at the integer, so add the
            # fraction back rather than discard it: half a sample is
            # 5.2 µs at 96 kHz, below the 10.4 µs the shift quantises to,
            # but it is what centres the rounding on the true edge
            # instead of on the integer beside it.
            #
            # ``edge_wall_sec`` is radiod's pair below, or the host clock
            # when the pair cannot place the edge (the T4 fallback);
            # either way the arithmetic stays the same.
            def _place(edge_wall_sec):
                firing_instant_sec = (
                    edge_wall_sec
                    + (float(est.edge_subsample) / sr_local)
                    - (result.chain_delay_ns / 1e9)
                )
                deviation_sec = firing_instant_sec - float(named_second)
                shift_samples = int(round(deviation_sec * sr_local))
                disambiguation_ns = int(round(
                    shift_samples * 1e9 / sr_local
                ))
                return (deviation_sec, shift_samples, disambiguation_ns,
                        wrap_chain_delay_ns(
                            result.chain_delay_ns + disambiguation_ns))
            # Sign, because it is easy to get backwards and expensive to
            # get wrong.  The caller re-forms
            # ``result.chain_delay_ns + self._t6_disambiguation_ns`` for
            # itself, so this value is a CORRECTION TO ADD, and the
            # property that must hold once it is added is
            #
            #     raw_wall_time_sec − effective_chain_delay == named_second
            #
            # — the firing instant landing exactly on the second it was
            # named for.  Substituting gives disambiguation = +deviation.
            # A minus sign here puts the firing instant at
            # ``named − deviation``: twice the error, on the wrong side.
            #
            # ⛔ A LOCAL, not self._t6_disambiguation_ns, until every
            # refusal below has had its say.  Writing it here let a
            # REFUSED edge move the clock anyway: the caller folds
            # self._t6_disambiguation_ns into effective_chain_delay, so a
            # missing-reference-cable fold (retention 0.006 — the exact
            # fault criterion 1 exists to catch) could fail the battery
            # and still carry its 30 ms correction downstream.  (The
            # caller no longer LATCHES that value without an anchor —
            # fixed 2026-09-19 — but it still hands it to the archive
            # sidecars, so the local is still the right shape.)
            #
            # Capture the hf-timestd-native anchor against the
            # cascade-NAMED integer second.  The effective chain delay
            # (= result.chain_delay_ns + disambig_ns) is where in that
            # second the edge fell.
            (deviation_sec, shift_samples, disambiguation_ns,
             effective_chain_delay_ns) = _place(raw_wall_time_sec)
            T6_PHYSICAL_CHAIN_DELAY_MAX_NS = 250_000_000
            t4_info = None
            if abs(effective_chain_delay_ns) > T6_PHYSICAL_CHAIN_DELAY_MAX_NS:
                # radiod's pair puts the edge implausibly far from its
                # second.  With no T5, a qualified T4 may place it
                # instead (t4_reference.py); it must name the same
                # second the cascade did, and its answer must clear the
                # same bound.  Otherwise the refusal below stands.
                t4_why = "no T4 path in this recorder"
                _via_t4 = getattr(self, '_t6_edge_utc_via_t4', None)
                if _via_t4 is not None:
                    t4_edge_utc, t4_info = _via_t4(edge_rtp)
                    t4_why = (t4_info or {}).get('refused')
                    if t4_edge_utc is not None:
                        t4_named = int(round(
                            t4_edge_utc
                            + float(est.edge_subsample) / sr_local))
                        cand = _place(t4_edge_utc)
                        if t4_named != int(named_second):
                            t4_why = (
                                f"T4 names second {t4_named} where the "
                                f"cascade named {named_second}")
                            if self._t6_say_once('t4_names_other_second'):
                                logger.warning(
                                    "T6 acquisition: T4 and the coarse "
                                    "cascade name DIFFERENT seconds for "
                                    "one edge (T4 %d, cascade %d).  One "
                                    "of them is wrong by a whole second; "
                                    "not capturing.  (Repeated at most "
                                    "every %.0f s.)", t4_named,
                                    named_second, self.T6_REPEAT_PERIOD_SEC)
                        elif (abs(cand[3])
                              > T6_PHYSICAL_CHAIN_DELAY_MAX_NS):
                            t4_why = (
                                f"T4 also places the edge "
                                f"{cand[3] / 1e6:+.1f} ms from its second")
                        else:
                            if self._t6_say_once('t4_resolved_pair'):
                                logger.warning(
                                    "T6 acquisition: radiod's RTP->UTC "
                                    "pair places the edge %+.1f ms from "
                                    "its second, outside the +-%.0f ms "
                                    "bound; T4 (host sigma %.3f ms, "
                                    "%s) places it %+.3f ms.  Acquiring "
                                    "against T4.  (Repeated at most "
                                    "every %.0f s.)",
                                    effective_chain_delay_ns / 1e6,
                                    T6_PHYSICAL_CHAIN_DELAY_MAX_NS / 1e6,
                                    t4_info['host_sigma_ns'] / 1e6,
                                    t4_info.get('reference_id') or '?',
                                    cand[3] / 1e6,
                                    self.T6_REPEAT_PERIOD_SEC)
                            (deviation_sec, shift_samples,
                             disambiguation_ns,
                             effective_chain_delay_ns) = cand
                            ref_tier = 'T4'
                            t4_why = None
                if t4_why is not None:
                    t4_info = None
                    _note = getattr(
                        self, '_t6_note_acquisition_refusal', None)
                    if _note is not None:
                        _note(effective_chain_delay_ns, t4_why,
                              reference="radiod's pair")
            # Layer B physical-plausibility guard — same rationale as
            # the T5 path; see ``_t6_disambiguate_via_t5_lb1421``.  This
            # is also the battery's criterion 7, kept here and ahead of
            # it: it is the last defence against a gross wrap, and it
            # must refuse before anything downstream reads the value.
            # Throttled: this walk retries every
            # T6_DISAMBIG_RETRY_INTERVAL_SEC while the condition holds,
            # and it logged every retry until 2026-11-01.
            if abs(effective_chain_delay_ns) > T6_PHYSICAL_CHAIN_DELAY_MAX_NS:
                if self._t6_say_once('namer_implausible'):
                    logger.warning(
                        "T6 %s disambig: implied chain_delay %+.1f ms "
                        "exceeds physical-plausibility bound +-%.0f ms — "
                        "sidelobe / phantom-peak capture, or radiod's "
                        "RTP->UTC pair off.  T4 could not resolve it: "
                        "%s.  Not capturing anchor; retrying every "
                        "%.0f s.  (Repeated at most every %.0f s.)",
                        ref_tier, effective_chain_delay_ns / 1e6,
                        T6_PHYSICAL_CHAIN_DELAY_MAX_NS / 1e6, t4_why,
                        getattr(self, 'T6_DISAMBIG_RETRY_INTERVAL_SEC',
                                5.0),
                        self.T6_REPEAT_PERIOD_SEC)
                return

            # Every refusal has now had its say, so the shift may be
            # committed.  Nothing above this line writes recorder state.
            self._t6_disambiguation_ns = disambiguation_ns
            # Provenance, published in the status file's t6_pps block:
            # which reference placed the edge's sub-second, and which
            # one criterion 7 judged.  A T4 resolution carries the host
            # clock's sigma and the arrival-pairing floor beside it.
            # ``placement_t4`` belongs to the PLACEMENT; criterion 7's own
            # reference and its T4 detail ride in ``battery_plausibility``.
            # (One ``t4`` key served both before, so ND published
            # battery_plausibility "T4" beside t4: null whenever the pair
            # placed the edge after T4 had cleared criterion 7.)
            self._t6_acquisition_reference = {
                'second_named_by': getattr(
                    self, '_t6_naming_source', None),
                'placed_by': 'T4' if ref_tier == 'T4' else 'radiod_pair',
                'anchor_tier': str(ref_tier),
                'battery_plausibility': dict(getattr(
                    self, '_t6_battery_placement', None) or {}) or None,
                'placement_t4': (None if t4_info is None else {
                    k: t4_info.get(k) for k in (
                        'host_sigma_ns', 'sigma_ns', 'reference_id',
                        'stratum', 'arrival_age_s')}),
            }

            # ⛔ NO ANCHOR IS BUILT HERE.  This path used to capture a
            # coarse "namer" anchor at named second + placement, which
            # copied radiod's host-clock tie into the anchor and overwrote
            # the authority's own until its next fold block.  Anchors now
            # come only from T6AnchorAuthority._build_anchor (named second
            # + asserted delay - subsample), so acquisition here ACCEPTS
            # and the caller latches once that authority anchor exists.
            from .t6_acquisition_acceptance import T6AcquisitionAcceptance
            self._t6_acquisition_accepted = T6AcquisitionAcceptance(
                named_second_utc_ns=int(named_second) * 1_000_000_000,
                edge_rtp=edge_rtp & 0xFFFFFFFF,
                placement_ns=int(effective_chain_delay_ns),
                reference=str(ref_tier),
            )
            logger.info(
                f"T6 acquisition accepted on the fold's edge: second named "
                f"{named_second} by the coarse cascade; "
                f"{'T4' if t4_info is not None else 'radiod pair'} places "
                f"the edge {effective_chain_delay_ns/1e6:+.3f} ms into it "
                f"(a placement through that tie, not a delay; shift "
                f"{shift_samples} samples from the raw counter phase "
                f"{result.chain_delay_ns} ns); battery passed (sigma "
                f"{verdict.sigma_ms:.4f} ms, plausibility judged on "
                f"{getattr(self, '_t6_battery_plausibility_ref', None)})"
                + (f"; T4 sigma {t4_info['sigma_ns'] / 1e6:.3f} ms (host "
                   f"{t4_info['host_sigma_ns'] / 1e6:.3f} ms + arrival "
                   f"floor)" if t4_info is not None else "")
                + ".  The anchor comes from the T6 authority."
            )
            return True
        except Exception as e:
            logger.warning(f"T6 disambiguation failed: {e}")
        return False

    def _wait_for_chrony_settled(self) -> bool:
        """Block until chrony's Last offset has been below
        ``T6_SETTLE_MAX_OFFSET_S`` for ``T6_SETTLE_REQUIRED_CYCLES``
        consecutive readings.  Returns True if chrony settled within
        the timeout, False if we timed out.

        Capturing the T6 channel anchor when chrony is settled means
        the anchor's system_time is within tens of µs of true UTC.
        The sample-clock arithmetic then preserves that relationship
        forever, so Δ tracks chrony's *current* discipline error rather
        than carrying a permanent baseline shift.  See
        docs/TIMING-PIPELINE-WIRING.md §10.3 for the math.

        Silent no-op when chronyc is unavailable — degraded mode,
        logged once.
        """
        import subprocess as _sub
        try:
            _sub.run(
                ['chronyc', '-h'],
                capture_output=True, timeout=2.0,
            )
        except (FileNotFoundError, OSError, _sub.TimeoutExpired):
            logger.warning(
                "T6 settled-capture gate: chronyc unavailable — "
                "anchor will be captured without verification "
                "(ε_0 may be non-zero, V1 not prevented)"
            )
            return False

        consecutive_settled = 0
        wait_start = time.monotonic()
        deadline = wait_start + self.T6_SETTLE_TIMEOUT_SEC
        logger.info(
            f"T6 settled-capture gate: waiting for chrony "
            f"(threshold |Last offset| <= {self.T6_SETTLE_MAX_OFFSET_S*1e6:.0f} µs, "
            f"need {self.T6_SETTLE_REQUIRED_CYCLES} consecutive readings, "
            f"timeout {self.T6_SETTLE_TIMEOUT_SEC:.0f}s)"
        )
        while time.monotonic() < deadline:
            try:
                proc = _sub.run(
                    ['chronyc', '-n', 'tracking'],
                    capture_output=True, text=True, timeout=5.0,
                )
            except (_sub.TimeoutExpired, OSError) as e:
                logger.debug(f"T6 settled-capture: chronyc tracking failed: {e}")
                time.sleep(self.T6_SETTLE_POLL_SEC)
                consecutive_settled = 0
                continue
            if proc.returncode != 0:
                time.sleep(self.T6_SETTLE_POLL_SEC)
                consecutive_settled = 0
                continue

            last_offset = self._parse_chronyc_last_offset(proc.stdout)
            if last_offset is None:
                logger.debug(
                    "T6 settled-capture: could not parse Last offset from "
                    "chronyc tracking output"
                )
                time.sleep(self.T6_SETTLE_POLL_SEC)
                consecutive_settled = 0
                continue

            if abs(last_offset) <= self.T6_SETTLE_MAX_OFFSET_S:
                consecutive_settled += 1
                logger.info(
                    f"T6 settled-capture: chrony Last offset "
                    f"{last_offset*1e6:+.1f} µs OK "
                    f"({consecutive_settled}/{self.T6_SETTLE_REQUIRED_CYCLES})"
                )
                if consecutive_settled >= self.T6_SETTLE_REQUIRED_CYCLES:
                    elapsed = time.monotonic() - wait_start
                    logger.info(
                        f"T6 settled-capture: chrony settled after "
                        f"{elapsed:.1f}s — proceeding to capture anchor"
                    )
                    return True
            else:
                if consecutive_settled > 0:
                    logger.info(
                        f"T6 settled-capture: chrony Last offset "
                        f"{last_offset*1e6:+.1f} µs > threshold; "
                        f"resetting counter"
                    )
                consecutive_settled = 0
            time.sleep(self.T6_SETTLE_POLL_SEC)

        logger.warning(
            f"T6 settled-capture: timeout after "
            f"{self.T6_SETTLE_TIMEOUT_SEC:.0f}s — proceeding with degraded T6 "
            f"(anchor may inherit non-zero ε_0; will be visible as a "
            f"persistent Δ baseline in authority.json)"
        )
        return False

    @staticmethod
    def _parse_chronyc_last_offset(text: str) -> Optional[float]:
        """Parse `chronyc tracking`'s ``Last offset`` line.

        Returns the offset in seconds (float), or None if unparseable.
        The line format is::

            Last offset     : +0.000000231 seconds
        """
        for line in (text or '').splitlines():
            s = line.strip()
            if s.startswith('Last offset'):
                _, _, val = s.partition(':')
                val = val.strip()
                if not val:
                    return None
                token = val.split()[0]
                try:
                    return float(token)
                except ValueError:
                    return None
        return None

    @staticmethod
    def _t6_fine_settings(t6_cfg: dict) -> dict:
        """Parse + validate the fine-stage/authority keys of
        [timing.t6_pps] (spec: docs/design/T6_ANCHOR_INVERSION_DESIGN.md
        §7).  Raises ValueError on a delay budget outside the ±1 ms
        physical bound — a larger value is absorbing timestamp error,
        not measuring a chain delay, and must refuse loudly."""
        from hf_timestd.core.t6_anchor_authority import (
            DEFAULT_DELAY_BUDGET_NS, DELAY_BUDGET_BOUND_NS,
            FILTER_GROUP_DELAY_BOUND_NS,
        )
        # What a T6 label MEANS (docs/design/CONTENT_TIME_LABELING_CONVENTION.md):
        #   content — the antenna instant.  Only the µs-class analog path
        #     (delay_budget_ns) sits between the antenna and the sample;
        #     everything after the ADC (USB, the 3.24 M-point FFT, filtering,
        #     scheduling) is pipeline LATENCY, not part of the label, so
        #     filter_group_delay_ns is not applied.
        #   legacy — the pre-2026-08-24 arithmetic, which folded a 16.618 ms
        #     constant (calibrated once against T4) into every anchor.
        # Kept as a key so a site can revert in one line, independently of
        # the release that ships the change.
        convention = str(
            t6_cfg.get('labeling_convention', 'content')).strip().lower()
        if convention not in ('content', 'legacy'):
            raise ValueError(
                f"[timing.t6_pps].labeling_convention={convention!r} is not "
                f"one of 'content' | 'legacy' (see "
                f"docs/design/CONTENT_TIME_LABELING_CONVENTION.md)"
            )
        configured_group_delay = int(t6_cfg.get('filter_group_delay_ns', 0))
        s = {
            'labeling_convention': convention,
            'fine_stage_enabled': bool(t6_cfg.get('fine_stage_enabled', True)),
            'fine_fold_seconds': int(t6_cfg.get('fine_fold_seconds', 30)),
            # Default: the TS-1 alone, GPS pulse to injection point, as its
            # designer measured it (P. Elliott WB6CXC, 2026-12-13: 78 ns
            # +/-5).  It was 200 from 2026-08-30 ("under 200 ns in standard
            # injector mode").  The previous 10_000 default originated as a
            # comment in our own config template, was cited back to us as
            # vendor documentation, and over-corrected every anchor by
            # ~9.8 us.  A station that measures its antenna-to-injector run
            # SHOULD set this explicitly: that term enters the sum with the
            # OPPOSITE sign (the injected reference never traverses it), so
            # the site value is d_modulator - d_antenna_to_injector.  See
            # docs/design/TIMING_PROVENANCE_MODEL.md §4.5.
            'delay_budget_ns': int(t6_cfg.get(
                'delay_budget_ns', DEFAULT_DELAY_BUDGET_NS)),
            # Applied only under the legacy convention; the configured value
            # is kept beside it so the operator can see what was retired.
            'filter_group_delay_ns': (
                configured_group_delay if convention == 'legacy' else 0),
            'filter_group_delay_ns_configured': configured_group_delay,
            'edge_period_tolerance_ns': int(
                t6_cfg.get('edge_period_tolerance_ns', 5_000)),
            'fine_coarse_max_ms': float(t6_cfg.get('fine_coarse_max_ms', 5.0)),
            'degraded_unlock_after_sec': float(
                t6_cfg.get('degraded_unlock_after_sec', 600.0)),
        }
        if abs(s['delay_budget_ns']) > DELAY_BUDGET_BOUND_NS:
            raise ValueError(
                f"[timing.t6_pps].delay_budget_ns={s['delay_budget_ns']} "
                f"exceeds the ±1 ms physical bound (analog path + channel-"
                f"filter group delay is µs to sub-ms; see "
                f"docs/design/T6_ANCHOR_INVERSION_DESIGN.md §5)"
            )
        if abs(s['filter_group_delay_ns_configured']) > FILTER_GROUP_DELAY_BOUND_NS:
            raise ValueError(
                f"[timing.t6_pps].filter_group_delay_ns="
                f"{s['filter_group_delay_ns_configured']} exceeds the ±250 ms "
                f"physical bound (radiod channel-filter group delay "
                f"reaches ~150 ms only at the narrowest widths)"
            )
        return s

    # A changed ADC rate restarts the recorder at most once per this much uptime.
    T6_RATE_RESTART_MIN_UPTIME_S = 600.0

    def _probe_adc_rate(self):
        """radiod's ADC rate (frontend.input_samprate), from a poll of a
        channel this recorder already runs; None when there is none to ask
        or radiod does not answer.  Any SSRC's status carries the front end."""
        if getattr(self, 'control', None) is None:
            return None
        ssrcs = [s for s in (getattr(getattr(r, 'channel_info', None), 'ssrc', None)
                             for r in list(getattr(self, 'recorders', {}).values())) if s]
        for ssrc in ssrcs[:3]:
            try:
                rate = adc_rate_from_status(self.control.poll_status(ssrc, timeout=2.0))
            except Exception:                                  # noqa: BLE001
                logger.debug("ADC-rate poll of %08x failed", ssrc, exc_info=True)
                continue
            if rate:
                return rate
        return None

    def _bind_chain_delay_identity(self, p) -> None:
        """Bind the judge's chain-delay store to the pilot T6 tunes."""
        store = getattr(getattr(self, '_offset_judge', None), 'chain_delay_store', None)
        if store is None:
            return
        if getattr(self, '_chain_delay_identity_explicit', False):
            ident = dict(getattr(store, '_identity', {}) or {})   # the operator's own
        else:
            ident = chain_delay_identity_for({'t6_pps': self._t6_config})
            ident['t6_frequency_hz'] = float(p.frequency_hz)
        try:
            store.bind(ident)
        except Exception:
            logger.exception("T6: binding the chain-delay store failed")

    def _log_t6_pilot(self, p) -> None:
        if p.source == "radiod":
            logger.info(f"T6 pilot {p.frequency_hz} Hz: the alias of the TS-1's "
                        f"{p.tx_hz} Hz at radiod's ADC rate {p.adc_hz} Hz")
            if p.disagrees:
                logger.warning(
                    f"T6: [timing.t6_pps] frequency_hz = {p.declared_hz} disagrees with "
                    f"radiod's ADC rate {p.adc_hz} Hz, where the TS-1 pilot sits at "
                    f"{p.frequency_hz} Hz; tuning {p.frequency_hz}.  Update or remove "
                    f"frequency_hz (the RX888 rate has likely changed since setup).")
        elif p.source == "frequency_hz":
            logger.warning(f"T6: radiod's ADC rate could not be read; tuning the declared "
                           f"frequency_hz {p.frequency_hz} Hz unchecked")
        else:
            logger.warning(f"T6: neither radiod's ADC rate nor frequency_hz is available; "
                           f"guessing {p.frequency_hz} Hz, the alias at {p.adc_hz} Hz")

    def _t6_rate_tick(self) -> None:
        """The 60 s tick: ask radiod for its ADC rate, as T6 start does, and
        check the tuned pilot against it.  Not the T6 counter map: that map
        holds its last good value for hours after radiod restarts, which is
        exactly when the rate changes."""
        if getattr(self, '_t6_pilot', None) is None:
            return
        try:
            rate = self._probe_adc_rate()
        except Exception:                                      # noqa: BLE001
            rate = None
        self._check_t6_pilot_rate(rate)

    def _check_t6_pilot_rate(self, rate) -> None:
        """When the alias of the TS-1 at radiod's current rate differs from
        the tuned pilot on two ticks in a row, stop cleanly: systemd
        (Restart=always) starts the recorder again and T6 start-up tunes the
        new alias.  An unreadable rate breaks the run.  Not within
        T6_RATE_RESTART_MIN_UPTIME_S of start, so an unreadable radiod at
        start cannot drive a loop.  A declared pilot that is no TS-1 alias at
        any fleet rate is the operator's own and left alone."""
        p = getattr(self, '_t6_pilot', None)
        if p is None:
            return
        try:
            rate = int(rate or 0)
        except (TypeError, ValueError):
            rate = 0
        if rate < MIN_PLAUSIBLE_ADC_HZ:
            self._t6_rate_mismatches = 0
            return
        if p.source == "frequency_hz" and p.frequency_hz not in pilot_candidates_hz(
                {"tx_hz": p.tx_hz}):
            return
        want = nyquist_alias_hz(p.tx_hz, rate)
        if want == p.frequency_hz:
            self._t6_rate_mismatches = 0
            return
        self._t6_rate_mismatches = getattr(self, '_t6_rate_mismatches', 0) + 1
        if self._t6_rate_mismatches < 2:
            logger.warning(f"T6: radiod reports ADC rate {rate} Hz, where the pilot sits at "
                           f"{want} Hz, not the tuned {p.frequency_hz} Hz; checking again")
            return
        if time.time() - self.start_time < self.T6_RATE_RESTART_MIN_UPTIME_S:
            return
        logger.error(f"T6: radiod's ADC rate is now {rate} Hz; the TS-1 pilot moved from "
                     f"{p.frequency_hz} to {want} Hz.  Stopping so systemd restarts the "
                     f"recorder on the new pilot.")
        self.running = False

    def _register_t6_with_status_listener(self, channel_info) -> None:
        """Wire the T6 channel into ka9q-python's continuous STATUS
        listener so its ``gps_time`` / ``rtp_timesnap`` anchor is
        refreshed in place on every radiod STATUS broadcast.

        Called from ``_start_t6_stream`` (initial wiring) and from
        ``_t6_attempt_recapture`` after the wholesale ChannelInfo swap
        (re-registers the new object so the listener mutates the
        currently-used reference).

        Silent no-op when ka9q-python is older than 3.16 (the listener
        feature is absent) or when ``self.control`` lacks the helper.
        The Layer-3 recapture path is still the source of truth for
        radiod-restart discontinuity recovery; this helper just
        eliminates the slow-drift component between recaptures.
        """
        if channel_info is None or not getattr(channel_info, 'ssrc', 0):
            return
        control = getattr(self, 'control', None)
        if control is None:
            # Bare/mocked recorder (e.g. unit tests that exercise the
            # Layer-3 swap math without a real RadiodControl).
            return
        start_fn = getattr(control, 'start_status_listener', None)
        if start_fn is None:
            # Old ka9q-python (<3.16) — nothing to wire.
            return
        try:
            listener = start_fn()
            listener.register_channel(channel_info)
            logger.info(
                f"T6 channel SSRC {channel_info.ssrc:08x} wired to "
                f"continuous STATUS listener — anchor refresh per "
                f"radiod STATUS broadcast (sub-second cadence)"
            )
        except Exception as e:
            # Listener failures must not break recorder startup —
            # without it the recorder falls back to the legacy 30 s
            # Layer-3 recapture cadence (slow but functional).
            logger.warning(
                f"Failed to wire T6 channel into STATUS listener "
                f"(falling back to Layer-3 cadence): {e}"
            )

    def _t6_on_samples(self, samples, quality):
        """Sample callback for the BPSK PPS stream — feeds the calibrator."""
        self._side_channel_heard('T6')
        # T5 pairing arrival point (P2, audit G5b): record the RTP
        # counter observed "now" so the LB-142x integer second can be
        # paired against the substrate.  Single tuple assignment — safe
        # on the hot path.
        self._t6_note_arrival(quality)
        # Cross-channel counter calibration for the ledger (#42/#43);
        # self-throttled to ~1 Hz.
        self._t6_observe_channel_epochs()
        _cap = getattr(self, '_t6_anomaly', None)
        if _cap is not None:
            try:
                _cap.add(samples)
            except Exception:  # noqa: BLE001
                pass
        # Count radiod block drops on THIS channel.  gap_hourly reads
        # raw-buffer sidecars, T6 is not archived, so without this its
        # losses are invisible to the fleet's only loss metric — hour 07
        # on 2026-08-26 read zero gaps while a T6 capture from that hour
        # held two dropped blocks.
        _zf = getattr(self, '_t6_zero_fill', None)
        if _zf is not None:
            closed = _zf.observe(samples)
            if closed:
                snap = _zf.snapshot()
                # Sample the drop itself, not only drops that went on to
                # break something: capturing solely on T6 anomalies gives
                # P(drop | anomaly) and never P(anomaly | drop).
                self._t6_capture_anomaly("zero-fill")
                now = time.monotonic()
                if now - getattr(self, '_t6_zero_fill_logged', 0.0) > 60.0:
                    self._t6_zero_fill_logged = now
                    logger.warning(
                        "T6 BLOCK DROP: %d run(s) closed this batch; run "
                        "total %d runs / %d blocks / %d zero samples, "
                        "longest %d samples (%.0f ms). radiod zero-fills a "
                        "dropped block, so the counter stays continuous and "
                        "byte counts read 100%% — these zeros are the only "
                        "honest evidence.",
                        closed, snap['runs'], snap['blocks'],
                        snap['zero_samples'], snap['longest_run_samples'],
                        snap['longest_run_samples'] / 96.0,
                    )
        # One-shot smoke log on the first batch so the journal records
        # whether quality.last_rtp_timestamp is flowing in shared mode.
        # Same hook helps confirm legacy-mode startup health.
        if not getattr(self, '_t6_first_sample_logged', False):
            mode = 'shared MultiStream' if self._use_shared_multistream else 'dedicated RadiodStream'
            # Dump radiod-granted channel encoding alongside what we asked
            # for. The two can differ — radiod silently downgrades some IQ
            # configurations (high sample rate + wide filter) from F32 to S16.
            # Pre-ka9q-python 3.14.3 this caused parse_rtp_samples to decode
            # the bytes with the wrong dtype and produce NaN-poisoned input
            # (root cause of TSL3-dark on bee1 2026-05-15). Fixed upstream;
            # this log line is kept so the next time the encodings disagree
            # the journal records it instantly.
            ci = self._t6_channel_info
            requested = self._t6_config.get('encoding', 4)
            granted = getattr(ci, 'encoding', None) if ci is not None else None
            sample_dtype = getattr(samples, 'dtype', None)
            logger.info(
                f"T6 BPSK PPS first samples: {mode}, "
                f"len={len(samples)}, dtype={sample_dtype}, "
                f"last_rtp_timestamp={getattr(quality, 'last_rtp_timestamp', None)}, "
                f"requested_encoding={requested}, granted_encoding={granted}, "
                f"channel_info={ci}"
            )
            self._t6_first_sample_logged = True

        # Diagnostic — count NaN / inf in upstream samples.
        # T6 has gone repeatedly dark with phase_rad=+nan tracing back to
        # NaN in the IQ input itself; this counter pinpoints when and how
        # often. Logged on state transition (clean→bad, bad→clean) plus a
        # periodic summary every 60 s while bad, so the journal isn't
        # flooded but every NaN onset is captured. Remove once root cause
        # is identified and fixed upstream.
        if len(samples) > 0:
            import numpy as _np
            n_total = 2 * len(samples)
            re = samples.real
            im = samples.imag
            n_nan = int(_np.sum(_np.isnan(re))) + int(_np.sum(_np.isnan(im)))
            n_inf = int(_np.sum(_np.isinf(re))) + int(_np.sum(_np.isinf(im)))
            bad_now = (n_nan + n_inf) > 0
            prev_bad = getattr(self, '_t6_input_bad', False)
            prev_summary_wall = getattr(self, '_t6_input_summary_wall', 0.0)
            wall = time.monotonic()
            if bad_now and not prev_bad:
                amp = _np.abs(samples)
                finite_amp = amp[_np.isfinite(amp)]
                amp_min = float(finite_amp.min()) if finite_amp.size else float('nan')
                amp_max = float(finite_amp.max()) if finite_amp.size else float('nan')
                logger.warning(
                    f"T6 input BAD onset: nan={n_nan}/{n_total} inf={n_inf}/{n_total} "
                    f"len={len(samples)} ssrc={getattr(quality, 'ssrc', None)} "
                    f"rtp={getattr(quality, 'last_rtp_timestamp', None)} "
                    f"finite_amp_min={amp_min:.3g} max={amp_max:.3g}"
                )
                self._t6_input_summary_wall = wall
            elif (not bad_now) and prev_bad:
                logger.info(
                    f"T6 input CLEAN resumed: len={len(samples)} "
                    f"ssrc={getattr(quality, 'ssrc', None)} "
                    f"rtp={getattr(quality, 'last_rtp_timestamp', None)}"
                )
            elif bad_now and (wall - prev_summary_wall) >= 60.0:
                logger.warning(
                    f"T6 input still BAD: nan={n_nan}/{n_total} inf={n_inf}/{n_total} "
                    f"len={len(samples)} ssrc={getattr(quality, 'ssrc', None)} "
                    f"rtp={getattr(quality, 'last_rtp_timestamp', None)}"
                )
                self._t6_input_summary_wall = wall
            self._t6_input_bad = bad_now

        self._t6_watch_slips(samples, quality)

        # Before the calibrator sees the batch: a lock from radiod's last
        # RTP counter must not meet samples from the new one.
        try:
            self._t6_check_radiod_counter()
            self._t6_drop_lock_on_new_counter()
        except Exception as e:  # noqa: BLE001 — never stop the sample path
            if not getattr(self, '_t6_counter_check_warned', False):
                self._t6_counter_check_warned = True
                logger.error("T6 radiod-counter check failed (logged once): "
                             "%s", e, exc_info=True)

        result = self._t6_calibrator.process_samples(
            samples, resolve_batch_rtp(quality)
        )

        # T6 anchor inversion (spec §2, §4): feed the fine stage with
        # every batch, seed its coarse offset from the calibrator's
        # locked chain_delay, and drive the authority state machine
        # off any resulting sub-sample edge estimate.  Failures here
        # MUST NOT affect the main calibrator/disambiguation path —
        # this is a parallel, higher-precision observable layered on
        # top of the proven MF cascade, not a replacement for it (yet).
        fine_stage = getattr(self, '_t6_fine_stage', None)
        if fine_stage is not None:
            try:
                # ``_chain_delay_samples`` is ``edge_rtp_full %
                # sample_rate`` — the RTP domain.  Both the fine stage
                # (which translates into its own fold domain per block)
                # and the authority (which converts estimates back via
                # edge_rtp) speak that domain, so this value is handed
                # over untranslated.  See the domain note in
                # ``bpsk_edge_fine_stage``: they are NOT interchangeable
                # and mixing them mis-places the ±6 ms search window by
                # an arbitrary per-start amount.
                coarse = self._t6_calibrator._chain_delay_samples
                if result is not None and result.locked and coarse is not None:
                    fine_stage.set_coarse_offset_samples(coarse)
                else:
                    # The MF is not standing behind a position right now.
                    # Drop its window rather than search a stale one, and
                    # let the fold acquire on its own — the MF is a
                    # witness for fine_coarse, no longer a veto.
                    fine_stage.clear_coarse_offset()
                    coarse = None
                fine = fine_stage.process_samples(
                    samples, resolve_batch_rtp(quality))
                if fine is not None:
                    self._t6_last_fine_est = fine
                    # Named once per block: the battery's placement and
                    # the authority below both need the second, and
                    # naming twice would report its disagreements twice.
                    self._t6_block_named = (
                        int(fine.edge_rtp),
                        self._t6_name_integer_second(fine.edge_rtp))
                    # A fold block just landed: this is the ONLY cadence
                    # at which the battery's run-of-blocks criteria can
                    # be assembled.  See _t6_evaluate_battery.
                    self._t6_evaluate_battery(fine, result)
                if fine is not None and self._t6_authority is not None:
                    named = self._t6_block_named[1]
                    # §5.3: a functional T6 is the bench, the namer the
                    # thing checked.  This is advisory — same shape as
                    # `_t6_evaluate_battery` above — so it gets its OWN
                    # inner try/except: the outer guard on this whole
                    # block would otherwise abort the authority call
                    # below for this batch too, which is the route by
                    # which T6 actually asserts.
                    try:
                        self._t6_check_named_second(fine.edge_rtp, named)
                    except Exception as e:
                        if self._t6_say_once('named_second_check_failed'):
                            logger.error(
                                "T6 named-second crosscheck failed (will "
                                "retry each fold block, logged once): %s",
                                e, exc_info=True)
                    decision = self._t6_authority.on_fine_estimate(
                        fine, coarse, named)
                    # Step 2: hand the edge to the archive writers, in each
                    # writer's own counter space.  Only when the authority
                    # ACCEPTED it — a rejected estimate must never reach the
                    # measurement that judges the anchor.  Changes no stored
                    # boundary while boundary_on_pulse stays off.
                    try:
                        accepted = getattr(decision, 'state', None)
                        from hf_timestd.core.t6_anchor_authority import (
                            T6AuthorityState)
                        self._feed_pulse_edge_to_writers(
                            fine if accepted == T6AuthorityState.AUTHORITATIVE
                            else None)
                    except Exception:  # noqa: BLE001 — never disturb recording
                        pass
                    # Spec §3.3: demotion follows N consecutive blocks
                    # that fail their fit OR are rejected for
                    # edge_period.  The stage sees only the first half;
                    # the verdict lives here, so report it.  A position
                    # that fits cleanly every block while violating
                    # edge_period would otherwise be tracked all the way
                    # through AUTHORITATIVE → DEGRADED → UNLOCKED and
                    # re-installed on the next acquisition.  The stage
                    # filters on edge_period itself — fine_coarse is the
                    # demoted MF witness disagreeing, deliberately
                    # non-fatal now.
                    fine_stage.note_authority_violations(decision.violations)
                    self._t6_apply_authority_decision(decision)
            except Exception as e:
                if not getattr(self, '_t6_fine_warned', False):
                    logger.error(
                        f"T6 fine stage failed (will retry each batch, "
                        f"logged once): {e}", exc_info=True)
                    self._t6_fine_warned = True

            # Liveness (spec §6).  Everything above is edge-triggered on
            # a fine estimate.  If estimates stop arriving while the MF
            # stays locked — discarded fold blocks, a mis-seeded window
            # finding no crossing, the handler above swallowing every
            # batch — no branch above ever runs again and the authority
            # would hold AUTHORITATIVE with a frozen anchor still
            # feeding chrony (detect-and-stall, forbidden by the spec).
            # DELIBERATELY OUTSIDE the try above: the swallowed-exception
            # case is precisely the one this must survive.
            authority = getattr(self, '_t6_authority', None)
            if authority is not None:
                try:
                    self._t6_check_counter_step()
                    stale = authority.on_tick()
                    if stale is not None:
                        self._t6_apply_authority_decision(stale)
                except Exception as e:
                    if not getattr(self, '_t6_liveness_warned', False):
                        logger.error(
                            f"T6 authority liveness tick failed (logged "
                            f"once): {e}", exc_info=True)
                        self._t6_liveness_warned = True

        # Stuck-recovery: cascade gate in the MF calibrator can keep
        # pps_consecutive pinned at 0 indefinitely if the underlying
        # operating point genuinely moved (e.g., Costas walked to a
        # different π-stable lock).  result.locked stays False, the
        # wrap-rejection / step-recovery branch is gated on
        # result.locked and never fires.  Detect this by tracking
        # wall time since the last locked cycle: if it exceeds the
        # timeout while we had previously been locked, reset the
        # calibrator + disambiguation state so the next cycle hits
        # initial-accept at the current peak position.
        wall_now = time.monotonic()
        if result is not None and result.locked:
            self._t6_last_locked_wall = wall_now
            # "The MF has been locked at least once."  This used to be
            # read off `_t6_last_chain_delay_ns is not None`, which was
            # a fair proxy while that latched on the first locked cycle.
            # It no longer does -- it now latches only once an anchor is
            # captured, ~90 s later -- so the stuck-recovery condition
            # gets its own flag rather than inheriting a meaning the
            # variable stopped carrying.  Without it, a calibrator that
            # pinned itself unlocked during the battery's accumulation
            # window would never be reset.
            self._t6_mf_ever_locked = True
        elif self._t6_last_locked_wall is None:
            # First sample after init — start the timer.
            self._t6_last_locked_wall = wall_now
        elif ((getattr(self, '_t6_mf_ever_locked', False)
               or self._t6_last_chain_delay_ns is not None)
                and (wall_now - self._t6_last_locked_wall)
                    > self.T6_STUCK_TIMEOUT_SEC):
            stuck_for = wall_now - self._t6_last_locked_wall
            logger.warning(
                f"T6 calibrator stuck unlocked for {stuck_for:.1f}s "
                f"(> {self.T6_STUCK_TIMEOUT_SEC:.0f}s threshold). "
                f"Resetting calibrator + disambiguation; will re-acquire "
                f"at current operating point."
            )
            self._t6_forget_lock("calibrator stuck unlocked")
            self._t6_last_locked_wall = wall_now

        if result is not None and result.locked:
            # Wrap-rejection: refuse jumps > 10 ms from the last accepted
            # value. 10 ms is well above natural sample-quantization
            # wobble (62.5 us at 16 kHz) and well above legitimate
            # multi-sample drift in the calibrator's chosen edge
            # position (~2-5 ms typical over hours), but well below the
            # half-second wrap value (~322 ms) the algorithm produces
            # when a noise edge displaces the reference. The earlier
            # 1 ms threshold was too tight; observed-on-bee1 calibrator
            # drift of 2.5 ms in 30 min triggered constant rejections.
            WRAP_THRESHOLD_NS = 10_000_000
            if self._t6_last_chain_delay_ns is None:
                # Throttle: while the Layer B guard below is refusing
                # implausible values, this branch re-runs on every locked
                # sample batch (~25 Hz at 96 k / 3720-sample batches) and
                # each walk shells out to chronyc and emits 3 log lines.
                # One walk per T6_DISAMBIG_RETRY_INTERVAL_SEC is plenty.
                # The very first walk is never delayed
                # (_t6_last_disambig_walk_wall is None).
                #
                # ⚠ WIDENED with the acquisition fix below, from "only
                # while the plausibility guard is refusing" to "whenever
                # the gate is open".  The gate now stays open until an
                # anchor is actually captured -- about 90 s -- and this
                # branch re-runs on every locked batch, ~50/s at 96 kHz
                # with 1920-sample batches.  Measured 2026-09-19 without
                # the widening: 3,005 walks in 95 s of stream, each one
                # asking the T5 probe.  That is the persistent-condition
                # flood this project keeps rediscovering, and trading an
                # unacquirable T6 for it would be no trade at all.
                #
                # ⚠ THE COST, stated plainly: a throttled cycle returns
                # before the HPPS/SHM push below, so during the
                # acquisition window the feed runs at one edge per
                # T6_DISAMBIG_RETRY_INTERVAL_SEC rather than one per
                # second.  That window is bounded (it ends at the first
                # captured anchor, ~90 s after first lock, once per
                # boot), chrony adjudicates over many samples, and before
                # this fix the window did not exist only because the gate
                # was latching shut on a walk that had captured nothing.
                # A suspected counter step leaves the lock where the edge
                # used to be.  Disambiguating that lock now would capture
                # the stale anchor all over again; wait until the fold
                # confirms the step and re-homes the lock (or clears it).
                if getattr(self._t6_calibrator, 'step_suspected', False) is True:
                    return
                if (self._t6_last_disambig_walk_wall is not None
                        and (time.monotonic()
                             - self._t6_last_disambig_walk_wall)
                            < self.T6_DISAMBIG_RETRY_INTERVAL_SEC):
                    return
                self._t6_last_disambig_walk_wall = time.monotonic()
                # First stable lock — disambiguate WHICH whole sample is the
                # real PPS edge.
                #
                # Chain-delay persistence is retired on the T6 path
                # (spec §6): under the anchor inversion no ms-scale
                # fitted state exists to persist across restarts — the
                # fine stage + authority re-derive the anchor from
                # scratch in ~fine_fold_seconds after every re-lock, so
                # this branch goes straight to the timing-tier cascade
                # instead of consulting a persisted value.  A store
                # file left over from a pre-inversion build is ignored
                # (logged once at INFO, not silently).
                sr_local = self._t6_calibrator.sample_rate
                if not getattr(self, '_t6_mf_store_leftover_logged', False):
                    # The path the retired bpsk_chain_delay_store wrote.
                    _leftover_path = Path(
                        "/var/lib/timestd/bpsk_mf_chain_delay.json")
                    if _leftover_path.exists():
                        logger.info(
                            f"T6: leftover chain-delay store "
                            f"{_leftover_path} found on disk but ignored "
                            f"— persistence retired on the T6 path "
                            f"(spec §6); re-lock re-derives from scratch."
                        )
                    self._t6_mf_store_leftover_logged = True
                # Disambiguate against the timing-tier hierarchy: T5
                # (LB-1421 NMEA over USB) — direct GPS reference, no
                # chrony detour.  Falls through to T4 if T5 isn't wired
                # or the reading is unavailable.  Sigma sanity check
                # (in the tier helpers): reject any reference whose
                # sigma is larger than the half-second-wrap value we're
                # trying to disambiguate against (250 ms).
                # ⛔ Identity, not truthiness.  The question below is
                # "did THIS attempt capture an anchor", and the authority
                # can be holding one already (it re-captures on its own
                # at AUTHORITATIVE while this gate is still open).  A
                # bare `is not None` would read that standing anchor as
                # this attempt's success and latch the gate shut on it.
                _anchor_before = getattr(self, '_t6_native_anchor', None)
                _dpath = "t5-lb1421"
                if self._t6_disambiguate_via_t5_lb1421(result):
                    _captured = (self._t6_native_anchor is not None
                                 and self._t6_native_anchor
                                 is not _anchor_before)
                else:
                    _accepted = bool(
                        self._t6_disambiguate_via_external_reference(result))
                    _dpath = "external-ref"
                    if (_accepted and (getattr(
                            self, '_t6_acquisition_reference', None)
                            or {}).get('placed_by') == 'T4'):
                        _dpath = "external-ref:T4"
                    # The external path builds no anchor; it latches on
                    # the T6 authority's, which the fold-block path
                    # installs at AUTHORITATIVE.  Accepted before the
                    # authority gets there: the gate stays open.
                    _auth_anchor = getattr(self, '_t6_native_anchor', None)
                    _captured = (_accepted and _auth_anchor is not None
                                 and getattr(_auth_anchor,
                                             'captured_via_tier',
                                             None) == 'T6')
                    if (_accepted and not _captured
                            and self._t6_say_once('acceptance_awaits_authority')):
                        logger.info(
                            "T6 acquisition accepted, awaiting the anchor "
                            "authority: no AUTHORITATIVE anchor yet, so the "
                            "gate stays open and the walk retries.  "
                            "(Repeated at most every %.0f s.)",
                            self.T6_REPEAT_PERIOD_SEC)
                self._t6_disambig_path = _dpath
                self._t6_disambig_detail = ""
                # ⛔ NOTHING TO JUDGE WITHOUT AN ACQUISITION.  This guard
                # used to run on every walk, and when the walk captured
                # nothing the disambiguation stood at zero, so it judged
                # the matched filter's RAW phase -- the edge's position in
                # radiod's RTP counter, whose origin radiod draws afresh at
                # each start.  WB6CXC-7 (2026-11-01) logged "effective
                # +341.1 ms exceeds +-250 ms" on a sound edge and ran on T2.
                # Criterion 7 now judges a real placement (see
                # _t6_pre_acquisition_placement) and records its own
                # refusals; an uncaptured walk simply holds.
                if not _captured:
                    if self._t6_say_once('acquisition_holding'):
                        logger.info(
                            "T6 acquisition holding: the disambiguation "
                            "walk captured no anchor this cycle, so the "
                            "gate stays OPEN and the walk retries every "
                            "%.0f s.  The reason is logged separately by "
                            "the walk itself (no fine estimate, no battery "
                            "verdict, a refused battery, or an unnamed "
                            "second).  (Repeated at most every %.0f s.)",
                            self.T6_DISAMBIG_RETRY_INTERVAL_SEC,
                            self.T6_REPEAT_PERIOD_SEC)
                    return
                # Apply the committed disambiguation and lock in.
                effective = wrap_chain_delay_ns(
                    result.chain_delay_ns + self._t6_disambiguation_ns)
                # ---- #7 defect 2 instrumentation ----
                # Fires only at initial accept, so it is not a hot path.
                # The question this answers: raw is measured to ~80 ns, yet
                # pps_firing_utc lands 80 ms off an integer second on every
                # edge.  A GPS PPS fires ON the second, so `effective` is
                # wrong by that residual -- this shows which path chose it
                # and from what input.  Note neither path constrains the
                # shift to a whole wrap period; both can land anywhere.
                try:
                    _sr_i = int(self._t6_calibrator.sample_rate)
                    # Throttled per distinct raw value, QUANTISED to the
                    # microsecond: a disambiguation that MOVES is news and
                    # prints at once; jitter within a microsecond is not.
                    #
                    # ⛔ Keyed on the raw nanoseconds first, which defeated
                    # itself — DASI-009's value jitters ~100 ns cycle to cycle
                    # (443218595, 443218624, 443218668, 443218698), so every
                    # cycle was a fresh key and the throttle only took 12
                    # lines/min to 8. A wrap error is half a second; anything
                    # worth an immediate line is microseconds at the very
                    # finest.
                    if self._t6_say_once(
                            f'disambig_dump:{result.chain_delay_ns // 1000}'):
                        logger.warning(
                            "T6 DISAMBIG: path=%s raw=%d ns (%.6f ms) "
                            "disambig=%d ns (%.6f ms) placement=%d ns "
                            "(%.6f ms) | shift/wrap=%.4f shift/sample=%.2f | %s",
                            getattr(self, '_t6_disambig_path', 'fallthrough'),
                            result.chain_delay_ns,
                            result.chain_delay_ns / 1e6,
                            self._t6_disambiguation_ns,
                            self._t6_disambiguation_ns / 1e6,
                            effective,
                            effective / 1e6,
                            # A legitimate wrap resolution is a whole number of
                            # template periods (half-second for the MF).  A
                            # non-integer here means the shift is not a wrap
                            # correction at all.
                            self._t6_disambiguation_ns / 500_000_000.0,
                            self._t6_disambiguation_ns * _sr_i / 1e9,
                            getattr(self, '_t6_disambig_detail', ''),
                        )
                except Exception:
                    pass
                # ---- end instrumentation ----
                # Physical-plausibility guard at initial accept, on the
                # PLACEMENT acquisition just committed -- the last check
                # before anything is locked, pushed to SHM, or written to
                # archive metadata.  Both capture paths already refuse an
                # implausible placement, so this firing means one of them
                # let one through.
                if abs(effective) > _T6_PLACEMENT_MAX_NS:
                    self._t6_initial_accept_rejections += 1
                    n = self._t6_initial_accept_rejections
                    if n == 1 or n % 60 == 0:
                        logger.warning(
                            f"T6 initial accept REFUSED: the captured "
                            f"placement {effective/1e6:+.1f} ms exceeds "
                            f"the physical-plausibility bound ±"
                            f"{_T6_PLACEMENT_MAX_NS/1e6:.0f} ms "
                            f"(raw={result.chain_delay_ns} ns, "
                            f"disambig={self._t6_disambiguation_ns} ns, "
                            f"consecutive refusals={n}).  A capture path "
                            f"let an implausible placement through; not "
                            f"locking, retrying on the next walk."
                        )
                    self._t6_disambiguation_ns = 0
                    return
                self._t6_initial_accept_rejections = 0
                effective_chain_delay = effective
                # ⛔ LATCH ONLY ON A CAPTURED ANCHOR.  This assignment
                # closes the acquisition gate: the branch above runs only
                # while _t6_last_chain_delay_ns is None, and nothing but
                # an abnormal event (stuck-recovery, step-recovery, a
                # stale-lock abandonment, an authority UNLOCK) reopens
                # it.  It used to run unconditionally, and the arithmetic
                # of that is fatal to the whole design: the matched
                # filter locks after about ten edges (~10 s), the first
                # fold block lands at K = 30 s, and the battery needs
                # three blocks (~90 s).  So acquisition was entered ONCE,
                # at t ~ 10 s, with no fine estimate in hand; it logged
                # 'no_fine_estimate' and returned; and this line shut the
                # gate anyway.  T6 could then never acquire on a healthy
                # station -- the exact outcome the acceptance-criteria
                # work exists to end.
                #
                # So latch only when THIS attempt captured an anchor.
                # The gate then stays open, one walk per
                # T6_DISAMBIG_RETRY_INTERVAL_SEC (throttled above), until
                # the battery has produced a passing verdict and either
                # disambiguation path has taken an anchor on it -- which
                # is what T6_ACCEPTANCE_CRITERIA.md §3.2.1 has claimed
                # all along.
                if _captured:
                    self._t6_last_chain_delay_ns = effective
                    self._t6_clear_acquisition_refusal(
                        "T6 acquired (anchor via "
                        f"{getattr(self._t6_native_anchor, 'captured_via_tier', '?')}"
                        f", edge placed {effective / 1e6:+.3f} ms into its "
                        f"second)")
                    # ``effective`` is where the accepting reference put
                    # the edge in its second -- radiod's host-clock tie or
                    # T4 -- not a chain delay; the anchor applies the
                    # asserted delay instead.
                    logger.info(
                        f"T6 initial accept: edge placed "
                        f"{effective / 1e6:+.3f} ms into its named second "
                        f"(raw counter phase {result.chain_delay_ns} ns + "
                        f"disambiguation {self._t6_disambiguation_ns} ns)"
                    )
            elif abs(wrap_chain_delay_ns(
                    (result.chain_delay_ns + self._t6_disambiguation_ns)
                    - self._t6_last_chain_delay_ns)) > WRAP_THRESHOLD_NS:
                # Suspicious jump — log once per burst and use the
                # last-accepted chain_delay for downstream propagation.
                # Falling through (rather than `return`-ing early) keeps
                # TSL3's SHM updates flowing with the proven-good value
                # so chrony does not lose Reach during a wrap event.
                self._t6_wrap_rejections += 1
                self._t6_recent_raw.append(result.chain_delay_ns)
                # A rejected raw means the lock is already in question.
                # Ask whether GPS still corroborates the LOCK itself --
                # step-recovery below only ever judges the candidate.
                self._t6_check_stale_lock()
                if self._t6_last_chain_delay_ns is None:
                    return
                # Step-recovery: if rejected raws cluster tightly across a
                # full window, the calibrator has truly re-locked at a new
                # operating point (not a transient noise wrap).  Drop the
                # disambiguation/lock state so the next cycle hits
                # initial-accept and re-references against the timing
                # tier hierarchy.
                if (len(self._t6_recent_raw) >= self.T6_STEP_RECOVERY_WINDOW
                        and (max(self._t6_recent_raw) - min(self._t6_recent_raw))
                            < self.T6_STEP_RECOVERY_TIGHT_NS):
                    spread_ns = max(self._t6_recent_raw) - min(self._t6_recent_raw)
                    median_raw = sorted(self._t6_recent_raw)[
                        self.T6_STEP_RECOVERY_WINDOW // 2
                    ]
                    # T5 sanity check (NEW 2026-05-23): step-recovery's
                    # tight-cluster rule is fooled by packet-loss
                    # zero-fill regions that produce phantom edges
                    # ~0.5 s away from the real polarity flip (the MF's
                    # boxcar template has a sidelobe at ±0.5 s).  On
                    # 2026-05-23 10:10 UTC this caused HPPS to walk
                    # 216 ms after a "Lost packet recovery: gap=11520
                    # samples" event.  With T5 wired we can verify the
                    # new operating point against GPS truth before
                    # accepting it.
                    t5_implied = self._t5_implied_effective_chain_delay()
                    # Diagnostic only (AC0G-B4 2026-08-25) — no branch
                    # change.  The REJECTED line below states t5_implied
                    # and the old lock but never the candidate the
                    # cluster implies, so the journal cannot separate the
                    # two ways this branch is reached: a boxcar sidelobe
                    # (candidate ~±0.5 s from GPS — the 2026-05-23
                    # phantom, holding is CORRECT) from a stale lock
                    # (candidate AGREES with GPS — holding is wrong, and
                    # nothing in this state machine re-validates the lock
                    # itself).  B4 sat here at ~1 Hz for hours with raw
                    # pinned at 546,963,700 ns against a 225,754,278 ns
                    # lock and no way to tell which.
                    candidate_effective = wrap_chain_delay_ns(
                        median_raw + self._t6_disambiguation_ns
                    )
                    logger.warning(
                        "T6 step-recovery candidate: raw_median=%d ns, "
                        "disamb=%d ns, candidate_effective=%d ns, "
                        "t5_implied=%s ns, locked=%s ns, "
                        "candidate_minus_t5=%s ns, spread=%d ns "
                        "(candidate agreeing with T5 ⇒ the LOCK is the "
                        "stale one; candidate ~±0.5 s from T5 ⇒ sidelobe "
                        "phantom and holding is correct)",
                        median_raw,
                        self._t6_disambiguation_ns,
                        candidate_effective,
                        "None" if t5_implied is None else "%.0f" % t5_implied,
                        self._t6_last_chain_delay_ns,
                        "None" if t5_implied is None
                        else "%+d" % wrap_chain_delay_ns(
                            int(candidate_effective - t5_implied)),
                        spread_ns,
                    )
                    if (t5_implied is not None
                            and self._t6_last_chain_delay_ns is not None
                            and abs(wrap_chain_delay_ns(
                                t5_implied - self._t6_last_chain_delay_ns))
                                > self.T6_STEP_RECOVERY_T5_SANITY_NS):
                        # T5 says the physical chain_delay has NOT
                        # actually changed; the cluster is a phantom.
                        # Reject the step-recovery and keep the lock.
                        logger.warning(
                            f"T6 step-recovery REJECTED by T5 sanity: "
                            f"candidate would set effective ~ "
                            f"{t5_implied:.0f} ns, old locked = "
                            f"{self._t6_last_chain_delay_ns} ns, "
                            f"disagreement = "
                            f"{wrap_chain_delay_ns(int(t5_implied - self._t6_last_chain_delay_ns)):+d} ns "
                            f"(threshold ±{self.T6_STEP_RECOVERY_T5_SANITY_NS} ns). "
                            f"Phantom edge from packet-loss zero-fill or "
                            f"matched-filter sidelobe.  Holding old lock; "
                            f"clearing recent_raw to give the calibrator "
                            f"a fresh window to relock on the true edge."
                        )
                        self._t6_recent_raw.clear()
                        self._t6_wrap_rejections = 0
                        effective_chain_delay = self._t6_last_chain_delay_ns
                        self._t6_capture_anomaly("step-recovery-refused")
                    else:
                        if t5_implied is None:
                            sanity_msg = "T5 unavailable"
                        else:
                            sanity_msg = (
                                f"T5 confirms: candidate effective "
                                f"~ {t5_implied:.0f} ns vs old "
                                f"{self._t6_last_chain_delay_ns} ns "
                                f"(within ±{self.T6_STEP_RECOVERY_T5_SANITY_NS} ns)"
                            )
                        logger.warning(
                            f"T6 chain_delay step accepted after "
                            f"{self.T6_STEP_RECOVERY_WINDOW} consistent rejections "
                            f"(spread={spread_ns} ns < "
                            f"{self.T6_STEP_RECOVERY_TIGHT_NS} ns, "
                            f"median raw={median_raw} ns, "
                            f"old locked={self._t6_last_chain_delay_ns} ns; "
                            f"{sanity_msg}). "
                            f"Resetting lock for re-disambiguation on next cycle."
                        )
                        effective_chain_delay = self._t6_last_chain_delay_ns
                        # Propagate the unlock to the T6 authority exactly
                        # as stuck-recovery does (Finding 2): without
                        # this, the T5 cascade below re-derives the
                        # legacy anchor via a fresh disambiguation walk
                        # while the authority still holds AUTHORITATIVE
                        # off the old fine-stage estimate, then the fine
                        # stage silently re-installs its own anchor with
                        # no state transition logged — the anchor (and
                        # pps_firing_utc pushed to chrony) steps by the
                        # full coarse chain delay twice with nothing
                        # exposed.  Reset the fine stage too so it
                        # re-acquires cleanly against the new operating
                        # point instead of localising against a stale
                        # fold window.
                        if getattr(self, '_t6_authority', None) is not None:
                            self._t6_apply_authority_decision(
                                self._t6_authority.on_mf_unlock())
                        if getattr(self, '_t6_fine_stage', None) is not None:
                            self._t6_fine_stage.reset()
                            # Repudiate the tracked position too —
                            # reset() spares it, so without this the
                            # stage re-installs the operating point the
                            # step-recovery just admitted was stale.
                            self._t6_fine_stage.clear_own_offset()
                        self._t6_battery_forget_run("step recovery")
                        self._t6_last_chain_delay_ns = None
                        self._t6_disambiguation_ns = 0
                        self._t6_wrap_rejections = 0
                        self._t6_recent_raw.clear()
                else:
                    if self._t6_wrap_rejections == 1 or self._t6_wrap_rejections % 60 == 0:
                        logger.warning(
                            f"T6 chain_delay jump rejected: "
                            f"new={result.chain_delay_ns} ns, "
                            f"last_accepted={self._t6_last_chain_delay_ns} ns, "
                            f"delta={wrap_chain_delay_ns(result.chain_delay_ns - self._t6_last_chain_delay_ns)} ns "
                            f"(threshold {WRAP_THRESHOLD_NS} ns); "
                            f"rejections={self._t6_wrap_rejections}"
                        )
                    effective_chain_delay = self._t6_last_chain_delay_ns
            else:
                # Within tolerance — accept and update reference.
                # NOTE (2026-05-06): a previous version of this branch
                # continuously slewed `_t6_disambiguation_ns` toward T3
                # via a slow IIR.  Removed because it made T6 a
                # noise-reduced *follower* of T3 instead of an
                # independent timing authority.  T6 is the highest-
                # quality timing source available (LB-1421 GPSDO via
                # TS1, MF precision ~150 ns); it should NOT be tracked
                # against any lower-quality reference.  The one-shot
                # disambiguation at first lock is the only place we use
                # an external reference, and that's only to resolve
                # which integer GPS second the edge belongs to.
                self._t6_last_chain_delay_ns = result.chain_delay_ns + self._t6_disambiguation_ns
                self._t6_wrap_rejections = 0
                self._t6_recent_raw.clear()
                effective_chain_delay = self._t6_last_chain_delay_ns

            # Record BPSK metadata in archive sidecars.  Per the
            # architectural separation (chain_delay is metrology, not
            # transport), we no longer set chain_delay_correction_ns on
            # the recorder ChannelInfos — that would silently invoke
            # ka9q's rtp_to_wallclock subtraction.  Instead, we hand the
            # value to each archive writer to record in metadata; archive
            # wall_times stay raw (RTP-derived without chain_delay), and
            # downstream readers apply the correction if they want UTC
            # alignment.  Pre-2026-05 archives lacked this metadata field
            # and had chain_delay applied at write time — readers should
            # treat absence as "applied=True".
            #
            # ⛔ The ASSERTED delay the authority's anchor applies, never
            # ``effective_chain_delay``: that figure is where radiod's
            # host-clock tie placed the edge in its second (raw counter
            # phase + disambiguation), not a delay, and on WB6CXC-7 it
            # read -166.9 ms one start and +13.3 ms the next for one
            # cable.  None while no authority exists.
            _auth = getattr(self, '_t6_authority', None)
            _asserted_ns = (
                None if _auth is None else
                int(getattr(_auth, 'delay_budget_ns', 0) or 0)
                + int(getattr(_auth, 'filter_group_delay_ns', 0) or 0))
            for desc, recorder in self.recorders.items():
                writer = getattr(recorder, 'archive_writer', None)
                if writer is not None and hasattr(writer, 'set_bpsk_metadata'):
                    writer.set_bpsk_metadata(
                        chain_delay_ns=_asserted_ns,
                        applied=False,
                    )

            # TSL3 SHM feed: push wall-time of detected edge to chrony so
            # it sees BPSK precision directly. Only push when the
            # calibrator has advanced to a NEW edge (once per second), and
            # only after wrap-rejection has accepted the chain_delay.
            #
            # V1 fix work-in-progress: path 2a option 2 (buffer_timing with
            # fresh anchor from _t6_timing_poll_loop) produced jittery Δ
            # values in 2026-05-11 testing.  Reverted to the known-good
            # ka9q.rtp_to_wallclock call for now; the poll-thread
            # infrastructure stays in place for diagnostic use while we
            # investigate the jitter.  See docs/TIMING-PIPELINE-WIRING.md
            # §10.3 for current status.
            # ``_t6_native_anchor is not None`` is NOT enough on its own:
            # the UNLOCKED handler nulls the anchor, but the coarse
            # cascade immediately re-captures one via T5 from the same
            # MF edge, so the guard reopens while the carrier is still
            # lost.  Ask the authority directly (hf-timestd#14).
            if (self._t6_shm is not None
                    and self._t6_native_anchor is not None
                    and self._t6_hpps_publishable()):
                try:
                    # A coast NEVER takes the edge-driven path below.
                    # During DEGRADED with the carrier still locked the
                    # calibrator keeps producing edges, and those are
                    # exactly the unvalidated edges that made
                    # hf-timestd#14 a falseticker.  Name the second from
                    # the frozen anchor instead, and hold edge_advanced
                    # False so the whole edge construction is skipped.
                    _mode = getattr(self, '_t6_publish_mode_last', 'live')
                    if _mode != 'live':
                        self._t6_push_holdover()
                    last_edge_rtp = getattr(self._t6_calibrator, '_last_edge_rtp', None)
                    edge_advanced = (
                        _mode == 'live'
                        and last_edge_rtp is not None
                        and last_edge_rtp != self._t6_last_pushed_rtp
                    )
                    if edge_advanced:
                        # Native-anchor RTP→UTC.  Pure arithmetic against
                        # the captured (RTP, UTC) pair — no consultation
                        # of the host clock, no rtp_to_wallclock chain.
                        # See hf_timestd.core.native_anchor.
                        from .native_anchor import utc_ns_at_rtp
                        edge_utc_ns = utc_ns_at_rtp(
                            int(last_edge_rtp) & 0xFFFFFFFF,
                            self._t6_native_anchor,
                        )
                        # PPS firing UTC = sample UTC − RF chain delay.
                        pps_firing_utc_ns = (
                            edge_utc_ns - self._t6_native_anchor.chain_delay_ns
                        )
                        ref_time_ns = (
                            int(round(pps_firing_utc_ns / 1e9))
                            * 1_000_000_000
                        )
                        # Sub-integer-second residual.  With a stable
                        # native anchor this is the MF's own per-edge
                        # measurement jitter (sub-µs in steady state)
                        # — the honest σ that
                        # docs/T6-ANNOTATION-VALUE-2026-05-24.md
                        # "Implications #2" asks the system to publish.
                        self._t6_last_local_minus_source_ns = int(
                            pps_firing_utc_ns - ref_time_ns
                        )
                        # Histories — chain_delay tracks the MF estimate
                        # for each edge; local_minus_source tracks the
                        # post-anchor residual.  Both feed the σ
                        # publication via BpskPpsProbe.
                        self._t6_chain_delay_history.append(
                            float(effective_chain_delay)
                        )
                        self._t6_local_minus_source_history.append(
                            self._t6_last_local_minus_source_ns
                        )
                        # P3: feed the residual-walk rate estimator —
                        # x-axis is the edge's integer true second
                        # (the GPS grid), y the sub-second residual.
                        # Pure recording; nothing feeds back.
                        rate_est = getattr(self, '_t6_rate_est', None)
                        if rate_est is not None:
                            rate_est.add_edge(
                                ref_time_ns / 1e9,
                                self._t6_last_local_minus_source_ns,
                            )
                        # Chrony SHM facade — push (reference_time,
                        # system_time) so chrony can discipline the
                        # host clock toward GPS truth.  The chrony
                        # convenience layer (see
                        # docs/ARCHITECTURE-FIRST-PRINCIPLES.md §5)
                        # is the only place we observe time.time() in
                        # the T6 path — and even here only at the
                        # facade boundary, never feeding back into
                        # the anchor.
                        # Capture the wall clock ONCE, so the value we
                        # log is exactly the value chrony receives.
                        _push_wall = time.time()
                        # ---- hf-timestd#7 defect 1 ----
                        # A refclock sample must be a SIMULTANEOUS pair:
                        # "when the host clock read system_time, true time
                        # was reference_time".  reference_time describes the
                        # PPS edge, but system_time used to be read here, at
                        # push -- and the boxcar MF cannot detect an edge
                        # until it holds +-N = +-0.5 s around the candidate
                        # (idx = arange(N, len(buf) - N)).  So the pair was
                        # ~465 ms apart and chrony read that structural
                        # detection latency as a half-second clock error,
                        # marking HPPS falseticker at ~-545 ms with a 55 us
                        # bound -- precise, repeatable, and wrong.  Measured
                        # on AC0G-B4 2026-08-08: +546 ms before, +28 ms after.
                        #
                        # The RTP counter is GPSDO-locked, so the interval
                        # between the edge and the newest ingested sample is
                        # exact arithmetic.  Back it off the push wall clock
                        # to recover what the host clock read AT the edge.
                        # No new time source; nothing feeds back into the
                        # anchor.
                        #
                        # Residual (not addressed here): network + radiod
                        # buffering latency between a sample's true time and
                        # its arrival here, ~one batch (20 ms at 96 kHz).
                        # The structural half-second is the dominant term
                        # and is removed exactly.
                        # ---- hf-timestd#18 ----
                        # The RTP arithmetic below is exact (GPSDO-locked
                        # counter), but it is anchored to _push_wall -- a wall
                        # clock read at PUSH time -- while rtp_buf[-1] ARRIVED
                        # earlier, with variable latency.  So it assumes
                        # host_time(rtp_buf[-1]) == _push_wall, and the
                        # difference went straight into system_time: measured
                        # 13-45 ms on AC0G-B4 2026-08-16, tracking push
                        # lateness with slope -1, while the SAME anchor read
                        # through NativeAnchorBench was accurate to 0.8 ms.
                        # Kept as the fallback, and as the before/after term
                        # in the seam log.
                        _legacy_sys_at_edge = _push_wall
                        _pair_fallback = None
                        try:
                            _rtp_buf = getattr(
                                self._t6_calibrator, '_rtp_buf', None
                            )
                            _sr = int(self._t6_calibrator.sample_rate)
                            if _rtp_buf is None or not len(_rtp_buf) or not _sr:
                                _pair_fallback = "no rtp buffer"
                            else:
                                _delta = (
                                    int(_rtp_buf[-1]) - int(last_edge_rtp)
                                ) & 0xFFFFFFFF
                                # Sanity bound: the structural lag is ~N
                                # samples.  Past a few seconds the counter is
                                # not what we think -- fall back rather than
                                # publish nonsense.
                                if 0 <= _delta <= 5 * _sr:
                                    _legacy_sys_at_edge = (
                                        _push_wall - _delta / _sr
                                    )
                                else:
                                    _pair_fallback = (
                                        "delta %d out of range" % _delta
                                    )
                        except Exception as _e:
                            _pair_fallback = "%s: %s" % (type(_e).__name__, _e)

                        # The least-delayed arrival in a rolling window is the
                        # honest monotonic->UTC map -- the same estimate
                        # NativeAnchorBench consumes.  Inverting it says when,
                        # on the host clock, the edge occurred, with no
                        # dependence on when this push happens to run.
                        # record=False: this path runs once per PPS edge, 10x
                        # the judge's tick, and must not shorten the sigma
                        # horizon the bench publishes.
                        _floor = None
                        _mono_now = 0.0
                        _wall_now = _push_wall
                        try:
                            _tracker = getattr(self, '_t6_arrival_floor', None)
                            _pairing = getattr(self, '_t5_pairing', None)
                            if _tracker is not None and _pairing is not None:
                                # Adjacent reads: this pair IS the
                                # CLOCK_MONOTONIC->CLOCK_REALTIME offset.
                                _mono_now = _pairing.now_mono()
                                _wall_now = time.time()
                                _floor = _tracker.estimate(
                                    _mono_now, record=False
                                )
                        except Exception:  # noqa: BLE001 — never fatal
                            _floor = None
                        if _floor is None and _pair_fallback is None:
                            _pair_fallback = "arrival floor has no estimate"

                        from .t6_shm_pair import (
                            precision_from_sigma_ns,
                            t6_shm_system_time,
                        )
                        _shm_pair = t6_shm_system_time(
                            edge_label_utc_s=pps_firing_utc_ns / 1e9,
                            floor=_floor,
                            mono_now=_mono_now,
                            wall_now=_wall_now,
                            fallback_system_time=_legacy_sys_at_edge,
                        )
                        _sys_at_edge = _shm_pair.system_time

                        # ⛔ NO FLOOR, NO PUSH.  Without the arrival floor
                        # the only host time for this edge is the push-time
                        # construction, which republishes stream arrival
                        # latency (13-45 ms on B4) as clock error and, with
                        # no RTP interval either, the whole MF detection
                        # latency (~0.5 s).  Chrony learns of that only as a
                        # falseticker much later.  So this edge is not
                        # pushed; the episode logs once on entry and once
                        # on exit (hf-timestd#18, #7).
                        if _floor is None:
                            if not getattr(self, '_t6_shm_no_floor', False):
                                self._t6_shm_no_floor = True
                                logger.warning(
                                    "T6 HPPS: arrival floor has no estimate "
                                    "(%s); not pushing to chrony until it "
                                    "has one.  The push-time construction "
                                    "would publish transport latency as "
                                    "clock error.  Logged once; the end is "
                                    "logged too.", _pair_fallback)
                            self._t6_last_pushed_rtp = last_edge_rtp
                        elif getattr(self, '_t6_shm_no_floor', False):
                            self._t6_shm_no_floor = False
                            logger.warning(
                                "T6 HPPS: arrival floor has an estimate "
                                "again; pushes resume.")
                        if _floor is not None:
                            # ---- end fix ----
                            # precision is DERIVED from the floor's measured
                            # sigma, never asserted.  This used to be a hardcoded
                            # -14 (61 us) regardless of what the pair was worth;
                            # against B4's measured 1.4 ms scatter that is a 26x
                            # overclaim, and it is where the "+/- 55us" column in
                            # `chronyc sources` comes from -- a number that has
                            # now caused three separate misdiagnoses by looking
                            # like a measurement.  Same derivation FUSE uses, so
                            # chrony can weigh the two feeds against each other
                            # honestly.  hf-timestd#18.
                            # hf-timestd#29: a sustained, concordant
                            # witness verdict overrides the bench's own
                            # claim.  If T4 and T3 agree the bench is 26 ms
                            # away, a 0.8 ms error bar is a false statement
                            # whatever produced it.
                            # NB: `_floor` above is the ARRIVAL floor; this
                            # is a sigma floor. Different quantity, hence the
                            # distinct name.
                            _prec = _shm_pair.precision
                            _dissent_floor = self._t6_dissent_sigma_floor_ns()
                            if (_dissent_floor is not None
                                    and _dissent_floor > _shm_pair.sigma_ns):
                                _prec = precision_from_sigma_ns(_dissent_floor)
                            self._t6_shm.update(
                                reference_time=ref_time_ns / 1e9,
                                system_time=_sys_at_edge,
                                precision=_prec,
                            )
                            # Structural health signal.  push_lag is the MF's
                            # detection latency (~N/sample_rate, ~455 ms at
                            # 96 kHz); drift means the buffering changed.
                            # offset_to_chrony is what chrony now receives, and
                            # is the instrument for the residual chain-delay
                            # error (hf-timestd#7 defect 2).  1 line / 5 min.
                            _now_m = time.monotonic()
                            if (_now_m - getattr(
                                    self, '_t6_seam_last_log', 0.0)) > 300.0:
                                self._t6_seam_last_log = _now_m
                                # offset_legacy is what the pre-#18 construction
                                # WOULD have published for this same edge.  Keep
                                # both terms: the fix is only demonstrated by the
                                # pair, and offset_legacy tracking push_lag while
                                # offset_to_chrony does not IS the proof.
                                logger.info(
                                    "T6 SHM pair: push_lag=%.1f ms "
                                    "offset_to_chrony=%.3f ms "
                                    "offset_legacy=%.3f ms src=%s "
                                    "precision=%d sigma=%.3f ms "
                                    "placement=%d ns residual=%d ns",
                                    (_push_wall - pps_firing_utc_ns / 1e9) * 1e3,
                                    (ref_time_ns / 1e9 - _sys_at_edge) * 1e3,
                                    (ref_time_ns / 1e9
                                     - _legacy_sys_at_edge) * 1e3,
                                    _shm_pair.source,
                                    _shm_pair.precision,
                                    _shm_pair.sigma_ns / 1e6,
                                    int(effective_chain_delay),
                                    int(self._t6_last_local_minus_source_ns),
                                )
                            self._t6_last_pushed_rtp = last_edge_rtp
                            self._t6_shm_push_count += 1
                except Exception as e:
                    # SHM push is non-fatal — log once per ~60 s of failures
                    if not getattr(self, '_t6_shm_warned', False):
                        logger.warning(f"T6 HPPS SHM push failed: {e}")
                        self._t6_shm_warned = True

            # The HFPS (diff-detector) SHM feed and the periodic "T6 SHM
            # diag" log line stood here until 2026-09-04.  The feed was
            # config-dead (enable_diff_sidecar never set anywhere); the
            # diag line sat inside its gate, so it never ran either, and
            # Michael retired it the same day (RESIDUE_AUDIT §3.4).

            # Log on the TRANSITION into lock, not on every batch that finds
            # itself still locked.
            #
            # ⛔ This read `== consecutive_required` with no edge detection.
            # `pps_consecutive` pins AT the requirement rather than counting
            # past it, so the equality held on every batch: at 96 kHz with
            # 1920-sample batches that is ~50 identical lines per second.
            # Measured on DASI-009.AI6VN 2026-09-18 — 3,305 byte-identical
            # lines in one minute, 99,127 in half an hour, 198 MB of journal.
            #
            # It is not merely untidy. It drowns the diagnostics next to it:
            # the `edge_period` values needed to explain why that very station
            # will not reach T6 were buried under its own success message.
            # Same defect class as a71781a ("log radiod health on change, not
            # 8,640 times a day"), in this same file.
            _locked_now = (result.pps_consecutive
                           >= self._t6_calibrator.consecutive_required)
            _was_locked = getattr(self, '_t6_logged_locked', False)
            if _locked_now and not _was_locked:
                logger.info(
                    f"T6 BPSK PPS LOCKED: chain_delay={result.chain_delay_ns} ns "
                    f"({result.chain_delay_samples:.1f} samples), "
                    f"ok={result.pps_ok}, noise={result.pps_noise}"
                )
            elif _was_locked and not _locked_now:
                # The losing edge was silent, so a lock that dropped and
                # re-took looked like one continuous lock in the journal.
                logger.info(
                    f"T6 BPSK PPS lock LOST after {result.pps_ok} ok / "
                    f"{result.pps_noise} noise edges"
                )
            self._t6_logged_locked = _locked_now
            if not _locked_now and result.pps_ok % 60 == 0:
                logger.debug(
                    f"T6 PPS: delay={result.chain_delay_ns} ns, "
                    f"consecutive={result.pps_consecutive}, "
                    f"ok={result.pps_ok}, noise={result.pps_noise}"
                )

    def _t5_lbe1421_status(self) -> dict:
        """The ``t5_lbe1421`` block of core-recorder-status.json.

        Published so LbeT5DirectProbe (the authority manager's T5) and
        sigmond-t6-stuck-watchdog can read T5's state without opening the
        NMEA device.  Always emitted when the probe is attached, even with
        no reading — the absence of a fix is itself the signal.

        ``host_minus_gps_s`` and ``reason`` are the 2026-09-04 additions:
        the probe knew the host clock sat 12 s from the GPS second and this
        block said only ``valid_fix: false``, which every reader took for
        "no GPS fix".  The gap now travels with the flag, and ``reason``
        says which of the two failed — ``fix_stale`` (the GPSDO) or
        ``host_gps_inconsistent`` (the HOST).
        """
        lb_probe = self._lb1421_probe
        device = str(getattr(lb_probe, 'device', ''))
        reading = lb_probe.get_latest(require_valid_fix=False)
        if reading is None:
            return {
                'enabled': True,
                'valid_fix': False,
                'pps_utc_sec': None,
                'age_sec': None,
                'device': device,
                'reason': 'no reading yet',
                'host_minus_gps_s': None,
                'anchor_offset_ns': None,
                'anchor_offset_sigma_ns': None,
                'rtp_anchor_grounded': False,
                'anchor_age_sec': None,
            }
        block = {
            'enabled': True,
            'valid_fix': bool(reading.valid_fix),
            'pps_utc_sec': int(reading.pps_utc_sec),
            'age_sec': round(time.monotonic() - reading.host_monotonic_at_read, 3),
            'device': device,
            'host_minus_gps_s': getattr(reading, 'host_minus_gps_s', None),
        }
        invalid_reason = getattr(reading, 'invalid_reason', None)
        if invalid_reason is not None:
            block['reason'] = invalid_reason
        # P2 (audit G5b): the RTP-substrate-grounded pairing product —
        # anchor_offset_ns is the radiod-anchor UTC prediction minus
        # GPS/NMEA truth (prediction − truth, the codebase-wide offset sign
        # convention).  LbeT5DirectProbe forwards it as T5's offset_ms;
        # before this the field was never emitted and the T6↔T5
        # cross-check compared against a hardcoded 0.  Fields stay None
        # (grounded=False) when the pairing has no fresh arrival/NMEA/pair
        # — the probe then falls back to Phase-2A trust-tier semantics.
        product = None
        if reading.valid_fix:
            try:
                product = self._t5_bench_state()
            except Exception as e:
                logger.debug(f"T5 pairing compute failed: {e}")
        block.update({
            'anchor_offset_ns': (
                int(product.anchor_offset_ns) if product is not None else None),
            'anchor_offset_sigma_ns': (
                int(round(product.sigma_ns)) if product is not None else None),
            'rtp_anchor_grounded': product is not None,
            'anchor_age_sec': (
                round(product.arrival_age_s, 3) if product is not None else None),
        })
        return block

    def _write_status(self):

        """Write status to JSON file for web-ui monitoring."""
        try:
            # Before anything reads the anchor: samples may have stopped
            # with radiod, and this block feeds authority.json.
            self._t6_check_radiod_counter()
            status = {
                'service': 'core_recorder',
                'version': '2.1-radiod_stream',
                'timestamp': datetime.now(timezone.utc).isoformat(),
                'uptime_seconds': int(time.time() - self.start_time),
                'pid': os.getpid(),
                'channels': {},
                'overall': {
                    'channels_active': 0,
                    'channels_total': len(self.recorders),
                    'total_samples_received': 0,
                    'total_samples_written': 0,
                }
            }
            
            for key, recorder in self.recorders.items():
                ch_stats = recorder.get_status()
                # Use SSRC as key if known, otherwise use hex frequency
                ssrc = recorder.config.ssrc
                key = hex(ssrc) if ssrc and ssrc != 0 else f"freq_{recorder.config.frequency_hz}"
                
                # Add metadata to ch_stats for better UI/debugging
                ch_stats['preset'] = recorder.config.preset
                ch_stats['encoding'] = recorder.config.encoding
                
                status['channels'][key] = ch_stats
                
                if ch_stats.get('samples_received', 0) > 0:
                    status['overall']['channels_active'] += 1
                status['overall']['total_samples_received'] += ch_stats.get('samples_received', 0)
                status['overall']['total_samples_written'] += ch_stats.get('samples_written', 0)
            status['overall'].update(archive_totals(status['channels']))

            # Ring-health alarm — surface any channel whose hot ring failed
            # (e.g. a foreign-owned stale SysV segment we cannot reclaim).  A
            # silent ring failure starves that channel's metrology consumer
            # and freezes its L1, so make it loud + machine-readable here.
            ring_failures = {
                rec.config.description: rec.ring_error
                for rec in self.recorders.values()
                if getattr(rec, 'ring_error', None)
            }
            status['ring_alarm'] = {
                'ok': not ring_failures,
                'failed_channels': ring_failures,
            }

            # T6 BPSK PPS calibrator status
            if self._t6_calibrator is not None:
                # P3 residual-walk rate snapshot (None fields until the
                # estimator has its minimum span).
                _t6_rate_snapshot = {
                    'ppm': None, 'sigma_ppm': None, 'n': None, 'span_s': None,
                }
                _rate_est = getattr(self, '_t6_rate_est', None)
                if _rate_est is not None:
                    try:
                        _cur = _rate_est.current()
                        if _cur is not None:
                            _t6_rate_snapshot = {
                                'ppm': round(_cur.ppm, 4),
                                'sigma_ppm': round(_cur.sigma_ppm, 4),
                                'n': _cur.n,
                                'span_s': round(_cur.span_s, 1),
                            }
                    except Exception as e:  # noqa: BLE001 — status only
                        logger.debug(f"t6 residual rate snapshot: {e}")
                # Spec §8 asks to prove T6 held "on folded estimates
                # alone".  Which search mode produced the estimate, and
                # whether the fine_coarse cross-check ran at all, are
                # the two facts that answer it — and they reached only
                # ``last_check_metrics``, read by the transition log,
                # which emits nothing across a whole night sitting at
                # AUTHORITATIVE.  Held-without-witness was
                # indistinguishable from held-with-witness.
                # An empty metrics dict means no check has run yet:
                # report that as unknown (None), never as "verified".
                _t6_check_metrics = getattr(
                    getattr(self, '_t6_authority', None),
                    'last_check_metrics', None,
                ) or None
                status['t6_pps'] = {
                    'enabled': True,
                    'fine_search_mode': getattr(
                        getattr(self, '_t6_fine_stage', None),
                        '_last_search_mode', None,
                    ),
                    'fine_coarse_unverified': (
                        bool(_t6_check_metrics.get('fine_coarse_unverified'))
                        if _t6_check_metrics else None
                    ),
                    'locked': self._t6_calibrator.locked,
                    'coarse_fold_locks': getattr(self._t6_calibrator, 'fold_locks', None),
                    'coarse_fold_evaluations': getattr(self._t6_calibrator, 'fold_evaluations', None),
                    'coarse_fold_snr': getattr(self._t6_calibrator, 'fold_last_snr', None),
                    'coarse_fold_ref_samples': getattr(self._t6_calibrator, 'fold_ref_samples', None),
                    # Costas carrier-recovery loop health (Layer A TSL3
                    # fix).  False during a phase excursion — the
                    # calibrator is coasting on the last-good chain delay
                    # and accepting no edges until the loop re-locks.
                    # None when the legacy (non-MF) calibrator is active.
                    'costas_locked': getattr(
                        self._t6_calibrator, 'costas_locked', None
                    ),
                    'pps_ok': self._t6_calibrator.pps_ok,
                    'pps_noise': self._t6_calibrator.pps_noise,
                    # Spec §5: one batch with a disagreeing registration
                    # discards a whole fold block, and three missed blocks
                    # trip estimate_stale.  Published so drop tolerance is
                    # built on measurement, not assumption.
                    'fold_blocks_discarded': getattr(
                        getattr(self, '_t6_fine_stage', None),
                        'blocks_discarded', None,
                    ),
                    'fold_seconds': getattr(
                        getattr(self, '_t6_fine_stage', None),
                        'fold_seconds', None,
                    ),
                    # Off-position (phantom) edges held inert while
                    # acquired — TSL3 displaced-reference fix.  None for
                    # the legacy non-MF calibrator.
                    'pps_phantom': getattr(
                        self._t6_calibrator, 'pps_phantom', None
                    ),
                    'pps_consecutive': self._t6_calibrator.pps_consecutive,
                    # ADC samples lost ahead of every other counter.  Zero
                    # slips means nothing unless ``watching`` is true.
                    'sample_slip': self._t6_slip_status(),
                    # Where the recovered edge falls inside the named second.
                    # Emitted under both names for one release — see
                    # `_t6_pps_edge_phase_keys`.
                    **_t6_pps_edge_phase_keys(
                        self._t6_calibrator._chain_delay_samples
                        * 1_000_000_000 / self._t6_calibrator.sample_rate
                        if self._t6_calibrator._chain_delay_samples is not None
                        else None),
                    # Δ = chrony's view of TSL3 offset == local_clock − source_UTC.
                    # The value the BpskPpsProbe forwards as offset_ms.  None
                    # until the first SHM push has happened.
                    'local_minus_source_ns': self._t6_last_local_minus_source_ns,
                    # Observed BPSK matched-filter jitter over the last
                    # ~60 PPS edges (≈1 min at 1 Hz): std of chain_delay_ns.
                    # This IS the physical uncertainty of the BPSK PPS
                    # measurement; BpskPpsProbe uses it as authority
                    # t6_sigma_ms (floored at sigma_floor_ms so calm
                    # windows don't under-claim).  None until ≥2 samples.
                    'chain_delay_ns_std_ns': (
                        float(np.std(
                            list(self._t6_chain_delay_history),
                            ddof=1,
                        ))
                        if len(self._t6_chain_delay_history) >= 2
                        else None
                    ),
                    'chain_delay_ns_window': len(
                        self._t6_chain_delay_history
                    ),
                    # Diagnostic — std of the residual we push to chrony.
                    # Near-zero in normal operation (anchor is frozen,
                    # chrony has the clock disciplined); kept for
                    # debugging and NOT used as the published σ.
                    'local_minus_source_ns_std_ns': (
                        float(np.std(
                            list(self._t6_local_minus_source_history),
                            ddof=1,
                        ))
                        if len(self._t6_local_minus_source_history) >= 2
                        else None
                    ),
                    'local_minus_source_ns_window': len(
                        self._t6_local_minus_source_history
                    ),
                    # P3: the residual-walk differentiated into an ADC
                    # clock rate (ppm) — the judge's second, independent
                    # rate observable.  None below the minimum span.
                    # Recorded only; never fed back (spec §11 / G7).
                    'residual_rate_ppm': _t6_rate_snapshot['ppm'],
                    'residual_rate_sigma_ppm': _t6_rate_snapshot['sigma_ppm'],
                    'residual_rate_n_edges': _t6_rate_snapshot['n'],
                    'residual_rate_span_s': _t6_rate_snapshot['span_s'],
                    # hf-timestd-native (RTP, UTC) anchor — the single
                    # source of truth for T6 RTP→UTC labelling.  See
                    # docs/ARCHITECTURE-FIRST-PRINCIPLES.md §1 and
                    # hf_timestd.core.native_anchor.  None when no
                    # anchor has been captured yet (cold start before
                    # first lock) or after invalidation (GPSDO unlock,
                    # MF unlock, RTP discontinuity).
                    'native_anchor': (
                        self._t6_native_anchor.to_json()
                        if self._t6_native_anchor is not None else None
                    ),
                    # Pattern B publication: the scalar offset that,
                    # added to ``rtp_to_wallclock(rtp, t6_channel_info)``
                    # for any RTP, yields the same UTC the native
                    # anchor would compute by pure arithmetic.  Lets
                    # legacy consumers (those that still route through
                    # ka9q's host-clock-derived anchor) inherit the
                    # native-anchor accuracy without a code change —
                    # the cascade adds this number, the consumer
                    # applies it, the resulting UTC is anchor-equivalent.
                    # See docs/TIMING-PIPELINE-WIRING.md §4 (Pattern B)
                    # and §5.4 (the cascade's role).  Computed once per
                    # status write since the radiod anchor refreshes on
                    # its own cadence and the offset is otherwise a
                    # near-constant.  None when no anchor is captured.
                    'rtp_to_utc_offset_ns': (
                        self._compute_rtp_to_utc_offset_ns()
                        if self._t6_native_anchor is not None else None
                    ),
                    # Spec §5.1: a failed guardrail on a RUNNING T6 does
                    # not demote -- it marks the assertion suspect and
                    # names the failing criterion.  Comma-joined, empty
                    # when healthy, so "not suspect" and "not yet judged"
                    # both read as the empty string here (the latter is
                    # already visible via ``fine_search_mode``/blocks).
                    'suspect_criteria': ",".join(
                        getattr(self, '_t6_suspect', ()) or ()),
                    # How many fold blocks the standing verdict was
                    # judged over -- 0 before the battery has a run.
                    'battery_blocks': int((
                        (getattr(self, '_t6_last_verdict', None)
                         and self._t6_last_verdict.criteria.get('blocks', 0))
                        or 0)),
                    # Which reference placed the acquired edge, and which
                    # one criterion 7 judged ('raw' = radiod's RTP
                    # counter phase, 'T4' = the host clock).  None until
                    # an acquisition.
                    'acquisition_reference': getattr(
                        self, '_t6_acquisition_reference', None),
                    # Which source named the integer second last
                    # ('nmea', 'T4' or 'radiod_pair'), and why T4 did not
                    # when it did not.  The authority's anchor rests on
                    # that second.
                    'naming_source': getattr(
                        self, '_t6_naming_source', None),
                    'naming_t4_refusal': getattr(
                        self, '_t6_naming_t4_refusal', None),
                }
                # A refusal a recorder restart cannot cure, flat so
                # hpps-watchdog can grep it (t6_acquisition_refusal.py).
                # All keys null while no refusal is current.
                status['t6_pps'].update(t6_refusal_status_keys(
                    self._t6_acquisition_refusal_status()))
                # Spec §4: authority transitions must reach
                # authority.json, not just this status file.  The only
                # block BpskPpsProbe reads is ``t6_pps``, so the state
                # rides here, with the delay its anchor applies (probe → ProbeResult.detail →
                # AuthorityManager → authority.json).  Kept as flat
                # additive keys so older probes ignore them harmlessly.
                _t6_auth_status = self._t6_authority_status()
                status['t6_pps'].update(
                    self._t6_authority_probe_keys(_t6_auth_status))
                # What we believe about the HPPS feed itself, so
                # hpps-watchdog can tell a wedge from an honest
                # withdrawal instead of restarting into both.
                _hpps_pub = self._t6_hpps_publish_status()
                status['t6_pps']['hpps_publish_mode'] = _hpps_pub['mode']
                status['t6_pps']['hpps_publishing'] = _hpps_pub['publishing']
            else:
                _t6_auth_status = self._t6_authority_status()
            status['t6_authority'] = _t6_auth_status

            # T5 LBE-1421 status block — published so the AuthorityRunner
            # side (LbeT5DirectProbe) can decide T5 availability without
            # opening a second handle to /dev/lb1421-nmea.  Always emitted
            # when the lb1421 probe is attached, even when it has no
            # current reading — the absence of fix is itself the signal.
            if getattr(self, '_lb1421_probe', None) is not None:
                status['t5_lbe1421'] = self._t5_lbe1421_status()
            # If no probe is attached, no t5_lbe1421 block at all —
            # LbeT5DirectProbe treats absence as "not configured".

            # Write atomically
            temp_file = self.status_file.with_suffix('.tmp')
            with open(temp_file, 'w') as f:
                json.dump(status, f, indent=2)
            temp_file.replace(self.status_file)

        except Exception as e:
            logger.error(f"Failed to write status file: {e}")
    
    def _log_status(self):
        """Log periodic status."""
        for key, recorder in self.recorders.items():
            stats = recorder.get_stats()
            quality = recorder.get_quality()
            
            completeness = quality.completeness_pct if quality else 0
            
            logger.info(
                f"{recorder.config.description}: "
                f"{stats.get('minutes_written', 0)} min, "
                f"{stats.get('samples_received', 0)} samples, "
                f"completeness={completeness:.1f}%"
            )
    
    def _update_ntp_status(self):
        """Update NTP status cache."""
        try:
            offset_ms = self._get_ntp_offset()
            
            with self.ntp_status_lock:
                self.ntp_status = {
                    'offset_ms': offset_ms,
                    'synced': (offset_ms is not None and abs(offset_ms) < 100),
                    'last_update': time.time()
                }
        except Exception as e:
            logger.warning(f"NTP status update failed: {e}")
    
    def get_ntp_status(self) -> dict:
        """Thread-safe accessor for NTP status."""
        with self.ntp_status_lock:
            return self.ntp_status.copy()

    # NOTE (2026-02-03): Bootstrap methods removed - functionality migrated to MetrologyEngine.
    # Removed: _on_bootstrap_provisional_lock, _on_bootstrap_full_lock,
    #          _update_bootstrap_state_if_locked, _write_bootstrap_timing_reference
    
    @staticmethod
    def _get_ntp_offset() -> Optional[float]:
        """Get NTP offset in milliseconds."""
        try:
            result = subprocess.run(
                ['chronyc', 'tracking'],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                for line in result.stdout.split('\n'):
                    if 'System time' in line:
                        parts = line.split(':')
                        if len(parts) >= 2:
                            offset_str = parts[1].strip().split()[0]
                            return float(offset_str) * 1000.0
        except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
            pass
        return None
    
    def _monitor_health(self):
        """Monitor stream health and data freshness."""
        try:
            now = time.time()
            uptime = now - self.start_time

            # Check individual channel health
            for key, recorder in self.recorders.items():
                desc = recorder.config.description

                if not recorder.is_healthy():
                    silence = recorder.get_silence_duration()
                    logger.warning(
                        f"Channel {desc} silent for {silence:.0f}s"
                    )
                    # StreamRecorderV2's health monitor will handle channel recreation

                # Per-channel WRITE stall detection: channel receives RTP data
                # but archive writer is not producing files (no GPS_TIME, disk
                # full, compression stall, etc.).  Only check after startup.
                if uptime > 300:
                    written = recorder.samples_written
                    prev = self._per_channel_last_written.get(key, 0)
                    if written > prev:
                        self._per_channel_last_written[key] = written
                        self._per_channel_last_advance[key] = now
                    else:
                        last_advance = self._per_channel_last_advance.get(key, now)
                        stall = now - last_advance
                        if stall > 120:
                            logger.error(
                                f"Channel {desc}: WRITE STALL — receiving RTP "
                                f"but 0 samples written in {stall:.0f}s. "
                                f"Check GPS_TIME lock or disk."
                            )
                        elif stall > 60:
                            logger.warning(
                                f"Channel {desc}: no samples written in {stall:.0f}s"
                            )

            # DATA FRESHNESS CHECK: Verify output files are being written
            # This catches silent failures where process runs but doesn't write data
            self._check_data_freshness()

        except Exception as e:
            logger.error(f"Health monitoring error: {e}")
    
    def _data_is_flowing(self) -> bool:
        """Return True if any recorder has written samples recently.

        Used by the main loop to decide whether to pet the systemd
        watchdog.  If no samples have been written in >120s, we stop
        petting and let systemd kill us after WatchdogSec (180s).
        """
        try:
            total = sum(r.samples_written for r in self.recorders.values())
            if total > self._wd_last_written:
                self._wd_last_written = total
                self._wd_last_advance = time.time()
                return True
            return (time.time() - self._wd_last_advance) < 120
        except Exception:
            return True  # Err on the side of petting

    def _check_data_freshness(self):
        """Check that recorders are actively receiving and writing samples.

        Uses per-recorder samples_written counters rather than filesystem mtime.
        Filesystem mtime is unreliable when the RTP epoch is behind wall clock
        (files land in past-dated directories) or when tiered storage moves files
        between hot and cold buffers.

        If no samples have been written across all recorders for >5 minutes,
        triggers a self-restart via sys.exit(1).  Systemd will restart the service.
        """
        try:
            now = time.time()
            uptime = now - self.start_time

            # Snapshot total samples written across all active recorders
            total_written = sum(
                r.samples_written for r in self.recorders.values()
            )

            if total_written > self._freshness_last_written:
                # Progress — reset the stale timer
                self._freshness_last_written = total_written
                self._freshness_last_advance = now
                return

            # No progress since last check
            silence = now - self._freshness_last_advance

            # Only alert after the service has had time to start up
            if uptime < 300:
                return

            if silence > 180:  # 3 minutes
                logger.error(
                    f"DATA FRESHNESS WARNING: No samples written in {silence:.0f}s "
                    f"across {len(self.recorders)} recorders. "
                    f"Check disk full, permissions, or network loss."
                )

            # CRITICAL: Trigger self-restart if stale for >5 minutes
            # This ensures automatic recovery from silent failures.
            # Guard: only self-restart if we've been running long enough to have
            # written our own data. Otherwise we crash-loop on restart because
            # stale files from the previous run trigger immediate exit.
            if silence > 300 and uptime > 360:  # 5 min stale + 6 min uptime
                logger.critical(
                    f"DATA FRESHNESS CRITICAL: No samples written in {silence:.0f}s "
                    f"({silence/60:.1f} min). Setting running=False to trigger restart."
                )
                self.running = False
                # Do NOT call sys.exit() here — that bypasses finally:_shutdown()
                # in the main loop. Setting running=False is sufficient; the while
                # loop exits cleanly and _shutdown() runs via the finally clause.

        except Exception as e:
            logger.debug(f"Data freshness check error: {e}")
    
    def _shutdown(self):
        """Graceful shutdown.

        Teardown runs in the failure path: something stopped start-up and a
        caller is releasing whatever was acquired.  So every OPTIONAL
        subsystem is read through ``getattr`` with a default here — a
        recorder whose ``__init__`` never reached the line that sets an
        attribute must still tear down.  Raising AttributeError from
        cleanup would bury the exception that actually stopped start-up
        under one from the cleanup itself.
        """
        # Hoisted once, so the body below reads normally and no later edit
        # can reintroduce a bare self._x that a half-built object lacks.
        _multi = getattr(self, '_multi', None)
        _offset_judge = getattr(self, '_offset_judge', None)
        _t6_channel_info = getattr(self, '_t6_channel_info', None)
        _t6_stream = getattr(self, '_t6_stream', None)
        _wwvb_decode_stop = getattr(self, '_wwvb_decode_stop', None)
        _wwvb_decode_thread = getattr(self, '_wwvb_decode_thread', None)
        _wwvb_l1_writer = getattr(self, '_wwvb_l1_writer', None)
        _wwvb_ledger = getattr(self, '_wwvb_ledger', None)
        _wwvb_stream = getattr(self, '_wwvb_stream', None)
        logger.info("Shutting down core recorder...")

        # Stop the shared MultiStream FIRST so its receive loop and
        # health-monitor thread aren't dispatching callbacks into
        # recorders that are mid-teardown below.  (Legacy mode stops
        # per-channel RadiodStreams inside recorder.stop().)
        if _multi is not None:
            try:
                _multi.stop()
                logger.info("Shared MultiStream stopped")
            except Exception as e:
                logger.error(f"Error stopping shared MultiStream: {e}", exc_info=True)

        # Stop all recorders, in two passes against one deadline.  Pass 1
        # ends each channel's input and hands its pending chunk to that
        # channel's flush worker; pass 2 waits for them.  The workers thus
        # compress in parallel, as they do in steady state.  Before
        # 2026-12-15 one pass stopped the channels in series, each waiting
        # without bound for its own niced zstd+fsync: on AC0G-B4 that
        # outlived TimeoutStopSec after a radiod restart and systemd's
        # SIGKILL lost the buffered chunks it was protecting.
        #
        # User request: "The client need not manage radiod in any way" --
        # so channels are NOT removed from radiod on shutdown; they stay for
        # radiod/ka9q-python to manage, or for reuse on the next start.
        _t_stop = time.monotonic()
        budget = float(getattr(self, 'SHUTDOWN_FLUSH_BUDGET_S',
                               CoreRecorderV2.SHUTDOWN_FLUSH_BUDGET_S))
        deadline = _t_stop + budget
        # Pass 1 runs each channel's begin_stop on its own thread: after a
        # radiod restart every legacy health monitor may hold its lock in
        # ensure_channel at once, and the stop must pay that wait once, not
        # once per channel.
        begun = []
        _begun_lock = threading.Lock()

        def _begin(key, recorder):
            try:
                if recorder.begin_stop(deadline):
                    with _begun_lock:
                        begun.append((key, recorder))
            except Exception as e:
                logger.error(f"Error stopping recorder for channel {key}: {e}")
        _threads = [threading.Thread(target=_begin, args=(k, r), daemon=True,
                                     name=f"stop-{k}")
                    for k, r in self.recorders.items()]
        for _t in _threads:
            _t.start()
        for _t in _threads:
            _t.join(timeout=max(deadline - time.monotonic(), 0.0))
        _stuck = [t.name for t in _threads if t.is_alive()]
        if _stuck:
            logger.error(f"Shutdown: begin_stop still running at the deadline "
                         f"for {_stuck}; continuing without them")
        _order = list(self.recorders)
        with _begun_lock:
            begun = sorted(begun, key=lambda kr: _order.index(kr[0]))
        for key, recorder in begun:
            try:
                final_quality = recorder.finish_stop(deadline)
                if final_quality:
                    logger.info(
                        f"{recorder.config.description}: Final completeness "
                        f"{final_quality.completeness_pct:.2f}%"
                    )
            except Exception as e:
                logger.error(f"Error stopping recorder for channel {key}: {e}")
        logger.info(
            f"Recorders stopped in {time.monotonic() - _t_stop:.1f} s "
            f"({len(begun)} channel(s); flush budget {budget:.0f} s)")

        # Stop the Offset Judge publication thread
        if _offset_judge is not None:
            try:
                _offset_judge.stop()
                logger.info("OffsetJudge stopped")
            except Exception as e:
                logger.debug(f"OffsetJudge stop: {e}")

        # Stop T6 BPSK PPS stream
        if _t6_stream is not None:
            try:
                _t6_stream.stop()
                logger.info("T6 BPSK PPS stream stopped")
            except Exception as e:
                logger.debug(f"T6 stream stop: {e}")

        # Stop WWVB decode loop and stream
        if _wwvb_decode_stop is not None:
            _wwvb_decode_stop.set()
        if _wwvb_decode_thread is not None:
            try:
                _wwvb_decode_thread.join(timeout=5.0)
            except Exception as e:
                logger.debug(f"WWVB decode thread join: {e}")
        if _wwvb_stream is not None:
            try:
                _wwvb_stream.stop()
                logger.info("WWVB stream stopped")
            except Exception as e:
                logger.debug(f"WWVB stream stop: {e}")
        if _wwvb_ledger is not None:
            try:
                _wwvb_ledger.close()
            except Exception as e:
                logger.debug(f"WWVB ledger close: {e}")
        if _wwvb_l1_writer is not None:
            try:
                _wwvb_l1_writer.close()
                logger.info("WWVB Fusion L1 writer closed")
            except Exception as e:
                logger.debug(f"WWVB L1 writer close: {e}")

        # Remove T6 BPSK channel from radiod.  Unlike archived channels
        # (whose SSRC is deterministic from a stable description), the
        # T6 channel's SSRC is a hash of (freq, sample_rate, preset);
        # changing sample rate creates a new SSRC, so orphans accumulate
        # in radiod's channel table across restarts unless we explicitly
        # remove the previous one.  RadiodControl.remove_channel sets
        # frequency to 0 and radiod cleans it up on the next polling
        # cycle.  This is best-effort; failure is logged but non-fatal.
        if _t6_channel_info is not None:
            ssrc = getattr(self._t6_channel_info, 'ssrc', None)
            if ssrc is not None and ssrc != 0:
                try:
                    self.control.remove_channel(ssrc)
                    logger.info(
                        f"T6 BPSK PPS channel removed from radiod: "
                        f"SSRC=0x{ssrc:08x}"
                    )
                except Exception as e:
                    logger.warning(f"T6 channel removal failed (SSRC=0x{ssrc:08x}): {e}")

        # Close RadiodControl
        try:
            self.control.close()
        except Exception as e:
            logger.debug(f"Ignored exception: {e}")
            pass
        
        # Write final status
        self._write_status()
        
        logger.info("Core recorder stopped")




def _expand_channel_groups(recorder_section: dict) -> list:
    """
    Expand [recorder.channel_group.<name>] into a flat list of channel specs.

    Each group table supplies group-level defaults (preset, sample_rate, agc,
    gain, encoding, archive, consumer, …).  Per-channel entries in
    [[recorder.channel_group.<name>.channels]] inherit those defaults and may
    override any key individually.

    Also accepts the legacy [[recorder.channels]] flat list for backward
    compatibility — those entries are appended unchanged.
    """
    channels = []

    # New schema: channel_group.<name>
    for group_name, group in recorder_section.get('channel_group', {}).items():
        group_defaults = {k: v for k, v in group.items() if k != 'channels'}
        for ch in group.get('channels', []):
            merged = dict(group_defaults)
            merged.update(ch)
            merged.setdefault('group', group_name)
            channels.append(merged)

    # Legacy schema: [[recorder.channels]]
    for ch in recorder_section.get('channels', []):
        channels.append(ch)

    return channels


def main():
    """Main entry point."""
    import argparse
    import toml
    
    parser = argparse.ArgumentParser(description='HF Time Standard Core Recorder V2')
    parser.add_argument('--config', required=True, help='Path to config file')
    args = parser.parse_args()
    
    # Load config
    with open(args.config) as f:
        config = toml.load(f)
    
    # Setup logging
    log_level = config.get('logging', {}).get('level', 'INFO')
    logging.basicConfig(
        level=getattr(logging, log_level),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s'
    )
    
    # Use paths.py for consistent, mode-aware path resolution
    from ..paths import load_paths_from_config
    paths = load_paths_from_config(args.config)
    output_dir = str(paths.data_root)
    
    # Build recorder config
    recorder_section = config.get('recorder', {})
    channels = _expand_channel_groups(recorder_section)
    ka9q_section = config.get('ka9q', {})
    recorder_config = {
        'output_dir': output_dir,
        'station': config.get('station', {}),
        'recorder': recorder_section,
        'channels': channels,
        'channel_defaults': recorder_section.get('channel_defaults', {}),
        # Prefer [ka9q] status; fall back to legacy status_address
        # with DeprecationWarning per RADIOD-IDENTIFICATION.md §3.1.
        'status_address': (ka9q_section.get('status')
                           or ka9q_section.get('status_address')
                           or '239.192.152.141'),
        'ka9q': ka9q_section,
        'timing': config.get('timing', {}),
        'wwvb': config.get('wwvb', {}),
    }
    
    logger.info(f"Loaded {len(recorder_config['channels'])} channels from config")

    # Idle-unconfigured guard (EX_CONFIG=78, matches wspr/psk/meteor/mag):
    # a config still carrying the template placeholder (<YOUR_RADIOD_STATUS>)
    # was never configured for a site.  Without this we'd fall through to
    # mDNS auto-discovery and attach to ANY radiod on the LAN — on a shared
    # network an unconfigured clone would consume a neighbor's radiod.
    # RestartPreventExitStatus=78 in the unit stops cleanly until an
    # operator runs `smd config init hf-timestd` / edits the config.
    status = str(recorder_config.get('status_address') or '')
    if status.startswith('<') and status.endswith('>'):
        logger.error(
            "config still at template placeholder (ka9q.status=%s) — "
            "configure the radiod status address before starting; "
            "exiting EX_CONFIG", status,
        )
        sys.exit(78)

    # Run recorder
    recorder = CoreRecorderV2(recorder_config)
    # Attach the T5 disambiguation reference (LB-1421 GPSDO NMEA), if
    # configured.  The probe consumes gpsdo-monitor's published per-device
    # JSON under [timing].lb1421_gpsdo_run_dir (default /run/gpsdo); the
    # gpsdo-monitor daemon is the sole owner of the serial endpoint (see
    # project_t5_nmea_probe_race).  Gated by either:
    #   [timing]
    #   lb1421_enabled       = true
    #   lb1421_gpsdo_run_dir = "/run/gpsdo"     # optional
    #   lb1421_gpsdo_serial  = "1421-..."       # optional, filter by device
    # The legacy lb1421_nmea_device key is accepted as an enable-signal
    # only; the device path itself is no longer used.
    timing_section = config.get('timing', {})

    # Anomaly IQ capture (#43).  Default OFF: the budget is bounded
    # (20/day x ~46 MB < 1 GB) but a station with a small disk should opt
    # in deliberately -- the fleet board is blind to disk-full.
    _t6_cfg_cap = (timing_section.get('t6_pps', {}) or {})
    if _t6_cfg_cap.get('anomaly_capture_enabled', False):
        from .t6_anomaly_capture import AnomalyCapture, DEFAULT_DIR as _ACD
        recorder._t6_anomaly = AnomalyCapture(
            Path(_t6_cfg_cap.get('anomaly_capture_dir', str(_ACD))),
            sample_rate_hz=int(_t6_cfg_cap.get('sample_rate', 96_000)),
            window_s=float(_t6_cfg_cap.get('anomaly_capture_window_s', 60.0)),
            min_interval_s=float(
                _t6_cfg_cap.get('anomaly_capture_min_interval_s', 900.0)),
            max_per_day=int(
                _t6_cfg_cap.get('anomaly_capture_max_per_day', 20)),
            retain_bytes=int(_t6_cfg_cap.get(
                'anomaly_capture_retain_bytes', 2 * 1024 ** 3)),
        )
        logger.info(
            "T6 anomaly IQ capture ENABLED (window %.0f s, >= %.0f s apart, "
            "max %d/day, retain %.1f GiB). A ledger row is the matched "
            "filter's OUTPUT; raw samples are the only way to re-run it "
            "on a bad event.",
            recorder._t6_anomaly.window_samples
            / float(recorder._t6_anomaly.sample_rate_hz),
            recorder._t6_anomaly.min_interval_s,
            recorder._t6_anomaly.max_per_day,
            recorder._t6_anomaly.retain_bytes / 1024 ** 3,
        )

    # Block-drop counter for the T6 channel (always on: it costs one
    # numpy comparison per batch and closes the only blind spot in the
    # fleet loss metric).
    from .t6_zero_fill import ZeroFillCounter
    recorder._t6_zero_fill = ZeroFillCounter(
        block_samples=int(_t6_cfg_cap.get('block_samples', 1920)))

    # A-axis observer (hf-timestd#41).  Same published JSON the T5 probe
    # reads, but consumed for its `a_level_hint`: does a GPSDO discipline
    # the ADC clock?  GpsdoProbe freshness-gates and degrades to "A0" on
    # its own, so a GPSDO that dies mid-run stops being claimed.
    # Unattached, the A-level stays UNKNOWN and the coast uses the
    # undisciplined stand-in -- deliberately, see attach_a_level_provider.
    _auth_cfg = timing_section.get('authority_manager', None)
    if not isinstance(_auth_cfg, dict):
        _legacy_auth = timing_section.get('authority', None)
        _auth_cfg = _legacy_auth if isinstance(_legacy_auth, dict) else {}
    _gpsdo_cfg = (_auth_cfg.get('gpsdo', {}) or {})
    from .t6_holdover import (
        UNMEASURED_RATE_SIGMA_PPM as _UNMEAS_A1,
        UNMEASURED_RATE_SIGMA_PPM_A0 as _UNMEAS_A0,
    )
    if _gpsdo_cfg.get('enabled'):
        from .gpsdo_probe import GpsdoProbe
        _a_probe = GpsdoProbe(
            run_dir=Path(_gpsdo_cfg.get('run_dir', '/run/gpsdo')),
            serial=_gpsdo_cfg.get('serial'),
        )
        recorder.attach_a_level_provider(_a_probe.poll)
        logger.info(
            f"A-level observer attached (gpsdo run_dir="
            f"{_gpsdo_cfg.get('run_dir', '/run/gpsdo')}, "
            f"serial={_gpsdo_cfg.get('serial') or '*'}); holdover sigma "
            f"now follows the observed A-axis (#41)."
        )
    else:
        logger.warning(
            "A-level NOT observed: [timing.authority_manager.gpsdo].enabled "
            "is unset, so the T6 holdover uses the undisciplined "
            "stand-in (%.2f ppm) rather than the GPSDO-calibrated one "
            "(%.3f ppm). If this station has a GPSDO, enable the probe -- "
            "coasts are being refused far sooner than they need to be. If "
            "it does not, this is correct. See "
            "docs/design/TIMING_AUTHORITY_TWO_AXIS.md and hf-timestd#41.",
            _UNMEAS_A0, _UNMEAS_A1,
        )

    # T5 eligibility is DERIVED from what gpsdo-monitor reports, not typed.
    # THIS is the path the deployed systemd unit runs
    # (python -m hf_timestd.core.core_recorder_v2); cli.py's `daemon` command
    # is a second entry point. Both now call the same resolver, because the
    # enable logic used to be duplicated here and a fix applied only to cli.py
    # would be dead code in production.
    from .gpsdo_capability import resolve_t5_for_config
    lb1421_enabled, _t5_why, _t5_cap, run_dir, serial = \
        resolve_t5_for_config(timing_section)
    logger.info("T5: %s - %s%s", "enabled" if lb1421_enabled else "not enabled",
                _t5_why, f" (model {_t5_cap.model})" if _t5_cap.model else "")
    if (not lb1421_enabled) and _t5_cap.names_second:
        # A Mini streams UBX time-of-day: it can NAME a second even though it
        # cannot place one. Not T5 -- but it is what T6's second-of-day
        # disambiguation needs, and `naming_unavailable` on such a station has
        # a source sitting right here.
        logger.info("T5: this device reports a GPS fix but no PPS - it can name "
                    "a second (T6 disambiguation) though it is not a T5 source")
        from .gpsdo_capability import attach_second_namer
        attach_second_namer(recorder, run_dir, serial, logger)
    if lb1421_enabled:
        from .lb1421_t5_probe import Lb1421T5Probe
        lb1421_probe = Lb1421T5Probe(run_dir=run_dir, serial=serial)
        lb1421_probe.start()
        recorder.attach_lb1421_probe(lb1421_probe)
        logger.info(
            f"T5 LB-1421 NMEA probe attached "
            f"(gpsdo run_dir={run_dir}, serial={serial or '*'}); BPSK PPS "
            f"disambig will prefer GPS direct over chronyc tracking."
        )
    recorder.run()


if __name__ == '__main__':
    main()
