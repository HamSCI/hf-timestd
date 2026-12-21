"""scripts/pipeline-watchdog.sh must measure liveness, not detections.

2026-09-04: hf-timestd 41d052a stopped promoting noise tick ensembles into
L1_metrology rows.  Those rows had landed every minute on every channel; the
800 ms marker correlator alone detects in 1-5 minutes per hour on AC0G-B4.
The watchdog read "no L1 row in 180 s" as a dead service and restarted every
sparse channel, then fusion (no L3 rows without L1 input) and L2-calibration
(a state file that fusion writes only once converged), every 5 minutes on
both stations.  A healthy metrology service writes L2_detection_attempts and
L1_all_arrivals rows every processed minute; fusion publishes
fusion_status.json every cycle; L2-calibration pings its systemd watchdog.
The script is exercised in --dry-run with PATH shims for systemctl, logger,
curl and sqlite3 (the devbox has no sqlite3 CLI; the shim uses Python's).
"""
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WATCHDOG = REPO / "scripts" / "pipeline-watchdog.sh"
CHANNEL = "SHARED_10000"

SQLITE_SHIM = r'''#!/usr/bin/env python3
import sqlite3, sys
args = [a for a in sys.argv[1:] if not a.startswith("-")]
db, sql = args[0], args[1]
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
for row in con.execute(sql):
    print("|".join("" if v is None else str(v) for v in row))
'''

SYSTEMCTL_SHIM = r'''#!/bin/bash
# is-enabled/is-active answer from $ENABLED_UNITS; everything else is a no-op.
[[ -n "${SYSTEMCTL_LOG:-}" ]] && echo "$*" >> "$SYSTEMCTL_LOG"
cmd=""; unit=""
for a in "$@"; do case "$a" in --*) ;; *) if [[ -z "$cmd" ]]; then cmd="$a"; else unit="$a"; fi;; esac; done
case "$cmd" in
  is-enabled) for u in $ENABLED_UNITS; do [[ "$u" == "$unit" ]] && exit 0; done; exit 1 ;;
  is-active) for u in ${ACTIVE_UNITS-$ENABLED_UNITS}; do [[ "$u" == "$unit" ]] && exit 0; done; exit 1 ;;
  is-failed) exit 1 ;;
  show) for a in "$@"; do
          [[ "$a" == "ActiveEnterTimestampMonotonic" ]] && echo "$RECORDER_ENTER_US"
          [[ "$a" == "ExecMainStatus" ]] && echo "${EXEC_MAIN_STATUS:-0}"
        done; exit 0 ;;
  *) exit 0 ;;
esac
'''


def _make_db(path: Path, now: int, ages: dict, fusion_l3_age):
    """Create the tables the watchdog queries, one row each at now-age."""
    con = sqlite3.connect(path)
    for table in ("L1_metrology_measurements", "L2_detection_attempts", "L1_all_arrivals"):
        # Same shape hamsci-dsp writes: ISO write time + minute boundary, and
        # the (channel, timestamp_utc) index the watchdog's lookup relies on.
        con.execute(f"CREATE TABLE {table} (channel TEXT, timestamp_utc TEXT, "
                    f"minute_boundary_utc INTEGER)")
        con.execute(f"CREATE INDEX idx_{table}_chan_ts ON {table} (channel, timestamp_utc)")
        age = ages.get(table)
        if age is not None:
            iso = datetime.fromtimestamp(now - age, tz=timezone.utc).isoformat()
            con.execute(f"INSERT INTO {table} VALUES (?, ?, ?)", (CHANNEL, iso, now - age))
    con.execute("CREATE TABLE L3_fusion_timing (minute_boundary INTEGER)")
    con.execute("CREATE TABLE L3_tec (minute_boundary INTEGER)")
    con.execute("INSERT INTO L3_tec VALUES (?)", (now - 5000,))
    if fusion_l3_age is not None:
        con.execute("INSERT INTO L3_fusion_timing VALUES (?)", (now - fusion_l3_age,))
    con.commit()
    con.close()


def _touch(path: Path, age: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    t = time.time() - age
    os.utime(path, (t, t))


@pytest.fixture
def env(tmp_path):
    shim = tmp_path / "bin"
    shim.mkdir()
    for name, body in (("sqlite3", SQLITE_SHIM), ("systemctl", SYSTEMCTL_SHIM),
                       ("logger", "#!/bin/bash\nexit 0\n"), ("curl", "#!/bin/bash\nexit 0\n")):
        p = shim / name
        p.write_text(body)
        p.chmod(0o755)
    data_root = tmp_path / "data"
    (data_root / "phase2" / CHANNEL).mkdir(parents=True)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    return {
        "shim": shim, "data_root": data_root, "run_dir": run_dir,
        "db": data_root / "phase2" / "timestd.db",
        "request_dir": tmp_path / "recorder-restart",
        "systemctl_log": tmp_path / "systemctl.log",
        "uptime": tmp_path / "uptime",
        "hot_buffer": tmp_path / "hot_raw_buffer",
        "compact_marker": tmp_path / "compact-in-progress.json",
    }


def _run(env, enabled_units, recorder_enter_s=None, newest_chunk_age=None, dry=True,
         active_units=None):
    """recorder_enter_s: seconds after boot the recorder became active.
    newest_chunk_age: age of the newest chunk under raw_buffer.
    dry=False runs for real against the shims and the temp request_dir."""
    e = dict(os.environ)
    e["PATH"] = f"{env['shim']}:{e['PATH']}"
    e["ENABLED_UNITS"] = " ".join(enabled_units)
    if active_units is not None:
        e["ACTIVE_UNITS"] = " ".join(active_units)
    e["COMPACT_MARKER"] = str(env["compact_marker"])
    e["DATA_ROOT"] = str(env["data_root"])
    e["RUN_DIR"] = str(env["run_dir"])
    e["SQLITE_DB"] = str(env["db"])
    e["REQUEST_DIR"] = str(env["request_dir"])
    e["UPTIME_FILE"] = str(env["uptime"])
    e["RAW_BUFFER_HOT"] = str(env["hot_buffer"])
    e["SYSTEMCTL_LOG"] = str(env["systemctl_log"])
    if not env["uptime"].exists():
        env["uptime"].write_text("10000.00 0.00\n")
    if recorder_enter_s is not None:
        e["RECORDER_ENTER_US"] = str(int(recorder_enter_s * 1_000_000))
    if newest_chunk_age is not None:
        _touch(env["data_root"] / "raw_buffer" / "chunk.bin", newest_chunk_age)
    # Tests do not run as root: expect our own uid, and skip install's chown.
    e["REQUEST_DIR_OWNER_UID"] = str(os.getuid())
    e["REQUEST_DIR_INSTALL_OWNER"] = ""
    args = ["bash", str(WATCHDOG)] + (["--dry-run"] if dry else [])
    r = subprocess.run(args, env=e,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


MET = f"timestd-metrology@{CHANNEL}.service"
FUS = "timestd-fusion.service"
CAL = "timestd-l2-calibration.service"
PHY = "hamsci-physics-fusion.service"
REC = "timestd-core-recorder.service"


def test_sparse_detections_with_fresh_attempts_is_alive(env):
    """The regression: attempts and arrivals fresh, L1 rows an hour old."""
    now = int(time.time())
    _make_db(env["db"], now, {"L1_metrology_measurements": 3600,
                              "L2_detection_attempts": 70, "L1_all_arrivals": 70}, None)
    out = _run(env, [REC, MET])
    assert "Would restart" not in out, out


def test_no_processed_minute_anywhere_restarts_metrology(env):
    now = int(time.time())
    _make_db(env["db"], now, {"L1_metrology_measurements": 3600,
                              "L2_detection_attempts": 900, "L1_all_arrivals": 900}, None)
    out = _run(env, [REC, MET])
    assert f"Would restart {MET}" in out, out


def test_fusion_alive_by_status_file_despite_stale_l3(env):
    now = int(time.time())
    _make_db(env["db"], now, {}, fusion_l3_age=3600)
    _touch(env["run_dir"] / "fusion_status.json", 10)
    out = _run(env, [REC, FUS])
    assert "Would restart" not in out, out


def test_fusion_stale_status_file_restarts(env):
    now = int(time.time())
    _make_db(env["db"], now, {}, fusion_l3_age=30)
    _touch(env["run_dir"] / "fusion_status.json", 700)
    out = _run(env, [REC, FUS])
    assert f"Would restart {FUS}" in out, out


def test_calibration_not_judged_by_fusions_state_file(env):
    now = int(time.time())
    _make_db(env["db"], now, {}, None)
    _touch(env["data_root"] / "state" / "broadcast_calibration.json", 3600)
    out = _run(env, [CAL])
    assert "Would restart" not in out, out


def test_future_dated_row_is_not_liveness(env):
    """The future-grace clause: a row stamped an hour ahead is a clock fault
    upstream, not proof the service processed a minute just now."""
    now = int(time.time())
    _make_db(env["db"], now, {"L1_metrology_measurements": 3600,
                              "L2_detection_attempts": -3600, "L1_all_arrivals": 900}, None)
    out = _run(env, [REC, MET])
    assert f"Would restart {MET}" in out, out


def test_physics_not_judged_by_tec_output(env):
    """L3_tec an hour and more old while the chain is quiet: idle, not dead."""
    now = int(time.time())
    _make_db(env["db"], now, {}, None)
    out = _run(env, [PHY])
    assert "Would restart" not in out, out


def _guardian_event(env, action, age):
    import json
    ts = datetime.fromtimestamp(time.time() - age, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    d = env["data_root"] / "state"
    d.mkdir(parents=True, exist_ok=True)
    (d / "guardian-event.json").write_text(json.dumps(
        {"ts": ts, "action": action, "state": "stop", "message": "x"}))


def test_rows_labelled_by_minute_start_survive_a_slow_delayed_minute(env):
    """metrology-stagger stamps rows with the minute start M and writes them at
    M + 60.5 + delay + processing.  With delay 40 s and a 60 s minute under load
    the newest row reads ~221 s old just before the next write: alive."""
    now = int(time.time())
    _make_db(env["db"], now, {"L1_metrology_measurements": 3600,
                              "L2_detection_attempts": 221, "L1_all_arrivals": 221}, None)
    out = _run(env, [REC, MET])
    assert "Would restart" not in out, out


def test_metrology_past_the_relabelled_threshold_restarts(env):
    now = int(time.time())
    _make_db(env["db"], now, {"L1_metrology_measurements": 3600,
                              "L2_detection_attempts": 300, "L1_all_arrivals": 300}, None)
    out = _run(env, [REC, MET])
    assert f"Would restart {MET}" in out, out


def _stale_metrology(env):
    now = int(time.time())
    _make_db(env["db"], now, {"L1_metrology_measurements": 3600,
                              "L2_detection_attempts": 900, "L1_all_arrivals": 900}, None)


def test_guardian_pause_suppresses_the_metrology_restart(env):
    """A paused metrology writes no rows; restarting it resets the guardian
    grace and the emergency eviction never runs."""
    _stale_metrology(env)
    _guardian_event(env, "paused", 60)
    out = _run(env, [REC, MET])
    assert "Would restart" not in out, out
    assert "resource guardian paused" in out


def test_guardian_evict_skipped_locked_also_suppresses(env):
    _stale_metrology(env)
    _guardian_event(env, "evict-skipped-locked", 60)
    assert "Would restart" not in _run(env, [REC, MET])


def test_an_old_guardian_pause_does_not_suppress(env):
    _stale_metrology(env)
    _guardian_event(env, "paused", 601 + 60)
    assert f"Would restart {MET}" in _run(env, [REC, MET])


def test_other_guardian_actions_do_not_suppress(env):
    _stale_metrology(env)
    _guardian_event(env, "evicted", 30)
    assert f"Would restart {MET}" in _run(env, [REC, MET])



def _uptime(env, s):
    env["uptime"].write_text(f"{s}.50 0.00\n")


def _log(env):
    p = env["systemctl_log"]
    return p.read_text() if p.exists() else ""


def test_fresh_recorder_is_not_judged(env):
    _uptime(env, 10_000)
    out = _run(env, [REC], recorder_enter_s=10_000 - 400, newest_chunk_age=1300)
    assert "request" not in out.lower(), out
    out = _run(env, [REC], recorder_enter_s=10_000 - 400, newest_chunk_age=1300, dry=False)
    assert not (env["request_dir"] / "pipeline-watchdog.json").exists()


def test_stale_recorder_files_a_request_and_restarts_nothing(env):
    _uptime(env, 10_000)
    _run(env, [REC], recorder_enter_s=1_000, newest_chunk_age=1300, dry=False)
    req = json.loads((env["request_dir"] / "pipeline-watchdog.json").read_text())
    assert req["cause"] == "no-output" and req["schema"] == 1
    assert req["reporter"] == "pipeline-watchdog" and req["stopped_recorder"] is False
    # an epoch NUMBER: the watchdog drops a string
    assert isinstance(req["requested_utc"], (int, float))
    assert abs(req["requested_utc"] - time.time()) < 60
    assert not list(env["request_dir"].glob("*.tmp"))
    log = _log(env)
    assert "restart timestd-core-recorder" not in log
    assert "start --no-block sigmond-recorder-watchdog.service" in log


def test_request_round_trips_through_sigmonds_parser(env):
    """When the sigmond checkout is beside this repo, its parser must take it."""
    import importlib.util
    mod = REPO.parent / "sigmond" / "lib" / "sigmond" / "recorder_watchdog.py"
    if not mod.exists():
        pytest.skip("no sigmond checkout")
    import sys
    sys.path.insert(0, str(mod.parents[1]))
    try:
        spec = importlib.util.spec_from_file_location("rw_probe", mod)
        rw = importlib.util.module_from_spec(spec)
        sys.modules["rw_probe"] = rw
        spec.loader.exec_module(rw)
    finally:
        sys.path.remove(str(mod.parents[1]))
        sys.modules.pop("rw_probe", None)
    _uptime(env, 10_000)
    _run(env, [REC], recorder_enter_s=1_000, newest_chunk_age=1300, dry=False)
    r = rw._parse((env["request_dir"] / "pipeline-watchdog.json").read_text())
    assert r.cause == rw.NO_OUTPUT and r.reporter == "pipeline-watchdog"


def test_chunk_younger_than_the_stale_threshold_is_healthy(env):
    _uptime(env, 10_000)
    _run(env, [REC], recorder_enter_s=1_000, newest_chunk_age=1100, dry=False)
    assert not (env["request_dir"] / "pipeline-watchdog.json").exists()


def test_stale_recorder_dry_run_says_would_request(env):
    _uptime(env, 10_000)
    out = _run(env, [REC], recorder_enter_s=1_000, newest_chunk_age=1300)
    assert "[DRY-RUN] Would request" in out and "Would restart" not in out
    assert not env["request_dir"].exists()


def test_inactive_recorder_is_reported_only(env):
    _uptime(env, 10_000)
    out = _run(env, [], recorder_enter_s=1_000, newest_chunk_age=1300, dry=False)
    # not enabled either -> silent; enable-but-inactive needs is-enabled true
    assert not (env["request_dir"] / "pipeline-watchdog.json").exists()


def test_enabled_but_inactive_recorder_is_reported_only(env, tmp_path):
    _uptime(env, 10_000)
    out = _run(env, [REC], recorder_enter_s=1_000, newest_chunk_age=1300, dry=False,
               active_units=[])
    assert "not active (reported only)" in out
    assert not (env["request_dir"] / "pipeline-watchdog.json").exists()
    log = _log(env)
    assert "restart timestd-core-recorder" not in log and "sigmond-recorder-watchdog" not in log


def _stale_recorder_run(env):
    _uptime(env, 10_000)
    return _run(env, [REC], recorder_enter_s=1_000, newest_chunk_age=1300, dry=False)


def test_symlinked_request_dir_is_refused(env, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    env["request_dir"].symlink_to(target)
    _stale_recorder_run(env)
    assert not list(target.iterdir())
    assert "start --no-block sigmond-recorder-watchdog" not in _log(env)


def test_group_writable_request_dir_is_refused(env):
    env["request_dir"].mkdir()
    env["request_dir"].chmod(0o775)
    _stale_recorder_run(env)
    assert not list(env["request_dir"].iterdir())
    assert "start --no-block sigmond-recorder-watchdog" not in _log(env)


def test_wrongly_owned_request_dir_is_refused(env):
    env["request_dir"].mkdir(mode=0o755)
    e_uid = os.getuid() + 1  # the script expects this uid, the dir has ours
    import subprocess as sp
    # run by hand with a different required uid
    _uptime(env, 10_000)
    e = dict(os.environ, PATH=f"{env['shim']}:{os.environ['PATH']}",
             ENABLED_UNITS=REC, DATA_ROOT=str(env["data_root"]), RUN_DIR=str(env["run_dir"]),
             SQLITE_DB=str(env["db"]), REQUEST_DIR=str(env["request_dir"]),
             UPTIME_FILE=str(env["uptime"]), RAW_BUFFER_HOT=str(env["hot_buffer"]),
             SYSTEMCTL_LOG=str(env["systemctl_log"]), REQUEST_DIR_OWNER_UID=str(e_uid),
             RECORDER_ENTER_US="1000000000")
    _touch(env["data_root"] / "raw_buffer" / "chunk.bin", 1300)
    sp.run(["bash", str(WATCHDOG)], env=e, capture_output=True, text=True, timeout=60)
    assert not list(env["request_dir"].iterdir())


def test_request_is_written_to_a_safe_dir_with_no_tmp_left(env):
    env["request_dir"].mkdir(mode=0o755)
    _stale_recorder_run(env)
    assert [p.name for p in env["request_dir"].iterdir()] == ["pipeline-watchdog.json"]


def test_scratch_tmp_and_drain_files_are_not_output(env):
    """A fresh .scratch/.tmp/.drain beside a stale .bin.zst must read stale."""
    _uptime(env, 10_000)
    buf = env["data_root"] / "raw_buffer"
    _touch(buf / "1.CH.0.bin.zst", 1300)
    for ext in ("scratch", "tmp", "drain"):
        _touch(buf / f"1.CH.0.{ext}", 5)
    out = _run(env, [REC], recorder_enter_s=1_000)
    assert "[DRY-RUN] Would request" in out, out


# --- final review C1 and I2 ---------------------------------------------------

def test_a_compaction_marker_holds_every_restart(env):
    # Mutation check: drop the marker check before the checks run.
    _stale_metrology(env)
    _touch(env["run_dir"] / "fusion_status.json", 700)
    env["compact_marker"].write_text("{}")
    out = _run(env, [REC, MET, FUS, CAL], dry=False,
               active_units=[CAL])        # metrology and fusion down, as compaction left them
    assert "compaction in progress" in out, out
    assert "restart" not in _log(env)


def test_metrology_and_fusion_are_not_revived_while_the_recorder_is_down(env):
    # An operator stopped the recorder; metrology's Requires= would pull it back.
    # Mutation check: drop the recorder_up gate in check_metrology / check_fusion.
    _stale_metrology(env)
    _touch(env["run_dir"] / "fusion_status.json", 10)
    out = _run(env, [REC, MET, FUS], dry=False, active_units=[])
    assert "restart" not in _log(env), _log(env)
    assert f"{REC} not active" in out


def test_metrology_and_fusion_are_revived_while_the_recorder_runs(env):
    _stale_metrology(env)
    _touch(env["run_dir"] / "fusion_status.json", 10)
    _run(env, [REC, MET, FUS], dry=False, active_units=[REC])
    log = _log(env)
    assert f"restart {MET}" in log and f"restart {FUS}" in log


# --- v3.96 fix wave: the authority manager has its own revival rule -----------

AUTH = "timestd-authority-manager.service"


def test_enabled_but_failed_authority_is_reset_and_restarted(env):
    # Mutation check: drop check_authority_manager from the run list.
    _run(env, [REC, AUTH], dry=False, active_units=[REC])
    log = _log(env)
    assert f"reset-failed {AUTH}" in log, log
    assert f"restart {AUTH}" in log, log


def test_authority_is_revived_while_the_recorder_is_down(env):
    # No recorder gate: the unit binds to nothing and must publish
    # "T6 unavailable" while the recorder stands down.
    # Mutation check: add `recorder_up` to check_authority_manager.
    _run(env, [AUTH], dry=False, active_units=[])
    assert f"restart {AUTH}" in _log(env)


def test_running_authority_is_left_alone(env):
    _run(env, [REC, AUTH], dry=False, active_units=[REC, AUTH])
    assert f"restart {AUTH}" not in _log(env)


def test_disabled_authority_is_left_alone(env):
    _run(env, [REC], dry=False, active_units=[REC])
    assert f"restart {AUTH}" not in _log(env)


def test_a_compaction_marker_holds_the_authority_restart(env):
    env["compact_marker"].write_text("{}")
    _run(env, [REC, AUTH], dry=False, active_units=[REC])
    assert f"restart {AUTH}" not in _log(env)


def test_authority_exit_78_is_not_restarted(env, monkeypatch):
    # Mutation check: drop the exit-78 test from check_authority_manager.
    monkeypatch.setenv("EXEC_MAIN_STATUS", "78")
    out = _run(env, [REC, AUTH], dry=False, active_units=[REC])
    log = _log(env)
    assert f"restart {AUTH}" not in log, log
    assert f"reset-failed {AUTH}" not in log, log
    assert "refused for configuration (exit 78)" in out


def test_authority_other_failure_is_restarted(env, monkeypatch):
    monkeypatch.setenv("EXEC_MAIN_STATUS", "1")
    _run(env, [REC, AUTH], dry=False, active_units=[REC])
    assert f"restart {AUTH}" in _log(env)


# --- v3.96 Stage 2: fusion refuses without a station position (exit 78) ------

def test_fusion_exit_78_is_not_restarted(env, monkeypatch):
    # Mutation check: drop the refused_for_config test from check_fusion.
    monkeypatch.setenv("EXEC_MAIN_STATUS", "78")
    out = _run(env, [REC, FUS], dry=False, active_units=[REC])
    log = _log(env)
    assert f"restart {FUS}" not in log, log
    assert f"reset-failed {FUS}" not in log, log
    assert "timestd-fusion refused for configuration (exit 78)" in out


def test_fusion_other_failure_is_restarted(env, monkeypatch):
    monkeypatch.setenv("EXEC_MAIN_STATUS", "1")
    _run(env, [REC, FUS], dry=False, active_units=[REC])
    assert f"restart {FUS}" in _log(env)
