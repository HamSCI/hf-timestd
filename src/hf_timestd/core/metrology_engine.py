#!/usr/bin/env python3
"""
Metrology Engine: Pure DSP Time-of-Arrival Measurement
======================================================
Part of the "Metrology First, Physics Second" architecture.

Responsibility:
1. "The Instrument": Measure what happened (Timestamp, Frequency, Power).
2. "The Facts": Report Raw Time of Arrival (TOA).
3. "No Interpretation": Do NOT attempt to calculate d_clock or propagation delay.
   (Except for basic speed-of-light sanity checks).

Inputs:
- Raw IQ buffer (complex64)
- System Time
- RTP Timestamp

Outputs:
- List[L1MetrologyMeasurement]
"""

import numpy as np
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Dict, List, Tuple, Any
import threading
import json
import math

from hamsci_dsp.geometry import great_circle_km

# Imports
from hf_timestd.models import (
    L1MetrologyMeasurement,
    QualityFlag,
    StationID
)
from hf_timestd.core.wwvh_discrimination import WWVHDiscriminator
try:
    from hf_timestd.core.arrival_pattern_matrix import ArrivalPatternMatrix as ArrivalPatternMatrix
    _ARRIVAL_MATRIX_AVAILABLE = True
except Exception:
    ArrivalPatternMatrix = None  # type: ignore[assignment,misc]
    _ARRIVAL_MATRIX_AVAILABLE = False
from hf_timestd.core.tick_matched_filter import TickMatchedFilter, StationType
from hf_timestd.core.decoder_config import get_decoder_config, DecoderConfig, DecoderComparisonTracker
from hf_timestd.core.tick_edge_detector import TickEdgeDetector
from hf_timestd.core.wwv_bcd_decoder import WWVBCDDecoder
from hf_timestd.core.hop_geometry import (
    hop_geometry,
    n_hops_for_distance,
)
from hf_timestd.core.snr import peak_snr_db_envelope
from hf_timestd.core.timing_consistency_validator import TimingConsistencyValidator
# We keep discriminators as they are signal analysis, not physics modeling.

logger = logging.getLogger(__name__)

# Constants (Same as Phase 2)
EXPECTED_DTYPE = np.complex64
SAMPLE_RATE_FULL = 24000
MAX_EXPECTED_AMPLITUDE = 1.0
AMPLITUDE_WARNING_THRESHOLD = 10.0
SPEED_OF_LIGHT_KM_MS = 299.792458
# Convert SPEED_OF_LIGHT_KM_MS to the seconds-based units the hop-geometry
# helpers use.  Keeping both forms here avoids a unit-conversion bug at the
# call site.
SPEED_OF_LIGHT_KM_S = SPEED_OF_LIGHT_KM_MS * 1000.0  # 299792.458
# F-layer reference height used by the vacuum/no-model fallback (M-M5).
# Matches `propagation_engine.F2_LAYER_HEIGHT_KM`.
_FALLBACK_F2_HEIGHT_KM = 300.0
# Nominal slant-TEC per hop for the 40.3/f² ionospheric delay term
# (matches `propagation_engine.NOMINAL_SLANT_TEC_PER_HOP_TECU`).
_FALLBACK_SLANT_TEC_PER_HOP_TECU = 30.0
# 40.3·10¹⁶ / c (m/s → km/s, TECU → 10¹⁶ el/m²), giving group delay in ms.
# Same value as `propagation_engine.IONO_DELAY_CONSTANT_MS`.
_IONO_DELAY_CONSTANT_MS = 40.3 / SPEED_OF_LIGHT_KM_S * 1e16 / 1e12


def _great_circle_km(lat1_deg: float, lon1_deg: float,
                     lat2_deg: float, lon2_deg: float) -> float:
    """Delegates to hamsci_dsp.geometry.great_circle_km (geodesic WGS-84).

    Pulled out so the vacuum-fallback helper below stays a pure function of
    its inputs."""
    return great_circle_km(lat1_deg, lon1_deg, lat2_deg, lon2_deg)


def _vacuum_hop_fallback_delay(dist_km: float, frequency_hz: float) -> Tuple[float, float]:
    """Geometric + climatological-iono propagation delay (M-M5).

    Returns ``(expected_delay_ms, uncertainty_1sigma_ms)`` for a great-
    circle distance ``dist_km`` at carrier ``frequency_hz``.  Uses the
    shared spherical-Earth hop model (S2) for the geometric slant and a
    40.3/f² group-delay term against a nominal slant TEC per hop for
    the dispersive ionospheric contribution.  Uncertainty is the per-hop
    geometric uncertainty plus the (uncertain) climatological iono term.

    Replaces the previous ``light_time × 1.15`` heuristic, which had no
    physical basis and was frequency-blind.
    """
    if dist_km <= 0:
        return 0.0, 15.0

    hops = n_hops_for_distance(dist_km, _FALLBACK_F2_HEIGHT_KM)
    geom = hop_geometry(dist_km, _FALLBACK_F2_HEIGHT_KM, hops)
    geometric_delay_ms = geom.path_length_km / SPEED_OF_LIGHT_KM_S * 1000.0

    f_mhz = frequency_hz / 1e6
    if f_mhz > 0:
        iono_delay_ms = (
            _IONO_DELAY_CONSTANT_MS
            * _FALLBACK_SLANT_TEC_PER_HOP_TECU * hops
            / (f_mhz ** 2)
        )
    else:
        iono_delay_ms = 0.0

    total_delay_ms = geometric_delay_ms + iono_delay_ms
    # Carry the climatological iono term as its own uncertainty — TEC
    # routinely varies by its own magnitude across the day.
    uncertainty_ms = 3.0 * hops + iono_delay_ms
    return total_delay_ms, uncertainty_ms


#: Where the Offset Judge publishes what it is doing.  A consumer that
#: reasons about WHERE a signal arrived needs to know how well the clock
#: it measured against is known, and this is the surface that says.
_JUDGE_STATUS_PATH = "/run/hf-timestd/offset_judge.json"


def _judge_reference():
    """``(sigma_ms, tier)`` from the judge, or ``(None, None)``.

    Returns None rather than zero when unavailable: a missing reading is
    not evidence of a perfect ruler, and treating it as one is how the
    gate ended up running with no abstention path at all.
    """
    try:
        import json
        with open(_JUDGE_STATUS_PATH) as fh:
            d = json.load(fh)
    except Exception:  # noqa: BLE001 — the judge is advisory here
        return (None, None)
    judge = d.get("judge") or {}
    tier = judge.get("tier")
    # The ADOPTED BENCH's sigma, because that is the uncertainty which
    # actually reaches an arrival time.  buffer_timing.sample0_utc is
    # radiod's RTP/GPS pair plus the judge's offset_ns, so the judge's own
    # uncertainty on "what time is it" is what an arrival inherits.
    #
    # NOT label_plane.sigma_ns.  That is the uncertainty of the (label -
    # host) PLANE TERM, which the live RTP path never applies.  Reaching
    # for it read 3.9 ms where the bench reads 0.6-0.9, and at k=3 that is
    # 11.8 ms of slack a side against an 18 ms separation -- so the
    # windows merged and the gate abstained on every single minute.  It
    # was refusing correctly from the wrong number.
    sig = judge.get("sigma_ns")
    if sig is None:
        sig = (d.get("label_plane") or {}).get("sigma_ns")
    if sig is None:
        return (None, tier)
    return (float(sig) / 1e6, tier)


#: Free space, km per millisecond.
_C_KM_PER_MS = 299.792458


def freespace_floors_ms(receiver_lat: float, receiver_lon: float,
                        frequency_mhz: float) -> Dict[str, float]:
    """Great-circle free-space time to each live station, per channel.

    `arrival_windows` takes these as a HARD early bound: nothing accelerates,
    so an arrival before this is not that station by any mechanism, whatever
    the tolerances say.

    Two corrections over the version this replaces, both in the direction of
    admitting less:

    * It uses the shared WGS-84 geodesic rather than a local spherical
      approximation on R=6371 km.  The sphere UNDERSTATED the distance — by
      2.7 km to WWV, 10.4 km to WWVH and 24.0 km to BPM from AC0G — so the
      floors sat 8.9, 34.5 and 80.0 us too LOW and admitted arrivals the
      physics forbids.
    * It uses the antenna that radiates THIS frequency where the operator
      publishes one.  NIST publishes WWVH's four separately, and a metrology
      channel is one frequency, so the floor can name the right antenna.  The
      replay harness already did this; while the engine did not, the two
      adjudicated against different windows.

    Retired stations get no floor: they cannot arrive.
    """
    floors: Dict[str, float] = {}
    from hamsci_dsp.stations import BUILTIN_CATALOG as _CAT
    for name in _live_station_names():
        station = _CAT.get(name)
        if station is None:
            continue
        lat, lon = station.antenna_for(frequency_mhz)
        floors[name] = great_circle_km(
            receiver_lat, receiver_lon, lat, lon) / _C_KM_PER_MS
    return floors


def _live_station_names():
    """Stations still transmitting, in catalogue order.

    Falls back to the historical hard-coded set only if the catalogue
    cannot be read, and never silently includes a retired station when
    the catalogue is available.
    """
    try:
        from hamsci_dsp.stations import BUILTIN_CATALOG
        return [s.name for s in BUILTIN_CATALOG.active_stations()]
    except Exception:  # noqa: BLE001 — a catalogue read must not stop metrology
        return ['WWV', 'WWVH', 'BPM']


class MetrologyEngine:
    """
    Metrology Engine: Pure DSP processing for Time-of-Arrival.
    Orchestrates Tone Detection and Channel Characterization.
    
    The engine measures each broadcast at its expected arrival on the
    registered timeline (radiod's GPS_TIME/RTP_TIMESNAP pair; the Offset
    Judge supplies the correction).  It knows where second 0 falls and
    searches only the propagation window around it.  The FUSION mode that
    once bootstrapped a UTC offset from HF before searching retired
    2026-09-04 with the `[timing] authority` key (RESIDUE_AUDIT §3.4).
    """
    
    def __init__(
        self,
        raw_buffer_dir: Path,
        output_dir: Path,
        channel_name: str,
        frequency_hz: float,
        receiver_grid: str,
        sample_rate: int = SAMPLE_RATE_FULL,
        precise_lat: Optional[float] = None,
        precise_lon: Optional[float] = None,
        enable_physics_products: bool = True,  # False = timing-only, skip secondary-arrival search
        bcd_leap_notice: bool = True,  # decode WWV BCD second 3 (leap-second warning) on dedicated WWV channels
    ):
        self.raw_buffer_dir = Path(raw_buffer_dir)
        self.output_dir = Path(output_dir)
        self.channel_name = channel_name
        self.frequency_hz = frequency_hz
        self.frequency_mhz = frequency_hz / 1e6
        self.receiver_grid = receiver_grid
        self.sample_rate = sample_rate
        self.precise_lat = precise_lat
        self.precise_lon = precise_lon
        self.enable_physics_products = enable_physics_products
        # WWV/WWVH BCD leap-second warning (second 3) -> L1 leap_second_notice.
        # Runs only on the dedicated WWV channels (20/25 MHz): on shared
        # channels WWV and WWVH both key the 100 Hz subcarrier and the pulse
        # widths overlap.  Decoder built lazily on first use.
        self.bcd_leap_notice_enabled = bool(bcd_leap_notice)
        self._bcd_leap_decoder: Optional[WWVBCDDecoder] = None
        self._last_leap_second_notice: Dict[str, str] = {}
        self._last_logged_leap_notice: Optional[str] = None

        # Pre-allocated buffers for zero-allocation DSP
        self._max_samples = 65 * self.sample_rate
        self._envelope_buffer = np.empty(self._max_samples, dtype=np.float32)

        # Initialize sub-components
        self._init_components()
        
        # Initialize Arrival Pattern Matrix for physics-based validation
        self._init_arrival_matrix()
        
        # Initialize Timing Consistency Validator for multi-constraint validation
        self._init_timing_validator()
        
        # State
        self._lock = threading.Lock()
        self.minutes_processed = 0

        # Geometry-key rejections (see _geometry_impossible).  A rejected
        # row is withheld from L1, so fusion sees a missing row, not a
        # fault.  A minute where they are the majority is what a ruler
        # running early past the bound looks like, so it is raised as a
        # condition (onset, periodic count, clear) and the running count
        # rides the per-channel status.json.
        from .condition_log import ConditionLog
        self._geometry_conditions = ConditionLog(logger)
        self.geometry_rejections_total = 0
        self._geometry_last_minute = (0, 0)     # (rejected, detections)
        
        # Detection gap tracking: last physics-validated detection time per station.
        # Used to emit WARNING when a station goes dark for >5 minutes.
        # §3.4 Low: the `_last_*` attributes below are per-channel state
        # owned by exactly one writer thread -- the one driving
        # ``process_minute`` -- and one reader (the metrology service's
        # post-processing pass that runs synchronously after the same
        # writer's call returns).  No re-entrancy or cross-thread
        # mutation should reach these.  If a future change introduces a
        # second writer, this contract needs an explicit lock; today
        # the single-owner discipline is enforced by the caller.
        self._last_validated_detection: Dict[str, float] = {}  # station -> unix time
        self._gap_warning_emitted: Dict[str, float] = {}  # station -> last warning time
        self._DETECTION_GAP_THRESHOLD_S = 300.0  # 5 minutes
        self._GAP_WARNING_INTERVAL_S = 300.0  # Don't spam: one warning per 5 min
        
        # Edge detection results (per-second onset timing)
        self._last_edge_results: Dict[str, Any] = {}

        # Every EdgeEnsembleResult produced this minute, flat (not keyed by
        # station) -- the acquirer's feed-back path (T3 self-registration
        # spec §5) reads this list; reset at the top of each process_minute.
        #
        # Named apart from `_last_edge_results` above ON PURPOSE (final
        # review, M1): the two used to differ by a single underscore and
        # hold different types (that one is a dict keyed by station, this
        # one a flat list), and `_process_minute_data` reads both a few
        # dozen lines apart -- a name that invited exactly the wrong
        # getattr.
        self.edge_results_this_minute: List[Any] = []

        
        # NOTE (§3.4 Low): a `bpm_calibration` dict + `_load_calibration`
        # / `_save_calibration` JSON round-trip lived here.  The dict was
        # initialised, optionally loaded from disk, and the saver was
        # never called -- the value was also never *read* anywhere
        # downstream.  Removed; if a future BPM offset calibration is
        # added it should land on a dedicated dataclass with explicit
        # consumers, not a free-floating dict.
        
        logger.info(
            f"MetrologyEngine initialized for {channel_name} "
            f"({self.frequency_mhz} MHz)")

    def _init_components(self):
        """Initialize discriminators and detectors."""
        try:
            # 1. WWV/WWVH Discriminator (includes BCD and Doppler)
            self.discriminator = WWVHDiscriminator(
                channel_name=self.channel_name,
                receiver_grid=self.receiver_grid,
                sample_rate=self.sample_rate
            )
            self.discriminator.frequency_mhz = self.frequency_mhz
            
            # 2. BPM Discriminator
            bpm_active_hours = set(range(24))
            if abs(self.frequency_mhz - 2.5) < 0.1:
                bpm_active_hours = {0} | set(range(8, 24))
            elif abs(self.frequency_mhz - 15.0) < 0.1:
                bpm_active_hours = set(range(1, 9))

            # Free-space great-circle delays: the hard floor the arrival
            # gate enforces.  Scatter delays a tick; nothing accelerates
            # one, so an arrival earlier than this is not that station by
            # any mechanism.  Computed here rather than defaulted, because
            # the fallback (modelled delay less the early tolerance) sits
            # BELOW the physical floor and would admit impossible arrivals.
            try:
                self._station_freespace_ms = freespace_floors_ms(
                    self.precise_lat, self.precise_lon, self.frequency_mhz)
            except Exception as _exc:  # noqa: BLE001 — a floor is optional, not fatal
                logger.debug("%s: free-space floors unavailable: %s",
                             self.channel_name, _exc)
                self._station_freespace_ms = None

            from hf_timestd.core.bpm_discriminator import BPMDiscriminator
            self.bpm_discriminator = BPMDiscriminator(
                receiver_lat=self.precise_lat,
                receiver_lon=self.precise_lon,
                channel_name=self.channel_name,
                active_hours=bpm_active_hours
            )

            # 3. Multi-Station Detector (Used for cross-freq guidance logic)
            # Note: We are using it for DSP purposes (signal presence), not physics solving.
            from hf_timestd.core.multi_station_detector import MultiStationDetector
            self.multi_station_detector = MultiStationDetector(
                receiver_lat=self.precise_lat,
                receiver_lon=self.precise_lon,
                sample_rate=self.sample_rate
            )
            
            # 4. Correlator Bank (Optional, if coords available)
            if self.precise_lat is not None and self.precise_lon is not None:
                from hf_timestd.core.correlator_bank import CorrelatorBank
                self.correlator_bank = CorrelatorBank(
                    receiver_lat=self.precise_lat,
                    receiver_lon=self.precise_lon,
                    sample_rate=self.sample_rate,
                    calibrated=False
                )
            else:
                self.correlator_bank = None
                
            # 6. Tick Matched Filters for per-second timing (55+ estimates/minute)
            self.tick_filters: Dict[StationType, TickMatchedFilter] = {}
            self._init_tick_filters()
            
            # 7. Tick Edge Detector for per-second onset timing (57 edges/minute)
            # Detects the onset step of each tick via differential envelope,
            # overcoming the intermod and low-processing-gain problems that
            # prevented use of 5ms WWV/WWVH ticks in the matched filter.
            self.edge_detector = TickEdgeDetector(sample_rate=self.sample_rate)
            
            # 8. Decoder config and A/B comparison tracker
            self.decoder_config = get_decoder_config()
            self.pll_decoders = {}  # PLL flywheel decoders for A/B comparison
            if self.decoder_config.enable_ab_comparison:
                self.comparison_tracker = DecoderComparisonTracker(self.decoder_config)
                # Initialize PLL decoders for each station type
                from hf_timestd.core.tick_pll_decoder import TickPLLDecoder
                for station_type in self.tick_filters.keys():
                    self.pll_decoders[station_type] = TickPLLDecoder(
                        sample_rate=self.sample_rate,
                        station_type=station_type.value,
                        window_ms=self.decoder_config.pll_window_ms,
                        alpha=self.decoder_config.pll_alpha,
                        max_missed=self.decoder_config.pll_max_missed
                    )
                logger.info(f"{self.channel_name}: A/B comparison enabled - MF + PLL decoders running")
            else:
                self.comparison_tracker = None
                
        except ImportError as e:
            logger.error(f"Failed to initialize Metrology components: {e}")
            raise

    def _init_arrival_matrix(self):
        """
        Initialize the Arrival Pattern Matrix for physics-based validation.
        
        The matrix provides expected arrival times based on:
        - Geography (receiver and station locations)
        - Frequency (affects ionospheric reflection height)
        - UTC time (affects ionospheric conditions via IRI-2020)
        
        This replaces historical calibration with physics-based predictions.
        """
        self.arrival_matrix = None
        
        if self.precise_lat is not None and self.precise_lon is not None:
            try:
                self.arrival_matrix = ArrivalPatternMatrix(
                    receiver_lat=self.precise_lat,
                    receiver_lon=self.precise_lon,
                    sample_rate=self.sample_rate,
                    enable_iri=True  # Use IRI-2020 if available
                )
                logger.info(f"ArrivalPatternMatrix initialized for {self.channel_name}")
            except Exception as e:
                logger.warning(f"Could not initialize ArrivalPatternMatrix: {e}")
                self.arrival_matrix = None
        else:
            logger.info(f"ArrivalPatternMatrix not initialized (no precise coordinates)")

    def _init_timing_validator(self):
        """
        Initialize the Timing Consistency Validator for multi-constraint validation.
        
        The validator exploits multiple timing constraints:
        - Intra-minute: arrival sequence, cross-station consistency, cross-frequency TEC
        - Inter-minute: sample interval stability, arrival time stability
        
        This provides additional validation beyond the physics-based arrival matrix.
        """
        self.timing_validator = None
        
        if self.precise_lat is not None and self.precise_lon is not None:
            try:
                self.timing_validator = TimingConsistencyValidator(
                    receiver_lat=self.precise_lat,
                    receiver_lon=self.precise_lon,
                    sample_rate=self.sample_rate,
                    history_minutes=60  # Track 1 hour of history
                )
                
                # Wire up TEC feedback: validator -> arrival matrix
                # When validator computes TEC, it feeds back to refine arrival predictions
                if self.arrival_matrix is not None:
                    self.timing_validator.set_tec_callback(self.arrival_matrix.update_measured_tec)
                    logger.info(f"TEC feedback enabled: validator -> arrival matrix")
                
                logger.info(f"TimingConsistencyValidator initialized for {self.channel_name}")
            except Exception as e:
                logger.warning(f"Could not initialize TimingConsistencyValidator: {e}")
                self.timing_validator = None
        else:
            logger.debug(f"TimingConsistencyValidator not initialized (no precise coordinates)")

    def _init_tick_filters(self):
        """
        Initialize per-second tick matched filters based on channel type.
        
        Creates filters for stations that can be received on this channel:
        - SHARED channels: WWV, WWVH, BPM
        - WWV-only channels (20, 25 MHz): WWV only
        """
        channel_upper = self.channel_name.upper()
        
        if 'WWV_20' in channel_upper or 'WWV_25' in channel_upper:
            # WWV-only channels (20, 25 MHz)
            self.tick_filters[StationType.WWV] = TickMatchedFilter(
                station=StationType.WWV,
                sample_rate=self.sample_rate
            )
            logger.info(f"{self.channel_name}: WWV tick filter initialized (57 ticks/min)")
            
        elif 'SHARED' in channel_upper:
            # Shared channels (2.5, 5, 10, 15 MHz) - WWV, WWVH, BPM all possible
            self.tick_filters[StationType.WWV] = TickMatchedFilter(
                station=StationType.WWV,
                sample_rate=self.sample_rate
            )
            self.tick_filters[StationType.WWVH] = TickMatchedFilter(
                station=StationType.WWVH,
                sample_rate=self.sample_rate
            )
            self.tick_filters[StationType.BPM] = TickMatchedFilter(
                station=StationType.BPM,
                sample_rate=self.sample_rate
            )
            logger.info(f"{self.channel_name}: WWV/WWVH/BPM tick filters initialized (57+57+59 ticks/min)")

    def prepare_audio(self, iq_samples: np.ndarray) -> np.ndarray:
        """The real envelope with DC removed — the detector's and the
        acquirer's common input (one measurand, one ruler)."""
        envelope = np.abs(iq_samples)
        return envelope - np.mean(envelope)

    def expected_delays_s(self, system_time: float, minute_utc: int) -> Dict[str, float]:
        """Geometric expected delays (seconds): the ``delay_s`` of each entry
        of :meth:`expected_delay_details`."""
        return {s: d["delay_s"]
                for s, d in self.expected_delay_details(system_time, minute_utc).items()}

    # Closed vocabulary for the stored ionospheric-source label, normalised
    # in ONE place.  Raw strings come from hamsci-dsp (data_service,
    # arrival_matrix, model) and from this module's vacuum path.
    # ``iono_source`` is the BASE model; hamsci-dsp appends "+giro" to any
    # base when GIRO data adjusted it, and that suffix becomes the separate
    # boolean ``iono_giro``.  What each label means physically:
    #   wamipe      WAM-IPE assimilative model
    #   iri         IRI-2020 climatology
    #   parametric  hamsci-dsp's internal parametric climatology
    #               (also its "climatological_fallback")
    #   static      fixed-constants tier; also "fallback", hamsci-dsp's
    #               default tag when no ionospheric data arrived
    #   ionex       IONEX TEC product
    #   calibrated  calibrated model
    #   none        no ionospheric term at all: pure geometric delay
    #               (arrival_matrix "legacy", iono_delay_ms = 0)
    #   vacuum      this module's last-resort path (raw "vacuum_fallback"):
    #               a nominal climatological TEC term, not a model
    #   unknown     absent, "matrix" (a provider, not an ionosphere), or a
    #               string not listed here (logged once)
    _IONO_SOURCES = frozenset({"wamipe", "iri", "parametric", "static", "ionex",
                               "calibrated", "vacuum", "none", "unknown"})
    _IONO_SOURCE_ALIASES = {
        "fallback": "static",
        "climatological_fallback": "parametric",
        "legacy": "none",
        "vacuum_fallback": "vacuum",
        "matrix": "unknown",
    }
    _iono_source_logged: set = set()

    @classmethod
    def _normalize_iono_source(cls, raw: Optional[str]) -> Tuple[str, bool]:
        """Return ``(base_source, giro_flag)`` for a raw source string."""
        if raw is None:
            return "unknown", False
        key = str(raw).strip().lower()
        giro = key.endswith("+giro")
        if giro:
            key = key[:-len("+giro")]
        if key in cls._IONO_SOURCES:
            return key, giro
        if key in cls._IONO_SOURCE_ALIASES:
            return cls._IONO_SOURCE_ALIASES[key], giro
        if str(raw) not in cls._iono_source_logged:
            cls._iono_source_logged.add(str(raw))
            logger.warning("Unrecognised ionospheric data source %r; recorded as unknown", raw)
        return "unknown", giro

    def expected_delay_details(self, system_time: float,
                               minute_utc: int) -> Dict[str, Dict[str, Any]]:
        """Expected delay per station that can be on the air at this minute
        on this frequency, with the mode and ionospheric source that made it.

        Each value: ``{"delay_s", "sigma_ms", "mode", "iono_source",
        "iono_giro", "iono_source_raw"}``.  ``mode`` and the raw source come from
        ``_last_prediction_meta`` (``propagation_mode``, ``data_source``)
        read right after that station's own prediction; ``iono_source`` is
        the base model in the closed vocabulary and ``iono_giro`` flags a
        "+giro" suffix; absent values read
        ``unknown``.
        ``minute_utc`` is the minute boundary in Unix seconds;
        ``eligible_candidates`` wants minute-of-hour and hour-of-day,
        derived here.
        """
        from hf_timestd.core.station_arrival_gate import eligible_candidates
        delays_ms: Dict[str, float] = {}
        extras: Dict[str, Dict[str, Any]] = {}
        for station in _live_station_names():
            self._last_prediction_meta = {}
            expected_delay_ms, _dist_km, unc_ms = self._predict_geometric_delay(station, system_time)
            if expected_delay_ms > 0:
                delays_ms[station] = expected_delay_ms
                meta = getattr(self, '_last_prediction_meta', None) or {}
                raw = meta.get('data_source')
                base, giro = self._normalize_iono_source(raw)
                extras[station] = {
                    "sigma_ms": float(unc_ms),
                    "mode": meta.get('propagation_mode') or 'unknown',
                    "iono_source": base,
                    "iono_giro": giro,
                    "iono_source_raw": raw,
                }
        # ONE minute-boundary derivation (review M1): round to the nearest
        # whole minute rather than trusting the caller's minute_utc to
        # already be exactly aligned, and hand this same mb to
        # _log_arrival_gate so its log-only gate agrees with this one.
        mb = int(round(float(minute_utc) / 60.0)) * 60
        utc_hour = (mb // 3600) % 24
        bpm_hours = getattr(getattr(self, "bpm_discriminator", None), "active_hours", None)
        try:
            from hf_timestd.core.wwv_constants import STATION_CATALOG as _CAT
            st_freqs = {n: list(_CAT.get(n).frequencies_mhz) for n in _live_station_names()
                        if _CAT.get(n) is not None}
        except Exception:  # noqa: BLE001
            st_freqs = None
        eligible = eligible_candidates(delays_ms, utc_minute=(mb // 60) % 60,
                                       utc_hour=utc_hour, bpm_active_hours=bpm_hours,
                                       frequency_mhz=self.frequency_mhz,
                                       station_frequencies=st_freqs)
        return {s: {"delay_s": d / 1000.0, **extras[s]} for s, d in eligible.items()}

    def _validate_input(self, iq_samples: np.ndarray) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Validate and normalize input samples."""
        # Same logic as Phase2TemporalEngine
        metrics = {'amplitude_warning': False}
        if iq_samples.dtype != EXPECTED_DTYPE:
            iq_samples = iq_samples.astype(EXPECTED_DTYPE)
        
        max_amp = float(np.max(np.abs(iq_samples)))
        if max_amp > AMPLITUDE_WARNING_THRESHOLD:
            logger.warning(f"High amplitude: {max_amp}")
            metrics['amplitude_warning'] = True
            
        if max_amp > MAX_EXPECTED_AMPLITUDE:
            iq_samples = iq_samples / max_amp
            
        return iq_samples, metrics

    def _predict_geometric_delay(self, station: str, utc_time: Optional[float] = None) -> Tuple[float, float, float]:
        """
        Calculate expected propagation delay using physics-based models.
        
        Priority:
        1. ArrivalPatternMatrix (uses HFPropagationModel internally — multi-mode,
           frequency-dependent ionospheric delay, adaptive uncertainty)
        2. HFPropagationModel directly (if matrix not available)
        3. Simple light-speed calculation with ionospheric overhead (last resort)
        
        Returns: (expected_delay_ms, distance_km, uncertainty_1sigma_ms)
        
        Side effect: populates self._last_prediction_meta with model metadata
        for traceability (data_source, model_confidence, propagation_mode).
        """
        from datetime import datetime, timezone
        if utc_time is not None:
            dt = datetime.fromtimestamp(utc_time, tz=timezone.utc)
        else:
            dt = datetime.now(timezone.utc)
        
        # Try ArrivalPatternMatrix first (physics-based, may use HFPropagationModel)
        if self.arrival_matrix is not None:
            try:
                arrival = self.arrival_matrix.get_expected_arrivals(dt).get_arrival(
                    station, self.frequency_mhz
                )
                if arrival is not None:
                    self._last_prediction_meta = {
                        'data_source': getattr(arrival, 'data_source', 'matrix'),
                        'model_confidence': getattr(arrival, 'model_confidence', 0.0),
                        'propagation_mode': getattr(arrival, 'propagation_mode', '1F'),
                    }
                    return (
                        arrival.expected_delay_ms,
                        arrival.great_circle_km,
                        arrival.uncertainty_3sigma_ms / 3.0  # Return 1-sigma
                    )
            except Exception as e:
                logger.debug(f"ArrivalPatternMatrix lookup failed: {e}")
        
        # Try HFPropagationModel directly (cached instance)
        if self.precise_lat is not None and self.precise_lon is not None:
            try:
                if not hasattr(self, '_prop_model_fallback') or self._prop_model_fallback is None:
                    from .propagation_model import HFPropagationModel
                    self._prop_model_fallback = HFPropagationModel(
                        receiver_lat=self.precise_lat,
                        receiver_lon=self.precise_lon,
                        enable_realtime=True
                    )
                prediction = self._prop_model_fallback.predict(station, self.frequency_mhz, dt)
                if prediction.primary_delay_ms > 0:
                    self._last_prediction_meta = {
                        'data_source': prediction.data_source,
                        'model_confidence': prediction.model_confidence,
                        'propagation_mode': prediction.primary_mode,
                    }
                    return (
                        prediction.primary_delay_ms,
                        prediction.distance_km,
                        prediction.primary_uncertainty_1sigma_ms  # explicit 1-sigma (P-H13)
                    )
            except Exception as e:
                logger.debug(f"HFPropagationModel fallback failed: {e}")
        
        # Last resort: 1-hop slant-range geometric fallback (M-M5).
        #
        # The previous "light_time × 1.15" heuristic fabricated a 15 %
        # propagation overhead that has no physical basis — both the
        # geometric slant and the ionospheric delay depend on path length
        # and (for the iono term) on frequency, neither of which the
        # ×1.15 multiplier captures. A 500 km path overstated delay by
        # ~1.5 ms; a 5000 km path understated it by ~5 ms; and the
        # frequency-blind iono part scaled wrong by ~25× across the
        # 2.5–25 MHz broadcast bands.
        #
        # Use the shared spherical-Earth hop model and the standard
        # 40.3/f² group-delay term against a climatological slant TEC
        # per hop — same recipe as `propagation_engine._estimate_geometric`
        # (P-M19), so the fallback agrees with the primary path when
        # both run on the same geometry.
        from .wwv_constants import STATION_LOCATIONS
        STATIONS = {k: {'lat': v['lat'], 'lon': v['lon']} for k, v in STATION_LOCATIONS.items()}

        if station not in STATIONS or self.precise_lat is None or self.precise_lon is None:
            return 0.0, 0.0, 500.0  # Blind fallback

        st = STATIONS[station]
        dist_km = _great_circle_km(
            self.precise_lat, self.precise_lon, st['lat'], st['lon']
        )
        expected_delay_ms, uncertainty_ms = _vacuum_hop_fallback_delay(
            dist_km, self.frequency_hz
        )

        self._last_prediction_meta = {
            'data_source': 'vacuum_fallback',
            'model_confidence': 0.0,
            'propagation_mode': 'vacuum',
        }
        return expected_delay_ms, dist_km, uncertainty_ms

    @staticmethod
    def _get_tone_duration(station_name: str, sec_in_minute: int, minute_in_hour: int = 0) -> float:
        """
        Return the correct tone duration (seconds) for a given station and second.
        
        This ensures the matched filter template matches the actual signal duration,
        maximizing processing gain.  Key durations:
        
        WWV/WWVH (shared channels):
            Second 0:  0.800s  (minute marker — PRIMARY timing anchor)
            Others:    0.0     (5ms ticks DROPPED: ±50ms jitter, confounded
                                by 2nd harmonics of 500/600 Hz tones)
            
        BPM:
            Second 0:  0.300s  (minute marker)
            UT1 minutes (25-29, 55-59): 0.100s  (100ms ticks — usable)
            UTC minutes: 0.0   (10ms ticks DROPPED: same jitter problem)
        """
        if station_name in ('WWV', 'WWVH'):
            if sec_in_minute == 0:
                return 0.800  # Minute marker — PRIMARY timing anchor
            else:
                return 0.0    # Drop 5ms ticks: ±50ms jitter, confounded by
                              # 2nd harmonics of 500/600 Hz tones on shared channels
        
        elif station_name == 'BPM':
            if sec_in_minute == 0:
                return 0.300  # Minute marker
            elif minute_in_hour in (25, 26, 27, 28, 29, 55, 56, 57, 58, 59):
                return 0.100  # 100ms UT1 ticks — usable
            else:
                return 0.0    # Drop 10ms UTC ticks: same jitter problem as WWV 5ms
        
        else:
            return 0.0  # Unknown station — skip

    def _decode_leap_second_notice(
        self,
        iq_samples: np.ndarray,
        is_dedicated: bool,
        measurements,
        expected_delays_by_station: Dict[str, float],
    ) -> Dict[str, str]:
        """``{'WWV': 'positive'|'none'}`` from the BCD leap-second warning
        bit (second 3) this minute, or ``{}``.

        Only on a dedicated WWV channel, only when WWV was detected this
        minute (so the 60 s buffer really holds its time code), and only
        from a decode that recovered the minute and hour with confidence
        >= 0.6 -- a flipped bit 3 alone must not announce a leap second.
        WWV's format carries the warning without a sign; the hold treats
        positive and negative alike, so the notice reads 'positive'.
        """
        if not (self.bcd_leap_notice_enabled and is_dedicated):
            return {}
        if not any(m.get('station') == 'WWV' and m.get('detected') for m in measurements):
            return {}
        try:
            if self._bcd_leap_decoder is None:
                self._bcd_leap_decoder = WWVBCDDecoder(
                    sample_rate=self.sample_rate, channel_name=self.channel_name)
            delay_ms = float(expected_delays_by_station.get('WWV', 0.0) or 0.0)
            offset = int(round(delay_ms / 1000.0 * self.sample_rate))
            res = self._bcd_leap_decoder.decode_minute(iq_samples, second_offset_samples=offset)
        except Exception as exc:
            logger.debug(f"{self.channel_name}: BCD leap decode failed: {exc}")
            return {}
        if not res.detected or res.decode_confidence < 0.6 or res.leap_second_pending is None:
            return {}
        notice = 'positive' if res.leap_second_pending else 'none'
        if notice != self._last_logged_leap_notice:
            self._last_logged_leap_notice = notice
            (logger.warning if notice != 'none' else logger.info)(
                f"{self.channel_name}: WWV BCD leap-second warning bit = "
                f"{int(res.leap_second_pending)} (conf {res.decode_confidence:.2f}) "
                f"-> leap_second_notice={notice}")
        return {'WWV': notice}

    def _minute_marker_anchors(self, measurements) -> Dict[str, Tuple[int, float]]:
        """Per station, the measured minute-marker onset as an anchor for the
        per-second tick search: ``{station: (utc_second, onset_sample)}``.

        Only a correlator detection of second 0 counts (not an edge synth):
        ``arrival_ms`` is the leading-edge onset relative to buffer sample 0
        after the long-tone correction in _measure_tone_at_known_time, and
        the correlator ran ahead of the edge ensemble on this buffer.  The
        highest-SNR marker wins if the loop tried more than one.
        """
        anchors: Dict[str, Tuple[int, float, float]] = {}
        for m in measurements:
            if not m.get('detected'):
                continue
            if str(m.get('detection_method', '')).startswith('edge_ensemble'):
                continue
            utc_sec = m.get('utc_second')
            arrival_ms = m.get('arrival_ms')
            if utc_sec is None or arrival_ms is None or int(utc_sec) % 60 != 0:
                continue
            snr = float(m.get('corr_snr_db', 0.0) or 0.0)
            prev = anchors.get(m['station'])
            if prev is None or snr > prev[2]:
                anchors[m['station']] = (int(utc_sec), float(arrival_ms), snr)
        return {s: (u, a * self.sample_rate / 1000.0) for s, (u, a, _snr) in anchors.items()}

    def _check_signal_presence(self, iq_samples: np.ndarray) -> bool:
        """Check whether any tick-frequency energy is present in this buffer.
        
        Examines a 1-second slice from mid-buffer at the primary tick
        frequencies (1000 Hz for WWV/BPM, 1200 Hz for WWVH).  If no
        energy is found, the minute is likely a station ID / silent
        period and tick phase extraction would correlate pure noise.
        
        Returns:
            True if signal energy detected at any tick frequency.
        """
        try:
            from scipy.signal import butter, sosfiltfilt
            
            # Sample 1 second from the middle of the buffer
            mid = len(iq_samples) // 2
            half_sec = self.sample_rate // 2
            start = max(0, mid - half_sec)
            end = min(len(iq_samples), mid + half_sec)
            chunk = iq_samples[start:end]
            
            if len(chunk) < self.sample_rate // 4:
                return False
            
            # AM demodulate: tick frequencies (1000/1200 Hz) are modulation
            # tones that exist in the envelope, not in the baseband IQ.
            envelope = np.abs(chunk)
            
            # Check each tick frequency used on this channel
            channel_upper = self.channel_name.upper()
            if 'SHARED' in channel_upper:
                freqs = [1000, 1200]  # WWV + WWVH
            else:
                freqs = [1000]
            
            nyquist = self.sample_rate / 2
            noise_power = float(np.mean(envelope**2))
            if noise_power <= 0:
                return False
            
            for freq in freqs:
                bw = 100.0  # ±100 Hz
                low, high = freq - bw, freq + bw
                if low <= 0 or high >= nyquist:
                    continue
                sos = butter(4, [low, high], btype='band', fs=self.sample_rate, output='sos')
                filtered = sosfiltfilt(sos, envelope)
                band_power = float(np.mean(filtered**2))
                
                # Band power relative to total power — if the tone is present,
                # the 200 Hz band should contain a meaningful fraction of energy.
                # Threshold: -80 dB absolute or 10× above expected noise floor
                # in a 200 Hz band (noise_power * 200/nyquist).
                expected_noise_in_band = noise_power * (200.0 / nyquist)
                if expected_noise_in_band > 0 and band_power > 3.0 * expected_noise_in_band:
                    return True
            
            return False
        except Exception as e:
            logger.warning(f"Signal presence check failed: {e}")
            return True  # Fail open — run tick filter if check fails

    def _find_all_correlation_peaks(
        self,
        correlation: np.ndarray,
        dominant_peak_idx: int,
        noise_envelope: np.ndarray,
        n_template: int,
        start_sample: int,
        min_corr_snr_db: float = 7.42,  # S4-finish: bumped 1.42 dB to match
                                        # the median→σ shift; preserves the
                                        # historical 6 dB-in-peak/median gate.
        max_peaks: int = 6,
        mainlobe_samples: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Find all significant peaks in the correlation envelope.

        Each peak represents a distinct propagation path (e.g. 2F2, 3F2, 4F2
        arriving at different delays).  Peaks are separated by at least
        ``mainlobe_samples`` so a single arrival's autocorrelation lobe is
        not re-detected as multiple peaks.

        Args:
            correlation:       Full correlation envelope (already computed).
            dominant_peak_idx: Index of the already-identified dominant peak.
            noise_envelope:    1-D noise-region slice of ``correlation`` —
                               a Rayleigh envelope.  σ̂ is recovered via
                               :func:`core.snr.peak_snr_db_envelope` (S4-finish)
                               so this site reports SNR consistently with
                               the rest of the codebase.
            n_template:        Template length in samples.
            start_sample:      Offset of measurement_region from audio_signal start.
            min_corr_snr_db:   Minimum corr SNR for a secondary peak to be recorded.
            max_peaks:         Maximum number of peaks to return (including dominant).
            mainlobe_samples:  Half-width (in samples) of the suppression
                               region around each found peak.  Defaults to
                               ``n_template // 2`` — the half-amplitude
                               width of the autocorrelation main lobe for
                               a windowed sinusoidal template (M-M8).

                               The previous default of ``n_template``
                               (full main-lobe radius) erased every
                               multipath arrival closer than the template
                               duration — for the 800 ms minute marker,
                               that meant 1–800 ms multipath was
                               unreportable.  ``n_template // 2`` is the
                               Rayleigh-resolution criterion; closer
                               multipath fundamentally requires CLEAN
                               deconvolution (see
                               :meth:`TickEdgeDetector._clean_deconvolve`),
                               which this plain peak finder does not do.

        Returns:
            List of dicts, each with keys:
                peak_rank        int   0 = dominant, 1 = next strongest, ...
                peak_idx         int   index into correlation array
                arrival_sample   int   index into audio_signal
                corr_snr_db      float correlation SNR of this peak
                peak_value       float raw correlation value
        """
        if len(correlation) == 0 or len(noise_envelope) == 0:
            return []

        if mainlobe_samples is None:
            mainlobe_samples = max(1, n_template // 2)

        peaks: List[Dict[str, Any]] = []
        suppressed = np.zeros(len(correlation), dtype=bool)

        for rank in range(max_peaks):
            search = np.where(suppressed, 0.0, correlation)
            if search.max() <= 0:
                break

            idx = int(np.argmax(search))
            val = float(correlation[idx])
            snr_db = peak_snr_db_envelope(val, noise_envelope)

            if not np.isfinite(snr_db) or snr_db < min_corr_snr_db:
                break

            peaks.append({
                'peak_rank': rank,
                'peak_idx': idx,
                'arrival_sample': start_sample + idx,
                'corr_snr_db': float(snr_db),
                'peak_value': val,
            })

            lo = max(0, idx - mainlobe_samples)
            hi = min(len(suppressed), idx + mainlobe_samples + 1)
            suppressed[lo:hi] = True

        return peaks

    def _measure_tone_at_known_time(
        self,
        audio_signal: np.ndarray,
        expected_delay_ms: float,
        tone_freq_hz: float,
        tone_duration_sec: float,
        station_name: str,
        search_window_ms: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Measure a tone at a KNOWN position in the buffer.
        
        expected_delay_ms is the expected arrival time in milliseconds from
        buffer sample 0. This can be anywhere in the buffer — the caller
        (process_minute) uses BufferTiming to compute the correct position.
        
        Returns arrival_ms relative to buffer sample 0 (not minute boundary).
        The caller converts to minute-boundary-relative using BufferTiming.
        
        ALWAYS returns a measurement dict (never None) so that rejected
        attempts are recorded for threshold calibration.  The 'detected'
        flag indicates whether the measurement passed all quality gates.
        'rejection_reason' explains why it was rejected (None if accepted).
        
        Args:
            audio_signal: AM-demodulated audio (magnitude - mean)
            expected_delay_ms: Expected arrival time from buffer start (ms)
            tone_freq_hz: Tone frequency (1000 or 1200 Hz)
            tone_duration_sec: Expected tone duration (0.8s WWV/WWVH, 0.3s BPM)
            station_name: Station identifier for logging
            search_window_ms: Search window half-width in ms from physics model.
                If None, uses legacy fixed window based on tone duration.
            
        Returns:
            Dict with measurement results.  'detected' is True only if all
            quality gates passed.  Always contains at least station, frequency,
            expected_delay_ms, and whatever metrics could be computed.
        """
        # Base result returned on early exits when no correlation is possible
        base_result = {
            'station': station_name,
            'frequency_hz': tone_freq_hz,
            'expected_delay_ms': expected_delay_ms,
            'arrival_ms': expected_delay_ms,
            'timing_error_ms': 0.0,
            'snr_db': -99.0,
            'corr_snr_db': -99.0,
            'tone_power': 0.0,
            'peak_correlation': 0.0,
            'detected': False,
            'rejection_reason': None,
        }
        from scipy import signal as scipy_signal
        from scipy.fft import rfft, rfftfreq
        
        expected_sample = int(expected_delay_ms * self.sample_rate / 1000)
        
        # Measurement window must be large enough for the template + search margin
        # AND enough extra for a clean noise floor estimate in the correlation output.
        # mode='valid' correlation output length = len(region) - len(template) + 1.
        # We want at least 2× template length of correlation output so there's
        # ample noise-only region on both sides of the peak for SNR estimation.
        # For 800ms template: need ±(0.8 + 0.8 + 0.5) = ±2.1s → 50k region → 31k corr samples.
        search_margin_sec = 0.5
        noise_margin_sec = tone_duration_sec  # extra room for noise floor estimation
        window_sec = max(0.4, tone_duration_sec + noise_margin_sec + search_margin_sec)
        window_samples = int(window_sec * self.sample_rate)
        start_sample = max(0, expected_sample - window_samples)
        end_sample = min(len(audio_signal), expected_sample + window_samples)
        
        if end_sample <= start_sample:
            base_result['rejection_reason'] = 'window_invalid'
            return base_result
            
        measurement_region = audio_signal[start_sample:end_sample]
        
        # Bandpass filter the measurement region to isolate the tone frequency.
        # On shared channels, competing stations (WWV 1000Hz vs WWVH 1200Hz)
        # and broadband noise corrupt the correlation, especially for long
        # templates (800ms) where out-of-band energy accumulates.
        # ±50 Hz bandwidth is narrow enough to reject the competing tone
        # (200 Hz away) while wide enough to preserve the tone onset/offset.
        nyquist = self.sample_rate / 2
        bw = 50.0  # ±50 Hz
        low_hz = max(1.0, tone_freq_hz - bw)
        high_hz = min(nyquist - 1.0, tone_freq_hz + bw)
        # SOS + templates depend only on (freq, duration, sample_rate) —
        # design/build once and cache (they were being recomputed on every
        # call: ~30 butter() designs + ~60 template builds per channel per
        # minute for identical parameters).
        cache = getattr(self, '_tone_dsp_cache', None)
        if cache is None:
            cache = self._tone_dsp_cache = {}
        if high_hz > low_hz and len(measurement_region) > 100:
            sos_key = ('sos', round(low_hz, 3), round(high_hz, 3), self.sample_rate)
            sos = cache.get(sos_key)
            if sos is None:
                sos = cache[sos_key] = scipy_signal.butter(
                    4, [low_hz, high_hz], btype='band',
                    fs=self.sample_rate, output='sos')
            measurement_region = scipy_signal.sosfiltfilt(sos, measurement_region)

        n_template = int(tone_duration_sec * self.sample_rate)
        t = np.arange(n_template) / self.sample_rate

        # Quadrature templates for phase-invariant detection (cached; the
        # tukey window is recreated only on a cache miss)
        tpl_key = ('tpl', round(float(tone_freq_hz), 3), n_template, self.sample_rate)
        tpl = cache.get(tpl_key)
        if tpl is None:
            window = scipy_signal.windows.tukey(n_template, alpha=0.1)
            template_sin = np.sin(2 * np.pi * tone_freq_hz * t) * window
            template_cos = np.cos(2 * np.pi * tone_freq_hz * t) * window
            template_sin /= np.linalg.norm(template_sin)
            template_cos /= np.linalg.norm(template_cos)
            tpl = cache[tpl_key] = (template_sin, template_cos,
                                    scipy_signal.windows.tukey(n_template, alpha=0.1))
        template_sin, template_cos, window = tpl
        
        # Correlate with full-duration template
        corr_sin = scipy_signal.correlate(measurement_region, template_sin, mode='valid')
        corr_cos = scipy_signal.correlate(measurement_region, template_cos, mode='valid')
        correlation = np.sqrt(corr_sin**2 + corr_cos**2)
        
        if len(correlation) == 0:
            base_result['rejection_reason'] = 'correlation_empty'
            return base_result
        
        # Search window: prefer physics-model-derived adaptive window.
        # Falls back to legacy fixed window if no model is available.
        #
        # The adaptive window from the physics model directly improves
        # weak-signal sensitivity by reducing the number of independent
        # noise samples in the search region.  See
        # docs/design/UNIFIED_MEASUREMENT_PATH.md for the full analysis.
        #
        # Legacy fallback rationale (kept for backward compatibility):
        #   5ms tick:    ±50ms  (ionospheric variation ~30ms)
        #   100ms tone:  ±100ms
        #   300ms+ tone: ±100ms (physics-constrained)
        #   800ms marker: ±100ms (physics-constrained)
        if search_window_ms is not None:
            SEARCH_WINDOW_MS = max(5.0, min(200.0, search_window_ms))
        else:
            SEARCH_WINDOW_MS = max(50.0, min(100.0, tone_duration_sec * 625))
        
        # expected_corr_idx is relative to measurement_region (which starts at start_sample)
        expected_corr_idx = expected_sample - start_sample
        window_samples = int(SEARCH_WINDOW_MS * self.sample_rate / 1000)
        
        search_start = max(0, expected_corr_idx - window_samples)
        search_end = min(len(correlation), expected_corr_idx + window_samples)
        
        if search_end <= search_start:
            logger.debug(f"{station_name}: Search window invalid - search_start={search_start}, search_end={search_end}, corr_len={len(correlation)}")
            base_result['rejection_reason'] = 'search_window_invalid'
            return base_result
        
        # Find peak within constrained window
        search_region = correlation[search_start:search_end]
        local_peak_idx = np.argmax(search_region)
        peak_idx = search_start + local_peak_idx
        peak_val = correlation[peak_idx]
        
        # VALIDATION: Reject if peak is at edge of search window (likely noise/flat correlation)
        # A real tone should produce a clear peak away from the edges
        edge_margin = min(50, len(search_region) // 10)  # At least 50 samples or 10% from edge
        if local_peak_idx < edge_margin or local_peak_idx > len(search_region) - edge_margin:
            # Check if correlation is essentially flat (noise)
            corr_range = np.max(search_region) - np.min(search_region)
            corr_mean = np.mean(search_region)
            if corr_mean > 0 and corr_range / corr_mean < 0.5:  # Less than 50% variation = flat
                logger.debug(f"{station_name}: Correlation flat/noisy - peak at edge "
                            f"(local_peak={local_peak_idx}, range/mean={corr_range/corr_mean:.2f})")
                base_result['rejection_reason'] = 'correlation_flat'
                base_result['peak_correlation'] = float(peak_val)
                base_result['corr_snr_db'] = 0.0
                return base_result
        
        # Step 3: VALIDATE correlation quality
        # Estimate noise floor from correlation values well away from the peak.
        # For long templates the signal can fill most of the correlation output,
        # so exclude a region proportional to the template length to avoid
        # contaminating the noise estimate with signal energy.
        #
        # Use full template length as exclusion (not half) — the correlation
        # plateau from a real signal extends ±template_length around the peak.
        exclusion = max(100, n_template)
        noise_region = np.concatenate([
            correlation[:max(0, peak_idx - exclusion)],
            correlation[min(len(correlation), peak_idx + exclusion):]
        ])
        
        # S4-finish: use the canonical Rayleigh-envelope SNR helper so
        # this site agrees with `tick_edge_detector` and
        # `tick_matched_filter._correlate_tick_iq` (both migrated under
        # the M-M1/M-M3 cluster).  The previous ``20·log10(peak/median)``
        # absorbed the 1.1774× median-to-σ factor implicitly and reported
        # an SNR ~1.4 dB lower than the canonical definition; the
        # `MIN_CORR_SNR_DB = 8.0` gate below was tuned against that
        # offset and now sees the canonical value.
        if len(noise_region) > 10:
            snr_noise_region = noise_region
        else:
            # Not enough noise-only samples — fall back to the lower
            # half of the full correlation, which is dominated by noise
            # for any real peak.
            if len(correlation) > 0:
                cutoff = np.percentile(correlation, 50)
                snr_noise_region = correlation[correlation <= cutoff]
                if len(snr_noise_region) == 0:
                    snr_noise_region = correlation
            else:
                snr_noise_region = np.asarray([1.0])

        corr_snr_db = peak_snr_db_envelope(float(peak_val), snr_noise_region)
        if not np.isfinite(corr_snr_db):
            corr_snr_db = 0.0
        # `noise_floor` is retained for diagnostic logging/threshold display below.
        noise_floor = float(np.median(snr_noise_region)) if len(snr_noise_region) > 0 else 1.0
        
        # Fixed correlation SNR threshold for all tone durations.
        # Templates are normalized to unit energy, so peak height does NOT
        # scale with duration.  The old duration-scaled threshold (8 + 10*log10(dur/0.1))
        # was killing the 800ms minute marker (required 17 dB, measured 2.6 dB)
        # because the noise floor was contaminated by the signal itself.
        #
        # S4-finish recalibration: the historical 8.0 dB gate was in
        # ``peak/median(env)`` units; the migration to the canonical
        # ``peak/σ̂`` definition (σ̂ = median/√(2 ln 2)) shifts the
        # reported value up by 20·log10(1.1774) ≈ 1.42 dB.  Bumping the
        # gate by the same 1.42 dB keeps the underlying false-rejection
        # rate identical to pre-migration behaviour.
        MIN_CORR_SNR_DB = 9.42
        if corr_snr_db < MIN_CORR_SNR_DB:
            logger.info(f"{station_name}: Correlation too weak "
                        f"(corr_SNR={corr_snr_db:.1f}dB < {MIN_CORR_SNR_DB:.1f}dB, expected={expected_delay_ms:.1f}ms, "
                        f"peak_idx={peak_idx}, peak={peak_val:.4f}, noise={noise_floor:.4f})")
            # Still compute arrival so the rejection is a complete record
            arrival_sample_rej = start_sample + peak_idx
            raw_arrival_ms_rej = arrival_sample_rej * 1000 / self.sample_rate
            base_result['rejection_reason'] = 'corr_snr_low'
            base_result['corr_snr_db'] = float(corr_snr_db)
            base_result['snr_db'] = float(corr_snr_db)
            base_result['peak_correlation'] = float(peak_val)
            base_result['arrival_ms'] = float(raw_arrival_ms_rej)
            base_result['timing_error_ms'] = float(raw_arrival_ms_rej - expected_delay_ms)
            base_result['corr_snr_threshold_db'] = float(MIN_CORR_SNR_DB)
            return base_result
        
        # Cross-frequency discrimination gate (WWV 1000Hz vs WWVH 1200Hz).
        # A 5ms template has 33% cross-response between 1000↔1200 Hz, so a strong
        # WWV tick produces a correlation peak on the WWVH template (and vice versa).
        # Fix: correlate the same region at the competing frequency and reject if
        # the claimed frequency doesn't dominate.
        CROSS_FREQ_PAIRS = {1000: 1200, 1200: 1000}  # WWV↔WWVH
        cross_freq = CROSS_FREQ_PAIRS.get(int(tone_freq_hz))
        if cross_freq is not None:
            # Cross-frequency template (same duration, different freq) — cached
            xkey = ('tpl', round(float(cross_freq), 3), n_template, self.sample_rate)
            xtpl = cache.get(xkey)
            if xtpl is None:
                cross_sin = np.sin(2 * np.pi * cross_freq * t) * window
                cross_cos = np.cos(2 * np.pi * cross_freq * t) * window
                cross_sin /= np.linalg.norm(cross_sin)
                cross_cos /= np.linalg.norm(cross_cos)
                xtpl = cache[xkey] = (cross_sin, cross_cos, window)
            cross_sin, cross_cos, _ = xtpl
            
            # Correlate at the same peak location
            cross_corr_sin = scipy_signal.correlate(measurement_region, cross_sin, mode='valid')
            cross_corr_cos = scipy_signal.correlate(measurement_region, cross_cos, mode='valid')
            cross_env = np.sqrt(cross_corr_sin**2 + cross_corr_cos**2)
            
            # Compare at the same peak index
            if peak_idx < len(cross_env):
                cross_peak = cross_env[peak_idx]
                if cross_peak > 0:
                    freq_advantage_db = 20 * np.log10(peak_val / cross_peak)
                else:
                    freq_advantage_db = 40.0
                
                # Require claimed frequency to be at least 3 dB stronger than cross-freq.
                # Clean single-frequency signal: ~10 dB advantage.
                # Cross-talk from other station: ~0 dB or negative.
                MIN_FREQ_ADVANTAGE_DB = 3.0
                if freq_advantage_db < MIN_FREQ_ADVANTAGE_DB:
                    arrival_sample_rej = start_sample + peak_idx
                    raw_arrival_ms_rej = arrival_sample_rej * 1000 / self.sample_rate
                    logger.debug(f"{station_name} @ {tone_freq_hz}Hz: REJECTED cross-talk "
                                f"(advantage={freq_advantage_db:+.1f}dB < {MIN_FREQ_ADVANTAGE_DB}dB, "
                                f"peak={peak_val:.4f}, cross={cross_peak:.4f})")
                    return {
                        'station': station_name,
                        'frequency_hz': tone_freq_hz,
                        'arrival_ms': float(raw_arrival_ms_rej),
                        'expected_delay_ms': expected_delay_ms,
                        'timing_error_ms': float(raw_arrival_ms_rej - expected_delay_ms),
                        'snr_db': float(corr_snr_db),
                        'corr_snr_db': float(corr_snr_db),
                        'tone_power': 0.0,
                        'peak_correlation': float(peak_val),
                        'detected': False,
                        'rejection_reason': 'cross_freq',
                    }
        
        # Step 2: Measure tone SNR at the DETECTED peak location (not expected location)
        # This handles buffer alignment issues where tone arrives later than expected
        tone_start = max(0, peak_idx)
        tone_end = min(len(measurement_region), tone_start + int(tone_duration_sec * self.sample_rate))
        
        if tone_end - tone_start >= int(0.1 * self.sample_rate):
            tone_segment = measurement_region[tone_start:tone_end]
            windowed = tone_segment * scipy_signal.windows.hann(len(tone_segment))
            fft_result = rfft(windowed)
            freqs = rfftfreq(len(windowed), 1/self.sample_rate)
            
            freq_idx = np.argmin(np.abs(freqs - tone_freq_hz))
            tone_power = np.abs(fft_result[freq_idx])**2
            
            noise_bins = np.concatenate([
                np.arange(max(0, freq_idx - 50), max(0, freq_idx - 10)),
                np.arange(min(len(fft_result), freq_idx + 10), min(len(fft_result), freq_idx + 50))
            ])
            if len(noise_bins) > 5:
                noise_power = np.mean(np.abs(fft_result[noise_bins.astype(int)])**2)
            else:
                noise_power = np.mean(np.abs(fft_result)**2)
            
            tone_snr_db = 10 * np.log10(tone_power / noise_power) if noise_power > 0 else 0.0
        else:
            tone_snr_db = corr_snr_db  # Fallback to correlation SNR
            tone_power = peak_val
        
        # Sub-sample interpolation
        sub_sample_offset = 0.0
        if 0 < peak_idx < len(correlation) - 1:
            y_m1 = correlation[peak_idx - 1]
            y_0 = correlation[peak_idx]
            y_p1 = correlation[peak_idx + 1]
            denom = y_m1 - 2*y_0 + y_p1
            if abs(denom) > 1e-10:
                sub_sample_offset = 0.5 * (y_m1 - y_p1) / denom
                sub_sample_offset = max(-0.5, min(0.5, sub_sample_offset))
        
        precise_peak_idx = peak_idx + sub_sample_offset
        
        # Leading-edge back-calculation for long tones (minute markers and 300ms+ ticks).
        #
        # Signal model determines where the correlation peak lands relative to tone onset:
        #
        #   WWV/WWVH/BPM: The AM envelope of a continuous carrier is nearly flat DC.
        #     The minute marker appears as a rectangular ON/OFF pulse in the envelope.
        #     Correlating a sinusoidal template against a rectangular pulse: the peak
        #     lands at the CENTRE of the pulse (half_template after onset).
        #     → Subtract half_template to recover the leading edge.
        half_template_samples = n_template / 2.0
        if tone_duration_sec >= 0.3:
            leading_edge_idx = precise_peak_idx - half_template_samples
            precise_peak_idx = leading_edge_idx
            logger.debug(f"{station_name}: Leading edge correction applied "
                        f"(-{half_template_samples/self.sample_rate*1000:.1f}ms for {tone_duration_sec*1000:.0f}ms tone)")
        
        # Convert to arrival time (ms from minute boundary)
        # For mode='valid', peak_idx=0 means template starts at sample 0 of measurement_region
        # The tone ONSET is at the start of the template alignment
        arrival_sample = start_sample + precise_peak_idx
        raw_arrival_ms = arrival_sample * 1000 / self.sample_rate
        
        # Timing is measured from RTP timestamp (sample 0 = minute boundary)
        # Timing error = measured_arrival - expected_propagation_delay
        timing_error_ms = raw_arrival_ms - expected_delay_ms
        
        # PROPAGATION BOUNDS VALIDATION (2026-02-05, updated 2026-02-09)
        # Validate that the measured arrival time is within tolerance of expected.
        # expected_delay_ms already includes any per-station tx_offset.
        # RTP timestamps are authoritative (no wall-clock calibration bias).
        # Allow ±500ms to accommodate multi-hop ionospheric paths on lower
        # frequencies.  The physics validation downstream (arrival matrix with
        # ±50ms window) is the real quality gate.  This gate only prevents
        # obviously wrong detections (e.g., locking onto an adjacent second).
        ARRIVAL_TOLERANCE_MS = 500.0
        
        if abs(timing_error_ms) > ARRIVAL_TOLERANCE_MS:
            logger.info(f"{station_name} @ {tone_freq_hz}Hz: REJECTED - arrival={raw_arrival_ms:.2f}ms "
                       f"error={timing_error_ms:+.1f}ms exceeds ±{ARRIVAL_TOLERANCE_MS:.0f}ms "
                       f"(expected={expected_delay_ms:.1f}ms, corr_SNR={corr_snr_db:.1f}dB)")
            return {
                'station': station_name,
                'frequency_hz': tone_freq_hz,
                'arrival_ms': raw_arrival_ms,
                'expected_delay_ms': expected_delay_ms,
                'timing_error_ms': timing_error_ms,
                'snr_db': tone_snr_db,
                'corr_snr_db': float(corr_snr_db),
                'tone_power': tone_power,
                'peak_correlation': float(peak_val),
                'detected': False,
                'rejection_reason': 'arrival_tolerance',
            }
        
        # BPM-specific: Require higher SNR due to shorter template (more false positives)
        if station_name == 'BPM':
            MIN_BPM_SNR_DB = 12.0
            if tone_snr_db < MIN_BPM_SNR_DB:
                logger.info(f"{station_name} @ {tone_freq_hz}Hz: REJECTED - SNR={tone_snr_db:.1f}dB "
                           f"< {MIN_BPM_SNR_DB}dB minimum for BPM")
                return {
                    'station': station_name,
                    'frequency_hz': tone_freq_hz,
                    'arrival_ms': raw_arrival_ms,
                    'expected_delay_ms': expected_delay_ms,
                    'timing_error_ms': timing_error_ms,
                    'snr_db': tone_snr_db,
                    'corr_snr_db': float(corr_snr_db),
                    'tone_power': tone_power,
                    'peak_correlation': float(peak_val),
                    'detected': False,
                    'rejection_reason': 'bpm_snr_low',
                }
        
        logger.info(f"{station_name} @ {tone_freq_hz}Hz: DETECTED arrival={raw_arrival_ms:.2f}ms "
                   f"(expected={expected_delay_ms:.1f}ms), error={timing_error_ms:+.2f}ms, "
                   f"corr_SNR={corr_snr_db:.1f}dB")
        
        # Multi-path arrival search: find all significant peaks in the full
        # correlation output.  Each peak above the SNR threshold and separated
        # by at least one template length represents a distinct propagation path
        # (e.g. 2F2, 3F2, 4F2 arriving at different delays).  The dominant peak
        # (rank 0) is the one already identified above; secondary peaks are
        # additional arrivals recorded for ionospheric science.
        if self.enable_physics_products:
            all_arrivals = self._find_all_correlation_peaks(
                correlation=correlation,
                dominant_peak_idx=peak_idx,
                noise_envelope=snr_noise_region,
                n_template=n_template,
                start_sample=start_sample,
            )
        else:
            all_arrivals = []
        # Annotate each arrival with its timing relative to minute boundary
        for arr in all_arrivals:
            arr_ms = arr['arrival_sample'] * 1000.0 / self.sample_rate
            arr['arrival_ms'] = arr_ms
            arr['timing_error_ms'] = arr_ms - expected_delay_ms
        if len(all_arrivals) > 1:
            logger.info(f"{station_name} @ {tone_freq_hz}Hz: {len(all_arrivals)} arrivals "
                       f"(multi-path): " +
                       ", ".join(f"rank{a['peak_rank']}={a['timing_error_ms']:+.1f}ms "
                                 f"({a['corr_snr_db']:.1f}dB)"
                                 for a in all_arrivals))

        # Include model metadata for traceability (M4)
        meta = getattr(self, '_last_prediction_meta', {})
        return {
            'station': station_name,
            'frequency_hz': tone_freq_hz,
            'arrival_ms': raw_arrival_ms,  # Arrival relative to minute boundary
            'expected_delay_ms': expected_delay_ms,
            'timing_error_ms': timing_error_ms,
            'snr_db': tone_snr_db,
            'corr_snr_db': float(corr_snr_db),
            'tone_power': tone_power,
            'peak_correlation': float(peak_val),
            'detected': True,
            'rejection_reason': None,
            'model_data_source': meta.get('data_source', ''),
            'model_confidence': meta.get('model_confidence', 0.0),
            'propagation_mode': meta.get('propagation_mode', ''),
            'all_arrivals': all_arrivals,  # All detected propagation paths
        }

    def process_minute(
        self,
        iq_samples: np.ndarray,
        system_time: float,
        rtp_timestamp: int,
        buffer_timing=None
    ) -> List[L1MetrologyMeasurement]:
        """
        Process minute: Tone Detection + Channel Char -> L1 Measurements.
        
        The per-second correlator runs whenever BufferTiming is available;
        without it the 20 ms template search runs at each station's
        expected arrival.  Post-detection the engine logs each residual
        against the registered timeline (docs/design/MEASUREMENT_MODEL.md).
        
        See docs/design/UNIFIED_MEASUREMENT_PATH.md for full design.
        
        Args:
            iq_samples: Raw IQ buffer (complex64)
            system_time: UTC timestamp (from metadata, may be inaccurate)
            rtp_timestamp: RTP counter at buffer start
            buffer_timing: BufferTiming object mapping samples to UTC.
                          If provided, overrides system_time for all timing.
        """
        # Every EdgeEnsembleResult produced this minute (T3 self-registration
        # spec §5 feed-back); reset before the per-station loop below.
        self.edge_results_this_minute = []

        # What the service writes for this minute.  Cleared here so that no
        # return path leaves an earlier minute's results behind to be written
        # again under this minute's time.
        self._last_tick_results = None
        self._decoder_comparison_data = None
        self._last_rtp_attempts = None

        # Derive the minute boundary from the authoritative timing source
        # (M-M6).  `system_time` is the writer's start-of-buffer wall-clock
        # estimate from its OWN (possibly stale) GPS/RTP mapping; if a
        # radiod restart left that mapping seconds-wrong, every
        # `process_minute` call inherited that drift and tone-schedule
        # decisions — including BPM UT1-vs-UTC second classification —
        # would slip.  When buffer_timing is present, use the RTP-anchored
        # sample0 UTC instead.
        if buffer_timing is not None:
            buffer_anchor_utc = buffer_timing.sample_to_utc(0)
        else:
            buffer_anchor_utc = system_time
        minute_boundary = round(buffer_anchor_utc / 60) * 60
        minute_number = int((minute_boundary // 60) % 60)

        iq_samples, _ = self._validate_input(iq_samples)
        
        # Buffer mid-time for timestamp calculations
        if buffer_timing is not None:
            buffer_mid_time = buffer_timing.sample_to_utc(len(iq_samples) / 2)
        else:
            buffer_mid_time = system_time + len(iq_samples) / self.sample_rate / 2
        
        # Expand pre-allocated buffer if needed
        n_samples = len(iq_samples)
        if n_samples > self._max_samples:
            self._max_samples = n_samples + 5 * self.sample_rate
            self._envelope_buffer = np.empty(self._max_samples, dtype=np.float32)
            
        # === Step 0: Carrier SNR Check ===
        # Don't attempt detection if carrier is too weak.
        envelope = self._envelope_buffer[:n_samples]
        np.abs(iq_samples, out=envelope)
        carrier_amplitude = np.mean(envelope)
        mad = np.median(np.abs(envelope - np.median(envelope)))
        noise_std = 1.4826 * mad
        
        if noise_std > 0 and carrier_amplitude > 0:
            carrier_snr_db = 20 * np.log10(carrier_amplitude / noise_std)
        else:
            carrier_snr_db = -100.0
        
        # Log carrier SNR but don't gate on it — the matched filter can detect
        # signals well below the carrier noise floor.  That's its whole purpose.
        if carrier_snr_db < 2.0:
            logger.info(f"{self.channel_name}: Carrier SNR very low "
                       f"({carrier_snr_db:.1f}dB) — matched filter may still detect")
        
        # Demodulation:
        # All stations use AM envelope (|IQ| - DC) for TIMING correlation.
        # The leading-edge back-calculation in _measure_tone_at_known_time
        # assumes the correlation peak lands at the tone center, which is only
        # true for AM envelope detection.
        #
        # The raw IQ (iq_samples) is still passed to the edge detector for
        # carrier phase / Doppler extraction, which correctly uses IQ mixing.
        audio_signal = self.prepare_audio(iq_samples)
        
        # Compute expected delays and uncertainties for all stations using physics model
        expected_delays_by_station = {}
        expected_uncertainty_by_station = {}
        # Only stations still transmitting.  CHU (NRC Ottawa) has ceased,
        # so predicting a delay for it describes a signal that cannot
        # arrive.  The catalogue keeps the entry so archived data naming
        # CHU still resolves.
        for station in _live_station_names():
            expected_delay_ms, dist_km, uncertainty_ms = self._predict_geometric_delay(
                station, system_time
            )
            if expected_delay_ms > 0:
                expected_delays_by_station[station] = expected_delay_ms
                expected_uncertainty_by_station[station] = uncertainty_ms
        
        # edge_results is populated by the Step 1 edge ensemble and consumed
        # later in Step 2D (tick phase extraction).
        edge_results = {}
        
        # === DETECTION PATH ===
        # The per-second correlator runs whenever BufferTiming is available.
        # See docs/design/UNIFIED_MEASUREMENT_PATH.md for design rationale.
        #
        # Define station templates based on channel type.
        # Tone frequency is per-station; duration is per-second (set in loop).
        channel_upper = self.channel_name.upper()
        if 'WWV_20' in channel_upper or 'WWV_25' in channel_upper:
            station_tone_freqs = [('WWV', 1000)]
        else:
            # SHARED channels: WWV and WWVH only.
            # BPM is EXCLUDED: it uses the same 1000 Hz tone as WWV, so
            # the matched filter cannot distinguish them.  The fig12
            # correlation heatmap shows r=0.91 between "BPM" and WWV
            # Doppler at 10 MHz — confirming that "BPM" detections on
            # shared frequencies are misattributed WWV signals.
            # BPM discrimination would require tick-duration measurement
            # (10ms BPM vs 5ms WWV) which is below our time resolution.
            station_tone_freqs = [
                ('WWV', 1000),
                ('WWVH', 1200),
            ]
        
        measurements = []
        all_attempts = []
        # §3.4 Low: the previous gate compared against 'metadata_fallback'
        # — a source value that buffer_timing.resolve_buffer_timing no
        # longer (and per the current source: comment, ever) produces.  The
        # check was therefore a no-op (always True when buffer_timing was
        # not None).  Compare against the actual non-authoritative value,
        # 'no_timing', so a sentinel BufferTiming correctly skips this
        # branch.
        use_per_second_correlator = (
            buffer_timing is not None and buffer_timing.source != 'no_timing'
        )
        
        if use_per_second_correlator:
            # === Per-Second Correlator (primary path) ===
            # BufferTiming maps samples↔UTC.  Find which UTC seconds fall
            # within this buffer and measure tones there.
            logger.debug(f"{self.channel_name}: per-second correlator with BufferTiming")
            n_samples = len(audio_signal)
            buf_start_utc = buffer_timing.sample0_utc
            buf_end_utc = buffer_timing.sample_to_utc(n_samples)
            
            for station_name, tone_freq in station_tone_freqs:
                prop_delay_ms = expected_delays_by_station.get(station_name, 20.0)
                prop_delay_sec = prop_delay_ms / 1000.0
                
                # Use the longest possible tone (minute marker) for margin calc
                max_tone_duration = 1.0  # 1s covers all minute markers
                margin_sec = max_tone_duration + 0.5
                
                # Find UTC seconds whose tone arrival falls in the buffer.
                # A tick transmitted at UTC second T arrives at T + prop_delay.
                # We need samples from T + prop_delay through T + prop_delay + margin.
                first_utc_sec = int(buf_start_utc) - 1
                last_utc_sec = int(buf_end_utc) + 1
                
                measurable = []
                for utc_sec in range(first_utc_sec, last_utc_sec + 1):
                    sec_in_minute = utc_sec % 60
                    # Skip silent seconds
                    if station_name in ('WWV', 'WWVH') and sec_in_minute in (29, 59):
                        continue
                    
                    tone_arrival_utc = utc_sec + prop_delay_sec
                    tone_end_utc = tone_arrival_utc + margin_sec
                    
                    onset_sample = buffer_timing.utc_to_sample(tone_arrival_utc)
                    end_sample = buffer_timing.utc_to_sample(tone_end_utc)
                    
                    if onset_sample >= 0 and end_sample < n_samples:
                        measurable.append((utc_sec, onset_sample))
                
                if not measurable:
                    logger.debug(f"{self.channel_name}: No {station_name} tones in buffer "
                                f"(buf UTC {buf_start_utc:.1f}–{buf_end_utc:.1f})")
                    continue
                
                # Prioritize: minute marker (sec 0) first, then other seconds.
                # Sort so second 0 comes first for maximum detection probability.
                measurable.sort(key=lambda x: (x[0] % 60 != 0, x[0]))
                
                # Try up to 15 seconds per station (was 5)
                for utc_sec, onset_sample in measurable[:15]:
                    sec_in_minute = utc_sec % 60
                    tone_duration = self._get_tone_duration(
                        station_name, sec_in_minute, minute_number
                    )
                    if tone_duration <= 0:
                        continue  # Silent second — no tone to detect
                    
                    expected_ms_from_buf_start = onset_sample * 1000 / self.sample_rate
                    
                    # Adaptive search window: physics model 1σ, taken at 3σ.
                    station_unc_1sigma = expected_uncertainty_by_station.get(station_name)
                    if station_unc_1sigma is not None:
                        adaptive_window = station_unc_1sigma * 3.0
                    else:
                        adaptive_window = None
                    
                    result = self._measure_tone_at_known_time(
                        audio_signal=audio_signal,
                        expected_delay_ms=expected_ms_from_buf_start,
                        tone_freq_hz=tone_freq,
                        tone_duration_sec=tone_duration,
                        station_name=station_name,
                        search_window_ms=adaptive_window
                    )
                    
                    # Record every attempt for diagnostic summary
                    result['utc_second'] = utc_sec
                    result['tone_duration_sec'] = tone_duration
                    all_attempts.append(result)
                    
                    if result.get('detected'):
                        # arrival_ms is from buffer start.  Convert to UTC.
                        arrival_utc = buffer_timing.sample_to_utc(
                            result['arrival_ms'] * self.sample_rate / 1000
                        )
                        expected_utc = utc_sec + prop_delay_sec
                        result['timing_error_ms'] = (arrival_utc - expected_utc) * 1000
                        result['arrival_utc'] = arrival_utc
                        measurements.append(result)
            
            # Per-minute diagnostic: what did we attempt, what passed, what failed and why?
            if all_attempts:
                n_detected = sum(1 for a in all_attempts if a.get('detected'))
                n_rejected = len(all_attempts) - n_detected
                # Count rejection reasons
                reasons = {}
                rejected_snrs = []
                for a in all_attempts:
                    reason = a.get('rejection_reason')
                    if reason:
                        reasons[reason] = reasons.get(reason, 0) + 1
                        if a.get('corr_snr_db', -99) > -99:
                            rejected_snrs.append(a['corr_snr_db'])
                
                reason_str = ', '.join(f"{r}={c}" for r, c in sorted(reasons.items()))
                snr_str = ''
                if rejected_snrs:
                    snr_str = f", rejected SNRs: {min(rejected_snrs):.1f}–{max(rejected_snrs):.1f}dB"
                
                logger.info(f"{self.channel_name}: attempts={len(all_attempts)} "
                           f"detected={n_detected} rejected={n_rejected} "
                           f"[{reason_str}]{snr_str}")
                
                if measurements:
                    secs = [m['utc_second'] % 60 for m in measurements]
                    logger.info(f"{self.channel_name}: detected at seconds {secs}")
            
            # === Per-Second Edge Detection ===
            # Run differential edge detector on all per-second ticks.
            # This provides up to 57 independent timing measurements per
            # minute from the tick onset edges, even when the minute marker
            # correlation fails (low SNR, fading, etc.).
            #
            # The edge ensemble augments timing for stations that had NO
            # successful minute marker correlation this minute.
            #
            # BPM is included here (but NOT in the per-second correlator)
            # because the edge detector uses tick-duration-specific templates
            # (10ms BPM vs 5ms WWV) which provide real discrimination.
            # BPM edge results feed the physics pipeline (Doppler, dTEC,
            # carrier phase) for transpolar ionospheric analysis, but do NOT
            # create synthetic timing measurements.
            is_dedicated = ('WWV_20' in channel_upper or 'WWV_25' in channel_upper)
            stations_with_corr = {m['station'] for m in measurements}
            edge_results = {}
            
            # Build edge station list: start from correlator list, add BPM
            # on shared frequencies during its broadcast hours.
            edge_station_freqs = list(station_tone_freqs)
            if ('BPM', 1000) not in edge_station_freqs:
                current_utc_hour = int(buf_start_utc // 3600) % 24
                if (hasattr(self, 'bpm_discriminator')
                        and current_utc_hour in self.bpm_discriminator.active_hours):
                    edge_station_freqs.append(('BPM', 1000))
            
            # Step 0.5(b): the measured minute-marker onset anchors the
            # per-second search grid (docs/design/HOST_CLOCK_INTEGRITY.md).
            marker_anchors = self._minute_marker_anchors(measurements)

            for station_name, tone_freq in edge_station_freqs:
                prop_delay_ms = expected_delays_by_station.get(station_name, 20.0)
                prop_delay_sec = prop_delay_ms / 1000.0
                
                try:
                    edge_result = self.edge_detector.detect_edges(
                        audio_signal=audio_signal,
                        station=station_name,
                        minute_number=minute_number,
                        buffer_timing=buffer_timing,
                        expected_delay_sec=prop_delay_sec,
                        is_dedicated_channel=is_dedicated,
                        iq_samples=iq_samples,
                        anchor_onset=marker_anchors.get(station_name),
                    )
                except Exception as e:
                    logger.warning(f"{self.channel_name}: Edge detection failed for "
                                f"{station_name}: {e}")
                    edge_result = None
                
                if edge_result is not None:
                    edge_results[station_name] = edge_result
                    self.edge_results_this_minute.append(edge_result)

                    # If this station had NO correlation detection but the
                    # edge ensemble has sufficient confidence, create a
                    # synthetic measurement from the ensemble.
                    # BPM is excluded from timing recovery: transpolar path
                    # is too variable, and on shared frequencies the 10ms
                    # template may still correlate with WWV's 5ms ticks.
                    # BPM edge results still feed the physics pipeline
                    # (tick_phase → Doppler → dTEC) via edge_results dict.
                    timing_ok, timing_why = self.edge_detector.timing_admissible(edge_result)
                    if (station_name != 'BPM'
                            and station_name not in stations_with_corr
                            and edge_result.confidence >= 0.3
                            and edge_result.ensemble_n_edges >= 5
                            and not timing_ok):
                        # The ensemble was found where the host clock said to
                        # look and its scatter matches the window, not ticks.
                        # No marker to anchor on, nothing to vouch for it:
                        # publish no timing from it (hf-timestd#24 spirit).
                        logger.warning(
                            f"{self.channel_name}: {station_name} edge ensemble NOT "
                            f"promoted to timing — {timing_why}")
                    if (station_name != 'BPM'
                            and station_name not in stations_with_corr
                            and edge_result.confidence >= 0.3
                            and edge_result.ensemble_n_edges >= 5
                            and timing_ok):
                        
                        # The ensemble timing_error is relative to expected
                        # propagation delay.  Convert to arrival_ms from
                        # buffer start, matching the correlation output
                        # format.  Use the buffer midpoint as the reference
                        # tick second, *without* truncating to a whole
                        # second — the prior `int(mid_utc)` (M-M7) discarded
                        # up to 0.5 s of fractional offset, so the recorded
                        # `arrival_ms` and `timing_error_ms` disagreed on
                        # the on-time marker by ±0.5 s.  `utc_second` is
                        # still an integer label for the tick (closest
                        # second, via round, not floor).
                        mid_utc = (buf_start_utc + buf_end_utc) / 2.0
                        utc_second = int(round(mid_utc))
                        synth_arrival_utc = (
                            mid_utc
                            + prop_delay_sec
                            + edge_result.ensemble_timing_error_ms / 1000.0
                        )
                        synth_arrival_sample = buffer_timing.utc_to_sample(synth_arrival_utc)
                        synth_arrival_ms = synth_arrival_sample * 1000 / self.sample_rate
                        
                        synth_measurement = {
                            'station': station_name,
                            'frequency_hz': tone_freq,
                            'arrival_ms': synth_arrival_ms,
                            'expected_delay_ms': prop_delay_ms,
                            'timing_error_ms': edge_result.ensemble_timing_error_ms,
                            'snr_db': edge_result.mean_edge_snr_db,
                            'corr_snr_db': edge_result.mean_edge_snr_db,
                            'tone_power': 0.0,
                            'peak_correlation': 0.0,
                            'detected': True,
                            'rejection_reason': None,
                            'utc_second': utc_second,
                            'tone_duration_sec': 0.005,
                            'arrival_utc': synth_arrival_utc,
                            'detection_method': 'edge_ensemble',
                            'edge_n': edge_result.ensemble_n_edges,
                            'edge_uncertainty_ms': edge_result.ensemble_uncertainty_ms,
                            'edge_confidence': edge_result.confidence,
                        }
                        measurements.append(synth_measurement)
                        logger.info(
                            f"{self.channel_name}: {station_name} EDGE ENSEMBLE "
                            f"recovery: {edge_result.ensemble_n_edges} edges, "
                            f"timing={edge_result.ensemble_timing_error_ms:+.3f}"
                            f"±{edge_result.ensemble_uncertainty_ms:.3f}ms, "
                            f"conf={edge_result.confidence:.2f}")
                    
                    elif station_name in stations_with_corr and edge_result.ensemble_n_edges >= 5:
                        # Station already has correlation detection.
                        # Log the edge ensemble as a cross-check.
                        corr_err = [m['timing_error_ms'] for m in measurements
                                   if m['station'] == station_name]
                        if corr_err:
                            delta = edge_result.ensemble_timing_error_ms - corr_err[0]
                            logger.info(
                                f"{self.channel_name}: {station_name} edge cross-check: "
                                f"corr={corr_err[0]:+.3f}ms, "
                                f"edge={edge_result.ensemble_timing_error_ms:+.3f}ms, "
                                f"Δ={delta:+.3f}ms "
                                f"({edge_result.ensemble_n_edges} edges)")

                            # Override the corr row(s) with an edge synth when
                            # the two disagree by more than EDGE_CORR_OVERRIDE_MS.
                            # The edge ensemble (typically 50+ per-second ticks
                            # passed through a MAD consistency filter) is the
                            # more robust source — a 50 ms+ disagreement means
                            # the correlator has locked onto a sidelobe of the
                            # 800 ms minute marker or a multipath echo and would
                            # be physics-rejected anyway at line ~2069 (5σ
                            # hard cutoff).  Without this override the L1 row
                            # is dropped entirely and the good edge timing is
                            # wasted on the no-corr synth gate above (the
                            # corr "detection" puts the station into
                            # stations_with_corr, which suppresses synth
                            # promotion).
                            #
                            # First observed on bee1 2026-05-20 18:29:01 UTC
                            # when high-frequency WWV channels (≥10 MHz) all
                            # started reporting corr -370 to -390 ms / edge
                            # +15 to +17 ms simultaneously — a propagation
                            # regime shift, not a code regression.  Without
                            # the override these channels write zero L1 rows
                            # for the duration of the regime.
                            #
                            # BPM excluded for the same reason as the no-corr
                            # synth gate above: tick-duration discrimination
                            # collapses on shared frequencies.
                            EDGE_CORR_OVERRIDE_MS = 50.0
                            timing_ok, _ = self.edge_detector.timing_admissible(edge_result)
                            if (station_name != 'BPM'
                                    and timing_ok
                                    and abs(delta) > EDGE_CORR_OVERRIDE_MS):
                                mid_utc = (buf_start_utc + buf_end_utc) / 2.0
                                utc_second = int(round(mid_utc))
                                synth_arrival_utc = (
                                    mid_utc
                                    + prop_delay_sec
                                    + edge_result.ensemble_timing_error_ms / 1000.0
                                )
                                synth_arrival_sample = buffer_timing.utc_to_sample(synth_arrival_utc)
                                synth_arrival_ms = synth_arrival_sample * 1000 / self.sample_rate

                                # Mirror the no-corr synth dict layout so
                                # downstream code (the L1MetrologyMeasurement
                                # construction loop, the per-station best
                                # selector, ToneDetectionResult conversion)
                                # can't tell the two paths apart, beyond the
                                # diagnostic detection_method tag.
                                synth_measurement = {
                                    'station': station_name,
                                    'frequency_hz': tone_freq,
                                    'arrival_ms': synth_arrival_ms,
                                    'expected_delay_ms': prop_delay_ms,
                                    'timing_error_ms': edge_result.ensemble_timing_error_ms,
                                    'snr_db': edge_result.mean_edge_snr_db,
                                    'corr_snr_db': edge_result.mean_edge_snr_db,
                                    'tone_power': 0.0,
                                    'peak_correlation': 0.0,
                                    'detected': True,
                                    'rejection_reason': None,
                                    'utc_second': utc_second,
                                    'tone_duration_sec': 0.005,
                                    'arrival_utc': synth_arrival_utc,
                                    'detection_method': 'edge_ensemble_corr_override',
                                    'edge_n': edge_result.ensemble_n_edges,
                                    'edge_uncertainty_ms': edge_result.ensemble_uncertainty_ms,
                                    'edge_confidence': edge_result.confidence,
                                }

                                # Drop ALL corr rows for this station — the
                                # per-second loop tries up to 15 candidates so
                                # there can be more than one — and append the
                                # single edge synth as the authoritative row.
                                n_replaced = sum(
                                    1 for m in measurements
                                    if m['station'] == station_name
                                )
                                measurements[:] = [
                                    m for m in measurements
                                    if m['station'] != station_name
                                ]
                                measurements.append(synth_measurement)
                                logger.info(
                                    f"{self.channel_name}: {station_name} EDGE OVERRIDE: "
                                    f"|Δ|={abs(delta):.1f}ms > {EDGE_CORR_OVERRIDE_MS:.0f}ms "
                                    f"threshold; replacing {n_replaced} corr row(s) with "
                                    f"edge synth (timing="
                                    f"{edge_result.ensemble_timing_error_ms:+.3f}"
                                    f"±{edge_result.ensemble_uncertainty_ms:.3f}ms, "
                                    f"{edge_result.ensemble_n_edges} edges, "
                                    f"conf={edge_result.confidence:.2f})")
            
            if not is_dedicated:
                measurements = self._drop_rows_off_the_shared_ruler(
                    measurements, edge_results)
            self.edge_detector.release_audio()

            # Store edge results for caller to retrieve
            self._last_edge_results = edge_results

            # Leap-second advance notice from the WWV BCD time code
            # (second 3) on dedicated WWV channels.  The service attaches it
            # to this minute's WWV L1 row; fusion arms the Kalman hold from it.
            self._last_leap_second_notice = self._decode_leap_second_notice(
                iq_samples, is_dedicated, measurements, expected_delays_by_station
            )
            
        else:
            # No BufferTiming — fall back to the legacy method.
            # Without BufferTiming we don't know which second we're at,
            # so use a conservative 20ms template as before.
            for station_name, tone_freq in station_tone_freqs:
                prop_delay = expected_delays_by_station.get(station_name, 20.0)
                station_unc_1sigma = expected_uncertainty_by_station.get(station_name)
                adaptive_window = station_unc_1sigma * 3.0 if station_unc_1sigma else None
                result = self._measure_tone_at_known_time(
                    audio_signal=audio_signal,
                    expected_delay_ms=prop_delay,
                    tone_freq_hz=tone_freq,
                    tone_duration_sec=0.02,
                    station_name=station_name,
                    search_window_ms=adaptive_window
                )
                if result and result.get('detected'):
                    measurements.append(result)
        
        # === Convert measurements to ToneDetectionResult ===
        # The per-second correlator produces dicts; downstream needs ToneDetectionResult.
        if not measurements:
            logger.debug(f"{self.channel_name}: No signals detected at expected times")
            # The rejected attempts are still evidence; see the end of this method.
            self._last_rtp_attempts = all_attempts if all_attempts else None
            self._note_geometry_rejections({}, 0)
            return []
        
        # Select best measurement per station for timing use.
        # Strategy: robust median consistency filter across per-second
        # measurements, then highest-SNR from the consistent set.
        # This rejects false peaks (multipath, fading) that would win
        # a naive highest-SNR selection.
        from collections import defaultdict
        by_station = defaultdict(list)
        for m in measurements:
            by_station[m['station']].append(m)
        
        best_per_station = {}
        for stn, stn_measurements in by_station.items():
            errs = np.array([m['timing_error_ms'] for m in stn_measurements])
            if len(errs) >= 3:
                med = np.median(errs)
                mad = np.median(np.abs(errs - med))
                sigma = max(mad * 1.4826, 15.0)  # MAD->std, floor 15ms
                threshold = max(30.0, 2.5 * sigma)
                consistent = [m for m in stn_measurements
                              if abs(m['timing_error_ms'] - med) <= threshold]
                n_rejected = len(stn_measurements) - len(consistent)
                if n_rejected:
                    logger.debug(f"{self.channel_name}: {stn} consistency filter "
                                 f"rejected {n_rejected}/{len(stn_measurements)} "
                                 f"outliers (median={med:+.1f}ms, σ={sigma:.1f}ms)")
                pool = consistent if consistent else stn_measurements
            else:
                pool = stn_measurements
            best = max(pool, key=lambda m: m['snr_db'])
            best_per_station[stn] = best
        
        best_keys = set()
        for m in best_per_station.values():
            best_keys.add((m['station'], m.get('utc_second', 0)))
        
        # Convert to ToneDetectionResult format for downstream
        from ..interfaces.data_models import ToneDetectionResult, StationType
        detections = []
        for m in measurements:
            station_type = StationType[m['station']] if m['station'] in StationType.__members__ else StationType.UNKNOWN
            is_best = (m['station'], m.get('utc_second', 0)) in best_keys
            
            if buffer_timing is not None and 'arrival_utc' in m:
                timestamp_utc_val = m['arrival_utc']
            else:
                timestamp_utc_val = system_time + m['arrival_ms'] / 1000.0
            sample_pos = int(m['arrival_ms'] * self.sample_rate / 1000)
            
            det = ToneDetectionResult(
                station=station_type,
                frequency_hz=m['frequency_hz'],
                duration_sec=m.get('tone_duration_sec', 0.02),
                timestamp_utc=timestamp_utc_val,
                timing_error_ms=m['timing_error_ms'],
                snr_db=m['snr_db'],
                confidence=max(0.0, min(1.0, m['snr_db'] / 20.0)),
                use_for_time_snap=is_best,
                correlation_peak=m.get('correlation_peak', 0.0),
                noise_floor=0.0,
                tone_power_db=m['snr_db'],
                sample_position_original=sample_pos,
                original_sample_rate=self.sample_rate
            )
            detections.append(det)
        
        n_best = len(best_per_station)
        station_names = [m['station'] for m in measurements]
        logger.info(f"{self.channel_name}: measured "
                   f"{len(detections)} signal(s) "
                   f"({n_best} best for timing): {station_names}")

        # Time-of-arrival gate, logged BESIDE the existing verdict so
        # the two can be compared on identical minutes rather than
        # across hours with different propagation.  Its verdict reports
        # only.  What it returns is the geometry key: arrivals earlier
        # than every station window's floor by more than the calibration
        # guard's limit, by index into measurements (and so into
        # detections, built 1:1 above).  The physics loop below drops
        # them exactly as it drops a 5-sigma hard reject.
        geometry_rejected = self._log_arrival_gate(
            measurements, expected_delays_by_station,
            buffer_timing, minute_boundary=minute_boundary) or {}
             
        # === Step 2: Channel Characterization ===
        # We need this for Station ID and Metrics
        # Re-use Phase 2 logic style but inline or simplified?
        # Actually Phase 2 logic handles BCD, Doppler, etc.
        # We can instantiate a 'TimeSnapResult' dummy if we want to reuse existing methods,
        # or just call discriminators directly.
        # Calling discriminator methods directly is cleaner.
        
        # 2A. BCD (if applicable)
        bcd_metrics = {}
        if self.frequency_mhz in (2.5, 5.0, 10.0, 15.0):
             bcd_res = self.discriminator.detect_bcd_discrimination(
                 iq_samples, self.sample_rate, system_time, self.frequency_mhz
             )
             if bcd_res and bcd_res[0]:
                 bcd_metrics['wwv_amp'] = bcd_res[0]
                 bcd_metrics['wwvh_amp'] = bcd_res[1]
                 
        # 2B. Doppler
        doppler_metrics = {}
        doppler_info = self.discriminator.estimate_doppler_shift_from_ticks(
            iq_samples, self.sample_rate
        )
        if doppler_info:
            doppler_metrics = doppler_info
            
        # === Step 2D: Per-Second Tick Phase Extraction (deferred physics) ===
        # The tick filter extracts carrier phase from per-second ticks for
        # ionospheric analysis (Doppler, TEC, scintillation). It does NOT
        # contribute to timing — _measure_tone_at_known_time() handles that
        # via the arrival pattern matrix with proper buffer timing.
        #
        # Signal presence gating: use edge_results from Step 1 (already ran).
        # The old _check_signal_presence() band-energy test always fails for
        # WWV/WWVH 5ms ticks (0.5% duty cycle → band power ≈ noise floor).
        # Edge ensemble detection of ≥5 ticks is a reliable signal indicator.
        tick_results = {}
        comparison_records = []  # A/B comparison records for HDF5 persistence
        signal_present = (
            bool(edge_results)
            or self._check_signal_presence(iq_samples)
        )
        
        if signal_present and self.tick_filters:
            logger.debug(f"{self.channel_name}: Running tick phase extraction for "
                        f"{len(self.tick_filters)} stations (physics, not timing)")
            band_cache: Dict[Any, Any] = {}  # this minute's IQ only
            for station_type, tick_filter in self.tick_filters.items():
                try:
                    tick_analysis = tick_filter.process_minute(
                        iq_samples, minute_number,
                        buffer_timing=buffer_timing,
                        minute_boundary=minute_boundary,
                        band_cache=band_cache,
                    )
                    if tick_analysis and tick_analysis.valid_windows > 0:
                        tick_results[station_type.value] = tick_analysis
                        logger.debug(f"{self.channel_name}: {station_type.value} tick phase: "
                                    f"{tick_analysis.valid_windows}/{tick_analysis.total_windows} windows, "
                                    f"tick_std={tick_analysis.tick_std_offset_ms:.1f}ms")
                        
                        # A/B Comparison: Only valid for WWV/WWVH (continuous 1000/1200 Hz tones)
                        # BPM has a different tone pattern — PLL is meaningless there
                        #
                        # MF baseline uses the EDGE ENSEMBLE (robust median of ~57 per-second
                        # tick front-edge detections) rather than TickMatchedFilter.d_clock_ms,
                        # which reports correlation peak position within the ±100ms search
                        # window — not a valid timing residual.
                        station_name = station_type.value
                        edge_result = edge_results.get(station_name)
                        if (self.comparison_tracker and station_type in self.pll_decoders
                                and station_name in ('WWV', 'WWVH')
                                and edge_result is not None
                                and edge_result.ensemble_n_edges >= 5):
                            try:
                                pll_decoder = self.pll_decoders[station_type]
                                pll_result = pll_decoder.process_minute(
                                    iq_samples, minute_number,
                                    buffer_timing=buffer_timing,
                                    minute_boundary=minute_boundary
                                )
                                
                                # MF side: edge ensemble (per-second tick front-edge timing)
                                mf_d_clock = edge_result.ensemble_timing_error_ms
                                mf_std = edge_result.ensemble_uncertainty_ms
                                mf_ticks = edge_result.ensemble_n_edges
                                
                                # PLL side: continuous carrier phase tracking
                                pll_ticks = pll_result.n_ticks_detected if pll_result else 0
                                
                                # Feed comparison into tracker
                                comparison = self.comparison_tracker.add_comparison(
                                    timestamp=system_time,
                                    mf_d_clock=mf_d_clock,
                                    pll_d_clock=pll_result.d_clock_ms if pll_result else None,
                                    mf_n_ticks=mf_ticks,
                                    pll_n_ticks=pll_ticks
                                )
                                
                                # Build comparison record for HDF5 persistence
                                comparison_records.append({
                                    'station': station_name,
                                    'frequency_mhz': self.frequency_mhz,
                                    'mf_d_clock_ms': mf_d_clock,
                                    'pll_d_clock_ms': pll_result.d_clock_ms if pll_result else None,
                                    'delta_ms': comparison.get('delta_ms'),
                                    'mf_timing_offset_ms': mf_d_clock,
                                    'pll_timing_offset_ms': pll_result.mean_timing_offset_ms if pll_result else None,
                                    'mf_std_ms': mf_std,
                                    'pll_std_ms': pll_result.std_timing_offset_ms if pll_result else None,
                                    'mf_n_ticks': mf_ticks,
                                    'pll_n_ticks': pll_ticks,
                                    'pll_lock_quality': pll_result.lock_quality if pll_result else 0.0,
                                    'pll_lock_duration_sec': None,
                                    'winner': comparison.get('winner', 'NONE'),
                                    'winner_confidence': comparison.get('winner_confidence', 0.0),
                                    'gps_reference': comparison.get('gps_reference'),
                                    'mf_gps_error_ms': comparison.get('mf_gps_error_ms'),
                                    'pll_gps_error_ms': comparison.get('pll_gps_error_ms'),
                                    'quality': 'GOOD' if (mf_ticks > 0 and pll_ticks > 0) else 'PARTIAL',
                                })
                                
                                logger.debug(f"{self.channel_name}: A/B comparison {station_name} - "
                                            f"Edge: {mf_d_clock:+.3f}±{mf_std:.3f}ms ({mf_ticks} edges), "
                                            f"PLL: {pll_ticks} ticks, "
                                            f"winner: {comparison.get('winner', 'NONE')}")
                            except Exception as e:
                                logger.warning(f"{self.channel_name}: PLL comparison failed: {e}")
                except Exception as e:
                    logger.warning(f"{self.channel_name}: {station_type.value} tick extraction failed: {e}")
            
            del band_cache

            # Periodically update comparison metrics for API exposure (every 10 minutes)
            if self.comparison_tracker and self.minutes_processed % 10 == 0:
                self.decoder_config.update_comparison_metrics(self.comparison_tracker)
                logger.debug(f"{self.channel_name}: Updated comparison metrics for API")
        elif not signal_present:
            logger.info(f"{self.channel_name}: No signal at tick frequency — "
                       f"skipping tick phase extraction (silent minute?)")
                 
        # === Step 3: Package into L1MetrologyMeasurement ===
        # Validate each detection against the ArrivalPatternMatrix.
        # Only the best detection per station (use_for_time_snap=True) creates
        # an L1 timing measurement and feeds the fusion state.  All detections
        # contribute SNR data points to the HDF5 for dashboard plotting.
        
        # Compute per-station multipath spread from edge detection (Step 5).
        # Two indicators:
        #   1. CLEAN delay spread: max delay_offset_ms across resolved components
        #   2. Per-second timing spread: ensemble_uncertainty_ms when it exceeds
        #      the noise floor (~0.5ms for 24kHz sample rate)
        # Take the larger of the two as the multipath-induced timing ambiguity.
        multipath_spread_by_station = {}
        for stn, er in edge_results.items():
            clean_spread_ms = 0.0
            for tick in er.edges:
                if tick.clean_arrivals and len(tick.clean_arrivals) >= 2:
                    max_offset = max(abs(c.delay_offset_ms) for c in tick.clean_arrivals)
                    clean_spread_ms = max(clean_spread_ms, max_offset)
            
            # Per-second spread above noise floor (~0.5ms at 24kHz)
            timing_spread_ms = max(0.0, er.ensemble_uncertainty_ms - 0.5) if er.ensemble_n_edges >= 5 else 0.0
            
            spread = max(clean_spread_ms, timing_spread_ms)
            if spread > 0.0:
                multipath_spread_by_station[stn] = spread
                logger.info(f"{self.channel_name}: {stn} multipath spread: "
                           f"{spread:.2f}ms (CLEAN={clean_spread_ms:.2f}ms, "
                           f"timing={timing_spread_ms:.2f}ms)")
        
        results = []
        for det_idx, det in enumerate(detections):
            # Map station name to Enum
            try:
                station_id_enum = StationID[det.station.value]
            except KeyError:
                station_id_enum = StationID.UNKNOWN

            # Physics-based validation using ArrivalPatternMatrix
            geo_delay, dist_km, uncertainty_ms = self._predict_geometric_delay(
                det.station.value, system_time
            )

            # Geometry key: this arrival came before any station's signal
            # could arrive, by more than any ruler fault fusion's guard
            # exposes (MAX_CALIBRATION_OFFSET_MS), so no station made it.  Skipped like a hard reject -- no L1
            # row, no record_detection, and the station's miss counts.
            geo_arrival = geometry_rejected.get(det_idx)
            if geo_arrival is not None:
                logger.info(f"{self.channel_name}: Geometry REJECTED: "
                           f"{det.station.value} arrival={geo_arrival:+.1f}ms "
                           f"earlier than any station could arrive "
                           f"(beyond the calibration guard)")
                continue
            
            # Validate detection against physics model
            physics_valid = True
            physics_confidence = 1.0
            validation_reason = "no_matrix"
            
            if self.arrival_matrix is not None:
                # arrival_utc IS the ToA (from RTP timestamp of the tone sample).
                # timing_error_ms = (arrival_utc - expected_utc) * 1000, already
                # computed from the RTP timestamp.  Just check if it's within
                # the arrival matrix's uncertainty window.
                #
                # NOTE (2026-02-12): Analysis of detection_attempts shows that
                # ~80% of WWV/WWVH "detections" that pass the corr_snr gate
                # have timing errors uniformly distributed across ±500ms —
                # these are FALSE POSITIVES (noise correlation peaks, not real
                # arrivals).  Only ~10% have |err| < 15ms (real 1F arrivals).
                # This physics gate is ESSENTIAL for rejecting false positives.
                # The root cause is the matched filter SNR calculation not
                # discriminating real signals from noise for long (800ms) templates.
                matrix = self.arrival_matrix.get_expected_arrivals(
                    datetime.fromtimestamp(system_time, tz=timezone.utc)
                )
                arrival_info = matrix.get_arrival(det.station.value, self.frequency_mhz)
                
                if arrival_info is not None:
                    window_ms = arrival_info.uncertainty_3sigma_ms
                    timing_err = det.timing_error_ms
                    sigma_ms = window_ms / 3.0
                    deviation_sigma = abs(timing_err) / sigma_ms if sigma_ms > 0 else float('inf')
                    
                    # Gate → Weight: physics model informs confidence, not a binary gate.
                    # Detections within 1σ: full confidence.
                    # Detections 1σ–5σ: degraded confidence (Gaussian tail).
                    # Detections >5σ: still rejected — at this distance from the
                    # model window the detection is almost certainly a false positive
                    # (noise correlation peak), not a real arrival with model error.
                    # The 5σ hard cutoff preserves false-positive suppression for
                    # WWV/WWVH shared frequencies while allowing model-error-affected
                    # real detections (e.g. a station-systematic offset) through.
                    HARD_REJECT_SIGMA = 5.0
                    if deviation_sigma > HARD_REJECT_SIGMA:
                        physics_valid = False
                        physics_confidence = 0.0
                        validation_reason = (f"Hard reject: {deviation_sigma:.1f}σ > {HARD_REJECT_SIGMA:.0f}σ "
                                           f"(likely false positive, not model error)")
                        logger.info(f"{self.channel_name}: Physics REJECTED: "
                                   f"{det.station.value} timing_err={timing_err:+.1f}ms - "
                                   f"{validation_reason}")
                        continue  # Skip — almost certainly noise, not a real arrival
                    else:
                        physics_valid = True
                        # Gaussian-like confidence decay: 1.0 at 0σ, ~0.6 at 1σ, ~0.1 at 3σ, ~0.01 at 5σ
                        deviation_factor = math.exp(-0.5 * (deviation_sigma ** 2) / (3.0 ** 2))
                        snr_factor = 1.0 / (1.0 + math.exp(-(det.snr_db - 10.0) / 5.0))
                        physics_confidence = deviation_factor * snr_factor
                        if deviation_sigma > 1.0:
                            validation_reason = (f"timing_err={timing_err:+.1f}ms "
                                               f"({deviation_sigma:.1f}σ, degraded confidence={physics_confidence:.2f})")
                            logger.info(f"{self.channel_name}: Physics MARGINAL: "
                                       f"{det.station.value} {validation_reason}")
                        else:
                            validation_reason = (f"timing_err={timing_err:+.1f}ms "
                                               f"({deviation_sigma:.1f}σ)")
                            logger.info(f"{self.channel_name}: Physics VALIDATED: "
                                       f"{det.station.value} {validation_reason}")
                        
                        # Feed validated detection to adaptive window tracker.
                        # Weight the effective SNR by physics_confidence so that
                        # marginal detections have less influence on window narrowing.
                        effective_snr = det.snr_db * physics_confidence
                        station_mp_spread = multipath_spread_by_station.get(
                            det.station.value, 0.0)
                        self.arrival_matrix.record_detection(
                            station=det.station.value,
                            frequency_mhz=self.frequency_mhz,
                            detected_ms=det.timing_error_ms + arrival_info.expected_delay_ms,
                            expected_ms=arrival_info.expected_delay_ms,
                            snr_db=effective_snr,
                            multipath_spread_ms=station_mp_spread
                        )
                        
                        # Multipath degrades timing confidence: the earliest
                        # arrival is correct but the correlator may lock onto
                        # a later mode.  Reduce confidence proportionally.
                        if station_mp_spread > 0:
                            mp_penalty = 1.0 / (1.0 + station_mp_spread / 3.0)
                            physics_confidence *= mp_penalty
            
            # Construct L1 measurement (only for validated detections)
            meas = L1MetrologyMeasurement(
                timestamp_utc=datetime.fromtimestamp(buffer_mid_time, tz=timezone.utc).isoformat(),
                minute_boundary_utc=minute_boundary,
                rtp_timestamp=rtp_timestamp,
                station_id=station_id_enum,
                frequency_mhz=self.frequency_mhz,
                
                raw_toa_ms=det.timing_error_ms,
                tone_detected=True,
                
                snr_db=det.snr_db,
                doppler_hz=doppler_metrics.get(f"{det.station.value.lower()}_doppler_hz"),
                
                identification_method="tone_frequency",
                identification_confidence=det.confidence * physics_confidence,
                
                distance_km=dist_km,
                light_travel_time_ms=geo_delay,
                
                quality_flag=QualityFlag.GOOD if (det.confidence > 0.5 and physics_valid) else QualityFlag.MARGINAL
            )
            results.append(meas)
            
        self._note_geometry_rejections(geometry_rejected, len(detections))

        # Safeguard 2: Record misses for stations with no validated detection.
        # This feeds the consecutive miss counter in BroadcastWindowState,
        # which forces the search window back to initial width after
        # MISS_RESET_THRESHOLD consecutive misses (prevents FM2 lock-up).
        if self.arrival_matrix is not None:
            validated_stations = {
                meas.station_id.value if hasattr(meas.station_id, 'value') else str(meas.station_id)
                for meas in results
            }
            for (station, freq) in list(self.arrival_matrix._broadcast_windows.keys()):
                if freq == self.frequency_mhz and station not in validated_stations:
                    self.arrival_matrix.record_miss(station, freq)
        
        with self._lock:
            self.minutes_processed += 1
        
        # Store tick analysis results for caller to retrieve
        self._last_tick_results = tick_results if tick_results else None
        
        # Store decoder comparison data for HDF5 persistence
        self._decoder_comparison_data = comparison_records if comparison_records else None
        
        # Store ALL measurement attempts (detected + rejected) for threshold calibration.
        # This is the evidence that keeps us honest: by recording what we reject and why,
        # we can later ask whether our thresholds are correctly calibrated.
        self._last_rtp_attempts = all_attempts if all_attempts else None
        
        # === Step 4: Multi-Constraint Timing Validation ===
        # Validate detections using all known timing constraints:
        # - Arrival sequence (stations at different distances)
        # - Cross-station consistency (all transmit at UTC second 0)
        # - Sample interval stability (1,440,000 samples between minutes)
        # - Arrival time stability (consistent offsets across minutes)
        if self.timing_validator is not None and results:
            validation_detections = [
                {
                    'station': meas.station_id.value if hasattr(meas.station_id, 'value') else str(meas.station_id),
                    'frequency_mhz': meas.frequency_mhz,
                    'arrival_ms': meas.raw_toa_ms,
                    'snr_db': meas.snr_db
                }
                for meas in results
            ]
            
            validation_result = self.timing_validator.validate_minute(
                minute_boundary=minute_boundary,
                detections=validation_detections,
                rtp_timestamp=rtp_timestamp
            )
            
            # Log validation summary
            self.timing_validator.log_validation_summary(validation_result)
            
            # Update history for inter-minute tracking
            self.timing_validator.update_history(minute_boundary, validation_detections)
            
            # Store validation result for caller to retrieve
            self._last_validation_result = validation_result
            
            # Log stability metrics periodically (every 10 minutes)
            if self.minutes_processed % 10 == 0:
                stability = self.timing_validator.get_stability_metrics()
                if stability.n_minutes >= 5:
                    logger.info(f"{self.channel_name}: Stability metrics (n={stability.n_minutes}):")
                    for station, std in stability.arrival_std_ms.items():
                        mean = stability.arrival_mean_ms.get(station, 0)
                        logger.info(f"  {station}: arrival={mean:.1f}±{std:.1f}ms")
                    if stability.sample_interval_std > 0:
                        logger.info(f"  Sample interval: {stability.sample_interval_mean:.0f}±{stability.sample_interval_std:.1f}")
            
        # === Detection Gap Alerting ===
        # Track last physics-validated detection per station.
        # Emit WARNING when a station goes dark for >5 minutes.
        now = system_time
        validated_stations = set()
        for meas in results:
            stn = meas.station_id.value if hasattr(meas.station_id, 'value') else str(meas.station_id)
            self._last_validated_detection[stn] = now
            validated_stations.add(stn)
        
        # Check all stations we expect on this channel for gaps.
        # Derive from channel name.
        channel_upper = self.channel_name.upper()
        if 'WWV_20' in channel_upper or 'WWV_25' in channel_upper:
            expected_stations = ['WWV']
        else:
            expected_stations = ['WWV', 'WWVH', 'BPM']
        for stn in expected_stations:
            last_det = self._last_validated_detection.get(stn)
            if last_det is None:
                # Never detected — only warn after we've processed enough minutes
                if self.minutes_processed >= 5:
                    last_warn = self._gap_warning_emitted.get(stn, 0)
                    if now - last_warn >= self._GAP_WARNING_INTERVAL_S:
                        logger.warning(f"{self.channel_name}: {stn} NEVER DETECTED "
                                      f"after {self.minutes_processed} minutes")
                        self._gap_warning_emitted[stn] = now
            else:
                gap_s = now - last_det
                if gap_s >= self._DETECTION_GAP_THRESHOLD_S:
                    last_warn = self._gap_warning_emitted.get(stn, 0)
                    if now - last_warn >= self._GAP_WARNING_INTERVAL_S:
                        gap_min = gap_s / 60.0
                        logger.warning(f"{self.channel_name}: {stn} DETECTION GAP "
                                      f"{gap_min:.1f}min (last validated {gap_min:.0f}min ago)")
                        self._gap_warning_emitted[stn] = now
        
        return results

    #: How far WWV's and WWVH's timing errors may differ in one minute.  Each
    #: error is the arrival less that station's own predicted delay, on one
    #: clock, so a clock fault moves both alike and cancels here; what is left
    #: is the difference between two path predictions.  6 ms is the larger of
    #: the two stations' minute-to-minute tolerances (HISTORY_TOLERANCE_MS).
    SHARED_RULER_TOLERANCE_MS = 6.0

    def _drop_rows_off_the_shared_ruler(self, measurements, edge_results):
        """Withhold a WWV or WWVH row the other station's ticks contradict.

        The station whose ticks scatter least this minute is the reference,
        and between two equally steady ones (within 0.2 ms) the stronger.
        Strength alone chose wrongly at KFS-OMNI: energy smeared over 5 ms
        stood 0.7 dB above a WWVH steady to 0.7 ms.
        If the other's timing error differs from it by more than
        SHARED_RULER_TOLERANCE_MS, that arrival did not travel the path its
        label claims.  AC0G-ND, 2026-12-27: WWV's audio tone resumes 30 ms
        after each tick, its second harmonic is 1200 Hz, and the detector
        read the step as WWVH 15 ms late.

        This hides no clock fault: the reference row always stands, and a
        fault shows in it whole.  With no trustworthy ticks from either
        station there is no reference, and nothing is withheld.
        """
        refs = [r for st, r in edge_results.items()
                if st in ('WWV', 'WWVH')
                and r.n_detected >= self.edge_detector.ANCHOR_MIN_CONFIRMING_TICKS
                and r.sigma_single_ms <= self.edge_detector.LABEL_ANCHOR_MAX_SIGMA_MS]
        if not refs:
            return measurements
        ref = min(refs, key=lambda r: (max(0.2, r.sigma_single_ms),
                                       -r.mean_edge_snr_db))
        kept = []
        for m in measurements:
            off_ms = m['timing_error_ms'] - ref.ensemble_timing_error_ms
            if (m['station'] in ('WWV', 'WWVH') and m['station'] != ref.station
                    and abs(off_ms) > self.SHARED_RULER_TOLERANCE_MS):
                logger.info(
                    f"{self.channel_name}: {m['station']} row withheld: "
                    f"{off_ms:+.1f} ms from where {ref.station}'s ticks say "
                    f"it should be (limit {self.SHARED_RULER_TOLERANCE_MS:.0f} ms)")
                continue
            kept.append(m)
        # The tick table and the phase products read edge_results; an
        # ensemble the reference contradicts is not that station's either.
        for st in ('WWV', 'WWVH'):
            other = edge_results.get(st)
            if (other is not None and other is not ref
                    and abs(other.ensemble_timing_error_ms
                            - ref.ensemble_timing_error_ms)
                    > self.SHARED_RULER_TOLERANCE_MS):
                del edge_results[st]
        return kept

    def _log_arrival_gate(self, measurements, expected_delays_by_station,
                          buffer_timing=None, minute_boundary=None) -> Dict[int, float]:
        """Report which stations their ARRIVAL TIMES support.

        The deployed discriminator assigns by ORDER -- early peak and
        late peak -- so it must emit a pair and cannot say "neither".
        That is what labelled BPM (arriving ~39.7 ms) as WWVH, and what
        put all 297 of SHARED_5000's WWVH ensembles at the WWV delay.

        A measurement's residual is against its OWN label's predicted
        delay, so adding that delay back recovers the absolute arrival,
        which is what geometry constrains.  The gate's verdict is logged
        only.  ONE answer leaves this function: ``{index into
        measurements: absolute arrival ms}`` for each arrival earlier than
        every station window's lower bound less MAX_CALIBRATION_OFFSET_MS
        (see ``_geometry_impossible``).  The caller
        keeps those out of L1.  Empty whenever geometry cannot speak -- no
        reference sigma, no expected delays, any exception -- but NOT when
        the gate abstains on overlapping windows.  See
        core/station_arrival_gate.py.

        ``minute_boundary``: the same integer-second minute boundary
        ``process_minute`` already derived (robustly, via
        ``round(buffer_anchor_utc/60)*60``) and that ``expected_delays_s``
        derives independently for the acquirer.  Passed through here so
        this log-only gate collapses onto that ONE derivation instead of
        re-deriving hour/minute from ``buffer_timing.sample0_utc`` via
        ``time.gmtime`` -- the two disagreed within one minute of an hour
        boundary (review M1/§ "one derivation").  Falls back to the old
        gmtime path only if no caller supplies it.
        """
        impossible: Dict[int, float] = {}
        try:
            import time as _time
            from .station_arrival_gate import (
                arrival_windows, build_windows, eligible_candidates,
                gate_arrivals,
            )
            if not expected_delays_by_station:
                return {}
            # Every station's delay, before the schedule narrows the set:
            # a residual is against its own label's delay whatever the
            # schedule says, so the geometry check reconstructs from this.
            all_delays = dict(expected_delays_by_station)
            # Geometry says WHERE a tick would land; it cannot say WHETHER
            # the station is transmitting.  BPM alternates to UT1 for ten
            # minutes an hour and is off entirely on some frequencies at
            # some hours, so it stops being a candidate then -- an arrival
            # near its window is still reported, just not under its name.
            utc_hour = utc_minute = None
            if minute_boundary is not None:
                mb = int(minute_boundary)
                utc_hour, utc_minute = (mb // 3600) % 24, (mb // 60) % 60
            else:
                utc0 = float(getattr(buffer_timing, "sample0_utc", 0.0) or 0.0)
                if utc0 > 0:
                    tm = _time.gmtime(utc0)
                    utc_hour, utc_minute = tm.tm_hour, tm.tm_min
            bpm_hours = getattr(
                getattr(self, "bpm_discriminator", None), "active_hours", None)
            try:
                from hf_timestd.core.wwv_constants import STATION_CATALOG as _CAT
                st_freqs = {n: list(_CAT.get(n).frequencies_mhz)
                            for n in _live_station_names()
                            if _CAT.get(n) is not None}
            except Exception:  # noqa: BLE001
                st_freqs = None
            candidates = eligible_candidates(
                expected_delays_by_station, utc_minute=utc_minute,
                utc_hour=utc_hour, bpm_active_hours=bpm_hours,
                frequency_mhz=self.frequency_mhz,
                station_frequencies=st_freqs)
            dropped = sorted(set(expected_delays_by_station) - set(candidates))
            # Who broadcasts on this frequency at all, schedule aside.  The
            # geometry check asks "could ANY station have made this?", and
            # BPM off its schedule still owns its window -- an arrival there
            # is physically possible even when BPM is no candidate.
            on_frequency = eligible_candidates(
                all_delays, frequency_mhz=self.frequency_mhz,
                station_frequencies=st_freqs)
            expected_delays_by_station = candidates
            # How well is the ruler known?  ToA rides the Offset Judge's
            # correction, so when its bench degrades the arrivals stay
            # where they are while the confidence in them does not.
            # The ruler's own uncertainty.  buffer_timing carries it only
            # when built from a sidecar; on the live RTP path it is built
            # from the stream and has no judge block, so the gate ran with
            # sigma 0 and tier None -- tight windows and no abstention
            # path, which looked like it was working and was not.  The
            # judge publishes this for exactly this purpose.
            sigma_ms, tier = _judge_reference()
            # Known only from the judge or a sidecar's judge block.  The
            # 0.0 fallback below keeps the log-only gate as it was; it is
            # no measurement, so the geometry check will not bind on it.
            # json.load accepts NaN, and a NaN would read as slack 0.
            sigma_known = (sigma_ms is not None and math.isfinite(sigma_ms)
                           and sigma_ms >= 0)
            if sigma_ms is None:
                sigma_ms = float(
                    getattr(buffer_timing, "offset_sigma_ns", 0.0) or 0.0) / 1e6
                tier = getattr(buffer_timing, "judge_tier", None)
                sigma_known = (tier is not None and math.isfinite(sigma_ms)
                               and sigma_ms >= 0)
            # Free-space great-circle floors.  Scatter delays; nothing
            # accelerates -- so an arrival earlier than this is not that
            # station by any mechanism, whatever the tolerances say.
            floors = getattr(self, "_station_freespace_ms", None)
            # The geometry key's windows, built BEFORE the gate's and
            # WITHOUT its overlap refusal.  Overlap is a discrimination
            # failure -- the windows cannot say WHICH station -- not a
            # geometry failure: they still say where NO station's arrival
            # can land.  AC1SN (T2, sigma ~12 ms) abstains on SHARED_2500
            # every minute while its noise sits at -220..-264 ms, far
            # outside the union.  Built over every on-frequency station,
            # schedule aside, so BPM off the air still owns its window.
            # A separate build from the gate's, because the gate's must
            # refuse and this one must not.
            if sigma_known:
                try:
                    impossible = self._geometry_impossible(
                        measurements, all_delays,
                        build_windows(on_frequency,
                                      reference_sigma_ms=sigma_ms,
                                      floors_ms=floors))
                except Exception as _exc:  # noqa: BLE001 — fail open
                    impossible = {}
                    logger.debug("%s: geometry check skipped: %s",
                                 self.channel_name, _exc)
            # ONE computation.  This asked can_discriminate() first and
            # then built the windows, but the check ran WITHOUT the floors
            # while the build ran WITH them -- two partitions that can
            # disagree, and did: 10 MHz abstained while 5 MHz gated on the
            # same reference sigma.  Build once; a refusal is the build's
            # own, and carries its reason.
            try:
                windows = arrival_windows(expected_delays_by_station,
                                          reference_sigma_ms=sigma_ms,
                                          floors_ms=floors)
            except ValueError as exc:
                logger.info(
                    "%s: ARRIVAL GATE abstains — reference sigma %.2f ms "
                    "(tier %s): %s | candidates=%s",
                    self.channel_name, sigma_ms, tier, exc,
                    {k: round(v, 2) for k, v in
                     sorted(expected_delays_by_station.items(),
                            key=lambda kv: kv[1])})
                # The gate abstains; the geometry key above does not.
                return impossible
            arrivals = []
            for m in measurements:
                d = expected_delays_by_station.get(m.get('station'))
                if d is None:
                    continue
                arrivals.append(round(float(d) + float(m['timing_error_ms']), 2))
            v = gate_arrivals(arrivals, windows)

            # === Admission cascade, MEASUREMENT-ONLY (spec step 3) ===
            # The gate above answers "which stations do these arrivals
            # support".  The cascade answers the narrower question the timing
            # path actually needs: which single measurements may be trusted.
            # Above the floor, inside exactly one window, consistent with
            # history — and nothing else counts.  Nothing consumes this yet;
            # it runs beside the gate so live verdicts can be compared against
            # the replay before anything is wired to it.
            try:
                self._log_admission_cascade(
                    measurements, expected_delays_by_station, windows,
                    set(candidates))
            except Exception as _exc:  # noqa: BLE001 — a diagnostic must not break metrology
                logger.debug("%s: admission cascade skipped: %s",
                             self.channel_name, _exc)

            logger.info(
                "%s: ARRIVAL GATE assigned=%s present=%s timing_usable=%s "
                "scattered=%s arrivals=%s unmatched=%s tier=%s "
                "ref_sigma_ms=%.2f ineligible=%s",
                self.channel_name,
                sorted({m['station'] for m in measurements}),
                list(v.present), list(v.timing_usable),
                {k: list(x) for k, x in v.scattered.items()},
                arrivals, list(v.unmatched), tier, sigma_ms, dropped,
            )
        except Exception as exc:  # noqa: BLE001 — a diagnostic must not break metrology
            logger.debug("%s: arrival gate skipped: %s", self.channel_name, exc)
            # The geometry check guards itself; a failure in the log-only
            # gate after it does not undo its answer, and one before it
            # left the answer empty -- fail open.
        return impossible

    def _note_geometry_rejections(self, rejected, n_detections) -> None:
        """Count this minute's geometry rejections; expose a majority.

        One noise peak among real rows is the rule doing its job and stays
        an INFO line per row.  When rejections are most of a minute's
        detections (and at least two), the channel's arrivals as a whole
        sit before every floor by more than the calibration guard -- the
        signature of a ruler running early, which must be exposed, not
        hidden as missing rows.  ConditionLog logs its onset once, then a
        periodic count, then a clear.
        """
        n_rej = len(rejected)
        self.geometry_rejections_total += n_rej
        self._geometry_last_minute = (n_rej, int(n_detections))
        if n_rej >= 2 and 2 * n_rej > n_detections:
            arrivals = sorted(round(float(a), 1) for a in rejected.values())
            self._geometry_conditions.note(
                f"{self.channel_name}: geometry rejections",
                f"{self.channel_name}: geometry rejected {n_rej}/"
                f"{n_detections} detections this minute, arrivals "
                f"{arrivals} ms -- earlier than any station could arrive, "
                f"beyond the calibration guard.  Rows withheld from L1; a "
                f"ruler running early would look like this.",
                value=max(abs(a) for a in arrivals), value_name="arrival",
                unit="ms")
        else:
            self._geometry_conditions.sweep()

    def geometry_rejection_status(self) -> Dict[str, Any]:
        """Running geometry-rejection count, for the per-channel status."""
        n_rej, n_det = self._geometry_last_minute
        return {
            "total": int(self.geometry_rejections_total),
            "last_minute": int(n_rej),
            "last_minute_detections": int(n_det),
            "condition_active": bool(self._geometry_conditions.active_keys()),
        }

    @staticmethod
    def _geometry_impossible(measurements, expected_delays_by_station,
                             windows) -> Dict[int, float]:
        """``{index: absolute arrival ms}`` for arrivals far before every floor.

        THE GEOMETRY KEY, BINDING -- and only its physics.  An arrival
        earlier than every window's lower bound (free-space floor less the
        ruler's slack) came before any station's signal could arrive --
        unless the ruler is wrong.  A ruler fault up to fusion's
        calibration guard (MAX_CALIBRATION_OFFSET_MS) must reach fusion,
        where the guard exposes it, so the rule binds only beyond that:
        floor less the guard's limit.  On SHARED_2500 the noise sat
        177-400 ms BEFORE transmission while every admitted WWVH sat at 21.9-24.4 ms.  The
        5-sigma physics gate let them through because the propagation
        model's WWVH 2.5 sigma reads 71-130 ms, and they taught the
        calibrator a +236 ms WWVH_2.50 hardware offset on B4 and AC1SN.

        This is NOT step 5 of the three-keys design
        (docs/superpowers/specs/2026-09-01-timing-admission-three-keys-design.md
        §6).  The noise floor (key 1) and history (key 3) stay log-only,
        and nothing here admits; it only refuses the impossible.  Step 5's
        precondition -- deployed free-space floors differ from the
        harness's by up to ~0.17 us -- can move a verdict only for an
        arrival within ~0.17 us of the bound, not for arrivals hundreds
        of milliseconds before it.

        Late edges and gaps between windows bind nothing: they are the
        model's, and a real ruler or chain-delay fault puts true arrivals
        there.  Dropping those rows would hide the fault -- on a WWV-only
        channel, every row -- instead of exposing it.  They still meet the
        5-sigma physics gate as before.

        The windows may overlap: that costs the power to name a station,
        not the power to rule every station out.

        Fails open: no windows, or a label with no expected delay, rejects
        nothing.
        """
        from .station_arrival_gate import geometrically_impossible
        if not windows:
            return {}
        arrivals = {}
        for i, m in enumerate(measurements):
            d = expected_delays_by_station.get(m.get('station'))
            if d is None:
                continue
            try:
                arrivals[i] = float(d) + float(m['timing_error_ms'])
            except (KeyError, TypeError, ValueError):
                continue
        return {i: arrivals[i]
                for i in geometrically_impossible(arrivals, windows)}

    #: Per-station history tolerances, calibrated 2026-09-01 from 3M archived
    #: arrivals AFTER keys 1 and 2 filtered them: the p95 minute-to-minute
    #: step is 4.86 ms (WWV), 6.03 (WWVH), 8.69 (BPM).  Measured against the
    #: DEPLOYED model's labels instead, the same statistic reads 23.6 and
    #: 26.7 ms — wider than the 18.6 ms WWV-WWVH separation, which would make
    #: the gate admit a neighbour.  That distribution measures mis-attribution,
    #: not propagation, which is why key 3 can only be calibrated downstream
    #: of keys 1 and 2.
    HISTORY_TOLERANCE_MS = {'WWV': 5.0, 'WWVH': 6.0, 'BPM': 9.0}

    #: Sigma for the admission floor.  Calibrated from raw 24 kHz IQ: the
    #: matched-filter envelope decorrelates over a median 354.5 ms, so a
    #: search window holds ~1 independent trial (2.8 while ACQUIRING at
    #: +/-500 ms), not the hundreds a naive sample count suggests.  3.5 sigma
    #: covers acquisition at the shortest decorrelation observed and costs
    #: almost nothing where 3.09 would do.
    ADMISSION_FLOOR_SIGMA = 3.5

    def _log_admission_cascade(self, measurements, expected_delays_by_station,
                               windows, eligible) -> None:
        """Report which measurements the three keys would admit.

        MEASUREMENT-ONLY.  No verdict here reaches a product, a calibration or
        the clock.  It exists so the live cascade can be compared against the
        replay that validated it, before step 5 wires anything to it.
        """
        from .admission_cascade import (
            AdmissionState, ObservedArrival, adjudicate_channel,
        )
        from .arrival_history import ArrivalHistory

        if not windows:
            return

        history = getattr(self, '_admission_history', None)
        if history is None:
            history = ArrivalHistory(
                tolerance_ms=self.HISTORY_TOLERANCE_MS,
                lookback=10, reacquire_after=3)
            self._admission_history = history

        # A measurement's residual is against its OWN label's predicted delay,
        # so adding that delay back recovers the absolute arrival — the thing
        # geometry constrains.  Same reconstruction the gate uses.
        arrivals = []
        for m in measurements:
            d = expected_delays_by_station.get(m.get('station'))
            if d is None:
                continue
            snr = m.get('corr_snr_db')
            if snr is None:
                snr = m.get('snr_db')
            if snr is None:
                continue        # cannot judge the floor; do not invent one
            arrivals.append(ObservedArrival(
                arrival_ms=float(d) + float(m['timing_error_ms']),
                corr_snr_db=float(snr)))

        verdict = adjudicate_channel(
            windows=windows, arrivals=arrivals, eligible=eligible,
            floor_snr_db=self.ADMISSION_FLOOR_SIGMA,
            history_ok=history.accepts)

        admitted = {s: round(v.arrival_ms, 2)
                    for s, v in verdict.stations.items()
                    if v.state is AdmissionState.ADMITTED}
        logger.info(
            "%s: ADMISSION channel=%s admitted=%s states=%s unclaimed=%s "
            "floor_snr_db=%.1f",
            self.channel_name, verdict.channel_state.value, admitted,
            {s: v.state.value for s, v in sorted(verdict.stations.items())},
            [round(a, 2) for a in verdict.unclaimed_ms],
            self.ADMISSION_FLOOR_SIGMA,
        )

    def _station_from_channel_name(self) -> str:
        """Helper to guess station from name."""
        if 'WWVH' in self.channel_name.upper(): return 'WWVH'
        if 'WWV' in self.channel_name.upper(): return 'WWV'
        return 'UNKNOWN'

