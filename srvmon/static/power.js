'use strict';
/* Power. The worst thing this page could do is switch off the wrong server, so it offers only what fits the
   server's present state, shows who is affected before asking, and claims nothing until the server proves it. */

const can = (n, a) => !!(n.power && n.power[a]);
/* null = allowed; otherwise {text, tech}: why this action is locked for this server now. */
function lockReason(n, a) {
  if (track.waiting(n.name) && !state.override.has(n.name)) return { text: L('방금 보낸 명령의 결과를 기다리는 중입니다', 'waiting for the result of the last command'), waiting: true };
  if (readOnly()) return { text: outsideReason() };
  const p = powerOf(n);
  if (p === 'on' && a === 'on') return { text: L('이미 켜져 있습니다', 'it is already on') };
  if (p === 'off' && a !== 'on') return { text: L('이미 꺼져 있습니다', 'it is already off') };
  if (can(n, a)) return null;
  if (isMain(n)) return a === 'shutdown' || a === 'reboot' ? { text: L('메인 서버를 끄면 이 화면도 꺼지므로 막아 두었습니다', 'blocked, because this page goes down with the main server'), tech: L('허용하려면 메인 서버의 터미널에서 실행하세요: ', 'To allow it, run this in a terminal on the main server: ') + CTL + 'main-power on' }
    : { text: L('메인 서버는 이 화면이 돌아가는 서버라 여기서 할 수 없습니다', 'not possible here, because this page runs on the main server') };
  if (a === 'shutdown' || a === 'reboot') return { text: L('원격 종료가 허용되지 않은 서버입니다. 담당자에게 설정을 요청하세요', 'remote shutdown is not allowed for this server; ask the person in charge to set it up') };
  return { text: a === 'on' ? L('원격으로 켤 준비가 안 되어 있습니다. 서버 앞에서 전원 버튼을 쓰거나 담당자에게 설정을 요청하세요', 'not prepared for switching on remotely; use the power button on the server or ask for it to be set up')
    : L('강제로 끄는 장치가 연결되어 있지 않습니다. 서버 앞에서 전원 버튼을 쓰거나 담당자에게 설정을 요청하세요', 'no device for forcing it off is connected; use the power button on the server or ask for it to be set up'),
  tech: a === 'on' ? L('원격 전원 장치(IPMI)나 Wake-on-LAN용 MAC 주소가 설정되지 않았습니다.', 'No remote power controller (IPMI) and no MAC address for Wake-on-LAN is configured.') : L('원격 전원 장치(IPMI)가 설정되지 않았거나, 메인 서버에 ipmitool 프로그램이 없습니다.', 'No remote power controller (IPMI) is configured, or the ipmitool program is missing on the main server.') };
}
const EXPLAIN = {
  on: () => L('꺼진 서버를 켭니다. 켜지는 데 보통 몇 분 걸립니다.', 'Starts a server that is off. This usually takes a few minutes.'),
  shutdown: () => L('프로그램을 정리하고 끕니다. 실행 중인 일은 모두 끝납니다.', 'Closes everything and switches off. All running work ends.'),
  reboot: () => L('껐다가 다시 켭니다. 실행 중인 일은 모두 끝납니다.', 'Switches off and on again. All running work ends.'),
  off: () => L('전원 플러그를 뽑는 것과 같습니다. 저장하지 않은 자료가 사라지고 파일이 망가질 수 있습니다.', 'Like pulling the plug. Unsaved data is lost and files may be damaged.'),
  reset: () => L('본체의 리셋 버튼을 누르는 것과 같습니다. 저장하지 않은 자료가 사라지고 파일이 망가질 수 있습니다.', 'Like pressing the reset button. Unsaved data is lost and files may be damaged.'),
};

function powerTab() {
  if (!state.snap) return waiting();
  for (const name of [...state.selected]) if (!nodes().some((n) => n.name === name)) state.selected.delete(name);
  if (single()) state.selected = new Set([nodes()[0].name]);
  const groups = [...new Set(nodes().map((n) => n.group).filter(Boolean))], match = matcher(state.pwFilter);
  const rows = nodes().filter((n) => match(n) && (!state.pwGroup || n.group === state.pwGroup)).sort((a, b) => (powerOf(a) === 'on') - (powerOf(b) === 'on') || byName(a, b));
  const sel = nodes().filter((n) => state.selected.has(n.name)), hidden = sel.filter((n) => !rows.includes(n));
  const watched = nodes().filter((n) => track.get(n.name));
  return [
    h('div', { class: 'intro', key: 'intro' }, h('h1', null, L('서버 켜기·끄기', 'Switch servers on and off')), h('p', { class: 'muted' }, single() ? L('할 일을 누르면, 실행하기 전에 한 번 더 확인합니다.', 'Choose what to do. You will be asked to confirm before anything happens.') : L('1. 서버를 고르고  2. 할 일을 누르세요. 실행하기 전에 한 번 더 확인합니다.', '1. Choose servers.  2. Choose what to do. You will be asked to confirm before anything happens.'))),
    watched.length > 0 && h('section', { class: 'card', key: 'watch' }, h('h2', null, L('보낸 명령의 진행 상황', 'Progress of the commands sent')), h('ul', { class: 'watch' }, watched.map(watchRow))),
    state.pwError && notice('bad', state.pwError),
    h('div', { class: single() ? null : 'power', key: 'power' },
      !single() && h('section', { class: 'card', key: 'choose' }, h('h2', null, L('1. 서버 고르기', '1. Choose servers')),
        nodes().length > 4 && h('div', { class: 'bar' }, searchBox('pw-find', state.pwFilter, (v) => { state.pwFilter = v; }, L('예: n03 또는 1-4,7', 'e.g. n03 or 1-4,7')),
          groups.length > 1 && h('div', { class: 'field' }, h('label', { for: 'pw-group' }, t('group')), h('select', { id: 'pw-group', value: state.pwGroup, onchange: (e) => { state.pwGroup = e.target.value; render(); } }, h('option', { value: '' }, t('all')), groups.map((g) => h('option', { value: g }, g)))),
          button(L('보이는 서버 모두 고르기', 'Choose all shown'), () => { rows.forEach((n) => state.selected.add(n.name)); render(); })),
        rows.length ? h('ul', { class: 'pw-list' }, rows.map(powerRow)) : empty(L('조건에 맞는 서버가 없습니다.', 'No server matches.'))),
      actionPanel(sel, hidden)),
    h('section', { class: 'card', key: 'contact' }, contactLine()),
    !single() && sel.length > 0 && h('div', { class: 'jump', key: 'jump' }, h('b', null, L(`${sel.length}대 고름`, `${sel.length} chosen`)), button(L('할 일 고르기 ↓', 'What to do ↓'), () => $('actions').scrollIntoView({ block: 'start' }), 'primary'))];
}
function watchRow(n) {
  const w = trackWords(n);
  return h('li', { key: 'w-' + n.name, class: w.kind }, h('b', null, label(n)), h('span', null, w.text),
    track.waiting(n.name) ? h('label', { class: 'check small' }, h('input', { type: 'checkbox', checked: state.override.has(n.name), onchange: (e) => { if (e.target.checked) state.override.add(n.name); else state.override.delete(n.name); render(); } }), L('기다리지 않고 다른 명령 보내기', 'Do not wait; let me send another command'))
      : button(L('확인했습니다', 'Got it'), () => { track.clear(n.name); render(); }, 'small-button'));
}
function powerRow(n) {
  const s = statusOf(n), on = state.selected.has(n.name), using = [list(n.users).length ? L(`접속 ${new Set(n.users).size}명`, `${new Set(n.users).size} logged in`) : null, n.jobs ? L(`작업 ${n.jobs}개`, `${n.jobs} ${n.jobs === 1 ? 'job' : 'jobs'}`) : null].filter(Boolean).join(', ');
  return h('li', { key: 'pw-' + n.name }, h('label', { class: 'pw-row' + (on ? ' picked' : '') }, h('input', { type: 'checkbox', checked: on, onchange: (e) => { if (e.target.checked) state.selected.add(n.name); else state.selected.delete(n.name); render(); } }),
    h('span', { class: 'pw-name' }, h('b', null, label(n)), isMain(n) && h('span', { class: 'muted small' }, ' ' + t('main'))),
    h('span', { class: 'pw-power ' + powerOf(n) }, powerWord(n)), h('span', { class: 'pw-state' }, s.id === 'ok' ? h('span', { class: 'muted' }, using || (n.state === 'up' ? L('쓰는 사람 없음', 'nobody on it') : '')) : [statusBadge(s), ' ', h('span', { class: 'small' }, reasonLine(s))])));
}
function actionPanel(sel, hidden) {
  const unknown = sel.filter((n) => powerOf(n) === 'unknown');
  const row = (a) => {
    const locks = sel.map((n) => [n, lockReason(n, a)]), ok = locks.filter((x) => !x[1]).length, by = new Map();
    for (const [n, w] of locks) if (w) { const e = by.get(w.text) || by.set(w.text, { w, ns: [] }).get(w.text); e.ns.push(n); }
    const forced = FORCED.includes(a);
    return h('div', { class: 'act', key: 'act-' + a }, button((forced ? '⚠ ' : '') + t('a_' + a), () => powerDialog(a, sel), forced ? 'danger-line big-button' : 'big-button', { disabled: !ok }),
      h('div', null, h('p', null, EXPLAIN[a]()), ok > 0 && ok < sel.length && h('p', { class: 'small' }, h('b', null, L(`고른 ${sel.length}대 중 ${ok}대에 할 수 있습니다.`, `Possible for ${ok} of the ${sel.length} chosen.`))),
        [...by.values()].map((x) => h('p', { class: 'lock small' }, '🔒 ', sel.length > 1 && h('b', null, names(x.ns) + ': '), x.w.text + '.', x.w.tech && fold('tech-' + a, L('기술 정보', 'Technical'), h('p', null, x.w.tech))))));
  };
  return h('section', { class: 'card', id: 'actions', key: 'actions' }, h('h2', null, single() ? L('할 일 고르기', 'What to do') : L('2. 할 일 고르기', '2. What to do')),
    !sel.length ? empty(L('먼저 서버를 하나 이상 고르세요.', 'Choose at least one server first.')) : [
      h('p', { class: 'say', role: 'status' }, h('b', null, names(sel)), L(` ${sel.length}대를 골랐습니다.`, ` (${sel.length} chosen)`), ' ', !single() && button(L('고르기 취소', 'Clear'), () => { state.selected.clear(); render(); }, 'link')),
      hidden.length > 0 && notice('warn', L(`지금 목록에 안 보이는 서버도 골라져 있습니다: ${hidden.map(label).join(', ')}`, `Servers not visible in the list are chosen too: ${hidden.map(label).join(', ')}`)),
      unknown.length > 0 && notice('warn', L(`${names(unknown)}: 지금 켜져 있는지 모릅니다. 먼저 전원 상태를 확인하세요.`, `${names(unknown)}: it is not known whether the power is on. Check the power state first.`)),
      h('p', { class: 'actions' }, button(state.pwChecking ? L('확인하는 중…', 'Checking…') : t('a_status'), () => checkPower(sel), unknown.length ? 'primary' : null, { disabled: state.pwChecking || readOnly() }), sel.length === 1 && terminalLink(sel[0]), maintButtons(sel)), sel.length === 1 && terminalHint(sel),
      canAct() && knowsMaintenance() && sel.some((n) => !n.maintenance) && h('p', { class: 'muted small' }, L('일부러 끄는 것이라면 먼저 점검 중으로 표시하세요. 그동안 문제 알림을 보내지 않습니다.', 'If you switch it off on purpose, mark it as under maintenance first. No problem notifications are sent meanwhile.')),
      ['on', 'shutdown', 'reboot'].map(row),
      fold('forced', L('마지막 수단: 강제로 끄기', 'Last resort: forcing it off'), h('p', null, L('일반 종료나 재시작을 해 보고 충분히 기다렸는데도 안 될 때만 쓰세요.', 'Only after a normal shutdown or restart has failed and you have waited long enough.')), FORCED.map(row))]);
}

async function checkPower(sel) {
  const main = sel.find(isMain);
  state.pwChecking = true; state.pwError = null; render();
  try {
    const body = { action: 'status', nodes: sel.map((n) => n.name) };
    if (main) body.confirm = main.name; // reading the state is harmless, but the API wants it for any request with the main server
    const r = await api('/api/power', body, { timeout: 120000 });
    for (const x of r.results) state.checked[x.node] = { at: Date.now(), status: /power is on\b/.test(x.message) ? 'on' : /power is off\b/.test(x.message) ? 'off' : 'unknown' };
    const bad = r.results.filter((x) => state.checked[x.node].status === 'unknown');
    if (bad.length) state.pwError = L('확인하지 못한 서버가 있습니다. ', 'Some could not be checked. ') + bad.map((x) => nameOf(x.node) + ': ' + srv(x.message)).join(' / ');
  } catch (e) { state.pwError = errorText(e).replace(L(' 아무 명령도 실행하지 않았습니다.', ' No command was run.'), ''); }
  state.pwChecking = false;
  if (state.me) { render(); poll(); }
}
const nameOf = (name) => { const n = nodes().find((x) => x.name === name); return n ? label(n) : name; };

/* Who is affected: jobs from the scheduler, people logged in, programs computing. Says so when it cannot know. */
async function affected(targets) {
  const out = { jobs: null, scheduler: undefined, jobError: null, procs: {} };
  await Promise.all([api('/api/jobs').then((d) => { out.scheduler = d.scheduler; out.jobError = d.error; out.jobs = list(d.jobs); }, (e) => { out.jobError = errorText(e); })]
    .concat(targets.filter((n) => n.state === 'up').slice(0, 12).map((n) => api('/api/nodes/' + encodeURIComponent(n.name) + '/processes').then((d) => { out.procs[n.name] = peopleOf(d.processes).people.filter((p) => p.cores >= 0.05); }, () => {}))));
  return out;
}
function targetItem(n, info) {
  const s = statusOf(n), up = n.state === 'up', users = [...new Set(list(n.users))], lines = [];
  if (up && !info) lines.push(L('작업과 접속자를 확인하는 중…', 'Checking jobs and people…'));
  else if (up) {
    const jobs = info.jobs ? jobsOn(n, info.jobs) : [];
    if (jobs.length) for (const j of jobs.slice(0, 6)) lines.push(h('b', null, L('작업: ', 'Job: '), j.user + ' · ' + j.name + ' · ' + duration(seconds(j.elapsed)) + L('째 실행 중', ' so far')));
    if (jobs.length > 6) lines.push(L(`그 밖에 작업 ${jobs.length - 6}개`, `and ${jobs.length - 6} more jobs`));
    if (!jobs.length) lines.push(info.jobError ? L('작업 목록을 확인하지 못했습니다.', 'The job list could not be read.') : !info.scheduler ? L('작업 관리 프로그램이 없어, 예약된 작업은 알 수 없습니다.', 'There is no job scheduler, so planned work is not known.') : n.jobs ? L(`작업 ${n.jobs}개가 배정되어 있습니다(내용은 확인하지 못함).`, `${n.jobs} jobs are assigned (details could not be read).`) : L('배정된 작업이 없습니다.', 'No jobs are assigned.'));
    lines.push(users.length ? h('b', null, L('접속 중: ', 'Logged in: '), users.join(', ')) : L('접속한 사람이 없습니다.', 'Nobody is logged in.'));
    const pr = info.procs[n.name];
    if (pr && pr.length) lines.push(h('b', null, L('계산 중인 프로그램: ', 'Programs computing: '), pr.slice(0, 5).map((p) => p.user + ' (' + coresWord(p.cores) + ')').join(', ')));
    else lines.push(pr ? L('계산 중인 사용자 프로그램이 없습니다.', 'No user programs are computing.') : L('실행 중인 프로그램은 확인하지 못했습니다.', 'Running programs could not be checked.'));
  } else lines.push(L('연결되지 않아 작업과 접속자를 알 수 없습니다.', 'Not connected, so jobs and people are not known.'));
  return h('li', null, h('div', { class: 'target-head' }, h('b', null, label(n)), label(n) !== n.name && h('span', { class: 'muted' }, n.name), isMain(n) && badge('info', t('main')), statusBadge(s), h('span', { class: 'small' }, reasonLine(s))), h('ul', { class: 'lines small' }, lines.map((x) => h('li', null, x))));
}
function powerDialog(action, sel) {
  const targets = sel.filter((n) => !lockReason(n, action)), left = sel.filter((n) => lockReason(n, action));
  const main = targets.find(isMain), forced = FORCED.includes(action), harm = action !== 'on';
  const badDisk = (n) => list(n.raid).some((r) => r.state === 'degraded') || list(n.disks).some((d) => d.health === 'failing');
  const raid = harm ? targets.filter((n) => badDisk(n) || list(n.raid).some((r) => r.state !== 'ok')) : [], alive = forced ? targets.filter((n) => n.state === 'up') : [];
  const unsure = targets.filter((n) => powerOf(n) === 'unknown');
  let info = null;
  const checks = [], tick = (text) => { const c = h('input', { type: 'checkbox', onchange: () => check() }); checks.push(c); return h('label', { class: 'choice' }, c, h('span', null, text)); };
  const pw = h('input', { type: 'password', id: 'pw-again', autocomplete: 'current-password', oninput: () => check() });
  const typed = h('input', { id: 'pw-main', autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false', oninput: () => check() });
  const code = h('input', { id: 'pw-otp', class: 'code-input', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 7 }), codeRow = h('div', { class: 'code-row', hidden: true }, h('label', { for: 'pw-otp' }, L('인증 앱의 숫자 6자리', '6-digit code of your authenticator app')), code);
  const msg = h('div', { role: 'alert' }), people = h('ul', { class: 'targets' });
  const yes = h('button', { type: 'submit', class: harm ? 'danger' : 'primary', disabled: true }, L(`${targets.length}대 ${t('a_' + action)}`, `${t('a_' + action)}: ${targets.length} ${targets.length === 1 ? 'server' : 'servers'}`));
  const no = button(t('cancel'), () => modal.close(), null, { 'data-first': true });
  const draw = () => { people.replaceChildren(...targets.map((n) => targetItem(n, info))); };
  const check = () => { yes.disabled = modal.busy || !pw.value || (harm && !info) || checks.some((c) => !c.checked) || (!!main && typed.value !== main.name); };
  const lock = (on) => { modal.busy = on; for (const x of [no, pw, typed, ...checks]) x.disabled = on; check(); };
  const submit = async (e) => {
    e.preventDefault(); check();
    if (yes.disabled) return;
    const body = { action, nodes: targets.map((n) => n.name), password: pw.value };
    if (main) body.confirm = typed.value;
    if (code.value.trim()) body.otp = code.value.replace(/\s/g, '');
    lock(true);
    msg.replaceChildren(notice('info', L('명령을 보내는 중입니다. 창을 닫지 마세요…', 'Sending the command. Please keep this open…')));
    try {
      const r = await api('/api/power', body, { timeout: 300000 });
      for (const x of r.results) if (x.ok || outcomeOf(x.message) === 'unknown') { state.override.delete(x.node); track.start(x.node, action, x.ok); }
      state.pwError = null; state.selected.clear(); pw.value = '';
      sentDialog(action, r.results);
      render(); poll();
    } catch (err) {
      if (!state.me) return;
      lock(false); code.value = '';
      if (err.code === 'otp_required') { codeRow.hidden = false; msg.replaceChildren(notice('info', errorText(err))); check(); code.focus(); return; }
      if (err.code === 'bad_password' && !codeRow.hidden) { pw.value = ''; msg.replaceChildren(notice('bad', L('비밀번호나 6자리 숫자가 맞지 않습니다. 숫자는 한 번만 쓸 수 있으니 새 숫자를 입력하세요. 아무 명령도 실행하지 않았습니다.', 'Wrong password or code. Each code works once, so enter the next one. No command was run.'))); check(); pw.focus(); return; }
      pw.value = ''; check();
      const lost = err.code === 'network' || err.code === 'timeout' || (err.status >= 500 && err.code !== 'auth_unavailable');
      if (lost) { for (const n of targets) { state.override.delete(n.name); track.start(n.name, action, false); } render(); }
      msg.replaceChildren(notice('bad', lost ? L('답을 받지 못했습니다. 명령이 이미 전달됐을 수 있으니 다시 누르지 말고, 이 창을 닫고 진행 상황을 지켜보세요.', 'No answer came back. The command may have been sent already, so do not press again; close this and watch the progress.') : errorText(err)));
      if (lost) { yes.remove(); no.textContent = t('close'); no.onclick = () => { modal.close(); window.scrollTo(0, 0); }; no.focus(); } else pw.focus();
    }
  };
  draw();
  modal.open(h('form', { class: forced ? 'forced' : null, onsubmit: submit },
    h('h2', null, (forced ? '⚠ ' : '') + L(`${names(targets)} — ${t('a_' + action)}`, `${t('a_' + action)} — ${names(targets)}`)),
    h('p', null, EXPLAIN[action]()),
    main && h('div', { class: 'stop' }, ...mainWarning(action, main, raid.includes(main))),
    raid.length > 0 && h('div', { class: 'stop' }, h('b', null, L(`멈추세요: ${names(raid)}의 디스크에 문제가 있습니다`, `Stop: the disks of ${names(raid)} are not healthy`)), h('p', null, raid.some(badDisk) ? L('지금 끄거나 재시작하면 다시 켜지지 않거나 자료를 잃을 수 있습니다. 먼저 자료를 복사하고 디스크를 교체하세요.', 'If you switch it off or restart it now, it may not come back, or data may be lost. Copy the data and replace the disk first.') : L('디스크를 복구하는 중입니다. 끝날 때까지 기다리는 것이 안전합니다.', 'A disk is being rebuilt. It is safer to wait until that is finished.')), tick(L('위험을 알고 있고, 자료를 따로 복사해 두었습니다.', 'I know the risk and have copied the data elsewhere.'))),
    alive.length > 0 && h('div', { class: 'stop' }, h('b', null, L(`${names(alive)}: 정상으로 응답합니다. 강제로 끌 필요가 없습니다.`, `${names(alive)}: answering normally. There is no need to force anything.`)), h('p', { class: 'actions' }, button(action === 'off' ? L('일반 종료로 바꾸기', 'Use a normal shutdown instead') : L('일반 재시작으로 바꾸기', 'Use a normal restart instead'), () => powerDialog(action === 'off' ? 'shutdown' : 'reboot', alive), 'primary')), tick(L('그래도 강제로 해야 하는 이유가 있습니다.', 'I still have a reason to force it.'))),
    unsure.length > 0 && notice('warn', L(`${names(unsure)}: 지금 켜져 있는지 확인되지 않았습니다.`, `${names(unsure)}: it is not confirmed whether the power is on.`)),
    (action === 'reboot' || action === 'shutdown') && targets.some((n) => n.state !== 'up') && notice('warn', L(`${names(targets.filter((n) => n.state !== 'up'))}: 지금 응답이 없어 이 명령을 받지 못할 수 있습니다. 받지 못하면 다음에 할 일을 알려 드립니다.`, `${names(targets.filter((n) => n.state !== 'up'))}: not answering, so it may not receive this command. If so, you will be told what to do next.`)),
    h('h3', null, harm ? L('영향을 받는 서버와 사람', 'Servers and people affected') : L('켤 서버', 'Servers to switch on')), people,
    left.length > 0 && h('div', { class: 'left small' }, h('b', null, L(`제외되는 서버 ${left.length}대`, `Left out: ${left.length}`)), h('ul', null, left.map((n) => h('li', null, label(n) + ': ' + lockReason(n, action).text)))),
    main && [h('label', { for: 'pw-main' }, L('확인을 위해 메인 서버 이름을 그대로 입력하세요: ', 'To confirm, type the name of the main server: '), h('span', { class: 'mono' }, main.name)), typed],
    h('label', { for: 'pw-again' }, L(`본인 확인: ${state.me.user} 계정의 비밀번호`, `Confirm it is you: password of ${state.me.user}`)), pw, codeRow, msg,
    h('div', { class: 'buttons' }, no, yes)));
  if (harm) affected(targets).then((x) => { info = x; draw(); check(); }); else { info = { jobs: null, procs: {} }; people.replaceChildren(...targets.map((n) => h('li', null, h('div', { class: 'target-head' }, h('b', null, label(n)), h('span', null, powerWord(n)))))); }
}
/* Switching off the main server from a page that runs on it: the one step here that nobody can take back from this page. */
function mainWarning(action, main, sick) {
  const all = L('이 화면과 메인 서버에서 도는 모든 서비스(홈페이지, 데이터베이스, 함께 쓰는 저장 공간 등)가 멈춥니다. 그동안 다른 서버도 여기서 관리할 수 없습니다.', 'These pages and every service on the main server (websites, databases, shared storage …) stop. Meanwhile the other servers cannot be controlled from here either.');
  if (action === 'reboot') return [h('b', null, L('메인 서버를 재시작합니다', 'This restarts the main server')), h('p', null, all), h('p', null, L('보통 몇 분 뒤 저절로 다시 켜집니다. 이 화면을 열어 두면 다시 연결될 때 알려 드립니다. 다시 로그인해야 합니다.', 'It normally comes back by itself after a few minutes. Keep this page open and it tells you when it is back. You will have to sign in again.'))];
  return [h('b', null, L('메인 서버를 끕니다. 여기서는 다시 켤 수 없습니다!', 'This switches the main server off. It can NOT be switched on again from here!')), h('p', null, all),
    h('p', null, L('이 화면도 꺼지므로, 누군가 서버 앞에 가서 전원 버튼을 누르거나 서버의 원격 전원 장치를 따로 써야 다시 켜집니다.', 'These pages go off too. Somebody has to press the power button on the machine, or use its remote power unit separately, to switch it on.')),
    !sick && h('p', null, h('b', null, L('끄는 것이 목적이 아니라면 재시작을 쓰세요.', 'If you do not really need it off, restart it instead.'))), !sick && !lockReason(main, 'reboot') && h('p', { class: 'actions' }, button(L('재시작으로 바꾸기 (권장)', 'Restart instead (recommended)'), () => powerDialog('reboot', [main]), 'primary'))];
}
/* Did a refused command leave the server untouched? Only a message that proves it counts. */
function outcomeOf(message) {
  const m = String(message || '');
  if (/not confirmed|not known whether/.test(m)) return 'unknown';
  if (/BMC fallback failed too: (?!ipmitool is not installed|cannot run ipmitool)/.test(m)) return 'unknown';
  return /nothing was sent|^the node refused|is not installed on the |^not configured|^power control of the main node is disabled|^cannot run ipmitool/.test(m) ? 'untouched' : 'unknown';
}
/* A stuck server cannot hear a normal restart. Say what happened and what comes next, instead of a dead end. */
function failedItem(action, r) {
  const n = nodes().find((x) => x.name === r.node), same = outcomeOf(r.message) === 'untouched', hung = !!n && n.state !== 'up' && (action === 'shutdown' || action === 'reboot'), name = nameOf(r.node);
  const verb = { on: L('켜지', 'switched on'), shutdown: L('종료하지', 'shut down'), reboot: L('재시작하지', 'restarted'), off: L('강제로 끄지', 'forced off'), reset: L('강제로 재시작하지', 'restarted by force') }[action];
  return h('li', null, badge(same ? 'bad' : 'warn', same ? L('전달 안 됨', 'Not delivered') : L('확인 안 됨', 'Not confirmed')), ' ',
    h('b', null, same ? (hung ? L(`${name} 서버가 응답하지 않아 ${verb} 못했습니다. 서버는 그대로입니다.`, `${name} does not answer, so it was not ${verb}. Nothing on it has changed.`) : L(`${name} 서버를 ${verb} 못했습니다. 서버는 그대로입니다.`, `${name} was not ${verb}. Nothing on it has changed.`))
      : L(`${name} 서버가 명령을 받았는지 알 수 없습니다.`, `It is not known whether ${name} received the command.`)),
    !same && h('p', null, L('이미 시작했을 수도 있습니다. 바로 다시 누르지 말고 몇 분 지켜보세요.', 'It may have started already. Do not press again at once; watch it for a few minutes.')),
    hung && [h('p', { class: 'todo-title' }, L('다음에 할 일', 'What to do next')), h('ol', { class: 'bullets' },
      h('li', null, L('랜선과 네트워크를 확인하세요. 화면에 연결되지 않아도 계산은 계속되고 있을 수 있습니다.', 'Check the cable and the network. Calculations may still be running even though it cannot be reached.')),
      h('li', null, L('이 서버를 쓰던 사람들에게 알리세요.', 'Tell the people who use this server.')), h('li', null, forceWords(n))),
    can(n, 'reset') && h('p', { class: 'actions' }, button(L('마지막 수단 열기', 'Open the last resort'), () => openForced(n.name)))],
    fold('why-' + r.node, L('서버가 보낸 자세한 이유', 'Detailed reason'), h('p', { class: 'small' }, srv(r.message))));
}
function openForced(name) {
  modal.close();
  state.selected = new Set([name]); state.pwFilter = ''; state.pwGroup = '';
  if (state.tab !== 'power') go('power');
  render();
  const d = document.querySelector('[data-key="fold-forced"]');
  if (d) { d.open = true; d.scrollIntoView({ block: 'center' }); d.querySelector('summary').focus({ preventScroll: true }); }
}
function sentDialog(action, results) {
  const sent = results.filter((r) => r.ok), failed = results.filter((r) => !r.ok);
  modal.open(h('h2', null, !failed.length ? L('명령을 전달했습니다', 'The command was accepted') : sent.length ? L('일부 서버에만 명령을 전달했습니다', 'Only some servers accepted the command') : failed.every((r) => outcomeOf(r.message) === 'untouched') ? L('명령을 전달하지 못했습니다', 'The command could not be delivered') : L('명령이 전달됐는지 확인되지 않았습니다', 'It is not confirmed that the command arrived')),
    sent.length > 0 && h('p', null, L('아직 끝난 것이 아닙니다. 전원 화면에서 진행 상황을 계속 확인해 보여 드립니다. 다시 누르지 마세요.', 'It is not finished yet. The Power page keeps checking and shows the progress. Do not press again.')),
    h('ul', { class: 'results' }, results.map((r) => (r.ok ? h('li', null, badge('info', L('명령 전달됨', 'Accepted')), ' ', h('b', null, nameOf(r.node)), h('p', { class: 'small' }, srv(r.message))) : failedItem(action, r)))),
    failed.length > 0 && contactLine(),
    h('div', { class: 'buttons' }, button(t('close'), () => { modal.close(); window.scrollTo(0, 0); }, 'primary', { 'data-first': true })));
}
