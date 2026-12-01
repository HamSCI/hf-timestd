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
# A missing driver, a missing stamp, or a stamp that does not match the installed source means:
# delete iri2020_driver and build/, run the package's own build as the venv's owner, run the
# driver once, then write the stamp.
#
# Exit 0: the driver matches its source.  Exit 1: no driver now; every IRI call then tries the
# package's lazy build and, failing that, hamsci-dsp falls back to its parametric tier, as on a
# host without a compiler.  install.sh calls this with `|| log_warn`, so a failed build never
# fails the install.  A missing cmake or gfortran leaves an existing driver in place.
#
# Env: TIMESTD_VENV (default <repo>/venv); IRI_BUILD_USER (when root, build as this user);
# IRI2020_PKG_DIR overrides finding the package, for tests.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${TIMESTD_VENV:-$(dirname "$SCRIPT_DIR")/venv}"
PY="$VENV/bin/python"
STAMP_NAME=".iri2020_driver.source"

log()  { printf '[ensure-iri2020-driver] %s\n' "$*"; }
warn() { printf '[ensure-iri2020-driver] WARN: %s\n' "$*" >&2; }

# The package's directory, found without importing it (find_spec runs no package code).
pkg="${IRI2020_PKG_DIR:-}"
if [ -z "$pkg" ]; then
    pkg=$("$PY" -I -c 'import importlib.util, os
s = importlib.util.find_spec("iri2020")
print(os.path.dirname(s.origin) if s and s.origin else "")' 2>/dev/null) || pkg=""
fi
if [ -z "$pkg" ] || [ ! -d "$pkg" ]; then
    warn "iri2020 is not installed in $VENV; nothing to build"
    exit 1
fi

# sha256 over the files the driver compiles from, in a fixed order.
source_stamp() {
    (cd "$1" && sha256sum CMakeLists.txt src/CMakeLists.txt src/*.for src/*.f90) \
        | sha256sum | cut -d' ' -f1
}

as=()
if [ "$(id -u)" -eq 0 ] && [ -n "${IRI_BUILD_USER:-}" ]; then
    as=(runuser -u "$IRI_BUILD_USER" --)
fi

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
rm -f -- "$drv" "$stamp_file"
rm -rf -- "$pkg/build"
build_log=$(mktemp)
trap 'rm -f "$build_log"' EXIT
if ! (cd / && "${as[@]}" "$PY" -I -c 'from iri2020.build import build; build()') >"$build_log" 2>&1 \
        || [ ! -x "$drv" ]; then
    warn "iri2020 driver build FAILED; no driver now, so IRI falls back to its parametric tier"
    tail -n 20 "$build_log" | sed 's/^/    /' >&2
    exit 1
fi
# One run on the package's own data, for a date inside every ig_rz.dat ever shipped.
if ! (cd "$pkg/data" && "${as[@]}" "$drv" 2020 1 15 12 0 0 40 -100 100 300 100) >"$build_log" 2>&1; then
    warn "the rebuilt iri2020 driver failed its test run on $pkg/data; stamp not written"
    tail -n 5 "$build_log" | sed 's/^/    /' >&2
    exit 1
fi
if ! printf '%s\n' "$want" | "${as[@]}" tee "$stamp_file" >/dev/null; then
    warn "could not write $stamp_file; the next install rebuilds again"
    exit 1
fi
log "iri2020 driver rebuilt and stamped (${want:0:12})"
