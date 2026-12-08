/* =========================================================================
 * 坐标系转换：WGS84 ⇄ GCJ-02
 *
 * 为什么必须做这个转换
 * --------------------
 * 高德地图的瓦片是 **GCJ-02（火星坐标）**，而 URock 的计算结果与大多数
 * 公开地理数据是 **WGS84**。两者在荔湾相差 **50–100 米**。
 *
 * 如果直接把 WGS84 的风场格子叠到高德底图上，会整体偏移上百米 ——
 * 图看起来很正常，但位置是错的。这是本项目最容易造成"看起来对、其实错"
 * 的问题，所以单独成模块并附自测。
 *
 * 建筑矢量本身来自高德，已经是 GCJ-02，无需转换。
 *
 * 算法
 * ----
 * 标准 GCJ-02 偏移算法（公开实现）：
 *   1. 用多项式近似计算"偏移量"，得到一个中间坐标
 *   2. WGS84 → GCJ-02 需要一次迭代反解（因为正向有偏移、反向没有闭式解）
 * 精度约 1e-6 度（< 0.2 m），远优于 15 m 的网格尺度。
 * ========================================================================= */

'use strict';

const GCJ = (function () {
  const PI = Math.PI;
  const A = 6378245.0;              // 克拉索夫斯基椭球长半轴
  const EE = 0.00669342162296594323; // 偏心率平方

  // 中国大致范围之外不做偏移（境外数据不应被转换）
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

  /** GCJ-02 → WGS84（迭代反解，3 次足够收敛到 1e-9 度） */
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

  /** 把一个 [[south,west],[north,east]] 范围从 WGS84 转到 GCJ-02 */
  function boundsWgs84ToGcj02(bounds) {
    const [[s, w], [n, e]] = bounds;
    const [gw, gs] = wgs84ToGcj02(w, s);
    const [ge, gn] = wgs84ToGcj02(e, n);
    return [[gs, gw], [gn, ge]];
  }

  /** 偏移量诊断（单位：米），用于自测与文档 */
  function offsetMeters(lon, lat) {
    const [glon, glat] = wgs84ToGcj02(lon, lat);
    const mLat = 111320.0;
    const mLon = 111320.0 * Math.cos(lat * PI / 180);
    return [ (glon - lon) * mLon, (glat - lat) * mLat ];
  }

  return { wgs84ToGcj02, gcj02ToWgs84, boundsWgs84ToGcj02,
           offsetMeters, outOfChina };
})();

/* ------------------------------------------------------------------ 自测 */
(function selfTest() {
  const cases = [
    [113.23, 23.12],    // 荔湾
    [113.243038, 23.124943],  // 荔湾区政府一带
    [116.397, 39.909],  // 北京（应也有偏移）
    [0, 0],             // 境外，不应偏移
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
  // 境外不应偏移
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
