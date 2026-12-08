/* =============================================================================
 * 渲染后端接口（P0）+ 回退与灰度（P4）
 *
 * 目的：把"画什么"和"用什么画"分开，让 Canvas 2D 与 WebGL 两个后端可以并存、
 * 可按 URL 参数 / 本地记忆 / 服务器默认 / 能力探测切换，出问题能一键退回。
 *
 * 后端契约：
 *   kind                         'canvas2d' | 'webgl'
 *   frame(ctx, vp, rect, state)  画一帧；返回
 *                               { cells, buildings, trees, ms:{wind,bld,tree}, tiles? }
 *   dispose()                   释放资源
 *   info()                      诊断信息
 *
 * 选择优先级（P4）：
 *   1) ?renderer=canvas2d|webgl    URL 显式指定
 *   2) localStorage['lw.renderer'] 上次成功的选择（自检页可改）
 *   3) window.LW_RENDERER          服务器默认（可在 index.html 里注入）
 *   4) 自动：WebGL 硬件加速 → webgl；SwiftShader/不可用 → canvas2d
 *
 * 自动回退：
 *   · 探测不合格（无 WebGL / SwiftShader）→ canvas2d，并记下原因；
 *   · WebGL 后端初始化抛错 → canvas2d；
 *   · 运行时上下文丢失（webglcontextlost）→ 通知 map3d 切回 canvas2d，
 *     同时写入 localStorage，下次直接走 canvas2d。
 * ========================================================================== */
(function () {
  'use strict';

  var PARAM = 'renderer';
  var STORE = 'lw.renderer';
  var lastResolve = null;

  function qs() {
    try { return new URLSearchParams(location.search); } catch (e) { return null; }
  }

  function urlChoice() {
    var q = qs();
    var v = q && q.get(PARAM);
    if (v === 'canvas2d' || v === 'webgl' || v === 'auto') return v;
    return null;
  }

  function stored() {
    try {
      var v = localStorage.getItem(STORE);
      if (v === 'canvas2d' || v === 'webgl') return v;
    } catch (e) { /* 隐私模式 */ }
    return null;
  }

  function serverDefault() {
    var v = window.LW_RENDERER;
    if (v === 'canvas2d' || v === 'webgl') return v;
    try {
      var m = document.querySelector('meta[name="lw-renderer"]');
      if (m) {
        var c = (m.getAttribute('content') || '').trim();
        if (c === 'canvas2d' || c === 'webgl') return c;
      }
    } catch (e) { /* ignore */ }
    return null;
  }

  function remember(kind) {
    try { localStorage.setItem(STORE, kind); } catch (e) { /* ignore */ }
  }

  /** 探测 WebGL 能力。software=true 表示落到了 SwiftShader（软件光栅，比 Canvas 2D 还慢）。 */
  function probe() {
    var out = { webgl2: false, webgl1: false, renderer: '', software: false };
    try {
      var cv = document.createElement('canvas');
      var gl = cv.getContext('webgl2');
      if (gl) out.webgl2 = true;
      else gl = cv.getContext('webgl');
      if (!gl) return out;
      out.webgl1 = true;
      var dbg = gl.getExtension('WEBGL_debug_renderer_info');
      out.renderer = String((dbg && gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL))
                            || gl.getParameter(gl.RENDERER) || '');
      out.software = /swiftshader|software|llvmpipe|mesa offscreen/i.test(out.renderer);
      var lose = gl.getExtension('WEBGL_lose_context');
      if (lose) lose.loseContext();
    } catch (e) { /* 探测失败按不支持处理 */ }
    return out;
  }

  function resolve() {
    var cap = probe();
    var q = qs();
    var force = !!(q && q.get('glforce') === '1');
    var explicit = urlChoice();
    var want = (explicit && explicit !== 'auto') ? explicit : (stored() || serverDefault());
    var res;

    if (want === 'canvas2d') {
      res = { kind: 'canvas2d', cap: cap, why: 'explicit' };
    } else if (want === 'webgl') {
      if (!cap.webgl1) res = { kind: 'canvas2d', cap: cap, why: 'webgl-unsupported' };
      // glforce=1：跳过"软件光栅"判断，用于在无 GPU 机器上做功能验证
      else if (cap.software && !force) res = { kind: 'canvas2d', cap: cap, why: 'webgl-software' };
      else res = { kind: 'webgl', cap: cap, why: force ? 'explicit-forced' : 'explicit' };
    } else {
      // 自动：**默认仍是 canvas2d**。要整体切到 WebGL，在 index.html 里加
      //   <script>window.LW_RENDERER = 'webgl';</script>  或  <meta name="lw-renderer" content="webgl">
      // 即可（P4 的灰度开关）。单机可用 ?renderer=webgl 或自检页 _gpu.html 体验。
      if (cap.webgl1 && !cap.software && window.LW_AUTO_WEBGL === true) {
        res = { kind: 'webgl', cap: cap, why: 'auto-webgl' };
      } else {
        res = { kind: 'canvas2d', cap: cap,
                why: cap.webgl1 ? 'auto-default' : 'auto-no-webgl' };
      }
    }
    lastResolve = res;
    return res;
  }

  /** 标记某个后端在本机不可用：下次直接走 canvas2d。 */
  function fail(reason) {
    remember('canvas2d');
    console.warn('[renderer] 已记录本机回退 canvas2d：' + (reason || 'unknown'));
  }

  /** Canvas 2D 后端：与改造前**逐帧等价**（同样的函数、同样的顺序）。 */
  function canvas2d(hooks) {
    return {
      kind: 'canvas2d',
      info: function () { return { kind: 'canvas2d' }; },
      frame: function (ctx, vp, rect, st) {
        var ms = { wind: 0, bld: 0, tree: 0 };
        var cells = 0, blds = 0, trees = 0, t = performance.now();
        if (st.showWind) cells = hooks.drawCells(ctx, vp, rect);
        ms.wind = performance.now() - t; t = performance.now();
        if (st.showBuildings) blds = hooks.drawBuildings(ctx, vp, rect);
        ms.bld = performance.now() - t; t = performance.now();
        if (st.showTrees) trees = hooks.drawTrees(ctx, vp, rect);
        ms.tree = performance.now() - t;
        return { cells: cells, buildings: blds, trees: trees, ms: ms };
      },
      dispose: function () {},
    };
  }

  function create(kind, hooks, host) {
    if (kind === 'webgl' && window.WebGLBackend) {
      try {
        var b = window.WebGLBackend.create({ onLost: hooks && hooks.onLost });
        b.init(host);
        remember('webgl');
        return b;
      } catch (e) {
        console.warn('[renderer] WebGL 后端初始化失败，回退 canvas2d：', e && e.message);
        fail('init-failed: ' + (e && e.message));
        return canvas2d(hooks);
      }
    }
    if (kind === 'webgl') fail('no-webgl-backend');
    return canvas2d(hooks);
  }

  window.Renderer = {
    probe: probe,
    resolve: resolve,
    create: create,
    fail: fail,
    remember: remember,
    last: function () { return lastResolve; },
  };
})();
