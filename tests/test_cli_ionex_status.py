"""`hf-timestd data sources`: the IONEX check ages the IGS files on their own."""
import os
import time

from hf_timestd.cli import _ionex_status

NOW = 1_800_000_000.0


def _touch(d, name, age_h):
    p = d / name
    p.write_bytes(b"x")
    os.utime(p, (NOW - age_h * 3600, NOW - age_h * 3600))


def test_fresh_forecast_does_not_hide_stale_igs(tmp_path):
    _touch(tmp_path, "COD0OPSP0D_20263570000_01D_01H_GIM.INX.gz", 1)
    _touch(tmp_path, "IGS0OPSRAP_20263520000_01D_02H_GIM.INX.gz", 100)
    rep, problems = _ionex_status(tmp_path, NOW)
    assert rep["age_hours"] == 1.0 and rep["igs_age_hours"] == 100.0
    assert any("IGS" in p for p in problems)


def test_recent_igs_is_clean(tmp_path):
    _touch(tmp_path, "COD0OPSP0D_20263570000_01D_01H_GIM.INX.gz", 1)
    _touch(tmp_path, "IGS0OPSRAP_20263560000_01D_02H_GIM.INX.gz", 30)
    rep, problems = _ionex_status(tmp_path, NOW)
    assert rep["igs_newest"].startswith("IGS0OPSRAP") and problems == []


def test_no_igs_file_is_a_problem(tmp_path):
    _touch(tmp_path, "COD0OPSP0D_20263570000_01D_01H_GIM.INX.gz", 1)
    rep, problems = _ionex_status(tmp_path, NOW)
    assert rep["igs_newest"] is None and problems


def test_empty_dir_mentions_mirror(tmp_path):
    rep, problems = _ionex_status(tmp_path, NOW)
    assert "wd30 mirror" in rep["status"] and problems == []
