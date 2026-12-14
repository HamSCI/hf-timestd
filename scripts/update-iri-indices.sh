#!/bin/bash
#
# Update PHaRLAP / IRI-2020 solar & geomagnetic index files.
#
# IRI-2020 reads two files at runtime to look up F10.7, Ap, IG12, and Rz12
# for the requested date. PHaRLAP ships them as a snapshot, which goes stale
# fast — when the requested date falls past the last entry, IRI prints
#   APF_ONLY: Date is outside range of F10.7D indices file ...
# and silently falls back to climatology, hurting ray-trace accuracy.
#
# Run via systemd timer (timestd-iri-update.timer), daily. Output goes
# to the systemd journal.
#
# Files refreshed:
#   apf107.dat   (daily F10.7 + Ap)
#   ig_rz.dat    (monthly IG12 + Rz12)
# in PHaRLAP's /opt/pharlap_4.7.4/dat/iri2020 where PHaRLAP is installed, and in the
# iri2020 Python package's own data directory in hf-timestd's venv, which hf-timestd's IRI
# reads.  The package copy gets a file only after the package's own driver has run on it
# (see "The iri2020 package copy" below).
#
# IRI_DAT_DIRS and IRI_PKG_DATA_DIRS (space-separated), IRI_SOURCES, IRI_GFZ_URL and
# IRI_FLEET_HOSTS override discovery and the download sources, for tests (file:// URLs work,
# except for the fleet hosts, which must be https://).  In IRI_SOURCES the word @fleet stands
# for the fleet copy.  Root ignores IRI_PKG_DATA_DIRS.
#
# Sources (in priority order):
#   1. chain-new.chain-project.net (eCHAIM mirror — updated daily)
#   2. apf107.dat only: GFZ Potsdam's Kp_ap_Ap_SN_F107_since_1932.txt (updated daily),
#      converted by gfz_apf107.py beside this script.  CHAIN returned HTTP 500 for over a day
#      from 2026-11-29, while irimodel.org served a months-old copy.  GFZ has no IG12, so
#      ig_rz.dat skips it.
#   3. the fleet copy: sigmondb_public.iri_indices on the public hosts (IRI_FLEET_HOSTS, the
#      hosts chirp-recorder's scout reads), asked anonymously over HTTPS, one host after
#      another.  wd30 fetches both files from CHAIN once a day and keeps the last copy that
#      passed these same checks (wsprdaemon-server sigmondb/iri_indices.py), so a station that
#      missed CHAIN still gets CHAIN's last good file.  iri_fleet_body.py beside this script
#      takes the body out of the answer and refuses one that does not match its sha256.
#   4. irimodel.org (IRI project — slower update cadence; since 2026-12 its firewall blocks
#      automated clients)
# Every source's file passes the same checks (size, digits, and an age test per file) before
# install: IRI_MAX_AGE_DAYS for apf107.dat, IG_MAX_AGE_DAYS (default 60) and the month range
# for ig_rz.dat.
#
# The two files fetch independently: one failing from every source does not stop the other,
# and the script exits non-zero if either failed.
#
# The iri2020 package copy.  Upstream iri2020 (space-physics, 8b6ab9e) sizes its IG12/Rz12
# arrays for 806 months; the current ig_rz.dat carries 854, and that driver dies with SIGSEGV
# on it.  Installed fleet-wide 2026-11-13 02:05Z, the current files crashed hf-timestd's L2
# calibration thousands of times an hour and starved hamsci-physics; they were taken out at
# 03:00Z.  The patched iri2020 (branch ig-rz-1200) holds 1200 months and refuses a longer file.
# So before a file replaces the package's copy, the package's built driver runs once on it,
# in a scratch directory, for today's date, as the directory's owner.  A driver that fails or
# crashes keeps the package's old file; PHaRLAP's copy updates regardless.  The test runs the
# binary rather than reading a version: a reinstall leaves the old, built iri2020_driver in
# place (the build is not part of the wheel), so a new version can sit beside an old driver.
# IRI_DAT_DIRS never names the package: it is refused there and reaches it only by this route.

set -euo pipefail

UA="hf-timestd/update-iri-indices (https://github.com/HamSCI/hf-timestd)"

PRIMARY="https://chain-new.chain-project.net/echaim_downloads"
FALLBACK="https://irimodel.org/indices"
# The fleet copy stands in the source list as this word; fetch_file expands it into one
# candidate per host in FLEET_HOSTS.
FLEET_TOKEN="@fleet"
SOURCES=${IRI_SOURCES:-"$PRIMARY $FLEET_TOKEN $FALLBACK"}
FLEET_HOSTS=${IRI_FLEET_HOSTS:-"https://db2.wspr.live https://wd1.wsprdaemon.org https://wd2.wsprdaemon.org"}
GFZ_URL=${IRI_GFZ_URL:-"https://kp.gfz.de/app/files/Kp_ap_Ap_SN_F107_since_1932.txt"}
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
# The package copy hf-timestd reads.  python3.11 matches install.sh (`uv venv --python 3.11`)
# and the unit's ReadWritePaths; tests/test_fetch_units.py holds the three together.
IRI_PKG_DATA=/opt/git/sigmond/hf-timestd/venv/lib/python3.11/site-packages/iri2020/data

if [ -n "${IRI_DAT_DIRS:-}" ]; then
    # The override is for tests, but root loads it from coordination.env too, so refuse any
    # entry that resolves into an iri2020 package or anywhere under /opt/git/sigmond.
    read -r -a REQUESTED_DIRS <<<"$IRI_DAT_DIRS"
    DAT_DIRS=()
    for d in "${REQUESTED_DIRS[@]}"; do
        r=$(readlink -f -- "$d" 2>/dev/null || echo "$d")
        case "$r" in
            */site-packages/iri2020|*/site-packages/iri2020/*|*/dist-packages/iri2020|*/dist-packages/iri2020/*|/opt/git/sigmond|/opt/git/sigmond/*)
                echo "refused $d (resolves to $r: a Python package or sigmond tree, never refreshed)" ;;
            *) DAT_DIRS+=("$d") ;;
        esac
    done
else
    DAT_DIRS=()
    [ -d /opt/pharlap_4.7.4/dat/iri2020 ] && DAT_DIRS+=(/opt/pharlap_4.7.4/dat/iri2020)
fi
# The iri2020 package copies, each written only after its driver passes the test in
# install_pkg.  Discovery looks only in hf-timestd's venv, and only when IRI_DAT_DIRS is unset.
PKG_DIRS=()
if [ -n "${IRI_PKG_DATA_DIRS:-}" ] && [ "$(id -u)" -ne 0 ]; then
    read -r -a PKG_DIRS <<<"$IRI_PKG_DATA_DIRS"
elif [ -z "${IRI_DAT_DIRS:-}" ]; then
    [ -d "$IRI_PKG_DATA" ] && PKG_DIRS+=("$IRI_PKG_DATA")
fi
if [ ${#DAT_DIRS[@]} -eq 0 ] && [ ${#PKG_DIRS[@]} -eq 0 ]; then
    echo "No IRI data directory found (no PHaRLAP, no iri2020 package); nothing to update."
    exit 0
fi
WORK=$(mktemp -d)
chmod 0755 "$WORK"   # each directory owner reads the download from here
trap 'rm -rf "$WORK"' EXIT

# The GFZ "source" is GFZ Potsdam's daily index file, converted to apf107.dat by gfz_apf107.py.
# It stands in the source list as this token, after the first source and for apf107.dat only.
GFZ_TOKEN="@gfz"

# download URL DEST [extra curl options]: later options override the default --max-time 60.
download() {
    local url="$1" dest="$2"
    shift 2
    echo "Fetching $url"
    if ! curl -sSf --max-time 60 "$@" -A "$UA" -o "$dest" "$url"; then
        echo "  curl failed for $url"
        return 1
    fi
}

# Build apf107.dat at $1 from GFZ's file.  The converter refuses a malformed or truncated file
# (its reason goes to stderr), and then this source has failed like any other.
from_gfz() {
    local raw="$WORK/gfz-Kp_ap_Ap_SN_F107.txt"
    # ~5.5 MB: 60 s would fail below ~90 KB/s.  The cap keeps a runaway answer off the disk.
    download "$GFZ_URL" "$raw" --max-time 180 --max-filesize 20000000 || return 1
    if ! python3 -I "$SCRIPT_DIR/gfz_apf107.py" "$raw" >"$1"; then
        echo "  rejected: $GFZ_URL did not convert to apf107.dat"
        return 1
    fi
    echo "  converted $GFZ_URL to apf107.dat"
}

# Write file $1 (apf107.dat or ig_rz.dat) from public host $2's sigmondb_public.iri_indices to
# $3.  Anonymous, https:// only (curl refuses any other protocol, redirects included), 30 s and
# 20 MB at most.  The name is one of the two constants above, so it goes into the SQL as a
# literal: the public hosts drop query parameters.
from_fleet() {
    local fname="$1" host="$2" dest="$3" raw="$WORK/fleet-$1.json"
    case "$host" in
        https://*) ;;
        *) echo "  skipped fleet host $host (not https)"; return 1 ;;
    esac
    rm -f "$raw"
    download "${host%/}/" "$raw" --proto =https --max-time 30 --max-filesize 20000000 -G \
        --data-urlencode "query=SELECT name, body, sha256 FROM sigmondb_public.iri_indices WHERE name = '$fname' FORMAT JSONEachRow" \
        || return 1
    if ! python3 -I "$SCRIPT_DIR/iri_fleet_body.py" "$fname" "$raw" >"$dest"; then
        echo "  rejected: $host gave no whole $fname"
        return 1
    fi
}

# Checks every source's file must pass, whatever its origin: size, a digit on the last line and,
# for apf107.dat, its age.
acceptable() {
    local fname="$1" tmp="$2" url="$3" size
    size=$(stat -c %s "$tmp")
    if [ "$size" -lt 1024 ]; then
        echo "  rejected: $url returned only $size bytes"
        return 1
    fi
    # Sanity: last non-empty line should be ASCII (basic format check)
    if ! tail -1 "$tmp" | grep -q '[0-9]'; then
        echo "  rejected: $url last line has no digits"
        return 1
    fi
    # apf107.dat's lines start "YY MM DD": a mirror can serve a months-old copy (KFS-OMNI got
    # one ending 2026-07-28 on 11-13), so a copy older than IRI_MAX_AGE_DAYS loses to the
    # next source.
    if [ "$fname" = apf107.dat ]; then
        local ymd age
        ymd=$(tail -1 "$tmp" | awk '{printf "20%02d-%02d-%02d", $1, $2, $3}')
        age=$(( ( $(date -u +%s) - $(date -u -d "$ymd" +%s 2>/dev/null || echo 0) ) / 86400 ))
        if [ "$age" -gt "${IRI_MAX_AGE_DAYS:-10}" ]; then
            echo "  rejected: $url ends $ymd ($age days old)"
            return 1
        fi
        # A last day more than a day ahead of the clock is a garbled date, not a forecast.
        if [ "$age" -lt -1 ]; then
            echo "  rejected: $url ends $ymd, $(( -age )) days in the future"
            return 1
        fi
    fi
    # ig_rz.dat opens with its creation date "M,D,YYYY," and, a few lines on, its month range
    # "firstM,firstYYYY,lastM,lastYYYY," (e.g. 1,1958,11,2028: IG12 and Rz12 run years into the
    # future).  The mirror irimodel.org serves an old copy, and CHAIN overwrites in place.  A
    # copy whose last month precedes this month cannot cover today; one created more than
    # IG_MAX_AGE_DAYS ago is stale; a file without that header is not this file.
    if [ "$fname" = ig_rz.dat ]; then
        local created range cm cd cy lm ly created_age
        created=$(head -n 1 "$tmp" | tr -d ' \r')
        range=$(grep -m1 -E '^ *[0-9]+, *[0-9]+, *[0-9]+, *[0-9]+, *$' "$tmp" | tr -d ' \r' || true)
        if ! [[ "$created" =~ ^([0-9]{1,2}),([0-9]{1,2}),([0-9]{4}),?$ ]]; then
            echo "  rejected: $url has no creation date on its first line"
            return 1
        fi
        cm=${BASH_REMATCH[1]}; cd=${BASH_REMATCH[2]}; cy=${BASH_REMATCH[3]}
        if ! [[ "$range" =~ ^([0-9]+),([0-9]+),([0-9]+),([0-9]+),$ ]]; then
            echo "  rejected: $url has no month-range line"
            return 1
        fi
        lm=${BASH_REMATCH[3]}; ly=${BASH_REMATCH[4]}
        if [ $(( 10#$ly * 12 + 10#$lm )) -lt $(( 10#$(date -u +%Y) * 12 + 10#$(date -u +%m) )) ]; then
            echo "  rejected: $url ends $ly-$lm, before this month"
            return 1
        fi
        created_age=$(( ( $(date -u +%s) - $(date -u -d "$cy-$cm-$cd" +%s 2>/dev/null || echo 0) ) / 86400 ))
        if [ "$created_age" -gt "${IG_MAX_AGE_DAYS:-60}" ]; then
            echo "  rejected: $url was created $cy-$cm-$cd ($created_age days old)"
            return 1
        fi
        if [ "$created_age" -lt -1 ]; then
            echo "  rejected: $url claims creation $cy-$cm-$cd, in the future"
            return 1
        fi
    fi
    echo "  ok: $size bytes, last line: $(tail -1 "$tmp" | tr -s ' ' | head -c 60)"
}

install_file() {
    local fname="$1" tmp="$2"
    # Install into every directory, each by a rename beside the target, so a
    # reader never sees half a file, mode 0644 so every user reads it.  This
    # runs as root, and root writes only PHaRLAP's exact directory, and only
    # when nobody else can write to it.  Paths are resolved first; anything
    # else is skipped.  (Overrides in IRI_DAT_DIRS are for tests, run
    # unprivileged, and were refused above if they name a package or sigmond
    # path.)
    chmod 0644 "$tmp"
    local d real as
    for d in "${DAT_DIRS[@]}"; do
        if [ -L "$d" ] || ! real=$(realpath -e -- "$d" 2>/dev/null) || [ ! -d "$real" ]; then
            echo "  skipped $d (not a plain directory)"; continue
        fi
        as=()
        if [ "$(id -u)" -eq 0 ] && [ -z "${IRI_DAT_DIRS:-}" ]; then
            case "$real" in
                /opt/pharlap_4.7.4/dat/iri2020)
                    if [ -n "$(find /opt/pharlap_4.7.4 /opt/pharlap_4.7.4/dat "$real" -maxdepth 0 \( ! -user root -o -perm /022 \))" ]; then
                        echo "  skipped $real (writable by someone other than root)"; continue
                    fi ;;
                *)
                    echo "  skipped $real (outside the expected trees)"; continue ;;
            esac
        fi
        # Inside the (dropped) shell: enter the directory physically and confirm it is still
        # the one resolved above before writing, so a rename in between writes nowhere.
        if "${as[@]}" sh -c 'cd -P -- "$1" && [ "$(pwd -P)" = "$1" ] && n=$(mktemp "./.$2.XXXXXX") && install -m 0644 "$3" "$n" && mv -T "$n" "./$2"' \
                _ "$real" "$fname" "$tmp"; then
            echo "  installed $real/$fname"
        else
            echo "  FAILED to install $real/$fname"
        fi
    done
    for d in "${PKG_DIRS[@]}"; do
        install_pkg "$fname" "$tmp" "$d"
    done
}

# install_pkg FNAME TMP DIR: replace DIR/FNAME (an iri2020 package's data directory) with TMP,
# but only if the package's built driver runs cleanly with TMP in its place.  The driver never
# runs as root.  The package directory, its data directory and the driver must all belong to
# one non-root user, and none may be writable by group or others; otherwise nothing runs and
# the copy is skipped.  Root drops to that user (setpriv, no supplementary groups, no new
# privileges) for both the test and the write.  Paths are resolved once, and the checks and the
# exec use the same resolved paths.  A file that does not pass is kept out, and that is not a
# failure of this run.
install_pkg() {
    local fname="$1" tmp="$2" d="$3" real pkg drv uid gid probe f rc as=()
    if [ -L "$d" ] || ! real=$(realpath -e -- "$d" 2>/dev/null) || [ ! -d "$real" ]; then
        echo "  skipped $d (not a plain directory)"; return 0
    fi
    pkg=$(dirname -- "$real")
    drv="$pkg/iri2020_driver"
    if [ -L "$drv" ] || [ ! -f "$drv" ] || [ ! -x "$drv" ]; then
        echo "  kept $real/$fname (no built iri2020_driver to test it with)"; return 0
    fi
    if [ "$(realpath -e -- "$drv" 2>/dev/null)" != "$drv" ]; then
        echo "  skipped $real (the driver path does not resolve to itself)"; return 0
    fi
    if [ -n "$(find "$pkg" "$real" "$drv" -maxdepth 0 -perm /022)" ]; then
        echo "  skipped $real (the package is writable by someone other than its owner)"; return 0
    fi
    uid=$(stat -c %u -- "$real")
    if [ "$uid" -eq 0 ]; then
        echo "  skipped $real (owned by root: the iri2020 driver never runs as root)"; return 0
    fi
    if [ "$(stat -c %u -- "$pkg")" != "$uid" ] || [ "$(stat -c %u -- "$drv")" != "$uid" ]; then
        echo "  skipped $real (the package, its data and its driver have different owners)"; return 0
    fi
    gid=$(stat -c %g -- "$real")
    if [ "$(id -u)" -eq 0 ]; then
        if ! command -v setpriv >/dev/null 2>&1; then
            echo "  skipped $real (setpriv not installed: cannot drop root)"; return 0
        fi
        as=(setpriv --reuid="$uid" --regid="$gid" --clear-groups)
        local help
        help=$(setpriv --help 2>&1 || true)
        if [[ "$help" == *--no-new-privs* ]]; then
            as+=(--no-new-privs)
        fi
    fi
    probe=$(mktemp -d "$WORK/probe.XXXXXX")
    chmod 0755 "$probe"
    for f in "$real"/*; do
        ln -s -- "$f" "$probe/"
    done
    rm -f -- "$probe/$fname"
    install -m 0644 "$tmp" "$probe/$fname"
    rc=0
    (cd "$probe" && timeout 30 "${as[@]}" "$drv" $(date -u '+%Y %-m %-d') 12 0 0 40 -100 100 300 100) \
        >"$probe.out" 2>&1 || rc=$?
    if [ "$rc" -ne 0 ] || [ ! -s "$probe.out" ]; then
        echo "  kept $real/$fname: the installed iri2020 driver fails on the new file (exit $rc)"
        tail -n 3 "$probe.out" | sed 's/^/    /'
        return 0
    fi
    if "${as[@]}" sh -c 'cd -P -- "$1" && [ "$(pwd -P)" = "$1" ] && n=$(mktemp "./.$2.XXXXXX") && install -m 0644 "$3" "$n" && mv -T "$n" "./$2"' \
            _ "$real" "$fname" "$tmp"; then
        echo "  installed $real/$fname (its driver ran cleanly on it)"
    else
        echo "  FAILED to install $real/$fname"
    fi
}

fetch_file() {
    local fname="$1" tmp="$WORK/$1" base url
    local candidates=() first=1
    for base in $SOURCES; do
        if [ "$base" = "$FLEET_TOKEN" ]; then
            for h in $FLEET_HOSTS; do candidates+=("$FLEET_TOKEN:$h"); done
            first=0
            continue
        fi
        candidates+=("$base")
        if [ "$first" = 1 ] && [ "$fname" = apf107.dat ]; then
            candidates+=("$GFZ_TOKEN")    # GFZ has no IG12, so ig_rz.dat never comes from it
        fi
        first=0
    done

    for base in "${candidates[@]}"; do
        rm -f "$tmp"
        if [ "$base" = "$GFZ_TOKEN" ]; then
            url=$GFZ_URL
            from_gfz "$tmp" || continue
        elif [ "${base#"$FLEET_TOKEN:"}" != "$base" ]; then
            url="${base#"$FLEET_TOKEN:"} (sigmondb_public.iri_indices)"
            from_fleet "$fname" "${base#"$FLEET_TOKEN:"}" "$tmp" || continue
        else
            url="$base/$fname"
            download "$url" "$tmp" || continue
        fi
        acceptable "$fname" "$tmp" "$url" || continue
        install_file "$fname" "$tmp"
        return 0
    done

    echo "ERROR: all sources failed for $fname"
    return 1
}

echo "Updating IRI-2020 indices in: ${DAT_DIRS[*]} ${PKG_DIRS[*]} (package copies after a driver test)"
rc=0
fetch_file apf107.dat || rc=1
fetch_file ig_rz.dat || rc=1
[ "$rc" -eq 0 ] && echo "Done." || echo "Finished with failures."
exit "$rc"
