/* =========================================================================
 * History panel
 *
 * Design notes
 * --------
 * History entries **do not store the full wind field**. Wind speed is a linear scaling for URock:
 *   reproduce any historical result = take the field for that direction from the precomputed library × (wind speed / reference wind speed)
 * So each history entry only records "wind direction + wind speed + stats summary + rendered thumbnail".
 *
 * This way 100 entries total about 20 MB, instead of 100 × 105 MB = 10.5 GB.
 * ========================================================================= */

'use strict';

const HistoryPanel = (function () {
  const state = { items: [], onSelect: null };

  const $ = (id) => document.getElementById(id);

  /* The token lives in memory only (see LWAuth in login.js), so the raw fetch here must attach it manually. */
  const authHeaders = () => (window.LWAuth ? LWAuth.headers() : {});

  function fmtTime(ts) {
    if (!ts) return '–';
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
         + `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtDur(s) {
    if (s === null || s === undefined) return '–';
    if (s < 60) return s.toFixed(0) + ' 秒';
    if (s < 3600) return (s / 60).toFixed(1) + ' 分';
    return (s / 3600).toFixed(2) + ' 小时';
  }

  function dirLabel(deg) {
    const names = ['北', '东北', '东', '东南', '南', '西南', '西', '西北'];
    return names[Math.round(((deg % 360) + 360) % 360 / 45) % 8] + '风';
  }

  async function load() {
    try {
      const r = await fetch('/api/history', { headers: authHeaders() });
      const data = await r.json();
      state.items = data.items || [];
      render();
      $('history-count').textContent =
        `共 ${state.items.length} 条`;
    } catch (e) {
      $('history-list').innerHTML =
        `<div class="hint">读取失败：${e.message}</div>`;
    }
  }

  function render() {
    const box = $('history-list');
    if (!state.items.length) {
      box.innerHTML = '<div class="hint">还没有历史记录。'
        + '完成一次计算后会自动出现在这里。</div>';
      return;
    }
    box.innerHTML = '';
    for (const it of state.items) {
      const el = document.createElement('div');
      el.className = 'history-item';
      const st = it.stats || {};
      const high = st.high_ratio !== undefined
        ? (st.high_ratio * 100).toFixed(1) + '%' : '–';
      // Reference height (adjustable since 2026-11-12): a wind speed is only meaningful together with
      // "measured at what height", so old records lacking the field fall back to the default 10 m.
      const refH = (it.ref_wind_height !== undefined && it.ref_wind_height !== null)
        ? Number(it.ref_wind_height) : 10;
      el.innerHTML =
        `<div class="hi-head">
           <span class="hi-wind">${dirLabel(it.wind_direction)}
             ${it.wind_speed.toFixed(1)} m/s</span>
           <span class="hi-time">${fmtTime(it.created_at)}</span>
         </div>
         <div class="hi-body">
           <span>参考高度 <b>${(+refH.toFixed(1))}</b> m</span>
           <span>阵风最大 <b>${st.gust_max != null ? st.gust_max.toFixed(1) : '–'}</b> m/s</span>
           <span>高风险 <b>${high}</b></span>
           <span>耗时 <b>${fmtDur(it.elapsed_s)}</b></span>
         </div>`;
      el.addEventListener('click', () => {
        document.querySelectorAll('.history-item')
          .forEach((x) => x.classList.remove('active'));
        el.classList.add('active');
        if (state.onSelect) state.onSelect(it);
      });
      box.appendChild(el);
    }
  }

  async function clearAll() {
    if (!confirm('确定清空全部历史记录？（不会删除已算好的风场文件）')) return;
    try {
      await fetch('/api/history', { method: 'DELETE', headers: authHeaders() });
      await load();
    } catch (e) {
      alert('清空失败：' + e.message);
    }
  }

  function init(onSelect) {
    state.onSelect = onSelect;
    $('history-refresh').addEventListener('click', load);
    $('history-clear').addEventListener('click', clearAll);
  }

  return { init, load, render, items: () => state.items };
})();
