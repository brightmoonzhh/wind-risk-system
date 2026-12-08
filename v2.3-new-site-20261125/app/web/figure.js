/* ===========================================================================
 * 出图工作台（风速图 / 风险区域图）
 * 2026-11-03 第一版：P1 骨架 + P2 等级设置与实时重着色 + 基础导出
 *
 * 数据来源（都已有接口，后端零改动）：
 *   GET /api/results/{id}/grid      Float32 小端、行优先（北→南），NaN = 无数据
 *   GET /api/results/{id}/gridmeta  尺寸/格宽/角点/统计/阵风因子
 *
 * 坐标体系：纸张毫米（mm）。组件与图面都用 mm 存，换 DPI 时只改缩放系数，
 * 保证 150/300/600 dpi 下位置与比例完全一致。
 * ========================================================================= */
(function () {
  'use strict';

  const MM_PER_IN = 25.4;
  const PAPER = {          // 竖向尺寸（mm）
    A5: [148, 210], A4: [210, 297], A3: [297, 420], A2: [420, 594],
    B5: [176, 250], B4: [250, 353], LETTER: [215.9, 279.4],
  };
  const PAPER_NAME = {
    A5: 'A5', A4: 'A4', A3: 'A3', A2: 'A2', B5: 'B5', B4: 'B4', LETTER: 'Letter',
  };
  const MARGIN_MM = 14;   // 图面内边距

  /* ---- 预设配色（按顺序取色，级数不同时线性插值） ----
   * 2026-11-09 用户要求只留四个，按渐变端点命名：蓝→红 / 绿→红 / 白→黑 / 白→红。
   * 每套给 6 个中间色，级数变化时线性插值，保证多级也平滑。 */
  const PALETTES = {
    bluered: ['#08306b', '#2171b5', '#6baed6', '#fdae6b', '#e6550d', '#a50f15'],
    greenred: ['#006837', '#31a354', '#a6d96a', '#fee08b', '#f46d43', '#a50026'],
    whiteblack: ['#ffffff', '#d9d9d9', '#9e9e9e', '#595959', '#262626', '#000000'],
    whitered: ['#ffffff', '#fdd0b2', '#fcae91', '#fb6a4a', '#de2d26', '#67000d'],
  };
  const PALETTE_NAME = {
    bluered: '蓝→红', greenred: '绿→红',
    whiteblack: '白→黑', whitered: '白→红',
  };

  /* ---------------------------------------------------------------- 状态 */
  const F = {
    open: false,
    jobId: null,
    type: 'wind',            // wind | risk
    meta: null,
    values: null,            // Float32Array
    nx: 0, ny: 0,
    crop: null,                // 有效数据外接框 {r0,r1,c0,c1}（行列号，含端点）
    raster: null,            // 离屏 canvas（栅格原分辨率）
    paper: 'A4',
    orient: 'portrait',
    dpi: 300,
    levels: [],              // [{lo, hi, color}]
    nodataColor: '#ffffff',  // 默认白（导出时若设成 transparent 则输出透明）
    nodataTransparent: true,
    palette: 'bluered',
    components: [],            // 组件（文本框/比例尺/指北针/图例）
    sel: null,                 // 选中的组件 id
    drag: null,                // 拖动状态
    savedRange: null,          // 文本框编辑时的选区快照
    view: { k: 1, dx: 0, dy: 0 },   // 预览视图：缩放倍数 + 平移（屏幕 px）
    spaceDown: false,              // 空格键按住 = 平移模式
    showBuildings: false,          // 是否叠加城市建筑模型
    showTrees: false,              // 是否叠加倒伏树木点位（2026-11-18）
    treeR: 0.9,                    // 树点半径（mm，物理尺寸；2026-11-18 可调）
    treePts: null,                 // 树木点位 [x, y]（crop 像素坐标）
    treeBox: null,                 // {w, h}：点位所在的 crop 尺寸（绘制时用来缩放）
    bldRings: null,                // 建筑外环（WGS84）
    bldPath: null,                 // 建筑矢量路径（crop 像素坐标）
    bldBox: null,                  // {w, h}：路径所在的 crop 尺寸（绘制时用来缩放）
    bldLoading: false,
    wind: null,                // {dir, speed} 当前任务的风况（用于文件名）
    bytesPerPx: 0.07,          // PNG 体积经验系数（B/px），导出一次后按实测校准
    pool: { wind: null, risk: null },  // 各图种独立快照（组件/等级/配色/建筑层/视图）
    el: {},                  // DOM 引用
    scale: 1,                // 预览：px / mm
  };

  /* ---------------------------------------------------------------- 工具 */
  const mm2px = (mm, dpi) => mm / MM_PER_IN * dpi;

  function pageSize() {
    const p = PAPER[F.paper] || PAPER.A4;
    return F.orient === 'landscape' ? [p[1], p[0]] : [p[0], p[1]];
  }

  function hexToRgb(h) {
    const s = String(h || '#000000').replace('#', '');
    return [parseInt(s.slice(0, 2), 16) || 0,
      parseInt(s.slice(2, 4), 16) || 0,
      parseInt(s.slice(4, 6), 16) || 0];
  }

  /** 预设配色 → N 个颜色（线性插值取色） */
  function paletteColors(name, n) {
    const stops = PALETTES[name] || PALETTES.bluered;
    const out = [];
    for (let i = 0; i < n; i++) {
      const t = n === 1 ? 0 : i / (n - 1);
      const x = t * (stops.length - 1);
      const i0 = Math.floor(x), i1 = Math.min(stops.length - 1, i0 + 1);
      const f = x - i0;
      const a = hexToRgb(stops[i0]), b = hexToRgb(stops[i1]);
      const c = a.map((v, k) => Math.round(v + (b[k] - v) * f));
      out.push('#' + c.map((v) => v.toString(16).padStart(2, '0')).join(''));
    }
    return out;
  }

  function fmtNum(v) {
    if (!isFinite(v)) return '∞';
    return Math.abs(v - Math.round(v)) < 1e-9 ? String(Math.round(v)) : v.toFixed(1);
  }

  function fmtBytes(n) {
    if (!n) return '—';
    const mb = n / 1048576;
    return mb >= 1 ? mb.toFixed(1) + ' MB' : Math.round(n / 1024) + ' KB';
  }

  /* ------------------------------------------------------------ 页面骨架 */
  function buildUI() {
    if (F.el.root) return;
    const root = document.createElement('div');
    root.id = 'figure-screen';
    root.innerHTML = `
      <div class="fg-top">
        <span class="fg-sub" id="fg-sub"></span>
        <h1 id="fg-title">出图工作台</h1>
        <button id="fg-close" title="关闭出图工作台">关闭</button>
      </div>
      <div class="fg-body">
        <aside class="fg-side">
          <div class="fg-typebar" id="fg-type">
            <button data-type="wind" class="on">风速图</button>
            <button data-type="risk">风险区域图</button>
          </div>

          <section class="fg-sec">
            <h3><i>①</i>图幅</h3>
            <div class="fg-row">
              <label>纸张</label>
              <select id="fg-paper"></select>
            </div>
            <div class="fg-row">
              <label>方向</label>
              <select id="fg-orient">
                <option value="portrait">竖向</option>
                <option value="landscape">横向</option>
              </select>
            </div>
            <div class="fg-hint" id="fg-paper-info"></div>
          </section>

          <section class="fg-sec">
            <h3><i>②</i><span id="fg-lv-title">风速等级设置</span></h3>
            <div class="fg-row">
              <label>级数</label>
              <input type="number" id="fg-count" min="2" max="12" step="1" value="6">
              <button id="fg-auto" class="secondary">等间距</button>
              <button id="fg-autoq" class="secondary">等面积</button>
            </div>
            <div class="fg-lv-head"><span></span><span></span><span>颜色</span><span>上界</span><span></span></div>
            <div class="fg-levels" id="fg-levels"></div>
            <div class="fg-row" style="margin-top:8px">
              <label>空值颜色</label>
              <input type="color" id="fg-nodata" title="无数据格子的颜色（点一下即可选）"
                     style="width:52px;height:26px;padding:0;border:1px solid var(--line);border-radius:5px;background:#16212c">
              <label style="min-width:0;display:flex;align-items:center;gap:4px">
                <input type="checkbox" id="fg-nodata-trans" checked> 透明
              </label>
            </div>
            <div class="fg-hint">预设配色</div>
            <div class="fg-btns" id="fg-palettes"></div>
          </section>

          <section class="fg-sec">
            <h3><i>③</i>组件</h3>
            <label class="fg-check">
              <input type="checkbox" id="fg-buildings"> 城市建筑模型
            </label>
            <div class="fg-check-line">
              <label class="fg-check">
                <input type="checkbox" id="fg-trees"> 倒伏树木点位
              </label>
              <span class="fg-num" title="树点半径（mm），预览与导出同尺寸">
                <input type="number" id="fg-tree-size" min="0.2" max="6" step="0.1"
                       value="0.9" title="倒伏树木点位的半径（mm）">
                <i>mm</i>
              </span>
            </div>
            <div class="fg-btns" id="fg-add">
              <button data-add="text">＋文本框</button>
              <button data-add="scale">＋比例尺</button>
              <button data-add="north">＋指北针</button>
              <button data-add="legend">＋图例</button>
            </div>
            <div class="fg-props hidden" id="fg-props"></div>
          </section>

          <section class="fg-sec">
            <h3><i>④</i>出图</h3>
            <div class="fg-row">
              <label>DPI</label>
              <input type="number" id="fg-dpi" min="50" max="2000" step="10" value="300"
                     title="50 ~ 2000 之间任意值">
              <span class="fg-sub" id="fg-px"></span>
            </div>
            <div class="fg-est" id="fg-est">—</div>
            <div class="fg-btns" style="margin-top:10px">
              <button id="fg-export" class="primary" style="flex:1">出图并下载</button>
            </div>
          </section>
        </aside>

        <div class="fg-stage" id="fg-stage">
          <canvas id="fg-canvas"></canvas>
          <div class="fg-zoombar">
            <button id="fg-zoom-out" title="缩小">－</button>
            <span id="fg-zoom-info">100%</span>
            <button id="fg-zoom-in" title="放大">＋</button>
            <button id="fg-zoom-fit" title="适应窗口">适应</button>
          </div>
          <div class="fg-badge" id="fg-badge"></div>
          <div class="fg-loading" id="fg-loading"><span class="spinner"></span><span id="fg-loading-text">载入栅格…</span></div>
          <div id="fg-editor" contenteditable="true" spellcheck="false"></div>
          <div id="fg-fmtbar" class="hidden">
            <label>字号</label>
            <input type="number" id="fg-fmt-size" min="1.5" max="40" step="0.5" value="6">
            <input type="color" id="fg-fmt-color" value="#111111" title="文字颜色">
            <button id="fg-fmt-bold" title="加粗">B</button>
            <button id="fg-fmt-italic" title="斜体">I</button>
            <span class="sep"></span>
            <button id="fg-fmt-left" data-a="left" title="左对齐">左</button>
            <button id="fg-fmt-center" data-a="center" title="居中">中</button>
            <button id="fg-fmt-right" data-a="right" title="右对齐">右</button>
          </div>
        </div>
      </div>`;
    document.body.appendChild(root);

    F.el = {
      root,
      title: root.querySelector('#fg-title'),
      sub: root.querySelector('#fg-sub'),
      type: root.querySelector('#fg-type'),
      paper: root.querySelector('#fg-paper'),
      orient: root.querySelector('#fg-orient'),
      paperInfo: root.querySelector('#fg-paper-info'),
      lvTitle: root.querySelector('#fg-lv-title'),
      count: root.querySelector('#fg-count'),
      auto: root.querySelector('#fg-auto'),
      autoQ: root.querySelector('#fg-autoq'),
      levels: root.querySelector('#fg-levels'),
      nodata: root.querySelector('#fg-nodata'),
      nodataTrans: root.querySelector('#fg-nodata-trans'),
      palettes: root.querySelector('#fg-palettes'),
      dpi: root.querySelector('#fg-dpi'),
      px: root.querySelector('#fg-px'),
      est: root.querySelector('#fg-est'),
      exportBtn: root.querySelector('#fg-export'),
      stage: root.querySelector('#fg-stage'),
      canvas: root.querySelector('#fg-canvas'),
      zoomIn: root.querySelector('#fg-zoom-in'),
      zoomOut: root.querySelector('#fg-zoom-out'),
      zoomFit: root.querySelector('#fg-zoom-fit'),
      zoomInfo: root.querySelector('#fg-zoom-info'),
      badge: root.querySelector('#fg-badge'),
      loading: root.querySelector('#fg-loading'),
      loadingText: root.querySelector('#fg-loading-text'),
      close: root.querySelector('#fg-close'),
      add: root.querySelector('#fg-add'),
      bldChk: root.querySelector('#fg-buildings'),
    treeChk: root.querySelector('#fg-trees'),
    treeSize: root.querySelector('#fg-tree-size'),
      props: root.querySelector('#fg-props'),
      editor: root.querySelector('#fg-editor'),
      fmtbar: root.querySelector('#fg-fmtbar'),
      fmtSize: root.querySelector('#fg-fmt-size'),
      fmtColor: root.querySelector('#fg-fmt-color'),
      fmtBold: root.querySelector('#fg-fmt-bold'),
      fmtItalic: root.querySelector('#fg-fmt-italic'),
    };

    // 纸张下拉
    Object.keys(PAPER).forEach((k) => {
      const o = document.createElement('option');
      o.value = k; o.textContent = PAPER_NAME[k];
      if (k === 'A4') o.selected = true;
      F.el.paper.appendChild(o);
    });
    // 配色按钮
    Object.keys(PALETTES).forEach((k) => {
      const b = document.createElement('button');
      b.textContent = PALETTE_NAME[k]; b.dataset.pal = k;
      F.el.palettes.appendChild(b);
    });

    bindEvents();
  }

  /* ---------------------------------------------------------------- 事件 */
  function bindEvents() {
    const E = F.el;
    E.close.addEventListener('click', close);
    E.type.addEventListener('click', (ev) => {
      const b = ev.target.closest('button[data-type]');
      if (!b) return;
      const next = b.dataset.type;
      if (next === F.type) return;
      [...E.type.children].forEach((x) => x.classList.toggle('on', x === b));
      // 旧的图种先存一份，新的图种用自己的那份（互不影响）
      snapshotType(F.type);
      F.type = next;
      const had = !!F.pool[next];
      applyType(next);
      if (!had) resetLevels();       // 该图种第一次进入：按图种重置等级
      syncFigUI();
      paintRaster();
      render();
    });
    E.paper.addEventListener('change', () => { F.paper = E.paper.value; layout(); autoFitMap(); updateBadge(); });
    E.orient.addEventListener('change', () => { F.orient = E.orient.value; layout(); autoFitMap(); updateBadge(); });
    // 2026-11-09：DPI 改成自由输入（50 ~ 2000），不再给预设选项
    E.dpi.addEventListener('change', () => {
      let v = parseInt(E.dpi.value, 10);
      if (!isFinite(v)) v = F.dpi;
      v = Math.max(50, Math.min(2000, v));
      E.dpi.value = String(v);
      F.dpi = v;
      updateEstimate();
    });
    E.count.addEventListener('change', () => {
      const n = Math.max(2, Math.min(12, parseInt(E.count.value, 10) || 6));
      E.count.value = n;
      resizeLevels(n);
    });
    E.auto.addEventListener('click', () => {
      resizeLevels(F.levels.length, 'equal');
    });
    E.autoQ.addEventListener('click', () => {
      resizeLevels(F.levels.length, 'quant');
    });
    E.palettes.addEventListener('click', (ev) => {
      const b = ev.target.closest('button[data-pal]');
      if (!b) return;
      F.palette = b.dataset.pal;
      // 2026-11-09：点到哪个就高亮哪个（原来只改状态、不更新按钮，永远第一个亮）
      E.palettes.querySelectorAll('button[data-pal]').forEach((x) => {
        x.classList.toggle('on', x === b);
      });
      const cols = paletteColors(F.palette, F.levels.length);
      F.levels.forEach((lv, i) => { lv.color = cols[i]; });
      syncLevelsUI(); paintRaster(); render();
    });
    E.nodata.addEventListener('input', () => {
      F.nodataColor = E.nodata.value;
      // 2026-11-09：选色就自动取消"透明"，否则选了颜色也看不见
      if (F.nodataTransparent) {
        F.nodataTransparent = false;
        if (E.nodataTrans) E.nodataTrans.checked = false;
      }
      paintRaster(); render();
    });
    E.nodataTrans.addEventListener('change', () => {
      F.nodataTransparent = E.nodataTrans.checked;
      paintRaster(); render();
    });
    E.bldChk.addEventListener('change', async () => {
      F.showBuildings = E.bldChk.checked;
      if (F.showBuildings && !F.bldPath) {
        E.bldChk.disabled = true;
        try {
          await buildBuildingsLayer();
        } catch (e) {
          F.showBuildings = false; E.bldChk.checked = false;
          alert('建筑模型载入失败：' + e.message);
        } finally {
          E.bldChk.disabled = false;
        }
      }
      render();
    });

    // 倒伏树木点位（2026-11-18）：与建筑层同一个懒加载套路，勾选才拉数据
    if (E.treeChk) {
      E.treeChk.addEventListener('change', async () => {
        F.showTrees = E.treeChk.checked;
        if (F.showTrees && !F.treePts) {
          E.treeChk.disabled = true;
          try {
            await buildTreesLayer();
          } catch (e) {
            F.showTrees = false; E.treeChk.checked = false;
            alert('树木点位载入失败：' + e.message);
          } finally {
            E.treeChk.disabled = false;
          }
        }
        render();
      });
    }

    // 树点半径（mm）：右侧数值框，边输边刷新；清空/非法时回填默认 0.9
    if (E.treeSize) {
      E.treeSize.addEventListener('input', () => {
        const v = parseFloat(E.treeSize.value);
        if (isFinite(v)) {
          F.treeR = Math.min(6, Math.max(0.2, v));
          render();
        }
      });
      E.treeSize.addEventListener('change', () => {
        const v = parseFloat(E.treeSize.value);
        F.treeR = isFinite(v) ? Math.min(6, Math.max(0.2, v)) : 0.9;
        E.treeSize.value = String(F.treeR);
        render();
      });
    }

    E.add.addEventListener('click', (ev) => {
      const b = ev.target.closest('button[data-add]');
      if (b) addComponent(b.dataset.add);
    });
    E.zoomIn.addEventListener('click', () => {
      const box = E.canvas.getBoundingClientRect();
      zoomAt(box.width / 2, box.height / 2, 1.25);
    });
    E.zoomOut.addEventListener('click', () => {
      const box = E.canvas.getBoundingClientRect();
      zoomAt(box.width / 2, box.height / 2, 0.8);
    });
    E.zoomFit.addEventListener('click', fitView);
    E.canvas.addEventListener('wheel', (ev) => {
      ev.preventDefault();
      const r = E.canvas.getBoundingClientRect();
      const f = Math.exp(-ev.deltaY * 0.0016);     // 滚轮向上 = 放大
      zoomAt(ev.clientX - r.left, ev.clientY - r.top, f);
    }, { passive: false });
    E.canvas.addEventListener('pointerdown', onDown);
    E.canvas.addEventListener('pointermove', onMove);
    E.canvas.addEventListener('pointerup', onUp);
    E.canvas.addEventListener('pointercancel', onUp);
    E.canvas.addEventListener('dblclick', onDbl);
    // 浮动字体工具条
    E.fmtSize.addEventListener('change', () => {
      const c = F.components.find((x) => x.id === F.editing);
      const v = parseFloat(E.fmtSize.value);
      if (!c || !isFinite(v)) return;
      if (inEditorSelection()) { formatSelection('size', v); return; }
      c.size = v;
      (c.runs || []).forEach((r) => { delete r.size; });
      E.editor.style.fontSize = (v * F.scale * F.view.k) + 'px';
      syncProps(); render();
    });
    E.fmtColor.addEventListener('input', () => {
      const c = F.components.find((x) => x.id === F.editing);
      if (!c) return;
      if (inEditorSelection()) { formatSelection('color', E.fmtColor.value); return; }
      c.color = E.fmtColor.value;
      (c.runs || []).forEach((r) => { delete r.color; });
      E.editor.style.color = c.color;
      render();
    });
    E.fmtBold.addEventListener('click', () => {
      const c = F.components.find((x) => x.id === F.editing);
      if (!c) return;
      if (inEditorSelection()) { formatSelection('bold'); return; }
      c.bold = !c.bold;
      (c.runs || []).forEach((r) => { delete r.bold; });
      E.editor.style.fontWeight = c.bold ? '700' : '400';
      markFmtButtons(); render();
    });
    E.fmtItalic.addEventListener('click', () => {
      const c = F.components.find((x) => x.id === F.editing);
      if (!c) return;
      if (inEditorSelection()) { formatSelection('italic'); return; }
      c.italic = !c.italic;
      (c.runs || []).forEach((r) => { delete r.italic; });
      E.editor.style.fontStyle = c.italic ? 'italic' : 'normal';
      markFmtButtons(); render();
    });
    E.fmtbar.querySelectorAll('button[data-a]').forEach((b) => {
      b.addEventListener('click', () => {
        const c = F.components.find((x) => x.id === F.editing);
        if (!c) return;
        c.align = b.dataset.a;
        E.editor.style.textAlign = c.align;
        positionFmtBar(c);
        markFmtButtons(); render();
      });
    });

    E.editor.addEventListener('blur', (ev) => {
      if (!F.editing) return;
      rememberSelection();
      const to = ev.relatedTarget;
      // 点属性条（加粗/颜色/字号）不算离开编辑：否则会先 commit，选区丢失
      if (to && ((E.props && E.props.contains(to))
                || (E.fmtbar && E.fmtbar.contains(to)))) return;
      commitEditor();
    });
    document.addEventListener('selectionchange', () => { if (F.editing) rememberSelection(); });
    E.editor.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') { ev.preventDefault(); commitEditor(); }
    });
    document.addEventListener('keydown', (ev) => {
      if (!F.open) return;
      if (F.editing) return;                       // 编辑中的按键交给编辑框
      if (ev.code === 'Space') { F.spaceDown = true; E.canvas.classList.add('panning'); }
      if (ev.key === 'Delete' || ev.key === 'Backspace') {
        if (selComp()) { ev.preventDefault(); removeSel(); }
      }
      if (ev.key === 'Escape') { F.sel = null; syncProps(); render(); }
    });
    document.addEventListener('keyup', (ev) => {
      if (ev.code === 'Space') { F.spaceDown = false; E.canvas.classList.remove('panning'); }
    });

    E.exportBtn.addEventListener('click', exportPng);
    window.addEventListener('resize', () => { if (F.open) layout(); });
  }

  /* ------------------------------------------------------------ 数据载入 */
  function authHeaders() {
    return (window.LWAuth && window.LWAuth.headers) ? window.LWAuth.headers() : {};
  }

  async function open(jobId, type) {
    buildUI();
    F.jobId = jobId;
    F.type = type === 'risk' ? 'risk' : 'wind';
    F.open = true;
    F.el.root.classList.add('open');
    F.el.type.querySelectorAll('button').forEach((b) => {
      b.classList.toggle('on', b.dataset.type === F.type);
    });
    F.el.loading.classList.remove('hidden');
    F.el.loadingText.textContent = '载入栅格…';
    layout();
    try {
      if (!F.meta || F.meta.__job !== jobId) await loadGrid(jobId);
      // 每个图种独立：先清空两边的快照，再按当前图种初始化
      F.pool = { wind: null, risk: null };
      F.components = [];
      applyType(F.type);
      resetLevels();
      syncFigUI();
      F.el.loading.classList.add('hidden');
      paintRaster();
      render();
    } catch (e) {
      F.el.loadingText.textContent = '载入失败：' + e.message;
      console.error('[figure]', e);
    }
  }

  async function loadGrid(jobId) {
    const base = '/api/results/' + encodeURIComponent(jobId);
    const mr = await fetch(base + '/gridmeta', { headers: authHeaders() });
    if (!mr.ok) throw new Error('gridmeta ' + mr.status);
    const meta = await mr.json();

    F.el.loadingText.textContent = '载入栅格数据（' +
      (meta.width * meta.height * 4 / 1048576).toFixed(1) + ' MB）…';
    const gr = await fetch(base + '/grid', { headers: authHeaders() });
    if (!gr.ok) throw new Error('grid ' + gr.status);
    const buf = await gr.arrayBuffer();

    // 顺带取风况（只用于文件名与图注，失败不影响出图）
    try {
      const jr = await fetch('/api/jobs/' + encodeURIComponent(jobId), { headers: authHeaders() });
      if (jr.ok) {
        const j = await jr.json();
        F.wind = { dir: j.wind_direction, speed: j.wind_speed };
      }
    } catch (e) { /* ignore */ }

    F.meta = meta; meta.__job = jobId;
    F.nx = meta.width; F.ny = meta.height;
    F.values = new Float32Array(buf);
    if (F.values.length !== F.nx * F.ny) {
      console.warn('[figure] 栅格尺寸与 meta 不符', F.values.length, F.nx * F.ny);
    }
    F.sub = meta;
    F.crop = computeCrop();
  }

  /** 扫一遍找非 NaN 的外接框（掩膜后外圈全空，不裁会让图面缩在页面中间）。 */
  function computeCrop() {
    const v = F.values, nx = F.nx, ny = F.ny;
    if (!v || !nx) return null;
    let r0 = -1, r1 = -1, c0 = nx, c1 = -1;
    for (let r = 0; r < ny; r++) {
      const base = r * nx;
      let hit = false;
      for (let c = 0; c < nx; c++) {
        if (v[base + c] > 0) {
          hit = true;
          if (c < c0) c0 = c;
          if (c > c1) c1 = c;
        }
      }
      if (hit) { if (r0 < 0) r0 = r; r1 = r; }
    }
    if (r0 < 0) return null;
    return { r0, r1, c0, c1, w: c1 - c0 + 1, h: r1 - r0 + 1 };
  }

  /* ------------------------------------------------------------ 等级模型 */
  function dataMax() {
    const st = (F.meta && F.meta.stats) || {};
    let m = Number(st.hws_max);
    if (!isFinite(m) || m <= 0) {
      // 兜底：抽样求最大
      let mx = 0;
      const v = F.values || [];
      for (let i = 0; i < v.length; i += 97) if (v[i] > mx) mx = v[i];
      m = mx;
    }
    return Math.max(0.5, m);
  }

  /** 数据分位数（抽样，够用且快）：p ∈ (0,1] */
  function quantile(p) {
    const v = F.values;
    if (!v || !v.length) return 1;
    const step = Math.max(1, Math.floor(v.length / 20000));
    const buf = [];
    for (let i = 0; i < v.length; i += step) {
      const x = v[i];
      if (x > 0) buf.push(x);
    }
    if (!buf.length) return 1;
    buf.sort((a, b) => a - b);
    return buf[Math.min(buf.length - 1, Math.floor(buf.length * p))];
  }

  /** 自动上限：按 99% 分位取，避免"一个孤立极值把整张图压成单色"
   *  （实测某任务 max 14.8 但 99% 的格子都在 4.7 → 按 max 分级整张图只有一种颜色）。 */
  function autoTop() {
    const q = quantile(0.99);
    const m = Math.max(q, 1);
    return Math.ceil(m * 1.1 * 2) / 2;      // 向上取到 0.5 的整数倍
  }

  /** 等面积（分位数）分级：每级占比相同，能把结构压出来。
   *  实测某任务 99% 的格子都 ≈4.7 m/s，等间距分级会糊成一片纯色。 */
  function quantileBounds(n) {
    const bs = [0];
    for (let i = 1; i < n; i++) {
      let b = quantile(i / n);
      b = Math.max(bs[bs.length - 1] + 0.1, Math.round(b * 10) / 10);
      bs.push(b);
    }
    return bs;
  }

  function boundsToLevels(bs, colors) {
    return bs.map((lo, i) => ({
      lo, hi: i === bs.length - 1 ? Infinity : bs[i + 1], color: colors[i],
    }));
  }

  /* ---------------- 图种隔离：风速图 / 风险区域图 各自一份状态 ----------------
   * 2026-11-06 用户反馈：在风速图加图例，切到风险图也有 —— 两图共用了 F.components。
   * 现在按图种存快照，切换时互换。
   * 2026-11-06 追加：**纸张/方向/DPI 也各存一份** —— 两图等于两份独立文档，
   * 只是共用同一个工作台外壳与同一份栅格数据。
   */
  const FIG_KEYS = ['components', 'levels', 'palette', 'nodataColor',
    'nodataTransparent', 'showBuildings', 'showTrees', 'treeR', 'view', 'paper', 'orient', 'dpi'];

  function cloneFigVal(k, v) {
    if (k === 'components') return v.map((c) => JSON.parse(JSON.stringify(c)));
    if (k === 'levels') return v.map((x) => ({ ...x }));
    if (k === 'view') return { ...v };
    return v;
  }

  function snapshotType(t) {
    const snap = {};
    for (const k of FIG_KEYS) snap[k] = cloneFigVal(k, F[k]);
    F.pool[t] = snap;
  }

  /** 切到某个图种：有快照就恢复，没有就给一份干净默认 */
  function applyType(t) {
    const snap = F.pool[t];
    if (snap) {
      for (const k of FIG_KEYS) F[k] = cloneFigVal(k, snap[k]);
    } else {
      F.components = [];
      F.levels = [];
      F.palette = 'bluered';
      F.nodataColor = '#ffffff';
      F.nodataTransparent = true;
      F.showBuildings = false;
      F.showTrees = false;
      F.treeR = 0.9;
      F.view = { k: 1, dx: 0, dy: 0 };
      F.paper = 'A4';
      F.orient = 'portrait';
      F.dpi = 300;
    }
    F.sel = null;
    F.drag = null;
    F.editing = null;
    // 计算结果始终垫底存在
    if (!F.components.some((c) => c.type === 'map')) {
      F.components.unshift(defaults('map'));
    }
    const mapComp = F.components.find((c) => c.type === 'map');
    if (mapComp && !snap) fitMapComp(mapComp);
    // 纸张控件与画布跟着图种走
    if (F.el.paper) F.el.paper.value = F.paper;
    if (F.el.orient) F.el.orient.value = F.orient;
    if (F.el.dpi) F.el.dpi.value = String(F.dpi);
    syncFigUI();
    layout();            // 重算 F.scale（纸张可能不同）并把视图回到整页居中
    updateEstimate();    // DPI 变了，尺寸/体积预估要刷
  }

  /** 把当前图种的状态同步到左侧控件（配色高亮、无数据、建筑勾选、等级表） */
  function syncFigUI() {
    const E = F.el;
    if (!E.palettes) return;
    E.palettes.querySelectorAll('button[data-pal]').forEach((b) => {
      b.classList.toggle('on', b.dataset.pal === F.palette);
    });
    if (E.nodata) E.nodata.value = F.nodataColor;
    if (E.nodataTrans) E.nodataTrans.checked = F.nodataTransparent;
    if (E.bldChk) E.bldChk.checked = !!F.showBuildings;
    if (E.treeChk) E.treeChk.checked = !!F.showTrees;
    if (E.treeSize) E.treeSize.value = String(F.treeR);
    // 等级控件外观跟图种走（快照恢复后也要一致）
    if (E.count) {
      E.count.value = F.levels.length || (F.type === 'risk' ? 3 : 6);
      E.count.disabled = F.type === 'risk';
    }
    if (E.lvTitle) {
      E.lvTitle.textContent = F.type === 'risk'
        ? '风险等级设置（固定三级，阵风 m/s）' : '风速等级设置';
    }
    syncLevelsUI();
  }

  function resetLevels() {
    if (F.type === 'risk') {
      // 风险：固定 3 级，区间可改（阵风口径，默认 0-8 / 8-13 / >=13）
      F.levels = [
        { lo: 0, hi: 8, color: '#2c7bb6' },
        { lo: 8, hi: 13, color: '#ffffbf' },
        { lo: 13, hi: Infinity, color: '#d7191c' },
      ];
      F.el.count.value = 3;
      F.el.count.disabled = true;
      F.el.lvTitle.textContent = '风险等级设置（固定三级，阵风 m/s）';
    } else {
      const n = 6;
      F.levels = boundsToLevels(quantileBounds(n), paletteColors(F.palette, n));
      F.el.count.value = n;
      F.el.count.disabled = false;
      F.el.lvTitle.textContent = '风速等级设置';
    }
  }

  function resizeLevels(n, mode) {
    const cols = paletteColors(F.palette, n);
    if (mode === 'equal') {
      // 等间距：0 → 99% 分位
      const top = autoTop();
      const bs = [];
      for (let i = 0; i < n; i++) bs.push(Math.round(top * i / n * 10) / 10);
      F.levels = boundsToLevels(bs, cols);
    } else {
      F.levels = boundsToLevels(quantileBounds(n), cols);
    }
    syncLevelsUI(); paintRaster(); render();
  }

  function syncLevelsUI() {
    const box = F.el.levels;
    box.innerHTML = '';
    F.levels.forEach((lv, i) => {
      const row = document.createElement('div');
      row.className = 'fg-lv';
      row.innerHTML = `
        <span class="idx">${i + 1}</span>
        <span class="fg-lo">${fmtNum(lv.lo)}</span>
        <input type="color" value="${lv.color}" data-i="${i}">
        <input type="number" step="0.1" value="${isFinite(lv.hi) ? lv.hi : ''}"
               placeholder="∞" data-i="${i}" ${F.type === 'risk' && i === F.levels.length - 1 ? 'disabled' : ''}>
        <button class="del" data-i="${i}" title="删除该级">×</button>`;
      box.appendChild(row);
    });

    box.querySelectorAll('input[type="color"]').forEach((el) => {
      el.addEventListener('input', () => {
        F.levels[+el.dataset.i].color = el.value;
        paintRaster(); render();
      });
    });
    box.querySelectorAll('input[type="number"]').forEach((el) => {
      el.addEventListener('change', () => {
        const i = +el.dataset.i;
        let v = parseFloat(el.value);
        if (!isFinite(v)) return;
        const prev = F.levels[i].lo + 0.1;
        v = Math.max(prev, v);
        F.levels[i].hi = v;
        if (F.levels[i + 1]) F.levels[i + 1].lo = v;
        syncLevelsUI(); paintRaster(); render();
      });
    });
    box.querySelectorAll('button.del').forEach((el) => {
      el.addEventListener('click', () => {
        if (F.type === 'risk') return;
        if (F.levels.length <= 2) return;
        const i = +el.dataset.i;
        F.levels.splice(i, 1);
        // 重连区间，保持连续
        for (let k = 0; k < F.levels.length; k++) {
          F.levels[k].lo = k === 0 ? F.levels[0].lo : F.levels[k - 1].hi;
        }
        F.levels[0].lo = 0;
        F.el.count.value = F.levels.length;
        syncLevelsUI(); paintRaster(); render();
      });
    });
  }

  /* ------------------------------------------------------------ 栅格上色 */
  function paintRaster() {
    if (!F.values || !F.nx) return;
    const n = F.nx * F.ny;
    const lv = F.levels;
    const N = lv.length;

    // 风险图的判定值是**阵风**（站点口径 HWS × gust_factor）；风速图用原始 HWS
    const mul = F.type === 'risk'
      ? (F.meta && F.meta.gust_factor ? F.meta.gust_factor : 1.5) : 1;

    // 色表：0 = 无数据，1..N = 各级
    const palette = new Uint32Array(N + 1);
    const nd = F.nodataTransparent ? null : hexToRgb(F.nodataColor);
    palette[0] = nd
      ? (255 << 24) | (nd[2] << 16) | (nd[1] << 8) | nd[0]
      : 0;
    for (let i = 0; i < N; i++) {
      const c = hexToRgb(lv[i].color);
      palette[i + 1] = (255 << 24) | (c[2] << 16) | (c[1] << 8) | c[0];
    }

    // 查表：0.02 m/s 一格，最多到 64 m/s
    const STEP = 0.02, LIM = 64;
    const LUTN = Math.ceil(LIM / STEP) + 2;
    const lut = new Uint8Array(LUTN);
    for (let i = 0; i < N; i++) {
      const a = Math.max(0, Math.floor(lv[i].lo / STEP));
      const b = isFinite(lv[i].hi) ? Math.floor(lv[i].hi / STEP) : LUTN - 1;
      for (let k = a; k < Math.min(b, LUTN); k++) lut[k] = i + 1;
    }
    for (let k = Math.floor(LIM / STEP); k < LUTN; k++) lut[k] = N;  // 超上限归最后一级

    const crop = F.crop || { r0: 0, c0: 0, w: F.nx, h: F.ny };
    const cv = F.raster || (F.raster = document.createElement('canvas'));
    cv.width = crop.w; cv.height = crop.h;
    const cx = cv.getContext('2d');
    const img = cx.createImageData(crop.w, crop.h);
    const out = new Uint32Array(img.data.buffer);
    const v = F.values;
    const nx = F.nx;

    for (let r = 0; r < crop.h; r++) {
      const srow = (crop.r0 + r) * nx + crop.c0;
      const drow = r * crop.w;
      for (let c = 0; c < crop.w; c++) {
        const x = v[srow + c] * mul;
        const i = drow + c;
        if (!(x > 0)) { out[i] = palette[0]; continue; }   // NaN 或 0（建筑内/未解算）
        let k = (x / STEP) | 0;
        if (k >= LUTN) k = LUTN - 1;
        out[i] = palette[lut[k]];
      }
    }
    cx.putImageData(img, 0, 0);
    updateBadge();
    updateEstimate();
  }

  /* ------------------------------------------------------------ 预览绘制 */
  function layout() {
    if (!F.el.stage) return;
    const [pw, ph] = pageSize();
    const box = F.el.stage.getBoundingClientRect();
    const pad = 48;
    // F.scale = 纸张→屏幕的基准倍率（适应窗口）；F.view.k 是用户的额外缩放
    F.scale = Math.max(0.2, Math.min((box.width - pad) / pw, (box.height - pad) / ph));
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const cv = F.el.canvas;
    cv.style.width = Math.max(120, box.width) + 'px';
    cv.style.height = Math.max(120, box.height) + 'px';
    cv.width = Math.round(Math.max(120, box.width) * dpr);
    cv.height = Math.round(Math.max(120, box.height) * dpr);
    // 初次/换纸：视图回到"整页居中"
    F.view.k = 1;
    F.view.dx = (box.width - pw * F.scale) / 2;
    F.view.dy = (box.height - ph * F.scale) / 2;
    F.el.paperInfo.textContent = `${pw} × ${ph} mm`;
    updateEstimate();
    render();
  }

  /** 纸张毫米 → 画布 CSS 像素（含视图变换） */
  function pageToPx(mm) { return mm * F.scale * F.view.k + 0; }

  /** 视图缩放（以画布内某点为中心） */
  function zoomAt(cx, cy, factor) {
    const k0 = F.view.k;
    const k1 = Math.max(0.2, Math.min(40, k0 * factor));
    if (Math.abs(k1 - k0) < 1e-6) return;
    const v = F.view;
    // 让 (cx, cy) 处的纸面点保持不动
    v.dx = cx - (cx - v.dx) * (k1 / k0);
    v.dy = cy - (cy - v.dy) * (k1 / k0);
    v.k = k1;
    render();
  }

  function fitView() {
    const box = F.el.stage.getBoundingClientRect();
    const [pw, ph] = pageSize();
    F.scale = Math.max(0.2, Math.min((box.width - 48) / pw, (box.height - 48) / ph));
    F.view.k = 1;
    F.view.dx = (box.width - pw * F.scale) / 2;
    F.view.dy = (box.height - ph * F.scale) / 2;
    render();
  }

  /** 把整页画到 ctx（mm 坐标系放大 s 倍） */
  function drawPage(ctx, s, opts) {
    const [pw, ph] = pageSize();
    if (!(opts && opts.transparentBg)) {
      // 纸张（白板）：投影 + 白底 + 细描边 + 版心虚线
      // 2026-11-05 用户反馈：缩放后纸的轮廓没了，不知道该把结果放哪儿。
      ctx.save();
      ctx.shadowColor = 'rgba(0, 0, 0, 0.55)';
      ctx.shadowBlur = 18 * s;
      ctx.shadowOffsetY = 6 * s;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, pw * s, ph * s);
      ctx.restore();

      ctx.save();
      ctx.strokeStyle = 'rgba(0,0,0,0.30)';
      ctx.lineWidth = Math.max(1, 0.25 * s);
      ctx.strokeRect(0.5, 0.5, pw * s - 1, ph * s - 1);
      // 版心（页边距）虚线：提示可用范围
      ctx.setLineDash([Math.max(3, 2 * s), Math.max(3, 2 * s)]);
      ctx.strokeStyle = 'rgba(0,0,0,0.18)';
      ctx.strokeRect(MARGIN_MM * s, MARGIN_MM * s,
        (pw - MARGIN_MM * 2) * s, (ph - MARGIN_MM * 2) * s);
      ctx.restore();
    }
    // 计算结果是 type='map' 的组件，跟其它组件一起画（可拖动/缩放）
    drawComponents(ctx, s);
  }

  /* ------------------------------------------------------------ 组件模型
   * 坐标系：纸张毫米。所有组件用 {x,y,w,h}（mm）存，换 DPI 只改缩放系数。
   * 支持：文本框 / 比例尺 / 指北针 / 图例；单击选中、拖动移动、8 手柄缩放、
   *       双击文本框进入编辑、Delete 删除。
   */
  const FONT = '"Noto Sans SC","Microsoft YaHei","PingFang SC",system-ui,sans-serif';

  function newId() { return 'c' + Math.random().toString(36).slice(2, 8); }

  function mapMetersPerMm() {
    const mr = F.mapRect || { w: 100 };
    const totalM = (F.nx * ((F.meta && F.meta.cell_size_m) || 10));
    return totalM / Math.max(1, mr.w);
  }

  /** 各类组件的默认版位（纸边距内，尽量不压住图面中心） */
  function defaults(type) {
    const [pw, ph] = pageSize();
    const M = MARGIN_MM;
    if (type === 'text') {
      return { id: newId(), type, x: M, y: M - 6, w: pw - M * 2, h: 12,
        text: '图名', size: 6, color: '#111111', bold: true,
        italic: false, align: 'center' };
    }
    if (type === 'map') {
      // 计算结果的初始版位：页边距内按栅格纵横比居中
      const crop = F.crop || { w: F.nx || 1, h: F.ny || 1 };
      const ar = crop.w / Math.max(1, crop.h);
      const mw = pw - M * 2, mh = ph - M * 2;
      let w = mw, h = mw / ar;
      if (h > mh) { h = mh; w = mh * ar; }
      return { id: newId(), type: 'map', x: (pw - w) / 2, y: (ph - h) / 2,
        w: Math.round(w * 10) / 10, h: Math.round(h * 10) / 10 };
    }
    if (type === 'scale') {
      return { id: newId(), type, x: M, y: ph - M - 12, w: 46, h: 11 };
    }
    if (type === 'north') {
      return { id: newId(), type, x: pw - M - 20, y: ph - M - 24, w: 18, h: 22 };
    }
    return { id: newId(), type, x: pw - M - 34, y: M + 6, w: 34, h: 44, showNodata: true };
  }

  /** 把计算结果铺满版心并居中 */
  function fitMapComp(c) {
    const [pw, ph] = pageSize();
    const ar = c.w / Math.max(0.001, c.h);
    const mw = pw - MARGIN_MM * 2, mh = ph - MARGIN_MM * 2;
    let w = mw, h = mw / ar;
    if (h > mh) { h = mh; w = mh * ar; }
    c.x = (pw - w) / 2; c.y = (ph - h) / 2; c.w = w; c.h = h;
  }

  /** 换纸张/方向后：用户没手动调整过就自动重新适配，否则保留用户摆位 */
  function autoFitMap() {
    const m = F.components.find((c) => c.type === 'map');
    if (!m || m.userMoved) { render(); return; }
    fitMapComp(m);
    render();
  }
  function addComponent(type) {
    if (type === 'map') return;                 // 计算结果只有一个，不重复添加
    const c = defaults(type);
    let guard = 0;
    while (F.components.some((o) => Math.abs(o.x - c.x) < 3 && Math.abs(o.y - c.y) < 3)
           && guard++ < 20) {
      c.y += 6;
    }
    F.components.push(c);
    F.sel = c.id;
    syncProps(); render();
  }

  function selComp() {
    return F.components.find((c) => c.id === F.sel) || null;
  }

  function removeSel() {
    const c = selComp();
    if (!c || c.type === 'map') return;   // 计算结果不允许删除（Delete 键也走这里）
    F.components = F.components.filter((x) => x !== c);
    F.sel = null; syncProps(); render();
  }

  function hitTest(mx, my) {
    for (let i = F.components.length - 1; i >= 0; i--) {
      const c = F.components[i];
      if (mx >= c.x && mx <= c.x + c.w && my >= c.y && my <= c.y + c.h) return c;
    }
    return null;
  }

  function handleAt(c, mx, my, tol) {
    const t = tol || 4;
    const pts = {
      nw: [c.x, c.y], n: [c.x + c.w / 2, c.y], ne: [c.x + c.w, c.y],
      e: [c.x + c.w, c.y + c.h / 2], se: [c.x + c.w, c.y + c.h],
      s: [c.x + c.w / 2, c.y + c.h], sw: [c.x, c.y + c.h],
      w: [c.x, c.y + c.h / 2],
    };
    for (const k of Object.keys(pts)) {
      if (Math.abs(mx - pts[k][0]) <= t && Math.abs(my - pts[k][1]) <= t) return k;
    }
    return null;
  }

  /* ------------------------------------------------------------ 组件绘制 */
  /* ---------------- 城市建筑模型（与计算结果严格对齐） ----------------
   * 对齐链路：建筑 WGS84 → (col,row) 仿射（由 gridmeta.ctrl 最小二乘拟合）
   * → 预渲染成 crop 尺寸画布 → drawImage 到 map 组件的矩形里。
   */
  function fitAffine(ctrl) {
    // ctrl = {n, lonlat:[[lon,lat],...]}，行优先（vj 外层、ui 内层）
    const n = ctrl.n, pts = ctrl.lonlat;
    const crop = F.crop || { c0: 0, r0: 0, w: F.nx, h: F.ny };
    const nx = F.nx, ny = F.ny;
    // (col,row) 用整幅栅格坐标（不是 crop 坐标）
    const A = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
    const bc = [0, 0, 0], br = [0, 0, 0];
    for (let vj = 0; vj < n; vj++) {
      for (let ui = 0; ui < n; ui++) {
        const p = pts[vj * n + ui];
        if (!p) continue;
        // ★ 2026-11-05 修正：ctrl 控制点覆盖栅格**外边界** [0, nx]/[0, ny]，
        //   不是 [0, nx-1]。按 nx-1 拟合会把整幅图压缩 1 格（平均偏左上半个格子，
        //   表现就是"建筑压到计算结果上、要往右下挪一点才对齐"）。
        const row = (vj / (n - 1)) * ny;
        const col = (ui / (n - 1)) * nx;
        const v = [1, p[0], p[1]];
        for (let i = 0; i < 3; i++) {
          for (let j = 0; j < 3; j++) A[i][j] += v[i] * v[j];
          bc[i] += v[i] * col;
          br[i] += v[i] * row;
        }
      }
    }
    const solve3 = (M, b) => {
      const m = M.map((r) => r.slice()), y = b.slice();
      for (let i = 0; i < 3; i++) {
        let piv = i;
        for (let k = i + 1; k < 3; k++) if (Math.abs(m[k][i]) > Math.abs(m[piv][i])) piv = k;
        if (Math.abs(m[piv][i]) < 1e-18) return [0, 0, 0];
        [m[i], m[piv]] = [m[piv], m[i]];
        [y[i], y[piv]] = [y[piv], y[i]];
        for (let k = i + 1; k < 3; k++) {
          const f = m[k][i] / m[i][i];
          for (let j = i; j < 3; j++) m[k][j] -= f * m[i][j];
          y[k] -= f * y[i];
        }
      }
      const x = [0, 0, 0];
      for (let i = 2; i >= 0; i--) {
        let acc = y[i];
        for (let j = i + 1; j < 3; j++) acc -= m[i][j] * x[j];
        x[i] = acc / m[i][i];
      }
      return x;
    };
    const kc = solve3(A, bc), kr = solve3(A, br);
    return {
      col: (lon, lat) => kc[0] + kc[1] * lon + kc[2] * lat,
      row: (lon, lat) => kr[0] + kr[1] * lon + kr[2] * lat,
    };
  }

  async function buildBuildingsLayer() {
    const _t0 = performance.now();
    const res = await fetch('/api/domain/buildings', { headers: authHeaders() });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const list = data.buildings || [];
    if (!list.length) throw new Error('建筑数据为空');
    if (!F.meta || !F.meta.ctrl) throw new Error('缺少 gridmeta.ctrl，无法对齐');
    const tf = fitAffine(F.meta.ctrl);
    const crop = F.crop || { r0: 0, c0: 0, w: F.nx, h: F.ny };

    // 一次性建成 Path2D（crop 像素坐标）；之后每帧只 fill/stroke 同一个路径
    const path = new Path2D();
    let drawn = 0;
    for (const b of list) {
      const ring = b.ring;
      if (!ring || ring.length < 3) continue;
      let started = false;
      for (let i = 0; i < ring.length; i++) {
        const x = tf.col(ring[i][0], ring[i][1]) - crop.c0;
        const y = tf.row(ring[i][0], ring[i][1]) - crop.r0;
        if (!isFinite(x) || !isFinite(y)) { started = false; continue; }
        if (!started) { path.moveTo(x, y); started = true; } else path.lineTo(x, y);
      }
      if (started) { path.closePath(); drawn++; }
    }
    F.bldRings = list;
    F.bldPath = path;
    F.bldBox = { w: crop.w, h: crop.h };

    console.info('[figure] 建筑矢量路径已生成：', drawn, '栋 →', crop.w + '×' + crop.h,
      '用时', Math.round(performance.now() - _t0), 'ms');
  }

  /** 倒伏树木点位（2026-11-18）：/static/trees_points.json 是 WGS84 的
   *  {count, points:[[lon,lat,日期,地址,…],…]}。和建筑层一样用 gridmeta.ctrl
   *  的最小二乘仿射投到 crop 像素坐标 —— 与风场、建筑同一套变换，保证 0 偏差。 */
  async function buildTreesLayer() {
    const res = await fetch('/static/trees_points.json');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const list = (data && data.points) || [];
    if (!list.length) throw new Error('树木点位为空');
    if (!F.meta || !F.meta.ctrl) throw new Error('缺少 gridmeta.ctrl，无法对齐');
    const tf = fitAffine(F.meta.ctrl);
    const crop = F.crop || { r0: 0, c0: 0, w: F.nx, h: F.ny };
    const pts = [];
    for (const p of list) {
      const x = tf.col(p[0], p[1]) - crop.c0;
      const y = tf.row(p[0], p[1]) - crop.r0;
      if (isFinite(x) && isFinite(y)) pts.push([x, y]);
    }
    F.treePts = pts;
    F.treeBox = { w: crop.w, h: crop.h };
    console.info('[figure] 树木点位已就绪：', pts.length, '个 /', list.length);
  }

  /** 计算结果（栅格）作为一个可拖动/缩放的组件 */
  function drawMap(ctx, c, s) {
    if (!F.raster) return;
    const crop = F.crop || { w: F.nx, h: F.ny };
    ctx.save();
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(F.raster, 0, 0, crop.w, crop.h,
      c.x * s, c.y * s, c.w * s, c.h * s);
    if (F.showBuildings && F.bldPath && F.bldBox) {
      // 矢量建筑叠在栅格上：crop 像素坐标整体缩放到组件矩形，任何 DPI 都清晰
      const k = (c.w * s) / F.bldBox.w;          // 纵横比保持不变（缩放时已约束）
      ctx.save();
      ctx.translate(c.x * s, c.y * s);
      ctx.scale(k, k);
      // 2026-11-05 用户要求：建筑只做纯色块，不要描边
      ctx.fillStyle = 'rgba(126, 134, 145, 0.88)';
      ctx.fill(F.bldPath);
      ctx.restore();
    }
    if (F.showTrees && F.treePts && F.treeBox) {
      // 树木点位：半径由右侧数值框给（mm），白描边 0.25 mm；
      // 都是物理尺寸，预览与导出同样大小，不随纸张/DPI 变
      const k = (c.w * s) / F.treeBox.w;
      const ox = c.x * s, oy = c.y * s;
      const wpx = c.w * s, hpx = c.h * s;
      const r = (F.treeR || 0.9) * s;
      ctx.save();
      ctx.beginPath();
      for (const p of F.treePts) {
        const x = ox + p[0] * k;
        const y = oy + p[1] * k;
        if (x < ox - r || x > ox + wpx + r || y < oy - r || y > oy + hpx + r) continue;
        ctx.moveTo(x + r, y);
        ctx.arc(x, y, r, 0, Math.PI * 2);
      }
      // 2026-11-18 用户指定：**黑框红内**（黑描边 + 红色填充）。
      // 描边随半径缩放（最细 0.25 mm、约半径的 22%），否则大点上的框会细成一根线
      const lw = Math.max(0.25, 0.22 * (F.treeR || 0.9));
      ctx.fillStyle = '#ee4b2b';
      ctx.fill();
      ctx.lineWidth = Math.max(0.4, lw * s);
      ctx.strokeStyle = '#000000';
      ctx.stroke();
      ctx.restore();
    }
    ctx.restore();
    F.mapRect = { x: c.x, y: c.y, w: c.w, h: c.h };
  }

  function drawComponents(ctx, s) {
    for (const c of F.components) {
      if (c.type === 'map') drawMap(ctx, c, s);
      else if (c.type === 'text') drawText(ctx, c, s);
      else if (c.type === 'scale') drawScale(ctx, c, s);
      else if (c.type === 'north') drawNorth(ctx, c, s);
      else if (c.type === 'legend') drawLegend(ctx, c, s);
    }
  }

  function fontSpec(c, s) {
    const px = Math.max(1, (c.size || 6) * s);
    return `${c.italic ? 'italic ' : ''}${c.bold ? '700 ' : '400 '}${px}px ${FONT}`;
  }

  /* ---- 富文本 run 模型 ----------------------------------------------------
   * 每个文本组件持有 runs:[{t, size(mm), color, bold, italic}]；
   * 没有 runs 的老数据回退到整框样式。绘制时逐个 run 换字体，按行对齐。
   */
  function rgbToHex(str) {
    const m = String(str).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
    if (!m) return str && str[0] === '#' ? str : '#111111';
    const h = (n) => parseInt(n, 10).toString(16).padStart(2, '0');
    return '#' + h(m[1]) + h(m[2]) + h(m[3]);
  }

  function runsOf(c) {
    if (Array.isArray(c.runs) && c.runs.length) return c.runs;
    return [{ t: String(c.text || ''), size: c.size || 6,
      color: c.color || '#111111', bold: !!c.bold, italic: !!c.italic }];
  }

  function runFont(run, box, s) {
    const size = run.size || box.size || 6;
    return `${(run.italic !== undefined ? run.italic : box.italic) ? 'italic ' : ''}` +
      `${(run.bold !== undefined ? run.bold : box.bold) ? '700 ' : '400 '}` +
      `${Math.max(1, size * s)}px ${FONT}`;
  }

  /** 把 runs 拆成若干"行"，每行是 {items:[{t,run,w}], h, w} */
  function layoutRuns(ctx, c, s) {
    const runs = runsOf(c);
    const lines = [{ items: [], w: 0, h: 0 }];
    const pushLine = () => lines.push({ items: [], w: 0, h: 0 });
    for (const run of runs) {
      const parts = String(run.t).split('\n');
      parts.forEach((part, i) => {
        if (i > 0) pushLine();
        if (!part) return;
        ctx.font = runFont(run, c, s);
        const w = ctx.measureText(part).width;
        const size = (run.size || c.size || 6);
        const ln = lines[lines.length - 1];
        ln.items.push({ t: part, run, w });
        ln.w += w;
        ln.h = Math.max(ln.h, size * 1.28 * s);
      });
    }
    return lines;
  }

  function drawText(ctx, c, s) {
    ctx.save();
    ctx.textBaseline = 'top';
    const lines = layoutRuns(ctx, c, s);
    let y = c.y * s;
    for (const ln of lines) {
      const lh = ln.h || (c.size || 6) * 1.28 * s;
      let x = c.align === 'center' ? c.x * s + (c.w * s - ln.w) / 2
        : (c.align === 'right' ? c.x * s + c.w * s - ln.w : c.x * s);
      for (const it of ln.items) {
        ctx.font = runFont(it.run, c, s);
        ctx.fillStyle = it.run.color || c.color || '#111111';
        ctx.fillText(it.t, x, y);
        x += it.w;
      }
      y += lh;
    }
    ctx.restore();
  }

  /** 比例尺：黑白相间两段，按图面比例自动选整长度 */
  function drawScale(ctx, c, s) {
    const mPerMm = mapMetersPerMm();
    const target = c.w * mPerMm;
    const pow = Math.pow(10, Math.floor(Math.log10(Math.max(1, target))));
    const nice = [1, 2, 5, 10].map((k) => k * pow).find((v) => v >= target * 0.62) || pow * 10;
    const barMm = nice / mPerMm;
    const x = c.x, y = c.y + c.h * 0.42, hMm = Math.max(1.2, c.h * 0.18);
    const half = barMm / 2;
    ctx.save();
    ctx.fillStyle = '#111';
    ctx.fillRect(x * s, y * s, half * s, hMm * s);
    ctx.strokeStyle = '#111'; ctx.lineWidth = Math.max(1, 0.25 * s);
    ctx.strokeRect(x * s, y * s, barMm * s, hMm * s);
    const fs = Math.max(6, Math.min(c.h * 0.42, 4.2)) * s;
    ctx.font = `400 ${fs}px ${FONT}`;
    ctx.fillStyle = '#111'; ctx.textBaseline = 'top';
    ctx.textAlign = 'left'; ctx.fillText('0', x * s, (y + hMm + 0.8) * s);
    ctx.textAlign = 'center';
    ctx.fillText(String(nice / 2), (x + half) * s, (y + hMm + 0.8) * s);
    // 末端文字放到条尾右侧，避免和中间刻度挤在一起（实测原来"2500 5000 m"粘连）
    ctx.textAlign = 'left';
    ctx.fillText(nice + ' m', (x + barMm + 1.4) * s, (y + hMm + 0.8) * s);
    ctx.restore();
  }

  /** 指北针：圆圈 + 箭头 + N */
  function drawNorth(ctx, c, s) {
    const cx = (c.x + c.w / 2) * s, cy = (c.y + c.h * 0.44) * s;
    const r = Math.min(c.w, c.h * 0.8) / 2 * s;
    ctx.save();
    ctx.strokeStyle = '#111'; ctx.lineWidth = Math.max(1, 0.3 * s);
    ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(cx, cy - r * 0.92);
    ctx.lineTo(cx - r * 0.34, cy + r * 0.30);
    ctx.lineTo(cx, cy + r * 0.10);
    ctx.lineTo(cx + r * 0.34, cy + r * 0.30);
    ctx.closePath();
    ctx.fillStyle = '#111'; ctx.fill();
    const fs = Math.max(6, r * 0.46);
    ctx.font = `700 ${fs}px ${FONT}`;
    ctx.fillStyle = '#111'; ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    ctx.fillText('N', cx, cy + r * 1.02);
    ctx.restore();
  }

  /** 图例：阶梯色条 + 每段区间文字，随等级自动重建 */
  function drawLegend(ctx, c, s) {
    const lv = F.levels || [];
    const n = lv.length + (c.showNodata ? 1 : 0);
    if (!n) return;
    const fontMm = Math.max(1.8, Math.min(c.h / (n * 2.1), c.w / 9));
    const rowH = (c.h - fontMm * 1.9) / n;
    const barW = Math.min(c.w * 0.34, fontMm * 2.2);
    const x0 = c.x * s, y0 = (c.y + fontMm * 1.9) * s;
    ctx.save();
    ctx.textBaseline = 'middle';
    ctx.font = `700 ${fontMm * 1.05 * s}px ${FONT}`;
    ctx.fillStyle = '#111'; ctx.textAlign = 'left';
    ctx.fillText(F.type === 'risk' ? '阵风风速 (m/s)' : '风速 (m/s)', x0, c.y * s + fontMm * 0.62 * s);

    ctx.font = `400 ${fontMm * s}px ${FONT}`;
    for (let i = 0; i < n; i++) {
      const yy = y0 + i * rowH * s;
      const isNd = i === lv.length;
      let color = '#dddddd', label = '无数据';
      if (!isNd) {
        color = lv[i].color;
        label = isFinite(lv[i].hi)
          ? `${fmtNum(lv[i].lo)}–${fmtNum(lv[i].hi)}`
          : `≥ ${fmtNum(lv[i].lo)}`;
      } else if (!F.nodataTransparent) {
        color = F.nodataColor;
      }
      ctx.fillStyle = color;
      ctx.fillRect(x0, yy, barW * s, rowH * s);
      ctx.strokeStyle = 'rgba(0,0,0,.35)'; ctx.lineWidth = Math.max(1, 0.15 * s);
      ctx.strokeRect(x0, yy, barW * s, rowH * s);
      ctx.fillStyle = '#111'; ctx.textAlign = 'left';
      ctx.fillText(label, x0 + (barW + fontMm * 0.45) * s, yy + rowH * 0.5 * s);
    }
    ctx.restore();
  }

  /* ---- 选中框与手柄（只在预览里画，不进导出） ---- */
  function drawSelection(ctx, s) {
    const c = selComp();
    if (!c) return;
    ctx.save();
    ctx.strokeStyle = '#2f9bff'; ctx.lineWidth = 1.5;
    ctx.setLineDash([5, 4]);
    ctx.strokeRect(c.x * s, c.y * s, c.w * s, c.h * s);
    ctx.setLineDash([]);
    const pts = [
      [c.x, c.y], [c.x + c.w / 2, c.y], [c.x + c.w, c.y],
      [c.x + c.w, c.y + c.h / 2], [c.x + c.w, c.y + c.h],
      [c.x + c.w / 2, c.y + c.h], [c.x, c.y + c.h], [c.x, c.y + c.h / 2],
    ];
    ctx.fillStyle = '#fff'; ctx.strokeStyle = '#2f9bff'; ctx.lineWidth = 1.4;
    const hs = 4.2;
    for (const [px, py] of pts) {
      ctx.beginPath();
      ctx.rect(px * s - hs, py * s - hs, hs * 2, hs * 2);
      ctx.fill(); ctx.stroke();
    }
    ctx.restore();
  }

  function render() {
    const cv = F.el.canvas;
    if (!cv || !cv.width) return;
    const ctx = cv.getContext('2d');
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, cv.width, cv.height);
    // 视图变换：先按 F.scale 画纸面，再整体缩放平移
    const v = F.view;
    ctx.setTransform(dpr * v.k, 0, 0, dpr * v.k, dpr * v.dx, dpr * v.dy);
    drawPage(ctx, F.scale);
    drawSelection(ctx, F.scale);
    F.el.zoomInfo.textContent = Math.round(v.k * 100) + '%';
    if (F.editing) {
      const c = F.components.find((x) => x.id === F.editing);
      if (c) positionFmtBar(c);
    }
  }

  function updateBadge() {
    const [pw, ph] = pageSize();
    const nCell = F.nx * F.ny;
    F.el.badge.textContent =
      `${PAPER_NAME[F.paper]} ${F.orient === 'portrait' ? '竖向' : '横向'} · ` +
      `栅格 ${F.nx}×${F.ny}（${(nCell / 1e6).toFixed(2)} M 格` +
      (F.crop ? `，有效区 ${F.crop.w}×${F.crop.h}` : '') + `）· ` +
      `格宽 ${(F.meta && F.meta.cell_size_m) || '?'} m`;
  }

  function updateEstimate() {
    const [pw, ph] = pageSize();
    const w = Math.round(mm2px(pw, F.dpi)), h = Math.round(mm2px(ph, F.dpi));
    const px = w * h;
    // PNG 经验系数：约 0.28 B/px（大面积纯色压缩率高，纹理多则偏高）
    const bytes = Math.round(px * F.bytesPerPx);
    F.el.px.textContent = `${w} × ${h} px`;
    // 2026-11-09：用户要求只写文件大小，不要括号里的解释
    F.el.est.textContent = `预计 PNG 约 ${fmtBytes(bytes)}`;
  }

  /* ------------------------------------------------------------ 组件交互 */
  function mmPoint(ev) {
    const r = F.el.canvas.getBoundingClientRect();
    const v = F.view;
    return {
      x: ((ev.clientX - r.left) - v.dx) / (F.scale * v.k),
      y: ((ev.clientY - r.top) - v.dy) / (F.scale * v.k),
    };
  }

  function snapMove(c, nx, ny) {
    const [pw, ph] = pageSize();
    const SNAP = 1.6;                       // mm
    // 页面中心 / 左右上下边距吸附
    if (Math.abs((nx + c.w / 2) - pw / 2) < SNAP) nx = pw / 2 - c.w / 2;
    if (Math.abs((ny + c.h / 2) - ph / 2) < SNAP) ny = ph / 2 - c.h / 2;
    if (Math.abs(nx - MARGIN_MM) < SNAP) nx = MARGIN_MM;
    if (Math.abs(nx + c.w - (pw - MARGIN_MM)) < SNAP) nx = pw - MARGIN_MM - c.w;
    if (Math.abs(ny - MARGIN_MM) < SNAP) ny = MARGIN_MM;
    if (Math.abs(ny + c.h - (ph - MARGIN_MM)) < SNAP) ny = ph - MARGIN_MM - c.h;
    return [nx, ny];
  }

  function onDown(ev) {
    if (F.editing) commitEditor();
    // 平移：中键 / 空格 + 左键
    if (ev.button === 1 || F.spaceDown) {
      F.pan = { x0: ev.clientX, y0: ev.clientY, dx0: F.view.dx, dy0: F.view.dy };
      F.el.canvas.setPointerCapture(ev.pointerId);
      F.el.canvas.classList.add('panning');
      ev.preventDefault();
      return;
    }
    const p = mmPoint(ev);
    const cur = selComp();
    const h = cur ? handleAt(cur, p.x, p.y, 5) : null;
    if (cur && h) {
      F.drag = { mode: 'resize', h, c: cur, start: p, orig: { x: cur.x, y: cur.y, w: cur.w, h: cur.h } };
    } else {
      const t = hitTest(p.x, p.y);
      if (t) {
        F.sel = t.id;
        F.drag = { mode: 'move', c: t, start: p, orig: { x: t.x, y: t.y } };
      } else {
        F.sel = null;
        F.drag = null;
      }
      syncProps(); render();
    }
    F.el.canvas.setPointerCapture(ev.pointerId);
    ev.preventDefault();
  }

  function onMove(ev) {
    if (F.pan) {
      F.view.dx = F.pan.dx0 + (ev.clientX - F.pan.x0);
      F.view.dy = F.pan.dy0 + (ev.clientY - F.pan.y0);
      render();
      return;
    }
    const d = F.drag;
    if (!d) {
      // 悬停在手柄上时给个提示光标
      const p = mmPoint(ev);
      const cur = selComp();
      const h = cur ? handleAt(cur, p.x, p.y, 5) : null;
      F.el.canvas.style.cursor = h ? (h === 'n' || h === 's' ? 'ns-resize'
        : (h === 'e' || h === 'w' ? 'ew-resize' : 'nwse-resize'))
        : (hitTest(p.x, p.y) ? 'move' : 'default');
      return;
    }
    const p = mmPoint(ev);
    const dx = p.x - d.start.x, dy = p.y - d.start.y;
    const c = d.c, o = d.orig;
    if (c.type === 'map') c.userMoved = true;
    if (d.mode === 'move') {
      const [nx, ny] = snapMove(c, o.x + dx, o.y + dy);
      c.x = Math.round(nx * 10) / 10;
      c.y = Math.round(ny * 10) / 10;
    } else if (d.c.type === 'map') {
      // 计算结果：保持纵横比，锚定对角
      const ar = o.w / Math.max(0.001, o.h);
      const MIN = 20;
      let w = o.w, hh = o.h;
      if (d.h.includes('e')) w = o.w + dx;
      if (d.h.includes('w')) w = o.w - dx;
      if (d.h.includes('s')) hh = o.h + dy;
      if (d.h.includes('n')) hh = o.h - dy;
      // 以"变化更大"的那一维为准
      if (Math.abs(dx) >= Math.abs(dy) && (d.h.includes('e') || d.h.includes('w'))) {
        hh = w / ar;
      } else if (d.h.includes('n') || d.h.includes('s')) {
        w = hh * ar;
      }
      w = Math.max(MIN, w); hh = Math.max(MIN, hh);
      let x = o.x, y = o.y;
      if (d.h.includes('w')) x = o.x + o.w - w;
      if (d.h.includes('n')) y = o.y + o.h - hh;
      c.x = Math.round(x * 10) / 10; c.y = Math.round(y * 10) / 10;
      c.w = Math.round(w * 10) / 10; c.h = Math.round(hh * 10) / 10;
    } else {
      const MIN = 6;
      let x = o.x, y = o.y, w = o.w, hh = o.h;
      if (d.h.includes('w')) { x = o.x + dx; w = o.w - dx; }
      if (d.h.includes('e')) { w = o.w + dx; }
      if (d.h.includes('n')) { y = o.y + dy; hh = o.h - dy; }
      if (d.h.includes('s')) { hh = o.h + dy; }
      if (w < MIN) { if (d.h.includes('w')) x = o.x + o.w - MIN; w = MIN; }
      if (hh < MIN) { if (d.h.includes('n')) y = o.y + o.h - MIN; hh = MIN; }
      c.x = Math.round(x * 10) / 10; c.y = Math.round(y * 10) / 10;
      c.w = Math.round(w * 10) / 10; c.h = Math.round(hh * 10) / 10;
    }
    render();
  }

  function onUp(ev) {
    if (F.pan) { F.pan = null; F.el.canvas.classList.remove('panning'); }
    if (F.drag) { F.drag = null; syncProps(); }
    try { F.el.canvas.releasePointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
  }

  function onDbl(ev) {
    const p = mmPoint(ev);
    const t = hitTest(p.x, p.y);
    if (t && t.type === 'text') openEditor(t);
  }

  /* ---- 文本框就地编辑 ---- */
  /* ---- 浮动字体工具条：贴着文本框显示（像 Word 的浮动工具栏） ---- */
  function showFmtBar(c) {
    const E = F.el;
    E.fmtSize.value = String(c.size || 6);
    E.fmtColor.value = c.color || '#111111';
    E.fmtbar.classList.remove('hidden');
    markFmtButtons();
    positionFmtBar(c);
  }

  function hideFmtBar() {
    if (F.el.fmtbar) F.el.fmtbar.classList.add('hidden');
  }

  function markFmtButtons() {
    const c = F.components.find((x) => x.id === F.editing);
    if (!c) return;
    F.el.fmtBold.classList.toggle('on', !!c.bold);
    F.el.fmtItalic.classList.toggle('on', !!c.italic);
    F.el.fmtbar.querySelectorAll('button[data-a]').forEach((b) => {
      b.classList.toggle('on', (c.align || 'left') === b.dataset.a);
    });
  }

  /** 把工具条放在文本框正上方；放不下就放下面；再夹到预览区里 */
  function positionFmtBar(c) {
    const E = F.el;
    if (!E.fmtbar || E.fmtbar.classList.contains('hidden')) return;
    const cr = E.canvas.getBoundingClientRect();
    const sr = E.stage.getBoundingClientRect();
    const k = F.scale * F.view.k;
    const boxX = cr.left - sr.left + F.view.dx + c.x * k;
    const boxY = cr.top - sr.top + F.view.dy + c.y * k;
    const boxW = c.w * k;
    E.fmtbar.style.visibility = 'hidden';
    E.fmtbar.style.left = '0px';
    E.fmtbar.style.top = '0px';
    const bw = E.fmtbar.offsetWidth || 320;
    const bh = E.fmtbar.offsetHeight || 34;
    let x = boxX + boxW / 2 - bw / 2;
    let y = boxY - bh - 8;
    if (y < 6) y = boxY + c.h * k + 8;            // 上面放不下 → 放到下面
    x = Math.max(6, Math.min(sr.width - bw - 6, x));
    y = Math.max(6, Math.min(sr.height - bh - 6, y));
    E.fmtbar.style.left = Math.round(x) + 'px';
    E.fmtbar.style.top = Math.round(y) + 'px';
    E.fmtbar.style.visibility = 'visible';
  }

  function openEditor(c) {
    const E = F.el;
    const cr = E.canvas.getBoundingClientRect();
    const sr = E.stage.getBoundingClientRect();
    const ed = E.editor;
    const k = F.scale * F.view.k;
    ed.style.left = (cr.left - sr.left + F.view.dx + c.x * k) + 'px';
    ed.style.top = (cr.top - sr.top + F.view.dy + c.y * k) + 'px';
    ed.style.width = Math.max(70, c.w * k) + 'px';
    ed.style.height = Math.max(22, c.h * k) + 'px';
    ed.style.font = `${c.italic ? 'italic ' : ''}${c.bold ? 700 : 400} ${(c.size || 6) * k}px ${FONT}`;
    ed.style.textAlign = c.align || 'left';
    ed.style.color = c.color || '#111';
    // 用 run 重建 DOM（每段一个 span，样式内联，便于编辑与回解析）
    ed.innerHTML = '';
    for (const r of runsOf(c)) {
      const parts = String(r.t).split('\n');
      parts.forEach((part, i) => {
        if (i > 0) ed.appendChild(document.createElement('br'));
        if (!part) return;
        const sp = document.createElement('span');
        sp.textContent = part;
        if (r.size) sp.style.fontSize = (r.size * F.scale) + 'px';
        if (r.color) sp.style.color = r.color;
        if (r.bold !== undefined) sp.style.fontWeight = r.bold ? '700' : '400';
        if (r.italic !== undefined) sp.style.fontStyle = r.italic ? 'italic' : 'normal';
        ed.appendChild(sp);
      });
    }
    ed.classList.add('on');
    F.editing = c.id;
    showFmtBar(c);
    ed.focus();
    const rng = document.createRange();
    rng.selectNodeContents(ed);
    const sel = window.getSelection();
    sel.removeAllRanges(); sel.addRange(rng);
  }

  /** DOM → runs：用 computedStyle 逐文本节点解析，能正确处理嵌套 span */
  function collectRuns(root, scale) {
    const out = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType === 3) {
          const t = child.nodeValue.replace(/\u00a0/g, ' ');
          if (!t) continue;
          const pel = child.parentElement || root;
          const cs = getComputedStyle(pel);
          const last = out[out.length - 1];
          const run = {
            size: Math.round((parseFloat(cs.fontSize) || 16) / scale * 100) / 100,
            color: rgbToHex(cs.color),
            bold: parseInt(cs.fontWeight, 10) >= 600,
            italic: cs.fontStyle === 'italic',
          };
          if (last && !last.__nl && last.size === run.size && last.color === run.color
              && last.bold === run.bold && last.italic === run.italic) {
            last.t += t;
          } else {
            out.push(Object.assign({ t }, run));
          }
        } else if (child.nodeName === 'BR') {
          out.push({ t: '\n', __nl: true });
        } else if (child.nodeType === 1) {
          if (child.nodeName === 'DIV' && out.length && out[out.length - 1].t.slice(-1) !== '\n') {
            out.push({ t: '\n', __nl: true });
          }
          walk(child);
        }
      }
    };
    walk(root);
    // 合并相邻换行、去掉首尾换行
    const merged = [];
    for (const r of out) {
      if (r.__nl) {
        if (!merged.length) continue;
        if (merged[merged.length - 1].t.slice(-1) === '\n') continue;
        merged.push({ t: '\n' });
      } else {
        merged.push(r);
      }
    }
    while (merged.length && merged[merged.length - 1].t === '\n') merged.pop();
    return merged.map((r) => (r.__nl ? { t: '\n' } : r));
  }

  function commitEditor() {
    const c = F.components.find((x) => x.id === F.editing);
    const ed = F.el.editor;
    if (c) {
      const runs = collectRuns(ed, F.scale * F.view.k);
      if (runs.length) {
        c.runs = runs;
        c.text = runs.map((r) => r.t).join('');
      } else {
        c.runs = [{ t: '' }];
        c.text = '';
      }
      // 自动长高
      const ctx = F.el.canvas.getContext('2d');
      const lines = layoutRuns(ctx, c, 1);
      const need = lines.reduce((a, l) => a + (l.h / 1), 0) + 1;
      if (need > c.h) c.h = Math.round(need * 10) / 10;
    }
    ed.classList.remove('on');
    ed.innerHTML = '';
    F.editing = null;
    hideFmtBar();
    syncProps(); render();
  }

  /* ---- 选区格式：把当前选区包成 span，颜色/字号/粗斜体都落到 DOM 上 ---- */
  function rememberSelection() {
    const ed = F.el.editor;
    const sel = window.getSelection();
    if (!ed || !sel || !sel.rangeCount) return;
    const r = sel.getRangeAt(0);
    if (!ed.contains(r.commonAncestorContainer)) return;
    if (r.collapsed) return;
    F.savedRange = r.cloneRange();
  }

  /** 当前是否有"编辑框内的非空选区"（实时选区优先，其次用快照） */
  function inEditorSelection() {
    const ed = F.el.editor;
    if (!F.editing || !ed || !ed.classList.contains('on')) return false;
    const sel = window.getSelection();
    if (sel && sel.rangeCount && !sel.isCollapsed && ed.contains(sel.anchorNode)) return true;
    const r = F.savedRange;
    if (!r || r.collapsed) return false;
    return ed.contains(r.commonAncestorContainer);
  }

  /** 让 window.getSelection() 指向编辑框内的有效选区（必要时恢复快照） */
  function ensureSelection() {
    const ed = F.el.editor;
    const sel = window.getSelection();
    if (sel && sel.rangeCount && !sel.isCollapsed && ed.contains(sel.anchorNode)) return true;
    if (F.savedRange && !F.savedRange.collapsed && ed.contains(F.savedRange.commonAncestorContainer)) {
      sel.removeAllRanges();
      sel.addRange(F.savedRange);
      return true;
    }
    return false;
  }

  function wrapSelection(styleMap) {
    const sel = window.getSelection();
    if (!sel || !sel.rangeCount) return;
    const range = sel.getRangeAt(0);
    const span = document.createElement('span');
    Object.assign(span.style, styleMap);
    try {
      range.surroundContents(span);
    } catch (e) {
      // 跨节点选区：先 extract 再插入
      const frag = range.extractContents();
      span.appendChild(frag);
      range.insertNode(span);
    }
    span.querySelectorAll('span').forEach((inner) => {
      Object.entries(styleMap).forEach(([k, v]) => { inner.style[k] = v; });
    });
    sel.removeAllRanges();
    const r2 = document.createRange();
    r2.selectNodeContents(span);
    sel.addRange(r2);
    F.savedRange = r2.cloneRange();
  }

  function formatSelection(kind, value) {
    if (!ensureSelection()) return;
    if (kind === 'bold') {
      // 用 toggle：已有 700 则改回 400
      const sel = window.getSelection();
      const node = sel.anchorNode && (sel.anchorNode.nodeType === 3
        ? sel.anchorNode.parentElement : sel.anchorNode);
      const cur = node ? parseInt(getComputedStyle(node).fontWeight, 10) : 400;
      wrapSelection({ fontWeight: cur >= 600 ? '400' : '700' });
    } else if (kind === 'italic') {
      const sel = window.getSelection();
      const node = sel.anchorNode && (sel.anchorNode.nodeType === 3
        ? sel.anchorNode.parentElement : sel.anchorNode);
      const cur = node ? getComputedStyle(node).fontStyle : 'normal';
      wrapSelection({ fontStyle: cur === 'italic' ? 'normal' : 'italic' });
    } else if (kind === 'size') {
      wrapSelection({ fontSize: (value * F.scale * F.view.k) + 'px' });
    } else if (kind === 'color') {
      wrapSelection({ color: value });
    }
    F.el.editor.focus();
  }

  /* ---- 选中组件的属性条 ---- */
  function syncProps() {
    const box = F.el.props;
    const c = selComp();
    if (!c) { box.classList.add('hidden'); box.innerHTML = ''; return; }
    // 2026-11-09 用户要求：计算结果的属性条（"计算结果"文字、适应页面、宽/高）全部去掉，
    // 它只参与拖动/缩放，没有可调属性。
    if (c.type === 'map') { box.classList.add('hidden'); box.innerHTML = ''; return; }
    box.classList.remove('hidden');

    const num = (label, key, min, max, step) => `
      <label>${label}</label>
      <input type="number" data-k="${key}" value="${c[key]}" min="${min}" max="${max}" step="${step || 0.5}">`;

    let html = '';
    // 文本的字号/颜色/粗斜体/对齐已挪到"贴着文本框"的浮动工具条，这里只留版式
    if (c.type === 'text') {
      html += `<span style="font-size:11px;color:var(--muted)">双击文字可编辑</span>`;
    }
    if (c.type === 'legend') {
      html += `<label><input type="checkbox" data-k="showNodata" ${c.showNodata ? 'checked' : ''}> 显示无数据</label>`;
    }
    html += `<span class="sep"></span>`;
    html += num('宽', 'w', 6, 400);
    html += num('高', 'h', 6, 400);
    if (c.type !== 'map') html += `<button data-del="1" title="删除">删除</button>`;
    box.innerHTML = html;

    box.querySelectorAll('input[type="number"]').forEach((el) => {
      el.addEventListener('change', () => {
        const v = parseFloat(el.value);
        if (!isFinite(v)) return;
        if (el.dataset.k === 'size' && inEditorSelection()) { formatSelection('size', v); return; }
        c[el.dataset.k] = v;
        if (el.dataset.k === 'size') (c.runs || []).forEach((r) => { delete r.size; });
        render();
      });
    });
    box.querySelectorAll('input[type="color"]').forEach((el) => {
      el.addEventListener('input', () => {
        if (inEditorSelection()) { formatSelection('color', el.value); return; }
        c.color = el.value;
        (c.runs || []).forEach((r) => { delete r.color; });
        render();
      });
    });
    box.querySelectorAll('input[type="checkbox"]').forEach((el) => {
      el.addEventListener('change', () => { c[el.dataset.k] = el.checked; render(); });
    });
    box.querySelectorAll('button[data-b]').forEach((el) => {
      el.addEventListener('click', () => {
        const k = el.dataset.b;
        if (inEditorSelection()) { formatSelection(k); return; }
        c[k] = !c[k];
        // 整框改：同步刷掉 run 上的同名覆盖
        (c.runs || []).forEach((r) => { delete r[k]; });
        syncProps(); render();
      });
    });
    box.querySelectorAll('button[data-a]').forEach((el) => {
      el.addEventListener('click', () => {
        c.align = el.dataset.a; syncProps(); render();
      });
    });
    const fitBtn = box.querySelector('button[data-fit]');
    if (fitBtn) {
      fitBtn.addEventListener('click', () => {
        fitMapComp(c);
        c.userMoved = false;
        render();
      });
    }
    const delBtn = box.querySelector('button[data-del]');
    if (delBtn) delBtn.addEventListener('click', removeSel);   // 地图组件没有删除按钮
  }

  /* ---------------------------------------------------------------- 导出 */
  async function exportPng() {
    if (!F.raster) return;
    const [pw, ph] = pageSize();
    const w = Math.round(mm2px(pw, F.dpi)), h = Math.round(mm2px(ph, F.dpi));
    // DPI 现在可以自由输入到 2000，超大画布会吃满内存 —— 先提示再导
    const pxTotal = w * h;
    const MAX_SAFE = 150e6;
    if (pxTotal > MAX_SAFE) {
      const gb = (pxTotal * 4 / 1073741824).toFixed(1);
      if (!confirm(`当前 ${w} × ${h} px（${(pxTotal / 1e6).toFixed(0)} M 像素），` +
                   `约需 ${gb} GB 内存，可能很慢或失败。仍要导出吗？`)) return;
    }
    const btn = F.el.exportBtn;
    const old = btn.textContent;
    btn.disabled = true; btn.textContent = '渲染中…';
    try {
      const cv = document.createElement('canvas');
      cv.width = w; cv.height = h;
      const ctx = cv.getContext('2d');
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      drawPage(ctx, w / pw);
      const blob = await new Promise((res) => cv.toBlob(res, 'image/png'));
      if (!blob) throw new Error('编码失败');
      const wind = F.wind || {};
      const tag = [];
      if (isFinite(wind.dir)) tag.push('风向' + Math.round(wind.dir) + '度');
      if (isFinite(wind.speed)) tag.push('风速' + wind.speed + 'ms');
      tag.push(PAPER_NAME[F.paper] + (F.orient === 'portrait' ? '竖' : '横'));
      tag.push(F.dpi + 'dpi');
      const kind = F.type === 'risk' ? '风险区域图' : '风速图';
      const name = kind + '_' + tag.join('_') + '.png';
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      // 用实测校准预估系数（同一张图后续估算就准了）
      F.bytesPerPx = Math.max(0.01, blob.size / (w * h));
      // 2026-11-09：与预估文案一致，只报实际大小，不附解释
      F.el.est.textContent = `已导出 ${fmtBytes(blob.size)}`;
    } catch (e) {
      alert('导出失败：' + e.message);
    } finally {
      btn.disabled = false; btn.textContent = old;
    }
  }

  function close() {
    F.open = false;
    F.el.root.classList.remove('open');
  }

  /* ---------------------------------------------------------------- 装配 */
  window.LWFigure = {
    open,
    /** 调试/自检用：拿到内部状态与一段数值采样 */
    __dbg: () => ({
      jobId: F.jobId, nx: F.nx, ny: F.ny, levels: F.levels,
      dpi: F.dpi, paper: F.paper, scale: F.scale,
      components: F.components, sel: F.sel,
      view: F.view, crop: F.crop, bldRings: F.bldRings, values: F.values,
      meta: F.meta && { ctrl: F.meta.ctrl, width: F.meta.width, height: F.meta.height,
        cell: F.meta.cell_size_m, stats: F.meta.stats },
      sample: (function () {
        const out = [];
        if (!F.values) return out;
        for (let i = 0; i < 12; i++) {
          const k = Math.floor(F.values.length * (i + 0.5) / 12);
          out.push(+Number(F.values[k]).toFixed(3));
        }
        return out;
      })(),
    }),
  };
})();
