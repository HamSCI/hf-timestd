"""ensure-iri2020-driver.sh rebuilds the iri2020 package's Fortran driver when the installed
source no longer matches the stamp beside the driver.  It builds in a staging directory and
renames the result over the old driver, so the package never lacks a driver, and a failure
leaves the old one untouched.

A fake cmake stands in for the build: it writes a driver script into the staged source and
records whether the package's driver existed while it ran.  No compiler runs here."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ensure-iri2020-driver.sh"
INSTALL = ROOT / "scripts" / "install.sh"

FAKE_CMAKE = """#!/bin/bash
# cmake -S SRC -B BUILD  |  cmake --build BUILD --parallel
log="$IRI2020_PKG_DIR/../builds"
[ -e "$IRI2020_PKG_DIR/iri2020_driver" ] || echo "DRIVER ABSENT during $1" >> "$log"
if [ "$1" = --build ]; then
    echo build >> "$log"
    [ -n "${FAKE_BUILD_FAIL:-}" ] && { echo "gfortran: error: boom" >&2; exit 1; }
    src=$(dirname "$2")
    printf '#!/bin/bash\\n[ $# -eq 11 ] && [ -f ig_rz.dat ] && echo "  new 100.0"\\n' \\
        > "$src/iri2020_driver"
    chmod 755 "$src/iri2020_driver"
else
    mkdir -p "$4"
fi
"""

OLD_DRIVER = "#!/bin/bash\necho old\n"


def _env(tmp_path, pkg, path=None, **extra):
    fake = tmp_path / "fakebin"
    if not fake.exists():
        fake.mkdir()
        (fake / "cmake").write_text(FAKE_CMAKE)
        (fake / "gfortran").write_text("#!/bin/bash\nexit 0\n")
        for f in ("cmake", "gfortran"):
            (fake / f).chmod(0o755)
    e = dict(os.environ, TIMESTD_VENV=str(tmp_path / "venv"), IRI2020_PKG_DIR=str(pkg), **extra)
    e["PATH"] = path if path is not None else f"{fake}:{os.environ['PATH']}"
    return e


def _pkg(tmp_path, old_driver=True):
    pkg = tmp_path / "venv" / "lib" / "python3.11" / "site-packages" / "iri2020"
    (pkg / "src").mkdir(parents=True)
    (pkg / "data").mkdir()
    (pkg / "data" / "ig_rz.dat").write_text("1,1958,11,2023,\n")
    (pkg / "CMakeLists.txt").write_text("project(iri2020)\n")
    (pkg / "src" / "CMakeLists.txt").write_text("add_library(iri OBJECT irifun.for)\n")
    (pkg / "src" / "irifun.for").write_text("      real aig(1200)\n")
    (pkg / "src" / "iri_driver.f90").write_text("program iri_driver\n")
    if old_driver:
        (pkg / "iri2020_driver").write_text(OLD_DRIVER)
        (pkg / "iri2020_driver").chmod(0o755)
    (pkg / "build").mkdir()
    (pkg / "build" / "lazy-build-object.o").write_text("in use\n")
    return pkg


def _run(tmp_path, pkg, **kw):
    return subprocess.run(["bash", str(SCRIPT)], env=_env(tmp_path, pkg, **kw),
                          capture_output=True, text=True)


def _log(pkg):
    f = pkg.parent / "builds"
    return f.read_text().splitlines() if f.exists() else []


def _no_stage_left(pkg):
    return not list(pkg.parent.glob(".iri2020-driver-stage.*"))


def test_an_unstamped_driver_is_replaced_by_a_staged_build(tmp_path):
    # Every station today: a driver the package built on first use, never stamped.
    pkg = _pkg(tmp_path)
    r = _run(tmp_path, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "carries no source stamp" in r.stdout
    assert "new 100.0" in (pkg / "iri2020_driver").read_text()
    assert (pkg / ".iri2020_driver.source").exists()
    assert _log(pkg) == ["build"]                     # and the driver never went missing
    assert _no_stage_left(pkg)


def test_a_matching_stamp_means_no_rebuild(tmp_path):
    pkg = _pkg(tmp_path)
    _run(tmp_path, pkg)
    r = _run(tmp_path, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "matches its source" in r.stdout and _log(pkg) == ["build"]


def test_changed_source_rebuilds_without_touching_the_packages_build_dir(tmp_path):
    # The fleet case: uv sync installs the fork's source beside the upstream driver, while a
    # service may be using the package's own build/ for a lazy build.
    pkg = _pkg(tmp_path)
    _run(tmp_path, pkg)
    (pkg / "src" / "irifun.for").write_text("      real aig(806)\n")
    r = _run(tmp_path, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "its source changed" in r.stdout and _log(pkg) == ["build", "build"]
    assert (pkg / "build" / "lazy-build-object.o").read_text() == "in use\n"


def test_no_driver_at_all_gets_one(tmp_path):
    pkg = _pkg(tmp_path, old_driver=False)
    r = _run(tmp_path, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no driver is built" in r.stdout
    assert "new 100.0" in (pkg / "iri2020_driver").read_text()


def test_a_failed_build_leaves_the_old_driver_byte_identical(tmp_path):
    pkg = _pkg(tmp_path)
    r = _run(tmp_path, pkg, FAKE_BUILD_FAIL="1")
    assert r.returncode == 1
    assert "build FAILED; the old driver is left as it was" in r.stderr
    assert "gfortran: error: boom" in r.stderr
    assert (pkg / "iri2020_driver").read_text() == OLD_DRIVER
    assert os.access(pkg / "iri2020_driver", os.X_OK)
    assert not (pkg / ".iri2020_driver.source").exists()
    assert (pkg / "build" / "lazy-build-object.o").exists()
    assert _no_stage_left(pkg)


def test_a_new_driver_that_fails_its_test_run_is_not_installed(tmp_path):
    pkg = _pkg(tmp_path)
    (pkg / "data" / "ig_rz.dat").unlink()             # the fake driver needs ig_rz.dat
    r = _run(tmp_path, pkg)
    assert r.returncode == 1
    assert "failed its test run" in r.stderr
    assert (pkg / "iri2020_driver").read_text() == OLD_DRIVER


def test_without_cmake_the_existing_driver_stays(tmp_path):
    pkg = _pkg(tmp_path)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for t in ("bash", "sh", "sha256sum", "cut", "cat", "id", "dirname"):
        (bin_ / t).symlink_to(shutil.which(t))
    r = _run(tmp_path, pkg, path=str(bin_))
    assert r.returncode == 1
    assert "cmake gfortran not installed" in r.stderr
    assert (pkg / "iri2020_driver").read_text() == OLD_DRIVER and _log(pkg) == []


def test_the_script_never_removes_the_packages_driver_or_build_dir():
    code = [ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")]
    for ln in code:
        if "rm " in ln:
            assert "$drv" not in ln and "$pkg" not in ln, ln
    assert not any('"$pkg/build"' in ln for ln in code)
    assert any('mv -T -- "$stage/iri2020_driver" "$drv"' in ln for ln in code)


def test_install_sh_runs_it_after_uv_sync_without_failing_the_install():
    s = INSTALL.read_text()
    call = s.index('bash "$PROJECT_DIR/scripts/ensure-iri2020-driver.sh"')
    assert s.index("uv sync --project") < call
    assert '|| log_warn "iri2020 driver not current' in s[call:call + 200]
    assert 'IRI_BUILD_USER="$INSTALL_USER"' in s[call - 200:call]


def test_install_sh_installs_cmake_beside_gfortran():
    s = INSTALL.read_text()
    block = s[s.index("APT_PACKAGES=("):]
    block = block[:block.index(")\n")]
    assert "gfortran" in block and "cmake" in block


def test_install_sh_refreshes_the_iri_indices_after_the_driver_without_blocking():
    s = INSTALL.read_text()
    start = s.index("systemctl start --no-block timestd-iri-update.service")
    assert s.index('bash "$PROJECT_DIR/scripts/ensure-iri2020-driver.sh"') < start
    assert "log_warn" in s[start:start + 300]
    # under --no-restart nothing starts; the operator is told how
    assert "systemctl start timestd-iri-update.service" in s[s.index("skipped — --no-restart"):]
