/* =========================================================================
 * Wind field and city rendering
 *
 * Design principles (conclusions converged on after several rounds of trial and error)
 * -------------------------------------
 *  1. **Draw everything on the frontend**. The backend only provides data, not images.
 *     Why: the grid must align exactly with the basemap, and alignment can only be guaranteed
 *     by forward and inverse transforms of the same projection functions.
 *     Subtle differences in projection understanding (viewport corner sampling, padding, coordinate system) cause an overall offset,
 *     and it is extremely hard to debug. Per-cell projection on the frontend is inherently self-consistent.
 *
 *  2. **Rendering does not depend on the basemap**. Built-in Web Mercator projection:
 *     use AMap's projection when AMap is present (strictly consistent with tiles), otherwise the built-in one.
 *     A basemap failure does not affect wind field display.
 *
 *  3. **One square per grid cell**, colored by gust speed level, consistent with the legend.
 *
 * Coordinate systems: results are WGS84, the AMap basemap is GCJ-02, differing by ~622 m at Liwan.
 * The backend provides row/column offset tables, **applied only when the AMap basemap is used**.
 * ========================================================================= */

'use strict';

const Map3D = (function () {

  /* Pan reference point (smearFrame / syncBackBuffer use it to compute pixel shift): study area center, constant */
  const REF_LON = 113.22;
  const REF_LAT = 23.10;

  /* `const GCJ` in gcj.js is a **global lexical variable of a classic script**, not on window;
   * window.GCJ used to be undefined, so exact GCJ never took effect (it fell back to the lookup table,
   * max difference 8.3 m — which is exactly the offset users saw). Use the accessor below everywhere. */
  function getGCJ() {
    try { return (typeof GCJ !== "undefined") ? GCJ : (window.GCJ || null); }
    catch (e) { return window.GCJ || null; }
  }

  /* ======================================================== Mercator projection */
  const TILE = 256;
  const MAX_LAT = 85.0511287798;

  function lonToWorldX(lon, scale) { return (lon + 180) / 360 * scale; }
  function latToWorldY(lat, scale) {
    const s = Math.max(Math.min(MAX_LAT, lat), -MAX_LAT);
    const y = Math.log(Math.tan((90 + s) * Math.PI / 360)) / (Math.PI / 180);
    return (180 - y) / 360 * scale;
  }
  function worldXToLon(x, scale) { return x / scale * 360 - 180; }
  function worldYToLat(y, scale) {
    const n = Math.PI - 2 * Math.PI * y / scale;
    return 180 / Math.PI * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
  }

  /* ======================================================== Viewport */
  function createViewport() {
    return {
      kind: 'mercator',
      amap: null,
      center: [113.22, 23.10],
      zoom: 12.5,
      width: 800,
      height: 600,
      // The following two are used **only in built-in Mercator mode** (no basemap):
      // in AMap mode rotation/pitch are handled by AMap itself and not re-applied here.
      rot: 0,            // azimuth (radians)
      pitchScale: 1,     // ground vertical compression from pitch = cos(pitch)

      setSize(w, h) {
        this.width = Math.max(1, w);
        this.height = Math.max(1, h);
      },
      scale() { return TILE * Math.pow(2, this.zoom); },

      /** 【2026-12-03】Main cost source with a basemap: every vertex needs
       *  `new AMap.LngLat()` + `map.lngLatToContainer()` (tens of thousands per frame).
       *
       *  But under fixed pitch/rotation/zoom, AMap screen coordinates are **linear** in (lon, mercY(lat)),
       *  so 3 sample points per frame suffice to fit an affine and all other vertices go through pure math,
       *  with negligible error locally (within a few km).
       *
       *  Sampling must use the **same** lngLatToContainer, so drag semantics with a basemap match per-point calls
       *  (including AMap returning the "target center") and no new bias is introduced.
       *  `?amapaffine=0` disables it for A/B comparison.
       */
      fitAffine() {
        this._aff = null;
        /* 【2026-12-03】Disabled by default.
         * On-device diagnostics (landmark crosses from Map3D.diag(true)) show: our projection and same-name landmarks on the basemap
         * have a systematic offset that grows toward the east, consistent with a wrong scale rather than a uniform translation.
         * Suspect the 3-point fit scale is affected by AMap Pixel rounding. Reverted to exact per-point projection;
         * use ?amapaffine=1 to enable it for A/B. */
        try {
          if (window.__amapAffine === undefined) {
            window.__amapAffine =
              new URLSearchParams(location.search).get('amapaffine') === '1';
          }
        } catch (e) { /* ignore */ }
        if (window.__amapAffine !== true) return;
        if (!(this.kind === 'amap' && this.amap)) return;
        try {
          const lon0 = this.center[0], lat0 = this.center[1];
          const d = 0.002;
          const M = Math.PI / 180;
          const v0 = Math.log(Math.tan(Math.PI / 4 + lat0 * M / 2));
          const v1 = Math.log(Math.tan(Math.PI / 4 + (lat0 + d) * M / 2));
          const L = window.AMap.LngLat;
          const P0 = this.amap.lngLatToContainer(new L(lon0, lat0));
          const P1 = this.amap.lngLatToContainer(new L(lon0 + d, lat0));
          const P2 = this.amap.lngLatToContainer(new L(lon0, lat0 + d));
          const dv = v1 - v0;
          if (!(dv > 1e-12)) return;
          this._aff = {
            lon0: lon0, v0: v0,
            ax: (P1.x - P0.x) / d, ay: (P1.y - P0.y) / d,
            bx: (P2.x - P0.x) / dv, by: (P2.y - P0.y) / dv,
            x0: P0.x, y0: P0.y,
          };
        } catch (e) { this._aff = null; }
      },

      /** lon/lat → screen pixels */
      project(lon, lat) {
        if (this.kind === 'amap' && this.amap) {
          const a = this._aff;
          if (a) {
            const v = Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360));
            return { x: a.x0 + (lon - a.lon0) * a.ax + (v - a.v0) * a.bx,
                     y: a.y0 + (lon - a.lon0) * a.ay + (v - a.v0) * a.by };
          }
          try {
            const p = this.amap.lngLatToContainer(
              new window.AMap.LngLat(lon, lat));
            return { x: p.x, y: p.y };
          } catch (e) { /* fall back to self-computed */ }
        }
        const s = this.scale();
        let wx = lonToWorldX(lon, s) - lonToWorldX(this.center[0], s);
        let wy = latToWorldY(lat, s) - latToWorldY(this.center[1], s);
        if (this.rot) {
          const c = Math.cos(this.rot), sn = Math.sin(this.rot);
          const rx = wx * c - wy * sn;
          wy = wx * sn + wy * c;
          wx = rx;
        }
        return { x: this.width / 2 + wx, y: this.height / 2 + wy * this.pitchScale };
      },

      /** screen pixels → lon/lat (strictly inverse of project) */
      unproject(px, py) {
        if (this.kind === 'amap' && this.amap) {
          try {
            const ll = this.amap.containerToLngLat(
              new window.AMap.Pixel(px, py));
            return [ll.getLng(), ll.getLat()];
          } catch (e) { /* fall back to self-computed */ }
        }
        const s = this.scale();
        let rx = px - this.width / 2;
        let ry = (py - this.height / 2) / (this.pitchScale || 1);
        if (this.rot) {
          const c = Math.cos(-this.rot), sn = Math.sin(-this.rot);
          const wx = rx * c - ry * sn;
          ry = rx * sn + ry * c;
          rx = wx;
        }
        return [worldXToLon(rx + lonToWorldX(this.center[0], s), s),
                worldYToLat(ry + latToWorldY(this.center[1], s), s)];
      },

      /** View bounds. Uses the same projection forward and inverse, so it is self-consistent. */
      bounds() {
        const nw = this.unproject(0, 0);
        const se = this.unproject(this.width, this.height);
        return { west: nw[0], north: nw[1], east: se[0], south: se[1] };
      },

      metersPerPixel() {
        return 156543.03392 * Math.cos(this.center[1] * Math.PI / 180)
               / Math.pow(2, this.zoom);
      },
    };
  }

  /* ======================================================== State */
  const state = {
    backCanvas: null,
    backCtx: null,
    backRef: null,        // previous frame reference point in screen coords (see smearFrame)
    backZoom: 0,
    backPitch: 0,
    backBearing: 0,
    backValid: false,
    lastFullDraw: 0,      // last full redraw time (used together with smear)
    smearCount: 0,
    viewport: null,
    amap: null,
    hasBasemap: false,
    useAmap3D: false,          // whether to use AMap's built-in 3D buildings
    gridMeta: null,
    buildings: null,
    bldIndex: null,
    legend: [],
    gustFactor: 1.5,
    showBuildings: true,
    showWind: true,
    /* Historical fallen-tree points (added 2026-10-28)
     * Source data `data/LIWANtree/24-26树木倒伏点位pj.shp`: EPSG:4526 (same system as the engine),
     * converted by `app/server/build_trees.py` into the WGS84 `static/trees_points.json`.
     * The basemap is GCJ-02, so before drawing add the offset via `gcjShiftAt` (same as buildings). */
    showTrees: true,
    trees: null,          // [[lon, lat, date, address, species, spec, count, zone, handler, note], …]
    treesScreen: null,    // cached screen coords from the previous frame (for hover picking)
    host: null,
    canvas: null,
    ctx: null,
    apiBase: null,
    loadErrors: [],
    drawnCells: 0,
    drawnBuildings: 0,
    drawnBlocks: 0,
    // throttling: no per-frame full redraw while the map is being interacted with
    rafPending: false,
    lastDraw: 0,
    interactGap: 0,         // dynamic redraw interval during interaction (ms, 16–110, see scheduleDraw)
    interactLoop: 0,        // self-driven rAF loop handle used during interaction (see startInteractLoop)
    pitch: 50,
    bearing: 0,
    windAlpha: 0.60,        // wind layer opacity: basemap and city must show through to look right
    maxRenderDpr: 1.5,      // max render resolution (see the notes in draw())
    renderDpr: 1,
    dynScale: 1,            // adaptive resolution factor (0.6–1, raised/lowered from measured frame cost)
    frameEma: 0,            // exponential moving average of draw cost (ms)
    heightExag: 2.5,        // vertical building exaggeration. At district scale (zoom 12–15)
                            // true scale is only 1–3 px; without exaggeration there is no "3D city"
  };

  /* ======================================================== Data loading */
  /* The login token lives only in memory (see LWAuth in login.js): the native fetch here
   * does not go through app.js api(), so it must add Authorization itself, otherwise 401. */
  const authHeaders = () => (window.LWAuth ? LWAuth.headers() : {});

  async function loadGrid(apiBase, onProgress) {
    onProgress && onProgress('读取风场数据…');
    const r = await fetch(apiBase + '/grid', { headers: authHeaders() });
    if (!r.ok) throw new Error('grid HTTP ' + r.status);
    const buf = await r.arrayBuffer();
    const data = new Float32Array(buf);

    const rm = await fetch(apiBase + '/gridmeta', { headers: authHeaders() });
    if (!rm.ok) throw new Error('gridmeta HTTP ' + rm.status);
    const meta = await rm.json();

    if (data.length !== meta.width * meta.height) {
      throw new Error(`数据长度不符：${data.length} vs ${meta.width * meta.height}`);
    }
    state.gridMeta = meta;
    state.gridData = data;
    state.gustFactor = meta.gust_factor || 1.5;
    state.apiBase = apiBase;
    buildPyramid();
    buildPalette();
    console.info(`[map3d] 风场已加载 ${meta.width}×${meta.height}，`
      + `有效 ${meta.stats.n_cells_valid}，`
      + `遮蔽 ${meta.stats.n_cells_building_masked || 0}`);
    return meta;
  }

  async function loadBuildings(apiBase, onProgress) {
    onProgress && onProgress('读取建筑模型…');
    const r = await fetch(apiBase, { headers: authHeaders() });
    if (!r.ok) throw new Error('buildings HTTP ' + r.status);
    const payload = await r.json();
    state.buildings = payload;
    state.bldIndex = null;
    console.info(`[map3d] 建筑已加载 ${payload.n_exported} 栋`);
    return payload;
  }

  /* ======================================================== Colors */
  function colorForGust(g, levels) {
    let col = (levels && levels.length) ? levels[0].color : '#2c7bb6';
    for (const lv of (levels || [])) if (g >= lv.min_gust) col = lv.color;
    return col;
  }
  function setLegend(levels) { state.legend = levels || []; buildPalette(); }

  /* ---------------------------------------------------- Palette
   *
   * 【Why level colors cannot simply be tiled】
   * Measured with a 10 m/s southerly: 98.7% of cells fall in the lowest level, so the whole wind field is
   * a plain blue "sticker" — no wind speed structure visible, and not good looking either.
   * So a brightness gradient is applied **within a level** (darker at the low end, brighter at the high end):
   *   · hue still represents the level — the risk-level semantics are unchanged;
   *   · strength variation within a level stays visible, which gives the wind field a sense of flow.
   * It is also baked into a 256-entry lookup table: ~10k color lookups per frame go from level lookup + string concat
   * to a single array index, making drawing faster.
   */
  function hexToRgb(hex) {
    const s = String(hex || '#2c7bb6').replace('#', '');
    return [parseInt(s.slice(0, 2), 16) || 0,
            parseInt(s.slice(2, 4), 16) || 0,
            parseInt(s.slice(4, 6), 16) || 0];
  }

  function buildPalette() {
    const levels = (state.legend && state.legend.length)
      ? state.legend.slice().sort((a, b) => a.min_gust - b.min_gust) : null;
    if (!levels) return;

    const data = state.gridData;
    let mx = 0;
    if (data) {
      for (let i = 0; i < data.length; i++) {
        const v = data[i];
        if (Number.isFinite(v) && v > mx) mx = v;
      }
    }
    mx = Math.max(0.5, mx * state.gustFactor);

    const strs = new Array(256);
    const dark = [10, 20, 34];
    for (let k = 0; k < 256; k++) {
      const g = mx * k / 255;
      let li = 0;
      for (let i = 0; i < levels.length; i++) if (g >= levels[i].min_gust) li = i;
      const lo = levels[li].min_gust;
      const hi = (li + 1 < levels.length)
        ? levels[li + 1].min_gust : Math.max(lo + 1, mx);
      const t = Math.max(0, Math.min(1, (g - lo) / Math.max(1e-6, hi - lo)));
      const c = hexToRgb(levels[li].color);
      const fd = 0.70 * (1 - t);          // low end of level → darken (spreads out wind structure)
      const fw = 0.36 * t;                // high end of level → brighten
      let r = c[0] * (1 - fd) + dark[0] * fd;
      let gg = c[1] * (1 - fd) + dark[1] * fd;
      let b = c[2] * (1 - fd) + dark[2] * fd;
      r = r * (1 - fw) + 255 * fw;
      gg = gg * (1 - fw) + 255 * fw;
      b = b * (1 - fw) + 255 * fw;
      strs[k] = 'rgb(' + Math.round(r) + ',' + Math.round(gg) + ','
              + Math.round(b) + ')';
    }
    state.palette = { max: mx, strs };
  }

  /** gust value → palette index (same mapping as rampColor) */
  function rampIndex(g) {
    const p = state.palette;
    if (!p) return 0;
    let k = Math.round(g / p.max * 255);
    if (!(k >= 0)) k = 0;
    if (k > 255) k = 255;
    return k;
  }
  function rampColorAt(k) {
    const p = state.palette;
    return (p && p.strs[k]) || '#2c7bb6';
  }

  /** Buffer wind rects into color buckets (see drawCells). Buffers are reused and grow on demand. */
  function windRect(k, x, y, w, h) {
    const buckets = state.windBuckets || (state.windBuckets = new Map());
    let b = buckets.get(k);
    if (!b) { b = { n: 0, a: new Float32Array(2048) }; buckets.set(k, b); }
    if (b.n * 4 + 4 > b.a.length) {
      if (b.a.length >= 131072) return;      // cap: dropped in extreme cases
      const bigger = new Float32Array(b.a.length * 2);
      bigger.set(b.a);
      b.a = bigger;
    }
    const o = b.n * 4;
    b.a[o] = x; b.a[o + 1] = y; b.a[o + 2] = w; b.a[o + 3] = h;
    b.n++;
  }

  /* 【Coordinate system conclusion · 2026-09-21, measured quantitatively against OSM ground truth】
   *
   * Facts:
   *  ① This project data (building loads, URock wind grid) is **WGS84**.
   *     Method: scanned the match rate of building centroids against OSM (true WGS84) buildings; of 289 candidate
   *     shifts the best is at (0,0) with 39.8% match rate; subtracting the offset assuming the data was GCJ
   *     leaves only 10.5%. → the data is WGS84, no doubt.
   *  ② The AMap basemap is **GCJ-02**, differing from WGS84 by ~540 m at Liwan (east +0.00541°,
   *     south −0.00265°).
   *  ③ Buildings and the wind grid share a datum (their bounding boxes differ by only 0.0002°≈20 m, exactly the 100 m padding).
   *
   * Implication: **whenever the AMap basemap is used, both wind field and buildings must be converted WGS84→GCJ**,
   * and only then do all three coincide. Historically only the wind field was converted and buildings were not — exactly
   * the root cause of "buildings, wind field and basemap all offset from each other". Conversely, in no-basemap mode
   * (built-in Mercator, WGS84) nothing should be converted.
   */
  const enableGcjOffset = true;
  function useGcj() { return enableGcjOffset && state.hasBasemap; }

  /* ★ Pitch cap (degrees). **Single source of truth**, do not hardcode another number elsewhere.
   *
   * Why 62 instead of the previous 70 (user feedback 2026-09-28: "what has this turned into"):
   * above 62° pitch the ground is vertically compressed to the limit on screen; vertical building edges can then only be drawn
   * as long thin triangles pointing straight at the horizon, and at that angle the basemap has no credible texture content
   * to reference either — the whole screen looks like "a giant plane across the viewport", like broken rendering.
   * **This is not a rendering bug but a geometric consequence**: measured at 69° with height shift fully disabled
   * (falling back to the old purely vertical algorithm), the bars are identical ⇒ unrelated to height shift.
   * 62° is still a strong 3D view while the image stays readable.
   */
  const PITCH_MAX_DEG = 62;
  function clampPitch(v) {
    return Math.max(0, Math.min(PITCH_MAX_DEG, v));
  }

  /** Lon/lat span per cell (**computed per axis**).
   *
   *  ⚠️ This used to be a high-impact bug: the old code used
   *     cellDeg = cell_size_m / 111320 for both lat and lon.
   *     1° of latitude ≈ 111320 m is right, but 1° of longitude ≈ 111320·cos(lat),
   *     which is only ~102400 m at Liwan (23.1°N). So each cell was 8% short in longitude,
   *     accumulating to **735 m** at the east edge of the domain — exactly "the wind field does not match the buildings,
   *     and the error grows eastward". Fix: divide the backend-provided bounds by the cell count directly,
   *     which is authoritative (the actual raster cell size may not be exactly 15 m).
   */
  function cellSpacing(meta) {
    return {
      lon: (meta.east - meta.west) / meta.width,
      lat: (meta.north - meta.south) / meta.height,
    };
  }

  /* ---------------------------------------------------- Grid ↔ lon/lat mapping
   *
   * ⚠️ 2026-10-28: **stop using axis-aligned layouts like `lon = west + i·sp.lon`**.
   * The result grid is axis-aligned in EPSG:4526 (3° Gauss-Krüger), while Liwan is about 0.83° away from
   * the 114° central meridian, so **meridian convergence** γ ≈ 0.83°×sin(23.1°) ≈ **0.33°**:
   * projection north and geographic north differ by 0.33°, offsetting the ends of a 10 km wide grid by ~57 m.
   * The old code transformed only 2 corners for min/max (and mixed different corners), so the frontend shifted
   * the whole wind field by tens of meters and lost the 0.33° rotation — what users saw as "the wind field must move up/right and rotate clockwise
   * a bit to align with the buildings" was exactly this.
   *
   * Now the backend sends WGS84 coordinates of 4 corners, and **bilinear** interpolation is used here
   * (after GK grid → lon/lat the mapping is first-order affine, so bilinear is exact for it).
   */
  const _llTmp = [0, 0];

  /* ================= Fallback switch: ?frame=legacy|corners =================
   * legacy (**default**): algorithm before §11.12 — origin transforms only 2 corners (mixed corners),
   *   axis-aligned cells + per-column/row GCJ offset tables. User reported "the new version is worse", so fall back to this first.
   * corners: the new algorithm of §11.12/§11.13 — 4 corners/65×65 control points + one GCJ field shared by all three layers.
   */
  const FRAME_MODE = (() => {
    try {
      return new URLSearchParams(location.search).get("frame") || "corners";
    } catch (e) { return "legacy"; }
  })();

  /** Axis-aligned cell layout for legacy mode (uses the meta.legacy origin so it matches the old version pixel for pixel) */
  function legacyLL(meta, i, j) {
    const L = meta.legacy || meta;
    const sp = {
      lon: (L.east - L.west) / meta.width,
      lat: (L.north - L.south) / meta.height,
    };
    return [L.west + i * sp.lon, L.north - j * sp.lat];
  }
  /** Piecewise bilinear (5×5 control points): maps (i,j) exactly to lon/lat.
   *  Single-block bilinear over 4 corners still leaves ~4 m residual across a 13 km span; piecewise brings it below 1 m. */
  function makeCtrlMapper(meta) {
    // ★ Prefer backend-computed GCJ control points: (i,j) → GCJ lon/lat directly, zero bias
    // §11.12 version: geometry uses WGS84 control points (ctrl), GCJ still uses per-column/row tables
    const src = meta.ctrl;
    const N = src.n, P = src.lonlat;
    const w = meta.width, h = meta.height;
    return {
      ll(i, j, out) {
        let u = (i / w) * (N - 1), v = (j / h) * (N - 1);
        if (u < 0) u = 0; else if (u > N - 1) u = N - 1;
        if (v < 0) v = 0; else if (v > N - 1) v = N - 1;
        const i0 = Math.min(N - 2, Math.floor(u)), j0 = Math.min(N - 2, Math.floor(v));
        const fu = u - i0, fv = v - j0;
        const p00 = P[j0 * N + i0], p10 = P[j0 * N + i0 + 1];
        const p01 = P[(j0 + 1) * N + i0], p11 = P[(j0 + 1) * N + i0 + 1];
        const ax = p00[0] + (p10[0] - p00[0]) * fu;
        const ay = p00[1] + (p10[1] - p00[1]) * fu;
        const bx = p01[0] + (p11[0] - p01[0]) * fu;
        const by = p01[1] + (p11[1] - p01[1]) * fu;
        out[0] = ax + (bx - ax) * fv;
        out[1] = ay + (by - ay) * fv;
        return out;
      },
      ij(lon, lat, out) {
        let u = (lon - P[0][0]) / ((P[N - 1][0] - P[0][0]) || 1e-9) * (N - 1);
        let v = (lat - P[0][1]) / ((P[(N - 1) * N][1] - P[0][1]) || 1e-9) * (N - 1);
        for (let k = 0; k < 3; k++) {
          this.ll(u / (N - 1) * w, v / (N - 1) * h, _llTmp);
          const ex = lon - _llTmp[0], ey = lat - _llTmp[1];
          const dLonu = (P[N - 1][0] - P[0][0]) / (N - 1);
          const dLatu = (P[N - 1][1] - P[0][1]) / (N - 1);
          const dLonv = (P[(N - 1) * N][0] - P[0][0]) / (N - 1);
          const dLatv = (P[(N - 1) * N][1] - P[0][1]) / (N - 1);
          const det = dLonu * dLatv - dLonv * dLatu;
          if (Math.abs(det) < 1e-22) break;
          u += (ex * dLatv - ey * dLonv) / det;
          v += (dLonu * ey - dLatu * ex) / det;
        }
        out[0] = u / (N - 1) * w;
        out[1] = v / (N - 1) * h;
        return out;
      },
    };
  }
  /* All three layers share **one GCJ field** (settled 2026-10-28)
   *
   * Requirement: buildings / tree points / wind grid must have **zero bias** between them; and as close to zero as possible against the AMap basemap.
   * Approach: the backend provides **exact GCJ coordinates** of 65×65 control points; the frontend defines one single field:
   *        GCJ(lon,lat) = bilinear(ctrl_gcj, (i,j) recovered from WGS84)
   * All three layers use only this function ⇒ zero between them by construction (apart from float rounding);
   * difference from real GCJ = interpolation residual of the 65×65 piecewise bilinear (millimeter level in measurements).
   */
  function makeGcjField(meta) {
    const c = meta && meta.ctrl_gcj;
    if (!c || !(c.n > 1)) return null;
    const N = c.n, P = c.lonlat;
    const w = meta.width, h = meta.height;
    const geom = makeGridMapper(meta);          // WGS84 geometry mapping (0.00 m precision)
    const ij = [0, 0];
    function at(i, j, out) {
      let u = (i / w) * (N - 1), v = (j / h) * (N - 1);
      if (u < 0) u = 0; else if (u > N - 1) u = N - 1;
      if (v < 0) v = 0; else if (v > N - 1) v = N - 1;
      const i0 = Math.min(N - 2, Math.floor(u)), j0 = Math.min(N - 2, Math.floor(v));
      const fu = u - i0, fv = v - j0;
      const p00 = P[j0 * N + i0], p10 = P[j0 * N + i0 + 1];
      const p01 = P[(j0 + 1) * N + i0], p11 = P[(j0 + 1) * N + i0 + 1];
      const ax = p00[0] + (p10[0] - p00[0]) * fu;
      const ay = p00[1] + (p10[1] - p00[1]) * fu;
      const bx = p01[0] + (p11[0] - p01[0]) * fu;
      const by = p01[1] + (p11[1] - p01[1]) * fu;
      out[0] = ax + (bx - ax) * fv;
      out[1] = ay + (by - ay) * fv;
      return out;
    }
    return {
      at,
      /** WGS84 → GCJ (used by building vertices / tree points; same field as wind grid nodes) */
      ll(lon, lat, out) {
        geom.ij(lon, lat, ij);
        return at(ij[0], ij[1], out);
      },
    };
  }

  function makeGridMapper(meta) {
    if (meta && meta.ctrl && meta.ctrl.n > 1) return makeCtrlMapper(meta);
    const sp = cellSpacing(meta);
    const c = meta && meta.corners;
    if (!c || !c.nw || !c.ne || !c.se || !c.sw) {
      return {                       // old data (no corners): fall back to axis-aligned approximation
        ll(i, j, out) {
          out[0] = meta.west + i * sp.lon;
          out[1] = meta.north - j * sp.lat;
          return out;
        },
        ij(lon, lat, out) {
          out[0] = (lon - meta.west) / sp.lon;
          out[1] = (meta.north - lat) / sp.lat;
          return out;
        },
      };
    }
    const w = meta.width, h = meta.height;
    const nw = c.nw, ne = c.ne, se = c.se, sw = c.sw;
    const duLon = ((ne[0] - nw[0]) + (se[0] - sw[0])) / (2 * w);
    const duLat = ((ne[1] - nw[1]) + (se[1] - sw[1])) / (2 * w);
    const dvLon = ((sw[0] - nw[0]) + (se[0] - ne[0])) / (2 * h);
    const dvLat = ((sw[1] - nw[1]) + (se[1] - ne[1])) / (2 * h);
    const det = duLon * dvLat - dvLon * duLat;
    return {
      ll(i, j, out) {
        const u = i / w, v = j / h;
        const ax = nw[0] + (ne[0] - nw[0]) * u;
        const ay = nw[1] + (ne[1] - nw[1]) * u;
        const bx = sw[0] + (se[0] - sw[0]) * u;
        const by = sw[1] + (se[1] - sw[1]) * u;
        out[0] = ax + (bx - ax) * v;
        out[1] = ay + (by - ay) * v;
        return out;
      },
      ij(lon, lat, out) {
        let u = 0, v = 0;
        if (Math.abs(det) > 1e-20) {
          u = ((lon - nw[0]) * dvLat - (lat - nw[1]) * dvLon) / det;
          v = ((lat - nw[1]) * duLon - (lon - nw[0]) * duLat) / det;
        }
        for (let k = 0; k < 2; k++) {
          this.ll(u, v, _llTmp);
          const ex = lon - _llTmp[0], ey = lat - _llTmp[1];
          u += (ex * dvLat - ey * dvLon) / (det || 1e-20);
          v += (duLon * ey - duLat * ex) / (det || 1e-20);
        }
        out[0] = u;
        out[1] = v;
        return out;
      },
    };
  }

  /** GCJ offset at a point (from the backend row/column tables, bilinear interpolation).
   *  Measured offset gradient across the domain is only ~16 m, so the separable approximation is enough (within half a cell). */
  function gcjShiftAt(lon, lat, meta) {
    const dl = meta && meta.gcj_dlon, dt = meta && meta.gcj_dlat;
    if (!dl || !dt) return null;
    const sp = cellSpacing(meta);
    const fx = (lon - meta.west) / sp.lon - 0.5;
    const fy = (meta.north - lat) / sp.lat - 0.5;
    const i0 = Math.max(0, Math.min(dl.length - 1, Math.floor(fx)));
    const j0 = Math.max(0, Math.min(dt.length - 1, Math.floor(fy)));
    const i1 = Math.min(dl.length - 1, i0 + 1);
    const j1 = Math.min(dt.length - 1, j0 + 1);
    const tx = Math.max(0, Math.min(1, fx - i0));
    const ty = Math.max(0, Math.min(1, fy - j0));
    const a = dl[i0] + (dl[i1] - dl[i0]) * tx;
    const b = dt[j0] + (dt[j1] - dt[j0]) * ty;
    return [a, b];
  }

  /* ======================================================== Canvas */
  function ensureCanvas() {
    if (state.canvas || !state.host) return;
    const cv = document.createElement('canvas');
    cv.id = 'render-canvas';
    cv.style.cssText =
      'position:absolute;left:0;top:0;width:100%;height:100%;'
      + 'z-index:40;pointer-events:none;';
    state.host.appendChild(cv);
    state.canvas = cv;
    state.ctx = cv.getContext('2d');
    console.info('[map3d] 渲染画布已创建');
  }

  /* ---------------------------------------------------- Draw throttling
   *
   * Measured (2026-10-28, real mouse drag for 2 s, headless Chromium):
   *   the previous `MIN_DRAW_INTERVAL_INTERACT = 110` ⇒ **only 17 redraws in 2 s (≈8 fps)**,
   *   while the AMap basemap runs at 60 fps — this is the "buildings lag half a beat behind the map" users saw:
   *   the map moves while buildings jump only once every 110 ms.
   *   Meanwhile a single frame costs only 8~27 ms (bldPrepMs dominates), easily supporting 30 fps.
   *
   * New strategy: baseline **33 ms (≈30 fps)** during interaction, **adaptively backing off** by measured frame cost
   * (`state.interactGap` ∈ [33, 110]):
   *   · last frame > 20 ms → interval +8 ms (dense high-rise areas drop to ~15 fps automatically, do not saturate the main thread)
   *   · last frame < 12 ms → interval −4 ms (back to 30 fps)
   * After release, back to full quality + MIN_DRAW_INTERVAL.
   */
  const MIN_DRAW_INTERVAL = 40;
  const MIN_DRAW_INTERVAL_INTERACT = 16;    // ≈60 fps cap: buildings follow the drag as closely as possible (auto back-off when costly)
  const MIN_DRAW_INTERVAL_NONE = 33;        // without a basemap interaction **must not** slow down:
                                            // the canvas is the whole view, slowing down = laggy dragging
  const INTERACT_GAP_MIN = 16;
  const INTERACT_GAP_MAX = 110;

  function scheduleDraw() {
    if (state.rafPending) return;
    state.rafPending = true;
    requestAnimationFrame(() => {
      state.rafPending = false;
      const now = performance.now();
      const minGap = state.interacting
        ? (state.hasBasemap
           ? Math.max(MIN_DRAW_INTERVAL_INTERACT, state.interactGap || 0)
           : MIN_DRAW_INTERVAL_NONE)
        : MIN_DRAW_INTERVAL;
      if (now - state.lastDraw < minGap) {
        // too soon since the last draw, defer by one frame
        setTimeout(scheduleDraw, minGap - (now - state.lastDraw));
        return;
      }
      state.lastDraw = now;
      draw();
    });
  }

  /* ---------------------------------------------------- Self-driven interaction redraw loop
   *
   * Why not rely on events/callbacks: measured on a real device, when mounted on AMap.CustomLayer during a drag
   * AMap only pans its own layer canvas and **does not call render()**, so buildings and wind field freeze completely
   * and catch up with one frame on release — exactly "buildings do not move, then snap on release".
   * So a self-driven rAF loop is used here: as long as `state.interacting` is true, redraw at 16~110 ms
   * intervals, **regardless of whether AMap calls back**.
   */
  function startInteractLoop() {
    state.interactGap = 0;   // each new drag starts redrawing at the most aggressive setting (16 ms)
    if (state.interactLoop) return;
    const tick = () => {
      if (!state.interacting) { state.interactLoop = 0; return; }
      state.interactLoop = requestAnimationFrame(tick);

      // ① Read back the view once per frame (follows the basemap even without AMap events)
      if (state.amap) {
        try {
          const c = state.amap.getCenter();
          state.viewport.center = [c.getLng(), c.getLat()];
          state.viewport.zoom = state.amap.getZoom();
          if (state.amap.getPitch && !state.drivingView) state.pitch = state.amap.getPitch();
          if (state.amap.getRotation && !state.drivingView) state.bearing = state.amap.getRotation();
        } catch (e) { /* ignore */ }
      }

      // ② **First shift the whole previous frame by the camera delta** (smear) every frame, so buildings/wind
      //    move **in the same frame** as the basemap; full redraw runs separately at a 50~100 ms pace.
      //    This step costs one drawImage (≈0.5 ms), an order of magnitude cheaper than a full redraw (7~46 ms),
      //    so even on slow machines buildings never fall behind the basemap.
      smearFrame();

      // ③ Full redraw: fills in street-level detail and newly exposed edges; its pace adapts to measured cost.
      //    ⚠️ The floor must stay 16 ms (≈60 fps), do not raise it to 50 ms again:
      //    measured dense areas need only 15 ms per frame; raising it to 50 ms gives drag frame rate away to 20 fps.
      const now = performance.now();
      const fullGap = Math.max(MIN_DRAW_INTERVAL_INTERACT, state.interactGap || 0);
      if (now - state.lastFullDraw < fullGap) return;
      state.lastFullDraw = now;
      state.lastDraw = now;
      try { draw(); } catch (e) { /* a single frame error must not break the loop */ }
    };
    state.interactLoop = requestAnimationFrame(tick);
  }

  /* ---------------------------------------------------- Shift the previous frame (smear)
   *
   * Background: buildings/wind field are drawn on our own canvas, the AMap basemap on its own canvas.
   * Even with identical cameras, **a full redraw takes 7~46 ms**, so during fast drags that frame is spent redrawing
   * and at composite time the basemap is already at the new position while our canvas is still at the old one — visually
   * "the basemap moves first, buildings follow later".
   *
   * Approach: keep a **back buffer** of the previous frame. Each frame does one
   * "copy the back buffer to the main canvas shifted by the camera pixel delta" (drawImage, ≈1 ms),
   * so the main canvas **moves every frame**; real vector redraw drops to once per 60 ms.
   * No smear on zoom/pitch/rotation changes (the translation approximation no longer holds), a full redraw is done instead.
   */
  function smearFrame() {
    /* ⚠️ 2026-10-28: **disabled**.
     * The previous version shifted the previous frame every frame to remove basemap/building phase lag; measured side effects were worse:
     *   · shifts rounded to whole pixels ⇒ the whole city buildings **jitter** during drags (1 px back and forth per frame);
     *   · whole-image translation while perspective shifts differ with depth ⇒ **shear distortion**;
     *   · panning only moves old pixels, so newly exposed edges show old content ⇒ facades tear/occlude each other,
     *     looking like "some faces disappear".
     * The real fix is to make per-frame projection **analytically exact** (homography + analytic height shift, see
     * buildProjectFrame / buildHeightShiftFrame), so every frame is geometrically correct
     * and there is no need to "pad with the previous frame". So this returns immediately.
     */
    if (!state.enableSmear) return;
    const vp = state.viewport;
    const cv = state.canvas;
    const back = state.backCanvas;
    if (!vp || !cv || !back || !state.backValid) return;
    if (Math.abs((state.backZoom || 0) - vp.zoom) > 1e-6) return;   // zoom change → no approximation
    const ref = state.backRef;                                     // previous frame reference point in screen coords
    if (!ref) return;
    const p = vp.project(REF_LON, REF_LAT);
    const dx = p.x - ref.x, dy = p.y - ref.y;
    if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) return;          // nothing moved, do nothing
    const dpr = state.renderDpr || 1;
    const ctx = state.ctx;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, cv.width, cv.height);
    ctx.drawImage(back, 0, 0, back.width, back.height,
                  Math.round(dx * dpr), Math.round(dy * dpr),
                  back.width, back.height);
    state.smearCount = (state.smearCount || 0) + 1;
    state.lastDraw = Math.max(state.lastDraw, performance.now() - 1);
  }

  /* ---------------------------------------------------- Historical fallen-tree points
   *
   * Data source: `data/LIWANtree/24-26树木倒伏点位pj.shp` (225 points)
   *   · source CRS **EPSG:4526** (CGCS2000 / 3-degree GK zone 38, with zone code 38),
   *     **the same** as the engine domain and grid, so it can feed the model directly;
   *   · the web basemap is AMap (GCJ-02), so: shp →(build_trees.py)→ WGS84 JSON,
   *     then add the GCJ offset via `gcjShiftAt()` when drawing (same treatment as buildings).
   * Drawing: small dots, **red fill with black outline** (unified with the map workbench on 2026-11-18; used to be white halo + dark red ring);
   *   225 points go through `vp.project()` directly (~0.2 ms), no need for the sparse projection used by buildings.
   */
  const TREE_COLOR = '#ee4b2b';
  const TREE_R = 2.6;

  async function loadTrees(url) {
    try {
      const r = await fetch(url, { cache: 'no-cache' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const d = await r.json();
      state.trees = d.points || [];
      state.treesMeta = { count: d.count, crs_src: d.crs_src, bounds: d.bounds };
      console.info('[map3d] 树木倒伏点位已加载', state.trees.length,
                   '源 CRS', d.crs_src);
      return state.trees.length;
    } catch (e) {
      console.warn('[map3d] 树木点位加载失败：', e.message);
      state.trees = [];
      return 0;
    }
  }

  function treesShift(lon, lat) {
    /* **The same GCJ field** (makeGcjField) as buildings and wind nodes → zero bias between them */
    const field = null;      // §11.12: tree points likewise use the table
    if (field) {
      const tmp = [0, 0];
      field.ll(lon, lat, tmp);
      return [tmp[0], tmp[1]];
    }
    const G = getGCJ();
    if (G && G.wgs84ToGcj02) {
      const g = G.wgs84ToGcj02(lon, lat);
      return [g[0], g[1]];
    }
    if (!useGcj() || !state.gridMeta) return [lon, lat];
    const sh = gcjShiftAt(lon, lat, state.gridMeta);
    return [lon + sh[0], lat + sh[1]];
  }
  function drawTrees(ctx, vp, rect) {
    const pts = state.trees;
    if (!pts || !pts.length) return 0;
    const scr = state.treesScreen || (state.treesScreen = []);
    let n = 0;
    ctx.save();
    // 2026-11-18 user asked for consistency with the map workbench: **red fill + black outline**,
    // removing the old white halo — both places must look the same.
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      let w = p._g;                       // exact GCJ is computed once, then cached
      if (!w) { w = p._g = treesShift(p[0], p[1]); }
      const q = vp.project(w[0], w[1]);
      if (!(q.x > -20 && q.x < rect.width + 20
            && q.y > -20 && q.y < rect.height + 20)) { continue; }
      scr[n] = { x: q.x, y: q.y, i };
      n++;
      ctx.moveTo(q.x + TREE_R, q.y);
      ctx.arc(q.x, q.y, TREE_R, 0, Math.PI * 2);
    }
    ctx.fillStyle = TREE_COLOR;
    ctx.fill();
    ctx.lineWidth = 1.2;
    ctx.strokeStyle = '#000000';
    ctx.stroke();
    ctx.restore();
    scr.length = n;
    return n;
  }

  /** Hover picking: return the nearest fallen point (within 9 px on screen). */
  function pickTree(px, py) {
    const scr = state.treesScreen;
    if (!scr || !scr.length) return null;
    let best = null, bestD = 9 * 9;
    for (let k = 0; k < scr.length; k++) {
      const s = scr[k];
      const d = (s.x - px) * (s.x - px) + (s.y - py) * (s.y - py);
      if (d < bestD) { bestD = d; best = s; }
    }
    if (!best) return null;
    const p = state.trees[best.i];
    return {
      lon: p[0], lat: p[1], date: p[2], addr: p[3], species: p[4],
      spec: p[5], n: p[6], zone: p[7], handler: p[8], note: p[9],
      x: best.x, y: best.y,
    };
  }

  /* Debug overlay (?diag=1): check whether "what we draw" aligns with "the AMap basemap".
   * · red polyline = wind data extent (model bbox) — should sit exactly on that area's boundary on the basemap
   * · cyan grid = one line per 1 km (computed by our project) — should be parallel and evenly spaced with basemap streets/parcels
   * · yellow cross = screen center
   * If the red line shifts as a whole with pitch it is a projection problem; if it fits but buildings look floaty, it is a height/shading problem.
   */
  function drawDiag(ctx, vp, rect) {
    const meta = state.gridMeta;
    ctx.save();
    if (meta) {
      const N = 60;
      ctx.beginPath();
      let started = false;
      const push = (lon, lat) => {
        const p = vp.project(lon, lat);
        if (!started) { ctx.moveTo(p.x, p.y); started = true; } else ctx.lineTo(p.x, p.y);
      };
      for (let i = 0; i <= N; i++) push(meta.west + (meta.east - meta.west) * i / N, meta.north);
      for (let i = 0; i <= N; i++) push(meta.east, meta.north + (meta.south - meta.north) * i / N);
      for (let i = N; i >= 0; i--) push(meta.west + (meta.east - meta.west) * i / N, meta.south);
      for (let i = N; i >= 0; i--) push(meta.west, meta.south + (meta.north - meta.south) * i / N);
      ctx.closePath();
      ctx.strokeStyle = 'rgba(255,60,60,0.95)';
      ctx.lineWidth = 2;
      ctx.stroke();
    }
    // 1 km grid (origin at viewport center)
    const km = 1000;
    const lat0 = vp.center[1];
    const dLat = km / 110540;
    const dLon = km / (111320 * Math.cos(lat0 * Math.PI / 180));
    ctx.strokeStyle = 'rgba(0,220,220,0.55)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let k = -12; k <= 12; k++) {
      const lon = vp.center[0] + k * dLon;
      const a = vp.project(lon, vp.center[1] - 12 * dLat);
      const b = vp.project(lon, vp.center[1] + 12 * dLat);
      ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y);
      const lat = vp.center[1] + k * dLat;
      const c = vp.project(vp.center[0] - 12 * dLon, lat);
      const d = vp.project(vp.center[0] + 12 * dLon, lat);
      ctx.moveTo(c.x, c.y); ctx.lineTo(d.x, d.y);
    }
    ctx.stroke();
    // screen center cross
    ctx.strokeStyle = 'rgba(255,220,0,0.95)';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(rect.width / 2 - 18, rect.height / 2);
    ctx.lineTo(rect.width / 2 + 18, rect.height / 2);
    ctx.moveTo(rect.width / 2, rect.height / 2 - 18);
    ctx.lineTo(rect.width / 2, rect.height / 2 + 18);
    ctx.stroke();
    // Known landmark calibration points: with a correct projection these crosses should cover same-name landmarks on the basemap
    const LM = [
      ['广州站', 113.26440, 23.12910],
      ['广州塔', 113.32450, 23.10640],
      ['沙面', 113.24500, 23.10500],
      ['白云山', 113.30000, 23.18000],
    ];
    ctx.lineWidth = 2;
    ctx.font = '12px sans-serif';
    for (const [name, lon, lat] of LM) {
      const p = vp.project(lon, lat);
      ctx.strokeStyle = 'rgba(255,0,255,0.95)';
      ctx.beginPath();
      ctx.moveTo(p.x - 9, p.y); ctx.lineTo(p.x + 9, p.y);
      ctx.moveTo(p.x, p.y - 9); ctx.lineTo(p.x, p.y + 9);
      ctx.stroke();
      ctx.fillStyle = 'rgba(255,0,255,0.95)';
      ctx.fillText(name + ' ' + Math.round(p.x) + ',' + Math.round(p.y), p.x + 11, p.y - 6);
    }
    ctx.restore();
  }

  function draw() {
    const vp = state.viewport;
    const host = state.host;
    if (!vp || !host) return;
    ensureCanvas();
    if (!state.ctx) return;

    const rect = host.getBoundingClientRect();
    vp.setSize(rect.width, rect.height);

    // With a basemap, sample AMap lngLatToContainer only 3 times per frame and fit an affine for all vertices
    // (calling it per vertex is the main cause of low frame rate with a basemap, see fitAffine)
    if (vp.fitAffine) vp.fitAffine();

    const cv = state.canvas;
    const ctx = state.ctx;
    // ★ Render resolution = cap × adaptive factor.
    //   Cap: 1.5× when idle, 1.0× while interacting (see below).
    //   Adaptive factor dynScale ∈ [0.6, 1]: raised/lowered from the previous frame actual draw cost.
    //   The goal is simple — **better slightly blurry than dropping frames**: on low-end machines it drops to 0.6×
    //   and climbs back to full scale when there is headroom. Measured redraw cost varies sharply with the view
    //   (district 7 ms, block 28 ms, dense high-rise even higher), so a fixed scale always loses somewhere.
    // 【2026-12-01】interaction render scale 1.0 → 0.85:
    //   on machines without a GPU canvas fill is the main cost; measured frame rate is nearly inverse to pixel count
    //   (1920×1080 drag 42 fps / 1366×768 50 fps / 1280×720 56 fps).
    //   Dropping to 0.85 while interacting saves ~28% of pixels; on release it redraws at full resolution at once,
    //   and the slight softness during drags is barely noticeable. Set it back to 1.0 to restore the old behavior.
    const INTERACT_RENDER_SCALE = window.__dbgRenderScale || 0.85;
    const targetDpr = (state.interacting ? INTERACT_RENDER_SCALE
                                        : state.maxRenderDpr) * state.dynScale;
    const dpr = Math.min(window.devicePixelRatio || 1, targetDpr);
    state.renderDpr = dpr;
    const wantW = Math.round(rect.width * dpr);
    const wantH = Math.round(rect.height * dpr);
    if (cv.width !== wantW || cv.height !== wantH) {
      cv.width = wantW;
      cv.height = wantH;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);

    // Pick the LOD tier for the current zoom and record it in info()/the badge for inspection
    state.lod = lodForZoom(vp.zoom);

    // Order matters: draw the ground-hugging wind field first, building volumes after — buildings naturally cover the wind field behind them.
    // Also record per-stage timing: it is the only basis when tuning performance (measurements show the building layer dominates).
    //
    // 【2026-12-03】The three layers are delegated to the render backend (renderer.js): the canvas2d backend is the old
    //   drawCells → drawBuildings → drawTrees (same order, same functions); the WebGL backend (P2)
    //   will swap in texture/mesh batches with the interface unchanged.
    const t0 = performance.now();
    let layers = null;
    if (state.backend) {
      layers = state.backend.frame(ctx, vp, rect, state);
      state.drawnCells = layers.cells;
      state.drawnBuildings = layers.buildings;
      state.drawnTrees = layers.trees;
    } else {
      // fallback: without Renderer (stale page cache) draw the old way
      state.drawnCells = state.showWind ? drawCells(ctx, vp, rect) : 0;
      state.drawnBuildings = state.showBuildings ? drawBuildings(ctx, vp, rect) : 0;
      state.drawnTrees = state.showTrees ? drawTrees(ctx, vp, rect) : 0;
    }
    const t1 = performance.now();
    const t2 = t1;
    const t2b = t1;
    const t3 = performance.now();
    state.perf = { windMs: layers ? Math.round(layers.ms.wind) : Math.round(t3 - t0),
                   bldMs: layers ? Math.round(layers.ms.bld) : 0,
                   treeMs: layers ? Math.round(layers.ms.tree) : 0,
                   bldPrepMs: state.bldPrepMs, bldDrawMs: state.bldDrawMs,
                   dpr: Math.round(state.renderDpr * 100) / 100,
                   scale: Math.round(state.dynScale * 100) / 100,
                   backend: state.backendName || 'canvas2d',
                   frameMs: Math.round(t3 - t0) };
    state.drawCount = (state.drawCount || 0) + 1;

    // Adaptive resolution: track "how many ms this frame took" with an EMA and adjust the next frame scale.
    // Downscale threshold 20 ms (leaves headroom for AMap's own rendering + dual-canvas compositing, keeping total ≥30 fps);
    // Upscale threshold 12 ms (clear headroom, so sharpness can be added back gradually).
    // Small step up (0.05), larger step down (0.1), to avoid oscillating around the threshold.
    const cost = t3 - t0;
    state.frameEma = state.frameEma ? state.frameEma * 0.6 + cost * 0.4 : cost;
    // Adaptive redraw interval during interaction: back off when costly, speed up when cheap.
    //
    // 【2026-12-03 on-device feedback fix】with a basemap the cap drops from 110 ms to **33 ms (≈30 fps)**.
    //   Reason: the basemap moves at 60 fps on its own; if our overlay backs off to 110 ms (≈9 fps)
    //   the two visibly desync — exactly "the city model floats, does not follow, and snaps back on release".
    //   Better to drop a few frames than to let the layers and basemap desync.
    if (state.interacting && state.hasBasemap) {
      const gap = state.interactGap || INTERACT_GAP_MIN;
      const cap = 33;
      if (state.frameEma > 20) {
        state.interactGap = Math.min(cap, gap + 8);
      } else if (state.frameEma < 12) {
        state.interactGap = Math.max(INTERACT_GAP_MIN, gap - 4);
      }
    }
    if (state.frameEma > 20 && state.dynScale > 0.6) {
      state.dynScale = Math.max(0.6, state.dynScale - 0.1);
    } else if (state.frameEma < 12 && state.dynScale < 1) {
      state.dynScale = Math.min(1, state.dynScale + 0.05);
    }

    // Notify the outside that "this frame is done". After init the basemap keeps moving a bit (fitBounds/setZoom),
    // so a badge read only at init would stay on a stale mid-way number.
    // Debug: ?diag=1 draws "data extent box + 1km grid + center cross" for eyeballing overlay vs. basemap alignment
    if (state.diag) drawDiag(ctx, vp, rect);

    if (state.drawCb) state.drawCb();

    // Store this frame in the back buffer for "shift the previous frame" during drags (see smearFrame)
    //
    // 【2026-12-01】smear is disabled (`enableSmear` is never set, see smearFrame),
    // so this step is **pure waste**: a full clearRect + drawImage per frame (several ms on 2 MP software raster
    // rendering), plus a permanent same-size canvas (8 MB). Only done when smear is actually enabled.
    if (state.enableSmear) syncBackBuffer(vp);
  }

  /** Main canvas → back buffer (full copy, one drawImage, ≈0.5 ms) */
  function syncBackBuffer(vp) {
    const cv = state.canvas;
    if (!cv || !cv.width) return;
    let back = state.backCanvas;
    if (!back || back.width !== cv.width || back.height !== cv.height) {
      back = document.createElement('canvas');
      back.width = cv.width;
      back.height = cv.height;
      state.backCanvas = back;
      state.backCtx = back.getContext('2d');
    }
    const bctx = state.backCtx;
    bctx.setTransform(1, 0, 0, 1, 0, 0);
    bctx.clearRect(0, 0, back.width, back.height);
    bctx.drawImage(cv, 0, 0);
    state.backRef = vp ? vp.project(REF_LON, REF_LAT) : null;
    state.backZoom = vp ? vp.zoom : 0;
    state.backPitch = vp ? state.pitch : 0;
    state.backBearing = vp ? state.bearing : 0;
    state.backValid = true;
  }

  /* ---------------------------------------------------- Wind pyramid
   *
   * Per-cell data is 659×878 ≈ 580k points. Zoomed out to district level, every frame would average hundreds of thousands
   * of cells for color (measured 10–25 ms, the other half of drag stutter).
   * So a 2×2, 4×4, 8×8… mean pyramid is computed once **at load time**,
   * and afterwards each block reads one number per frame — from "hundreds of thousands per frame" to "a few ms once".
   * Mean rather than max: the wind field shape matters; using max turns the image into speckles.
   */
  function buildPyramid() {
    const data = state.gridData, meta = state.gridMeta;
    if (!data || !meta) { state.pyramid = null; return; }
    const levels = [{ w: meta.width, h: meta.height, data: data }];
    let cw = meta.width, ch = meta.height, cur = data;
    for (let lvl = 1; lvl <= 5; lvl++) {
      const nw = Math.ceil(cw / 2), nh = Math.ceil(ch / 2);
      const out = new Float32Array(nw * nh);
      for (let j = 0; j < nh; j++) {
        for (let i = 0; i < nw; i++) {
          let s = 0, n = 0;
          const y0 = j * 2, x0 = i * 2;
          for (let dy = 0; dy < 2 && y0 + dy < ch; dy++) {
            const off = (y0 + dy) * cw;
            for (let dx = 0; dx < 2 && x0 + dx < cw; dx++) {
              const v = cur[off + x0 + dx];
              if (v === v) { s += v; n++; }        // NaN is not equal to itself
            }
          }
          out[j * nw + i] = n ? s / n : NaN;
        }
      }
      levels.push({ w: nw, h: nh, data: out });
      cw = nw; ch = nh; cur = out;
    }
    state.pyramid = levels;
    console.info('[map3d] 风场金字塔已建立，层数', levels.length);
  }

  /* ---------------------------------------------------- View bounds
   *
   * ⚠️ The bounding box must be derived from all **four corners** of the screen.
   * The old implementation only inverse-projected top-left and bottom-right, but with pitch (pitch>0) the visible ground is a trapezoid:
   * the westernmost and easternmost points fall on the **bottom-left / bottom-right** corners; using only the diagonal ends clips both side edges
   * entirely — measured: the wind field then drew only a small patch in the middle.
   */
  function viewBounds(vp, rect) {
    /* 【2026-12-03】In AMap mode prefer the map's own getBounds().
     *
     * Bug report: at high pitch (50°+) whole groups of buildings "disappear too fast" while tree points in the same area remain — meaning the
     * building clip range was computed too small. Cause: with the container-corner inverse projection below at high pitch,
     * AMap's containerToLngLat returns null/invalid values for points near the horizon; after skipping the invalid points
     * the resulting box is smaller than the actual visible range, clipping far/near buildings.
     * getBounds() is computed from AMap's **visible trapezoid** and is correct under pitch; add 12% padding against boundary jitter.
     *
     * Tree points are not clipped here, which is why they remained — the key clue for locating this bug.
     */
    if (vp.kind === 'amap' && vp.amap && vp.amap.getBounds) {
      try {
        const bb = vp.amap.getBounds();
        const sw = bb.getSouthWest(), ne = bb.getNorthEast();
        let west = sw.getLng(), south = sw.getLat();
        let east = ne.getLng(), north = ne.getLat();
        const padLon = Math.abs(east - west) * 0.12 + 1e-4;
        const padLat = Math.abs(north - south) * 0.12 + 1e-4;
        return { west: west - padLon, east: east + padLon,
                 south: south - padLat, north: north + padLat };
      } catch (e) { /* fall back to the four-corner method */ }
    }

    const pts = [vp.unproject(0, 0), vp.unproject(rect.width, 0),
                 vp.unproject(0, rect.height),
                 vp.unproject(rect.width, rect.height)];
    let west = 1e9, east = -1e9, south = 1e9, north = -1e9;
    for (const p of pts) {
      if (!Number.isFinite(p[0]) || !Number.isFinite(p[1])) continue;
      if (p[0] < west) west = p[0];
      if (p[0] > east) east = p[0];
      if (p[1] < south) south = p[1];
      if (p[1] > north) north = p[1];
    }
    // Keep some margin: at high pitch the four-corner inverse projection itself can come out small
    const padLon = (east - west) * 0.12, padLat = (north - south) * 0.12;
    return { west: west - padLon, east: east + padLon,
             south: south - padLat, north: north + padLat };
  }

  const TARGET_BLOCK_PX = 5.0;      // target on-screen edge length per draw block (pixels)
                                    // too small → block count explodes (up to 25k blocks at mid zoom);
                                    // at 5 px the wind field shows no visible mosaic because blocks use mean colors.
  const MAX_BLOCKS_PER_FRAME = 400000;   // max **blocks** (not cells) drawn per frame.
                                    // blockStep guarantees ≥5 px per block, so block count depends only on viewport
                                    // area (measured ~20k blocks at 1280×720 mid zoom),
                                    // and a 4K screen × 25 px² has a theoretical cap of only ~330k.
                                    // This leaves margin and guards against abnormal windows.

  /** When a cell is smaller than TARGET_BLOCK_PX on screen, merge 2ⁿ×2ⁿ cells into one draw block. */
  function blockStep(cellPx) {
    if (!(cellPx > 0) || cellPx >= TARGET_BLOCK_PX) return 1;
    let s = 1;
    while (s < 64 && cellPx * s < TARGET_BLOCK_PX) s *= 2;
    return s;
  }

  /** Wind field: blocking + **real projection of each block's four corners** + quad drawing.
   *
   * 【Why not "one x per column / one y per row" as in the old implementation】
   * That assumes the projection is separable (x depends only on longitude, y only on latitude) —
   * true for top-down Mercator, but once AMap is pitched (pitch>0) it is a perspective projection:
   * screen x also depends on latitude, and cells get more "squeezed" toward the top of the view. Taking one row x
   * for all rows makes the whole wind field shift, shrink and distort.
   * Now each block's four corners are really projected and the block is filled as a quad:
   * projection calls ≈ block count (~1e4), both accurate and fast.
   *
   * 【Why aggregate into blocks】
   * At zoom 12 a cell is only 0.4 px; drawing per cell is slow and blurs into speckles.
   * Coloring by **mean of valid cells** per block keeps shapes clear, colors continuous and readings undistorted.
   */
  function drawCells(ctx, vp, rect) {
    const meta = state.gridMeta;
    const data = state.gridData;
    if (!meta || !data) return 0;

    const w = meta.width, h = meta.height;
    const gcj = useGcj();
    // ★ If the backend provided ctrl_gcj, (i,j) is already GCJ — do not add table offsets again
    // see below: (i,j) → shared GCJ field, no offset table added anymore
    const useCtrlGcj2 = true;   // (i,j) now uses the shared GCJ field directly; table offsets are never used
    const dLon = (gcj && meta.gcj_dlon) ? meta.gcj_dlon : null;
    const dLat = (gcj && meta.gcj_dlat) ? meta.gcj_dlat : null;
    const sp = cellSpacing(meta);
    const midLat = (meta.south + meta.north) / 2;

    const b = viewBounds(vp, rect);
    // ⚠️ View bounds are in **basemap datum** (AMap = GCJ-02), while grid data is WGS84.
    //    The box must be converted back to WGS84 before computing the visible window, otherwise it shifts
    //    by half a block (~540 m ≈ 36 cells), clipping the entire west/north edge of the wind field —
    //    showing up as "wind field extent does not match buildings".
    const shC = useGcj()
      ? gcjShiftAt((b.west + b.east) / 2, (b.north + b.south) / 2, meta) : null;
    const bb = shC
      ? { west: b.west - shC[0], east: b.east - shC[0],
          north: b.north - shC[1], south: b.south - shC[1] }
      : b;

    const j0 = Math.max(0, Math.floor((meta.north - bb.north) / sp.lat) - 1);
    const j1 = Math.min(h - 1, Math.ceil((meta.north - bb.south) / sp.lat) + 1);
    const i0 = Math.max(0, Math.floor((bb.west - meta.west) / sp.lon) - 1);
    const i1 = Math.min(w - 1, Math.ceil((bb.east - meta.west) / sp.lon) + 1);
    if (j1 < j0 || i1 < i0) return 0;

    // Approximate on-screen pixels per cell → determines block size
    const pA = vp.project(meta.west, midLat);
    const pB = vp.project(meta.west + sp.lon, midLat);
    const cellPx = Math.abs(pB.x - pA.x) || 0.5;
    let step = blockStep(cellPx);
    // 【2026-10-28】During interaction (drag/zoom) the wind field goes one step coarser: it is a low-frequency color layer,
    // one step coarser looks nearly identical but cuts fill/projection counts 3~4× (measured windMs 6 → 2 ms),
    // freeing the main thread for the building layer. Full precision returns 260 ms after release.
    if (state.interacting) step *= (window.__dbgWindStep || 2);

    // ⚠️ The guard must limit **block count**, not raw cell count; when over the limit, **merge larger blocks**,
    //    never drop the whole wind field. The guard once limited raw cells (900k threshold), so 150°/120°
    //    **diagonal** grids (1038×1061 ≈ 1.1M cells vs. 582k for axial ones) immediately
    //    exceeded it → drawCells returned 0 and the page showed "data loaded but 0 drawn",
    //    and the whole wind field vanished. Blocks use means and the draw loop walks block boundaries (nu×nv), so per-frame
    //    real work ≈ visible cells / step²; blockStep already guarantees ≥5 px per block, so this only
    //    goes one step coarser in extreme cases — "rather blurrier than missing".
    const winCells = (j1 - j0 + 1) * (i1 - i0 + 1);
    while (step < 64 && winCells / (step * step) > MAX_BLOCKS_PER_FRAME) step *= 2;
    if (winCells / (step * step) > MAX_BLOCKS_PER_FRAME) return 0;

    // Grid indices of nodes (block boundaries).
    // Start aligned to a multiple of step so each block lands exactly on one pyramid cell
    // (see buildPyramid); drawing then reads one number per block.
    const i0a = Math.floor(i0 / step) * step;
    const j0a = Math.floor(j0 / step) * step;
    const nodeI = [], nodeJ = [];
    for (let i = i0a; i <= i1 + 1; i += step) nodeI.push(Math.min(i, w));
    if (nodeI[nodeI.length - 1] < Math.min(i1 + 1, w)) nodeI.push(Math.min(i1 + 1, w));
    for (let j = j0a; j <= j1 + 1; j += step) nodeJ.push(Math.min(j, h));
    if (nodeJ[nodeJ.length - 1] < Math.min(j1 + 1, h)) nodeJ.push(Math.min(j1 + 1, h));
    const nu = nodeI.length, nv = nodeJ.length;
    if (nu < 2 || nv < 2) return 0;
    const lv = (step > 1 && state.pyramid) ? state.pyramid[Math.log2(step) | 0] : null;

    // Real screen coordinates of every node
    const X = new Float64Array(nu * nv), Y = new Float64Array(nu * nv);
    const rowLat = new Float64Array(nv);
    const mapper = makeGridMapper(meta);
    const gcjF = makeGcjField(meta);      // GCJ field shared by all three layers
    const gcjTmp = [0, 0];
    const ll = [0, 0];
    for (let v = 0; v < nv; v++) {
      const j = nodeJ[v];
      const jj = Math.min(j, h - 1);
      for (let u = 0; u < nu; u++) {
        const i = nodeI[u];
        const ii = Math.min(i, w - 1);
        if (false && gcjF) {     // §11.12: GCJ uses tables, not ctrl_gcj
          gcjF.at(i, j, gcjTmp);       // ★ use the shared field directly: same function as buildings/trees
          ll[0] = gcjTmp[0]; ll[1] = gcjTmp[1];
        } else {
          if (FRAME_MODE === "legacy") {
            const q = legacyLL(meta, i, j);
            ll[0] = q[0]; ll[1] = q[1];
          } else {
            mapper.ll(i, j, ll);
          }
        }
        const lon = ll[0] + (dLon ? dLon[ii] : 0);
        const lat = ll[1] + (dLat ? dLat[jj] : 0);
        if (u === 0) rowLat[v] = lat;
        const p = vp.project(lon, lat);
        X[v * nu + u] = p.x;
        Y[v * nu + u] = p.y;
      }
    }

    // Per-row "screen pixels per meter" (varies with distance under perspective) — building height conversion needs the same set
    const uMid = Math.max(0, Math.min(nu - 2, Math.floor((nu - 1) / 2)));
    const rows = [];
    for (let v = 0; v < nv; v++) {
      const dPx = Math.abs(X[v * nu + uMid + 1] - X[v * nu + uMid]);
      const dDeg = (nodeI[uMid + 1] - nodeI[uMid]) * sp.lon || sp.lon;
      const latRad = rowLat[v] * Math.PI / 180;
      rows.push({ lat: rowLat[v],
                  pxPerMeter: (dPx / dDeg) / (111320 * Math.max(0.2, Math.cos(latRad))) });
    }
    state.pxPerMeterRows = rows;

    // Draw to an offscreen canvas first (opaque → no hairline seams between adjacent blocks),
    // then composite once with alpha. Setting alpha per block makes seams stack into dark lines.
    const wc = ensureWindCanvas(rect);
    if (!wc) return 0;
    const wctx = wc.ctx;
    wctx.setTransform(1, 0, 0, 1, 0, 0);
    wctx.clearRect(0, 0, wc.cv.width, wc.cv.height);
    wctx.setTransform(wc.dpr, 0, 0, wc.dpr, 0, 0);

    let blocks = 0, cells = 0;
    // With bearing near 0 blocks are nearly rectangles → the fillRect fast path applies (see below)
    const axisAligned = Math.abs(state.bearing) < 5;    for (let v = 0; v < nv - 1; v++) {
      const jA = nodeJ[v], jB = nodeJ[v + 1];
      if (jB <= jA) continue;
      for (let u = 0; u < nu - 1; u++) {
        const iA = nodeI[u], iB = nodeI[u + 1];
        if (iB <= iA) continue;

        // Sampling: whole blocks read the pyramid directly; edge remainders are averaged on the spot
        let mean, n;
        const full = (iB - iA === step) && (jB - jA === step)
                  && (iA % step === 0) && (jA % step === 0);
        if (full && lv) {
          mean = lv.data[(jA / step) * lv.w + (iA / step)];
          n = step * step;
        } else if (full) {
          mean = data[jA * w + iA];
          n = 1;
        } else {
          let sum = 0, cnt = 0;
          for (let j = jA; j < jB; j++) {
            const off = j * w;
            for (let i = iA; i < iB; i++) {
              const val = data[off + i];
              if (Number.isFinite(val)) { sum += val; cnt++; }
            }
          }
          mean = cnt ? sum / cnt : NaN;
          n = cnt;
        }
        if (!Number.isFinite(mean)) continue;

        // When axis-aligned, bucket rects by **color** so each color issues one fill after the loop.
        // The wind field is a flat ground layer with no occlusion between blocks — order does not matter,
        // so batched filling is completely safe here (not for the building layer — that uses painter's algorithm).
        // Measured at mid zoom with 20k+ blocks, per-block fillRect takes 9–13 ms;
        // bucketing brings it down to 2–3 ms.
        const k = rampIndex(mean * state.gustFactor);
        if (axisAligned) {
          windRect(k, Math.min(X[v * nu + u], X[v * nu + u + 1], X[(v + 1) * nu + u], X[(v + 1) * nu + u + 1]),
                        Math.min(Y[v * nu + u], Y[v * nu + u + 1], Y[(v + 1) * nu + u], Y[(v + 1) * nu + u + 1]),
                        Math.max(X[v * nu + u], X[v * nu + u + 1], X[(v + 1) * nu + u], X[(v + 1) * nu + u + 1])
                          - Math.min(X[v * nu + u], X[v * nu + u + 1], X[(v + 1) * nu + u], X[(v + 1) * nu + u + 1]),
                        Math.max(Y[v * nu + u], Y[v * nu + u + 1], Y[(v + 1) * nu + u], Y[(v + 1) * nu + u + 1])
                          - Math.min(Y[v * nu + u], Y[v * nu + u + 1], Y[(v + 1) * nu + u], Y[(v + 1) * nu + u + 1]));
        } else {
          wctx.fillStyle = rampColorAt(k);
          wctx.beginPath();
          wctx.moveTo(X[v * nu + u], Y[v * nu + u]);
          wctx.lineTo(X[v * nu + u + 1], Y[v * nu + u + 1]);
          wctx.lineTo(X[(v + 1) * nu + u + 1], Y[(v + 1) * nu + u + 1]);
          wctx.lineTo(X[(v + 1) * nu + u], Y[(v + 1) * nu + u]);
          wctx.closePath();
          wctx.fill();
        }
        blocks++; cells += n;
      }
    }

    // Fill color buckets in one pass (order-independent, see the loop notes)
    if (state.windBuckets) {
      for (const [k, bk] of state.windBuckets) {
        if (!bk.n) continue;
        wctx.fillStyle = rampColorAt(k);
        wctx.beginPath();
        const a = bk.a;
        for (let i = 0, o = 0; i < bk.n; i++, o += 4) {
          wctx.rect(a[o], a[o + 1], a[o + 2] + 0.6, a[o + 3] + 0.6);
        }
        wctx.fill();
        bk.n = 0;
      }
    }

    ctx.save();
    ctx.globalAlpha = state.windAlpha;
    ctx.drawImage(wc.cv, 0, 0, rect.width, rect.height);
    ctx.restore();
    state.drawnBlocks = blocks;
    return cells;
  }

  /** Offscreen canvas: draw the wind field here first, then composite once, avoiding translucent seams. */
  function ensureWindCanvas(rect) {
    // 【2026-12-01】Tried dropping the offscreen canvas to 0.6× during interaction to save compositing cost — **measured slower**
    // (upscaling interpolation costs more than redrawing under software rasterization: DPR2 drag 41.4 → 35.8 fps), reverted.
    const dpr = state.renderDpr || Math.min(window.devicePixelRatio || 1,
                                            state.maxRenderDpr);
    const wantW = Math.max(1, Math.round(rect.width * dpr));
    const wantH = Math.max(1, Math.round(rect.height * dpr));
    let cv = state.windCv;
    if (!cv) {
      cv = document.createElement('canvas');
      state.windCv = cv;
      state.windCtx = cv.getContext('2d');
    }
    if (cv.width !== wantW || cv.height !== wantH) {
      cv.width = wantW;
      cv.height = wantH;
    }
    return { cv, ctx: state.windCtx, dpr };
  }

  /** "Screen pixels per meter" at a latitude. Under perspective it shrinks with distance, and building heights must use it,
   *  otherwise the whole city looks like matchsticks of equal height. */
  function pxPerMeterAt(lat, rows, vp) {
    if (!rows || rows.length < 2) {
      return 1 / Math.max(0.01, vp.metersPerPixel());
    }
    if (lat >= rows[0].lat) return rows[0].pxPerMeter;
    const last = rows[rows.length - 1];
    if (lat <= last.lat) return last.pxPerMeter;
    let lo = 0, hi = rows.length - 1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (rows[mid].lat > lat) lo = mid; else hi = mid;
    }
    const a = rows[lo], b = rows[hi];
    const t = (a.lat - lat) / Math.max(1e-9, a.lat - b.lat);
    return a.pxPerMeter + (b.pxPerMeter - a.pxPerMeter) * t;
  }

  /** **Reference height** for perspective extrusion (meters).
   *
   *  Approach: instead of reverse-engineering AMap's camera model (no authoritative FOV/camera height), use
   *  `buildHeightShiftFrame()` to **really sample** the screen shift of "raised 60 m" on a sparse grid,
   *  and buildings scale it linearly by h/60. So this constant only affects numerical conditioning of the samples, not correctness:
   *  60 m is a common height in most Liwan blocks, giving moderate shifts and small linear extrapolation error.
   */
  const HEIGHT_SHIFT_REF_M = 60;

  /** Screen shift field (dx, dy, pixels) from sparsely sampling "raise by refH meters".
   *
   *  Why it is needed (measured 2026-09-28):
   *  Buildings used to be extruded by a **purely vertical screen-space shift** — `y_top = y_bottom − h·sin(pitch)/metersPerPixel`,
   *  which assumes the camera is at infinity (orthographic projection). But the basemap is true perspective:
   *  at zoom 15 the camera is only ~7 km above ground; at 50° pitch a 100 m building top really rises
   *  **118 px**, while the orthographic algorithm gives 87 px (26% less). Once flattened, the building volume and its ground footprint
   *  visually detach — exactly the "buildings look like stickers floating on a slope, not attached to the basemap" users saw.
   *
   *  Benefit of real projection sampling over an analytic formula: horizontal and vertical shifts are **obtained at once**,
   *  and strictly match the basemap (`Map3D.debugAlign()` proved zero error for the same projection).
   */
  function buildHeightShiftFrame(vp, bounds, ng, refH) {
    /* ⚠️ 2026-10-28 rewrite: grid sampling → **analytic difference using the same homography**
     *
     * "Raise by refH meters" in this approximation = ground point moves north by refH/111320 degrees.
     * The old implementation did the same but sampled on a lon/lat grid that followed the view ⇒
     * sample points changed every frame ⇒ **the vertical shift field jittered per frame** (building heights flickering, side walls skewed,
     * adjacent facades occluding each other so "faces look like they vanish").
     * Now the analytic projection is differenced directly: shift = project(lat - dLat) − project(lat),
     * independent of any sampling grid, smooth and stable at any camera angle.
     */
    const project = buildProjectFrame(vp, bounds, ng);
    const dLat = refH / 111320;
    const p0 = { x: 0, y: 0 }, p1 = { x: 0, y: 0 };
    return function shift(lon, lat, out) {
      project(lon, lat, p0);
      project(lon, lat - dLat, p1);
      out.dx = p1.x - p0.x;
      out.dy = p1.y - p0.y;
      return out;
    };
  }

  /* ---------------------------------------------------- Projection frame
   *
   * 【Why building vertices cannot call AMap projection one by one】
   * In AMap mode vp.project() goes through map.lngLatToContainer(), which allocates
   * new AMap.LngLat / new AMap.Pixel on every call — 100k+ vertices per frame means 100k+
   * object allocations + internal map conversions. Measured by back-calculation: 9,200 wind field projections 7.3 ms,
   * while the building layer sits at ~82 ms, almost all spent here.
   * The projection itself is smooth, so real projections are taken on a 16×16 sparse grid only,
   * and building vertices use bilinear interpolation (error far below 1 px):
   * AMap projection calls drop from 100k to 289.
   */
  function buildProjectFrame(vp, bounds, ng) {
    /* ⚠️ 2026-10-28 rewrite: bilinear grid → **homography**
     *
     * Old implementation: take real projections on a lon/lat grid, then bilinear interpolate. Two problems:
     *   1. grid follows the view ⇒ interpolation error changes every frame ⇒ whole-city building **jitter** during drags;
     *   2. under pitch (perspective) ground projection is not bilinear ⇒ vertices get **sheared** (skewed buildings, overlapping faces).
     * And the screen coordinates of "plane + perspective camera" are just **one homography** of world coordinates,
     * so solving a 3×3 matrix from 4 corner projections makes each vertex 6 mul-adds + 1 divide,
     * **exact at all camera angles** (same at pitch 0°/50°/70°), leaving nothing to jitter.
     *
     * u, v are normalized coordinates linear in lon/lat: Mercator latitude is <0.1% nonlinear over a 0.25° span,
     * and that error is **camera-independent** (never changes per frame), so it introduces no jitter.
     */
    const west = bounds.west, east = bounds.east;
    const north = bounds.north, south = bounds.south;
    const dx = (east - west) || 1e-9;
    const dy = (south - north) || 1e-9;      // note: south is the positive direction
    const q0 = vp.project(west, north);      // u=0,v=0
    const q1 = vp.project(east, north);      // u=1,v=0
    const q2 = vp.project(east, south);      // u=1,v=1
    const q3 = vp.project(west, south);      // u=0,v=1
    // Heckbert's unit square → quad homography
    const dx1 = q1.x - q2.x, dx2 = q3.x - q2.x;
    const dy1 = q1.y - q2.y, dy2 = q3.y - q2.y;
    const sx = q0.x - q1.x + q2.x - q3.x;
    const sy = q0.y - q1.y + q2.y - q3.y;
    let g = 0, hh = 0;
    const den = dx1 * dy2 - dx2 * dy1;
    if (Math.abs(den) > 1e-9 && (Math.abs(sx) > 1e-9 || Math.abs(sy) > 1e-9)) {
      g = (sx * dy2 - dx2 * sy) / den;
      hh = (dx1 * sy - sx * dy1) / den;
    }
    const H = new Float64Array([
      q1.x - q0.x + g * q1.x, q3.x - q0.x + hh * q3.x, q0.x,
      q1.y - q0.y + g * q1.y, q3.y - q0.y + hh * q3.y, q0.y,
      g, hh,
    ]);
    return function project(lon, lat, out) {
      const u = (lon - west) / dx;
      const v = (lat - north) / dy;
      const w = H[6] * u + H[7] * v + 1;
      const iw = (Math.abs(w) > 1e-12) ? 1 / w : 0;
      out.x = (H[0] * u + H[1] * v + H[2]) * iw;
      out.y = (H[3] * u + H[4] * v + H[5]) * iw;
      return out;
    };
  }

  /** Building ring coordinates in the "render datum".
   *  With the AMap basemap (GCJ-02), convert the whole WGS84 building ring to GCJ-02 —
   *  converted once and cached on bl._gcj, after which each frame costs nothing (18k buildings × 6 vertices;
   *  recomputing every frame would spend 10+ ms on trig alone). */
  function renderRing(bl) {
    if (!useGcj() || !state.gridMeta) return bl.ring;
    if (bl._gcj) return bl._gcj;
    /* ★ 2026-10-28: **use the same GCJ field** (makeGcjField) as wind nodes,
     *   so buildings / tree points / wind field are zero-bias by construction.
     *   Old data without ctrl_gcj falls back to the exact algorithm / lookup tables. */
    const field = null;      // §11.12: building rings get GCJ from the gcjShiftAt table
    const ring0 = bl.ring;
    const out0 = new Array(ring0.length);
    const tmp = [0, 0];
    const G = field ? null : getGCJ();
    for (let i = 0; i < ring0.length; i++) {
      const lo = ring0[i][0], la = ring0[i][1];
      if (field) {
        field.ll(lo, la, tmp);
        out0[i] = [tmp[0], tmp[1]];
      } else if (G && G.wgs84ToGcj02) {
        const g = G.wgs84ToGcj02(lo, la);
        out0[i] = [g[0], g[1]];
      } else {
        const s = gcjShiftAt(lo, la, state.gridMeta);
        out0[i] = s ? [lo + s[0], la + s[1]] : [lo, la];
      }
    }
    bl._gcj = out0;
    return out0;
  }

  /* Color buckets for batch-filling small volumes by color (see drawBuildings).
   * Buffers are reused to avoid allocating tens of thousands of temp arrays per frame. */
  const BUCKETS_W = 24;      // 4 height tiers × 6 brightness tiers
  const BUCKETS_R = 4;       // 4 height tiers
  const BUCKET_CAP = 6000;   // per-bucket rect cap (at most ~15k buildings per screen, enough)
  function bucketBuf() {
    let b = state.bldBuckets;
    if (!b) {
      b = state.bldBuckets = [];
      for (let i = 0; i < BUCKETS_W + BUCKETS_R; i++) {
        b.push({ n: 0, a: new Float32Array(BUCKET_CAP * 4) });
      }
    }
    return b;
  }
  function pushRect(bk, x, y, w, h) {
    if (bk.n >= BUCKET_CAP) return;        // dropped in extreme cases, never out of bounds
    const o = bk.n * 4, a = bk.a;
    a[o] = x; a[o + 1] = y; a[o + 2] = w; a[o + 3] = h;
    bk.n++;
  }
  function wallColorTable() {
    if (state.wallColors) return state.wallColors;
    const out = new Array(BUCKETS_W);
    for (let ht = 0; ht < 4; ht++) {
      const t = (ht + 0.5) / 4;
      const r = 150 + 46 * t, g = 160 + 44 * t, b = 176 + 42 * t;
      for (let lt = 0; lt < 6; lt++) {
        const lum = 0.46 + 0.54 * (lt + 0.5) / 6;
        out[ht * 6 + lt] = 'rgb(' + Math.round(r * lum) + ','
                         + Math.round(g * lum) + ',' + Math.round(b * lum) + ')';
      }
    }
    state.wallColors = out;
    return out;
  }
  function roofColorTable() {
    if (state.roofColors) return state.roofColors;
    const out = new Array(BUCKETS_R);
    for (let ht = 0; ht < 4; ht++) {
      const t = (ht + 0.5) / 4;
      const r = 150 + 46 * t, g = 160 + 44 * t, b = 176 + 42 * t;
      out[ht] = 'rgb(' + Math.round(r * 1.10 + 16) + ','
              + Math.round(g * 1.10 + 16) + ',' + Math.round(b * 1.10 + 16) + ')';
    }
    state.roofColors = out;
    return out;
  }

  /* ---------------------------------------------------- Scale tiers (LOD)
   *
   * Like AMap: different zoom levels get a different "model precision + look + compute budget".
   *   · far (district): volume and density only — small-volume fast path, coarser outline thresholds,
   *     larger vertical exaggeration (else tens-of-meter buildings show no volume at district scale), no strokes.
   *   · near (block/building): realistic outlines — polygon paths, per-face shading,
   *     roof strokes, vertical exaggeration easing back to 1.0 (true scale) so close-ups are not "falsely tall".
   * The tiers also spend compute where it shows: 15k buildings per screen at district level draw only the simplest shapes.
   */
  function lodForZoom(z) {
    if (z < 12.8) {
      return { key: '区级体量', minPx: 2.2, fastPx: 16, exag: 3.0,
               stroke: false, shadow: false, wallBatchPx: 24 };
    }
    if (z < 14.2) {
      return { key: '街区', minPx: 1.6, fastPx: 13, exag: 2.6,
               stroke: false, shadow: true, wallBatchPx: 22 };
    }
    if (z < 15.6) {
      return { key: '楼栋', minPx: 1.2, fastPx: 11, exag: 1.9,
               stroke: true, shadow: true, wallBatchPx: 20 };
    }
    if (z < 17.0) {
      return { key: '精细', minPx: 1.0, fastPx: 9, exag: 1.35,
               stroke: true, shadow: true, wallBatchPx: 14 };
    }
    return { key: '真实比例', minPx: 0.8, fastPx: 7, exag: 1.0,
             stroke: true, shadow: true, wallBatchPx: 8 };
  }

  /** Max buildings drawn per frame. At mid zoom a screen can hold 13k buildings, many only 1–2 px —
   *  small volumes that only add "city texture"; dropping them keeps the shape and nearly halves fill calls.
   *  Over budget, keep the largest first (histogram of screen sizes, O(n) threshold selection). */
  const MAX_DRAW_BUILDINGS = 9000;
  /** Smaller budget during drag/zoom: dense areas (10k buildings at block level) measured 27 fps;
   *  dropping the budget to 6500 stabilizes drags at ~40 fps; release restores full-quality 9000 at once. */
  const MAX_DRAW_BUILDINGS_INTERACT = 6500;
  /** World-area floor (m²) skipped outright during interaction. This runs **before projection**,
   *  so it saves projection as well as fill — measured dense-area prep 11 → 6 ms.
   *  100 m² ≈ 1.6 px² at block level, i.e. visible noise. */
  const MIN_AREA_M2_INTERACT = 100;
  const SIZE_BUCKETS = [1, 2, 3, 4, 6, 8, 12];

  /* Buildings: 3D volumes extruded in screen space (depth sorting + sun shading)
   *
   * Three key points:
   *  1. Height conversion hPx = h · exaggeration · sin(pitch) / (local meters per pixel)
   *     · at top-down (pitch=0) sin=0 — looking straight down, no "height" should be visible anyway.
   *       The old code used h/mpp directly, i.e. always assuming a level view; any pitch change broke it.
   *     · the denominator is the **local** meters per pixel (smaller farther away under perspective),
   *       so distant buildings are shorter and near ones taller, giving the image depth.
   *  2. Painter's algorithm: sort by base screen y from far (small y) to near (large y).
   *     canvas has no depth buffer, so sorting is the only reliable occlusion method.
   *  3. Draw only walls facing the camera (screen outward normal pointing down) and shade by **world orientation**:
   *     the sun is fixed in the world (azimuth 200°), so shading changes as the map rotates.
   */
  function drawBuildings(ctx, vp, rect) {
    const payload = state.buildings;
    if (!payload || !payload.buildings) return 0;
    const tBld0 = performance.now();

    const b = viewBounds(vp, rect);
    if (!(b.east > b.west) || !(b.north > b.south)) return 0;
    if (b.east - b.west > 5 || b.north - b.south > 5) return 0;   // absurd view, give up

    // Building boxes are WGS84 while view bounds use the basemap datum (GCJ) → convert back before clipping,
    // otherwise buildings are wrongly clipped/unclipped at view edges (same as in drawCells).
    const shB = useGcj()
      ? gcjShiftAt((b.west + b.east) / 2, (b.north + b.south) / 2, state.gridMeta)
      : null;
    let vw = shB
      ? { west: b.west - shB[0], east: b.east - shB[0],
          north: b.north - shB[1], south: b.south - shB[1] }
      : b;

    // ★ Clip window cap.
    //   At high pitch the top of the screen approaches the horizon and the inverse-projected box stretches tens of km out.
    //   The old code **dropped the whole building layer** in that case (`return 0 if span > 0.6`),
    //   measured "drawn buildings = 0" at pitch ≥58°, i.e. looking up made the city vanish.
    //   The right fix is to shrink the window near the center (building data spans only 10×13 km,
    //   so a 28 km window covers it), not to give up entirely.
    const MAX_SPAN = 0.25;
    const spanLon = vw.east - vw.west, spanLat = vw.north - vw.south;
    if (spanLon > MAX_SPAN || spanLat > MAX_SPAN) {
      // ⚠️ Shrink about the **view center**, not the bounding box center:
      //    at high pitch the top corners near the horizon push the four-corner box center north,
      //    and shrinking about it moves the window tens of km onto empty ground (measured: all buildings clipped).
      const cx = vp.center[0] - (shB ? shB[0] : 0);
      const cy = vp.center[1] - (shB ? shB[1] : 0);
      const hl = Math.min(spanLon, MAX_SPAN) / 2, ht = Math.min(spanLat, MAX_SPAN) / 2;
      vw = { west: cx - hl, east: cx + hl, south: cy - ht, north: cy + ht };
    }

    // Build the bounding-box index once
    if (!state.bldIndex) {
      state.bldIndex = payload.buildings.map((bl) => {
        let minLon = 1e9, maxLon = -1e9, minLat = 1e9, maxLat = -1e9;
        const ring = bl.ring;
        for (let i = 0; i < ring.length; i++) {
          const lo = ring[i][0], la = ring[i][1];
          if (lo < minLon) minLon = lo;
          if (lo > maxLon) maxLon = lo;
          if (la < minLat) minLat = la;
          if (la > maxLat) maxLat = la;
        }
        return { minLon, maxLon, minLat, maxLat };
      });
      console.info('[map3d] 建筑包围盒索引已建立', state.bldIndex.length);
    }

    const sinPitch = Math.sin(clampPitch(state.pitch) * Math.PI / 180);
    // Top-down (pitch≈0) shows no volume height — but **the layer must not be skipped**:
    // only the draw mode switches here, to **area features only** (footprint polygon + stroke),
    // with no extrusion, no walls, no shadows. The old implementation returned 0 here,
    // so "looking straight down made all buildings disappear".
    const flat = sinPitch < 0.12;

    const lod = state.lod || lodForZoom(vp.zoom);
    const exag = lod.exag;
    const rows = state.pxPerMeterRows;
    const sunX = Math.sin(200 * Math.PI / 180);
    const sunY = Math.cos(200 * Math.PI / 180);

    const pool = state.bldPool || (state.bldPool = []);
    let m = 0;
    const padLon = 0.004, padLat = 0.004;

    // Sparse projection frame: building vertices no longer call AMap projection one by one (see the function comment).
    // The frame covers the **clip window** (not the raw view that high pitch may stretch tens of km out),
    // and is densified adaptively by span: bilinear interpolation error is proportional to grid spacing.
    const fw = shB
      ? { west: vw.west + shB[0], east: vw.east + shB[0],
          north: vw.north + shB[1], south: vw.south + shB[1] }
      : vw;
    const fwSpan = Math.max(fw.east - fw.west, fw.north - fw.south);
    const ng = Math.max(16, Math.min(48, Math.round(fwSpan / 0.02)));
    const frame = buildProjectFrame(vp, {
      west: fw.west - padLon, east: fw.east + padLon,
      north: fw.north + padLat, south: fw.south - padLat,
    }, ng);
    const pt = { x: 0, y: 0 };

    /* Height shift field: really sample the screen shift of "raise by h meters" (see buildHeightShiftFrame).
     *
     * The cache key includes pitch/bearing/zoom/center — it must be rebuilt whenever the camera changes, otherwise the shift field
     * stays on the old view (showing as all buildings skewing after a pan). It hits the cache when idle, zero cost;
     * only the frame where the view really changes pays for one 16×16~48×48 projection sampling pass.
     */
    const cKey = state.pitch + '|' + state.bearing + '|' + vp.zoom + '|'
               + (vp.center ? vp.center[0].toFixed(6) + ',' + vp.center[1].toFixed(6) : '');
    let sf = state.heightShiftFrame;
    if (!sf || sf.key !== cKey) {
      sf = state.heightShiftFrame = {
        key: cKey,
        fn: buildHeightShiftFrame(vp, {
          west: fw.west - padLon, east: fw.east + padLon,
          north: fw.north + padLat, south: fw.south - padLat,
        }, ng, HEIGHT_SHIFT_REF_M),
      };
    }
    const shiftAt = sf.fn;
    const sh = { dx: 0, dy: 0 };
    const hRefInv = 1 / HEIGHT_SHIFT_REF_M;

    /* 【2026-12-02】Reuse "already projected geometry" for pure panning.
     *
     * Measured (1366×768 drag): bldPrepMs 7–8 ms, bldDrawMs only 1–2 ms — the building layer cost
     * is almost all in "projection + clipping + sorting", not filling. And the projection is affine: when the camera only pans,
     * every building screen coordinate gains the same (dx, dy) and the sort order is unchanged.
     * So the previous frame pool (already projected vertex arrays) is cached; pure panning only adds and reuses the sort,
     * skipping the whole prep; re-prep only when panning more than 120 px or on zoom/pitch/bearing changes.
     * Cost: buildings on "newly exposed edges" (≤120 px) during a pan appear only at the next full prep.
     */
    const camKey = vp.zoom + '|' + state.pitch + '|' + state.bearing + '|'
                 + rect.width + '|' + rect.height + '|' + state.renderDpr
                 + '|' + payload.buildings.length;
    const refNow = vp.project(REF_LON, REF_LAT);
    let reuse = null;
    {
      const c = state.bldGeom;
      if (window.__bldGeomReuse !== false && state.interacting
          /* ★ Disable geometry reuse when an AMap basemap is present (on-device feedback 2026-12-03).
           * With a basemap, projection during a drag is driven by AMap's own container transform: AMap
           * lngLatToContainer returns the "target center" while dragging, but the basemap image itself
           * has already been panned — the two differ by one shift. The reuse path derives from
           * "previous frame geometry + ref shift", so buildings lag behind the basemap and only snap back after release.
           * This optimization was only verified without a basemap (measured 8083: 50.9→57.2 fps);
           * with a basemap, better not to use it than to lose responsiveness. */
          && !state.hasBasemap
          && c && c.key === camKey && c.ref) {
        const dx = refNow.x - c.ref.x, dy = refNow.y - c.ref.y;
        if (Math.abs(dx) < 120 && Math.abs(dy) < 120) reuse = { c, dx, dy };
      }
    }

    if (reuse) {
      const c = reuse.c, dx = reuse.dx, dy = reuse.dy;
      const p = c.pool;
      for (let i = 0; i < c.m; i++) {
        const rec = p[i];
        const sx = rec.sx, sy = rec.sy;
        for (let v = 0; v < rec.n; v++) { sx[v] += dx; sy[v] += dy; }
        rec.cx += dx; rec.cy += dy;
        rec.minX += dx; rec.maxX += dx;
        rec.minY += dy; rec.maxY += dy;
      }
      m = c.m;
      c.ref = refNow;
      state.bldReuseCount = (state.bldReuseCount || 0) + 1;
    } else {

    for (let k = 0; k < payload.buildings.length; k++) {
      const bb = state.bldIndex[k];
      if (bb.maxLon < vw.west - padLon || bb.minLon > vw.east + padLon
          || bb.maxLat < vw.south - padLat || bb.minLat > vw.north + padLat) {
        continue;
      }
      const bl = payload.buildings[k];
      const ring = renderRing(bl);          // already converted to GCJ-02 in basemap mode
      const n = ring ? ring.length : 0;
      if (n < 3) continue;

      /* 【2026-10-28】During interaction filter once by **world area** first (before projection ⇒ saves prep).
       * Area is cached in `bl._a2`, computed only once (per building), then free. */
      if (state.interacting) {
        let a2 = bl._a2;
        if (a2 === undefined) {
          let s2 = 0;
          for (let i = 0; i < n - 1; i++) {
            s2 += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1];
          }
          const kx = 111320 * Math.cos(ring[0][1] * Math.PI / 180);
          a2 = Math.abs(s2) * 0.5 * kx * 111320;
          bl._a2 = a2;
        }
        if (a2 < MIN_AREA_M2_INTERACT) continue;
      }

      let rec = pool[m];
      if (!rec) {
        rec = pool[m] = { sx: null, sy: null, lum: null, n: 0,
                          cx: 0, cy: 0, hPx: 0, h: 0, sdx: 0, sdy: 0,
                          minX: 0, maxX: 0, minY: 0, maxY: 0 };
      }
      if (!rec.sx || rec.sx.length < n) {
        rec.sx = new Float64Array(n);
        rec.sy = new Float64Array(n);
        rec.lum = new Float64Array(n);
      }

      // vertex projection + world winding order
      let cx = 0, cy = 0, minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9;
      let sumLat = 0, areaW = 0;
      for (let i = 0; i < n; i++) {
        const lo = ring[i][0], la = ring[i][1];
        frame(lo, la, pt);
        rec.sx[i] = pt.x; rec.sy[i] = pt.y;
        cx += pt.x; cy += pt.y; sumLat += la;
        if (pt.x < minX) minX = pt.x;
        if (pt.x > maxX) maxX = pt.x;
        if (pt.y < minY) minY = pt.y;
        if (pt.y > maxY) maxY = pt.y;
      }
      cx /= n; cy /= n;
      if (maxX < -24 || minX > rect.width + 24
          || maxY < -24 || minY > rect.height + 24) continue;
      // Auto-degrade during interaction (drag/zoom): skip volumes that are too small for now.
      // It redraws at full quality 260 ms after release; the difference is invisible.
      const minPx = state.interacting ? Math.max(2.4, lod.minPx * 1.25) : lod.minPx;
      if ((maxX - minX) < minPx && (maxY - minY) < minPx) continue;

      // The local "height shift field" value (screen shift per HEIGHT_SHIFT_REF_M meters, pixels).
      // Using the **first vertex** of the ring is enough: the shift field varies on a near-constant scale for one building,
      // so interpolating per vertex is pure waste (~5-6 points per building, 10k buildings = 60k times).
      {
        const lo0 = ring[0][0], la0 = ring[0][1];
        shiftAt(lo0, la0, sh);
        rec.sdx = sh.dx * hRefInv;
        rec.sdy = sh.dy * hRefInv;
      }

      const latC = sumLat / n;

      // Sun brightness depends only on the ring orientation, and the ring is static → compute once and cache
      // (cache the winding test as well, so the steady state no longer walks vertices).
      // 18k buildings × 5~6 edges each × several trig calls per edge, recomputing per frame is pure waste.
      let lumArr = bl._lum;
      if (!lumArr || lumArr.length !== n) {
        const cosLat = Math.max(0.2, Math.cos(latC * Math.PI / 180));
        let areaW = 0;
        for (let i = 0; i < n - 1; i++) {
          areaW += (ring[i][0] * cosLat) * ring[i + 1][1]
                 - (ring[i + 1][0] * cosLat) * ring[i][1];
        }
        const worldCCW = areaW > 0;
        lumArr = bl._lum = new Float64Array(n);
        for (let i = 0; i < n - 1; i++) {
          const j = i + 1;
          const laMid = (ring[i][1] + ring[j][1]) / 2 * Math.PI / 180;
          let ex = (ring[j][0] - ring[i][0]) * Math.cos(laMid);
          let ey = ring[j][1] - ring[i][1];
          const len = Math.hypot(ex, ey) || 1e-9;
          ex /= len; ey /= len;
          let nx = ey, ny = -ex;               // CCW outward normal
          if (!worldCCW) { nx = -nx; ny = -ny; }
          const lit = Math.max(0, nx * sunX + ny * sunY);
          lumArr[i] = 0.46 + 0.54 * lit;
        }
      }
      rec.lum.set(lumArr);

      // local meters per pixel → height in pixels
      const pxm = pxPerMeterAt(latC, rows, vp);
      const hPx = Math.min(280, bl.h * exag * sinPitch * pxm);
      if (hPx < 0.5 && (maxX - minX) < 3) continue;

      rec.n = n; rec.cx = cx; rec.cy = cy; rec.hPx = hPx; rec.h = bl.h;
      rec.minX = minX; rec.maxX = maxX; rec.minY = minY; rec.maxY = maxY;
      m++;
    }
    }  // end of reuse-else (prep loop)
    if (!m) return 0;
    const tPrep = performance.now();
    state.bldPrepMs = Math.round(tPrep - tBld0);

    // ---- Count budget + painter sort -----------------------------------------
    // First histogram the candidates by screen size and keep the larger ones when over budget (see the constant notes),
    // then sort only the survivors far→near.
    let idx = state.bldSort;
    if (!idx || idx.length < m) idx = state.bldSort = new Int32Array(Math.max(m * 2, 24000));
    let k = 0;
    const budget = state.interacting
      ? Math.round(MAX_DRAW_BUILDINGS_INTERACT * (window.__dbgBldScale || 1))
      : MAX_DRAW_BUILDINGS;
    if (m > budget) {
      const hist = new Int32Array(SIZE_BUCKETS.length + 1);
      for (let i = 0; i < m; i++) {
        const r2 = pool[i];
        const s = Math.max(r2.maxX - r2.minX, r2.maxY - r2.minY);
        let b2 = 0;
        while (b2 < SIZE_BUCKETS.length && s >= SIZE_BUCKETS[b2]) b2++;
        hist[b2]++;
      }
      let acc = 0, cut = 0;
      for (let b2 = SIZE_BUCKETS.length; b2 >= 0; b2--) {
        acc += hist[b2];
        if (acc >= budget) { cut = b2; break; }
      }
      const minSize = cut >= SIZE_BUCKETS.length ? 1e9
                    : (cut === 0 ? 0 : SIZE_BUCKETS[cut - 1]);
      for (let i = 0; i < m; i++) {
        const r2 = pool[i];
        if (Math.max(r2.maxX - r2.minX, r2.maxY - r2.minY) >= minSize) idx[k++] = i;
      }
      state.bldBudgetCut = m - k;
    } else {
      for (let i = 0; i < m; i++) idx[k++] = i;
      state.bldBudgetCut = 0;
    }
    const order = idx.subarray(0, k);
    order.sort((a, b2) => pool[a].cy - pool[b2].cy);

    // Store this frame geometry so the next pure pan can reuse it (see above)
    state.bldGeom = { key: camKey, ref: refNow, pool, m, k };

    // ---- Small volumes: bands + batch fill by color ----------------------------------
    //  Why: at mid zoom a screen holds 12k to 15k buildings; fillRect per building means
    //  twenty to thirty thousand fill calls, measured 21–29 ms/frame (DPR 1.75), the last hurdle to hit the target.
    //  Approach: cut into 8 bands by screen y (painter order is naturally top-down), within a band
    //  push rects into color buckets by "height tier × brightness tier" and issue one fill per bucket — fill calls drop from
    //  tens of thousands to hundreds. Order between bands stays strictly correct; within a band, same-color order does not matter.
    const BANDS = 8;
    const bandH = Math.max(24, rect.height / BANDS);
    const buckets = bucketBuf();
    const wallColors = wallColorTable();
    const roofColors = roofColorTable();
    let curBand = -1;

    function flushBands() {
      for (let i = 0; i < BUCKETS_W; i++) {
        const bk = buckets[i];
        if (!bk.n) continue;
        ctx.fillStyle = wallColors[i];
        ctx.beginPath();
        const a = bk.a;
        for (let i2 = 0, k2 = 0; i2 < bk.n; i2++, k2 += 4) ctx.rect(a[k2], a[k2 + 1], a[k2 + 2], a[k2 + 3]);
        ctx.fill();
        bk.n = 0;
      }
      for (let i = 0; i < BUCKETS_R; i++) {
        const bk = buckets[BUCKETS_W + i];
        if (!bk.n) continue;
        ctx.fillStyle = roofColors[i];
        ctx.beginPath();
        const a = bk.a;
        for (let i2 = 0, k2 = 0; i2 < bk.n; i2++, k2 += 4) ctx.rect(a[k2], a[k2 + 1], a[k2 + 2], a[k2 + 3]);
        ctx.fill();
        bk.n = 0;
      }
    }

    for (let q = 0; q < k; q++) {
      const rec = pool[order[q]];
      const n = rec.n, sx = rec.sx, sy = rec.sy, hPx = rec.hPx;
      const t = Math.min(1, rec.h / 140);
      const baseR = 150 + 46 * t, baseG = 160 + 44 * t, baseB = 176 + 42 * t;

      /* ★ The shift must be computed from "real building height × exaggeration", **not** derived back from hPx.
       *
       * Pitfall hit before (2026-09-28, user screenshot feedback "buildings became a giant plane"):
       * I originally wrote `hEff = hPx / (exag·sinPitch)` to keep the shift the same height as the walls.
       * But hPx has a **280 px cap**, and pxm is tiny far away, so the derived hEff explodes
       * (measured worst hEff=150 with exag=1.35 ⇒ equivalent 200 m),
       * which times a shift field of up to 60 px at zoom 16/69° pitch ⇒ a few-pixel building pushed
       * hundreds of pixels, drawn as a pale gray bar across the whole screen.
       * Correct approach: rec.h is the real building height (bounded); multiplying by the same exag matches the walls.
       */
      const hForShift = rec.h * exag;
      const shx = rec.sdx * hForShift / HEIGHT_SHIFT_REF_M;
      const shy = rec.sdy * hForShift / HEIGHT_SHIFT_REF_M;
      const topX = (i) => sx[i] + shx;
      const topY = (i) => sy[i] - hPx + shy;

      const band = Math.min(BANDS - 1, (rec.cy / bandH) | 0);
      if (band !== curBand) { flushBands(); curBand = band; }

      // 0) Small-volume fast path: two rects "wall band + roof" from the bounding box are enough.
      //    The measured bottleneck is not computation but canvas call count: per-face polygons cost 20+ calls per building
      //    (beginPath/moveTo/lineTo/closePath/fill). Below 10 px use the bounding box
      //    instead of the real outline (measured: tightening to 8 px was actually slower —
      //    the 8–10 px batch went back to polygon paths with many canvas calls per building, not worth it).
      const boxW = rec.maxX - rec.minX, boxH = rec.maxY - rec.minY;

      // 0a) Top-down (pitch≈0): draw **area features only**, with no height extrusion.
      //     Small footprints use batched rects; larger ones use polygons + strokes,
      //     so each clearly reads as a face rather than a blur.
      if (flat) {
        const ht = Math.min(3, (rec.h / 140 * 4) | 0);
        if (boxW < 8 && boxH < 8) {
          pushRect(buckets[BUCKETS_W + ht], rec.minX, rec.minY, boxW, boxH + 0.6);
          continue;
        }
        ctx.beginPath();
        ctx.moveTo(sx[0], sy[0]);
        for (let i = 1; i < n; i++) ctx.lineTo(sx[i], sy[i]);
        ctx.closePath();
        const tf = Math.min(1, rec.h / 140);
        ctx.fillStyle = 'rgb(' + Math.round(150 + 46 * tf) + ','
                      + Math.round(160 + 44 * tf) + ','
                      + Math.round(176 + 42 * tf) + ')';
        ctx.fill();
        ctx.strokeStyle = 'rgba(58,76,96,0.8)';
        ctx.lineWidth = 0.8;
        ctx.stroke();
        continue;
      }

      if (boxW < lod.fastPx && boxH < lod.fastPx) {
        const ht = Math.min(3, (rec.h / 140 * 4) | 0);
        const lumS = rec.lum[0] || 0.72;
        const lt = Math.max(0, Math.min(5, ((lumS - 0.46) / 0.54 * 6) | 0));
        // These are "few-pixel small volumes"; perspective offset is invisible, so draw from the bounding box (saves canvas calls)
        pushRect(buckets[ht * 6 + lt], rec.minX, rec.maxY - hPx, boxW, hPx + 0.7);
        pushRect(buckets[BUCKETS_W + ht], rec.minX, rec.minY - hPx, boxW, boxH + 0.7);
        continue;
      }

      // First pick the walls facing the camera (screen outward normal pointing down ≈ toward the viewer)
      let ne = 0, lumSum = 0;
      const edges = rec.edges || (rec.edges = new Int32Array(n));
      for (let i = 0; i < n - 1; i++) {
        const j = i + 1;
        const ex = sx[j] - sx[i], ey = sy[j] - sy[i];
        const mx = (sx[i] + sx[j]) / 2, my = (sy[i] + sy[j]) / 2;
        let nx = ey, ny = -ex;
        if ((mx - rec.cx) * nx + (my - rec.cy) * ny < 0) { nx = -nx; ny = -ny; }
        if (ny <= 0) continue;
        edges[ne++] = i;
        lumSum += rec.lum[i];
      }
      if (!ne) continue;

      // 1) Ground shadow: only when the volume is large enough and the current tier allows it
      if (lod.shadow && hPx > 8) {
        ctx.beginPath();
        ctx.moveTo(sx[0], sy[0]);
        for (let i = 1; i < n; i++) ctx.lineTo(sx[i], sy[i]);
        ctx.closePath();
        ctx.fillStyle = 'rgba(18,26,38,0.26)';
        ctx.fill();
      }

      // 2) Walls.
      //    Measured performance: filling face by face costs 20+ canvas calls per building (beginPath/moveTo/…/fill),
      //    tens of thousands of buildings means hundreds of thousands of calls — the main cost at mid zoom.
      //    Below lod.wallBatchPx the per-face shading is invisible anyway, so merge all walls
      //    into **one path, one fill** (using average brightness), roughly halving fill calls.
      if (hPx < lod.wallBatchPx) {
        const lum = lumSum / ne;
        ctx.beginPath();
        for (let e = 0; e < ne; e++) {
          const i = edges[e], j = i + 1;
          ctx.moveTo(sx[i], sy[i]);
          ctx.lineTo(sx[j], sy[j]);
          ctx.lineTo(topX(j), topY(j));
          ctx.lineTo(topX(i), topY(i));
          ctx.closePath();
        }
        ctx.fillStyle = 'rgb(' + Math.round(baseR * lum) + ','
                      + Math.round(baseG * lum) + ','
                      + Math.round(baseB * lum) + ')';
        ctx.fill();
      } else {
        for (let e = 0; e < ne; e++) {
          const i = edges[e], j = i + 1;
          const lum = rec.lum[i];
          ctx.beginPath();
          ctx.moveTo(sx[i], sy[i]);
          ctx.lineTo(sx[j], sy[j]);
          ctx.lineTo(topX(j), topY(j));
          ctx.lineTo(topX(i), topY(i));
          ctx.closePath();
          ctx.fillStyle = 'rgb(' + Math.round(baseR * lum) + ','
                        + Math.round(baseG * lum) + ','
                        + Math.round(baseB * lum) + ')';
          ctx.fill();
        }
      }

      // 3) Top faces (same perspective shift)
      ctx.beginPath();
      ctx.moveTo(topX(0), topY(0));
      for (let i = 1; i < n; i++) ctx.lineTo(topX(i), topY(i));
      ctx.closePath();
      ctx.fillStyle = 'rgb(' + Math.round(baseR * 1.10 + 16) + ','
                    + Math.round(baseG * 1.10 + 16) + ','
                    + Math.round(baseB * 1.10 + 16) + ')';
      ctx.fill();
      if (lod.stroke && hPx > 5 && (rec.maxX - rec.minX) > 4) {
        ctx.strokeStyle = 'rgba(46,60,78,0.45)';
        ctx.lineWidth = 0.6;
        ctx.stroke();
      }
    }
    flushBands();
    state.bldDrawMs = Math.round(performance.now() - tPrep);
    return k;
  }

  /* ======================================================== AMap basemap (optional) */
  function loadScript(urls, timeoutMs) {
    return new Promise((resolve, reject) => {
      if (!urls.length) return reject(new Error('没有可用地址'));
      const url = urls[0];
      const s = document.createElement('script');
      let done = false;
      const timer = setTimeout(() => {
        if (!done) { done = true; s.remove(); reject(new Error('超时: ' + url)); }
      }, timeoutMs || 8000);
      s.src = url;
      s.onload = () => { if (!done) { done = true; clearTimeout(timer); resolve(url); } };
      s.onerror = () => {
        if (done) return;
        clearTimeout(timer); s.remove();
        loadScript(urls.slice(1), timeoutMs).then(resolve, reject);
      };
      document.head.appendChild(s);
    });
  }

  async function tryLoadAmap(container, key, mapStyle, useSatellite) {
    if (!key) throw new Error('未配置高德 Key');
    if (!window.AMap) {
      // Official CDN only.
      // The local /static/vendor/amap.js used to be first in the list, but that file does not exist:
      // every load left a 404 in the console (the basemap still appeared via fallback),
      // pure "looks broken" noise, so it was removed.
      await loadScript([
        `https://webapi.amap.com/maps?v=2.0&key=${encodeURIComponent(key)}`,
      ], 15000);
    }
    if (!window.AMap) throw new Error('高德脚本未能加载');

    const div = document.createElement('div');
    div.id = 'amap-container';
    div.style.cssText = 'position:absolute;inset:0;z-index:0;';
    container.insertBefore(div, container.firstChild);

    // ★ AMap only handles "basemap + tilted ground perspective"; building volumes are drawn by us.
    //   Reason: AMap 3D buildings only appear at zoom ≥ 17, while this product's main view is
    //   district level (zoom 12–15) — at that scale AMap does not render volumes at all.
    //   Rather than wait for it, draw them ourselves: that also shares one projection with the wind field, for strict alignment.
    //
    // ★★ 2026-10-28 fix: **imagery is not a mapStyle but a satellite tile layer**.
    //   Previously "AMap imagery" was given `amap://styles/satellite`, which AMap does not recognize,
    //   so it rendered exactly like "AMap map" (found by user testing).
    //   Correct approach: `layers: [new AMap.TileLayer.Satellite()]` (add RoadNet on top for the road network).
    const mapOpts = {
      zoom: 12.5,
      center: [113.22, 23.10],
      viewMode: '3D',
      pitch: state.pitch,
      rotation: state.bearing,
      mapStyle: mapStyle || 'amap://styles/normal',
      showLabel: true,
    };
    if (useSatellite) {
      try {
        const layers = [new window.AMap.TileLayer.Satellite()];
        const RoadNet = window.AMap.TileLayer.RoadNet;
        if (RoadNet) layers.push(new RoadNet({ zooms: [3, 20] }));
        mapOpts.layers = layers;
        delete mapOpts.mapStyle;      // mapStyle is meaningless in imagery mode, remove it to avoid interference
        console.info('[map3d] 底图 = 高德卫星影像（TileLayer.Satellite）');
      } catch (e) {
        console.warn('[map3d] 卫星图层创建失败，退回普通底图', e);
      }
    }
    const map = new window.AMap.Map('amap-container', mapOpts);
    await new Promise((resolve) => {
      if (map.getStatus && map.getStatus() === 'complete') return resolve();
      map.on('complete', resolve);
      setTimeout(resolve, 3000);
    });

    // ★ Disable AMap's own building layer.
    //   Building volumes are drawn by us (see above); a second set rendered by AMap is pure duplicate cost:
    //   at high zoom over dense areas it is one of the main sources of frame drops (especially on low-end/integrated-GPU machines).
    //   setFeatures is an AMap JS API 2.0 interface; ignore it on older versions.
    try {
      if (typeof map.setFeatures === 'function') {
        map.setFeatures(['bg', 'road', 'point']);
        console.info('[map3d] 已关闭高德自带建筑图层（建筑由本地渲染器绘制）');
      }
    } catch (e) { /* ignore: interface missing or version difference */ }

    return map;
  }

  /** Detect whether the browser is using **software rendering** (i.e. hardware acceleration is off).
   *
   *  Why this deserves a dedicated hint: measured during drags, the main thread is dominated by **AMap's own 3D vector rendering**
   *  (~65%, while our own drawing is only 8–12%). If the browser falls back to software rendering such as
   *  SwiftShader / llvmpipe, this item becomes several times slower —
   *  users just feel "this site is laggy" without knowing the cause is in browser settings. */
  function detectSoftwareGL() {
    try {
      const c = document.createElement('canvas');
      const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
      if (!gl) return true;
      const ext = gl.getExtension('WEBGL_debug_renderer_info');
      const r = ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)) : '';
      return /swiftshader|software|llvmpipe|basic render/i.test(r);
    } catch (e) { return false; }
  }

  /* ---------------------------------------------------- Drag throttling
   *
   * 【Why we must do it ourselves】Measured: during a drag 65% of the main thread is taken by **AMap itself**
   * (our own drawing is only 8–12%), and it redraws the whole vector basemap **synchronously on every mousemove event**
   * — about 40 ms each. A real mouse produces 60–125 events per second,
   * 40 ms × 100/s = 4 seconds of work to finish within 1 second, so the main thread is inevitably saturated,
   * showing as "cannot drag, terrible frame drops" (not reproducible by dragging with synthetic events at 20 Hz).
   *
   * Approach: disable AMap's built-in drag and take over ourselves, **accumulating the delta and committing at a fixed rate**
   * (~22 times/s). AMap's redraw count is thus decoupled from the mouse event rate: a faster mouse only
   * accumulates pending, without amplifying AMap's cost. Deltas always go through containerToLngLat,
   * which is accurate with pitch/rotation too.
   */
  function installDragThrottle(container, map) {
    if (!map || !map.containerToLngLat || !map.setCenter) return;
    try { map.setStatus({ dragEnable: false }); } catch (e) { return; }

    const RATE_MIN_MS = 16;             // fastest about 60 Hz (2026-10-28: the old 45 ms/22 Hz was the source of sticky dragging)
    const RATE_MAX_MS = 260;            // slowest about 4 Hz (when the machine really cannot keep up)
    const BUDGET = 0.4;                 // max share of the main thread AMap may occupy
    let rateMs = RATE_MIN_MS;
    let dragging = false, lastX = 0, lastY = 0;
    let pendingX = 0, pendingY = 0, timer = 0;

    function flush() {
      timer = 0;
      if (!pendingX && !pendingY) return;
      const rect = container.getBoundingClientRect();
      const cx = rect.width / 2, cy = rect.height / 2;
      const dx = pendingX, dy = pendingY;
      pendingX = 0; pendingY = 0;
      const t0 = performance.now();
      try {
        const target = map.containerToLngLat(
          new window.AMap.Pixel(cx - dx, cy - dy));
        map.setCenter(target, true);     // true = jump immediately, no animation
      } catch (e) { /* version differences: ignore, stay functional */ }
      // Adaptive: treat this actual elapsed time as "the cost of one AMap redraw" and
      // derive the next interval from the budget — commit more often on fast machines, slow down automatically on slow ones,
      // keeping headroom on the main thread for rendering and compositing during drags.
      const cost = performance.now() - t0;
      if (cost > 1) {
        rateMs = Math.max(RATE_MIN_MS,
                          Math.min(RATE_MAX_MS, Math.round(cost * (1 / BUDGET - 1))));
      }
    }

    container.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      if (e.target && e.target.closest && e.target.closest('#view-orbit')) return;
      dragging = true;
      lastX = e.clientX; lastY = e.clientY;
      pendingX = 0; pendingY = 0;
    });
    const stop = () => {
      if (!dragging) return;
      dragging = false;
      if (timer) { clearTimeout(timer); flush(); }
    };
    window.addEventListener('mouseup', stop);
    window.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      pendingX += e.clientX - lastX;
      pendingY += e.clientY - lastY;
      lastX = e.clientX; lastY = e.clientY;
      if (!timer) timer = setTimeout(flush, rateMs);
    });
    // same for touch (single-finger drag)
    container.addEventListener('touchstart', (e) => {
      if (!e.touches.length) return;
      dragging = true;
      lastX = e.touches[0].clientX; lastY = e.touches[0].clientY;
      pendingX = 0; pendingY = 0;
    }, { passive: true });
    container.addEventListener('touchend', stop);
    container.addEventListener('touchmove', (e) => {
      if (!dragging || !e.touches.length) return;
      pendingX += e.touches[0].clientX - lastX;
      pendingY += e.touches[0].clientY - lastY;
      lastX = e.touches[0].clientX; lastY = e.touches[0].clientY;
      if (!timer) timer = setTimeout(flush, rateMs);
    }, { passive: true });
    state.dragThrottle = {
      get rateMs() { return rateMs; },
      get dragging() { return dragging; },
    };
    console.info('[map3d] 拖动已接管：位移按自适应频率提交（' + RATE_MIN_MS
                 + '–' + RATE_MAX_MS + ' ms），与鼠标事件率解耦');
  }

  /* ======================================================== View controller
   *
   * 3D globe control in the bottom-right corner: **a sphere drawn by us** (sphere + graticule + north marker).
   *   · drag left/right Δx → rotate Δx · k degrees of bearing around the current view center
   *   · drag up/down Δy → change Δy · k degrees of pitch (drag up = raise the view toward the distance)
   *   · double click / "reset" → back to pitch 50°, bearing 0°
   *
   * 【How the sphere orientation is computed】Treat the earth as a unit sphere (x=east, y=north, z=zenith). With view
   * pitch p and bearing b, the "world zenith" should project to screen
   * u = (sin p·sin b, −sin p·cos b, cos p) (screen y pointing down).
   * Find a rotation taking (0,0,1) to u, rotate the whole graticule and orthographically project it:
   * at pitch 0 it looks straight down from the north pole (the pole is at the center), and bearing changes rotate the graticule
   * in the same direction as the gesture. The bearing sign follows AMap's "clockwise rotation" convention.
   *
   * 【Why it must be a "relative delta" rather than an "absolute position"】
   * The old implementation **mapped the knob position absolutely** to angles: pitch = distance of the knob from the center,
   * bearing = direction of the knob from the center. As a result the view "jumped" to the cursor on mouse down —
   * slightly away from the center and pitch shot to 70°, bearing spun in circles: extremely sensitive and uncontrollable.
   * Now only the start point is recorded on press and afterwards **only deltas are accumulated**: the amount dragged is the amount turned,
   * drag direction and rotation direction correspond strictly, like turning a ball with your hand.
   */
  function createOrientationWidget(container, map) {
    const old = document.getElementById('view-orbit');
    if (old) old.remove();

    const box = document.createElement('div');
    box.id = 'view-orbit';
    box.className = 'view-orbit';
    box.innerHTML =
      '<div class="vo-label">视角</div>'
      + '<canvas class="vo-ball" id="vo-ball" width="108" height="108"></canvas>'
      + '<div class="vo-readout" id="vo-readout">俯仰 50° · 方位 0°</div>'
      + '<button class="vo-reset" id="vo-reset">复位</button>';
    container.appendChild(box);

    const ball = box.querySelector('#vo-ball');
    const readout = box.querySelector('#vo-readout');
    const bctx = ball.getContext('2d');

    // Sensitivity (degrees/pixel): ball diameter 108 px; a full horizontal screen swipe is about 400° of bearing,
    // vertically about 200° of pitch (pitch is clamped to 0–PITCH_MAX_DEG). Increase these two values for higher sensitivity.
    const PITCH_MIN = 0, PITCH_MAX = PITCH_MAX_DEG, PITCH_HOME = 50;
    const DEG_PER_PX_PITCH = 0.5;
    const DEG_PER_PX_BEARING = 1.0;

    const SIZE = 108;
    let ballDpr = 0;
    function fitBallCanvas() {
      const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
      if (ballDpr !== dpr) {
        ballDpr = dpr;
        ball.width = Math.round(SIZE * dpr);
        ball.height = Math.round(SIZE * dpr);
      }
      bctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    /** Build the rotation that "takes the world zenith to the current view direction" (Rodrigues),
     *  returning a function that maps world coords (x east, y north, z zenith) to screen coords (x right, y down, z toward viewer). */
    function makeRotation(pitchDeg, bearingDeg) {
      const p = pitchDeg * Math.PI / 180, b = bearingDeg * Math.PI / 180;
      const sp = Math.sin(p), cp = Math.cos(p);
      // the world zenith should project to u (screen coords, y down → negative u.y means above the center)
      const ux = sp * Math.sin(b), uy = -sp * Math.cos(b);
      let ax = -uy, ay = ux, az = 0;                 // (0,0,1) × u
      const al = Math.hypot(ax, ay, az);
      if (al < 1e-6) return (x, y, z) => [x, y, z];  // pitch 0: no rotation
      ax /= al; ay /= al; az /= al;
      const c = Math.cos(p), s = Math.sin(p), t = 1 - c;
      return (x, y, z) => [
        (c + ax * ax * t) * x + (ax * ay * t - az * s) * y + (ax * az * t + ay * s) * z,
        (ay * ax * t + az * s) * x + (c + ay * ay * t) * y + (ay * az * t - ax * s) * z,
        (az * ax * t - ay * s) * x + (az * ay * t + ax * s) * y + (c + az * az * t) * z,
      ];
    }

    function drawBall() {
      fitBallCanvas();
      const R = SIZE / 2 - 6, cx = SIZE / 2, cy = SIZE / 2;
      bctx.clearRect(0, 0, SIZE, SIZE);

      // Sphere body: radial gradient fakes lighting, edges slightly brighter for a 3D feel
      const g = bctx.createRadialGradient(cx - R * 0.35, cy - R * 0.42, R * 0.12,
                                          cx, cy, R * 1.05);
      g.addColorStop(0, '#41607f');
      g.addColorStop(0.55, '#21364b');
      g.addColorStop(1, '#0c141d');
      bctx.beginPath();
      bctx.arc(cx, cy, R, 0, Math.PI * 2);
      bctx.fillStyle = g;
      bctx.fill();
      bctx.lineWidth = 1.2;
      bctx.strokeStyle = 'rgba(150,190,230,0.5)';
      bctx.stroke();

      const rot = makeRotation(state.pitch, state.bearing);
      const D2R = Math.PI / 180;
      const seg = (x1, y1, z1, x2, y2, z2, emphasize) => {
        const a = rot(x1, y1, z1), b2 = rot(x2, y2, z2);
        const d = (a[2] + b2[2]) / 2;
        if (d < -0.12) return;                     // skip the back side (the sphere hides it)
        const alpha = emphasize ? 0.7 : 0.18 + 0.42 * Math.max(0, d);
        bctx.beginPath();
        bctx.moveTo(cx + a[0] * R, cy + a[1] * R);
        bctx.lineTo(cx + b2[0] * R, cy + b2[1] * R);
        bctx.strokeStyle = 'rgba(160,205,255,' + alpha.toFixed(3) + ')';
        bctx.lineWidth = emphasize ? 1.2 : 0.9;
        bctx.stroke();
      };
      // Parallels (equator highlighted)
      for (let lat = -60; lat <= 60; lat += 30) {
        const rr = Math.cos(lat * D2R), z = Math.sin(lat * D2R);
        for (let lon = 0; lon < 360; lon += 12) {
          const a0 = lon * D2R, a1 = (lon + 12) * D2R;
          seg(rr * Math.cos(a0), rr * Math.sin(a0), z,
              rr * Math.cos(a1), rr * Math.sin(a1), z, lat === 0);
        }
      }
      // Meridians
      for (let lon = 0; lon < 360; lon += 30) {
        const c0 = Math.cos(lon * D2R), s0 = Math.sin(lon * D2R);
        for (let lat = -90; lat < 90; lat += 12) {
          const p0 = lat * D2R, p1 = (lat + 12) * D2R;
          seg(c0 * Math.cos(p0), s0 * Math.cos(p0), Math.sin(p0),
              c0 * Math.cos(p1), s0 * Math.cos(p1), Math.sin(p1), false);
        }
      }

      // North marker = where the world zenith lands in the current view
      const np = rot(0, 0, 1);
      if (np[2] > 0) {
        const nx = cx + np[0] * R, ny = cy + np[1] * R;
        bctx.beginPath();
        bctx.arc(nx, ny, 5, 0, Math.PI * 2);
        bctx.fillStyle = '#ffd166';
        bctx.fill();
        bctx.strokeStyle = 'rgba(12,20,29,0.85)';
        bctx.lineWidth = 1;
        bctx.stroke();
        bctx.font = 'bold 7px system-ui, "Microsoft YaHei", sans-serif';
        bctx.fillStyle = '#0c141d';
        bctx.textAlign = 'center';
        bctx.textBaseline = 'middle';
        bctx.fillText('N', nx, ny + 0.5);
      }
    }

    function render() {
      drawBall();
      readout.textContent = `俯仰 ${Math.round(state.pitch)}°`
                          + ` · 方位 ${Math.round(state.bearing)}°`;
    }

    function apply() {
      // ★ Mark "the view is driven by us for this short period".
      //   Reason: AMap setPitch / setRotation are **animated**; during the animation they fire
      //   pitchchange / rotatechange continuously, and sync() reads the map's **intermediate values** back
      //   over state — so the target just set is immediately taken over, showing as
      //   ① state bouncing back repeatedly while dragging, extremely unstable feel; ② "reset" stopping halfway
      //   (measured after reset: pitch 56°/bearing 49° instead of 50°/0°).
      //   Approach here: ignore pitch/bearing read-back while driving (center and zoom still sync as usual).
      state.drivingView = true;
      clearTimeout(state.driveTimer);
      state.driveTimer = setTimeout(() => { state.drivingView = false; }, 700);
      const vp = state.viewport;
      state.pitch = clampPitch(state.pitch);      // clamp uniformly, do not let state exceed the basemap
      if (vp && vp.kind === 'mercator') {
        // no-basemap mode: rotation and pitch are handled by our own projection
        vp.rot = state.bearing * Math.PI / 180;
        vp.pitchScale = Math.max(0.3, Math.cos(state.pitch * Math.PI / 180));
      } else if (map && map.setPitch) {
        try {
          // ★ Second argument true = **apply immediately, no animation**.
          //   AMap setPitch/setRotation animate by default and interpolate linearly between the two angles:
          //   going from 359° to 1° it takes the "long way" of −358°, which looks like
          //   "I turned 30° right but it turned 330° left". Immediate application has no interpolation.
          map.setPitch(state.pitch, true);
          map.setRotation(state.bearing, true);
        } catch (e) { /* version differences: ignore */ }
      }
      render();
      scheduleDraw();
    }

    // Drag interaction: relative deltas, the amount dragged is the amount turned (mouse and touch)
    let dragging = false, lastX = 0, lastY = 0;
    function beginDrag(x, y) { dragging = true; lastX = x; lastY = y; }
    function moveDrag(x, y) {
      if (!dragging) return;
      const dx = x - lastX, dy = y - lastY;
      lastX = x; lastY = y;
      if (!dx && !dy) return;
      state.pitch = Math.max(PITCH_MIN, Math.min(PITCH_MAX,
        state.pitch - dy * DEG_PER_PX_PITCH));
      state.bearing = ((state.bearing + dx * DEG_PER_PX_BEARING) % 360 + 360) % 360;
      apply();
    }
    const endDrag = () => { dragging = false; };

    ball.addEventListener('mousedown', (e) => { beginDrag(e.clientX, e.clientY); e.preventDefault(); });
    window.addEventListener('mouseup', endDrag);
    window.addEventListener('mousemove', (e) => moveDrag(e.clientX, e.clientY));
    ball.addEventListener('touchstart', (e) => {
      if (e.touches.length) { beginDrag(e.touches[0].clientX, e.touches[0].clientY); e.preventDefault(); }
    }, { passive: false });
    ball.addEventListener('touchmove', (e) => {
      if (e.touches.length) { moveDrag(e.touches[0].clientX, e.touches[0].clientY); e.preventDefault(); }
    }, { passive: false });
    ball.addEventListener('touchend', endDrag);

    box.querySelector('#vo-reset').addEventListener('click', () => {
      state.pitch = PITCH_HOME; state.bearing = 0; apply();
    });
    ball.addEventListener('dblclick', () => {
      state.pitch = PITCH_HOME; state.bearing = 0; apply();
    });

    // Wheel: scrolling on the ball changes **pitch** (view angle), not basemap zoom.
    //   · stopPropagation is required: the ball lives in container, otherwise it bubbles to
    //     container's wheel → becomes zoom in/out (buildings get "stretched").
    //   · deltaMode: 0=pixels, 1=lines, 2=pages; convert to pixels then multiply by sensitivity.
    //   · scroll up (deltaY<0) → raise the view (pitch increases); scroll down → closer to top-down.
    const DEG_PER_PX_WHEEL = 0.05;
    box.addEventListener('wheel', (e) => {
      const unit = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? 100 : 1);
      const d = (e.deltaY || 0) * unit;
      if (!d) return;
      e.preventDefault();
      e.stopPropagation();
      state.pitch = clampPitch(state.pitch - d * DEG_PER_PX_WHEEL);
      apply();
    }, { passive: false });
    box.title = '滚轮：调俯仰 · 拖动：转方位/俯仰 · 双击：复位';

    render();
    return { render, apply };
  }

  /* ======================================================== Interaction without a basemap */
  /** Remember the current observation position. The map is rebuilt when switching basemaps; this restores it **seamlessly**
   *  rather than resetting the user's adjusted position (explicit user request). */
  function rememberView() {
    const vp = state.viewport;
    if (!vp) return;
    state.lastView = {
      center: [vp.center[0], vp.center[1]],
      zoom: vp.zoom,
      pitch: state.pitch,
      bearing: state.bearing,
    };
  }

  function bindManualInteraction(container, vp) {
    let dragging = false, lastX = 0, lastY = 0;
    container.addEventListener('mousedown', (e) => {
      dragging = true; lastX = e.clientX; lastY = e.clientY;
      container.style.cursor = 'grabbing';
      // ★ Mark "interacting", consistent with AMap mode: lower draw rate + less detail.
      //   The old implementation called draw() directly on every mousemove here — full redraws with no throttling at all;
      //   a real mouse produces hundreds of events per second = hundreds of redraws, the root cause of "laggy even without a basemap".
      state.interacting = true;
      clearTimeout(state.interactTimer);
      startInteractLoop();
    });
    window.addEventListener('mouseup', () => {
      if (!dragging) return;
      dragging = false; container.style.cursor = '';
      state.interactTimer = setTimeout(() => {
        state.interacting = false;
        scheduleDraw();
      }, 260);
    });
    window.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      const dx = e.clientX - lastX, dy = e.clientY - lastY;
      lastX = e.clientX; lastY = e.clientY;
      const s = vp.scale();
      // Convert the screen delta back to a "non-rotated / non-squashed" world direction,
      // otherwise after rotation or pitch the drag direction will not match the finger
      let dxw = dx, dyw = dy;
      if (vp.rot) {
        const c = Math.cos(-vp.rot), sn = Math.sin(-vp.rot);
        const tx = dx * c - dy * sn;
        dyw = dx * sn + dy * c;
        dxw = tx;
      }
      dyw /= (vp.pitchScale || 1);
      const wx = lonToWorldX(vp.center[0], s) - dxw;
      const wy = latToWorldY(vp.center[1], s) - dyw;
      vp.center = [worldXToLon(wx, s), worldYToLat(wy, s)];
      scheduleDraw();          // throttled draw (was draw(), a full redraw per event)
      rememberView();
    });
    container.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = container.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const before = vp.unproject(mx, my);
      vp.zoom = Math.max(9, Math.min(20, vp.zoom - e.deltaY * 0.0015));
      const after = vp.unproject(mx, my);
      vp.center = [vp.center[0] + (before[0] - after[0]),
                   vp.center[1] + (before[1] - after[1])];
      state.interacting = true;
      clearTimeout(state.interactTimer);
      state.interactTimer = setTimeout(() => {
        state.interacting = false; scheduleDraw();
      }, 260);
      scheduleDraw();
      startInteractLoop();
      rememberView();
    }, { passive: false });
  }

  /* ======================================================== Init */
  async function init(container, opts) {
    const onStatus = opts.onStatus || (() => {});
    state.onStatus = onStatus;      // the render backend (WebGL tile loading) also needs to report progress
    // Diagnostic layer: ?diag=1 or Map3D.diag(true) in the console; remembered in localStorage across reloads
    try {
      const q = new URLSearchParams(location.search).get('diag');
      state.diag = (q === '1') || (localStorage.getItem('lw.diag') === '1');
    } catch (e) { state.diag = false; }
    state.requestDraw = scheduleDraw;  // async tile load completion must be able to request a redraw
    // keep the observation position when switching basemaps (see rememberView)
    const keep = (opts.preserveView !== false) ? state.lastView : null;
    state.host = container;
    state.loadErrors = [];

    // ★ Old canvas must be dropped on re-init (basemap switch).
    //   app.js reinitMap() first clears the host with host.innerHTML='' — the old canvas
    //   is still on state but no longer in the document, and ensureCanvas() returns early
    //   because state.canvas is non-null — so all later drawing goes to that invisible old canvas.
    //   Measured symptom: switching to "no basemap" left the whole map blank.
    state.canvas = null;
    state.ctx = null;
    state.amap = null;
    state.hasBasemap = false;
    state.useAmap3D = false;
    state.pxPerMeterRows = null;

    const vp = createViewport();
    state.viewport = vp;
    ensureCanvas();

    /* 【2026-12-03】Render backend (P0): canvas2d or webgl, see renderer.js.
     * Only canvas2d is implemented now; requesting webgl falls back automatically, no functional impact.
     * The interface is fixed as frame(ctx, vp, rect, state) → {cells,buildings,trees,ms};
     * the P2 WebGL backend only needs to implement the same method to replace drawing wholesale, with no changes here. */
    if (window.Renderer) {
      const pick = window.Renderer.resolve();
      state.backendName = pick.kind;
      state.backendWhy = pick.why;
      state.gpuInfo = pick.cap;
      const hooks = {
        drawCells: drawCells, drawBuildings: drawBuildings, drawTrees: drawTrees,
        /* Fallback on WebGL context loss: dispose the GL backend, rebuild canvas2d, redraw immediately.
         * Also let renderer remember that this machine uses canvas2d from now on, avoiding a failure on every map open. */
        onLost: () => {
          try {
            if (state.backend && state.backend.dispose) state.backend.dispose();
            const glCv = document.getElementById('gl-canvas');
            if (glCv && glCv.parentNode) glCv.parentNode.removeChild(glCv);
            state.backend = window.Renderer.create('canvas2d', hooks, container);
            state.backendName = 'canvas2d';
            state.backendWhy = 'context-lost';
            window.Renderer.fail('context-lost');
            scheduleDraw();
          } catch (e) {
            console.warn('[map3d] 回退 canvas2d 失败：', e && e.message);
          }
        },
      };
      state.backend = window.Renderer.create(pick.kind, hooks, container);
      console.info('[map3d] 渲染后端 =', pick.kind, '(', pick.why, ')',
                   pick.cap && pick.cap.renderer ? '| ' + pick.cap.renderer : '');
    } else {
      state.backendName = 'canvas2d';
      state.backendWhy = 'no-renderer';
    }

    let map = null;
    if (opts.amapKey) {
      try {
        map = await tryLoadAmap(container, opts.amapKey, opts.mapStyle, !!opts.satellite);
        state.amap = map;
        vp.kind = 'amap';
        vp.amap = map;
        state.hasBasemap = true;
        // ★ 2026-10-28: prefer mounting the building canvas as AMap.CustomLayer — AMap then calls draw()
        //   inside **its own render frame**, so buildings and basemap composite in the same frame, eliminating the "half-beat lag".
        //   If that fails (old version/no such API), fall back to the plain overlay canvas.
        //   Use ?cl=0 to force the old mode for A/B.
        // ★ 2026-10-28: **do not** use CustomLayer by default.
        //   On-device feedback: when mounted on CustomLayer, AMap **does not call render()** during a drag
        //   (it only pans its own layer canvas), so buildings/wind field **do not move at all** during the drag
        //   and only catch up on release — worse than before. Switch to "overlay canvas + self-driven rAF loop" (see startInteractLoop),
        //   so redraw no longer depends on any AMap callback and drags hold 30~60 fps.
        //   `?cl=1` switches back to CustomLayer for A/B.
        const wantCL = new URLSearchParams(location.search).get('cl') === '1';
        let clOK = false;
        if (wantCL && window.AMap && window.AMap.CustomLayer) {
          try {
            // Hand it to AMap: remove it from the host first (otherwise we get "overlay canvas + layer" twice)
            if (state.canvas.parentNode) state.canvas.parentNode.removeChild(state.canvas);
            const layer = new window.AMap.CustomLayer(state.canvas, {
              zIndex: 130, zooms: [3, 20],
            });
            layer.render = () => {
              if (state.suspendDraw) return;
              // Same throttling: ≤30 fps while interacting, ≤25 fps when idle, avoiding saturating the main thread
              const now = performance.now();
              const gap = state.interacting
                ? Math.max(MIN_DRAW_INTERVAL_INTERACT, state.interactGap || 0)
                : MIN_DRAW_INTERVAL;
              if (now - state.lastDraw < gap) return;
              state.lastDraw = now;
              try { draw(); } catch (e) { /* a single frame error must not take down the basemap */ }
            };
            map.add(layer);
            state.customLayer = layer;
            clOK = true;
            console.info('[map3d] 建筑层已挂到 AMap.CustomLayer（与底图同帧渲染）');
          } catch (e) {
            console.warn('[map3d] CustomLayer 挂载失败，退回覆盖画布', e);
          }
        }
        if (!clOK) container.appendChild(state.canvas);   // fallback: canvas over the basemap
        const sync = () => {
          const c = map.getCenter();
          vp.center = [c.getLng(), c.getLat()];
          vp.zoom = map.getZoom();
          try {
            // do not read back pitch/bearing while the view is driven by us (see apply())
            if (map.getPitch && !state.drivingView) state.pitch = map.getPitch();
            if (map.getRotation && !state.drivingView) state.bearing = map.getRotation();
          } catch (e) { /* ignore */ }
          // Mark "interacting": draw at low detail during drag/zoom (see drawBuildings),
          // and restore full quality with one redraw 260 ms after it stops.
          state.interacting = true;
          clearTimeout(state.interactTimer);
          state.interactTimer = setTimeout(() => {
            state.interacting = false;
            scheduleDraw();
          }, 260);
          rememberView();
          scheduleDraw();
          startInteractLoop();
        };
        ['mapmove', 'move', 'zoom', 'moveend', 'zoomend', 'zoomchange',
         'rotatechange', 'pitchchange'].forEach((ev) => {
          try { map.on(ev, sync); } catch (e) { /* event name may not exist */ }
        });
        sync();

        // ★ Seamless basemap switch: restore the previously adjusted observation position, do not reset
        if (keep) {
          try {
            map.setCenter(new window.AMap.LngLat(keep.center[0], keep.center[1]), true);
            map.setZoom(keep.zoom, true);
            map.setPitch(keep.pitch, true);
            map.setRotation(keep.bearing, true);
          } catch (e) { /* version differences: ignore */ }
          state.pitch = keep.pitch;
          state.bearing = keep.bearing;
          sync();
          console.info('[map3d] 已恢复切换前的观察位置',
                       keep.center, keep.zoom, keep.pitch + '°', keep.bearing + '°');
        }

        // view controller
        state.orbit = createOrientationWidget(container, map);

        // take over dragging and commit deltas at a fixed rate (see installDragThrottle)
        installDragThrottle(container, map);

        // Buildings are always drawn by this renderer (see tryLoadAmap).
        // useAmap3D only records "whether the basemap supports pitch" and no longer turns off self-drawn buildings.
        state.useAmap3D = false;
        // Also probe once whether the browser is using software rendering; the result is shown on the page
        state.softwareGL = detectSoftwareGL();
        if (state.softwareGL) {
          console.warn('[map3d] 浏览器疑似软件渲染（未启用硬件加速），'
                       + '高德底图会明显拖慢拖动帧率');
        }
        console.info('[map3d] 建筑由本地渲染器绘制，垂直放大 ×'
                     + state.heightExag);

        onStatus('高德底图已加载');
      } catch (e) {
        state.loadErrors.push('高德底图：' + e.message);
        console.warn('[map3d] 高德底图不可用，改用自带投影：', e.message);
        onStatus('底图不可用，已切换为无底图模式（风场照常显示）');
      }
    } else {
      onStatus('未配置高德 Key，使用无底图模式');
    }

    if (!state.hasBasemap) {
      vp.kind = 'mercator';
      bindManualInteraction(container, vp);
      state.orbit = createOrientationWidget(container, null);
      if (keep) {
        // seamless switch: keep the previous center/zoom/pitch/bearing and do not re-fit the view
        vp.center = [keep.center[0], keep.center[1]];
        vp.zoom = keep.zoom;
        state.pitch = keep.pitch;
        state.bearing = keep.bearing;
        state.orbit.apply();
      } else {
        state.orbit.apply();
        fitToDomainFromMeta();
      }
      draw();
    }

    // No-basemap mode: make the canvas background white — the dark background is too close to the lowest wind level dark blue,
    // making "no data" and "low wind speed" indistinguishable; a white background shows missing data at a glance.
    const wrap = container.parentElement;
    if (wrap) wrap.classList.toggle('no-basemap', !state.hasBasemap);

    console.info('[map3d] 初始化完成 | 底图 =', state.hasBasemap,
                 '| 错误 =', state.loadErrors);
    return true;
  }

  function fitToDomainFromMeta() {
    const meta = state.gridMeta;
    const vp = state.viewport;
    if (!meta || !vp) return;
    const gcj = useGcj();
    const dl = gcj && meta.gcj_dlon ? meta.gcj_dlon[0] : 0;
    const dt = gcj && meta.gcj_dlat ? meta.gcj_dlat[0] : 0;
    const w = meta.west + dl, e = meta.east + dl;
    const s = meta.south + dt, n = meta.north + dt;
    vp.center = [(w + e) / 2, (s + n) / 2];
    const rect = state.host.getBoundingClientRect();
    const spanLon = e - w;
    const zLon = Math.log2(rect.width / (TILE * spanLon / 360));
    const yN = latToWorldY(n, 1), yS = latToWorldY(s, 1);
    // Pitch vertically compresses the ground (pitchScale = cos(pitch)),
    // so it must be included when fitting, otherwise a large empty area appears at the top/bottom of the viewport.
    const zLat = Math.log2(rect.height /
      (TILE * (yS - yN) * Math.max(0.3, vp.pitchScale || 1)));
    vp.zoom = Math.max(9, Math.min(18, Math.min(zLon, zLat) - 0.1));
  }

  /* ======================================================== Public interface */
  function render() { draw(); }
  function redraw() { draw(); }

  function fitToDomain() {
    if (state.hasBasemap && state.amap) {
      const meta = state.gridMeta;
      if (!meta) return;
      const dl = meta.gcj_dlon ? meta.gcj_dlon[0] : 0;
      const dt = meta.gcj_dlat ? meta.gcj_dlat[0] : 0;
      const w = meta.west + dl, e = meta.east + dl;
      const s = meta.south + dt, n = meta.north + dt;
      try {
        // After pitch the ground view grows and the domain looks smaller: **narrow** the bounds (equivalent to zooming in).
        // ⚠️ Do not use setZoom(getZoom()+0.55): that adds again on every fit,
        //    measured zoom climbing from 12.8 to 15.2 after a few fits.
        //    Narrowing the bounds is idempotent.
        const cx = (w + e) / 2, cy = (s + n) / 2;
        const k = state.pitch > 15 ? 0.74 : 1.0;
        const hw = (e - w) / 2 * k, hh = (n - s) / 2 * k;
        // Push the center a bit further south: the view looks north, so the tilted city volumes land in the upper-middle part
        const shift = (n - s) * 0.06;
        state.amap.setBounds(new window.AMap.Bounds(
          new window.AMap.LngLat(cx - hw, cy - hh - shift),
          new window.AMap.LngLat(cx + hw, cy + hh - shift)));
      } catch (err) { console.warn('[map3d] setBounds 失败', err); }
    } else {
      fitToDomainFromMeta();
    }
    draw();
  }

  function setHoverCallback(cb) { state.hoverCb = cb; }
  function setDrawCallback(cb) { state.drawCb = cb; }
  function toggleBuildings(v) { state.showBuildings = v; scheduleDraw(); }
  function toggleWind(v) { state.showWind = v; scheduleDraw(); }
  function toggleTrees(v) { state.showTrees = v; scheduleDraw(); }
  function treeCount() { return state.trees ? state.trees.length : 0; }

  /** Set render quality. With many cells, raise the minimum pixel size per cell to save compute. */
  function setMaxCells(n) {
    state.maxCells = n;
    scheduleDraw();
  }

  /** Screen pixels → grid value at that point (for hover).
   *  The frontend holds the full data and looks it up directly, no network request needed. */
  function pickAt(px, py) {
    const meta = state.gridMeta;
    const vp = state.viewport;
    if (!meta || !state.gridData || !vp) return null;
    const [lon, lat] = vp.unproject(px, py);

    let useLon = lon, useLat = lat;
    const w = meta.width, h = meta.height;
    const sp = cellSpacing(meta);

    if (useGcj() && meta.gcj_dlon && meta.gcj_dlat) {
      const jG = Math.max(0, Math.min(h - 1,
        Math.round((meta.north - lat) / sp.lat - 0.5)));
      const iG = Math.max(0, Math.min(w - 1,
        Math.round((lon - meta.west) / sp.lon - 0.5)));
      useLon = lon - meta.gcj_dlon[iG];
      useLat = lat - meta.gcj_dlat[jG];
    }

    const mp = makeGridMapper(meta);
    const ij = mp.ij(useLon, useLat, [0, 0]);
    const i = Math.floor(ij[0]);
    const j = Math.floor(ij[1]);
    if (i < 0 || i >= w || j < 0 || j >= h) return null;
    const v = state.gridData[j * w + i];
    if (!Number.isFinite(v)) return null;
    return { hws: v, gust: v * state.gustFactor, i, j };
  }

  function info() {
    return {
      backend: state.backendName || 'canvas2d',
      backendWhy: state.backendWhy || '',
      gpu: (state.gpuInfo && state.gpuInfo.renderer) || '',
      backendInfo: (state.backend && state.backend.info) ? state.backend.info() : null,
      hasBasemap: state.hasBasemap,
      useAmap3D: state.useAmap3D,
      hasGrid: !!state.gridData,
      hasBuildings: !!state.buildings,
      nCells: state.gridMeta ? state.gridMeta.stats.n_cells_valid : 0,
      nBuildings: state.buildings ? state.buildings.n_exported : 0,
      drawnCells: state.drawnCells,
      drawnBlocks: state.drawnBlocks,
      drawnBuildings: state.drawnBuildings,
      drawnTrees: state.drawnTrees || 0,
      showWind: state.showWind,
      showBuildings: state.showBuildings,
      zoom: state.viewport ? state.viewport.zoom : null,
      pitch: Math.round(state.pitch),
      bearing: Math.round(state.bearing),
      heightExag: state.heightExag,
      lod: state.lod ? state.lod.key : null,
      exag: state.lod ? state.lod.exag : state.heightExag,
      dynScale: Math.round(state.dynScale * 100) / 100,
      frameEmaMs: Math.round(state.frameEma || 0),
      bldBudgetCut: state.bldBudgetCut || 0,
      drawCount: state.drawCount || 0,
      smearCount: state.smearCount || 0,
      interactGap: Math.round(state.interactGap || 0),
      backValid: !!state.backValid,
      softwareGL: !!state.softwareGL,
      perf: state.perf || null,
      interacting: !!state.interacting,
      errors: state.loadErrors.slice(),
    };
  }

  return {
    init, render, redraw, loadGrid, loadBuildings, loadTrees,
    setLegend, setHoverCallback, setDrawCallback, fitToDomain, pickAt,
    toggleBuildings, toggleWind, toggleTrees, pickTree, treeCount, setMaxCells, info,
    redrawAll: draw,
    /* ---- View control ----
     * The top-down constraint was added for the box selection of "community fine calculation" (that feature is gone),
     * but getView/setView are still in use (the top view controls read the current pitch/bearing).
     */
    getView: () => ({ pitch: state.pitch, bearing: state.bearing }),

    /** Debug: place **AMap's own** Marker on the map and compare it with our projection.
     *  Used to judge "whether AMap rendering under pitch agrees with its own lngLatToContainer".
     *  Returns both screen coordinates and their difference (px). */
    markerProbe: (lon, lat) => {
      const m = state.amap;
      const vp = state.viewport;
      if (!m || !vp) return { error: 'no-map' };
      try {
        const mk = new window.AMap.Marker({
          position: new window.AMap.LngLat(lon, lat),
          map: m,
          content: '<div style="width:10px;height:10px;background:#00ff88;'
                 + 'border-radius:50%;box-shadow:0 0 0 2px #003;"></div>',
          offset: new window.AMap.Pixel(-5, -5),
        });
        const hostRect = state.host.getBoundingClientRect();
        const el = mk.dom || mk.getContent && mk.getContent();
        let mr = null;
        if (el && el.getBoundingClientRect) {
          const b = el.getBoundingClientRect();
          mr = { x: b.x + b.width / 2 - hostRect.x, y: b.y + b.height / 2 - hostRect.y };
        }
        const ours = vp.project(lon, lat);
        setTimeout(() => { try { m.remove(mk); } catch (e) {} }, 3000);
        return { ours: { x: Math.round(ours.x), y: Math.round(ours.y) },
                 marker: mr ? { x: Math.round(mr.x), y: Math.round(mr.y) } : null,
                 delta: mr ? { dx: Math.round(mr.x - ours.x),
                               dy: Math.round(mr.y - ours.y) } : null,
                 pitch: Math.round(state.pitch), zoom: Math.round(vp.zoom * 100) / 100 };
      } catch (e) { return { error: String(e).slice(0, 120) }; }
    },

    diag: (on) => {
      state.diag = !!on;
      try { localStorage.setItem('lw.diag', on ? '1' : '0'); } catch (e) {}
      scheduleDraw();
      return state.diag;
    },

    /** Debug: with a basemap, compare the pixel error of the "affine approximation" against "per-point lngLatToContainer".
     *  Samples an n×n grid inside the viewport and returns max/mean error (px). Normally it should be < 1 px;
     *  a larger value means the local linearity assumption fails at that zoom, so reduce the sampling step or add sample points. */
    projProbe: (n) => {
      n = n || 5;
      const vp = state.viewport;
      if (!vp || !(vp.kind === 'amap' && vp.amap)) return { error: 'not-amap' };
      if (!vp._aff) return { error: 'no-affine' };
      const b = vp.bounds();
      let maxE = 0, sumE = 0, cnt = 0;
      for (let i = 0; i < n; i++) {
        for (let j = 0; j < n; j++) {
          const lon = b.west + (b.east - b.west) * (i / (n - 1));
          const lat = b.south + (b.north - b.south) * (j / (n - 1));
          const a = vp.project(lon, lat);
          let p;
          try { p = vp.amap.lngLatToContainer(new window.AMap.LngLat(lon, lat)); }
          catch (e) { continue; }
          const e = Math.hypot(a.x - p.x, a.y - p.y);
          maxE = Math.max(maxE, e);
          sumE += e;
          cnt++;
        }
      }
      return { n: cnt, maxPx: Math.round(maxE * 100) / 100,
               meanPx: cnt ? Math.round(sumE / cnt * 100) / 100 : 0,
               zoom: Math.round(vp.zoom * 100) / 100 };
    },
    /** Zoom around a **container pixel point** (factor>0 zooms in / factor<0 zooms out), keeping the feature under that point fixed.
     *
     *  ⚠️ Two measured pitfalls (do not repeat them):
     *  ① The **4th argument** of `setZoomAndCenter(zoom, center, true, new AMap.Pixel(x,y))` **is ignored by AMap**
     *     — measured anchor drift of ~1200 px, i.e. it zoomed to the "old center" every time.
     *  ② Computing the anchor lon/lat with `containerToLngLat` and then scaling the offset by `2^Δzoom` with an **analytic formula
     *     also does not match** (drift ~165 px) — it assumes the basemap is an ideal Mercator, which it is not.
     *
     *  Correct approach (measured drift **0 px**): use only the 2-argument form and compute the new center ourselves —
     *    using the **local ratio** of "lon/lat per pixel" in the same coordinate system (sample 100 px each way near the center),
     *    after zooming by N levels, keeping the feature under pixel point P fixed requires moving the center by
     *        (P − center) · (1 − 2^-N)   pixels
     *    (derivation: the offset of P from the center becomes ×2^-N after zoom, and the difference to restore is ×(1−2^-N))
     */
    zoomAtPixel: (px, py, factor) => {
      const map = state.amap;
      const host = state.host;
      if (!map || !host || !window.AMap) return null;
      const cur = map.getZoom();
      const next = Math.max(10, Math.min(19, cur + (factor || 0)));
      if (Math.abs(next - cur) < 0.01) return cur;
      const c = map.getCenter();
      const cp = map.lngLatToContainer(new window.AMap.LngLat(c.getLng(), c.getLat()));
      // Local ratio: sample 100 px in both directions near the center to avoid nonlinearity
      const p0 = map.containerToLngLat(new window.AMap.Pixel(cp.x, cp.y));
      const p1 = map.containerToLngLat(new window.AMap.Pixel(cp.x + 100, cp.y));
      const p2 = map.containerToLngLat(new window.AMap.Pixel(cp.x, cp.y + 100));
      const dLonPerPx = (p1.getLng() - p0.getLng()) / 100;
      const dLatPerPx = (p2.getLat() - p0.getLat()) / 100;   // already includes the negative sign
      if (!isFinite(dLonPerPx) || !isFinite(dLatPerPx)) return cur;
      const k = 1 - Math.pow(2, cur - next);                 // = 1 − 2^-N
      const newC = new window.AMap.LngLat(
        c.getLng() + (px - cp.x) * k * dLonPerPx,
        c.getLat() + (py - cp.y) * k * dLatPerPx);
      try {
        map.setZoomAndCenter(next, newC, true);
      } catch (e) {
        return cur;                                          // version differences: ignore
      }
      scheduleDraw();
      return next;
    },
    setView: (pitchDeg, bearingDeg) => {
      if (typeof pitchDeg === 'number' && isFinite(pitchDeg)) {
        state.pitch = clampPitch(pitchDeg);
      }
      if (typeof bearingDeg === 'number' && isFinite(bearingDeg)) {
        state.bearing = bearingDeg;
      }
      if (state.orbit && state.orbit.apply) state.orbit.apply();
      draw();
      return { pitch: state.pitch, bearing: state.bearing };
    },
    /** Alignment check: with pitch, sample and compare "basemap projection" against "the projection we render with".
     *
     *  Origin: user feedback "wind cells/buildings look slightly floaty, not attached to the basemap".
     *  If both use the same projection the error should be 0; a systematic deviation means a problem.
     *  Run `Map3D.debugAlign()` in the console to see per-point error (pixels).
     */
    debugAlign: (n) => {
      const vp = state.viewport;
      const meta = state.gridMeta;
      if (!vp || !meta) return { err: '缺少 viewport 或 gridMeta' };
      const map = state.amap;
      const cnt = n || 5;
      const pts = [];
      for (let a = 0; a < cnt; a++) {
        for (let b = 0; b < cnt; b++) {
          const lon = meta.west + (meta.east - meta.west) * (a + 0.5) / cnt;
          const lat = meta.south + (meta.north - meta.south) * (b + 0.5) / cnt;
          const p = vp.project(lon, lat);
          let raw = null;
          if (map && window.AMap && window.AMap.LngLat) {
            try {
              const q = map.lngLatToContainer(new window.AMap.LngLat(lon, lat));
              raw = { x: q.x, y: q.y };
            } catch (e) { raw = null; }
          }
          if (raw) {
            pts.push({ lon: +lon.toFixed(5), lat: +lat.toFixed(5),
                       dx: +(p.x - raw.x).toFixed(2),
                       dy: +(p.y - raw.y).toFixed(2) });
          }
        }
      }
      const dxa = pts.map((q) => q.dx), dya = pts.map((q) => q.dy);
      const stat = (arr) => arr.length
        ? { max: Math.max.apply(null, arr.map(Math.abs)),
            mean: +(arr.reduce((s, v) => s + Math.abs(v), 0) / arr.length).toFixed(2) }
        : null;
      return { pitch: state.pitch, bearing: state.bearing, zoom: vp.zoom,
               kind: vp.kind, samples: pts.length,
               横向误差: stat(dxa), 纵向误差: stat(dya), 明细: pts.slice(0, 6) };
    },
    /** Extrusion accuracy check: **directly compare the old and new algorithms** against the real projection error.
     *
     *  Truth: raise lon/lat by h meters (latitude minus h/111320) and project with the basemap — the "correct top".
     *  Old algorithm: purely vertical screen-space shift `y − h·sin(pitch)/metersPerPixel` (orthographic approximation).
     *  New algorithm: the height shift field sampled by `buildHeightShiftFrame` × h.
     *
     *  Run `App.debug().Map3D.debugExtrudeCheck()` in the console to see the improvement.
     */
    debugExtrudeCheck: (h) => {
      const vp = state.viewport;
      const map = state.amap;
      if (!vp || !map || !window.AMap) return { err: '需要高德底图与 viewport' };
      const H = h || 60;
      const proj = (lon, lat) => {
        const p = map.lngLatToContainer(new window.AMap.LngLat(lon, lat));
        return { x: p.x, y: p.y };
      };
      const bounds = { west: vp.center[0] - 0.02, east: vp.center[0] + 0.02,
                       north: vp.center[1] + 0.02, south: vp.center[1] - 0.02 };
      const sf = buildHeightShiftFrame(vp, bounds, 8, HEIGHT_SHIFT_REF_M);
      const rows = [];
      [[0.005, 0.006], [-0.005, -0.004], [0, 0.008]].forEach((off) => {
        const lon = vp.center[0] + off[0], lat = vp.center[1] + off[1];
        const g = proj(lon, lat);
        const real = proj(lon, lat - H / 111320);
        const mpp = vp.metersPerPixel ? vp.metersPerPixel() : 1;
        const oldY = g.y - (H * Math.sin(state.pitch * Math.PI / 180)) / mpp;
        const sh = { dx: 0, dy: 0 };
        sf(lon, lat, sh);
        const newX = g.x + sh.dx * H / HEIGHT_SHIFT_REF_M;
        const newY = g.y + sh.dy * H / HEIGHT_SHIFT_REF_M;
        rows.push({
          楼高m: H,
          真实顶端: [+real.x.toFixed(2), +real.y.toFixed(2)],
          旧_误差px: [+(g.x - real.x).toFixed(2), +(oldY - real.y).toFixed(2)],
          新_误差px: [+(newX - real.x).toFixed(2), +(newY - real.y).toFixed(2)],
        });
      });
      const mx = (key, i) => Math.max.apply(null,
        rows.map((r) => Math.abs(r[key][i])));
      return { pitch: state.pitch, bearing: state.bearing, zoom: vp.zoom,
               参考高度m: HEIGHT_SHIFT_REF_M, 每像素米: +vp.metersPerPixel().toFixed(3),
               旧算法_最大误差px: { dx: +mx('旧_误差px', 0).toFixed(2),
                                    dy: +mx('旧_误差px', 1).toFixed(2) },
               新算法_最大误差px: { dx: +mx('新_误差px', 0).toFixed(2),
                                    dy: +mx('新_误差px', 1).toFixed(2) },
               样本: rows };
    },
    /** Diagnostics exit: get the basemap instance and internal state for performance experiments in the console.
     *  e.g. Map3D.debug().map.setFeatures(['bg','road']) temporarily disables labels. */
    debug: () => ({ map: state.amap, state: state, viewport: state.viewport }),
  };
})();
