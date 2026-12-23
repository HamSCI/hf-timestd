#!/bin/bash
#
# Daily IONEX Download Script
# Run via systemd timer (timestd-ionex-download.timer)
# Output goes to systemd journal via StandardOutput=journal
#

set -euo pipefail

# Configuration
IONEX_DIR="/var/lib/timestd/ionex"
VENV_PYTHON="/opt/git/sigmond/hf-timestd/venv/bin/python3"
SCRIPT_DIR="/opt/git/sigmond/hf-timestd/scripts"
IONEX_SCRIPT="$SCRIPT_DIR/ionex_integration.py"

# Ensure IONEX directory exists
mkdir -p "$IONEX_DIR"

echo "Starting daily IONEX download..."

# Check script exists
if [ ! -f "$IONEX_SCRIPT" ]; then
    echo "ERROR: Script not found at $IONEX_SCRIPT"
    exit 1
fi

# IONEX is OPTIONAL enrichment data (sharpens VTEC / ray-trace fidelity). If the
# operator has not configured NASA Earthdata credentials, skip cleanly with a
# clear message rather than leaving a permanently-failed unit that fires an
# OnFailure alert on every timer tick. A genuine download failure WITH creds
# present still exits 1 below (real transient fault -> retry + alert).
# Every station fetches from the fleet mirror on wd30 by default and needs no
# credentials of its own.  Only IONEX_MIRROR_URL set empty (CDDIS only) needs them.
if [ -n "${IONEX_MIRROR_URL+set}" ] && [ -z "$IONEX_MIRROR_URL" ] && ! "$VENV_PYTHON" -c 'import sys; from hf_timestd.core.earthdata_auth import check_earthdata_credentials as c; ok, msg = c(); print(msg); sys.exit(0 if ok else 1)'; then
    echo "IONEX: NASA Earthdata credentials not configured/usable - skipping optional IONEX download."
    echo "  (configure /etc/hf-timestd/earthdata-netrc to enable; see docs/external-data-sources.md)"
    exit 0
fi

# Calculate yesterday's date
# Strategy: Try Final first (most accurate), fall back to Rapid (~1 day latency)
# With Rapid fallback, we only need to search back ~7 days
YESTERDAY=$(date -d "yesterday" +%Y-%m-%d)
"$VENV_PYTHON" "$IONEX_SCRIPT" "$YESTERDAY" --output-dir "$IONEX_DIR" --max-days-back 7 && DOWNLOAD_STATUS=0 || DOWNLOAD_STATUS=$?

if [ $DOWNLOAD_STATUS -eq 0 ]; then
    echo "IONEX download successful"
    
    # Clean up old files (>30 days) to save space; done before the --recent
    # step so a later kill cannot skip it.  Modern files are .gz, legacy .Z
    find "$IONEX_DIR" -type f -name "*.gz" -mtime +30 -delete
    find "$IONEX_DIR" -type f -name "*.Z" -mtime +30 -delete
    echo "Cleaned up old files"
fi

# Forecasts and the newest maps of the last 3 days.  A hard 660 s cap (+30 s
# to kill) bounds it; failure or kill never changes the exit status.
timeout --kill-after=30 660 "$VENV_PYTHON" "$IONEX_SCRIPT" --recent --output-dir "$IONEX_DIR" || echo "IONEX recent fetch failed (ignored)"

if [ $DOWNLOAD_STATUS -ne 0 ]; then
    echo "IONEX download failed"
    exit 1
fi

echo "Done."
