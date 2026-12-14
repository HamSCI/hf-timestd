"""update-iri-indices.sh refreshes every IRI data directory it is given, from the first source that
serves a plausible file, and leaves a directory alone when every source fails.  Sources are local
file:// directories, so no network is touched."""
import datetime as dt
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "update-iri-indices.sh"


def _run(tmp_path, sources, dirs, gfz=None):
    # GFZ (apf107.dat only) is tried after the first source; point it at a local file so no test
    # reaches the network, and at a missing one unless the test supplies a GFZ file.
    env = dict(os.environ, IRI_SOURCES=" ".join(f"file://{s}" for s in sources),
               IRI_DAT_DIRS=" ".join(str(d) for d in dirs),
               IRI_GFZ_URL=f"file://{gfz or tmp_path / 'no-gfz.txt'}")
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)


def _today():
    import time
    return time.strftime("%y %m %d", time.gmtime())


def _igrz(created=None, last=None):
    """An ig_rz.dat in CHAIN's layout: creation date, month range, then monthly values."""
    now = dt.datetime.now(dt.timezone.utc)
    created = created or now
    last = last or (now.month, now.year + 2)
    return (f"{created.month},{created.day},{created.year},\n\n1,1958,{last[0]},{last[1]},\n\n"
            + "100.0,\n" * 300 + "end 1\n")


def _source(path, last_line):
    path.mkdir()
    (path / "apf107.dat").write_text("x" * 2000 + "\n" + last_line + "\n")
    (path / "ig_rz.dat").write_text(_igrz())
    return path


def _last(d, name):
    return (d / name).read_text().splitlines()[-1]


def _stale(path):
    path.mkdir()
    for name in ("apf107.dat", "ig_rz.dat"):
        (path / name).write_text("23  6 29 stale\n")
    return path


def test_every_directory_gets_the_fresh_files(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    pharlap, package = _stale(tmp_path / "pharlap"), _stale(tmp_path / "pkg")
    r = _run(tmp_path, [src], [pharlap, package])
    assert r.returncode == 0, r.stdout + r.stderr
    for d in (pharlap, package):
        for name in ("apf107.dat", "ig_rz.dat"):
            assert _last(d, name).endswith(" fresh") or name == "ig_rz.dat"
            assert oct((d / name).stat().st_mode & 0o777) == "0o644"
        assert not list(d.glob(".*.new"))


def test_a_short_answer_falls_through_to_the_next_source(tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir()
    for name in ("apf107.dat", "ig_rz.dat"):
        (bad / name).write_text("404\n")
    good = _source(tmp_path / "good", _today() + " fallback")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [bad, good], [d])
    assert r.returncode == 0, r.stdout + r.stderr
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith(" fallback")


def test_a_stale_mirror_loses_to_the_next_source(tmp_path):
    # KFS-OMNI, 2026-11-13: the primary mirror served an apf107.dat ending 2026-07-28.
    stale = _source(tmp_path / "stale", "26  7 28 old mirror")
    fresh = _source(tmp_path / "fresh", _today() + " fresh")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [stale, fresh], [d])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "days old" in r.stdout
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith("fresh")


def test_a_symlinked_directory_is_skipped(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    real = _stale(tmp_path / "real")
    link = tmp_path / "link"
    link.symlink_to(real)
    r = _run(tmp_path, [src], [link])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "skipped" in r.stdout
    assert (real / "apf107.dat").read_text() == "23  6 29 stale\n"


def test_when_every_source_fails_the_old_files_stay(tmp_path):
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [tmp_path / "missing"], [d])
    assert r.returncode != 0
    assert (d / "apf107.dat").read_text() == "23  6 29 stale\n"


def test_no_iri_directory_is_not_an_error(tmp_path):
    r = subprocess.run(["bash", "-c", f"IRI_DAT_DIRS='' bash {SCRIPT}"], capture_output=True,
                       text=True, env=dict(os.environ, IRI_SOURCES="file:///nonexistent",
                                         IRI_GFZ_URL="file:///nonexistent"))
    # Discovery looks only for PHaRLAP; where it is absent there is nothing to update.
    if not Path("/opt/pharlap_4.7.4").exists():
        assert r.returncode == 0, r.stdout + r.stderr
        assert "nothing to update" in r.stdout


def _code_lines():
    return [ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")]


PHARLAP = "/opt/pharlap_4.7.4/dat/iri2020"
REFUSAL_PATTERN = ("*/site-packages/iri2020|*/site-packages/iri2020/*|*/dist-packages/iri2020|"
                   "*/dist-packages/iri2020/*|/opt/git/sigmond|/opt/git/sigmond/*)")
# DAT_DIRS may be set in exactly these ways: empty, PHaRLAP's directory, or an IRI_DAT_DIRS
# entry that passed the refusal filter.
ASSIGNMENTS = {
    'read -r -a REQUESTED_DIRS <<<"$IRI_DAT_DIRS"',
    "DAT_DIRS=()",
    '*) DAT_DIRS+=("$d") ;;',
    "[ -d %s ] && DAT_DIRS+=(%s)" % (PHARLAP, PHARLAP),
}


PKG_GLOB = "IRI_PKG_DATA=/opt/git/sigmond/hf-timestd/venv/lib/python3.11/site-packages/iri2020/data"


def test_dat_dirs_never_name_the_iri2020_package_copy():
    # 2026-11-13: an updater wrote current index files straight into site-packages/iri2020/data;
    # the unpatched driver segfaults on them, and IRI broke fleet-wide.  DAT_DIRS (written without
    # a driver test) still holds only PHaRLAP's directory or a filtered override.  The package
    # copy is reached only through PKG_DIRS and install_pkg.  Every executable mention of
    # iri2020 or site-packages is PHaRLAP's path, the refusal pattern, or the venv discovery.
    import re
    code = [ln.strip() for ln in _code_lines()]
    for ln in code:
        if ln in (REFUSAL_PATTERN, PKG_GLOB):
            continue
        rest = ln.replace(PHARLAP, "").replace("iri2020_driver", "")
        assert ln.startswith("echo ") or "iri2020" not in rest, ln
        assert "site-packages" not in ln and "dist-packages" not in ln, ln
    assigned = {ln for ln in code if re.search(r"DAT_DIRS\s*(\+?=|\))|-a\s+DAT_DIRS", ln)}
    assert assigned <= ASSIGNMENTS, assigned - ASSIGNMENTS
    assert "DAT_DIRS+=(%s)" % PHARLAP in "\n".join(code)


def test_root_ignores_the_package_override():
    # Root loads coordination.env, so IRI_PKG_DATA_DIRS must not steer root's run.
    line = [ln for ln in _code_lines() if "IRI_PKG_DATA_DIRS" in ln and ln.strip().startswith("if")]
    assert line == ['if [ -n "${IRI_PKG_DATA_DIRS:-}" ] && [ "$(id -u)" -ne 0 ]; then'], line


# --- the iri2020 package copy: written only when its own driver runs cleanly on the file -------

# A stand-in for iri2020_driver: it insists on 11 arguments and on the package's other data files
# beside the index files in its working directory, and "segfaults" on an ig_rz.dat marked CRASH.
FAKE_DRIVER = """#!/bin/bash
[ $# -eq 11 ] || exit 2
[ -f ccir11.asc ] && [ -f apf107.dat ] && [ -f ig_rz.dat ] || exit 3
grep -q CRASH ig_rz.dat && kill -SEGV $$
echo "  100.0 1.0e11"
"""


def _package(tmp_path, driver=FAKE_DRIVER):
    pkg = tmp_path / "venv" / "lib" / "python3.11" / "site-packages" / "iri2020"
    pkg.mkdir(parents=True)
    data = _stale(pkg / "data")
    (data / "ccir11.asc").write_text("coefficients\n")
    pkg.chmod(0o755)                       # whatever the umask: only the owner may write
    data.chmod(0o755)
    if driver is not None:
        drv = pkg / "iri2020_driver"
        drv.write_text(driver)
        drv.chmod(0o755)
    return data


def _run_pkg(tmp_path, sources, dirs, pkgs):
    env = dict(os.environ, IRI_SOURCES=" ".join(f"file://{s}" for s in sources),
               IRI_DAT_DIRS=" ".join(str(d) for d in dirs),
               IRI_PKG_DATA_DIRS=" ".join(str(d) for d in pkgs),
               IRI_GFZ_URL=f"file://{tmp_path / 'no-gfz.txt'}")
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)


def test_a_package_whose_driver_runs_cleanly_gets_the_current_files(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    data = _package(tmp_path)
    r = _run_pkg(tmp_path, [src], [], [data])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _last(data, "apf107.dat").endswith(" fresh")
    assert _last(data, "ig_rz.dat") == "end 1"
    assert r.stdout.count("its driver ran cleanly") == 2
    for name in ("apf107.dat", "ig_rz.dat"):
        assert oct((data / name).stat().st_mode & 0o777) == "0o644"
    assert not list(data.glob(".*.??????"))
    assert (data / "ccir11.asc").read_text() == "coefficients\n"


def test_a_package_whose_driver_crashes_keeps_its_ig_rz_and_pharlap_still_updates(tmp_path):
    # The unpatched driver (806 months) on the current 854-month file: SIGSEGV.
    src = _source(tmp_path / "src", _today() + " fresh")
    (src / "ig_rz.dat").write_text(_igrz().replace("end 1", "end 1 CRASH"))
    data = _package(tmp_path)
    pharlap = _stale(tmp_path / "pharlap")
    r = _run_pkg(tmp_path, [src], [pharlap], [data])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "driver fails on the new file (exit 139)" in r.stdout
    assert _last(data, "ig_rz.dat") == "23  6 29 stale"
    assert _last(data, "apf107.dat").endswith(" fresh")      # this pair still ran cleanly
    assert _last(pharlap, "ig_rz.dat") == "end 1 CRASH"      # PHaRLAP's copy is not gated


def test_a_package_without_a_built_driver_keeps_its_files(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    data = _package(tmp_path, driver=None)
    r = _run_pkg(tmp_path, [src], [], [data])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no built iri2020_driver" in r.stdout
    for name in ("apf107.dat", "ig_rz.dat"):
        assert (data / name).read_text() == "23  6 29 stale\n"


def test_a_package_writable_by_others_is_skipped(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    data = _package(tmp_path)
    (data.parent / "iri2020_driver").chmod(0o777)
    r = _run_pkg(tmp_path, [src], [], [data])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "writable by someone other than its owner" in r.stdout
    assert (data / "ig_rz.dat").read_text() == "23  6 29 stale\n"


def test_a_symlinked_package_directory_is_skipped(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    data = _package(tmp_path)
    link = tmp_path / "pkg-link"
    link.symlink_to(data)
    r = _run_pkg(tmp_path, [src], [], [link])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "skipped" in r.stdout
    assert (data / "ig_rz.dat").read_text() == "23  6 29 stale\n"


def test_an_override_naming_the_package_copy_is_refused(tmp_path):
    # IRI_DAT_DIRS comes from coordination.env too; root must not follow it into the package.
    src = _source(tmp_path / "src", _today() + " fresh")
    base = tmp_path / "venv" / "lib" / "site-packages" / "iri2020"
    base.mkdir(parents=True)
    pkg = _stale(base / "data")
    link = tmp_path / "innocent"          # a different spelling that resolves into the package
    link.symlink_to(pkg)
    ok = _stale(tmp_path / "pharlap")
    r = _run(tmp_path, [src], [pkg, link, ok])
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("refused") == 2
    assert (pkg / "apf107.dat").read_text() == "23  6 29 stale\n"
    assert (pkg / "ig_rz.dat").read_text() == "23  6 29 stale\n"
    assert (ok / "apf107.dat").read_text().splitlines()[-1].endswith(" fresh")


# --- GFZ Potsdam: the third apf107.dat source --------------------------------------------------

GFZ_HEADER = Path(__file__).resolve().parent / "fixtures" / "gfz_Kp_ap_Ap_SN_F107_excerpt.txt"
GFZ_EPOCH = dt.date(1932, 1, 1)


def gfz_line(day, ap, f_obs, f_adj, kp=None, bsr=(2635, 24), ap_daily=None, sn=50, d=0):
    """One data line in the fixed layout of GFZ's Kp_ap_Ap_SN_F107_since_1932.txt."""
    kp = kp or [1.0] * 8
    n = (day - GFZ_EPOCH).days
    ap_daily = sum(ap) // 8 if ap_daily is None else ap_daily
    return ("%4d %02d %02d %5d %7.1f %4d %2d" % (day.year, day.month, day.day, n, n + 0.5, *bsr)
            + "".join(" %6.3f" % k for k in kp) + "".join(" %4d" % a for a in ap)
            + "  %4d %3d %8.1f %8.1f %d" % (ap_daily, sn, f_obs, f_adj, d))


def _gfz_file(path, last):
    """GFZ's real header, then synthetic days from 1957-01-01 through `last`: the converter
    begins its output at 1958-01-01, as CHAIN's apf107.dat does."""
    header = [ln for ln in GFZ_HEADER.read_text().splitlines() if ln.startswith("#")]
    day, rows = dt.date(1957, 1, 1), []
    while day <= last:
        rows.append(gfz_line(day, [day.day % 9] * 8, 100.0 + day.day, 98.0 + day.day))
        day += dt.timedelta(days=1)
    path.write_text("\n".join(header + rows) + "\n")
    return path


def _yesterday():
    return dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)


def test_when_chain_fails_apf107_comes_from_gfz_and_ig_rz_from_the_next_source(tmp_path):
    # CHAIN, 2026-11-29: HTTP 500 for over a day, while irimodel.org served a months-old copy.
    gfz = _gfz_file(tmp_path / "gfz.txt", _yesterday())
    later = _source(tmp_path / "irimodel", _today() + " irimodel")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [tmp_path / "chain-down", later], [d], gfz=gfz)
    assert r.returncode == 0, r.stdout + r.stderr
    apf = (d / "apf107.dat").read_text().splitlines()
    assert apf[0].startswith(" 58  1  1  1  1  1  1  1  1  1  1  1-11 99.0")
    y = _yesterday()
    assert apf[-1].startswith("%3d%3d%3d" % (y.year % 100, y.month, y.day))
    assert len(apf) == (y - dt.date(1958, 1, 1)).days + 1
    assert _last(d, "ig_rz.dat") == "end 1"  # from irimodel; chain was down
    assert oct((d / "apf107.dat").stat().st_mode & 0o777) == "0o644"


def test_a_fresh_chain_file_means_gfz_is_never_fetched(tmp_path):
    chain = _source(tmp_path / "chain", _today() + " chain")
    gfz = _gfz_file(tmp_path / "gfz.txt", _yesterday())
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [chain], [d], gfz=gfz)
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(gfz) not in r.stdout
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith(" chain")


def test_a_stale_chain_file_also_falls_to_gfz(tmp_path):
    stale = _source(tmp_path / "chain", "26  7 28 old mirror")
    gfz = _gfz_file(tmp_path / "gfz.txt", _yesterday())
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [stale], [d], gfz=gfz)
    assert "days old" in r.stdout
    y = _yesterday()
    assert (d / "apf107.dat").read_text().splitlines()[-1].startswith(
        "%3d%3d%3d" % (y.year % 100, y.month, y.day))


def test_a_malformed_gfz_file_falls_through_to_irimodel(tmp_path):
    gfz = _gfz_file(tmp_path / "gfz.txt", _yesterday())
    gfz.write_text(gfz.read_text()[:-40])          # cut the last line short
    later = _source(tmp_path / "irimodel", _today() + " irimodel")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [tmp_path / "chain-down", later], [d], gfz=gfz)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"Fetching file://{gfz}" in r.stdout and "gfz_apf107" in r.stdout + r.stderr
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith(" irimodel")


def test_a_stale_gfz_file_is_rejected_by_the_age_check(tmp_path):
    gfz = _gfz_file(tmp_path / "gfz.txt", _yesterday() - dt.timedelta(days=30))
    later = _source(tmp_path / "irimodel", _today() + " irimodel")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [tmp_path / "chain-down", later], [d], gfz=gfz)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "days old" in r.stdout
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith(" irimodel")


def test_a_file_ending_in_the_future_is_rejected(tmp_path):
    ahead = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=3)
    future = _source(tmp_path / "future", ahead.strftime("%y %m %d") + " future")
    fresh = _source(tmp_path / "fresh", _today() + " fresh")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [future, fresh], [d])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "in the future" in r.stdout
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith(" fresh")


def test_a_gfz_file_over_the_size_cap_is_not_downloaded(tmp_path):
    big = tmp_path / "gfz.txt"
    with open(big, "wb") as fh:
        fh.truncate(20_000_001)                  # sparse: past curl's --max-filesize 20000000
    later = _source(tmp_path / "irimodel", _today() + " irimodel")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [tmp_path / "chain-down", later], [d], gfz=big)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"curl failed for file://{big}" in r.stdout
    assert (d / "apf107.dat").read_text().splitlines()[-1].endswith(" irimodel")


def test_the_gfz_download_has_its_own_time_limit_and_size_cap():
    # GFZ's file is ~5.5 MB: 60 s fails below ~90 KB/s, so it gets 180 s, and a 20 MB cap.
    gfz = [ln for ln in _code_lines() if '"$GFZ_URL"' in ln and "download" in ln]
    assert gfz and all("180" in ln and "20000000" in ln for ln in gfz), gfz


def _failing_source(path, name):
    """A source serving the other file fresh and nothing for `name`."""
    src = _source(path, _today() + " fresh")
    (src / name).unlink()
    return src


def test_a_stale_ig_rz_loses_to_the_next_source(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    old = _source(tmp_path / "old", _today() + " fresh")
    (old / "ig_rz.dat").write_text(_igrz(created=now - dt.timedelta(days=200), last=(5, 2026)))
    good = _source(tmp_path / "good", _today() + " fresh")
    (good / "ig_rz.dat").write_text(_igrz().replace("end 1", "end 2"))
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [old, good], [d])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "before this month" in r.stdout
    assert _last(d, "ig_rz.dat") == "end 2"


def test_an_ig_rz_created_long_ago_is_rejected_even_if_its_range_reaches_today(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    src = _source(tmp_path / "src", _today() + " fresh")
    (src / "ig_rz.dat").write_text(_igrz(created=now - dt.timedelta(days=200)))
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [src], [d])
    assert r.returncode != 0
    assert "days old" in r.stdout
    assert _last(d, "ig_rz.dat") == "23  6 29 stale"


def test_a_fresh_ig_rz_installs(tmp_path):
    src = _source(tmp_path / "src", _today() + " fresh")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [src], [d])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _last(d, "ig_rz.dat") == "end 1"


def test_apf107_failing_everywhere_still_installs_ig_rz_and_exits_nonzero(tmp_path):
    src = _failing_source(tmp_path / "src", "apf107.dat")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [src], [d])
    assert r.returncode != 0
    assert "all sources failed for apf107.dat" in r.stdout
    assert _last(d, "ig_rz.dat") == "end 1"
    assert _last(d, "apf107.dat") == "23  6 29 stale"


def test_ig_rz_failing_everywhere_still_installs_apf107_and_exits_nonzero(tmp_path):
    src = _failing_source(tmp_path / "src", "ig_rz.dat")
    d = _stale(tmp_path / "pkg")
    r = _run(tmp_path, [src], [d])
    assert r.returncode != 0
    assert "all sources failed for ig_rz.dat" in r.stdout
    assert _last(d, "apf107.dat").endswith("fresh")
    assert _last(d, "ig_rz.dat") == "23  6 29 stale"


# --- the probe never runs the driver as root, nor across owners -------------------------------

# A `stat` that reports chosen owners: FAKE_UID for every path, FAKE_DRV_UID for the driver.
# Everything else (sizes, gids) passes through to the real stat.
FAKE_STAT = """#!/bin/bash
if [ "$1" = -c ] && [ "$2" = %u ]; then
    p="${@: -1}"
    case "$p" in *iri2020_driver) [ -n "${FAKE_DRV_UID:-}" ] && { echo "$FAKE_DRV_UID"; exit 0; } ;; esac
    [ -n "${FAKE_UID:-}" ] && { echo "$FAKE_UID"; exit 0; }
fi
exec @REALSTAT@ "$@"
"""

# The driver leaves a mark when it runs, so a test can prove it did not.
MARKING_DRIVER = """#!/bin/bash
touch "$(dirname "$0")/RAN"
echo "  100.0 1.0e11"
"""


def _run_with_owners(tmp_path, data, **owners):
    import shutil
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "stat").write_text(FAKE_STAT.replace("@REALSTAT@", shutil.which("stat")))
    (fake / "stat").chmod(0o755)
    src = _source(tmp_path / "src", _today() + " fresh")
    env = dict(os.environ, IRI_SOURCES=f"file://{src}", IRI_DAT_DIRS="",
               IRI_PKG_DATA_DIRS=str(data), IRI_GFZ_URL=f"file://{tmp_path / 'no-gfz.txt'}",
               PATH=f"{fake}:{os.environ['PATH']}", **owners)
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)


def test_a_root_owned_package_is_skipped_and_its_driver_never_runs(tmp_path):
    data = _package(tmp_path, driver=MARKING_DRIVER)
    r = _run_with_owners(tmp_path, data, FAKE_UID="0")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "owned by root" in r.stdout
    assert not (data.parent / "RAN").exists()
    assert (data / "ig_rz.dat").read_text() == "23  6 29 stale\n"


def test_a_driver_owned_by_another_user_is_skipped_and_never_runs(tmp_path):
    data = _package(tmp_path, driver=MARKING_DRIVER)
    r = _run_with_owners(tmp_path, data, FAKE_DRV_UID=str(os.getuid() + 1))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "different owners" in r.stdout
    assert not (data.parent / "RAN").exists()
    assert (data / "ig_rz.dat").read_text() == "23  6 29 stale\n"


def test_the_marking_driver_does_run_when_the_owners_agree(tmp_path):
    # Control for the two tests above: the same fake stat, owners consistent, and it runs.
    data = _package(tmp_path, driver=MARKING_DRIVER)
    r = _run_with_owners(tmp_path, data)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (data.parent / "RAN").exists()
    assert _last(data, "ig_rz.dat") == "end 1"


def test_root_always_drops_to_the_verified_owner():
    code = "\n".join(_code_lines())
    assert 'as=(setpriv --reuid="$uid" --regid="$gid" --clear-groups)' in code
    assert "as+=(--no-new-privs)" in code
    # the uid-0 refusal comes before any exec of the driver
    assert code.index('if [ "$uid" -eq 0 ]; then') < code.index('timeout 30 "${as[@]}" "$drv"')


# --- the fleet copy: sigmondb_public.iri_indices on the public hosts ------------------------------
#
# wd30 keeps the last good CHAIN copy of each file and publishes it to the public hosts
# (wsprdaemon-server sigmondb/iri_indices.py).  A station reads it anonymously over HTTPS when
# CHAIN fails, before irimodel.org.  A fake curl stands in for the hosts: an https:// URL is
# answered from FLEET_DIR/<host>/<name>.jsonl (exit 22 when absent), anything else goes to the
# real curl, and every call's arguments land in CURL_LOG.

FAKE_CURL = r"""#!/bin/bash
printf '%s\x1f' "$@" >>"$CURL_LOG"; echo >>"$CURL_LOG"
url="${@: -1}" out="" name=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    case "${args[i]}" in
        -o) out="${args[i+1]}" ;;
        --data-urlencode) case "${args[i+1]}" in *apf107.dat*) name=apf107.dat ;; *ig_rz.dat*) name=ig_rz.dat ;; esac ;;
    esac
done
case "$url" in
    https://*)
        host=${url#https://}; host=${host%%/*}
        f="$FLEET_DIR/$host/$name.jsonl"
        [ -n "$name" ] && [ -f "$f" ] || { echo "curl: (22) The requested URL returned error: 404" >&2; exit 22; }
        cp "$f" "$out" ;;
    *) exec @REALCURL@ "$@" ;;
esac
"""


def _fleet_row(name, body, sha=None):
    import hashlib
    import json
    return json.dumps({"name": name, "body": body,
                       "sha256": sha or hashlib.sha256(body.encode()).hexdigest()}) + "\n"


def _fleet_host(tmp_path, host, apf_last=None, igrz=None, rows=None):
    """A public host serving iri_indices: the two fresh files unless told otherwise."""
    d = tmp_path / "fleet" / host
    d.mkdir(parents=True)
    apf = "y" * 2000 + "\n" + (apf_last or _today() + " fleet") + "\n"
    (d / "apf107.dat.jsonl").write_text(_fleet_row("apf107.dat", apf))
    (d / "ig_rz.dat.jsonl").write_text(_fleet_row("ig_rz.dat", igrz or _igrz().replace("end 1", "end 2 fleet")))
    for name, text in (rows or {}).items():
        (d / f"{name}.jsonl").write_text(text)
    return d


def _run_fleet(tmp_path, sources, dirs, hosts):
    import shutil
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    (fake / "curl").write_text(FAKE_CURL.replace("@REALCURL@", shutil.which("curl")))
    (fake / "curl").chmod(0o755)
    log = tmp_path / "curl.log"
    env = dict(os.environ, IRI_SOURCES=" ".join(s if s == "@fleet" else f"file://{s}" for s in sources),
               IRI_DAT_DIRS=" ".join(str(d) for d in dirs),
               IRI_GFZ_URL=f"file://{tmp_path / 'no-gfz.txt'}",
               IRI_FLEET_HOSTS=" ".join(hosts), FLEET_DIR=str(tmp_path / "fleet"),
               CURL_LOG=str(log), PATH=f"{fake}:{os.environ['PATH']}")
    r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    calls = [ln.split("\x1f")[:-1] for ln in log.read_text().splitlines()] if log.exists() else []
    return r, calls


def _https_calls(calls):
    return [c for c in calls if c[-1].startswith("https://")]


def test_when_chain_fails_both_files_come_from_the_fleet_before_irimodel(tmp_path):
    _fleet_host(tmp_path, "wd1.example")
    later = _source(tmp_path / "irimodel", _today() + " irimodel")
    d = _stale(tmp_path / "pharlap")
    r, calls = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet", later], [d],
                          ["https://wd1.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _last(d, "apf107.dat") == _today() + " fleet"
    assert _last(d, "ig_rz.dat") == "end 2 fleet"
    assert "irimodel" not in r.stdout
    assert oct((d / "apf107.dat").stat().st_mode & 0o777) == "0o644"


def test_the_fleet_read_is_anonymous_https_with_the_identifying_agent(tmp_path):
    _fleet_host(tmp_path, "wd1.example")
    d = _stale(tmp_path / "pharlap")
    r, calls = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet"], [d],
                          ["https://wd1.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    fleet = _https_calls(calls)
    assert len(fleet) == 2
    for c, name in zip(fleet, ("apf107.dat", "ig_rz.dat")):
        assert c[-1] == "https://wd1.example/"
        assert c[c.index("--proto") + 1] == "=https" and "-G" in c
        q = c[c.index("--data-urlencode") + 1]
        assert q == ("query=SELECT name, body, sha256 FROM sigmondb_public.iri_indices "
                     f"WHERE name = '{name}' FORMAT JSONEachRow")
        assert c[c.index("-A") + 1].startswith("hf-timestd/update-iri-indices")
        assert "-u" not in c and "--user" not in c


def test_a_stale_fleet_copy_goes_through_the_same_checks_and_loses(tmp_path):
    _fleet_host(tmp_path, "wd1.example", apf_last="26  7 28 old fleet",
                igrz=_igrz(last=(1, 2026)))
    later = _source(tmp_path / "irimodel", _today() + " irimodel")
    d = _stale(tmp_path / "pharlap")
    r, _ = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet", later], [d],
                      ["https://wd1.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "days old" in r.stdout and "before this month" in r.stdout
    assert _last(d, "apf107.dat").endswith(" irimodel")
    assert _last(d, "ig_rz.dat") == "end 1"


def test_a_body_that_does_not_match_its_sha256_is_refused(tmp_path):
    body = "y" * 2000 + "\n" + _today() + " cut\n"
    _fleet_host(tmp_path, "wd1.example",
                rows={"apf107.dat": _fleet_row("apf107.dat", body, sha="0" * 64)})
    _fleet_host(tmp_path, "wd2.example")
    d = _stale(tmp_path / "pharlap")
    r, _ = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet"], [d],
                      ["https://wd1.example", "https://wd2.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "sha256" in r.stdout + r.stderr
    assert _last(d, "apf107.dat") == _today() + " fleet"       # from the second host


def test_a_host_without_the_row_or_with_two_falls_to_the_next(tmp_path):
    _fleet_host(tmp_path, "wd1.example", rows={"apf107.dat": "", "ig_rz.dat":
                _fleet_row("ig_rz.dat", _igrz()) * 2})
    _fleet_host(tmp_path, "wd2.example")
    d = _stale(tmp_path / "pharlap")
    r, calls = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet"], [d],
                          ["https://wd1.example", "https://wd2.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _last(d, "apf107.dat") == _today() + " fleet"
    assert _last(d, "ig_rz.dat") == "end 2 fleet"
    assert len(_https_calls(calls)) == 4


def test_a_down_host_falls_to_the_next(tmp_path):
    _fleet_host(tmp_path, "wd2.example")
    d = _stale(tmp_path / "pharlap")
    r, _ = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet"], [d],
                      ["https://wd1.example", "https://wd2.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _last(d, "ig_rz.dat") == "end 2 fleet"


def test_a_fleet_host_that_is_not_https_is_never_asked(tmp_path):
    _fleet_host(tmp_path, "wd1.example")
    d = _stale(tmp_path / "pharlap")
    r, calls = _run_fleet(tmp_path, [tmp_path / "chain-down", "@fleet"], [d],
                          ["http://wd1.example", "file:///etc"])
    assert r.returncode != 0
    assert r.stdout.count("not https") == 4
    assert not [c for c in calls if "wd1.example" in c[-1] or c[-1] == "file:///etc/"]
    assert _last(d, "apf107.dat") == "23  6 29 stale"


def test_a_fresh_chain_means_the_fleet_is_never_asked(tmp_path):
    chain = _source(tmp_path / "chain", _today() + " chain")
    _fleet_host(tmp_path, "wd1.example")
    d = _stale(tmp_path / "pharlap")
    r, calls = _run_fleet(tmp_path, [chain, "@fleet"], [d], ["https://wd1.example"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _https_calls(calls)
    assert _last(d, "apf107.dat").endswith(" chain")


def test_the_default_order_is_chain_then_the_fleet_then_irimodel():
    code = "\n".join(_code_lines())
    assert 'SOURCES=${IRI_SOURCES:-"$PRIMARY $FLEET_TOKEN $FALLBACK"}' in code
    assert ('FLEET_HOSTS=${IRI_FLEET_HOSTS:-"https://db2.wspr.live https://wd1.wsprdaemon.org '
            'https://wd2.wsprdaemon.org"}') in code
