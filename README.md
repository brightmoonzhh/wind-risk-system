# Liwan Wind Risk Map — Source Code (Public Edition)

Source code for the **Liwan District Wind Hazard Identification System** (Guangzhou, China),
covering every released version. This repository contains **code only** — no datasets,
no binaries, no internal documentation.

> ⚠️ **This repository does not ship any business data.** Building footprints (shapefiles),
> tree-failure point data, pre-baked tiles, domain artefacts and the account table are all
> excluded. See [DATA.md](DATA.md).

## Interface

### Sign-in (separate user / administrator entries)

![Sign-in page](docs/screenshots/01-login.png)

### 3D map (wind field + building blocks + tree-failure markers)

![3D map](docs/screenshots/02-map.jpg)

> Basemap © AMap (Gaode). Shown for illustration only; at runtime you must supply your own
> API key, otherwise the application falls back to a no-basemap mode.

### Administration console (V3.0)

| Account management | Reference-archive management |
|---|---|
| ![Accounts](docs/screenshots/03-admin-accounts.png) | ![Archives](docs/screenshots/04-admin-history.png) |

## Version directories

| Directory | Description | Status |
|---|---|---|
| `v1.0-old-site/` | Legacy site (PyQGIS + UMEP URock) | archived |
| `v2.0-new-site/` | First release on the in-house engine (run_prod.sh + H2GIS/JTS + numba) | archived |
| `v2.1-new-site-20261105/` | Plot workbench, building-outline mask, risk-area map | archived |
| `v2.2-new-site-20261111/` | Separate wind-speed / risk-area documents, four colour schemes, custom DPI | archived |
| `v2.3-new-site-20261125/` | Configurable reference height, three wind-profile types, tree marker layer in plots | archived |
| `v3.0-new-site-20261208/` | Administration system, storage-retention policy, front-end performance work, optional WebGL renderer | current |

Every version directory follows the same layout:

```
app/server/         HTTP service (Python standard library) + GDAL/URock adapters
app/web/            Front end (vanilla JS + Canvas2D; optional WebGL backend since v3.0)
engine/tests/       Engine invocation and validation scripts
engine/src/compat/  Compatibility shims
deploy/             systemd unit and environment templates
install.sh / check_env.sh / smoke_test.sh
```

## Data

No business data is included. When data is missing:

- `/api/domain/prepare` returns **409** with an explicit "public code edition, no building/tree
  data" message instead of raising a GDAL error;
- the tree-marker layer degrades silently (console warning only);
- the WebGL renderer (`?renderer=webgl`) falls back to Canvas 2D when tiles are absent.

What data is required, where to put it and how the code behaves without it is documented in
[DATA.md](DATA.md).

## Third-party components

The following components are **not** included and must be obtained separately:

| Component | Purpose | Licence |
|---|---|---|
| **UMEP URock** (`engine/src/URock`) | Wind-field solver | GPL-3.0 (UMEP project) |
| **H2GIS / urock_pack.jar** | Java dependencies of the solver | see upstream |

The scripts under `engine/tests/` are our glue code that drives those components. Actual
computation requires installing UMEP/URock yourself.

## Configuration and secrets

All keys, passwords and server addresses are replaced by placeholders:

| Placeholder | Meaning |
|---|---|
| `<REDACTED:LW_AMAP_KEY>` / `<REDACTED:LW_AMAP_SECURITY>` | AMap JS key and security code |
| `<REDACTED:LW_SESSION_SECRET>` | Session-signing secret |
| `CHANGE_ME_LOGIN_PASSWORD` | Legacy single-account fallback (superseded by users.json) |
| `<SERVER_IP>` | Server address |

Inject real values via `install.sh` arguments or `.env` at deployment time.
**Never commit real keys back to the repository.**

> Note: the product UI is in Chinese (it targets a Chinese district authority). Only the
> repository documentation is in English.

## Licence and acknowledgements

### Our code

All code written for this project (`app/`, `deploy/`, the scripts under `engine/tests/`,
`tools/`, and this documentation) is released under the **MIT License** — see [LICENSE](LICENSE).
You may use, modify, redistribute and sell it, provided the copyright and licence notices
are retained.

### Third-party components (not included here)

The wind-field computation relies on **URock**, the urban wind model of UMEP
(Urban Multi-scale Environmental Predictor):

| Item | Details |
|---|---|
| Authors | Jérémy Bernard, Fredrik Lindberg, Sandro Oswald |
| Paper | *URock 2023a: an open-source GIS-based wind model for complex urban settings*, GMD 16, 5703–5727, 2023 — <https://doi.org/10.5194/gmd-16-5703-2023> |
| Source | <https://github.com/UMEP-dev/UMEP-processing> |
| Data / reproducibility package | <https://doi.org/10.5281/zenodo.7681245> |
| Licence | **GNU GPL-3.0** |

URock is open source and may be modified freely, but it is GPL-3 (strong copyleft):

- ✅ free to use, modify and redistribute, including commercially;
- ⚠️ if you distribute a modified URock/UMEP, that distribution must also be GPL-3, with
  complete source and the original notices;
- ⚠️ the MIT licence above covers **our code only**; if you redistribute a bundle that
  includes URock together with this code, the bundle must comply with GPL-3.

## Security

This repository contains no real keys, passwords, internal addresses or user data
(verified file by file). If you spot something that was missed, please open an issue.
