/* =============================================================================
 * Rendering backend interface (P0) + fallback and staged rollout (P4)
 *
 * Goal: separate "what to draw" from "what draws it", so the Canvas 2D and WebGL backends
 * can coexist, be switched by URL param / local memory / server default / capability probe,
 * and be rolled back with one key when something breaks.
 *
 * Backend contract:
 *   kind                         'canvas2d' | 'webgl'
 *   frame(ctx, vp, rect, state)  draw one frame; returns
 *                               { cells, buildings, trees, ms:{wind,bld,tree}, tiles? }
 *   dispose()                    release resources
 *   info()                       diagnostic info
 *
 * Selection priority (P4):
 *   1) ?renderer=canvas2d|webgl   explicitly set in the URL
 *   2) localStorage['lw.renderer'] last successful choice (changeable on the self-test page)
 *   3) window.LW_RENDERER          server default (can be injected in index.html)
 *   4) auto: WebGL hardware acceleration → webgl; SwiftShader/unavailable → canvas2d
 *
 * Automatic fallback:
 *   · probe fails (no WebGL / SwiftShader) → canvas2d, with the reason recorded;
 *   · WebGL backend throws during init → canvas2d;
 *   · runtime context lost (webglcontextlost) → tell map3d to switch back to canvas2d,
 *     and write localStorage so the next load goes straight to canvas2d.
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
    } catch (e) { /* private mode */ }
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

  /** Probe WebGL capability. software=true means it fell back to SwiftShader (software rasterizer, even slower than Canvas 2D). */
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
    } catch (e) { /* probe failure is treated as unsupported */ }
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
      // glforce=1: skip the "software rasterizer" check, used for functional verification on GPU-less machines
      else if (cap.software && !force) res = { kind: 'canvas2d', cap: cap, why: 'webgl-software' };
      else res = { kind: 'webgl', cap: cap, why: force ? 'explicit-forced' : 'explicit' };
    } else {
      // auto: **still canvas2d by default**. To switch everything to WebGL, add
      //   <script>window.LW_RENDERER = 'webgl';</script>  or  <meta name="lw-renderer" content="webgl">
      // in index.html (the P4 staged rollout switch). On a single machine use ?renderer=webgl or try the self-test page _gpu.html.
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

  /** Mark a backend as unusable on this machine: next time go straight to canvas2d. */
  function fail(reason) {
    remember('canvas2d');
    console.warn('[renderer] 已记录本机回退 canvas2d：' + (reason || 'unknown'));
  }

  /** Canvas 2D backend: **frame-for-frame equivalent** to the pre-refactor version (same functions, same order). */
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
