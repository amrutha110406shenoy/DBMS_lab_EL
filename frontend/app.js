'use strict';
// ---------- helpers ----------
const el = (tag, attrs, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) e[k] = v; else if (k === 'class') e.className = v; else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) e.append(c);
  return e;
};
const $ = id => document.getElementById(id);
const today = () => new Date().toLocaleDateString('en-CA');
let memTok = null, me = null, chart = null;
const tok = () => { try { return sessionStorage.getItem('tok') || memTok; } catch (e) { return memTok; } };
const setTok = t => { memTok = t; try { t ? sessionStorage.setItem('tok', t) : sessionStorage.removeItem('tok'); } catch (e) { /* memory fallback */ } };

function banner(msg, info) {
  const b = $('banner'); b.replaceChildren();
  if (!msg) return;
  b.append(el('div', { class: info ? 'info' : '' }, el('span', {}, msg), el('button', { onclick: () => banner() }, 'Dismiss')));
}
const errText = d => Array.isArray(d) ? d.map(x => (x && x.msg) || JSON.stringify(x)).join('; ') : String(d);

// Returns parsed JSON (null for 204), or undefined after showing an error banner.
async function api(path, { method = 'GET', body, blob } = {}) {
  const headers = {};
  if (tok()) headers.Authorization = 'Bearer ' + tok();
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let r;
  try { r = await fetch('/api' + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }); }
  catch (e) { banner('Network error: ' + e.message); return; }
  if (r.status === 401 && me) { logout(); banner('Session expired, please log in again.'); return; }
  if (!r.ok) {
    let d = r.statusText;
    try { d = errText((await r.json()).detail); } catch (e) { /* keep statusText */ }
    banner(d); api.lastStatus = r.status; return;
  }
  api.lastStatus = r.status;
  if (blob) return r.blob();
  return r.status === 204 ? null : r.json();
}
const qs = o => { const p = new URLSearchParams(); for (const [k, v] of Object.entries(o || {})) if (v !== '' && v != null) p.set(k, v); const s = p.toString(); return s ? '?' + s : ''; };

// ---------- generic table ----------
const BADGE = new Set(['status', 'risk_level', 'decision']);
function fmt(k, v) {
  if (v == null) return '';
  if (BADGE.has(k)) return el('span', { class: 'badge b-' + String(v).toLowerCase() }, String(v));
  if (/hash/.test(k) && typeof v === 'string') return v.slice(0, 10) + '…';
  if (Array.isArray(v) && v.every(x => x && x.feature !== undefined)) return v.map(f => f.feature + ' = ' + (typeof f.value === 'number' ? +f.value.toFixed(3) : f.value)).join('; ');
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}
// opts.actions(row) -> nodes; opts.rollup -> indent by row.level
function table(rows, opts = {}) {
  if (!rows || !rows.length) return el('p', { class: 'note' }, 'No rows.');
  const keys = Object.keys(rows[0]);
  const IND = { 7: 0, 3: 1, 1: 2, 0: 3 };
  const body = rows.map(r => {
    const first = keys.findIndex(k => r[k] != null && r[k] !== '' && k !== 'level');
    const tr = el('tr', { class: opts.rollup && r.level > 0 ? 'sub' : '' }, keys.map((k, i) => {
      let c = fmt(k, r[k]);
      if (opts.rollup && i === (first < 0 ? 0 : first)) c = el('span', { style: 'padding-left:' + (IND[r.level] ?? 0) * 1.2 + 'rem' }, first < 0 ? 'Total' : c);
      return el('td', {}, c);
    }));
    if (opts.actions) { const td = el('td', { class: 'act' }, opts.actions(r)); opts.actionsFirst ? tr.prepend(td) : tr.append(td); }
    return tr;
  });
  const head = keys.map(k => el('th', { scope: 'col' }, k));
  if (opts.actions) { const th = el('th', { scope: 'col' }, 'actions'); opts.actionsFirst ? head.unshift(th) : head.push(th); }
  return el('div', { class: 'scroll' }, el('table', {}, el('thead', {}, el('tr', {}, head)), el('tbody', {}, body)));
}

// Loads `path` into a section with CSV / print buttons. getParams() -> query object.
function report(title, name, { getParams, controls = [], onData, id } = {}) {
  const out = el('div');
  const sec = el('section', { class: 'report' }, el('h2', {}, title));
  const load = async () => {
    const rows = await api('/reports/' + name + qs(getParams && getParams()));
    if (!rows) return;
    out.replaceChildren(table(rows, { rollup: name === 'cost-rollup' }));
    if (onData) onData(rows);
  };
  const csv = async () => {
    const b = await api('/reports/' + name + qs({ ...(getParams && getParams()), format: 'csv' }), { blob: true });
    if (b) { const a = el('a', { href: URL.createObjectURL(b), download: name + '.csv' }); document.body.append(a); a.click(); a.remove(); }
  };
  const print = () => {
    sec.classList.add('pt'); document.body.classList.add('printing');
    window.print();
    sec.classList.remove('pt'); document.body.classList.remove('printing');
  };
  sec.append(el('div', { class: 'row noprint' }, controls, el('button', { onclick: load }, 'Refresh'),
    el('button', { onclick: csv }, 'Export CSV'), el('button', { onclick: print }, 'Print / Save as PDF')), out);
  sec.reload = load; load();
  return sec;
}

// Simple form: fields = [name, label, type|[options]]; onSubmit(values)
function form(title, fields, onSubmit, btn = 'Save') {
  const inputs = fields.map(([n, l, t = 'text']) => {
    const i = Array.isArray(t) ? el('select', { id: 'f_' + title + n }, t.map(o => el('option', { value: o }, o)))
      : el('input', { id: 'f_' + title + n, type: t, step: t === 'number' ? 'any' : null });
    return { n, t, i, lab: el('label', { for: i.id }, l, i) };
  });
  const f = el('form', { onsubmit: async ev => {
    ev.preventDefault();
    const v = {};
    for (const x of inputs) if (x.i.value !== '') v[x.n] = x.t === 'number' ? Number(x.i.value) : x.i.value;
    await onSubmit(v, inputs);
  } }, el('h2', {}, title), el('div', { class: 'row' }, inputs.map(x => x.lab), el('button', { class: 'primary', type: 'submit' }, btn)));
  f.inputs = inputs;
  return f;
}

// ---------- timer ----------
const timer = { task: null, t0: 0, hb: null, buf: [] };
const ping = kind => timer.buf.push({ _id: crypto.randomUUID(), task_id: timer.task, kind, ts: new Date().toISOString() });
async function flush() {
  if (!timer.buf.length) return;
  const batch = timer.buf; timer.buf = [];
  const r = await api('/timer/pings', { method: 'POST', body: batch });
  if (!r) timer.buf = batch.concat(timer.buf); // same _ids, so a retry is idempotent
}
addEventListener('pagehide', () => {
  if (!timer.buf.length || !tok()) return;
  fetch('/api/timer/pings', { method: 'POST', keepalive: true, body: JSON.stringify(timer.buf),
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + tok() } });
});

// ---------- tabs ----------
const L = ['employee', 'manager', 'project_manager'];
const TABS = [
  { id: 'time', label: 'My Time', roles: L, render: renderTime },
  { id: 'appr', label: 'Approvals', roles: ['manager', 'admin'], render: renderApprovals },
  { id: 'ledger', label: 'Ledger', roles: ['finance', 'admin', 'auditor'], render: renderLedger },
  { id: 'bill', label: 'Billing', roles: ['finance', 'admin', 'auditor'], render: renderBilling },
  { id: 'ana', label: 'Analytics', roles: ['manager', 'project_manager', 'hr', 'finance', 'admin', 'auditor'], render: renderAnalytics },
  { id: 'risk', label: 'Risk', roles: ['employee', 'hr', 'manager', 'project_manager', 'admin'], render: renderRisk },
  { id: 'admin', label: 'Admin', roles: ['admin', 'auditor', 'project_manager'], render: renderAdmin },
];

function showTab(t, nav, panel) {
  [...nav.children].forEach(b => b.setAttribute('aria-selected', String(b.dataset.id === t.id)));
  banner(); panel.replaceChildren(); t.render(panel);
}

function showApp() {
  $('who').textContent = me.name + ' (' + me.role + ')'; $('logout').hidden = false;
  const tabs = TABS.filter(t => t.roles.includes(me.role));
  const nav = el('nav', { role: 'tablist' }), panel = el('div', { id: 'panel' });
  tabs.forEach(t => nav.append(el('button', { role: 'tab', 'data-id': t.id, onclick: () => showTab(t, nav, panel) }, t.label)));
  const risk = el('div', { class: 'card', id: 'riskcard' }, el('h2', {}, 'Risk summary (department counts)'));
  $('app').replaceChildren(nav, panel, risk);
  api('/risk/summary').then(r => r && risk.append(table(r)));
  risk.append(el('p', { class: 'note' }, 'Risk scores are advisory and must never be the sole basis for employment decisions.'));
  const first = (me.role === 'manager' && tabs.find(t => t.id === 'appr')) || tabs[0];
  if (first) showTab(first, nav, panel);
}

// ---------- login ----------
function showLogin() {
  me = null; $('who').textContent = ''; $('logout').hidden = true;
  const emails = ['admin', 'hr', 'finance', 'auditor', 'pm1', 'manager1', 'emp14'];
  const f = form('Log in', [['email', 'Email', 'email'], ['password', 'Password', 'password']], async v => {
    const r = await api('/login', { method: 'POST', body: v });
    if (!r) return;
    setTok(r.token); me = { emp_id: r.emp_id, name: r.name, role: r.role }; banner(); showApp();
  }, 'Log in');
  f.inputs.forEach(x => { x.i.required = true; });
  $('app').replaceChildren(el('div', { class: 'card', id: 'login' }, f,
    el('p', { class: 'note' }, 'Demo accounts (password chrono123); click to fill:'),
    emails.map(e => el('button', { type: 'button', onclick: () => { f.inputs[0].i.value = e + '@chronoledger.dev'; f.inputs[1].i.value = 'chrono123'; } }, e))));
}
function logout() { setTok(null); timer.buf = []; clearInterval(timer.hb); timer.task = null; showLogin(); }
$('logout').onclick = () => { banner(); logout(); };

// ---------- comments (MongoDB task_comments) ----------
function commentBox() {
  const box = el('section', { hidden: true }), list = el('div'), body = el('input', { id: 'cbody', type: 'text', required: true });
  let target = null;
  const load = async () => {
    const rows = await api('/comments' + qs(target)); if (!rows) return;
    list.replaceChildren(...(rows.length ? rows.map(c => el('div', { class: 'cmt' },
      el('span', { class: 'note' }, 'emp #' + c.emp_id + ' · ' + String(c.created_at).slice(0, 16).replace('T', ' ') + (c.versions && c.versions.length ? ' (edited)' : '') + ': '),
      c.body, ' ',
      c.emp_id === me.emp_id ? [
        el('button', { onclick: async () => { const t = prompt('Edit comment:', c.body); if (t && await api('/comments/' + c._id, { method: 'PATCH', body: { body: t } })) load(); } }, 'Edit'),
        el('button', { onclick: async () => { if (await api('/comments/' + c._id, { method: 'DELETE' }) !== undefined) load(); } }, 'Delete')] : null))
      : [el('p', { class: 'note' }, 'No comments yet.')]));
  };
  const f = el('form', { onsubmit: async ev => {
    ev.preventDefault();
    if (await api('/comments', { method: 'POST', body: { task_id: target.task_id, entry_id: target.entry_id, body: body.value } })) { body.value = ''; load(); }
  } }, el('label', { for: 'cbody' }, 'New comment', body), el('button', { class: 'primary', type: 'submit' }, 'Add comment'),
    el('button', { type: 'button', onclick: () => { box.hidden = true; } }, 'Close'));
  const h = el('h2');
  box.append(h, list, f);
  return { node: box, open(task_id, entry_id) { target = { task_id, entry_id }; h.textContent = 'Comments on entry ' + entry_id; box.hidden = false; load(); box.scrollIntoView({ block: 'nearest' }); } };
}

// ---------- My Time ----------
function renderTime(p) {
  let editId = null, tasks = [];
  const sel = el('select', { id: 'tt' }), date = el('input', { id: 'td', type: 'date', value: today(), required: true }),
    hrs = el('input', { id: 'th', type: 'number', step: '0.25', min: '0.25', max: '24', required: true }),
    bill = el('input', { id: 'tb', type: 'checkbox', checked: true });
  const warn = el('div', { class: 'note' }), list = el('div'), week = el('p'), cmts = commentBox();
  const cancel = el('button', { type: 'button', hidden: true, onclick: () => reset() }, 'Cancel edit');
  const reset = () => { editId = null; cancel.hidden = true; hrs.value = ''; };
  const f = el('form', { onsubmit: async ev => {
    ev.preventDefault();
    const body = { task_id: Number(sel.value), work_date: date.value, hours: Number(hrs.value), is_billable: bill.checked };
    const r = await api(editId ? '/timesheets/' + editId : '/timesheets', { method: editId ? 'PATCH' : 'POST', body });
    if (!r) return;
    warn.replaceChildren(...(r.warnings || []).map(w => el('div', { class: 'badge b-submitted' }, w)));
    reset(); load();
  } }, el('h2', {}, 'Log time'), el('div', { class: 'row' },
    el('label', { for: 'tt' }, 'Task', sel), el('label', { for: 'td' }, 'Date', date), el('label', { for: 'th' }, 'Hours', hrs),
    el('label', { class: 'inline', for: 'tb' }, bill, 'Billable'), el('button', { class: 'primary', type: 'submit' }, 'Save entry'), cancel), warn);

  const act = (label, fn) => el('button', { onclick: fn }, label);
  async function load() {
    const rows = await api('/timesheets');
    if (!rows) return;
    const d = new Date(); d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
    const mon = d.toLocaleDateString('en-CA');
    week.textContent = 'This week (since ' + mon + ', excluding rejected): ' +
      rows.filter(r => r.work_date >= mon && r.status !== 'rejected').reduce((s, r) => s + Number(r.hours), 0).toFixed(2) + ' h';
    list.replaceChildren(table(rows, { actions: r => {
      const a = [];
      const edit = act('Edit', () => { editId = r.entry_id; sel.value = r.task_id; date.value = r.work_date; hrs.value = r.hours; bill.checked = r.is_billable; cancel.hidden = false; hrs.focus(); });
      a.push(act('Comments', () => cmts.open(r.task_id, r.entry_id)));
      const submit = act('Submit', async () => { if (await api('/timesheets/' + r.entry_id + '/submit', { method: 'POST' })) load(); });
      if (r.status === 'draft') a.push(edit, act('Delete', async () => { if (await api('/timesheets/' + r.entry_id, { method: 'DELETE' }) !== undefined) load(); }), submit);
      if (r.status === 'rejected') a.push(edit, submit);
      if (r.status === 'approved') a.push(act('Adjust', async () => {
        const delta = prompt('Hours delta (e.g. -1 or 0.5):'); if (delta == null || isNaN(Number(delta))) return;
        const reason = prompt('Reason:'); if (!reason) return;
        if (await api('/timesheets/' + r.entry_id + '/adjust', { method: 'POST', body: { hours_delta: Number(delta), reason } })) load();
      }));
      return a;
    } }));
  }

  // timer
  const clock = el('span', { 'aria-live': 'off' }), use = el('span');
  const tick = () => { clock.textContent = timer.task == null ? 'stopped' : ((Date.now() - timer.t0) / 3600000).toFixed(2) + ' h elapsed'; };
  const start = el('button', { onclick: async () => {
    if (timer.task != null || !sel.value) return;
    timer.task = Number(sel.value); timer.t0 = Date.now(); ping('start');
    timer.hb = setInterval(() => { ping('heartbeat'); flush(); }, 300000);
    use.replaceChildren(); flush(); tick();
  } }, 'Start timer');
  const stop = el('button', { onclick: async () => {
    if (timer.task == null) return;
    ping('stop'); clearInterval(timer.hb);
    const h = Math.max(0.25, Math.round((Date.now() - timer.t0) / 3600000 * 4) / 4), t = timer.task;
    timer.task = null; await flush(); tick();
    use.replaceChildren(el('button', { onclick: () => { sel.value = t; date.value = today(); hrs.value = h; hrs.focus(); } }, 'Prefill form with ' + h + ' h'));
  } }, 'Stop timer');
  const tm = el('section', {}, el('h2', {}, 'Timer (uses the task selected above)'), start, stop, ' ', clock, ' ', use);
  const iv = setInterval(() => { if (!clock.isConnected) clearInterval(iv); else tick(); }, 1000);
  tick();

  p.append(el('section', {}, f), tm, el('section', {}, el('h2', {}, 'My entries'), week, list), cmts.node);
  api('/my/tasks').then(t => {
    tasks = t || [];
    sel.replaceChildren(...tasks.map(x => el('option', { value: x.task_id }, (x.project_name || x.project_id) + ' — ' + (x.title || x.task_title || x.task_id))));
    if (timer.task != null) sel.value = timer.task;
  });
  load();
}

// ---------- Approvals ----------
function renderApprovals(p) {
  const remark = el('input', { id: 'rem', type: 'text' }), list = el('div'), cmts = commentBox();
  async function load() {
    const rows = await api('/approvals/queue');
    if (!rows) return;
    const decide = async (r, decision) => {
      const res = await api('/approvals', { method: 'POST', body: { entry_id: r.entry_id, decision, remark: remark.value || undefined } });
      if (!res) return;
      banner(decision === 'approved' ? 'Approved entry ' + r.entry_id + '; ledger block ' + res.block_id : 'Rejected entry ' + r.entry_id, true);
      load();
    };
    const view = rows.map(r => ({ entry_id: r.entry_id, employee: r.emp_name, project: r.project_name, task: r.task_title,
      work_date: r.work_date, hours: r.hours, billable: r.is_billable ? 'yes' : 'no' }));
    const byId = new Map(rows.map(r => [r.entry_id, r]));
    list.replaceChildren(rows.length ? table(view, { actionsFirst: true, actions: v => [
      el('button', { class: 'primary', onclick: () => decide(byId.get(v.entry_id), 'approved') }, 'Approve'),
      el('button', { onclick: () => decide(byId.get(v.entry_id), 'rejected') }, 'Reject'),
      el('button', { onclick: () => cmts.open(byId.get(v.entry_id).task_id, v.entry_id) }, 'Comments')] })
      : el('p', { class: 'note' }, 'Nothing waiting for approval.'));
  }
  p.append(el('section', {}, el('h2', {}, 'Approval queue'), el('label', { for: 'rem' }, 'Remark (optional, applies to next decision)', remark), list), cmts.node);
  load();
}

// ---------- Ledger ----------
function renderLedger(p) {
  const res = el('div'), one = el('div'), dig = el('div'), blocks = el('div');
  const eid = el('input', { id: 'veid', type: 'number', min: '1' });
  const verify = async () => {
    const r = await api('/ledger/verify'); if (!r) return;
    res.replaceChildren(r.ok ? el('div', { class: 'big ok' }, 'OK — ' + r.blocks_checked + ' blocks verified')
      : el('div', { class: 'big bad' }, 'BROKEN at block ' + r.first_broken_block + ': ' + r.reason));
  };
  const verifyOne = async ev => {
    ev.preventDefault();
    const r = await api('/ledger/verify/' + eid.value); if (!r) return;
    one.replaceChildren(table([r]));
  };
  const digest = async () => {
    const r = await api('/ledger/digest'); if (!r) return;
    dig.replaceChildren(el('div', { class: 'big ' + (r.consistent ? 'ok' : 'bad') }, r.consistent ? 'Consistent with last export' : 'NOT consistent with last export'),
      el('p', {}, 'Current'), el('pre', {}, JSON.stringify(r.current, null, 1)), el('p', {}, 'Last export'), el('pre', {}, JSON.stringify(r.last_export, null, 1)));
  };
  const loadBlocks = async () => { const r = await api('/ledger/blocks?limit=50'); if (r) blocks.replaceChildren(table(r.map(b => ({ block_id: b.block_id, approval_id: b.approval_id, record_hash: b.record_hash, prev_hash: b.prev_hash })))); };
  p.append(el('section', {}, el('h2', {}, 'Whole chain'), el('button', { class: 'primary', onclick: verify }, 'Verify whole chain'), res),
    el('section', {}, el('h2', {}, 'Single entry'), el('form', { onsubmit: verifyOne }, el('label', { for: 'veid' }, 'Entry id', eid), el('button', { type: 'submit' }, 'Verify entry')), one),
    el('section', {}, el('h2', {}, 'Digest'), el('button', { onclick: digest }, 'Check digest'), dig),
    el('section', {}, el('h2', {}, 'Recent blocks'), el('button', { onclick: loadBlocks }, 'Refresh'), blocks));
  digest(); loadBlocks();
}

// ---------- Billing / Analytics ----------
function renderBilling(p) {
  const cl = el('select', { id: 'cf' }, el('option', { value: '' }, 'All clients'));
  api('/clients').then(r => r && r.forEach(c => cl.append(el('option', { value: c.client_id }, c.client_name))));
  const inv = report('Invoice support', 'invoice-support', { getParams: () => ({ client_id: cl.value }), controls: [el('label', { for: 'cf' }, 'Client', cl)] });
  cl.onchange = () => inv.reload();
  if (me.role === 'finance') p.append(renderRates());
  p.append(report('Cost rollup (task / project / client / total)', 'cost-rollup'), inv, report('Cost by department', 'cost-by-department'));
}

function renderRates() {
  const out = el('div'), sec = el('section', {}, el('h2', {}, 'Billing rates'));
  const load = async v => { const r = await api('/billing-rates' + qs({ emp_id: v && v.emp_id })); if (r) out.replaceChildren(table(r)); };
  const f = form('Set billing rate', [['emp_id', 'Employee id', 'number'], ['hourly_rate', 'Hourly rate', 'number'], ['effective_from', 'Effective from', 'date']], async v => {
    if (await api('/billing-rates', { method: 'POST', body: v })) { banner('Rate saved for employee ' + v.emp_id, true); load({ emp_id: v.emp_id }); }
  });
  const find = form('Show rates of employee', [['emp_id', 'Employee id', 'number']], load, 'Show');
  sec.append(f, find, out); load();
  return sec;
}

function renderAnalytics(p) {
  const box = el('div', { id: 'chartbox' }, el('canvas', { role: 'img', 'aria-label': 'Budget used versus time elapsed per project' }));
  const draw = rows => {
    if (chart) { chart.destroy(); chart = null; }
    if (!window.Chart) { // offline: Chart.js comes from a CDN, so draw plain bars instead
      box.replaceChildren(...rows.flatMap(r => [el('div', { class: 'note' }, String(r.project_name || r.project_id)),
        ...[['% budget used', r.pct_budget_used, '#1f4fb4'], ['% time elapsed', r.pct_time_elapsed, '#e08a00']].map(([l, v, col]) =>
          el('div', { class: 'bar', title: l + ': ' + v, style: 'width:' + Math.min(100, Math.max(0, Number(v) || 0)) + '%;background:' + col }, l + ' ' + v))]));
      return;
    }
    if (!box.firstChild || box.firstChild.tagName !== 'CANVAS') box.replaceChildren(el('canvas', { role: 'img', 'aria-label': 'Budget used versus time elapsed per project' }));
    chart = new Chart(box.firstChild, { type: 'bar', data: { labels: rows.map(r => r.project_name || r.project_id), datasets: [
      { label: '% budget used', data: rows.map(r => r.pct_budget_used), backgroundColor: '#1f4fb4' },
      { label: '% time elapsed', data: rows.map(r => r.pct_time_elapsed), backgroundColor: '#e08a00' }] },
      options: { maintainAspectRatio: false, scales: { y: { beginAtZero: true } } } });
  };
  const burn = report('Budget burn', 'budget-burn', { onData: draw });
  burn.insertBefore(box, burn.lastChild);
  p.append(burn, report('Utilisation', 'utilisation'), report('Overtime streaks (longest first)', 'overtime-streaks'), report('Weekend hours', 'weekend-hours'));
}

// ---------- Risk ----------
function renderRisk(p) {
  if (me.role === 'employee') {
    const mine = el('section', {}, el('h2', {}, 'My wellbeing indicator'));
    api('/risk/mine').then(r => r && mine.append(r.length ? table(r.map(x => ({ burnout_score: x.burnout_score, risk_level: x.risk_level, factors: x.factors, computed_at: x.computed_at })))
      : el('p', { class: 'note' }, 'No score computed for you yet.')));
    p.append(el('p', { class: 'note' }, 'Only you (and HR / your manager) can see this. It is advisory, to support you, never to penalise you.'), mine);
    return;
  }
  const alerts = el('section', {}, el('h2', {}, 'High-risk alerts')), latest = el('section', {}, el('h2', {}, 'Latest scores'));
  api('/risk/alerts').then(r => r && alerts.append(table(r)));
  api('/risk/latest').then(r => r && latest.append(table(r)));
  p.append(el('p', { class: 'note' }, 'Scores are advisory only, never the sole basis for employment decisions.'), alerts, latest);
  if (['hr', 'admin'].includes(me.role)) {
    const box = el('section', {}, el('h2', {}, 'Thresholds'));
    p.append(box);
    api('/risk/thresholds').then(rows => (rows || []).forEach(t => {
      const f = form(t.kind, [['medium', 'Medium', 'number'], ['high', 'High', 'number']], async v => {
        if (await api('/risk/thresholds/' + t.kind, { method: 'PUT', body: { medium: v.medium, high: v.high } })) banner(t.kind + ' thresholds saved', true);
      });
      f.inputs[0].i.value = t.medium; f.inputs[1].i.value = t.high; box.append(f);
    }));
  }
}

// ---------- Admin ----------
function renderAdmin(p) {
  if (me.role === 'admin' || me.role === 'project_manager') {
    const mk = (title, ep, fields) => form('Create ' + title, fields, async (v, inputs) => {
      const r = await api('/' + ep, { method: 'POST', body: v });
      if (r) { banner('Created ' + title + ': ' + JSON.stringify(r), true); inputs.forEach(x => { x.i.value = ''; }); }
    });
    const adm = me.role === 'admin';
    const forms = el('section', {}, el('h2', {}, 'Master data'),
      adm && mk('department', 'departments', [['dept_name', 'Name']]),
      adm && mk('client', 'clients', [['client_name', 'Name'], ['contact_email', 'Contact email', 'email'], ['billing_terms', 'Billing terms']]),
      mk('project', 'projects', [['client_id', 'Client id', 'number'], ['project_name', 'Name'], ['start_date', 'Start', 'date'], ['end_date', 'End', 'date'], ['budget_hours', 'Budget hours', 'number'], ['budget_amount', 'Budget amount', 'number']]),
      mk('task', 'tasks', [['project_id', 'Project id', 'number'], ['title', 'Title'], ['estimated_hours', 'Est. hours', 'number']]),
      mk('assignment', 'assignments', [['emp_id', 'Employee id', 'number'], ['task_id', 'Task id', 'number'], ['assigned_on', 'Assigned on', 'date']]),
      adm && mk('employee', 'employees', [['dept_id', 'Dept id', 'number'], ['manager_id', 'Manager id', 'number'], ['name', 'Name'], ['email', 'Email', 'email'],
        ['role', 'Role', ['employee', 'manager', 'project_manager', 'hr', 'finance', 'admin', 'auditor']], ['joined_at', 'Joined', 'date'], ['password', 'Password', 'password']]),
      adm && form('Deactivate employee', [['emp_id', 'Employee id', 'number']], async v => {
        if (await api('/employees/' + v.emp_id, { method: 'PATCH', body: { is_active: false, reason: 'deactivated via UI' } })) banner('Employee ' + v.emp_id + ' deactivated', true);
      }, 'Deactivate'));
    p.append(forms);
  }
  if (me.role === 'admin' || me.role === 'project_manager') {
    const ents = me.role === 'admin' ? ['employees', 'departments', 'clients', 'projects', 'tasks', 'assignments'] : ['projects', 'tasks', 'assignments'];
    const out = el('div'), sel = el('select', { id: 'bent' }, ents.map(e => el('option', { value: e }, e)));
    const show = async () => { const r = await api('/' + sel.value); if (r) out.replaceChildren(table(r.slice(0, 200))); };
    const edit = form('Edit a record', [['id', 'Record id', 'number'], ['field', 'Field'], ['value', 'New value (true/false/number/text, empty = null)'], ['reason', 'Reason']], async v => {
      let val = v.value === undefined ? null : v.value;
      if (typeof val === 'string') { try { val = JSON.parse(val); } catch (e) { /* plain text */ } }
      if (await api('/' + sel.value + '/' + v.id, { method: 'PATCH', body: { [v.field]: val, reason: v.reason || 'edited via UI' } })) { banner('Updated ' + sel.value + ' #' + v.id, true); show(); }
    }, 'Update');
    p.append(el('section', {}, el('h2', {}, 'Browse and edit master data'), el('label', { for: 'bent' }, 'Table', sel), el('button', { onclick: show }, 'Load'), edit, out));
  }
  const sect = (title, path, on404) => {
    const out = el('div'), s = el('section', {}, el('h2', {}, title), out);
    api(path).then(r => {
      if (r) out.append(Array.isArray(r) ? table(r) : el('pre', {}, JSON.stringify(r, null, 1)));
      else if (api.lastStatus === 404 && on404) { banner(); out.append(el('p', { class: 'note' }, on404)); }
    });
    return s;
  };
  if (me.role === 'project_manager') return;
  p.append(sect('Audit log', '/audit-log?limit=100'), sect('Reconciliation report', '/reconciliation', 'Not produced yet.'));
  if (me.role === 'admin') p.append(sect('Slow queries', '/admin/slow-queries'));
}

// ---------- boot ----------
(async () => {
  if (tok()) {
    me = {}; // so a 401 here routes through logout()
    const r = await api('/me');
    if (r) { me = r; showApp(); return; }
    me = null; setTok(null);
  }
  showLogin();
})();
