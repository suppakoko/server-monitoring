'use strict';
/* Frame: server access, session, polling, navigation, header, login. The pages are in pages.js, power.js and more.js. */
const $ = (id) => document.getElementById(id);
const CHART_RANGES = [['1h', 'r1h', 3600], ['24h', 'r24h', 86400], ['7d', 'r7d', 604800], ['30d', 'r30d', 2592000]];
const ACTIONS = ['on', 'shutdown', 'reboot', 'off', 'reset'];
const FORCED = ['off', 'reset'];

const state = {
  booted: false, me: null, site: prefs.get('site', ''), loginMsg: null, loginBusy: false, otp: false, pastAll: false, testing: false, tested: null, back: false,
  tab: 'home', open: null, menu: null,
  snap: null, snapAt: null, failing: null, checked: {},
  filter: '', show: 'all', view: prefs.get('home_view', 'cards'),
  histRange: '24h', histPicked: false, procFilter: '', procSystem: false, procAll: false,
  jobFilter: '', usageRange: 'this_month', noMonths: false, auditAll: false, auditDay: '',
  pwFilter: '', pwGroup: '', selected: new Set(), override: new Set(), pwChecking: false, pwError: null, meAt: 0, lostRights: false,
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
  if (res.status === 401 && !['bad_password', 'otp_required', 'otp_not_set_up'].includes(code) && !opts.quiet) signedOut(t('sessionEnded'));
  if (res.status === 403 && code !== 'forbidden' && body !== undefined && !opts.retried && state.me) {
    // Signed in again in another tab: the token changed. A refused request ran nothing, so one retry is safe.
    const me = await api('/api/me');
    if (me.csrf !== state.me.csrf) { state.me = me; return api(path, body, Object.assign({}, opts, { retried: true })); }
  }
  if (code === 'forbidden' && isAdmin() && path !== '/api/me') checkRights(body !== undefined);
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
/* Rights can be taken away while somebody is signed in. Then the page goes on as that of an ordinary user and says why. */
async function checkRights(refused) {
  const before = state.me;
  state.meAt = Date.now();
  let me;
  try { me = await api('/api/me'); } catch (e) { return; }
  if (!state.me || state.me !== before || me.user !== before.user) return;
  state.me = Object.assign({}, before, me);
  if (before.admin && !me.admin) {
    state.lostRights = refused ? 'refused' : 'lost'; state.menu = null; state.pwError = null; state.tested = null; state.checked = {};
    state.selected.clear(); state.override.clear();
    clearResources(); modal.close(true);
    history.replaceState(null, '', '#' + (ADMIN_TABS.concat('settings').includes(state.tab) ? 'home' : state.tab));      // also closes the server's own window, which would hide the notice
    readHash(); window.scrollTo(0, 0);
    poll();
  }
  render();
}
const rightsNotice = () => state.lostRights && h('div', { class: 'notice info', role: 'status', key: 'rights' }, h('p', null, h('b', null, L('관리자 권한이 해제되었습니다. ', 'Your administrator rights were removed. ')), state.lostRights === 'refused' && L('방금 누른 일은 실행되지 않았습니다. ', 'What you just asked for was not done. '), L('서버 상태는 계속 볼 수 있습니다. 전원 관리, 터미널, 설정처럼 관리자만 쓰는 메뉴는 이제 보이지 않습니다. 잘못된 것 같으면 이 서버를 관리하는 사람에게 물어보세요.', 'You can still look at the servers. What only administrators use, such as power, terminals and settings, is no longer shown. If this seems wrong, ask the person who manages the servers.')),
  h('p', { class: 'actions' }, button(L('알겠습니다', 'OK'), () => { state.lostRights = false; render(); })));
let pollTimer = null, polling = false;
async function poll() {
  clearTimeout(pollTimer);
  if (polling || !state.me || document.hidden) return;
  polling = true;
  if (isAdmin() && Date.now() - state.meAt > 60000) checkRights();
  const me = state.me;
  try {
    const snap = await api('/api/nodes');
    if (state.me && state.me.user === me.user) {
      if (state.failing) $('live').textContent = '';
      state.snap = snap; state.snapAt = Date.now() / 1000; state.failing = null;
      track.check();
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
  const main = nodes().find(isMain);
  if (message && isAdmin() && state.tab === 'add') message = L('로그인이 풀렸습니다. 다시 로그인하면 서버 추가 화면으로 돌아갑니다.', 'You were signed out. Sign in again to return to the Add a server page.');
  else if (message && main && track.waiting(main.name)) { message = L('메인 서버가 다시 켜져 연결되었습니다. 다시 로그인하세요.', 'The main server is back. Please sign in again.'); state.back = true; $('live').textContent = message; }
  Object.assign(state, { me: null, snap: null, failing: null, loginMsg: message || null, menu: null, pwError: null, checked: {}, otp: false, tested: null, lostRights: false });
  state.selected.clear(); state.override.clear();
  clearResources();
  modal.close(true);
  if ($('drawer').open) $('drawer').close();
  render();
}
async function signIn(form) {
  const username = form.username.value.trim(), password = form.password.value;
  const otp = state.otp ? form.otp.value.replace(/\s/g, '') : null;
  if (!username || !password) { state.otp = false; state.loginMsg = t('enterBoth'); render(); return; }
  if (state.otp && !/^\d{6}$/.test(otp)) { state.loginMsg = L('숫자 6자리를 모두 입력하세요.', 'Enter all 6 digits.'); render(); form.otp.focus(); return; }
  state.loginBusy = true; state.loginMsg = null; state.back = false; render();
  try {
    const me = await api('/api/login', otp ? { username, password, otp } : { username, password }, { quiet: true, timeout: 40000 });
    form.password.value = '';
    let more = {};
    try { more = await api('/api/me', undefined, { quiet: true }); } catch (e) { /* the login answer is enough to go on */ }
    if (more.site) rememberSite(more.site);
    state.me = Object.assign(me, more);
    state.loginBusy = false; state.otp = false;
    readHash(); render(); poll();
  } catch (e) {
    state.loginBusy = false;
    if (e.code === 'otp_required' && !state.otp) { state.otp = true; render(); $('otp').focus(); return; }          // the password was right: one more step
    if (state.otp && ['bad_credentials', 'network', 'timeout', 'otp_required'].includes(e.code)) {
      state.loginMsg = e.code === 'bad_credentials' || e.code === 'otp_required' ? L('숫자가 맞지 않거나 이미 쓴 숫자입니다. 앱에 새 숫자가 나오면 그 숫자를 입력하세요. 계속 안 되면 휴대전화의 시계가 맞는지 보세요.', 'The code is wrong or was already used. Wait for the next one and enter it. If it keeps failing, check the clock of your phone.') : errorText(e);
      render(); form.otp.value = ''; form.otp.focus(); return;
    }
    state.otp = false;
    state.loginMsg = errorText(e).replace(L(' 아무 명령도 실행하지 않았습니다.', ' No command was run.'), '');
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

/* ---------- navigation: #tab or #tab/server ---------- */
const OLD_TABS = { monitor: 'home', status: 'problems', report: 'usage', audit: 'history' };
const ADMIN_TABS = ['power', 'history', 'add'];
const HIDDEN_TABS = () => (isAdmin() ? ['settings'] : []);      // reached from the name menu, not from the main menu
function tabs() {
  return ['home', 'jobs', 'problems', 'usage', 'power', 'history', 'add', 'help'].filter((x) => (isAdmin() || !ADMIN_TABS.includes(x)) && (x !== 'jobs' || isAdmin() || scheduler() || (jobsData().data || {}).error));
}
function readHash() {
  let [tab, node] = location.hash.slice(1).split('/');
  tab = OLD_TABS[tab] || tab;
  state.tab = tab === 'jobs' || tabs().concat(HIDDEN_TABS()).includes(tab) ? tab : 'home';      // whether there is a scheduler may not be known yet
  let name = null;
  try { name = node ? decodeURIComponent(node) : null; } catch (e) { /* bad link */ }
  if (name !== state.open) { state.open = name; state.procFilter = ''; state.procAll = state.procSystem = false; }
}
const go = (tab, node) => { location.hash = tab + (node ? '/' + encodeURIComponent(node) : ''); };
window.addEventListener('hashchange', () => {
  const before = state.tab;
  hideTip();
  if (!state.me) return;
  readHash(); state.menu = null; render();
  if (state.tab !== before) window.scrollTo(0, 0);
});

/* ---------- server helpers ---------- */
const nodes = () => (state.snap ? state.snap.nodes : []);
const label = (n) => n.label || n.name;
const isStale = (n) => n.state === 'up' && known(n.last_seen) && state.snap.time - n.last_seen > Math.max(30, 4 * (state.snap.interval || 5));
const sum = (a) => a.reduce((x, y) => x + y, 0);
const list = (v) => v || [];
const isAdmin = () => !!(state.me && state.me.admin);
const single = () => nodes().length === 1;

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
/* ---------- frame ---------- */
function render() {
  if (!state.booted) return;
  document.title = (state.back ? L('✓ 다시 연결됨 — ', '✓ Back — ') : '') + (state.site || t('appName'));
  if (!state.me) { patch($('app'), loginPage()); return; }
  const page = { home: homeTab, jobs: jobsTab, problems: problemsTab, usage: usageTab, power: powerTab, history: historyTab, add: addTab, help: helpTab, settings: settingsTab }[state.tab];
  patch($('app'), header(), h('main', { key: 'main-' + state.tab, class: state.failing ? 'stale' : null }, outsideNotice(), rightsNotice(), state.failing && staleNotice(), page()));
  renderDrawer();
}
function staleNotice() {
  const main = nodes().find(isMain);
  if (main && track.waiting(main.name)) {
    const x = track.get(main.name), min = Math.max(1, Math.ceil((Date.now() / 1000 - x.real) / 60)), off = x.action === 'shutdown' || x.action === 'off';
    return off ? notice('warn', L(`메인 서버에 끄라는 명령을 보냈고, 지금 연결이 끊겼습니다(${min}분째). 여기서는 다시 켤 수 없습니다. 서버 앞에서 전원 버튼을 누르거나 원격 전원 장치를 쓰세요. 다시 연결되면 알려 드립니다.`, `The main server was told to switch off and the connection is gone (minute ${min}). It cannot be switched on from here: press its power button or use its remote power unit. You will be told when it is back.`))
      : notice(min > 10 ? 'warn' : 'info', L(`메인 서버가 다시 시작하는 중입니다(${min}분째). 이 화면을 열어 두세요. 다시 연결되면 알려 드립니다.`, `The main server is restarting (minute ${min}). Keep this page open. You will be told when it is back.`), min > 10 && L(' 평소보다 오래 걸립니다. 서버 앞의 화면을 확인해 보세요.', ' This takes longer than usual. Look at the screen of the machine itself.'));
  }
  return notice('bad', state.snapAt ? t('staleBanner', { t: clock(state.snapAt, 'time') }) : errorText(state.failing));
}
const waiting = () => (state.failing ? null : empty(t('loading')));

const themeChoice = () => segmented(t('theme'), ['auto', 'light', 'dark'].map((v) => [v, t('theme_' + v)]), prefs.get('theme', 'auto'), (v) => { prefs.set('theme', v); applyTheme(v); render(); });
const langChoice = () => segmented(t('language'), [['ko', '한국어'], ['en', 'English']], lang, (l) => { setLang(l); render(); });

/* Second step. The first form stays in the page, hidden, so that nothing has to be typed twice. */
function otpStep() {
  return h('div', { class: 'otp', key: 'otp-step' }, h('p', null, h('b', null, L('한 단계 더 남았습니다.', 'One more step.')), ' ', L('휴대전화의 인증 앱(Google Authenticator 등)을 열어, 이 서버 이름 아래에 나오는 숫자 6자리를 입력하세요.', 'Open the authenticator app on your phone (Google Authenticator or similar) and enter the 6 digits shown for this server.')),
    state.loginMsg && notice('bad', state.loginMsg),
    h('label', { for: 'otp' }, L('인증 앱의 숫자 6자리', '6-digit code')),
    h('input', { key: 'otp', id: 'otp', name: 'otp', class: 'code-input', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 7, spellcheck: 'false' }),
    h('button', { type: 'submit', class: 'primary', disabled: state.loginBusy }, t(state.loginBusy ? 'loggingIn' : 'login')),
    button(L('처음으로 돌아가기', 'Back to the start'), () => { state.otp = false; state.loginMsg = null; $('password').value = ''; render(); $('username').focus(); }, 'link'),
    h('p', { class: 'muted small' }, L('숫자는 30초마다 바뀝니다. 휴대전화를 잃어버렸거나 앱을 지웠다면 담당자에게 다시 등록해 달라고 하세요.', 'The code changes every 30 seconds. If you lost the phone or removed the app, ask the person in charge to set it up again.')));
}
function loginPage() {
  return h('div', { class: 'login', key: 'login' },
    h('form', { class: 'card', novalidate: true, onsubmit: (e) => { e.preventDefault(); if (!state.loginBusy) signIn(e.target); } },
      h('img', { src: 'favicon.svg', alt: '', width: 44, height: 44 }),
      h('h1', null, state.site || t('appName')),
      state.otp && otpStep(),
      h('div', { class: 'first-step', key: 'first-step', hidden: state.otp }, h('p', { class: 'muted' }, t('loginIntro')),
      !state.otp && state.loginMsg && notice(state.back ? 'ok' : 'bad', state.loginMsg),
      h('label', { for: 'username' }, t('userId')),
      h('input', { key: 'username', id: 'username', name: 'username', autocomplete: 'username', autocapitalize: 'none', spellcheck: 'false' }),
      h('label', { for: 'password' }, t('password')),
      h('input', { key: 'password', id: 'password', name: 'password', type: 'password', autocomplete: 'current-password' }),
      !state.otp && h('button', { type: 'submit', class: 'primary', disabled: state.loginBusy }, t(state.loginBusy ? 'loggingIn' : 'login')),
      h('p', { class: 'muted small' }, L('비밀번호를 잊었다면 이 서버를 관리하는 사람에게 물어보세요. 여기서는 바꿀 수 없습니다.', 'Forgot it? Ask the person who manages this server. It cannot be changed here.')))),
    h('div', { class: 'login-tools' }, langChoice(), themeChoice()));
}

function toggleMenu(which) { state.menu = state.menu === which ? null : which; render(); }
function header() {
  const count = state.snap ? openProblems().length : 0;
  return h('header', { class: 'top', key: 'top' },
    h('div', { class: 'top-row' },
      h('button', { type: 'button', class: 'nav-button', 'aria-expanded': String(state.menu === 'nav'), 'aria-controls': 'nav', onclick: () => toggleMenu('nav') }, '☰ ', t('menu')),
      h('a', { class: 'brand', href: '#home' }, h('img', { src: 'favicon.svg', alt: '', width: 28, height: 28 }), h('strong', null, state.site || t('appName'))),
      state.snapAt && h('span', { class: 'when' }, t('updated', { t: clock(state.snapAt, 'time') })),
      h('div', { class: 'who' }, h('button', { type: 'button', class: 'who-button', 'aria-expanded': String(state.menu === 'user'), 'aria-controls': 'user-menu', onclick: () => toggleMenu('user') }, h('span', { class: 'who-name' }, state.me.user), ' ▾'),
        state.menu === 'user' && h('div', { class: 'popup', id: 'user-menu', key: 'user-menu' },
          h('p', null, h('b', null, state.me.user), ' · ', isAdmin() ? t('admin') : L('일반 사용자', 'ordinary user')),
          h('span', { class: 'popup-label' }, '언어 / Language'), langChoice(), h('span', { class: 'popup-label' }, t('theme')), themeChoice(),
          isAdmin() && h('a', { class: 'popup-link', href: '#settings', onclick: () => { state.menu = null; render(); } }, L('설정 보기 (알림, 외부 접속)', 'Settings (notifications, outside access)')),
          button(t('logout'), signOut, 'wide')))),
    h('nav', { id: 'nav', class: state.menu === 'nav' ? 'open' : null, 'aria-label': t('mainNav') }, tabs().map((x) => h('a', { href: '#' + x, key: 'tab-' + x, 'aria-current': x === state.tab ? 'page' : null, onclick: () => { if (state.menu) { state.menu = null; render(); } } },
      t('tab_' + x), x === 'problems' && count > 0 && h('span', { class: 'count', 'aria-label': L(`${count}건`, `${count} items`) }, count)))));
}
document.addEventListener('click', (e) => { if (state.menu && e.target.isConnected && !e.target.closest('.who,.nav-button,nav')) { state.menu = null; render(); } });
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  hideTip();
  if (state.menu) { const b = document.querySelector(state.menu === 'user' ? '.who-button' : '.nav-button'); state.menu = null; render(); if (b) b.focus(); }
});

/* Who to call. Never says that somebody has been told. */
function contactLine() {
  const c = state.me.contact;
  if (c) return h('p', { class: 'contact' }, L('담당자: ', 'Person in charge: '), h('b', null, c));
  return h('p', { class: 'contact' }, isAdmin() ? L('담당자 연락처가 아직 등록되지 않았습니다. 메인 서버의 설정 파일 /etc/srvmon/srvmon.conf 에서 [server] 아래에 contact = 이름과 전화번호 를 적으면 모두에게 보입니다.', 'No contact has been entered yet. Write contact = name and phone under [server] in /etc/srvmon/srvmon.conf on the main server to show it to everyone.')
    : L('담당자 연락처가 아직 등록되지 않았습니다. 서버 계정을 만들어 준 사람에게 물어보세요.', 'No contact has been entered yet. Ask the person who gave you your account.'));
}
const nodeLink = (n) => button(label(n), () => go(state.tab, n.name), 'link', { title: label(n) });
function searchBox(id, value, onset, ph, text) {
  return h('div', { class: 'field', key: id }, h('label', { for: id }, text || L('이름으로 찾기', 'Find by name')),
    h('input', { id, type: 'search', value, placeholder: ph || '', autocomplete: 'off', spellcheck: 'false', oninput: (e) => { onset(e.target.value); render(); } }));
}
function goPower(name) { state.selected = new Set([name]); state.pwFilter = ''; state.pwGroup = ''; go('power'); }

/* ---------- start, after all page files are loaded ---------- */
document.addEventListener('DOMContentLoaded', async () => {
  $('modal').addEventListener('cancel', (e) => { e.preventDefault(); modal.close(); });
  $('drawer').addEventListener('cancel', (e) => { e.preventDefault(); go(state.tab); });
  $('drawer').addEventListener('click', (e) => { if (e.target === $('drawer')) go(state.tab); });
  $('drawer').setAttribute('aria-labelledby', 'drawer-title');
  trapFocus($('modal')); trapFocus($('drawer'));
  track.load();
  try {
    state.me = await api('/api/me', undefined, { quiet: true });
    if (state.me.site) rememberSite(state.me.site);
  } catch (e) { if (e.status !== 401) state.loginMsg = errorText(e); }
  state.booted = true;
  if (state.me) readHash();
  render();
  if (state.me) poll(); else $('username').focus();
});
