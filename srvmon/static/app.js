'use strict';
const $ = (id) => document.getElementById(id);
const RANGES = [['1h', 'r1h', 3600], ['24h', 'r24h', 86400], ['7d', 'r7d', 604800], ['30d', 'r30d', 2592000]];
const ACTIONS = ['on', 'shutdown', 'reboot', 'off', 'reset'];
const FORCED = ['off', 'reset'];
const PROC_LIMIT = 100;

const state = {
  booted: false, me: null, site: prefs.get('site', ''), loginMsg: null, loginBusy: false,
  tab: 'monitor', open: null,
  snap: null, snapAt: null, failing: null,
  filter: '', cols: prefs.get('cols', 'auto'), view: prefs.get('view', 'tiles'),
  range: '24h', histRange: '1h', procFilter: '', jobFilter: '', auditFilter: '',
  pwFilter: '', pwGroup: '', selected: new Set(), pwResult: null, pwChecking: false, pwError: null,
};

/* ---------- server access ---------- */
class ApiError extends Error {
  constructor(code, status, message) { super(message || code); this.code = code; this.status = status; }
}
function errorText(e) {
  if (TEXT['err_' + e.code]) return t('err_' + e.code, { n: (/(\d+) min/.exec(e.message || '') || [0, 10])[1] });
  return t('err_unknown') + (e.message ? ' (' + srv(e.message) + ')' : '');
}
async function api(path, body, opts) {
  opts = opts || {};
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), opts.timeout || 20000);
  let res, data = null;
  try {
    const init = { signal: ctl.signal, credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
    if (body !== undefined) {
      init.method = 'POST';
      init.headers['Content-Type'] = 'application/json';
      if (state.me) init.headers['X-CSRF-Token'] = state.me.csrf;
      init.body = JSON.stringify(body);
    }
    res = await fetch(path, init);
    data = await res.json().catch(() => null);
  } catch (e) {
    throw new ApiError(ctl.signal.aborted ? 'timeout' : 'network', 0);
  } finally { clearTimeout(timer); }
  if (res.ok && data !== null) return data;
  const code = (data && data.error) || 'unknown';
  if (res.status === 401 && data && data.site) rememberSite(data.site);
  if (res.status === 401 && code !== 'bad_password' && !opts.quiet) signedOut(t('sessionEnded'));
  if (res.status === 403 && code !== 'forbidden' && body !== undefined && !opts.retried && state.me) {
    // Signed in again in another tab: the token changed. A refused request ran nothing, so one retry is safe.
    const me = await api('/api/me');
    if (me.csrf !== state.me.csrf) { state.me = me; return api(path, body, Object.assign({}, opts, { retried: true })); }
  }
  throw new ApiError(code, res.status, data && data.message);
}
function rememberSite(site) { state.site = site; prefs.set('site', site); }

/* Data fetched on demand, refreshed when older than maxAge seconds; the previous data stays visible meanwhile. */
const resources = {};
function resource(key, url, maxAge) {
  const r = resources[key] || (resources[key] = { data: null, error: null, busy: false, at: 0 });
  r.url = url; r.maxAge = maxAge;
  if (!r.busy && Date.now() - r.at > maxAge * 1000 && !document.hidden) loadResource(r);
  return r;
}
async function loadResource(r) {
  const me = state.me;
  r.busy = true;
  try { const data = await api(r.url); r.data = data; r.error = null; } catch (e) { r.error = e; }
  r.busy = false; r.at = Date.now();
  if (state.me && me && state.me.user === me.user) render();
}
const reload = (key) => { if (resources[key] && !resources[key].busy) { loadResource(resources[key]); render(); } };
function clearResources() { for (const k of Object.keys(resources)) delete resources[k]; }

/* ---------- session and polling ---------- */
let pollTimer = null, polling = false;
async function poll() {
  clearTimeout(pollTimer);
  if (polling || !state.me || document.hidden) return;
  polling = true;
  const me = state.me;
  try {
    const snap = await api('/api/nodes');
    if (state.me === me || (state.me && state.me.user === me.user)) {
      if (state.failing) $('live').textContent = '';
      state.snap = snap; state.snapAt = Date.now() / 1000; state.failing = null;
    }
  } catch (e) {
    if (state.me) {
      if (!state.failing) $('live').textContent = errorText(e);
      state.failing = e;
    }
  }
  polling = false;
  if (!state.me) return;
  render();
  pollTimer = setTimeout(poll, Math.max(2, (state.snap && state.snap.interval) || 5) * 1000);
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });

function signedOut(message) {
  if (!state.me && state.booted) return;
  clearTimeout(pollTimer);
  state.me = null; state.snap = null; state.failing = null; state.loginMsg = message || null;
  state.selected.clear(); state.pwResult = null; state.pwError = null;
  clearResources();
  modal.close(true);
  if ($('drawer').open) $('drawer').close();
  render();
}
async function signIn(form) {
  const username = form.username.value.trim(), password = form.password.value;
  if (!username || !password) { state.loginMsg = t('enterBoth'); render(); return; }
  state.loginBusy = true; state.loginMsg = null; render();
  try {
    state.me = await api('/api/login', { username, password }, { quiet: true, timeout: 40000 });
    form.password.value = '';
    state.loginBusy = false;
    api('/api/me').then((me) => { if (state.me) { state.me = me; if (me.site) rememberSite(me.site); render(); } }, () => {});
    readHash(); render(); poll();
  } catch (e) {
    state.loginBusy = false; state.loginMsg = errorText(e);
    render();
    form.password.value = ''; form.password.focus();
  }
}
async function signOut() {
  try { await api('/api/logout', {}, { quiet: true }); } catch (e) {
    if (e.status !== 401) { state.failing = e; render(); return; } // still signed in: do not pretend otherwise
  }
  signedOut(null);
}

/* ---------- navigation: #tab or #tab/node ---------- */
const tabs = () => ['monitor', 'jobs', 'status', 'report'].concat(state.me && state.me.admin ? ['power', 'audit'] : []);
function readHash() {
  const [tab, node] = location.hash.slice(1).split('/');
  state.tab = tabs().includes(tab) ? tab : 'monitor';
  let name = null;
  try { name = node ? decodeURIComponent(node) : null; } catch (e) { /* bad link */ }
  if (name !== state.open) { state.open = name; state.procFilter = ''; }
}
const go = (tab, node) => { location.hash = tab + (node ? '/' + encodeURIComponent(node) : ''); };
window.addEventListener('hashchange', () => { readHash(); hideTip(); if (state.me) render(); });

/* ---------- node helpers ---------- */
const nodes = () => (state.snap ? state.snap.nodes : []);
const label = (n) => n.label || n.name;
const isStale = (n) => n.state === 'up' && known(n.last_seen) && state.snap.time - n.last_seen > Math.max(30, 4 * (state.snap.interval || 5));
const sum = (a) => a.reduce((x, y) => x + y, 0);
const list = (v) => v || [];

/* all | 1-4,7 | n01-n04 | name | part of a name or group */
function matcher(text) {
  const tokens = text.toLowerCase().split(/[,\s]+/).filter(Boolean);
  if (!tokens.length || tokens.includes('all')) return () => true;
  const tests = tokens.map((tok) => {
    if (nodes().some((n) => n.name.toLowerCase() === tok || label(n).toLowerCase() === tok)) return (n) => n.name.toLowerCase() === tok || label(n).toLowerCase() === tok;
    const m = /^([a-z._-]*?)(\d+)(?:-([a-z._-]*?)(\d+))?$/.exec(tok);
    if (m && (!m[3] || m[3] === m[1]) && (m[4] !== undefined || !m[1])) {
      const lo = Number(m[2]), hi = m[4] === undefined ? lo : Number(m[4]);
      return (n) => {
        const k = /^(.*?)(\d+)$/.exec(n.name.toLowerCase());
        return !!k && (!m[1] || k[1] === m[1]) && Number(k[2]) >= Math.min(lo, hi) && Number(k[2]) <= Math.max(lo, hi);
      };
    }
    return (n) => [n.name, label(n), n.group || ''].some((s) => s.toLowerCase().includes(tok));
  });
  return (n) => tests.some((f) => f(n));
}
const shown = () => nodes().filter(matcher(state.filter));
const gpuAvg = (n) => { const u = list(n.gpus).map((g) => g.util).filter(known); return u.length ? sum(u) / u.length : null; };
const heat = (v) => (known(v) ? ' h' + Math.min(5, Math.floor(Math.max(0, v) / 20) + (v > 0 ? 1 : 0)) : ' hx');

/* ---------- rendering ---------- */
function render() {
  if (!state.booted) return;
  document.title = state.site || t('appName');
  if (!state.me) { patch($('app'), loginPage()); return; }
  if (!tabs().includes(state.tab)) state.tab = 'monitor';
  const page = { monitor: monitorTab, jobs: jobsTab, status: statusTab, report: reportTab, power: powerTab, audit: auditTab }[state.tab];
  patch($('app'), header(), h('main', { key: 'main-' + state.tab, class: state.failing ? 'stale' : null },
    state.failing && notice('bad', state.snapAt ? t('staleBanner', { t: clock(state.snapAt, 'time') }) : errorText(state.failing)),
    page()));
  renderDrawer();
}

const themeSelect = () => h('select', { 'aria-label': t('theme'), value: prefs.get('theme', 'auto'), onchange: (e) => { prefs.set('theme', e.target.value); applyTheme(e.target.value); } },
  ['auto', 'light', 'dark'].map((v) => h('option', { value: v }, t('theme_' + v))));
const langSwitch = () => segmented(t('language'), [['ko', 'KO'], ['en', 'EN']], lang, (l) => { setLang(l); render(); });

function loginPage() {
  return h('div', { class: 'login', key: 'login' },
    h('form', { class: 'card', novalidate: true, onsubmit: (e) => { e.preventDefault(); if (!state.loginBusy) signIn(e.target); } },
      h('img', { src: 'favicon.svg', alt: '', width: 40, height: 40 }),
      h('h1', null, state.site || t('appName')),
      h('p', { class: 'muted' }, t('loginIntro')),
      h('label', { for: 'username' }, t('userId')),
      h('input', { id: 'username', name: 'username', autocomplete: 'username', autocapitalize: 'none', spellcheck: 'false', autofocus: true }),
      h('label', { for: 'password' }, t('password')),
      h('input', { id: 'password', name: 'password', type: 'password', autocomplete: 'current-password' }),
      state.loginMsg && notice('bad', state.loginMsg),
      h('button', { type: 'submit', class: 'primary', disabled: state.loginBusy }, t(state.loginBusy ? 'loggingIn' : 'login'))),
    h('div', { class: 'tools' }, langSwitch(), themeSelect()));
}

function header() {
  return h('header', { class: 'top', key: 'top' },
    h('div', { class: 'brand' }, h('img', { src: 'favicon.svg', alt: '', width: 24, height: 24 }), h('strong', null, state.site || t('appName')),
      state.snapAt && h('span', { class: 'muted when' }, t('updated', { t: clock(state.snapAt, 'time') }))),
    h('div', { class: 'tools' }, langSwitch(), themeSelect(),
      h('span', { class: 'who' }, state.me.user, state.me.admin && badge('info', t('admin'))),
      h('button', { type: 'button', onclick: signOut }, t('logout'))),
    h('nav', { 'aria-label': t('mainNav') }, tabs().map((x) => h('a', { href: '#' + x, key: 'tab-' + x, 'aria-current': x === state.tab ? 'page' : null }, t('tab_' + x)))));
}

const waiting = () => (state.failing ? null : empty(t('loading')));
const stateBadge = (n) => (isStale(n) ? badge('warn', t('old')) : badge({ up: 'ok', down: 'bad' }[n.state] || 'mute', t(TEXT[n.state] ? n.state : 'unknown')));
function filterBox(id, value, onset, ph, tip) {
  return h('div', { class: 'field', key: id }, h('label', { for: id }, tip ? term(t('filter'), tip) : t('search')),
    h('input', { id, type: 'search', value, placeholder: ph, autocomplete: 'off', spellcheck: 'false', oninput: (e) => { onset(e.target.value); render(); } }));
}
const nodeFilter = () => filterBox('node-filter', state.filter, (v) => { state.filter = v; }, t('filterPh'), t('filterTip'));
const nodeLink = (n) => h('button', { type: 'button', class: 'link', onclick: () => go(state.tab, n.name) }, label(n));
const countShown = (k) => h('span', { class: 'muted count' }, t('showing', { a: k, b: nodes().length }));

/* ---------- 1. monitoring ---------- */
function summary() {
  const all = nodes(), up = all.filter((n) => n.state === 'up'), down = all.filter((n) => n.state === 'down').length;
  const cpu = up.map((n) => n.cpu && n.cpu.pct).filter(known);
  const mem = up.map((n) => n.mem).filter((m) => m && known(m.total) && known(m.used));
  const gpus = [].concat(...up.map((n) => list(n.gpus))).map((g) => g.util).filter(known);
  const alerts = [].concat(...all.map((n) => list(n.alerts)));
  const crit = alerts.filter((a) => a.level === 'crit').length;
  const memPct = mem.length ? 100 * sum(mem.map((m) => m.used)) / sum(mem.map((m) => m.total)) : null;
  const other = all.length - up.length - down;
  const tile = (name, tip, value, sub, v) => h('div', { class: 'stat', key: 'stat-' + name }, h('span', { class: 'label' }, term(name, tip)), h('b', null, value), v !== undefined && meter(v), h('span', { class: 'sub' }, sub));
  return h('section', { class: 'stats', key: 'stats' },
    tile(t('nodes'), t('nodesTip'), t('ofN', { a: up.length, b: all.length }), [t('up'), down > 0 && badge('bad', t('down') + ' ' + down), other > 0 && badge('mute', t('unknown') + ' ' + other)]),
    tile(t('avgCpu'), t('avgCpuTip'), cpu.length ? pct(sum(cpu) / cpu.length) : DASH, t('nodesN', { n: cpu.length }), cpu.length ? sum(cpu) / cpu.length : null),
    tile(t('memory'), t('memSumTip'), pct(memPct), mem.length ? bytes(sum(mem.map((m) => m.used))) + ' / ' + bytes(sum(mem.map((m) => m.total))) : DASH, memPct),
    tile('GPU', t('gpuTip'), gpus.length ? pct(sum(gpus) / gpus.length) : DASH, gpus.length ? t('gpuCount', { n: gpus.length }) : t('noGpu'), gpus.length ? sum(gpus) / gpus.length : null),
    h('a', { class: 'stat', key: 'stat-alerts', href: '#status' }, h('span', { class: 'label' }, t('alerts')), h('b', null, alerts.length),
      h('span', { class: 'sub' }, crit > 0 && badge('bad', t('crit') + ' ' + crit), alerts.length - crit > 0 && badge('warn', t('warn') + ' ' + (alerts.length - crit)), !alerts.length && t('none'))));
}
function netShort(n) {
  if (!n.net) return [DASH, null, t('netTip')];
  const r = known(n.net.rx) && known(n.net.tx) ? n.net.rx + n.net.tx : null;
  const detail = t('rx') + ' ' + rate(n.net.rx) + ' · ' + t('tx') + ' ' + rate(n.net.tx);
  return [known(n.net.pct) ? pct(n.net.pct, 0) : known(r) ? bytes(r).replace(/(\.\d)? (\w)\w*$/, '$2') : DASH, n.net.pct, detail];
}
function tile(n) {
  const alerts = list(n.alerts), crit = alerts.filter((a) => a.level === 'crit').length;
  const isDown = n.state !== 'up', g = gpuAvg(n), [net, netPct, netTip] = netShort(n);
  const cell = (name, value, v, tip, cls) => h('span', { class: 'cell' + (cls || heat(v)), tip }, h('small', null, name), h('b', null, value));
  const cpu = n.cpu ? n.cpu.pct : null, mem = n.mem ? n.mem.pct : null;
  return h('button', { type: 'button', key: 'n-' + n.name, class: 'tile ' + n.state + (crit ? ' has-crit' : alerts.length ? ' has-warn' : '') + (isStale(n) ? ' old' : ''), onclick: () => go('monitor', n.name) },
    h('span', { class: 'tile-head' }, h('strong', { tip: label(n).length > 14 ? label(n) : null }, label(n)), n.role === 'main' && badge('info', t('main')),
      n.state !== 'up' ? badge(n.state === 'down' ? 'bad' : 'mute', t(n.state === 'down' ? 'down' : 'unknown'), srv(n.error) || null) : isStale(n) ? badge('warn', t('old')) :
        alerts.length > 0 && badge(crit ? 'bad' : 'warn', t(crit ? 'crit' : 'warn') + ' ' + alerts.length, alerts.map((a) => srv(a.text)).join('\n'))),
    h('span', { class: 'cells' + (list(n.gpus).length ? ' five' : '') },
      cell('CPU', pct(cpu, 0), cpu, known(cpu) ? 'CPU ' + pct(cpu) + ' · ' + t('load') + ' ' + num(list(n.load)[0], 2) : null),
      cell('MEM', pct(mem, 0), mem, known(mem) ? t('memory') + ' ' + bytes(n.mem.used) + ' / ' + bytes(n.mem.total) : null),
      cell('NET', net, netPct, isDown ? null : netTip),
      list(n.gpus).length > 0 && cell('GPU', pct(g, 0), g, n.gpus.map((x) => '#' + x.index + ' ' + pct(x.util)).join('\n')),
      cell('JOB', known(n.jobs) ? n.jobs : DASH, null, t('jobsTip'), known(n.jobs) ? ' plain' : ' hx')));
}
function monitorTab() {
  if (!state.snap) return waiting();
  const rows = shown();
  const cols = state.cols;
  return [summary(),
    h('div', { class: 'bar', key: 'bar' }, nodeFilter(), countShown(rows.length),
      h('span', { class: 'grow' }),
      state.view === 'tiles' && h('div', { class: 'field', key: 'cols' }, h('label', { for: 'cols' }, t('columns')),
        h('select', { id: 'cols', value: cols, onchange: (e) => { state.cols = e.target.value; prefs.set('cols', state.cols); render(); } },
          ['auto', '1', '2', '3', '4', '5', '6', '8', '10', '12'].map((v) => h('option', { value: v }, v === 'auto' ? t('auto') : v)))),
      segmented(t('view'), [['tiles', t('tiles')], ['table', t('table')]], state.view, (v) => { state.view = v; prefs.set('view', v); render(); })),
    !rows.length ? empty(t('noMatch')) : state.view === 'tiles' ? [
      h('div', { class: 'grid', key: 'grid', style: cols === 'auto' ? {} : { gridTemplateColumns: 'repeat(' + cols + ', minmax(0, 1fr))' } }, rows.map(tile)),
      h('div', { class: 'legend', key: 'legend' }, t('legend'), ['0', '1–20', '21–40', '41–60', '61–80', '81–100%'].map((x, i) => h('span', { class: 'cell h' + i }, x)), h('span', { class: 'cell hx' }, t('legendUnknown')))]
      : nodeTable(rows)];
}
function nodeTable(rows) {
  const cpu = (n) => n.cpu && n.cpu.pct, mem = (n) => n.mem && n.mem.pct;
  return table('nodes', [
    { id: 'name', label: t('name'), val: label, cell: nodeLink, cls: 'pin' },
    { id: 'state', label: t('state'), val: (n) => n.state, cell: stateBadge },
    { id: 'group', label: t('group'), cell: (n) => n.group || DASH },
    { id: 'cpu', label: 'CPU', num: true, val: cpu, cell: (n) => meterCell(cpu(n)) },
    { id: 'load', label: t('load'), tip: t('loadTip'), num: true, val: (n) => list(n.load)[0], cell: (n) => num(list(n.load)[0], 2) },
    { id: 'mem', label: t('memory'), num: true, val: mem, cell: (n) => meterCell(mem(n), level(mem(n), 90, 95)) },
    { id: 'rx', label: t('rx'), num: true, val: (n) => n.net && n.net.rx, cell: (n) => rate(n.net && n.net.rx) },
    { id: 'tx', label: t('tx'), num: true, val: (n) => n.net && n.net.tx, cell: (n) => rate(n.net && n.net.tx) },
    { id: 'read', label: t('read'), num: true, val: (n) => n.io && n.io.read, cell: (n) => rate(n.io && n.io.read) },
    { id: 'write', label: t('write'), num: true, val: (n) => n.io && n.io.write, cell: (n) => rate(n.io && n.io.write) },
    { id: 'gpu', label: 'GPU', tip: t('gpuTip'), num: true, val: gpuAvg, cell: (n) => (list(n.gpus).length ? meterCell(gpuAvg(n)) : DASH) },
    { id: 'temp', label: t('temp'), tip: t('tempTip'), num: true, cell: (n) => deg(n.temp) },
    { id: 'jobs', label: t('jobs'), tip: t('jobsTip'), num: true },
    { id: 'uptime', label: t('uptime'), num: true, val: (n) => n.system && n.system.uptime, cell: (n) => duration(n.system && n.system.uptime) },
    { id: 'alerts', label: t('alerts'), num: true, val: (n) => list(n.alerts).length, cell: (n) => list(n.alerts).length || '' },
  ], rows, { key: (n) => n.name, label: t('nodes'), rowClass: (n) => (n.state !== 'up' ? 'dim' : null), cls: 'nodes' });
}

/* ---------- node detail ---------- */
const section = (title, tip, ...body) => h('section', { class: 'card', key: 'sec-' + title }, h('h3', null, term(title, tip)), ...body);
const facts = (pairs) => h('dl', { class: 'facts' }, pairs.map(([k, v, tip]) => h('div', null, h('dt', null, term(k, tip)), h('dd', null, known(v) && v !== '' ? v : DASH))));

function renderDrawer() {
  const el = $('drawer');
  const n = state.open && nodes().find((x) => x.name === state.open);
  if (!n) { if (el.open) el.close(); return; }
  const fresh = !el.open, changed = el.dataset.node !== n.name;
  el.dataset.node = n.name;
  patch(el, h('div', { class: 'drawer-in', key: 'drawer-' + n.name }, drawerBody(n)));
  if (fresh) el.showModal();
  if (fresh || changed) { el.scrollTop = 0; const b = el.querySelector('[data-close]'); if (b) b.focus(); }
}
function drawerBody(n) {
  const s = n.system || {}, cpu = n.cpu || {}, mem = n.mem || {}, net = n.net || {}, io = n.io || {};
  const cores = list(cpu.cores), alive = n.state === 'up';
  return [
    h('div', { class: 'drawer-head' }, h('h2', { id: 'drawer-title' }, label(n)), stateBadge(n), n.role === 'main' && badge('info', t('main')),
      n.group && h('span', { class: 'muted' }, n.group), h('span', { class: 'grow' }), h('button', { type: 'button', 'data-close': true, onclick: () => go(state.tab) }, t('close'))),
    state.failing && notice('bad', t('staleBanner', { t: clock(state.snapAt, 'time') })),
    !alive && notice('bad', h('strong', null, t('nodeDown')), n.error && h('div', null, t('reason') + ': ' + srv(n.error)), h('div', null, t('lastSeen') + ': ' + clock(n.last_seen))),
    list(n.alerts).length > 0 && h('ul', { class: 'alerts card' }, n.alerts.map((a) => h('li', null, badge(a.level === 'crit' ? 'bad' : 'warn', t(a.level === 'crit' ? 'crit' : 'warn')), ' ', srv(a.text)))),
    h('div', { class: 'two' },
      section(t('system'), null, facts([[t('os'), s.os], [t('kernel'), s.kernel], [t('cpuModel'), s.cpu_model], [t('cores'), s.ncpu], [t('address'), n.address], [t('uptime'), duration(s.uptime)],
        [t('load3'), list(n.load).length ? n.load.map((v) => num(v, 2)).join(' / ') : null, t('loadTip')], [t('lastSeen'), clock(n.last_seen)],
        [t('users'), alive && n.users ? (n.users.length ? [...new Set(n.users)].join(', ') : t('none')) : null], [t('jobs'), n.jobs, t('jobsTip')]])),
      section(t('memory'), null,
        h('div', { class: 'gauge' }, h('span', null, t('memory')), meterCell(mem.pct, level(mem.pct, 90, 95)), h('span', { class: 'muted' }, bytes(mem.used) + ' / ' + bytes(mem.total))),
        swapGauge(mem),
        h('h3', { class: 'gap' }, t('diskIo')),
        h('div', { class: 'pairs' }, h('span', null, t('read'), ' ', h('b', null, rate(io.read))), h('span', null, t('write'), ' ', h('b', null, rate(io.write)))),
        h('h3', { class: 'gap' }, t('network')),
        h('div', { class: 'pairs' }, h('span', null, t('rx'), ' ', h('b', null, rate(net.rx))), h('span', null, t('tx'), ' ', h('b', null, rate(net.tx))), h('span', null, t('usage'), ' ', h('b', null, pct(net.pct)))),
        list(net.ifaces).length > 0 && table('ifaces', [{ id: 'name', label: t('iface'), nosort: true }, { id: 'rx', label: t('rx'), num: true, nosort: true, cell: (r) => rate(r.rx) }, { id: 'tx', label: t('tx'), num: true, nosort: true, cell: (r) => rate(r.tx) },
          { id: 'speed', label: t('speed'), num: true, nosort: true, cell: (r) => (known(r.speed) ? (r.speed >= 1000 ? r.speed / 1000 + ' Gb/s' : r.speed + ' Mb/s') : DASH) }], net.ifaces, { key: (r) => r.name, label: t('iface') }))),
    section('CPU ' + pct(cpu.pct), null,
      h('div', { class: 'pairs' }, h('span', null, term(t('iowait'), t('iowaitTip')), ' ', h('b', null, pct(cpu.iowait)))),
      cores.length ? h('div', { class: 'cores', role: 'img', 'aria-label': t('perCore') + ': ' + cores.map((c) => pct(c, 0)).join(', ') }, cores.map((c, i) => h('span', { tip: t('coreN', { n: i, v: pct(c) }) }, h('i', { style: { height: Math.max(0, Math.min(100, c || 0)) + '%' } })))) : empty(DASH)),
    list(n.gpus).length > 0 && section('GPU', null, table('gpus', [{ id: 'index', label: '#', num: true }, { id: 'name', label: t('name') }, { id: 'util', label: t('usage'), num: true, cell: (g) => meterCell(g.util) },
      { id: 'mem', label: t('gpuMem'), num: true, val: (g) => g.mem_used, cell: (g) => bytes(g.mem_used) + ' / ' + bytes(g.mem_total) }, { id: 'temp', label: t('temp'), num: true, cell: (g) => deg(g.temp) },
      { id: 'power', label: t('watt'), num: true, cell: (g) => (known(g.power) ? Math.round(g.power) + ' W' : DASH) }], n.gpus, { key: (g) => g.index, label: 'GPU' })),
    section(t('filesystems'), null, list(n.fs).length ? fsTable('node-fs', n.fs.map((f) => ({ f })), false) : empty(alive ? t('noData') : DASH)),
    h('div', { class: 'three' },
      section(t('temps'), null, n.temps && n.temps.length ? h('ul', { class: 'plain-list long', tabindex: n.temps.length > 10 ? '0' : null }, n.temps.map((x) => h('li', null, h('span', null, x.label), h('b', null, deg(x.c))))) : empty(alive && n.temps ? t('noData') : DASH)),
      section(t('raid'), t('raidTip'), n.raid && n.raid.length ? h('ul', { class: 'plain-list' }, n.raid.map((r) => h('li', null, h('span', null, r.name), raidBadge(r.state)))) : empty(alive && n.raid ? t('none') : DASH)),
      section(t('failed'), t('failedTip'), n.failed_units && n.failed_units.length ? h('ul', { class: 'plain-list' }, n.failed_units.map((u) => h('li', null, u))) : empty(alive && n.failed_units ? t('none') : DASH))),
    historySection(n), processSection(n)];
}
function swapGauge(mem) {
  const p = known(mem.swap_total) && known(mem.swap_used) && mem.swap_total > 0 ? 100 * mem.swap_used / mem.swap_total : null;
  return h('div', { class: 'gauge' }, h('span', null, term(t('swap'), t('swapTip'))), mem.swap_total === 0 ? h('span', null, t('none')) : meterCell(p, level(p, 50, 90)),
    h('span', { class: 'muted' }, mem.swap_total === 0 ? '' : bytes(mem.swap_used) + ' / ' + bytes(mem.swap_total)));
}
const raidBadge = (s) => badge({ ok: 'ok', degraded: 'bad', rebuilding: 'warn' }[s] || 'mute', TEXT['raid_' + s] ? t('raid_' + s) : s || DASH);

function historySection(n) {
  const r = resource('hist:' + n.name + ':' + state.histRange, '/api/history?node=' + encodeURIComponent(n.name) + '&range=' + state.histRange, 60);
  const span = RANGES.find((x) => x[0] === state.histRange)[2];
  const pts = r.data && list(r.data.points);
  if (pts && r.seen !== pts) { r.seen = pts; r.to = Math.max(state.snap.time || 0, pts.length ? pts[pts.length - 1].t : 0); }
  const chart = (id, title, series, extra) => lineChart(Object.assign({ id: n.name + state.histRange + id, title, points: pts, series: series.map((x, i) => ({ id: x[0], label: x[1], color: 's' + (i + 1) })), from: r.to - span, to: r.to }, extra));
  const pc = { max: 100, fmt: (v) => pct(v, 1), tick: (v) => v + '%' };
  return h('section', { class: 'card', key: 'history' },
    h('div', { class: 'bar' }, h('h3', null, t('history')), h('span', { class: 'grow' }), segmented(t('range'), RANGES.map((x) => [x[0], t(x[1])]), state.histRange, (v) => { state.histRange = v; render(); })),
    r.error && notice('bad', errorText(r.error)),
    !pts ? !r.error && empty(t('loading')) : h('div', { class: 'charts' },
      chart('use', t('chartUse'), [['cpu', 'CPU'], ['mem', t('memory')]].concat(list(n.gpus).length || pts.some((p) => known(p.gpu)) ? [['gpu', 'GPU']] : []), pc),
      chart('net', t('chartNet'), [['rx', t('rx')], ['tx', t('tx')]], { binary: true, fmt: rate, tick: (v) => bytes(v) }),
      chart('temp', t('chartTemp'), [['temp', t('temp')]], { fmt: deg, tick: (v) => v + '°' })));
}

function processSection(n) {
  if (n.state !== 'up') return null;
  const key = 'proc:' + n.name;
  const r = resource(key, '/api/nodes/' + encodeURIComponent(n.name) + '/processes', 10);
  const q = state.procFilter.toLowerCase();
  const rows = list(r.data && r.data.processes).filter((p) => !q || (p.comm + ' ' + p.user + ' ' + p.pid).toLowerCase().includes(q));
  const cols = [
    { id: 'pid', label: t('pid'), num: true }, { id: 'user', label: t('user') },
    { id: 'cpu', label: 'CPU', num: true, tip: t('cpuCoreTip'), cell: (p) => pct(p.cpu, 1) },
    { id: 'mem', label: t('memory'), num: true, cell: (p) => pct(p.mem, 1) },
    { id: 'rss', label: t('rss'), num: true, cell: (p) => bytes(p.rss) },
    { id: 'state', label: t('pstate'), cell: (p) => (TEXT['ps_' + p.state] ? t('ps_' + p.state) : p.state || DASH) },
    { id: 'comm', label: t('command'), cls: 'mono wide' }];
  if (state.me.admin) cols.push({ id: 'act', label: t('action'), nosort: true, cell: (p) => (p.pid > 1 ? h('button', { type: 'button', class: 'small danger-line', 'aria-label': t('endProcess') + ' ' + p.comm + ' ' + p.pid, onclick: () => killDialog(n, p, key) }, t('endProcess')) : '') });
  return h('section', { class: 'card', key: 'procs' },
    h('div', { class: 'bar' }, h('h3', null, t('processes')), r.data && h('span', { class: 'muted' }, t('procShowing', { a: Math.min(PROC_LIMIT, rows.length), b: r.data.processes.length })), h('span', { class: 'grow' }),
      h('input', { type: 'search', 'aria-label': t('procSearch'), placeholder: t('procSearch'), value: state.procFilter, oninput: (e) => { state.procFilter = e.target.value; render(); } })),
    r.error && notice('bad', errorText(r.error)),
    r.data ? table('procs', cols, rows, { key: (p) => p.pid + '-' + p.start, limit: PROC_LIMIT, sort: { col: 'cpu', dir: -1 }, label: t('processes') }) : !r.error && empty(t('loading')));
}
function killDialog(n, p, key) {
  let signal = 'TERM';
  const msg = h('div', { role: 'alert' }), yes = h('button', { type: 'submit', class: 'danger' }, t('endProcess'));
  const option = (v, name, desc) => h('label', { class: 'choice' }, h('input', { type: 'radio', name: 'signal', checked: v === 'TERM', onchange: () => { signal = v; } }), h('span', null, h('b', null, name), h('small', null, desc)));
  modal.open(h('form', { onsubmit: async (e) => {
    e.preventDefault();
    if (modal.busy) return;
    modal.busy = true; yes.disabled = true;
    try {
      const res = await api('/api/nodes/' + encodeURIComponent(n.name) + '/kill', { pid: p.pid, start: p.start, signal }, { timeout: 40000 });
      if (res.ok === false) throw new ApiError('unknown', 200, res.message);
      modal.close(true); $('live').textContent = t('endDone'); reload(key);
    } catch (err) {
      if (!state.me) return;
      modal.busy = false; yes.disabled = false;
      msg.replaceChildren(notice('bad', err.code === 'network' || err.code === 'timeout' ? t('uncertain') : errorText(err)));
    }
  } },
    h('h2', null, t('endTitle')), h('p', null, t('endAsk', { node: label(n) })),
    facts([[t('command'), p.comm], [t('pid'), p.pid], [t('user'), p.user]]),
    option('TERM', t('sigTerm'), t('sigTermD')), option('KILL', t('sigKill'), t('sigKillD')), msg,
    h('div', { class: 'buttons' }, h('button', { type: 'button', 'data-first': true, onclick: () => modal.close() }, t('cancel')), yes)));
}

/* ---------- 2. jobs ---------- */
function jobState(s) {
  const u = String(s || '').toUpperCase();
  const k = /^(R|RUN|RUNNING|E)$/.test(u) ? 'run' : /^(PD|PENDING|Q|QUEUED|W|CF|CONFIGURING)$/.test(u) ? 'wait' : /^(H|HELD|S|SUSPENDED)$/.test(u) ? 'hold' : /^(CG|COMPLETING)$/.test(u) ? 'end' : /^(CD|C|COMPLETED|F_OK)$/.test(u) ? 'done' : /^(F|FAILED|TO|TIMEOUT|OOM|OUT_OF_MEMORY|NF|NODE_FAIL|CA|CANCELLED)/.test(u) ? 'fail' : null;
  return [k, k ? t('js_' + k) : s || DASH];
}
/* Schedulers write 1-02:03:04, 02:03:04 or 03:04. */
function seconds(v) {
  const m = /^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$/.exec(String(v));
  return m ? ((+(m[1] || 0) * 24 + +(m[2] || 0)) * 60 + +m[3]) * 60 + +m[4] : v === '' ? null : v;
}
const jobNodes = (v) => (Array.isArray(v) ? v.join(', ') : known(v) ? String(v) : '');
function jobsTab() {
  const r = resource('jobs', '/api/jobs', 15);
  if (!r.data) return r.error ? notice('bad', errorText(r.error)) : empty(t('loading'));
  const d = r.data, jobs = list(d.jobs);
  if (!d.scheduler && !d.error) return h('div', { class: 'card bigempty' }, h('h2', null, t('noScheduler')), h('p', null, t('noSchedulerD')));
  const q = state.jobFilter.toLowerCase();
  const rows = jobs.filter((j) => !q || [j.id, j.name, j.user, j.queue, jobNodes(j.nodes)].join(' ').toLowerCase().includes(q));
  const kinds = {};
  for (const j of jobs) { const k = jobState(j.state)[0]; if (k) kinds[k] = (kinds[k] || 0) + 1; }
  return [r.error && notice('bad', errorText(r.error)), d.error && notice('bad', t('jobsFail') + ' ' + srv(d.error)),
    h('div', { class: 'bar', key: 'bar' }, filterBox('job-filter', state.jobFilter, (v) => { state.jobFilter = v; }, t('jobSearch')),
      Object.keys(kinds).map((k) => badge({ run: 'ok', fail: 'bad', hold: 'warn' }[k] || 'mute', t('js_' + k) + ' ' + kinds[k])), h('span', { class: 'grow' }), d.scheduler && h('span', { class: 'muted' }, t('scheduler') + ': ' + d.scheduler)),
    rows.length ? table('jobs', [
      { id: 'id', label: t('jobId') }, { id: 'name', label: t('name'), cls: 'wide' }, { id: 'user', label: t('user') },
      { id: 'state', label: t('state'), cell: (j) => { const [k, x] = jobState(j.state); return badge({ run: 'ok', fail: 'bad', hold: 'warn' }[k] || 'mute', x); } },
      { id: 'queue', label: t('queue') }, { id: 'nodes', label: t('node'), val: (j) => jobNodes(j.nodes), cell: (j) => jobNodes(j.nodes) || DASH },
      { id: 'cores', label: t('cores'), num: true }, { id: 'elapsed', label: t('elapsed'), num: true, val: (j) => seconds(j.elapsed), cell: (j) => duration(seconds(j.elapsed)) },
    ], rows, { key: (j) => j.id, label: t('jobs') }) : !d.error && empty(t(jobs.length ? 'noData' : 'noJobs'))];
}

/* ---------- 3. health ---------- */
const NETFS = /^(nfs|cifs|smb|lustre|gpfs|beegfs|ceph|glusterfs|fuse\.(glusterfs|sshfs|ceph))/;
function fsTable(id, rows, withNode) {
  const cols = [
    { id: 'mount', label: t('mount'), val: (r) => r.f.mount, cls: 'wide mono' },
    { id: 'pct', label: t('usage'), num: true, val: (r) => r.f.pct, cell: (r) => h('span', { class: 'mcell' }, meter(r.f.pct, level(r.f.pct, 85, 95)), h('b', null, pct(r.f.pct, 1))) },
    { id: 'used', label: t('used'), num: true, val: (r) => r.f.used, cell: (r) => bytes(r.f.used) }, { id: 'total', label: t('total'), num: true, val: (r) => r.f.total, cell: (r) => bytes(r.f.total) },
    { id: 'device', label: t('device'), val: (r) => r.f.device, cls: 'wide mono' }, { id: 'type', label: t('type'), val: (r) => r.f.type }];
  for (const c of cols) if (!c.cell) { const v = c.val; c.cell = (r) => v(r) || DASH; }
  if (withNode) cols.unshift({ id: 'node', label: t('node'), val: (r) => r.nodes.map(label).join(','), cell: (r) => (r.nodes.length > 1 ? h('span', { class: 'term', tabindex: '0', tip: r.nodes.map(label).join(', ') }, t('sharedBy', { n: r.nodes.length })) : nodeLink(r.nodes[0])) });
  return table(id, cols, rows, { key: (r) => (withNode ? r.nodes[0].name : '') + r.f.device + r.f.mount, sort: { col: 'pct', dir: -1 }, label: t('filesystems') });
}
function statusTab() {
  if (!state.snap) return waiting();
  const rows = shown(), up = rows.filter((n) => n.state === 'up'), off = rows.filter((n) => n.state !== 'up');
  const each = (f) => [].concat(...rows.map((n) => list(f(n)).map((x) => ({ n, x }))));
  const alerts = each((n) => n.alerts), raid = each((n) => n.raid), failed = each((n) => n.failed_units), temps = up.filter((n) => known(n.temp));
  const fs = [], shared = new Map();
  for (const n of rows) for (const f of list(n.fs)) {
    const key = NETFS.test(f.type || '') ? f.device + '|' + f.mount : null;
    if (key && shared.has(key)) { shared.get(key).nodes.push(n); continue; }
    const row = { f, nodes: [n] }; fs.push(row); if (key) shared.set(key, row);
  }
  const nodeCol = { id: 'node', label: t('node'), val: (r) => label(r.n), cell: (r) => nodeLink(r.n) };
  const key = (r) => r.n.name + '/' + (r.x.name || r.x.text || r.x);
  return [h('div', { class: 'bar', key: 'bar' }, nodeFilter(), countShown(rows.length)),
    off.length > 0 && notice('info', t('notReported', { n: off.length, list: off.map(label).join(', ') })),
    section(t('alerts'), null, alerts.length ? table('alerts', [{ id: 'level', label: t('level'), val: (r) => (r.x.level === 'crit' ? 0 : 1), cell: (r) => badge(r.x.level === 'crit' ? 'bad' : 'warn', t(r.x.level === 'crit' ? 'crit' : 'warn')) }, nodeCol, { id: 'text', label: t('content'), val: (r) => r.x.text, cell: (r) => srv(r.x.text), cls: 'wide' }], alerts, { key, sort: { col: 'level', dir: 1 }, label: t('alerts') }) : empty(t('noAlerts'))),
    section(t('filesystems'), null, fs.length ? fsTable('all-fs', fs, true) : empty(t('noData'))),
    h('div', { class: 'three' },
      section(t('temps'), t('tempTip'), temps.length ? table('temps', [nodeCol, { id: 't', label: t('temp'), num: true, val: (r) => r.n.temp, cell: (r) => deg(r.n.temp) }, { id: 'where', label: t('sensor'), val: (r) => hottest(r.n), cell: (r) => hottest(r.n) || DASH }], temps.map((n) => ({ n, x: 'temp' })), { key, sort: { col: 't', dir: -1 }, label: t('temps') }) : empty(t('noData'))),
      section(t('raid'), t('raidTip'), raid.length ? table('raid', [nodeCol, { id: 'name', label: t('name'), val: (r) => r.x.name, cell: (r) => r.x.name }, { id: 'state', label: t('state'), val: (r) => ['degraded', 'rebuilding', 'ok'].indexOf(r.x.state), cell: (r) => raidBadge(r.x.state) }], raid, { key, sort: { col: 'state', dir: 1 }, label: t('raid') }) : empty(t('noRaid'))),
      section(t('failed'), t('failedTip'), failed.length ? table('failed', [nodeCol, { id: 'unit', label: t('service'), val: (r) => r.x, cell: (r) => r.x, cls: 'wide mono' }], failed, { key, label: t('failed') }) : empty(t('noFailed'))))];
}
const hottest = (n) => { const x = list(n.temps).filter((s) => known(s.c)).sort((a, b) => b.c - a.c)[0]; return x ? x.label : ''; };

/* ---------- 4. reports ---------- */
function reportTab() {
  const key = 'report:' + state.range, r = resource(key, '/api/report?range=' + state.range, 300);
  const d = r.data, nodeRows = list(d && d.nodes), userRows = list(d && d.users);
  const file = (what) => 'srvmon-' + what + '-' + state.range + '-' + clock(Date.now() / 1000).slice(0, 10) + '.csv';
  const fix = (v, k) => (known(v) ? Number(v).toFixed(k) : '');
  const csv = (fn) => h('button', { type: 'button', onclick: fn }, t('csv'));
  const p = (id, name, k) => ({ id, label: t(name), num: true, cell: k ? (x) => meterCell(x[id]) : (x) => pct(x[id], 1) });
  return [h('div', { class: 'bar', key: 'bar' }, segmented(t('range'), RANGES.map((x) => [x[0], t(x[1])]), state.range, (v) => { state.range = v; render(); }),
    h('button', { type: 'button', onclick: () => reload(key), disabled: r.busy }, t('refresh')), r.busy && h('span', { class: 'muted' }, t('loading'))),
    r.error && notice('bad', errorText(r.error)),
    d && h('section', { class: 'card', key: 'rep-nodes' }, h('div', { class: 'bar' }, h('h3', null, t('perNode')), h('span', { class: 'grow' }), nodeRows.length > 0 && csv(() => downloadCsv(file('nodes'),
      [[t('node'), t('cpuAvg') + ' (%)', t('cpuMax') + ' (%)', t('memAvg') + ' (%)', t('memMax') + ' (%)', t('rxTotal') + ' (bytes)', t('txTotal') + ' (bytes)', t('upPct') + ' (%)', t('samples')]]
        .concat(nodeRows.map((x) => [x.node, fix(x.cpu_avg, 2), fix(x.cpu_max, 2), fix(x.mem_avg, 2), fix(x.mem_max, 2), fix(x.rx_bytes, 0), fix(x.tx_bytes, 0), fix(x.up_pct, 2), x.samples]))))),
    nodeRows.length ? table('rep-nodes', [{ id: 'node', label: t('node'), cls: 'pin' }, p('cpu_avg', 'cpuAvg', 1), p('cpu_max', 'cpuMax'), p('mem_avg', 'memAvg', 1), p('mem_max', 'memMax'),
      { id: 'rx_bytes', label: t('rxTotal'), num: true, cell: (x) => bytes(x.rx_bytes) }, { id: 'tx_bytes', label: t('txTotal'), num: true, cell: (x) => bytes(x.tx_bytes) },
      Object.assign(p('up_pct', 'upPct'), { tip: t('upPctTip') }), { id: 'samples', label: t('samples'), num: true, cell: (x) => num(x.samples) }], nodeRows, { key: (x) => x.node, label: t('perNode') }) : empty(t('noHistory'))),
    d && h('section', { class: 'card narrow', key: 'rep-users' }, h('div', { class: 'bar' }, h('h3', null, t('perUser')), h('span', { class: 'grow' }), userRows.length > 0 && csv(() => downloadCsv(file('users'), [[t('user'), t('coreHours')]].concat(userRows.map((x) => [x.user, fix(x.core_hours, 3)]))))),
      userRows.length ? table('rep-users', [{ id: 'user', label: t('user') }, { id: 'core_hours', label: t('coreHours'), tip: t('coreHoursTip'), num: true, cell: (x) => num(x.core_hours, 1) }], userRows, { key: (x) => x.user, sort: { col: 'core_hours', dir: -1 }, label: t('perUser') }) : empty(t('noHistory'))),
    !d && !r.error && empty(t('loading'))];
}

/* ---------- 5. power ---------- */
const can = (n, a) => !!(n.power && n.power[a]);
function whyNot(n, a) {
  if (n.role === 'main') return t(a === 'shutdown' || a === 'reboot' ? 'why_main_conf' : 'why_main_never');
  return t(a === 'on' ? 'why_on' : FORCED.includes(a) ? 'why_ipmi' : 'why_soft');
}
const powerBadge = (n) => { const s = (n.power && n.power.status) || 'unknown'; return badge({ on: 'ok', off: 'mute' }[s] || 'mute', t(TEXT['p_' + s] ? 'p_' + s : 'p_unknown')); };
const usageNote = (n) => [list(n.users).length ? t('inUse', { u: new Set(n.users).size }) : null, n.jobs ? t('jobsN', { n: n.jobs }) : null].filter(Boolean).join(' · ');
function reasons(n) {
  const by = new Map();
  for (const a of ACTIONS) if (!can(n, a)) { const w = whyNot(n, a); by.set(w, (by.get(w) || []).concat(t('a_' + a))); }
  return [...by].map(([w, a]) => h('div', null, h('b', null, a.join(', ')), ': ' + w));
}
function powerTab() {
  if (!state.snap) return waiting();
  const groups = [...new Set(nodes().map((n) => n.group).filter(Boolean))];
  const match = matcher(state.pwFilter);
  const rows = nodes().filter((n) => match(n) && (!state.pwGroup || n.group === state.pwGroup));
  for (const name of [...state.selected]) if (!nodes().some((n) => n.name === name)) state.selected.delete(name);
  const sel = nodes().filter((n) => state.selected.has(n.name)), hidden = sel.filter((n) => !rows.includes(n)).length;
  const pick = (n, on) => { if (on) state.selected.add(n.name); else state.selected.delete(n.name); render(); };
  const button = (a) => {
    const able = sel.filter((n) => can(n, a)).length;
    return h('span', { class: 'act' }, h('button', { type: 'button', key: 'act-' + a, class: FORCED.includes(a) ? 'danger-line' : null, disabled: !able, onclick: () => powerDialog(a, sel) }, (FORCED.includes(a) ? '⚠ ' : '') + t('a_' + a)),
      h('small', { class: 'muted' }, sel.length ? t('canCount', { a: able, b: sel.length }) : '\u00a0'));
  };
  return [h('p', { class: 'muted', key: 'intro' }, t('pwIntro')),
    h('div', { class: 'bar', key: 'bar' }, filterBox('pw-filter', state.pwFilter, (v) => { state.pwFilter = v; }, t('filterPh'), t('filterTip')),
      groups.length > 0 && h('div', { class: 'field' }, h('label', { for: 'pw-group' }, t('group')), h('select', { id: 'pw-group', value: state.pwGroup, onchange: (e) => { state.pwGroup = e.target.value; render(); } }, h('option', { value: '' }, t('all')), groups.map((g) => h('option', { value: g }, g)))),
      h('button', { type: 'button', onclick: () => { rows.forEach((n) => state.selected.add(n.name)); render(); } }, t('selectShown')),
      h('button', { type: 'button', disabled: !sel.length, onclick: () => { state.selected.clear(); render(); } }, t('clearSel')), countShown(rows.length)),
    h('div', { class: 'card powerbar', key: 'powerbar' },
      h('div', { class: 'sel', role: 'status' }, h('b', null, t('selected', { n: sel.length })), hidden > 0 && h('div', { class: 'muted' }, t('selectedHidden', { n: hidden }))),
      h('div', { class: 'acts' }, h('span', { class: 'acts-title' }, t('normalActions')), h('div', null, ['on', 'shutdown', 'reboot'].map(button),
        h('span', { class: 'act' }, h('button', { type: 'button', key: 'act-status', disabled: !sel.length || state.pwChecking, onclick: () => checkPower(sel) }, t(state.pwChecking ? 'loading' : 'a_status')), h('small', null, '\u00a0')))),
      h('div', { class: 'acts forced' }, h('span', { class: 'acts-title' }, t('forcedActions')), h('div', null, FORCED.map(button)))),
    state.pwError && notice('bad', state.pwError),
    state.pwResult && h('section', { class: 'card', key: 'pw-result' }, h('div', { class: 'bar' }, h('h3', null, t('lastResult') + ': ' + t('a_' + state.pwResult.action)), h('span', { class: 'muted' }, clock(state.pwResult.at)), h('span', { class: 'grow' }), h('button', { type: 'button', class: 'small', onclick: () => { state.pwResult = null; render(); } }, t('close'))), resultList(state.pwResult)),
    rows.length ? table('power', [
      { id: 'sel', label: '', nosort: true, cell: (n) => h('label', { class: 'hit' }, h('input', { type: 'checkbox', checked: state.selected.has(n.name), 'aria-label': t('selectNode', { n: label(n) }), onchange: (e) => pick(n, e.target.checked) })) },
      { id: 'name', label: t('name'), val: label, cell: (n) => [nodeLink(n), n.role === 'main' && [' ', badge('info', t('main'))]] },
      { id: 'group', label: t('group'), cell: (n) => n.group || DASH },
      { id: 'power', label: t('power'), val: (n) => n.power && n.power.status, cell: powerBadge },
      { id: 'state', label: t('state'), val: (n) => n.state, cell: stateBadge },
      { id: 'use', label: t('jobs') + ' · ' + t('users'), nosort: true, cell: (n) => (n.state === 'up' ? usageNote(n) || t('none') : DASH) },
      { id: 'can', label: t('canDo'), nosort: true, cell: (n) => ACTIONS.filter((a) => can(n, a)).map((a) => t('a_' + a)).join(', ') || DASH },
      { id: 'why', label: t('cannot'), nosort: true, cls: 'why', cell: (n) => { const w = reasons(n); return w.length ? w : t('none'); } },
    ], rows, { key: (n) => n.name, label: t('tab_power'), rowClass: (n) => (state.selected.has(n.name) ? 'picked' : null) }) : empty(t('noMatch'))];
}
const nodeLabel = (name) => { const n = nodes().find((x) => x.name === name); return n ? label(n) : name; };
function resultList(r) {
  const good = r.results.filter((x) => x.ok).length;
  return h('div', null, h('p', null, t('resSummary', { a: good, b: r.results.length - good })), h('ul', { class: 'results' }, r.results.map((x) => h('li', null, badge(x.ok ? 'ok' : 'bad', (x.ok ? '✓ ' : '✕ ') + t(x.ok ? 'resOk' : 'resFail')), h('b', null, nodeLabel(x.node)), h('span', null, srv(x.message))))));
}
async function checkPower(sel) {
  const main = sel.find((n) => n.role === 'main');
  state.pwChecking = true; state.pwError = null; render();
  try {
    const body = { action: 'status', nodes: sel.map((n) => n.name) };
    if (main) body.confirm = main.name; // reading the state is harmless, but the API wants it for any request with the main node
    const r = await api('/api/power', body, { timeout: 120000 });
    state.pwResult = { action: 'status', at: Date.now() / 1000, results: r.results };
  } catch (e) { state.pwError = errorText(e); }
  state.pwChecking = false;
  if (state.me) { render(); poll(); }
}
function powerDialog(action, sel) {
  const targets = sel.filter((n) => can(n, action)), left = sel.filter((n) => !can(n, action));
  const main = targets.find((n) => n.role === 'main'), forced = FORCED.includes(action);
  const pw = h('input', { type: 'password', id: 'pw-again', autocomplete: 'current-password', 'data-first': true, oninput: () => check() });
  const typed = h('input', { id: 'pw-main', 'data-first': true, autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false', oninput: () => check() });
  const msg = h('div', { role: 'alert' });
  const yes = h('button', { type: 'submit', class: forced || main || action !== 'on' ? 'danger' : 'primary', disabled: true }, t('execute', { n: targets.length, a: t('a_' + action) }));
  const no = h('button', { type: 'button', onclick: () => modal.close() }, t('cancel'));
  const check = () => { yes.disabled = modal.busy || !pw.value || (!!main && typed.value !== main.name); };
  const submit = async (e) => {
    e.preventDefault(); check();
    if (yes.disabled) return;
    const body = { action, nodes: targets.map((n) => n.name), password: pw.value };
    if (main) body.confirm = typed.value;
    modal.busy = true; check(); no.disabled = pw.disabled = typed.disabled = true;
    msg.replaceChildren(notice('info', t('executing')));
    try {
      const r = await api('/api/power', body, { timeout: 300000 });
      state.pwResult = { action, at: Date.now() / 1000, results: r.results }; state.pwError = null;
      state.selected.clear(); pw.value = '';
      modal.open(h('h2', null, t('results', { a: t('a_' + action) })), resultList(state.pwResult), h('div', { class: 'buttons' }, h('button', { type: 'button', 'data-first': true, onclick: () => modal.close() }, t('close'))));
      render(); poll();
    } catch (err) {
      if (!state.me) return;
      modal.busy = false; no.disabled = pw.disabled = typed.disabled = false; pw.value = ''; check(); pw.focus();
      msg.replaceChildren(notice('bad', err.code === 'network' || err.code === 'timeout' || (err.status >= 500 && err.code !== 'auth_unavailable') ? t('uncertain') : errorText(err)));
    }
  };
  modal.open(h('form', { class: forced ? 'forced' : null, onsubmit: submit },
    h('h2', null, (forced ? '⚠ ' : '') + t('a_' + action) + ' — ' + t('targetN', { n: targets.length })),
    h('p', { class: forced ? 'strong-warn' : null }, t('c_' + action)),
    main && h('div', { class: 'mainwarn' }, h('strong', null, '⚠ ' + t('mainWarn')), h('p', null, t('mainWarn_' + action))),
    h('ul', { class: 'targets', tabindex: '0', 'aria-label': t('targetN', { n: targets.length }) }, targets.map((n) => h('li', null, h('b', null, label(n)), label(n) !== n.name && ' (' + n.name + ')', ' ', stateBadge(n), h('span', { class: 'muted' }, ' ' + usageNote(n))))),
    left.length > 0 && h('details', { class: 'left', open: true }, h('summary', null, t('excludedN', { n: left.length })), h('ul', null, left.map((n) => h('li', null, h('b', null, label(n)), ': ' + whyNot(n, action))))),
    main && [h('label', { for: 'pw-main' }, t('typeMain', { n: main.name })), typed],
    h('label', { for: 'pw-again' }, t('pwAgain', { u: state.me.user })), pw, msg,
    h('div', { class: 'buttons' }, no, yes)));
}

/* ---------- 6. audit ---------- */
function auditTab() {
  const r = resource('audit', '/api/audit', 30), q = state.auditFilter.toLowerCase();
  const text = (v) => (known(v) ? (typeof v === 'object' ? JSON.stringify(v) : String(v)) : DASH);
  const rows = list(r.data && r.data.entries).map((e, i) => Object.assign({ i }, e)).filter((e) => !q || [e.user, e.ip, e.action, e.target, e.result].map(text).join(' ').toLowerCase().includes(q));
  return [h('p', { class: 'muted', key: 'intro' }, t('auditIntro')),
    h('div', { class: 'bar', key: 'bar' }, filterBox('audit-filter', state.auditFilter, (v) => { state.auditFilter = v; }, ''), h('button', { type: 'button', disabled: r.busy, onclick: () => reload('audit') }, t('refresh'))),
    r.error && notice('bad', errorText(r.error)),
    !r.data ? !r.error && empty(t('loading')) : rows.length ? table('audit', [
      { id: 'time', label: t('time'), num: false, cell: (e) => (typeof e.time === 'number' ? clock(e.time) : text(e.time)) }, { id: 'user', label: t('user'), cell: (e) => text(e.user) }, { id: 'ip', label: t('ip'), cell: (e) => text(e.ip), cls: 'mono' },
      { id: 'action', label: t('action'), cell: (e) => text(e.action) }, { id: 'target', label: t('target'), val: (e) => text(e.target), cell: (e) => text(e.target), cls: 'wide' }, { id: 'result', label: t('result'), val: (e) => text(e.result), cell: (e) => srv(text(e.result)), cls: 'wide' },
    ], rows, { key: (e) => e.time + '-' + (r.data.entries.length - e.i), label: t('tab_audit') }) : empty(t('noAudit'))];
}

/* ---------- start ---------- */
$('modal').addEventListener('cancel', (e) => { e.preventDefault(); modal.close(); });
$('drawer').addEventListener('cancel', (e) => { e.preventDefault(); go(state.tab); });
$('drawer').addEventListener('click', (e) => { if (e.target === $('drawer')) go(state.tab); });
$('drawer').setAttribute('aria-labelledby', 'drawer-title');
trapFocus($('modal')); trapFocus($('drawer'));
(async function start() {
  try {
    const me = await api('/api/me', undefined, { quiet: true });
    state.me = me; if (me.site) rememberSite(me.site);
  } catch (e) { if (e.status !== 401) state.loginMsg = errorText(e); }
  state.booted = true;
  readHash(); render();
  if (state.me) poll(); else { const u = $('username'); if (u) u.focus(); }
})();
