'use strict';
/* Home, one server in detail, problems and storage. Each page answers in a sentence first. */

const heading = (text, ...more) => h('div', { class: 'head' }, h('h2', null, text), ...more);
const card = (key, title, ...body) => h('section', { class: 'card', key: 'card-' + key }, title && h('h2', null, title), ...body);
function banner(kind, icon, title, ...body) {
  return h('section', { class: 'banner ' + kind, key: 'banner' }, h('span', { class: 'banner-icon', 'aria-hidden': 'true' }, icon), h('div', { class: 'banner-text' }, h('h1', null, title), ...body));
}
const names = (ns) => ns.slice(0, 4).map(label).join(', ') + (ns.length > 4 ? L(` 외 ${ns.length - 4}대`, ` and ${ns.length - 4} more`) : '');

/* ---------- home ---------- */
function homeTab() {
  if (!state.snap) return waiting();
  if (single()) return [passwordAlarms(), oneServer(nodes()[0])];
  return [passwordAlarms(), homeBanner(), h('div', { class: 'two', key: 'answers' }, goodServers(), homeStorage()), checksCard(), serverList()];
}
function homeBanner() {
  const all = nodes(), st = all.map((n) => [n, statusOf(n)]), of = (id) => st.filter((x) => x[1].id === id).map((x) => x[0]);
  const usable = of('ok').length + of('warn').length, gone = of('gone'), bad = of('bad'), warn = of('warn'), setup = of('setup'), wait = of('wait'), maint = of('maint');
  const real = openProblems(), shared = real.filter((p) => p.shared);
  if (wait.length === all.length) return banner('info', '…', L('서버들의 상태를 확인하는 중입니다.', 'Checking the servers.'));
  if (!real.length && !setup.length && !wait.length && !maint.length) return banner('ok', '✓', L('모두 정상입니다. 평소처럼 쓰세요.', 'Everything is fine. Use the servers as usual.'), h('p', null, L(`서버 ${all.length}대가 모두 연결되어 있습니다.`, `All ${all.length} servers are connected.`)));
  const lines = [
    gone.length && L(`${gone.length}대는 연결되지 않습니다 (${names(gone)}).`, `Not connected: ${gone.length} (${names(gone)}).`),
    bad.length && L(`${bad.length}대는 문제가 있으니 되도록 쓰지 마세요 (${names(bad)}).`, `With a problem, better avoided: ${bad.length} (${names(bad)}).`),
    warn.length && L(`${warn.length}대는 쓸 수 있지만 주의가 필요합니다 (${names(warn)}).`, `Usable but needing attention: ${warn.length} (${names(warn)}).`),
    ...shared.map((p) => p.what(p)),
    ...real.filter((p) => p.check).map((p) => `${label(p.n)}: ${p.short(p)}.`),
    maint.length && L(`${maint.length}대는 점검 중입니다 (${names(maint)}).`, `Under maintenance: ${maint.length} (${names(maint)}).`),
    setup.length && L(`${setup.length}대는 아직 연결된 적이 없습니다 (${names(setup)}).`, `Never connected yet: ${setup.length} (${names(setup)}).`),
    wait.length && L(`${wait.length}대는 확인하는 중입니다 (${names(wait)}).`, `Still being checked: ${wait.length} (${names(wait)}).`)].filter(Boolean);
  const first = real[0], kind = real.some((p) => p.level !== 'warn') ? 'bad' : real.length ? 'warn' : 'ok';
  return banner(kind, kind === 'ok' ? '✓' : '!', usable === all.length ? L(`서버 ${all.length}대를 모두 쓸 수 있습니다.`, `All ${all.length} servers can be used.`) : L(`서버 ${all.length}대 중 ${usable}대를 쓸 수 있습니다.`, `${usable} of ${all.length} servers can be used.`),
    lines.length > 2 ? h('ul', { class: 'bullets' }, lines.map((x) => h('li', null, x))) : h('p', null, lines.join(' ')),
    first && (isAdmin() ? h('p', null, h('b', null, L('먼저 할 일: ', 'Do this first: ')), (first.shared ? first.row.f.mount : label(first.n)) + ' — ' + first.short(first) + '. ' + first.todo(true, first)[0])
      : h('p', null, L('고치는 일은 담당자가 합니다. 담당자에게 알림이 갔는지는 여기서 알 수 없으니, 급하면 직접 알려 주세요.', 'Repairs are done by the person in charge. This page cannot tell whether they have been notified, so tell them if it is urgent.'))),
    first && !isAdmin() && contactLine(),
    h('p', { class: 'actions' }, button(L('문제 보기', 'See the problems'), () => go('problems'), 'primary')));
}

/* Recommend only what is surely fine: connected, no problem, no job, not busy. The main server runs this page, so never it. */
function candidates() {
  return nodes().filter((n) => !isMain(n) && n.state === 'up' && statusOf(n).id === 'ok' && !n.jobs && !track.waiting(n.name) && ['calm', 'normal'].includes((busyness(n) || {}).id));
}
function freeWords(n, withGpu) {
  const f = freeOf(n);
  return [withGpu && gpuWords(n), known(f.cores) && L(`코어 ${f.ncpu}개 중 약 ${f.cores}개 비어 있음`, `about ${f.cores} of ${f.ncpu} cores free`), known(f.mem) && L(`메모리 ${bytes(f.mem)} 비어 있음`, `${bytes(f.mem)} memory free`)].filter(Boolean);
}
function goodServers() {
  const ok = candidates(), best = (a, score) => a.slice().sort((x, y) => score(y) - score(x) || byName(x, y))[0];
  const plain = ok.filter((n) => !list(n.gpus).length);
  const one = best(plain.length ? plain : ok, (n) => freeOf(n).cores || 0);
  const hasGpu = nodes().some((n) => list(n.gpus).length), gpu = best(ok.filter((n) => freeOf(n).gpus > 0), (n) => freeOf(n).gpus * 1e4 + (freeOf(n).cores || 0));
  const pick = (title, n, none, withGpu) => h('div', { class: 'pick' }, h('h3', null, title), n ? [h('p', { class: 'pick-name' }, nodeLink(n)), h('ul', { class: 'lines' }, freeWords(n, withGpu).map((x) => h('li', null, x)))] : h('p', null, none));
  return card('good', L('지금 쓰기 좋은 서버', 'Good servers to use now'),
    h('div', { class: 'picks' }, pick(L('일반 계산', 'Ordinary computing'), one, L('지금은 여유 있는 서버가 없습니다.', 'No server has room to spare right now.')),
      hasGpu && pick(L('GPU 계산', 'GPU computing'), gpu, nodes().some((n) => n.state === 'up' && freeOf(n).gpus > 0) ? L('문제도 없고 배정된 작업도 없으면서 GPU가 비어 있는 서버가 없습니다.', 'No server has a free GPU and is also free of problems and jobs.') : L('GPU가 비어 있는 서버가 없습니다.', 'No server has a free GPU.'), true)),
    h('p', { class: 'muted small' }, scheduler() ? L('작업을 제출해서 쓴다면 서버를 직접 고르지 않아도 됩니다. 제출한 작업은 작업 관리 프로그램이 빈 서버에 자동으로 배정합니다.', 'If you submit jobs, you need not choose: submitted jobs are placed on a free server automatically.') : L('방금 확인한 값으로 골랐습니다. 그 사이 다른 사람이 쓰기 시작했을 수도 있습니다.', 'Based on the latest check. Someone may have started work just now.')));
}
function homeStorage() {
  const rows = storageRows(nodes()), most = (a) => a.sort((x, y) => y.nodes.length - x.nodes.length)[0];
  const home = most(rows.filter((r) => r.f.mount === '/home')) || most(rows.filter((r) => r.nodes.length > 1));
  if (!home) return card('space', L('저장 공간', 'Storage'), h('p', null, L('함께 쓰는 저장 공간을 찾지 못했습니다.', 'No shared storage was found.')), h('p', { class: 'actions' }, button(L('서버별 저장 공간 보기', 'See storage by server'), () => go('problems'))));
  return card('space', L('개인 파일을 둘 공간', 'Space for your files'), h('p', { class: 'big' }, L(`${bytes(fsLeft(home.f))} 남음`, `${bytes(fsLeft(home.f))} left`)), riskWords(home) && notice('bad', '⚠ ' + riskWords(home)), known(fillDays(home)) && h('p', { class: fillDays(home) <= 14 ? 'soon' : 'later' }, (fillDays(home) <= 14 ? '⚠ ' : '') + cap(inDays(fillDays(home))) + ' ', q(L('언제 찰지', 'When it is full'), fillTip())), meter(home.f.pct, diskRisk(home) === 'yes' ? ' crit' : level(home.f.pct, 85, 95)),
    h('p', null, h('span', { class: 'mono' }, home.f.mount), fsName(home.f.mount) && ' (' + fsName(home.f.mount) + ')', ' · ', L(`전체 ${bytes(home.f.total)} 중 ${pct(home.f.pct, 0)} 사용`, `${pct(home.f.pct, 0)} of ${bytes(home.f.total)} used`)),
    h('p', { class: 'muted small' }, L('모두가 함께 쓰는 공간 전체의 값입니다. 1인당 사용 한도가 있더라도 여기에는 나오지 않습니다.', 'This is the whole space everyone shares. Personal limits, if any, are not shown here.')));
}

const SHOW = [['all', () => L('전체', 'All'), () => true], ['calm', () => L('한가한 서버', 'Quiet'), (n) => (busyness(n) || {}).id === 'calm' && ['ok', 'warn'].includes(statusOf(n).id)], ['gpu', () => L('GPU 있는 서버', 'With GPU'), (n) => list(n.gpus).length > 0], ['bad', () => L('문제 있는 서버', 'With problems'), (n) => !['ok', 'wait', 'maint'].includes(statusOf(n).id)]];
function serverList() {
  const match = matcher(state.filter), pick = SHOW.find((x) => x[0] === state.show)[2];
  const order = new Map(nodes().map((n) => [n, STATUS_ORDER.indexOf(statusOf(n).id)]));
  const rows = nodes().filter((n) => match(n) && pick(n)), sorted = rows.slice().sort((a, b) => order.get(a) - order.get(b) || byName(a, b));
  return h('section', { key: 'servers', class: 'servers' }, heading(L('모든 서버', 'All servers'), h('span', { class: 'muted' }, rows.length === nodes().length ? L(`${rows.length}대`, `${rows.length}`) : L(`${nodes().length}대 중 ${rows.length}대 표시`, `${rows.length} of ${nodes().length} shown`))),
    h('div', { class: 'bar' }, segmented(L('볼 서버 고르기', 'Which servers'), SHOW.map((x) => [x[0], x[1]()]), state.show, (v) => { state.show = v; render(); }),
      nodes().length > 8 && searchBox('find', state.filter, (v) => { state.filter = v; }, L('예: n03', 'e.g. n03'))),
    state.view !== 'table' && h('p', { class: 'legend small', key: 'legend-' + state.view }, state.view === 'cards' ? busyLegend() : [L('색이 진할수록 많이 씀: ', 'Stronger colour = more use: '), ['0%', '1–20', '21–40', '41–60', '61–80', '81–100%'].map((x, i) => h('span', { class: 'chip h' + i }, x)), h('span', { class: 'chip hx' }, L('– 모름', '– unknown'))]),
    !rows.length ? empty(L('조건에 맞는 서버가 없습니다.', 'No server matches.')) : state.view === 'table' ? nodeTable(rows) : state.view === 'tiles' ? h('div', { class: 'tiles', key: 'tiles' }, rows.map(denseTile)) : h('div', { class: 'cards', key: 'cards' }, sorted.map(serverCard)),
    h('div', { class: 'bar view-bar', key: 'views' }, h('span', { class: 'muted' }, L('다르게 보기', 'Other views')), segmented(L('보는 방법', 'View'), [['cards', L('카드로 보기', 'Cards')], ['tiles', L('촘촘히 보기', 'Dense')], ['table', L('표로 보기', 'Table')]], state.view, (v) => { state.view = v; prefs.set('home_view', v); render(); })));
}
function serverCard(n) {
  const s = statusOf(n), b = busyness(n), tr = trackWords(n), line = (name, v) => h('span', { class: 'line' }, h('span', null, name), meter(v), h('b', null, pct(v, 0)));
  return h('button', { type: 'button', key: 'n-' + n.name, class: 'server ' + s.id, onclick: () => go('home', n.name) },
    h('span', { class: 'server-head' }, h('strong', null, label(n)), statusBadge(s)),
    isMain(n) && h('span', { class: 'muted small' }, L('메인 서버 (이 화면이 돌아가는 서버)', 'Main server (runs this page)')),
    (s.maint || s.problems.length > 0) && h('span', { class: 'why' }, reasonLine(s)),
    tr && h('span', { class: 'why' }, tr.text),
    n.state !== 'up' ? known(n.last_seen) && h('span', { class: 'muted' }, L(`마지막 연결: ${since(n.last_seen)} 전`, `Last connected ${since(n.last_seen)} ago`)) : [
      h('span', { class: 'busy' }, b ? b.word : DASH, b && ['busy', 'full'].includes(b.id) && h('span', { class: 'busy-why' }, ' (' + b.whyWord + ')')), line('CPU', n.cpu && n.cpu.pct), line(t('memory'), n.mem && n.mem.pct),
      gpuWords(n) && h('span', null, gpuWords(n)), known(n.jobs) && h('span', { class: n.jobs ? null : 'muted' }, n.jobs ? L(`작업 ${n.jobs}개 배정됨`, `${n.jobs} ${n.jobs === 1 ? 'job' : 'jobs'} assigned`) : L('배정된 작업 없음', 'No jobs assigned'))]);
}
const gpuAvg = (n) => { const u = list(n.gpus).map((g) => g.util).filter(known); return u.length ? sum(u) / u.length : null; };
const heat = (v) => (known(v) ? ' h' + Math.min(5, Math.floor(Math.max(0, v) / 20) + (v > 0 ? 1 : 0)) : ' hx');
function denseTile(n) {
  const s = statusOf(n), cell = (name, v) => h('span', { class: 'chip' + heat(v) }, name + ' ', h('b', null, pct(v, 0)));
  return h('button', { type: 'button', key: 'n-' + n.name, class: 'server dense ' + s.id, onclick: () => go('home', n.name) },
    h('span', { class: 'server-head' }, h('strong', null, label(n)), statusBadge(s)),
    n.state === 'up' ? h('span', { class: 'chips' }, cell('CPU', n.cpu && n.cpu.pct), cell(t('memory'), n.mem && n.mem.pct), list(n.gpus).length > 0 && cell('GPU', gpuAvg(n)), known(n.jobs) && h('span', { class: 'chip plain' }, t('jobs') + ' ', h('b', null, n.jobs))) : h('span', { class: 'small' }, reasonLine(s) || s.word));
}
function nodeTable(rows) {
  const cpu = (n) => n.cpu && n.cpu.pct, mem = (n) => n.mem && n.mem.pct;
  return table('nodes', [
    { id: 'name', label: t('name'), val: label, cell: nodeLink, cls: 'pin' }, { id: 'state', label: t('state'), val: (n) => STATUS_ORDER.indexOf(statusOf(n).id), cell: (n) => statusBadge(statusOf(n)) },
    { id: 'cpu', label: 'CPU', num: true, val: cpu, cell: (n) => meterCell(cpu(n)) }, { id: 'load', label: t('load'), tip: t('loadTip'), num: true, val: (n) => list(n.load)[0], cell: (n) => num(list(n.load)[0], 1) },
    { id: 'mem', label: t('memory'), num: true, val: mem, cell: (n) => meterCell(mem(n), level(mem(n), 90, 95)) }, { id: 'gpu', label: 'GPU', num: true, val: gpuAvg, cell: (n) => (list(n.gpus).length ? meterCell(gpuAvg(n)) : DASH) },
    { id: 'jobs', label: t('jobs'), num: true }, { id: 'temp', label: t('temp'), num: true, cell: (n) => deg(n.temp) },
    { id: 'rx', label: L('네트워크 받기', 'Network in'), num: true, val: (n) => n.net && n.net.rx, cell: (n) => rate(n.net && n.net.rx) }, { id: 'tx', label: L('네트워크 보내기', 'Network out'), num: true, val: (n) => n.net && n.net.tx, cell: (n) => rate(n.net && n.net.tx) },
    { id: 'uptime', label: t('uptime'), num: true, val: (n) => n.system && n.system.uptime, cell: (n) => duration(n.system && n.system.uptime) }, { id: 'group', label: t('group'), cell: (n) => n.group || DASH },
  ], rows, { key: (n) => n.name, label: L('모든 서버', 'All servers'), wide: true, rowClass: (n) => (n.state !== 'up' ? 'dim' : null), cls: 'nodes' });
}

/* ---------- one server ---------- */
function oneServer(n) {
  return [serverSentence(n, true), checksCard(), ...serverBody(n),
    isAdmin() && h('section', { class: 'card', key: 'card-more' }, h('h2', null, L('다른 서버 연결하기', 'Connect another server')), h('p', null, L('지금은 이 서버 한 대만 보고 있습니다. 다른 서버를 연결하면 이 화면에서 함께 보고 켜고 끌 수 있습니다.', 'Only this one server is shown. Connect others to see them here and switch them on and off.')), h('p', { class: 'actions' }, button(L('연결 방법 보기', 'Show me how'), () => go('add'))))];
}
function renderDrawer() {
  const el = $('drawer'), n = state.open && nodes().find((x) => x.name === state.open);
  if (!n) { if (el.open) el.close(); return; }
  const fresh = !el.open, changed = el.dataset.node !== n.name;
  el.dataset.node = n.name;
  patch(el, h('div', { class: 'drawer-in', key: 'drawer-' + n.name }, h('div', { class: 'drawer-head' }, h('h2', { id: 'drawer-title' }, label(n)), h('span', { class: 'grow' }), h('button', { type: 'button', 'data-close': true, onclick: () => go(state.tab) }, t('close'))),
    state.failing && staleNotice(), serverSentence(n), serverBody(n)));
  if (fresh) el.showModal();
  if (fresh || changed) { el.scrollTop = 0; const b = el.querySelector('[data-close]'); if (b) b.focus(); }
}
const busySentence = (b) => b && ({ mem: b.id === 'full' ? L('정상이지만 메모리가 거의 다 찼습니다.', 'Fine, but the memory is almost full.') : L('정상이지만 메모리가 많이 차 있습니다.', 'Fine, but much of the memory is taken.'),
  gpu: b.id === 'full' ? L('정상이지만 GPU를 거의 다 쓰고 있습니다.', 'Fine, but nearly all GPUs are in use.') : L('정상이지만 GPU를 많이 쓰고 있습니다.', 'Fine, but most GPUs are in use.'), cpu: b.id === 'full' ? L('정상이지만 계산(CPU)이 거의 꽉 찼습니다.', 'Fine, but the CPU is almost fully used.') : L('정상이지만 계산(CPU)이 많습니다.', 'Fine, but the CPU is busy.') })[b.why];
function serverSentence(n, inline) {
  const s = statusOf(n), b = busyness(n), tr = trackWords(n), kind = { ok: 'ok', warn: 'warn', bad: 'bad', gone: 'bad' }[s.id] || 'info', f = freeWords(n, true), k = s.problems.length;
  const title = s.maint ? (n.state === 'up' ? L('점검 중입니다. 되도록 다른 서버를 쓰세요.', 'Under maintenance. Use another server if you can.') : L('점검 중이고, 지금은 연결되지 않습니다.', 'Under maintenance, and not connected right now.')) : s.id === 'ok' ? ({ calm: L('정상이고 한가합니다.', 'Fine and quiet.'), normal: L('정상입니다. 아직 여유가 있습니다.', 'Fine, with room left.'), busy: busySentence(b), full: busySentence(b) }[b && b.id] || L('정상입니다.', 'Fine.'))
    : s.id === 'warn' ? L(`쓸 수 있습니다. 다만 주의할 점이 ${k}건 있습니다.`, `It can be used, but ${k === 1 ? 'one thing needs' : k + ' things need'} attention.`)
      : s.id === 'bad' ? (inline ? L('문제가 있습니다.', 'There is a problem.') : L('문제가 있습니다. 되도록 다른 서버를 쓰세요.', 'There is a problem. Use another server if you can.')) : s.id === 'wait' ? L('상태를 확인하는 중입니다.', 'Checking its state.')
        : { off: L('전원이 꺼져 있습니다.', 'It is switched off.'), silent: L('켜져 있지만 응답이 없습니다.', 'It is on, but not answering.'), setup: L('아직 연결된 적이 없습니다.', 'It has never been connected.') }[s.problems[0].kind] || L('연결되지 않습니다.', 'It is not connected.');
  return banner(kind, STATUS[s.id][1], (inline ? label(n) + ' — ' : '') + title,
    isMain(n) && !inline && h('p', { class: 'muted' }, L('메인 서버입니다. 이 화면이 여기서 돌아갑니다.', 'This is the main server. This page runs on it.')),
    s.maint && h('p', null, maintWords(s.maint)),
    tr && h('p', null, h('b', null, tr.text)),
    n.state === 'up' && f.length > 0 && h('p', null, L('지금: ', 'Now: '), f.join(', ')),
    n.state === 'up' && s.problems.map((p) => h('div', { class: 'ptext' }, h('p', null, p.what(p)), h('p', null, h('b', null, L('할 일: ', 'What to do: ')), p.todo(isAdmin(), p).join(' ')), eventLines(p), canAct() && h('p', { class: 'actions' }, ackButton(p), closeButton(p)))),
    ['warn', 'bad'].includes(s.id) && !isAdmin() && contactLine(),
    isAdmin() && h('p', { class: 'actions' }, !inline && button(L('전원 관리로 가기', 'Go to power'), () => goPower(n.name)), terminalLink(n), maintButtons([n])), isAdmin() && terminalHint([n]));
}
function serverBody(n) {
  if (n.state !== 'up') return [goneBody(n), historySection(n, true), n.system && n.system.os && technical(n)];
  return [peopleSection(n), resourceSection(n), spaceSection(n), historySection(n), programSection(n), technical(n)];
}
/* Not connected: how long, why perhaps, what now. */
function goneBody(n) {
  const p = statusOf(n).problems[0], admin = isAdmin();
  if (!p) return card('gone', null, h('p', null, L('첫 번째 응답을 기다리고 있습니다.', 'Waiting for its first answer.')));
  const why = p.kind === 'off' ? [L('누군가 일부러 껐거나, 정전이나 고장으로 꺼졌을 수 있습니다.', 'Somebody may have switched it off, or there was a power cut or a fault.')]
    : p.kind === 'setup' ? [L('서버 쪽 준비가 끝나지 않았거나, 주소가 다르거나, 꺼져 있을 수 있습니다.', 'The set-up may be unfinished, the address wrong, or the server off.')]
      : [p.kind === 'gone' && L('서버가 꺼져 있을 수 있습니다.', 'The server may be off.'), L('켜지는 중일 수 있습니다.', 'It may be starting up.'), L('네트워크(랜선, 공유기)가 끊겼을 수 있습니다.', 'The network (cable, switch) may be interrupted.'), L('서버가 멈췄을 수 있습니다.', 'The server may be stuck.')].filter(Boolean);
  const report = () => [L(`서버 ${label(n)}: ${p.short(p)}`, `Server ${label(n)}: ${p.short(p)}`), L('확인한 시각: ', 'Checked: ') + clock(state.snap.time), L('마지막 연결: ', 'Last connected: ') + (known(n.last_seen) ? clock(n.last_seen) : L('기록 없음', 'no record')), L('전원: ', 'Power: ') + powerWord(n), admin && n.error && L('자세한 이유: ', 'Detail: ') + srv(n.error), admin && L('주소: ', 'Address: ') + n.address].filter(Boolean).join('\n');
  return card('gone', null,
    h('h3', null, L('언제부터', 'Since when')), h('p', null, known(n.last_seen) ? L(`${since(n.last_seen)} 전부터 (마지막 연결 ${clock(n.last_seen, 'mdhm')})`, `For ${since(n.last_seen)} (last connected ${clock(n.last_seen, 'mdhm')})`) : p.kind === 'setup' ? L('연결된 기록이 없습니다.', 'There is no record of a connection.') : L('정확히는 알 수 없습니다. 이 프로그램이 다시 시작된 뒤로는 연결된 적이 없습니다.', 'Not known exactly. It has not connected since this program was last started.')),
    h('h3', null, L('가능한 이유', 'Possible reasons')), h('ul', { class: 'bullets' }, why.map((x) => h('li', null, x))),
    h('h3', null, L('지금 할 일', 'What to do now')), h('ol', { class: 'bullets' }, p.todo(admin, p).map((x) => h('li', null, x))),
    admin && n.error && fold('err', L('자세한 이유 (기술 정보)', 'Technical reason'), h('p', null, srv(n.error))),
    contactLine(), h('p', { class: 'actions' }, admin && p.kind === 'off' && button(L('활동 기록 보기', 'Open the activity list'), () => go('history')), copyButton(report, admin ? L('내용 복사', 'Copy these details') : L('담당자에게 보낼 내용 복사', 'Copy this for the person in charge'))));
}

const procs = (n) => resource('proc:' + n.name, '/api/nodes/' + encodeURIComponent(n.name) + '/processes', 10);
const person = (user) => (user === state.me.user ? h('b', null, user + L(' (나)', ' (me)')) : user);
function peopleSection(n) {
  const r = procs(n), title = L('누가 쓰고 있나', 'Who is using it'), logged = new Set(list(n.users));
  if (!r.data) return card('people', title, r.error ? notice('bad', errorText(r.error)) : empty(t('loading')));
  const { people, system } = peopleOf(r.data.processes);
  for (const u of logged) if (!people.some((x) => x.user === u)) people.push({ user: u, cores: 0, rss: 0, count: 0 });
  const gpus = list(n.gpus), seesGpu = gpus.some((g) => known(g.procs));
  for (const g of gpus) for (const x of list(g.procs)) {                  // a person may hold a GPU without computing
    if (!x.user || isSystem(x)) continue;
    let p = people.find((k) => k.user === x.user);
    if (!p) people.push(p = { user: x.user, cores: 0, rss: 0, count: 0 });
    p.gpus = p.gpus || new Set(); p.gpus.add(g.index); p.gmem = (p.gmem || 0) + (x.mem || 0);
  }
  const gpuCell = (p) => (p.gpus ? L(`${[...p.gpus].join(', ')}번`, `no. ${[...p.gpus].join(', ')}`) + (p.gmem ? L(` (메모리 ${bytes(p.gmem)})`, ` (${bytes(p.gmem)} memory)`) : '') : L('안 씀', 'none'));
  const working = people.filter((p) => p.cores >= 0.05 || p.gpus).length;
  return card('people', title,
    h('p', { class: 'say' }, !people.length ? L('지금 이 서버를 쓰는 사람이 없습니다.', 'Nobody is using this server now.') : people.length === 1 ? (working ? L(`${people[0].user} 한 계정이 쓰고 있고, 지금 계산 중입니다.`, `Only ${people[0].user} is using it, and is computing now.`) : L(`${people[0].user} 한 계정의 프로그램이 열려 있지만, 지금 계산은 거의 하지 않습니다.`, `Only ${people[0].user} has programs open, and hardly anything is computing.`))
      : working === people.length ? L(`${people.length}개 계정이 쓰고 있고, 모두 지금 계산 중입니다.`, `${people.length} accounts are using it, all computing now.`) : working ? L(`${people.length}개 계정이 쓰고 있고, 그중 ${working}개 계정이 지금 계산 중입니다.`, `${people.length} accounts are using it; ${working} of them ${working === 1 ? 'is' : 'are'} computing now.`) : L(`${people.length}개 계정의 프로그램이 열려 있지만, 지금 계산은 거의 하지 않습니다.`, `${people.length} accounts have programs open, but hardly anything is computing.`)),
    people.length > 0 && table('people', [
      { id: 'user', label: t('user'), cell: (p) => person(p.user), cls: 'title' }, { id: 'cores', label: L('계산에 쓰는 양', 'Computing'), num: true, cell: (p) => coresWord(p.cores) },
      { id: 'rss', label: t('memory'), num: true, cell: (p) => L('약 ', 'about ') + bytes(p.rss) }, seesGpu && { id: 'gpu', label: 'GPU', val: (p) => (p.gpus ? p.gpus.size : 0), num: true, cell: gpuCell }, { id: 'count', label: L('프로그램 수', 'Programs'), num: true },
      { id: 'in', label: L('접속', 'Logged in'), val: (p) => (logged.has(p.user) ? 0 : 1), cell: (p) => (logged.has(p.user) ? L('접속 중', 'yes') : L('접속 안 함', 'no')) }].filter(Boolean), people, { key: (p) => p.user, sort: { col: 'cores', dir: -1 }, label: title }),
    system && h('p', { class: 'muted small' }, L(`이 밖에 시스템과 서비스 프로그램이 ${system.count}개 돌고 있습니다 (${coresWord(system.cores)}).`, `System and service accounts also run ${system.count} programs (${coresWord(system.cores)}).`)));
}
/* Who holds this GPU: one entry per person, however many programs. Empty string = nothing to say. */
function holders(g) {
  const by = new Map();
  for (const p of list(g.procs)) by.set(p.user || '?', (by.get(p.user || '?') || 0) + (p.mem || 0));
  return [...by].sort((a, b) => b[1] - a[1]).map(([u, m]) => (u === '?' ? L('누구인지 모름', 'unknown user') : u) + (m ? ' ' + bytes(m) : '')).join(', ');
}
function resourceSection(n) {
  const cpu = n.cpu || {}, mem = n.mem || {}, f = freeOf(n), gpus = list(n.gpus);
  const row = (name, v, cls, text) => h('div', { class: 'res' }, h('span', { class: 'res-name' }, name), meter(v, cls), h('b', null, pct(v, 0)), h('span', { class: 'res-text' }, text));
  return card('res', L('얼마나 쓰고 있나', 'How much is in use'),
    row('CPU', cpu.pct, '', known(f.cores) ? L(`코어 ${f.ncpu}개 중 약 ${f.cores}개 비어 있음`, `about ${f.cores} of ${f.ncpu} cores free`) : ''),
    row(t('memory'), mem.pct, level(mem.pct, 90, 95), known(f.mem) ? L(`${bytes(mem.total)} 중 ${bytes(f.mem)} 비어 있음`, `${bytes(f.mem)} of ${bytes(mem.total)} free`) : ''),
    gpus.map((g) => row('GPU ' + g.index, g.util, '', [gpuFree(g) ? L('비어 있음', 'free') : !known(g.util) ? L('상태 모름', 'state unknown') : g.util < 10 ? L('계산은 거의 안 하지만 메모리를 누가 쓰고 있음', 'hardly computing, but its memory is taken') : L('사용 중', 'in use'), known(g.mem_total) && L(`메모리 ${bytes(g.mem_total)} 중 ${bytes(g.mem_used)} 사용`, `${bytes(g.mem_used)} of ${bytes(g.mem_total)} memory used`), holders(g)].filter(Boolean).join(' · '))),
    gpus.length > 0 && h('p', { class: 'muted small' }, L('GPU 종류: ', 'GPU model: '), [...new Set(gpus.map((g) => g.name).filter(Boolean))].join(', ')));
}
function spaceTable(id, rows, withServer) {
  const cols = [{ id: 'left', label: L('남은 공간', 'Space left'), cls: 'title', val: (r) => fsLeft(r.f), cell: (r) => h('b', null, bytes(fsLeft(r.f))) },
    { id: 'where', label: L('저장 공간', 'Storage'), val: (r) => r.f.mount, cell: (r) => h('span', null, h('span', { class: 'mono' }, r.mounts.join(', ')), fsName(r.f.mount) && h('span', { class: 'muted' }, ' ' + fsName(r.f.mount)), diskRisk(r) && [' ', badge('bad', diskRisk(r) === 'yes' ? L('⚠ 디스크 이상', '⚠ disk failing') : L('⚠ 디스크 확인 필요', '⚠ check the disk'))], known(fillDays(r)) && h('span', { class: fillDays(r) <= 14 ? 'soon' : 'later' }, cap(inDays(fillDays(r))))) },
    { id: 'pct', label: t('usage'), num: true, val: (r) => r.f.pct, cell: (r) => h('span', { class: 'mcell' }, meter(r.f.pct, level(r.f.pct, 85, 95)), h('b', null, pct(r.f.pct, 0))) },
    { id: 'total', label: t('total'), num: true, val: (r) => r.f.total, cell: (r) => bytes(r.f.total) }];
  if (withServer) cols.splice(2, 0, { id: 'server', label: t('server'), val: (r) => label(r.nodes[0]), cell: (r) => (r.nodes.length > 1 ? L(`서버 ${r.nodes.length}대가 함께 씀`, `shared by ${r.nodes.length} servers`) : nodeLink(r.nodes[0])) });
  return table(id, cols, rows, { key: (r) => r.key, sort: { col: 'pct', dir: -1 }, label: L('저장 공간', 'Storage') });
}
function spaceTech(id, rows) {
  return fold(id, L('장치 이름과 시스템 영역 (기술 정보)', 'Device names and system areas (technical)'), table(id, [{ id: 'mount', label: L('위치', 'Mounted at'), val: (r) => r.f.mount, cell: (r) => r.f.mount, cls: 'mono title' }, { id: 'device', label: L('장치', 'Device'), val: (r) => r.f.device, cell: (r) => r.f.device || DASH, cls: 'mono' }, { id: 'type', label: L('형식', 'Type'), val: (r) => r.f.type, cell: (r) => r.f.type || DASH },
    { id: 'used', label: t('used'), num: true, val: (r) => r.f.pct, cell: (r) => bytes(r.f.used) + ' (' + pct(r.f.pct, 0) + ')' }, { id: 'total', label: t('total'), num: true, val: (r) => r.f.total, cell: (r) => bytes(r.f.total) }, { id: 'servers', label: t('server'), val: (r) => names(r.nodes), cell: (r) => r.nodes.map(label).join(', '), cls: 'wide' }], rows, { key: (r) => r.key, label: L('장치', 'Devices') }));
}
function spaceSection(n) {
  const rows = storageRows(nodes()).filter((r) => r.nodes.includes(n));
  return rows.length ? card('space', L('저장 공간이 얼마나 남았나', 'How much storage is left'), spaceTable('node-fs', rows.filter((r) => !isBoot(r.f.mount))), spaceTech('node-fs-t', rows)) : null;
}

function historySection(n, quiet) {
  const r = resource('hist:' + n.name + ':' + state.histRange, '/api/history?node=' + encodeURIComponent(n.name) + '&range=' + state.histRange, 60);
  const span = CHART_RANGES.find((x) => x[0] === state.histRange)[2], pts = r.data && list(r.data.points);
  if (pts && r.seen !== pts) { r.seen = pts; r.to = Math.max(state.snap.time || 0, pts.length ? pts[pts.length - 1].t : 0); }
  const has = (k) => pts.some((p) => known(p[k]));
  if (!state.histPicked && pts && state.histRange === '24h' && has('cpu') && r.to - pts.find((p) => known(p.cpu)).t < 5400) { state.histRange = '1h'; return historySection(n, quiet); }   // a new installation: a day would look empty
  if (quiet && state.histRange === '24h' && (!pts || !has('cpu') && !has('mem'))) return null;
  const live = n.state === 'up' ? { cpu: n.cpu.pct, mem: n.mem.pct, gpu: gpuAvg(n), temp: n.temp, rx: n.net.rx, tx: n.net.tx } : {};
  const chart = (id, title, series, extra) => lineChart(Object.assign({ live, id: n.name + state.histRange + id, title, points: pts, series: series.map((x, i) => ({ id: x[0], label: x[1], color: 's' + (i + 1) })), from: r.to - span, to: r.to }, extra));
  return h('section', { class: 'card', key: 'history' }, heading(L('지금까지 어땠나', 'How it has been'), h('span', { class: 'grow' }), segmented(t('range'), CHART_RANGES.map((x) => [x[0], t(x[1])]), state.histRange, (v) => { state.histRange = v; state.histPicked = true; render(); })),
    r.error && notice('bad', errorText(r.error)),
    !pts ? !r.error && empty(t('loading')) : !has('cpu') && !has('mem') ? empty(L('이 기간에 저장된 기록이 없습니다. 기록은 1분마다 쌓입니다.', 'Nothing was recorded in this period. A value is added every minute.')) : [
      chart('use', t('chartUse'), [['cpu', 'CPU'], ['mem', t('memory')]].concat(has('gpu') ? [['gpu', 'GPU']] : []), { max: 100, fmt: (v) => pct(v, 0), tick: (v) => v + '%' }),
      fold('more-charts', L('온도와 네트워크 그래프', 'Temperature and network graphs'), h('div', { class: 'charts' }, chart('temp', t('chartTemp'), [['temp', t('temp')]], { fmt: deg, tick: (v) => v + '°' }), chart('net', t('chartNet'), [['rx', t('rx')], ['tx', t('tx')]], { binary: true, fmt: rate, tick: (v) => bytes(v) })))]);
}

function programSection(n) {
  const r = procs(n), title = L('실행 중인 프로그램', 'Running programs');
  if (!r.data) return null;
  const find = state.procFilter.toLowerCase(), all = r.data.processes.filter((p) => state.procSystem || !(isSystem(p) || isKeeper(p))).filter((p) => !find || (p.comm + ' ' + p.user + ' ' + p.pid).toLowerCase().includes(find));
  const cols = [{ id: 'comm', label: L('프로그램', 'Program'), cls: 'title', cell: (p) => [h('span', { class: 'mono' }, p.comm), h('span', { class: 'muted small' }, L(` 번호 ${p.pid}`, ` no. ${p.pid}`))] },
    { id: 'user', label: t('user'), cell: (p) => person(p.user) }, { id: 'cpu', label: L('계산에 쓰는 양', 'Computing'), num: true, cell: (p) => coresWord(known(p.cpu) ? p.cpu / 100 : null) }, { id: 'rss', label: t('memory'), num: true, cell: (p) => bytes(p.rss) }];
  if (canAct()) cols.push({ id: 'act', label: '', nosort: true, cell: (p) => (p.pid <= 1 ? '' : isSystem(p) || isKeeper(p) ? button(L('시스템 프로그램', 'System program'), () => killDialog(n, p, true), 'link quiet-link') : button(L('끝내기', 'End'), () => killDialog(n, p, false), 'danger-line', { 'aria-label': L(`${p.comm} ${p.pid} 끝내기`, `End ${p.comm} ${p.pid}`) })) });
  const limit = state.procAll ? 300 : 10;
  return card('procs', title,
    h('div', { class: 'bar' }, searchBox('proc-find', state.procFilter, (v) => { state.procFilter = v; }, '', L('프로그램이나 사용자 찾기', 'Find a program or user')), h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: state.procSystem, onchange: (e) => { state.procSystem = e.target.checked; render(); } }), L('시스템 프로그램도 보기', 'Include system programs'))),
    all.length ? table('procs', cols, all, { key: (p) => p.pid + '-' + p.start, limit, sort: { col: 'cpu', dir: -1 }, label: title }) : empty(L('보여 줄 프로그램이 없습니다.', 'No programs to show.')),
    all.length > 10 && h('p', { class: 'actions' }, h('span', { class: 'muted' }, L(`${all.length}개 중 ${Math.min(limit, all.length)}개 표시`, `${Math.min(limit, all.length)} of ${all.length} shown`)), button(state.procAll ? L('10개만 보기', 'Show only 10') : L('모두 보기', 'Show all'), () => { state.procAll = !state.procAll; render(); })));
}
function killDialog(n, p, system) {
  let signal = 'TERM';
  const key = 'proc:' + n.name, msg = h('div', { role: 'alert' }), yes = h('button', { type: 'submit', class: 'danger', disabled: system }, L('끝내기', 'End it'));
  const option = (v, name, desc) => h('label', { class: 'choice' }, h('input', { type: 'radio', name: 'signal', checked: v === 'TERM', onchange: () => { signal = v; } }), h('span', null, h('b', null, name), h('small', null, desc)));
  modal.open(h('form', { onsubmit: async (e) => {
    e.preventDefault();
    if (modal.busy || yes.disabled) return;
    modal.busy = true; yes.disabled = true;
    try {
      const res = await api('/api/nodes/' + encodeURIComponent(n.name) + '/kill', { pid: p.pid, start: p.start, signal }, { timeout: 40000 });
      if (res.ok === false) throw new ApiError('unknown', 200, res.message);
      modal.open(h('h2', null, L('끝내라는 요청을 보냈습니다', 'The request was sent')), h('p', null, L('목록에서 사라지면 끝난 것입니다. 조금 걸릴 수 있습니다.', 'It has ended when it disappears from the list. This can take a moment.')), h('div', { class: 'buttons' }, button(t('close'), () => modal.close(), null, { 'data-first': true })));
      reload(key);
    } catch (err) {
      if (!state.me) return;
      modal.busy = false; yes.disabled = false;
      msg.replaceChildren(notice('bad', err.code === 'network' || err.code === 'timeout' ? L('결과를 확인하지 못했습니다. 목록에서 사라졌는지 보고 다시 시도하세요.', 'The outcome is unknown. See whether it left the list before trying again.') : errorText(err)));
    }
  } },
  h('h2', null, system ? L('시스템 프로그램입니다', 'This is a system program') : L('이 프로그램을 끝낼까요?', 'End this program?')),
  h('p', null, isKeeper(p) ? L(`${p.user}의 접속이나 서비스를 관리하는 프로그램입니다. 끝내면 이 계정이 돌리는 서비스와 접속이 한꺼번에 꺼질 수 있습니다.`, `This manages the sessions or services of ${p.user}. Ending it can stop everything that account has running, services included.`) : system ? L('시스템이나 서비스가 돌리는 프로그램이라 끝내기 단추를 보이지 않습니다. 끝내면 접속이 끊기거나 서버가 멈출 수 있습니다.', 'The system or a service runs this, so there is no End button for it. Ending it may cut connections or stop the server.')
    : p.user === state.me.user ? L('내가 실행한 프로그램입니다. 저장하지 않은 내용은 사라집니다.', 'You started this program. Unsaved work in it is lost.') : L(`${p.user} 님이 실행한 프로그램입니다. 되도록 먼저 물어보세요. 저장하지 않은 내용은 사라집니다.`, `${p.user} started this program. Ask first if you can. Unsaved work in it is lost.`)),
  facts([[L('프로그램', 'Program'), p.comm], [t('user'), p.user], [t('server'), label(n)], [L('번호', 'Number'), p.pid]]),
  option('TERM', L('정상적으로 끝내기 (권장)', 'End it normally (recommended)'), L('프로그램이 정리할 시간을 줍니다.', 'The program gets time to clean up.')), option('KILL', L('강제로 끝내기', 'Force it to end'), L('정상적으로 끝나지 않을 때만 쓰세요.', 'Only if it does not end normally.')),
  system && h('label', { class: 'choice' }, h('input', { type: 'checkbox', onchange: (e) => { yes.disabled = !e.target.checked; } }), h('span', null, L('무슨 프로그램인지 알고 있고, 끝내야 할 이유가 있습니다.', 'I know what this program is and have a reason to end it.'))),
  msg, h('div', { class: 'buttons' }, button(t('cancel'), () => modal.close(), null, { 'data-first': true }), yes)));
}

const facts = (pairs) => h('dl', { class: 'facts' }, pairs.filter(Boolean).map(([k, v, tip]) => h('div', null, h('dt', null, k, tip && [' ', q(k, tip)]), h('dd', null, known(v) && v !== '' ? v : DASH))));
const raidBadge = (s) => badge({ ok: 'ok', degraded: 'bad', rebuilding: 'warn' }[s] || 'mute', { ok: L('정상', 'OK'), degraded: L('디스크 고장·빠짐', 'disk missing or failed'), rebuilding: L('복구 중', 'rebuilding') }[s] || s || DASH);
const healthBadge = (d) => badge({ ok: 'ok', failing: 'bad', warn: 'warn' }[d.health] || 'mute', { ok: L('정상', 'OK'), failing: L('고장 징후', 'failing'), warn: L('주의', 'watch') }[d.health] || L('모름', 'unknown'));
function diskPart(disks) {
  const title = L('디스크 건강', 'Disk health'), tip = L('디스크가 스스로 점검해 알려 주는 값(SMART)으로, 몇 시간마다 읽습니다. 정상이라고 나와도 갑자기 고장 날 수 있으니 백업은 따로 하세요. 쓴 수명은 SSD가 견딜 수 있는 쓰기 양 가운데 이미 쓴 비율입니다.', 'What the disks report about themselves (SMART), read every few hours. A disk can fail even when this says OK, so keep backups. Wear is the share of the writes an SSD is made for that has been used.');
  return h('div', { class: 'tech' }, h('h3', null, title, ' ', q(title, tip)), h('ul', { class: 'plain-list disks' }, disks.map((d) => h('li', null, h('span', null, h('b', null, d.name), d.model && h('span', { class: 'muted' }, ' ' + d.model), h('span', { class: 'small disk-more' }, [known(d.temp) && deg(d.temp), known(d.wear_pct) && L(`쓴 수명 ${pct(d.wear_pct, 0)}`, `${pct(d.wear_pct, 0)} worn`), known(d.hours) && L(`켜져 있던 시간 ${d.hours >= 8766 ? (d.hours / 8766).toFixed(1) + '년' : Math.round(d.hours / 24) + '일'}`, `on for ${d.hours >= 8766 ? (d.hours / 8766).toFixed(1) + ' years' : Math.round(d.hours / 24) + ' days'}`)].filter(Boolean).join(' · '))), healthBadge(d)))));
}
function technical(n) {
  const s = n.system || {}, cpu = n.cpu || {}, mem = n.mem || {}, net = n.net || {}, io = n.io || {}, cores = list(cpu.cores), up = n.state === 'up';
  const part = (title, tip, ...body) => h('div', { class: 'tech' }, h('h3', null, title, tip && [' ', q(title, tip)]), ...body), rows = (a) => h('ul', { class: 'plain-list' }, a);
  return h('section', { class: 'card', key: 'card-tech' }, fold('tech', up ? L('기술 정보 (온도, 네트워크, 디스크, 시스템)', 'Technical details (temperature, network, disks, system)') : L('기술 정보', 'Technical details'),
    h('div', { class: 'two' },
      part(L('시스템', 'System'), null, facts([[L('운영체제', 'Operating system'), s.os], [L('커널', 'Kernel'), s.kernel], [L('CPU 종류', 'CPU model'), s.cpu_model], [L('코어 수', 'Cores'), s.ncpu], [L('주소', 'Address'), n.address], up && [t('uptime'), duration(s.uptime)],
        up && [t('load'), list(n.load).map((v) => num(v, 1)).join(' / '), L('1분·5분·15분 평균. ', '1, 5 and 15 minute average. ') + t('loadTip')], up && [L('디스크 기다린 시간', 'Waiting for disks'), pct(cpu.iowait), L('CPU가 디스크를 기다리느라 쉰 시간의 비율(iowait)입니다. 높으면 디스크가 느린 것일 수 있습니다.', 'Share of time the CPU sat waiting for disks (iowait). High values may mean slow disks.')],
        up && [L('스왑', 'Swap'), mem.swap_total === 0 ? t('none') : bytes(mem.swap_used) + ' / ' + bytes(mem.swap_total), L('메모리가 모자랄 때 대신 쓰는 디스크 공간입니다. 예전에 밀려난 내용이 남아 있을 수 있어, 차 있다고 꼭 문제는 아닙니다.', 'Disk space used when memory runs short. It may hold old contents, so a full one is not always a problem.')]])),
      up && part(t('network'), null, h('p', null, t('rx'), ' ', h('b', null, rate(net.rx)), ' · ', t('tx'), ' ', h('b', null, rate(net.tx))), rows(list(net.ifaces).map((x) => h('li', null, h('span', null, x.name), h('span', null, rate(x.rx) + ' / ' + rate(x.tx) + (known(x.speed) ? ' · ' + (x.speed >= 1000 ? x.speed / 1000 + ' Gb/s' : x.speed + ' Mb/s') : '')))))),
      up && part(L('디스크가 일한 양', 'Disk activity'), null, h('p', null, t('read'), ' ', h('b', null, rate(io.read)), ' · ', t('write'), ' ', h('b', null, rate(io.write)))),
      up && list(n.raid).length > 0 && part('RAID', L('디스크 여러 개를 묶어, 하나가 고장 나도 자료를 쓸 수 있게 하는 구성입니다. 백업을 대신하지는 않습니다.', 'Several disks combined so that one may fail. It does not replace a backup.'), rows(n.raid.map((r) => h('li', null, h('span', null, r.name), raidBadge(r.state))))),
      up && list(n.disks).length > 0 && diskPart(n.disks),
      up && list(n.temps).length > 0 && part(t('temp'), null, h('ul', { class: 'plain-list long', tabindex: n.temps.length > 8 ? '0' : null }, n.temps.map((x) => h('li', null, h('span', null, x.label), h('b', null, deg(x.c)))))),
      up && list(n.failed_units).length > 0 && part(L('오류로 멈춘 서비스', 'Services that failed'), L('운영체제가 뒤에서 돌리는 프로그램 중 오류로 멈춘 것입니다. 당장 문제가 아닐 수도 있습니다.', 'Background programs that stopped with an error. This may not be a problem right now.'), rows(n.failed_units.map((u) => h('li', { class: 'mono' }, u))))),
    up && cores.length > 0 && part(L('코어별 사용률', 'Use per core'), null, h('div', { class: 'cores', role: 'img', 'aria-label': cores.map((c) => pct(c, 0)).join(', ') }, cores.map((c, i) => h('span', { tip: L(`코어 ${i}: ${pct(c, 0)}`, `Core ${i}: ${pct(c, 0)}`) }, h('i', { style: { height: Math.max(0, Math.min(100, c || 0)) + '%' } })))))));
}

/* ---------- problems and storage ---------- */
function problemsTab() {
  if (!state.snap) return waiting();
  const all = openProblems(), setup = allProblems().filter((p) => p.level === 'setup' && !p.maint), maint = nodes().filter((n) => n.maintenance), admin = isAdmin(), wait = nodes().filter((n) => statusOf(n).id === 'wait'), now = all.filter((p) => p.urgency === 0).length, k = all.length;
  const failed = nodes().filter((n) => list(n.failed_units).length), rows = storageRows(nodes());
  const when = [L('지금', 'Now'), L('오늘 안에', 'Today'), L('이번 주 안에', 'This week')];
  const setupLine = setup.length > 0 && h('p', null, L(`${k ? '이 밖에 ' : ''}설정 전인 서버가 ${setup.length}대 있습니다.`, `${k ? 'Besides that, not' : 'Not'} set up yet: ${setup.length} ${setup.length === 1 ? 'server' : 'servers'}.`));
  return [
    passwordAlarms(),
    k ? banner(now ? 'bad' : 'warn', '!', L(`문제가 모두 ${k}건 있습니다.`, `${k} ${k === 1 ? 'problem' : 'problems'} in total.`) + ' ' + (now ? (now === k ? L('지금 처리해야 합니다.', 'Act now.') : L(`그중 ${now}건은 지금 처리해야 합니다.`, `${now} of them ${now === 1 ? 'needs' : 'need'} action now.`)) : L('지금 당장 급한 것은 없습니다.', 'None is urgent right now.')), k > 1 && h('p', null, L('급한 것부터 순서대로 보여 줍니다.', 'Most urgent first.')), setupLine, contactLine())
      : banner('ok', '✓', L('지금 알려진 문제가 없습니다.', 'There are no known problems.'), setupLine, wait.length > 0 && h('p', null, L(`${wait.length}대는 아직 확인하는 중입니다.`, `${wait.length} are still being checked.`))),
    when.map((title, u) => { const some = all.filter((p) => p.urgency === u); return some.length > 0 && h('section', { key: 'u' + u, class: 'urgency' }, h('h2', null, title), some.map(problemCard)); }),
    maint.length > 0 && h('section', { key: 'u-maint', class: 'urgency' }, h('h2', null, L('점검 중인 서버', 'Servers under maintenance')), h('p', { class: 'muted' }, L('일부러 손보는 중이라 문제로 세지 않고, 알림도 보내지 않습니다.', 'Being worked on, so not counted as problems and not notified.')), maint.map(maintCard)),
    setup.length > 0 && h('section', { key: 'u-setup', class: 'urgency' }, h('h2', null, L('설정 전인 서버', 'Servers not set up yet')), setup.map(problemCard)),
    card('storage', L('저장 공간이 얼마나 남았나', 'How much storage is left'), rows.length ? [spaceTable('all-fs', rows.filter((r) => (single() ? !isBoot(r.f.mount) : !isSystemFs(r.f.mount) || r.f.pct >= 85)), !single()), h('p', { class: 'muted small' }, !single() && L('여러 서버가 함께 쓰는 공간은 한 줄로 보여 줍니다. 여유 있는 시스템용 공간은 아래 기술 정보에 있습니다. ', 'Storage shared by several servers is shown once. System areas with enough room are under the technical details below. '), L('1인당 사용 한도는 나오지 않습니다.', 'Personal limits are not shown.')), spaceTech('all-fs-t', rows)] : empty(L('연결된 서버가 없어 알 수 없습니다.', 'Unknown, because no server is connected.'))),
    pastCard(), checksEmpty(),
    admin && failed.length > 0 && h('section', { class: 'card', key: 'card-failed' }, fold('failed', L(`참고: 오류로 멈춘 서비스가 있는 서버 ${failed.length}대 (기술 정보)`, `For reference: servers with failed services: ${failed.length} (technical)`), h('p', null, L('운영체제가 뒤에서 돌리는 프로그램 중 오류로 멈춘 것입니다. 급하지 않을 수 있으니 이름을 보고 판단하세요.', 'Background programs that stopped with an error. They may not matter; judge by the name.')), h('ul', { class: 'plain-list' }, failed.map((n) => h('li', null, nodeLink(n), h('span', { class: 'mono' }, n.failed_units.join(', ')))))))];
}
function problemCard(p) {
  const admin = isAdmin(), power = ['off', 'silent', 'gone'].includes(p.kind), tr = trackWords(p.n);
  return h('article', { class: 'problem ' + p.level, key: 'p-' + p.kind + p.n.name + (p.a || '') },
    h('h3', null, h('span', { 'aria-hidden': 'true' }, STATUS[p.level][1] + ' '), p.shared ? L(`함께 쓰는 저장 공간 ${p.row.f.mount}`, `Shared storage ${p.row.f.mount}`) : label(p.n), ' — ', p.short(p)),
    h('p', null, p.what(p), p.shared && L(` 서버 ${p.row.nodes.length}대가 함께 쓰는 공간입니다.`, ` ${p.row.nodes.length} servers share it.`)),
    tr && h('p', null, h('b', null, tr.text)),
    h('p', { class: 'todo-title' }, L('할 일', 'What to do')), h('ol', { class: 'bullets' }, p.todo(admin, p).map((x) => h('li', null, x))), eventLines(p),
    h('p', { class: 'actions' }, ackButton(p), closeButton(p), !p.shared && !p.check && !single() && button(L('이 서버 보기', 'Open this server'), () => go('problems', p.n.name)), admin && p.kind === 'off' && button(L('활동 기록 보기', 'Open the activity list'), () => go('history')), admin && power && button(L('전원 관리로 가기', 'Go to power'), () => goPower(p.n.name)), admin && power && terminalLink(p.n), !p.shared && !p.check && maintButtons([p.n]), admin && p.kind === 'setup' && button(L('서버 추가로 가기', 'Go to Add a server'), () => go('add'))));
}
