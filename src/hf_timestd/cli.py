#!/usr/bin/env python3
"""
Command Line Interface for hf-timestd

Subcommands for wsprdaemon / external client integration:
    version   — machine-readable version info (--json)
    status    — pipeline health check (exit codes 0/1/2)
    calibrate — run fusion with JSON calibration file output
"""

import sys
import json
import math
import logging
import argparse
import time
from pathlib import Path
from .core.core_recorder_v2 import CoreRecorderV2
from .config_utils import resolve_ka9q_status


# ============================================================================
# Client API handlers (version, status, calibrate)
# ============================================================================

def _handle_version(args):
    """Print hf-timestd version information."""
    try:
        from importlib.metadata import version as pkg_version
        ver = pkg_version('hf-timestd')
    except Exception:
        ver = 'unknown (not installed as package)'

    from .version import COMPONENT_VERSIONS, GIT_INFO

    info = {
        'name': 'hf-timestd',
        'version': ver,
        'git': GIT_INFO,
        'components': COMPONENT_VERSIONS,
        'python': sys.version.split()[0],
        'schemas': {
            'calibration': '1.0.0',
        },
    }

    if getattr(args, 'json', False):
        print(json.dumps(info, indent=2))
    else:
        print(f"hf-timestd {ver}")
        if GIT_INFO.get('short'):
            dirty = ' (dirty)' if GIT_INFO.get('dirty') else ''
            ref = GIT_INFO.get('ref') or '?'
            print(f"  Git: {GIT_INFO['short']} on {ref}{dirty}")
            print(f"  Source: {GIT_INFO.get('source')}")
        print(f"  Python: {info['python']}")
        print(f"  Calibration schema: {info['schemas']['calibration']}")
        print(f"  Components:")
        for k, v in COMPONENT_VERSIONS.items():
            print(f"    {k}: {v}")


def _handle_inventory(args):
    """`hf-timestd inventory --json` — sigmond client-contract surface.

    Emits a clean JSON document to stdout describing every hf-timestd
    instance on this host: which radiod each one binds to, the channels
    it will request, the disk it writes, and what it provides to other
    clients (timing calibration).  Sigmond consumes this via subprocess
    to learn about hf-timestd without importing any of its code.

    See sigmond/docs/CLIENT-CONTRACT.md for the full schema.
    """
    import os
    import toml as _toml
    from importlib.metadata import version as pkg_version, PackageNotFoundError

    config_path = Path(getattr(args, 'config', None) or
                       os.environ.get('TIMESTD_CONFIG') or
                       '/etc/hf-timestd/timestd-config.toml')

    instances = []
    issues    = []

    if not config_path.exists():
        issues.append({
            'severity': 'warn',
            'instance': None,
            'message':  f'{config_path} not found',
        })
    else:
        try:
            with open(config_path, 'r') as f:
                cfg = _toml.load(f)
        except Exception as exc:
            issues.append({
                'severity': 'fail',
                'instance': None,
                'message':  f'failed to parse {config_path}: {exc}',
            })
            cfg = None

        if cfg is not None:
            recorder = cfg.get('recorder', {}) or {}
            ka9q     = cfg.get('ka9q', {})     or {}
            station  = cfg.get('station', {})  or {}

            freqs = []
            for group in (recorder.get('channel_group', {}) or {}).values():
                for ch in (group.get('channels', []) or []):
                    hz = ch.get('frequency_hz')
                    if hz:
                        freqs.append(int(hz))

            data_root = recorder.get('production_data_root', '/var/lib/timestd')
            mode      = recorder.get('mode', 'production')
            if mode != 'production':
                data_root = recorder.get('test_data_root', data_root)

            # Contract v0.3 §7: ka9q-python owns data multicast derivation.
            # Inventory reports null here and the running daemon resolves
            # it from ChannelInfo at runtime.  Warn if a deprecated
            # override key is present.
            if ka9q.get('data_destination') or cfg.get('radiod_multicast_group'):
                issues.append({
                    'severity': 'warn',
                    'instance': 'default',
                    'message':  ('[ka9q].data_destination / radiod_multicast_group '
                                 'is deprecated under contract v0.3 §7; ka9q-python '
                                 'now derives the multicast group automatically'),
                })
            data_destination = None

            # Output sinks per instance. HDF5 is the canonical L1/L2
            # artefact. (The CONTRACT v0.6 §17 ClickHouse staging sink was
            # removed — hf-timestd stages L2 events to SQLite, not ClickHouse.)
            # Contract v0.9 §17.7: one sink per storage class group.
            try:
                from . import storage_items
                data_sinks = storage_items.sinks_for(Path(data_root))
            except Exception:
                data_sinks = [{
                    'kind':           'file',
                    'target':         data_root,
                    'schema_ref':     None,
                    'retention_days': 0,
                    'mb_per_day':     0,
                }]

            instances.append({
                'instance':                    'default',
                'radiod_id':                   None,    # set by sigmond via coordination.toml
                'host':                        'localhost',
                'required_cores':              [],
                'preferred_cores':             'worker',
                'frequencies_hz':              freqs,
                'ka9q_channels':               len(freqs),
                'data_destination':            data_destination,
                'data_sinks':                  data_sinks,
                'uses_timing_calibration':     False,
                'provides_timing_calibration': provides_timing_calibration(cfg),
                # CONTRACT-v0.7 §18 — hf-timestd is the *producer* of
                # timing-authority annotations for other clients, not a
                # subscriber to a peer authority. The applied-authority
                # field is therefore null (= §18 default mode: the
                # instance's own RTP→UTC mapping is uncorrected from a
                # peer, because there is no peer above it).
                #
                # Future: if a higher-tier sibling becomes available
                # (e.g. a stratum-0 LAN authority above this one), this
                # field would name the source/tier/sigma we're applying.
                'timing_authority_applied':    None,
                # Standalone fallback: clients can read these from their own
                # config file when sigmond/coordination.env are absent.
                'radiod_status_dns':           resolve_ka9q_status({'ka9q': ka9q}),
                # CONTRACT-v0.5 §16.3: declare data source.  hf-timestd
                # uses ka9q-python; radiod_id is null at inventory time
                # because sigmond resolves it via coordination.toml.
                'data_path': {
                    'kind':      'radiod-ka9q-python',
                    'radiod_id': None,
                },
                # CONTRACT-v0.5 §3 amendment + §13.1: per-instance
                # control-socket path.  hf-timestd already exposes a web
                # API (port 8000) for deep debug per §13.5; the unix
                # socket is a parallel surface that will be served when
                # the §13 control surface phase ships.  The path here is
                # advisory.
                'control_socket': '/run/hf-timestd/control.sock',
            })

    try:
        version = pkg_version('hf-timestd')
    except PackageNotFoundError:
        version = 'unknown'

    from .version import GIT_INFO

    payload = {
        'client':           'hf-timestd',
        'version':          version,
        'git':              GIT_INFO,
        'contract_version': '0.9',
        'config_path':      str(config_path),
        'log_paths': {
            # As of v6.12 every timestd-* unit writes to journald.
            # Clients read via `journalctl -u <unit>` (or the /logs
            # web-api endpoint).  `file_dir` is retained for a small
            # number of non-systemd helper scripts (freshness,
            # data-retention cron) that still log to files.
            'journal':  'timestd-*',
            'file_dir': '/var/log/hf-timestd',
        },
        'log_level':        os.environ.get('HF_TIMESTD_LOG_LEVEL')
                             or os.environ.get('CLIENT_LOG_LEVEL')
                             or 'INFO',
        'instances':        instances,
        'deps': {
            'git': [],
            'pypi': [],
        },
        'issues': issues,
    }
    print(json.dumps(payload, indent=2))


def provides_timing_calibration(cfg) -> bool:
    """CONTRACT §18: does this instance run a timing authority?

    The authority manager lives in the fusion service and writes
    ``/run/hf-timestd/authority.json``, so the instance provides a timing
    authority exactly when its service profile activates ``fusion``.
    Until 2026-09-04 this read the presence of ``[timing] authority``, a
    key the measurement model retired (RESIDUE_AUDIT_2026-09-04 §3.5); a
    stale copy of that key in a deployed config no longer counts.
    """
    from .service_profile import ServiceProfile
    return 'fusion' in ServiceProfile.from_config(cfg).active_services()


# Keys the measurement model retired.  ``validate`` names each one it
# meets and says what the station runs without it, so a config that
# still carries one never goes quiet (RESIDUE_AUDIT_2026-09-04 §3.4-3.5).
# Maps (dotted section, key) -> the note ``validate`` prints.
RETIRED_KEYS = {
    ('timing', 'authority'): (
        'retired 2026-09-04: the station registers radiod\'s '
        'GPS_TIME/RTP_TIMESNAP pair and the Offset Judge supplies the '
        'correction; no FUSION alternative remains'),
    ('timing', 'rtp_expected_accuracy_ms'): (
        'retired 2026-09-04: nothing read it, and the pair it described '
        'measured 2.31 ms median on AC0G-B4, not the 1 \u00b5s it asserted'),
    ('timing', 'always_run_fusion'):
        'retired 2026-09-04 with TimingConfig; nothing read it',
    ('timing', 'validation_threshold_ms'):
        'retired 2026-09-04 with TimingConfig; nothing read it',
    ('timing', 'timing_snapshot_rate_hz'):
        'retired 2026-09-04 with TimingConfig; nothing read it',
    # The legacy per-sample-Δφ calibrator behind `use_matched_filter =
    # false` (RESIDUE_AUDIT §3.4).  `[timing.l6_pps]` is the older
    # spelling of the section that the recorder still maps.
    ('timing.t6_pps', 'use_matched_filter'):
        'retired 2026-09-04: the matched-filter calibrator is the only '
        'T6 calibrator; the legacy per-sample-\u0394\u03c6 calibrator is gone',
    ('timing.t6_pps', 'filter_500hz_notch'):
        'retired 2026-09-04 with the legacy calibrator, the only reader',
    ('timing.l6_pps', 'use_matched_filter'):
        'retired 2026-09-04: the matched-filter calibrator is the only '
        'T6 calibrator; the legacy per-sample-\u0394\u03c6 calibrator is gone',
    ('timing.l6_pps', 'filter_500hz_notch'):
        'retired 2026-09-04 with the legacy calibrator, the only reader',
    ('timing.t3', 'admitted'):
        'replaced by [timing.t3] admission; true reads as "on", false as "auto"',
}
# The diff-detector sidecar, its HFPS chrony feed and the persisted
# chain-delay store (RESIDUE_AUDIT §3.4).  No template and no fleet
# config ever set these.
# CHU (NRC Ottawa) ceased transmitting; its FSK decoder, the coarse-time
# producer it fed and the bootstrap coordinator that consumed coarse time
# left the code on 2026-09-04.  Nothing steps the host clock from inside
# hf-timestd any more (MEASUREMENT_MODEL §7.1: D_clock is derived and
# handed to chrony; chrony steps).
for _key in ('enabled', 'path'):
    RETIRED_KEYS[('timing.coarse_time', _key)] = (
        'retired 2026-09-04: CHU is off-air and its FSK decode was the only '
        'coarse-time source; the producer is gone')
for _key in ('enabled', 'coarse_time_path', 'threshold_sec', 'max_step_sec', 'dry_run'):
    RETIRED_KEYS[('timing.authority_manager.bootstrap', _key)] = (
        'retired 2026-09-04 with the CHU coarse-time producer; the bootstrap '
        'coordinator and its chronyc makestep are gone — chrony steps the clock, '
        'hf-timestd never does')
for _section in ('timing.t6_pps', 'timing.l6_pps'):
    for _key in ('enable_diff_sidecar', 'diff_sidecar_path',
                 'diff_sidecar_threshold_factor', 'diff_to_shm_unit'):
        RETIRED_KEYS[(_section, _key)] = (
            'retired 2026-09-04: the diff-detector sidecar, its HFPS chrony '
            'feed and the persisted chain-delay store are gone; the matched '
            'filter and the anchor inversion carry T6')
del _section, _key
RETIRED_KEYS[('recorder', 'storage_quota')] = (
    'retired in v3.96: the sigmond storage ledger owns retention')
RETIRED_KEYS[('recorder', 'archive_root')] = (
    'retired in v3.96: nothing moves data to an archive drive; '
    '`smd archive add` and timestd-archive.service copy raw IQ, and the '
    'sigmond storage ledger owns retention')
RETIRED_KEYS[('recorder', 'derived_max_days')] = (
    'retired in v3.96: nothing read it; the sigmond storage ledger owns '
    'retention')
RETIRED_KEYS[('recorder', 'archive_retention_days')] = (
    'retired in v3.96 with archive_root; the sigmond storage ledger owns '
    'retention')


def retired_key_issues(cfg):
    """Warn-level contract issues, one per retired key the config carries.

    A table-valued ``[timing.authority]`` is the older spelling of
    ``[timing.authority_manager]`` and stays the business of
    :func:`_a_axis_provenance`; only the scalar form is the retired key.
    """
    issues = []
    for (section, key), note in RETIRED_KEYS.items():
        table = cfg
        for part in section.split('.'):
            table = table.get(part, None) if isinstance(table, dict) else None
        if not isinstance(table, dict) or key not in table:
            continue
        value = table[key]
        if isinstance(value, dict):
            continue
        issues.append({
            'severity': 'warn',
            'instance': 'default',
            'message': (
                f'[{section}] {key} = {value!r} is a retired key ({note}); '
                f'remove it from the config'
            ),
        })
    return issues


#: The PPS-rate witness is gpsdo-monitor's median PPS period timed by the
#: host's OS clock: 1 ms over a 60 s window, so about 17 ppm of resolution.
#: A threshold under that alarms on measurement noise.
HOST_CLOCK_RATE_RESOLUTION_PPM = 17.0


RETIRED_SECTIONS = {
    'timing.authority_manager.chrony_gate': (
        'retired 2026-09-11: MEASUREMENT_MODEL.md §7.1.1 keeps FUSE and HPPS out '
        'of the host clock\'s electorate with a permanent `noselect`, so nothing '
        'may re-offer them; the gate that did is gone. Remove the section and '
        '/etc/sudoers.d/timestd-chrony-gate'),
    # Nothing in hf-timestd reads [uploader] and uploads: hs-uploader has been
    # a station's single path to PSWS since 2026-07-15, and GRAPE packaging
    # left for hamsci-physics on 2026-08-24.  Deployed configs still carry the
    # block (often `enabled = true`), a switch wired to nothing.
    'uploader': (
        'retired 2026-10-01: hf-timestd has no uploader; hs-uploader carries '
        'GRAPE to PSWS (its grape-psws pipeline) and uses its own key, '
        '/etc/hs-uploader/keys/id_ed25519_host, so [uploader.sftp] ssh_key '
        'is read by nothing that uploads'),
    'gnss_vtec': (
        'moved to hamsci-physics in v3.96 (decision 10): '
        '/etc/hamsci-physics/gnss-vtec.toml holds it now, and `smd align` '
        'adopted it there'),
}


def retired_section_issues(cfg):
    """Warn-level contract issues, one per retired TABLE the config carries.

    :func:`retired_key_issues` handles scalar keys and skips tables on
    purpose; this handles the tables.  Deployed configs keep a retired
    section until their next edit, and a validator that went quiet on it
    would let a station believe it still had a switch.
    """
    issues = []
    for section, note in RETIRED_SECTIONS.items():
        table = cfg
        for part in section.split('.'):
            table = table.get(part, None) if isinstance(table, dict) else None
        if not isinstance(table, dict):
            continue
        issues.append({
            'severity': 'warn',
            'instance': 'default',
            'message': (
                f'[{section}] is a retired section ({note}); '
                f'remove the section from the config'
            ),
        })
    return issues


def provenance_issues(cfg):
    """Warn-level issues for ``[timing.provenance]`` budget overrides: every
    term must obey BudgetTerm's rules (a value or a disposition; Type A
    carries measured_on).  The station's declaration is part of the record."""
    issues = []
    prov = ((cfg.get('timing', {}) or {}).get('provenance', None))
    if not isinstance(prov, dict):
        return issues
    from hamsci_dsp.timing_map import BudgetTerm
    for raw in (prov.get('budget') or []):
        try:
            BudgetTerm.from_dict(raw)
        except (ValueError, KeyError, TypeError) as exc:
            issues.append({'severity': 'warn', 'instance': 'default',
                           'message': f'[timing.provenance] budget term {raw.get("term", "?")!r}: {exc}'})
    return issues


def host_clock_issues(cfg):
    """Warn-level contract issues for ``[timing.authority_manager.host_clock]``.

    The section tunes the host-clock verdict (host_clock_integrity.py):
    ``fault_ms`` (a pair disagreement past this is a whole-second-class
    fault), ``rate_suspect_ppm`` (host rate against the GPSDO PPS), and
    ``alarm_repeat_sec`` (how often the CRITICAL line repeats while the
    condition holds).  Absent keys take the defaults; present keys must be
    positive numbers, and the rate threshold must sit above what the study
    can resolve.
    """
    issues = []
    timing = cfg.get('timing', {}) or {}
    auth = timing.get('authority_manager', None)
    if not isinstance(auth, dict):
        return issues
    hc = auth.get('host_clock', None)
    if not isinstance(hc, dict):
        return issues

    def _warn(key, value, why):
        issues.append({
            'severity': 'warn',
            'instance': 'default',
            'message': (
                f'[timing.authority_manager.host_clock] {key} = {value!r} {why}'
            ),
        })

    for key in ('fault_ms', 'rate_suspect_ppm', 'alarm_repeat_sec'):
        if key not in hc:
            continue
        value = hc[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _warn(key, value, 'is not a number; the manager will refuse to start')
            continue
        if value <= 0:
            _warn(key, value, 'must be positive; zero or negative alarms '
                  'always or never')
            continue
        if key == 'rate_suspect_ppm' and value < HOST_CLOCK_RATE_RESOLUTION_PPM:
            _warn(key, value,
                  f'sits below the PPS study\'s ~{HOST_CLOCK_RATE_RESOLUTION_PPM:.0f} ppm '
                  'resolution (OS-millisecond timing over a 60 s window) and '
                  'would alarm on noise')
    return issues


def t6_group_delay_issue(cfg):
    """Contract issue about ``[timing.t6_pps].filter_group_delay_ns``.

    What it means depends on the labelling convention
    (docs/design/CONTENT_TIME_LABELING_CONVENTION.md):

    * ``content`` (default since 2026-08-24) — a label is the antenna
      instant, so the radiod channel-filter group delay is pipeline
      LATENCY and is not part of the anchor.  Unset is correct.  A value
      still configured is inert but worth flagging: the site is one key
      away from re-applying ~16.6 ms to every label, and an operator who
      set it deserves to know it did nothing.
    * ``legacy`` — the pre-convention arithmetic, which needs the
      constant.  Zero there is SAFE but useless: with an honest bench
      sigma the cross-bench gate refuses to promote T6, so the site
      degrades to T4 loudly rather than publishing a wrong time.  It
      simply never gets T6, and nothing else on a fresh install says so.

    Deliberately NOT shipped as a fleet default in either convention: the
    value follows the channel filter, and a default that happened to land
    within the gate bound of a site's true value would promote T6 with
    milliseconds of error — quietly.
    """
    t6 = ((cfg.get('timing', {}) or {}).get('t6_pps', {}) or {})
    if not t6.get('enabled', False):
        return None
    if not t6.get('fine_stage_enabled', True):
        return None

    convention = str(
        t6.get('labeling_convention', 'content')).strip().lower()
    configured = float(t6.get('filter_group_delay_ns', 0))

    if convention != 'legacy':
        if configured == 0.0:
            return None
        return {
            'severity': 'warn',
            'instance': 'default',
            'message': (
                '[timing.t6_pps].filter_group_delay_ns is set to '
                f'{int(configured)} but is NOT applied under the content '
                'labelling convention: a T6 label is the antenna instant, '
                'and radiod\'s channel-filter group delay is pipeline '
                'latency downstream of the ADC, not part of the label. '
                'Remove the key (the µs-class analog path stays in '
                'delay_budget_ns). Keeping it means the site is one '
                'labeling_convention = "legacy" away from re-applying '
                f'{configured/1e6:.3f} ms to every label. See '
                'docs/design/CONTENT_TIME_LABELING_CONVENTION.md.'
            ),
        }

    if configured != 0.0:
        return None
    return {
        'severity': 'warn',
        'instance': 'default',
        'message': (
            '[timing.t6_pps].filter_group_delay_ns is unset (0) under '
            'labeling_convention = "legacy": radiod\'s channel-filter '
            'group delay is milliseconds, so the T6 anchor is early by '
            'that much and the cross-bench gate will refuse to promote T6 '
            '(the site stays on T4 and logs CRITICAL). Either switch to '
            'the content convention (recommended — the constant is '
            'retired there) or measure it: leave 0, let T6 lock, then '
            'read shadow_residuals.T6.shadow_residual_ns from '
            '/run/hf-timestd/offset_judge.json over ~15 min — its '
            'magnitude in ns IS the value. Site-specific: follows the '
            'channel filter, so re-measure if low_edge_hz / high_edge_hz '
            '/ sample_rate change.'
        ),
    }


def resolve_a_level(cfg):
    """Resolve the A-axis (ruler) level AND how we came to know it.

    Three provenances, and the difference matters downstream — an
    uncertainty quoted off an observed A1 is a measurement; the same
    number quoted off an assumed A1 is a guess:

    * ``observed``  — the gpsdo probe is enabled.  It reads
      ``/run/gpsdo/<serial>.json``, freshness-gates it, and degrades to
      A0 on its own.  Only possible when the receiver's GPSDO is visible
      to THIS host.
    * ``attested``  — an operator asserts it, with a reason.  The
      legitimate case is a **remote RX-888**: it may well be
      GPSDO-disciplined, but its ``/run/gpsdo`` is on another machine and
      we have no way to see it.  Attestation is as good as the operator
      and is recorded as such, never laundered into "observed".
    * ``assumed``   — nothing said.  ``authority_runner`` falls back to
      the configured ``a_level``, which DEFAULTS TO "A1", so a station
      with no GPSDO at all claims a disciplined ruler.  This is the
      hazard the validator exists to catch.

    Returns ``(level, provenance, detail)``; ``detail`` is the operator's
    attestation text when there is one.  See
    docs/design/TIMING_AUTHORITY_TWO_AXIS.md §3.
    """
    timing = (cfg.get('timing', {}) or {})
    auth = timing.get('authority_manager', None)
    if not isinstance(auth, dict):
        _legacy = timing.get('authority', None)
        auth = _legacy if isinstance(_legacy, dict) else {}
    gpsdo = (auth.get('gpsdo', {}) or {})
    level = str(auth.get('a_level', 'A1')).strip().upper()
    if gpsdo.get('enabled'):
        return ('observed', 'observed', None)
    attested = auth.get('a_level_attested_by', None)
    if isinstance(attested, str) and attested.strip():
        return (level, 'attested', attested.strip())
    return (level, 'assumed', None)


def t5_capability_issues(cfg):
    """Config asking for a T5 the attached GPSDO cannot provide.

    AC0G-ND carried ``lb1421_enabled = true`` for its entire life against an
    LBE-Mini, which has no PPS.  The T5 probe reported ``enabled: true,
    valid_fix: false, "no reading yet"`` for ever, and every surface read that
    as "T5 is on".  Nothing ever said otherwise, because nothing compared the
    request against the hardware.

    gpsdo-monitor publishes the discriminator already, so compare.  This is an
    ERROR rather than a warning: unlike the A-level warning next door, there is
    no honest reading under which a PPS-less device serves T5, and a station
    that believes it has T5 quotes a T5 uncertainty.
    """
    from .core.gpsdo_capability import (
        DEFAULT_RUN_DIR, load_device_doc, resolve_t5_capability,
    )
    from pathlib import Path as _P

    timing = (cfg.get('timing', {}) or {})
    asked = timing.get('t5_enabled')
    if asked is None:
        asked = timing.get('lb1421_enabled')
    if asked is not True:
        return []                      # unset follows the probe; off is a choice

    cap = resolve_t5_capability(load_device_doc(
        _P(timing.get('lb1421_gpsdo_run_dir', str(DEFAULT_RUN_DIR))),
        timing.get('lb1421_gpsdo_serial') or None))
    if not cap.probe_present or cap.available:
        # No probe is not evidence of no hardware; a capable device is fine.
        return []

    extra = ''
    if cap.names_second:
        extra = (' It reports a GPS fix and can NAME a second for T6 '
                 'disambiguation, but naming is not placing and that is not T5.')
    return [{
        'severity': 'error',
        'instance': 'default',
        'message': (
            f"T5 is enabled in config but the attached GPSDO cannot serve it: "
            f"{cap.reason}"
            + (f" (model {cap.model})" if cap.model else '')
            + ". METROLOGY.md gives T5 the hard prerequisite 'A1 + LBE-1421 USB "
              "connected to host'; a GPSDO with no PPS disciplines the ADC (the A "
              "axis) and contributes no T-level." + extra
            + " Remove the T5 enable, or attach a PPS-capable device."),
    }]


def timing_axis_issues(cfg):
    """Contract issues for the two-axis timing model.

    ``docs/design/TIMING_AUTHORITY_TWO_AXIS.md``: authority is a matrix, not
    a rank.  The **A-axis** asks whether a GPSDO disciplines the ADC clock
    (the ruler: how long any origin stays good); the **T-axis** asks what
    names and places the second.  They are independent — a real deployment
    can have a good origin and a bad ruler (local GPS+PPS into an
    undisciplined ADC).

    These checks exist because the A-axis can be *asserted* rather than
    observed, and everything downstream that quotes an uncertainty assumes
    it was observed.
    """
    issues = []
    timing = (cfg.get('timing', {}) or {})
    t6 = (timing.get('t6_pps', {}) or {})

    a_cfg, provenance, _detail = resolve_a_level(cfg)
    probe_on = provenance == 'observed'

    # An attested A-level is legitimate and deliberately NOT warned about:
    # a remote RX-888's GPSDO is invisible to this host, so the operator
    # saying so is the only evidence obtainable.  It is carried as
    # `attested` into the sidecar, never as `observed`.
    if provenance == 'assumed':
        # authority_runner.py: without the probe the A-level is a constant
        # lambda over the configured value, which DEFAULTS to "A1".
        if a_cfg == 'A1':
            issues.append({
                'severity': 'warn',
                'instance': 'default',
                'message': (
                    'A-level is ASSERTED as A1 (GPSDO-disciplined ADC) but '
                    'not observed: [timing.authority_manager.gpsdo].enabled '
                    'is unset, so authority_runner falls back to the '
                    'configured a_level, which defaults to "A1". The station '
                    'will claim a disciplined ruler whether or not one is '
                    'present, and nothing downstream can tell. Enable the '
                    'gpsdo probe (it freshness-gates and degrades to A0 on '
                    'its own) or set a_level = "A0" explicitly. See '
                    'docs/design/TIMING_AUTHORITY_TWO_AXIS.md §3.'
                ),
            })
    if a_cfg == 'A0' and provenance != 'observed':
        issues.append({
            'severity': 'warn',
            'instance': 'default',
            'message': (
                'A-level is A0 (no GPSDO disciplining the ADC): the T6 '
                'holdover uncertainty is calibrated for a DISCIPLINED '
                'ruler and will understate yours. '
                't6_holdover.UNMEASURED_RATE_SIGMA_PPM = 0.01 ppm is '
                '"25x the value measured on B4" (1.44 us/hour, GPSDO); a '
                'free-running TCXO is 0.5-2 ppm = 1.8-7.2 ms/hour, '
                '50-200x larger. Any coast on this station is far less '
                'certain than its stated sigma. See '
                'docs/design/TIMING_AUTHORITY_TWO_AXIS.md §7.'
            ),
        })

    if t6.get('enabled', False) and not probe_on and a_cfg == 'A0':
        issues.append({
            'severity': 'warn',
            'instance': 'default',
            'message': (
                'T6 (TimeSync-1 payload timing) is enabled without a '
                'disciplined ruler on the A-axis. T6 places the second to '
                'ns, but the RTP counter carries that placement forward at '
                'whatever rate the ADC clock runs; undisciplined, the anchor '
                'goes stale between edges orders of magnitude faster. T6 '
                'still works — it is simply worth much less than its sigma '
                'claims. See docs/design/TIMING_AUTHORITY_TWO_AXIS.md §3.'
            ),
        })

    return issues


def _handle_validate_contract(args):
    """`hf-timestd validate --json` — sigmond client-contract surface.

    Self-validates every hf-timestd instance on this host.  Returns
    {ok: bool, issues: [...]} per the contract.  Exit 0 on ok, 1 on
    issues with severity == "fail".
    """
    import os
    import toml as _toml

    config_path = Path(getattr(args, 'config', None) or
                       os.environ.get('TIMESTD_CONFIG') or
                       '/etc/hf-timestd/timestd-config.toml')
    issues = []

    if not config_path.exists():
        issues.append({
            'severity': 'fail',
            'instance': None,
            'message':  f'{config_path} not found',
        })
    else:
        try:
            with open(config_path, 'r') as f:
                cfg = _toml.load(f)
        except Exception as exc:
            issues.append({
                'severity': 'fail',
                'instance': None,
                'message':  f'failed to parse {config_path}: {exc}',
            })
            cfg = None

        if cfg is not None:
            station = cfg.get('station', {}) or {}
            if not station.get('callsign'):
                issues.append({
                    'severity': 'warn',
                    'instance': 'default',
                    'message':  'station.callsign is empty',
                })
            if not resolve_ka9q_status(cfg):
                issues.append({
                    'severity': 'warn',
                    'instance': 'default',
                    'message':  'ka9q.status_address is empty (no radiod binding)',
                })
            _gd = t6_group_delay_issue(cfg)
            if _gd is not None:
                issues.append(_gd)
            issues.extend(timing_axis_issues(cfg))
            issues.extend(t5_capability_issues(cfg))
            issues.extend(retired_key_issues(cfg))
            issues.extend(host_clock_issues(cfg))
            issues.extend(provenance_issues(cfg))
            issues.extend(retired_section_issues(cfg))

            recorder = cfg.get('recorder', {}) or {}
            channels_count = sum(
                len((g.get('channels', []) or []))
                for g in (recorder.get('channel_group', {}) or {}).values()
            )
            if channels_count == 0:
                issues.append({
                    'severity': 'warn',
                    'instance': 'default',
                    'message':  'no channels configured under recorder.channel_group',
                })

            # §12.2 (v0.4): SSRC uniqueness within a radiod block.
            # (freq, preset, sample_rate, encoding) collides on SSRC;
            # ka9q-python's MultiStream silently drops duplicates.
            seen = {}
            for gname, group in (recorder.get('channel_group', {}) or {}).items():
                preset = group.get('preset', 'iq')
                rate   = group.get('sample_rate')
                enc    = group.get('encoding', 's16be')
                for ch in (group.get('channels', []) or []):
                    hz = ch.get('frequency_hz')
                    if hz is None:
                        continue
                    key = (int(hz), preset, rate, enc)
                    if key in seen:
                        issues.append({
                            'severity': 'fail',
                            'instance': 'default',
                            'message': (
                                f'SSRC collision: channels in groups '
                                f'{seen[key]!r} and {gname!r} share '
                                f'(freq={hz}, preset={preset}, '
                                f'rate={rate}, enc={enc}) — '
                                f'ka9q-python will silently drop one'
                            ),
                        })
                    else:
                        seen[key] = gname

    ok = not any(i['severity'] == 'fail' for i in issues)
    payload = {
        'ok':          ok,
        'config_path': str(config_path),
        'issues':      issues,
    }
    print(json.dumps(payload, indent=2))
    sys.exit(0 if ok else 1)


def _handle_quality(args):
    """`hf-timestd quality --json` — sigmond-readable runtime stream quality.

    Reads the snapshot the running daemon writes via QualitySnapshotWriter
    (every ~5s, atomic).  Always exits 0 — a missing or stale snapshot
    is not a CLI failure, just data the consumer of the JSON should
    interpret.  Caller distinguishes via:

      * payload["error"] == "snapshot_missing"  → daemon never started
      * payload["stale_seconds"] > expected     → daemon hung / stopped

    See sigmond/tasks/plan-stream-quality-surface.md for the contract.
    """
    snapshot_path = Path(getattr(args, 'snapshot_path', None) or
                         '/run/hf-timestd/quality.json')

    if not snapshot_path.exists():
        print(json.dumps({
            "client":        "hf-timestd",
            "error":         "snapshot_missing",
            "snapshot_path": str(snapshot_path),
        }, indent=2))
        return

    try:
        payload = json.loads(snapshot_path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(json.dumps({
            "client":        "hf-timestd",
            "error":         f"snapshot_unreadable: {e.__class__.__name__}",
            "snapshot_path": str(snapshot_path),
        }, indent=2))
        return

    captured_at = float(payload.get("captured_at", 0.0) or 0.0)
    payload["stale_seconds"] = round(time.time() - captured_at, 2) \
        if captured_at > 0 else None
    payload["snapshot_path"] = str(snapshot_path)
    print(json.dumps(payload, indent=2))


def _handle_status(args):
    """
    Check pipeline health.  Returns JSON and sets exit code:
      0 = OK (usable), 1 = WARN (running but not usable), 2 = CRIT (stale/down)
    """
    result = {
        'status': 'CRIT',
        'exit_code': 2,
        'calibration': None,
        'data_freshness': {},
    }

    # 1. Check calibration file if provided
    calib_path = getattr(args, 'calib_file', None)
    if calib_path:
        calib_path = Path(calib_path)
        if calib_path.exists():
            try:
                calib = json.loads(calib_path.read_text())
                age_sec = time.time() - calib.get('last_update_unix', 0)
                result['calibration'] = {
                    'file': str(calib_path),
                    'usable': calib.get('usable', False),
                    'convergence_state': calib.get('convergence_state', 'UNKNOWN'),
                    'offset_ms': calib.get('offset_ms'),
                    'uncertainty_ms': calib.get('uncertainty_ms'),
                    'quality_grade': calib.get('quality_grade'),
                    'age_seconds': round(age_sec, 1),
                    'stale': age_sec > 300,
                }
                if calib.get('usable') and age_sec < 300:
                    result['status'] = 'OK'
                    result['exit_code'] = 0
                elif age_sec < 300:
                    result['status'] = 'WARN'
                    result['exit_code'] = 1
                # else: CRIT (stale or missing)
            except Exception as e:
                result['calibration'] = {
                    'file': str(calib_path),
                    'error': str(e),
                }
        else:
            result['calibration'] = {
                'file': str(calib_path),
                'error': 'file not found',
            }

    # 2. Check data freshness from the SQLite store (HDF5 retired at v7.0;
    # see docs/HDF5-TO-SQLITE-MIGRATION.md). Freshness is measured from the
    # most recent measurement's `timestamp_utc` (ISO8601), not file mtime.
    import sqlite3
    from datetime import datetime, timezone

    data_root = Path(getattr(args, 'data_root', '/var/lib/timestd'))
    db_path = data_root / 'phase2' / 'timestd.db'

    def _iso_age_seconds(ts):
        """Age in seconds of an ISO8601 timestamp, or None if unparseable."""
        if ts is None:
            return None
        try:
            dt = datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()

    if db_path.exists():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            # Fusion output (L3_fusion_timing). MAX() over the ISO8601
            # timestamp_utc column is a valid lexical max for ISO8601.
            try:
                row = conn.execute(
                    "SELECT MAX(timestamp_utc) FROM L3_fusion_timing"
                ).fetchone()
            except sqlite3.Error:
                row = None
            fusion_age = _iso_age_seconds(row[0]) if row else None
            if fusion_age is not None:
                result['data_freshness']['fusion_store'] = {
                    'table': 'L3_fusion_timing',
                    'age_seconds': round(fusion_age, 1),
                    'stale': fusion_age > 600,
                }
                # If no calib file was given, infer status from freshness
                if not calib_path and fusion_age < 600:
                    result['status'] = 'WARN'
                    result['exit_code'] = 1

            # How many metrology channels have recent data: one table
            # (L1_metrology_measurements) keyed by a `channel` column.
            try:
                rows = conn.execute(
                    "SELECT channel, MAX(timestamp_utc) "
                    "FROM L1_metrology_measurements GROUP BY channel"
                ).fetchall()
            except sqlite3.Error:
                rows = []
            active_channels = sum(
                1 for _ch, ts in rows
                if (a := _iso_age_seconds(ts)) is not None and a < 300
            )
            result['data_freshness']['active_metrology_channels'] = active_channels
            result['data_freshness']['total_metrology_channels'] = len(rows)
        finally:
            conn.close()

    print(json.dumps(result, indent=2))
    sys.exit(result['exit_code'])


# ============================================================================
# Profile and service handlers
# ============================================================================

def _load_config_for_profile(args):
    """Load TOML config, returning (config_dict, config_path)."""
    import toml
    config_path = Path(getattr(args, 'config', '/etc/hf-timestd/timestd-config.toml'))
    if not config_path.exists():
        print(f"Config not found: {config_path}", file=sys.stderr)
        sys.exit(1)
    with open(config_path, 'r') as f:
        return toml.load(f), config_path


def _chain_delay_paths(config_path: Path):
    """(record path, judge publish path) from [timing.offset_judge].

    A missing or unreadable config means the defaults: the CLI must still
    answer on a station whose config is elsewhere.
    """
    from .core import offset_judge
    cfg: dict = {}
    try:
        try:
            import tomllib
            with open(config_path, 'rb') as f:
                full = tomllib.load(f)
        except ModuleNotFoundError:
            import toml
            full = toml.load(str(config_path))
        cfg = (full.get('timing', {}) or {}).get('offset_judge', {}) or {}
    except (OSError, ValueError):
        pass
    record = Path(cfg.get('chain_delay_path') or offset_judge.DEFAULT_CHAIN_DELAY_PATH)
    publish = Path(cfg.get('publish_path') or '/run/hf-timestd/offset_judge.json')
    return record, publish


def _read_json(path: Path):
    """The parsed JSON file, or None when it is missing or unreadable."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _handle_chain_delay(args, parser):
    """Handle 'hf-timestd chain-delay' subcommands.

    The judge owns the record.  seed / accept / relearn only leave a
    request file beside it; the judge acts on its next tick.
    """
    from .core.chain_delay_store import ChainDelayStore

    if not args.chain_delay_command:
        if parser:
            parser.print_help()
        return 1
    record_path, publish_path = _chain_delay_paths(Path(args.config))

    if args.chain_delay_command == 'show':
        record = _read_json(record_path)
        live = _read_json(publish_path)
        block = live.get('chain_delay') if isinstance(live, dict) else None
        if args.json:
            print(json.dumps({'record_path': str(record_path), 'record': record,
                              'judge': block}, indent=2))
            return 0
        if record is None:
            print(f"no record: {record_path} is missing or unreadable")
        else:
            print(f"record file {record_path}:")
            print(json.dumps(record, indent=2))
        if block is not None:
            print(f"judge chain_delay block ({publish_path}):")
            print(json.dumps(block, indent=2))
        return 0

    if args.chain_delay_command == 'seed':
        if args.sigma_ms <= 0 or args.spread_ms <= 0:
            print("chain-delay seed: --sigma-ms and --spread-ms must be > 0",
                  file=sys.stderr)
            return 2
        request = {'action': 'seed',
                   'offset_ns': round(args.offset_ms * 1e6, 3),
                   'sigma_ns': round(args.sigma_ms * 1e6, 3),
                   'spread_ns': round(args.spread_ms * 1e6, 3)}
        what = (f"seed offset {args.offset_ms} ms, sigma {args.sigma_ms} ms, "
                f"spread {args.spread_ms} ms")
    else:
        request = {'action': args.chain_delay_command}
        what = args.chain_delay_command
    request_path = Path(str(record_path) + '.request.json')
    try:
        ChainDelayStore.write_request(request_path, request)
    except OSError as exc:
        print(f"chain-delay: cannot write {request_path}: {exc}", file=sys.stderr)
        return 1
    print(f"requested: {what} ({request_path})")
    print("the judge acts on its next tick")
    return 0


def _build_hf_chain_delay_probe(config, args):
    """The real probe, wired to radiod.  Tests replace this with fakes."""
    from ka9q import RadiodControl
    from .config_utils import resolve_ka9q_status
    from .core.hf_chain_delay_probe import HfChainDelayProbe, ka9q_stream_factory

    control = RadiodControl(resolve_ka9q_status(config, default='239.192.152.141'),
                            client_id='hf-timestd-hfchain')
    return HfChainDelayProbe(control, ka9q_stream_factory())


def _learned_chain_delay_ms(config_path: Path):
    """The stored T6 chain delay in ms, or None.  Read-only: it parses the
    record with the store's own parser and never opens a ChainDelayStore,
    whose load() may move a file aside or rewrite it."""
    from .core.chain_delay_store import ChainDelayRecord

    record_path, _ = _chain_delay_paths(config_path)
    raw = _read_json(record_path)
    if not isinstance(raw, dict) or 'offset_ns' not in raw:
        return None
    try:
        return ChainDelayRecord.from_dict(raw).offset_ns / 1e6
    except (ValueError, KeyError, TypeError):
        return None


def _handle_hf_chain_delay(args):
    """Handle 'hf-timestd hf-chain-delay'.  Returns the exit code."""
    import dataclasses
    from .core.hf_chain_delay_analysis import analyze, format_report
    from .core.hf_chain_delay_probe import HfChainDelayProbe, REFERENCE_LABEL

    config_path = Path(args.config)
    try:
        try:
            import tomllib
            with open(config_path, 'rb') as f:
                config = tomllib.load(f)
        except ModuleNotFoundError:
            import toml
            config = toml.load(str(config_path))
        specs = HfChainDelayProbe.plan_channels(config)
    except (OSError, ValueError) as exc:
        print(f"hf-chain-delay: {exc}", file=sys.stderr)
        return 2

    probe = _build_hf_chain_delay_probe(config, args)
    captures, pair_epochs = probe.run(specs, args.duration_s)
    report = analyze(captures, REFERENCE_LABEL, pair_epochs,
                     _learned_chain_delay_ms(config_path))
    as_json = json.dumps(dataclasses.asdict(report), indent=2)
    if args.json:
        print(as_json)
    else:
        print(format_report(report), end='')
    if args.output:
        try:
            Path(args.output).write_text(as_json + "\n", encoding='utf-8')
        except OSError as exc:
            print(f"hf-chain-delay: cannot write {args.output}: {exc}", file=sys.stderr)
            return 1
    return 0


def _handle_profile(args, parser):
    """Handle 'hf-timestd profile' subcommands."""
    from .service_profile import (
        ServiceProfile, PROFILE_NAMES, PROFILE_DESCRIPTIONS,
        ALL_SERVICES, get_unit_status, apply_profile,
    )

    if not args.profile_command:
        if parser:
            parser.print_help()
        sys.exit(1)

    if args.profile_command == 'list':
        for name in PROFILE_NAMES:
            print(f"  {name:10s} {PROFILE_DESCRIPTIONS[name]}")
        return

    if args.profile_command == 'show':
        config, _ = _load_config_for_profile(args)
        profile = ServiceProfile.from_config(config)
        active = profile.active_services()

        if getattr(args, 'json', False):
            info = profile.summary()
            # Enrich with live systemd state
            for svc, row in info['services'].items():
                row['systemd'] = get_unit_status(row['unit']) if row['unit'] else {}
            print(json.dumps(info, indent=2))
        else:
            print(f"Profile: {profile.profile_name}  ({PROFILE_DESCRIPTIONS[profile.profile_name]})")
            print()
            print(f"  {'SERVICE':<22s} {'ENABLED':>8s}  {'SOURCE':>10s}  {'SYSTEMD UNIT'}")
            print(f"  {'─'*22} {'─'*8}  {'─'*10}  {'─'*38}")
            for svc in ALL_SERVICES:
                enabled = svc in active
                source = 'override' if svc in profile.overrides else (
                    'always' if svc == 'core_recorder' else 'profile')
                unit = profile.summary()['services'][svc]['unit']
                marker = 'on' if enabled else 'off'
                print(f"  {svc:<22s} {marker:>8s}  {source:>10s}  {unit}")
        return

    if args.profile_command == 'set':
        config, config_path = _load_config_for_profile(args)
        new_name = args.name

        # Build profile to show what will change
        old_profile = ServiceProfile.from_config(config)
        old_active = old_profile.active_services()

        # Update config in memory
        if 'services' not in config:
            config['services'] = {}
        config['services']['profile'] = new_name

        new_profile = ServiceProfile.from_config(config)
        new_active = new_profile.active_services()

        added = new_active - old_active
        removed = old_active - new_active

        print(f"Profile: {old_profile.profile_name} -> {new_name}")
        if added:
            print(f"  + enable:  {', '.join(sorted(added))}")
        if removed:
            print(f"  - disable: {', '.join(sorted(removed))}")
        if not added and not removed:
            print(f"  (no change)")

        if args.dry_run:
            print("\n(dry run — no changes applied)")
            return

        # Write updated config
        import toml
        with open(config_path, 'w') as f:
            toml.dump(config, f)
        print(f"\nConfig updated: {config_path}")

        # Apply to systemd
        print("Applying to systemd...")
        actions = apply_profile(new_profile, dry_run=False)
        for unit, action in sorted(actions.items()):
            print(f"  {unit}: {action}")
        return


def _handle_service(args, parser):
    """Handle 'hf-timestd service' subcommands."""
    from .service_profile import (
        ServiceProfile, ALL_SERVICES, SERVICE_UNIT_MAP,
        get_unit_status, apply_profile,
    )

    if not args.service_command:
        if parser:
            parser.print_help()
        sys.exit(1)

    if args.service_command == 'status':
        config, _ = _load_config_for_profile(args)
        profile = ServiceProfile.from_config(config)
        active = profile.active_services()

        rows = []
        for svc in ALL_SERVICES:
            unit = SERVICE_UNIT_MAP.get(svc, '')
            enabled = svc in active
            state = get_unit_status(unit) if unit else {}
            rows.append({
                'service': svc,
                'unit': unit,
                'config_enabled': enabled,
                'active_state': state.get('active_state', ''),
                'sub_state': state.get('sub_state', ''),
            })

        if getattr(args, 'json', False):
            print(json.dumps({'profile': profile.profile_name, 'services': rows}, indent=2))
        else:
            print(f"Profile: {profile.profile_name}")
            print()
            print(f"  {'SERVICE':<22s} {'CONFIG':>7s}  {'STATE':<12s} {'SYSTEMD UNIT'}")
            print(f"  {'─'*22} {'─'*7}  {'─'*12} {'─'*38}")
            for r in rows:
                cfg = 'on' if r['config_enabled'] else 'off'
                st = r['active_state']
                if st == 'active':
                    state_str = f"{st}({r['sub_state']})"
                elif st == 'unknown':
                    state_str = '-'
                else:
                    state_str = st
                print(f"  {r['service']:<22s} {cfg:>7s}  {state_str:<12s} {r['unit']}")
        return

    if args.service_command in ('enable', 'disable'):
        svc_name = args.name.replace('-', '_')
        if svc_name not in ALL_SERVICES:
            print(f"Unknown service: {args.name}", file=sys.stderr)
            print(f"Available: {', '.join(ALL_SERVICES)}", file=sys.stderr)
            sys.exit(1)

        if svc_name == 'core_recorder' and args.service_command == 'disable':
            print("Cannot disable core_recorder — it is always on.", file=sys.stderr)
            sys.exit(1)

        enable = args.service_command == 'enable'
        config, config_path = _load_config_for_profile(args)

        if 'services' not in config:
            config['services'] = {}
        config['services'][svc_name] = enable

        new_profile = ServiceProfile.from_config(config)

        action_word = 'Enabling' if enable else 'Disabling'
        unit = SERVICE_UNIT_MAP.get(svc_name, '')
        print(f"{action_word} {svc_name} ({unit})")

        if args.dry_run:
            print("(dry run — no changes applied)")
            return

        # Write config
        import toml
        with open(config_path, 'w') as f:
            toml.dump(config, f)
        print(f"Config updated: {config_path}")

        # Apply to systemd
        actions = apply_profile(new_profile, dry_run=False)
        for u, a in sorted(actions.items()):
            if u == unit or a.startswith('error'):
                print(f"  {u}: {a}")
        return


def _resolve_log_level(default=logging.INFO):
    """§11 (v0.3): honor HF_TIMESTD_LOG_LEVEL / CLIENT_LOG_LEVEL env vars."""
    import os
    lvl = (os.environ.get('HF_TIMESTD_LOG_LEVEL')
           or os.environ.get('CLIENT_LOG_LEVEL'))
    if not lvl:
        return default
    try:
        return getattr(logging, lvl.upper())
    except AttributeError:
        return default


def _install_sighup_log_handler():
    """§11 (v0.3): SIGHUP re-reads log level env and applies it live."""
    import signal

    def _reload(_signum, _frame):
        new_level = _resolve_log_level()
        root = logging.getLogger()
        root.setLevel(new_level)
        for h in root.handlers:
            h.setLevel(new_level)
        logging.info(f"SIGHUP: log level → {logging.getLevelName(new_level)}")

    signal.signal(signal.SIGHUP, _reload)


def _cmd_data_adopt_netrc(args) -> int:
    """`data adopt-netrc`: one line, and never the credential."""
    from .core.earthdata_auth import adopt_netrc
    try:
        word = adopt_netrc(Path(args.netrc_from), Path(args.netrc_to))
    except OSError as exc:
        print(exc)
        return 1
    print(f"earthdata netrc: {word} ({args.netrc_to})")
    return 1 if word == "refused" else 0


def _ionex_status(ionex_dir, now: float):
    """(report, problems) for the IONEX folder.

    CODE forecasts refresh every 3 h, so the newest file always looks fresh
    and would hide a broken IGS fetch.  The IGS final/rapid files (IGS0OPS*)
    are therefore aged on their own; older than ~3 days is a problem.
    """
    d = Path(ionex_dir)
    files = list(d.glob('*.INX*')) + list(d.glob('*.gz')) + list(d.glob('*.Z'))
    files = list(dict.fromkeys(files))
    problems = []
    if not files:
        return {'status': 'no files (optional; the wd30 mirror is the default '
                          'source, CDDIS needs Earthdata creds)'}, problems
    newest = max(files, key=lambda p: p.stat().st_mtime)
    age_h = (now - newest.stat().st_mtime) / 3600.0
    rep = {'newest': newest.name, 'age_hours': round(age_h, 1), 'count': len(files)}
    if age_h > 72:
        problems.append(f"IONEX newest is {age_h:.0f}h old")
    igs = [p for p in files if p.name.startswith('IGS0OPS')]
    if igs:
        n = max(igs, key=lambda p: p.stat().st_mtime)
        igs_h = (now - n.stat().st_mtime) / 3600.0
        rep.update({'igs_newest': n.name, 'igs_age_hours': round(igs_h, 1)})
        if igs_h > 72:
            problems.append(f"IONEX IGS (final/rapid) newest is {igs_h / 24:.1f} d old; "
                            f"check the IGS fetch")
    else:
        rep['igs_newest'] = None
        problems.append("IONEX: no IGS (final/rapid) files; check the IGS fetch")
    return rep, problems


def _cmd_data_sources(args) -> int:
    """`hf-timestd data sources` — report external data-source health.

    Surfaces, for an operator, whether the space-weather / ionosphere feeds
    are fresh: live (or cached) F10.7/Kp/Ap, the newest IONEX file, and the
    apf107.dat last-entry date. Exits non-zero if anything critical is
    missing/stale so it can double as a quick health probe.
    """
    import json as _json
    import time as _time
    from datetime import datetime, timezone

    report = {}
    problems = []

    # --- space weather ---
    try:
        from .core.space_weather import SpaceWeatherService, F107_MAX_AGE_S, KP_MAX_AGE_S
        sw = SpaceWeatherService.get_instance(cache_dir=args.cache_dir)
        if args.refresh:
            sw.refresh()
        st = sw.get_stats()
        report['space_weather'] = st
        if st.get('f107') is None:
            problems.append("no F10.7 available")
        elif st.get('f107_stale'):
            problems.append("F10.7 stale")
        if st.get('kp') is None:
            problems.append("no Kp available")
        elif st.get('kp_stale'):
            problems.append("Kp stale")
    except Exception as e:
        report['space_weather'] = {'error': str(e)}
        problems.append(f"space_weather: {e}")

    # --- IONEX (newest file age, and newest IGS file age) ---
    try:
        ix_report, ix_problems = _ionex_status(args.ionex_dir, _time.time())
        report['ionex'] = ix_report
        problems.extend(ix_problems)
    except Exception as e:
        report['ionex'] = {'error': str(e)}

    # --- IRI indices (apf107.dat last entry) ---
    try:
        from pathlib import Path
        apf = Path(args.apf107)
        if apf.is_file():
            last = apf.read_text().splitlines()[-1].split()
            yy, mm, dd = int(last[0]), int(last[1]), int(last[2])
            last_date = datetime(2000 + yy, mm, dd, tzinfo=timezone.utc)
            age_d = (datetime.now(timezone.utc) - last_date).days
            report['iri_indices'] = {'apf107_last': last_date.date().isoformat(),
                                     'age_days': age_d}
            if age_d > 14:
                problems.append(f"apf107.dat last entry {age_d}d old")
        else:
            report['iri_indices'] = {'status': f'{apf} not found'}
    except Exception as e:
        report['iri_indices'] = {'error': str(e)}

    # --- raytracing capability (PHaRLAP/pyLAP) — client self-report ---
    # Stand-alone diagnosis: the client reports whether numerical raytracing is
    # live without needing sigmond. Raytracing is optional/advisory, so a
    # missing capability is informational, never a "problem".
    try:
        import os as _os
        rt = {}
        try:
            import pylap.raytrace_2d  # noqa: F401
            rt['pylap'] = True
        except Exception:
            rt['pylap'] = False
        pharlap_home = _os.environ.get('PHARLAP_HOME', '/opt/pharlap_4.7.4')
        rt['pharlap_home'] = pharlap_home
        rt['pharlap'] = (Path(pharlap_home) / 'lib').is_dir()
        rt['available'] = bool(rt['pylap'] and rt['pharlap'])
        report['raytrace'] = rt
    except Exception as e:
        report['raytrace'] = {'error': str(e)}

    report['problems'] = problems

    if args.json:
        print(_json.dumps(report, indent=2, default=str))
    else:
        sw = report.get('space_weather', {})
        print("External data sources")
        print("─────────────────────")
        print(f"  F10.7 : {sw.get('f107')} sfu  [{sw.get('f107_source')}]"
              f"{'  STALE' if sw.get('f107_stale') else ''}")
        print(f"  Kp    : {sw.get('kp')}  [{sw.get('kp_source')}]"
              f"{'  STALE' if sw.get('kp_stale') else ''}")
        print(f"  Ap    : {sw.get('ap')}  [{sw.get('ap_source')}]")
        ix = report.get('ionex', {})
        print(f"  IONEX : {ix.get('newest', ix.get('status', ix.get('error', '?')))}"
              + (f"  ({ix['age_hours']}h old, {ix['count']} files)" if 'age_hours' in ix else ""))
        if 'igs_newest' in ix:
            print(f"  IGS   : {ix['igs_newest'] or 'none'}"
                  + (f"  ({ix['igs_age_hours']}h old)" if 'igs_age_hours' in ix else ""))
        ii = report.get('iri_indices', {})
        print(f"  IRI   : apf107 last {ii.get('apf107_last', ii.get('status', ii.get('error', '?')))}"
              + (f"  ({ii['age_days']}d old)" if 'age_days' in ii else ""))
        rt = report.get('raytrace', {})
        if rt.get('available'):
            rt_txt = "available (pyLAP + PHaRLAP)"
        elif rt.get('pharlap') and not rt.get('pylap'):
            rt_txt = "PHaRLAP present but pyLAP not built — run scripts/ensure-pylap.sh"
        elif rt.get('pylap') and not rt.get('pharlap'):
            rt_txt = "pyLAP built but PHaRLAP not staged"
        elif 'error' in rt:
            rt_txt = rt['error']
        else:
            rt_txt = "geometric fallback (PHaRLAP not staged — optional)"
        print(f"  Raytrace: {rt_txt}")
        if problems:
            print("\n  PROBLEMS: " + "; ".join(problems))
        else:
            print("\n  All sources OK.")

    return 1 if problems else 0


def _cmd_raytrace(args) -> int:
    """`hf-timestd raytrace <station> <freq_mhz>` — advisory 2-D ray trace.

    Drives the PHaRLAP/pyLAP engine (or the spherical-hop geometric fallback
    when PHaRLAP is not staged) and prints the propagation modes that close on
    this receiver. This is the operator-facing handle on the physics overlay
    documented in docs/PHARLAP_RAYTRACING.md — it never touches the timing
    feed, it only reports what the ionosphere should be doing.
    """
    import json as _json
    from datetime import datetime, timezone
    from pathlib import Path

    station = args.station.upper()

    # --- resolve UTC time ---
    if args.time:
        try:
            utc = datetime.fromisoformat(args.time)
            if utc.tzinfo is None:
                utc = utc.replace(tzinfo=timezone.utc)
            utc = utc.astimezone(timezone.utc)
        except ValueError as e:
            print(f"Bad --time '{args.time}': {e}", file=sys.stderr)
            return 2
    else:
        utc = datetime.now(timezone.utc)

    # --- resolve receiver coordinates: CLI overrides, then config ---
    rx_lat, rx_lon = args.rx_lat, args.rx_lon
    if rx_lat is None or rx_lon is None:
        cfg_path = Path(args.config)
        if cfg_path.exists():
            try:
                import toml
                cfg = toml.load(cfg_path).get('station', {})
                if rx_lat is None:
                    rx_lat = cfg.get('latitude')
                if rx_lon is None:
                    rx_lon = cfg.get('longitude')
                # fall back to grid square if lat/lon absent or zero
                if (not rx_lat or not rx_lon) and cfg.get('grid_square'):
                    from .core.transmission_time_solver import grid_to_latlon
                    glat, glon = grid_to_latlon(cfg['grid_square'])
                    rx_lat = rx_lat or glat
                    rx_lon = rx_lon or glon
            except Exception as e:
                print(f"Could not read receiver coords from {cfg_path}: {e}",
                      file=sys.stderr)
    if not rx_lat or not rx_lon:
        print("No receiver coordinates — pass --rx-lat/--rx-lon or set "
              "[station] latitude/longitude (or grid_square) in the config.",
              file=sys.stderr)
        return 2

    from .core.raytrace_engine import RaytraceEngine
    engine = RaytraceEngine.build(receiver_lat=float(rx_lat),
                                  receiver_lon=float(rx_lon))
    result = engine.compute_modes(station, float(args.frequency), utc,
                                  max_hops=args.max_hops)

    out = {
        'station': result.station,
        'frequency_mhz': result.frequency_mhz,
        'utc': result.utc_time.isoformat(),
        'receiver': {'lat': float(rx_lat), 'lon': float(rx_lon)},
        'source': result.source,
        'iri_foF2_mhz': round(result.iri_foF2_mhz, 3),
        'iri_hmF2_km': round(result.iri_hmF2_km, 1),
        'available': engine.is_available(),
        'modes': [
            {
                'mode': m.mode_label,
                'n_hops': m.n_hops,
                'group_delay_ms': round(m.group_delay_ms, 3),
                'launch_elev_deg': round(m.launch_elev_deg, 2),
                'ground_range_km': round(m.ground_range_km, 1),
                'apogee_km': round(m.apogee_km, 1),
                'confidence': m.confidence,
            }
            for m in result.modes
        ],
    }

    if args.json:
        print(_json.dumps(out, indent=2))
        return 0

    print(f"Ray trace: {station} → RX ({rx_lat:.3f}, {rx_lon:.3f})  "
          f"{result.frequency_mhz:.3f} MHz  {out['utc']}")
    src = "PHaRLAP (pyLAP + IRI-2020)" if result.source == 'pharlap' \
        else "geometric fallback (PHaRLAP not staged)"
    print(f"Source: {src}")
    if result.source == 'pharlap':
        print(f"IRI: foF2 {result.iri_foF2_mhz:.2f} MHz, "
              f"hmF2 {result.iri_hmF2_km:.0f} km")
    print("─" * 72)
    if not result.modes:
        print("  No modes closed on the receiver (likely above MUF / absorbed).")
        return 0
    print(f"  {'mode':5s} {'hops':>4s} {'grp delay':>11s} {'elev':>7s} "
          f"{'gnd range':>11s} {'apogee':>8s}")
    for m in result.modes:
        print(f"  {m.mode_label:5s} {m.n_hops:>4d} "
              f"{m.group_delay_ms:>9.2f}ms {m.launch_elev_deg:>6.1f}° "
              f"{m.ground_range_km:>9.0f}km {m.apogee_km:>6.0f}km")
    if result.source == 'geometric':
        print("\n  (confidence 0 — install PHaRLAP/pyLAP for refined modes; "
              "see docs/PHARLAP_RAYTRACING.md)")
    return 0


def cmd_clean_stale_rings(args) -> int:
    """Remove foreign-owned hot-ring SysV segments at this host's ring keys.

    A SysV shm segment can be removed only by its owner uid (or root); group
    membership does NOT grant removal.  So a ring segment created by another
    user (e.g. a stale ``radio`` segment left at an hf-timestd ring key) is a
    permanent landmine: the recorder runs as ``timestd`` and cannot reclaim it
    to recreate a correctly-sized ring, so the metrology consumer silently
    starves and L1 freezes.  This command — run as root from the recorder's
    ExecStartPre — clears such foreign-owned segments so the recorder always
    creates fresh, self-owned rings.  Segments already owned by the expected
    user are left alone (the recorder adopts/recreates its own).
    """
    import pwd
    import sysv_ipc
    from .core.ring_buffer import ring_key_for_channel

    config_path = Path(getattr(args, 'config', '/etc/hf-timestd/timestd-config.toml'))
    owner = getattr(args, 'owner', 'timestd')
    dry_run = getattr(args, 'dry_run', False)

    try:
        expected_uid = pwd.getpwnam(owner).pw_uid
    except KeyError:
        print(f"clean-stale-rings: unknown user '{owner}'", file=sys.stderr)
        return 2

    try:
        import tomllib
        with open(config_path, 'rb') as f:
            cfg = tomllib.load(f)
    except ModuleNotFoundError:
        import toml
        cfg = toml.load(str(config_path))
    except OSError as exc:
        # Don't block recorder start on a config read hiccup.
        print(f"clean-stale-rings: cannot read {config_path}: {exc}", file=sys.stderr)
        return 0

    recorder = cfg.get('recorder', {}) or {}
    descriptions = []
    for group in (recorder.get('channel_group', {}) or {}).values():
        for ch in (group.get('channels', []) or []):
            if ch.get('description'):
                descriptions.append(ch['description'])
    for ch in (recorder.get('channels', []) or []):       # legacy flat form
        if ch.get('description'):
            descriptions.append(ch['description'])

    removed = 0
    for desc in descriptions:
        key = ring_key_for_channel(desc)
        try:
            seg = sysv_ipc.SharedMemory(key, flags=0)
        except sysv_ipc.ExistentialError:
            continue                                      # nothing there
        if seg.uid == expected_uid:
            continue                                      # ours — leave it
        info = (f"{desc} key=0x{key & 0xffffffff:08x} owned by uid={seg.uid} "
                f"(expected {owner}={expected_uid}), {seg.size} bytes")
        if dry_run:
            print(f"[dry-run] would remove {info}")
            continue
        try:
            seg.remove()
            removed += 1
            print(f"removed foreign-owned ring segment: {info}")
        except (sysv_ipc.PermissionsError, OSError) as exc:
            print(f"FAILED to remove {info}: {exc} (run as root)", file=sys.stderr)

    print(f"clean-stale-rings: {removed} foreign-owned ring segment(s) removed; "
          f"{len(descriptions)} channel(s) checked")
    return 0


def cmd_shm_init(args) -> int:
    """Eagerly create/repair the chrony refclock SHM segments (as root).

    Run from ExecStartPre (`+` prefix) of timestd-fusion,
    timestd-core-recorder AND chronyd, so the segments are always
    <owner>:0666 regardless of which service wins the boot race.  See
    hf_timestd.core.chrony_shm.ensure_segments for the full story.
    """
    import pwd

    owner = getattr(args, 'owner', 'timestd')
    try:
        pw = pwd.getpwnam(owner)
    except KeyError:
        print(f"shm-init: unknown user '{owner}'", file=sys.stderr)
        return 2

    try:
        units = [int(u) for u in args.units.split(',')]
    except ValueError:
        print(f"shm-init: bad --units '{args.units}' (want e.g. 0,1,2,3)",
              file=sys.stderr)
        return 2

    try:
        from .core.chrony_shm import ensure_segments, SHM_KEY_BASE
    except ImportError as exc:
        print(f"shm-init: {exc}", file=sys.stderr)
        return 3

    failed = 0
    for unit, status in ensure_segments(units, pw.pw_uid, pw.pw_gid):
        print(f"shm-init: SHM unit {unit} "
              f"(key=0x{SHM_KEY_BASE + unit:08x}): {status}")
        if status.startswith('ERROR'):
            failed += 1
    return 1 if failed else 0


def _handle_events(args, parser):
    """`events run`: one keeper pass.  Exit 2 on a bad config; 0 otherwise,
    transport failures included (the next timer pass retries)."""
    if getattr(args, 'events_command', None) != 'run':
        parser.print_help()
        return 1
    import tomllib
    from datetime import datetime, timezone
    from .events import keeper
    try:
        with open(args.config, 'rb') as f:
            cfg = keeper.validate_config(tomllib.load(f))
    except (OSError, ValueError, keeper.ConfigError) as exc:
        print(f"events: config {args.config}: {exc}", file=sys.stderr)
        return 2
    for line in keeper.run_once(cfg, datetime.now(timezone.utc), keeper.RsyncTransport(cfg)):
        print(line)
    return 0


# Limits from what F16 does to a measurement (f16-check-limits, 2026-11-15).
# Rounding 30 dB under the floor lifts the noise by 0.004 dB; a phase error
# 0.03 of the block's thermal phase noise is the same -30 dB on the carrier.
# A chunk judges its passband-mean error and its phase ratio; one written
# before those existed falls back to its worst-bin error (never under the
# mean) and leaves its phase unjudged, since a flat mrad limit fails every
# deep fade.
F16_ERR_LIMIT_DB = -30.0
F16_DPHI_RATIO_LIMIT = 0.03


def _f16_collect(data_root: Path, days: int):
    """Tally F16 sidecars per channel over the last `days` UTC day directories."""
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc)
    wanted = {(today - timedelta(days=i)).strftime('%Y%m%d') for i in range(days)}
    channels = {}
    for sidecar in sorted((data_root / 'raw_buffer').glob('*/*/*.json')):
        if sidecar.parent.name not in wanted:
            continue
        try:
            meta = json.loads(sidecar.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        ch = channels.setdefault(sidecar.parent.parent.name, {
            'f16_chunks': 0, 'fallbacks': 0, 'not_measured': 0,
            'phase_unjudged': 0, 'failed_chunks': 0,
            'worst_err_over_floor_db': None, 'worst_err_over_floor_db_mean': None,
            'worst_carrier_dphi_rms_mrad': None,
            'worst_carrier_dphi_over_thermal_rms': None})
        if meta.get('f16_fallback'):
            ch['fallbacks'] += 1
        if meta.get('dtype') != 'complex-f16':
            continue
        ch['f16_chunks'] += 1
        chk = meta.get('f16_check') or {}
        err = _f16_metric(chk.get('err_over_floor_db_max'))
        err_mean = _f16_metric(chk.get('err_over_floor_db_mean'))
        dphi = _f16_metric(chk.get('carrier_dphi_rms_mrad'))
        ratio = _f16_metric(chk.get('carrier_dphi_over_thermal_rms'))
        judged_err = err_mean if err_mean is not None else err
        if judged_err is None or (ratio is None and dphi is None):
            ch['not_measured'] += 1
        if ratio is None and dphi is not None:
            ch['phase_unjudged'] += 1
        if (judged_err is not None and judged_err > F16_ERR_LIMIT_DB) or \
                (ratio is not None and ratio > F16_DPHI_RATIO_LIMIT):
            ch['failed_chunks'] += 1
        for key, v in (('worst_err_over_floor_db', err),
                       ('worst_err_over_floor_db_mean', err_mean),
                       ('worst_carrier_dphi_rms_mrad', dphi),
                       ('worst_carrier_dphi_over_thermal_rms', ratio)):
            if v is not None:
                w = ch[key]
                ch[key] = v if w is None else max(w, v)
    # A channel whose chunks all fell back to complex64 stays in the report:
    # a strong-signal channel is exactly what the trial probes.
    return {name: ch for name, ch in channels.items()
            if ch['f16_chunks'] or ch['fallbacks']}


def _f16_metric(value):
    """A finite float, or None: NaN, inf and non-numbers count as not measured."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _f16_verdict(ch) -> str:
    if ch['failed_chunks']:
        return 'FAIL'
    if ch['f16_chunks'] == 0:
        return 'FALLBACK'
    if ch['f16_chunks'] == ch['not_measured']:
        return 'NOT MEASURED'
    return 'PASS'


def _cmd_f16_report(args) -> int:
    """`archive f16-report`: 0 PASS, 1 FAIL (a channel failed, was never
    measured, or only fell back to complex64), 2 neither F16 chunks nor
    fallbacks in the window."""
    channels = _f16_collect(Path(args.data_root), args.days)
    for ch in channels.values():
        ch['verdict'] = _f16_verdict(ch)
    if not channels:
        overall, rc = 'NO F16 CHUNKS', 2
    elif all(c['verdict'] == 'PASS' for c in channels.values()):
        overall, rc = 'PASS', 0
    else:
        overall, rc = 'FAIL', 1
    if args.json:
        print(json.dumps({'days': args.days, 'limits': {
            'err_over_floor_db_mean': F16_ERR_LIMIT_DB,
            'carrier_dphi_over_thermal_rms': F16_DPHI_RATIO_LIMIT},
            'channels': channels, 'verdict': overall}, indent=2))
        return rc
    fmt = lambda v, f: '-' if v is None else f % v
    print(f"F16 archive check, last {args.days} UTC day(s) "
          f"(limits: err <= {F16_ERR_LIMIT_DB:g} dB over floor, passband mean; "
          f"dphi <= {F16_DPHI_RATIO_LIMIT:g} of thermal phase noise)")
    for name, c in sorted(channels.items()):
        err = c['worst_err_over_floor_db_mean']
        err_s = (f"err={fmt(c['worst_err_over_floor_db'], '%.1f')} dB (worst bin)"
                 if err is None else f"err={err:.1f} dB")
        print(f"{name:<14} f16={c['f16_chunks']:<5} fallbacks={c['fallbacks']:<3} "
              f"not_measured={c['not_measured']:<4} failed={c['failed_chunks']:<3} "
              f"{err_s}  dphi/thermal="
              f"{fmt(c['worst_carrier_dphi_over_thermal_rms'], '%.4f')}  "
              f"{c['verdict']}"
              + (f"  ({c['phase_unjudged']} older chunks: phase unjudged, "
                 f"flat dphi {fmt(c['worst_carrier_dphi_rms_mrad'], '%.2f')} mrad)"
                 if c['phase_unjudged'] else ''))
    print(f"Overall: {overall}")
    return rc


def _add_f16_report_args(p):
    p.add_argument('--days', type=int, default=3,
        help='Look back this many UTC day directories, ending today (default 3)')
    p.add_argument('--data-root', default='/var/lib/timestd',
        help='Data root directory (default /var/lib/timestd)')
    p.add_argument('--json', action='store_true',
        help='Print a JSON object instead of the table')


def f16_report_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='hf-timestd archive f16-report')
    _add_f16_report_args(parser)
    return _cmd_f16_report(parser.parse_args(argv))


def _cmd_archive_run(args) -> int:
    """`archive run`: one archiver pass (timestd-archive.service).  0 unless
    the drive errored; an absent drive is not a failure."""
    from . import archiver
    st = archiver.run(config_path=Path(args.config), data_root=Path(args.data_root),
                      dry_run=args.dry_run)
    if args.dry_run:
        print(json.dumps(st, indent=2, sort_keys=True))
    return 1 if st.get('state') == 'error' else 0


def _cmd_archive_status(args) -> int:
    """`archive status`: the last run's status document."""
    from . import archiver
    try:
        st = json.loads(archiver.STATUS_PATH.read_text())
    except (OSError, ValueError):
        print('no archiver run recorded yet')
        return 1
    if args.json:
        print(json.dumps(st, indent=2, sort_keys=True))
        return 0
    print(f"last run {st.get('run_utc')}: {st.get('state')}, copied {st.get('copied')}, "
          f"behind {st.get('behind')}, failures {st.get('failures')}")
    for ch, v in sorted((st.get('channels') or {}).items()):
        print(f"  {ch:<14} {v['days']:>4} days  {v['oldest']} to {v['newest']}  "
              f"{v['bytes'] / 1e9:8.1f} GB  {v['dtype']}")
    if st.get('last_error'):
        print(f"  last error: {st['last_error']}")
    return 0


def _handle_archive(args, parser):
    if getattr(args, 'archive_command', None) == 'f16-report':
        return _cmd_f16_report(args)
    if getattr(args, 'archive_command', None) == 'run':
        return _cmd_archive_run(args)
    if getattr(args, 'archive_command', None) == 'status':
        return _cmd_archive_status(args)
    if getattr(args, 'archive_command', None) == 'export-f32':
        from . import archiver
        from datetime import datetime, timezone
        parse = lambda s: datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc)
        n = archiver.export_f32(Path(args.from_root), Path(args.to), args.channel,
                                parse(args.start), parse(args.end))
        print(f"wrote {n} F32 chunk(s) of {args.channel} to {args.to}")
        return 0 if n else 1
    parser.print_help()
    return 1


def main(argv=None):
    """Main entry point for hf-timestd command"""
    # Quiet stderr for sigmond client-contract subcommands so they emit
    # exactly one JSON document on stdout and nothing on stderr unless
    # something is wrong.  This must run before any logging.info() calls.
    _contract_quiet = any(arg in ('inventory', 'validate', 'storage') for arg in sys.argv[1:3])

    # §11: startup log level from env (overrides hard-coded INFO default).
    _env_level = _resolve_log_level(default=logging.INFO)

    # Configure logging to show INFO level and above
    # Force level on root logger in case it was already configured
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.WARNING if _contract_quiet else _env_level)

    # Add handler if none exists
    if not root_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(levelname)s:%(name)s:%(message)s'))
        root_logger.addHandler(handler)
    else:
        # Set level on existing handlers too
        for handler in root_logger.handlers:
            handler.setLevel(logging.WARNING if _contract_quiet else _env_level)

    if not _contract_quiet:
        logging.info("✓ Logging configured at INFO level")
    
    parser = argparse.ArgumentParser(
        description='hf-timestd',
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    
    # Create subparsers for different commands
    subparsers = parser.add_subparsers(dest='command', help='Command to run')
    
    # Version command
    version_parser = subparsers.add_parser('version',
        help='Show hf-timestd version and component info')
    version_parser.add_argument('--json', action='store_true',
        help='Machine-readable JSON output (for wsprdaemon components.ini)')

    # Inventory command — sigmond client-contract surface
    inventory_parser = subparsers.add_parser('inventory',
        help='Emit machine-readable inventory of hf-timestd instances (for sigmond)')
    inventory_parser.add_argument('--json', action='store_true', default=True,
        help='JSON output (default and only mode)')
    inventory_parser.add_argument('--config', '-c',
        help='Configuration file path (default: $TIMESTD_CONFIG or /etc/hf-timestd/timestd-config.toml)')

    # Validate command — sigmond client-contract surface
    validate_parser = subparsers.add_parser('validate',
        help='Self-validate every hf-timestd instance configuration (for sigmond)')
    validate_parser.add_argument('--json', action='store_true', default=True,
        help='JSON output (default and only mode)')
    validate_parser.add_argument('--config', '-c',
        help='Configuration file path (default: $TIMESTD_CONFIG or /etc/hf-timestd/timestd-config.toml)')
    
    # Quality command — sigmond client-contract surface (runtime data)
    quality_parser = subparsers.add_parser('quality',
        help='Emit per-recorder StreamQuality snapshot (for sigmond)')
    quality_parser.add_argument('--json', action='store_true', default=True,
        help='JSON output (default and only mode)')
    quality_parser.add_argument('--snapshot-path',
        help='Path to the snapshot file (default: /run/hf-timestd/quality.json)')

    # Config command — CLIENT-CONTRACT §14 JSON-roundtrip surface.
    # Sigmond's in-TUI Textual wizard needs `show --json` + `apply
    # --json -`.  hf-timestd had no `config` subcommand at all before
    # this; whiptail / $EDITOR were the only edit surfaces.
    config_parser = subparsers.add_parser('config',
        help='Config show/apply (sigmond client-contract §14)')
    config_sub = config_parser.add_subparsers(dest='config_command')

    config_show_p = config_sub.add_parser('show',
        help='Emit current config (TOML→JSON) on stdout')
    config_show_p.add_argument('--json', action='store_true', default=True)
    config_show_p.add_argument('--defaults', action='store_true',
        help='(accepted for forward-compat; currently a no-op)')
    config_show_p.add_argument('--config', '-c',
        help='Configuration file path (default: $TIMESTD_CONFIG or /etc/hf-timestd/timestd-config.toml)')

    config_apply_p = config_sub.add_parser('apply',
        help='Apply a JSON payload (from stdin) to the config')
    config_apply_p.add_argument('--json', action='store_true', default=True)
    config_apply_p.add_argument('input', nargs='?', default='-',
        help='JSON payload path or `-` for stdin (default)')
    config_apply_p.add_argument('--config', '-c',
        help='Configuration file path (default: $TIMESTD_CONFIG or /etc/hf-timestd/timestd-config.toml)')

    # Status command (machine-readable health check)
    status_parser = subparsers.add_parser('status',
        help='Show pipeline health status (machine-readable JSON)',
        description='''
Query the current health of the hf-timestd pipeline.

Reads the latest calibration JSON file (if it exists) and checks data
freshness across all pipeline stages.  Returns a JSON document suitable
for wsprdaemon's wd-ctl status or Nagios-style monitoring.

Exit codes:
  0  OK — pipeline healthy, calibration usable
  1  WARN — pipeline running but calibration not yet usable
  2  CRIT — pipeline stale or not running
''',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    status_parser.add_argument('--calib-file',
        help='Path to calibration JSON file to check')
    status_parser.add_argument('--data-root',
        default='/var/lib/timestd',
        help='Data root directory (checks SQLite store freshness)')
    status_parser.add_argument('--json', action='store_true', default=True,
        help='JSON output (default)')
    
    # Daemon command
    daemon_parser = subparsers.add_parser('daemon', help='Run recorder daemon')
    daemon_parser.add_argument('--config', '-c', help='Configuration file path')
    daemon_parser.add_argument('--debug', '-d', action='store_true', help='Enable DEBUG logging')
    
    # Discover command
    discover_parser = subparsers.add_parser('discover', help='Discover available channels')
    discover_parser.add_argument('--config', '-c', help='Configuration file path')
    discover_parser.add_argument('--radiod', '-r', help='RadioD address for discovery')
    discover_parser.add_argument('--debug', '-d', action='store_true', help='Enable DEBUG logging')

    # Clean foreign-owned hot-ring SysV segments (recorder ExecStartPre, as root)
    clean_rings_parser = subparsers.add_parser(
        'clean-stale-rings',
        help='Remove foreign-owned hot-ring SysV segments so the recorder can '
             'create fresh, self-owned rings (run as root before the recorder)')
    clean_rings_parser.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml', help='Configuration file path')
    clean_rings_parser.add_argument('--owner', default='timestd',
        help='Expected ring owner (service user); segments owned by anyone else are removed')
    clean_rings_parser.add_argument('--dry-run', action='store_true',
        help='Report what would be removed without removing')

    # Eager chrony-SHM segment creation/repair (writer+chronyd ExecStartPre, as root)
    shm_init_parser = subparsers.add_parser(
        'shm-init',
        help='Create (or repair in place) the chrony refclock SHM segments '
             'as <owner>:0666 so writers and chronyd can never race each '
             'other into root:0600 segments (run as root before either)')
    shm_init_parser.add_argument('--units', default='0,1,2,3',
        help='Comma-separated SHM unit numbers to claim (default: 0,1,2,3)')
    shm_init_parser.add_argument('--owner', default='timestd',
        help='Owner user for the segments (the writer service user)')

    # Create channels command
    create_parser = subparsers.add_parser('create-channels', help='Create channels in radiod')
    create_parser.add_argument('--config', '-c', help='Configuration file path')
    create_parser.add_argument('--debug', '-d', action='store_true', help='Enable DEBUG logging')

    # Raytrace command — PHaRLAP/pyLAP 2-D ray trace for one station/frequency.
    # Advisory physics overlay (see docs/PHARLAP_RAYTRACING.md). Falls back to
    # spherical-hop geometry when PHaRLAP/pyLAP is not staged on the host.
    raytrace_parser = subparsers.add_parser(
        'raytrace',
        help='PHaRLAP 2-D ray trace: predict propagation modes for a station/frequency',
        description='''\
Run a PHaRLAP (pyLAP) 2-D ray trace from a time-standard transmitter to this
receiver and print the propagation modes that close on the receiver, with
their hop count, launch elevation, apogee, ground range and group delay.

Requires PHaRLAP + pyLAP staged on the host (check `hf-timestd data sources`).
Without them, prints the spherical-hop geometric fallback (source=geometric).
See docs/PHARLAP_RAYTRACING.md for the model and worked examples.

Examples:
  hf-timestd raytrace WWV 10.0
  hf-timestd raytrace WWVH 15.0 --time 2026-06-22T07:30 --json
  hf-timestd raytrace BPM 10.0 --rx-lat 38.94 --rx-lon -92.12
''',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    raytrace_parser.add_argument('station',
        help='Transmitter: WWV, WWVH, or BPM')
    raytrace_parser.add_argument('frequency', type=float,
        help='Carrier frequency in MHz (e.g. 10.0)')
    raytrace_parser.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Config file for receiver coordinates (TOML)')
    raytrace_parser.add_argument('--rx-lat', type=float, default=None,
        help='Receiver latitude (deg); overrides config')
    raytrace_parser.add_argument('--rx-lon', type=float, default=None,
        help='Receiver longitude (deg); overrides config')
    raytrace_parser.add_argument('--time', default=None,
        help='UTC time ISO8601 (e.g. 2026-06-22T07:30); default now')
    raytrace_parser.add_argument('--max-hops', type=int, default=3,
        help='Maximum hop count to search (default 3)')
    raytrace_parser.add_argument('--json', action='store_true',
        help='Emit JSON instead of a table')

    # Data management command
    data_parser = subparsers.add_parser('data', help='Manage recorded data')
    data_subparsers = data_parser.add_subparsers(dest='data_command', help='Data management command')
    
    # Data summary
    summary_parser = data_subparsers.add_parser('summary', help='Show data storage summary')
    summary_parser.add_argument('--config', '-c', default='/etc/signal-recorder/config.toml',
                               help='Configuration file path')
    summary_parser.add_argument('--dev', action='store_true', help='Use development paths')

    # External data-source status (space weather, IONEX, IRI indices)
    sources_parser = data_subparsers.add_parser(
        'sources', help='Show external data-source health (space weather, IONEX, IRI)')
    sources_parser.add_argument('--json', action='store_true',
                                help='Emit machine-readable JSON')
    sources_parser.add_argument('--refresh', action='store_true',
                                help='Do a live space-weather fetch instead of reading cache only')
    sources_parser.add_argument('--ionex-dir', default='/var/lib/timestd/ionex',
                                help='IONEX directory')
    sources_parser.add_argument('--cache-dir', default='/var/lib/timestd/iono_cache',
                                help='Iono cache directory')
    sources_parser.add_argument('--apf107', default='/opt/pharlap_4.7.4/dat/iri2020/apf107.dat',
                                help='PHaRLAP/IRI apf107.dat path')

    # One-time credential adoption after the IONEX fetcher moved from hamsci-physics
    adopt_parser = data_subparsers.add_parser(
        'adopt-netrc', help="Copy hamsci-physics's Earthdata netrc to hf-timestd's path")
    adopt_parser.add_argument('--from', dest='netrc_from', default='/etc/hamsci-physics/earthdata-netrc',
                              help='Source netrc')
    adopt_parser.add_argument('--to', dest='netrc_to', default='/etc/hf-timestd/earthdata-netrc',
                              help='Destination netrc')

    # Clean data
    clean_data_parser = data_subparsers.add_parser('clean-data', help='Delete RTP recordings')
    clean_data_parser.add_argument('--config', '-c', default='/etc/signal-recorder/config.toml',
                                   help='Configuration file path')
    clean_data_parser.add_argument('--dry-run', action='store_true',
                                   help='Show what would be deleted without deleting')
    clean_data_parser.add_argument('--yes', '-y', action='store_true',
                                   help='Skip confirmation prompts')
    clean_data_parser.add_argument('--dev', action='store_true', help='Use development paths')
    
    # Clean analytics
    clean_analytics_parser = data_subparsers.add_parser('clean-analytics', 
                                                         help='Delete analytics (can be regenerated)')
    clean_analytics_parser.add_argument('--config', '-c', default='/etc/signal-recorder/config.toml',
                                        help='Configuration file path')
    clean_analytics_parser.add_argument('--dry-run', action='store_true',
                                        help='Show what would be deleted without deleting')
    clean_analytics_parser.add_argument('--yes', '-y', action='store_true',
                                        help='Skip confirmation prompts')
    clean_analytics_parser.add_argument('--dev', action='store_true', help='Use development paths')
    
    # Clean uploads
    clean_uploads_parser = data_subparsers.add_parser('clean-uploads', help='Clear upload queue')
    clean_uploads_parser.add_argument('--config', '-c', default='/etc/signal-recorder/config.toml',
                                      help='Configuration file path')
    clean_uploads_parser.add_argument('--dry-run', action='store_true',
                                      help='Show what would be deleted without deleting')
    clean_uploads_parser.add_argument('--yes', '-y', action='store_true',
                                      help='Skip confirmation prompts')
    clean_uploads_parser.add_argument('--dev', action='store_true', help='Use development paths')
    
    # Clean all
    clean_all_parser = data_subparsers.add_parser('clean-all', 
                                                   help='Delete all RTP data, analytics, and uploads')
    clean_all_parser.add_argument('--config', '-c', default='/etc/signal-recorder/config.toml',
                                  help='Configuration file path')
    clean_all_parser.add_argument('--dry-run', action='store_true',
                                  help='Show what would be deleted without deleting')
    clean_all_parser.add_argument('--yes', '-y', action='store_true',
                                  help='Skip confirmation prompts')
    clean_all_parser.add_argument('--dev', action='store_true', help='Use development paths')
    
    # GRAPE command group
    # Calibrate command (wsprdaemon integration)
    calibrate_parser = subparsers.add_parser('calibrate',
        help='Run fusion service with JSON calibration output (wsprdaemon integration)',
        description='''\
Run the multi-broadcast fusion engine and write a JSON calibration file
that wsprdaemon's wd-ka9q-record service reads to align wav start times.

IMPORTANT: This command runs the FUSION layer only (step 5 of the
hf-timestd pipeline).  The upstream services must already be running:
  1. timestd-core-recorder  — IQ capture from radiod
  2. timestd-metrology@*    — per-channel tone detection → L1 HDF5
  3. timestd-l2-calibration — cross-station calibration → L2 HDF5
  4. timestd-physics         — propagation model (optional but recommended)

If you are deploying hf-timestd for the first time, install the full
service suite first (see docs/INTEGRATION.md), then add --calib-file to
the existing timestd-fusion.service unit, OR use this subcommand as a
separate systemd service that reads the same data root.

The calibration file is written atomically (tmp + rename) so readers never
see a partial write.  On SIGTERM the file is removed so consumers do not
read stale data after shutdown.

Example wsprdaemon systemd unit:
  ExecStart=/opt/wsprdaemon/python/bin/python3 -m hf_timestd calibrate \\
      --config /etc/hf-timestd/timestd-config.toml \\
      --calib-file /run/wsprdaemon/KA9Q_0/hftime.json

Health check:
  hf-timestd status --calib-file /run/wsprdaemon/KA9Q_0/hftime.json
''',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    calibrate_parser.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path (TOML)')
    calibrate_parser.add_argument('--calib-file', required=True,
        help='Path to JSON calibration output file (e.g. /run/wsprdaemon/KA9Q_0/hftime.json)')
    calibrate_parser.add_argument('--data-root',
        default='/var/lib/timestd',
        help='Data root directory for HDF5 storage')
    calibrate_parser.add_argument('--interval', type=float, default=8.0,
        help='Fusion cycle interval in seconds (default: 8)')
    calibrate_parser.add_argument('--enable-chrony', action='store_true', default=False,
        help='Also write to Chrony SHM (default: disabled in calibrate mode)')
    calibrate_parser.add_argument('--timing-level',
        default='L5', choices=['L1', 'L2', 'L3', 'L4', 'L5', 'L6'],
        help='Timing authority level (default: L5)')
    calibrate_parser.add_argument('--debug', '-d', action='store_true',
        help='Enable DEBUG logging')
    
    # ── Profile command group ──────────────────────────────────────────
    profile_parser = subparsers.add_parser('profile',
        help='Manage service profiles (archive, rtp, fusion, full)',
        description='''\
Service profiles control which systemd services are enabled.

Profiles (least → most services):
  archive — core-recorder only (raw IQ preservation)
  rtp     — archive + web-api + monitoring (GPSDO timing)
  fusion  — rtp + metrology + fusion (GPS-denied timing)
  full    — fusion + physics + ionospheric (full science)

Per-service overrides in [services] take precedence over the profile.
''',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    profile_sub = profile_parser.add_subparsers(dest='profile_command')

    # profile show
    profile_show = profile_sub.add_parser('show',
        help='Show active profile and service states')
    profile_show.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path')
    profile_show.add_argument('--json', action='store_true',
        help='Machine-readable JSON output')

    # profile list
    profile_sub.add_parser('list',
        help='List available profiles and their descriptions')

    # profile set
    profile_set = profile_sub.add_parser('set',
        help='Set the active profile (updates config and applies to systemd)')
    profile_set.add_argument('name', choices=['archive', 'rtp', 'fusion', 'full'],
        help='Profile name')
    profile_set.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path')
    profile_set.add_argument('--dry-run', action='store_true',
        help='Show what would change without applying')

    # ── Service command group ─────────────────────────────────────────
    service_parser = subparsers.add_parser('service',
        help='View and control individual services')
    service_sub = service_parser.add_subparsers(dest='service_command')

    # service status
    svc_status = service_sub.add_parser('status',
        help='Show status of all hf-timestd services')
    svc_status.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path')
    svc_status.add_argument('--json', action='store_true',
        help='Machine-readable JSON output')

    # service enable
    svc_enable = service_sub.add_parser('enable',
        help='Enable a service (adds override to config)')
    svc_enable.add_argument('name', help='Service name (e.g., metrology, physics)')
    svc_enable.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path')
    svc_enable.add_argument('--dry-run', action='store_true',
        help='Show what would change without applying')

    # service disable
    svc_disable = service_sub.add_parser('disable',
        help='Disable a service (adds override to config)')
    svc_disable.add_argument('name', help='Service name (e.g., metrology, physics)')
    svc_disable.add_argument('--config', '-c',
        default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path')
    svc_disable.add_argument('--dry-run', action='store_true',
        help='Show what would change without applying')

    # ── chain-delay command group ─────────────────────────────────────
    chain_parser = subparsers.add_parser('chain-delay',
        help='Show or change the judge\'s stored T6 chain delay',
        description='The offset judge learns and stores each station\'s T6 '
                    'chain delay.  seed / accept / relearn leave a request '
                    'the judge acts on at its next tick.')
    chain_sub = chain_parser.add_subparsers(dest='chain_delay_command')
    _cfg_default = '/etc/hf-timestd/timestd-config.toml'

    chain_show = chain_sub.add_parser('show',
        help='Print the stored record and the judge\'s chain_delay block')
    chain_show.add_argument('--json', action='store_true', help='JSON output')
    chain_seed = chain_sub.add_parser('seed',
        help='Seed the record (state "seeded"); the first full learn replaces it')
    chain_seed.add_argument('--offset-ms', type=float, required=True)
    chain_seed.add_argument('--sigma-ms', type=float, required=True)
    chain_seed.add_argument('--spread-ms', type=float, required=True)
    chain_sub.add_parser('accept',
        help='Promote the learned candidate to the confirmed record')
    chain_sub.add_parser('relearn',
        help='Discard the record and candidate and learn afresh')
    for _p in chain_sub.choices.values():
        _p.add_argument('--config', '-c', default=_cfg_default,
            help='Configuration file path')

    # ── hf-chain-delay: stage-0 probe (T3 foundations) ────────────────
    hfcd_parser = subparsers.add_parser('hf-chain-delay',
        help='Stage 0: clone the HF channels onto the TS-1 pilot and measure '
             'each configuration\'s delay against the T6 clone',
        description='CREATES radiod channels (removed again on exit).  Run only '
                    'as an announced operator step.')
    hfcd_parser.add_argument('--duration-s', type=float, default=600.0,
        help='Capture length in seconds (default 600; use 900 for the operator run)')
    hfcd_parser.add_argument('--config', '-c', default='/etc/hf-timestd/timestd-config.toml',
        help='Configuration file path')
    hfcd_parser.add_argument('--output', help='Write the report as JSON to this path')
    hfcd_parser.add_argument('--json', action='store_true',
        help='Print JSON instead of the table')

    archive_parser = subparsers.add_parser('archive',
        help='Raw-buffer archive checks')
    archive_sub = archive_parser.add_subparsers(dest='archive_command')
    f16_report_p = archive_sub.add_parser('f16-report',
        help='F16 trial verdict from chunk sidecars',
        description='Exit codes: 0 PASS, 1 FAIL (a bad chunk, a channel '
                    'with no measured chunk, or a channel whose chunks all '
                    'fell back to complex64), 2 neither F16 chunks nor '
                    'fallbacks in the window.')
    _add_f16_report_args(f16_report_p)
    run_p = archive_sub.add_parser('run',
        help='One archiver pass: copy closed raw IQ to the archive drive (F16), make room')
    run_p.add_argument('--config', default='/etc/sigmond/archive.toml',
        help='The drive sigmond attached (default /etc/sigmond/archive.toml)')
    run_p.add_argument('--data-root', default='/var/lib/timestd',
        help='Data root directory (default /var/lib/timestd)')
    run_p.add_argument('--dry-run', action='store_true',
        help='Report what it would copy and delete; change nothing')
    exp_p = archive_sub.add_parser('export-f32',
        help='Write an archived window back as F32 chunks in the original layout')
    exp_p.add_argument('--from', dest='from_root', required=True,
        help='The drive folder, e.g. /var/lib/sigmond/archive/timestd/<station>')
    exp_p.add_argument('--to', required=True, help='Output directory')
    exp_p.add_argument('--channel', required=True, help='Channel folder, e.g. WWV_10000')
    exp_p.add_argument('--start', required=True, help='UTC start, e.g. 2026-11-12T03:00Z')
    exp_p.add_argument('--end', required=True, help='UTC end (exclusive)')
    status_p = archive_sub.add_parser('status', help="The archiver's last run")
    status_p.add_argument('--json', action='store_true', help='Print the status document')

    events_parser = subparsers.add_parser('events',
        help='Event response: ship ordered windows of the raw buffer to the server')
    events_sub = events_parser.add_subparsers(dest='events_command')
    events_run = events_sub.add_parser('run',
        help='One keeper pass: pull orders, cut, upload, wait for RECEIPT, delete staging')
    events_run.add_argument('--config', '-c', default='/etc/hf-timestd/events.toml',
        help='Keeper configuration (default /etc/hf-timestd/events.toml)')

    # Only `storage ...` walks the data root (to measure the raw floor).
    _wired = False
    if (argv if argv is not None else sys.argv[1:])[:1] == ['storage']:
        try:
            from . import storage_items
            _wired = storage_items.add_verbs(subparsers, storage_items.resolve_data_root())
        except Exception as exc:
            logging.warning("storage verbs unavailable: %s", exc)
    if not _wired:
        st_p = subparsers.add_parser('storage',
            help='storage capacity verbs (contract 17.7; needs sigmond)')
        st_p.add_argument('rest', nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)

    # If no command specified, show help
    if not args.command:
        parser.print_help()
        sys.exit(1)
    
    # Update logging level if debug flag is set
    if hasattr(args, 'debug') and args.debug:
        root_logger.setLevel(logging.DEBUG)
        for handler in root_logger.handlers:
            handler.setLevel(logging.DEBUG)
        logging.info("DEBUG logging enabled")
    
    # Handle commands
    if args.command == 'version':
        _handle_version(args)
    elif args.command == 'inventory':
        _handle_inventory(args)
    elif args.command == 'validate':
        _handle_validate_contract(args)
    elif args.command == 'quality':
        _handle_quality(args)
    elif args.command == 'config':
        from . import configurator
        sub = getattr(args, 'config_command', None)
        if sub == 'show':
            sys.exit(configurator.cmd_config_show(args))
        if sub == 'apply':
            sys.exit(configurator.cmd_config_apply(args))
        print("usage: hf-timestd config {show|apply}", file=sys.stderr)
        sys.exit(2)
    elif args.command == 'storage':
        if hasattr(args, 'func'):
            sys.exit(args.func(args))
        # Contract: an unsupported verb exits 2, so sigmond unregisters us
        # instead of keeping a managed client whose trims all fail.
        print(json.dumps({"unsupported": True}))
        sys.exit(2)
    elif args.command == 'status':
        _handle_status(args)
    elif args.command == 'daemon':
        import toml
        # Load configuration
        try:
            with open(args.config, 'r') as f:
                config = toml.load(f)
        except FileNotFoundError:
            print(f"❌ Configuration file not found: {args.config}")
            print(f"   Use --config to specify a different file")
            sys.exit(1)
        except Exception as e:
            print(f"❌ Error loading configuration: {e}")
            sys.exit(1)

        # Build config for CoreRecorder
        # Determine output directory based on mode
        recorder_section = config.get('recorder', {})
        mode = recorder_section.get('mode', 'test')
        
        if mode == 'test':
            output_dir = recorder_section.get('test_data_root', '/tmp/timestd-test')
        else:
            output_dir = recorder_section.get('production_data_root', '/var/lib/signal-recorder')
        
        from .core.core_recorder_v2 import _expand_channel_groups
        recorder_config = {
            'multicast_address': config.get('ka9q', {}).get('data_address', '239.103.26.231'),
            'port': 5004,
            'output_dir': output_dir,
            'station': config.get('station', {}),
            'channels': _expand_channel_groups(recorder_section),
            'status_address': resolve_ka9q_status(config, default='239.192.152.141'),
        }
        
        # §11: SIGHUP re-reads log level env without restart.
        _install_sighup_log_handler()

        # Start daemon mode
        recorder = CoreRecorderV2(recorder_config)
        # Attach the T5 disambiguation reference (LB-1421 GPSDO NMEA),
        # if configured.  The probe consumes gpsdo-monitor's published
        # per-device JSON under [timing].lb1421_gpsdo_run_dir (default
        # /run/gpsdo).  Set [timing].lb1421_enabled = true (or supply a
        # non-empty lb1421_nmea_device for backward-compat) to enable.
        #   [timing]
        #   lb1421_enabled       = true
        #   lb1421_gpsdo_run_dir = "/run/gpsdo"     # optional
        #   lb1421_gpsdo_serial  = "1421-..."       # optional, filters by device
        # The legacy lb1421_nmea_device key is accepted as an
        # enable-signal only; the device path itself is no longer used
        # because the probe reads gpsdo-monitor's JSON rather than the
        # serial endpoint directly (see project_t5_nmea_probe_race).
        # T5 eligibility is DERIVED from what gpsdo-monitor reports, not typed.
        # NB: the deployed systemd unit runs
        # `python -m hf_timestd.core.core_recorder_v2`, NOT this command, so
        # both entry points call the SAME resolver. The enable logic used to be
        # duplicated across the two, and a fix applied only here would be dead
        # code on every station.
        from .core.gpsdo_capability import resolve_t5_for_config
        timing_section = config.get('timing', {})
        lb1421_enabled, _t5_why, _t5_cap, run_dir, serial = \
            resolve_t5_for_config(timing_section)
        logging.getLogger(__name__).info(
            "T5: %s - %s%s", "enabled" if lb1421_enabled else "not enabled",
            _t5_why, f" (model {_t5_cap.model})" if _t5_cap.model else "")
        if (not lb1421_enabled) and _t5_cap.names_second:
            logging.getLogger(__name__).info(
                "T5: this device reports a GPS fix but no PPS - it can name a "
                "second (T6 disambiguation) though it is not a T5 source")
            from .core.gpsdo_capability import attach_second_namer
            attach_second_namer(recorder, run_dir, serial,
                                logging.getLogger(__name__))
        if lb1421_enabled:
            # NB: Path is imported at module level (line 16).  Re-importing
            # here would shadow that into a local-only binding for the
            # entire main() function -- making the line-762
            # a `Path(...)` use elsewhere in main()
            # raise UnboundLocalError because Python's bytecode compiler
            # sees `Path` as a local variable assigned later.
            from .core.lb1421_t5_probe import Lb1421T5Probe
            lb1421_probe = Lb1421T5Probe(run_dir=run_dir, serial=serial)
            lb1421_probe.start()
            recorder.attach_lb1421_probe(lb1421_probe)
        recorder.run()
    elif args.command == 'clean-stale-rings':
        sys.exit(cmd_clean_stale_rings(args))
    elif args.command == 'shm-init':
        sys.exit(cmd_shm_init(args))
    elif args.command == 'discover':
        import toml
        from .channel_manager import ChannelManager
        
        # Load configuration
        try:
            with open(args.config, 'r') as f:
                config = toml.load(f)
        except FileNotFoundError:
            print(f"❌ Configuration file not found: {args.config}")
            sys.exit(1)
        except Exception as e:
            print(f"❌ Error loading configuration: {e}")
            sys.exit(1)
        
        # Discovery mode
        status_address = args.radiod or resolve_ka9q_status(config, default='239.192.152.141')
        manager = ChannelManager(status_address)
        # ChannelManager has discover_existing_channels() -> Dict[ssrc, ChannelInfo];
        # the old discover_channels() call never existed (AttributeError in the
        # field, 2026-07-29)
        channels = manager.discover_existing_channels()

        print(f"\n📡 Discovered {len(channels)} channels from radiod at {status_address}:")
        for ssrc, info in sorted(channels.items()):
            print(f"  • SSRC {ssrc:08x}: {info.frequency/1e6:.3f} MHz  preset={info.preset}  sr={info.sample_rate}  → {info.multicast_address}:{info.port}")
    elif args.command == 'create-channels':
        import toml
        from .channel_manager import ChannelManager
        
        # Load configuration
        try:
            with open(args.config, 'r') as f:
                config = toml.load(f)
        except FileNotFoundError:
            print(f"❌ Configuration file not found: {args.config}")
            sys.exit(1)
        except Exception as e:
            print(f"❌ Error loading configuration: {e}")
            sys.exit(1)
        
        # Create channels mode
        status_address = resolve_ka9q_status(config, default='239.192.152.141')
        manager = ChannelManager(status_address)
        
        # Build channel specifications
        required_channels = []
        for ch_cfg in config.get('recorder', {}).get('channels', []):
            if ch_cfg.get('enabled', True):
                required_channels.append({
                    'ssrc': ch_cfg['ssrc'],
                    'frequency_hz': ch_cfg['frequency_hz'],
                    'preset': ch_cfg.get('preset', 'iq'),
                    'sample_rate': ch_cfg.get('sample_rate', 16000),
                    'agc': ch_cfg.get('agc', 0),
                    'gain': ch_cfg.get('gain', 0),
                    'description': ch_cfg['description']
                })
        
        if not required_channels:
            print("❌ No enabled channels found in configuration")
            sys.exit(1)
        
        print(f"\n🔧 Creating {len(required_channels)} channels in radiod at {status_address}...")
        success = manager.ensure_channels_exist(required_channels, update_existing=False)
        
        if success:
            print("✅ All channels created successfully")
        else:
            print("⚠️ Some channels may have failed to create")
            sys.exit(1)
    elif args.command == 'raytrace':
        sys.exit(_cmd_raytrace(args))
    elif args.command == 'data' and getattr(args, 'data_command', None) == 'sources':
        sys.exit(_cmd_data_sources(args))
    elif args.command == 'data' and getattr(args, 'data_command', None) == 'adopt-netrc':
        sys.exit(_cmd_data_adopt_netrc(args))
    elif args.command == 'data':
        # Data management mode
        from .data_management import DataManager
        from .config_utils import load_config_with_paths
        import toml
        
        # Load configuration
        try:
            with open(args.config, 'r') as f:
                config = toml.load(f)
        except FileNotFoundError:
            print(f"❌ Configuration file not found: {args.config}")
            print(f"   Use --config to specify a different file")
            sys.exit(1)
        except Exception as e:
            print(f"❌ Error loading configuration: {e}")
            sys.exit(1)
        
        # Create path resolver
        from .config_utils import PathResolver
        path_resolver = PathResolver(config, development_mode=args.dev)
        
        # Create data manager
        manager = DataManager(path_resolver)
        
        # Execute data command
        if args.data_command == 'summary':
            manager.print_data_summary()
        elif args.data_command == 'clean-data':
            manager.clean_data(dry_run=args.dry_run, confirm=args.yes)
        elif args.data_command == 'clean-analytics':
            manager.clean_analytics(dry_run=args.dry_run, confirm=args.yes)
        elif args.data_command == 'clean-uploads':
            manager.clean_uploads(dry_run=args.dry_run, confirm=args.yes)
        elif args.data_command == 'clean-all':
            manager.clean_all(dry_run=args.dry_run, confirm=args.yes)
        else:
            data_parser.print_help()
            sys.exit(1)
    elif args.command == 'profile':
        _handle_profile(args, locals().get('profile_parser'))
    elif args.command == 'service':
        _handle_service(args, locals().get('service_parser'))
    elif args.command == 'chain-delay':
        rc = _handle_chain_delay(args, chain_parser)
        if rc:
            sys.exit(rc)
    elif args.command == 'archive':
        rc = _handle_archive(args, archive_parser)
        if rc:
            sys.exit(rc)
    elif args.command == 'events':
        rc = _handle_events(args, events_parser)
        if rc:
            sys.exit(rc)
    elif args.command == 'hf-chain-delay':
        rc = _handle_hf_chain_delay(args)
        if rc:
            sys.exit(rc)
    elif args.command == 'calibrate':
        from .core.multi_broadcast_fusion import (
            load_fusion_config,
            resolve_fusion_position,
        )
        from .core.station_position import EX_CONFIG, StationPositionError

        # The station position comes from the config, or the command refuses
        # (v3.96 Plan D, Task 6): fusion has no default place any more.
        config_path = Path(args.config)
        try:
            position = resolve_fusion_position(config_path)
        except StationPositionError as e:
            logging.critical(str(e))
            sys.exit(EX_CONFIG)

        timing_level = args.timing_level
        config = load_fusion_config(config_path)
        cfg_level = (config.get('fusion', {}) or {}).get('timing_authority_level')
        if cfg_level and timing_level == 'L5':
            timing_level = cfg_level
        logging.info(f"Calibrate: loaded config from {config_path}")

        from .core import multi_broadcast_fusion
        multi_broadcast_fusion.run_fusion_service(
            data_root=Path(args.data_root),
            interval_sec=args.interval,
            enable_chrony=args.enable_chrony,
            lookback_minutes=30,
            position=position,
            timing_authority_level=timing_level,
            calib_file=args.calib_file,
            config_path=config_path,
        )

if __name__ == '__main__':
    main()
