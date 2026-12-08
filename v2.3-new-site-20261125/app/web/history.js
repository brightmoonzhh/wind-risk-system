/* =========================================================================
 * 历史记录面板
 *
 * 设计要点
 * --------
 * 历史条目**不保存完整风场**。因为风速对 URock 是线性缩放的：
 *   重现任意历史结果 = 按风向取预计算库中的场 × (风速 / 参考风速)
 * 所以每条历史只需记录「风向 + 风速 + 统计摘要 + 渲染缩略图」。
 *
 * 这样 100 条历史合计约 20 MB，而不是 100 × 105 MB = 10.5 GB。
 * ========================================================================= */

'use strict';

const HistoryPanel = (function () {
  const state = { items: [], onSelect: null };

  const $ = (id) => document.getElementById(id);

  /* 令牌只在内存里（见 login.js 的 LWAuth），这里的原生 fetch 也要手动带上。 */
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
        `共 ${state.items.length} 条（上限 100）`;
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
      // 参考高度（2026-11-12 起可调）：风速只有配上"对应多高"才有意义，
      // 老记录没有该字段时按默认 10 m 显示。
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
