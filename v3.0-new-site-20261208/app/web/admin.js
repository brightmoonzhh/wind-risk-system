/* Admin console (2026-12-04)
 * The token lives in memory only: the login page uses sessionStorage for a one-shot handoff,
 * and the admin page deletes it as soon as it is read.
 * So refreshing the page = no token = must log in again (2026-12-04 requirement).
 * Every request carries Authorization: Bearer <token>; the server additionally checks role=admin.
 */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var TOKEN = '';
  var ME = '';

  (function bootAuth() {
    try {
      var t = sessionStorage.getItem('lw.admin.handoff') || '';
      var u = sessionStorage.getItem('lw.admin.who') || '';
      if (t) { TOKEN = t; ME = u; }
      sessionStorage.removeItem('lw.admin.handoff');
      sessionStorage.removeItem('lw.admin.who');
    } catch (e) { /* private mode */ }
  })();

  function token() { return TOKEN; }
  function me() { return ME; }
  function setAuth(t, u) { TOKEN = t; ME = u || ''; $('who').textContent = u ? ('管理员：' + u) : ''; }
  function clearAuth() { TOKEN = ''; ME = ''; }

  function toast(msg, bad) {
    var el = $('toast');
    el.textContent = msg;
    el.className = 'toast' + (bad ? ' bad' : '');
    clearTimeout(el._t);
    el._t = setTimeout(function () { el.className = 'toast hidden'; }, 2600);
  }

  function api(path, opts) {
    opts = opts || {};
    var headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
    if (token()) headers.Authorization = 'Bearer ' + token();
    return fetch(path, {
      method: opts.method || 'GET',
      headers: headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (r.status === 401 || r.status === 403) {
          clearAuth();
          location.href = '/';
          throw new Error('登录已失效，请重新登录');
        }
        if (!r.ok || d.ok === false) throw new Error(d.error || d.message || ('HTTP ' + r.status));
        return d;
      });
    });
  }

  /* ---------------------------------------------------------------- dialog */
  function dialog(title, fields, onOk, okText, danger) {
    $('dlg-title').textContent = title;
    var body = $('dlg-body');
    body.innerHTML = '';
    (fields || []).forEach(function (f) {
      var wrap = document.createElement('div');
      wrap.className = 'field';
      var lab = document.createElement('label');
      lab.textContent = f.label;
      wrap.appendChild(lab);
      var input;
      if (f.type === 'select') {
        input = document.createElement('select');
        (f.options || []).forEach(function (o) {
          var op = document.createElement('option');
          op.value = o.value; op.textContent = o.text;
          input.appendChild(op);
        });
      } else {
        input = document.createElement('input');
        input.type = f.type || 'text';
        input.placeholder = f.placeholder || '';
      }
      input.id = 'f_' + f.name;
      if (f.value != null) input.value = f.value;
      wrap.appendChild(input);
      body.appendChild(wrap);
    });
    var ok = $('dlg-ok');
    ok.textContent = okText || '确定';
    ok.className = 'btn' + (danger ? ' danger' : '');
    $('dlg').classList.remove('hidden');
    var first = body.querySelector('input,select');
    if (first) first.focus();
    ok.onclick = function () {
      var vals = {};
      (fields || []).forEach(function (f) { vals[f.name] = $('f_' + f.name).value; });
      Promise.resolve(onOk(vals)).then(function () {
        $('dlg').classList.add('hidden');
      }).catch(function (e) { toast(e.message, true); });
    };
  }
  $('dlg-cancel').onclick = function () { $('dlg').classList.add('hidden'); };

  /* ------------------------------------------------------------ account management */
  function fmtTime(t) { return t ? String(t).replace('T', ' ').slice(0, 19) : '—'; }

  function loadUsers() {
    return api('/api/admin/users').then(function (d) {
      var body = $('users-body');
      if (!d.users.length) {
        body.innerHTML = '<tr><td colspan="5" class="empty">还没有账号</td></tr>';
        return;
      }
      body.innerHTML = '';
      d.users.forEach(function (u) {
        var tr = document.createElement('tr');
        tr.innerHTML =
          '<td class="mono">' + esc(u.user) + '</td>' +
          '<td class="role-' + u.role + '">' + (u.role === 'admin' ? '管理员' : '用户') + '</td>' +
          '<td class="mono">' + fmtTime(u.created_at) + '</td>' +
          '<td class="mono">' + fmtTime(u.password_changed_at) + '</td>' +
          (u.role === 'admin'
            ? (u.user === me()
                // own account: **the same buttons and dialogs as a user row** (can change the account name and password)
                ? '<td><button class="btn mini" data-act="edit">改账号/密码</button></td>'
                : '<td class="muted">管理员账号不可修改 / 删除</td>')
            : '<td><button class="btn mini" data-act="edit">改账号/密码</button>' +
              '<button class="btn mini danger" data-act="del">删除</button></td>');
        // admin rows have no buttons (the server rejects them too); this must be null-checked,
        // otherwise the whole list rendering aborts
        const editBtn = tr.querySelector('[data-act="edit"]');
        const delBtn = tr.querySelector('[data-act="del"]');
        if (editBtn) editBtn.onclick = function () {
          dialog('修改账号：' + u.user, [
            { name: 'user', label: '新账号名（不改就留空）', placeholder: u.user },
            { name: 'password', label: '新密码（不改就留空）', type: 'password',
              placeholder: '至少 12 位，含大小写/数字/符号' },
          ], function (v) {
            return api('/api/admin/users/update', {
              method: 'POST',
              body: { user: u.user, new_user: v.user || null, password: v.password || null },
            }).then(function (r) { toast('已保存：' + (r.user || u.user)); loadUsers(); });
          });
        };
        if (delBtn) delBtn.onclick = function () {
          dialog('删除账号：' + u.user, [], function () {
            return api('/api/admin/users/delete', {
              method: 'POST', body: { user: u.user },
            }).then(function () { toast('已删除 ' + u.user); loadUsers(); });
          }, '确认删除', true);
        };
        body.appendChild(tr);
      });
    }).catch(function (e) { toast(e.message, true); });
  }

  $('btn-new-user').onclick = function () {
    // only "user" accounts can be created here: admin accounts cannot be added here (the server also forces role=user)
    dialog('新建用户账号', [
      { name: 'user', label: '账号名', placeholder: '3–32 位字母数字_.-' },
      { name: 'password', label: '密码', type: 'password',
        placeholder: '至少 12 位，含大小写/数字/符号' },
    ], function (v) {
      return api('/api/admin/users', { method: 'POST', body: v })
        .then(function () { toast('已创建 ' + v.user); loadUsers(); });
    }, '创建');
  };

  /* ------------------------------------------------------------ history records */
  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + ' MB';
    return Math.round(n / 1024) + ' KB';
  }

  function loadHistory() {
    return api('/api/admin/history').then(function (d) {
      var body = $('hist-body');
      var groups = d.groups || [];
      if (!groups.length) {
        body.innerHTML = '<tr><td colspan="6" class="empty">还没有参考档</td></tr>';
        return;
      }
      body.innerHTML = '';
      groups.forEach(function (g) {
        var params = (g.wind_speed != null ? g.wind_speed + ' m/s' : '—')
          + ' · ' + (g.wind_direction != null ? g.wind_direction + '°' : '—')
          + ' · 参考 ' + (g.ref_wind_height != null ? g.ref_wind_height + ' m' : '—')
          + '<br><span class="role-user">水平 ' + (g.horizontal_res != null ? g.horizontal_res : '—')
          + ' m / 垂直 ' + (g.vertical_res != null ? g.vertical_res : '—')
          + ' m / 封顶 ' + (g.height_cap != null ? g.height_cap : '—') + ' m</span>';
        var tr = document.createElement('tr');
        tr.innerHTML =
          '<td>' + params + '</td>' +
          '<td class="mono">' + (g.reuse || 0) + '</td>' +
          '<td class="mono">' + fmtBytes(g.bytes) + '</td>' +
          '<td class="mono">' + fmtTime(new Date((g.last_used || 0) * 1000).toISOString()).slice(0, 19) + '</td>' +
          '<td class="mono">' + fmtTime(new Date((g.created_at || 0) * 1000).toISOString()).slice(0, 19) + '</td>' +
          '<td><button class="btn mini danger" data-act="del">删除参考档</button></td>';
        tr.querySelector('[data-act="del"]').onclick = function () {
          dialog('删除参考档', [
            { name: 'note', label: '将删除：结果目录 ' + (g.entries || 1) + ' 个、派生档及用户端历史记录（不可恢复）' },
          ], function () {
            return api('/api/admin/history/delete', {
              method: 'POST', body: { job_ids: g.job_ids },
            }).then(function (r) {
              toast('已删除 ' + (r.deleted || []).length + ' 条，释放 ' + fmtBytes(r.freed_bytes));
              loadHistory();
            });
          }, '确认删除', true);
        };
        body.appendChild(tr);
      });
    }).catch(function (e) { toast(e.message, true); });
  }

  $('btn-refresh-hist').onclick = function () { loadHistory(); };

  /* ------------------------------------------------------------ view switching */
  document.querySelectorAll('.nav-item').forEach(function (b) {
    b.onclick = function () {
      document.querySelectorAll('.nav-item').forEach(function (x) {
        x.classList.toggle('active', x === b);
      });
      var view = b.dataset.view;
      $('view-accounts').classList.toggle('hidden', view !== 'accounts');
      $('view-history').classList.toggle('hidden', view !== 'history');
      if (view === 'accounts') loadUsers(); else loadHistory();
    };
  });

  $('btn-logout').onclick = function () {
    clearAuth();
    location.href = '/';
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /* ------------------------------------------------------------ startup */
  if (!token()) {
    // page refresh / direct access: no token → go back to the login page and log in again
    location.replace('/');
  } else {
    $('who').textContent = ME ? ('管理员：' + ME) : '';
    loadUsers();
  }
})();
