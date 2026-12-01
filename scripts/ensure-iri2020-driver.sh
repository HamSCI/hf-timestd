#!/bin/bash
#
# ensure-iri2020-driver.sh — rebuild the iri2020 package's Fortran driver when its source changed.
#
# The iri2020 package builds iri2020_driver on first use, with cmake and gfortran, into its own
# directory in site-packages.  That binary lies outside the wheel, so `uv sync` replacing the
# package leaves the old driver beside the new source, and the package never rebuilds it.  On
# 2026-12-01 a scratch upgrade to the 1200-month fork kept the 806-month driver byte for byte.
#
# This script stamps the driver with a sha256 of the source it came from (the package's
# CMakeLists.txt files and src/*.for, src/*.f90), stored beside it as .iri2020_driver.source.
# A missing driver, a missing stamp, or a stamp that does not match the installed source means
# a rebuild, done so that services calling IRI meanwhile never lose their driver:
#   1. copy the package's build files into a staging directory beside the package (same
#      filesystem), owned by the build user;
#   2. build there with cmake, the two commands the package's own build() runs;
#   3. run the new driver once on the package's data;
#   4. rename it over the old driver (mv -T, atomic), then write the stamp.
# The package's own driver and build/ directory are never deleted.  Any failure leaves the old
# driver exactly as it was and exits 1 with the reason.  install.sh calls this with
# `|| log_warn`, so a failed build never fails the install.
#
# Env: TIMESTD_VENV (default <repo>/venv); IRI_BUILD_USER (when root, every step below runs as
# this user); IRI2020_PKG_DIR overrides finding the package, for tests.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${TIMESTD_VENV:-$(dirname "$SCRIPT_DIR")/venv}"
PY="$VENV/bin/python"
STAMP_NAME=".iri2020_driver.source"

log()  { printf '[ensure-iri2020-driver] %s\n' "$*"; }
warn() { printf '[ensure-iri2020-driver] WARN: %s\n' "$*" >&2; }

as=()
if [ "$(id -u)" -eq 0 ] && [ -n "${IRI_BUILD_USER:-}" ]; then
    as=(runuser -u "$IRI_BUILD_USER" --)
fi

# The package's directory, found as the build user without importing it (find_spec runs no
# package code).
pkg="${IRI2020_PKG_DIR:-}"
if [ -z "$pkg" ]; then
    pkg=$(cd / && "${as[@]}" "$PY" -I -c 'import importlib.util, os
s = importlib.util.find_spec("iri2020")
print(os.path.dirname(s.origin) if s and s.origin else "")' 2>/dev/null) || pkg=""
fi
if [ -z "$pkg" ] || [ ! -d "$pkg" ]; then
    warn "iri2020 is not installed in $VENV; nothing to build"
    exit 1
fi

# sha256 over the files the driver compiles from, in a fixed order, under directory $1.
source_stamp() {
    "${as[@]}" sh -c 'cd "$1" && sha256sum CMakeLists.txt src/CMakeLists.txt src/*.for src/*.f90' \
        _ "$1" | sha256sum | cut -d' ' -f1
}

drv="$pkg/iri2020_driver"
stamp_file="$pkg/$STAMP_NAME"
if ! want=$(source_stamp "$pkg") || [ -z "$want" ]; then
    warn "cannot read the iri2020 Fortran source in $pkg; driver left as it is"
    exit 1
fi
have=$(cat "$stamp_file" 2>/dev/null || true)
if [ -x "$drv" ] && [ "$want" = "$have" ]; then
    log "iri2020 driver matches its source (${want:0:12})"
    exit 0
fi
if [ -x "$drv" ] && [ -z "$have" ]; then
    why="the driver carries no source stamp"
elif [ -x "$drv" ]; then
    why="its source changed (stamp ${have:0:12} -> ${want:0:12})"
else
    why="no driver is built"
fi

missing=()
for tool in cmake gfortran; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if [ ${#missing[@]} -gt 0 ]; then
    warn "iri2020 driver NOT rebuilt ($why): ${missing[*]} not installed; driver left as it is"
    exit 1
fi

log "rebuilding the iri2020 driver: $why"
if ! stage=$("${as[@]}" mktemp -d "$(dirname "$pkg")/.iri2020-driver-stage.XXXXXX"); then
    warn "cannot create a staging directory beside $pkg; driver left as it is"
    exit 1
fi
build_log=$(mktemp)
cleanup() { "${as[@]}" rm -rf -- "$stage"; rm -f -- "$build_log"; }
trap cleanup EXIT
fail() {
    warn "$1; the old driver is left as it was"
    tail -n 20 "$build_log" | sed 's/^/    /' >&2
    exit 1
}

"${as[@]}" cp -r -- "$pkg/CMakeLists.txt" "$pkg/src" "$stage/" >"$build_log" 2>&1 \
    || fail "copying the iri2020 source to $stage failed"
staged=$(source_stamp "$stage")
[ "$staged" = "$want" ] || fail "the iri2020 source changed while it was copied"
(cd / && "${as[@]}" cmake -S "$stage" -B "$stage/build" && "${as[@]}" cmake --build "$stage/build" --parallel) \
    >"$build_log" 2>&1 || fail "iri2020 driver build FAILED"
[ -x "$stage/iri2020_driver" ] || fail "the iri2020 build produced no driver"
# One run on the package's own data, for a date inside every ig_rz.dat ever shipped.
(cd "$pkg/data" && "${as[@]}" "$stage/iri2020_driver" 2020 1 15 12 0 0 40 -100 100 300 100) \
    >"$build_log" 2>&1 || fail "the rebuilt iri2020 driver failed its test run on $pkg/data"
"${as[@]}" mv -T -- "$stage/iri2020_driver" "$drv" >"$build_log" 2>&1 \
    || fail "could not move the new driver into $pkg"
# The new driver is in place; a stamp that fails to land only means the next install rebuilds.
if ! printf '%s\n' "$want" | "${as[@]}" sh -c 'cat > "$1.new" && mv -T "$1.new" "$1"' _ "$stamp_file"; then
    warn "new driver installed, but $stamp_file not written; the next install rebuilds again"
    exit 1
fi
log "iri2020 driver rebuilt and stamped (${want:0:12})"
