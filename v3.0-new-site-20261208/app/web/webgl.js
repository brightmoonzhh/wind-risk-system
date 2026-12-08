/* =============================================================================
 * WebGL 渲染后端（P2）
 *
 * ① 风场：CPU 按现有色带上色成 RGBA 纹理 → 一个四边形（四角用 vp.project 算，逐帧仅 4 次）
 * ② 建筑：预烘焙瓦片（.lwgeo）→ 静态缓冲，一次矩阵把 mercator 米映射到屏幕
 * ③ 树木：gl.POINTS（屏幕坐标由 CPU 投影）
 *
 * 与 Canvas2D 版使用**同一套投影**（rotate(bearing) + y×cos(pitch)），可逐像素对比。
 * 接口同 renderer.js：frame(ctx, vp, rect, state) → {cells, buildings, trees, ms}
 * ========================================================================== */
(function () {
  'use strict';

  var TILE_Z = 16;
  var MAX_TILES = 64;           // P3：单帧 draw call 预算（64 个瓦片批次）

  function mercY(lat) {
    var r = lat * Math.PI / 180.0;
    return Math.log(Math.tan(Math.PI / 4 + r / 2)) * 6378137.0;
  }

  function create(opts) {
    opts = opts || {};
    window.__glOpts = Object.keys(opts);      // 调试：确认 onLost 是否传进来
    var gl = null, cv = null, host = null, progs = {};
    var tileCache = {}, manifest = null, manifestLoading = false;
    // ---- P3：瓦片调度（LRU + 并发上限 + 绘制预算 + 每瓦片 LOD）
    var lru = [];                 // 最近使用在末尾
    var inflight = 0, MAX_INFLIGHT = 6;
    var MAX_CACHED = 480;         // GPU 缓冲上限（超过就淘汰最久未用的）
    var queue = [];
    var tileStats = { visible: 0, drawn: 0, loaded: 0, pending: 0 };
    var statusShown = 0;
    var windTex = null, windKey = '';
    var treeBuf = null, treeSrc = null;
    var dpr = 1, W = 1, H = 1, err = '';
    var ctxLostDone = false;
    var stRef = null;             // 最近一帧的 state，用于"瓦片到货后主动重绘"

    function compile(vsSrc, fsSrc) {
      var vs = gl.createShader(gl.VERTEX_SHADER);
      gl.shaderSource(vs, vsSrc); gl.compileShader(vs);
      if (!gl.getShaderParameter(vs, gl.COMPILE_STATUS))
        throw new Error('VS: ' + gl.getShaderInfoLog(vs));
      var fs = gl.createShader(gl.FRAGMENT_SHADER);
      gl.shaderSource(fs, fsSrc); gl.compileShader(fs);
      if (!gl.getShaderParameter(fs, gl.COMPILE_STATUS))
        throw new Error('FS: ' + gl.getShaderInfoLog(fs));
      var p = gl.createProgram();
      gl.attachShader(p, vs); gl.attachShader(p, fs); gl.linkProgram(p);
      if (!gl.getProgramParameter(p, gl.LINK_STATUS))
        throw new Error('LINK: ' + gl.getProgramInfoLog(p));
      return p;
    }
    function U(p, names) {
      var o = {};
      names.forEach(function (n) { o[n] = gl.getUniformLocation(p, n); });
      return o;
    }
    function A(p, names) {
      var o = {};
      names.forEach(function (n) { o[n] = gl.getAttribLocation(p, n); });
      return o;
    }

    /* ---------------------------------------------------------- 建筑着色器 */
    var MAT_VS = [
      'attribute vec3 aPos;',            // 瓦片本地 mercator 米（int16 ×0.1）
      'attribute vec3 aCol;',
      'uniform vec2 uOrigin;',           // 瓦片原点（世界像素，x 向右 / y 向下，相对中心）
      'uniform float uK;',
      'uniform mat2 uA;',
      'uniform vec2 uScale;',
      'uniform float uH;',
      'varying vec3 vCol;',
      'void main(){',
      '  vec3 q = aPos * 0.1;',
      '  vec2 w = vec2(uOrigin.x + q.x*uK, uOrigin.y - q.y*uK);',
      '  vec2 p = uA * w;',
      '  gl_Position = vec4(p.x*uScale.x, -p.y*uScale.y + q.z*uH*uScale.y, 0.0, 1.0);',
      '  vCol = aCol;',
      '}'
    ].join('\n');
    var MAT_FS = [
      'precision mediump float;',
      'varying vec3 vCol;',
      'void main(){ gl_FragColor = vec4(vCol, 1.0); }'
    ].join('\n');

    /* ---------------------------------------------------------- 风场着色器 */
    var WIND_VS = [
      'attribute vec2 aPos;',            // 屏幕像素（相对画布中心）
      'attribute vec2 aUV;',
      'uniform vec2 uScale;',
      'varying vec2 vUV;',
      'void main(){',
      '  vUV = aUV;',
      '  gl_Position = vec4(aPos.x*uScale.x, -aPos.y*uScale.y, 0.0, 1.0);',
      '}'
    ].join('\n');
    var WIND_FS = [
      'precision mediump float;',
      'uniform sampler2D uTex;',
      'uniform float uAlpha;',
      'varying vec2 vUV;',
      'void main(){',
      '  vec4 c = texture2D(uTex, vUV);',
      '  gl_FragColor = vec4(c.rgb, c.a * uAlpha);',
      '}'
    ].join('\n');

    /* ---------------------------------------------------------- 点着色器 */
    var PT_VS = [
      'attribute vec2 aPos;',            // 屏幕像素（相对中心）
      'uniform vec2 uScale;',
      'uniform float uSize;',
      'void main(){',
      '  gl_Position = vec4(aPos.x*uScale.x, -aPos.y*uScale.y, 0.0, 1.0);',
      '  gl_PointSize = uSize;',
      '}'
    ].join('\n');
    var PT_FS = [
      'precision mediump float;',
      'void main(){',
      '  vec2 d = gl_PointCoord - vec2(0.5);',
      '  if (dot(d, d) > 0.25) discard;',
      '  gl_FragColor = vec4(0.75, 0.12, 0.12, 0.95);',
      '}'
    ].join('\n');

    /* ---------------------------------------------------------------- init */
    function init(h) {
      host = h;
      cv = document.createElement('canvas');
      cv.id = 'gl-canvas';
      cv.style.cssText = 'position:absolute;left:0;top:0;width:100%;height:100%;'
        + 'z-index:41;pointer-events:none;';
      host.appendChild(cv);
      // alpha:true + 清成全透明 —— 有底图时高德的画布才能透出来（无底图时宿主背景透出来，效果同 Canvas2D）
      var opts = { alpha: true, antialias: true, depth: false,
                   premultipliedAlpha: false };
      gl = cv.getContext('webgl2', opts) || cv.getContext('webgl', opts);
      if (!gl) throw new Error('WebGL 上下文创建失败');
      // 上下文丢失（驱动重置 / 显存不足）：通知上层切回 canvas2d，别让画面冻住
      cv.addEventListener('webglcontextlost', function (e) {
        e.preventDefault();
        err = 'context-lost';
        console.warn('[webgl] 上下文丢失，准备回退 canvas2d');
        if (opts.onLost) opts.onLost();
      }, false);
      gl.disable(gl.DEPTH_TEST);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);

      progs.mat = compile(MAT_VS, MAT_FS);
      progs.wind = compile(WIND_VS, WIND_FS);
      progs.pt = compile(PT_VS, PT_FS);
      progs.matU = U(progs.mat, ['uOrigin', 'uK', 'uA', 'uScale', 'uH']);
      progs.matA = A(progs.mat, ['aPos', 'aCol']);
      progs.windU = U(progs.wind, ['uScale', 'uTex', 'uAlpha']);
      progs.windA = A(progs.wind, ['aPos', 'aUV']);
      progs.ptU = U(progs.pt, ['uScale', 'uSize']);
      progs.ptA = A(progs.pt, ['aPos']);

      try {
        var q = new URLSearchParams(location.search).get('glod');
        if (q !== null && q !== '') window.__glLod = Math.max(0, Math.min(2, parseInt(q, 10) || 0));
      } catch (e) {}
      loadManifest();
      console.info('[webgl] 初始化完成', gl.getParameter(gl.VERSION));
      return true;
    }

    /* ------------------------------------------------------------- manifest */
    function loadManifest() {
      if (manifest || manifestLoading) return;
      manifestLoading = true;
      fetch('/static/tiles/manifest.json', { cache: 'force-cache' })
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function (m) { manifest = m; console.info('[webgl] manifest 瓦片数', m.tiles.length); })
        .catch(function (e) { err = 'manifest: ' + e.message; console.warn('[webgl]', err); });
    }

    function touchTile(k) {
      var i = lru.indexOf(k);
      if (i >= 0) lru.splice(i, 1);
      lru.push(k);
    }

    function evictTiles() {
      while (lru.length > MAX_CACHED) {
        var k = lru.shift();
        var c = tileCache[k];
        if (!c) continue;
        if (c.vbuf) gl.deleteBuffer(c.vbuf);
        if (c.ibuf) gl.deleteBuffer(c.ibuf);
        delete tileCache[k];
      }
    }

    function ensureTile(t) {
      var k = t.x + '/' + t.y;
      var c = tileCache[k];
      if (c) { touchTile(k); return c; }
      c = tileCache[k] = { ok: false };
      touchTile(k);
      if (inflight < MAX_INFLIGHT) startTile(t, k, c);
      else queue.push([t, k, c]);      // 并发已满 → 排队，等前面的完成
      return c;
    }

    function pumpQueue() {
      while (inflight < MAX_INFLIGHT && queue.length) {
        var job = queue.shift();
        startTile(job[0], job[1], job[2]);
      }
    }

    function startTile(t, k, c) {
      inflight++;
      fetch('/static/tiles/' + t.file, { cache: 'force-cache' })
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.arrayBuffer(); })
        .then(function (buf) {
          var dv = new DataView(buf);
          var magic = String.fromCharCode(dv.getUint8(0), dv.getUint8(1),
                                          dv.getUint8(2), dv.getUint8(3));
          if (magic !== 'LWG2') throw new Error('bad magic ' + magic);
          var lodN = dv.getUint8(6);
          var nv = dv.getUint32(8, true);
          var ni = dv.getUint32(12, true);
          var ox = dv.getFloat64(16, true);
          var oy = dv.getFloat64(24, true);
          var bbox = [dv.getFloat64(32, true), dv.getFloat64(40, true),
                      dv.getFloat64(48, true), dv.getFloat64(56, true)];
          var off = 64;
          var lods = [];
          for (var i = 0; i < lodN; i++) {
            lods.push([dv.getUint32(off, true), dv.getUint32(off + 4, true)]);
            off += 8;
          }
          var vbuf = gl.createBuffer();
          gl.bindBuffer(gl.ARRAY_BUFFER, vbuf);
          gl.bufferData(gl.ARRAY_BUFFER, new Uint8Array(buf, off, nv * 10), gl.STATIC_DRAW);
          var idxStart = off + nv * 10;
          var ext = gl.getExtension('OES_element_index_uint');
          var use32 = ni > 65535 && ext;
          var ibuf = gl.createBuffer();
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ibuf);
          if (use32) {
            gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,
                          new Uint32Array(buf, idxStart, ni), gl.STATIC_DRAW);
          } else {
            var a16 = new Uint16Array(ni);
            var dv2 = new DataView(buf, idxStart, ni * 4);
            for (var j = 0; j < ni; j++) a16[j] = dv2.getUint32(j * 4, true);
            gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, a16, gl.STATIC_DRAW);
          }
          c.vbuf = vbuf; c.ibuf = ibuf; c.nv = nv; c.ni = ni;
          c.lods = lods; c.ox = ox; c.oy = oy; c.bbox = bbox; c.ibuf32 = use32;
          c.ok = true;
        })
        .catch(function (e) { c.err = e.message; })
        .then(function () {
          inflight--;
          evictTiles();
          pumpQueue();
          // 关键：地图只在交互时重绘，异步到货的瓦片必须主动请求一帧，否则永远画不上
          if (stRef && stRef.requestDraw) stRef.requestDraw();
        });
    }

    /* ---------------------------------------------------------------- 风场 */
    function buildWindTexture(st) {
      var data = st.gridData, meta = st.gridMeta;
      if (!data || !meta || !st.palette || !st.palette.strs) return null;
      var key = meta.width + 'x' + meta.height + '|' + st.palette.max.toFixed(3)
        + '|' + st.palette.strs[64] + '|' + (st.gustFactor || 1);
      if (key === windKey && windTex) return windTex;
      var w = meta.width, h = meta.height;
      var px = new Uint8Array(w * h * 4);
      var strs = st.palette.strs, cache = {}, mx = st.palette.max || 1;
      var g = st.gustFactor || 1;
      for (var i = 0; i < w * h; i++) {
        var v = data[i];
        if (!isFinite(v)) continue;                    // alpha 留 0
        var k = Math.round(v * g / mx * 255);
        k = k < 0 ? 0 : (k > 255 ? 255 : k);
        var s = strs[k] || '#2c7bb6';
        var c = cache[s];
        if (!c) {
          var m = /rgb\((\d+),\s*(\d+),\s*(\d+)\)/.exec(s);
          if (m) c = [+m[1], +m[2], +m[3]];
          else if (s.charAt(0) === '#') c = [parseInt(s.substr(1, 2), 16),
                                             parseInt(s.substr(3, 2), 16),
                                             parseInt(s.substr(5, 2), 16)];
          else c = [44, 123, 182];
          cache[s] = c;
        }
        var o = i * 4;
        px[o] = c[0]; px[o + 1] = c[1]; px[o + 2] = c[2]; px[o + 3] = 255;
      }
      if (!windTex) windTex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, windTex);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, px);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      windKey = key;
      return windTex;
    }

    var windBuf = null;
    function drawWind(st, vp, rect) {
      if (!st.showWind || !st.gridMeta) return 0;
      if (!buildWindTexture(st)) return 0;
      var meta = st.gridMeta;
      // 四角用 vp.project 直接算屏幕坐标，避免再推一套矩阵
      var nw = vp.project(meta.west, meta.north);
      var ne = vp.project(meta.east, meta.north);
      var sw = vp.project(meta.west, meta.south);
      var se = vp.project(meta.east, meta.south);
      var cx = rect.width / 2, cy = rect.height / 2;
      var arr = new Float32Array([
        nw.x - cx, nw.y - cy, 0, 1,
        ne.x - cx, ne.y - cy, 1, 1,
        sw.x - cx, sw.y - cy, 0, 0,
        se.x - cx, se.y - cy, 1, 0
      ]);
      if (!windBuf) windBuf = gl.createBuffer();
      gl.useProgram(progs.wind);
      gl.bindBuffer(gl.ARRAY_BUFFER, windBuf);
      gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
      gl.enableVertexAttribArray(progs.windA.aPos);
      gl.vertexAttribPointer(progs.windA.aPos, 2, gl.FLOAT, false, 16, 0);
      gl.enableVertexAttribArray(progs.windA.aUV);
      gl.vertexAttribPointer(progs.windA.aUV, 2, gl.FLOAT, false, 16, 8);
      gl.uniform2f(progs.windU.uScale, 2 / rect.width, 2 / rect.height);
      gl.uniform1f(progs.windU.uAlpha, st.windAlpha == null ? 0.6 : st.windAlpha);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, windTex);
      gl.uniform1i(progs.windU.uTex, 0);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      return st.gridMeta.stats ? (st.gridMeta.stats.n_cells_valid || 0) : 0;
    }

    /* ---------------------------------------------------------------- 树点 */
    function drawTrees(st, vp, rect) {
      if (!st.showTrees || !st.trees || !st.trees.length) return 0;
      if (treeSrc !== st.trees) { treeSrc = st.trees; treeBuf = null; }
      var n = st.trees.length, arr = new Float32Array(n * 2), o = 0;
      var cx = rect.width / 2, cy = rect.height / 2;
      for (var i = 0; i < n; i++) {
        var p = vp.project(st.trees[i][0], st.trees[i][1]);
        arr[o++] = p.x - cx;
        arr[o++] = p.y - cy;
      }
      if (!treeBuf) treeBuf = gl.createBuffer();
      gl.useProgram(progs.pt);
      gl.bindBuffer(gl.ARRAY_BUFFER, treeBuf);
      gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
      gl.enableVertexAttribArray(progs.ptA.aPos);
      gl.vertexAttribPointer(progs.ptA.aPos, 2, gl.FLOAT, false, 0, 0);
      gl.uniform2f(progs.ptU.uScale, 2 / rect.width, 2 / rect.height);
      gl.uniform1f(progs.ptU.uSize, 5 * dpr);
      gl.drawArrays(gl.POINTS, 0, n);
      return n;
    }

    /* ---------------------------------------------------------------- 建筑 */
    /* 瓦片选择（P3）
     *   ① 屏幕误差选 LOD：瓦片在屏幕上占多少像素决定精度档
     *      tilePx = 256 × 2^(zoom-16)；≥220 → L0，≥80 → L1，否则 L2
     *   ② 绘制预算：按"离屏幕中心近"优先，最多 MAX_TILES 个 draw call
     *   ③ 预算内再按远→近排序（画家算法，避免叠加顺序错乱）
     */
    function visibleTiles(vp) {
      if (!manifest) return [];
      var b = vp.bounds(), out = [];
      var cx = (b.west + b.east) / 2, cy = (b.north + b.south) / 2;
      var tilePx = 256 * Math.pow(2, vp.zoom - TILE_Z);
      var lod = tilePx >= 256 ? 0 : (tilePx >= 16 ? 1 : 2);
      for (var i = 0; i < manifest.tiles.length; i++) {
        var t = manifest.tiles[i], bb = t.bbox;
        if (bb[2] < b.west || bb[0] > b.east || bb[3] < b.south || bb[1] > b.north) continue;
        var dx = (bb[0] + bb[2]) / 2 - cx, dy = (bb[1] + bb[3]) / 2 - cy;
        t._d = dx * dx + dy * dy;
        t._lod = lod;
        out.push(t);
      }
      tileStats.visible = out.length;
      out.sort(function (a, b2) { return a._d - b2._d; });      // 近 → 远（挑重要的）
      // 视野越广，单瓦片越便宜：低缩放下放宽预算，避免全城视野出现"边框空洞"
      var budget = window.__glMaxTiles
        || (vp.zoom < 13 ? 240 : (vp.zoom < 15 ? 96 : MAX_TILES));
      if (out.length > budget) out = out.slice(0, budget);
      out.sort(function (a, b2) { return b2._d - a._d; });      // 远 → 近（画）
      return out;
    }

    function drawBuildings(st, vp, rect, k, cX, cY, A, uScale, hPx) {
      if (!st.showBuildings) return 0;
      var tiles = visibleTiles(vp);
      if (!tiles.length) return 0;

      gl.useProgram(progs.mat);
      gl.uniformMatrix2fv(progs.matU.uA, false, A);
      gl.uniform2fv(progs.matU.uScale, uScale);
      gl.uniform1f(progs.matU.uH, hPx);
      gl.uniform1f(progs.matU.uK, k);
      var n = 0, drawnT = 0;
      var skipNotOk = 0, skipNoLod = 0;
      tileStats.list = tiles.length;
      tileStats.lod = (tiles[0] && tiles[0]._lod);
      for (var i = 0; i < tiles.length; i++) {
        var t = tiles[i], c = ensureTile(t);
        if (!c.ok) { skipNotOk++; continue; }
        var lod = (window.__glLod != null) ? window.__glLod : (t._lod || 0);
        var lv = c.lods[lod] || c.lods[0];
        if (!lv || !lv[1]) { skipNoLod++; continue; }
        gl.bindBuffer(gl.ARRAY_BUFFER, c.vbuf);
        gl.enableVertexAttribArray(progs.matA.aPos);
        gl.vertexAttribPointer(progs.matA.aPos, 3, gl.SHORT, false, 10, 0);
        gl.enableVertexAttribArray(progs.matA.aCol);
        gl.vertexAttribPointer(progs.matA.aCol, 3, gl.UNSIGNED_BYTE, true, 10, 6);
        // 瓦片原点：世界像素（y 向下），相对画布中心
        var ox = c.ox * k - cX;
        var oy = -(c.oy * k) - cY;
        gl.uniform2f(progs.matU.uOrigin, ox, oy);
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, c.ibuf);
        gl.drawElements(gl.TRIANGLES, lv[1],
                        c.ibuf32 ? gl.UNSIGNED_INT : gl.UNSIGNED_SHORT, 0);
        n += lv[0];
        drawnT++;
      }
      tileStats.drawn = drawnT;
      tileStats.skipNotOk = skipNotOk;
      tileStats.skipNoLod = skipNoLod;
      return n;
    }

    var bgCache = null, bgKey = '';
    function bgColor() {
      // 宿主的背景取决于祖先的 class（无底图模式 #map-wrap 会加 .no-basemap 变白），
      // 而那个 class 是登录后才加的 → 必须按 class 失效，不能永久缓存。
      var key = (host && host.parentElement ? host.parentElement.className : '') + '|'
              + (document.body ? document.body.className : '');
      if (bgCache && key === bgKey) return bgCache;
      bgKey = key;
      bgCache = [1, 1, 1];
      try {
        var el = host, guard = 0;
        while (el && guard++ < 12) {
          var cs = getComputedStyle(el).backgroundColor || '';
          var m = /rgba?\(\s*(\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?/.exec(cs);
          if (m && (m[4] === undefined || parseFloat(m[4]) > 0.01)) {
            bgCache = [+m[1] / 255, +m[2] / 255, +m[3] / 255];
            break;
          }
          el = el.parentElement;
        }
      } catch (e) { /* 默认白底 */ }
      return bgCache;
    }

    /* ---------------------------------------------------------------- 帧 */
    function frame(ctx, vp, rect, st) {
      stRef = st;
      // 兜底：事件不一定总被派发（驱动重置/合成器回收），每帧主动查一次
      if (gl && gl.isContextLost() && !ctxLostDone) {
        ctxLostDone = true;
        err = 'context-lost';
        console.warn('[webgl] 检测到上下文已丢失，回退 canvas2d');
        if (opts.onLost) opts.onLost();
        return { cells: 0, buildings: 0, trees: 0, ms: { wind: 0, bld: 0, tree: 0 } };
      }
      dpr = st.renderDpr || 1;
      W = Math.max(1, Math.round(rect.width * dpr));
      H = Math.max(1, Math.round(rect.height * dpr));
      if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
      gl.viewport(0, 0, W, H);
      var bg = bgColor();
      // 有底图（高德）时必须全透明，否则 GL 画布会把底图整块盖住；无底图时宿主背景透出来
      var opaque = !st.hasBasemap;
      gl.clearColor(bg[0], bg[1], bg[2], opaque ? 1 : 0);
      gl.clear(gl.COLOR_BUFFER_BIT);

      var s = vp.scale();
      var k = s / (2 * Math.PI * 6378137.0);
      var cX = s * ((vp.center[0] + 180) / 360);
      var cY = -mercY(vp.center[1]) * k;          // 屏幕 y 向下
      var ps = vp.pitchScale || 1, rot = vp.rot || 0;
      var c = Math.cos(rot), sn = Math.sin(rot);
      // p = A * w, w=(x右,y下)；A 的 y 行带 pitchScale
      var A = new Float32Array([c, ps * sn, -sn, ps * c]);
      var uScale = new Float32Array([2 / rect.width, 2 / rect.height]);
      var exag = (st.lod && st.lod.exag) || 1;
      var sinPitch = Math.sin((st.pitch || 0) * Math.PI / 180);
      var pxPerM = 1 / Math.max(0.01, vp.metersPerPixel());
      var hPx = exag * sinPitch * pxPerM;

      var okN = 0, keys = Object.keys(tileCache);
      for (var ki = 0; ki < keys.length; ki++) if (tileCache[keys[ki]].ok) okN++;
      tileStats.loaded = okN;
      tileStats.pending = inflight + queue.length;

      var t0 = performance.now();
      var cells = drawWind(st, vp, rect);
      var t1 = performance.now();
      var nb = drawBuildings(st, vp, rect, k, cX, cY, A, uScale, hPx);
      var t2 = performance.now();
      var nt = drawTrees(st, vp, rect);
      var t3 = performance.now();

      // 首屏加载进度（只报前几次，避免每帧都刷 DOM）
      if (tileStats.pending > 0 && statusShown < 3 && st.onStatus) {
        statusShown++;
        st.onStatus('建筑瓦片加载 ' + tileStats.loaded + '/' +
                    (tileStats.loaded + tileStats.pending));
      }
      return { cells: cells, buildings: nb, trees: nt,
               ms: { wind: t1 - t0, bld: t2 - t1, tree: t3 - t2 },
               tiles: { visible: tileStats.visible, drawn: tileStats.drawn,
                        loaded: tileStats.loaded, pending: tileStats.pending } };
    }

    return {
      kind: 'webgl',
      init: init,
      frame: frame,
      dispose: function () {
        if (gl) { var e = gl.getExtension('WEBGL_lose_context'); if (e) e.loseContext(); }
      },
      info: function () {
        var ok = 0, bad = 0;
        for (var k in tileCache) {
          if (tileCache[k].ok) ok++;
          else if (tileCache[k].err) bad++;
        }
        return { kind: 'webgl', tiles: manifest ? manifest.tiles.length : 0,
                 cached: Object.keys(tileCache).length, ok: ok, bad: bad,
                 stats: tileStats, inflight: inflight, queued: queue.length,
                 err: err, gl: gl ? gl.getParameter(gl.VERSION) : '' };
      },
    };
  }

  window.WebGLBackend = { create: create };
})();
