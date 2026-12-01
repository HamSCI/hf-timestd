#!/bin/bash
# =============================================================================
# deploy.sh — Unified idempotent install & update for hf-timestd
# =============================================================================
# Replaces: install.sh, update-production.sh, ensure-venv.sh, reinstall.sh
#
# First run:  creates user, dirs, venv, config, systemd units, starts services
# Subsequent: syncs code, updates pip, restarts changed services
#
# Usage:
#   sudo ./scripts/deploy.sh [OPTIONS]
#
# Options:
#   --pull          Git pull before deploying
#   --no-restart    Sync everything but don't restart services
#   --restart-all   Restart all timestd services after deploy (the only way
#                   in-memory bytecode picks up Phase 4 source changes).
#                   Causes brief data gaps (especially core-recorder's
#                   ring buffer).  Without this, Phase 7 is a no-op:
#                   Phase 5 (apply_profile) handles enable/disable + start.
#   --force-pip     No-op under uv sync --frozen (always reproduces locked
#                   state).  Preserved for muscle-memory compatibility.
#   --reconfig      Re-run station configuration wizard
#   --yes|-y        Accept defaults, no interactive prompts
#   --verbose|-v    Verbose output
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

# ── Paths ───────────────────────────────────────────────────────────
# Sigmond-suite convention: source + venv live together under the
# canonical clone path so there's exactly one tree per consumer
# (no `/opt/hf-timestd/` duplication via rsync).  INSTALL_DIR equals
# PROJECT_DIR so the rsync steps below are source==dest no-ops and
# the venv is rebuilt in place rather than into a sibling tree.
INSTALL_USER="timestd"
INSTALL_DIR="$PROJECT_DIR"
CONFIG_DIR="/etc/hf-timestd"
DATA_ROOT="/var/lib/timestd"
VENV_DIR="$INSTALL_DIR/venv"
LOG_DIR="/var/log/hf-timestd"
SYSTEMD_DIR="/etc/systemd/system"
MAIN_CONFIG="$CONFIG_DIR/timestd-config.toml"
ENV_FILE="$CONFIG_DIR/environment"

# ── Flags ───────────────────────────────────────────────────────────
DO_GIT_PULL=false
DO_RESTART=true
RESTART_ALL=false
FORCE_PIP=false
RECONFIG=false
AUTO_YES=false
VERBOSE=false

# ── Colors ──────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info()  { echo -e "${GREEN}[INFO]${NC} $*"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*"; }
log_step()  { echo -e "\n${BLUE}━━━ $* ━━━${NC}"; }

# ── Argument parsing ────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
    case $1 in
        --pull)        DO_GIT_PULL=true; shift ;;
        --no-restart)  DO_RESTART=false; shift ;;
        --restart-all) RESTART_ALL=true; shift ;;
        --force-pip)   FORCE_PIP=true; shift ;;
        --reconfig)    RECONFIG=true; shift ;;
        --yes|-y)      AUTO_YES=true; shift ;;
        --verbose|-v)  VERBOSE=true; shift ;;
        --pharlap-zip) PHARLAP_ZIP="$2"; shift 2 ;;  # operator-supplied PHaRLAP archive to stage
        --mode)        shift 2 ;;  # Legacy flag — accepted, ignored
        --help|-h)
            echo "Usage: sudo $0 [--pull] [--no-restart] [--restart-all] [--force-pip] [--reconfig] [--yes|-y]"
            echo ""
            echo "Options:"
            echo "  --pull          Git pull before deploying"
            echo "  --no-restart    Sync everything but don't restart services"
            echo "  --restart-all   Restart all timestd services to pick up Phase 4 source changes"
            echo "                  (causes brief data gaps).  Without this, Phase 7 is a no-op."
            echo "  --force-pip     No-op under uv sync --frozen (preserved for compatibility)"
            echo "  --reconfig      Re-run station configuration wizard"
            echo "  --yes|-y        Accept defaults, no interactive prompts"
            echo "  --verbose|-v    Verbose output"
            echo "  --pharlap-zip PATH  Stage operator-supplied PHaRLAP 4.7.4 archive (enables pyLAP raytracing)"
            echo "                  (also via PHARLAP_ZIP env; PHaRLAP is licence-restricted, never bundled)"
            exit 0 ;;
        *) log_error "Unknown option: $1"; exit 1 ;;
    esac
done

# Must be root
if [[ "$EUID" -ne 0 ]]; then
    log_error "Must run as root: sudo $0"
    exit 1
fi

# Validate project dir
if [[ ! -f "$PROJECT_DIR/pyproject.toml" ]]; then
    log_error "Cannot find pyproject.toml in $PROJECT_DIR"
    exit 1
fi

# Detect first run
FIRST_RUN=false
if [[ ! -x "$VENV_DIR/bin/python" ]] || [[ ! -f "$MAIN_CONFIG" ]]; then
    FIRST_RUN=true
fi

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
if [[ "$FIRST_RUN" == "true" ]]; then
    echo "  HF-TimeStd Deploy (first-run install)"
else
    echo "  HF-TimeStd Deploy (update)"
fi
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Project: $PROJECT_DIR"
echo "  Install: $INSTALL_DIR"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"


# ════════════════════════════════════════════════════════════════════
# Phase 0: Git Pull (optional)
# ════════════════════════════════════════════════════════════════════
if [[ "$DO_GIT_PULL" == "true" ]]; then
    log_step "Phase 0: Git Pull"
    OLD_COMMIT=$(git -C "$PROJECT_DIR" rev-parse --short HEAD 2>/dev/null || echo "unknown")
    REPO_OWNER=$(stat -c '%U' "$PROJECT_DIR")
    if sudo -u "$REPO_OWNER" git -C "$PROJECT_DIR" pull --ff-only; then
        NEW_COMMIT=$(git -C "$PROJECT_DIR" rev-parse --short HEAD 2>/dev/null || echo "unknown")
        if [[ "$OLD_COMMIT" == "$NEW_COMMIT" ]]; then
            log_info "Already up to date ($NEW_COMMIT)"
        else
            log_info "Updated: $OLD_COMMIT → $NEW_COMMIT"
        fi
    else
        log_error "Git pull failed. Resolve conflicts and re-run."
        exit 1
    fi
fi


# ════════════════════════════════════════════════════════════════════
# Phase 1: Bootstrap (apt, user, dirs) — skips if already done
# ════════════════════════════════════════════════════════════════════
log_step "Phase 1: Bootstrap"

# ── apt dependencies ──
APT_PACKAGES=(
    python3 python3-dev python3-venv python3-pip git
    libhdf5-dev libsndfile1-dev libsystemd-dev pkg-config
    rsync avahi-utils hdf5-tools
    # Build toolchain for pyLAP (C extension) against PHaRLAP 4.7.4's
    # gfortran-compiled static libs — see Phase 4b / EXTERNAL_PREREQUISITES.md.
    # cmake + gfortran also build the iri2020 package's Fortran driver (Phase 4).
    build-essential gfortran cmake
)
MISSING_APT=()
for pkg in "${APT_PACKAGES[@]}"; do
    if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed"; then
        MISSING_APT+=("$pkg")
    fi
done

if [[ ${#MISSING_APT[@]} -gt 0 ]]; then
    log_info "Installing missing apt packages: ${MISSING_APT[*]}"
    apt-get update -qq
    apt-get install -y "${MISSING_APT[@]}"
else
    log_info "apt dependencies: OK"
fi

# ── Python version check ──
PYTHON_VERSION=$(python3 --version 2>&1 | awk '{print $2}')
PYTHON_MAJOR=$(echo "$PYTHON_VERSION" | cut -d. -f1)
PYTHON_MINOR=$(echo "$PYTHON_VERSION" | cut -d. -f2)

if [[ "$PYTHON_MAJOR" -lt 3 ]] || [[ "$PYTHON_MINOR" -lt 10 ]]; then
    log_error "Python $PYTHON_VERSION found, but 3.10+ required"
    exit 1
fi
log_info "Python $PYTHON_VERSION: OK"

# ── Chrony ──
if ! command -v chronyd &>/dev/null && [[ ! -x /usr/sbin/chronyd ]]; then
    log_info "Installing chrony..."
    apt-get install -y chrony
fi

# ── Service user ──
if ! id -u "$INSTALL_USER" &>/dev/null; then
    useradd --system --no-create-home --shell /usr/sbin/nologin \
        --comment "HF Time Standard Service" "$INSTALL_USER"
    log_info "Created system user: $INSTALL_USER"
fi

# Add timestd to chrony group
CHRONY_GROUP=""
if getent group _chrony &>/dev/null; then
    CHRONY_GROUP="_chrony"
elif getent group chrony &>/dev/null; then
    CHRONY_GROUP="chrony"
fi
[[ -n "$CHRONY_GROUP" ]] && usermod -a -G "$CHRONY_GROUP" "$INSTALL_USER" 2>/dev/null || true

# ── Directories ──
ensure_dir() {
    mkdir -p "$1"
    chown "$INSTALL_USER:$INSTALL_USER" "$1"
}

for d in \
    "$DATA_ROOT" \
    "$DATA_ROOT/raw_buffer" \
    "$DATA_ROOT/phase2" \
    "$DATA_ROOT/products" \
    "$DATA_ROOT/state" \
    "$DATA_ROOT/status" \
    "$DATA_ROOT/drf" \
    "$DATA_ROOT/grape" \
    "$DATA_ROOT/upload" \
    "$DATA_ROOT/audio_buffers" \
    "$DATA_ROOT/raw_archive" \
    "$DATA_ROOT/processed" \
    "$DATA_ROOT/data" \
    "$DATA_ROOT/space_weather_cache" \
    "$DATA_ROOT/ionex" \
    "$LOG_DIR" \
    "$CONFIG_DIR"
do
    ensure_dir "$d"
done
# ⛔ `$INSTALL_DIR`, `$INSTALL_DIR/{scripts,config,docs}` were in that list and
# are removed.  INSTALL_DIR IS the git checkout (line 40), all four are TRACKED
# in git, so `mkdir -p` is a no-op on every one of them and `ensure_dir`'s chown
# was the entire effect.
#
# That chown is load-bearing in a way it does not look.  `smd doctor` infers a
# component's expected owner from its checkout's top-level directory node, so
# leaving that node `timestd` while the installer owns the contents `sigmond`
# makes doctor demand the opposite of what every working station has:
#
#     AC0G-B4    node sigmond  ->  "1 path(s) not owned by sigmond"
#     AC0G-ND    node sigmond  ->  "1 path(s) not owned by sigmond"
#     DASI-009   node timestd  ->  "1643 path(s) not owned by timestd"
#
# — same component, same doctor, opposite verdicts (measured 2026-09-17 on
# v3.42).  And `--fix` would act on that inference.  Together with the
# contents-chown retired in d06cff7, this loop is where the split ownership
# of sigmond#43/#44 came from.
#
# Ownership of the checkout belongs to whoever cloned it.  `timestd` reads the
# source through group `sigmond` on a 2775 setgid tree; it does not need to own
# any of it.  See tests/unit/test_install_sh_ownership.py.

# Shared memory hot buffer
mkdir -p /dev/shm/timestd
chown "$INSTALL_USER:$INSTALL_USER" /dev/shm/timestd

# tmpfiles.d (recreate /dev/shm/timestd on boot)
if [[ -f "$PROJECT_DIR/systemd/timestd-tmpfiles.conf" ]]; then
    cp "$PROJECT_DIR/systemd/timestd-tmpfiles.conf" /etc/tmpfiles.d/timestd.conf
fi

log_info "Directories: OK"


# ════════════════════════════════════════════════════════════════════
# Phase 2: Station Configuration
# ════════════════════════════════════════════════════════════════════
log_step "Phase 2: Configuration"

# When --yes is given but no config exists yet, defer the interactive
# wizard so the install can still complete unattended (e.g. invoked from
# `smd install hf-timestd --yes` or another non-TTY context).  Phase 7
# (service start) is skipped in this case — services would fail without
# config anyway.  The user is told how to finish the configuration.
WIZARD_DEFERRED=false
if [[ ! -f "$MAIN_CONFIG" ]]; then
    if [[ "$AUTO_YES" == "true" ]]; then
        log_warn "No config found and --yes given — setup wizard deferred."
        log_warn "Configure the station before starting services with:"
        log_warn "    sudo bash $PROJECT_DIR/scripts/setup-station.sh --config $MAIN_CONFIG"
        log_warn "or rerun this installer without --yes."
        WIZARD_DEFERRED=true
    else
        log_info "No config found — running setup wizard..."
        bash "$PROJECT_DIR/scripts/setup-station.sh" --config "$MAIN_CONFIG"
    fi
elif [[ "$RECONFIG" == "true" ]]; then
    bash "$PROJECT_DIR/scripts/setup-station.sh" --config "$MAIN_CONFIG" --reconfig
elif [[ "$FIRST_RUN" == "false" && "$AUTO_YES" == "false" ]]; then
    # On updates, offer config review if the script exists
    if [[ -f "$PROJECT_DIR/scripts/config-review.sh" ]]; then
        bash "$PROJECT_DIR/scripts/config-review.sh" --non-interactive 2>/dev/null || true
    fi
else
    log_info "Config exists: $MAIN_CONFIG"
fi

# ── Radiod co-location (auto-detect for CPU affinity only) ──
# hf-timestd connects via [ka9q] status regardless of where radiod
# runs.  The only reason to detect local radiod is CPU affinity pinning.
if pgrep -x radiod &>/dev/null; then
    RADIOD_LOCAL=true
    log_info "radiod detected locally (CPU affinity will be configured)"
else
    RADIOD_LOCAL=false
    log_info "radiod not running locally (CPU affinity not needed)"
fi

# ── Generate/update environment file ──
if [[ ! -f "$ENV_FILE" ]]; then
    cat > "$ENV_FILE" << EOF
# HF Time Standard Environment
# Generated by deploy.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)

TIMESTD_MODE=production
TIMESTD_DATA_ROOT=$DATA_ROOT
TIMESTD_LOG_DIR=$LOG_DIR
TIMESTD_CONFIG=$MAIN_CONFIG
TIMESTD_PROJECT=$INSTALL_DIR
TIMESTD_INSTALL_DIR=$INSTALL_DIR
TIMESTD_VENV=$VENV_DIR
TIMESTD_LOG_LEVEL=INFO
TIMESTD_RADIOD_LOCAL=${RADIOD_LOCAL}
EOF
    chown "$INSTALL_USER:$INSTALL_USER" "$ENV_FILE"
    log_info "Created: $ENV_FILE"
elif ! grep -q '^TIMESTD_RADIOD_LOCAL=' "$ENV_FILE"; then
    echo "TIMESTD_RADIOD_LOCAL=${RADIOD_LOCAL}" >> "$ENV_FILE"
else
    sed -i "s/^TIMESTD_RADIOD_LOCAL=.*/TIMESTD_RADIOD_LOCAL=${RADIOD_LOCAL}/" "$ENV_FILE"
fi

# Stable config path for clients that read the config from the install
# tree rather than /etc (station-web among them).
ln -sf "$MAIN_CONFIG" "$INSTALL_DIR/config/timestd-config.toml"

log_info "Config: OK (RADIOD_LOCAL=$RADIOD_LOCAL)"


# ════════════════════════════════════════════════════════════════════
# Phase 3: Sync Files
# ════════════════════════════════════════════════════════════════════
log_step "Phase 3: Sync"

RSYNC_OPTS=(-a --exclude '__pycache__' --exclude '*.pyc' --exclude '*.egg-info')

# Source tree (pyproject.toml + src/).  Guard the copy: in the in-place
# deploy model INSTALL_DIR == PROJECT_DIR (see line ~40), so an unguarded
# `cp` of pyproject.toml onto itself aborts with "are the same file" and
# fails Phase 3.  The rsync steps below already no-op on src==dest; this
# makes the cp match.
[[ "$PROJECT_DIR/pyproject.toml" -ef "$INSTALL_DIR/pyproject.toml" ]] || \
    cp "$PROJECT_DIR/pyproject.toml" "$INSTALL_DIR/pyproject.toml"
rsync "${RSYNC_OPTS[@]}" "$PROJECT_DIR/src/" "$INSTALL_DIR/src/"
log_info "Source tree synced"

# Scripts
rsync "${RSYNC_OPTS[@]}" --delete "$PROJECT_DIR/scripts/" "$INSTALL_DIR/scripts/"
chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
log_info "Scripts synced"

# Schemas (resolved from the src path at runtime, not the venv)
mkdir -p "$INSTALL_DIR/src/hf_timestd/schemas/"
rsync -a "$PROJECT_DIR/src/hf_timestd/schemas/" "$INSTALL_DIR/src/hf_timestd/schemas/"
log_info "Schemas synced"

# Documentation (living docs feature)
if [[ -d "$PROJECT_DIR/docs" ]]; then
    rsync "${RSYNC_OPTS[@]}" --delete "$PROJECT_DIR/docs/" "$INSTALL_DIR/docs/"
    log_info "Documentation synced"
fi

# Cron jobs
if [[ -f "$PROJECT_DIR/config/cron.d/timestd-freshness-monitor" ]]; then
    cp "$PROJECT_DIR/config/cron.d/timestd-freshness-monitor" /etc/cron.d/timestd-freshness-monitor
    chmod 644 /etc/cron.d/timestd-freshness-monitor
fi

# Logrotate
if [[ -f "$PROJECT_DIR/config/logrotate-timestd" ]]; then
    cp "$PROJECT_DIR/config/logrotate-timestd" /etc/logrotate.d/hf-timestd
    chmod 644 /etc/logrotate.d/hf-timestd
else
    # Fallback: generate logrotate inline (if no config file in repo)
    tee "/etc/logrotate.d/hf-timestd" > /dev/null << EOF
$LOG_DIR/*.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
fi

# ⛔ Do NOT chown the checkout to $INSTALL_USER.  It used to read:
#
#     chown -R "$INSTALL_USER:$INSTALL_USER" \
#         "$INSTALL_DIR/pyproject.toml" "$INSTALL_DIR/src" \
#         "$INSTALL_DIR/scripts" "$INSTALL_DIR/docs"
#
# $INSTALL_DIR IS the git checkout (line 40: INSTALL_DIR="$PROJECT_DIR"), and
# that list omits `.git`.  sigmond's installer clones and runs
# `chown -R sigmond:sigmond` over the whole tree, then invokes this script,
# which re-owned the worktree to `timestd` and left `.git` as `sigmond` —
# the SPLIT ownership `sigmond.gitowner` refuses outright (sigmond#43/#44)
# and that `smd doctor` cannot see (sigmond#93).  The component then silently
# declines every future update.  Seen on DASI-009.AI6VN twice, on two
# different images (v3.39 2026-09-16, v3.40 2026-09-17); no other component
# on that host was split, because no other component does this.
#
# It bought nothing.  `timestd` is a member of the `sigmond` group, and the
# installer leaves the tree 2775 (setgid, group-writable), so the service
# account already reads the source — verified on AC0G-B4 and AC0G-ND, both
# `sigmond:sigmond` 2775 with `timestd` in group `sigmond` and reading fine.
# Nothing in the daemon writes to src/, scripts/, docs/ or pyproject.toml;
# the writable paths (/var/lib/timestd, /var/log/hf-timestd, /dev/shm/timestd,
# the venv) are chowned individually elsewhere in this script.
#
# Leave ownership to whoever cloned the repo.  See
# tests/unit/test_install_sh_ownership.py, which fails if this comes back.

log_info "All files synced to $INSTALL_DIR"


# ════════════════════════════════════════════════════════════════════
# Phase 4: Python Virtual Environment
# ════════════════════════════════════════════════════════════════════
log_step "Phase 4: Python"

# Ensure uv (https://astral.sh/uv) is on PATH.  Delegates to sigmond's
# shared helper if present; falls back to an inline copy for the
# bootstrap case.  Keep the inline body in sync with
# sigmond/scripts/install/ensure_uv.sh.
_ENSURE_UV_SH="/opt/git/sigmond/sigmond/scripts/install/ensure_uv.sh"
if [[ -r "$_ENSURE_UV_SH" ]]; then
    # shellcheck source=/dev/null
    source "$_ENSURE_UV_SH"
else
    _ensure_uv() {
        if command -v uv >/dev/null 2>&1; then
            printf '[INFO]  uv %s at %s\n' "$(uv --version 2>/dev/null | awk '{print $2}')" "$(command -v uv)"
            return 0
        fi
        printf '[INFO]  uv not found -- installing system-wide to /usr/local/bin\n'
        command -v curl >/dev/null || { printf '[ERROR] curl not found (apt install curl)\n' >&2; return 1; }
        if ! curl -LsSf https://astral.sh/uv/install.sh | env XDG_BIN_HOME=/usr/local/bin UV_NO_MODIFY_PATH=1 sh; then
            printf '[ERROR] uv installer failed\n' >&2
            return 1
        fi
        command -v uv >/dev/null || { printf '[ERROR] uv installer ran but uv is still not on PATH\n' >&2; return 1; }
        printf '[INFO]  uv %s installed\n' "$(uv --version 2>/dev/null | awk '{print $2}')"
    }
fi
_ensure_uv || { log_error "_ensure_uv failed"; exit 1; }

# pyproject.toml's [tool.uv.sources] declares several path-based editable
# siblings (ka9q-python, hamsci-dsp, hamsci-physics, hs-uploader).  uv sync
# needs every one of those directories to exist or it fails.  Read the list
# from pyproject rather than hardcoding it: this block used to name only
# ka9q-python, so each newly-declared sibling silently became a fresh-host
# landmine.  Same rationale as smd's _editable_siblings().
mapfile -t _SIBLINGS < <(python3 -c "
import tomllib, pathlib
d = tomllib.loads(pathlib.Path('$PROJECT_DIR/pyproject.toml').read_text())
for name, spec in d.get('tool', {}).get('uv', {}).get('sources', {}).items():
    if isinstance(spec, dict) and spec.get('editable') and spec.get('path'):
        print(name, (pathlib.Path('$PROJECT_DIR') / spec['path']).resolve())
" 2>/dev/null)
for _entry in "${_SIBLINGS[@]}"; do
    _sib_name=${_entry%% *}
    _sib_path=${_entry#* }
    [[ -f "$_sib_path/pyproject.toml" ]] && continue
    log_info "$_sib_name sibling repo not at $_sib_path -- cloning"
    mkdir -p "$(dirname "$_sib_path")"
    git clone "https://github.com/HamSCI/$_sib_name" "$_sib_path" \
        || { log_error "Failed to clone $_sib_name"; exit 1; }
    # ⛔ The clone lands owned by whoever ran this script, and nothing used to
    # correct it -- the venv six lines below gets an explicit chown, this did
    # not.  On AC0G-B4 that left 117 paths in hamsci-physics owned by
    # `timestd`, 36 of them under .git/objects, with mtimes matching the
    # 2026-09-05/06 deploys.  That is precisely the SPLIT ownership the ⛔
    # comment further up this file exists to prevent, and its consequence is
    # the same: the component silently declines every future update, and
    # `smd doctor` reports paths whose cause nobody can place months later.
    #
    # A sibling checkout belongs to the same owner as this one.  sigmond's
    # installer clones every component and chowns it to sigmond, so read that
    # owner off $PROJECT_DIR rather than hardcoding a name -- a station that
    # arranges ownership differently then stays self-consistent.
    _sib_own=$(stat -c '%U:%G' "$PROJECT_DIR" 2>/dev/null)
    if [[ -n "$_sib_own" && "$_sib_own" != ":" ]]; then
        chown -R "$_sib_own" "$_sib_path" \
            || log_warn "could not chown $_sib_path to $_sib_own -- smd doctor will report split ownership"
        log_info "$_sib_name cloned and owned by $_sib_own"
    else
        log_warn "could not read owner of $PROJECT_DIR -- $_sib_path keeps the invoking user's ownership"
    fi
done

# Create venv if missing.  --seed populates pip/setuptools/wheel for
# compatibility with tooling that shells out to pip; harmless overhead.
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    log_info "Creating venv at $VENV_DIR..."
    uv venv "$VENV_DIR" --python 3.11 --seed --quiet
    chown -R "$INSTALL_USER:$INSTALL_USER" "$VENV_DIR"
fi

# Version detection (informational logging only -- uv sync always
# reproduces the locked state regardless of installed version).
PROJECT_VER=$(python3 -c "
import re, pathlib
text = pathlib.Path('$PROJECT_DIR/pyproject.toml').read_text()
m = re.search(r'^version\s*=\s*\"([^\"]+)\"', text, re.M)
print(m.group(1) if m else '')" 2>/dev/null || echo "")

INSTALLED_VER=$("$VENV_DIR/bin/python" -c "
try:
    from importlib.metadata import version
    print(version('hf-timestd'))
except Exception:
    print('')" 2>/dev/null || echo "")

if [[ -z "$INSTALLED_VER" ]]; then
    log_info "hf-timestd not installed — uv sync will install"
elif [[ "$PROJECT_VER" != "$INSTALLED_VER" ]]; then
    log_info "Version change: $INSTALLED_VER → $PROJECT_VER (uv sync will apply)"
else
    log_info "hf-timestd $INSTALLED_VER — uv sync will refresh from uv.lock"
fi

# --force-pip is a no-op under uv sync --frozen (which always reproduces
# the locked state).  Flag is preserved for muscle-memory compatibility.
if [[ "$FORCE_PIP" == "true" ]]; then
    log_info "--force-pip noted (no-op: uv sync --frozen always reproduces locked state)"
fi

# uv sync reads pyproject.toml + uv.lock, resolves [tool.uv.sources]
# (ka9q-python editable from ../ka9q-python), installs hf-timestd
# editable + every locked dep into $VENV_DIR.  --no-dev skips dev
# extras (pytest, black, flake8, mypy); --extra lz4/iono pulls in the
# lz4 transport and netCDF4/boto3 for the IONEX and IRI fetch units.
# --frozen requires uv.lock to be current; regenerate locally with
# `uv lock` if siblings or deps have shifted.
#
# uv.lock supersedes the legacy constraints.txt approach: a committed
# lockfile is itself a reproducible pinned dependency set, and uv
# resolves much faster than pip + --constraint did.
log_info "Syncing hf-timestd + extras (lz4, iono) into $VENV_DIR..."
UV_PROJECT_ENVIRONMENT="$VENV_DIR" \
    uv sync --project "$PROJECT_DIR" --frozen --no-dev \
            --extra lz4 --extra iono --quiet

# Re-assert ownership in case uv touched files as root.
chown -R "$INSTALL_USER:$INSTALL_USER" "$VENV_DIR"

INSTALLED_VER=$("$VENV_DIR/bin/python" -c "
from importlib.metadata import version
print(version('hf-timestd'))" 2>/dev/null || echo "unknown")
log_info "Installed hf-timestd $INSTALLED_VER"

# Verify critical import
"$VENV_DIR/bin/python" -c "import hf_timestd" 2>/dev/null || { log_error "hf_timestd import FAILED"; exit 1; }

# ...and every declared editable sibling.  `uv sync --frozen` reproduces
# uv.lock, so a sibling added to pyproject but never relocked is simply
# absent from the venv and uv still exits 0.  That is exactly what happened
# on 2026-08-28: hamsci-physics was declared in 2f8bf5b but not locked, this
# script reported success, and a unit then crash-looped on
# ModuleNotFoundError at service start.  Fail here instead — an install that
# cannot import what the units import is not a successful install.
"$VENV_DIR/bin/python" - "$PROJECT_DIR" <<'PYEOF' || { log_error "editable sibling verification FAILED"; exit 1; }
import importlib, sys, tomllib
from importlib.metadata import distribution
from pathlib import Path

project = Path(sys.argv[1])
sources = tomllib.loads((project / "pyproject.toml").read_text()) \
    .get("tool", {}).get("uv", {}).get("sources", {})
missing = []
for name, spec in sources.items():
    if not (isinstance(spec, dict) and spec.get("editable") and spec.get("path")):
        continue
    try:
        # top_level.txt gives the importable name where it differs from the
        # distribution name (ka9q-python -> ka9q); hyphen->underscore is the
        # fallback for the rest (hamsci-dsp -> hamsci_dsp).
        top = (distribution(name).read_text("top_level.txt") or "").split()
        for mod in (top or [name.replace("-", "_")]):
            importlib.import_module(mod)
    except Exception as exc:
        missing.append(f"{name} ({type(exc).__name__}: {exc})")
if missing:
    print("declared editable siblings not importable from the venv:", file=sys.stderr)
    for m in missing:
        print(f"  - {m}", file=sys.stderr)
    print("run `uv lock` if one was added to pyproject without relocking",
          file=sys.stderr)
    raise SystemExit(1)
print(f"[INFO]  editable siblings OK: {', '.join(sorted(sources))}")
PYEOF

log_info "Python: OK (hf-timestd $INSTALLED_VER)"

# The iri2020 package builds its Fortran driver on first use, outside the wheel, so `uv sync`
# replacing the package keeps the OLD driver beside the new source.  Rebuild it, as the venv's
# owner, whenever the installed source no longer matches the driver's stamp.  A failed build
# leaves no driver and IRI falls back to its parametric tier; it never fails the install.
TIMESTD_VENV="$VENV_DIR" IRI_BUILD_USER="$INSTALL_USER" \
    bash "$PROJECT_DIR/scripts/ensure-iri2020-driver.sh" \
    || log_warn "iri2020 driver not current — IRI uses its parametric tier until it builds"


# ════════════════════════════════════════════════════════════════════
# Phase 4b: pyLAP / PHaRLAP (optional numerical raytracing)
# ════════════════════════════════════════════════════════════════════
log_step "Phase 4b: pyLAP (optional)"

PHARLAP_HOME="${PHARLAP_HOME:-/opt/pharlap_4.7.4}"
PYLAP_DIR="/opt/pylap"
# The pyLAP repo URL + pinned commit live in scripts/ensure-pylap.sh (single
# source of truth, also used by deploy.toml [build].steps). native-binaries.md
# points there for the hf-timestd pyLAP pin.

# Stage operator-supplied PHaRLAP if an archive was provided and PHaRLAP is
# not already installed. PHaRLAP is licence-restricted (DST, Australia) and is
# NEVER bundled in this repo — the operator supplies the archive via
# --pharlap-zip / PHARLAP_ZIP (acquire once from DST).
if [[ ! -d "$PHARLAP_HOME/lib" && -n "${PHARLAP_ZIP:-}" ]]; then
    log_info "Staging PHaRLAP from $PHARLAP_ZIP"
    bash "$PROJECT_DIR/scripts/install-pharlap.sh" --zip "$PHARLAP_ZIP" --dest "$PHARLAP_HOME" \
        || log_warn "PHaRLAP staging failed — raytracing will use geometric fallback"
fi

if [[ -d "$PHARLAP_HOME/lib" ]]; then
    log_info "PHaRLAP found at $PHARLAP_HOME"

    # gfortran is a declared apt prerequisite (Phase 1); ensure it regardless.
    if ! command -v gfortran &>/dev/null; then
        log_warn "gfortran not found — installing..."
        apt-get install -y gfortran
    fi

    # --force-pip forces a clean pyLAP rebuild.
    [[ "$FORCE_PIP" == "true" ]] && "$VENV_DIR/bin/pip" uninstall -y pylap &>/dev/null || true

    # Build pyLAP into the venv via the shared, idempotent helper (the same
    # script deploy.toml [build].steps runs, so install and bring-up agree).
    PHARLAP_HOME="$PHARLAP_HOME" TIMESTD_VENV="$VENV_DIR" PYLAP_DIR="$PYLAP_DIR" \
        bash "$PROJECT_DIR/scripts/ensure-pylap.sh" || log_warn "ensure-pylap.sh reported an issue"

    # Ensure PHARLAP env vars are in the environment file
    if ! grep -q '^PHARLAP_HOME=' "$ENV_FILE" 2>/dev/null; then
        echo "PHARLAP_HOME=$PHARLAP_HOME" >> "$ENV_FILE"
        echo "DIR_MODELS_REF_DAT=$PHARLAP_HOME/dat" >> "$ENV_FILE"
        log_info "Added PHARLAP_HOME and DIR_MODELS_REF_DAT to $ENV_FILE"
    fi
else
    log_info "PHaRLAP not found at $PHARLAP_HOME — raytracing disabled (geometric fallback)"
    log_info "  Acquire PHaRLAP 4.7.4 from DST, then re-run with:"
    log_info "    sudo bash $PROJECT_DIR/scripts/install.sh --pharlap-zip /path/to/pharlap_4.7.4.zip"
    log_info "  (or stage directly: sudo bash $PROJECT_DIR/scripts/install-pharlap.sh --zip ...)"
    log_info "  See docs/EXTERNAL_PREREQUISITES.md §3 for details."
fi


# ════════════════════════════════════════════════════════════════════
# Early-exit when station config is deferred
# ════════════════════════════════════════════════════════════════════
# Phases 5–8 all read values from $MAIN_CONFIG (CFG_TIERED, CFG_CALLSIGN,
# metrology channels, archive paths, …).  When --yes was passed without
# an existing config we deferred the wizard above; finishing those phases
# now would either crash on unbound variables or install half-configured
# units.  Exit cleanly so the operator can run setup-station.sh, then
# re-run this installer to complete Phases 5–8.
if [[ "$WIZARD_DEFERRED" == "true" ]]; then
    log_info ""
    log_info "Install partially complete — phases 5-8 deferred until config is set up."
    log_info "Next steps:"
    log_info "  1. sudo bash $PROJECT_DIR/scripts/setup-station.sh --config $MAIN_CONFIG"
    log_info "  2. sudo bash $PROJECT_DIR/scripts/install.sh   # re-run to install systemd units + start services"
    exit 0
fi


# ════════════════════════════════════════════════════════════════════
# Phase 5: Systemd Units
# ════════════════════════════════════════════════════════════════════
log_step "Phase 5: Systemd"

UNITS_CHANGED=false

# ── Helper: copy if changed ──
copy_unit() {
    local src="$1"
    local dst="$SYSTEMD_DIR/$(basename "$src")"
    if [[ -f "$src" ]] && ! diff -q "$src" "$dst" &>/dev/null; then
        cp "$src" "$dst"
        UNITS_CHANGED=true
        [[ "$VERBOSE" == "true" ]] && log_info "  Updated: $(basename "$src")"
        return 0
    fi
    return 1
}

# ── Core service files ──
CORE_UNITS=("timestd-core-recorder" "timestd-l2-calibration" "timestd-fusion" "timestd-authority-manager" "timestd-radiod-monitor")

UPDATED_COUNT=0
for svc in "${CORE_UNITS[@]}"; do
    copy_unit "$PROJECT_DIR/systemd/${svc}.service" && ((UPDATED_COUNT++)) || true
done

# ── Metrology template + target ──
copy_unit "$PROJECT_DIR/systemd/timestd-metrology@.service" && ((UPDATED_COUNT++)) || true
copy_unit "$PROJECT_DIR/systemd/timestd-metrology.target" && ((UPDATED_COUNT++)) || true

# Remove old monolithic metrology service
if [[ -f "$SYSTEMD_DIR/timestd-metrology.service" ]]; then
    systemctl disable timestd-metrology.service 2>/dev/null || true
    systemctl stop timestd-metrology.service 2>/dev/null || true
    mv "$SYSTEMD_DIR/timestd-metrology.service" "$SYSTEMD_DIR/timestd-metrology.service.disabled" 2>/dev/null || true
    UNITS_CHANGED=true
    log_warn "Removed old monolithic timestd-metrology.service"
fi

# ── Timer files and optional services ──
# The GRAPE and space-weather units moved to hamsci-physics in the 2026-08-24
# split; `smd install hamsci-physics` ships them.  The IONEX and IRI units
# came back here in v3.96.  The data directories below stay here:
# /var/lib/timestd is hf-timestd's root and a frozen contract of the split — hamsci-physics writes into grape/,
# upload/ and phase2/ rather than owning a root of its own.
for tf in \
    timestd-chrony-monitor.service timestd-chrony-monitor.timer \
    timestd-pipeline-watchdog.service timestd-pipeline-watchdog.timer \
    timestd-events.service timestd-events.timer \
    timestd-archive.service timestd-archive.timer \
    timestd-ionex-download.service timestd-ionex-download.timer \
    timestd-iri-update.service timestd-iri-update.timer \
    timestd-alert@.service
do
    copy_unit "$PROJECT_DIR/systemd/$tf" && ((UPDATED_COUNT++)) || true
done

# ── Archiver: copies closed raw IQ to the archive drive `smd archive add`
# attached.  Enabled everywhere; each run exits quietly without
# /etc/sigmond/archive.toml or with the drive away.
systemctl daemon-reload 2>/dev/null || true
systemctl enable --now timestd-archive.timer 2>/dev/null || true

# ── Event-response keeper: enable the timer only on a station that has
# /etc/hf-timestd/events.toml (the units are installed everywhere).
if [[ -f "$CONFIG_DIR/events.toml" ]]; then
    systemctl daemon-reload 2>/dev/null || true
    systemctl enable --now timestd-events.timer 2>/dev/null || true
    log_info "Event keeper timer enabled (events.toml present)"
else
    log_info "Event keeper timer not enabled (no $CONFIG_DIR/events.toml)"
fi

# ── Generate metrology channel .env files ──
METROLOGY_ENV_DIR="$CONFIG_DIR/metrology-channels"
mkdir -p "$METROLOGY_ENV_DIR"

# Read all station config in one Python call
eval "$("$VENV_DIR/bin/python3" -c "
import tomllib
with open('$MAIN_CONFIG', 'rb') as f:
    c = tomllib.load(f)
s = c.get('station', {})
r = c.get('recorder', {})
print(f\"CFG_CALLSIGN='{s.get('callsign', '')}'\")
print(f\"CFG_GRID='{s.get('grid_square', '')}'\")
print(f\"CFG_STATION_ID='{s.get('id', '')}'\")
print(f\"CFG_INSTRUMENT_ID='{s.get('instrument_id', '')}'\")
print(f\"CFG_LATITUDE='{s.get('latitude', '')}'\")
print(f\"CFG_LONGITUDE='{s.get('longitude', '')}'\")
print(f\"CFG_TIERED={'true' if r.get('tiered_storage', False) else 'false'}\")
" 2>/dev/null)"

if [[ "$CFG_TIERED" == "true" ]]; then
    ARCHIVE_ROOT="/dev/shm/timestd/raw_buffer"
else
    ARCHIVE_ROOT="$DATA_ROOT/raw_buffer"
fi

# Channel definitions: CHANNEL_NAME=FREQUENCY_HZ
# radiod mode: 4 SHARED + 2 WWV-only = 6 channels.  CHU is off the air
# (transmitter decommissioned) — its 3 channels were removed from the
# default set 2026-07-30; add them back per-site if it ever returns.
METROLOGY_CHANNELS=(
    "SHARED_2500=2500000"
    "SHARED_5000=5000000"
    "SHARED_10000=10000000"
    "SHARED_15000=15000000"
    "WWV_20000=20000000"
    "WWV_25000=25000000"
)

for entry in "${METROLOGY_CHANNELS[@]}"; do
    CHANNEL="${entry%%=*}"
    FREQ_HZ="${entry#*=}"

    cat > "$METROLOGY_ENV_DIR/${CHANNEL}.env" << ENVEOF
# Auto-generated by deploy.sh
# Channel: $CHANNEL
FREQUENCY_HZ=$FREQ_HZ
CALLSIGN=$CFG_CALLSIGN
GRID_SQUARE=$CFG_GRID
STATION_ID=$CFG_STATION_ID
INSTRUMENT_ID=$CFG_INSTRUMENT_ID
LATITUDE=$CFG_LATITUDE
LONGITUDE=$CFG_LONGITUDE
DATA_ROOT=$DATA_ROOT
ARCHIVE_ROOT=$ARCHIVE_ROOT
ENVEOF
done

chown -R "$INSTALL_USER:$INSTALL_USER" "$METROLOGY_ENV_DIR"
log_info "Metrology .env files: ${#METROLOGY_CHANNELS[@]} channels"

# ── daemon-reload ──
if [[ "$UNITS_CHANGED" == "true" ]]; then
    systemctl daemon-reload
    log_info "Systemd daemon reloaded ($UPDATED_COUNT unit files updated)"
else
    log_info "No unit file changes"
fi

# ── Enable services via profile ──
# Read the [services] profile from config; fall back to "rtp" if not set.
# The profile controls which systemd units are enabled/disabled.
# See: hf-timestd profile list
PROFILE=$("$VENV_DIR/bin/python3" -c "
import toml, sys
try:
    c = toml.load('$MAIN_CONFIG')
    print(c.get('services', {}).get('profile', 'rtp'))
except Exception:
    print('rtp')
" 2>/dev/null)

log_info "Applying service profile: $PROFILE"

# Core recorder is always enabled (profile-independent)
systemctl enable timestd-core-recorder.service 2>/dev/null || true

# Metrology template instances must be enabled individually (systemd
# targets don't auto-enable template instances on 'systemctl enable target')
for entry in "${METROLOGY_CHANNELS[@]}"; do
    CHANNEL="${entry%%=*}"
    systemctl enable "timestd-metrology@${CHANNEL}.service" 2>/dev/null || true
done

# Apply the profile — enables/disables remaining services and timers
"$VENV_DIR/bin/python3" -m hf_timestd profile set "$PROFILE" --config "$MAIN_CONFIG" 2>&1 | while read -r line; do
    log_info "  $line"
done

log_info "Services enabled (profile: $PROFILE)"


# ════════════════════════════════════════════════════════════════════
# Phase 6: System Configuration (idempotent)
# ════════════════════════════════════════════════════════════════════
log_step "Phase 6: System Config"

# ── Chrony SHM refclocks ──
CHRONY_CONF=""
[[ -f "/etc/chrony/chrony.conf" ]] && CHRONY_CONF="/etc/chrony/chrony.conf"
[[ -z "$CHRONY_CONF" && -f "/etc/chrony.conf" ]] && CHRONY_CONF="/etc/chrony.conf"

if [[ -n "$CHRONY_CONF" ]]; then
    # HPPS (SHM 2) refclock -- core-recorder writes ChronySHM(unit=2)=HPPS.
    # FUSE (SHM 1) RETIRED 2026-10-22 (review-fusion-kalman-20261022.md
    # section 15, ruling 5): fusion writes no SHM segment, and the helper
    # removes any FUSE refclock line from chrony.conf and conf.d, on every
    # branch.  Before then a host without conf.d skipped a chrony.conf that
    # already named FUSE, so an old line without `noselect` survived every
    # reinstall.
    # SHM 0 is RESERVED for the host's GPS (gpsd / refid LG29) -- hf-timestd must
    # NOT use it (the old "refclock SHM 0 refid TSL1" collided with gpsd and put
    # the GPS reference on internet NTP).  Installed as a conf.d drop-in
    # (idempotent), never appended to chrony.conf.  Stable SHM ownership is owned
    # by sigmond-shm-precreate.service (NTP0-3 root:0666) on a sigmond/DASI2 host;
    # see sigmond docs/timing-chain-architecture.md.
    # shellcheck source=scripts/lib-chrony-refclocks.sh
    source "$PROJECT_DIR/scripts/lib-chrony-refclocks.sh"
    timestd_install_chrony_refclocks "$CHRONY_CONF" /etc/chrony/conf.d \
        "$PROJECT_DIR/config/chrony-timestd-refclocks.conf"

    # The chrony refclock gate retired on 2026-09-11 (MEASUREMENT_MODEL.md
    # §7.1.1: FUSE and HPPS carry a permanent noselect and nothing may
    # re-offer them).  Its sudoers grant let timestd run
    # `chronyc selectopts FUSE ±noselect` as root; remove it where an
    # earlier install left it.
    if [[ -f /etc/sudoers.d/timestd-chrony-gate ]]; then
        rm -f /etc/sudoers.d/timestd-chrony-gate
        log_info "removed the retired chrony refclock gate grant (/etc/sudoers.d/timestd-chrony-gate)"
    fi

    # Ensure chrony logging is enabled (may be missing on older installs)
    if ! grep -q "^log tracking measurements statistics" "$CHRONY_CONF" 2>/dev/null; then
        echo "log tracking measurements statistics" >> "$CHRONY_CONF"
    fi

    # chrony gets nothing from fusion or its inputs: install.sh adds no
    # GNSS box as a preferred server (v3.96, Michael's decision).

    log_info "Chrony config: OK"
fi

# NOTE: the old chronyd-timestd-shm.conf drop-in (ordering chrony After the
# timestd writers so they would create the SHM first) is intentionally NOT
# installed.  It made chrony depend on hf-timestd (backwards -- chrony is shared
# infra), was written to chronyd.service.d (Debian uses chrony.service, so it
# never applied), and is superseded by stable SHM ownership from
# sigmond-shm-precreate.service (NTP0-3 root:0666 before any producer/consumer).
# A pure standalone hf-timestd host without that oneshot needs an equivalent SHM
# pre-create -- see sigmond docs/timing-chain-architecture.md.

# ── UDP receive buffers ──
# 60-, not 99-: sysctl.d applies files in name order and the last value wins.
# As 99-timestd.conf this 16 MiB sorted after sigmond's 99-sigmond-multicast.conf
# (64 MiB) and capped every socket on the station (KFS-MAIN, 2026-11-28).  Here
# it is a floor for a standalone host; sigmond's ceiling wins where sigmond runs.
SYSCTL_D="${SYSCTL_D:-/etc/sysctl.d}"
if [[ -f "$SYSCTL_D/99-timestd.conf" && ! -f "$SYSCTL_D/60-timestd.conf" ]]; then
    mv "$SYSCTL_D/99-timestd.conf" "$SYSCTL_D/60-timestd.conf"
    log_info "UDP buffers: 99-timestd.conf renamed 60-timestd.conf (sigmond's ceiling now wins)"
elif [[ -f "$SYSCTL_D/99-timestd.conf" ]]; then
    rm -f "$SYSCTL_D/99-timestd.conf"
fi
if [[ ! -f "$SYSCTL_D/60-timestd.conf" ]]; then
    tee "$SYSCTL_D/60-timestd.conf" > /dev/null <<'EOF'
# HF-TimeStd: Increase UDP receive buffers to prevent packet loss
net.core.rmem_max = 16777216
net.core.rmem_default = 8388608
EOF
    log_info "UDP buffers configured"
fi
# Reload every sysctl.d file in order so the highest-sorting ceiling is live.
sysctl --system > /dev/null || true

# ── Chrony SHM segments: deliberately NOT touched here ──
# This used to be a "clear stale SHM segments" loop running
#     ipcrm -m $(ipcs -m | grep -e 0x4e545030 -e 0x4e545031 | awk '{print $2}')
# on every install.  That is the exact operation core/chrony_shm.py refuses to
# perform and documents as forbidden (ChronySHM._connect_sysv, ensure_segments):
# shmctl(IPC_RMID) only MARKS a SysV segment for destruction, so NOTHING breaks
# at install time -- chronyd and the writer both stay attached and keep working.
# At the next restart of the WRITER it shmget()s a fresh segment while chronyd
# stays mapped to the orphan, and the refclock goes silent with no log line
# anywhere.  On AC0G-B4 the install ran 2026-08-15 16:19 and FUSE died
# 2026-08-16 13:20 -- 21 h later, at an unrelated deploy -- then sat dead for
# 9.5 h while the station ran on a defective HPPS alone.  hf-timestd#16.
#
# The key list also explains why only FUSE died: units 0 and 1 were listed,
# units 2 (HPPS) and 3 were not.  (FUSE itself retired on 2026-10-22.)
#
# Segment lifecycle belongs to sigmond-shm-precreate.service (NTP0-3 root:0666,
# created before any producer or consumer), as the Phase 6 comment above states.
# Permission repair is shmctl(IPC_SET) IN PLACE -- ensure_segments() already
# does this correctly from the Python side.  Never remove-and-recreate.

# ── CPU affinity (radiod co-located only) ──
if [[ "$RADIOD_LOCAL" == "true" ]]; then
    if [[ -f "$PROJECT_DIR/scripts/setup-cpu-affinity.sh" ]]; then
        bash "$PROJECT_DIR/scripts/setup-cpu-affinity.sh" 2>/dev/null || \
            log_warn "CPU affinity setup failed (radiod may not be running yet)"
    fi
else
    log_info "Skipping CPU affinity (radiod runs remotely)"
fi

# ── IONEX download (first run only) ──
if [[ "$FIRST_RUN" == "true" ]] && [[ -f "$INSTALL_DIR/scripts/download_ionex_daily.sh" ]]; then
    log_info "Downloading initial IONEX data..."
    sudo -u "$INSTALL_USER" "$INSTALL_DIR/scripts/download_ionex_daily.sh" 2>&1 | head -10 || true
fi

log_info "System config: OK"


# ════════════════════════════════════════════════════════════════════
# Phase 7: Restart Services
# ════════════════════════════════════════════════════════════════════
if [[ "$DO_RESTART" == "true" ]]; then
    log_step "Phase 7: Restart Services"

    if [[ "$FIRST_RUN" == "true" ]] && [[ -x "$PROJECT_DIR/scripts/start-services.sh" ]]; then
        # First run: use start-services.sh for proper dependency ordering,
        # SHM cleanup, and chronyd restart sequence
        log_info "First run — using start-services.sh for ordered startup..."
        bash "$PROJECT_DIR/scripts/start-services.sh"
    else
        # Update path.  Phase 5 (apply_profile) is the canonical "ensure
        # right things are running" step -- it enables/disables units to
        # match the profile and starts anything that should be running but
        # isn't (systemctl enable --now is a true no-op on already-active
        # units, verified empirically).  So Phase 7 has only ONE remaining
        # job: refresh in-memory bytecode for already-running services so
        # they pick up source changes from Phase 4 (uv sync).  That's a
        # destructive operation (each restart bounces a service, briefly
        # gaps its outputs); we now require --restart-all to opt in.
        #
        # Background: prior to 2026-05-24 this loop ran unconditionally on
        # every deploy, restarting 5 services + 9 metrology workers each
        # time.  Combined with timestd-fusion.service's ExecStartPre/Post
        # chrony bounce (stops chrony, starts fusion, waits 3s, restarts
        # chrony), this could cascade into 30s+ profile-apply timeouts and
        # spurious metrology-cascade-stops.  See sigmond/CLAUDE.md "Fleet
        # upgrade pattern" + the project_sigmond_uv_standardization memory
        # for the full chain of events.
        if [[ "$RESTART_ALL" == "true" ]]; then
            log_info "  --restart-all: bouncing services to load fresh bytecode"

            # Metrology: restart each instance explicitly.
            # 'systemctl restart target' does NOT start template instances that
            # have never been loaded (e.g. first deploy after enable).
            # Reset failed state first — workers may have hit StartLimitBurst
            # from a previous bug and systemd refuses to restart them.
            systemctl reset-failed 'timestd-metrology@*' 2>/dev/null || true
            systemctl reset-failed timestd-metrology.target 2>/dev/null || true
            systemctl reset-failed timestd-core-recorder 2>/dev/null || true
            MET_STARTED=0
            for entry in "${METROLOGY_CHANNELS[@]}"; do
                CHANNEL="${entry%%=*}"
                systemctl restart "timestd-metrology@${CHANNEL}.service" 2>/dev/null || true
                MET_STARTED=$((MET_STARTED + 1))
            done
            log_info "  Restarted: $MET_STARTED metrology workers"

            # try-restart instead of restart so disabled-by-profile services
            # don't get started by accident; only refreshes services that
            # were already running.
            for service in \
                timestd-l2-calibration \
                timestd-fusion \
                timestd-authority-manager \
                timestd-radiod-monitor ; do
                if systemctl try-restart "$service" 2>/dev/null; then
                    log_info "  Restarted: $service"
                fi
            done

            # Core recorder: --restart-all gates a real restart (causes a brief
            # data gap in the ring buffer; metrology@* may briefly observe
            # missing chunks via Requires=).
            systemctl restart timestd-core-recorder 2>/dev/null || true
            log_info "  Restarted: timestd-core-recorder"
        else
            log_info "  No services restarted (use --restart-all to refresh in-memory bytecode)"
            log_info "  Phase 5 (apply_profile) already started any units that should be running."
        fi

        # Always-on housekeeping: ensure timers are running (idempotent
        # start, regardless of --restart-all).  Profile-apply takes care of
        # enable; this is a defensive belt-and-suspenders to catch the
        # rare case where the timer file was just added by Phase 4 and the
        # enable in apply_profile would have run before daemon-reload saw
        # the new file.
        for timer in timestd-chrony-monitor timestd-pipeline-watchdog; do
            systemctl start "${timer}.timer" 2>/dev/null || true
        done
        # ionex-download, iono-reanalysis, spaceweather-healthcheck and
        # grape-daily moved to hamsci-physics (2026-08-24 split); its own
        # install starts them.
    fi
    # uv sync may have put the iri2020 package's shipped index files (ending 2023) back; refresh
    # them now, behind the updater's driver test, rather than at the next 04:30 timer run.
    # --no-block: the fetch can take minutes and must not hold the install.
    if systemctl cat timestd-iri-update.service >/dev/null 2>&1; then
        systemctl start --no-block timestd-iri-update.service \
            && log_info "IRI index refresh started (journalctl -u timestd-iri-update)" \
            || log_warn "could not start timestd-iri-update.service — IRI indices refresh at the next timer run"
    fi
else
    log_step "Phase 7: Restart (skipped — --no-restart)"
    log_info "  IRI indices not refreshed; run: systemctl start timestd-iri-update.service"
fi


# ════════════════════════════════════════════════════════════════════
# Phase 8: Verify
# ════════════════════════════════════════════════════════════════════
log_step "Phase 8: Verify"

# Check venv is using the editable install from $PROJECT_DIR (the new
# uv-native convention; matches sigmond/CLAUDE.md "Fleet upgrade
# pattern" -- a git pull of /opt/git/sigmond/hf-timestd propagates to
# the venv without a reinstall).
INSTALLED_PATH=$("$VENV_DIR/bin/python3" -c "import hf_timestd; print(hf_timestd.__file__)" 2>/dev/null || echo "FAILED")
if [[ "$INSTALLED_PATH" == *"$PROJECT_DIR"* ]]; then
    log_info "Venv OK: editable install resolved to $PROJECT_DIR"
elif [[ "$INSTALLED_PATH" == *"/opt/hf-timestd/venv/"* ]]; then
    log_warn "Venv has hf-timestd as a wheel install at $INSTALLED_PATH"
    log_warn "  (expected an editable install from $PROJECT_DIR -- re-run install.sh)"
else
    log_warn "Could not verify package location: $INSTALLED_PATH"
fi

# Check services are running
if [[ "$DO_RESTART" == "true" ]]; then
    sleep 2
    FAILED_SVCS=()
    for svc in timestd-core-recorder timestd-metrology.target timestd-l2-calibration timestd-fusion timestd-authority-manager; do
        if systemctl is-enabled --quiet "$svc" 2>/dev/null && ! systemctl is-active --quiet "$svc" 2>/dev/null; then
            FAILED_SVCS+=("$svc")
        fi
    done

    # Check metrology template instances
    MET_RUNNING=$(systemctl list-units 'timestd-metrology@*.service' --no-legend --all 2>/dev/null | grep -c 'running' || true)

    if [[ ${#FAILED_SVCS[@]} -gt 0 ]]; then
        log_warn "Failed services: ${FAILED_SVCS[*]}"
        log_info "  Check: journalctl -u <service> -n 50"
    else
        log_info "All services running ($MET_RUNNING metrology workers)"
    fi
fi


# ════════════════════════════════════════════════════════════════════
# Summary
# ════════════════════════════════════════════════════════════════════
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Deploy Complete (hf-timestd $INSTALLED_VER)"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""
echo "  Config:  $MAIN_CONFIG"
echo "  Data:    $DATA_ROOT"
echo "  Verify:  scripts/verify_pipeline.sh"
echo ""
echo "  Optional externals (see docs/EXTERNAL_PREREQUISITES.md):"
echo "    PHaRLAP raytracing · NASA Earthdata (IONEX) · PSWS uploads"
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
