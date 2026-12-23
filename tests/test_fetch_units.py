import tomllib
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]

def _unit(name): return (ROOT / "systemd" / name).read_text()

def test_ionex_unit_reads_hf_timestds_credential_and_script():
    u = _unit("timestd-ionex-download.service")
    assert "Environment=NETRC=/etc/hf-timestd/earthdata-netrc" in u
    assert "ExecStart=/opt/git/sigmond/hf-timestd/scripts/download_ionex_daily.sh" in u
    assert "User=timestd" in u and "hamsci-physics" not in u

def test_iri_unit_runs_as_root_and_writes_only_the_two_iri_data_directories():
    u = _unit("timestd-iri-update.service")
    assert "User=root" in u and "ReadWritePaths=-/opt/pharlap_4.7.4/dat/iri2020" in u
    assert "ExecStart=/opt/git/sigmond/hf-timestd/scripts/update-iri-indices.sh" in u
    # CHAIN 60 + GFZ 180 + 3 fleet hosts x 30 + irimodel.org 60 s for apf107.dat (390 s),
    # CHAIN 60 + 3 x 30 + irimodel.org 60 s for ig_rz (210 s), plus a 30 s driver test per file
    assert "TimeoutStartSec=900" in u
    # PHaRLAP's directory and the iri2020 package's data directory, nothing else of the venv
    assert [l for l in u.splitlines() if l.startswith("ReadWritePaths=")] == [
        "ReadWritePaths=-/opt/pharlap_4.7.4/dat/iri2020",
        "ReadWritePaths=-/opt/git/sigmond/hf-timestd/venv/lib/python3.11/site-packages/iri2020/data"]

def test_timers_keep_their_schedules():
    assert "OnCalendar=*-*-* 02/3:10:00 UTC" in _unit("timestd-ionex-download.timer")
    assert "OnCalendar=*-*-* 04:30:00" in _unit("timestd-iri-update.timer")

def test_deploy_lists_the_timers_and_their_moves():
    sd = tomllib.loads((ROOT / "deploy.toml").read_text())["systemd"]
    assert {"timestd-ionex-download.timer", "timestd-iri-update.timer"} <= set(sd["units"])
    assert [m["to"] for m in sd["moves"]] == ["timestd-ionex-download.timer", "timestd-iri-update.timer"]

def test_installer_copies_the_fetch_units():
    s = (ROOT / "scripts" / "install.sh").read_text()
    for f in ("timestd-ionex-download.service", "timestd-ionex-download.timer",
              "timestd-iri-update.service", "timestd-iri-update.timer"):
        assert f in s, f


def test_the_package_data_path_agrees_across_installer_updater_and_unit():
    # A unit cannot glob, so the venv's Python version is pinned in three places.
    import re
    ver = re.search(r'uv venv "\$VENV_DIR" --python (3\.\d+)',
                    (ROOT / "scripts" / "install.sh").read_text()).group(1)
    path = f"/opt/git/sigmond/hf-timestd/venv/lib/python{ver}/site-packages/iri2020/data"
    assert f"IRI_PKG_DATA={path}" in (ROOT / "scripts" / "update-iri-indices.sh").read_text()
    assert f"ReadWritePaths=-{path}" in _unit("timestd-iri-update.service")
