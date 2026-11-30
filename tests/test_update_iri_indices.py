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


def test_the_updater_never_targets_the_iri2020_package_copy():
    # 2026-11-13: an updater wrote current index files into site-packages/iri2020/data; that
    # package's Fortran driver segfaults on them, and IRI broke fleet-wide.  Only PHaRLAP's copy
    # may be refreshed.  Every executable mention of iri2020 is PHaRLAP's path, except the one
    # refusal pattern; no executable line names site-packages (again except that pattern);
    # and DAT_DIRS is assigned only in the known forms.
    import re
    code = [ln.strip() for ln in _code_lines()]
    for ln in code:
        if ln == REFUSAL_PATTERN:
            continue
        rest = ln.replace(PHARLAP, "")
        assert "iri2020" not in rest, ln
        assert "site-packages" not in ln and "dist-packages" not in ln, ln
    assigned = {ln for ln in code if re.search(r"DAT_DIRS\s*(\+?=|\))|-a\s+DAT_DIRS", ln)}
    assert assigned <= ASSIGNMENTS, assigned - ASSIGNMENTS
    assert "DAT_DIRS+=(%s)" % PHARLAP in "\n".join(code)


def test_a_discovery_run_writes_nowhere_under_an_iri2020_package_path(tmp_path):
    # Trace a real discovery run (IRI_DAT_DIRS unset) and require that no path under
    # site-packages or iri2020/data appears in any command it executes.
    r = subprocess.run(["bash", "-x", str(SCRIPT)], capture_output=True, text=True,
                       env={k: v for k, v in dict(os.environ, IRI_SOURCES="file:///nonexistent",
                                                 IRI_GFZ_URL="file:///nonexistent").items()
                            if k != "IRI_DAT_DIRS"})
    trace = r.stdout + r.stderr
    assert "site-packages" not in trace and "iri2020/data" not in trace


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
