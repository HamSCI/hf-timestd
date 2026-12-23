#!/usr/bin/env python3
"""
IONEX Data Integration - Download and Parse IGS Global Ionosphere Maps

This module handles downloading and parsing IONEX (IONosphere Map EXchange) files
from NASA CDDIS IGS Global Ionosphere Maps (GIM) for GPS TEC data.

IONEX Format:
- 2.5° × 5° grid (latitude × longitude) or 5° × 5° for rapid products
- 2-hour cadence (12 maps per day)
- VTEC in TECU (Total Electron Content Units, 10^16 electrons/m²)

Data Source: NASA CDDIS IGS Global Ionosphere Maps
- Base URL: https://cddis.nasa.gov/archive/gnss/products/ionex/
- Directory Structure: YYYY/DDD/ (year/day-of-year)
- Products: IGS Final (most accurate, 1-2 week latency)

Filename Formats:
- Modern (post-Nov 27, 2022): IGS0OPSFIN_YYYYDDD0000_01D_02H_GIM.INX.gz
- Legacy (pre-Nov 27, 2022): igsgDDD0.YYi.Z

Authentication:
Requires NASA Earthdata Login credentials in ~/.netrc:
    machine urs.earthdata.nasa.gov
        login YOUR_USERNAME
        password YOUR_PASSWORD

Usage:
    # Download IONEX for a specific date
    ionex_file = download_ionex('2025-12-23', output_dir='/var/lib/timestd/ionex')
    
    # Parse and interpolate
    vtec = interpolate_ionex_vtec(ionex_file, lat=40.5, lon=-100.2, timestamp='2025-12-23T12:00:00Z')
"""

import os
import gzip
import time
import requests
from datetime import datetime, timedelta, date
from pathlib import Path
from typing import Optional, Tuple, List
import numpy as np
import logging

# IONEXParser is owned by the package (P-H18); re-exported here so the
# standalone ionex_* scripts keep importing it from ionex_integration.
from hamsci_dsp.ionosphere.ionex import IONEXParser  # noqa: F401

try:
    from hf_timestd.core.earthdata_auth import get_cddis_session, check_earthdata_credentials
    _HAS_CDDIS_AUTH = True
except ImportError:
    _HAS_CDDIS_AUTH = False

logger = logging.getLogger(__name__)


def get_ionex_filename(target_date: date, product_type: str = 'FIN') -> str:
    """
    Returns the correct IGS GIM filename based on the naming convention and product type.
    
    IGS switched from legacy 8.3 format to long product filenames on Nov 27, 2022.
    
    Product Types:
        - FIN (Final): Most accurate, ~14-17 day latency
        - RAP (Rapid): Good accuracy (~2-3 TECU), ~1 day latency
    
    Args:
        target_date: Date for which to get filename
        product_type: 'FIN' for Final (default) or 'RAP' for Rapid
        
    Returns:
        Filename string (without path)
    """
    year = target_date.year
    yy = target_date.strftime("%y")
    doy = target_date.strftime("%j")
    
    # Switch logic: Nov 27, 2022 (GPS Week 2238)
    if target_date >= date(2022, 11, 27):
        # Modern Long Filename
        # Final: IGS0OPSFIN_YYYYDDD0000_01D_02H_GIM.INX.gz
        # Rapid: IGS0OPSRAP_YYYYDDD0000_01D_02H_GIM.INX.gz
        return f"IGS0OPS{product_type}_{year}{doy}0000_01D_02H_GIM.INX.gz"
    else:
        # Legacy Short Filename
        # Final: igsgDDD0.YYi.Z
        # Rapid: igrgDDD0.YYi.Z
        prefix = 'igsg' if product_type == 'FIN' else 'igrg'
        return f"{prefix}{doy}0.{yy}i.Z"


GZIP_MAGIC = b'\x1f\x8b'


def _is_gzip(path: Path) -> bool:
    """True when the file starts with the gzip magic bytes, as every IONEX .gz does."""
    try:
        with open(path, 'rb') as f:
            return f.read(2) == GZIP_MAGIC
    except OSError:
        return False


def _fetch(session, url: str, output_file: Path) -> str:
    """GET url into output_file.  Returns 'ok', 'auth' (401), 'not_gzip' (a 200
    reply that is not gzip, e.g. a login page; nothing kept), 'missing' (404 or
    another status) or 'error' (timeout or connection failure)."""
    try:
        with session:
            response = session.get(url, allow_redirects=True, stream=True, timeout=60)
            if response.status_code == 401:
                return 'auth'
            if response.status_code != 200:
                logger.debug(f"HTTP {response.status_code} for {url}")
                return 'missing'
            tmp = output_file.with_name(output_file.name + '.part')
            with open(tmp, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
    except requests.exceptions.Timeout:
        logger.warning(f"Download timeout: {url}")
        return 'error'
    except requests.exceptions.RequestException as e:
        logger.debug(f"Download failed for {url}: {e}")
        return 'error'
    if not _is_gzip(tmp):
        tmp.unlink(missing_ok=True)
        return 'not_gzip'
    tmp.replace(output_file)
    return 'ok'


# The fleet mirror on wd30 (wsprdaemon-server sigmondb ionex-fetch) holds the
# IGS maps fetched once with an Earthdata login, so stations need no login of
# their own.  IONEX_MIRROR_URL overrides it; set it empty for CDDIS only.
DEFAULT_MIRROR_URL = 'https://wd30.wsprdaemon.org/gnss-products/'


def download_ionex(
    date_str: str, 
    output_dir: Path = Path('/tmp/ionex'), 
    max_days_back: int = 14,
    prefer_rapid: bool = False,
    mirror_url: Optional[str] = None,
) -> Optional[Path]:
    """
    Download IGS Global Ionosphere Map (IONEX) file for a specific date.
    
    Uses NASA CDDIS archive with Earthdata Login authentication via ~/.netrc.
    Automatically selects correct filename format based on date.
    
    Strategy:
    1. Try Final product for requested date (most accurate, ~14-17 day latency)
    2. If not found, try Rapid product for same date (~1 day latency, ~2-3 TECU accuracy)
    3. Search backwards up to max_days_back days, trying Final then Rapid for each
    
    Args:
        date_str: Date string (YYYY-MM-DD)
        output_dir: Directory to save IONEX files
        max_days_back: Maximum days to search backwards if requested date unavailable (default: 14)
        prefer_rapid: If True, try Rapid before Final (for lower latency)
        mirror_url: A fleet mirror serving the same filenames flat, tried before
            CDDIS without credentials.  Default: the IONEX_MIRROR_URL environment
            variable if set (empty means CDDIS only), else DEFAULT_MIRROR_URL.
    
    Returns:
        Path to downloaded file, or None if failed
    """
    # Parse date
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        target_date = dt.date()
    except ValueError as e:
        logger.error(f"Invalid date format '{date_str}': {e}")
        return None
    
    # Ensure output directory exists
    output_dir.mkdir(parents=True, exist_ok=True)
    
    # Product types to try (order depends on prefer_rapid)
    if prefer_rapid:
        product_types = ['RAP', 'FIN']  # Rapid first for freshness
    else:
        product_types = ['FIN', 'RAP']  # Final first for accuracy
    
    base_url = "https://cddis.nasa.gov/archive/gnss/products/ionex/"
    if mirror_url is None:
        mirror_url = os.environ.get('IONEX_MIRROR_URL', DEFAULT_MIRROR_URL) or None
    if mirror_url:
        mirror_url = mirror_url.rstrip('/') + '/'

    # Try requested date first, then search backwards
    for days_offset in range(max_days_back + 1):
        attempt_date = target_date - timedelta(days=days_offset)
        year = attempt_date.year
        doy = attempt_date.strftime("%j")

        # Try each product type for this date
        for product_type in product_types:
            filename = get_ionex_filename(attempt_date, product_type)
            file_url = f"{base_url}{year}/{doy}/{filename}"
            output_file = output_dir / filename
            product_name = "Final" if product_type == 'FIN' else "Rapid"

            # Check if already downloaded (and really a map: an earlier run
            # may have saved an Earthdata login page under this name)
            if output_file.exists():
                if _is_gzip(output_file):
                    if days_offset > 0:
                        logger.info(f"Using existing {product_name} IONEX from {days_offset} days ago: {output_file}")
                    else:
                        logger.info(f"IONEX {product_name} file already exists: {output_file}")
                    return output_file
                logger.warning(f"Removing {output_file}: not gzip data (a saved login or error page)")
                output_file.unlink()

            if days_offset == 0 and product_type == product_types[0]:
                logger.info(f"Downloading IONEX {product_name}: {filename}")
            else:
                logger.debug(f"Trying {product_name} {days_offset} days back: {filename}")

            # 1. The fleet mirror, if configured: no credentials, plain GET
            if mirror_url:
                status = _fetch(requests.Session(), mirror_url + filename, output_file)
                if status == 'ok':
                    logger.info(f"✓ Downloaded {product_name} IONEX from mirror: {output_file}")
                    return output_file
                if status == 'not_gzip':
                    logger.warning(f"Mirror {mirror_url} returned non-gzip data for {filename}; trying CDDIS")

            # 2. CDDIS, through Earthdata Login
            if not _HAS_CDDIS_AUTH:
                session = requests.Session()
            else:
                try:
                    session = get_cddis_session()
                except (FileNotFoundError, ValueError) as e:
                    if not mirror_url:
                        logger.error(f"No usable Earthdata credentials: {e}")
                        return None
                    logger.debug(f"No Earthdata credentials; mirror only: {e}")
                    continue
            status = _fetch(session, file_url, output_file)
            if status == 'ok':
                logger.info(f"✓ Downloaded {product_name} IONEX: {output_file} ({output_file.stat().st_size} bytes)")
                if days_offset > 0:
                    logger.info(f"  (from {days_offset} days before requested date)")
                return output_file
            if status in ('auth', 'not_gzip'):
                # 401, or HTTP 200 carrying the Earthdata login page: the login
                # was refused or never sent.  Every later file would fail alike.
                logger.error(f"Authentication failed for CDDIS ({status}). Check credentials:")
                logger.error("  File: /etc/hf-timestd/earthdata-netrc (or ~/.netrc)")
                logger.error("  Required contents:")
                logger.error("    machine urs.earthdata.nasa.gov")
                logger.error("    login YOUR_USERNAME")
                logger.error("    password YOUR_PASSWORD")
                logger.error("  and the account must have CDDIS authorized; see docs/NASA_EARTHDATA_SETUP.md.")
                return None

    logger.error(f"Could not find any IONEX files (Final or Rapid) within {max_days_back} days of {date_str}")
    return None


def _recent_name(prefix: str, day: date, resolution: str) -> str:
    return f"{prefix}_{day.year}{day.strftime('%j')}0000_01D_{resolution}_GIM.INX.gz"


def _fetch_named(filename: str, day: date, output_dir: Path, mirror_url: Optional[str],
                 out_of_time=lambda: False) -> bool:
    """Fetch one map into output_dir: the mirror first, then CDDIS when
    credentials exist.  True when a gzip file was written.  Never raises."""
    output_file = output_dir / filename
    if mirror_url:
        status = _fetch(requests.Session(), mirror_url + filename, output_file)
        if status == 'ok':
            return True
        if status == 'not_gzip':
            logger.warning(f"Mirror {mirror_url} returned non-gzip data for {filename}")
    if out_of_time():
        return False
    if not _HAS_CDDIS_AUTH:
        session = requests.Session()
    else:
        try:
            session = get_cddis_session()
        except (FileNotFoundError, ValueError) as e:
            logger.debug(f"No Earthdata credentials; mirror only: {e}")
            return False
    url = f"https://cddis.nasa.gov/archive/gnss/products/ionex/{day.year}/{day.strftime('%j')}/{filename}"
    return _fetch(session, url, output_file) == 'ok'


def download_recent(
    output_dir: Path,
    today: date,
    mirror_url: Optional[str] = None,
    back_days: int = 3,
    deadline_s: float = 600.0,
) -> int:
    """Keep the newest maps in output_dir.  Returns the number of files written.

    - today's CODE forecast (P0D) and tomorrow's (P1D), refetched every run;
    - for each of the last back_days days (today-1 ... today-back_days), the
      best of IGS FIN > IGS RAP > COD RAP, skipping a day that already holds
      a gzip file of equal or higher rank.  A lower-rank file is kept.

    Network errors are logged, never raised.  After deadline_s seconds of wall
    time no further request starts; the count so far is returned.
    """
    if mirror_url is None:
        mirror_url = os.environ.get('IONEX_MIRROR_URL', DEFAULT_MIRROR_URL) or None
    if mirror_url:
        mirror_url = mirror_url.rstrip('/') + '/'
    output_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    t_end = time.monotonic() + deadline_s

    def out_of_time() -> bool:
        if time.monotonic() < t_end:
            return False
        logger.warning(f"download_recent: {deadline_s:.0f} s budget used; stopping")
        return True

    for offset, prefix in ((0, 'COD0OPSP0D'), (1, 'COD0OPSP1D')):
        day = today + timedelta(days=offset)
        name = _recent_name(prefix, day, '01H')
        if out_of_time():
            return written
        if _fetch_named(name, day, output_dir, mirror_url, out_of_time):
            written += 1
            logger.info(f"Refreshed {name}")

    for back in range(1, back_days + 1):
        day = today - timedelta(days=back)
        ranked = [_recent_name('IGS0OPSFIN', day, '02H'),
                  _recent_name('IGS0OPSRAP', day, '02H'),
                  _recent_name('COD0OPSRAP', day, '01H')]
        held = [i for i, n in enumerate(ranked) if _is_gzip(output_dir / n)]
        best = min(held) if held else len(ranked)
        for name in ranked[:best]:   # only ranks above what the day holds
            if out_of_time():
                return written
            if _fetch_named(name, day, output_dir, mirror_url, out_of_time):
                written += 1
                logger.info(f"Fetched {name}")
                break
    return written


def interpolate_ionex_vtec(
    ionex_file: Path,
    lat: float,
    lon: float,
    timestamp: str
) -> Optional[float]:
    """
    Convenience function to parse and interpolate IONEX VTEC.
    
    Args:
        ionex_file: Path to IONEX file
        lat: Latitude (degrees)
        lon: Longitude (degrees)
        timestamp: ISO 8601 timestamp string
    
    Returns:
        VTEC in TECU, or None if not available
    """
    parser = IONEXParser(ionex_file)
    dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    return parser.interpolate(lat, lon, dt)


if __name__ == '__main__':
    # Command-line interface for downloading IONEX files
    import sys
    import argparse
    
    parser = argparse.ArgumentParser(description='Download IONEX files from NASA CDDIS')
    parser.add_argument('date', nargs='?', help='Date to download (YYYY-MM-DD)')
    parser.add_argument('--recent', action='store_true',
                        help="Fetch today's and tomorrow's CODE forecast and the best map of the last 3 days; always exits 0")
    parser.add_argument('--output-dir', '-o', type=Path, default=Path('/var/lib/timestd/ionex'),
                        help='Output directory for IONEX files')
    parser.add_argument('--max-days-back', '-d', type=int, default=7,
                        help='Maximum days to search backwards (default: 7 with Rapid fallback)')
    parser.add_argument('--prefer-rapid', '-r', action='store_true',
                        help='Prefer Rapid products over Final (fresher but slightly less accurate)')
    parser.add_argument('--mirror-url', default=None,
                        help='Fleet mirror tried before CDDIS (default: $IONEX_MIRROR_URL, else the wd30 mirror; empty disables)')
    
    args = parser.parse_args()

    if args.recent:
        try:
            n = download_recent(args.output_dir, datetime.utcnow().date(), mirror_url=args.mirror_url)
            print(f"IONEX recent: {n} file(s) written")
        except Exception as e:  # never fail the unit
            print(f"IONEX recent failed: {e}")
        sys.exit(0)
    if not args.date:
        parser.error('date is required unless --recent is given')
    
    # Download IONEX (now tries both Final and Rapid)
    ionex_file = download_ionex(
        args.date, 
        output_dir=args.output_dir, 
        max_days_back=args.max_days_back,
        prefer_rapid=args.prefer_rapid,
        mirror_url=args.mirror_url,
    )
    
    if ionex_file:
        print(f"✓ IONEX file ready: {ionex_file}")
        
        # Verify by parsing
        try:
            ionex_parser = IONEXParser(ionex_file)
            print(f"  Maps: {len(ionex_parser.maps)} epochs")
            if ionex_parser.maps:
                first_epoch = ionex_parser.maps[0][0]
                last_epoch = ionex_parser.maps[-1][0]
                print(f"  Coverage: {first_epoch} to {last_epoch}")
        except Exception as e:
            print(f"  Warning: Could not parse file: {e}")
        
        sys.exit(0)
    else:
        print(f"✗ Failed to download IONEX for {args.date}")
        sys.exit(1)  # EXIT WITH ERROR CODE
