"""
Unit tests for hf_timestd.core.earthdata_auth

Centralized helpers for locating, validating, and using NASA Earthdata
credentials from a netrc file. Tests cover the credential search ladder,
permission checks, parse-error paths, and the requests.Session factory.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from hf_timestd.core import earthdata_auth
from hf_timestd.core.earthdata_auth import (
    EARTHDATA_HOST,
    SYSTEM_NETRC,
    check_earthdata_credentials,
    find_netrc_path,
    get_cddis_session,
    validate_netrc,
)


# =============================================================================
# Helpers
# =============================================================================


def _write_netrc(path: Path, content: str = None, mode: int = 0o600):
    if content is None:
        content = (
            f"machine {EARTHDATA_HOST}\n"
            "  login alice\n"
            "  password s3cr3t\n"
        )
    path.write_text(content)
    path.chmod(mode)
    return path


# =============================================================================
# find_netrc_path
# =============================================================================


class TestFindNetrcPath:
    def test_returns_none_when_no_sources(self, monkeypatch, tmp_path):
        monkeypatch.delenv('NETRC', raising=False)
        # Point SYSTEM_NETRC and home to non-existent paths
        monkeypatch.setattr(earthdata_auth, 'SYSTEM_NETRC', tmp_path / 'absent_sys')
        monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path / 'absent_home'))
        assert find_netrc_path() is None

    def test_env_variable_takes_priority(self, monkeypatch, tmp_path):
        env = _write_netrc(tmp_path / 'env_netrc')
        monkeypatch.setenv('NETRC', str(env))
        # System-wide also exists but should be skipped
        sys_p = _write_netrc(tmp_path / 'sys_netrc')
        monkeypatch.setattr(earthdata_auth, 'SYSTEM_NETRC', sys_p)
        assert find_netrc_path() == env

    def test_warns_when_env_var_points_to_missing_file(
            self, monkeypatch, tmp_path, caplog):
        monkeypatch.setenv('NETRC', str(tmp_path / 'absent'))
        # System-wide path also absent → expect None and a warning
        monkeypatch.setattr(earthdata_auth, 'SYSTEM_NETRC', tmp_path / 'absent_sys')
        monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path / 'absent_home'))
        result = find_netrc_path()
        assert result is None
        assert any('non-existent' in r.message for r in caplog.records)

    def test_falls_back_to_system_netrc(self, monkeypatch, tmp_path):
        monkeypatch.delenv('NETRC', raising=False)
        sys_p = _write_netrc(tmp_path / 'sys_netrc')
        monkeypatch.setattr(earthdata_auth, 'SYSTEM_NETRC', sys_p)
        # Make ~/.netrc absent
        monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path / 'absent_home'))
        assert find_netrc_path() == sys_p

    def test_falls_back_to_home_netrc(self, monkeypatch, tmp_path):
        monkeypatch.delenv('NETRC', raising=False)
        home = tmp_path / 'home'
        home.mkdir()
        home_netrc = _write_netrc(home / '.netrc')
        monkeypatch.setattr(Path, 'home', staticmethod(lambda: home))
        # System netrc absent
        monkeypatch.setattr(earthdata_auth, 'SYSTEM_NETRC',
                            tmp_path / 'sys_absent')
        assert find_netrc_path() == home_netrc


# =============================================================================
# validate_netrc
# =============================================================================


class TestValidateNetrc:
    def test_missing_file(self, tmp_path):
        ok, msg = validate_netrc(tmp_path / 'absent')
        assert ok is False
        assert 'not found' in msg

    def test_wrong_permissions_rejected(self, tmp_path):
        f = _write_netrc(tmp_path / 'netrc', mode=0o644)
        ok, msg = validate_netrc(f)
        assert ok is False
        assert '0o644' in msg or 'permissions' in msg

    def test_no_earthdata_entry(self, tmp_path):
        f = _write_netrc(tmp_path / 'netrc', content=(
            "machine other.example.com\n"
            "  login foo\n"
            "  password bar\n"
        ))
        ok, msg = validate_netrc(f)
        assert ok is False
        assert EARTHDATA_HOST in msg

    def test_incomplete_credentials(self, tmp_path):
        f = _write_netrc(tmp_path / 'netrc', content=(
            f"machine {EARTHDATA_HOST}\n"
            "  login \n"
            "  password \n"
        ))
        ok, msg = validate_netrc(f)
        assert ok is False
        assert 'Incomplete' in msg

    def test_unparseable_netrc(self, tmp_path):
        f = tmp_path / 'netrc'
        f.write_text("garbage that doesn't parse")
        f.chmod(0o600)
        ok, msg = validate_netrc(f)
        assert ok is False
        assert 'parse' in msg

    def test_valid_netrc(self, tmp_path):
        f = _write_netrc(tmp_path / 'netrc')
        ok, msg = validate_netrc(f)
        assert ok is True
        assert 'OK' in msg


# =============================================================================
# get_cddis_session
# =============================================================================


class TestGetCDDISSession:
    def test_raises_when_no_netrc_found(self, monkeypatch, tmp_path):
        monkeypatch.setattr(earthdata_auth, 'find_netrc_path', lambda: None)
        with pytest.raises(FileNotFoundError, match="Earthdata"):
            get_cddis_session()

    def test_raises_when_netrc_invalid(self, monkeypatch, tmp_path):
        f = _write_netrc(tmp_path / 'netrc', mode=0o644)
        monkeypatch.setattr(earthdata_auth, 'find_netrc_path', lambda: f)
        with pytest.raises(ValueError):
            get_cddis_session()

    def test_session_uses_basic_auth_from_netrc(self, monkeypatch, tmp_path):
        f = _write_netrc(tmp_path / 'netrc')
        monkeypatch.setattr(earthdata_auth, 'find_netrc_path', lambda: f)
        session = get_cddis_session()
        assert session.auth == ('alice', 's3cr3t')


# =============================================================================
# check_earthdata_credentials
# =============================================================================


class TestCheckEarthdataCredentials:
    def test_missing_netrc_returns_false(self, monkeypatch):
        monkeypatch.setattr(earthdata_auth, 'find_netrc_path', lambda: None)
        ok, msg = check_earthdata_credentials()
        assert ok is False
        assert 'not found' in msg

    def test_valid_netrc_returns_true(self, monkeypatch, tmp_path):
        f = _write_netrc(tmp_path / 'netrc')
        monkeypatch.setattr(earthdata_auth, 'find_netrc_path', lambda: f)
        ok, msg = check_earthdata_credentials()
        assert ok is True
        assert 'OK' in msg


# =============================================================================
# hf-timestd's own credential path, and adoption from hamsci-physics
# =============================================================================


def test_default_netrc_is_hf_timestds():
    assert SYSTEM_NETRC == Path('/etc/hf-timestd/earthdata-netrc')


def test_adopt_netrc_copies_with_mode_and_owner(tmp_path):
    import os, stat
    from hf_timestd.core.earthdata_auth import adopt_netrc
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_text("machine urs.earthdata.nasa.gov login u password p\n")
    os.chmod(src, 0o600)
    assert adopt_netrc(src, dst) == "copied"
    assert dst.read_text() == src.read_text()
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600
    assert (dst.stat().st_uid, dst.stat().st_gid) == (src.stat().st_uid, src.stat().st_gid)


def test_adopt_netrc_keeps_an_existing_destination(tmp_path):
    from hf_timestd.core.earthdata_auth import adopt_netrc
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_text("new\n")
    dst.write_text("old\n")
    assert adopt_netrc(src, dst) == "kept"
    assert dst.read_text() == "old\n"


def test_adopt_netrc_reports_an_absent_source(tmp_path):
    from hf_timestd.core.earthdata_auth import adopt_netrc
    assert adopt_netrc(tmp_path / "none", tmp_path / "c") == "absent"
    assert not (tmp_path / "c").exists()


def test_cli_adopt_netrc_prints_one_word_and_no_secret(tmp_path, capsys):
    import argparse, os
    from hf_timestd.cli import _cmd_data_adopt_netrc
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_text("machine urs.earthdata.nasa.gov login u password hunter2\n")
    os.chmod(src, 0o600)
    ns = argparse.Namespace(netrc_from=str(src), netrc_to=str(dst))
    assert _cmd_data_adopt_netrc(ns) == 0
    out = capsys.readouterr().out
    assert out == f"earthdata netrc: copied ({dst})\n" and "hunter2" not in out
    assert _cmd_data_adopt_netrc(ns) == 0
    assert "kept" in capsys.readouterr().out


def test_adopt_netrc_refuses_a_symlinked_source_and_writes_nothing(tmp_path):
    from hf_timestd.core.earthdata_auth import adopt_netrc
    secret = tmp_path / "root_only"
    secret.write_text("TOP SECRET\n")
    src, dst = tmp_path / "a", tmp_path / "sub" / "b"
    src.symlink_to(secret)
    assert adopt_netrc(src, dst) == "refused"
    assert not dst.exists()
    assert not dst.parent.exists() or not list(dst.parent.iterdir())


def test_adopt_netrc_refuses_a_non_regular_source(tmp_path):
    import os
    from hf_timestd.core.earthdata_auth import adopt_netrc
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert adopt_netrc(fifo, tmp_path / "b") == "refused"
    assert not (tmp_path / "b").exists()


def test_cli_adopt_netrc_exits_1_on_refusal(tmp_path, capsys):
    import argparse
    from hf_timestd.cli import _cmd_data_adopt_netrc
    secret = tmp_path / "s"; secret.write_text("TOP SECRET\n")
    src = tmp_path / "a"; src.symlink_to(secret)
    ns = argparse.Namespace(netrc_from=str(src), netrc_to=str(tmp_path / "b"))
    assert _cmd_data_adopt_netrc(ns) == 1
    assert "refused" in capsys.readouterr().out and not (tmp_path / "b").exists()


# =============================================================================
# Redirect handling: CDDIS sends every download through the Earthdata login host
# =============================================================================


class _FakeResponse:
    def __init__(self, url):
        import requests
        self.request = requests.Request('GET', url).prepare()


class TestCDDISSessionRedirectAuth:
    """requests drops Authorization on a cross-host redirect and puts it back only
    from a netrc it finds itself (NETRC env or ~/.netrc). Run by hand without
    NETRC, the CDDIS -> urs.earthdata.nasa.gov hop lost the login and the
    caller saved the Earthdata login page (HTTP 200) as an IONEX file."""

    def _session(self, monkeypatch, tmp_path):
        f = _write_netrc(tmp_path / 'netrc')
        monkeypatch.setattr(earthdata_auth, 'find_netrc_path', lambda: f)
        monkeypatch.delenv('NETRC', raising=False)
        monkeypatch.setattr(Path, 'home', staticmethod(lambda: tmp_path / 'no_home'))
        monkeypatch.setenv('HOME', str(tmp_path / 'no_home'))
        return get_cddis_session()

    def _redirect(self, session, src, dst):
        import requests
        prep = requests.Request('GET', dst, auth=session.auth).prepare()
        session.rebuild_auth(prep, _FakeResponse(src))
        return prep.headers

    def test_keeps_login_on_redirect_to_earthdata(self, monkeypatch, tmp_path):
        s = self._session(monkeypatch, tmp_path)
        h = self._redirect(s, 'https://cddis.nasa.gov/archive/x.gz',
                           f'https://{EARTHDATA_HOST}/oauth/authorize?client_id=1')
        assert 'Authorization' in h

    def test_drops_login_on_redirect_to_another_host(self, monkeypatch, tmp_path):
        s = self._session(monkeypatch, tmp_path)
        h = self._redirect(s, 'https://cddis.nasa.gov/archive/x.gz',
                           'https://example.org/x.gz')
        assert 'Authorization' not in h
