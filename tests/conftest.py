import sys
from pathlib import Path

import pytest

# pytest puts tests/ itself on sys.path, so a sibling test module is
# importable by bare name but "tests" is not importable as a package.
# Three test files use `from tests.<sibling> import ...`; two of them
# failed collection outright, and the third carried a hand-rolled
# sys.path insertion with a comment calling the other two "a known
# pre-existing environment issue".  Putting the repo root on the path
# once, here, makes "tests" resolve as an implicit namespace package for
# every test rather than for whichever file remembered the workaround.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


@pytest.fixture(autouse=True)
def _chain_delay_path_in_tmp(tmp_path, monkeypatch):
    """Keep every test's judge off /var/lib.

    OffsetJudge reads offset_judge.DEFAULT_CHAIN_DELAY_PATH at
    construction time when ``chain_delay_path`` is not configured; a
    judge built with defaults would otherwise load (and could write) the
    production record.  Covers tests/unit too.
    """
    from hf_timestd.core import offset_judge
    monkeypatch.setattr(offset_judge, "DEFAULT_CHAIN_DELAY_PATH",
                        str(tmp_path / "t6_chain_delay.json"))


# --- TMPDIR leak guard (ledger devbox-tmp-inode-exhaustion) ---------------
# The devbox /tmp is a small tmpfs; on 2026-12-15 leaked tempfile dirs used
# every inode.  For the whole session, point tempfile (and every child
# process, through TMPDIR) at a private directory, kept short so AF_UNIX
# socket paths made under it stay within their 108-byte limit.
# A test that leaves something there fails the session at teardown and names
# what it left.  Use tmp_path, a `with TemporaryDirectory()` block, or
# self.addCleanup(shutil.rmtree, d) for anything made with mkdtemp.
import os as _os
import pathlib as _pathlib
import shutil as _shutil
import tempfile as _tempfile

import pytest

# Fixed-name entries that code keeps in the temp dir on purpose: one per
# host, not a leak (hamsci-dsp's iono cache, uv's lock files).  The guard
# removes them with its dir.
_TMPDIR_GUARD_ALLOW = ("hamsci_dsp_iono_cache", "uv-")


@pytest.fixture(scope="session", autouse=True)
def _tmpdir_leak_guard(tmp_path_factory):
    tmp_path_factory.getbasetemp()   # fix pytest's basetemp before TMPDIR moves
    guard = _pathlib.Path(_tempfile.mkdtemp(prefix="tg"))
    old_env, old_tempdir = _os.environ.get("TMPDIR"), _tempfile.tempdir
    _os.environ["TMPDIR"] = str(guard)
    _tempfile.tempdir = str(guard)
    try:
        yield guard
    finally:
        if old_env is None:
            _os.environ.pop("TMPDIR", None)
        else:
            _os.environ["TMPDIR"] = old_env
        _tempfile.tempdir = old_tempdir
        left = sorted(p.name for p in guard.iterdir()
                      if not p.name.startswith(_TMPDIR_GUARD_ALLOW))
        _shutil.rmtree(guard, ignore_errors=True)
        if left:
            pytest.fail(f"tests left {len(left)} entries in TMPDIR "
                        f"(first: {left[:5]}); clean up temp dirs",
                        pytrace=False)
