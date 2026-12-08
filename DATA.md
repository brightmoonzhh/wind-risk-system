# Data Notice

This repository ships **code only**. Before the system can run you must supply the
business data yourself and place it at the expected locations.

## 1. Required data

| Data | Suggested path | Purpose | Behaviour when missing |
|---|---|---|---|
| Building footprints (shapefile) | `data/LIWANbuilding/LIWANbuilding.shp` (plus `.shx/.dbf/.prj/.cpg`) | Domain construction, 3D building blocks, height statistics | `/api/domain/prepare` returns **409** with a "data missing" message; the map shows no buildings |
| Tree-failure points (optional, shapefile) | `data/LIWANtree/LIWANtree.shp` | Historical failure-marker layer | Layer silently hidden (console warning only) |
| Domain artefacts (optional) | `work/config/domain.json`, `domain_buildings.fgb`, `domain_hull.fgb`, `buildings_3d.bld.json` | Skips the first 1–2 minute domain build | Rebuilt on demand at first preparation |
| Building tiles (optional, v3.0 WebGL) | `app/web/tiles/` | WebGL building meshes | `?renderer=webgl` falls back to Canvas 2D |

All paths can be overridden with the environment variables `LW_DATA_DIR`, `LW_BUILDINGS`
and `LW_WORK_DIR`.

## 2. Provenance and compliance

Building and vegetation data are typically **surveying / planning datasets**. Make sure you
hold the rights to use and redistribute them before publishing anything derived from them.
This repository provides none of that data and takes no responsibility for its accuracy.

## 3. What works without data

- The web front end, the sign-in page and the administration console (v3.0) all load and work;
- Computation and plotting require building data; without it the "prepare domain" step
  reports the problem explicitly;
- To browse the UI quickly, use `/admin` in v3.0 (account and archive management screens).

## 4. Minimal setup with your own data

```bash
# 1) place the data
mkdir -p data/LIWANbuilding data/LIWANtree
cp /your/path/LIWANbuilding.* data/LIWANbuilding/
cp /your/path/LIWANtree.*     data/LIWANtree/   # optional

# 2) start the service, then build the domain (1-2 minutes the first time)
curl -X POST -H 'Host: localhost' http://127.0.0.1:8080/api/domain/prepare

# 3) open the page, choose wind direction / speed / resolution and start a run
```

If you plan to share results with others, verify the compliance of both the input data and
the derived products first.
