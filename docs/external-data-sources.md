# hf-timestd external data sources

hf-timestd's propagation / ray-trace fidelity depends on several external
space-weather and ionosphere feeds. This document records what each source
is, how it is fetched, its reliability characteristics, and the conclusions
of the 2026-06-13 audit.

Quick health check:

```bash
hf-timestd data sources            # cached snapshot
hf-timestd data sources --refresh  # live fetch
hf-timestd data sources --json
```

## Summary

| Source | What it provides | Fetcher | Cadence | Status |
|---|---|---|---|---|
| **IRI indices** (`apf107.dat`, `ig_rz.dat`) | F10.7, Ap, IG12, Rz12 for IRI-2020 / PHaRLAP | `scripts/update-iri-indices.sh` (timer) | weekly | Healthy |
| **NOAA SWPC** | Near-real-time F10.7 + Kp/Ap (current day) | `core/space_weather.py` (in-process) | 30 min | Healthy |
| **GFZ Potsdam** | Kp (fallback for SWPC) | `core/space_weather.py` | 30 min | Healthy |
| **IONEX maps** (IGS, CODE) | Global TEC maps (VTEC), incl. CODE forecasts | `scripts/ionex_integration.py` (timer) | every 3 h | wd30 mirror first; CDDIS fallback needs Earthdata creds |
| **GIRO / DIDBase** | Real-time ionosonde foF2 / hmF2 | `core/iono_data_service.py` (in-process) | 5 min | Repaired 2026-06-13; server intermittently overloaded |
| **WAM-IPE** | (intended) IPE ionosphere grid | `core/iono_data_service.py` | — | **Disabled** — no usable product published (see below) |

All in-process HTTP fetching goes through `core/net_fetch.py`, which provides
one shared `requests.Session` with bounded retry + exponential backoff,
per-request timeouts, and a descriptive User-Agent. CDDIS keeps its own
credentialed session (`cddis_auth.py`) for Earthdata Basic-Auth + redirects.

## Real-time ionosphere stack (priority order)

When the propagation model asks for ionospheric parameters at a point:

1. **GIRO ionosonde** measurement, if a station with recent autoscaled data
   is near the point (full weight ≤ ~555 km, zero beyond ~3330 km).
2. **IRI-2020** climatology (via `IonosphericModel`), driven by the weekly
   `apf107.dat` indices and the near-real-time F10.7 from SpaceWeatherService.
3. **Parametric** internal climatology, only if IRI is unavailable.

GIRO refinements are blended on top of the IRI (or parametric) base, so a
nearby sounding sharpens the climatology rather than replacing it wholesale.

## Source details

### IRI indices — `update-iri-indices.sh`
Refreshes `apf107.dat` (daily F10.7 + Ap) and `ig_rz.dat` (monthly IG12 +
Rz12) that IRI-2020 / PHaRLAP read at runtime. Primary source is the eCHAIM
mirror, fallback is irimodel.org; both validated by size + format. Weekly
cadence is fine for the smoothed indices but lags for the current day —
which is why SpaceWeatherService exists.

### NOAA SWPC + GFZ — `core/space_weather.py`
`SpaceWeatherService` fetches and caches the latest **F10.7** (SWPC
`products/summary/10cm-flux.json`, with the DSD text file as fallback) and
**Kp/Ap** (SWPC `products/noaa-planetary-k-index.json`, with GFZ
`kp.gfz.de` as Kp fallback). Values are range-validated and cached to
`iono_cache/space_weather.json`. The current F10.7 is injected into the
parametric ionosphere tier for any caller that doesn't supply one.

### IONEX global ionosphere maps: `scripts/ionex_integration.py`
`timestd-ionex-download.timer` runs at 02:10 UTC and every 3 hours after
(02/3:10, 30 min random delay). It starts `scripts/download_ionex_daily.sh`,
which writes into `/var/lib/timestd/ionex`. Each run fetches:

- today's CODE forecast `COD0OPSP0D` and tomorrow's `COD0OPSP1D`, always
  (`--recent`);
- for each of the last 3 days, the best map on offer: IGS final
  (`IGS0OPSFIN`), else IGS rapid (`IGS0OPSRAP`), else CODE rapid
  (`COD0OPSRAP`);
- yesterday's IGS map, walking back up to 7 days (final, then rapid).

The script looks first at the fleet mirror on wd30 (`IONEX_MIRROR_URL`; the
default points at the mirror). Stations need no credential for it. If the
mirror lacks a file, the script falls back to CDDIS with a NASA Earthdata
login. That credential lives in `/etc/hf-timestd/earthdata-netrc` (mode 0600,
owner `timestd`; the helper is `hf_timestd.core.earthdata_auth`). Setting
`IONEX_MIRROR_URL` to an empty string selects CDDIS only; without the
credential the timer then skips cleanly. A station that ran the fetcher under
hamsci-physics keeps its credential: `hf-timestd data adopt-netrc` copies
`/etc/hamsci-physics/earthdata-netrc` once, and the v3.96 move runs it.

hamsci-physics reads this folder as its dTEC anchor and for the
`L2_iono_tec_check` product. The `--recent` step has a 660 s cap and never
changes the unit's exit status. After a successful main download the script deletes maps older than 30 days.

### IRI solar and geomagnetic indices: `scripts/update-iri-indices.sh`
`timestd-iri-update.timer` (04:30 UTC, 30 min jitter) refreshes `apf107.dat`
(daily F10.7 and Ap) and `ig_rz.dat` (monthly IG12 and Rz12) from the eCHAIM
mirror, with irimodel.org as fallback. It rejects short files, files without a
digit on the last line, and an `apf107.dat` older than `IRI_MAX_AGE_DAYS`
(10). The unit runs as root and writes PHaRLAP's directory,
`/opt/pharlap_4.7.4/dat/iri2020`, and the `iri2020` package's data directory,
by a rename beside each target.

**The `iri2020` package copy takes a file only after its own driver runs on it.**
hf-timestd's IRI reads the data directory inside the `iri2020` package in its
venv (`venv/lib/python3.11/site-packages/iri2020/data/`). Upstream iri2020
(space-physics, 8b6ab9e) sizes its IG12/Rz12 arrays for 806 months. The current
`ig_rz.dat` carries 854, and that driver dies with SIGSEGV on it. On 2026-11-13
an updater wrote current files there and broke IRI fleet-wide: thousands of
SIGSEGVs an hour in `timestd-l2-calibration`. hf-timestd now pins a patched
iri2020 (`mijahauan/iri2020`, branch `ig-rz-1200`) that holds 1200 months and
stops with a message on a longer file.

Before a file replaces the package's copy, the updater runs the package's built
`iri2020_driver` once on it, for today's date, in a scratch directory, as the
venv's owner (`timestd`). A clean run lets the file in. A crash or an error keeps
the old file, and the journal says so; PHaRLAP's copy updates either way. The
updater tests the binary rather than a version number because a reinstall leaves
the old, built driver in place: the build happens on first use, outside the
wheel. `install.sh` therefore runs `scripts/ensure-iri2020-driver.sh` after `uv sync`:
it rebuilds the driver (cmake and gfortran) in a staging directory whenever the
installed source no longer matches the stamp beside it, renames the new driver
over the old one, and leaves the old driver untouched if anything fails. It then
starts `timestd-iri-update.service`, because `uv sync` puts the package's shipped
index files back.

**The fork reaches a station only through `install.sh`**: `smd component update`
or a sigmond release, both of which rerun it. A station deployed by git
fast-forward and restart keeps the upstream package and its 806-month driver.
Until `install.sh` runs there, the updater's driver test fails on the current
`ig_rz.dat` and keeps the package's old files, so IRI keeps running on them. `IRI_DAT_DIRS` still refuses
any package path; `tests/test_update_iri_indices.py` covers both routes.

### GIRO / DIDBase — `core/iono_data_service.py`
- **Station list**: parsed from the `DIDBFastStationList` HTML page (URSI
  code + lat/lon), with a bundled fallback table at
  `hf_timestd/data/giro_stations.tsv` and an on-disk cache, so GIRO keeps
  working when the page is down or its HTML changes.
- **Measurements**: the `DIDBGetValues` web service (`charName=foF2,hmF2,CS`,
  dates `YYYY/MM/DD HH:MM:SS`). Columns are parsed **by name** from the
  `#`-prefixed header and range-validated (foF2 0.5–30 MHz, hmF2 100–600 km).
- Only the **nearest ~12 ionosondes** to the operator are polled each cycle.
- The DIDBase server is frequently overloaded (HTTP 503 / Tomcat 404
  flapping); the retry/backoff session and graceful per-station degradation
  absorb this without losing the rest of the data.

### WAM-IPE — DISABLED
Audited 2026-06-13: the operational Whole-atmosphere Forecast System feeds —
both the public S3 PDS (`s3://noaa-nws-wam-ipe-pds/`, prefix `v1.2/wfs.*`)
and NOMADS (`.../wfs/prod`) — publish only the WAM **neutral** atmosphere
(variable `den`, kg m⁻³, on a fixed-height grid). They carry **no IPE
ionosphere product**: no electron density, NmF2, hmF2 or TEC. Neutral density
is not usable for HF ray-tracing, so the branch cannot supply the parameters
it was written for. It is disabled by default (`enable_wamipe=False`) and the
NetCDF parser now refuses to fabricate a grid from constant defaults (which
would otherwise have served a uniform fake grid tagged `source="wamipe"`).
The fetch/parse code is retained for the day an actual IPE 2D product is
published.

## Known follow-ups

- **IRI Fortran availability**: the `iri2020` Python package needs a Fortran
  compiler to build; if absent, `IonosphericModel` transparently falls back
  to its parametric tier (labeled `parametric`, not `iri`). Confirm `gfortran`
  is installed on the station (or that PHaRLAP is the intended IRI path).
- **apf107.dat current-day augmentation**: optionally appending today's
  observed F10.7/Ap from SWPC to `apf107.dat` so the IRI Fortran path also
  sees current conditions. Deferred — the in-process F10.7 injection already
  covers the parametric path, and writing the fixed-width file is risky.
