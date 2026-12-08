/* =========================================================================
 * Liwan District Gale Risk Map · main logic
 *
 * Render architecture
 * -------------------
 *   · Basemap: AMap JS API (GCJ-02), **optional** — the app works even if it fails to load
 *   · Wind grid + buildings: own Mercator projection + Canvas 2D drawing, **no basemap dependency**
 *   · Coordinate alignment: with the AMap basemap, apply the backend's per-row/per-column GCJ offset table;
 *     without a basemap use WGS84 directly (measured Liwan GCJ offset ≈ 622 m; uncorrected it is off by half a block)
 *
 * Why AMap instead of OSM
 * -----------------------
 * OSM tiles are unreliable to reach from mainland China networks; and the building vectors already come from AMap (native GCJ-02),
 * so an AMap basemap aligns naturally and the buildings need no second coordinate conversion.
 * ========================================================================= */

'use strict';

/* Badge refresh throttle: the render callback may fire every frame, no need to write the DOM each time */
let lastBadgeAt = 0;

/* **Do not** re-fit the view on the first result load after switching the basemap:
 * the viewing position the user has already adjusted must be kept (seamless switch with/without basemap). */
let keepViewOnce = false;

/* -------------------------------------------------------------- Constants */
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

/* ------------------------------------------------------------------ State */
const S = {
  health: null,
  domain: null,
  jobId: null,          // job whose result is **currently displayed**
  activeJobId: null,    // job **queued/running** right now (distinct from the above: it has no result yet)
  job: null,
  pollTimer: null,
  basemaps: [],
  basemapIndex: 0,
  mapReady: false,
  legend: [],
  directionDeg: 180,       // wind direction (decimal degrees); DMS mode and the needle both derive from it
  // calculation params (2026-10-28): horizontal resolution / vertical resolution / height cap
  params: { res: 15, dz: 3, cap: 150 },
  // wind profile (2026-11-18): power (default) / urban / user; points only matter for user
  profile: { type: 'power', points: null },
  estimate: null,
  estTimer: null,
};

const $ = (id) => document.getElementById(id);

/* ------------------------------------------- Reference wind height (2026-11-12)
 * Engine side calls it z_ref: power-law profile V(z) = V_ref·(z/z_ref)^p. Once the reference height changes,
 * the 1.5 m wind speed behind the same "wind speed" changes too (e.g. 10 m/s @50 m is clearly lower than @10 m).
 * Allowed 1–500 m, rounded; the server validates it once more (0.5–500).
 */
function readRefHeight() {
  const el = $('ref-height');
  let v = parseFloat(el && el.value);
  if (!isFinite(v)) v = 10;
  return Math.round(Math.min(500, Math.max(1, v)));
}

/** Clamp the input back to 1–500, sync the "wind speed (at N m)" title, return the current value */
function syncRefHeight() {
  const v = readRefHeight();
  const el = $('ref-height');
  if (el && String(v) !== el.value) el.value = String(v);
  const lab = $('ref-h-label');
  if (lab) lab.textContent = String(v);
  return v;
}

/** For restoring history / the last result: write the value first, then sync */
function setRefHeight(v) {
  const el = $('ref-height');
  if (!el) return;
  const n = parseFloat(v);
  el.value = String(isFinite(n) ? Math.round(Math.min(500, Math.max(1, n))) : 10);
  syncRefHeight();
}

/** Status text suffix: add a note when the reference height is not the default 10 m, so a wind speed is never shown without its height */
function hSuffix(h) {
  const v = parseFloat(h);
  if (!isFinite(v) || Math.abs(v - 10) < 1e-6) return '';
  return ' · 参考高度 ' + (+v.toFixed(2)) + ' m';
}

/* =========================================================================
 * Wind profile (2026-11-18)
 *   power: power law (default)  urban: urban canopy exponent  user: user-defined table
 *   A user profile is **absolute wind speed**, URock ignores the input wind speed ⇒ the hint must say so.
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

/* ------------------------------------------------------ Floating table dialog */
let pmRows = [];          // rows being edited [{z, v}]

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
        // ↓/↑ move within the column, Enter goes to the next row in the same column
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

/** Paste two columns copied straight from Excel: multiple rows/tabs → bulk fill */
function pmPaste(ev, ri, ci) {
  const dt = ev.clipboardData || window.clipboardData;
  const text = dt && dt.getData('text');
  if (!text || !/[\t\n]/.test(text)) return;      // single-value paste falls through to the browser default
  ev.preventDefault();
  const lines = text.replace(/\r/g, '').split('\n').filter((s) => s.trim() !== '');
  lines.forEach((line, k) => {
    const parts = line.split(/[\t,;]+/).map((s) => s.trim());
    const cols = ci === 0 ? [parts[0], parts[1]] : [parts[0], parts[1]];
    // target row = current row + k (with ci=1 still fill both columns in order, to avoid a gap in one column)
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

/** Save: validate → write into S.profile.points (**only this enables the profile**) */
function pmSave() {
  const pts = [];
  for (let i = 0; i < pmRows.length; i++) {
    const zs = String(pmRows[i].z).trim();
    const vs = String(pmRows[i].v).trim();
    if (zs === '' && vs === '') continue;          // skip empty rows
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

/* ---------------- xlsx parsing: zip (central directory + deflate-raw) + sheet XML ---------------- */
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
  // shared strings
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
    if (text.includes('\uFFFD')) {                 // not UTF-8, retry as GBK (Chinese CSV exported from Excel)
      try { text = new TextDecoder('gbk').decode(buf); } catch (e) { /* ignore */ }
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
  // click the overlay to close (clicks inside the dialog do not close)
  const m = $('profile-modal');
  if (m) m.addEventListener('mousedown', (ev) => { if (ev.target === m) pmClose(); });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && m && !m.classList.contains('hidden')) { pmClose(); }
  });
}


/* ============================== Change password (2026-11-25) ==============================
 * Self-service change: old password + new password strength check required; on success the server bumps that account's `pv` by one,
 * tokens on other pages/devices die immediately; this page gets a new token, no re-login needed.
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

/* ------------------------------------- Calculation params and estimated time */
// 【2026-10-28】three sliders (horizontal resolution 5–20 m / vertical resolution 2–10 m / cap 90–district max, step 10 m)
// + estimated duration. Estimation goes through the backend /api/estimate (calibrated on measured points at 20/15/10 m); the frontend only displays it.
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
  // cap upper bound = tallest building in the district (max_height_original in domain.json)
  setCapRange();
}

/** Reflect S.params onto the three sliders and their numbers (used at startup / when restoring history). */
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

/** Range of the cap slider: 90 ~ original tallest building in the district (step 10 m).
 *  【2026-10-29】the small print under the slider ("adjustable 90–270 m… the cap only applies to
 *   this run") was removed at the user's request; the slider itself still caps at the district's tallest building. */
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
    // 【2026-10-28】"over-limit submission blocked" was removed at the user's request:
    // exceeding the suggested memory/time only shows an **orange warning** (written into warn); the "Start calculation" button stays clickable.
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

/* ------------------------------------------------------------------ Utils */
async function api(path, options) {
  // the token lives only in memory (see LWAuth in login.js): attach Authorization manually on every request
  const opts = Object.assign({}, options || {});
  const auth = (window.LWAuth && LWAuth.headers()) || {};
  if (auth.Authorization) {
    opts.headers = Object.assign({}, opts.headers || {}, auth);
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && path !== '/api/login') {
    // session invalid (token gone/expired): go back to the login screen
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

/** Readable direction form: whole degrees print as 330°, fractional values add minutes (330° 12′). */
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

/* ------------------------------------------------------------- Navigation */
function bindNav() {
  document.querySelectorAll('.nav-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      const view = tab.dataset.view;
      document.querySelectorAll('.nav-tab')
        .forEach((t) => t.classList.toggle('active', t === tab));
      document.querySelectorAll('.view').forEach((v) => {
        v.classList.toggle('hidden', !v.classList.contains('view-' + view));
      });
      // The main sidebar (current wind field) must collapse on the history page — otherwise it keeps its space,
      // making the "History" page look like it did not switch.
      const main = $('sidebar');
      if (main) main.classList.toggle('hidden', view !== 'current');
      if (view === 'history') HistoryPanel.load();
      // the 3D canvas needs its size recalculated
      setTimeout(() => window.dispatchEvent(new Event('resize')), 80);
    });
  });
}

/* --------------------------------------------------------------- Controls */
function bindControls() {
  const speedRange = $('speed-range');
  const speedNum = $('speed');
  const dirNum = $('direction');
  const needle = $('needle');

  function syncSpeed(v) { $('beaufort').textContent = beaufort(v); }

  // ---- wind direction: decimal degrees / DMS dual mode, always stored in S.directionDeg ----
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

  /** Write back every representation: S, needle, direction name, and (by mode) the other input group. */
  function applyDirection(deg, opts) {
    const d = norm360(deg);
    S.directionDeg = d;
    // The needle is **a full line through the center**: its axis = from-direction ↔ to-direction.
    //   rotate(d) points one end of the line at the from-direction d, so the other end (with the arrow) points at d+180 = to-direction.
    // 【2026-10-30 fix】it used to be rotate(180 - d): that mirrors the direction about the north-south axis,
    //   so 0°/180° (north/south wind) happened to be right, while 90°/270° (east/west wind) pointed to the opposite side.
    needle.style.transform = 'rotate(' + d + 'deg)';
    // Spell out "from where to where" to avoid the ambiguity of a needle pointing S for a north wind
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
      if (ss === 60) {  // seconds carry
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
  // init: write the defaults into both input groups + the needle
  applyDirection(parseFloat(dirDec.value) || 0);

  // reference wind height (2026-11-12): typing syncs the height number in the title
  const refHEl = $('ref-height');
  if (refHEl) {
    refHEl.addEventListener('input', syncRefHeight);
    refHEl.addEventListener('change', syncRefHeight);
    syncRefHeight();
  }

  // calculation params (added 2026-10-28: horizontal/vertical resolution + cap; changes auto-refresh the estimate)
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

/* -------------------------------------------------------------------- Map */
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
      preserveView: true,          // seamless switch: keep the current view, do not reset
      onStatus: (msg) => console.info('[map]', msg),
    });
    keepViewOnce = true;
    S.mapReady = ok;
    if (ok) {
      Map3D.setLegend(S.legend);
      // refresh the badge after each drawn frame: a 500 ms throttle is enough while interacting,
      // but **the frame right after interaction ends must refresh**, otherwise the badge stops at an intermediate low-detail number.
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

/* Tell the user the current render state explicitly, so "nothing shows and no idea why" cannot happen */
function reportRenderMode() {
  const inf = Map3D.info();
  const errs = inf.errors || [];
  const badge = $('render-badge');
  const text = $('rb-text');

  if (errs.length) {
    setNote('底图加载失败，已切换为无底图模式（风场与建筑照常显示）：'
            + errs.join('；'));
  } else if (inf.softwareGL) {
    // Measured while dragging: 65% of the main thread goes to AMap's own 3D rendering; once the browser falls back
    // to software rendering this gets several times slower. This note is an actionable hint for the user, not an excuse.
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
      // "0 drawn" must not be reported when the user turned the wind layer off — that is normal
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

/* Historical tree-fall points (static data: shp → build_trees.py → static/trees_points.json)
 * CRS: the source shp is EPSG:4526 (same system as the engine); the JSON already holds WGS84 lon/lat,
 * and map3d adds the GCJ-02 offset at draw time so it fits the AMap basemap. */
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

/* ----------------------------------------------------------- Result loading */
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

    // the domain and wind data are already GCJ-02 (same datum as the AMap basemap),
    // so **no** WGS84→GCJ conversion happens here (see the useGcj notes in map3d.js).
    // the first load after a basemap switch keeps the view the user adjusted instead of re-fitting.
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
  // ordered high to low; the top level has only a lower bound (≥ 24), the rest use "this level's lower bound – previous level's lower bound".
  // the old code printed "≥ 0" for the lowest level — that equals "everything" and was wrong.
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

  // bottom-left "each cell = ? m": follow the real grid of this result (resolution is now optional)
  const mesh = st.cell_size_m
    || (meta.raster_from_fgb && meta.raster_from_fgb.cell_size_m)
    || (S.job && S.job.horizontal_res);
  if (mesh) updateMeshLabel(mesh);

  // Level ratios come from two paths:
  //   · /meta       -> level_ratio at top level (return value of render_risk_png)
  //   · /gridmeta   -> level_ratio inside stats (return value of export_cell_grid)
  // Past incident (fixed 2026-09-28): reading only the top level let /gridmeta overwrite the stats with an empty object,
  // so the bottom-left "level area share / high-risk area share" always showed 0.0%.
  const levelRatio = meta.level_ratio || (meta.stats && meta.stats.level_ratio) || {};
  const high = (levelRatio['高'] || 0) + (levelRatio['很高'] || 0)
             + (levelRatio['极高'] || 0);
  $('s-high').textContent = (high * 100).toFixed(1);

  const box = $('level-bars');
  box.innerHTML = '';
  const order = ['极高', '很高', '高', '中', '低'];
  const colorOf = { '极高': '#d7191c', '很高': '#fdae61', '高': '#ffffbf',
                    '中': '#abd9e9', '低': '#2c7bb6' };
  // Count with per-level thresholds (prefer the backend's level_ratio when provided)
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

  // Shielding note (2026-10-28: this small print was removed on request, only the statistics remain)
}

/* ------------------------------------------------------------------ Submit */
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

/* The progress block sits below the "Start calculation" button (moved there 2026-10-29): scroll it into view after submitting,
 * otherwise on a short window clicking the button changes nothing visible (that block sits just below the fold). */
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

/* Cancel: the first click turns into "Confirm cancel?", a second click within 3 s really cancels (mis-click guard).
 * A run takes 30–40 minutes with no intermediate checkpoint, so cancel is a **discarding abort**:
 * the backend kills the whole child process tree (the runner contains a JVM), and partial output never enters the cache. */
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
  S.jobId = job.job_id;          // this job's result is now what is displayed
  S.activeJobId = null;
  setStatus('done', '计算完成', 100, job);
  $('s-time').textContent = fmtTime(job.elapsed_s);
  updateMeshLabel(job.horizontal_res);

  if (S.jobId && S.mapReady) {
    await loadResultInto3D();
  } else if (S.jobId) {
    // fill in stats and legend even when the 3D view is not ready
    try {
      const base = '/api/results/' + S.jobId;
      const legend = await api(base + '/legend');
      S.legend = legend.levels;
      const meta = await api(base + '/gridmeta');
      renderStats(meta);
      renderLegend(legend.levels);
      $('s-gf').textContent = legend.gust_factor;
    } catch (e) { /* ignore */ }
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
  // the cancel button appears only while a job is active (queued/running)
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

/* ------------------------------------------------------------------- Domain */
/** The domain panel is collapsed by default (the small print was removed at the user's request, 2026-10-28); it only reveals the button when "not ready". */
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
    // set the cap slider's upper bound (= tallest building in the district) only after the domain info arrives; otherwise only the default is available
    setCapRange();
    $('prepare').classList.add('hidden');
    showDomainPanel(false);        // domain ready → collapse the panel, no more small print
    return true;
  } catch (e) {
    showDomainPanel(true);
    $('domain-info').textContent = '读取失败：' + e.message;
    return false;
  }
}

/* ------------------------------------------------------------------- Hover */
function bindHover() {
  const host = $('map-wrap');
  host.addEventListener('mousemove', (ev) => {
    if (!S.mapReady) return;
    const r = host.getBoundingClientRect();
    const px = ev.clientX - r.left;
    const py = ev.clientY - r.top;
    // tree-fall points first (they draw on top and need a more precise read than wind cells)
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

/* Tooltip when hovering a tree-fall point: date / address / species / spec / handler */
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

/* ------------------------------------------------------------------- Boot */
/* ------------------------------------------------------------ Figure workbench
 * 2026-11-03: result panel → "Figure" → fullscreen workbench (wind speed map / risk area map).
 * Why not a standalone page: the token lives only in memory (window.LWAuth), a new tab cannot get it,
 * and putting the token in the URL is not wanted. So it is an in-site overlay, with figure.js / figure.css loaded lazily.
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

/* --------------------------------------------------------------------- Help
 * 2026-11-11: top bar "Help" → fullscreen help (calculation logic / input parameters / confidence).
 * Same lazy loading as the figure workbench: help.js + help.css are fetched on first click, version follows ASSET_V.
 * The help body lives in help.js (about 30 KB); index.html keeps only a button.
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
    // sync the sidebar controls so the user knows which wind case is displayed
    $('speed').value = item.wind_speed;
    $('speed-range').value = item.wind_speed;
    $('direction').value = item.wind_direction;
    $('direction').dispatchEvent(new Event('input'));
    $('speed').dispatchEvent(new Event('input'));
    setRefHeight(item.ref_wind_height);
    // restore the profile type (history records the type only; a user point table is not stored, refill it to recompute)
    if ($('profile-type') && item.profile_type) {
      $('profile-type').value = item.profile_type;
      syncProfileUI();
    }
    $('s-time').textContent = fmtTime(item.elapsed_s);
    setStatus('done', '历史结果：' + dirName(item.wind_direction)
      + ' ' + item.wind_speed + ' m/s' + hSuffix(item.ref_wind_height), 100, null);

    // switch back to the "Current wind field" page — otherwise the map sits in a hidden container and draws invisibly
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
    // 【S4 · 2026-10-27】the footer "building height cap" now **follows the server config**,
    //   avoiding the old "page says 90 m, actual 150 m" mismatch.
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

/* If the server still has a queued/running job, resume polling.
 * A run takes 30–40 minutes and the user may well refresh the page — without this step, after a refresh there is no
 * progress and no way to cancel, only waiting for it to finish. */
async function resumeRunningJob() {
  try {
    const data = await api('/api/jobs');
    const items = data.jobs || [];
    const isLive = (j) => j.status === 'running' || j.status === 'queued';
    // Submitting a speed other than 10 m/s creates two jobs: the 10 m/s reference job (running) + derived job (queued).
    // **the derived job must be restored first**, otherwise once the reference job finishes it sets S.jobId,
    // and the screen shows the 10 m/s result instead of the speed the user requested (fixed 2026-11-04).
    const live = items.find((j) => isLive(j) && j.derived_from)
      || items.find(isLive);
    if (!live) return;
    // Note: set only the **active job** id here, never touch S.jobId —
    // that is "the result currently displayed"; changing it makes the page load a job that has not produced a result yet
    // (measured: it raises grid HTTP 404).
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

/* Auto-restore the most recent finished result at startup.
 *
 * Why: a run takes tens of minutes, the user may well close the page and wait, or the service may have restarted.
 * Without this step reopening the page shows "nothing", which looks like a broken feature.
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
    // restore the previous resolution / dz / cap and keep the "estimated time" and "each cell" labels consistent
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

/* ------------------------------------------------------------------- Boot
 * The session token lives only in memory (user request 2026-10-29: **refreshing or closing the page requires a fresh login**),
 * so every page load necessarily starts "logged out" and goes straight to the login screen:
 *   · boot() starts the moment login succeeds, so it is ready when the 2 s transition ends
 *     (map/wind/buildings all load in the background);
 *   · the token is written to no cookie and no localStorage — it is gone as soon as the page reloads, which is intentional. */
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
  if (!window.LoginScreen) {          // login module did not load → fall back to entering the app directly
    console.warn('[boot] 登录模块缺失，跳过登录');
    showApp();
    dropLoginScreen();
    await boot();
    return;
  }
  let booted = false;
  LoginScreen.init({
    onLogin: () => {                  // login ok: show the app first, then load in parallel
      showApp();
      if (booted) return;
      booted = true;
      boot().catch((e) => console.warn('[boot] 转场期间加载失败', e));
    },
  });
  console.info('[boot] 等待登录（刷新/重开页面都要重新登录）');
}

document.addEventListener('DOMContentLoaded', start);

/* Debug hook: in the console `App.debug()` exposes the basemap/renderer for alignment and performance checks
 * (e.g. `App.debug().Map3D.debugAlign()` shows the projection error between cells and the basemap).
 * Only a read-only reference is attached; no business logic is affected. */
window.App = {
  get state() { return S; },
  get Map3D() { return Map3D; },
  api: api,
  dirName: dirName,
  debug: () => ({ Map3D: Map3D, state: S, viewport: Map3D.debug().viewport }),
};
