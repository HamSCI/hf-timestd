"""download_ionex: never keep a non-gzip reply as a map, and try the fleet mirror first.

On 2026-12-23 a hand-run backfill on B4 saved the Earthdata login page (HTML,
HTTP 200) under four .INX.gz names; later runs then took those files as already
downloaded."""

import gzip
import importlib.util
from datetime import date
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    'ionex_integration', Path(__file__).resolve().parents[1] / 'scripts' / 'ionex_integration.py')
ionex = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ionex)

GZ = gzip.compress(b'     1.0            IONEX VERSION / TYPE\n')
HTML = b'<!DOCTYPE html><html><head><title>Earthdata Login</title></head></html>'


class _Resp:
    def __init__(self, status, body=b''):
        self.status_code = status
        self._body = body

    def iter_content(self, chunk_size=8192):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]


class _Session:
    """Answers by URL prefix; records every URL asked for."""

    def __init__(self, routes, log):
        self.routes, self.log, self.auth = routes, log, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kw):
        self.log.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return _Resp(404)


@pytest.fixture
def fake(monkeypatch):
    log, routes = [], {}
    monkeypatch.setattr(ionex, 'get_cddis_session', lambda: _Session(routes, log), raising=False)
    monkeypatch.setattr(ionex, '_HAS_CDDIS_AUTH', True)
    monkeypatch.setattr(ionex.requests, 'Session', lambda: _Session(routes, log))
    # Empty disables the built-in fleet mirror, so each test names its own.
    monkeypatch.setenv('IONEX_MIRROR_URL', '')
    return routes, log


DAY = '2026-12-11'
CDDIS = 'https://cddis.nasa.gov/'
MIRROR = 'https://mirror.example/ionex/'


def test_login_page_from_cddis_is_not_saved(fake, tmp_path):
    routes, _ = fake
    routes[CDDIS] = _Resp(200, HTML)
    assert ionex.download_ionex(DAY, tmp_path, max_days_back=0) is None
    assert list(tmp_path.iterdir()) == []


def test_gzip_from_cddis_is_saved(fake, tmp_path):
    routes, _ = fake
    routes[CDDIS] = _Resp(200, GZ)
    out = ionex.download_ionex(DAY, tmp_path, max_days_back=0)
    assert out is not None and out.read_bytes() == GZ


def test_existing_html_file_is_replaced(fake, tmp_path):
    routes, _ = fake
    name = ionex.get_ionex_filename(date(2026, 12, 11), 'FIN')
    (tmp_path / name).write_bytes(HTML)
    routes[CDDIS] = _Resp(200, GZ)
    out = ionex.download_ionex(DAY, tmp_path, max_days_back=0)
    assert out == tmp_path / name and out.read_bytes() == GZ


def test_mirror_is_tried_before_cddis(fake, tmp_path):
    routes, log = fake
    routes[MIRROR] = _Resp(200, GZ)
    out = ionex.download_ionex(DAY, tmp_path, max_days_back=0, mirror_url=MIRROR)
    assert out.read_bytes() == GZ
    assert all(u.startswith(MIRROR) for u in log)


def test_mirror_url_from_environment(fake, tmp_path, monkeypatch):
    routes, log = fake
    monkeypatch.setenv('IONEX_MIRROR_URL', MIRROR)
    routes[MIRROR] = _Resp(200, GZ)
    assert ionex.download_ionex(DAY, tmp_path, max_days_back=0) is not None
    assert log[0].startswith(MIRROR)


def test_mirror_miss_falls_back_to_cddis(fake, tmp_path):
    routes, log = fake
    routes[CDDIS] = _Resp(200, GZ)
    out = ionex.download_ionex(DAY, tmp_path, max_days_back=0, mirror_url=MIRROR)
    assert out.read_bytes() == GZ
    assert log[0].startswith(MIRROR) and any(u.startswith(CDDIS) for u in log)


def test_html_from_mirror_falls_back_to_cddis(fake, tmp_path):
    routes, _ = fake
    routes[MIRROR] = _Resp(200, HTML)
    routes[CDDIS] = _Resp(200, GZ)
    out = ionex.download_ionex(DAY, tmp_path, max_days_back=0, mirror_url=MIRROR)
    assert out.read_bytes() == GZ


def test_no_credentials_uses_mirror_only(fake, tmp_path, monkeypatch):
    """A station with no Earthdata netrc still gets maps from the mirror, and a
    mirror miss returns None instead of raising."""
    routes, log = fake

    def no_creds():
        raise FileNotFoundError("No NASA Earthdata credentials found")
    monkeypatch.setattr(ionex, 'get_cddis_session', no_creds)
    assert ionex.download_ionex(DAY, tmp_path, max_days_back=0, mirror_url=MIRROR) is None
    routes[MIRROR] = _Resp(200, GZ)
    assert ionex.download_ionex(DAY, tmp_path, max_days_back=0, mirror_url=MIRROR) is not None


def test_fleet_mirror_is_the_default(fake, tmp_path, monkeypatch):
    """With IONEX_MIRROR_URL unset, every station reads the wd30 fleet mirror."""
    routes, log = fake
    monkeypatch.delenv('IONEX_MIRROR_URL')
    assert ionex.DEFAULT_MIRROR_URL == 'https://wd30.wsprdaemon.org/gnss-products/'
    routes[ionex.DEFAULT_MIRROR_URL] = _Resp(200, GZ)
    assert ionex.download_ionex(DAY, tmp_path, max_days_back=0) is not None
    assert log[0].startswith(ionex.DEFAULT_MIRROR_URL)


def test_empty_environment_disables_mirror(fake, tmp_path):
    routes, log = fake
    routes[CDDIS] = _Resp(200, GZ)
    assert ionex.download_ionex(DAY, tmp_path, max_days_back=0) is not None
    assert all(u.startswith(CDDIS) for u in log)


TODAY = date(2026, 12, 23)   # DOY 357: P0D 357, P1D 358, past days 354-356
P0D = 'COD0OPSP0D_20263570000_01D_01H_GIM.INX.gz'
P1D = 'COD0OPSP1D_20263580000_01D_01H_GIM.INX.gz'


def test_recent_fetches_forecasts_and_three_days(fake, tmp_path, monkeypatch):
    routes, log = fake
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)
    routes[MIRROR] = _Resp(200, GZ)
    n = ionex.download_recent(tmp_path, TODAY)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert P0D in names and P1D in names
    assert sum(x.startswith("IGS0OPSFIN") for x in names) == 3 and n == 5
    assert len(names) == 5


def test_recent_refreshes_forecasts_not_past_days(fake, tmp_path, monkeypatch):
    routes, log = fake
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)
    routes[MIRROR] = _Resp(200, GZ)
    ionex.download_recent(tmp_path, TODAY)
    log.clear()
    n = ionex.download_recent(tmp_path, TODAY)
    assert n == 2
    assert sorted(log) == sorted([MIRROR + P0D, MIRROR + P1D])


def test_recent_falls_to_cod_rapid(fake, tmp_path, monkeypatch):
    routes, log = fake
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)
    routes[MIRROR + "COD0OPSRAP"] = _Resp(200, GZ)   # every other name answers 404
    n = ionex.download_recent(tmp_path, TODAY)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert n == 3 and len(names) == 3
    assert all(x.startswith("COD0OPSRAP") for x in names)


def test_recent_mirror_down_returns_zero(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)

    class _Down:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kw):
            raise ionex.requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(ionex, 'get_cddis_session', lambda: _Down(), raising=False)
    monkeypatch.setattr(ionex.requests, 'Session', lambda: _Down())
    assert ionex.download_recent(tmp_path, TODAY) == 0
    assert list(tmp_path.iterdir()) == []


def test_recent_skips_day_with_equal_or_better_rank(fake, tmp_path, monkeypatch):
    routes, log = fake
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)
    routes[MIRROR] = _Resp(200, GZ)
    (tmp_path / "COD0OPSRAP_20263560000_01D_01H_GIM.INX.gz").write_bytes(GZ)
    (tmp_path / "IGS0OPSRAP_20263550000_01D_02H_GIM.INX.gz").write_bytes(GZ)
    (tmp_path / "IGS0OPSFIN_20263540000_01D_02H_GIM.INX.gz").write_bytes(GZ)
    ionex.download_recent(tmp_path, TODAY)
    asked = [u.rsplit('/', 1)[1] for u in log]
    assert not any('3540000' in a for a in asked)            # FIN held: no request
    assert not any('3550000' in a and 'FIN' not in a and 'COD' in a for a in asked)
    assert any('IGS0OPSFIN_20263550000' in a for a in asked)  # RAP held: FIN may upgrade
    assert any('IGS0OPSFIN_20263560000' in a for a in asked)  # COD RAP held: upgrade tried
    assert (tmp_path / "COD0OPSRAP_20263560000_01D_01H_GIM.INX.gz").exists()


def test_recent_stops_requesting_after_budget(fake, tmp_path, monkeypatch):
    routes, log = fake
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)
    routes[MIRROR] = _Resp(200, GZ)
    now = [0.0]

    def clock():
        return now[0]
    monkeypatch.setattr(ionex.time, 'monotonic', clock)
    real_get = _Session.get

    def get(self, url, **kw):
        now[0] += 400.0          # each request "takes" 400 s
        return real_get(self, url, **kw)
    monkeypatch.setattr(_Session, 'get', get)
    n = ionex.download_recent(tmp_path, TODAY, deadline_s=600.0)
    assert len(log) == 2 and n == 2          # third request never starts


def test_recent_no_cddis_request_after_budget(fake, tmp_path, monkeypatch):
    """A mirror miss must not be followed by a CDDIS request once the budget is gone."""
    routes, log = fake
    monkeypatch.setenv("IONEX_MIRROR_URL", MIRROR)
    routes[CDDIS] = _Resp(200, GZ)       # mirror unrouted: 404
    now = [0.0]
    monkeypatch.setattr(ionex.time, 'monotonic', lambda: now[0])
    real_get = _Session.get

    def get(self, url, **kw):
        now[0] += 700.0                   # the mirror request eats the budget
        return real_get(self, url, **kw)
    monkeypatch.setattr(_Session, 'get', get)
    assert ionex.download_recent(tmp_path, TODAY, deadline_s=600.0) == 0
    assert len(log) == 1 and log[0].startswith(MIRROR)
