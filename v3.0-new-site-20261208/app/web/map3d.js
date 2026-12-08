/* =========================================================================
 * 风场与城市的渲染
 *
 * 设计原则（这是几轮试错后收敛的结论）
 * -------------------------------------
 *  1. **全部在前端画**。后端只提供数据，不出图。
 *     为什么：格子必须和底图严格对齐，而"对齐"只有用同一套投影函数
 *     正反算才能保证。后端出图 + 前端贴图的做法，一旦两边对投影的理解
 *     有细微差异（视野角点取法、内边距、坐标系），就会出现整体偏移，
 *     而且极难排查。前端逐格投影则天然自洽。
 *
 *  2. **渲染不依赖底图**。自带 Web Mercator 投影：
 *     有高德时用高德的投影（与瓦片严格一致），没有就用自带的。
 *     底图失败不影响风场显示。
 *
 *  3. **格子一格一个方块**，颜色按阵风风速分级，与图例一致。
 *
 * 坐标系：计算结果 WGS84，高德底图 GCJ-02，荔湾处相差约 622 m。
 * 后端提供逐行/逐列偏移表，**只在用高德底图时应用**。
 * ========================================================================= */

'use strict';

const Map3D = (function () {

  /* 平移参考点（smearFrame / syncBackBuffer 用它算像素位移）：取研究区中心，恒定不变 */
  const REF_LON = 113.22;
  const REF_LAT = 23.10;

  /* gcj.js 里的 `const GCJ` 是**经典脚本的全局词法变量**，不在 window 上；
   * 之前写 window.GCJ 拿到的是 undefined，于是"精确 GCJ"一直没生效（退回查表，
   * 最大差 8.3 m —— 用户看到的偏移就是这个）。这里统一用下面的取法。 */
  function getGCJ() {
    try { return (typeof GCJ !== "undefined") ? GCJ : (window.GCJ || null); }
    catch (e) { return window.GCJ || null; }
  }

  /* ======================================================== 墨卡托投影 */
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

  /* ======================================================== 视口 */
  function createViewport() {
    return {
      kind: 'mercator',
      amap: null,
      center: [113.22, 23.10],
      zoom: 12.5,
      width: 800,
      height: 600,
      // 以下两项**只在自带墨卡托模式**（无底图）使用：
      // 高德模式下的旋转/俯仰由高德自己完成，这里不重复施加。
      rot: 0,            // 方位角（弧度）
      pitchScale: 1,     // 俯仰带来的地面纵向压缩 = cos(pitch)

      setSize(w, h) {
        this.width = Math.max(1, w);
        this.height = Math.max(1, h);
      },
      scale() { return TILE * Math.pow(2, this.zoom); },

      /** 【2026-12-03】带底图时的主要开销来源：每个顶点都要
       *  `new AMap.LngLat()` + `map.lngLatToContainer()`（一帧几万次）。
       *
       *  但在固定俯仰/旋转/缩放下，高德的屏幕坐标对 (lon, mercY(lat)) 是**线性**的，
       *  所以每帧只用 3 个采样点拟合一个仿射，其余顶点走纯数学即可，
       *  误差在局部（几公里）内可忽略。
       *
       *  采样必须走**同一个** lngLatToContainer，这样带底图的拖动语义与逐点调用一致
       *  （包括高德返回"目标中心"时的行为），不会引入新的偏差。
       *  `?amapaffine=0` 可关掉做 A/B。
       */
      fitAffine() {
        this._aff = null;
        /* 【2026-12-03】默认关闭。
         * 真机诊断（Map3D.diag(true) 的地标十字）显示：我们的投影与底图上的同名地标
         * 存在"越靠东偏差越大"的系统性偏移，符合"比例不对"而不是"整体平移"。
         * 怀疑三点拟合的比例受高德 Pixel 取整影响。先回到逐点精确投影；
         * 需要用 ?amapaffine=1 打开做 A/B。 */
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

      /** 经纬度 → 屏幕像素 */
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
          } catch (e) { /* 退回自算 */ }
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

      /** 屏幕像素 → 经纬度（与 project 严格互逆） */
      unproject(px, py) {
        if (this.kind === 'amap' && this.amap) {
          try {
            const ll = this.amap.containerToLngLat(
              new window.AMap.Pixel(px, py));
            return [ll.getLng(), ll.getLat()];
          } catch (e) { /* 退回自算 */ }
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

      /** 视野范围。用同一套投影正反算，保证自洽。 */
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

  /* ======================================================== 状态 */
  const state = {
    backCanvas: null,
    backCtx: null,
    backRef: null,        // 上一帧参考点屏幕坐标（见 smearFrame）
    backZoom: 0,
    backPitch: 0,
    backBearing: 0,
    backValid: false,
    lastFullDraw: 0,      // 上一次全量重绘时间（smear 与它配合）
    smearCount: 0,
    viewport: null,
    amap: null,
    hasBasemap: false,
    useAmap3D: false,          // 是否使用高德自带的 3D 建筑
    gridMeta: null,
    buildings: null,
    bldIndex: null,
    legend: [],
    gustFactor: 1.5,
    showBuildings: true,
    showWind: true,
    /* 历史树木倒伏点位（2026-10-28 新增）
     * 源数据 `data/LIWANtree/24-26树木倒伏点位pj.shp`：EPSG:4526（与引擎同系），
     * 由 `app/server/build_trees.py` 转成 WGS84 的 `static/trees_points.json`。
     * 底图是 GCJ-02，所以绘制前还要按 `gcjShiftAt` 加偏移（同建筑的处理）。 */
    showTrees: true,
    trees: null,          // [[lon, lat, 日期, 地址, 树种, 规格, 棵树, 所属片, 处理方, 备注], …]
    treesScreen: null,    // 上一帧的屏幕坐标缓存（用于悬停拾取）
    host: null,
    canvas: null,
    ctx: null,
    apiBase: null,
    loadErrors: [],
    drawnCells: 0,
    drawnBuildings: 0,
    drawnBlocks: 0,
    // 节流：地图交互期间不逐帧全量重绘
    rafPending: false,
    lastDraw: 0,
    interactGap: 0,         // 交互中的动态重绘间隔（ms，16–110，见 scheduleDraw 的说明）
    interactLoop: 0,        // 交互自驱 rAF 循环句柄（见 startInteractLoop）
    pitch: 50,
    bearing: 0,
    windAlpha: 0.60,        // 风场图层透明度：底图与城市要能透出来才好看
    maxRenderDpr: 1.5,      // 渲染分辨率上限（见 draw() 里的说明）
    renderDpr: 1,
    dynScale: 1,            // 自适应分辨率倍率（0.6–1，按实测帧耗时自动升降）
    frameEma: 0,            // 绘制耗时的指数滑动平均（ms）
    heightExag: 2.5,        // 建筑垂直放大。区级尺度（zoom 12–15）下
                            // 真实比例只有 1–3 px，不放大看不出"3D 城市"
  };

  /* ======================================================== 数据加载 */
  /* 登录令牌只存在内存里（见 login.js 的 LWAuth）：这里的原生 fetch
   * 不走 app.js 的 api()，必须自己带上 Authorization，否则 401。 */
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

  /* ======================================================== 颜色 */
  function colorForGust(g, levels) {
    let col = (levels && levels.length) ? levels[0].color : '#2c7bb6';
    for (const lv of (levels || [])) if (g >= lv.min_gust) col = lv.color;
    return col;
  }
  function setLegend(levels) { state.legend = levels || []; buildPalette(); }

  /* ---------------------------------------------------- 调色板
   *
   * 【为什么不能直接用"等级色"平铺】
   * 实测一次南风 10 m/s：98.7% 的格子都落在最低那一级，整片风场就是
   * 一块纯蓝的"贴纸"，既看不出风速结构，也谈不上好看。
   * 这里在**等级内部**做明度渐变（低端偏暗、高端偏亮）：
   *   · 颜色色相仍然代表等级 —— 风险分级的语义没有变；
   *   · 同一级里的强弱变化看得出来，风场才有"流动感"。
   * 同时把它做成 256 级查表：每帧近万次取色从"查等级 + 拼字符串"
   * 变成一次数组下标，绘制更快。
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
      const fd = 0.70 * (1 - t);          // 级内低端 → 压暗（拉开风速结构）
      const fw = 0.36 * t;                // 级内高端 → 提亮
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

  /** 阵风值 → 调色板下标（与 rampColor 同一套映射） */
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

  /** 把风场矩形按颜色桶暂存（见 drawCells 里的说明）。缓冲复用，按需增长。 */
  function windRect(k, x, y, w, h) {
    const buckets = state.windBuckets || (state.windBuckets = new Map());
    let b = buckets.get(k);
    if (!b) { b = { n: 0, a: new Float32Array(2048) }; buckets.set(k, b); }
    if (b.n * 4 + 4 > b.a.length) {
      if (b.a.length >= 131072) return;      // 上限，极端情况丢弃
      const bigger = new Float32Array(b.a.length * 2);
      bigger.set(b.a);
      b.a = bigger;
    }
    const o = b.n * 4;
    b.a[o] = x; b.a[o + 1] = y; b.a[o + 2] = w; b.a[o + 3] = h;
    b.n++;
  }

  /* 【坐标系结论 · 2026-09-21 用 OSM 真值定量测定】
   *
   * 事实链：
   *  ① 本项目数据（建筑载荷、URock 风场栅格）都是 **WGS84**。
   *     测法：把建筑质心与 OSM（真 WGS84）建筑做吻合率扫描，289 个候选
   *     位移里最优就在 (0,0)，吻合率 39.8%；按"数据是 GCJ"去减偏移后
   *     只剩 10.5%。→ 数据是 WGS84，没有疑问。
   *  ② 高德底图是 **GCJ-02**，与 WGS84 在荔湾相差约 540 m（东 +0.00541°、
   *     南 −0.00265°）。
   *  ③ 建筑与风场栅格同基准（两者外包仅差 0.0002°≈20 m，正好是外扩 100 m）。
   *
   * 推论：**只要用高德底图，风场和建筑都必须做 WGS84→GCJ 换算**，
   * 三者才会重合。历史上只有风场做了换算、建筑没做 —— 这正是
   * "建筑、风场、底图三者互相偏移"的根因。反过来，无底图模式
   * （自带墨卡托、WGS84）里谁都不该换算。
   */
  const enableGcjOffset = true;
  function useGcj() { return enableGcjOffset && state.hasBasemap; }

  /* ★ 俯仰上限（度）。**唯一来源**，不要在别处再写一个数。
   *
   * 为什么是 62 而不是原来的 70（2026-09-28 用户反馈"这都成啥了"）：
   * 俯仰 >62° 时地面在屏幕上的纵向被压缩到极限，楼体竖边只能在屏幕上竖着
   * 画成一根根细长三角形、直指地平线；而底图在那个角度也没有可信的贴图内容
   * 可参照 —— 整屏看起来就是"巨大平面横贯全屏"，像渲染坏了。
   * **这不是渲染 bug，是几何后果**：实测在 69° 下把高度位移完全关掉
   * （退回旧的纯竖直算法），长条一模一样 ⇒ 与高度位移无关。
   * 62° 仍是很强的 3D 视角，但画面保持可读。
   */
  const PITCH_MAX_DEG = 62;
  function clampPitch(v) {
    return Math.max(0, Math.min(PITCH_MAX_DEG, v));
  }

  /** 每格的经纬度跨度（**按轴分别算**）。
   *
   *  ⚠️ 这里曾经是一个影响很大的 bug：旧代码用
   *     cellDeg = cell_size_m / 111320 同时套在经纬两个方向上。
   *     纬度 1° ≈ 111320 m 没错，但经度 1° ≈ 111320·cos(lat)，
   *     荔湾（23.1°N）只有约 102400 m。于是经度方向每格少算 8%，
   *     累积到计算域东边缘就是 **735 m** —— 表现正是"风场与建筑对不上，
   *     而且越往东差得越多"。修法：直接用后端给的边界除以格数，
   *     这才是权威值（栅格的实际像元大小可能不是整 15 m）。
   */
  function cellSpacing(meta) {
    return {
      lon: (meta.east - meta.west) / meta.width,
      lat: (meta.north - meta.south) / meta.height,
    };
  }

  /* ---------------------------------------------------- 格网 ↔ 经纬度映射
   *
   * ⚠️ 2026-10-28：**不能再用 `lon = west + i·sp.lon` 这种轴对齐铺法**。
   * 结果栅格在 EPSG:4526（3° 高斯克吕格）里轴对齐，而荔湾离中央经线 114°
   * 约 0.83°，**子午线收敛角** γ ≈ 0.83°×sin(23.1°) ≈ **0.33°**：
   * 投影的"北"与经纬度的"北"差 0.33°，10 km 宽的栅格两端错开 ~57 m。
   * 旧代码只转 2 个角求 min/max（还混用了不同角点），于是前端把整片风场
   * 平移了几十米、并丢掉 0.33° 的旋转 —— 用户看到"风场要上移/右移再顺时针
   * 转一点才和建筑对齐"就是这个。
   *
   * 现在后端下发 4 个角点的 WGS84 坐标，这里用**双线性**插值
   * （GK 栅格转经纬度后是一阶仿射，双线性对它精确）。
   */
  const _llTmp = [0, 0];

  /* ================= 回退开关：?frame=legacy|corners =================
   * legacy（**默认**）：§11.12 之前的算法 —— 原点只转 2 个角（混用角点）、
   *   轴对齐铺格 + GCJ 逐列/逐行偏移表。用户反馈"新版更差"，先回退到这个。
   * corners：§11.12/§11.13 的新算法 —— 4 角/65×65 控制点 + 三层共用 GCJ 场。
   */
  const FRAME_MODE = (() => {
    try {
      return new URLSearchParams(location.search).get("frame") || "corners";
    } catch (e) { return "legacy"; }
  })();

  /** legacy 模式的轴对齐铺格（用 meta.legacy 的原点，保证与旧版逐像素一致） */
  function legacyLL(meta, i, j) {
    const L = meta.legacy || meta;
    const sp = {
      lon: (L.east - L.west) / meta.width,
      lat: (L.north - L.south) / meta.height,
    };
    return [L.west + i * sp.lon, L.north - j * sp.lat];
  }
  /** 分段双线性（5×5 控制点）：把 (i,j) 精确映射到经纬度。
   *  4 角单块双线性在 13 km 跨距上还有 ~4 m 残差，分段后降到亚米级。 */
  function makeCtrlMapper(meta) {
    // ★ 优先用后端算好的 GCJ 控制点：直接 (i,j) → GCJ 经纬度，0 偏差
    // §11.12 版本：几何用 WGS84 控制点（ctrl），GCJ 仍走逐列/逐行表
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
  /* 三层共用**同一张 GCJ 场**（2026-10-28 定案）
   *
   * 要求：建筑 / 树木点位 / 风场栅格三者之间必须 **0 偏差**；三者与高德底图尽量 0。
   * 做法：后端给出 65×65 控制点的**精确 GCJ 坐标**，前端定义唯一的场：
   *        GCJ(lon,lat) = 双线性(ctrl_gcj, 由 WGS84 反解出的 (i,j))
   * 三个图层都只走这一个函数 ⇒ 互相之间按构造为 0（只差浮点舍入）；
   * 与真实 GCJ 的差 = 65×65 分段双线性的插值残差（实测毫米级）。
   */
  function makeGcjField(meta) {
    const c = meta && meta.ctrl_gcj;
    if (!c || !(c.n > 1)) return null;
    const N = c.n, P = c.lonlat;
    const w = meta.width, h = meta.height;
    const geom = makeGridMapper(meta);          // WGS84 几何映射（0.00 m 精度）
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
      /** WGS84 → GCJ（建筑顶点 / 树点都用它，和风场节点同一个场） */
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
      return {                       // 老数据（无 corners）：退回轴对齐近似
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

  /** 取某点的 GCJ 偏移（用后端下发的逐行/逐列表，双线性插值）。
   *  域内偏移梯度实测仅约 16 m，可分离近似足够（半个格子以内）。 */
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

  /* ======================================================== 画布 */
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

  /* ---------------------------------------------------- 绘制节流
   *
   * 实测（2026-10-28，真鼠标拖动 2 s，headless Chromium）：
   *   原有 `MIN_DRAW_INTERVAL_INTERACT = 110` ⇒ **2 秒只重绘 17 次（≈8 fps）**，
   *   而高德底图是 60 fps —— 这就是用户看到的"建筑比地图慢半拍"：
   *   地图在动、建筑每 110 ms 才跳一格。
   *   而同一时刻单帧成本只有 8~27 ms（bldPrepMs 占大头），完全撑得住 30 fps。
   *
   * 新策略：交互中基线 **33 ms（≈30 fps）**，并按实测帧成本**自适应退让**
   * （`state.interactGap` ∈ [33, 110]）：
   *   · 上一帧 > 20 ms → 间隔 +8 ms（密集高楼区自动降到 ~15 fps，别把主线程占满）
   *   · 上一帧 < 12 ms → 间隔 −4 ms（回到 30 fps）
   * 松手后回到全质量 + MIN_DRAW_INTERVAL。
   */
  const MIN_DRAW_INTERVAL = 40;
  const MIN_DRAW_INTERVAL_INTERACT = 16;    // ≈60 fps 上限：交互中建筑尽量跟手（成本高时自动退让）
  const MIN_DRAW_INTERVAL_NONE = 33;        // 无底图时交互中**不能**放慢：
                                            // 画布本身就是整个视图，放慢=拖动变卡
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
        // 距上次太近，延后一帧再画
        setTimeout(scheduleDraw, minGap - (now - state.lastDraw));
        return;
      }
      state.lastDraw = now;
      draw();
    });
  }

  /* ---------------------------------------------------- 交互自驱重绘循环
   *
   * 为什么不靠事件/回调：实测（真机）挂在 AMap.CustomLayer 上时，拖动过程中
   * 高德只平移自己的图层画布、**不回调 render()**，于是建筑与风场整段"冻住"，
   * 松手才补一帧 —— 用户看到的就是"建筑不动，松手才跟上"。
   * 这里改成自己起一个 rAF 循环：只要 `state.interacting` 为真就按 16~110 ms
   * 的间隔重画，**与高德是否回调无关**。
   */
  function startInteractLoop() {
    state.interactGap = 0;   // 每次新拖动从最激进（16 ms）开始重绘
    if (state.interactLoop) return;
    const tick = () => {
      if (!state.interacting) { state.interactLoop = 0; return; }
      state.interactLoop = requestAnimationFrame(tick);

      // ① 每帧回读一次视角（即使高德没给事件，也能跟着底图走）
      if (state.amap) {
        try {
          const c = state.amap.getCenter();
          state.viewport.center = [c.getLng(), c.getLat()];
          state.viewport.zoom = state.amap.getZoom();
          if (state.amap.getPitch && !state.drivingView) state.pitch = state.amap.getPitch();
          if (state.amap.getRotation && !state.drivingView) state.bearing = state.amap.getRotation();
        } catch (e) { /* 忽略 */ }
      }

      // ② **每帧先把上一帧整幅按相机位移平移过去**（smear），让建筑/风场与底图
      //    **同一帧** 一起动；全量重绘按 50~100 ms 节奏另做。
      //    这一步只要一次 drawImage（≈0.5 ms），比全量重绘（7~46 ms）便宜一个数量级，
      //    所以即使机器慢，建筑也不会"落在底图后面"。
      smearFrame();

      // ③ 全量重绘：路级细节、新暴露的边缘靠它补；节奏按实测成本自适应。
      //    ⚠️ 下限必须是 16 ms（≈60 fps），不要再抬高到 50 ms：
      //    实测密集区单帧只要 15 ms，抬到 50 ms 等于把拖动帧率白送给 20 fps。
      const now = performance.now();
      const fullGap = Math.max(MIN_DRAW_INTERVAL_INTERACT, state.interactGap || 0);
      if (now - state.lastFullDraw < fullGap) return;
      state.lastFullDraw = now;
      state.lastDraw = now;
      try { draw(); } catch (e) { /* 单帧异常不打断循环 */ }
    };
    state.interactLoop = requestAnimationFrame(tick);
  }

  /* ---------------------------------------------------- 平移上一帧（smear）
   *
   * 背景：建筑/风场画在我们自己的 canvas 上，高德底图在它自己的 canvas 上。
   * 即便相机一致，**全量重绘要 7~46 ms**，快速拖动时这一帧就花在重绘上，
   * 浏览器合成时底图已经是新位置、我们的画布还是旧位置 —— 肉眼看就是
   * "底图先动、建筑后跟"。
   *
   * 做法：保留一份上一帧的**后备画布**（back buffer）。每帧只做一次
   * "把后备画布按相机像素位移拷贝到主画布"（drawImage，≈1 ms），
   * 于是主画布**每帧都在动**；真正的矢量重绘降到 60 ms 一次。
   * 缩放/俯仰/旋转变化时不做 smear（平移近似不再成立），直接全量重绘。
   */
  function smearFrame() {
    /* ⚠️ 2026-10-28：**已停用**。
     * 上一版用它"每帧平移上一帧"来消除底图/建筑的相位差，实测副作用更糟：
     *   · 位移按整像素取整 ⇒ 拖动时全城建筑**抖动**（一帧 1 px 的来回）；
     *   · 图上内容整块平移，而透视下不同深度平移量并不相同 ⇒ 画面**剪切变形**；
     *   · 平移只搬旧像素，新露出的边缘是旧内容 ⇒ 楼面被扯断/互相遮挡，
     *     看起来就是"某些面消失"。
     * 真正的修法是把每帧投影做成**解析精确**（单应矩阵 + 解析高度位移，见
     * buildProjectFrame / buildHeightShiftFrame），这样每帧都是正确的几何，
     * 也不需要"拿上一帧凑数"。所以这里直接返回。
     */
    if (!state.enableSmear) return;
    const vp = state.viewport;
    const cv = state.canvas;
    const back = state.backCanvas;
    if (!vp || !cv || !back || !state.backValid) return;
    if (Math.abs((state.backZoom || 0) - vp.zoom) > 1e-6) return;   // 变焦 → 不近似
    const ref = state.backRef;                                     // 上一帧参考点屏幕坐标
    if (!ref) return;
    const p = vp.project(REF_LON, REF_LAT);
    const dx = p.x - ref.x, dy = p.y - ref.y;
    if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) return;          // 没动就别动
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

  /* ---------------------------------------------------- 历史树木倒伏点位
   *
   * 数据来源：`data/LIWANtree/24-26树木倒伏点位pj.shp`（225 点）
   *   · 源坐标系 **EPSG:4526**（CGCS2000 / 3-degree GK zone 38，带 38 带号），
   *     与引擎计算域、栅格**同一套**，可直接进模型；
   *   · 网页底图是高德（GCJ-02），所以：shp →(build_trees.py)→ WGS84 JSON，
   *     绘制时再按 `gcjShiftAt()` 加 GCJ 偏移（与建筑同一处理）。
   * 绘制：小圆点，**黑框红内**（2026-11-18 与出图工作台统一；原来白晕+暗红环）；
   *   225 点直接 `vp.project()`（约 0.2 ms），不必走建筑那套稀疏投影。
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
    /* 与建筑、风场节点**同一个 GCJ 场**（makeGcjField）→ 三者之间 0 偏差 */
    const field = null;      // §11.12：树点同理，走表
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
    // 2026-11-18 用户要求与出图工作台一致：**黑框红内**（红填充 + 黑描边），
    // 去掉原来的白色光晕 —— 两处样式必须是同一个观感。
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      let w = p._g;                       // 精确 GCJ 只算一次，之后缓存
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

  /** 悬停拾取：返回最近的倒伏点（屏幕 9 px 内）。 */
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

  /* 调试用叠加层（?diag=1）：判断"我们自己画的"与"高德底图"是否对齐。
   * · 红色折线 = 风场数据范围（model bbox）—— 应该正好压住底图上那片区域的边界
   * · 青色网格 = 每 1 km 一条（按我们的 project 算）—— 应该与底图的街道/地块平行等距
   * · 黄色十字 = 屏幕中心
   * 若红线随俯仰"整体偏移"，说明是投影问题；若红线贴合、只是楼看着飘，那是高度/明暗问题。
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
    // 1 km 网格（以视口中心为原点）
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
    // 屏幕中心十字
    ctx.strokeStyle = 'rgba(255,220,0,0.95)';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(rect.width / 2 - 18, rect.height / 2);
    ctx.lineTo(rect.width / 2 + 18, rect.height / 2);
    ctx.moveTo(rect.width / 2, rect.height / 2 - 18);
    ctx.lineTo(rect.width / 2, rect.height / 2 + 18);
    ctx.stroke();
    // 已知地标校准点：投影正确时，这些叉号应压住底图上同名地标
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

    // 带底图时每帧只采样 3 次高德的 lngLatToContainer，拟合仿射给全部顶点用
    // （逐顶点调用它是带底图帧率偏低的主因，见 fitAffine 的说明）
    if (vp.fitAffine) vp.fitAffine();

    const cv = state.canvas;
    const ctx = state.ctx;
    // ★ 渲染分辨率 = 上限 × 自适应倍率。
    //   上限：静止 1.5×、交互中 1.0×（见下）。
    //   自适应倍率 dynScale ∈ [0.6, 1]：按上一帧的实际绘制耗时自动升降。
    //   目的很直接 —— **宁可略糊，也别掉帧**：低配机器上自动降到 0.6×，
    //   有富余时再逐步升回满倍率。实测重绘耗时是随视角剧烈变化的
    //   （区级 7 ms、街区 28 ms、密集高楼区更高），固定倍率必然在某一档吃亏。
    // 【2026-12-01】交互期渲染倍率 1.0 → 0.85：
    //   无 GPU 的机器上画布填充是主要成本，实测帧率几乎与像素数成反比
    //   （1920×1080 拖拽 42 fps / 1366×768 50 fps / 1280×720 56 fps）。
    //   交互中降到 0.85 可省约 28% 像素，松手后立刻回到全分辨率重画，
    //   拖拽时的轻微软化肉眼几乎无感。设回 1.0 即可恢复原状。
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

    // 按当前缩放级别选精度档（LOD），并记进 info()/徽标供观察
    state.lod = lodForZoom(vp.zoom);

    // 顺序很重要：风场贴地先画，建筑体块后画 —— 建筑自然压住身后的风场。
    // 同时记分段耗时：调性能时这是唯一的依据（实测建筑层是主要开销）。
    //
    // 【2026-12-03】三层绘制交给渲染后端（renderer.js）：canvas2d 后端就是原来的
    //   drawCells → drawBuildings → drawTrees（同顺序、同函数），WebGL 后端（P2）
    //   会换成纹理/网格批次，接口不变。
    const t0 = performance.now();
    let layers = null;
    if (state.backend) {
      layers = state.backend.frame(ctx, vp, rect, state);
      state.drawnCells = layers.cells;
      state.drawnBuildings = layers.buildings;
      state.drawnTrees = layers.trees;
    } else {
      // 兜底：没有 Renderer（老页面缓存）时按原逻辑画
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

    // 自适应分辨率：用指数滑动平均跟踪"本帧花了多少毫秒"，据此调下一帧的倍率。
    // 降档阈值 20 ms（给"高德自身渲染 + 双画布合成"留出余量，保证总帧率 ≥30 fps）；
    // 升档阈值 12 ms（说明有明显富余，可以逐步把清晰度加回来）。
    // 提升时步长小（0.05）、衰减时步长大（0.1），避免在阈值附近来回抖。
    const cost = t3 - t0;
    state.frameEma = state.frameEma ? state.frameEma * 0.6 + cost * 0.4 : cost;
    // 交互中的重绘间隔自适应：贵就退让，便宜就加快。
    //
    // 【2026-12-03 真机反馈修正】带底图时上限从 110 ms 压到 **33 ms（≈30 fps）**。
    //   原因：底图由高德按 60 fps 自己动，我们的叠加层如果退让到 110 ms（≈9 fps），
    //   两者就会明显错位 —— 用户看到的就是"城市模型悬空、不跟手，松手才归位"。
    //   宁可掉几帧，也不能让图层和底图脱节。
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

    // 通知外部"这一帧画完了"。底图在初始化后会继续动几下（fitBounds/setZoom），
    // 徽标如果只在初始化时取一次，就会停在中途的旧数字上。
    // 调试：?diag=1 画出"数据范围框 + 1km 网格 + 中心十字"，用来肉眼判断叠加层与底图是否对齐
    if (state.diag) drawDiag(ctx, vp, rect);

    if (state.drawCb) state.drawCb();

    // 把这一帧存进后备画布，供拖动时"平移上一帧"用（见 smearFrame 的说明）
    //
    // 【2026-12-01】smear 已停用（`enableSmear` 从未置位，见 smearFrame 的说明），
    // 这一步就变成**纯浪费**：每帧一次整幅 clearRect + drawImage（2 MP 软件光栅下
    // 数毫秒），还常驻一张与主画布同尺寸的 canvas（8 MB）。只在 smear 真正启用时才做。
    if (state.enableSmear) syncBackBuffer(vp);
  }

  /** 主画布 → 后备画布（整幅拷贝，一次 drawImage，≈0.5 ms） */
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

  /* ---------------------------------------------------- 风场金字塔
   *
   * 逐格数据是 659×878 ≈ 58 万个点。缩小到区级时每帧要对几十万个格子
   * 求均值取色（实测 10–25 ms，是拖动卡顿的另一半来源）。
   * 这里在**加载时**一次性算好 2×2、4×4、8×8… 的均值金字塔，
   * 之后每帧每块只读一个数 —— 这一步从"每帧几十万次"变成"一次几毫秒"。
   * 用均值而不是最大值：风场要看形态，取最大会让画面变麻点。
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
              if (v === v) { s += v; n++; }        // NaN 自身不相等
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

  /* ---------------------------------------------------- 视野包围盒
   *
   * ⚠️ 必须取屏幕**四角**反算出来的包围盒。
   * 旧实现只反算左上与右下两个角，而俯仰（pitch>0）时可见地面是个梯形：
   * 最西、最东的点落在**左下 / 右下**角，只取对角线两端会把左右两条边
   * 整片裁掉——实测风场因此只画出中间一小块。
   */
  function viewBounds(vp, rect) {
    /* 【2026-12-03】高德模式优先用地图自己的 getBounds()。
     *
     * 报障：高俯仰（50°+）时大片建筑"消失得太快"，而同区域的树点还在 —— 说明是
     * 建筑的裁剪范围算小了。原因：下面这套"容器四角反投影"在俯仰很大时，
     * 高德的 containerToLngLat 对靠近地平线的点会返回 null/无效值，我们跳过无效点后
     * 得到的包围盒比实际可视范围小，于是把远处/近处的楼裁掉了。
     * getBounds() 是高德按**可视梯形**算的，俯仰下也正确；再留 12% 余量防边界抖动。
     *
     * 树点不经这里裁剪，所以它们还在 —— 这也是定位这个 bug 的关键线索。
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
      } catch (e) { /* 退回四角法 */ }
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
    // 再留一点余量：高俯仰时四角反投影本身就可能偏小
    const padLon = (east - west) * 0.12, padLat = (north - south) * 0.12;
    return { west: west - padLon, east: east + padLon,
             south: south - padLat, north: north + padLat };
  }

  const TARGET_BLOCK_PX = 5.0;      // 每个绘制块的目标屏幕边长（像素）
                                    // 太小 → 块数爆炸（中间缩放级别可达 2.5 万块）；
                                    // 5 px 时风场仍然看不出马赛克，因为块内是均值色。
  const MAX_BLOCKS_PER_FRAME = 400000;   // 每帧最多画多少**块**（不是格）。
                                    // blockStep 保证每块 ≥5 px，所以块数只由视口
                                    // 面积决定（1280×720 中间级别实测约 2 万块），
                                    // 4K 屏 × 25 px² 的理论上限也只有 ~33 万。
                                    // 这里留出余量，同时挡住异常窗口。

  /** 一格在屏幕上不足 TARGET_BLOCK_PX 时，把 2ⁿ×2ⁿ 格并成一个绘制块。 */
  function blockStep(cellPx) {
    if (!(cellPx > 0) || cellPx >= TARGET_BLOCK_PX) return 1;
    let s = 1;
    while (s < 64 && cellPx * s < TARGET_BLOCK_PX) s *= 2;
    return s;
  }

  /** 风场：分块 + **每块四角做真实投影** + 画四边形。
   *
   * 【为什么不能像旧实现那样"逐列取一次 x / 逐行取一次 y"】
   * 那套写法默认投影是可分离的（x 只依赖经度、y 只依赖纬度）——
   * 在正俯视的墨卡托下成立，但高德一旦俯仰（pitch>0）就是透视投影：
   * 屏幕 x 同时受纬度影响，越靠画面上方格子越"挤"。用某一行的 x
   * 套到所有行上，整片风场就会错位、缩小、形状走样。
   * 现在每块的四角都真投影一次，块内按四边形填充：
   * 投影调用数 ≈ 块数（约 1e4），既准确又快。
   *
   * 【为什么要分块聚合】
   * 缩小到 12 级时一格只有 0.4 px，逐格画既慢又糊成一片麻点。
   * 按块取**有效格均值**上色，形态清楚、颜色连续，读数也不失真。
   */
  function drawCells(ctx, vp, rect) {
    const meta = state.gridMeta;
    const data = state.gridData;
    if (!meta || !data) return 0;

    const w = meta.width, h = meta.height;
    const gcj = useGcj();
    // ★ 若后端给了 ctrl_gcj，(i,j) 已直接是 GCJ 坐标 —— 不能再叠加表偏移
    // 见下：（i,j）→ 共享 GCJ 场，不再叠任何偏移表
    const useCtrlGcj2 = true;   // (i,j) 现在直接走共享 GCJ 场，表偏移一律不用
    const dLon = (gcj && meta.gcj_dlon) ? meta.gcj_dlon : null;
    const dLat = (gcj && meta.gcj_dlat) ? meta.gcj_dlat : null;
    const sp = cellSpacing(meta);
    const midLat = (meta.south + meta.north) / 2;

    const b = viewBounds(vp, rect);
    // ⚠️ 视野包围盒是**底图基准**（高德=GCJ-02），而网格数据是 WGS84。
    //    必须先把包围盒换算回 WGS84 再算可见窗口，否则窗口会整体偏移
    //    半个街区（约 540 m ≈ 36 格），结果是风场西/北边缘被整条裁掉 ——
    //    表现就是"风场范围和建筑对不上"。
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

    // 一格在屏幕上大约几像素 → 决定分块大小
    const pA = vp.project(meta.west, midLat);
    const pB = vp.project(meta.west + sp.lon, midLat);
    const cellPx = Math.abs(pB.x - pA.x) || 0.5;
    let step = blockStep(cellPx);
    // 【2026-10-28】交互中（拖动/缩放）风场再粗一档：风场是低频色块，
    // 粗一档肉眼几乎无差别，但填充/投影次数降 3~4 倍（实测 windMs 6 → 2 ms），
    // 把主线程让给建筑层。松手 260 ms 后按全精度重画。
    if (state.interacting) step *= (window.__dbgWindStep || 2);

    // ⚠️ 护栏必须卡**分块数**，不能卡原始格数；超限时要**并更大的块**，
    //    绝不能丢弃整片风场。曾经卡的是原始格数（阈值 90 万），结果 150°/120°
    //    这类**斜向档**的栅格（1038×1061 ≈ 110 万格，轴向档是 582 千格）一上来
    //    就 > 阈值 → drawCells 直接 return 0，页面显示"数据已载但实绘 0 个"，
    //    风场整片消失。块内取的是均值、绘制循环遍历块边界（nu×nv），所以每帧
    //    真实工作量 ≈ 可见格数 / step²；blockStep 已保证每块 ≥5 px，这里只是在
    //    极端情况下再粗一档，保证"宁可糊一点，也一定要画出来"。
    const winCells = (j1 - j0 + 1) * (i1 - i0 + 1);
    while (step < 64 && winCells / (step * step) > MAX_BLOCKS_PER_FRAME) step *= 2;
    if (winCells / (step * step) > MAX_BLOCKS_PER_FRAME) return 0;

    // 节点（块边界）的格网下标。
    // 起点对齐到 step 的整数倍，这样每块正好落在风场金字塔的一个格子上
    // （见 buildPyramid），绘制时每块只读一个数。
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

    // 每个节点的真实屏幕坐标
    const X = new Float64Array(nu * nv), Y = new Float64Array(nu * nv);
    const rowLat = new Float64Array(nv);
    const mapper = makeGridMapper(meta);
    const gcjF = makeGcjField(meta);      // 三层共用的 GCJ 场
    const gcjTmp = [0, 0];
    const ll = [0, 0];
    for (let v = 0; v < nv; v++) {
      const j = nodeJ[v];
      const jj = Math.min(j, h - 1);
      for (let u = 0; u < nu; u++) {
        const i = nodeI[u];
        const ii = Math.min(i, w - 1);
        if (false && gcjF) {     // §11.12：GCJ 走表，不用 ctrl_gcj
          gcjF.at(i, j, gcjTmp);       // ★ 直接用共享场：与建筑/树点同一个函数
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

    // 逐行的"屏幕像素/米"（透视下随距离变化）——建筑高度换算要用同一套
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

    // 先画到离屏画布（不透明 → 相邻块之间不会出现发丝缝），
    // 再整体按 alpha 合成一次。逐块设 alpha 会让接缝叠加成暗线。
    const wc = ensureWindCanvas(rect);
    if (!wc) return 0;
    const wctx = wc.ctx;
    wctx.setTransform(1, 0, 0, 1, 0, 0);
    wctx.clearRect(0, 0, wc.cv.width, wc.cv.height);
    wctx.setTransform(wc.dpr, 0, 0, wc.dpr, 0, 0);

    let blocks = 0, cells = 0;
    // 方位角接近 0 时块近似矩形 → 可用 fillRect 快路径（见下）
    const axisAligned = Math.abs(state.bearing) < 5;    for (let v = 0; v < nv - 1; v++) {
      const jA = nodeJ[v], jB = nodeJ[v + 1];
      if (jB <= jA) continue;
      for (let u = 0; u < nu - 1; u++) {
        const iA = nodeI[u], iB = nodeI[u + 1];
        if (iB <= iA) continue;

        // 取值：整块直接读金字塔；最后的边缘残块现场求均值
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

        // 轴对齐时把矩形按**颜色**分桶，循环结束后每色只发一次 fill。
        // 风场是平铺的地面图层、块与块之间没有遮挡关系 —— 顺序无关，
        // 所以批量填充在这里是完全安全的（建筑层就不行，那是画家算法）。
        // 实测中间缩放级别有 2 万多个块，逐块 fillRect 要 9–13 ms，
        // 分桶后降到 2–3 ms。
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

    // 按颜色分桶一次性填充（顺序无关，见循环里的说明）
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

  /** 离屏画布：风场先画这里，再整体合成，避免半透明接缝。 */
  function ensureWindCanvas(rect) {
    // 【2026-12-01】试过交互中把离屏画布降到 0.6 倍以省合成成本 —— **实测反而更慢**
    // （软件光栅下放大插值比重绘更贵：DPR2 拖拽 41.4 → 35.8 fps），已回退。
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

  /** 某纬度处的"屏幕像素/米"。透视下越远越小，建筑高度必须按它换算，
   *  否则整片城市会像一样高的火柴棍。 */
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

  /** 透视挤出的**参考高度**（米）。
   *
   *  做法：不去反推高德的相机模型（没有权威的 FOV/相机高度），而是用
   *  `buildHeightShiftFrame()` 在稀疏网格上**真实采样**"抬高 60 m"后的屏幕位移，
   *  建筑按 h/60 线性取用。因此这个常量只影响采样点的数值条件，不影响正确性：
   *  60 m 在荔湾绝大多数街区都是常见高度，位移量适中、线性外推误差小。
   */
  const HEIGHT_SHIFT_REF_M = 60;

  /** 稀疏采样"抬高 refH 米"带来的屏幕位移场（dx, dy，像素）。
   *
   *  为什么需要它（2026-09-28 实测）：
   *  建筑原本按**屏幕空间纯竖直位移**挤出 —— `y顶 = y底 − h·sin(pitch)/米每像素`，
   *  这等价于假设相机在无穷远（正交投影）。但底图是真透视：
   *  zoom 15 时相机离地仅 ~7 km，俯仰 50° 下一栋 100 m 的楼顶端真实要上升
   *  **118 px**，正交算法只给 87 px（少 26%）。被压矮之后，楼体与它的落地点
   *  在视觉上脱开 —— 用户看到的"建筑像贴纸浮在斜面上、不贴底图"就是这个。
   *
   *  用真实投影采样而不是解析公式的好处：横向与纵向位移**一次全拿到**，
   *  且与底图严格一致（`Map3D.debugAlign()` 已证明同一投影误差为 0）。
   */
  function buildHeightShiftFrame(vp, bounds, ng, refH) {
    /* ⚠️ 2026-10-28 重写：网格采样 → **用同一个单应矩阵解析求差**
     *
     * "抬高 refH 米"在这套近似里 = 地面点向北移动 refH/111320 度。
     * 旧实现也是这么做的，但它在经纬网格上采样、网格跟着视野走 ⇒
     * 采样点每帧都变 ⇒ **竖向位移场逐帧抖动**（楼的高度忽高忽低、侧墙歪斜、
     * 相邻楼面互相遮挡"看起来像面消失了"）。
     * 现在直接用投影函数的解析式做差：位移 = project(lat - dLat) − project(lat)，
     * 与采样网格无关，任意相机角度都光滑且稳定。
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

  /* ---------------------------------------------------- 投影框架
   *
   * 【为什么建筑顶点不能逐个调用高德投影】
   * 高德模式下 vp.project() 走的是 map.lngLatToContainer()，每次都要
   * new AMap.LngLat / new AMap.Pixel —— 一帧十几万个顶点就是十几万次
   * 对象分配 + 地图内部换算。实测反推：风场 9,200 次投影 7.3 ms，
   * 建筑层正好卡在 ~82 ms，几乎全是这里花掉的。
   * 投影本身是光滑的，所以只在 16×16 稀疏网格上取真实投影，
   * 建筑顶点走双线性插值（误差远小于 1 px）：
   * 高德投影调用量 10 万 → 289。
   */
  function buildProjectFrame(vp, bounds, ng) {
    /* ⚠️ 2026-10-28 重写：双线性网格 → **单应矩阵（homography）**
     *
     * 旧实现：在经纬度网格上取真实投影，然后双线性插值。问题有两个：
     *   1. 网格跟着视野走 ⇒ 插值误差每帧都在变 ⇒ 拖动时全城建筑**抖动**；
     *   2. 俯仰（透视）下地面投影不是双线性 ⇒ 顶点被**剪切**（楼歪、面重叠遮挡）。
     * 而"平面 + 透视相机"的屏幕坐标对世界坐标就是**一个单应变换**，
     * 用 4 个角的真实投影解出 3×3 矩阵，之后每个顶点只做 6 次乘加 + 1 次除法，
     * **对所有相机角度都精确**（俯仰 0°/50°/70° 都一样），也就没有抖动可言。
     *
     * u、v 取"线性于经纬度"的归一化坐标：墨卡托纬度在 0.25° 跨度内的非线性 <0.1%，
     * 而且这个误差**与相机无关**（不会逐帧变化），所以不引入抖动。
     */
    const west = bounds.west, east = bounds.east;
    const north = bounds.north, south = bounds.south;
    const dx = (east - west) || 1e-9;
    const dy = (south - north) || 1e-9;      // 注意：南为正方向
    const q0 = vp.project(west, north);      // u=0,v=0
    const q1 = vp.project(east, north);      // u=1,v=0
    const q2 = vp.project(east, south);      // u=1,v=1
    const q3 = vp.project(west, south);      // u=0,v=1
    // Heckbert 的单位正方形 → 四边形单应矩阵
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

  /** 建筑环在"渲染基准"下的坐标。
   *  用高德底图（GCJ-02）时，把 WGS84 的建筑环整体换算到 GCJ-02 ——
   *  换算一次后缓存在 bl._gcj 上，之后每帧零开销（1.8 万栋 × 6 顶点，
   *  如果每帧都算，光三角函数就要十几毫秒）。 */
  function renderRing(bl) {
    if (!useGcj() || !state.gridMeta) return bl.ring;
    if (bl._gcj) return bl._gcj;
    /* ★ 2026-10-28：与风场节点**用同一个 GCJ 场**（makeGcjField），
     *   于是"建筑 / 树点 / 风场"三者之间按构造就是 0 偏差。
     *   缺 ctrl_gcj 的老数据退回精确算法 / 查表。 */
    const field = null;      // §11.12：建筑环的 GCJ 走 gcjShiftAt 表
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

  /* 小体块"按色批量填充"用的色桶（见 drawBuildings 里的说明）。
   * 缓冲复用，避免每帧分配上万个临时数组。 */
  const BUCKETS_W = 24;      // 4 个高度档 × 6 个明暗档
  const BUCKETS_R = 4;       // 4 个高度档
  const BUCKET_CAP = 6000;   // 单桶矩形上限（一屏最多约 1.5 万栋，够用）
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
    if (bk.n >= BUCKET_CAP) return;        // 极端情况丢弃，绝不越界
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

  /* ---------------------------------------------------- 比例尺分级（LOD）
   *
   * 像高德那样：不同缩放级别给不同的"模型精度 + 观感 + 算力预算"。
   *   · 远了（区级）：只求体量与密度 —— 用小体块快路径、更粗的轮廓阈值、
   *     较大的垂直放大（不然几十米的楼在区级尺度上看不出体积），不描边。
   *   · 近了（街区/建筑级）：求轮廓真实 —— 走多边形路径、逐面明暗、
   *     屋顶描边、垂直放大逐步回到 1.0（真实比例），这样近看不会"虚高"。
   * 这套分级同时把算力花在看得见的地方：区级一屏一万五千栋也只画最简形状。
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

  /** 每帧最多画多少栋。中间缩放级别一屏可达 1.3 万栋，其中大量是 1–2 px 的
   *  小体块 —— 它们只是"城市质感"，丢掉不影响形貌，却能把填充次数砍掉近一半。
   *  超出预算时按尺寸从大到小保留（体块的屏幕尺寸直方图，O(n) 选阈值）。 */
  const MAX_DRAW_BUILDINGS = 9000;
  /** 拖动/缩放期间更小的预算：密集区（街区级 1 万栋）实测 27 fps，
   *  把预算降到 6500 可以把拖动稳到 ~40 fps；松手立刻恢复 9000 全质量。 */
  const MAX_DRAW_BUILDINGS_INTERACT = 6500;
  /** 交互中直接跳过的"世界面积"下限（m²）。这一步在**投影之前**，
   *  所以不仅省填充，还省投影 —— 实测密集区 prep 11 → 6 ms。
   *  100 m² ≈ 街区级 1.6 px²，肉眼就是一层噪点。 */
  const MIN_AREA_M2_INTERACT = 100;
  const SIZE_BUCKETS = [1, 2, 3, 4, 6, 8, 12];

  /* 建筑：屏幕空间挤出的 3D 体块（远近排序 + 日照明暗）
   *
   * 三个关键点：
   *  1. 高度换算 hPx = h · 放大系数 · sin(pitch) / (该处米每像素)
   *     · 正俯视（pitch=0）时 sin=0 —— 从上往下看本来就不该看到"高度"。
   *       旧写法直接用 h/mpp，等于永远按平视算，一改俯仰就全错。
   *     · 分母取**该处**的米每像素（透视下越远越小），
   *       所以远处的楼更矮、近处更高，画面才有纵深。
   *  2. 画家算法：按底面屏幕 y 从远（小 y）到近（大 y）排序。
   *     canvas 没有深度缓冲，排序是唯一可靠的遮挡办法。
   *  3. 只画朝向镜头的那几面墙（屏幕外法线朝下），并按**世界方位**做明暗：
   *     太阳固定在世界里（方位 200°），所以转动地图时明暗会跟着变。
   */
  function drawBuildings(ctx, vp, rect) {
    const payload = state.buildings;
    if (!payload || !payload.buildings) return 0;
    const tBld0 = performance.now();

    const b = viewBounds(vp, rect);
    if (!(b.east > b.west) || !(b.north > b.south)) return 0;
    if (b.east - b.west > 5 || b.north - b.south > 5) return 0;   // 视野离谱，放弃

    // 建筑包围盒是 WGS84，而视野包围盒是底图基准（GCJ）→ 换算回来再裁，
    // 否则视野边缘会错误地多裁/少裁建筑（同 drawCells 里的说明）。
    const shB = useGcj()
      ? gcjShiftAt((b.west + b.east) / 2, (b.north + b.south) / 2, state.gridMeta)
      : null;
    let vw = shB
      ? { west: b.west - shB[0], east: b.east - shB[0],
          north: b.north - shB[1], south: b.south - shB[1] }
      : b;

    // ★ 裁剪窗口上限。
    //   俯仰角一大，屏幕顶端接近地平线，反算出来的包围盒会被拉到几十公里外。
    //   旧代码遇到这种情况**直接放弃整层建筑**（`span > 0.6 就 return 0`），
    //   实测俯仰 ≥58° 时"实绘建筑 = 0"，也就是一抬头城市就没了。
    //   正确做法是把窗口收到中心附近（建筑数据本身只有 10×13 km，
    //   28 km 的窗口足够覆盖），而不是整体放弃。
    const MAX_SPAN = 0.25;
    const spanLon = vw.east - vw.west, spanLat = vw.north - vw.south;
    if (spanLon > MAX_SPAN || spanLat > MAX_SPAN) {
      // ⚠️ 必须以**视野中心**为基准收缩，不能用包围盒中心：
      //    俯仰大时顶角接近地平线，四角反算出来的包围盒中心会整体北移，
      //    按它收缩等于把窗口搬到几十公里外的空地上（实测建筑全被判掉）。
      const cx = vp.center[0] - (shB ? shB[0] : 0);
      const cy = vp.center[1] - (shB ? shB[1] : 0);
      const hl = Math.min(spanLon, MAX_SPAN) / 2, ht = Math.min(spanLat, MAX_SPAN) / 2;
      vw = { west: cx - hl, east: cx + hl, south: cy - ht, north: cy + ht };
    }

    // 包围盒索引只建一次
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
    // 正俯视（俯仰≈0）时看不到体块高度 —— 但**不能整层不画**：
    // 这里只切换绘制方式，改为**只画面要素**（footprint 多边形 + 描边），
    // 不挤出高度、不画墙、不画落影。旧实现在这里直接 return 0，
    // 结果就是"垂直向下看时建筑全没了"。
    const flat = sinPitch < 0.12;

    const lod = state.lod || lodForZoom(vp.zoom);
    const exag = lod.exag;
    const rows = state.pxPerMeterRows;
    const sunX = Math.sin(200 * Math.PI / 180);
    const sunY = Math.cos(200 * Math.PI / 180);

    const pool = state.bldPool || (state.bldPool = []);
    let m = 0;
    const padLon = 0.004, padLat = 0.004;

    // 稀疏投影框架：建筑顶点不再逐个调用高德投影（见函数注释）。
    // 框架覆盖**裁剪窗口**（而不是可能被高俯仰拉到几十公里外的原始视野），
    // 并按跨度自适应加密：双线性插值的误差与格距成正比。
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

    /* 高度位移场：把"抬高 h 米"的屏幕位移真实采样出来（见 buildHeightShiftFrame）。
     *
     * 缓存键含 pitch/bearing/zoom/center —— 相机一变就必须重建，否则位移场会
     * 停留在旧视角上（表现成拖动后建筑集体歪掉）。静止时命中缓存，零开销；
     * 只有视角真正变化的那一帧多付一次 16×16~48×48 的投影采样。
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

    /* 【2026-12-02】纯平移时复用"已投影几何"。
     *
     * 实测（1366×768 拖拽）：bldPrepMs 7–8 ms、bldDrawMs 只有 1–2 ms —— 建筑层的
     * 成本几乎全在"投影 + 裁剪 + 排序"，不在填充。而投影本身是仿射的：相机只平移时，
     * 每栋楼的屏幕坐标整体加同一个 (dx, dy)，排序结果也不变。
     * 所以缓存上一帧的 pool（已投影的顶点数组），纯平移时只做加法、复用排序，
     * 整段 prep 跳过；平移超过 120 px 或缩放/俯仰/方位变化才重新 prep。
     * 代价：平移途中"新露出的边缘"（≤120 px）上的楼要等下一次全量 prep 才出现。
     */
    const camKey = vp.zoom + '|' + state.pitch + '|' + state.bearing + '|'
                 + rect.width + '|' + rect.height + '|' + state.renderDpr
                 + '|' + payload.buildings.length;
    const refNow = vp.project(REF_LON, REF_LAT);
    let reuse = null;
    {
      const c = state.bldGeom;
      if (window.__bldGeomReuse !== false && state.interacting
          /* ★ 有高德底图时禁用几何复用（2026-12-03 真机反馈）。
           * 带底图时拖动中的投影由高德自己的容器变换驱动：AMap 的
           * lngLatToContainer 在拖动过程中返回的是"目标中心"，而底图图像本身
           * 已经被平移了 —— 两者差一个位移。复用路径靠"上一帧几何 + ref 位移"
           * 推算，于是建筑整体滞后于底图，松手后才全量重投影归位。
           * 这个优化只在无底图模式下验证过（8083 实测 50.9→57.2 fps），
           * 底图模式下宁可不用，也不能不跟手。 */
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
      const ring = renderRing(bl);          // 底图模式下已换算到 GCJ-02
      const n = ring ? ring.length : 0;
      if (n < 3) continue;

      /* 【2026-10-28】交互中先按**世界面积**筛一遍（在投影之前 ⇒ 省 prep）。
       * 面积缓存在 `bl._a2`，只在第一次算（每栋一次），之后零开销。 */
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

      // 顶点投影 + 世界绕向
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
      // 交互中（拖动/缩放）自动降级：太小的体块先不画。
      // 松手 260 ms 后会按全质量重画一次，肉眼看不出差别。
      const minPx = state.interacting ? Math.max(2.4, lod.minPx * 1.25) : lod.minPx;
      if ((maxX - minX) < minPx && (maxY - minY) < minPx) continue;

      // 该处的"高度位移场"值（每 HEIGHT_SHIFT_REF_M 米对应的屏幕位移，像素）。
      // 取环上的**第一个顶点**即可：位移场在单栋楼的尺度上是常数级变化，
      // 逐顶点再插值一次纯属浪费（一栋 5~6 个点，1 万栋就是 6 万次）。
      {
        const lo0 = ring[0][0], la0 = ring[0][1];
        shiftAt(lo0, la0, sh);
        rec.sdx = sh.dx * hRefInv;
        rec.sdy = sh.dy * hRefInv;
      }

      const latC = sumLat / n;

      // 日照亮度只跟"环的朝向"有关，而环是静态的 → 算一次缓存起来
      // （顺带把绕向判定也一起缓存，稳态下不再遍历顶点）。
      // 1.8 万栋 × 每栋 5~6 条边 × 每边若干三角函数，每帧重算是纯浪费。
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
          let nx = ey, ny = -ex;               // CCW 外法线
          if (!worldCCW) { nx = -nx; ny = -ny; }
          const lit = Math.max(0, nx * sunX + ny * sunY);
          lumArr[i] = 0.46 + 0.54 * lit;
        }
      }
      rec.lum.set(lumArr);

      // 该处的米每像素 → 高度像素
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

    // ---- 数量预算 + 画家排序 -----------------------------------------
    // 先把候选按屏幕尺寸做一次直方图，超出预算时保留较大的那些（见常量说明），
    // 然后只对保留下来的做"远→近"排序。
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

    // 存下本帧几何，供下一帧纯平移复用（见上文说明）
    state.bldGeom = { key: camKey, ref: refNow, pool, m, k };

    // ---- 小体块：分带 + 按色批量填充 ----------------------------------
    //  为什么：中间缩放级别一屏有一万二到一万五千栋，按栋 fillRect 就是
    //  两三万次填充调用，实测 21–29 ms/帧（DPR 1.75），是达标的最后一道坎。
    //  做法：按屏幕 y 切成 8 条带（画家顺序天然就是自上而下），带内把
    //  矩形按"高度档 × 明暗档"塞进色桶，每桶只发一次 fill —— 填充次数从
    //  几万降到几百。带与带之间顺序仍然严格正确，带内同色块无所谓顺序。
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

      /* ★ 位移必须按"真实楼高 × 放大系数"算，**不能**从 hPx 反推。
       *
       * 踩过的坑（2026-09-28，用户截图反馈"建筑成了巨大平面"）：
       * 我原来写 `hEff = hPx / (exag·sinPitch)`，想保证位移与墙体同高。
       * 但 hPx 有 **280 px 上限**、且远处的 pxm 很小，反推出来的 hEff 会爆掉
       * （实测最差 hEff=150 而 exag=1.35 ⇒ 等效 200 m），
       * 再乘 zoom 16/俯仰 69° 下可达 60 px 的位移场 ⇒ 一栋几像素的小楼被推开
       * 上百像素，画成横贯全屏的浅灰长条。
       * 正确做法：rec.h 是真实楼高（有界），乘上同一个 exag 就与墙体一致。
       */
      const hForShift = rec.h * exag;
      const shx = rec.sdx * hForShift / HEIGHT_SHIFT_REF_M;
      const shy = rec.sdy * hForShift / HEIGHT_SHIFT_REF_M;
      const topX = (i) => sx[i] + shx;
      const topY = (i) => sy[i] - hPx + shy;

      const band = Math.min(BANDS - 1, (rec.cy / bandH) | 0);
      if (band !== curBand) { flushBands(); curBand = band; }

      // 0) 小体块快路径：包围盒画"墙带 + 屋顶"两个矩形就够。
      //    实测瓶颈不在计算而在 canvas 调用次数：逐面多边形一栋要 20+ 次
      //    （beginPath/moveTo/lineTo/closePath/fill）。10 px 以下用包围盒
      //    10 px 以下用包围盒代替真实轮廓（实测收到 8 px 反而更慢：
      //    8–10 px 那批改走多边形路径，单栋多次 canvas 调用，得不偿失）。
      const boxW = rec.maxX - rec.minX, boxH = rec.maxY - rec.minY;

      // 0a) 正俯视（俯仰≈0）：只画**面要素**，不挤出高度。
      //     小 footprint 走批量矩形；大一点的用多边形 + 描边，
      //     保证看得出"是一个面"，而不是一团糊。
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
        // 这套是"几像素的小体块"，透视外扩看不出来，仍按包围盒画（省 canvas 调用）
        pushRect(buckets[ht * 6 + lt], rec.minX, rec.maxY - hPx, boxW, hPx + 0.7);
        pushRect(buckets[BUCKETS_W + ht], rec.minX, rec.minY - hPx, boxW, boxH + 0.7);
        continue;
      }

      // 先挑出朝向镜头的墙面（屏幕外法线朝下 ≈ 朝向观察者）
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

      // 1) 落地阴影：只有体块够大、且当前分级允许时才画
      if (lod.shadow && hPx > 8) {
        ctx.beginPath();
        ctx.moveTo(sx[0], sy[0]);
        for (let i = 1; i < n; i++) ctx.lineTo(sx[i], sy[i]);
        ctx.closePath();
        ctx.fillStyle = 'rgba(18,26,38,0.26)';
        ctx.fill();
      }

      // 2) 墙面。
      //    性能实测：一栋逐面填充要 20+ 次 canvas 调用（beginPath/moveTo/…/fill），
      //    上万栋就是几十万次调用 —— 这是中间缩放级别的主要开销。
      //    体块小于 lod.wallBatchPx 时逐面明暗根本看不出来，于是把所有墙面
      //    合成**一条路径、一次填充**（用平均亮度），填充次数约减半。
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

      // 3) 顶面（同样按透视位移）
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

  /* ======================================================== 高德底图（可选） */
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
      // 只走官方 CDN。
      // 曾经把本地 /static/vendor/amap.js 排在第一位，但该文件并不存在：
      // 每次加载都会在控制台留一条 404（底图靠回退仍能出来），
      // 属于"看着像坏了"的噪音，直接去掉。
      await loadScript([
        `https://webapi.amap.com/maps?v=2.0&key=${encodeURIComponent(key)}`,
      ], 15000);
    }
    if (!window.AMap) throw new Error('高德脚本未能加载');

    const div = document.createElement('div');
    div.id = 'amap-container';
    div.style.cssText = 'position:absolute;inset:0;z-index:0;';
    container.insertBefore(div, container.firstChild);

    // ★ 高德只负责"底图 + 倾斜后的地面透视"，建筑体块由我们自己画。
    //   原因：高德的 3D 建筑要到 zoom ≥ 17 才出现，而本产品的主视角是
    //   区级（zoom 12–15）——那个尺度下高德根本不渲染体块。
    //   与其等它，不如自绘：才能和风场共用同一套投影，严格对齐。
    //
    // ★★ 2026-10-28 修：**影像图不是 mapStyle，而是卫星瓦片图层**。
    //   原来给"高德影像"传 `amap://styles/satellite`，高德并不认这个样式名，
    //   于是和"高德地图"渲染得一模一样（用户实测发现）。
    //   正确做法：`layers: [new AMap.TileLayer.Satellite()]`（需要路网再叠 RoadNet）。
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
        delete mapOpts.mapStyle;      // 影像模式下 mapStyle 无意义，去掉避免干扰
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

    // ★ 关掉高德自带的建筑图层。
    //   建筑体块由我们自己画（见上方说明），高德再渲染一套是纯重复开销：
    //   高倍放大到密集区时，它是最主要的掉帧来源之一（低配/集显机器尤其明显）。
    //   setFeatures 是 AMap JS API 2.0 的接口；老版本没有就忽略。
    try {
      if (typeof map.setFeatures === 'function') {
        map.setFeatures(['bg', 'road', 'point']);
        console.info('[map3d] 已关闭高德自带建筑图层（建筑由本地渲染器绘制）');
      }
    } catch (e) { /* 忽略：接口不存在或版本差异 */ }

    return map;
  }

  /** 探测浏览器是否在用**软件渲染**（即没开硬件加速）。
   *
   *  为什么值得专门提示：实测拖动时主线程的大头是**高德自己的 3D 矢量渲染**
   *  （约占 65%，我们自己的绘制只占 8–12%）。如果浏览器回退到
   *  SwiftShader / llvmpipe 这类软件渲染，这一项会慢好几倍 ——
   *  用户只会觉得"这个网站卡"，却不知道原因在浏览器设置里。 */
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

  /* ---------------------------------------------------- 拖动节流
   *
   * 【为什么必须自己做】实测：拖动时主线程 65% 被**高德自身**占用
   * （我们自己的绘制只占 8–12%），而且它是在**每次 mousemove 事件里同步重绘**
   * 整幅矢量底图 —— 单次约 40 ms。真实鼠标拖动每秒会产生 60–125 次事件，
   * 40 ms × 100 次/秒 = 4 秒的活要在 1 秒内干完，主线程必然被彻底占满，
   * 表现就是"拖不动、掉帧特别严重"（用合成事件按 20 Hz 拖动是复现不出来的）。
   *
   * 做法：关掉高德自带的拖动，由我们接管，把位移**累积起来按固定频率提交**
   * （约 22 次/秒）。高德的重绘次数因此与鼠标事件率解耦：再快的鼠标也只是
   * 让 pending 累加，不会放大高德的开销。位移始终用 containerToLngLat 换算，
   * 带俯仰/旋转也准确。
   */
  function installDragThrottle(container, map) {
    if (!map || !map.containerToLngLat || !map.setCenter) return;
    try { map.setStatus({ dragEnable: false }); } catch (e) { return; }

    const RATE_MIN_MS = 16;             // 最快约 60 Hz（2026-10-28：原 45 ms/22 Hz 是拖动发涩的来源）
    const RATE_MAX_MS = 260;            // 最慢约 4 Hz（机器实在带不动时）
    const BUDGET = 0.4;                 // 允许高德占用主线程的比例上限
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
        map.setCenter(target, true);     // true = 立即到位，不要动画
      } catch (e) { /* 版本差异：忽略，保持可用 */ }
      // 自适应：把这次的实际耗时当作"高德一次重绘的成本"，
      // 按预算反推下一次的间隔 —— 机器快就勤提交，机器慢就自动放慢，
      // 保证拖动时主线程始终留有余量给渲染与合成。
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
    // 触摸同理（单指拖动）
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

  /* ======================================================== 视角控制器
   *
   * 右下角的 3D 球形控件：**画出来的一个球**（球体 + 经纬网 + 北向标记）。
   *   · 左右拖动 Δx → 绕当前视野中心转动 Δx · k 度方位
   *   · 上下拖动 Δy → 改变 Δy · k 度俯仰（向上拖 = 抬高视线看远处）
   *   · 双击 / 「复位」→ 回到俯仰 50°、方位 0°
   *
   * 【球的朝向怎么算】把地球当单位球（x=东、y=北、z=天顶）。视角为
   * 俯仰 p、方位 b 时，"世界天顶"应当投影到屏幕
   * u = (sin p·sin b, −sin p·cos b, cos p)（屏幕 y 向下）。
   * 求一个把 (0,0,1) 转到 u 的旋转，把经纬网整体旋转后正交投影即可：
   * 俯仰 0 时正好从北极下看（北极点在球心），方位转动时经纬网跟着转，
   * 与拨动它的方向一致。方位符号与高德"顺时针旋转"的约定一致。
   *
   * 【为什么必须是"相对增量"而不是"绝对位置"】
   * 旧实现把"旋钮"位置**绝对映射**成角度：俯仰 = 旋钮离中心的距离、
   * 方位 = 旋钮相对中心的方向。后果是鼠标一按下就"跳"到光标处 ——
   * 离中心稍远俯仰就冲到 70°，方位还会绕圈，手感极其灵敏、完全不可控。
   * 现在按下时只记起点，之后**只按位移增量累加**：滑多少转多少，
   * 拖动方向与转动方向严格对应，和用手拨球一致。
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

    // 灵敏度（度/像素）：球直径 108 px，横着划一整屏宽度约 400° 方位、
    // 竖着划约 200° 俯仰（俯仰会被夹到 0–PITCH_MAX_DEG）。想更灵敏就调大这两个值。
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

    /** 构造"把世界天顶转到当前视角方向"的旋转（Rodrigues），
     *  返回一个把世界坐标 (x东, y北, z天顶) 映射到屏幕坐标 (x右, y下, z朝观察者) 的函数。 */
    function makeRotation(pitchDeg, bearingDeg) {
      const p = pitchDeg * Math.PI / 180, b = bearingDeg * Math.PI / 180;
      const sp = Math.sin(p), cp = Math.cos(p);
      // 世界天顶应当投影到 u（屏幕坐标，y 向下 → u.y 为负表示在中心上方）
      const ux = sp * Math.sin(b), uy = -sp * Math.cos(b);
      let ax = -uy, ay = ux, az = 0;                 // (0,0,1) × u
      const al = Math.hypot(ax, ay, az);
      if (al < 1e-6) return (x, y, z) => [x, y, z];  // 俯仰 0：无旋转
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

      // 球体本体：径向渐变模拟受光，边缘稍亮做出球感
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
        if (d < -0.12) return;                     // 背面不画（球体自己会挡住）
        const alpha = emphasize ? 0.7 : 0.18 + 0.42 * Math.max(0, d);
        bctx.beginPath();
        bctx.moveTo(cx + a[0] * R, cy + a[1] * R);
        bctx.lineTo(cx + b2[0] * R, cy + b2[1] * R);
        bctx.strokeStyle = 'rgba(160,205,255,' + alpha.toFixed(3) + ')';
        bctx.lineWidth = emphasize ? 1.2 : 0.9;
        bctx.stroke();
      };
      // 纬线（赤道加亮）
      for (let lat = -60; lat <= 60; lat += 30) {
        const rr = Math.cos(lat * D2R), z = Math.sin(lat * D2R);
        for (let lon = 0; lon < 360; lon += 12) {
          const a0 = lon * D2R, a1 = (lon + 12) * D2R;
          seg(rr * Math.cos(a0), rr * Math.sin(a0), z,
              rr * Math.cos(a1), rr * Math.sin(a1), z, lat === 0);
        }
      }
      // 经线
      for (let lon = 0; lon < 360; lon += 30) {
        const c0 = Math.cos(lon * D2R), s0 = Math.sin(lon * D2R);
        for (let lat = -90; lat < 90; lat += 12) {
          const p0 = lat * D2R, p1 = (lat + 12) * D2R;
          seg(c0 * Math.cos(p0), s0 * Math.cos(p0), Math.sin(p0),
              c0 * Math.cos(p1), s0 * Math.cos(p1), Math.sin(p1), false);
        }
      }

      // 北向标记 = 世界天顶在当前视角下的落点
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
      // ★ 标记"这一小段时间由我们自己驱动视角"。
      //   原因：高德的 setPitch / setRotation 是**带动画**的，动画期间会连续
      //   触发 pitchchange / rotatechange，而 sync() 会把地图的**中间值**读回来
      //   覆盖 state —— 于是我们刚设的目标值立刻被抢走，表现为
      //   ① 拖动时状态反复回弹、手感极不稳定；② 点「复位」后停在半路
      //   （实测复位后读数是俯仰 56°/方位 49°，而不是 50°/0°）。
      //   这里的做法：驱动期间忽略俯仰/方位的回读（中心与缩放照常同步）。
      state.drivingView = true;
      clearTimeout(state.driveTimer);
      state.driveTimer = setTimeout(() => { state.drivingView = false; }, 700);
      const vp = state.viewport;
      state.pitch = clampPitch(state.pitch);      // 统一夹住，别让 state 比底图还大
      if (vp && vp.kind === 'mercator') {
        // 无底图模式：旋转与俯仰由我们自己的投影承担
        vp.rot = state.bearing * Math.PI / 180;
        vp.pitchScale = Math.max(0.3, Math.cos(state.pitch * Math.PI / 180));
      } else if (map && map.setPitch) {
        try {
          // ★ 第二个参数 true = **立即生效、不要动画**。
          //   高德的 setPitch/setRotation 默认带动画，会在两个角度之间线性插值：
          //   从 359° 设到 1° 时它会走 −358° 的"远路"，看起来就是
          //   "我往右转 30°，它却向左转了 330°"。立即生效则没有插值。
          map.setPitch(state.pitch, true);
          map.setRotation(state.bearing, true);
        } catch (e) { /* 版本差异：忽略 */ }
      }
      render();
      scheduleDraw();
    }

    // 拖动交互：相对增量，滑多少转多少（鼠标与触摸都支持）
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

    // 滚轮：在球上滚动 = 改变**俯仰**（观察视角角度），不是缩放底图。
    //   · stopPropagation 必须加：球挂在 container 里，不挡住就会冒泡到
    //     container 的 wheel → 变成放大/缩小（建筑被"拉长"）。
    //   · deltaMode：0=像素、1=行、2=页，换算成像素再乘灵敏度。
    //   · 向上滚（deltaY<0）→ 抬高视角（俯仰变大）；向下滚 → 更接近俯视。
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

  /* ======================================================== 无底图时的交互 */
  /** 记住当前观察位置。切换底图时会重建地图，用它来**无缝恢复**，
   *  而不是把用户调好的位置复位（用户明确要求）。 */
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
      // ★ 标记"交互中"，与高德模式一致：绘制降频 + 降细节。
      //   旧实现在这里每个 mousemove 都直接 draw() —— 全量重绘没有任何节流，
      //   真实鼠标一秒上百个事件就是上百次重绘，这正是"无底图也卡"的根因。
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
      // 把屏幕位移换算回"未旋转 / 未压扁"的世界方向，
      // 否则旋转或俯仰之后拖动方向会和手指不一致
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
      scheduleDraw();          // 节流绘制（原为 draw()，每次事件全量重绘）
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

  /* ======================================================== 初始化 */
  async function init(container, opts) {
    const onStatus = opts.onStatus || (() => {});
    state.onStatus = onStatus;      // 渲染后端（WebGL 瓦片加载）也要能报进度
    // 诊断层：?diag=1 或控制台执行 Map3D.diag(true)；用 localStorage 记住，重载不丢
    try {
      const q = new URLSearchParams(location.search).get('diag');
      state.diag = (q === '1') || (localStorage.getItem('lw.diag') === '1');
    } catch (e) { state.diag = false; }
    state.requestDraw = scheduleDraw;  // 瓦片异步加载完成后要能主动请求重绘
    // 切换底图时保留观察位置（详见 rememberView）
    const keep = (opts.preserveView !== false) ? state.lastView : null;
    state.host = container;
    state.loadErrors = [];

    // ★ 重新初始化（切换底图）时必须丢掉旧画布。
    //   app.js 的 reinitMap() 会先 host.innerHTML='' 清空宿主，此时旧画布
    //   虽然还挂在 state 上，却已经不在文档里；而 ensureCanvas() 看到
    //   state.canvas 非空就直接返回 —— 于是后面所有绘制都画到那块
    //   看不见的旧画布上。实测表现：切到「无底图」整块地图空白。
    state.canvas = null;
    state.ctx = null;
    state.amap = null;
    state.hasBasemap = false;
    state.useAmap3D = false;
    state.pxPerMeterRows = null;

    const vp = createViewport();
    state.viewport = vp;
    ensureCanvas();

    /* 【2026-12-03】渲染后端（P0）：canvas2d 与 webgl 二选一，见 renderer.js。
     * 现在只有 canvas2d 实现；请求 webgl 会自动退回，功能不受影响。
     * 接口固定为 frame(ctx, vp, rect, state) → {cells,buildings,trees,ms}，
     * P2 的 WebGL 后端只要实现同一个方法即可整体替换绘制，无需再动这里。 */
    if (window.Renderer) {
      const pick = window.Renderer.resolve();
      state.backendName = pick.kind;
      state.backendWhy = pick.why;
      state.gpuInfo = pick.cap;
      const hooks = {
        drawCells: drawCells, drawBuildings: drawBuildings, drawTrees: drawTrees,
        /* WebGL 上下文丢失时的回退：销毁 GL 后端、重建 canvas2d、立即重绘。
         * 同时让 renderer 记住本机以后都走 canvas2d，避免每次开图先炸一次。 */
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
        // ★ 2026-10-28：建筑画布优先挂成 AMap.CustomLayer —— 由高德在**它自己的渲染帧**
        //   里回调我们 draw()，建筑和底图同一帧合成，彻底消掉"建筑慢半拍"。
        //   失败（旧版本/无此 API）就退回原来的覆盖画布。
        //   用 ?cl=0 可强制走旧模式做 A/B。
        // ★ 2026-10-28：默认**不用** CustomLayer。
        //   真机反馈：挂在 CustomLayer 上时，拖动过程中高德**不回调 render()**
        //   （它只是平移自己那块图层画布），于是建筑/风场在拖动期间**完全不动**，
        //   松手才跟上 —— 比原来更卡。改用「覆盖画布 + 自驱 rAF 循环」（见 startInteractLoop），
        //   重绘不再依赖任何高德回调，拖动期间稳定 30~60 fps。
        //   `?cl=1` 可切回 CustomLayer 做 A/B。
        const wantCL = new URLSearchParams(location.search).get('cl') === '1';
        let clOK = false;
        if (wantCL && window.AMap && window.AMap.CustomLayer) {
          try {
            // 交给高德托管：先从宿主里摘掉（否则会变成"覆盖画布 + 图层"双份）
            if (state.canvas.parentNode) state.canvas.parentNode.removeChild(state.canvas);
            const layer = new window.AMap.CustomLayer(state.canvas, {
              zIndex: 130, zooms: [3, 20],
            });
            layer.render = () => {
              if (state.suspendDraw) return;
              // 同一套节流：交互中 ≤30 fps、静止 ≤25 fps，避免把主线程喂满
              const now = performance.now();
              const gap = state.interacting
                ? Math.max(MIN_DRAW_INTERVAL_INTERACT, state.interactGap || 0)
                : MIN_DRAW_INTERVAL;
              if (now - state.lastDraw < gap) return;
              state.lastDraw = now;
              try { draw(); } catch (e) { /* 单帧异常不能拖垮底图 */ }
            };
            map.add(layer);
            state.customLayer = layer;
            clOK = true;
            console.info('[map3d] 建筑层已挂到 AMap.CustomLayer（与底图同帧渲染）');
          } catch (e) {
            console.warn('[map3d] CustomLayer 挂载失败，退回覆盖画布', e);
          }
        }
        if (!clOK) container.appendChild(state.canvas);   // 兜底：画布盖在底图上
        const sync = () => {
          const c = map.getCenter();
          vp.center = [c.getLng(), c.getLat()];
          vp.zoom = map.getZoom();
          try {
            // 自己驱动视角期间不回读俯仰/方位（见 apply() 里的说明）
            if (map.getPitch && !state.drivingView) state.pitch = map.getPitch();
            if (map.getRotation && !state.drivingView) state.bearing = map.getRotation();
          } catch (e) { /* 忽略 */ }
          // 标记"正在交互"：拖动/缩放期间按低细节画（见 drawBuildings），
          // 停下来 260 ms 后恢复全质量并重画一次。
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
          try { map.on(ev, sync); } catch (e) { /* 事件名可能不存在 */ }
        });
        sync();

        // ★ 无缝切换底图：之前调好的观察位置要恢复，不要复位
        if (keep) {
          try {
            map.setCenter(new window.AMap.LngLat(keep.center[0], keep.center[1]), true);
            map.setZoom(keep.zoom, true);
            map.setPitch(keep.pitch, true);
            map.setRotation(keep.bearing, true);
          } catch (e) { /* 版本差异：忽略 */ }
          state.pitch = keep.pitch;
          state.bearing = keep.bearing;
          sync();
          console.info('[map3d] 已恢复切换前的观察位置',
                       keep.center, keep.zoom, keep.pitch + '°', keep.bearing + '°');
        }

        // 视角控制器
        state.orbit = createOrientationWidget(container, map);

        // 接管拖动并按固定频率提交位移（见 installDragThrottle 的说明）
        installDragThrottle(container, map);

        // 建筑一律由本渲染器绘制（见 tryLoadAmap 的说明）。
        // useAmap3D 只用来记录"底图是否支持俯仰"，不再用来关掉自绘建筑。
        state.useAmap3D = false;
        // 顺手探测一次浏览器是否在用软件渲染，结果会显示在页面上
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
        // 无缝切换：沿用原来的中心/缩放/俯仰/方位，不再重新适配视野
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

    // 无底图模式：把画布底色改成白色 —— 深色底与风场最低档的深蓝太接近，
    // 分不清"没数据"和"低风速"，白色底一眼就能看出哪里没有数据。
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
    // 俯仰会把地面在纵向压扁（pitchScale = cos(pitch)），
    // 适配时要把它算进去，否则视口上下会空出很大一块。
    const zLat = Math.log2(rect.height /
      (TILE * (yS - yN) * Math.max(0.3, vp.pitchScale || 1)));
    vp.zoom = Math.max(9, Math.min(18, Math.min(zLon, zLat) - 0.1));
  }

  /* ======================================================== 对外接口 */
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
        // 俯仰后地面视野变大、域看着变小：把边界**收窄**（等效拉近）。
        // ⚠️ 不能用 setZoom(getZoom()+0.55)：那样每调一次视野就再加一次，
        //    实测连点几次 fit 后 zoom 会从 12.8 一路涨到 15.2。
        //    收窄边界的写法是幂等的。
        const cx = (w + e) / 2, cy = (s + n) / 2;
        const k = state.pitch > 15 ? 0.74 : 1.0;
        const hw = (e - w) / 2 * k, hh = (n - s) / 2 * k;
        // 中心再往南压一点：视线向北看，倾斜出来的城市体块正好落在中上部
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

  /** 设置渲染质量。格子数很多时，把每格最小像素尺寸调大以省算力。 */
  function setMaxCells(n) {
    state.maxCells = n;
    scheduleDraw();
  }

  /** 屏幕像素 → 该处格子的值（悬停用）。
   *  前端持有完整数据，直接查表，无需网络请求。 */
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
    /* ---- 视角控制 ----
     * 原来为「小区精算」的框选加的正俯视约束（框选已随该功能删除），
     * 但 getView/setView 仍在用（顶部视角控件要读当前俯仰/方位）。
     */
    getView: () => ({ pitch: state.pitch, bearing: state.bearing }),

    /** 调试：在高德地图上放一个**高德自己的** Marker，再和我们的投影对比。
     *  用来判断"俯仰下高德的渲染与它自己的 lngLatToContainer 是否一致"。
     *  返回两者的屏幕坐标与差值（px）。 */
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

    /** 调试：带底图时比较"仿射近似"与"逐点 lngLatToContainer"的像素误差。
     *  在视口内取 n×n 网格点，返回最大/平均误差（px）。正常应 < 1 px；
     *  若变大，说明该缩放级别下局部线性假设不成立，需要减小采样步长或加大采样点。 */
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
    /** 围绕**容器像素点**缩放（放大 factor>0 / 缩小 factor<0），保持该点下的地物不动。
     *
     *  ⚠️ 实测踩过的两个坑（都不要重犯）：
     *  ① `setZoomAndCenter(zoom, center, true, new AMap.Pixel(x,y))` 的**第 4 个参数
     *     会被高德忽略** —— 实测锚点漂了约 1200 px，等于每次都缩到"旧中心"。
     *  ② 用 `containerToLngLat` 反算锚点经纬度、再按 `2^Δzoom` 缩放偏移量的**解析公式
     *     也对不上**（漂 ~165 px）—— 它假定底图是理想墨卡托，而实际有偏差。
     *
     *  正确做法（实测漂移 **0 px**）：只用 2 参数形式，自己算新中心 ——
     *    用同一坐标系里"每像素经纬度"的**局部比例**（在中心附近各取 100 px 采样），
     *    则缩放 N 级后，要让像素点 P 下的地物不动，中心需要移动
     *        (P − 中心) · (1 − 2^-N)   像素
     *    （推导：P 相对中心的偏移量在缩放后变成 ×2^-N，要补回差额 ×(1−2^-N)）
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
      // 局部比例：在中心附近取 100 px 的两个方向采样，避免受非线性影响
      const p0 = map.containerToLngLat(new window.AMap.Pixel(cp.x, cp.y));
      const p1 = map.containerToLngLat(new window.AMap.Pixel(cp.x + 100, cp.y));
      const p2 = map.containerToLngLat(new window.AMap.Pixel(cp.x, cp.y + 100));
      const dLonPerPx = (p1.getLng() - p0.getLng()) / 100;
      const dLatPerPx = (p2.getLat() - p0.getLat()) / 100;   // 已含负号
      if (!isFinite(dLonPerPx) || !isFinite(dLatPerPx)) return cur;
      const k = 1 - Math.pow(2, cur - next);                 // = 1 − 2^-N
      const newC = new window.AMap.LngLat(
        c.getLng() + (px - cp.x) * k * dLonPerPx,
        c.getLat() + (py - cp.y) * k * dLatPerPx);
      try {
        map.setZoomAndCenter(next, newC, true);
      } catch (e) {
        return cur;                                          // 版本差异：忽略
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
    /** 对齐体检：在带俯仰时抽样比较"底图投影"与"我们渲染用的投影"。
     *
     *  起因：用户反馈"风场格子/建筑看着有点悬浮、不贴底图"。
     *  若两者用的是同一个投影，误差应为 0；出现系统性偏差就说明有问题。
     *  控制台执行 `Map3D.debugAlign()` 可看到逐点误差（像素）。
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
    /** 挤出精度体检：**直接对比新旧两种算法**与真实投影的误差。
     *
     *  真实值：把经纬度抬高 h 米（纬度减 h/111320）后用底图投影 —— 这是"正确顶端"。
     *  旧算法：屏幕空间纯竖直位移 `y − h·sin(pitch)/米每像素`（正交近似）。
     *  新算法：`buildHeightShiftFrame` 采样出来的高度位移场 × h。
     *
     *  控制台执行 `App.debug().Map3D.debugExtrudeCheck()` 即可看到改进量。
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
    /** 诊断出口：拿到底图实例与内部状态，便于在控制台做性能对照实验。
     *  例如 Map3D.debug().map.setFeatures(['bg','road']) 临时关掉标注。 */
    debug: () => ({ map: state.amap, state: state, viewport: state.viewport }),
  };
})();
