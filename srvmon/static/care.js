'use strict';
/* Looking after the servers: what happened before, who is on it, maintenance, watched services, settings.
   Every part hides itself when the server is older and does not know it. */

/* ---------- who may act: administrators, except in view-only sessions from outside ---------- */
const readOnly = () => !!(state.me && state.me.read_only);
const canAct = () => isAdmin() && !readOnly();
const outsideReason = () => L('외부에서 접속 중이라 보기만 할 수 있습니다. 내부 네트워크에서 접속하면 할 수 있습니다', 'you are connected from outside, where you can only look; connect from the internal network to do this');
function outsideNotice() {
  if (!state.me.external) return null;
  return h('div', { class: 'outside', key: 'outside', role: 'note' }, h('b', null, readOnly() ? L('외부에서 접속 중 — 보기만 할 수 있습니다', 'Connected from outside — view only') : L('외부에서 접속 중입니다', 'Connected from outside')),
    readOnly() && isAdmin() && h('span', null, L('전원 조작 같은 일은 내부 네트워크에서 접속했을 때만 할 수 있습니다.', 'Power control and similar actions work only from the internal network.')));
}

/* ---------- events: when a problem began, who is on it, what is over ---------- */
const EVENTS_URL = '/api/events?state=all&days=30';
function events() {
  const old = resources.events, gone = old && old.error && [403, 404].includes(old.error.status);
  const r = resource('events', EVENTS_URL, gone ? 600 : 15);
  return r.data ? list(r.data.events) : null;
}
/* The server names what an event is about: down, mem, temp, gpu_temp:0, disk:/home, disk_forecast:/home, raid:md0, smart:sda. */
const KEYS = { raid: 'raid:', rebuild: 'raid:', hot: 'temp', gpuhot: 'gpu_temp:', mem: 'mem', full: 'disk:', high: 'disk:', fills: 'disk_forecast:', smart: 'smart:', smartwarn: 'smart:' };
function eventsOf(p) {
  const all = events();
  if (!all) return [];
  if (p.event) return all.filter((e) => e.id === p.event.id);
  const open = all.filter((e) => !e.ended);
  if (p.check) return open.filter((e) => e.kind === 'check' && e.target === p.check.name && ((e.key === 'down') === (p.kind === 'svc') || p.check.cert_days < 0));
  const k = KEYS[p.kind], is = (name, key) => (e) => e.kind !== 'check' && e.target === name && e.key === key;
  if (p.shared) return open.filter((e) => p.row.parts.some(([n, f]) => is(n.name, k + f.mount)(e)));
  if (p.level === 'gone' || p.kind === 'setup') return open.filter(is(p.n.name, 'down'));
  if (p.key) return open.filter(is(p.n.name, p.key));
  return open.filter(k ? is(p.n.name, /:$/.test(k) ? k + p.a : k) : (e) => e.target === p.n.name && e.text === p.a);
}
/* Still open, but the disk it is about is missing from the data. */
const lostEvents = (n) => (events() || []).filter((e) => !e.ended && e.kind !== 'check' && e.target === n.name && e.key !== 'cpu' && (e.closable || / \(no longer reported\)$/.test(e.text)));
const plainEvent = (text) => text.replace(/ \(no longer reported\)$/, '');
/* A seriously faulty disk ends this way only when an administrator closes it. */
const closedByHand = (e) => e.outcome === 'lost' && e.level === 'crit' && /^(smart|raid):/.test(e.subject) && !!e.ack;
const ackWords = (a) => [L(`${a.user} 님이 확인했습니다 (${clock(a.time, 'mdhm')})`, `${a.user} is on it (since ${clock(a.time, 'mdhm')})`), a.note && ': ' + a.note];
/* Under a problem: since when, and who looks after it. */
function eventLines(p) {
  const es = eventsOf(p);
  if (!es.length) return null;
  const from = Math.min(...es.map((e) => e.started)), ack = es.map((e) => e.ack).filter(Boolean).sort((a, b) => b.time - a.time)[0];
  return [h('p', { class: 'muted' }, L(`${since(from)} 전에 시작됨 (${clock(from, 'mdhm')})`, `Started ${since(from)} ago (${clock(from, 'mdhm')})`)),
    ack ? h('p', { class: 'ack' }, h('span', { 'aria-hidden': 'true' }, '✓ '), ackWords(ack)) : null];
}
function ackButton(p) {
  const es = eventsOf(p).filter((e) => !e.ack);
  return canAct() && es.length > 0 && button(L('확인했음', 'I am on it'), () => ackDialog(p, es));
}
function closeButton(p) {
  return canAct() && !state.me.external && p.event && p.event.closable && button(L('처리 완료로 닫기', 'Close as done'), () => closeDialog(p));
}
function closeDialog(p) {
  const note = h('input', { id: 'close-note', maxlength: 500, autocomplete: 'off', 'data-first': true, placeholder: L('예: 교체함', 'e.g. replaced') });
  askDialog(L('처리 완료로 닫을까요?', 'Close this as done?'), [
    h('p', null, h('b', null, label(p.n) + ' — ' + srv(plainEvent(p.event.text)))),
    h('p', null, L('고쳤거나, 교체했거나, 일부러 뺐을 때만 닫으세요. 닫으면 목록과 알림에서 사라집니다. 이 프로그램은 실제로 고쳐졌는지 확인하지 못합니다.', 'Close it only if it was repaired, replaced or removed on purpose. It disappears from the list and from notifications. This program cannot check whether it was really repaired.')),
    h('label', { for: 'close-note' }, L('무엇을 했나요? (꼭 적어 주세요)', 'What was done? (required)')), note],
  L('닫기', 'Close it'), async () => {
    if (!note.value.trim()) { note.focus(); throw new ApiError('note_required', 400); }
    await api('/api/events/' + encodeURIComponent(p.event.id) + '/close', { note: note.value.trim() });
  });
}
/* A small form in the dialog: sends once, shows the answer, and keeps what was typed when it fails. */
function askDialog(title, body, yesText, send) {
  const msg = h('div', { role: 'alert' }), yes = h('button', { type: 'submit', class: 'primary' }, yesText);
  modal.open(h('form', { onsubmit: async (e) => {
    e.preventDefault();
    if (modal.busy) return;
    modal.busy = true; yes.disabled = true;
    try { await send(); modal.busy = false; modal.close(); reload('events'); poll(); } catch (err) {
      if (!state.me) return;
      modal.busy = false; yes.disabled = false;
      msg.replaceChildren(notice('bad', errorText(err)));
    }
  } }, h('h2', null, title), ...body, msg, h('div', { class: 'buttons' }, button(t('cancel'), () => modal.close()), yes)));
}
function ackDialog(p, es) {
  const note = h('input', { id: 'ack-note', maxlength: 200, autocomplete: 'off', 'data-first': true, placeholder: L('예: 디스크 주문함, 화요일 교체', 'e.g. disk ordered, replacement on Tuesday') });
  askDialog(L('이 문제를 확인했다고 표시할까요?', 'Mark that you are on it?'), [
    h('p', null, h('b', null, (p.shared ? p.row.f.mount : label(p.n)) + ' — ' + p.short(p))),
    h('p', null, L('다른 사람에게 내 이름과 메모가 보이고, 같은 문제로 반복해서 알리지 않습니다. 더 나빠지거나 해결되면 다시 알립니다. 문제는 해결될 때까지 목록에 남습니다.', 'Others see your name and note, and no more reminders are sent about it. You are told again if it gets worse or is solved. It stays on the list until it is solved.')),
    h('label', { for: 'ack-note' }, L('메모 (없어도 됩니다)', 'Note (optional)')), note],
  L('확인했음으로 표시', 'Mark as seen'), async () => {
    for (const e of es) {
      try { await api('/api/events/' + encodeURIComponent(e.id) + '/ack', { note: note.value.trim() }); } catch (err) { if (es.length === 1 || err.code !== 'unknown_event') throw err; }    // one of many servers may have recovered meanwhile
    }
  });
}

/* ---------- somebody may know a password: right password, wrong one-time codes again and again ----------
   The server writes this to the activity record, which only administrators may read. "Dealt with" is remembered in this browser. */
const alarmKey = (a) => a.user + '@' + a.time;
/* For the owner of the account, from /api/me (inside sessions only). Asked again now and then, for pages that stay open. */
function ownWarning() {
  const at = (resource('me', '/api/me', 300).data || state.me).password_warning;
  return known(at) && !prefs.get('alarms_done', '').split(' ').includes('me@' + at) ? at : null;
}
function ownAlarm() {
  const at = ownWarning();
  if (!at) return null;
  return h('section', { class: 'stop', key: 'alarm-me', role: 'alert' }, h('b', null, L('⚠ 다른 사람이 내 비밀번호를 알고 있는 것 같습니다', '⚠ Somebody else seems to know your password')),
    h('p', null, L(`${clock(at, 'mdhm')}에 누군가 내 계정(${state.me.user})으로 비밀번호는 맞게, 인증 앱의 6자리 숫자는 여러 번 틀리게 입력했습니다. 숫자가 틀려 그 시도로는 들어오지 못했습니다.`, `On ${clock(at, 'mdhm')}, somebody entered the right password for your account (${state.me.user}) with wrong 6-digit codes, several times. Those attempts did not get in.`)),
    h('ol', { class: 'bullets' }, h('li', null, L('내가 한 일이 아니면 지금 비밀번호를 바꾸세요. 메인 서버의 터미널에서:', 'If it was not you, change your password now. In a terminal on the main server:'), codeBox('passwd')), h('li', null, L('같은 비밀번호를 쓰는 다른 서버와 웹사이트에서도 바꾸세요.', 'Change it on every other server and website where you use the same password.')), h('li', null, L('내가 숫자를 잘못 입력한 것이었다면 담당자에게 그렇다고 알려 주세요.', 'If it was you mistyping the codes, tell the person in charge so.'))), contactLine(),
    h('p', { class: 'actions' }, button(L('확인을 마쳤습니다', 'Dealt with'), () => { prefs.set('alarms_done', prefs.get('alarms_done', '').split(' ').filter(Boolean).slice(-50).concat('me@' + at).join(' ')); render(); }), h('span', { class: 'muted small' }, L('이 브라우저에서만 안내가 사라집니다.', 'Hides this in this browser only.'))));
}
function passwordAlarms() {
  return [ownAlarm(), othersAlarms()];
}
function othersAlarms() {
  if (!isAdmin()) return null;
  const r = resource('audit', '/api/audit', 30), done = prefs.get('alarms_done', '').split(' '), seen = new Set();
  const when = (e) => (typeof e.time === 'number' ? e.time : Date.parse(e.time) / 1000);
  const rows = list(r.data && r.data.entries).filter((e) => e.action === 'password alarm').map((e) => ({ user: e.user, ip: e.ip, outside: e.target === 'from outside', time: when(e) }))
    .filter((a) => !(a.user === state.me.user && known(state.me.password_warning)) && serverNow() - a.time < 14 * 86400 && !done.includes(alarmKey(a)) && !seen.has(a.user) && seen.add(a.user));
  return rows.map((a) => h('section', { class: 'stop', key: 'alarm-' + alarmKey(a), role: 'alert' },
    h('b', null, '⚠ ' + (a.user === state.me.user ? L('다른 사람이 내 비밀번호를 알고 있을 수 있습니다', 'Somebody else may know your password') : L(`다른 사람이 ${a.user} 계정의 비밀번호를 알고 있을 수 있습니다`, `Somebody else may know the password of ${a.user}`))),
    h('p', null, L(`${clock(a.time, 'mdhm')}에 ${a.outside ? '외부' : '내부'} 주소 ${a.ip}에서 비밀번호는 맞게, 인증 앱의 6자리 숫자는 여러 번 틀리게 입력했습니다. 숫자가 틀려 그 시도로는 들어오지 못했습니다. 본인이 잘못 입력했을 수도 있습니다.`, `On ${clock(a.time, 'mdhm')}, the right password was entered from ${a.outside ? 'the outside' : 'the inside'} address ${a.ip} with wrong 6-digit codes, several times. Those attempts did not get in. It may also have been the owner mistyping.`)),
    h('ol', { class: 'bullets' }, h('li', null, a.user === state.me.user ? L('내가 한 일이 아니면 지금 비밀번호를 바꾸세요. 서버 터미널에서:', 'If it was not you, change your password now. In a terminal on the server:') : L('본인에게 전화 등으로 직접 물어보세요. 본인이 아니면 지금 비밀번호를 바꾸게 하세요. 서버 터미널에서:', 'Ask the owner directly, for example by phone. If it was not them, have the password changed now. In a terminal on the server:'), codeBox('passwd')),
      h('li', null, L('같은 비밀번호를 쓰는 다른 서버와 웹사이트에서도 바꾸세요.', 'Change it on every other server and website where the same password is used.'))),
    h('p', { class: 'actions' }, button(L('확인을 마쳤습니다', 'Dealt with'), () => { prefs.set('alarms_done', done.filter(Boolean).slice(-50).concat(alarmKey(a)).join(' ')); render(); }), h('span', { class: 'muted small' }, L('이 브라우저에서만 안내가 사라집니다. 활동 기록에는 남습니다.', 'Hides this in this browser only. It stays in the activity record.')))));
}

/* ---------- maintenance ---------- */
const knowsMaintenance = () => nodes().some((n) => 'maintenance' in n);
const maintEffect = () => L('점검 중에는 이 서버의 문제를 알림으로 보내지 않고, 화면에 "점검 중"으로 표시합니다. 서버를 끄거나 켜지는 않습니다.', 'During maintenance no notifications are sent about the server, and the pages show "Maintenance". It does not switch anything off or on.');
function maintButtons(ns) {
  if (!canAct() || !knowsMaintenance() || !ns.length) return null;
  const on = ns.filter((n) => n.maintenance);
  return on.length === ns.length ? button(L('점검 끝내기', 'End maintenance'), () => endMaintenance(on)) : button(L('점검 중으로 표시', 'Mark as under maintenance'), () => maintDialog(ns));
}
function maintDialog(ns) {
  const d = new Date(serverNow() * 1000), midnight = Math.max(1, Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1) - d) / 60000)), many = ns.length > 1;
  let minutes = 60;
  const option = (v, name, desc) => h('label', { class: 'choice' }, h('input', { type: 'radio', name: 'minutes', checked: v === 60, onchange: () => { minutes = v; } }), h('span', null, h('b', null, name), desc && h('small', null, desc)));
  const at = (m) => clock(serverNow() + m * 60, 'hm'), reason = h('input', { id: 'maint-reason', maxlength: 200, autocomplete: 'off', placeholder: L('예: 디스크 교체', 'e.g. replacing a disk') });
  askDialog(L(`${names(ns)} — 점검 중으로 표시`, `${names(ns)} — mark as under maintenance`), [
    h('p', null, maintEffect()),
    h('fieldset', null, h('legend', null, L('언제까지', 'Until when')), option(60, L('1시간', '1 hour'), L(`${at(60)}까지`, `until ${at(60)}`)), option(240, L('4시간', '4 hours'), L(`${at(240)}까지`, `until ${at(240)}`)), option(midnight, L('오늘', 'Today'), L('자정까지', 'until midnight')),
      option(43200, L('내가 끝낼 때까지', 'Until I end it'), L('잊어버려도 30일 뒤에는 저절로 끝납니다', 'ends by itself after 30 days if forgotten'))),
    h('label', { for: 'maint-reason' }, L('이유 (다른 사람에게 보입니다)', 'Reason (others can see it)')), reason],
  many ? L(`${ns.length}대를 점검 중으로 표시`, `Mark ${ns.length} servers`) : L('점검 중으로 표시', 'Mark as under maintenance'), () => api('/api/maintenance', { targets: ns.map((n) => n.name), minutes, reason: reason.value.trim() }));
}
function endMaintenance(ns) {
  askDialog(L(`${names(ns)} — 점검을 끝낼까요?`, `${names(ns)} — end maintenance?`), [h('p', null, L('지금부터 문제가 있으면 다시 알립니다.', 'From now on, problems are notified again.'))], L('점검 끝내기', 'End maintenance'), () => api('/api/maintenance', { targets: ns.map((n) => n.name), minutes: 0, reason: '' }));
}
const maintWords = (m) => [L(`${untilWords(m)} 점검합니다.`, `Maintenance ${untilWords(m)}.`), m.reason && ' ' + L('이유: ', 'Reason: ') + m.reason + '.', m.user && ' ' + L(`표시한 사람: ${m.user}`, `Marked by ${m.user}`)];
function maintCard(n) {
  const s = statusOf(n);
  return h('article', { class: 'problem maint', key: 'm-' + n.name }, h('h3', null, h('span', { 'aria-hidden': 'true' }, '⚙ '), label(n), ' — ', L('점검 중', 'under maintenance')), h('p', null, maintWords(n.maintenance)),
    s.problems.length > 0 && h('p', null, L('그동안 보이는 문제: ', 'Problems meanwhile: '), s.problems.map((p) => p.short(p)).join(', ')),
    h('p', { class: 'actions' }, !single() && button(L('이 서버 보기', 'Open this server'), () => go('problems', n.name)), maintButtons([n])));
}

/* ---------- past problems ---------- */
/* A busy CPU is work, not a problem, so it is left out as everywhere. One storage shared by 20 servers gives 20 events; people saw one problem. */
function pastEvents() {
  const out = [];
  for (const e of (events() || []).filter((x) => x.ended && x.key !== 'cpu').sort((a, b) => b.ended - a.ended)) {
    const s = e.key, same = /^disk/.test(s) && out.find((x) => x.subject === s && Math.abs(x.started - e.started) < 120 && Math.abs(x.ended - e.ended) < 120);
    if (same) { same.targets.push(e.target); same.ack = same.ack || e.ack; if (e.outcome === 'lost') same.outcome = 'lost'; } else out.push({ key: e.id, kind: e.kind, subject: s, level: e.level, text: e.text, started: e.started, ended: e.ended, ack: e.ack, outcome: e.outcome, targets: [e.target] });
  }
  return out;
}
function targetWords(e) {
  if (e.kind === 'check') { const c = checksList().find((x) => x.name === e.targets[0]); return c ? c.label || c.name : e.targets[0]; }
  return e.targets.length > 3 ? L(`서버 ${e.targets.length}대`, `${e.targets.length} servers`) : e.targets.map(nameOf).join(', ');
}
function pastCard() {
  if (!events()) return null;
  const all = pastEvents(), limit = state.pastAll ? 200 : 8, ends = all.some((e) => e.outcome), lost = all.some((e) => e.outcome === 'lost' && !closedByHand(e));
  return card('past', L('지난 문제 (최근 30일)', 'Past problems (last 30 days)'), !all.length ? empty(L('최근 30일 동안 끝난 문제가 없습니다.', 'No problem has ended in the last 30 days.')) : table('past', [
    { id: 'what', label: L('무슨 일', 'What'), cls: 'title', val: (e) => e.text, cell: (e) => [h('b', null, targetWords(e)), ' — ', srv(plainEvent(e.text))] }, ends && { id: 'outcome', label: L('어떻게 끝났나', 'How it ended'), cell: (e) => (closedByHand(e) ? badge('mute', L('관리자가 닫음', 'Closed by hand')) : e.outcome === 'lost' ? badge('warn', L('! 더 이상 확인되지 않음', '! No longer seen')) : e.outcome === 'solved' ? badge('ok', L('✓ 해결됨', '✓ Solved')) : DASH) }, { id: 'started', label: L('시작', 'Started'), num: true, cell: (e) => clock(e.started, 'mdhm') },
    { id: 'long', label: L('얼마나', 'Lasted'), num: true, val: (e) => e.ended - e.started, cell: (e) => duration(Math.max(60, e.ended - e.started)) },
    { id: 'who', label: L('확인한 사람', 'Handled by'), val: (e) => e.ack && e.ack.user, cell: (e) => (e.ack ? h('span', null, e.ack.user, e.ack.note && h('span', { class: 'muted' }, ' · ' + e.ack.note)) : h('span', { class: 'muted' }, L('표시 없음', 'nobody marked'))) }].filter(Boolean),
  all, { key: (e) => e.key, limit, label: L('지난 문제', 'Past problems') }),
  lost && h('p', { class: 'small' }, h('b', null, L('"더 이상 확인되지 않음"은 해결됐다는 뜻이 아닙니다. ', '"No longer seen" does not mean solved. ')), L('값이 들어오지 않아 알 수 없게 된 것입니다. 디스크라면 완전히 고장 났을 수 있으니, 서버에서 그 디스크나 저장 공간이 아직 보이는지 확인하세요.', 'Its values stopped coming, so nobody can tell. A disk may have failed completely: check whether the server still sees that disk or storage.')),
  all.length > 8 && h('p', { class: 'actions' }, button(state.pastAll ? L('8건만 보기', 'Show only 8') : L(`${all.length}건 모두 보기`, `Show all ${all.length}`), () => { state.pastAll = !state.pastAll; render(); })));
}

/* ---------- watched services ---------- */
function checksList() {
  const old = resources.checks, gone = old && old.error && [403, 404].includes(old.error.status), r = resource('checks', '/api/checks', gone ? 600 : 15);
  return list(r.data && r.data.checks);
}
const knowsChecks = () => !!(resources.checks && resources.checks.data);
const upWords = (p) => (!known(p) ? DASH : (p >= 99.9 ? L('거의 늘 정상', 'nearly always up') : p >= 99 ? L('드물게 끊김', 'rarely down') : p >= 95 ? L('가끔 끊김', 'sometimes down') : L('자주 끊김', 'often down')) + ' (' + (p === 100 ? '100' : Math.min(99.99, p).toFixed(p >= 99 ? 2 : 1)) + '%)');
function checksCard() {
  const cs = checksList();
  if (!cs.length) return null;
  const down = cs.filter((c) => c.state === 'down'), wait = cs.filter((c) => c.state !== 'down' && c.state !== 'up'), what = { http: L('웹 페이지', 'web page'), tcp: L('접속 통로(포트)', 'port'), ping: L('응답 확인(ping)', 'ping') };
  return card('checks', L('서비스 점검', 'Services'), h('p', { class: 'say' }, down.length ? L(`${cs.length}개 중 ${down.length}개가 응답하지 않습니다: ${down.map((c) => c.label || c.name).join(', ')}`, `${down.length} of ${cs.length} ${down.length === 1 ? 'does' : 'do'} not answer: ${down.map((c) => c.label || c.name).join(', ')}`) : wait.length ? L(`${cs.length}개 중 ${wait.length}개는 아직 확인하는 중입니다.`, `${wait.length} of ${cs.length} still being checked.`) : L(`${cs.length}개 모두 잘 응답합니다.`, `All ${cs.length} answer.`)),
    table('checks', [{ id: 'label', label: L('서비스', 'Service'), cls: 'title', val: (c) => c.label || c.name, cell: (c) => [h('b', null, c.label || c.name), h('span', { class: 'muted small' }, ' ' + (what[c.kind] || c.kind))] },
      { id: 'state', label: t('state'), val: (c) => ['down', 'unknown', 'up'].indexOf(c.state), cell: (c) => badge({ up: 'ok', down: 'bad' }[c.state] || 'mute', { up: L('✓ 응답함', '✓ Answers'), down: L('✕ 응답 없음', '✕ No answer') }[c.state] || (c.error ? L('확인하지 못함', 'Cannot check') : L('… 확인하는 중', '… Checking'))) },
      { id: 'since', label: L('이 상태가 된 지', 'For'), num: true, cell: (c) => (known(c.since) ? since(c.since) : DASH) },
      { id: 'ms', label: L('응답 시간', 'Answer time'), num: true, cell: (c) => (known(c.ms) && c.state === 'up' ? (c.ms < 1000 ? L('1초 안 ', 'under 1 s ') + '(' + Math.max(1, Math.round(c.ms)) + ' ms)' : L(`${(c.ms / 1000).toFixed(1)}초`, `${(c.ms / 1000).toFixed(1)} s`)) : DASH) },
      { id: 'cert_days', label: L('보안 인증서', 'Certificate'), tip: L('https 주소가 진짜임을 보여 주는 증명서입니다. 기한이 지나면 접속할 때 경고가 나옵니다.', 'Proves that an https address is genuine. When it runs out, visitors see a warning.'), num: true, cell: (c) => (!known(c.cert_days) ? DASH : c.cert_days < 0 ? L('기한 지남', 'expired') : L(`${Math.floor(c.cert_days)}일 남음`, `${Math.floor(c.cert_days)} days left`)) },
      { id: 'up_pct_30d', label: L('최근 30일', 'Last 30 days'), tip: L('확인한 횟수 중 응답한 비율입니다. 등록한 지 30일이 안 됐으면 그동안의 값입니다.', 'Share of the checks that were answered. If it was added less than 30 days ago, since then.'), num: true, cell: (c) => upWords(c.up_pct_30d) }], cs, { key: (c) => c.name, sort: { col: 'state', dir: 1 }, label: L('서비스 점검', 'Services') }),
    h('p', { class: 'muted small' }, L('메인 서버에서 접속해 본 결과입니다. 다른 곳에서는 다를 수 있습니다.', 'As seen from the main server. It may differ from elsewhere.')));
}
const CONF = '/etc/srvmon/srvmon.conf', CTL = 'sudo /usr/local/bin/srvmonctl ', RELOAD = CTL + 'reload';
const codeBox = (text) => h('div', { class: 'code' }, h('code', { tabindex: '0' }, text), copyButton(text, L('복사', 'Copy')));
const confSteps = (lines, more) => [h('ol', { class: 'bullets' }, h('li', null, L('메인 서버에서 ', 'On the main server, open '), h('span', { class: 'mono' }, CONF), L(' 파일을 관리자 권한으로 열어 이렇게 적습니다:', ' with administrator rights and write:'), codeBox(lines), h('p', { class: 'muted small' }, L('[ ] 로 된 제목이 파일에 이미 있으면 새로 쓰지 말고 그 아래에 적으세요. 앞에 # 이 붙은 줄은 설명입니다.', 'If the heading in [ ] is already in the file, write below it instead of adding it again. Lines starting with # are only comments.')), more && h('p', null, more)), h('li', null, L('저장한 뒤 이 명령을 실행하면 바로 적용됩니다. 로그인은 풀리지 않습니다:', 'Save it and run this command. Nobody is signed out:'), codeBox(RELOAD)))];
function checksEmpty() {
  if (!isAdmin() || !knowsChecks() || checksList().length) return null;
  return card('checks-none', L('서비스 점검 (아직 없음)', 'Services (none yet)'), h('p', null, L('서버가 켜져 있어도 그 위의 홈페이지나 프로그램은 멈춰 있을 수 있습니다. 주소를 등록하면 1분마다 접속해 보고, 멈추면 여기와 첫 화면에 보여 줍니다. 보안 인증서가 끝나기 전에도 알려 줍니다.', 'A server can be up while the website or program on it is not. Register an address and it is tried every minute; if it stops, it is shown here and on the first page. You are also told before a security certificate runs out.')),
    fold('checks-how', L('등록하는 방법', 'How to add one'), h('p', null, L('메인 서버의 터미널에서 이 명령을 실행하고 묻는 대로 답하세요. 등록하면 1~2분 안에 첫 화면에 나타납니다:', 'Run this command in a terminal on the main server and answer its questions. The service appears on the first page within a minute or two:')), codeBox(CTL + 'add-check')));
}

/* ---------- settings: shows what is set and how to change it; the file on the main server stays the only place to change it ---------- */
const CHANNEL = { mail: () => L('전자우편', 'E-mail'), smtp: () => L('전자우편', 'E-mail'), email: () => L('전자우편', 'E-mail'), webhook: () => L('메신저(Slack, Teams, Discord 등)', 'Messenger (Slack, Teams, Discord …)'), telegram: () => L('텔레그램', 'Telegram') };
const channelName = (c) => (CHANNEL[c] ? CHANNEL[c]() : c);
function settingsTab() {
  const r = resource('settings', '/api/settings', 20), d = r.data, intro = h('div', { class: 'intro', key: 'intro' }, h('h1', null, L('설정 보기', 'Settings')), h('p', { class: 'muted' }, L('지금 어떻게 설정되어 있는지 보여 줍니다. 바꾸는 일은 이 화면이 아니라 메인 서버의 설정 파일에서 합니다. 항목마다 방법이 적혀 있습니다.', 'Shows the present settings. They are changed in the settings file on the main server, not here; each part says how.')));
  if (!d) return [intro, r.error ? (r.error.status === 404 ? notice('info', L('서버 프로그램이 예전 버전이라 이 화면을 쓸 수 없습니다.', 'The server program is an older version and does not have this page.')) : notice('bad', errorText(r.error))) : empty(t('loading'))];
  return [intro, r.error && notice('bad', errorText(r.error)), notifySetting(d), outsideSetting(d), otpSetting(d), terminalSetting(d), metricsSetting(d), versionSetting(d)];
}
const how = (key, ...body) => fold('how-' + key, L('바꾸는 방법', 'How to change it'), ...body);
function notifySetting(d) {
  const n = d.notify || {}, all = list(n.channels), on = all.filter((c) => c.configured !== false), last = on.map((c) => c.last).filter(Boolean);
  const bad = on.filter((c) => c.last && c.last.ok === false);
  return card('set-notify', L('문제 알림', 'Problem notifications'),
    h('p', { class: 'say' }, !on.length ? L('꺼져 있습니다. 문제가 생겨도 아무에게도 알리지 않습니다. 이 화면을 열어 봐야 알 수 있습니다.', 'Off. Nobody is told when something goes wrong; you have to open these pages to find out.') : bad.length ? L(`켜져 있지만, 최근 전송이 실패했습니다: ${bad.map((c) => channelName(c.channel)).join(', ')}`, `On, but the last delivery failed: ${bad.map((c) => channelName(c.channel)).join(', ')}`) : last.length ? L('켜져 있고, 최근 전송이 성공했습니다.', 'On, and the last delivery worked.') : L('켜져 있지만, 아직 보낸 적이 없습니다. 시험 알림으로 확인하세요.', 'On, but nothing has been sent yet. Send a test to make sure.')),
    on.length > 0 && h('ul', { class: 'plain-list' }, on.map((c) => h('li', null, h('span', null, h('b', null, channelName(c.channel)), c.kind && c.kind !== c.channel && h('span', { class: 'muted' }, ' ' + c.kind), c.waiting > 0 && h('span', { class: 'muted' }, L(` · 보내지 못하고 기다리는 알림 ${c.waiting}건`, ` · ${c.waiting} waiting to be delivered`))), h('span', null, !c.last ? badge('mute', L('보낸 적 없음', 'never sent')) : [badge(c.last.ok ? 'ok' : 'bad', c.last.ok ? L('전송됨', 'delivered') : L('전송 실패', 'failed')), ' ', h('span', { class: 'muted' }, clock(c.last.time, 'mdhm')), !c.last.ok && c.last.message && ' ' + srv(c.last.message)])))),
    list(n.mail_to).length > 0 && h('p', null, L('받는 사람: ', 'Sent to: '), n.mail_to.join(', ')),
    on.length > 0 && h('p', null, n.min_level === 'warn' ? L('주의와 문제를 모두 알립니다.', 'Warnings and serious problems are both notified.') : L('심각한 문제만 알립니다(연결 끊김, 디스크 고장, 저장 공간 거의 없음 등).', 'Only serious problems are notified (connection lost, failing disk, storage nearly full and the like).'), ' ', n.repeat_hours > 0 ? L(`해결되지 않으면 ${n.repeat_hours}시간마다 다시 알립니다. 누군가 "확인했음"을 누르면 멈춥니다.`, `Repeated every ${n.repeat_hours} hours until it is solved or somebody marks "I am on it".`) : n.repeat_hours === 0 ? L('같은 문제를 되풀이해 알리지는 않습니다.', 'The same problem is not repeated.') : ''),
    on.length > 0 && h('p', { class: 'actions' }, button(state.testing ? L('보내는 중…', 'Sending…') : L('시험 알림 보내기', 'Send a test notification'), testNotify, 'primary', { disabled: state.testing || readOnly() }), readOnly() && h('span', { class: 'muted small' }, '🔒 ' + outsideReason() + '.')),
    state.tested && h('div', { role: 'status', key: 'tested' }, state.tested.error ? notice('bad', state.tested.error) : h('ul', { class: 'results' }, state.tested.results.map((x) => h('li', null, badge(x.ok ? 'ok' : 'bad', x.ok ? L('보냈음', 'Sent') : L('실패', 'Failed')), ' ', h('b', null, channelName(x.channel)), ' ', x.ok ? L('받는 쪽에 도착했는지 확인하세요.', 'Check that it has arrived.') : srv(x.message))))),
    how('notify', h('p', null, L('쓰고 싶은 방법 하나를 고르세요. 전자우편:', 'Choose what suits you. E-mail:')), ...confSteps('[notify]\nsmtp_host = smtp.example.org\nsmtp_user = monitor@example.org\nsmtp_password = ********\nmail_from = monitor@example.org\nmail_to = admin@example.org', L('메신저(Slack 등)라면 위 대신 webhook_kind = slack 과 webhook_url = (메신저에서 받은 주소) 를 적습니다. Teams, Discord, 텔레그램도 됩니다.', 'For a messenger such as Slack, write webhook_kind = slack and webhook_url = (the address it gives you) instead. Teams, Discord and Telegram work too.')), h('p', null, L('그다음 위의 [시험 알림 보내기]로 확인하세요.', 'Then check it with "Send a test notification" above.'))));
}
async function testNotify() {
  state.testing = true; state.tested = null; render();
  try { const r = await api('/api/notify/test', {}, { timeout: 90000 }); state.tested = { results: list(r.results || r.channels) }; } catch (e) { state.tested = { error: errorText(e) }; }
  state.testing = false;
  if (state.me) { render(); reload('settings'); }
}
function outsideSetting(d) {
  const p = d.proxy || {}, on = !!p.on, hosts = list(p.public_host), otp = d.totp;
  return card('set-outside', L('외부에서 접속하기', 'Access from outside'), h('p', { class: 'say' }, !on ? L('꺼져 있습니다. 내부 네트워크에서만 열 수 있습니다.', 'Off. These pages open only from the internal network.') : p.read_only === false ? L('켜져 있고, 외부에서도 전원 조작을 할 수 있습니다.', 'On, and power control works from outside too.') : L('켜져 있고, 외부에서는 보기만 할 수 있습니다.', 'On; from outside you can only look.')),
    hosts.length > 0 && h('p', null, L('외부 주소: ', 'Outside address: '), h('span', { class: 'mono' }, hosts.map((x) => 'https://' + x).join(', '))),
    on && otp === 'off' && notice('bad', L('위험: 외부에서 비밀번호만으로 로그인할 수 있습니다. 아래의 2단계 로그인을 켜세요.', 'Danger: a password alone is enough to sign in from outside. Switch on two-step sign-in below.')),
    how('outside', h('p', null, L('이 프로그램을 인터넷에 직접 열지 마세요. 앞에 문지기 프로그램(리버스 프록시, 예: nginx나 Cloudflare Tunnel)을 두고, 2단계 로그인을 함께 켜야 합니다. 먼저 2단계 로그인을 준비하세요.', 'Never open this program to the internet directly. Put a gatekeeper in front of it (a reverse proxy such as nginx or Cloudflare Tunnel) and use two-step sign-in. Prepare two-step sign-in first.')), ...confSteps('[proxy]\ntrusted = 127.0.0.1\npublic_host = monitor.example.org\nread_only = yes', L('trusted 는 문지기 프로그램이 도는 컴퓨터의 주소, public_host 는 외부에서 쓸 이름입니다.', 'trusted is the address of the computer the gatekeeper runs on; public_host is the name used from outside.')), h('p', { class: 'muted small' }, L('문지기 프로그램까지 포함한 전체 순서는 함께 설치된 설명서(REMOTE_ACCESS.ko.md)에 있습니다.', 'The manual (REMOTE_ACCESS.ko.md) has all steps, including the gatekeeper.'))));
}
function otpSetting(d) {
  const words = { off: L('꺼져 있습니다. 비밀번호만으로 로그인합니다.', 'Off. A password is enough to sign in.'), external: L('외부에서 로그인할 때만 휴대전화 앱의 숫자 6자리를 더 묻습니다.', 'From outside, the 6-digit code of a phone app is asked for as well.'), always: L('로그인할 때마다 휴대전화 앱의 숫자 6자리를 더 묻습니다.', 'The 6-digit code of a phone app is asked for at every sign-in.') };
  return card('set-otp', L('2단계 로그인', 'Two-step sign-in'), h('p', { class: 'say' }, words[d.totp] || L('알 수 없습니다.', 'Not known.')),
    how('otp', h('ol', { class: 'bullets' }, h('li', null, L('메인 서버에서 사람마다 한 번씩 등록합니다. 나온 글자를 그 사람의 휴대전화 앱(Google Authenticator 등)에 넣습니다:', 'On the main server, set it up once for each person and enter what it shows into an authenticator app on that person\'s phone:'), codeBox(CTL + 'totp add ' + state.me.user)), h('li', null, L('설정 파일에서 켭니다. 등록하지 않은 사람은 외부에서 로그인할 수 없게 됩니다:', 'Switch it on in the settings file. People without it can no longer sign in from outside:'), codeBox('[auth]\ntotp = external'), h('p', null, L('매번 물으려면 always 라고 적습니다. 저장한 뒤 이 명령을 실행하세요. 모두 한 번 로그아웃됩니다:', 'Write always to ask every time. Save it and run this; everybody is signed out once:')), codeBox(CTL + 'restart')))));
}
/* A terminal in the browser, in a new tab. Only where the server says that this session may open one. */
const canTerminal = () => isAdmin() && !!state.me.terminal;
const terminalLink = (n) => canTerminal() && h('a', { class: 'button', href: 'terminal.html#' + encodeURIComponent(n.name), target: '_blank', rel: 'noopener' }, L('터미널 열기 ↗', 'Open a terminal ↗'));
const terminalHint = (ns) => canTerminal() && ns.some((n) => n.state !== 'up') && h('p', { class: 'muted small' }, L('응답이 없는 서버에는 터미널이 연결되지 않을 수 있습니다. 그래도 값만 늦게 오는 것이라면 열릴 수 있으니, 강제로 끄기 전에 한번 해 보세요.', 'A terminal may not connect to a server that does not answer. It can still work if only its values are late, so try it before forcing the power off.'));
function terminalSetting(d) {
  if (!('terminal' in state.me)) return null;
  const x = d.terminal || {}, on = known(x.enabled) ? x.enabled : state.me.terminal;
  return card('set-terminal', L('브라우저 터미널', 'Terminal in the browser'), h('p', { class: 'say' }, on ? L('켜져 있습니다. 관리자는 서버마다 [터미널 열기]로 명령을 입력할 수 있습니다.', 'On. Administrators can type commands on each server with "Open a terminal".') : L('꺼져 있습니다. 켜면 관리자가 이 화면에서 바로 서버에 접속해 명령을 입력할 수 있습니다.', 'Off. When it is on, administrators can connect to a server from here and type commands.')),
    on && !state.me.terminal && h('p', null, L('지금 이 접속에서는 쓸 수 없습니다(외부 접속).', 'Not available in this session (connected from outside).')),
    on && known(x.idle_minutes) && h('p', null, L(`${x.idle_minutes}분 동안 쓰지 않거나, 연 지 ${x.max_hours}시간이 지나면 저절로 끊깁니다.`, `Closes after ${x.idle_minutes} minutes without use, or ${x.max_hours} hours after it was opened.`)),
    h('p', { class: 'muted small' }, L('새 권한이 생기는 것은 아닙니다. 접속할 서버의 본인 계정과 비밀번호를 그때마다 입력합니다. 언제 열고 닫았는지만 활동 기록에 남고, 입력한 내용은 남지 않습니다.', 'It gives nobody new rights: each time you enter your own account and password of that server. Only opening and closing is recorded, never what you type.')),
    how('terminal', h('p', null, on ? L('끄려면 메인 서버의 터미널에서 이 명령을 실행하세요:', 'To switch it off, run this in a terminal on the main server:') : L('켜려면 메인 서버의 터미널에서 이 명령을 실행하세요:', 'To switch it on, run this in a terminal on the main server:')), codeBox(CTL + 'terminal ' + (on ? 'off' : 'on')), h('p', { class: 'muted small' }, L('외부 접속에서는 켜도 쓸 수 없습니다. 꼭 필요하면 설정 파일의 [terminal] 설명을 보세요.', 'Even then it does not work from outside. If you must have that, see the notes under [terminal] in the settings file.'))));
}
function metricsSetting(d) {
  const on = d.metrics;
  return card('set-metrics', L('다른 감시 프로그램과 연결 (Prometheus)', 'Connection to other monitoring (Prometheus)'), h('p', { class: 'say' }, on ? L('켜져 있습니다.', 'On.') : L('꺼져 있습니다. Prometheus나 Grafana를 쓰지 않으면 그대로 두세요.', 'Off. Leave it so unless you use Prometheus or Grafana.')),
    how('metrics', ...confSteps('[metrics]\ntoken = ' + L('(24자 이상의 무작위 글자)', '(at least 24 random characters)'), L('openssl rand -hex 24 명령이 알맞은 글자를 만들어 줍니다.', 'The command openssl rand -hex 24 makes a suitable one.'))));
}
function versionSetting(d) {
  return card('set-version', L('버전과 그 밖의 설정', 'Version and other settings'), facts([[L('이 프로그램', 'This program'), d.version || state.me.version], ['Python', d.python],
    known(d.session_minutes) && [L('로그인이 유지되는 시간', 'Sign-in lasts'), duration(d.session_minutes * 60)], known(d.allow_main_power) && [L('메인 서버를 화면에서 끄기', 'Switching the main server off from here'), d.allow_main_power ? L('허용됨', 'allowed') : L('막아 둠 (권장)', 'blocked (recommended)')]]),
    known(d.allow_main_power) && !d.allow_main_power && h('p', { class: 'muted small' }, L('메인 서버의 종료·재시작도 화면에서 하려면: ', 'To shut down or restart the main server from here too: '), h('span', { class: 'mono' }, CTL + 'main-power on')),
    how('version', h('p', null, L('새 버전으로 올리기 (설정과 기록은 그대로 남습니다):', 'Update to a new version (settings and records are kept):')), codeBox(CTL + 'update --pull'), h('p', null, L('설치와 설정에 이상이 없는지 점검하기:', 'Check that the installation and settings are sound:')), codeBox(CTL + 'doctor')));
}
