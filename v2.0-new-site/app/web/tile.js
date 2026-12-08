/* =========================================================================
 * 荔湾区大风风险图 · 小区级精算（Tier-2）
 *
 * 做什么
 * ------
 * 用户在地图上拖一个矩形 → 对这块地做 4 m 网格的精细风场计算（主库全区是 15 m），
 * 运行前给出"规模 + 预计耗时（秒）"，超预算就把框变红并说明原因。
 *
 * 与后端的分工
 * ------------
 *   POST /api/tiles/preflight  → 只体检：建筑数/层数/单元数/预计秒数/是否超限
 *   POST /api/tiles/submit     → 建（或复用）局部域并排一次计算，返回 job_id
 *   GET  /api/jobs/{id}        → 轮询进度（与主库同一个接口）
 *   GET  /api/results/{id}/grid, /gridmeta → 结果（与主库同一套渲染）
 *
 * 坐标系
 * ------
 * 画框发生在**屏幕**上，必须换算成 WGS84 经纬度再交给后端（后端转 EPSG:4526）。
 * 优先用高德底图自带的 containerToLngLat（它已经处理了 GCJ-02 偏移）；
 * 无底图时退回 Map3D 自带墨卡托投影（debug().viewport.unproject）。
 * —— 这一步最容易错，错了框会和底图整体错开半个街区（HANDOVER 记过这个坑）。
 * ========================================================================= */

'use strict';

window.TilePanel = (function () {
  const $ = (id) => document.getElementById(id);

  /* 临时诊断（默认关闭）：?tiledbg=1 时把关键分支写进 localStorage。
     排查"画布没被创建"这类看不见的问题时非常有用，稳定后可删。 */
  const DBG = (typeof location !== 'undefined')
    && /[?&]tiledbg=1/.test(location.search);
  function dlog(msg) {
    if (!DBG) return;
    try {
      const k = 'tiledbg';
      const prev = JSON.parse(localStorage.getItem(k) || '[]');
      prev.push(Date.now() % 100000 + ' ' + msg);
      localStorage.setItem(k, JSON.stringify(prev.slice(-60)));
    } catch (e) { /* 忽略 */ }
  }
  dlog('module loaded');

  let Map3D = null;
  let App = null;

  /* 当前选区（WGS84 四角）与上次体检结果 */
  let ring = null;          // [[lon,lat]]  —— **WGS84**，发给后端算的
  /* 选区的**显示用**坐标（底图坐标系 GCJ-02）。
   * 为什么不直接拿 ring 投影来画：ring 是 WGS84，而高德底图是 GCJ-02，
   * 两者在荔湾差约 600 m。若用 ring 画框，框就会与"用户实际框的地方"错开
   * 半条街 —— 用户 2026-09-29 反馈的"框选区域和计算区域不在一个位置"
   * 本质就是这个口径混用。所有绘制一律用 displayRing。 */
  let displayRing = null;
  let displayPoly = [];     // 多边形顶点的显示坐标（GCJ-02）
  let est = null;
  let jobId = null;
  let pollTimer = null;
  let dragStart = null;

  /** "选择模式"：点过「开始框选」之后一直为真，直到清除选区。
   *
   * ⚠️ 必须与 `selecting`（正在按住左键拖拽中）区分开：
   * 拖完一个框就退出拖拽态，若滚轮缩放也绑在"拖拽态"上，
   * 就会出现"拖完第一个框后滚轮失效" —— 实测踩过。 */
  let selectionMode = false;

  /** 正在按住左键拖框。此时必须**在捕获阶段拦掉鼠标事件**，
   *  否则高德会把它当成拖动地图 —— 实测踩过：拖 96 px 地图平移了约 1 km，
   *  框也没画出来。只调 `preventDefault()` 不够，高德绑的是自己的内部处理器。 */
  let selecting = false;

  /* ---- 工具（用户 2026-09-28 要求：框选时左上出现三个工具的工具栏） ----
   * hand  ：小手，拖动地图（不框选）
   * poly  ：十字，点选多边形（依次点顶点，双击结束）
   * shp   ：文件夹，上传 shp(zip) 并显示在图上
   *
   * ⚠️ 实际上"矩形框选"也保留在 poly 工具里：按下直接拖 = 矩形（老习惯），
   *    点一下再点 = 多边形。这样不会因为新增工具而拿走用户已经会用的操作。
   */
  const TOOL_HAND = 'hand', TOOL_POLY = 'poly', TOOL_SHP = 'shp';
  let tool = TOOL_POLY;

  /* ---- 多边形点选状态 ----
   *
   * ⚠️ 顶点存**底图坐标系（GCJ-02）**，理由与 displayRing 相同：
   *   · 绘制必须用底图坐标系，否则图形相对底图错开约 600 m；
   *   · 提交给后端时再转成 WGS84（`GCJ.gcj02ToWgs84`）。
   *   两个口径分开，避免"显示对了但算错"—— 这正是用户 2026-09-29
   *   反馈"框选区域和计算区域不在一个位置"的根因。
   *
   *   （另外：绝不能存屏幕像素 —— 那样图形会钉在屏幕上、不跟地图缩放，
   *     这个 bug 也已经踩过一次。）
   */
  const polyPts = displayPoly;
  let cursorPt = null;         // 鼠标当前位置（屏幕坐标，仅用于橡皮筋预览）
  let polyFinished = false;    // 多边形是否已闭合（闭合后仍可继续加点）

  /* ---- 上传的 shp ---- */
  let shpFeatures = [];        // [{name, rings:[[[lon,lat]...]], bbox}]（WGS84）
  let shpName = '';
  let shpInfo = null;

  /* 画布覆盖层 */
  let cv = null, ctx = null;
  let tmpRect = null;       // 拖动中的临时框（屏幕坐标）

  /** 框选前保存的视角（俯仰/方位）。框选必须在正俯视下做，
   *  否则带俯仰时屏幕矩形反算成经纬度会成梯形、框出来的地不等于看到的。 */
  let savedView = null;

  /** 切到正俯视（并记住原视角）。 */
  function enterFlatView() {
    if (!Map3D || !Map3D.getView || !Map3D.setView) return;
    if (!savedView) savedView = Map3D.getView();
    Map3D.setView(0, 0);
    // 视角变了 → 地图会触发 move，重画由事件回调负责；这里再补一次防止不触发
    setTimeout(() => { resizeCanvas(); }, 120);
  }

  /** 恢复框选前的视角（出结果后 / 取消框选时）。 */
  function restoreView() {
    if (!Map3D || !Map3D.setView || !savedView) return;
    Map3D.setView(savedView.pitch, savedView.bearing);
    savedView = null;
    setTimeout(() => { resizeCanvas(); }, 120);
  }

  /* ------------------------------------------------------------------ 工具 */

  function fmtInt(n) {
    if (n === null || n === undefined) return '–';
    return Number(n).toLocaleString();
  }

  /** 屏幕坐标 → WGS84 [lon, lat]。失败返回 null。 */
  function unproject(clientX, clientY) {
    if (!Map3D) return null;
    const host = $('map-host');
    const r = host.getBoundingClientRect();
    const px = clientX - r.left;
    const py = clientY - r.top;

    const dbg = Map3D.debug ? Map3D.debug() : {};
    const map = dbg.map;

    // ① 高德底图：自带 GCJ-02 处理
    if (map && typeof map.containerToLngLat === 'function') {
      try {
        const p = map.containerToLngLat([px, py]);
        if (p && isFinite(p.lng) && isFinite(p.lat)) return [p.lng, p.lat];
      } catch (e) { /* 继续尝试下一种 */ }
    }
    // ② 无底图：用自绘墨卡托投影
    const vp = dbg.viewport;
    if (vp && typeof vp.unproject === 'function') {
      try {
        const p = vp.unproject(px, py);
        // unproject 可能返回 [lon,lat] 或 {lon,lat}
        if (Array.isArray(p) && p.length >= 2) return [p[0], p[1]];
        if (p && isFinite(p.lon) && isFinite(p.lat)) return [p.lon, p.lat];
      } catch (e) { /* 忽略 */ }
    }
    return null;
  }

  /* ------------------------------------------------------------------ 画布 */

  /** 画布挂到 #map-wrap（#map-host 的父级），**不能挂进 #map-host**。
   *
   * 实测踩过：高德/Leaflet 初始化会清空自己的容器（`map-host`），
   * 我们把 canvas append 进去后会被它抹掉 —— 日志里能看到该 canvas 消失、
   * host 只剩 AMap 自己的 3 个元素，表现成"点了框选却什么也画不出来"。
   * 挂到父级就完全不受影响，位置用 map-host 的矩形对齐。
   *
   * ★ 另外：画布**永远不接收鼠标事件**（pointer-events: none）。
   *   框选的按下/移动/抬起监听挂在 document 上（见 bindDrawEvents）。
   *   原因：画布盖在地图上，会吃掉滚轮/双击等**原生地图手势**，
   *   导致"框选时没法缩放"。实测确认过元素命中就是 CANVAS#tile-sketch。
   */
  function canvasParent() {
    return $('map-wrap') || $('map-host');
  }

  function ensureCanvas() {
    if (cv && cv.isConnected) return;
    const parent = canvasParent();
    if (!parent) return;
    cv = document.createElement('canvas');
    cv.id = 'tile-sketch';
    cv.style.position = 'absolute';
    // ★ 永不接收鼠标事件：否则会吃掉地图的滚轮/双击等原生手势
    cv.style.pointerEvents = 'none';
    cv.style.zIndex = '500';   // 在底图之上、图例/球控件(600+) 之下
    parent.appendChild(cv);
    ctx = cv.getContext('2d');
    window.addEventListener('resize', resizeCanvas);
    resizeCanvas();
  }

  let lastSize = { w: 0, h: 0, dpr: 0 };

  function resizeCanvas() {
    const host = $('map-host');
    if (!cv || !host) return;
    const wrap = canvasParent();
    const hr = host.getBoundingClientRect();
    const wr = wrap.getBoundingClientRect();
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    // 只在尺寸/DPR 真的变了才改 canvas.width —— 赋值会清空画布并重置变换
    if (hr.width !== lastSize.w || hr.height !== lastSize.h || dpr !== lastSize.dpr) {
      lastSize = { w: hr.width, h: hr.height, dpr: dpr };
      cv.width = Math.max(1, Math.round(hr.width * dpr));
      cv.height = Math.max(1, Math.round(hr.height * dpr));
      cv.style.width = hr.width + 'px';
      cv.style.height = hr.height + 'px';
    }
    cv.style.left = (hr.left - wr.left) + 'px';
    cv.style.top = (hr.top - wr.top) + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    drawOverlay();
  }

  /** 任意经纬度环 → 屏幕坐标点列。 */
  function screenPtsOfRing(rr) {
    if (!rr || !rr.length || !Map3D) return null;
    const map = Map3D.debug().map;
    let pts;
    if (map && typeof map.lngLatToContainer === 'function') {
      pts = rr.map((p) => {
        const q = map.lngLatToContainer([p[0], p[1]]);
        return [q.x, q.y];
      });
    } else {
      const vp = Map3D.debug().viewport;
      if (!vp || typeof vp.project !== 'function') return null;
      pts = rr.map((p) => {
        const q = vp.project(p[0], p[1]);
        return [q.x, q.y];
      });
    }
    return pts;
  }

  /** 选区（可能是不规则多边形）的屏幕外接矩形 —— 仅用于放标签。
   *  ⚠️ 用 `displayRing`（GCJ-02，与底图同坐标系），不是 `ring`（WGS84）。 */
  function screenRectOfRing() {
    const pts = screenPtsOfRing(displayRing);
    if (!pts || !pts.length) return null;
    const xs = pts.map((p) => p[0]);
    const ys = pts.map((p) => p[1]);
    return { x: Math.min(...xs), y: Math.min(...ys),
             w: Math.max(...xs) - Math.min(...xs),
             h: Math.max(...ys) - Math.min(...ys) };
  }

  /** 环的面积（平方米）。用经纬度按纬度余弦做等距近似 ——
   *  只用于界面上的"面积"标注，不需要投影级的精度。 */
  function ringAreaM2(rr) {
    if (!rr || rr.length < 3) return 0;
    const lat0 = rr.reduce((s, p) => s + p[1], 0) / rr.length;
    const kx = 111320 * Math.cos(lat0 * Math.PI / 180);
    const ky = 110540;
    let a = 0;
    for (let i = 0; i < rr.length; i++) {
      const p = rr[i], q = rr[(i + 1) % rr.length];
      a += (p[0] * kx) * (q[1] * ky) - (q[0] * kx) * (p[1] * ky);
    }
    return Math.abs(a) / 2;
  }

  function drawOverlay() {
    if (!ctx) return;
    const host = $('map-host');
    const r = host.getBoundingClientRect();
    ctx.clearRect(0, 0, r.width, r.height);

    // ① 先画上传的 shp 要素（青色实线，与选区区分开）
    drawShpFeatures();

    const ok = est ? est.ok : true;
    const stroke = ok ? '#2f7cf6' : '#e5484d';
    const fill = ok ? 'rgba(47,124,246,0.16)' : 'rgba(229,72,77,0.18)';
    ctx.lineWidth = 2;
    ctx.strokeStyle = stroke;
    ctx.fillStyle = fill;

    // ② 拖动中的临时矩形
    if (tmpRect) {
      ctx.fillRect(tmpRect.x, tmpRect.y, tmpRect.w, tmpRect.h);
      ctx.strokeRect(tmpRect.x, tmpRect.y, tmpRect.w, tmpRect.h);
    }

    // ③ 已确定的选区：用 **displayRing（GCJ-02）** 画，与底图同一坐标系。
    //    绝不能用 ring（WGS84）—— 那会与用户框的地方错开约 600 m。
    const pts = screenPtsOfRing(displayRing);
    if (pts && pts.length >= 2) {
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
      ctx.closePath();
      ctx.setLineDash([6, 4]);
      ctx.fill();
      ctx.stroke();
      ctx.setLineDash([]);
    }

    // ④ 多边形点选中的"橡皮筋"与顶点。
    //    顶点是**经纬度**，每帧重新投影 —— 所以缩放/平移时它会跟着底图动。
    if (polyPts.length) {
      const pp = screenPtsOfRing(polyPts);      // 每次重投影，不缓存
      if (pp && pp.length) {
        ctx.setLineDash([5, 4]);
        ctx.strokeStyle = '#2f7cf6';
        ctx.beginPath();
        ctx.moveTo(pp[0][0], pp[0][1]);
        for (let i = 1; i < pp.length; i++) {
          ctx.lineTo(pp[i][0], pp[i][1]);
        }
        if (polyFinished) {
          ctx.closePath();
        } else if (cursorPt) {
          ctx.lineTo(cursorPt[0], cursorPt[1]);
        }
        ctx.stroke();
        ctx.setLineDash([]);
        // 顶点圆点：第一个高亮（双击或点它即闭合）
        pp.forEach((p, i) => {
          ctx.beginPath();
          ctx.arc(p[0], p[1], i === 0 ? 5 : 3.5, 0, Math.PI * 2);
          ctx.fillStyle = i === 0 ? '#ffd166' : '#2f7cf6';
          ctx.fill();
          ctx.lineWidth = 1.2;
          ctx.strokeStyle = '#fff';
          ctx.stroke();
        });
      }
    }

    // ⑤ 标签：尺寸（或面积）+ 提示
    const label = labelText();
    if (label) {
      const anchor = tmpRect || screenRectOfRing()
        || anchorOfPoly();
      if (anchor) {
        ctx.font = '12px system-ui, sans-serif';
        const tw = ctx.measureText(label).width + 10;
        const lx = anchor.x, ly = Math.max(0, anchor.y - 20);
        ctx.fillStyle = 'rgba(0,0,0,0.66)';
        ctx.fillRect(lx, ly, tw, 18);
        ctx.fillStyle = '#fff';
        ctx.fillText(label, lx + 5, ly + 13);
      }
    }
  }

  /** 多边形第一个顶点的屏幕位置（作为标签锚点）。 */
  function anchorOfPoly() {
    if (!polyPts.length) return null;
    const pp = screenPtsOfRing([polyPts[0]]);
    return (pp && pp.length) ? { x: pp[0][0], y: pp[0][1] } : null;
  }

  function labelText() {
    if (polyPts.length >= 3) {
      if (polyFinished) {
        const ha = ringAreaM2(polyPts) / 1e4;
        return '多边形 ' + polyPts.length + ' 点 · ' + ha.toFixed(1) + ' ha';
      }
      return '多边形 ' + polyPts.length + ' 点（双击结束）';
    }
    if (polyPts.length) {
      return '继续点击添加顶点（已有 ' + polyPts.length + ' 点）';
    }
    if (est && est.side_x_m) {
      let s = Math.round(est.side_x_m) + ' × ' + Math.round(est.side_y_m) + ' m';
      if (ring && ring.length >= 3) {
        const ha = ringAreaM2(ring) / 1e4;
        if (ha > 0) s += ' · ' + ha.toFixed(1) + ' ha';
      }
      return s;
    }
    return '';
  }

  /** 屏幕坐标(容器内) → 底图坐标系经纬度。高德模式下就是 **GCJ-02**。 */
  function unprojectScreen(p) {
    const host = $('map-host');
    const r = host.getBoundingClientRect();
    return unproject(p[0] + r.left, p[1] + r.top);
  }

  /** 屏幕坐标 → **WGS84** 经纬度（交给后端的坐标系）。
   *
   * ⚠️ 这里必须做 GCJ-02 → WGS84 的反向转换，不能直接用 `unprojectScreen`
   *    的结果（那是底图坐标系 = GCJ-02）。实测踩过：直接把 GCJ-02 当 WGS84
   *    发给后端，后端按 WGS84 投影（EPSG:4526）建域，算出来的地方比框选的
   *    地方**整体偏了约 600 m**（荔湾 GCJ 偏移量），表现成"框选区域和实际
   *    计算区域完全不在一个位置上"。
   *    与上传的 shp 保持同一种口径：**显示用 GCJ-02，算用 WGS84**。
   */
  function screenToWgs(p) {
    const g = unprojectScreen(p);
    if (!g) return null;
    if (typeof GCJ === 'undefined') return g;
    const useGcj = !!(Map3D && Map3D.debug && Map3D.debug().state.hasBasemap);
    if (!useGcj) return g;
    return GCJ.gcj02ToWgs84(g[0], g[1]);
  }

  /** 屏幕坐标 → 底图坐标系（GCJ-02）经纬度，**只用于绘制**。 */
  function screenToDisplay(p) {
    return unprojectScreen(p);
  }

  /** 画上传的 shp 要素。
   *
   * ⚠️ 必须先把 WGS84 转成 GCJ-02：高德底图是 GCJ-02，而上传的 shp 解析出来
   *    是 WGS84（后端统一转成 WGS84）。不转就会整体错开约 600 m
   *    —— 荔湾这一带的 GCJ 偏移实测约 622 m，正好错开半条街。
   *    这里用 `GCJ.wgs84ToGcj02()`（精确公式），比后端那套逐格偏移表更准，
   *    而且只在上传时算一次（缓存在 _gcj 上），不影响每帧性能。
   */
  function drawShpFeatures() {
    if (!shpFeatures.length || typeof GCJ === 'undefined') return;
    const useGcj = !!(Map3D.debug && Map3D.debug().state.hasBasemap);
    for (const ft of shpFeatures) {
      for (const rr of ft.rings) {
        let pts;
        if (useGcj) {
          if (!rr._gcj) {
            rr._gcj = rr.map((p) => {
              const g = GCJ.wgs84ToGcj02(p[0], p[1]);
              return [g[0], g[1]];
            });
          }
          pts = screenPtsOfRing(rr._gcj);
        } else {
          pts = screenPtsOfRing(rr);
        }
        if (!pts || pts.length < 2) continue;
        ctx.beginPath();
        ctx.moveTo(pts[0][0], pts[0][1]);
        for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
        ctx.closePath();
        ctx.fillStyle = 'rgba(64,214,166,0.10)';
        ctx.fill();
        ctx.lineWidth = 1.6;
        ctx.strokeStyle = 'rgba(64,214,166,0.95)';
        ctx.stroke();
      }
    }
  }

  /* ------------------------------------------------------------------ 框选 */

  function startDraw() {
    ensureCanvas();
    enterFlatView();          // ★ 框选前必须先摆正到俯视，否则框不准
    selectionMode = true;
    applyTool(tool);
  }

  function stopDraw() {
    selecting = false;
    dragStart = null;
    tmpRect = null;
    $('tile-draw').textContent = '重新框选';
    drawOverlay();
  }

  /** 退出选择模式（清除选区时调用）→ 滚轮恢复底图原生行为。 */
  function exitSelection() {
    selectionMode = false;
    stopDraw();
    $('select-toolbar').classList.add('hidden');
  }

  /* ------------------------------------------------------------------ 工具 */

  /** 切换工具：更新按钮高亮、光标、状态提示。 */
  function applyTool(t) {
    tool = t;
    ['hand', 'poly', 'shp'].forEach((k) => {
      const el = $('tool-' + k);
      if (el) el.classList.toggle('active', k === t);
    });
    const host = $('map-host');
    if (host) host.style.cursor = (t === TOOL_HAND) ? 'grab' : 'crosshair';
    // 换工具时清掉没结束的多边形，避免残留
    if (t !== TOOL_POLY) { polyPts.length = 0; cursorPt = null; polyFinished = false; }
    if (t === TOOL_HAND) {
      setStatus('小手：拖动地图。切换工具后才能框选');
    } else if (t === TOOL_POLY) {
      setStatus('多边形：依次点击顶点，双击结束；或直接按住拖动画矩形');
    } else {
      setStatus('上传 SHP（zip 包）：只含 .shp 也可以，但带 .dbf/.prj 更准');
    }
    drawOverlay();
  }

  /** 把已点出的多边形提交为选区。
   *  顶点是**底图坐标系 GCJ-02**（显示用），这里转成 WGS84 交给后端。 */
  function commitPolygon() {
    if (polyPts.length < 3) {
      setStatus('多边形至少要 3 个顶点');
      return;
    }
    polyFinished = true;
    const useGcj = !!(Map3D && Map3D.debug && Map3D.debug().state.hasBasemap);
    const wgs = polyPts.map((p) => (
      (useGcj && typeof GCJ !== 'undefined')
        ? GCJ.gcj02ToWgs84(p[0], p[1]) : p));
    displayRing = polyPts.slice();       // 保留 GCJ-02 用于绘制
    ring = wgs;                          // WGS84 给后端
    polyPts.length = 0;
    cursorPt = null;
    polyFinished = false;
    setStatus('多边形选区已确定（' + ring.length + ' 个顶点）');
    preflight(undefined, true);
  }

  function cancelPolygon() {
    polyPts.length = 0;
    cursorPt = null;
    polyFinished = false;
    setStatus('已取消当前多边形');
    drawOverlay();
  }

  /* ------------------------------------------------------------------ 上传 */

  async function uploadShp(file) {
    if (!file) return;
    setShpName('解析中…', false);
    setStatus('正在解析 ' + file.name + ' …');
    try {
      // ⚠️ 必须显式声明 application/zip：fetch 传 Blob 时若 Content-Type 为
      //    gzip，浏览器会对**请求体**再做一次 gzip，服务端拿到的是压缩数据。
      const res = await fetch('/api/shp/upload', {
        method: 'POST',
        body: file,
        headers: { 'Content-Type': 'application/zip' },
      });
      const out = await res.json();
      if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
      shpFeatures = out.features || [];
      shpInfo = out;
      const names = shpFeatures.map((f) => f.name);
      const head = names.slice(0, 2).join('、') + (names.length > 2 ? ' 等' : '');
      shpName = out.file + ':' + head;
      setShpName(head + '（' + shpFeatures.length + ' 个要素）', true);
      setStatus('已加载 ' + out.file + '：' + shpFeatures.length + ' 个要素，'
        + '坐标系 ' + out.crs_detected
        + (out.truncated ? '（超出上限已截断）' : ''));
      drawOverlay();
    } catch (e) {
      shpFeatures = []; shpName = ''; shpInfo = null;
      setShpName('解析失败', false);
      setStatus('上传失败：' + e.message);
      drawOverlay();
    }
  }

  function setShpName(text, ok) {
    const el = $('shp-name-box');
    if (!el) return;
    el.textContent = text || '未加载要素';
    el.classList.toggle('has', !!ok);
    el.title = shpInfo
      ? `文件 ${shpInfo.file}｜坐标系 ${shpInfo.crs_detected}｜`
        + `名称字段 ${shpInfo.name_field || '（无）'}｜`
        + `要素 ${shpInfo.n_features}/${shpInfo.n_features_total}`
      : '已加载的要素名称';
  }

  /** 鼠标是否落在作图区（#map-host）内，且不在侧栏/图例上。 */
  function insideMap(clientX, clientY) {
    const r = $('map-host').getBoundingClientRect();
    return clientX >= r.left && clientX <= r.right
        && clientY >= r.top && clientY <= r.bottom;
  }

  function bindDrawEvents() {
    ensureCanvas();
    const host = $('map-host');

    /* 手势分两种工具：
     *  · hand：什么都不拦，完全交给高德（拖动地图）
     *  · poly：按下后若移动超过 4 px → 当矩形拖拽（拦事件）；
     *          否则松手时当作"点一个顶点"（不拦，交给高德也无妨）
     *
     * 拦事件必须在**捕获阶段**：只在 document 上 preventDefault 拦不住高德
     * 自己的内部处理器（实测拖 96 px 地图跑了约 1 km、框也没出来）。 */
    let downAt = null;            // {x,y} 容器坐标，按下时的位置
    let moved = false;

    document.addEventListener('mousedown', (e) => {
      if (!selectionMode || tool !== TOOL_POLY || e.button !== 0) return;
      if (!insideMap(e.clientX, e.clientY)) return;
      if (e.target && e.target.closest && e.target.closest('.select-toolbar')) return;
      if (e.target && e.target.closest && e.target.closest('.map-ui')) return;
      const r = host.getBoundingClientRect();
      downAt = { x: e.clientX - r.left, y: e.clientY - r.top };
      moved = false;
      // 不立刻 preventDefault：先看是"点击"还是"拖拽"
    }, true);

    document.addEventListener('mousemove', (e) => {
      if (!selectionMode || tool !== TOOL_POLY) return;
      const r = host.getBoundingClientRect();
      const cx = e.clientX - r.left, cy = e.clientY - r.top;

      if (downAt && !moved) {
        if (Math.hypot(cx - downAt.x, cy - downAt.y) > 4) {
          moved = true;
          selecting = true;
          dragStart = { x: downAt.x, y: downAt.y };
        }
      }
      if (selecting && dragStart) {
        tmpRect = { x: Math.min(dragStart.x, cx), y: Math.min(dragStart.y, cy),
                    w: Math.abs(cx - dragStart.x), h: Math.abs(cy - dragStart.y) };
        drawOverlay();
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      // 多边形的橡皮筋
      if (polyPts.length && !polyFinished) {
        cursorPt = [cx, cy];
        drawOverlay();
      }
    }, true);

    document.addEventListener('mouseup', (e) => {
      if (!selectionMode || tool !== TOOL_POLY) return;
      const r = host.getBoundingClientRect();
      const cx = e.clientX - r.left, cy = e.clientY - r.top;

      if (selecting && dragStart) {                 // ① 拖拽 → 矩形
        selecting = false;
        const x0 = dragStart.x, y0 = dragStart.y;
        downAt = null; dragStart = null; tmpRect = null;
        e.preventDefault(); e.stopPropagation();
        if (Math.abs(cx - x0) < 8 || Math.abs(cy - y0) < 8) {
          setStatus('框太小了，请拖出一个明显的矩形');
          drawOverlay();
          return;
        }
        const a = screenToDisplay([x0, y0]);      // GCJ-02（显示用）
        const b = screenToDisplay([cx, cy]);
        const aw = screenToWgs([x0, y0]);         // WGS84（交给后端）
        const bw = screenToWgs([cx, cy]);
        if (!a || !b || !aw || !bw) {
          setStatus('无法把屏幕坐标换算成经纬度'); return;
        }
        polyPts.length = 0;
        displayRing = [
          [Math.min(a[0], b[0]), Math.min(a[1], b[1])],
          [Math.max(a[0], b[0]), Math.min(a[1], b[1])],
          [Math.max(a[0], b[0]), Math.max(a[1], b[1])],
          [Math.min(a[0], b[0]), Math.max(a[1], b[1])],
        ];
        ring = [
          [Math.min(aw[0], bw[0]), Math.min(aw[1], bw[1])],
          [Math.max(aw[0], bw[0]), Math.min(aw[1], bw[1])],
          [Math.max(aw[0], bw[0]), Math.max(aw[1], bw[1])],
          [Math.min(aw[0], bw[0]), Math.max(aw[1], bw[1])],
        ];
        setStatus('矩形选区已确定');
        preflight(undefined, false);
        return;
      }

      // ② 点击 → 加一个多边形顶点（双击时浏览器会连发两次，靠 dblclick 收尾）
      if (downAt && !moved && insideMap(e.clientX, e.clientY)) {
        downAt = null;
        if (polyFinished) { polyFinished = false; }   // 继续加点
        const geo = screenToDisplay([cx, cy]);   // 顶点存底图坐标系 GCJ-02
        if (!geo) {
          setStatus('无法把点击位置换算成经纬度');
          return;
        }
        // 若点击处非常接近第一个顶点 → 视为闭合（比较屏幕距离，直观）
        const first = polyPts.length ? screenPtsOfRing([polyPts[0]]) : null;
        if (polyPts.length >= 3 && first && first.length
            && Math.hypot(cx - first[0][0], cy - first[0][1]) < 10) {
          commitPolygon();
          return;
        }
        polyPts.push(geo);                            // ★ 存经纬度，不存像素
        setStatus('已加 ' + polyPts.length + ' 个顶点（双击结束，'
                  + '或点击第 1 个黄点闭合）');
        drawOverlay();
      }
      downAt = null;
    }, true);

    // 双击 → 结束多边形
    document.addEventListener('dblclick', (e) => {
      if (!selectionMode || tool !== TOOL_POLY) return;
      if (!insideMap(e.clientX, e.clientY)) return;
      if (polyPts.length >= 3) {
        e.preventDefault();
        e.stopPropagation();
        commitPolygon();
      }
    }, true);

    // Esc → 取消当前多边形
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && selectionMode && polyPts.length) {
        cancelPolygon();
      }
    });

    /* ★ 滚轮缩放：以**鼠标位置**为中心。框选期间生效。
     *
     * 为什么需要自己实现：这个高德桌面底图**滚轮默认是平移、不缩放**
     * （实测 Ctrl+滚轮、双击都不改变 zoom），而框选时用户最需要的就是
     * 边看边缩放对准。用 Map3D.zoomAtPixel 的像素增量式算法保证
     * 鼠标下的地物不动。
     */
    host.addEventListener('wheel', (e) => {
      // 小手工具：完全交给底图（用户要的是"拖地图"，滚轮也应是原生的）
      if (!selectionMode || tool === TOOL_HAND) return;
      e.preventDefault();
      e.stopPropagation();
      const r = host.getBoundingClientRect();
      const px = e.clientX - r.left, py = e.clientY - r.top;
      // 一次滚轮事件最多缩 1 级，避免"一格跳很远"
      const step = e.deltaY < 0 ? 1 : -1;
      if (Map3D.zoomAtPixel) Map3D.zoomAtPixel(px, py, step);
      setTimeout(() => { resizeCanvas(); }, 60);
    }, { passive: false });

    // 地图移动/缩放/旋转/俯仰后重画（框跟着地理坐标走，所以缩放要跟着放大缩小）
    const map = Map3D && Map3D.debug ? Map3D.debug().map : null;
    const redraw = () => {
      ensureCanvas();          // 底图重建过就再挂一次（防被容器清掉）
      resizeCanvas();
    };
    if (map && typeof map.on === 'function') {
      ['move', 'zoom', 'zoomchange', 'rotate', 'pitch',
       'moveend', 'zoomend', 'viewchange'].forEach((ev) => {
        try { map.on(ev, redraw); } catch (e) { /* 该事件名可能不存在 */ }
      });
    }
    // 无底图模式：Map3D 自己维护 center/zoom，靠窗口 resize 与定时兜底
    window.addEventListener('resize', redraw);
    setInterval(redraw, 400);
  }

  /* ------------------------------------------------------------------ 体检 */

  /** 体检。`capOverride` 给定时用它当封顶值（封顶滑块的 change 事件会传），
   *  否则从滑块读。`fromPolygon` 表示选区是不规则多边形（后端才会用真多边形裁剪）。 */
  async function preflight(capOverride, fromPolygon) {
    if (!ring) return;
    setStatus('正在估算…');
    $('tile-run').disabled = true;
    try {
      const cap = (typeof capOverride === 'number' && isFinite(capOverride))
        ? capOverride : parseFloat($('tile-cap').value);
      const body = {
        ring: ring,
        is_polygon: !!fromPolygon || ring.length >= 3,
        wind_direction: parseFloat($('tile-direction').value) || 0,
      };
      if (isFinite(cap)) body.height_cap = cap;

      est = await App.api('/api/tiles/preflight', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      renderEstimate(est);
    } catch (e) {
      setStatus('估算失败：' + e.message);
      drawOverlay();
    }
  }

  function renderEstimate(e) {
    $('tile-est').classList.add('hidden');
    $('tile-est-table').classList.remove('hidden');

    $('t-size').textContent = Math.round(e.side_x_m) + ' × ' + Math.round(e.side_y_m) + ' m';
    /* 面积：**多边形的真实占地面积**（后端按多边形算），不再是外接矩形。
     * 多边形时额外说明"实际要算的网格范围" —— 因为 URock 铺的是规则矩形网格，
     * 多边形凹进去的空洞照样要算格子，否则用户会困惑
     * "我画得很小，为什么算得久"。 */
    const aLab = $('t-area-label');
    if (e.is_polygon) {
      if (aLab) aLab.textContent = '选区占地面积';
      $('t-area').textContent = e.area_ha;
      const gx = e.grid_side_x_m, gy = e.grid_side_y_m;
      if (e.grid_over_area && e.grid_over_area > 1.15) {
        $('t-grid-note').innerHTML =
          '多边形形状会让网格多算：实际要覆盖 '
          + Math.round(gx) + ' × ' + Math.round(gy) + ' m 的矩形网格（'
          + e.grid_over_area.toFixed(1) + ' 倍占地），所以耗时按网格算。';
        $('t-grid-note').classList.remove('hidden');
      } else {
        $('t-grid-note').classList.add('hidden');
      }
    } else {
      if (aLab) aLab.textContent = '面积';
      $('t-area').textContent = e.area_ha;
      $('t-grid-note').classList.add('hidden');
    }
    $('t-bld').textContent = fmtInt(e.n_buildings);
    $('t-hmax').textContent = Math.round(e.max_building_height_m);
    $('t-grid').textContent = e.cols + ' × ' + e.rows + ' × ' + e.vertical_layers;
    $('t-cells').textContent = fmtInt(e.cells);
    $('t-sec').textContent = e.seconds;

    // 封顶滑块：上限 = 块内最高建筑
    const capEl = $('tile-cap');
    const capVal = Math.round(e.max_building_height_m);
    capEl.max = Math.max(10, capVal);
    capEl.disabled = false;
    if (!capEl.dataset.touched) {
      capEl.value = Math.min(parseFloat(capEl.value), capEl.max);
    }
    $('tile-cap-val').textContent = Math.round(parseFloat(capEl.value));
    $('tile-cap-hint').textContent =
      '块内最高建筑 ' + capVal + ' m（封顶不能超过它）。封顶越低算得越快。';

    const over = !e.ok;
    $('t-note').innerHTML = over
      ? '<b style="color:#e5484d">' + e.reason + '</b>'
      : '预计 <b>' + e.seconds + '</b> 秒完成。峰值内存约 '
        + e.peak_gib + ' GiB。';
    $('tile-run').disabled = over;
    setStatus(over ? '当前方案不可运行，请缩小范围或降低封顶'
                   : '可以开始精算');
    drawOverlay();
  }

  /* ------------------------------------------------------------------ 运行 */

  async function run() {
    if (!ring || !est) return;
    const body = {
      ring: ring,
      is_polygon: ring.length >= 3,
      wind_direction: parseFloat($('tile-direction').value) || 0,
      wind_speed: parseFloat($('tile-speed').value) || 10,
      height_cap: parseFloat($('tile-cap').value),
    };
    $('tile-run').disabled = true;
    setStatus('正在建域并提交…');
    try {
      const r = await App.api('/api/tiles/submit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      jobId = r.job && r.job.job_id;
      if (!jobId) throw new Error('服务没有返回任务号');
      setStatus('已提交，预计 ' + (r.estimate ? r.estimate.seconds : '?') + ' 秒…');
      poll();
    } catch (e) {
      setStatus('提交失败：' + e.message);
      $('tile-run').disabled = false;
    }
  }

  function poll() {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      try {
        const j = await App.api('/api/jobs/' + jobId);
        setStatus(j.stage + '（' + Math.round(j.progress || 0) + '%）');
        if (j.status === 'done') {
          setStatus('计算完成，正在载入结果…');
          await showResult();
        } else if (j.status === 'failed' || j.status === 'cancelled') {
          setStatus('计算' + (j.status === 'failed' ? '失败' : '已取消')
                    + '：' + (j.error || ''));
          $('tile-run').disabled = false;
        } else {
          poll();
        }
      } catch (e) {
        setStatus('轮询失败：' + e.message);
        pollTimer = setTimeout(poll, 4000);
      }
    }, 2000);
  }

  async function showResult() {
    const meta = await Map3D.loadGrid('/api/results/' + jobId);
    // 出结果 → 恢复框选前的 3D 视角（用户要的"算完再回 3D"）
    restoreView();
    renderResult(meta);
    setStatus('结果已载入（4 m 网格）');
    $('tile-run').disabled = false;
  }

  function renderResult(meta) {
    const st = meta.stats || {};
    const lr = meta.stats && meta.stats.level_ratio
      ? meta.stats.level_ratio : (meta.level_ratio || {});
    const high = (lr['高'] || 0) + (lr['很高'] || 0) + (lr['极高'] || 0);

    $('tile-result-empty').classList.add('hidden');
    $('tile-result').classList.remove('hidden');
    $('tr-hws').textContent = fmtInt0(st.hws_max);
    $('tr-gust').textContent = fmtInt0(st.gust_max);
    $('tr-mean').textContent = fmtInt0(st.hws_mean);
    $('tr-high').textContent = (high * 100).toFixed(1);
    $('tr-cells').textContent = fmtInt(st.n_cells_valid);
    if (jobId) {
      App.api('/api/jobs/' + jobId).then((j) => {
        $('tr-time').textContent = j.elapsed_s || '–';
      }).catch(() => { $('tr-time').textContent = '–'; });
    }

    const order = ['极高', '很高', '高', '中', '低'];
    const colorOf = { '极高': '#d7191c', '很高': '#fdae61', '高': '#ffffbf',
                      '中': '#abd9e9', '低': '#2c7bb6' };
    const box = $('tile-level-bars');
    box.innerHTML = '';
    for (const nm of order) {
      const v = lr[nm] || 0;
      const el = document.createElement('div');
      el.className = 'level-bar';
      el.innerHTML = '<div class="lbl"><span>' + nm + '</span><span>'
        + (v * 100).toFixed(1) + '%</span></div>'
        + '<div class="track"><div class="fill" style="width:'
        + Math.max(0.5, v * 100) + '%;background:' + colorOf[nm] + '"></div></div>';
      box.appendChild(el);
    }
  }

  function fmtInt0(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return '–';
    return Number(v).toFixed(2);
  }

  function setStatus(t) { $('tile-status').textContent = t; }

  /* ------------------------------------------------------------------ 对照 */

  async function toggleMainGrid(on) {
    if (on) {
      const mainId = App.state && App.state.jobId;
      if (!mainId) {
        setStatus('当前没有主库结果可对照；请先在「当前风场」里算一次');
        $('tile-show-main').checked = false;
        return;
      }
      await Map3D.loadGrid('/api/results/' + mainId);
      setStatus('已叠加主库 15 m 风场（注意：这是全区口径，不是本选区）');
    } else if (jobId) {
      await Map3D.loadGrid('/api/results/' + jobId);
      setStatus('已切回精算结果（4 m）');
    }
  }

  /* ------------------------------------------------------------------ 初始化 */

  function init(opts) {
    Map3D = opts.Map3D;
    App = opts.App;

    // 风速/风向与主面板同步初值
    const ds = $('speed'), dd = $('direction');
    if (ds) $('tile-speed').value = $('tile-speed-range').value = ds.value;
    if (dd) $('tile-direction').value = dd.value;

    $('tile-speed-range').addEventListener('input', (e) => {
      $('tile-speed').value = e.target.value;
    });
    $('tile-speed').addEventListener('input', (e) => {
      const v = parseFloat(e.target.value);
      if (isFinite(v)) $('tile-speed-range').value = Math.min(40, Math.max(0, v));
    });
    $('tile-direction').addEventListener('input', () => {
      const d = ((parseFloat($('tile-direction').value) || 0) % 360 + 360) % 360;
      $('tile-dir-hint').textContent = App.dirName ? App.dirName(d) : '';
      if (ring) preflight();          // 风向影响旋转膨胀 → 重新估算
    });
    $('tile-cap').addEventListener('input', (e) => {
      e.target.dataset.touched = '1';
      $('tile-cap-val').textContent = Math.round(parseFloat(e.target.value));
    });
    $('tile-cap').addEventListener('change', (e) => {
      if (ring) preflight(parseFloat(e.target.value));
    });

    $('tile-draw').addEventListener('click', () => {
      startDraw();
      $('select-toolbar').classList.remove('hidden');
      applyTool(TOOL_POLY);        // 默认给"多边形/矩形"工具
    });
    $('tool-hand').addEventListener('click', () => applyTool(TOOL_HAND));
    $('tool-poly').addEventListener('click', () => applyTool(TOOL_POLY));
    $('tool-shp').addEventListener('click', () => {
      applyTool(TOOL_SHP);
      const f = $('shp-file');
      if (f) f.click();
    });
    $('shp-file').addEventListener('change', (e) => {
      const f = e.target.files && e.target.files[0];
      uploadShp(f);
      e.target.value = '';        // 允许重复上传同一个文件
    });
    $('tile-clear').addEventListener('click', () => {
      ring = null; displayRing = null; est = null; tmpRect = null;
      polyPts.length = 0; cursorPt = null; polyFinished = false;
      $('tile-est').classList.remove('hidden');
      $('tile-est-table').classList.add('hidden');
      $('tile-run').disabled = true;
      exitSelection();               // 退出选择模式 → 滚动恢复原生
      restoreView();                 // 清除选区 → 恢复原视角
      setStatus('已清除选区');
      drawOverlay();
    });
    $('tile-run').addEventListener('click', run);
    $('tile-show-main').addEventListener('change', (e) => toggleMainGrid(e.target.checked));

    // 显示开关：与主面板用同一个渲染开关（两页看的是同一个地图）
    $('tile-show-buildings').addEventListener('change', (e) => {
      Map3D.toggleBuildings(e.target.checked);
      const m = $('show-buildings');
      if (m) m.checked = e.target.checked;
    });
    $('tile-show-wind').addEventListener('change', (e) => {
      Map3D.toggleWind(e.target.checked);
      const m = $('show-wind');
      if (m) m.checked = e.target.checked;
    });
    // 反向同步：在主面板改了开关，回到精算页时也要一致
    const mirror = { 'show-buildings': 'tile-show-buildings',
                     'show-wind': 'tile-show-wind' };
    Object.keys(mirror).forEach((mainId) => {
      const m = $(mainId);
      if (!m) return;
      m.addEventListener('change', () => {
        const t = $(mirror[mainId]);
        if (t) t.checked = m.checked;
      });
    });

    bindDrawEvents();
    setStatus('点「开始框选」，然后在地图上拖一个矩形');
  }

  return { init, startDraw,
           get ring() { return ring; },
           get tool() { return tool; },
           get shpFeatures() { return shpFeatures; },
           /** 调试出口：当前选区的屏幕矩形（用于验证"缩放时框跟着放大缩小"）。 */
           debugRect: () => screenRectOfRing(),
           /** 调试出口：当前状态快照。 */
           debugState: () => ({
             tool: tool, selectionMode: selectionMode, polyPts: polyPts.length,
             ringPoints: ring ? ring.length : 0,
             shpFeatures: shpFeatures.length, shpName: shpName,
             // 顶点存的是**底图坐标系 GCJ-02**；这里同时给出屏幕投影，
             // 用于验证"缩放/平移时图形跟着走"。
             polyPtsGeo: polyPts.map((p) => [+p[0].toFixed(6), +p[1].toFixed(6)]),
             polyPtsScreen: (screenPtsOfRing(polyPts) || []).map(
               (p) => [Math.round(p[0]), Math.round(p[1])]),
             // 选区（已确定）的两套坐标：displayRing=GCJ-02 显示用，ring=WGS84 计算用
             displayRingGeo: (displayRing || []).map(
               (p) => [+p[0].toFixed(6), +p[1].toFixed(6)]),
             ringGeo: (ring || []).map(
               (p) => [+p[0].toFixed(6), +p[1].toFixed(6)]),
           }) };
})();
