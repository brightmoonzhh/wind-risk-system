/* =========================================================================
 * Coordinate conversion: WGS84 ⇄ GCJ-02
 *
 * Why this conversion is required
 * --------------------
 * AMap tiles are **GCJ-02 (Mars coordinates)**, while URock results and most
 * public geographic data are **WGS84**. In Liwan the two differ by **50–100 meters**.
 *
 * Overlaying WGS84 wind grid cells directly on the AMap basemap shifts everything by
 * hundreds of meters — the map looks perfectly normal, but the positions are wrong.
 * This is the easiest way in this project to get "looks right, actually wrong",
 * so it is a separate module with an attached self-test.
 *
 * The building vectors themselves come from AMap and are already GCJ-02, so no conversion is needed.
 *
 * Algorithm
 * ----
 * Standard GCJ-02 offset algorithm (public implementation):
 *   1. Approximate the "offset" with polynomials to get an intermediate coordinate
 *   2. WGS84 → GCJ-02 needs one iterative inverse solve (the forward direction has an offset, the reverse has no closed form)
 * Accuracy is about 1e-6 degrees (< 0.2 m), far better than the 15 m grid scale.
 * ========================================================================= */

'use strict';

const GCJ = (function () {
  const PI = Math.PI;
  const A = 6378245.0;              // Krasovsky ellipsoid semi-major axis
  const EE = 0.00669342162296594323; // eccentricity squared

  // no offset outside the rough extent of China (foreign data must not be converted)
  function outOfChina(lon, lat) {
    return !(lon > 73.66 && lon < 135.05 && lat > 3.86 && lat < 53.55);
  }

  function transformLat(x, y) {
    let ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y
            + 0.2 * Math.sqrt(Math.abs(x));
    ret += (20.0 * Math.sin(6.0 * x * PI) + 20.0 * Math.sin(2.0 * x * PI)) * 2.0 / 3.0;
    ret += (20.0 * Math.sin(y * PI) + 40.0 * Math.sin(y / 3.0 * PI)) * 2.0 / 3.0;
    ret += (160.0 * Math.sin(y / 12.0 * PI) + 320 * Math.sin(y * PI / 30.0)) * 2.0 / 3.0;
    return ret;
  }

  function transformLon(x, y) {
    let ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y
            + 0.1 * Math.sqrt(Math.abs(x));
    ret += (20.0 * Math.sin(6.0 * x * PI) + 20.0 * Math.sin(2.0 * x * PI)) * 2.0 / 3.0;
    ret += (20.0 * Math.sin(x * PI) + 40.0 * Math.sin(x / 3.0 * PI)) * 2.0 / 3.0;
    ret += (150.0 * Math.sin(x / 12.0 * PI) + 300.0 * Math.sin(x / 30.0 * PI)) * 2.0 / 3.0;
    return ret;
  }

  function delta(lon, lat) {
    let dLat = transformLat(lon - 105.0, lat - 35.0);
    let dLon = transformLon(lon - 105.0, lat - 35.0);
    const radLat = lat / 180.0 * PI;
    let magic = Math.sin(radLat);
    magic = 1 - EE * magic * magic;
    const sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180.0) / ((A * (1 - EE)) / (magic * sqrtMagic) * PI);
    dLon = (dLon * 180.0) / (A / sqrtMagic * Math.cos(radLat) * PI);
    return [dLon, dLat];
  }

  /** WGS84 → GCJ-02 */
  function wgs84ToGcj02(lon, lat) {
    if (outOfChina(lon, lat)) return [lon, lat];
    const [dLon, dLat] = delta(lon, lat);
    return [lon + dLon, lat + dLat];
  }

  /** GCJ-02 → WGS84 (iterative inverse solve, 3 passes suffice to converge to 1e-9 degrees) */
  function gcj02ToWgs84(lon, lat) {
    if (outOfChina(lon, lat)) return [lon, lat];
    let wLon = lon, wLat = lat;
    for (let i = 0; i < 3; i++) {
      const [dLon, dLat] = delta(wLon, wLat);
      wLon = lon - dLon;
      wLat = lat - dLat;
    }
    return [wLon, wLat];
  }

  /** Convert a [[south,west],[north,east]] extent from WGS84 to GCJ-02 */
  function boundsWgs84ToGcj02(bounds) {
    const [[s, w], [n, e]] = bounds;
    const [gw, gs] = wgs84ToGcj02(w, s);
    const [ge, gn] = wgs84ToGcj02(e, n);
    return [[gs, gw], [gn, ge]];
  }

  /** Offset diagnostic (in meters), used for the self-test and docs */
  function offsetMeters(lon, lat) {
    const [glon, glat] = wgs84ToGcj02(lon, lat);
    const mLat = 111320.0;
    const mLon = 111320.0 * Math.cos(lat * PI / 180);
    return [ (glon - lon) * mLon, (glat - lat) * mLat ];
  }

  return { wgs84ToGcj02, gcj02ToWgs84, boundsWgs84ToGcj02,
           offsetMeters, outOfChina };
})();

/* ------------------------------------------------------------------ self-test */
(function selfTest() {
  const cases = [
    [113.23, 23.12],    // Liwan
    [113.243038, 23.124943],  // around Liwan District government
    [116.397, 39.909],  // Beijing (should be offset too)
    [0, 0],             // outside China, must not be offset
  ];
  let ok = true;

  for (const [lon, lat] of cases) {
    const [glon, glat] = GCJ.wgs84ToGcj02(lon, lat);
    const [blon, blat] = GCJ.gcj02ToWgs84(glon, glat);
    const errM = Math.hypot((blon - lon) * 111320 * Math.cos(lat * Math.PI / 180),
                            (blat - lat) * 111320);
    if (errM > 0.5) {
      console.error('[GCJ] 往返误差过大', lon, lat, errM);
      ok = false;
    }
  }
  // must not be offset outside China
  const [zl, za] = GCJ.wgs84ToGcj02(0, 0);
  if (zl !== 0 || za !== 0) {
    console.error('[GCJ] 境外坐标被错误偏移');
    ok = false;
  }
  if (ok) {
    const [dx, dy] = GCJ.offsetMeters(113.23, 23.12);
    console.info(`[GCJ] 自测通过；荔湾处 WGS84→GCJ-02 偏移约 `
      + `${dx.toFixed(1)} m(东) / ${dy.toFixed(1)} m(北)`);
  }
})();
