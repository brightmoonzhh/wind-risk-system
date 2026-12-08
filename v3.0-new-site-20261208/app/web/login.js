/* =========================================================================
 * 荔湾区大风风险图 · 登录页（地球 + 风场气流 + 登录转场）
 *
 * 这一层只干三件事：
 *   1. 画一颗缓慢自转的地球（大洲/国家轮廓 + 经纬网 + 风场流线）；
 *   2. 收账号密码，POST /api/login，成功就播 2 秒"飞向荔湾"的转场；
 *   3. 转场期间回调 onLogin()（让 app.js 并行加载地图/风场/建筑）。
 *
 * 坐标系与画面
 * ------------
 * 正射投影（orthographic）：把地球当成一个圆盘，屏幕上的点 = R·sin(角距)。
 *   · 透过率用 z>0 判断（背面不画），所以轮廓在圆盘边缘自然消失；
 *   · 放大就是把 R 变大（R 越大，可见的球面越小，越像"俯冲下去"）；
 *   · 镜头中心用 (lon, lat) 表示，聚焦荔湾就是把它转到 (113.2475, 23.1125)。
 *
 * 性能
 * ----
 * 世界轮廓共 1 万多个点。放大后如果逐点投影再交给 canvas 裁掉，会白白烧 CPU，
 * 所以每条环预存了"包围圆"（中心 + 半径），先按视角的可见半角做粗筛。
 *
 * 数据：/static/world.js（window.WORLD，由 _prep_globe.py 生成）
 * ========================================================================= */

'use strict';

/* 会话令牌**只放内存**（用户 2026-10-29 要求：刷新页面 / 关掉页面都要重新登录）。
 *
 * 为什么不用 cookie：cookie 天生跨刷新、跨标签页，还可能有 Max-Age 活到 7 天，
 * 做不到"刷新即重新登录"。这里：
 *   · 不写 cookie、不写 localStorage / sessionStorage —— 页面一重载就没了；
 *   · 每个 /api 请求带 `Authorization: Bearer <token>`（app.js / history.js 读这里）。
 * 表单一提交就由 /api/login 下发 token，存在这个对象里，随页面生命周期消失。 */
window.LWAuth = window.LWAuth || {
  token: null,
  headers() {
    return this.token ? { 'Authorization': 'Bearer ' + this.token } : {};
  },
  clear() { this.token = null; },
};

window.LoginScreen = (function () {
  const D2R = Math.PI / 180;
  const $ = (id) => document.getElementById(id);

  // 转场动画总时长（用户 2026-10-29：3 秒，含最后的黑屏）
  const DUR_EXIT = 3000;
  const ZOOM_MAX = 320;       // 终点倍率：荔湾区约占屏幕 1/4，再大反而看不出形状
  const ZOOM_END = 2500;      // 俯冲到底（0.62 → 320 倍）的时刻
  const BLACK_IN = 2400;      // 开始压黑（ms，从点击算）
  const REVEAL = 2600;        // 黑屏压满 → 撤掉登录层、开始淡出
  const BLACK_OUT_MS = 350;
  const DONE_AT = 2960;       // 收尾：移除登录层 DOM、停 rAF

  const state = {
    cv: null, ctx: null, W: 0, H: 0, dpr: 1,
    R0: 300,                  // 静止时的球半径（像素）
    lon: 40, lat: 14,         // 镜头中心（度）—— 起始放印度/中亚一侧：
                              // 到中国只有 73°，1.25 秒转完约 58°/s，慢得看得清
    zoom: 1,
    spin: 4.2,                // 自转速度（度/秒）
    cx: 0, cy: 0,             // 球心屏幕坐标
    phase: 'idle',            // idle | exit | done
    exitT0: 0,
    lastT: 0, raf: 0,
    rings: [], gz: null, liwan: null, target: null,
    particles: [],
    time: 0,
    onLogin: null,
  };

  /* ---------------------------------------------------------------- 几何预处理 */
  function prepData() {
    const W = window.WORLD;
    if (!W) return false;
    state.target = W.target;
    const rings = [];
    for (const c of W.countries) {
      for (const flat of c.r) {
        const n = flat.length / 2;
        if (n < 3) continue;
        const pts = new Float64Array(flat);
        // 包围圆（经纬度近似）：经度按纬度缩放后再算"角半径"
        let lo0 = 999, lo1 = -999, la0 = 999, la1 = -999;
        for (let i = 0; i < n; i++) {
          const lo = pts[i * 2], la = pts[i * 2 + 1];
          if (lo < lo0) lo0 = lo; if (lo > lo1) lo1 = lo;
          if (la < la0) la0 = la; if (la > la1) la1 = la;
        }
        const cLon = (lo0 + lo1) / 2, cLat = (la0 + la1) / 2;
        const dLon = (lo1 - lo0) / 2 * Math.cos(cLat * D2R);
        const dLat = (la1 - la0) / 2;
        rings.push({
          pts, n, china: c.n === 'China',
          cLon, cLat, rad: Math.max(0.4, Math.hypot(dLon, dLat)),
        });
      }
    }
    state.rings = rings;
    // 真实行政边界（每项是若干条 flat 环：[lon,lat,lon,lat,...]）
    state.gz = (W.gz || []).map((f) => new Float64Array(f));
    state.liwan = (W.liwan || []).map((f) => new Float64Array(f));
    // 省级界线（34 个省级单位，约 1.9 万点，2026-10-29 加）
    state.provinces = (W.provinces || []).map((f) => new Float64Array(f));
    return true;
  }

  /* -------------------------------------------------------------------- 投影 */
  let _cosLat = 1, _sinLat = 0, _cosLon = 1, _sinLon = 0, _R = 300;

  function setCamera() {
    _cosLat = Math.cos(state.lat * D2R);
    _sinLat = Math.sin(state.lat * D2R);
    _cosLon = Math.cos(-state.lon * D2R);
    _sinLon = Math.sin(-state.lon * D2R);
    _R = state.R0 * state.zoom;
  }

  /** 经纬度 → 屏幕像素。返回 {x, y, z}，z<=0 表示在背面。 */
  function project(lon, lat) {
    const la = lat * D2R, lo = (lon - state.lon) * D2R;
    const cl = Math.cos(la), sl = Math.sin(la);
    const x0 = cl * Math.sin(lo), y0 = sl, z0 = cl * Math.cos(lo);
    // 先绕 Y 轴（经度）已在上面的 lo 里；再绕 X 轴按中心纬度俯仰
    const y1 = y0 * _cosLat - z0 * _sinLat;
    const z1 = y0 * _sinLat + z0 * _cosLat;
    return { x: state.cx + _R * x0, y: state.cy - _R * y1, z: z1 };
  }

  /** 两条经纬度之间的球面角距（度）。 */
  function angDist(lon1, lat1, lon2, lat2) {
    const p1 = lat1 * D2R, p2 = lat2 * D2R;
    const dp = (lat2 - lat1) * D2R, dl = (lon2 - lon1) * D2R;
    const a = Math.sin(dp / 2) ** 2 +
      Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
    return 2 * Math.asin(Math.min(1, Math.sqrt(a))) / D2R;
  }

  /* ------------------------------------------------------------------ 绘制 */
  function resize() {
    const cv = state.cv;
    if (!cv) return;
    // 性能：登录页是**全屏 canvas 动画**，DPR 2 在大屏上等于 4 倍像素量，
    // 软件渲染/低配机上会直接拖垮合成器（表现为拖影、卡顿）。
    // 这里按屏幕面积把 DPR 上限压到 1.5（超大屏 1.25），肉眼几乎无差别。
    const W = Math.max(1, window.innerWidth);
    const H = Math.max(1, window.innerHeight);
    // 调试：window.__loginDpr 可强制登录画布的 DPR（默认按面积压到 1.5/1.25）
    const dprCap = window.__loginDpr || ((W * H > 2.2e6) ? 1.25 : 1.5);
    const dpr = Math.min(dprCap, window.devicePixelRatio || 1);
    state.W = W; state.H = H; state.dpr = dpr;
    cv.width = Math.round(W * dpr);
    cv.height = Math.round(H * dpr);
    cv.style.width = W + 'px';
    cv.style.height = H + 'px';
    state.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    // 静止时球心略偏出右边缘一点（不是正好贴边）：只露出左大半，同时把画面
    // 中央那块"空"填上一点（用户 2026-10-29 反馈中间空、要往左移）。
    state.R0 = Math.min(H * 0.66, W * 0.42);
    state.cxIdle = W - Math.min(96, W * 0.055);
    if (state.phase === 'idle') {
      state.cx = state.cxIdle; state.cy = H * 0.5;
    }
    setCamera();
  }

  /* 球体绘制（P2 修正）
   *
   * 背景：之前给球体加了"离屏位图缓存"，在**软件光栅**的服务器上收益很大
   * （68.6 ms → 9.9 ms/帧）。但真机（有 GPU）反馈登录动画变卡 —— 原因是缓存
   * 只在"相机不动"时划算；开场缩放时半径每帧都变，缓存每帧都要重建
   * （改画布尺寸 + 径向渐变 + shadowBlur），比直接画到主画布更贵。
   *
   * 现在的策略：
   *   ① 只有探测到软件光栅（或无 Renderer）才启用缓存，硬件加速直接画；
   *   ② 即使启用缓存，也只在"相机已稳定"（key 与上一帧相同）时走缓存；
   *   ③ 可用 window.__loginSphereCache = true/false 强制开关（调试用）。
   */
  let sphereCacheOn = null;
  function sphereCacheEnabled() {
    if (sphereCacheOn !== null) return sphereCacheOn;
    try {
      if (window.__loginSphereCache === true) sphereCacheOn = true;
      else if (window.__loginSphereCache === false) sphereCacheOn = false;
      else sphereCacheOn = !!(window.Renderer && window.Renderer.probe
                              && window.Renderer.probe().software);
    } catch (e) { sphereCacheOn = false; }
    return sphereCacheOn;
  }

  /** 把球体画到任意 2D 上下文（直接画与离屏缓存共用同一段绘制，保证像素一致） */
  function paintSphere(g, ox, oy, R, fillA) {
    const grd = g.createRadialGradient(
      ox - R * 0.35, oy - R * 0.42, R * 0.12, ox, oy, R * 1.02);
    grd.addColorStop(0, `rgba(20, 52, 84, ${(0.55 * fillA).toFixed(3)})`);
    grd.addColorStop(0.55, `rgba(9, 24, 40, ${(0.85 * fillA).toFixed(3)})`);
    grd.addColorStop(1, `rgba(4, 8, 14, ${(0.98 * fillA).toFixed(3)})`);
    g.beginPath();
    g.arc(ox, oy, R, 0, Math.PI * 2);
    g.fillStyle = grd;
    g.fill();
    g.save();
    g.strokeStyle = `rgba(64, 156, 255, ${(0.42 * fillA).toFixed(3)})`;
    g.lineWidth = Math.max(1, Math.min(2.2, R * 0.006));
    g.shadowColor = 'rgba(46, 140, 255, 0.85)';
    g.shadowBlur = Math.min(46, R * 0.09);
    g.beginPath();
    g.arc(ox, oy, R, 0, Math.PI * 2);
    g.stroke();
    g.restore();
  }

  function drawSphere() {
    const { ctx } = state;
    const R = _R;
    // 放大到一定程度后，整屏都是球面中心的颜色（一片蓝），反而没了"地图"感。
    // 所以让它随 zoom 淡出，把画面交还给黑底 + 网格 + 轮廓。
    const fillA = Math.max(0, Math.min(1, (10 - state.zoom) / 7));
    if (fillA <= 0.01) return;

    const key = window.__loginNoCache ? ('nc:' + Math.random())
      : (state.cx.toFixed(1) + '|' + state.cy.toFixed(1) + '|'
         + R.toFixed(1) + '|' + fillA.toFixed(3) + '|' + state.dpr);
    const settled = (key === state.prevSphereKey);
    state.prevSphereKey = key;

    // 相机还在动（开场缩放）或客户端有硬件加速 → 直接画，最省
    if (!sphereCacheEnabled() || !settled) {
      paintSphere(ctx, state.cx, state.cy, R, fillA);
      return;
    }

    let L = state.sphereLayer;
    if (!L || L.key !== key) {
      const pad = 72 + Math.min(46, R * 0.09);   // 给 shadowBlur 留余量
      const side = Math.ceil((R + pad) * 2);
      const cv = (L && L.cv && L.cv.width === Math.round(side * state.dpr))
        ? L.cv : document.createElement('canvas');
      cv.width = Math.round(side * state.dpr);
      cv.height = Math.round(side * state.dpr);
      const c2 = cv.getContext('2d');
      c2.setTransform(state.dpr, 0, 0, state.dpr, 0, 0);
      paintSphere(c2, side / 2, side / 2, R, fillA);
      L = state.sphereLayer = { cv, key, side };
    }
    ctx.drawImage(L.cv, state.cx - L.side / 2, state.cy - L.side / 2,
                  L.side, L.side);
  }

  /** 高倍缩放下才出现的"地方网格"：给俯冲一个尺度参照。
   *  步长从 10° 一路降到 0.001°，始终让屏幕宽度上约 8 格。 */
  const GRID_LADDER = [10, 5, 2, 1, 0.5, 0.2, 0.1, 0.05, 0.02,
    0.01, 0.005, 0.002, 0.001];
  function drawLocalGrid() {
    const z = state.zoom;
    if (z < 2) return;
    const a = Math.min(1, (z - 2) / 5) * 0.55;
    if (a <= 0.01) return;
    const halfDeg = Math.asin(Math.min(1, state.W * 0.55 / _R)) / D2R;
    const want = halfDeg / 4;
    const step = GRID_LADDER.find((s) => s <= want) ||
      GRID_LADDER[GRID_LADDER.length - 1];
    const lonSpan = halfDeg / Math.max(0.3, Math.cos(state.lat * D2R));

    const ctx = state.ctx;
    ctx.save();
    ctx.strokeStyle = `rgba(110, 200, 255, ${(0.24 * a).toFixed(3)})`;
    ctx.lineWidth = 1;
    ctx.beginPath();
    const lat0 = Math.floor((state.lat - halfDeg) / step) * step;
    const lat1 = state.lat + halfDeg;
    const lon0 = Math.floor((state.lon - lonSpan) / step) * step;
    const lon1 = state.lon + lonSpan;
    for (let la = lat0; la <= lat1; la += step) {
      let started = false;
      for (let lo = lon0; lo <= lon1; lo += step / 8) {
        const p = project(lo, la);
        if (p.z > 0) {
          if (!started) { ctx.moveTo(p.x, p.y); started = true; }
          else ctx.lineTo(p.x, p.y);
        } else { started = false; }
      }
    }
    for (let lo = lon0; lo <= lon1; lo += step) {
      let started = false;
      for (let la = lat0; la <= lat1 + step; la += step / 8) {
        const p = project(lo, la);
        if (p.z > 0) {
          if (!started) { ctx.moveTo(p.x, p.y); started = true; }
          else ctx.lineTo(p.x, p.y);
        } else { started = false; }
      }
    }
    ctx.stroke();
    ctx.restore();
  }

  function drawGraticule() {
    const { ctx } = state;
    const R = _R;
    const alpha = Math.max(0.03, Math.min(0.14, 0.1 / state.zoom));
    ctx.strokeStyle = `rgba(120, 200, 255, ${alpha})`;
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let lat = -60; lat <= 60; lat += 30) {
      let started = false;
      for (let lon = 0; lon <= 360; lon += 6) {
        const p = project(lon, lat);
        if (p.z > 0) {
          if (!started) { ctx.moveTo(p.x, p.y); started = true; }
          else ctx.lineTo(p.x, p.y);
        } else { started = false; }
      }
    }
    for (let lon = 0; lon < 360; lon += 30) {
      let started = false;
      for (let lat = -89; lat <= 89; lat += 6) {
        const p = project(lon, lat);
        if (p.z > 0) {
          if (!started) { ctx.moveTo(p.x, p.y); started = true; }
          else ctx.lineTo(p.x, p.y);
        } else { started = false; }
      }
    }
    ctx.stroke();
  }

  function strokeRing(pts, n) {
    const ctx = state.ctx;
    let started = false;
    for (let i = 0; i < n; i++) {
      const p = project(pts[i * 2], pts[i * 2 + 1]);
      if (p.z > 0) {
        if (!started) { ctx.moveTo(p.x, p.y); started = true; }
        else ctx.lineTo(p.x, p.y);
      } else { started = false; }
    }
  }

  function drawCountries() {
    const { ctx } = state;
    const zoom = state.zoom;
    // 放大时线要更细，否则糊成一片
    const lw = Math.max(0.55, Math.min(1.3, 1.05 / Math.sqrt(zoom)));
    const fade = Math.max(0, Math.min(1, (16 - zoom) / 10));    // 110m 粗国界在城市尺度前淡掉（16 倍后完全不画）

    // 可见半角：屏幕对角的一半折算成球面角度
    const maxPx = Math.hypot(state.W, state.H) * 0.52 + 80;
    const capDeg = Math.asin(Math.min(1, maxPx / _R)) / D2R;

    ctx.lineWidth = lw;
    const drawSet = (onlyChina) => {
      for (const r of state.rings) {
        if (onlyChina !== r.china) continue;
        if (angDist(state.lon, state.lat, r.cLon, r.cLat) > capDeg + r.rad + 2) {
          continue;                                     // 粗筛：不在视野里
        }
        strokeRing(r.pts, r.n);
      }
    };

    // 普通国家：细冷色线
    ctx.strokeStyle = `rgba(126, 214, 255, ${(0.52 * fade).toFixed(3)})`;
    ctx.beginPath();
    drawSet(false);
    ctx.stroke();

    // 中国：高亮（轮廓 + 极淡填充），转场时要"现出来"
    // ⚠️ 填充只在低倍时给：高倍下中国多边形跨屏，填充会把整屏刷成一片青色
    //    （实测踩过），所以缩放超过 4 倍就完全不加填充，只留发光轮廓。
    const chinaHi = Math.max(0, Math.min(1, (zoom - 1.6) / 1.6));
    const fillFade = Math.max(0, Math.min(1, (4 - zoom) / 2));
    if (chinaHi > 0.01 && fade > 0.01) {
      ctx.save();
      ctx.strokeStyle = `rgba(150, 240, 255, ${(0.95 * fade * chinaHi).toFixed(3)})`;
      ctx.fillStyle = `rgba(56, 176, 255, ${(0.16 * fade * chinaHi * fillFade).toFixed(3)})`;
      ctx.lineWidth = lw * 1.5;
      ctx.shadowColor = 'rgba(90, 220, 255, 0.9)';
      ctx.shadowBlur = 12;
      ctx.beginPath();
      drawSet(true);
      if (fillFade > 0.01) ctx.fill();
      ctx.stroke();
      ctx.restore();
    }
  }

  /* =========================================================================
   * 登录页地球 · 风场流线（真实大气环流版，2026-10-29 重做）
   *
   * 之前是"随手写的三角函数 + 随机重生粒子"，所以：线短、到处一样、还老是
   * 在同一个地方冒出来 —— 看着就是循环动画。现在按**真实纬向环流**建场：
   *
   *   0–30°   信风（东风，向赤道辐合）
   *   30–60°  西风带（含 200 hPa 急流，向极输送）
   *   60–90°  极地东风（向赤道）
   *   + 定常波：冰岛低压 / 阿留申低压（气旋）、副热带高压（反气旋）、
   *     南半球绕极低压带 —— 这些让**各个地区的流向互不相同**
   *   + 亚洲季风：跨赤道西南气流（100°E 附近）
   *
   * 粒子**连续绕球流动**：跨日期变更线时经度回绕、轨迹断开（不画横跨的线），
   * 不再随机重生 ⇒ 不会出现"某处突然冒出一条线"的循环感。
   * 拖尾按**时间**截断（6 秒），所以风大的地方线自然更长。
   * ========================================================================= */

  const TRAIL_DT = 0.05;        // 每 50 ms 记一个轨迹点
  // 性能：轨迹按**时间**截断。7 秒 ≈ 140 点/条，200+ 条粒子每帧要描 3 万段线；
  // 降到 4.5 秒（≈90 点）后线条依然很长，但每帧描边数少约 35%。
  const TRAIL_AGE = 4.5;
  const TRAIL_MAX = Math.round(TRAIL_AGE / TRAIL_DT);
  const SPEED_K = 0.60;         // (m/s) → 度/秒（西风带约 7°/s，信风 4.2°/s）

  /** 某点、某时刻的风（m/s）：u 向东、v 向北。 */
  function windAt(lon, lat, t) {
    const al = Math.abs(lat);          // 绝对纬度
    const s = lat < 0 ? -1 : 1;        // 半球
    const zg = (mu, sig) => Math.exp(-((al - mu) * (al - mu)) / (2 * sig * sig));

    // 1) 纬向平均环流
    let u = -7.0 * zg(15, 9)           // 信风：东风
      + 11.5 * zg(45, 10)              // 西风带
      - 4.5 * zg(75, 9);               // 极地东风
    let v = -2.6 * s * zg(18, 12)      // 信风：向赤道
      + 1.8 * s * zg(48, 12)           // 西风带：向极
      - 1.2 * s * zg(78, 8);           // 极地：向赤道

    // 2) 急流：中纬西风在 200 hPa 更窄更强，视觉上拉出"长条"
    u += 3.4 * zg(38, 4);

    // 3) 定常波（真实存在的气压中心）：让不同经度的流向不一样
    const eddies = [
      [-35, 62, +1.00, 22],   // 冰岛低压（气旋）
      [175, 55, +1.10, 20],   // 阿留申低压（气旋）
      [-20, 32, -0.90, 18],   // 北大西洋副热带高压（反气旋）
      [150, 30, -0.80, 16],   // 北太平洋副热带高压
      [-45, -55, +1.20, 26],  // 南半球绕极低压带
      [130, -58, +1.00, 24],
      [70, 18, -0.55, 14],    // 南亚高压边
    ];
    for (let i = 0; i < eddies.length; i++) {
      const e = eddies[i];
      let d = lon - e[0];
      if (d > 180) d -= 360;
      if (d < -180) d += 360;
      const dy = (lat - e[1]) / e[3];
      const dx = d * Math.cos(e[1] * D2R) / e[3];
      const r2 = dx * dx + dy * dy;
      if (r2 > 6) continue;
      const w = Math.exp(-r2) * e[2];
      u += w * (-dy) * 9.0;            // 绕中心旋转的切向分量
      v += w * (dx) * 9.0;
    }

    // 4) 亚洲季风：100°E 附近跨赤道的西南气流（夏季风）
    //    强度必须压过信风东风，否则看不出"西南季风"（实测：只加 3.2 时
    //    100°E/10°N 仍是西向 -1.1°/s，被信风吃掉了）
    const mon = Math.exp(-Math.pow((lon - 100) / 45, 2))
      * Math.exp(-Math.pow((lat - 12) / 16, 2));
    u += 6.8 * mon;
    v += 3.2 * mon;

    // 5) 缓慢的大尺度摆动（不要快速抖动，保持"真实环流"的稳定感）
    //    乘 cos(lat)：极区收敛，免得极地风向被摆动带跑
    const wob = Math.sin(lat * D2R * 3 + t * 0.12) * Math.cos(lat * D2R);
    u += 1.2 * wob;
    v += 0.8 * wob;

    return [u, v];
  }

  /** 预先把整条轨迹**倒推**出来。
   *
   * 为什么：轨迹原来是"从空开始一点点长"的，所以刚打开页面时球上几乎没线，
   * 要等好几秒才攒够 —— 用户要的是"一打开就是一堆线在流动"（2026-10-29）。
   * 这里从当前位置沿风场往回积分 TRAIL_MAX 步，直接把历史补满。
   */
  function seedTrail(P) {
    let lon = P.lon, lat = P.lat;
    const back = [];
    for (let i = 0; i < TRAIL_MAX; i++) {
      const w = windAt(lon, lat, 0);
      const cosl = Math.max(0.28, Math.cos(lat * D2R));
      lon -= w[0] * SPEED_K * TRAIL_DT / cosl;
      lat -= w[1] * SPEED_K * TRAIL_DT;
      if (lon > 180) lon -= 360;
      if (lon < -180) lon += 360;
      lat = Math.max(-86, Math.min(86, lat));
      back.push(lon, lat);          // 先推入的是"最近的一步"，越往后越早
    }
    // 反转为"最早 → 最新"，与实时 pushTrail() 的顺序一致
    const t = new Array(back.length);
    for (let i = 0, n = back.length / 2; i < n; i++) {
      t[i * 2] = back[(n - 1 - i) * 2];
      t[i * 2 + 1] = back[(n - 1 - i) * 2 + 1];
    }
    P.trail = t;
  }

  /** 均匀撒在球面上（面积均匀），不是只在正面撒。 */
  function initParticles() {
    // 性能：粒子数随宽度增长，但上限压到 170（原 300）；配合 40 fps 上限，
    // 登录页整体 CPU 约为原来的 1/3，视觉上密度变化很小。
    const N = Math.round(Math.min(170, Math.max(110, state.W / 8)));
    state.particles = [];
    for (let i = 0; i < N; i++) {
      const P = {
        lon: Math.random() * 360 - 180,
        lat: Math.asin(2 * Math.random() - 1) / D2R,   // 面积均匀
        trail: [],
        acc: Math.random() * TRAIL_DT,                // 打散采样相位
      };
      seedTrail(P);                                   // 首帧就有满长度轨迹
      state.particles.push(P);
    }
  }

  function pushTrail(P) {
    P.trail.push(P.lon, P.lat);
    while (P.trail.length > TRAIL_MAX * 2) P.trail.splice(0, 2);
  }

  function drawWind(dt) {
    const { ctx } = state;
    const zoom = state.zoom;
    // 放大到一定倍数后风线就没意义了（一格几十公里），淡出
    const alpha = Math.max(0, Math.min(1, (12 - zoom) / 8));
    if (alpha <= 0.01) return;

    const t = state.time;
    const speedK = SPEED_K;
  state.drawnCount = 0;   // 诊断：本帧实际描边的线条数
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    for (let pi = 0; pi < state.particles.length; pi++) {
      const P = state.particles[pi];
      P.drawn = false;

      // —— 推进（连续绕球，不重生）
      const w = windAt(P.lon, P.lat, t);
      const cosl = Math.max(0.28, Math.cos(P.lat * D2R));
      P.lon += w[0] * speedK * dt / cosl;
      P.lat += w[1] * speedK * dt;
      // 经度回绕（跨 180°）：**不清轨迹** —— 清了会让整条线一瞬间消失
      //（用户 2026-10-29 反馈 "线走到边缘一下整条没了" 就是这个）。
      // 轨迹里保留原始经度，绘制时遇到跨越 180° 的相邻点再断开。
      if (P.lon > 180) P.lon -= 360;
      if (P.lon < -180) P.lon += 360;
      // 极区夹住（同样不清轨迹，免得线在极点附近突然消失）
      if (P.lat > 86) P.lat = 86;
      if (P.lat < -86) P.lat = -86;

      P.acc += dt;
      if (P.acc >= TRAIL_DT) { P.acc = 0; pushTrail(P); }

      // —— 画：**整条轨迹一次描边**，用屏幕空间的线性渐变做"尾透明、头最亮"。
      //    分几段分别描边会在段与段之间留下亮度台阶，看起来像一串珠子/断线
      //    （2026-10-29 实测），所以这里一条路径 + 一个渐变。
      const pts = P.trail;
      const n = pts.length / 2;
      if (n < 4) continue;
      ctx.beginPath();
      let started = false;
      let drew = false;                // 是否真的往路径里加过线段（与"最后一个点可见"无关）
      let prevLon = null;
      let prev = null;                 // 上一个点的投影（用于算球缘交点）
      let tailX = 0, tailY = 0, headX = 0, headY = 0;
      for (let i = 0; i < n; i++) {
        const lo = pts[i * 2], la = pts[i * 2 + 1];
        // 轨迹跨越 180° 经线 → 断开（否则会画出一条横穿地球的假线）
        if (prevLon !== null && Math.abs(lo - prevLon) > 180) {
          started = false; prev = null;
        }
        prevLon = lo;
        const p = project(lo, la);

        if (p.z > 0) {
          if (!started) {
            // 从背面穿到正面：先从球缘交点起笔，线才像"从边缘长出来"
            let sx = p.x, sy = p.y;
            if (prev && prev.z <= 0) {
              const k = prev.z / (prev.z - p.z);
              sx = prev.x + (p.x - prev.x) * k;
              sy = prev.y + (p.y - prev.y) * k;
            }
            ctx.moveTo(sx, sy);
            if (!drew) { tailX = sx; tailY = sy; drew = true; }
            started = true;
          } else {
            ctx.lineTo(p.x, p.y);
          }
          headX = p.x; headY = p.y;
        } else if (started && prev && prev.z > 0) {
          // 正面穿到背面：连到球缘交点再断，线是"一点点滑出边缘"而不是整段消失
          const k = prev.z / (prev.z - p.z);
          const ex = prev.x + (p.x - prev.x) * k;
          const ey = prev.y + (p.y - prev.y) * k;
          ctx.lineTo(ex, ey);
          headX = ex; headY = ey;
          started = false;
        } else {
          started = false;
        }
        prev = p;
      }
      // ⚠️ 这里判断"有没有画过"，**不能**判断最后一点是否可见：
      //    线头一转到球背面 started 就变 false，原来那句 `if (!started) continue;`
      //    会把整条已画好的路径丢掉 —— 这正是"线头碰到边缘整条消失"（2026-10-29）。
      if (!drew) continue;
      if (Math.abs(headX - tailX) + Math.abs(headY - tailY) < 3) continue;

      const grad = ctx.createLinearGradient(tailX, tailY, headX, headY);
      grad.addColorStop(0, `rgba(96, 255, 226, ${(0.06 * alpha).toFixed(3)})`);
      grad.addColorStop(0.4, `rgba(96, 255, 226, ${(0.34 * alpha).toFixed(3)})`);
      grad.addColorStop(0.75, `rgba(110, 255, 232, ${(0.62 * alpha).toFixed(3)})`);
      grad.addColorStop(1, `rgba(170, 255, 245, ${(0.95 * alpha).toFixed(3)})`);
      ctx.strokeStyle = grad;
      ctx.lineWidth = 1.4;
      ctx.stroke();
      state.drawnCount++;          // 诊断用
      P.drawn = true;
    }
    ctx.restore();
  }

  /* 目标锁定环（十字 + 呼吸环 + 橙色扫掠弧）—— **2026-10-29 用户要求删除**：
   * "动画中间那个转圈"就是它。这里保留一行注释说明来龙去脉，代码已移除，
   * 想恢复的话从 _bak_code_20261029-1533/login.js 里抄回 drawTarget() 即可。 */

  /** 真实行政边界（2026-10-29 换掉原来的"计算域凸包"）：
   *  · 广州市：细线
   *  · 荔湾区：目标形状，更亮、带发光
   *
   *  ⚠️ 2026-10-29 用户要求：**不要"放大到某个倍率才显示下一级边界"** ——
   *     所以这两条边界从第一帧就按固定不透明度画，只是随放大自然变大。
   *     （它们在整球尺度上只有几个像素，看起来就是一个亮点，不会突兀。）
   *  数据来自阿里 DataV，已在 prep_globe.py 里做过 GCJ-02 → WGS84 反解。 */
  function strokePoly(ring) {
    const ctx = state.ctx;
    let started = false;
    for (let i = 0; i < ring.length; i += 2) {
      const p = project(ring[i], ring[i + 1]);
      if (p.z > 0) {
        if (!started) { ctx.moveTo(p.x, p.y); started = true; }
        else ctx.lineTo(p.x, p.y);
      }
      // 背面点不断线：区/市尺度下投影偏差可忽略，断线反而更难看出形状
    }
    if (started) ctx.closePath();
  }

  function drawAdmin() {
    const { ctx } = state;
    const zoom = state.zoom;

    // 省级界线（2026-10-29 加）：转场"放大到中国"那段原来是空的，只有国界 +
    // 广州，中间什么都没有。34 个省级单位全部画上。
    // ⚠️ 2026-10-29 用户要求：**一开始就有**，不要随倍率淡入（淡入也算"突然出现"）。
    //    所以这里用固定不透明度，从第一帧就画，和广州/荔湾一致。
    const prov = state.provinces;
    if (prov && prov.length) {
      ctx.save();
      ctx.beginPath();
      for (const ring of prov) strokePoly(ring);
      ctx.strokeStyle = 'rgba(122, 208, 255, 0.55)';
      ctx.lineWidth = 0.9;
      ctx.stroke();
      ctx.restore();
    }

    // 广州市（常显）
    if (state.gz && state.gz.length) {
      ctx.save();
      ctx.beginPath();
      for (const ring of state.gz) strokePoly(ring);
      ctx.fillStyle = 'rgba(56, 170, 255, 0.06)';
      ctx.fill();
      ctx.strokeStyle = 'rgba(130, 220, 255, 0.62)';
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.restore();
    }

    // 荔湾区（常显，最亮）
    if (state.liwan && state.liwan.length) {
      ctx.save();
      ctx.beginPath();
      for (const ring of state.liwan) strokePoly(ring);
      ctx.fillStyle = 'rgba(70, 190, 255, 0.16)';
      ctx.fill();
      ctx.strokeStyle = 'rgba(170, 245, 255, 0.95)';
      ctx.lineWidth = 1.8;
      ctx.shadowColor = 'rgba(90, 220, 255, 0.9)';
      ctx.shadowBlur = 16;
      ctx.stroke();
      ctx.restore();
    }
  }

  /* -------------------------------------------------------------------- 帧 */
  const FRAME_GAP = 24;          // ≈40 fps 上限（60 帧对背景动画没必要）
  function frame(now) {
    const st = state;
    if (!st.ctx) return;
    // 性能：限帧到 ~40 fps。登录页只是背景动画，40 帧肉眼几乎无感，
    // 但每帧绘制成本不变、帧数少 1/3，整页 CPU 直接降下来。
    if (st.lastDrawAt && now - st.lastDrawAt < FRAME_GAP) {
      st.raf = requestAnimationFrame(frame);
      return;
    }
    st.lastDrawAt = now;
    const dt = Math.min(0.05, st.lastT ? (now - st.lastT) / 1000 : 0.016);
    st.lastT = now;
    st.time += dt;

    if (st.phase === 'idle' || st.phase === 'success') {
      // 缓慢自转，方向与转场一致（向东），转场时不会突然反向。
      // success 阶段也保持转：绿球动画那 2 秒里地球不至于"卡住"。
      st.lon += st.spin * dt;
      if (st.lon > 180) st.lon -= 360;
    } else if (st.phase === 'exit') {
      stepExit(now - st.exitT0);
    }
    setCamera();

    const ctx = st.ctx;
    ctx.clearRect(0, 0, st.W, st.H);
    // 调试钩子：window.__loginSkip = {sphere:1, graticule:1, ...} 可逐层关掉，
    // 用来定位"到底哪一层在吃时间"（默认什么都不跳）。
    const SK = window.__loginSkip || {};
    if (!SK.sphere) drawSphere();
    if (!SK.graticule) drawGraticule();
    if (!SK.localGrid) drawLocalGrid();
    if (!SK.countries) drawCountries();
    if (!SK.wind) drawWind(dt);
    if (!SK.admin) drawAdmin();

    if (st.phase !== 'done') st.raf = requestAnimationFrame(frame);
  }

  /* 调试：同步连画 N 帧，返回平均每帧毫秒。
   * 为什么需要它：headless Chromium 在**空闲页面**上只发 ~15 Hz BeginFrame
   * （实测空白页 60 fps、地图页空闲 16 fps、按住拖动才 40–60 fps），
   * 所以 rAF 统计的 FPS 反映的是浏览器节流而不是绘制成本。
   * 这个钩子把一帧的绘制同步跑 N 遍，直接量"画一帧要多少毫秒"。 */
  window.__loginBenchDraw = function (n) {
    n = n || 20;
    if (!state.ctx) return -1;
    const t0 = performance.now();
    for (let i = 0; i < n; i++) {
      const ctx = state.ctx;
      ctx.clearRect(0, 0, state.W, state.H);
      drawSphere();
      drawGraticule();
      drawLocalGrid();
      drawCountries();
      drawWind(0.016);
      drawAdmin();
    }
    return (performance.now() - t0) / n;
  };

  /* ---------------------------------------------------------------- 转场 */
  const ease = (x) => (x = Math.max(0, Math.min(1, x)),
    1 - Math.pow(1 - x, 3));                       // easeOutCubic
  const easeInOut = (x) => (x = Math.max(0, Math.min(1, x)),
    x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
  const lerp = (a, b, t) => a + (b - a) * t;

  /** 匀速为主、只在首尾各 `edge` 比例做平滑加速/减速。
   *
   * 为什么要它：分段缩放（每段都 easeInOut）会"起步—加速—刹停"重复好几次，
   * 看起来就是一顿一顿地跳。这里中段斜率恒定（真·匀速），只在最开头约 14%
   * 把速度从 0 提上来、最后 14% 再收回去，避免起止的硬折角。
   * 返回值 0→1，且 p=1 时严格为 1（面积已归一）。 */
  function uniformEase(p, edge) {
    p = Math.max(0, Math.min(1, p));
    const e = Math.max(1e-3, Math.min(0.45, edge || 0.14));
    const v = 1 / (1 - e);                 // 中段速度
    if (p < e) return v * p * p / (2 * e);
    if (p > 1 - e) {
      const q = 1 - p;
      const mid = v * e / 2 + v * (1 - 2 * e);
      return mid + v * (e * e - q * q) / (2 * e);
    }
    return v * e / 2 + v * (p - e);
  }

  function lerpAngle(a, b, t) {
    let d = ((b - a + 540) % 360) - 180;
    return a + d * t;
  }

  function stepExit(el) {
    const st = state;
    const T = st.target;
    const W = st.W, H = st.H;

    /* 时间轴（2026-10-29 第二轮调整，用户要求：前后速度平衡、缩完就开始慢慢放大、
     * 不要"到了某个倍率才亮出下一级边界"、整体匀速）：
     *   0–800     球心从右边缘滑到正中，同时**缩小**到 0.62 倍（整球露出来）
     *   0–1250    转向中国（与缩小/放大**重叠**，不再等转完才放大）
     *   850–2500  0.62 → 320，**单一对数匀速曲线**（每帧乘同一系数）
     *   2440–2600 压黑 · 2600 撤登录层 + 黑屏淡出 350ms · 2960 收尾
     *
     * 起始经度放在 40°E（印度/中亚一带）而不是大西洋：转向中国只有 73°，
     * 1.25 秒转完 ≈ 58°/s，比之前 143°/850ms（≈168°/s）慢近 3 倍，不再"赶"。
     * 广州/荔湾边界**从第一帧就画**（见 drawAdmin），因此不存在"到某倍率才
     * 冒出来"的跳变 —— 它们只是随着放大自然变大。
     */
    const pMove = easeInOut(el / 800);
    // 从"静止位置"（略偏出右缘）滑到屏幕正中，转场起点要和登录页一致
    st.cx = lerp(st.cxIdle, W * 0.5, pMove);
    st.cy = H * 0.5;

    const pTurn = uniformEase(el / 1250, 0.2);
    st.lon = lerpAngle(st.lon0, T.lon, pTurn);
    st.lat = lerp(st.lat0, T.lat, pTurn);

    let z;
    if (el < 800) {
      z = lerp(1, 0.62, pMove);                 // 先缩到整球
    } else {
      // 缩到整球后立刻开始放大（与转向重叠），全程一条对数匀速曲线
      const pz = uniformEase((el - 800) / 1700, 0.16);
      z = 0.62 * Math.pow(ZOOM_MAX / 0.62, pz);
    }
    st.zoom = el >= ZOOM_END ? ZOOM_MAX : z;

    // 黑屏：压黑阶段逐帧给不透明度；**revealed 之后不能再逐帧写 1**，
    // 否则会把 CSS 的淡出覆盖掉（实测：黑屏一直卡到动画结束才硬切）。
    const black = document.getElementById('login-black');
    if (black && !st.revealed) {
      if (el < BLACK_IN) {
        black.style.opacity = '0';
      } else {
        black.style.opacity = String(Math.min(1, (el - BLACK_IN) /
          Math.max(1, REVEAL - BLACK_IN)));
      }
    }

    // 4) 黑屏压满 → 撤掉登录层（首页已经在下面加载好了）
    if (el >= REVEAL && !st.revealed) {
      st.revealed = true;
      // 【2026-12-04】管理员：黑屏压满这一刻直接进管理后台 —— 不揭示地图，
      //   用户看到的是"放大到荔湾 → 短暂黑屏 → 管理界面"。
      if (st.adminRedirect) {
        try {
          sessionStorage.setItem('lw.admin.handoff', st.adminToken || '');
          sessionStorage.setItem('lw.admin.who', st.adminUser || '');
        } catch (e) { /* 隐私模式 */ }
        location.replace('/admin');
        return;
      }
      const scr = document.getElementById('login-screen');
      if (scr) scr.classList.add('gone');
      if (st.onReveal) st.onReveal();
      // 淡出黑屏，露出首页
      if (black) {
        black.style.opacity = '1';
        black.style.transition = `opacity ${BLACK_OUT_MS}ms ease-out`;
        requestAnimationFrame(() => { black.style.opacity = '0'; });
      }
    }
    if (el >= DONE_AT) {
      finish();
    }
  }

  function finish() {
    const st = state;
    if (st.phase === 'done') return;
    st.phase = 'done';
    if (st.raf) cancelAnimationFrame(st.raf);
    const scr = document.getElementById('login-screen');
    if (scr) scr.remove();
    const black = document.getElementById('login-black');
    if (black) black.remove();
    document.body.classList.remove('login-open');
    window.removeEventListener('resize', resize);
    console.info('[login] 转场结束');
    // 管理员：转场（旋转放大飞向荔湾）播完、画面已压黑 → 进管理后台。
    // 令牌用 sessionStorage 做**一次性交接**（管理页读走即删），所以刷新必须重新登录。
    if (st.adminRedirect) {
      try {
        sessionStorage.setItem('lw.admin.handoff', st.adminToken || '');
        sessionStorage.setItem('lw.admin.who', st.adminUser || '');
      } catch (e) { /* 隐私模式：管理页会要求重新登录 */ }
      location.replace('/admin');
    }
  }

  /* ------------------------------------------------------------------ 登录 */
  function setMsg(text, kind) {
    const el = $('login-msg');
    if (!el) return;
    el.textContent = text || '';
    el.className = 'login-msg' + (kind ? ' ' + kind : '');
  }

  function busy(on) {
    const btn = $('login-btn');
    if (!btn) return;
    btn.disabled = on;
    // ⚠️ 别用类名 `loading`：那是首页"加载中"遮罩的样式（position:absolute;
    //    inset:0），加上去按钮会整块跳到卡片顶部、卡片跟着塌成一半 ——
    //    用户看到的"登录框反了"就是这个（2026-10-29 实测定位）。
    btn.classList.toggle('is-busy', on);
  }

  async function submit(ev) {
    if (ev) ev.preventDefault();
    if (state.phase !== 'idle') return;
    const user = ($('login-user') || {}).value || '';
    const pass = ($('login-pass') || {}).value || '';
    // 2026-10-29：服务端开了免密模式（LW_AUTH_BYPASS=1）时，空着也能进，
    // 所以这里不再强制"必须填账号密码"——交给服务端判，它会给明确提示。
    if (!window.LWAUTH_BYPASS && (!user.trim() || !pass)) {
      setMsg('请输入账号与密码', 'bad');
      return;
    }
    setMsg('');
    busy(true);
    try {
      const res = await fetch('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // 【2026-12-04】带上入口类型：服务端据此拒绝"用户走管理员入口 / 管理员走用户入口"
        body: JSON.stringify({ user: user.trim(), password: pass,
                               mode: state.loginRole || 'user' }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setMsg(data.error || '登录失败', 'bad');
        const box = $('login-form');
        if (box) {
          box.classList.remove('shake');
          void box.offsetWidth;
          box.classList.add('shake');
        }
        busy(false);
        return;
      }
      // 成功：令牌只留在内存里（刷新即失效），随后立即开转场
      if (!data.token) {
        setMsg('服务端没有返回令牌，请刷新重试', 'bad');
        busy(false);
        return;
      }
      if (state.loginRole === 'admin' && data.role !== 'admin') {
        setMsg('该账号不是管理员，请用"用户登录"', 'bad');
        busy(false);
        return;
      }
      // 【2026-12-04】管理员登录：播放"飞向荔湾"的旋转放大，压黑后直接进管理后台。
      //   ⚠️ 必须同时写 window.LWAuth.token：转场要 boot 首页，缺令牌会让首页请求 401
      //   并触发 location.reload()，就永远进不了 /admin（实测踩过）。
      //   管理页的令牌仍用 sessionStorage 一次性交接，刷新即失效。
      window.LWAuth.token = data.token;
      if (data.role === 'admin') {
        state.adminToken = data.token;
        state.adminUser = data.user || user.trim();
        busy(false);
        playSuccess(data.user || user.trim(), true);
        return;
      }
      playSuccess(data.user || user.trim());
    } catch (e) {
      setMsg('无法连接服务：' + e.message, 'bad');
      busy(false);
    }
  }

  /* --------------------------------------------------------------- 成功动画
   * 2026-10-29 用户要求：点登录成功时不要"一下切走"，而是
   *   ① 登录按钮缓慢缩小、变绿，缩成一颗绿色圆球
   *   ② 圆球里按笔画顺序画出一个白色对勾
   *   ③ 登录框和左侧文字淡出
   *   ④ 消失完再开始"飞向荔湾"的转场
   */
  const SUC_MORPH = 0;       // 按钮开始缩成球（相对登录成功）
  const SUC_CHECK = 380;     // 白勾开始画
  const SUC_FADE = 900;      // 登录框 / 左侧文字开始淡出
  const SUC_FLY = 2050;      // 开始飞向荔湾（等登录框淡得差不多了）

  function playSuccess(user, toAdmin) {
    const st = state;
    if (st.phase !== 'idle') return;
    st.phase = 'success';                    // 锁住重复提交
    const form = $('login-form');
    const scr = $('login-screen');

    // 让首页在后台先加载起来（等会儿转场结束就能直接用）
    // 【2026-12-04】管理员也要 boot：转场的"飞向荔湾"依赖首页初始化（实测不 boot 会跑不完）。
    //   但压黑那一刻就跳 /admin，用户看不到地图。
    if (toAdmin) st.adminRedirect = true;
    st._booted = true;
    if (st.onLogin) {
      try { st.onLogin(user); } catch (e) { console.warn('[login] onLogin', e); }
    }

    setTimeout(() => { if (form) form.classList.add('morphing'); }, SUC_MORPH);
    setTimeout(() => { if (form) form.classList.add('checked'); }, SUC_CHECK);
    setTimeout(() => { if (scr) scr.classList.add('leaving'); }, SUC_FADE);
    setTimeout(() => startExit(user), SUC_FLY);
  }

  function startExit(user) {
    const st = state;
    if (st.phase === 'exit') return;
    st.phase = 'exit';
    st.exitT0 = performance.now();
    st.lon0 = st.lon;
    st.lat0 = st.lat;
    st.revealed = false;
    // 注意：`.leaving` 已在 playSuccess() 里加过（淡出登录框/文字），这里不再重复，
    // 也不再回调 onLogin（成功那一刻已经调用过，避免 boot 跑两次）。
    const scr = $('login-screen');
    if (scr) scr.classList.add('leaving');
    if (!st._booted && st.onLogin) {
      st._booted = true;
      try { st.onLogin(user); } catch (e) { console.warn('[login] onLogin', e); }
    }
  }

  /* -------------------------------------------------------------------- 装配 */
  function init(opts) {
    opts = opts || {};
    state.onLogin = opts.onLogin || null;
    state.onReveal = opts.onReveal || null;
    if (!prepData()) {
      console.warn('[login] world.js 未加载，跳过地球动画');
      document.body.classList.remove('login-open');
      const scr = $('login-screen');
      if (scr) scr.style.display = 'none';
      if (state.onLogin) state.onLogin(null);
      return;
    }
    state.cv = $('login-canvas');
    if (!state.cv) return;
    state.ctx = state.cv.getContext('2d');
    document.body.classList.add('login-open');
    resize();
    initParticles();
    window.addEventListener('resize', resize);

    const form = $('login-form');
    if (form) form.addEventListener('submit', submit);
    const btn = $('login-btn');
    if (btn) btn.addEventListener('click', submit);

    /* 用户 / 管理员 登录切换（2026-12-04）
     * 只改提示与标题；真正的角色判定在服务端返回的 role 上，
     * 所以用管理员账号从"用户登录"进也只会被送到 /admin（不会串到主站）。 */
    state.loginRole = 'user';
    document.querySelectorAll('#lb-tabs .lb-tab').forEach((tab) => {
      tab.addEventListener('click', () => {
        document.querySelectorAll('#lb-tabs .lb-tab')
          .forEach((t) => t.classList.toggle('active', t === tab));
        state.loginRole = tab.dataset.role || 'user';
        const isAdmin = state.loginRole === 'admin';
        const title = $('lb-title');
        const tag = $('lb-tag');
        const u = $('login-user');
        if (title) title.textContent = isAdmin ? '管理员登录' : '系统登录';
        if (tag) tag.textContent = isAdmin ? 'ADMIN CONSOLE' : 'SECURE ACCESS';
        if (u) u.placeholder = isAdmin ? '请输入管理员账号' : '请输入账号';
        setMsg('');
      });
    });

    state.lastT = 0;
    state.lastDrawAt = 0;
    state.raf = requestAnimationFrame(frame);

    // 切到后台就停：不占 CPU，也避免回到前台时补一帧大跳
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        if (state.raf) { cancelAnimationFrame(state.raf); state.raf = 0; }
      } else if (!state.raf && state.phase !== 'done') {
        state.lastT = 0; state.lastDrawAt = 0;
        state.raf = requestAnimationFrame(frame);
      }
    });
    const u = $('login-user');
    if (u) setTimeout(() => u.focus(), 260);

    // 问一下服务端是不是"免密模式"（2026-10-29 用户要求：点登录就进）。
    // 是的话允许空着提交，并把输入框提示改掉，免得用户以为必须填。
    fetch('/api/session').then((r) => r.json()).then((d) => {
      window.LWAUTH_BYPASS = !!(d && d.bypass);
      if (!window.LWAUTH_BYPASS) return;
      const iu = $('login-user');
      const ip = $('login-pass');
      if (iu) iu.placeholder = '免密模式，可留空';
      if (ip) ip.placeholder = '免密模式，可留空';
      console.info('[login] 服务端处于免密模式');
    }).catch(() => { /* 拿不到就按需要密码处理 */ });

    console.info('[login] 地球动画启动', state.rings.length, '条轮廓');
  }

  return { init, play: startExit, state };
})();
