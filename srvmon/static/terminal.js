'use strict';
/* A terminal on one server, in a tab of its own: /terminal.html#NAME. The server runs the ordinary ssh program; this page only
   carries keys and output. Everything the terminal prints is untrusted: it may look like anything, but it can never change the
   server name above it, reach the clipboard, open a link or become markup. */
const $ = (id) => document.getElementById(id);
const T = { me: null, node: null, name: '', login: '', phase: 'load', reason: null, error: null, ws: null, term: null, fit: null, ctrl: false, size: Number(prefs.get('term_size', 15)) || 15, pending: 0, tail: null, idle: null, lastKey: 0, told: 0, done: null, shown: '' };
const label = (n) => n.label || n.name;
const isMain = () => !!T.node && T.node.role === 'main';

/* xterm puts its colours and sizes into <style> elements and style attributes. The page's Content-Security-Policy refuses those,
   so both go through the CSS object model, which it allows. Nothing else on this page uses them. */
function strictStyles() {
  const create = document.createElement, setAttribute = Element.prototype.setAttribute;
  document.createElement = function (tag, options) {
    if (String(tag).toLowerCase() !== 'style') return create.call(document, tag, options);
    const el = create.call(document, 'template'), sheet = new CSSStyleSheet();
    let text = '';
    document.adoptedStyleSheets = document.adoptedStyleSheets.concat(sheet);
    Object.defineProperty(el, 'textContent', { get: () => text, set: (v) => { text = String(v); sheet.replaceSync(text); } });
    el.remove = function () { document.adoptedStyleSheets = document.adoptedStyleSheets.filter((x) => x !== sheet); Element.prototype.remove.call(el); };
    return el;
  };
  Element.prototype.setAttribute = function (name, value) { if (name === 'style') this.style.cssText = value; else setAttribute.call(this, name, value); };
}

async function call(path, body) {
  const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 20000), init = { signal: ctl.signal, credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
  if (body) { init.method = 'POST'; init.headers['Content-Type'] = 'application/json'; init.headers['X-CSRF-Token'] = T.me.csrf; init.body = JSON.stringify(body); }
  let res, data = null;
  try { res = await fetch(path, init); data = await res.json().catch(() => null); } catch (e) { throw { code: 'network' }; } finally { clearTimeout(timer); }
  if (!res.ok || !data) throw { code: (data && data.error) || 'unknown', status: res.status, message: data && data.message };
  return data;
}
function problem(e) {
  return { locked: L(`터미널을 여러 번 열었지만 한 번도 로그인되지 않아 잠시 잠겼습니다. ${(/(\d+) min/.exec(e.message || '') || [0, 10])[1]}분쯤 뒤에 다시 하세요. 그 전에 그 서버에서 쓰는 계정 이름과 비밀번호가 맞는지 확인하세요.`, `Locked for now: several terminals were opened and nobody got in. Try again in about ${(/(\d+) min/.exec(e.message || '') || [0, 10])[1]} minutes. Meanwhile check the account name and password for that server.`), terminal_off: L('이 서버 프로그램에서 터미널이 꺼져 있습니다.', 'The terminal is switched off in this program.'), no_longer: L('관리자 권한이 해제되어 이제 터미널을 열 수 없습니다. 서버 상태는 계속 볼 수 있습니다. 잘못된 것 같으면 이 서버를 관리하는 사람에게 물어보세요.', 'Your administrator rights were removed, so you can no longer open a terminal. You can still look at the servers. If this seems wrong, ask the person who manages them.'), forbidden: L('터미널은 관리자만 쓸 수 있습니다.', 'Only administrators may use the terminal.'),
    read_only: L('외부에서 접속 중이라 터미널을 쓸 수 없습니다. 내부 네트워크에서 접속하세요.', 'The terminal is not available from outside. Connect from the internal network.'), busy: L('열려 있는 터미널이 너무 많거나, 너무 자주 열었습니다. 안 쓰는 터미널 탭을 닫고 1분쯤 뒤에 다시 하세요.', 'Too many terminals are open, or they were opened too quickly. Close those you do not use and try again in about a minute.'),
    unauthorized: L('로그인이 끝났습니다. 서버 현황 화면에서 다시 로그인한 뒤 이 탭을 새로 고치세요.', 'You are signed out. Sign in again on the Servers page, then reload this tab.'), unknown_node: L('이런 이름의 서버가 없습니다.', 'There is no server with this name.'), bad_request: L('계정 이름이 올바르지 않습니다. 영문 소문자, 숫자, - _ . 로 된 이름을 쓰세요.', 'The account name is not valid. Use lower-case letters, digits, - _ .'),
    network: L('서버 프로그램에 연결할 수 없습니다. 네트워크를 확인하세요.', 'The server program cannot be reached. Check the network.'), csrf: L('화면이 오래됐습니다. 이 탭을 새로 고치세요.', 'This page is out of date. Reload this tab.') }[e.code] || L('터미널을 열지 못했습니다.', 'The terminal could not be opened.') + (e.message ? ' (' + e.message + ')' : '');
}
const REASONS = {
  exit: () => L('접속이 끝났습니다. 직접 나왔거나(exit), 비밀번호가 여러 번 틀렸거나, 서버가 접속을 받지 않은 것입니다. 마지막에 나온 글을 보세요.', 'The connection has ended: you left (exit), the password was wrong several times, or the server did not accept it. See the last lines.'),
  idle: () => L(`${T.idle ? T.idle + '분' : '한참'} 동안 쓰지 않아 안전을 위해 끊었습니다. 자리를 비운 사이 다른 사람이 쓰는 것을 막기 위한 것입니다.`, `Closed for safety after ${T.idle ? T.idle + ' minutes' : 'a while'} without use, so that nobody else can use it while you are away.`),
  max_time: () => L('한 번에 열어 둘 수 있는 시간이 다 되어 끊었습니다.', 'Closed because the longest time for one connection is over.'), signed_out: () => L('로그아웃했거나 로그인 시간이 끝나 끊었습니다. 서버 현황 화면에서 다시 로그인하세요.', 'Closed because you signed out or your session ended. Sign in again on the Servers page.'),
  off: () => L('터미널 기능이 꺼졌거나, 관리자 권한이 없어졌거나, 이 서버의 주소 설정이 바뀌었거나, 감시 프로그램이 멈춰서 끊었습니다.', 'Closed because the terminal was switched off, your administrator rights were removed, the address of this server was changed, or the monitoring program stopped.'), error: () => L('서버 쪽 오류로 끊겼습니다.', 'Closed because of an error on the server.'),
  lost: () => L('연결이 끊겼습니다. 네트워크를 확인하세요. 실행하던 일은 멈췄을 수 있습니다.', 'The connection was lost. Check the network. What was running may have stopped.'),
};

/* ---------- what is around the terminal ---------- */
const working = () => T.phase === 'connecting' || T.phase === 'connected';
function draw() {
  const name = T.node ? label(T.node) : T.name, role = isMain() ? L('메인 서버', 'Main server') : '';
  document.title = (name || L('터미널', 'Terminal')) + (role ? ' (' + role + ')' : '') + ' — ' + L('터미널', 'Terminal');       // never from the terminal's own output
  $('head').className = !T.node ? 'plain' : isMain() ? 'main' : '';
  const word = { connecting: L('연결하는 중…', 'Connecting…'), connected: L('연결됨', 'Connected'), ended: L('끝남', 'Ended') }[T.phase];
  patch($('head'), h('h1', { key: 'name' }, name || L('터미널', 'Terminal')), role && h('span', { class: 'role', key: 'role' }, role), T.login && T.phase !== 'form' && h('span', { class: 'who-at', key: 'who' }, L(`계정 ${T.login}`, `account ${T.login}`)),
    word && h('span', { class: 'state', role: 'status', key: 'state' }, h('span', { class: 'dot ' + ({ connecting: 'wait', connected: 'on' }[T.phase] || ''), 'aria-hidden': 'true' }), word));
  const open = working() || T.phase === 'ended';
  patch($('bar'), open && tools(), T.phase === 'ended' && h('div', { class: 'notice ' + (['exit', 'idle', 'max_time'].includes(T.reason) ? 'info' : 'bad'), role: 'alert', key: 'ended' }, h('span', { class: 'grow' }, (REASONS[T.reason] || REASONS.lost)()), button(L('다시 연결', 'Connect again'), connect, 'primary'), button(L('다른 계정으로', 'Another account'), () => { T.phase = 'form'; T.error = null; T.login = T.me.user; draw(); })),
    T.phase === 'connected' && T.warnIdle && h('div', { class: 'notice warn', role: 'alert', key: 'idle' }, L('오래 쓰지 않아 1분쯤 뒤에 끊깁니다. 계속 쓰려면 화면을 누르거나 아무 키나 누르세요.', 'Not used for a long time: closes in about a minute. Click here or press any key to keep it.')));
  $('form').hidden = open; $('box').hidden = !open; $('box').classList.toggle('over', T.phase === 'ended');
  const touch = matchMedia('(pointer: coarse)').matches || innerWidth <= 700;
  $('keys').hidden = !(working() && touch);
  if (!$('keys').hidden) patch($('keys'), keys());
  if (!open) patch($('form'), T.phase === 'load' ? empty(t('loading')) : T.phase === 'stop' ? stopPage() : form());
  if (T.shown !== T.phase + T.reason) { T.shown = T.phase + T.reason; if (T.phase === 'form') { const el = $('login'); if (el) el.focus(); } }
}
function stopPage() {
  return h('div', { class: 'card', key: 'stop' }, h('p', null, problem(T.error)), h('p', { class: 'actions' }, h('a', { href: './#home' }, L('서버 현황으로 가기', 'Go to the Servers page'))));
}
function form() {
  const n = T.node;
  return h('form', { class: 'card', key: 'form', onsubmit: (e) => { e.preventDefault(); T.login = $('login').value.trim(); connect(); } },
    h('h2', null, L(`${label(n)} 서버의 터미널 열기`, `Open a terminal on ${label(n)}`)),
    isMain() && h('div', { class: 'warn-main' }, h('p', null, h('b', null, L('메인 서버입니다.', 'This is the main server.'))), h('p', null, L('여기서 끄거나 잘못 건드리면 이 감시 화면과 메인 서버의 모든 서비스가 멈출 수 있습니다.', 'Switching it off or breaking something here can stop these pages and every service on the main server.'))),
    n.state !== 'up' && notice('warn', L('이 서버는 지금 정상으로 응답하지 않습니다. 연결되지 않을 수 있습니다.', 'This server does not answer normally right now, so the connection may fail.')),
    T.error && notice('bad', problem(T.error)),
    h('label', { for: 'login' }, L('이 서버에서 쓰는 계정', 'Your account on this server')),
    h('input', { id: 'login', key: 'login', name: 'server-account', value: T.login, autocomplete: 'off', autocapitalize: 'none', autocorrect: 'off', spellcheck: 'false', required: true, maxlength: 64, 'aria-describedby': 'login-hint', oninput: (e) => { T.login = e.target.value; draw(); } }),
    h('p', { id: 'login-hint', key: 'login-hint', class: 'hint', role: 'status' }, T.login.trim() && T.login.trim() !== T.me.user && [h('b', null, L('비밀번호가 아니라 계정 이름을 적는 칸입니다. ', 'This field is for the account name, not the password. ')), L(`지금 로그인한 계정(${T.me.user})과 다른 이름이 적혀 있습니다. 이 서버에서 다른 계정을 쓴다면 그대로 연결하세요.`, `It differs from the account you are signed in with (${T.me.user}). If you use another account on this server, just connect.`)]),
    h('ul', { class: 'bullets' }, h('li', null, L('다음 화면에서 비밀번호를 묻습니다. ', 'Next you are asked for a password: '), h('b', null, L(`${label(n)} 서버에 있는 그 계정의 비밀번호`, `that of this account on ${label(n)}`)), L('입니다. 이 화면에 로그인할 때 쓴 것과 다를 수 있습니다.', '. It may differ from the one for these pages.')),
      h('li', null, L('비밀번호는 입력해도 글자가 보이지 않습니다. 정상입니다. 다 쓰고 Enter를 누르세요.', 'Nothing appears while you type the password. That is normal. Type it and press Enter.')),
      h('li', null, L(`${T.idle ? T.idle + '분' : '한참'} 동안 쓰지 않으면 안전을 위해 저절로 끊깁니다. 이 탭을 닫아도 끊깁니다. 오래 걸리는 일은 tmux나 작업 관리 프로그램으로 실행하세요.`, `It closes by itself after ${T.idle ? T.idle + ' minutes' : 'a while'} without use, and when you close this tab. Run long work in tmux or through the job scheduler.`)),
      h('li', null, L('누가 언제 터미널을 열고 닫았는지는 활동 기록에 남습니다. 입력한 내용은 남지 않습니다.', 'Who opened and closed a terminal, and when, is recorded. What you type is not.'))),
    h('p', { class: 'actions' }, h('button', { type: 'submit', class: 'primary big-button' }, L('연결하기', 'Connect'))));
}
function tools() {
  return h('div', { class: 'tools', role: 'toolbar', key: 'tools', 'aria-label': L('터미널 도구', 'Terminal tools') },
    button(L('복사', 'Copy'), (e) => copySelection(e.currentTarget), null, { tip: 'Ctrl+Shift+C' }), button(L('붙여넣기', 'Paste'), (e) => pasteFromClipboard(e.currentTarget), null, { tip: 'Ctrl+Shift+V' }),
    button('A−', () => resize(-1), null, { 'aria-label': L('글자 작게', 'Smaller text') }), button('A+', () => resize(1), null, { 'aria-label': L('글자 크게', 'Larger text') }),
    document.fullscreenEnabled && button(document.fullscreenElement ? L('전체 화면 끝내기', 'Leave full screen') : L('전체 화면', 'Full screen'), () => { (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen()).catch(() => {}); }),
    working() && button(L('연결 끊기', 'Disconnect'), () => { finish('exit'); }, 'danger-line'));
}
/* Keys a phone keyboard lacks. They must not take the focus away, or the phone's keyboard closes. */
function keys() {
  const arrow = (c) => () => send((T.term.modes.applicationCursorKeysMode ? '\x1bO' : '\x1b[') + c), key = (text, f, more) => h('button', Object.assign({ type: 'button', key: 'k-' + text, onclick: f }, more || {}), text);
  return [key('Ctrl', () => { T.ctrl = !T.ctrl; draw(); }, { 'aria-pressed': String(T.ctrl) }), key('Esc', () => send('\x1b')), key('Tab', () => send('\t')), key('^C', () => send('\x03'), { 'aria-label': L('실행 중인 명령 멈추기 (Ctrl+C)', 'Stop the running command (Ctrl+C)') }), key('|', () => send('|')), key('/', () => send('/')),
    key('←', arrow('D'), { 'aria-label': L('왼쪽', 'Left') }), key('↑', arrow('A'), { 'aria-label': L('위', 'Up') }), key('↓', arrow('B'), { 'aria-label': L('아래', 'Down') }), key('→', arrow('C'), { 'aria-label': L('오른쪽', 'Right') }), key('-', () => send('-')), key('~', () => send('~'))];
}

/* ---------- copy and paste ---------- */
function copySelection(from) {
  const text = T.term.getSelection();
  if (text) copyText(text, from && from.isConnected ? from : T.term.textarea); else if (from && from.isConnected) { from.dataset.tip = L('먼저 글자를 마우스로 끌어 고르세요', 'Select some text first'); tipFor = null; showTip(from); }
  if (!from) T.term.focus();
}
async function pasteFromClipboard(from) {
  let text = null;
  try { text = await navigator.clipboard.readText(); } catch (e) { /* not allowed here */ }
  if (text === null) { from.dataset.tip = L('브라우저가 막았습니다. 터미널을 누른 뒤 Ctrl+Shift+V 를 쓰세요', 'Blocked by the browser. Click the terminal and use Ctrl+Shift+V'); tipFor = null; showTip(from); return; }
  paste(text);
}
/* Characters that cannot be seen, that look like an ordinary space, or that change the direction of the text. */
const ODD = /[\p{Default_Ignorable_Code_Point}\p{Cf}\p{Co}\p{Cs}\p{Zl}\p{Zp}\u00a0\u1680\u2000-\u200a\u202f\u205f\u2800\u3000]/gu;
const codeName = (c) => '<U+' + c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + '>';
function spelledOut(text) {
  const out = []; let at = 0;
  for (const m of text.matchAll(ODD)) { out.push(text.slice(at, m.index), h('span', { class: 'odd' }, codeName(m[0]))); at = m.index + m[0].length; }
  return out.concat(text.slice(at));
}
/* Control characters are dropped: pasted text could otherwise end the "this was pasted" marking early and run by itself.
   Everything else is pasted as it is, but nothing unusual without a look at it. */
const SHOWN = 20000;
function paste(raw) {
  const all = raw.replace(/\r\n?/g, '\n'), text = all.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, ''), dropped = all.length - text.length;
  if (!text || T.phase !== 'connected') return;
  const go = () => { T.term.paste(text); T.term.focus(); }, odd = (text.match(ODD) || []).length, many = /\n/.test(text);
  if (!many && !odd && !dropped) { go(); return; }
  const lines = text.replace(/\n$/, '').split('\n').length;
  modal.open(h('form', { onsubmit: (e) => { e.preventDefault(); modal.close(); go(); } }, h('h2', null, L(`${label(T.node)} 서버에 ${lines}줄을 붙여 넣을까요?`, `Paste ${lines} ${lines === 1 ? 'line' : 'lines'} into ${label(T.node)}?`)),
    odd > 0 && notice('bad', h('b', null, L(`눈에 보이지 않거나, 빈칸처럼 보이거나, 글자 순서를 바꾸는 문자가 ${odd}개 들어 있습니다. `, `It contains ${odd} invisible, space-like or direction-changing ${odd === 1 ? 'character' : 'characters'}. `)), L('보이는 것과 다른 명령이 실행될 수 있습니다. 아래에 <U+202E>처럼 표시했습니다. 어디서 온 글인지 확실하지 않으면 취소하세요.', 'The command may not be what it looks like. They are marked below like <U+202E>. Cancel if you are not sure where the text comes from.')),
    many && h('p', null, L('줄바꿈이 들어 있어, 붙여 넣는 즉시 명령으로 실행될 수 있습니다. 내용을 확인하세요.', 'It contains line breaks, so it may run as commands at once. Check it first.')),
    dropped > 0 && h('p', null, L(`터미널을 조작할 수 있는 제어 문자 ${dropped}개는 빼고 붙여 넣습니다.`, `${dropped} control ${dropped === 1 ? 'character' : 'characters'} that could steer the terminal will be left out.`)),
    h('div', { class: 'paste', tabindex: '0', role: 'region', 'aria-label': L('붙여 넣을 내용', 'Text to paste') }, spelledOut(text.slice(0, SHOWN))),
    text.length > SHOWN && h('p', null, h('b', null, L(`너무 길어 앞부분 ${SHOWN}자만 보입니다. 전체는 ${text.length}자입니다.`, `Too long: only the first ${SHOWN} of ${text.length} characters are shown.`))),
    h('div', { class: 'buttons' }, button(t('cancel'), () => { modal.close(); T.term.focus(); }, null, { 'data-first': true }), h('button', { type: 'submit', class: 'primary' }, L('붙여넣기', 'Paste')))));
}

/* ---------- the terminal itself ---------- */
const THEMES = { light: { background: '#ffffff', foreground: '#18202b', cursor: '#18202b', cursorAccent: '#ffffff', selectionBackground: '#b6d5f8' }, dark: { background: '#10151c', foreground: '#e8ecf2', cursor: '#e8ecf2', cursorAccent: '#10151c', selectionBackground: '#2b5688' } };
const darkNow = () => (document.documentElement.dataset.theme ? document.documentElement.dataset.theme === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches);
function colours() { const dark = darkNow(); $('box').classList.toggle('dark', dark); if (T.term) T.term.options.theme = THEMES[dark ? 'dark' : 'light']; }
function resize(by) { T.size = Math.max(10, Math.min(32, T.size + by)); prefs.set('term_size', T.size); T.term.options.fontSize = T.size; T.fit.fit(); T.term.focus(); }
function makeTerminal() {
  const term = T.term = new Terminal({ fontSize: T.size, fontFamily: 'ui-monospace, "SFMono-Regular", Consolas, "D2Coding", "Noto Sans Mono CJK KR", "DejaVu Sans Mono", monospace', cursorBlink: true, scrollback: 5000, minimumContrastRatio: 4.5, linkHandler: { activate() {} }, windowOptions: {} });
  T.fit = new FitAddon.FitAddon(); term.loadAddon(T.fit);
  // Title, icon name, links and clipboard: the program in the terminal gets none of them.
  for (const code of [0, 1, 2, 8, 52]) term.parser.registerOscHandler(code, () => true);
  T.done = guardParser(term.parser, () => [term.cols, term.rows], beforeCursor);
  term.open($('screen')); colours();
  term.textarea.setAttribute('aria-label', L(`${label(T.node)} 서버의 터미널`, `Terminal on ${label(T.node)}`));
  term.attachCustomKeyEventHandler((e) => {
    if (e.ctrlKey && e.shiftKey && !e.altKey && e.code === 'KeyC') { e.preventDefault(); if (e.type === 'keydown') copySelection(); return false; }
    return !(e.ctrlKey && e.shiftKey && !e.altKey && e.code === 'KeyV');       // the browser's own paste follows, see below
  });
  $('box').addEventListener('paste', (e) => { e.preventDefault(); e.stopImmediatePropagation(); paste((e.clipboardData && e.clipboardData.getData('text/plain')) || ''); }, true);
  term.onData((data) => {
    if (T.ctrl) { T.ctrl = false; draw(); if (/^[a-z@[\\\]^_ ]$/i.test(data)) data = String.fromCharCode(data.toUpperCase().charCodeAt(0) & 31); }
    send(data);
  });
  term.onBinary((data) => sendBytes(Uint8Array.from(data, (c) => c.charCodeAt(0))));
  term.onResize(() => sendSize());
  let timer = null;
  new ResizeObserver(() => { clearTimeout(timer); timer = setTimeout(() => { if (!$('box').hidden) T.fit.fit(); }, 60); }).observe($('box'));
}
/* "Repeat the last character" copies all text of that cell, and a cell can hold any number of accents. A wide character fills two cells. */
function beforeCursor() {
  const b = T.term.buffer.active, line = b.getLine(b.baseY + b.cursorY);
  return Math.max(0, ...[1, 2].map((k) => { const c = line && line.getCell(b.cursorX - k); return c ? c.getChars().length : 0; }));
}
/* Somebody is there. Only what a person does counts: the terminal also answers questions of the program in it, through the same
   way as typing, and a program could keep an abandoned terminal open with that. The server counts these messages only. */
function active() {
  const now = Date.now();
  T.lastKey = now;
  if (T.warnIdle) { T.warnIdle = false; draw(); }
  if (T.ws && T.ws.readyState === 1 && now - T.told >= 5000) { T.told = now; T.ws.send('{"type":"active"}'); }
}
for (const kind of ['keydown', 'paste', 'compositionend', 'pointerdown', 'wheel']) document.addEventListener(kind, (e) => { if (e.isTrusted) active(); }, { capture: true, passive: true });
const CHUNK = 32768;
function sendBytes(bytes) {
  if (!T.ws || T.ws.readyState !== 1 || T.phase === 'ended') return;
  for (let i = 0; i < bytes.length; i += CHUNK) T.ws.send(bytes.subarray(i, i + CHUNK));
}
const send = (text) => sendBytes(new TextEncoder().encode(text));
function sendSize() { if (T.ws && T.ws.readyState === 1) T.ws.send(JSON.stringify({ type: 'resize', cols: Math.min(500, T.term.cols), rows: Math.min(300, T.term.rows) })); }
/* The screen must keep up with what arrives. A flood (a huge file printed by mistake) is cut, not collected in memory. */
function show(bytes) {
  if (T.tail) { T.tail = joinTail(T.tail, bytes); return; }
  if (T.pending > 2e7) { T.tail = bytes.slice(-TAIL); return; }
  T.pending += bytes.length;
  T.term.write(bytes, () => {
    T.pending -= bytes.length; T.done();
    if (!T.tail || T.pending > 2e6) return;
    const rest = T.tail, cut = rest.indexOf(10) + 1;              // the newest lines are kept: the prompt is among them
    T.tail = null;
    T.term.write('\x18\x1b[0m\r\n' + L('[출력이 너무 많아 일부를 건너뛰었습니다]', '[too much output, part of it was skipped]') + '\r\n');
    show(rest.subarray(cut));
  });
}
const TAIL = 65536;
function joinTail(a, b) { const all = new Uint8Array(a.length + b.length); all.set(a); all.set(b, a.length); return all.slice(-TAIL); }

/* ---------- connection ---------- */
async function connect() {
  if (working()) return;
  if (!T.login) { $('login').focus(); return; }
  T.phase = 'connecting'; T.error = null; T.reason = null; T.warnIdle = false;
  draw();
  if (!T.term) makeTerminal();
  else T.term.write('\x18' + (T.term.buffer.active.type === 'alternate' ? '\x1b[?1049l' : '') + '\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?2004l\x1b[!p\x1b[0m\r\n\r\n');            // a fresh start below the old text
  T.fit.fit(); T.term.focus();
  let ticket;
  try { ticket = (await call('/api/terminal', { node: T.name, login: T.login })).ticket; } catch (e) {
    T.error = e; T.phase = ['unauthorized', 'forbidden', 'terminal_off', 'read_only'].includes(e.code) ? 'stop' : 'form';
    if (e.code === 'forbidden') { try { T.me = await call('/api/me'); if (!T.me.admin) T.error = { code: 'no_longer' }; } catch (x) { /* the first answer is enough */ } }
    draw(); return;
  }
  if (T.phase !== 'connecting') return;
  const ws = T.ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/api/terminal/ws');
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => { ws.send(ticket); sendSize(); T.lastKey = Date.now(); T.told = 0; };
  ws.onmessage = (e) => {
    if (ws !== T.ws) return;
    if (typeof e.data === 'string') { let m = {}; try { m = JSON.parse(e.data); } catch (x) { /* ignore */ } if (m.type === 'end') finish(m.reason); return; }
    if (T.phase === 'connecting') { T.phase = 'connected'; draw(); T.fit.fit(); }
    show(new Uint8Array(e.data));
  };
  ws.onclose = () => { if (ws === T.ws) finish('lost'); };
}
function finish(reason) {
  const ws = T.ws;
  T.ws = null; T.phase = 'ended'; T.reason = REASONS[reason] ? reason : 'error'; T.ctrl = false; T.warnIdle = false;
  if (ws) ws.close();
  if (modal.el().open) modal.close(true);
  if (T.term) T.term.options.cursorBlink = false;
  $('live').textContent = REASONS[T.reason]();
  draw();
}
setInterval(() => { if (T.phase === 'connected' && T.idle && !T.warnIdle && Date.now() - T.lastKey > (T.idle - 1) * 60000 && T.idle > 1) { T.warnIdle = true; draw(); } }, 5000);

/* ---------- start ---------- */
addEventListener('beforeunload', (e) => { if (working()) { e.preventDefault(); e.returnValue = ''; } });
addEventListener('hashchange', () => { if (decodeName() !== T.name) { if (working()) history.replaceState(null, '', '#' + encodeURIComponent(T.name)); else location.reload(); } });       // an open terminal keeps its server
function decodeName() { try { return decodeURIComponent(location.hash.slice(1)); } catch (e) { return ''; } }
if (window.visualViewport) visualViewport.addEventListener('resize', () => { document.body.style.height = visualViewport.scale === 1 && visualViewport.height < innerHeight - 60 ? visualViewport.height + 'px' : ''; });       // phone keyboard
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', colours);
document.addEventListener('fullscreenchange', () => draw());
$('keys').addEventListener('pointerdown', (e) => e.preventDefault());
document.addEventListener('DOMContentLoaded', async () => {
  strictStyles();
  $('modal').addEventListener('cancel', (e) => { e.preventDefault(); modal.close(); if (T.term) T.term.focus(); });
  trapFocus($('modal'));
  T.name = decodeName(); draw();
  try {
    T.me = await call('/api/me');
    if (!T.me.admin) throw { code: 'forbidden' };
    if (!T.me.terminal) throw { code: T.me.read_only || T.me.external ? 'read_only' : 'terminal_off' };
    T.node = (await call('/api/nodes')).nodes.find((n) => n.name === T.name);
    if (!T.node) throw { code: 'unknown_node' };
    T.login = T.me.user;
    try { T.idle = ((await call('/api/settings')).terminal || {}).idle_minutes || null; } catch (e) { /* only for the wording */ }
    T.phase = 'form';
  } catch (e) { T.error = e; T.phase = 'stop'; }
  draw();
});
