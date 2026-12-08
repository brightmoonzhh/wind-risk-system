/* =========================================================================
 * 荔湾区大风风险图 · 主逻辑
 *
 * 渲染架构
 * --------
 *   · 地图底图：高德 JS API（GCJ-02），**可选**——加载失败也能正常工作
 *   · 风场格子 + 建筑：自带墨卡托投影 + Canvas 2D 绘制，**不依赖底图**
 *   · 坐标系对齐：用高德底图时应用后端给出的逐行/逐列 GCJ 偏移表；
 *     无底图时直接用 WGS84（实测荔湾 GCJ 偏移约 622 m，不修正会错开半街区）
 *
 * 为什么用高德而不是 OSM
 * ----------------------
 * 国内网络访问 OSM 瓦片不稳定；而且建筑矢量本身来自高德（原生 GCJ-02），
 * 用高德底图两者天然对齐，不需要把建筑再转一次坐标。
 * ========================================================================= */

'use strict';

/* 徽标刷新节流：渲染回调可能每帧触发，没必要每次写 DOM */
let lastBadgeAt = 0;

/* 切换底图后的第一次结果加载**不要**重新适配视野：
 * 用户已经调好的观察位置要沿用（无缝切换有无底图）。 */
let keepViewOnce = false;

/* ------------------------------------------------------------------ 常量 */
const BEAUFORT = [
  [0.3, 0, '无风'], [1.6, 1, '软风'], [3.4, 2, '轻风'], [5.5, 3, '微风'],
  [8.0, 4, '和风'], [10.8, 5, '清风'], [13.9, 6, '强风'], [17.2, 7, '疾风'],
  [20.8, 8, '大风'], [24.5, 9, '烈风'], [28.5, 10, '狂风'],
  [32.7, 11, '暴风'], [999, 12, '飓风'],
];
const DIR_NAMES = [
  [0, '北风'], [22.5, '东北偏北风'], [45, '东北风'], [67.5, '东北偏东风'],
  [90, '东风'], [112.5, '东南偏东风'], [135, '东南风'], [157.5, '东南偏南风'],
  [180, '南风'], [202.5, '西南偏南风'], [225, '西南风'], [247.5, '西南偏西风'],
  [270, '西风'], [292.5, '西北偏西风'], [315, '西北风'], [337.5, '西北偏北风'],
];

/* ------------------------------------------------------------------ 状态 */
const S = {
  health: null,
  domain: null,
  jobId: null,          // 当前**正在显示结果**的任务
  activeJobId: null,    // 当前**排队/运行中**的任务（与上面区分：它还没有结果）
  job: null,
  pollTimer: null,
  basemaps: [],
  basemapIndex: 0,
  mapReady: false,
  legend: [],
  directionDeg: 180,       // 风向（十进制度），度分秒模式与指针都从这里派生
  // 计算参数（2026-10-28）：分辨率 / 垂直分辨率 / 封顶高度
  params: { res: 15, dz: 3, cap: 150 },
  // 风廓线（2026-11-18）：power（默认）/ urban / user；points 只对 user 有意义
  profile: { type: 'power', points: null },
  estimate: null,
  estTimer: null,
};

const $ = (id) => document.getElementById(id);

/* ---------------------------------------------------- 风速参考高度（2026-11-12）
 * 引擎侧对应 z_ref：幂律廓线 V(z) = V_ref·(z/z_ref)^p。参考高度一变，
 * 同一个"风速"对应的 1.5 m 处风速随之改变（例如 10 m/s @50 m 明显低于 @10 m）。
 * 允许 1–500 m，取整；服务端还会再校验一次（0.5–500）。
 */
function readRefHeight() {
  const el = $('ref-height');
  let v = parseFloat(el && el.value);
  if (!isFinite(v)) v = 10;
  return Math.round(Math.min(500, Math.max(1, v)));
}

/** 把输入框夹回 1–500、同步"风速（N m 高度处）"标题，返回当前值 */
function syncRefHeight() {
  const v = readRefHeight();
  const el = $('ref-height');
  if (el && String(v) !== el.value) el.value = String(v);
  const lab = $('ref-h-label');
  if (lab) lab.textContent = String(v);
  return v;
}

/** 历史/上次结果恢复用：先写值再同步 */
function setRefHeight(v) {
  const el = $('ref-height');
  if (!el) return;
  const n = parseFloat(v);
  el.value = String(isFinite(n) ? Math.round(Math.min(500, Math.max(1, n))) : 10);
  syncRefHeight();
}

/** 状态文案后缀：参考高度不是默认 10 m 时补一句，免得看到风速却不知道对应多高 */
function hSuffix(h) {
  const v = parseFloat(h);
  if (!isFinite(v) || Math.abs(v - 10) < 1e-6) return '';
  return ' · 参考高度 ' + (+v.toFixed(2)) + ' m';
}

/* =========================================================================
 * 风廓线（2026-11-18）
 *   power：幂律（默认）  urban：城市冠层指数  user：用户自定义表
 *   user 的廓线是**绝对风速**，URock 会忽略输入风速 ⇒ 提示里必须写清楚。
 * ========================================================================= */
const PROFILE_HINT = {
  power: 'V(z) = V_ref·(z/z_ref)^p，p 由建筑密度自动计算',
  urban: '城市冠层廓线：低于平均楼高按指数、以上按对数（Cionco / MacDonald）',
  user: '自定义廓线：按你填的高度-风速表插值；<b>输入风速不生效</b>（表即绝对风速）',
};

function syncProfileUI() {
  const sel = $('profile-type');
  const btn = $('btn-profile-custom');
  const hint = $('profile-hint');
  if (!sel) return;
  const t = sel.value || 'power';
  S.profile.type = t;
  if (btn) btn.classList.toggle('hidden', t !== 'user');
  if (!hint) return;
  if (t !== 'user') { hint.innerHTML = PROFILE_HINT[t] || ''; return; }
  const pts = S.profile.points;
  if (pts && pts.length) {
    const z0 = pts[0][0], z1 = pts[pts.length - 1][0];
    const v0 = pts[0][1], v1 = pts[pts.length - 1][1];
    hint.innerHTML = '已保存 <b>' + pts.length + '</b> 点（' + (+z0.toFixed(1)) + '–'
      + (+z1.toFixed(1)) + ' m，' + (+v0.toFixed(1)) + '–' + (+v1.toFixed(1))
      + ' m/s）；<b>输入风速不生效</b>';
  } else {
    hint.innerHTML = '尚未保存自定义廓线，点右侧「自定义」填写或导入 Excel';
  }
}

/* --------------------------------------------------------- 悬挂表格弹窗 */
let pmRows = [];          // 编辑中的行 [{z, v}]

function pmErr(msg, ok) {
  const el = $('pm-err');
  if (!el) return;
  el.textContent = msg || '';
  el.classList.toggle('pm-ok', !!ok);
}

function pmRender() {
  const tbody = $('pm-rows');
  if (!tbody) return;
  tbody.innerHTML = '';
  pmRows.forEach((r, i) => {
    const tr = document.createElement('tr');
    const td0 = document.createElement('td');
    td0.className = 'pm-idx';
    td0.textContent = String(i + 1);
    const tdZ = document.createElement('td');
    const tdV = document.createElement('td');
    const tdD = document.createElement('td');
    tdD.className = 'pm-del';
    const inZ = document.createElement('input');
    inZ.type = 'text'; inZ.inputMode = 'decimal'; inZ.value = r.z;
    inZ.placeholder = i === 0 ? '0' : '';
    const inV = document.createElement('input');
    inV.type = 'text'; inV.inputMode = 'decimal'; inV.value = r.v;
    inZ.addEventListener('input', () => { pmRows[i].z = inZ.value; });
    inV.addEventListener('input', () => { pmRows[i].v = inV.value; });
    for (const [inp, ci] of [[inZ, 0], [inV, 1]]) {
      inp.addEventListener('paste', (ev) => pmPaste(ev, i, ci));
      inp.addEventListener('keydown', (ev) => {
        // ↓/↑ 在列内移动，Enter 换到下一行同列
        if (ev.key === 'Enter' || ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
          ev.preventDefault();
          const d = ev.key === 'ArrowUp' ? -1 : 1;
          const ni = i + d;
          if (ni >= 0 && ni < pmRows.length) {
            const sel = tbody.querySelectorAll('tr')[ni].querySelectorAll('input')[ci];
            if (sel) { sel.focus(); sel.select(); }
          } else if (ev.key === 'Enter' && d > 0) {
            pmRows.push({ z: '', v: '' }); pmRender();
            const rows = tbody.querySelectorAll('tr');
            const last = rows[rows.length - 1].querySelectorAll('input')[ci];
            if (last) last.focus();
          }
        }
      });
    }
    const del = document.createElement('button');
    del.type = 'button'; del.textContent = '×'; del.title = '删除这一行';
    del.addEventListener('click', () => { pmRows.splice(i, 1); pmRender(); });
    tdZ.appendChild(inZ); tdV.appendChild(inV); tdD.appendChild(del);
    tr.append(td0, tdZ, tdV, tdD);
    tbody.appendChild(tr);
  });
  const sub = $('pm-summary');
  if (sub) sub.textContent = pmRows.length ? pmRows.length + ' 行' : '';
}

/** 从 Excel 直接复制两列粘进来：多行/制表符 → 批量填充 */
function pmPaste(ev, ri, ci) {
  const dt = ev.clipboardData || window.clipboardData;
  const text = dt && dt.getData('text');
  if (!text || !/[\t\n]/.test(text)) return;      // 单值粘贴走浏览器默认
  ev.preventDefault();
  const lines = text.replace(/\r/g, '').split('\n').filter((s) => s.trim() !== '');
  lines.forEach((line, k) => {
    const parts = line.split(/[\t,;]+/).map((s) => s.trim());
    const cols = ci === 0 ? [parts[0], parts[1]] : [parts[0], parts[1]];
    // 目标行 = 当前行 + k（ci=1 时仍按两列顺序填，避免只填一列的空洞）
    const ti = ri + k;
    while (pmRows.length <= ti) pmRows.push({ z: '', v: '' });
    if (cols[0] !== undefined) pmRows[ti].z = cols[0];
    if (cols[1] !== undefined) pmRows[ti].v = cols[1];
  });
  pmRender();
  pmErr('');
}

function pmOpen() {
  const pts = S.profile.points;
  pmRows = (pts && pts.length)
    ? pts.map((p) => ({ z: String(p[0]), v: String(p[1]) }))
    : [{ z: '', v: '' }, { z: '', v: '' }, { z: '', v: '' }];
  pmErr('');
  const m = $('profile-modal');
  if (m) m.classList.remove('hidden');
  pmRender();
  const first = $('pm-rows') && $('pm-rows').querySelector('input');
  if (first) first.focus();
}

function pmClose() {
  const m = $('profile-modal');
  if (m) m.classList.add('hidden');
}

function pmNum(s) {
  if (s === null || s === undefined) return NaN;
  const cleaned = String(s).replace(/[^\d.\-+eE]/g, '');
  return cleaned === '' ? NaN : parseFloat(cleaned);
}

/** 保存：校验 → 写进 S.profile.points（**只有这里才算启用**） */
function pmSave() {
  const pts = [];
  for (let i = 0; i < pmRows.length; i++) {
    const zs = String(pmRows[i].z).trim();
    const vs = String(pmRows[i].v).trim();
    if (zs === '' && vs === '') continue;          // 空行跳过
    const z = pmNum(zs); const v = pmNum(vs);
    if (!isFinite(z) || !isFinite(v)) { pmErr('第 ' + (i + 1) + ' 行不是有效数字'); return; }
    if (z < 0 || z > 600) { pmErr('第 ' + (i + 1) + ' 行高度需在 0–600 m'); return; }
    if (v < 0 || v > 200) { pmErr('第 ' + (i + 1) + ' 行风速需在 0–200 m/s'); return; }
    pts.push([z, v]);
  }
  if (pts.length < 2) { pmErr('至少需要 2 个点'); return; }
  pts.sort((a, b) => a[0] - b[0]);
  for (let i = 1; i < pts.length; i++) {
    if (pts[i][0] - pts[i - 1][0] < 0.1) { pmErr('高度必须严格递增（间隔 ≥0.1 m）'); return; }
    if (pts[i][1] < pts[i - 1][1]) { pmErr('风速必须随高度不减'); return; }
  }
  S.profile.points = pts;
  S.profile.type = 'user';
  const sel = $('profile-type');
  if (sel) sel.value = 'user';
  pmClose();
  syncProfileUI();
}

/* ---------------- xlsx 解析：zip（中央目录 + deflate-raw）+ sheet XML ---------------- */
async function pmInflateRaw(bytes) {
  if (typeof DecompressionStream === 'undefined') {
    throw new Error('当前浏览器不支持解压 xlsx，请改用 CSV');
  }
  const ds = new DecompressionStream('deflate-raw');
  const st = new Blob([bytes]).stream().pipeThrough(ds);
  return new Uint8Array(await new Response(st).arrayBuffer());
}

async function pmUnzip(buf) {
  const u8 = new Uint8Array(buf);
  const dv = new DataView(buf);
  let eocd = -1;
  const min = Math.max(0, u8.length - 66000);
  for (let i = u8.length - 22; i >= min; i--) {
    if (dv.getUint32(i, true) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) throw new Error('不是有效的 xlsx（zip 目录缺失）');
  const n = dv.getUint16(eocd + 10, true);
  let off = dv.getUint32(eocd + 16, true);
  const files = new Map();
  for (let i = 0; i < n; i++) {
    if (dv.getUint32(off, true) !== 0x02014b50) break;
    const method = dv.getUint16(off + 10, true);
    const csize = dv.getUint32(off + 20, true);
    const nameLen = dv.getUint16(off + 28, true);
    const extraLen = dv.getUint16(off + 30, true);
    const cmtLen = dv.getUint16(off + 32, true);
    const lho = dv.getUint32(off + 42, true);
    const name = new TextDecoder('utf-8').decode(u8.subarray(off + 46, off + 46 + nameLen));
    files.set(name, { method, csize, lho });
    off += 46 + nameLen + extraLen + cmtLen;
  }
  async function read(name) {
    const f = files.get(name);
    if (!f) return null;
    const lo = f.lho;
    if (dv.getUint32(lo, true) !== 0x04034b50) throw new Error('zip 局部头损坏');
    const nl = dv.getUint16(lo + 26, true);
    const el = dv.getUint16(lo + 28, true);
    const start = lo + 30 + nl + el;
    const raw = u8.subarray(start, start + f.csize);
    if (f.method === 0) return raw;
    if (f.method === 8) return pmInflateRaw(raw);
    throw new Error('不支持的压缩方式：' + f.method);
  }
  return { files, read };
}

async function pmParseXlsx(buf) {
  const zip = await pmUnzip(buf);
  const dec = new TextDecoder('utf-8');
  // 共享字符串
  const shared = [];
  const ssXml = await zip.read('xl/sharedStrings.xml');
  if (ssXml) {
    const doc = new DOMParser().parseFromString(dec.decode(ssXml), 'application/xml');
    for (const si of doc.getElementsByTagName('si')) {
      shared.push([...si.getElementsByTagName('t')].map((t) => t.textContent).join(''));
    }
  }
  const sheetNames = [...zip.files.keys()]
    .filter((k) => /^xl\/worksheets\/sheet\d+\.xml$/.test(k)).sort();
  if (!sheetNames.length) throw new Error('xlsx 里没有工作表');
  const sx = await zip.read(sheetNames[0]);
  const doc = new DOMParser().parseFromString(dec.decode(sx), 'application/xml');
  const out = [];
  for (const row of doc.getElementsByTagName('row')) {
    const cells = {};
    for (const c of row.getElementsByTagName('c')) {
      const ref = c.getAttribute('r') || '';
      const col = (ref.match(/^[A-Z]+/) || [''])[0];
      if (col !== 'A' && col !== 'B') continue;
      const t = c.getAttribute('t');
      let val = null;
      if (t === 's') {
        const vEl = c.getElementsByTagName('v')[0];
        const idx = vEl ? parseInt(vEl.textContent, 10) : NaN;
        val = isFinite(idx) ? shared[idx] : null;
      } else if (t === 'inlineStr') {
        val = [...c.getElementsByTagName('t')].map((x) => x.textContent).join('');
      } else {
        const vEl = c.getElementsByTagName('v')[0];
        val = vEl ? vEl.textContent : null;
      }
      cells[col] = val;
    }
    const z = pmNum(cells.A);
    const v = pmNum(cells.B);
    if (isFinite(z) && isFinite(v)) out.push([z, v]);
  }
  return out;
}

function pmParseCsv(text) {
  const out = [];
  for (const line of text.replace(/\r/g, '').split('\n')) {
    if (!line.trim()) continue;
    const parts = line.split(/[,;\t]+/).map((s) => s.trim());
    if (parts.length < 2) continue;
    const z = pmNum(parts[0]); const v = pmNum(parts[1]);
    if (isFinite(z) && isFinite(v)) out.push([z, v]);
  }
  return out;
}

async function pmImportFile(file) {
  pmErr('');
  let pairs = [];
  if (/\.xlsx$/i.test(file.name)) {
    pairs = await pmParseXlsx(await file.arrayBuffer());
  } else {
    const buf = await file.arrayBuffer();
    let text = new TextDecoder('utf-8').decode(buf);
    if (text.includes('\uFFFD')) {                 // 不是 UTF-8，按 GBK 再试（Excel 导出的中文 CSV）
      try { text = new TextDecoder('gbk').decode(buf); } catch (e) { /* 忽略 */ }
    }
    pairs = pmParseCsv(text);
  }
  if (!pairs.length) throw new Error('没解析到数据（需要两列：高度、风速）');
  pmRows = pairs.map((p) => ({ z: String(p[0]), v: String(p[1]) }));
  pmRender();
  pmErr('已导入 ' + pairs.length + ' 行，记得点「保存」', true);
}

function bindProfile() {
  const sel = $('profile-type');
  if (sel) {
    sel.addEventListener('change', () => { syncProfileUI(); });
    syncProfileUI();
  }
  const btn = $('btn-profile-custom');
  if (btn) btn.addEventListener('click', pmOpen);
  const close = $('pm-close');
  if (close) close.addEventListener('click', pmClose);
  const cancel = $('pm-cancel');
  if (cancel) cancel.addEventListener('click', pmClose);
  const save = $('pm-save');
  if (save) save.addEventListener('click', pmSave);
  const add = $('pm-add');
  if (add) add.addEventListener('click', () => {
    pmRows.push({ z: '', v: '' });
    pmRender();
    const rows = $('pm-rows').querySelectorAll('tr');
    const last = rows[rows.length - 1].querySelector('input');
    if (last) last.focus();
  });
  const clear = $('pm-clear');
  if (clear) clear.addEventListener('click', () => {
    pmRows = [{ z: '', v: '' }, { z: '', v: '' }, { z: '', v: '' }];
    pmRender(); pmErr('');
  });
  const file = $('pm-file');
  if (file) file.addEventListener('change', async () => {
    const f = file.files && file.files[0];
    if (!f) return;
    try { await pmImportFile(f); } catch (e) { pmErr('导入失败：' + e.message); }
    file.value = '';
  });
  // 点遮罩关闭（点对话框内部不关）
  const m = $('profile-modal');
  if (m) m.addEventListener('mousedown', (ev) => { if (ev.target === m) pmClose(); });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && m && !m.classList.contains('hidden')) { pmClose(); }
  });
}


/* ============================== 修改密码（2026-11-25） ==============================
 * 自助改密：需要旧密码 + 新密码强度校验；成功后服务端把该账号的 `pv` 加一，
 * 其它页面/设备的令牌立刻失效；当前页面拿到新令牌，不用重新登录。
 */
const PWD_RULES = [
  ['至少 12 位', (s) => s.length >= 12],
  ['小写字母', (s) => /[a-z]/.test(s)],
  ['大写字母', (s) => /[A-Z]/.test(s)],
  ['数字', (s) => /[0-9]/.test(s)],
  ['符号', (s) => /[^A-Za-z0-9]/.test(s)],
];

function pwdStrengthText(s) {
  if (!s) return { ok: false, text: '至少 12 位，含大写、小写、数字与符号' };
  const miss = PWD_RULES.filter(([, f]) => !f(s)).map(([n]) => n);
  return miss.length
    ? { ok: false, text: '还缺：' + miss.join('、') }
    : { ok: true, text: '强度符合要求' };
}

function renderPwdStrength() {
  const el = $('pwd-strength');
  const inp = $('pwd-new');
  if (!el || !inp) return;
  const r = pwdStrengthText(inp.value || '');
  el.textContent = r.text;
  el.classList.toggle('ok', r.ok);
}

function pwdErr(msg, ok) {
  const el = $('pwd-err');
  if (!el) return;
  el.textContent = msg || '';
  el.classList.toggle('pm-ok', !!ok);
}

async function openPwdModal() {
  pwdErr('');
  ['pwd-old', 'pwd-new', 'pwd-new2'].forEach((id) => { const e = $(id); if (e) e.value = ''; });
  renderPwdStrength();
  const m = $('pwd-modal');
  if (m) m.classList.remove('hidden');
  try {
    const d = await api('/api/session');
    const u = $('pwd-user');
    if (u) u.textContent = (d && d.user) || '—';
  } catch (e) {
    const u = $('pwd-user');
    if (u) u.textContent = '—';
  }
  const o = $('pwd-old');
  if (o) o.focus();
}

function closePwdModal() {
  const m = $('pwd-modal');
  if (m) m.classList.add('hidden');
}

async function submitPwdChange() {
  const oldp = $('pwd-old').value;
  const np = $('pwd-new').value;
  const np2 = $('pwd-new2').value;
  if (!oldp) { pwdErr('请输入旧密码'); return; }
  if (!np) { pwdErr('请输入新密码'); return; }
  if (np !== np2) { pwdErr('两次输入的新密码不一致'); return; }
  const st = pwdStrengthText(np);
  if (!st.ok) { pwdErr('新密码不符合要求：' + st.text); return; }
  const btn = $('pwd-save');
  if (btn) btn.disabled = true;
  try {
    const d = await api('/api/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_password: oldp, new_password: np }),
    });
    if (d && d.token && window.LWAuth) window.LWAuth.token = d.token;
    ['pwd-old', 'pwd-new', 'pwd-new2'].forEach((id) => { const e = $(id); if (e) e.value = ''; });
    renderPwdStrength();
    pwdErr('密码已修改；其它页面/设备的登录已失效', true);
    setTimeout(closePwdModal, 1600);
  } catch (e) {
    pwdErr(e.message || '修改失败');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function bindPasswordChange() {
  const btn = $('btn-pwd-top');
  if (btn) btn.addEventListener('click', openPwdModal);
  const c = $('pwd-close'); if (c) c.addEventListener('click', closePwdModal);
  const x = $('pwd-cancel'); if (x) x.addEventListener('click', closePwdModal);
  const s = $('pwd-save'); if (s) s.addEventListener('click', submitPwdChange);
  const n = $('pwd-new'); if (n) n.addEventListener('input', renderPwdStrength);
  const m = $('pwd-modal');
  if (m) m.addEventListener('mousedown', (ev) => { if (ev.target === m) closePwdModal(); });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && m && !m.classList.contains('hidden')) closePwdModal();
  });
}

/* ------------------------------------------------ 计算参数与预计耗时 */
// 【2026-10-28】三条滑杆（水平分辨率 5–20 m / 垂直分辨率 2–10 m / 封顶 90–本区最高，步进 10 m）
// + 预计耗时。估算走后端 /api/estimate（20/15/10 m 三点实测标定），前端只负责显示。
function bindSegments() {
  const rows = [
    { key: 'res', id: 'res-range', out: 'res-val', unit: ' m' },
    { key: 'dz', id: 'dz-range', out: 'dz-val', unit: ' m' },
    { key: 'cap', id: 'cap-range', out: 'cap-val', unit: ' m' },
  ];
  for (const r of rows) {
    const el = $(r.id);
    if (!el) continue;
    el.addEventListener('input', () => {
      const v = parseFloat(el.value);
      if (Number.isNaN(v)) return;
      S.params[r.key] = v;
      $(r.out).textContent = v + r.unit;
      scheduleEstimate();
    });
  }
  // 封顶上限 = 本区域最高建筑（domain.json 的 max_height_original）
  setCapRange();
}

/** 把 S.params 反映到三条滑杆与数字上（启动 / 恢复历史时用）。 */
function syncSegmentUI() {
  const map = [['res', 'res-range', 'res-val'], ['dz', 'dz-range', 'dz-val'],
               ['cap', 'cap-range', 'cap-val']];
  for (const [key, id, out] of map) {
    const el = $(id);
    if (!el) continue;
    const v = Number(S.params[key]);
    el.value = String(v);
    $(out).textContent = v + ' m';
  }
}

/** 封顶滑杆的范围：90 ~ 本区域原始最高建筑（步进 10 m）。
 *  【2026-10-29】按用户要求删掉滑杆下面那段小字（"可调 90–270 m…封顶只作用于
 *   本次计算"），滑杆本身照旧按本区最高建筑设上限。 */
function setCapRange() {
  const el = $('cap-range');
  if (!el) return;
  const dom = S.domain || {};
  const rawMax = Number(dom.max_height_original || dom.max_height_capped || 150);
  const maxCap = Math.max(90, Math.min(400, Math.round(rawMax / 10) * 10));
  el.max = String(maxCap);
  if (Number(S.params.cap) > maxCap) S.params.cap = maxCap;
  el.value = String(S.params.cap);
  $('cap-val').textContent = S.params.cap + ' m';
}

function scheduleEstimate() {
  clearTimeout(S.estTimer);
  S.estTimer = setTimeout(syncEstimate, 120);
}

function fmtDuration(sec) {
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return s + ' 秒';
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m < 60) return m + ' 分 ' + String(r).padStart(2, '0') + ' 秒';
  return Math.floor(m / 60) + ' 小时 ' + (m % 60) + ' 分';
}

async function syncEstimate() {
  const el = $('est');
  const timeEl = $('est-time');
  const metaEl = $('est-meta');
  if (!el || !timeEl) return;
  try {
    const est = await api('/api/estimate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        horizontal_res: S.params.res,
        vertical_res: S.params.dz,
        height_cap: S.params.cap,
      }),
    });
    S.estimate = est;
    timeEl.textContent = fmtDuration(est.seconds);
    metaEl.textContent = `约 ${(est.cells3d / 1e6).toFixed(1)} M 单元 · `
      + `${est.plan_cells.toLocaleString()} 格 × ${est.layers} 层 · `
      + `内存约 ${est.mem_gb} GB`
      + (est.cap_note ? '。' + est.cap_note : '')
      + ' · 估算 ±30%';
    el.classList.remove('warn', 'block');
    // 【2026-10-28】按用户要求取消"超限禁止提交"：
    // 超出内存/耗时建议值只做**橙色提醒**（写进 warn），「开始计算」永远可点。
    $('run').disabled = false;
    if (est.warn) {
      el.classList.add('warn');
      metaEl.textContent += ' · ⚠️ ' + est.warn;
    } else if (est.seconds > 20 * 60) {
      el.classList.add('warn');
    }
  } catch (e) {
    timeEl.textContent = '—';
    metaEl.textContent = '无法估算：' + e.message;
  }
}

/* ------------------------------------------------------------------ 工具 */
async function api(path, options) {
  // 令牌只在内存里（见 login.js 的 LWAuth）：每个请求手动带 Authorization
  const opts = Object.assign({}, options || {});
  const auth = (window.LWAuth && LWAuth.headers()) || {};
  if (auth.Authorization) {
    opts.headers = Object.assign({}, opts.headers || {}, auth);
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && path !== '/api/login') {
    // 会话失效（令牌没了/过期）：回登录页
    location.reload();
    throw new Error('登录已失效');
  }
  const text = await res.text();
  let data;
  try { data = text ? JSON.parse(text) : {}; }
  catch (e) { throw new Error('服务返回了非 JSON：' + text.slice(0, 160)); }
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

function beaufort(v) {
  for (const [lim, lv] of BEAUFORT) if (v < lim) return lv;
  return 12;
}

function dirName(deg) {
  const d = ((deg % 360) + 360) % 360;
  let best = DIR_NAMES[0], bd = 999;
  for (const it of DIR_NAMES) {
    const diff = Math.min(Math.abs(it[0] - d), 360 - Math.abs(it[0] - d));
    if (diff < bd) { bd = diff; best = it; }
  }
  return best[1];
}

/** 风向的可读写法：整度只写 330°，带小数时补到分（330° 12′）。 */
function fmtDirValue(deg) {
  const d = ((deg % 360) + 360) % 360;
  const int = Math.floor(d);
  const minF = (d - int) * 60;
  const min = Math.floor(minF);
  const sec = Math.round((minF - min) * 60);
  if (int === d) return int + '°';
  if (sec === 0) return int + '° ' + min + '′';
  return int + '° ' + min + '′ ' + sec + '″';
}

function fmt(v, n) {
  if (v === null || v === undefined || Number.isNaN(v)) return '–';
  return Number(v).toFixed(n === undefined ? 2 : n);
}

function fmtTime(sec) {
  if (!sec && sec !== 0) return '–';
  if (sec < 60) return sec.toFixed(0) + ' 秒';
  if (sec < 3600) return (sec / 60).toFixed(1) + ' 分钟';
  return (sec / 3600).toFixed(2) + ' 小时';
}

function setNote(text) {
  const el = $('view-note');
  if (!text) { el.classList.add('hidden'); return; }
  el.textContent = text;
  el.classList.remove('hidden');
}

function setLoading(on, text) {
  const el = $('loading');
  if (text) $('loading-text').textContent = text;
  el.classList.toggle('hidden', !on);
}

/* ------------------------------------------------------------------ 导航 */
function bindNav() {
  document.querySelectorAll('.nav-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      const view = tab.dataset.view;
      document.querySelectorAll('.nav-tab')
        .forEach((t) => t.classList.toggle('active', t === tab));
      document.querySelectorAll('.view').forEach((v) => {
        v.classList.toggle('hidden', !v.classList.contains('view-' + view));
      });
      // 主侧栏（当前风场）切到历史页时要收起 —— 否则它会一直占着位置，
      // 让「历史记录」页看起来"没切换"。
      const main = $('sidebar');
      if (main) main.classList.toggle('hidden', view !== 'current');
      if (view === 'history') HistoryPanel.load();
      // 3D 画布需要重新计算尺寸
      setTimeout(() => window.dispatchEvent(new Event('resize')), 80);
    });
  });
}

/* ------------------------------------------------------------------ 控件 */
function bindControls() {
  const speedRange = $('speed-range');
  const speedNum = $('speed');
  const dirNum = $('direction');
  const needle = $('needle');

  function syncSpeed(v) { $('beaufort').textContent = beaufort(v); }

  // ---- 风向：十进制度 / 度分秒 双模式，统一存到 S.directionDeg ----
  const dirDec = $('direction');
  const ddEl = $('dir-dd');
  const mmEl = $('dir-mm');
  const ssEl = $('dir-ss');
  const decBox = $('dir-dec');
  const dmsBox = $('dir-dms');
  const modeBtn = $('dir-mode-toggle');
  let dmsMode = false;

  function norm360(v) {
    const d = ((v % 360) + 360) % 360;
    return Math.abs(d - 360) < 1e-9 ? 0 : d;
  }

  /** 写回所有表示：S、指针、方向名、（按模式）另一组输入框。 */
  function applyDirection(deg, opts) {
    const d = norm360(deg);
    S.directionDeg = d;
    // 指针是**穿过圆心的整条线**：线轴 = 来向↔去向。
    //   rotate(d) 让线的一端指向"来向"d，另一端（带箭头）自然指向 d+180 = 去向。
    // 【2026-10-30 修】原来是 rotate(180 - d)：那是把方向关于南北轴做了镜像，
    //   所以 0°/180°（南北风）碰巧对，90°/270°（东西风）会指到相反的一侧。
    needle.style.transform = 'rotate(' + d + 'deg)';
    // 明确写出来"从哪吹向哪"，避免"指针指着 S 却是北风"的歧义
    const from = dirName(d), to = dirName(d + 180);
    $('dir-hint').textContent =
      from + '（' + fmtDirValue(d) + '）· 吹向' + to.slice(0, -1);
    const o = opts || {};
    if (!o.skipDec) dirDec.value = (Math.round(d * 100) / 100).toString();
    if (!o.skipDms) {
      const total = d;
      const dd = Math.floor(total);
      const mmF = (total - dd) * 60;
      const mm = Math.floor(mmF);
      const ss = Math.round((mmF - mm) * 60);
      ddEl.value = String(dd);
      mmEl.value = String(mm);
      ssEl.value = String(ss === 60 ? 0 : ss);
      if (ss === 60) {  // 秒进位
        const m2 = mm + 1;
        mmEl.value = String(m2 % 60);
        if (m2 >= 60) ddEl.value = String((dd + 1) % 360);
      }
    }
  }

  function readDms() {
    const dd = parseFloat(ddEl.value) || 0;
    const mm = parseFloat(mmEl.value) || 0;
    const ss = parseFloat(ssEl.value) || 0;
    return dd + mm / 60 + ss / 3600;
  }

  dirDec.addEventListener('input', () => {
    const v = parseFloat(dirDec.value);
    if (!Number.isNaN(v)) applyDirection(v, { skipDec: true });
  });
  [ddEl, mmEl, ssEl].forEach((el) => {
    el.addEventListener('input', () => applyDirection(readDms(), { skipDms: true }));
  });
  modeBtn.addEventListener('click', () => {
    dmsMode = !dmsMode;
    decBox.classList.toggle('hidden', dmsMode);
    dmsBox.classList.toggle('hidden', !dmsMode);
    modeBtn.textContent = dmsMode ? '切换十进制度' : '切换度分秒';
  });

  speedRange.addEventListener('input', () => {
    speedNum.value = speedRange.value;
    syncSpeed(parseFloat(speedRange.value));
  });
  speedNum.addEventListener('input', () => {
    const v = parseFloat(speedNum.value);
    if (!Number.isNaN(v)) {
      speedRange.value = Math.min(40, Math.max(0, v));
      syncSpeed(v);
    }
  });
  // 初始化：把默认值写进两套输入框 + 指针
  applyDirection(parseFloat(dirDec.value) || 0);

  // 风速参考高度（2026-11-12）：输入即同步标题上的高度数字
  const refHEl = $('ref-height');
  if (refHEl) {
    refHEl.addEventListener('input', syncRefHeight);
    refHEl.addEventListener('change', syncRefHeight);
    syncRefHeight();
  }

  // 计算参数（2026-10-28 新增：水平/垂直分辨率 + 封顶；改完自动刷新预计耗时）
  bindSegments();
  syncSegmentUI();
  syncEstimate();

  $('show-buildings').addEventListener('change', (e) => {
    Map3D.toggleBuildings(e.target.checked);
  });
  $('show-wind').addEventListener('change', (e) => {
    Map3D.toggleWind(e.target.checked);
  });
  $('show-trees').addEventListener('change', (e) => {
    Map3D.toggleTrees(e.target.checked);
  });

  $('run').addEventListener('click', submitJob);
  $('prepare').addEventListener('click', prepareDomain);
  $('cancel').addEventListener('click', cancelJob);

  syncSpeed(parseFloat(speedNum.value));
  applyDirection(parseFloat(dirNum.value) || 0);
}

function renderBasemaps() {
  const box = $('basemap-list');
  box.innerHTML = '';
  S.basemaps.forEach((b, i) => {
    const btn = document.createElement('button');
    btn.textContent = b.name;
    if (i === S.basemapIndex) btn.classList.add('active');
    btn.addEventListener('click', async () => {
      if (i === S.basemapIndex) return;
      S.basemapIndex = i;
      box.querySelectorAll('button')
        .forEach((x) => x.classList.remove('active'));
      btn.classList.add('active');
      await reinitMap();
    });
    box.appendChild(btn);
  });
}

/* ------------------------------------------------------------------ 地图 */
async function reinitMap() {
  const host = $('map-host');
  host.innerHTML = '';
  S.mapReady = false;
  const bm = S.basemaps[S.basemapIndex] || { type: 'none' };
  setLoading(true, '加载地图与模型…');
  setNote('');
  try {
    const ok = await Map3D.init(host, {
      amapKey: bm.type === 'amap' ? (S.health && S.health.amap_key) : '',
      amapSecurity: (S.health && S.health.amap_security) || '',
      mapStyle: bm.mapStyle,
  satellite: !!bm.satellite,
      preserveView: true,          // 无缝切换：沿用当前观察位置，不复位
      onStatus: (msg) => console.info('[map]', msg),
    });
    keepViewOnce = true;
    S.mapReady = ok;
    if (ok) {
      Map3D.setLegend(S.legend);
      // 每帧画完刷新徽标：交互中节流 500 ms 即可，
      // 但**交互结束后的那一帧必须刷**，否则徽标会停在中途的低细节数字上。
      Map3D.setDrawCallback(() => {
        const now = performance.now();
        if (!Map3D.info().interacting || now - lastBadgeAt >= 500) {
          lastBadgeAt = now;
          reportRenderMode();
        }
      });
      await ensureBuildings();
      await ensureTrees();
      if (S.jobId) await loadResultInto3D();
      Map3D.render();
      reportRenderMode();
    } else {
      setNote('地图初始化失败，风场无法显示。请按 F12 查看控制台报错。');
    }
  } catch (e) {
    setNote('地图初始化失败：' + e.message);
    console.error(e);
  } finally {
    setLoading(false);
    reportRenderMode();
  }
}

/* 把当前渲染状态明确告诉用户，避免"什么都没有但不知道为什么" */
function reportRenderMode() {
  const inf = Map3D.info();
  const errs = inf.errors || [];
  const badge = $('render-badge');
  const text = $('rb-text');

  if (errs.length) {
    setNote('底图加载失败，已切换为无底图模式（风场与建筑照常显示）：'
            + errs.join('；'));
  } else if (inf.softwareGL) {
    // 实测拖动时主线程 65% 花在高德自身的 3D 渲染上；浏览器一旦回退到
    // 软件渲染，这项会慢好几倍。这句话是给用户的可执行提示，不是借口。
    setNote('检测到浏览器正在用「软件渲染」（未启用硬件加速）——'
            + '底图拖动会明显掉帧。可在 设置 → 系统 → 使用硬件加速模式 打开后重启浏览器；'
            + '或在地址栏访问 chrome://gpu 确认。');
  }

  let cls = 'ok';
  let label = '';
  if (!inf.hasGrid) {
    cls = 'warn';
    label = '暂无风场结果（点「开始计算」或到历史记录选一条）';
  } else {
    label = `风场 ${inf.nCells.toLocaleString()} 格 · 实绘 ${inf.drawnCells.toLocaleString()}`
          + ` | 建筑 ${inf.drawnBuildings.toLocaleString()} 栋`
          + `（${inf.lod || '-'} · 高度 ×${inf.exag}）`
          + ` | ${inf.hasBasemap ? '高德底图' : '无底图'}`
          + ` | 俯仰 ${inf.pitch}° 方位 ${inf.bearing}°`
          + (inf.perf ? ` | ${inf.perf.frameMs} ms · ${inf.dynScale}×` : '');
    if (!inf.drawnCells) {
      // 用户主动关掉风场图层时不该报"实绘 0 个"——那是正常的
      if (!inf.showWind) {
        cls = 'ok';
        label = `风场图层已关闭 · 建筑 ${inf.drawnBuildings.toLocaleString()} 栋`
              + ` | ${inf.hasBasemap ? '高德底图' : '无底图'}`
              + ` | 俯仰 ${inf.pitch}° 方位 ${inf.bearing}°`;
      } else {
        cls = 'bad';
        label = `数据已载（${inf.nCells.toLocaleString()} 格）但实绘 0 个`
              + ' —— 请缩小视野或检查范围';
      }
    }
  }
  badge.className = 'render-badge ' + cls;
  text.textContent = label;

  console.info('[render] 底图 =', inf.hasBasemap, '| 高德3D =', inf.useAmap3D,
               '| 实绘格子 =', inf.drawnCells,
               '| 实绘建筑 =', inf.drawnBuildings,
               '| 缩放 =', inf.zoom, '| 俯仰 =', inf.pitch,
               '| 方位 =', inf.bearing, '| 错误 =', errs);
}

async function ensureBuildings() {
  if (Map3D.info().hasBuildings) return;
  try {
    await Map3D.loadBuildings('/api/domain/buildings',
                              (t) => setLoading(true, t));
  } catch (e) {
    setNote('建筑模型加载失败：' + e.message);
    console.error(e);
  }
}

/* 历史树木倒伏点位（静态数据：shp → build_trees.py → static/trees_points.json）
 * 坐标系：源 shp 为 EPSG:4526（与引擎同系），JSON 里已是 WGS84 经纬度，
 * 前端绘制时再由 map3d 加上 GCJ-02 偏移以贴合高德底图。 */
let treesLoaded = false;
async function ensureTrees() {
  if (treesLoaded) return;
  const n = await Map3D.loadTrees('/static/trees_points.json');
  treesLoaded = true;
  const el = $('tree-count');
  if (el) el.textContent = n ? `（${n} 处）` : '（未加载）';
  const cb = $('show-trees');
  if (cb) Map3D.toggleTrees(cb.checked);
}

/* -------------------------------------------------------------- 结果加载 */
async function loadResultInto3D() {
  if (!S.jobId) {
    setNote('没有可显示的结果。请先「开始计算」，或到「历史记录」页选一条。');
    return;
  }
  if (!S.mapReady) {
    setNote('3D 视图尚未就绪，无法显示风场。');
    return;
  }
  const base = '/api/results/' + S.jobId;
  setLoading(true, '读取风场格子…');
  setNote('');
  try {
    const meta = await Map3D.loadGrid(base, (t) => setLoading(true, t));
    const legend = await api(base + '/legend');
    S.legend = legend.levels;
    Map3D.setLegend(S.legend);
    renderLegend(legend.levels);
    $('s-gf').textContent = legend.gust_factor;
    renderStats(meta);

    // 计算域与风场数据本身就是 GCJ-02（与高德底图同基准），
    // 所以这里**不做** WGS84→GCJ 的换算（详见 map3d.js 里 useGcj 的说明）。
    // 切换底图后的第一次加载保留用户已调好的视野，不重新适配。
    if (keepViewOnce) {
      keepViewOnce = false;
    } else {
      Map3D.fitToDomain();
    }
    Map3D.render();
    reportRenderMode();
    console.info('[result] 已加载任务', S.jobId);
  } catch (e) {
    setNote('风场数据加载失败：' + e.message);
    console.error('[result] 加载失败', e);
  } finally {
    setLoading(false);
  }
}

function renderLegend(levels) {
  const box = $('legend-items');
  box.innerHTML = '';
  // 从高到低排列；最高一级只有下限（≥ 24），其余用"本级下限 – 上一级下限"。
  // 旧写法对最低一级输出的是 "≥ 0" —— 那等于"全部"，是错的。
  const rev = levels.slice().reverse();
  for (let i = 0; i < rev.length; i++) {
    const lv = rev[i];
    const label = (i === 0)
      ? ('≥ ' + lv.min_gust)
      : (lv.min_gust + ' – ' + rev[i - 1].min_gust);
    const row = document.createElement('div');
    row.className = 'legend-row';
    row.innerHTML = '<span class="legend-swatch" style="background:' + lv.color
      + '"></span><span>' + label + '</span>';
    box.appendChild(row);
  }
  $('legend').classList.remove('hidden');
}

function updateMeshLabel(res) {
  const v = parseFloat(res);
  if (!Number.isFinite(v) || v <= 0) return;
  $('scale-note').textContent = '每个方格 = ' + v + ' m × ' + v + ' m';
}

function renderStats(meta) {
  const st = meta.stats || {};
  $('stats-empty').classList.add('hidden');
  $('stats').classList.remove('hidden');
  $('s-hws').textContent = fmt(st.hws_max, 2);
  $('s-gust').textContent = fmt(st.gust_max, 2);
  $('s-mean').textContent = fmt(st.hws_mean, 2);
  $('s-cells').textContent = (st.n_cells_valid || 0).toLocaleString();

  // 左下角"每个方格 = ? m"：跟随本次结果的真实网格（分辨率现在是可选的）
  const mesh = st.cell_size_m
    || (meta.raster_from_fgb && meta.raster_from_fgb.cell_size_m)
    || (S.job && S.job.horizontal_res);
  if (mesh) updateMeshLabel(mesh);

  // 分级占比来源有两条路：
  //   · /meta       -> level_ratio 在顶层（render_risk_png 的返回）
  //   · /gridmeta   -> level_ratio 在 stats 里（export_cell_grid 的返回）
  // 历史事故（2026-09-28 修）：只读顶层时，/gridmeta 把统计覆盖成空对象，
  // 左下角「分级面积占比 / 高风险面积占比」就恒显示 0.0%。
  const levelRatio = meta.level_ratio || (meta.stats && meta.stats.level_ratio) || {};
  const high = (levelRatio['高'] || 0) + (levelRatio['很高'] || 0)
             + (levelRatio['极高'] || 0);
  $('s-high').textContent = (high * 100).toFixed(1);

  const box = $('level-bars');
  box.innerHTML = '';
  const order = ['极高', '很高', '高', '中', '低'];
  const colorOf = { '极高': '#d7191c', '很高': '#fdae61', '高': '#ffffbf',
                    '中': '#abd9e9', '低': '#2c7bb6' };
  // 用逐级阈值统计（后端给了 level_ratio 时优先用它）
  for (const nm of order) {
    const v = levelRatio[nm] || 0;
    const el = document.createElement('div');
    el.className = 'level-bar';
    el.innerHTML = '<div class="lbl"><span>' + nm + '</span><span>'
      + (v * 100).toFixed(1) + '%</span></div>'
      + '<div class="track"><div class="fill" style="width:'
      + Math.max(0.5, v * 100) + '%;background:' + colorOf[nm]
      + '"></div></div>';
    box.appendChild(el);
  }

  // 遮蔽说明（2026-10-28：按需求删掉了这行小字，仅保留统计数字）
}

/* ------------------------------------------------------------------ 提交 */
async function prepareDomain() {
  $('prepare').disabled = true;
  showDomainPanel(true);
  $('domain-info').textContent = '正在准备计算域…';
  try {
    await api('/api/domain/prepare', { method: 'POST' });
    await loadDomain();
  } catch (e) {
    $('domain-info').textContent = '准备失败：' + e.message;
  } finally {
    $('prepare').disabled = false;
  }
}

async function submitJob() {
  const speed = parseFloat($('speed').value);
  const direction = (typeof S.directionDeg === 'number') ? S.directionDeg : parseFloat($('direction').value);
  if (Number.isNaN(speed) || Number.isNaN(direction)) {
    alert('请输入有效的风速与风向');
    return;
  }
  syncProfileUI();
  if (S.profile.type === 'user' && !(S.profile.points && S.profile.points.length)) {
    alert('已选「自定义廓线」，但还没有保存廓线：请点「自定义」填写或导入 Excel 后保存');
    pmOpen();
    return;
  }
  setStatus('running', '正在提交…', 2);
  $('run').disabled = true;
  $('cache-hint').textContent = '';

  try {
    if (!S.domain) {
      const ok = await loadDomain();
      if (!ok) {
        setStatus('running', '首次运行：准备计算域…', 3);
        await api('/api/domain/prepare', { method: 'POST' });
        await loadDomain();
      }
    }
    const data = await api('/api/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        wind_speed: speed,
        wind_direction: direction,
        ref_wind_height: syncRefHeight(),
        profile_type: S.profile.type,
        profile_points: S.profile.type === 'user' ? S.profile.points : null,
        horizontal_res: S.params.res,
        vertical_res: S.params.dz,
        height_cap: S.params.cap,
      }),
    });
    S.jobId = data.job.job_id;
    S.activeJobId = data.job.job_id;      // 进行中的任务（与"正在显示的结果"分开）
    S.job = data.job;
    if (data.job.status === 'done') {
      await onJobFinished(data.job);
    } else {
      setStatus('running', data.job.stage || '排队中', data.job.progress || 0);
      scrollToStatus();
      startPolling();
    }
  } catch (e) {
    setStatus('failed', '提交失败：' + e.message, 0);
  } finally {
    $('run').disabled = false;
  }
}

/* 进度区贴在「开始计算」下面（2026-10-29 挪过去的）：提交后把它滚进视野，
 * 否则窗口一矮，点了按钮屏幕上看不到任何变化（那块正好在折叠线以下）。 */
function scrollToStatus() {
  const el = $('status');
  if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
}

function startPolling() {
  if (S.pollTimer) clearInterval(S.pollTimer);
  S.pollTimer = setInterval(pollJob, 1500);
  pollJob();
}

async function pollJob() {
  if (!S.activeJobId) return;
  try {
    const job = await api('/api/jobs/' + S.activeJobId);
    S.job = job;
    if (job.status === 'running' || job.status === 'queued') {
      setStatus('running', job.stage || '计算中', job.progress || 0, job);
    } else if (job.status === 'done') {
      clearInterval(S.pollTimer); S.pollTimer = null;
      S.activeJobId = null;
      await onJobFinished(job);
    } else if (job.status === 'cancelled') {
      clearInterval(S.pollTimer); S.pollTimer = null;
      S.activeJobId = null;
      setStatus('cancelled', '已取消：' + (job.stage || '用户中断'), job.progress || 0, job);
      $('cache-hint').textContent =
        '已中断，未产生结果（半成品不会进缓存）；重新点「开始计算」会从头算。';
    } else {
      clearInterval(S.pollTimer); S.pollTimer = null;
      S.activeJobId = null;
      setStatus('failed', '计算失败：' + (job.error || '未知错误'), 0, job);
      $('log-wrap').classList.remove('hidden');
      renderLog(job.log_tail || []);
    }
  } catch (e) {
    setStatus('failed', '状态查询失败：' + e.message, 0);
  }
}

/* 取消计算：点一次变成"确认取消？"，3 秒内再点一次才真的取消（避免误触）。
 * 计算要跑 30–40 分钟且没有中间检查点，所以取消是**丢弃式中断**：
 * 后端会杀掉整棵子进程树（runner 内部还有 JVM），半成品不进缓存。 */
let cancelArmed = 0;
async function cancelJob() {
  const btn = $('cancel');
  if (!S.activeJobId) return;
  if (!cancelArmed) {
    cancelArmed = Date.now();
    btn.textContent = '确认取消？（再点一次）';
    btn.classList.add('confirming');
    setTimeout(() => {
      if (Date.now() - cancelArmed >= 2900) {
        cancelArmed = 0;
        btn.textContent = '取消计算';
        btn.classList.remove('confirming');
      }
    }, 3000);
    return;
  }
  cancelArmed = 0;
  btn.textContent = '正在中断…';
  btn.disabled = true;
  btn.classList.remove('confirming');
  try {
    const data = await api('/api/jobs/' + S.activeJobId + '/cancel', { method: 'POST' });
    S.job = data.job || S.job;
    S.activeJobId = null;
    if (S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = null; }
    setStatus('cancelled', '已取消：' + (data.message || '用户中断'),
              (S.job && S.job.progress) || 0, S.job);
    $('cache-hint').textContent =
      '已中断，未产生结果（半成品不会进缓存）；重新点「开始计算」会从头算。';
  } catch (e) {
    setStatus('failed', '取消失败：' + e.message, 0);
    if (S.pollTimer) pollJob();
  } finally {
    btn.textContent = '取消计算';
    btn.disabled = false;
  }
}

async function onJobFinished(job) {
  S.job = job;
  S.jobId = job.job_id;          // 现在显示的是这个任务的结果
  S.activeJobId = null;
  setStatus('done', '计算完成', 100, job);
  $('s-time').textContent = fmtTime(job.elapsed_s);
  updateMeshLabel(job.horizontal_res);

  if (S.jobId && S.mapReady) {
    await loadResultInto3D();
  } else if (S.jobId) {
    // 3D 视图未就绪时也把统计与图例填上
    try {
      const base = '/api/results/' + S.jobId;
      const legend = await api(base + '/legend');
      S.legend = legend.levels;
      const meta = await api(base + '/gridmeta');
      renderStats(meta);
      renderLegend(legend.levels);
      $('s-gf').textContent = legend.gust_factor;
    } catch (e) { /* 忽略 */ }
  }

  const cached = (job.stage || '').indexOf('缓存') >= 0;
  $('cache-hint').textContent = cached
    ? '该风况此前已计算过，本次为缓存命中。'
    : '同参数再次提交将命中缓存。';
}

function setStatus(kind, text, pct, job) {
  $('status').className = 'status ' + kind;
  $('status-text').textContent = text;
  $('progress-bar').style.width = Math.max(0, Math.min(100, pct || 0)) + '%';
  // 取消按钮只在任务进行中（排队/运行）出现
  const btn = $('cancel');
  if (kind === 'running') {
    btn.classList.remove('hidden');
  } else {
    btn.classList.add('hidden');
    btn.classList.remove('confirming');
    btn.textContent = '取消计算';
    cancelArmed = 0;
  }
  if (job) {
    $('status-meta').textContent = '已用时 ' + fmtTime(job.elapsed_s)
      + (job.progress ? ' ｜ ' + fmt(job.progress, 0) + '%' : '');
    if (job.log_tail && job.log_tail.length) {
      $('log-wrap').classList.remove('hidden');
      renderLog(job.log_tail);
    }
  } else {
    $('status-meta').textContent = '';
  }
}

function renderLog(lines) {
  const el = $('log');
  el.textContent = lines.slice(-60).join('\n');
  el.scrollTop = el.scrollHeight;
}

/* ------------------------------------------------------------------ 计算域 */
/** 域面板默认收起（用户 2026-10-28 要求删掉那段小字）；只有"没准备好"时才露出来给按钮。 */
function showDomainPanel(show) {
  const p = $('domain-panel');
  if (p) p.classList.toggle('hidden', !show);
}

async function loadDomain() {
  try {
    const data = await api('/api/domain');
    if (!data.ready) {
      showDomainPanel(true);
      $('domain-info').innerHTML = data.preparing
        ? '正在准备计算域…'
        : '计算域尚未准备。';
      $('prepare').classList.toggle('hidden', !!data.preparing);
      if (data.preparing) setTimeout(loadDomain, 2500);
      return false;
    }
    const d = data.domain;
    S.domain = d;
    // 域信息到手后再设"封顶滑杆"的上限（= 本区最高建筑），否则只能拿到默认值
    setCapRange();
    $('prepare').classList.add('hidden');
    showDomainPanel(false);        // 域已就绪 → 面板收起，不再显示那段小字
    return true;
  } catch (e) {
    showDomainPanel(true);
    $('domain-info').textContent = '读取失败：' + e.message;
    return false;
  }
}

/* ------------------------------------------------------------------ 悬停 */
function bindHover() {
  const host = $('map-wrap');
  host.addEventListener('mousemove', (ev) => {
    if (!S.mapReady) return;
    const r = host.getBoundingClientRect();
    const px = ev.clientX - r.left;
    const py = ev.clientY - r.top;
    // 倒伏点位优先（它画在最上层，且比风场格子更需要精确读数）
    const tree = Map3D.pickTree ? Map3D.pickTree(px, py) : null;
    if (tree) {
      showTreeHover(tree, px, py);
      return;
    }
    const hit = Map3D.pickAt(px, py);
    if (!hit) { $('hover-info').classList.add('hidden'); return; }
    showHover(hit.gust, hit.hws, px, py);
  });
  host.addEventListener('mouseleave', () => {
    $('hover-info').classList.add('hidden');
  });
}

function showHover(gust, hws, x, y) {
  const el = $('hover-info');
  const color = colorForGust(gust, S.legend);
  const lv = levelName(gust, S.legend);
  el.innerHTML = '格内风速 <b>' + fmt(hws, 2) + '</b> m/s'
    + ' ｜ 阵风 <b>' + fmt(gust, 2) + '</b> m/s'
    + ' ｜ <span style="color:' + color + '">' + lv + '</span>';
  el.classList.remove('hidden');
  placeHover(el, x, y);
}

/* 悬停到倒伏点位时的浮窗：日期 / 地址 / 树种 / 规格 / 处理方 */
function showTreeHover(t, x, y) {
  const el = $('hover-info');
  const parts = [];
  if (t.date) parts.push('<b>' + t.date + '</b>');
  if (t.species) parts.push('树种 ' + t.species + (t.spec ? '（' + t.spec + '）' : ''));
  if (t.n > 1) parts.push(t.n + ' 棵');
  el.innerHTML = '<span class="tree-tag">历史倒伏点</span> ' + parts.join(' ｜ ')
    + '<div class="tree-addr">' + (t.addr || '（无地址）') + '</div>'
    + '<div class="tree-sub">' + [t.zone, t.handler, t.note]
        .filter(Boolean).join(' · ') + '</div>';
  el.classList.remove('hidden');
  placeHover(el, x, y);
}

function placeHover(el, x, y) {
  const r = $('map-wrap').getBoundingClientRect();
  el.style.left = Math.min(Math.max(10, x + 16), Math.max(10, r.width - 300)) + 'px';
  el.style.top = Math.max(10, Math.min(y - 8, r.height - 50)) + 'px';
}

function colorForGust(g, levels) {
  let col = '#2c7bb6';
  for (const lv of levels) if (g >= lv.min_gust) col = lv.color;
  return col;
}

function levelName(g, levels) {
  let nm = '低';
  for (const lv of levels) if (g >= lv.min_gust) nm = lv.name;
  return nm;
}

/* ------------------------------------------------------------------ 启动 */
/* -------------------------------------------------------------- 出图工作台
 * 2026-11-03：结果面板 → 「出图」→ 全屏工作台（风速图 / 风险区域图）。
 * 为什么不做独立页面：令牌只存在内存里（window.LWAuth），新开标签页拿不到，
 * 又不想把 token 塞进 URL。所以做成站内覆盖层，figure.js / figure.css 懒加载。
 */
const ASSET_V = (() => {
  const s = document.querySelector('script[src*="app.js"]');
  const m = s && s.src.match(/[?&]v=([^&]+)/);
  return m ? m[1] : '0';
})();

function loadFigureAssets() {
  if (window.LWFigure) return Promise.resolve();
  return new Promise((resolve, reject) => {
    if (!document.querySelector('link[data-figure]')) {
      const l = document.createElement('link');
      l.rel = 'stylesheet';
      l.href = '/static/figure.css?v=' + ASSET_V;
      l.dataset.figure = '1';
      document.head.appendChild(l);
    }
    const sc = document.createElement('script');
    sc.src = '/static/figure.js?v=' + ASSET_V;
    sc.onload = () => resolve();
    sc.onerror = () => reject(new Error('figure.js 加载失败'));
    document.body.appendChild(sc);
  });
}

/* -------------------------------------------------------------- 使用说明
 * 2026-11-11：顶栏「使用说明」→ 全屏说明（计算逻辑 / 输入参数 / 可信度）。
 * 与出图工作台同一套懒加载：首次点击才拉 help.js + help.css，版本号跟随 ASSET_V。
 * 说明正文在 help.js 里（约 30 KB），index.html 只留一个按钮。
 */
function loadHelpAssets() {
  if (window.LWHelp) return Promise.resolve();
  return new Promise((resolve, reject) => {
    if (!document.querySelector('link[data-help]')) {
      const l = document.createElement('link');
      l.rel = 'stylesheet';
      l.href = '/static/help.css?v=' + ASSET_V;
      l.dataset.help = '1';
      document.head.appendChild(l);
    }
    const sc = document.createElement('script');
    sc.src = '/static/help.js?v=' + ASSET_V;
    sc.onload = () => resolve();
    sc.onerror = () => reject(new Error('help.js 加载失败'));
    document.body.appendChild(sc);
  });
}

function bindHelp() {
  const btn = $('btn-help-top');
  if (!btn) return;
  btn.addEventListener('click', async () => {
    const old = btn.textContent;
    btn.disabled = true; btn.textContent = '打开中…';
    try {
      await loadHelpAssets();
      window.LWHelp.open();
    } catch (e) {
      alert('使用说明加载失败：' + e.message);
    } finally {
      btn.disabled = false; btn.textContent = old;
    }
  });
}

function bindFigure() {
  const btns = [$('btn-figure'), $('btn-figure-top')].filter(Boolean);
  if (!btns.length) return;
  btns.forEach((btn) => btn.addEventListener('click', async () => {
    if (!S.jobId) { alert('还没有可出图的结果，请先计算或从历史记录里选一条'); return; }
    const old = btn.textContent;
    btn.disabled = true; btn.textContent = '打工作台…';
    try {
      await loadFigureAssets();
      window.LWFigure.open(S.jobId, 'wind');
    } catch (e) {
      alert('出图工作台加载失败：' + e.message);
    } finally {
      btn.disabled = false; btn.textContent = old;
    }
  }));
}

async function boot() {
  bindNav();
  bindControls();
  bindHover();
  bindFigure();
  bindHelp();
  bindProfile();
  bindPasswordChange();

  HistoryPanel.init(async (item) => {
    if (!item.job_id) return;
    console.info('[history] 选中', item.job_id, item.wind_direction,
                 item.wind_speed);
    S.jobId = item.job_id;
    // 同步侧栏控件，让用户知道当前显示的是哪一档风况
    $('speed').value = item.wind_speed;
    $('speed-range').value = item.wind_speed;
    $('direction').value = item.wind_direction;
    $('direction').dispatchEvent(new Event('input'));
    $('speed').dispatchEvent(new Event('input'));
    setRefHeight(item.ref_wind_height);
    // 恢复风廓线类型（历史里只记类型；user 的点表不入历史，需重新填写才能重算）
    if ($('profile-type') && item.profile_type) {
      $('profile-type').value = item.profile_type;
      syncProfileUI();
    }
    $('s-time').textContent = fmtTime(item.elapsed_s);
    setStatus('done', '历史结果：' + dirName(item.wind_direction)
      + ' ' + item.wind_speed + ' m/s' + hSuffix(item.ref_wind_height), 100, null);

    // 切回「当前风场」页 —— 否则地图在隐藏的容器里，画出来也看不到
    const curTab = document.querySelector('.nav-tab[data-view="current"]');
    if (curTab) curTab.click();

    if (!S.mapReady) {
      setNote('3D 视图尚未就绪，正在重新初始化…');
      await reinitMap();
    }
    await loadResultInto3D();
  });

  try {
    S.health = await api('/api/health');
    S.basemaps = (S.health.basemaps && S.health.basemaps.length)
      ? S.health.basemaps
      : [{ id: 'none', name: '无底图', type: 'none' }];
    S.basemapIndex = 0;
    renderBasemaps();
    // 【S4 · 2026-10-27】页脚"建筑高度封顶"改成**跟随服务端配置**，
    //   避免再出现"页面写 90 m、实际 150 m"的旧文案。
    if (S.health.height_cap) {
      const capEl = document.getElementById('cap-note');
      if (capEl) capEl.textContent = String(S.health.height_cap);
    }
    if (!S.health.buildings_exists) {
      setNote('未找到建筑数据：' + S.health.buildings_file);
    }
    if (!S.health.amap_configured) {
      setNote('未配置高德 Key（环境变量 LW_AMAP_KEY），当前为无底图模式。');
    }
  } catch (e) {
    setNote('无法连接服务端：' + e.message);
  }

  await loadDomain();
  await restoreLastResult();
  await resumeRunningJob();
  await reinitMap();
}

/* 若服务端还有排队/运行中的任务，恢复轮询。
 * 计算要 30–40 分钟，用户很可能刷新页面 —— 没有这一步，刷新之后就看不到
 * 进度、也没法点取消，只能干等它跑完。 */
async function resumeRunningJob() {
  try {
    const data = await api('/api/jobs');
    const items = data.jobs || [];
    const isLive = (j) => j.status === 'running' || j.status === 'queued';
    // 提交非 10 m/s 时会有两条任务：10 m/s 参考档（running）+ 派生档（queued）。
    // **必须优先恢复派生档**，否则参考档一算完就把 S.jobId 设成它，
    // 屏幕上显示的是 10 m/s 的结果，而不是用户请求的风速（2026-11-04 修）。
    const live = items.find((j) => isLive(j) && j.derived_from)
      || items.find(isLive);
    if (!live) return;
    // 注意：这里只设置**进行中任务**的 id，不要去动 S.jobId ——
    // 那是"当前正在显示的结果"，改了会让页面去加载一个还没产出结果的任务
    // （实测会报 grid HTTP 404）。
    S.activeJobId = live.job_id;
    S.job = live;
    setStatus('running', live.stage || '计算中', live.progress || 0, live);
    scrollToStatus();
    startPolling();
    console.info('[boot] 恢复进行中的任务', live.job_id, live.status);
  } catch (e) {
    console.warn('[boot] 恢复进行中任务失败', e);
  }
}

/* 启动时自动恢复最近一次已完成的结果。
 *
 * 为什么需要：计算要几十分钟，用户很可能关掉页面等、或者服务重启过。
 * 没有这一步，重新打开页面就"什么都没有"，看起来像功能坏了。
 */
async function restoreLastResult() {
  try {
    const hist = await api('/api/history');
    const items = hist.items || [];
    if (!items.length) {
      console.info('[boot] 没有历史结果可恢复');
      return;
    }
    const last = items[0];
    if (!last.job_id) return;
    S.jobId = last.job_id;
    $('speed').value = last.wind_speed;
    $('speed-range').value = last.wind_speed;
    $('direction').value = last.wind_direction;
    $('direction').dispatchEvent(new Event('input'));
    $('speed').dispatchEvent(new Event('input'));
    // 恢复上次的 分辨率 / dz / 封顶，并让"预计耗时"和"每个方格"跟着一致
    if (last.horizontal_res) S.params.res = last.horizontal_res;
    if (last.vertical_res) S.params.dz = last.vertical_res;
    if (last.height_cap) S.params.cap = last.height_cap;
    setRefHeight(last.ref_wind_height);
    if ($('profile-type') && last.profile_type) {
      $('profile-type').value = last.profile_type;
      syncProfileUI();
    }
    syncSegmentUI();
    updateMeshLabel(last.horizontal_res);
    syncEstimate();
    $('s-time').textContent = fmtTime(last.elapsed_s);
    setStatus('done', '已载入最近结果：' + dirName(last.wind_direction)
      + ' ' + last.wind_speed + ' m/s' + hSuffix(last.ref_wind_height), 100, null);
    console.info('[boot] 已恢复最近结果', last.job_id);
  } catch (e) {
    console.warn('[boot] 恢复历史失败', e);
  }
}

/* ------------------------------------------------------------------ 启动
 * 会话令牌只存在内存里（用户 2026-10-29 要求：**刷新页面 / 关掉页面都要重新登录**），
 * 所以每次加载页面必然是"未登录"，直接起登录页：
 *   · 登录成功的那一刻就开始 boot()，2 秒转场放完正好接着用
 *     （地图/风场/建筑都在后台加载）；
 *   · 令牌不写 cookie、不写 localStorage —— 页面一重载就没了，这是故意的。 */
function showApp() {
  document.body.classList.remove('pre-auth');
}

function dropLoginScreen() {
  document.body.classList.remove('login-open');
  const scr = document.getElementById('login-screen');
  if (scr) scr.remove();
  const black = document.getElementById('login-black');
  if (black) black.remove();
}

async function start() {
  if (!window.LoginScreen) {          // 登录模块没加载出来 → 兜底直接进首页
    console.warn('[boot] 登录模块缺失，跳过登录');
    showApp();
    dropLoginScreen();
    await boot();
    return;
  }
  let booted = false;
  LoginScreen.init({
    onLogin: () => {                  // 登录成功：先放首页出来，再并行加载
      showApp();
      if (booted) return;
      booted = true;
      boot().catch((e) => console.warn('[boot] 转场期间加载失败', e));
    },
  });
  console.info('[boot] 等待登录（刷新/重开页面都要重新登录）');
}

document.addEventListener('DOMContentLoaded', start);

/* 调试出口：控制台可用 `App.debug()` 拿到底图/渲染器做对齐与性能体检
 * （例如 `App.debug().Map3D.debugAlign()` 看格子与底图的投影误差）。
 * 只挂一个只读引用，不影响任何业务逻辑。 */
window.App = {
  get state() { return S; },
  get Map3D() { return Map3D; },
  api: api,
  dirName: dirName,
  debug: () => ({ Map3D: Map3D, state: S, viewport: Map3D.debug().viewport }),
};
