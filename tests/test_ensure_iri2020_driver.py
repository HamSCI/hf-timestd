"""ensure-iri2020-driver.sh rebuilds the iri2020 package's Fortran driver when the installed
source no longer matches the stamp beside the driver, and never fails the install.

A fake venv python stands in for the package's build: it writes a driver script and counts
builds, so no compiler runs here."""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ensure-iri2020-driver.sh"
INSTALL = ROOT / "scripts" / "install.sh"

FAKE_PYTHON = """#!/bin/bash
# stands in for venv/bin/python -I -c 'from iri2020.build import build; build()'
case "$*" in *"build()"*) ;; *) exit 3 ;; esac
echo build >> "$IRI2020_PKG_DIR/../builds"
[ -n "${FAKE_BUILD_FAIL:-}" ] && { echo "gfortran: error: boom" >&2; exit 1; }
mkdir -p "$IRI2020_PKG_DIR/build"
printf '#!/bin/bash\\n[ $# -eq 11 ] && [ -f ig_rz.dat ] && echo "  100.0 1.0e11"\\n' \\
    > "$IRI2020_PKG_DIR/iri2020_driver"
chmod 755 "$IRI2020_PKG_DIR/iri2020_driver"
"""


def _venv(tmp_path):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text(FAKE_PYTHON)
    py.chmod(0o755)
    pkg = venv / "lib" / "python3.11" / "site-packages" / "iri2020"
    (pkg / "src").mkdir(parents=True)
    (pkg / "data").mkdir()
    (pkg / "data" / "ig_rz.dat").write_text("1,1958,11,2023,\n")
    (pkg / "CMakeLists.txt").write_text("project(iri2020)\n")
    (pkg / "src" / "CMakeLists.txt").write_text("add_library(iri OBJECT irifun.for)\n")
    (pkg / "src" / "irifun.for").write_text("      real aig(1200)\n")
    (pkg / "src" / "iri_driver.f90").write_text("program iri_driver\n")
    return venv, pkg


def _run(venv, pkg, path=None, **env):
    e = dict(os.environ, TIMESTD_VENV=str(venv), IRI2020_PKG_DIR=str(pkg), **env)
    if path is not None:
        e["PATH"] = path
    return subprocess.run(["bash", str(SCRIPT)], env=e, capture_output=True, text=True)


def _builds(pkg):
    f = pkg.parent / "builds"
    return len(f.read_text().splitlines()) if f.exists() else 0


def _path_without(tmp_path, tool):
    """A PATH holding everything the script needs except `tool`."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for t in ("bash", "sha256sum", "cut", "cat", "rm", "mktemp", "tail", "sed", "id",
              "dirname", "tee", "chmod", "mkdir", "cmake", "gfortran"):
        found = shutil.which(t)
        if t != tool and found:
            (bin_ / t).symlink_to(found)
    return str(bin_)


def _need_toolchain():
    import pytest
    if not (shutil.which("cmake") and shutil.which("gfortran")):
        pytest.skip("cmake and gfortran must be on PATH for the build path")


def test_no_driver_builds_one_and_stamps_it(tmp_path):
    _need_toolchain()
    venv, pkg = _venv(tmp_path)
    r = _run(venv, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (pkg / "iri2020_driver").exists() and (pkg / ".iri2020_driver.source").exists()
    assert "no driver is built" in r.stdout and _builds(pkg) == 1


def test_a_matching_stamp_means_no_rebuild(tmp_path):
    _need_toolchain()
    venv, pkg = _venv(tmp_path)
    _run(venv, pkg)
    r = _run(venv, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "matches its source" in r.stdout and _builds(pkg) == 1


def test_changed_source_deletes_the_old_driver_and_build_dir_and_rebuilds(tmp_path):
    # The fleet case: uv sync installs the fork's source beside the upstream driver.
    _need_toolchain()
    venv, pkg = _venv(tmp_path)
    _run(venv, pkg)
    (pkg / "build" / "stale-object.o").write_text("old\n")
    (pkg / "src" / "irifun.for").write_text("      real aig(806)\n")
    r = _run(venv, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "its source changed" in r.stdout and _builds(pkg) == 2
    assert not (pkg / "build" / "stale-object.o").exists()


def test_a_driver_without_a_stamp_is_rebuilt(tmp_path):
    # Every station today: a driver the package built on first use, never stamped.
    _need_toolchain()
    venv, pkg = _venv(tmp_path)
    (pkg / "iri2020_driver").write_text("#!/bin/bash\nexit 0\n")
    (pkg / "iri2020_driver").chmod(0o755)
    r = _run(venv, pkg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "carries no source stamp" in r.stdout
    assert _builds(pkg) == 1 and (pkg / ".iri2020_driver.source").exists()


def test_a_failed_build_exits_nonzero_leaves_no_driver_and_logs_why(tmp_path):
    _need_toolchain()
    venv, pkg = _venv(tmp_path)
    r = _run(venv, pkg, FAKE_BUILD_FAIL="1")
    assert r.returncode == 1
    assert "build FAILED" in r.stderr and "gfortran: error: boom" in r.stderr
    assert not (pkg / "iri2020_driver").exists()
    assert not (pkg / ".iri2020_driver.source").exists()
    assert (pkg / "data" / "ig_rz.dat").exists()        # nothing else touched


def test_without_cmake_the_existing_driver_stays(tmp_path):
    venv, pkg = _venv(tmp_path)
    old = pkg / "iri2020_driver"
    old.write_text("#!/bin/bash\necho old\n")
    old.chmod(0o755)
    r = _run(venv, pkg, path=_path_without(tmp_path, "cmake"))
    assert r.returncode == 1
    assert "cmake not installed" in r.stderr
    assert old.read_text() == "#!/bin/bash\necho old\n" and _builds(pkg) == 0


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
