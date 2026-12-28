#!/usr/bin/env python3
"""
Stream Recorder V2 - Using ka9q-python RadiodStream

This module provides a simplified recorder that uses ka9q-python's RadiodStream
for RTP reception, resequencing, and sample delivery. This eliminates the need
for custom RTPReceiver and PacketResequencer code.

RadiodStream handles:
- RTP packet reception and parsing
- Packet resequencing (out-of-order handling)
- Gap detection and filling
- Sample decoding (float32 complex IQ)
- Quality metrics (StreamQuality)

This recorder only needs to:
1. Create RadiodStream for each channel
2. Receive decoded numpy arrays via callback
3. Write to Phase 1 archive and queue for Phase 2/3
"""

import numpy as np
import logging
import os
import time
import threading
from pathlib import Path
from typing import Dict, Any, Optional, Callable
from dataclasses import dataclass
from enum import Enum

# radiod auto-destruct timer for our channels (units: radiod main-loop
# frames, ~50 Hz at default 20 ms blocktime → 6000 frames ≈ 120 s).
# Without this, channels we allocated stay live in radiod forever after
# the python process exits — radiod has no way to know we're gone, so
# it keeps streaming bandwidth that nobody consumes.  CoreRecorderV2
# starts a keepalive thread that refreshes this every ~30 s while
# we're running; on clean exit + crash the channel auto-destructs in
# at most LIFETIME / 50 seconds.
RADIOD_LIFETIME_FRAMES = 6000

# Per-channel verify timeout for ensure_channel().  radiod's channel-CREATE
# latency climbs with its existing channel count, so on a busy shared radiod
# a create can take well over the old hard 10 s.  CoreRecorderV2 makes initial
# provisioning non-fatal + retries; a more generous budget here lets more
# channels land on the first pass.  Env-overridable for tuning.
_CHANNEL_VERIFY_TIMEOUT_S = float(os.environ.get("TIMESTD_CHANNEL_VERIFY_TIMEOUT_S", "20"))

from ka9q import RadiodStream, ChannelInfo, StreamQuality, RadiodControl
from .anchor_pair import (
    MAX_STATUS_PAIR_AGE_S, PairReceipts, read_anchor_pair, read_legacy_pair,
)
from .batch_rtp import batch_label_source, resolve_batch_rtp
from .pair_step_arbiter import (
    STEADY_LIMIT_S, T6_AGREE_S, PairStepArbiter, T6Reference, Verdict,
    pair_disagreement_s, t6_anchor_in_map_run, t6_contradicts_both,
    t6_predicted_utc_s,
)
from .counter_epoch_tracker import map_fits_raw_pair
from .rtp_domain import roll_seconds
from .recreation_line import line_from_status, move_samples

# NOTE (2026-02-03): Bootstrap functionality migrated into MetrologyEngine.
# The recorder now always archives immediately. MetrologyEngine's fusion_state
# handles timing lock internally using wider search windows until locked.

logger = logging.getLogger(__name__)


class StreamRecorderState(Enum):
    """Stream recorder states"""
    IDLE = "idle"
    STARTING = "starting"
    RECORDING = "recording"
    STOPPING = "stopping"
    ERROR = "error"


@dataclass
class StreamRecorderConfig:
    """Configuration for stream recorder."""
    # Channel identification (from ChannelInfo)
    ssrc: Optional[int]
    frequency_hz: float
    sample_rate: int
    preset: str = 'iq'
    encoding: int = 0  # Encoding type (0=NO_ENCODING, 4=F32, etc.)
    agc_enable: int = 0
    gain: float = 0.0
    description: str = ""
    
    # Output directories
    output_dir: Path = Path("data")
    
    # Receiver location (required for propagation calculation)
    receiver_grid: str = ""
    
    # Station metadata
    station_config: Dict[str, Any] = None
    
    # Phase 1 settings
    raw_buffer_compression: str = 'gzip'
    raw_buffer_file_duration_sec: int = 3600
    compression: str = 'none'  # 'none', 'zstd', or 'lz4'
    compression_level: int = 3  # zstd: 1-22, lz4: 1-12
    archive_dtype: str = 'f16'  # 'f16' (default, binary_archive_writer.DEFAULT_ARCHIVE_DTYPE) or 'complex64'
    file_duration_sec: int = 600  # Raw IQ file chunk duration (seconds)
    # Place chunk boundaries on the detected TS-1 pulse rather than on
    # radiod's GPS_TIME/RTP_TIMESNAP arithmetic.  ⛔ DEFAULT OFF.  Reachable
    # from the station TOML so a site can be switched WITHOUT a code change
    # or a rebuild — the shadow measurement it enables is meant to be turned
    # on at one station at a time, and needing an edit to do that would put
    # the decision in the wrong place.
    # See docs/design/ARCHIVE_BOUNDARY_ON_THE_EDGE.md §5.
    boundary_on_pulse: bool = False
    
    # RTP Destination
    destination: Optional[str] = None
    
    # Filter edges (Hz) — sent to radiod to control passband width
    # Default None = use radiod's preset defaults
    low_edge: Optional[float] = None
    high_edge: Optional[float] = None
    
    # Phase-engine specific fields
    reception_mode: Optional[str] = None
    target: Optional[str] = None
    null_targets: Optional[list] = None
    combining_method: Optional[str] = None
    
    # Tiered storage: the chunk still filling lives in hot_buffer_root (RAM);
    # a finished chunk goes to raw_buffer on disk at once.
    tiered_storage: bool = False
    hot_buffer_root: Path = None  # e.g., /dev/shm/timestd
    
    # Phase 2 settings
    enable_analysis: bool = True
    analysis_latency_sec: int = 120
    

    
    # Phase 3 settings
    enable_products: bool = True
    output_sample_rate: int = 10
    streaming_latency_minutes: int = 2
    
    # L0 settings
    use_digital_rf: bool = False

    # Archive control: when False, the stream still runs (RTP reception,
    # tap callbacks, timing snapshots) but no IQ data is written to disk.
    # Useful when the channel is consumed only by real-time services
    # (metrology hot-buffer, T6 calibration, etc.) and cold storage is
    # not needed.
    archive: bool = True

    # Shared-memory ring-buffer depth in seconds.  Phase 1 additive path:
    # when > 0 the recorder publishes samples into a per-channel SysV
    # ring segment.  Nothing reads from it yet (Phase 1 is invisible to
    # production); Phase 2 wires metrology workers to it.  ring_seconds
    # == 0 disables the ring entirely.
    ring_seconds: int = 0

    def __post_init__(self):
        # Policy (2026-10-23): no AGC, 0 dB gain on any channel request.
        self.agc_enable = 0
        self.gain = 0.0
        self.output_dir = Path(self.output_dir)
        if self.station_config is None:
            self.station_config = {}
        if not self.description:
            freq_mhz = self.frequency_hz / 1e6
            self.description = f"{freq_mhz:.3f} MHz"


class StreamRecorderV2:
    """
    HF Time Standard recorder using ka9q-python RadiodStream.
    
    This is a simplified replacement for PipelineRecorder that delegates
    RTP handling entirely to ka9q-python's RadiodStream.
    
    Benefits:
    - No custom RTP receiver code
    - No custom packet resequencer
    - Automatic gap detection and filling
    - Built-in quality metrics
    - Simpler, more maintainable code
    - Automatic recovery from radiod restarts
    """
    
    def __init__(
        self,
        config: StreamRecorderConfig,
        channel_info: Optional[ChannelInfo] = None,
        get_ntp_status: Optional[Callable[[], Dict[str, Any]]] = None,
        control: Optional[RadiodControl] = None,
        on_stream_dropped: Optional[Callable[[str], None]] = None,
        on_stream_restored: Optional[Callable[[ChannelInfo], None]] = None,
        bootstrap_service: Optional[Any] = None,  # DEPRECATED: kept for API compat
        offset_judge: Optional[Any] = None,
        status_stream: Optional[str] = None,
    ):
        """
        Initialize stream recorder.

        Args:
            config: StreamRecorderConfig
            channel_info: Optional ChannelInfo (can be None if control is provided)
            get_ntp_status: Optional callable for NTP status
            control: Optional RadiodControl for channel creation and recovery
            on_stream_dropped: Optional callback when stream drops
            on_stream_restored: Optional callback when stream restores
            bootstrap_service: DEPRECATED - bootstrap now handled by MetrologyEngine
            offset_judge: Optional OffsetJudge (docs/OFFSET-JUDGE-SPEC-2026-08-05.md).
                Wired to the archive writer once the SSRC is known.
            status_stream: The radiod status stream this channel belongs to
                (CoreRecorderV2.status_address) — first half of the judge's
                per-source key (spec §7 scoping; never global).
        """
        self.config = config
        self.channel_info = channel_info
        self.get_ntp_status = get_ntp_status
        self._control = control
        self._on_stream_dropped = on_stream_dropped
        self._on_stream_restored = on_stream_restored
        self._offset_judge = offset_judge
        self._judge_status_stream = status_stream
        self._judge_source_key: Optional[tuple] = None
        # Ring-anchor provenance (P2 item 4 / audit G6): the raw radiod
        # pair + the judge offset last written into the ring, so the
        # revalidation tick can re-anchor when the judge's correction
        # moves.  (gps_time_ns, rtp_timesnap, offset_ns) or None.
        self._ring_anchor_state: Optional[tuple] = None
        # RTP just past the newest delivered sample; ages the held pairs.
        self._newest_rtp: Optional[int] = None
        # Spec §11 (2026-09-07): the label-plane anchor provider (the
        # station's verified registration, or None) and the
        # (NativeAnchor, epoch_id) actually written into the ring.
        self._label_anchor_provider = None
        self._ring_label_anchor: Optional[tuple] = None
        # ka9q-radio #331: this channel's line at its last creation, and how
        # far radiod moved it at re-creations (see _measure_line).
        self._line = None
        self.line_moves = 0
        self.last_line_move_samples = None
        # Pair-step arbitration (2026-11-13, ND torn read): T6's reference
        # provider, this channel's CounterMap, the arbiter's pending step,
        # and the mapping a step replaced as
        # (writer pair, ring anchor state, monotonic seconds) or None.
        self._t6_reference_provider: Optional[Callable[[], Optional[T6Reference]]] = None
        self._counter_map = None
        self._pair_arbiter = PairStepArbiter(config.sample_rate)
        self._revalidate_lock = threading.Lock()
        self._prev_mapping: Optional[tuple] = None
        # Field probe (2026-11-13): ticks where the legacy gps_time /
        # rtp_timesnap fields disagreed with the atomic pair, and the
        # monotonic time of the last probe log line.  Observation only.
        self.torn_read_probe_count = 0
        self._torn_probe_last_log = None
        # NOTE (2026-02-03): bootstrap_service parameter kept for API compatibility
        # but is no longer used. MetrologyEngine handles timing lock internally.
        
        # State
        self.state = StreamRecorderState.IDLE
        # Re-entrant: the health monitor holds it across _create_channel,
        # which stops the old stream, and RadiodStream.stop() delivers its
        # last batch through _handle_samples on this same thread.  With a
        # plain Lock each such channel hung on itself, get_stats() then hung
        # the main thread, and systemd's watchdog killed the recorder 3 min
        # after radiod restarted (AC0G-B2 2026-12-28, twice).
        self._lock = threading.RLock()
        
        # RadiodStream instance (created on start in legacy per-channel mode).
        # When register_with(multi) is used instead of start(), this stays None
        # and ``_parent_multi`` holds the shared MultiStream that owns the socket.
        self.stream: Optional[RadiodStream] = None
        self._parent_multi = None

        # Health monitoring
        self._health_monitor_thread: Optional[threading.Thread] = None
        self._running = False
        # Set by begin_stop: wakes the health monitor out of its sleep, so a
        # stop does not wait out _health_check_interval on every channel.
        self._stop_event = threading.Event()
        # Guards every swap of self.stream between _create_channel and
        # begin_stop, so exactly one of them stops a stream created while a
        # stop began (second review, 2026-12-15).
        self._stream_lock = threading.Lock()
        self._last_sample_time = 0.0
        self._health_check_interval = 5.0  # Check every 5 seconds (fast detection)
        self._silence_threshold = 10.0  # Recreate if silent for 10 seconds
        
        # NOTE (2026-03-04): Timing poll thread removed — see start() comment.
        # GPS/RTP mapping is now seeded once from channel_info in _create_channel().
        self._timing_poll_thread: Optional[threading.Thread] = None  # kept for stop() compat
        
        # Initialize BinaryArchiveWriter for Phase 1 raw IQ storage
        # Phase 2/3 are handled by separate systemd services (6-service architecture)
        # When archive=False, the stream still runs but no IQ data is written.
        if config.archive:
            from .binary_archive_writer import BinaryArchiveWriter, BinaryArchiveConfig

            archive_config = BinaryArchiveConfig(
                output_dir=config.output_dir / 'raw_buffer',
                channel_name=config.description,
                frequency_hz=config.frequency_hz,
                sample_rate=config.sample_rate,
                station_config=config.station_config,
                compression=config.compression,
                compression_level=config.compression_level,
                archive_dtype=config.archive_dtype,
                scratch_root=(
                    Path(config.hot_buffer_root or '/dev/shm/timestd') / 'raw_buffer'
                    if config.tiered_storage else None),
                file_duration_sec=config.file_duration_sec,
                boundary_on_pulse=getattr(config, 'boundary_on_pulse', False),
            )

            self.archive_writer = BinaryArchiveWriter(archive_config)
            self._wire_archive_pair_provider()
        else:
            self.archive_writer = None
            logger.info(f"{config.description}: archive=False, stream-only (no IQ storage)")

        # Phase 1 ring buffer (additive).  When ring_seconds > 0, the
        # recorder also publishes samples into a SysV shared-memory
        # segment keyed by channel name.  Nothing reads from it until
        # Phase 2 wires metrology workers onto the ring.
        self.ring_buffer = None
        # Ring health: None == OK.  A non-None string is surfaced in the
        # recorder status file so the guard can alarm instead of the metrology
        # consumer silently starving — the hot ring IS the metrology feed since
        # Phase 2, so a ring failure is no longer benign.
        self.ring_error: Optional[str] = None
        if config.ring_seconds > 0:
            try:
                from .ring_buffer import RingBuffer, RingBufferOwnershipError
                self.ring_buffer = RingBuffer.create(
                    channel_name=config.description,
                    sample_rate=config.sample_rate,
                    ring_seconds=config.ring_seconds,
                )
            except RingBufferOwnershipError as exc:
                self.ring_error = f"foreign-owned-shm: {exc}"
                self.ring_buffer = None
                logger.critical(
                    f"{config.description}: HOT RING UNAVAILABLE — {exc} "
                    f"Metrology for this channel will STARVE (stale L1). The "
                    f"recorder's root ExecStartPre `clean-stale-rings` should "
                    f"clear this on restart."
                )
            except Exception as exc:
                self.ring_error = f"create-failed: {exc}"
                self.ring_buffer = None
                logger.critical(
                    f"{config.description}: HOT RING create failed ({exc}); "
                    f"metrology for this channel will starve until resolved."
                )

        # Tap callbacks: additional on_samples consumers (e.g. FSK listener)
        self._tap_callbacks: list = []
        self._tap_lock = threading.Lock()

        # Statistics
        self.samples_received = 0
        self.samples_written = 0
        self.batches_received = 0
        self.last_sample_time: float = 0.0
        self.session_start_time: Optional[float] = None
        self.last_quality: Optional[StreamQuality] = None
        
        logger.info(f"StreamRecorderV2 initialized: {config.description}")
        logger.info(f"  SSRC: {config.ssrc}")
        logger.info(f"  Sample rate: {config.sample_rate} Hz")
        logger.info(f"  Output: {config.output_dir}")
    
    def start(self):
        """Start the stream recorder."""
        with self._lock:
            if self.state != StreamRecorderState.IDLE:
                logger.warning(f"Cannot start in state {self.state}")
                return
            
            self.state = StreamRecorderState.STARTING
            self._running = True
            self._stop_event.clear()
        
        try:
            # BinaryArchiveWriter doesn't need explicit start - it's ready on init
            
            # Create channel and start stream
            self._create_channel()
            
            # Start health monitoring thread
            self._health_monitor_thread = threading.Thread(
                target=self._health_monitor_loop,
                name=f"HealthMonitor-{self.config.description}",
                daemon=True
            )
            self._health_monitor_thread.start()
            logger.info(f"{self.config.description}: Health monitoring started")
            
            # NOTE (2026-03-04): Timing poll thread REMOVED.
            # discover_channels() listens to the GLOBAL status multicast which
            # mixes status from ALL radiod decoders.  Different decoders for the
            # same SSRC have different RTP counter spaces, so the poll frequently
            # returned the wrong rtp_timesnap — corrupting the GPS/RTP mapping
            # and pushing minute boundaries ~4500s into the future.
            # The archive writer is now seeded once from channel_info (per-client,
            # authoritative) in _create_channel(), and re-seeded on radiod restart
            # via the health monitor's _create_channel() call.
            
            self.session_start_time = time.time()
            
            with self._lock:
                self.state = StreamRecorderState.RECORDING
            
            logger.info(f"{self.config.description}: Stream recorder started successfully")
            
        except Exception as e:
            logger.error(f"{self.config.description}: Failed to start: {e}", exc_info=True)
            with self._lock:
                self.state = StreamRecorderState.ERROR
                self._running = False
            raise
    
    def _create_channel(self) -> bool:
        """Create channel and start RadiodStream.
        
        Uses ka9q-python's ensure_channel which handles all SSRC management,
        channel reuse, and verification internally.

        Returns True when a stream runs at the end, False when a stop that
        began meanwhile aborted the create (no stream is left running).
        """
        # A channel this recorder made before: a re-creation (the health
        # monitor, after radiod went silent).
        recreated = self.channel_info is not None
        logger.info(f"{self.config.description}: Requesting channel at {self.config.frequency_hz/1e6:.3f} MHz")
        logger.info(f"  Parameters: preset={self.config.preset}, rate={self.config.sample_rate}, "
                   f"agc={self.config.agc_enable}, gain={self.config.gain}, enc={self.config.encoding}")
        
        # Let ka9q-python handle all channel management
        kwargs = {
            'frequency_hz': float(self.config.frequency_hz),
            'preset': self.config.preset,
            'sample_rate': self.config.sample_rate,
            'agc_enable': self.config.agc_enable,
            'gain': self.config.gain,
            'destination': self.config.destination,
            'encoding': self.config.encoding,
            'timeout': _CHANNEL_VERIFY_TIMEOUT_S,
            'frequency_tolerance': 1.0,
            # Self-destruct timer; CoreRecorderV2 keeps it refreshed.
            'lifetime': RADIOD_LIFETIME_FRAMES,
        }
        
        # Check backend capabilities
        caps = {}
        try:
            if hasattr(self._control, 'get_capabilities'):
                caps = self._control.get_capabilities()
        except Exception as e:
            logger.debug(f"{self.config.description}: get_capabilities failed: {e}")
            
        # Add phase-engine extensions if supported
        if caps.get("backend") == "phase-engine":
            if getattr(self.config, 'reception_mode', None):
                kwargs['reception_mode'] = self.config.reception_mode
            if getattr(self.config, 'target', None):
                kwargs['target'] = self.config.target
            if getattr(self.config, 'null_targets', None):
                kwargs['null_targets'] = self.config.null_targets
            if getattr(self.config, 'combining_method', None):
                kwargs['combining_method'] = self.config.combining_method
                
        self.channel_info = self._control.ensure_channel(**kwargs)
        
        # Update config with SSRC from ka9q-python
        self.config.ssrc = self.channel_info.ssrc

        # Set filter edges if configured (widens passband for FSK etc.)
        self._set_filter_edges(self.channel_info.ssrc)

        # Wire the Offset Judge now that the per-source key exists.
        self._wire_offset_judge()

        # P2: keep this channel's radiod pair observable during steady
        # state (own-stream STATUS listener feeding the 60 s
        # revalidation tick).  Spec §7-scoped; see the method docs.
        self._register_with_status_listener()
        
        logger.info(f"{self.config.description}: Channel ready SSRC {self.channel_info.ssrc:08x} "
                   f"at {self.channel_info.multicast_address}:{getattr(self.channel_info, 'port', 5004)}")
        
        # A stop that began while ensure_channel waited on radiod (the
        # health monitor re-creating a channel) must not get a fresh stream
        # started behind it.
        if not self._running:
            logger.info(f"{self.config.description}: stopping; channel re-created "
                        f"but no stream started")
            return False

        # Create RadiodStream to receive data
        # Stop existing stream if any
        if self.stream:
            try:
                self.stream.stop()
            except Exception as e:
                logger.debug(f"{self.config.description}: Failed to stop previous stream: {e}")

        # ka9q-radio #331: a re-created channel may come back one block off
        # its old line.  Close the chunk in progress under its own mapping,
        # then seed the new pair BEFORE the new stream starts, so no sample
        # on the new line is placed under the old mapping.
        if recreated and self.archive_writer is not None:
            try:
                self.archive_writer.break_line("channel re-created")
            except Exception as e:
                logger.warning(f"{self.config.description}: line break failed: {e}")
        self._seed_timing_from_channel_info()

        samples_per_packet = 200  # Average timestamp delta per packet
        
        new_stream = RadiodStream(
            channel=self.channel_info,
            on_samples=self._handle_samples,
            samples_per_packet=samples_per_packet,
            resequence_buffer_size=128
        )
        with self._stream_lock:
            self.stream = new_stream
        new_stream.start()

        # Re-check AFTER publishing the stream.  begin_stop clears _running
        # before it swaps self.stream out under _stream_lock, so either it
        # sees new_stream and stops it, or we see _running False here and
        # take the stream back ourselves -- never neither.
        if not self._running:
            with self._stream_lock:
                mine = self.stream is new_stream
                if mine:
                    self.stream = None
            if mine:
                try:
                    new_stream.stop()
                except Exception as e:
                    logger.debug(f"{self.config.description}: stop of aborted stream: {e}")
            logger.info(f"{self.config.description}: stop began during channel "
                        f"re-create; the new stream was stopped")
            return False

        self._last_sample_time = time.time()  # Reset silence timer
        logger.info(f"{self.config.description}: RadiodStream started")

        # Report-only, off this thread (the health monitor holds _lock).
        threading.Thread(target=self._measure_line_after_settle,
                         args=(recreated,), daemon=True,
                         name=f"Line-{self.config.description}").start()
        return True

    #: Status polls per line reading; radiod's anchor pair is not atomic, so
    #: the line most replies agree on wins.
    LINE_POLLS = 3
    #: Wait before reading a new channel's line: its first block sets it.
    LINE_SETTLE_S = 1.0

    def _measure_line_after_settle(self, recreated: bool) -> None:
        time.sleep(self.LINE_SETTLE_S)
        if self._running:
            self._measure_line(recreated)

    def _measure_line(self, recreated: bool) -> None:
        """Read this channel's line from radiod's anchor pair and, at a
        re-creation, report how far radiod moved it (ka9q-radio #331).

        Measures and reports only.  ``BinaryArchiveWriter.break_line`` keeps
        the archive's labels right whatever the move.  A label-plane anchor
        (T6/T3, anchor closure on) fixed in RTP is not moved: the report
        names it when one is in force.  Never raises.
        """
        try:
            ssrc = int(self.config.ssrc or 0)
            poll = getattr(self._control, 'poll_status', None)
            if not ssrc or poll is None:
                return
            lines = []
            for _ in range(self.LINE_POLLS):
                try:
                    line = line_from_status(poll(ssrc, timeout=0.5))
                except Exception:  # noqa: BLE001 -- a lost reply is no line
                    line = None
                if line is not None:
                    lines.append(line)
            if not lines:
                return
            line = max(lines, key=lines.count)
            prev, self._line = self._line, line
            if not recreated or prev is None:
                return
            mv = move_samples(prev, line)
            self.last_line_move_samples = (
                None if mv is None else
                int(mv) if mv.denominator == 1 else float(mv))
            desc = self.config.description
            if mv is None:
                logger.info(f"{desc}: channel re-created in another radiod run "
                            f"(input epoch {prev.epoch} -> {line.epoch})")
                return
            if mv == 0:
                logger.info(f"{desc}: channel re-created on its old line")
                return
            self.line_moves += 1
            blocks = mv / line.block_out
            btxt = (f"{int(blocks):+d}" if blocks.denominator == 1
                    else f"{float(blocks):+.3f}")
            ms = float(mv) / float(self.config.sample_rate) * 1e3
            anchor = ""
            try:
                if self._label_anchor_state() is not None:
                    anchor = ("; a label-plane anchor in force still carries "
                              "the old line")
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                f"{desc}: re-created channel came back {btxt} block "
                f"({ms:+.1f} ms, {float(mv):+g} samples) off its old line in "
                f"the same radiod run (ka9q-radio #331); the archive's line "
                f"break keeps its labels right{anchor}")
        except Exception as exc:  # noqa: BLE001 -- report only
            logger.debug(f"{self.config.description}: line reading failed: {exc}")

    def register_with(self, multi):
        """Register this channel on a shared ``MultiStream`` instead of opening a per-channel ``RadiodStream``.

        Performs ``ensure_channel()`` with the same kwargs as
        :meth:`_create_channel` (so phase-engine extensions and
        filter-edge commands behave identically), seeds the archive
        writer + ring buffer with GPS/RTP timing from the returned
        ``ChannelInfo``, and registers ``self._handle_samples`` as the
        per-SSRC callback on the parent ``MultiStream``. The parent
        owns the receive socket; this recorder remains responsible for
        archive writing, ring-buffer hot data, and its own health
        monitor.

        ``MultiStream.add_channel`` re-runs ``ensure_channel`` internally —
        idempotent for a SSRC we just provisioned, so the second call
        is a cheap status probe and does not disturb the channel's
        phase-engine state.

        This method is the ``CoreRecorderV2``-driven entry point for
        the shared-socket architecture. The legacy :meth:`start` /
        :meth:`_create_channel` path remains in place so the change
        can be rolled back via configuration without code edits.
        """
        logger.info(
            f"{self.config.description}: Requesting channel at "
            f"{self.config.frequency_hz/1e6:.3f} MHz (shared MultiStream mode)"
        )
        logger.info(
            f"  Parameters: preset={self.config.preset}, "
            f"rate={self.config.sample_rate}, agc={self.config.agc_enable}, "
            f"gain={self.config.gain}, enc={self.config.encoding}"
        )

        kwargs = {
            'frequency_hz': float(self.config.frequency_hz),
            'preset': self.config.preset,
            'sample_rate': self.config.sample_rate,
            'agc_enable': self.config.agc_enable,
            'gain': self.config.gain,
            'destination': self.config.destination,
            'encoding': self.config.encoding,
            'timeout': _CHANNEL_VERIFY_TIMEOUT_S,
            'frequency_tolerance': 1.0,
            # Self-destruct timer; CoreRecorderV2 keeps it refreshed.
            'lifetime': RADIOD_LIFETIME_FRAMES,
        }

        caps = {}
        try:
            if hasattr(self._control, 'get_capabilities'):
                caps = self._control.get_capabilities()
        except Exception as e:
            logger.debug(f"{self.config.description}: get_capabilities failed: {e}")

        if caps.get("backend") == "phase-engine":
            if getattr(self.config, 'reception_mode', None):
                kwargs['reception_mode'] = self.config.reception_mode
            if getattr(self.config, 'target', None):
                kwargs['target'] = self.config.target
            if getattr(self.config, 'null_targets', None):
                kwargs['null_targets'] = self.config.null_targets
            if getattr(self.config, 'combining_method', None):
                kwargs['combining_method'] = self.config.combining_method

        self.channel_info = self._control.ensure_channel(**kwargs)
        self.config.ssrc = self.channel_info.ssrc
        self._set_filter_edges(self.channel_info.ssrc)

        # Wire the Offset Judge now that the per-source key exists.
        self._wire_offset_judge()

        # P2: keep this channel's radiod pair observable during steady
        # state (own-stream STATUS listener feeding the 60 s
        # revalidation tick).  Spec §7-scoped; see the method docs.
        self._register_with_status_listener()

        logger.info(
            f"{self.config.description}: Channel ready SSRC "
            f"{self.channel_info.ssrc:08x} at "
            f"{self.channel_info.multicast_address}:"
            f"{getattr(self.channel_info, 'port', 5004)}"
        )

        # Register on the shared MultiStream — its on_samples is wired here,
        # the parent owns the socket and the receive thread.  We forward the
        # operator-supplied on_stream_dropped/on_stream_restored callbacks
        # through to MultiStream's per-slot drop detector
        # (ka9q.MultiStream._handle_drop/_attempt_restore), which replaces
        # this recorder's own _health_monitor_loop in shared mode.  The
        # legacy per-channel health monitor's job (silence detection +
        # ensure_channel recovery on radiod restart) is now done centrally
        # by MultiStream against the shared socket — so register_with does
        # NOT spawn _health_monitor_thread and stop() tolerates it being
        # None.
        multi.add_channel(
            frequency_hz=float(self.config.frequency_hz),
            preset=self.config.preset,
            sample_rate=self.config.sample_rate,
            encoding=self.config.encoding,
            agc_enable=self.config.agc_enable,
            gain=self.config.gain,
            on_samples=self._handle_samples,
            on_stream_dropped=self._on_stream_dropped,
            on_stream_restored=self._on_stream_restored,
            # Self-destruct timer; CoreRecorderV2 keeps it refreshed.
            lifetime=RADIOD_LIFETIME_FRAMES,
        )
        self._parent_multi = multi
        self._last_sample_time = time.time()
        # Transition to RECORDING so _handle_samples accepts the first
        # batch the parent MultiStream will deliver — start() does this
        # for the legacy path; register_with is the analogue for shared
        # mode.  session_start_time is also set here so disk-budget /
        # uptime accounting is sane.
        self.session_start_time = time.time()
        with self._lock:
            self.state = StreamRecorderState.RECORDING
        logger.info(
            f"{self.config.description}: Registered on shared MultiStream"
        )

        self._seed_timing_from_channel_info()

    def _wire_offset_judge(self) -> None:
        """Bind the Offset Judge to this channel's (status_stream, ssrc).

        Called from _create_channel() / register_with() once
        ensure_channel() has produced the SSRC — the judge's per-source
        key (spec §7) cannot exist earlier.  Safe to re-run on channel
        recreation (radiod restart): the key is stable, and the writer's
        set_offset_judge re-registers the current pair with the judge.
        """
        if self._offset_judge is None or not self.config.ssrc:
            return
        self._judge_source_key = (
            str(self._judge_status_stream or ''),
            int(self.config.ssrc),
        )
        if self.archive_writer is not None:
            try:
                self.archive_writer.set_offset_judge(
                    self._offset_judge, self._judge_source_key
                )
                # Task 14b: re-push the label-plane provider too — a
                # recreated archive writer (radiod restart) would
                # otherwise silently fall back to the judged pair while
                # the ring stayed on the anchor (audit G6).
                provider = getattr(self, '_label_anchor_provider', None)
                if provider is not None:
                    self.archive_writer.set_label_anchor_provider(provider)
            except Exception as exc:
                logger.warning(
                    f"{self.config.description}: offset-judge wiring failed "
                    f"(recording continues uncorrected): {exc}"
                )

    def wire_time_map(self, context_fn, snapshot_fn, a_level_config: str = "A0") -> None:
        """Give the archive writer a TimeMap provider (TIMING_PROVENANCE_MODEL §3.1).
        Best-effort: a wiring failure leaves the legacy timing block in place."""
        if self.archive_writer is None:
            return
        try:
            from dataclasses import replace
            from hf_timestd.core.time_map_producer import TimeMapInputs, TimeMapProducer
            producer = TimeMapProducer(snapshot_fn=snapshot_fn, a_level_config=a_level_config)
            channel = self.config.description

            def provider(inputs: TimeMapInputs):
                ctx = context_fn(channel) or {}
                return producer.build(replace(
                    inputs,
                    anchor_rtp=ctx.get('anchor_rtp'), anchor_utc_ns=ctx.get('anchor_utc_ns'),
                    anchor_sigma_ns=ctx.get('anchor_sigma_ns'),
                    lock_credible=bool(ctx.get('lock_credible', False))))

            ctx0 = context_fn(channel) or {}
            self.archive_writer.set_time_map_provider(
                provider, counter_space=ctx0.get('counter_space') or channel)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"{self.config.description}: time map wiring failed "
                           f"(legacy timing block stays): {exc}")

    # ── status-pair receipt (course-check G1, 2026-12-15) ─────────────
    #
    # The Offset Judge reads radiod's clock forward from the moment the
    # counter stood at a pair's rtp_timesnap, so every registration says
    # how old its pair is.  ka9q-python records no receipt time; the
    # recorder stamps one: on assignment of ``channel_info`` (ensure_channel
    # has just returned it, or a stream restore just delivered it), and
    # from the STATUS listener's per-SSRC callback on every in-place
    # refresh.

    @property
    def channel_info(self) -> Optional[ChannelInfo]:
        return self.__dict__.get('_channel_info')

    @channel_info.setter
    def channel_info(self, ci: Optional[ChannelInfo]) -> None:
        self.__dict__['_channel_info'] = ci
        if ci is not None:
            self._receipts().note(ci)

    def _receipts(self) -> PairReceipts:
        receipts = self.__dict__.get('_pair_receipts')
        if receipts is None:
            receipts = self.__dict__['_pair_receipts'] = PairReceipts()
        return receipts

    def _note_status_pair(self, ci) -> None:
        """STATUS-listener callback: the listener has just refreshed
        ``ci``'s pair in place; stamp its receipt.  Never raises."""
        try:
            if ci is self.channel_info:
                self._receipts().note(ci)
        except Exception:  # noqa: BLE001 - runs on the listener thread
            pass

    #: Seconds between repeats of the stale/unknown-pair log line.
    STALE_PAIR_LOG_INTERVAL_S = 600.0

    def _status_pair(self) -> Optional[tuple]:
        """radiod's current pair and its age, as ``(gps_time_ns,
        rtp_timesnap, age_s)``, or None.

        None when there is no pair, when its receipt is unknown (the
        listener changed it in place before its callback ran, or no
        callback is wired), or when it is older than
        MAX_STATUS_PAIR_AGE_S: radiod let a keepalive go unanswered.  The
        judge then keeps the pair it holds, which it measures every tick.
        """
        pair = read_anchor_pair(self.channel_info)
        if pair is None:
            return None
        age = self._receipts().age_s(pair)
        if age is not None and age <= MAX_STATUS_PAIR_AGE_S:
            return pair[0], pair[1], age
        now = time.monotonic()
        last = getattr(self, '_stale_pair_last_log', None)
        if last is None or now - last >= self.STALE_PAIR_LOG_INTERVAL_S:
            self._stale_pair_last_log = now
            why = ("no receipt on record" if age is None
                   else f"received {age:.1f}s ago, beyond "
                        f"{MAX_STATUS_PAIR_AGE_S:.0f}s")
            logger.warning(
                f"{self.config.description}: radiod pair "
                f"(gps_time={pair[0]}, rtp_timesnap={pair[1]}) not used: "
                f"{why}"
            )
        return None

    def _seed_timing_from_channel_info(self) -> None:
        """Seed the archive writer (or, archive=False, the judge) and the
        ring with radiod's pair from the channel's own ChannelInfo.

        ensure_channel() returns timing from our dedicated multicast
        group -- not the global status multicast, which mixes status
        packets from ALL decoders and can return the wrong rtp_timesnap
        for our SSRC.  Shared by _create_channel() and register_with().
        """
        fresh = self._status_pair()
        if fresh is None:
            logger.warning(
                f"{self.config.description}: channel_info offers no usable "
                f"timing pair -- pair={read_anchor_pair(self.channel_info)}"
            )
            return
        gps_time, rtp_snap, age_s = fresh
        if self.archive_writer is not None:
            # The writer relays the pair to the Offset Judge at this
            # anchor-adoption point (see BinaryArchiveWriter.add_timing_snapshot).
            self.archive_writer.add_timing_snapshot(
                gps_time_ns=gps_time, rtp_timesnap=rtp_snap,
                pair_age_s=age_s,
            )
        elif self._offset_judge is not None and self._judge_source_key:
            # archive=False channels have no writer to relay the pair;
            # register directly so the judge still tracks this source.
            try:
                self._offset_judge.register_radiod_pair(
                    self._judge_source_key, gps_time, rtp_snap,
                    self.config.sample_rate, pair_age_s=age_s,
                )
            except Exception as exc:
                logger.debug(
                    f"{self.config.description}: judge pair "
                    f"registration failed: {exc}"
                )
        # Ring anchor follows the same judged/corrected mapping the
        # writer uses (P2 item 4 -- audit G6: archive and ring must
        # not silently diverge).
        self._update_ring_anchor(gps_time, rtp_snap)
        logger.info(
            f"{self.config.description}: Seeded timing from channel_info — "
            f"GPS_TIME={gps_time}, RTP_TIMESNAP={rtp_snap}, "
            f"received {age_s:.2f}s before"
        )

    def _register_with_status_listener(self) -> None:
        """Wire this channel into ka9q-python's continuous STATUS listener.

        The listener is bound to THIS client's own radiod status stream
        (RadiodControl's status group) and updates only the registered
        SSRC's ChannelInfo — the spec §7 scoping (per status-stream,
        per-SSRC; never ``discover_channels()`` on a mixed multicast,
        which was the March 2026 ``2d54c9c`` corruption vector).  With
        the listener wired, ``channel_info.gps_time``/``rtp_timesnap``
        refresh in place per radiod STATUS broadcast, and the P2
        revalidation tick (:meth:`revalidate_radiod_pair`) re-observes
        radiod's current claim from those fields.

        Silent no-op on old ka9q-python (<3.16) — revalidation then
        degrades to re-reading the creation-time snapshot (harmless:
        it dedupes), and discontinuity recovery falls back to the
        health monitor's silence-triggered channel recreation.
        Safe to re-run on channel recreation: the new ChannelInfo
        object must be (re-)registered so the listener mutates the
        currently-used reference.
        """
        ci = self.channel_info
        if ci is None or not getattr(ci, 'ssrc', 0) or self._control is None:
            return
        start_fn = getattr(self._control, 'start_status_listener', None)
        if start_fn is None:
            if not getattr(self, '_listener_absent_logged', False):
                logger.info(
                    f"{self.config.description}: ka9q-python STATUS listener "
                    f"unavailable (<3.16) — radiod-pair revalidation limited "
                    f"to the creation-time snapshot"
                )
                self._listener_absent_logged = True
            return
        try:
            listener = start_fn()
            listener.register_channel(ci)
            self._wire_receipt_callback(listener, int(ci.ssrc))
            logger.info(
                f"{self.config.description}: SSRC "
                f"{getattr(ci, 'ssrc', 0):08x} wired to own-stream STATUS "
                f"listener (gps_time/rtp_timesnap refresh per broadcast)"
            )
        except Exception as exc:
            logger.warning(
                f"{self.config.description}: STATUS-listener wiring failed "
                f"(revalidation degraded to creation-time snapshot): {exc}"
            )

    def _wire_receipt_callback(self, listener, ssrc: int) -> None:
        """Have the listener stamp each in-place pair refresh, once per
        SSRC (a re-created channel re-runs the wiring)."""
        wired = getattr(self, '_receipt_cb_wired', None)
        if wired is not None and wired[0] is listener and wired[1] == ssrc:
            return
        add = getattr(listener, 'add_callback', None)
        if add is None:
            logger.warning(
                f"{self.config.description}: STATUS listener has no "
                f"add_callback; refreshed pairs carry no receipt time and "
                f"the judge keeps the seeded pair"
            )
            return
        if wired is not None:
            remove = getattr(wired[0], 'remove_callback', None)
            if remove is not None:
                try:
                    remove(wired[1], self._note_status_pair)
                except Exception:  # noqa: BLE001
                    pass
        add(ssrc, self._note_status_pair)
        self._receipt_cb_wired = (listener, ssrc)

    # Ring re-anchor hysteresis: the ring's anchor is refreshed when the
    # judge's correction has moved at least this far since the last ring
    # write.  Keeps steady-state epoch bumps rare (each bump risks one
    # reader-retry if it lands mid-copy) while bounding ring-vs-writer
    # label divergence to ~this threshold + one revalidation tick.
    RING_REANCHOR_MIN_DELTA_NS = 5_000_000.0  # 5 ms

    def _current_judge_offset_ns(self, rtp_snap: int) -> float:
        """The judge's current label correction for this source (0 when
        no judge / no verdict — the raw-radiod pre-judge behavior)."""
        if self._offset_judge is None or not self._judge_source_key:
            return 0.0
        try:
            v = self._offset_judge.offset_for(self._judge_source_key, rtp_snap)
        except Exception:  # noqa: BLE001 — judge trouble never disturbs the ring
            return 0.0
        return float(v.offset_ns) if v is not None else 0.0

    def set_label_anchor_provider(self, provider) -> None:
        """Install the label-plane anchor provider (spec §11, 2026-09-07).

        ``provider() -> Optional[LabelAnchor]``.  While it answers with an
        anchor in THIS channel's counter domain, that anchor — not
        radiod's host-stamped pair — registers the ring.  Silence
        restores the pre-amendment behaviour exactly.

        Task 14: the SAME provider feeds authority.json §18 (through the
        judge) and the archive writer's sidecar, so all three surfaces
        label from one object and cannot drift apart (audit G6).
        """
        self._label_anchor_provider = provider
        # Task 14b: the archive writer labels from the SAME object, so
        # sidecar-resolved and ring-resolved UTC cannot diverge
        # (audit G6).  Best-effort: a wiring failure leaves the writer on
        # the judged pair, which is the pre-task-14 behaviour.
        if self.archive_writer is not None:
            try:
                self.archive_writer.set_label_anchor_provider(provider)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"{self.config.description}: sidecar label-anchor "
                    f"wiring failed (sidecar keeps the judged pair): {exc}"
                )

    def _label_anchor_state(self):
        """The label-plane anchor for this channel, or None.

        Refuses an anchor stamped in another counter domain: ``rtp_ref``
        and this channel's RTP counter are only the same ruler at the
        same configured rate AND when the anchor names this very channel
        (each radiod channel starts its own counter).
        """
        provider = getattr(self, '_label_anchor_provider', None)
        if provider is None:
            return None
        try:
            state = provider()
        except Exception as exc:  # noqa: BLE001 — never disturb the ring
            logger.debug(
                f"{self.config.description}: label-anchor provider "
                f"failed: {exc}"
            )
            return None
        if state is None:
            return None
        if not state.matches_rate(self.config.sample_rate):
            return None
        # Same rate is not same counter: each radiod channel starts its own.
        if not state.matches_domain(self.config.description):
            return None
        return state

    def _anchor_ring_from_label_plane(self, label) -> bool:
        """Write the label plane itself into the ring's anchor pair.

        The ring's (gps_time_ns, rtp_timesnap) is resolved by readers as
        ``gps→utc(gps_time_ns) + (rtp − rtp_timesnap)/fs``, which is the
        NativeAnchor projection under another name.  So the anchor needs
        no correction folded into it and no host comparison to produce:
        the pair IS ``(utc_ref, rtp_ref)`` after the GPS-epoch change of
        variable, and ring-resolved UTC(rtp) is the registration's own
        UTC(rtp) exactly (spec §11: "the verified, marker-corroborated
        registration is therefore the anchor on a T6-less station, and
        every consumer reads it").
        """
        from .buffer_timing import unix_ns_to_gps_time_ns
        anchor = label.anchor
        gps_time_ns = unix_ns_to_gps_time_ns(int(anchor.anchor_utc_ns))
        rtp_timesnap = int(anchor.anchor_rtp) & 0xFFFFFFFF
        try:
            self.ring_buffer.update_anchor(
                gps_time_ns=gps_time_ns, rtp_timesnap=rtp_timesnap,
            )
        except Exception as exc:
            logger.error(
                f"{self.config.description}: ring update_anchor failed: {exc}"
            )
            return False
        self._ring_label_anchor = label
        logger.info(
            f"{self.config.description}: ring anchored on the "
            f"{label.tier} label plane "
            f"(rtp_ref={rtp_timesnap}, "
            f"utc_ref={anchor.anchor_utc_ns / 1e9:.6f}, "
            f"sigma={label.sigma_ns / 1e6:.3f} ms, epoch={label.epoch_id})"
        )
        return True

    def _update_ring_anchor(self, gps_time_ns: int, rtp_timesnap: int) -> None:
        """Anchor the ring with the JUDGED mapping (P2 item 4, audit G6).

        The ring stores a (gps_time_ns, rtp_timesnap) pair that readers
        (metrology) resolve exactly like the writer's sidecar mapping —
        but the ring format has no per-chunk "timing" block, so the
        judge's correction is folded into the pair itself:

            ring_gps_time_ns = radiod_gps_time_ns + offset_ns

        which makes ring-resolved UTC == writer's corrected labels.
        Called at every radiod pair adoption (seed + revalidation) and
        re-invoked by the revalidation tick when the judge's offset has
        moved beyond RING_REANCHOR_MIN_DELTA_NS.  Judge absent ⇒ raw
        pair, byte-identical to the pre-judge ring.

        Spec §11 (2026-09-07) puts a label-plane anchor ahead of all of
        that when one is in force: the registration is the anchor
        directly, and radiod's pair is not consulted at all.  The raw
        pair is still recorded in ``_ring_anchor_state`` so a withdrawn
        registration falls straight back to the judged mapping.
        """
        if self.ring_buffer is None:
            return
        # radiod's own pair, before any judge offset or label-plane anchor:
        # the T3 registration reads this beside the judged one.
        try:
            self.ring_buffer.update_raw_pair(int(gps_time_ns), int(rtp_timesnap))
        except Exception as exc:
            logger.error(
                f"{self.config.description}: ring update_raw_pair failed: {exc}"
            )
        label = self._label_anchor_state()
        if label is not None:
            # Keep the raw pair for the fallback path, then let the
            # registration — not the host-stamped pair — register the ring.
            self._ring_anchor_state = (
                int(gps_time_ns), int(rtp_timesnap), 0.0
            )
            if self._anchor_ring_from_label_plane(label):
                return
        offset_ns = self._current_judge_offset_ns(int(rtp_timesnap))
        try:
            self.ring_buffer.update_anchor(
                gps_time_ns=int(gps_time_ns + round(offset_ns)),
                rtp_timesnap=int(rtp_timesnap),
            )
            self._ring_anchor_state = (
                int(gps_time_ns), int(rtp_timesnap), float(offset_ns)
            )
            self._ring_label_anchor = None
            if offset_ns:
                logger.info(
                    f"{self.config.description}: ring anchor updated with "
                    f"judged correction {offset_ns / 1e9:+.6f}s "
                    f"(rtp_timesnap={int(rtp_timesnap)})"
                )
        except Exception as exc:
            logger.error(
                f"{self.config.description}: ring update_anchor failed: {exc}"
            )

    def publish_counter_map(self, cmap) -> None:
        """Publish this channel's CounterMap (None clears it) into the ring.

        Never raises: a failed write must not stop the recorder loop.
        The map is also kept for the pair-step arbiter's T6 prediction.
        """
        self._counter_map = cmap
        if self.ring_buffer is None:
            return
        try:
            self.ring_buffer.update_counter_map(cmap)
        except Exception as exc:
            logger.error(
                f"{self.config.description}: ring update_counter_map failed: {exc}"
            )

    def _reanchor_ring_if_offset_drifted(self) -> None:
        """Re-anchor the ring when the judge's correction has moved.

        The writer picks up a fresh verdict at every chunk start; the
        ring's anchor is a one-shot value, so without this the two
        paths diverge by however far the offset walks (audit G6).  Runs
        on the revalidation tick; the RING_REANCHOR_MIN_DELTA_NS
        hysteresis keeps healthy steady state (offset flat) write-free.

        Spec §11 (2026-09-07): while a label-plane anchor is in force the
        quantity being tracked is the REGISTRATION's own movement, not
        the judge's correction — the registration re-fuses every minute
        and the ring must follow it within one revalidation tick.
        """
        if self.ring_buffer is None:
            return
        if self._reanchor_ring_from_label_plane():
            return
        if self._ring_anchor_state is None:
            return
        gps_time_ns, rtp_timesnap, applied_ns = self._ring_anchor_state
        current_ns = self._current_judge_offset_ns(rtp_timesnap)
        if abs(current_ns - applied_ns) > self.RING_REANCHOR_MIN_DELTA_NS:
            self._update_ring_anchor(gps_time_ns, rtp_timesnap)

    def _reanchor_ring_from_label_plane(self) -> bool:
        """Track the label-plane anchor; True when it owns this decision.

        Three ways the registration moves, and all three re-register:

        * a NEW counter epoch — ``rtp_ref`` names a different counter, so
          comparing the two planes would be arithmetic across two rulers
          and the epoch alone decides;
        * a changed sample rate — likewise a different ruler;
        * a plane shift beyond RING_REANCHOR_MIN_DELTA_NS, measured by
          projecting the NEW anchor to the APPLIED anchor's own RTP and
          differencing two UTC labels for one sample.  Pure counter
          arithmetic; no clock of any kind enters.

        Returns False when no label anchor is in force, so the caller
        falls through to the judged-pair path — and re-registers from the
        raw pair first when a label anchor has just been WITHDRAWN.
        """
        label = self._label_anchor_state()
        applied = getattr(self, '_ring_label_anchor', None)
        if label is None:
            if applied is None:
                return False
            # Withdrawn (BOOTSTRAP / CONFLICT / stale / T6 authoritative):
            # hand the ring back to the judged pair rather than freeze on
            # a plane nobody is maintaining any more.
            self._ring_label_anchor = None
            state = getattr(self, '_ring_anchor_state', None)
            if state is not None:
                logger.warning(
                    f"{self.config.description}: label-plane anchor "
                    f"withdrawn — ring returns to radiod's pair with the "
                    f"judge's correction"
                )
                self._update_ring_anchor(state[0], state[1])
            return True
        if applied is None:
            self._anchor_ring_from_label_plane(label)
            return True
        applied_anchor = applied.anchor
        if (label.epoch_id != applied.epoch_id
                or label.sample_rate_hz != applied.sample_rate_hz):
            self._anchor_ring_from_label_plane(label)
            return True
        shift_ns = (
            label.utc_ns_at(applied_anchor.anchor_rtp)
            - int(applied_anchor.anchor_utc_ns)
        )
        if abs(shift_ns) > self.RING_REANCHOR_MIN_DELTA_NS:
            logger.info(
                f"{self.config.description}: {label.tier} plane moved "
                f"{shift_ns / 1e9:+.6f}s — re-registering the ring"
            )
            self._anchor_ring_from_label_plane(label)
        return True

    # A re-observed radiod pair that disagrees with the adopted mapping
    # by more than this is a genuine discontinuity (restart/re-snap) and
    # is adopted; below it, the disagreement is radiod status jitter /
    # host-clock slew and the steel-ruler mapping is left alone (the
    # judge measures + corrects the residual against its benches on its
    # own 10 s tick).  0.75 s matches the fleet re-anchor threshold and
    # the judge's pair_step_threshold_s.
    REVALIDATE_ADOPT_THRESHOLD_S = STEADY_LIMIT_S
    # How long a mapping replaced by a pair step stays restorable: a fresh
    # pair that lands back on it within this window marks the step as a
    # torn read, and the old mapping returns exactly.
    ROUND_TRIP_WINDOW_S = 600
    # The PAIR STEP HELD warning fires at most once per this many seconds
    # per channel (monotonic clock), like the torn-read probe.
    HELD_LOG_INTERVAL_S = 300.0

    def set_t6_reference_provider(
            self, provider: Callable[[], Optional[T6Reference]]) -> None:
        """Install the T6 reference provider for pair-step arbitration.

        ``provider()`` answers T6's native anchor and counter map while
        the T6 authority holds AUTHORITATIVE, else None.  While it
        answers, the GPSDO decides whether a disagreeing pair is adopted.
        """
        self._t6_reference_provider = provider

    def _t6_reference(self) -> Optional[T6Reference]:
        provider = getattr(self, '_t6_reference_provider', None)
        if provider is None:
            return None
        try:
            return provider()
        except Exception as exc:  # noqa: BLE001 — never disturb recording
            logger.debug(
                f"{self.config.description}: T6 reference provider "
                f"failed: {exc}"
            )
            return None

    def _arbiter(self) -> PairStepArbiter:
        # getattr: unit tests build recorders without __init__.
        arbiter = getattr(self, '_pair_arbiter', None)
        if arbiter is None:
            arbiter = PairStepArbiter(self.config.sample_rate)
            self._pair_arbiter = arbiter
        return arbiter

    @staticmethod
    def _utc_minus_gps_s() -> int:
        """UTC minus radiod's GPS timescale, in whole seconds."""
        from .leap_second import get_current_gps_leap_seconds
        return 315964800 - get_current_gps_leap_seconds()

    @classmethod
    def _gps_ns_to_utc_s(cls, gps_time_ns: int) -> float:
        """radiod GPS_TIME (ns, GPS epoch) to UTC seconds, the conversion
        ``BinaryArchiveWriter.evaluate_pair`` uses."""
        return int(gps_time_ns) / 1_000_000_000 + cls._utc_minus_gps_s()

    def _valid_t6_utc_s(self, gps_time: int, rtp_snap: int) -> Optional[float]:
        """The GPSDO's UTC for channel sample ``rtp_snap``, or None unless
        every input belongs to radiod's current run.

        Right after a radiod restart the channel map, the T6 map and the
        T6 anchor can each still describe the old run (core refreshes the
        maps after the revalidation tick; T6 re-locks later still).  A
        prediction from old-run inputs equals the old mapping and would
        refuse the genuine step on every tick (final review C1).  So:

        * the channel map must fit radiod's fresh pair
          (``map_fits_raw_pair``, 2 s allowance: a torn ±1 s pair still
          fits, so the torn-read refusal keeps working);
        * T6's anchor must fit T6's map (``t6_anchor_in_map_run``);
        * ``t6_predicted_utc_s`` checks the two maps name one run.
        """
        cmap = getattr(self, '_counter_map', None)
        if not map_fits_raw_pair(cmap, gps_time, rtp_snap):
            return None
        ref = self._t6_reference()
        if ref is None or not t6_anchor_in_map_run(ref, self._utc_minus_gps_s()):
            return None
        # Both sides UTC: NativeAnchor.anchor_utc_ns is UTC.
        return t6_predicted_utc_s(rtp_snap, cmap, ref)

    def _adopt_pair_step(self, gps_time: int, rtp_snap: int, how: str,
                         *, pair_age_s: float) -> None:
        """Adopt an arbitrated pair step, keeping the mapping it replaces.

        ``how`` names the evidence: ``t6`` (the GPSDO confirmed it) or
        ``persistent`` (two checks saw the same counter offset).
        ``pair_age_s``: seconds since the pair reached this host.
        """
        writer = self.archive_writer
        self._prev_mapping = (
            writer.current_mapping(),
            getattr(self, '_ring_anchor_state', None),
            time.monotonic(),
        )
        logger.warning(
            f"{self.config.description}: PAIR STEP ADOPTED ({how}): "
            f"radiod's pair (gps_time={int(gps_time)}, "
            f"rtp_timesnap={int(rtp_snap)}) replaces the mapping "
            f"{self._prev_mapping[0]}"
        )
        # add_timing_snapshot flushes the in-progress chunk and relays the
        # new pair to the judge (segment fracture).
        writer.add_timing_snapshot(gps_time_ns=gps_time, rtp_timesnap=rtp_snap,
                                   pair_age_s=pair_age_s)
        self._update_ring_anchor(gps_time, rtp_snap)

    def _restore_on_round_trip(self, gps_time: int, rtp_snap: int,
                               diff: float) -> bool:
        """Put back the mapping a recent pair step replaced, when the
        fresh pair disagrees with the current mapping but agrees with the
        saved one.  True when it restored."""
        prev = getattr(self, '_prev_mapping', None)
        if prev is None or abs(diff) <= STEADY_LIMIT_S:
            return False
        saved_pair, saved_ring, saved_at = prev
        if time.monotonic() - saved_at > self.ROUND_TRIP_WINDOW_S:
            self._prev_mapping = None
            return False
        if saved_pair is None:
            return False
        back = pair_disagreement_s(gps_time, rtp_snap, saved_pair[0],
                                   saved_pair[1], self.config.sample_rate)
        if abs(back) > STEADY_LIMIT_S:
            return False
        # Where the GPSDO can speak, it must vouch for the saved mapping:
        # a torn read that lands back on a mapping T6 contradicts proves
        # nothing about that mapping.
        t6_utc_s = self._valid_t6_utc_s(gps_time, rtp_snap)
        if t6_utc_s is not None:
            saved_utc_s = self._gps_ns_to_utc_s(gps_time) - back
            if abs(saved_utc_s - t6_utc_s) > T6_AGREE_S:
                logger.warning(
                    f"{self.config.description}: ANCHOR ROUND TRIP NOT "
                    f"RESTORED: the fresh pair lands {back:+.3f}s from the "
                    f"mapping a step replaced, but the GPSDO puts that "
                    f"mapping {saved_utc_s - t6_utc_s:+.3f}s off; keeping "
                    f"the current mapping"
                )
                return False

        self.archive_writer.restore_timing_mapping(*saved_pair)
        if self.ring_buffer is not None:
            if saved_ring is not None:
                self._restore_ring_anchor(saved_ring)
            else:
                # No ring state was saved (the ring had never been
                # anchored); re-anchor it on the restored mapping so it
                # does not stay on the stepped one.
                self._update_ring_anchor(*saved_pair)
        from datetime import datetime, timezone
        saved_iso = datetime.fromtimestamp(
            self._gps_ns_to_utc_s(saved_pair[0]), tz=timezone.utc
        ).isoformat()
        logger.error(
            f"{self.config.description}: ANCHOR ROUND TRIP: restored the "
            f"mapping in force before {saved_iso} (fresh pair "
            f"{diff:+.3f}s from the stepped mapping, {back:+.3f}s from "
            f"the restored one) — the step was a torn read"
        )
        self._prev_mapping = None
        self._arbiter().reset()
        return True

    def _restore_ring_anchor(self, saved_ring: tuple) -> None:
        """Re-write the ring anchor saved before a pair step, offset and
        all, with no fresh judge offset folded in.  A label-plane anchor in
        force still owns the ring."""
        gps_time_ns, rtp_timesnap, offset_ns = saved_ring
        self._ring_anchor_state = saved_ring
        try:
            self.ring_buffer.update_raw_pair(int(gps_time_ns), int(rtp_timesnap))
        except Exception as exc:
            logger.error(
                f"{self.config.description}: ring update_raw_pair failed: {exc}"
            )
        label = self._label_anchor_state()
        if label is not None and self._anchor_ring_from_label_plane(label):
            return
        try:
            self.ring_buffer.update_anchor(
                gps_time_ns=int(gps_time_ns + round(offset_ns)),
                rtp_timesnap=int(rtp_timesnap),
            )
            self._ring_label_anchor = None
        except Exception as exc:
            logger.error(
                f"{self.config.description}: ring update_anchor failed: {exc}"
            )

    def revalidate_radiod_pair(self) -> None:
        """P2 per-source revalidation tick (called ~60 s by CoreRecorderV2).

        Re-observes radiod's current (GPS_TIME, RTP_TIMESNAP) claim from
        this channel's own listener-refreshed ChannelInfo (spec §7 scope)
        and:

        * adopts it (writer flush-and-adopt + judge segment fracture)
          when it disagrees with the current mapping beyond
          REVALIDATE_ADOPT_THRESHOLD_S AND the PairStepArbiter agrees —
          the GPSDO confirms it while T6 is authoritative and every T6
          input belongs to radiod's current run, else the same counter
          offset persists across two checks.  T6 refuses a pair only when
          it vouches for the current mapping.  Catches radiod
          restarts / counter re-snaps that the silence-based health
          monitor never sees because the stream keeps flowing, without
          landing a one-off torn pair (AC0G-ND 2026-11-12/13);
        * restores the replaced mapping exactly when a later pair lands
          back on it within ROUND_TRIP_WINDOW_S;
        * leaves the mapping alone on steady sub-threshold agreement —
          a wrong-but-STEADY pair needs no re-adoption to be re-judged:
          the judge measures the registered pair against its benches
          every tick already (P1);
        * never raises (recording must not be disturbed).
        """
        # The 60 s tick (CoreRecorderV2's thread) and a held archive line
        # (the sample thread) both revalidate; the arbiter keeps one
        # pending step, so they take turns.
        lock = getattr(self, '_revalidate_lock', None)
        if lock is None:
            lock = self._revalidate_lock = threading.Lock()
        try:
            with lock:
                self._revalidate_radiod_pair_inner()
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                f"{self.config.description}: revalidation tick failed: {exc}"
            )

    def _roll_pairs_forward(self) -> None:
        """Keep every held pair within the counter's signed 32-bit reach.

        The archive writer, the judge and the ring each hold a pair adopted
        once and read samples as a signed difference from it.  Past 2**31
        samples (24 h 51 m at 24 kHz) that difference aliases (B4
        2026-11-28).  Each pair moves along its own line by whole seconds,
        at half that age.  Runs whether or not radiod's status is fresh.
        """
        newest = getattr(self, '_newest_rtp', None)
        if newest is None:
            return
        moved = 0
        if self.archive_writer is not None:
            moved = self.archive_writer.roll_mapping_forward(newest)
        if self._offset_judge is not None and self._judge_source_key:
            self._offset_judge.roll_pair_forward(self._judge_source_key, newest)
        state = getattr(self, '_ring_anchor_state', None)
        if self.ring_buffer is not None and state is not None:
            sr = int(self.config.sample_rate)
            s = roll_seconds(state[1], newest, sr)
            if s:
                # Same offset as applied: the judge's drift is followed
                # separately, by _reanchor_ring_if_offset_drifted.
                self._restore_ring_anchor((
                    state[0] + s * 1_000_000_000,
                    (state[1] + s * sr) & 0xFFFFFFFF, state[2]))
                moved = moved or s
        if moved:
            logger.info(
                f"{self.config.description}: pair moved {moved} s along its "
                f"line (labels unchanged)")

    def _revalidate_radiod_pair_inner(self) -> None:
        try:
            self._roll_pairs_forward()
        except Exception as exc:  # noqa: BLE001 -- must not stop revalidation
            logger.error(
                f"{self.config.description}: pair roll-forward failed: {exc}")
        ci = self.channel_info
        if ci is None:
            return
        fresh = self._status_pair()
        if fresh is None:
            return
        gps_time, rtp_snap, age_s = fresh
        self._probe_legacy_pair(ci, gps_time, rtp_snap)

        adopted = False      # seeded: the ring follows the new pair
        ring_done = False    # the ring was already handled this tick
        if self.archive_writer is not None:
            diff = self.archive_writer.evaluate_pair(gps_time, rtp_snap)
            if diff is None:
                # No mapping adopted yet (writer still waiting for
                # timing) — seed it now.
                self.archive_writer.add_timing_snapshot(
                    gps_time_ns=gps_time, rtp_timesnap=rtp_snap,
                    pair_age_s=age_s,
                )
                adopted = True
            elif self._restore_on_round_trip(gps_time, rtp_snap, diff):
                ring_done = True
            else:
                ring_done = self._arbitrate_pair(gps_time, rtp_snap, diff,
                                                 pair_age_s=age_s)
        elif self._offset_judge is not None and self._judge_source_key:
            # archive=False: the judge holds the only mapping for this
            # source.  Its own dedupe / pair_step_threshold machinery
            # filters status jitter vs genuine fractures.
            self._offset_judge.register_radiod_pair(
                self._judge_source_key, gps_time, rtp_snap,
                self.config.sample_rate, pair_age_s=age_s,
            )

        # Ring/metrology unification (P2 item 4): the ring re-anchors at
        # every pair adoption, and otherwise follows the judge's moving
        # correction so ring-resolved UTC and the writer's corrected
        # labels cannot silently diverge (audit G6).
        if adopted:
            self._update_ring_anchor(gps_time, rtp_snap)
        elif not ring_done:
            self._reanchor_ring_if_offset_drifted()

    def _probe_legacy_pair(self, ci, gps_time: int, rtp_snap: int) -> None:
        """Field probe: compare the legacy fields with the atomic pair.

        Observes only; nothing here feeds a decision.  Counts every
        disagreeing tick and logs at most once per 300 s per channel.
        """
        try:
            legacy = read_legacy_pair(ci)
            if legacy is None or legacy == (gps_time, rtp_snap):
                return
            self.torn_read_probe_count = (
                getattr(self, 'torn_read_probe_count', 0) + 1)
            now = time.monotonic()
            last = getattr(self, '_torn_probe_last_log', None)
            if last is not None and now - last < 300.0:
                return
            self._torn_probe_last_log = now
            implied = pair_disagreement_s(
                legacy[0], legacy[1], gps_time, rtp_snap,
                self.config.sample_rate)
            logger.warning(
                f"{self.config.description}: TORN-READ PROBE: "
                f"atomic=({gps_time},{rtp_snap}) "
                f"legacy=({legacy[0]},{legacy[1]}) "
                f"implied_diff={implied:+.3f} s"
            )
        except Exception:  # noqa: BLE001 - the probe must never disturb a tick
            pass

    def _arbitrate_pair(self, gps_time: int, rtp_snap: int, diff: float,
                        *, pair_age_s: float) -> bool:
        """Ask the PairStepArbiter about a pair ``diff`` seconds from the
        mapping, and act on its verdict.  True when it adopted.

        Every check reaches the arbiter, so a steady pair clears any
        pending step; only a pair beyond the threshold costs a T6
        prediction.
        """
        fresh_utc_s = self._gps_ns_to_utc_s(gps_time)
        implied_utc_s = fresh_utc_s - diff
        fresh_offset_s = fresh_utc_s - int(rtp_snap) / self.config.sample_rate
        t6_utc_s = None
        if abs(diff) > self.REVALIDATE_ADOPT_THRESHOLD_S:
            t6_utc_s = self._valid_t6_utc_s(gps_time, rtp_snap)
        verdict = self._arbiter().decide(
            diff, fresh_utc_s, implied_utc_s, fresh_offset_s, t6_utc_s,
            rtp_snap=rtp_snap)
        contradicted = t6_contradicts_both(
            fresh_utc_s, implied_utc_s, t6_utc_s)
        if contradicted:
            logger.error(
                f"{self.config.description}: PAIR STEP: GPSDO contradicts "
                f"both the mapping and radiod's pair (diff {diff:+.3f}s, "
                f"fresh−t6 {fresh_utc_s - t6_utc_s:+.3f}s, "
                f"implied−t6 {implied_utc_s - t6_utc_s:+.3f}s); the step "
                f"must persist to be adopted"
            )

        if verdict is Verdict.ADOPT:
            self._adopt_pair_step(
                gps_time, rtp_snap,
                't6' if t6_utc_s is not None and not contradicted
                else 'persistent', pair_age_s=pair_age_s)
            return True
        if verdict is Verdict.HOLD:
            now = time.monotonic()
            last = getattr(self, '_held_last_log', None)
            if last is None or now - last >= self.HELD_LOG_INTERVAL_S:
                self._held_last_log = now
                logger.warning(
                    f"{self.config.description}: PAIR STEP HELD (awaiting "
                    f"second tick): radiod's pair sits {diff:+.3f}s from "
                    f"the adopted mapping and nothing has confirmed it, so "
                    f"it must persist across two checks"
                )
        elif verdict is Verdict.REFUSE_T6:
            logger.error(
                f"{self.config.description}: PAIR STEP REFUSED: GPSDO says "
                f"the counter did not move (diff {diff:+.3f}s, "
                f"fresh−t6 {fresh_utc_s - t6_utc_s:+.3f}s, "
                f"implied−t6 {implied_utc_s - t6_utc_s:+.3f}s)"
            )
        else:
            logger.debug(
                f"{self.config.description}: revalidation — pair steady "
                f"({diff:+.4f}s vs adopted mapping); judge continues "
                f"judging the adopted pair on its own tick"
            )
        return False

    def _set_filter_edges(self, ssrc: int):
        """Send filter edge commands to radiod if configured.

        Uses the public RadiodControl.set_filter() (audit F15) — it sends
        the same LOW_EDGE/HIGH_EDGE TLV fields the old hand-rolled buffer
        did (field order differs; radiod's TLV decoder is a tag-keyed
        linear scan, so order is irrelevant) and drops this file's reach
        into ka9q.control wire-encoding internals.
        """
        low = self.config.low_edge
        high = self.config.high_edge
        if low is None and high is None:
            return

        try:
            self._control.set_filter(
                ssrc,
                low_edge=float(low) if low is not None else None,
                high_edge=float(high) if high is not None else None,
            )
            logger.info(f"{self.config.description}: Set filter edges: low={low}, high={high}")
        except Exception as e:
            logger.warning(f"{self.config.description}: Failed to set filter edges: {e}")

    def _health_monitor_loop(self):
        """Monitor stream health and recreate channel if needed (e.g., after radiod restart)."""
        while self._running:
            try:
                self._stop_event.wait(self._health_check_interval)
                
                if not self._running:
                    break
                
                # Check if we're receiving data
                silence_duration = time.time() - self._last_sample_time
                
                if silence_duration > self._silence_threshold:
                    logger.warning(
                        f"{self.config.description}: No data for {silence_duration:.0f}s - "
                        f"attempting channel recreation (radiod may have restarted)"
                    )
                    
                    try:
                        # Recreate channel — acquire lock to prevent concurrent
                        # access to self.stream / self.channel_info / self.config.ssrc
                        with self._lock:
                            started = self._create_channel()
                        if not started:
                            # A stop aborted the re-create: no restore.
                            break
                        logger.info(f"{self.config.description}: Channel recreated successfully")
                        
                        if self._on_stream_restored and self.channel_info:
                            self._on_stream_restored(self.channel_info)
                            
                    except Exception as e:
                        logger.error(f"{self.config.description}: Failed to recreate channel: {e}")
                        # Will retry on next health check
                        
            except Exception as e:
                logger.error(f"{self.config.description}: Health monitor error: {e}")

    #: How long stop() waits for ``_lock``.  The legacy health monitor holds
    #: it across ``ensure_channel`` (up to _CHANNEL_VERIFY_TIMEOUT_S per
    #: attempt) while it re-creates a channel after a radiod restart; a stop
    #: must not queue behind that.
    STOP_LOCK_WAIT_S = 2.0

    def _set_state_bounded(self, state, wait_s: Optional[float] = None) -> bool:
        """Set ``state`` under ``_lock`` if the lock comes free within
        ``wait_s`` (default STOP_LOCK_WAIT_S), else set it anyway (a plain
        attribute store).  Returns False when the lock was busy."""
        got = self._lock.acquire(
            timeout=self.STOP_LOCK_WAIT_S if wait_s is None else wait_s)
        try:
            self.state = state
        finally:
            if got:
                self._lock.release()
        return got

    def begin_stop(self, deadline: Optional[float] = None) -> bool:
        """First half of stop(): end the input and hand the pending chunk to
        the flush worker, without waiting for it to reach disk.

        CoreRecorderV2._shutdown calls this on every channel before it waits
        on any, so the channels' flush workers compress in parallel.  Returns
        False when the recorder was not running (nothing to finish).
        """
        if self.state == StreamRecorderState.IDLE:
            return False
        # A plain store: the health monitor and the stream read it without
        # the lock, and it must take effect even when the lock is busy.
        self._running = False
        self._stop_event.set()
        if not self._set_state_bounded(StreamRecorderState.STOPPING):
            logger.warning(
                f"{self.config.description}: stop did not get the recorder lock "
                f"within {self.STOP_LOCK_WAIT_S:.0f} s (the health monitor is "
                f"probably re-creating the channel); stopping without it")
        self._final_quality = None
        try:
            if self._health_monitor_thread:
                self._health_monitor_thread.join(timeout=2.0)
                self._health_monitor_thread = None
            if self._timing_poll_thread:
                self._timing_poll_thread.join(timeout=2.0)
                self._timing_poll_thread = None

            # In shared-MultiStream mode the parent CoreRecorderV2 owns the
            # socket and stops the MultiStream itself; the most recent
            # StreamQuality seen in _handle_samples is the final one.
            if self._parent_multi is not None:
                self._final_quality = self.last_quality
            else:
                # Legacy: stop the per-channel RadiodStream.  stop() joins
                # its receive thread (bounded), flushes its resequencer into
                # the writer, and returns the final quality.  Until
                # 2026-12-15 this read get_quality() and never stopped the
                # stream, so it kept feeding a writer that was closing.
                with self._stream_lock:
                    stream, self.stream = self.stream, None
                if stream is not None:
                    try:
                        self._final_quality = stream.stop()
                    except Exception as e:
                        logger.error(f"{self.config.description}: stream stop failed: {e}")

            if self.archive_writer is not None:
                # Wait for queue room as long as the shutdown budget lasts
                # (after a radiod restart the 4-deep queue can be full);
                # abandoning the final chunk early would throw away data
                # there was time to write.
                self.archive_writer.request_flush(
                    timeout=None if deadline is None
                    else max(deadline - time.monotonic(), 0.0))
        except Exception as e:
            logger.error(f"{self.config.description}: Error during stop: {e}")
        return True

    def finish_stop(self, deadline: Optional[float] = None) -> Optional[StreamQuality]:
        """Second half of stop(): wait (until the monotonic ``deadline``, or
        without bound when None) for the writer to land what begin_stop
        handed it, then release the ring."""
        final_quality = getattr(self, '_final_quality', None)
        try:
            if self.archive_writer is not None:
                timeout = (None if deadline is None
                           else max(deadline - time.monotonic(), 0.0))
                self.archive_writer.close(timeout=timeout)

            # Destroy the ring buffer LAST so any late callback from the
            # stream has already been drained.  Consumers attached to the
            # segment will see the next attach fail or get overrun on
            # their next read and should resync.
            if self.ring_buffer is not None:
                try:
                    self.ring_buffer.destroy()
                except Exception as exc:
                    logger.warning(
                        f"{self.config.description}: ring destroy failed: {exc}"
                    )
                self.ring_buffer = None

        except Exception as e:
            logger.error(f"{self.config.description}: Error during stop: {e}")

        # begin_stop already waited once for a busy lock; do not again.
        self._set_state_bounded(StreamRecorderState.IDLE, wait_s=0.1)

        logger.info(f"{self.config.description}: Stream recorder stopped")
        logger.info(f"  Samples received: {self.samples_received}")
        logger.info(f"  Samples written: {self.samples_written}")
        logger.info(f"  Batches: {self.batches_received}")

        if final_quality:
            logger.info(f"  Completeness: {final_quality.completeness_pct:.2f}%")
            logger.info(f"  Gaps filled: {final_quality.total_gaps_filled}")
            logger.info(f"  Packets lost: {final_quality.rtp_packets_lost}")

        return final_quality

    def stop(self, timeout: Optional[float] = None) -> Optional[StreamQuality]:
        """
        Stop the stream recorder gracefully.

        ``timeout`` bounds the wait for buffered data to reach disk.

        Returns:
            Final StreamQuality metrics, or None if not recording
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        if not self.begin_stop(deadline):
            return None
        return self.finish_stop(deadline)
    
    def add_tap(self, callback) -> None:
        """Register an additional on_samples consumer.

        The callback receives the same (samples, quality) arguments as the
        RadiodStream on_samples callback.  Taps are called after the archive
        write so they never block recording.
        """
        with self._tap_lock:
            self._tap_callbacks.append(callback)

    def _wire_archive_pair_provider(self) -> None:
        """Let the archive writer read radiod's current pair while it holds
        a broken label line.  No adopted pair reaches the writer in steady
        state (only seeds, arbitrated steps and restores), so the hold
        reads the listener-refreshed ChannelInfo itself."""
        self.archive_writer.set_pair_provider(
            lambda: read_anchor_pair(getattr(self, 'channel_info', None)))

    def _revalidate_for_hold(self) -> None:
        """A held label line waits on a pair that steps from the mapping:
        run the revalidation now rather than at the next 60 s tick.  The
        PairStepArbiter keeps its veto: without the GPSDO a step needs two
        reads that agree, so only a pair that differs from the last one
        sent here counts as a new read."""
        req = self.archive_writer.take_step_request()
        if req is None or req == getattr(self, '_hold_revalidated_pair', None):
            return
        self._hold_revalidated_pair = req
        self.revalidate_radiod_pair()

    def _handle_samples(self, samples: np.ndarray, quality: StreamQuality):
        """
        Handle incoming samples from RadiodStream.
        
        Args:
            samples: Complex64 IQ samples (already decoded by RadiodStream)
            quality: StreamQuality with timing and metrics
        """
        try:
            with self._lock:
                if self.state != StreamRecorderState.RECORDING:
                    return
                
                self.batches_received += 1
                self.samples_received += len(samples)
                self.last_sample_time = time.time()
                self._last_sample_time = self.last_sample_time  # For health monitor
                self.last_quality = quality
            
            # system_time is a startup hint only — the archive writer uses
            # GPS_TIME/RTP_TIMESNAP as its authoritative source once locked.
            # last_packet_utc comes from rtp_to_wallclock() which is derived
            # from the 32-bit RTP counter; that counter wraps every ~49.7 hours
            # at 24 kHz, making any comparison against time.time() unreliable.
            # Always use the OS clock here; the archive writer will correct it.
            system_time = time.time()
            self._newest_rtp = (resolve_batch_rtp(quality) + len(samples)) & 0xFFFFFFFF

            # Calculate gap samples for this batch
            # ka9q-python fills gaps with zeros which breaks phase continuity
            batch_gap_samples = 0
            if quality.batch_gaps:
                batch_gap_samples = sum(gap.duration_samples for gap in quality.batch_gaps)
            # ka9q-python >= 3.28.0 opens a batch on a new RTP line (a
            # backward jump, a jump past the fill bound, a sequence re-sync)
            # with a STREAM_INTERRUPTION event; the archive holds that line
            # until the next GPS_TIME/RTP_TIMESNAP pair places it.
            batch_rebased = any(
                getattr(getattr(gap, 'source', None), 'value', None) == 'stream_interruption'
                for gap in (quality.batch_gaps or ()))
            
            # NOTE (2026-02-03): Bootstrap gating removed. We now always archive immediately.
            # MetrologyEngine's fusion_state handles timing lock internally using wider
            # search windows until locked. The archive writer uses RTP-derived minute
            # boundaries from GPS_TIME/RTP_TIMESNAP, which works in both RTP and Fusion modes.
            
            # Write to Phase 1 archive (Phase 2/3 handled by separate services)
            # The writer places a batch by its FIRST sample.  The label is
            # the resequencer's delivered_rtp_start, never last_rtp_timestamp:
            # that header names a packet late in the batch, and using it put
            # every sample 1440 counts (60 ms at 24 kHz) late on B4.
            if self.archive_writer is not None:
                self.archive_writer.write_samples(
                    samples=samples,
                    rtp_timestamp=resolve_batch_rtp(quality),
                    system_time=system_time,
                    gap_samples=batch_gap_samples,
                    label_source=batch_label_source(quality),
                    rebased=batch_rebased,
                )
                if self.archive_writer.hold_active:
                    self._revalidate_for_hold()

            # Publish the batch into the ring buffer AFTER the archive
            # write so any ring-buffer bug during Phase 1 rollout cannot
            # affect disk writes.  RTP of the first sample in this batch
            # is (total_delivered - len) relative to first_rtp_timestamp.
            if self.ring_buffer is not None:
                try:
                    batch_first_rtp = (
                        quality.first_rtp_timestamp
                        + quality.total_samples_delivered
                        - len(samples)
                    ) & 0xFFFFFFFF
                    self.ring_buffer.write_samples(samples, batch_first_rtp)
                    if batch_gap_samples:
                        self.ring_buffer.record_gap(batch_gap_samples)
                except Exception as exc:
                    logger.error(
                        f"{self.config.description}: ring write_samples failed: {exc}"
                    )

            self.samples_written += len(samples)

            # Forward to tap callbacks
            with self._tap_lock:
                taps = list(self._tap_callbacks)
            for tap in taps:
                try:
                    tap(samples, quality)
                except Exception as tap_err:
                    logger.warning(f"{self.config.description}: tap callback error: {tap_err}")

            # Log gaps if present
            if quality.has_gaps:
                logger.debug(
                    f"{self.config.description}: Batch with gaps - "
                    f"{quality.total_gaps_filled} samples filled, "
                    f"completeness={quality.completeness_pct:.1f}%"
                )
                
        except Exception as e:
            logger.error(f"{self.config.description}: Sample processing error: {e}", exc_info=True)
    
    def _handle_stream_dropped(self, reason: str):
        """Handle stream drop notification."""
        logger.warning(f"{self.config.description}: Stream DROPPED - {reason}")
        
        # Forward to external callback if provided
        if self._on_stream_dropped:
            try:
                self._on_stream_dropped(reason)
            except Exception as e:
                logger.error(f"Error in stream_dropped callback: {e}")
    
    def _handle_stream_restored(self, channel: ChannelInfo):
        """Handle stream restoration notification."""
        logger.info(f"{self.config.description}: Stream RESTORED - SSRC={channel.ssrc}")
        
        # Update channel info with new values
        self.channel_info = channel
        self.config.ssrc = channel.ssrc
        
        # Forward to external callback if provided
        if self._on_stream_restored:
            try:
                self._on_stream_restored(channel)
            except Exception as e:
                logger.error(f"Error in stream_restored callback: {e}")
    
    def get_stats(self) -> Dict[str, Any]:
        """Get current statistics."""
        with self._lock:
            archive_stats = self.archive_writer.get_stats() if self.archive_writer else {}
            
            uptime = 0.0
            if self.session_start_time:
                uptime = time.time() - self.session_start_time
            
            stats = {
                'state': self.state.value,
                'samples_received': self.samples_received,
                'line_moves': self.line_moves,
                'samples_written': self.samples_written,
                'batches_received': self.batches_received,
                'uptime_seconds': uptime,
                'last_sample_time': self.last_sample_time,
                # Archive stats
                'phase1_samples': archive_stats.get('samples_written', 0),
                'minutes_written': archive_stats.get('minutes_written', 0),
                # What the archive writer placed and lost, by cause; None
                # when this channel archives nothing.
                'archive': (self.archive_writer.loss_report()
                            if self.archive_writer else None),
            }
            
            # Add quality metrics if available
            if self.last_quality:
                stats.update({
                    'completeness_pct': self.last_quality.completeness_pct,
                    'packets_received': self.last_quality.rtp_packets_received,
                    'packets_lost': self.last_quality.rtp_packets_lost,
                    'packets_resequenced': self.last_quality.rtp_packets_resequenced,
                    'total_gaps_filled': self.last_quality.total_gaps_filled,
                })
            
            return stats
    
    def get_status(self) -> Dict[str, Any]:
        """Get status for web-ui monitoring."""
        stats = self.get_stats()
        return {
            'description': self.config.description,
            'frequency_hz': self.config.frequency_hz,
            'sample_rate': self.config.sample_rate,
            'ssrc': self.config.ssrc,
            # None when the hot ring is healthy; a string (e.g. foreign-owned
            # shm) when the metrology feed for this channel is broken.
            'ring_error': self.ring_error,
            **stats
        }
    
    def is_healthy(self, timeout_sec: float = 30.0) -> bool:
        """Check if recorder is receiving data."""
        if self.state != StreamRecorderState.RECORDING:
            return False
        
        if self.last_sample_time == 0:
            return False
        
        return (time.time() - self.last_sample_time) < timeout_sec
    
    def get_silence_duration(self) -> float:
        """Get seconds since last sample received."""
        if self.last_sample_time == 0:
            return float('inf')
        return time.time() - self.last_sample_time
    
    def get_quality(self) -> Optional[StreamQuality]:
        """Get current stream quality metrics."""
        if self.stream:
            return self.stream.get_quality()
        return self.last_quality
