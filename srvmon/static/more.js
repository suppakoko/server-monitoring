'use strict';
/* Jobs, usage, activity, adding a server, help. */

/* ---------- jobs ---------- */
function jobsTab() {
  const r = jobsData();
  if (!r.data) return r.error ? notice('bad', errorText(r.error)) : empty(t('loading'));
  const d = r.data, jobs = list(d.jobs);
  if (!d.scheduler && !d.error) return banner('info', 'i', L('작업을 줄 세워 돌리는 프로그램이 없습니다.', 'There is no program that queues jobs here.'), h('p', null, L('Slurm이나 PBS 같은 작업 관리 프로그램을 설치하면 여기에 작업이 나타납니다. 없어도 다른 기능은 모두 쓸 수 있습니다.', 'With a job scheduler such as Slurm or PBS, jobs would be listed here. Everything else works without one.')));
  const mine = jobs.filter((j) => j.user === state.me.user), find = state.jobFilter.toLowerCase(), rest = jobs.filter((j) => j.user !== state.me.user && (!find || [j.id, j.name, j.user, j.queue, j.nodes].join(' ').toLowerCase().includes(find)));
  const count = (k) => mine.filter((j) => jobState(j.state)[0] === k).length, run = count('run'), wait = count('wait');
  return [r.error && notice('bad', errorText(r.error)), d.error && notice('bad', L('작업 목록을 가져오지 못했습니다. ', 'The job list could not be read. ') + srv(d.error)),
    !d.error && banner('info', 'i', !mine.length ? L('내 작업이 없습니다.', 'You have no jobs.') : L(`내 작업 ${mine.length}개 중 ${run}개가 실행 중이고, ${wait}개는 아직 시작 전입니다.`, `Of your ${mine.length} jobs, ${run} are running and ${wait} have not started yet.`), wait > 0 && h('p', null, L('시작 전인 작업은 자리가 나면 자동으로 시작됩니다.', 'Waiting jobs start by themselves when there is room.'))),
    mine.length > 0 && card('mine', L('내 작업', 'My jobs'), jobTable('my-jobs', mine)),
    !d.error && card('others', L('다른 사람의 작업', 'Jobs of others'), jobs.length - mine.length > 10 && searchBox('job-find', state.jobFilter, (v) => { state.jobFilter = v; }, '', L('작업이나 사용자 찾기', 'Find a job or user')), rest.length ? jobTable('jobs', rest, true) : empty(L('없습니다.', 'None.')))];
}
function jobTable(id, rows, who) {
  return table(id, [{ id: 'name', label: L('작업 이름', 'Job'), cls: 'title', cell: (j) => [h('b', null, j.name || DASH), h('span', { class: 'muted small' }, L(` 번호 ${j.id}`, ` no. ${j.id}`))] }, who && { id: 'user', label: t('user') },
    { id: 'state', label: t('state'), val: (j) => ['run', 'end', 'wait', 'hold', 'fail', 'done'].indexOf(jobState(j.state)[0]), cell: (j) => { const [k, x] = jobState(j.state); return badge({ run: 'ok', fail: 'bad', hold: 'warn' }[k] || 'mute', x); } },
    { id: 'nodes', label: L('실행되는 서버', 'Runs on'), val: (j) => String(j.nodes || ''), cell: (j) => { const hosts = expandHosts(j.nodes), known2 = hosts.map((x) => [x, nodes().find((n) => isHost(n, x))]); return hosts.length ? known2.slice(0, 8).map(([x, n], i) => [i > 0 && ', ', n ? nodeLink(n) : x]).concat(hosts.length > 8 ? L(` 외 ${hosts.length - 8}대`, ` and ${hosts.length - 8} more`) : []) : L('아직 정해지지 않음', 'not decided yet'); } },
    { id: 'cores', label: t('cores'), num: true }, { id: 'elapsed', label: L('지난 시간', 'Running for'), num: true, val: (j) => seconds(j.elapsed), cell: (j) => (jobState(j.state)[0] === 'wait' ? DASH : duration(seconds(j.elapsed))) }].filter(Boolean), rows, { key: (j) => j.id, sort: { col: 'state', dir: 1 }, label: t('jobs') });
}

/* ---------- usage ---------- */
const day = (epoch) => { const d = new Date(epoch * 1000); return L(`${d.getFullYear()}년 ${d.getMonth() + 1}월 ${d.getDate()}일`, d.getFullYear() + '-' + two(d.getMonth() + 1) + '-' + two(d.getDate())); };
const gpuHourWords = () => L('GPU·시간: GPU 1개를 1시간 차지하고 있으면 1입니다. 프로그램이 쉬고 있어도 차지한 시간은 들어가고, 한 GPU를 여럿이 쓰면 나눠 셉니다.', 'GPU-hours: holding one GPU with a program for one hour is 1, even if the program is idle. People sharing a GPU share its time.');
function usageTab() {
  if (state.noMonths && /month/.test(state.usageRange)) state.usageRange = '30d';
  const key = 'report:' + state.usageRange, r = resource(key, '/api/report?range=' + state.usageRange, 300);
  if (r.error && r.error.code === 'bad_request' && /month/.test(state.usageRange)) { state.noMonths = true; return usageTab(); }
  const ranges = [['this_month', L('이번 달', 'This month')], ['last_month', L('지난달', 'Last month')], ['7d', L('최근 7일', 'Last 7 days')], ['30d', L('최근 30일', 'Last 30 days')]].filter((x) => !state.noMonths || !/month/.test(x[0]));
  const top = h('div', { class: 'bar', key: 'bar' }, segmented(t('range'), ranges, state.usageRange, (v) => { state.usageRange = v; render(); }), button(r.busy ? t('loading') : t('refresh'), () => reload(key), null, { disabled: r.busy }));
  const d = r.data;
  if (!d) return [top, r.error ? notice('bad', errorText(r.error)) : empty(t('loading'))];
  const late = known(d.data_from) && known(d.from) && d.data_from > d.from, nothing = d.data_from === null || (late && d.data_from >= d.to) || (!list(d.nodes).length && !list(d.users).length);
  if (nothing) return [top, banner('info', 'i', L('이 기간의 기록이 없습니다.', 'There are no records for this period.'), h('p', null, known(d.data_from) ? L(`기록은 ${day(d.data_from)}부터 있습니다.`, `Records start on ${day(d.data_from)}.`) : L('기록은 1분마다 쌓입니다. 조금 뒤에 다시 보세요.', 'A value is recorded every minute. Come back a little later.')))];
  const users = d.users.filter((u) => !isSystem(u)), system = sum(d.users.filter(isSystem).map((u) => u.core_hours)), all = sum(users.map((u) => u.core_hours)), me = users.find((u) => u.user === state.me.user), gpu = users.some((u) => known(u.gpu_hours)), noGpu = d.users.some((u) => 'gpu_hours' in u) ? ['이 기간에 GPU를 쓴 기록은 없습니다.', 'There is no record of GPU use in this period.'] : ['GPU 사용량은 포함되지 않습니다.', 'GPU use is not included.'], gpuAll = sum(users.map((u) => u.gpu_hours || 0)), hours = (v) => num(v, v < 100 ? 1 : 0);
  const avg = (k) => { const x = d.nodes.filter((n) => known(n[k]) && n.samples); return x.length ? sum(x.map((n) => n[k] * n.samples)) / sum(x.map((n) => n.samples)) : null; };
  const from = late ? d.data_from : d.from, period = known(from) && known(d.to) ? day(from) + ' ~ ' + day(d.to - 1) : ranges.find((x) => x[0] === state.usageRange)[1];
  const text = L(`${period} 서버 사용 요약. 서버 ${d.nodes.length}대의 평균 CPU 사용률은 ${pct(avg('cpu_avg'), 0)}, 평균 메모리 사용률은 ${pct(avg('mem_avg'), 0)}였습니다. 사용자 ${users.length}명이 모두 ${hours(all)} 코어·시간을 썼습니다(시스템·서비스 계정 제외, 코어 1개를 1시간 쓰면 1). GPU 사용량은 포함되지 않았으며, 짧게 끝난 프로그램은 일부 빠질 수 있습니다.`.replace('GPU 사용량은 포함되지 않았으며,', gpu ? `GPU는 모두 ${hours(gpuAll)} GPU·시간을 썼습니다(GPU 1개를 1시간 쓰면 1).` : noGpu[0]),
    `Server use, ${period}. Across ${d.nodes.length} ${d.nodes.length === 1 ? 'server' : 'servers'}, average CPU use was ${pct(avg('cpu_avg'), 0)} and average memory use ${pct(avg('mem_avg'), 0)}. ${users.length} ${users.length === 1 ? 'user' : 'users'} used ${hours(all)} core-hours in total (system and service accounts excluded; one core for one hour is 1). GPU use is not included, and very short programs may be partly missing.`.replace('GPU use is not included, and very', gpu ? `GPUs were used for ${hours(gpuAll)} GPU-hours (one GPU for one hour is 1). Very` : noGpu[1] + ' Very'));
  const tag = state.usageRange + '-' + clock(Date.now() / 1000).slice(0, 10), gb = (v) => (known(v) ? (v / 1073741824).toFixed(2) : ''), fix = (v, k) => (known(v) ? Number(v).toFixed(k) : '');
  return [top, r.error && notice('bad', errorText(r.error)),
    banner('info', 'i', me ? L(`나는 ${hours(me.core_hours)} 코어·시간${gpu ? `과 ${hours(me.gpu_hours || 0)} GPU·시간` : ''}을 썼습니다.`, `You used ${hours(me.core_hours)} core-hours${gpu ? ` and ${hours(me.gpu_hours || 0)} GPU-hours` : ''}.`) : L('이 기간에 내가 쓴 기록이 없습니다.', 'There is no record of use by you in this period.'),
      me && all > 0 && h('p', null, L(`모든 사용자가 쓴 코어·시간의 ${pct(100 * me.core_hours / all)}입니다.`, `That is ${pct(100 * me.core_hours / all)} of the core-hours of all users.`)),
      h('p', { class: 'small' }, period, '. ', late && L(`${day(d.data_from)}부터의 기록만 있습니다. `, `Records exist only from ${day(d.data_from)}. `), L('코어·시간: 코어 1개를 1시간 쓰면 1입니다. 코어 8개를 2시간 쓰면 16입니다. ', 'Core-hours: one core used for one hour is 1; eight cores for two hours is 16. '), gpu ? gpuHourWords() : L(...noGpu))),
    isAdmin() && card('summary', L('보고서에 붙여 넣을 요약', 'Summary for a report'), h('p', { class: 'quote' }, text), h('p', { class: 'actions' }, copyButton(text))),
    card('users', L('사용자별', 'By user'), users.length ? table('usage-users', [{ id: 'user', label: t('user'), cls: 'title', cell: (u) => person(u.user) }, { id: 'core_hours', label: L('쓴 양 (코어·시간)', 'Used (core-hours)'), num: true, cell: (u) => hours(u.core_hours) }, { id: 'share', label: L('비율', 'Share'), num: true, val: (u) => u.core_hours, cell: (u) => meterCell(all ? 100 * u.core_hours / all : null) }, gpu && { id: 'gpu_hours', label: L('GPU (GPU·시간)', 'GPU (GPU-hours)'), num: true, cell: (u) => (known(u.gpu_hours) ? hours(u.gpu_hours) : DASH) }].filter(Boolean), users, { key: (u) => u.user, sort: { col: 'core_hours', dir: -1 }, label: L('사용자별', 'By user') }) : empty(L('기록이 없습니다.', 'No records.')),
      system > 0 && h('p', { class: 'muted small' }, L(`시스템·서비스 계정이 쓴 ${hours(system)} 코어·시간은 뺐습니다. 짧게 끝난 프로그램은 일부 빠질 수 있어 실제보다 적을 수 있습니다.`, `${hours(system)} core-hours of system and service accounts are left out. Very short programs may be partly missing, so real use can be higher.`)),
      users.length > 0 && h('p', { class: 'actions' }, button(L('엑셀용 파일 받기 (CSV)', 'Download for Excel (CSV)'), () => downloadCsv('usage-users-' + tag + '.csv', [[t('user'), L('쓴 양(코어·시간)', 'Core-hours')].concat(gpu ? [L('GPU·시간', 'GPU-hours')] : [])].concat(d.users.map((u) => [u.user, fix(u.core_hours, 2)].concat(gpu ? [fix(u.gpu_hours, 2)] : []))))))),
    card('servers', L('서버별', 'By server'), table('usage-servers', [{ id: 'node', label: t('server'), cls: 'title', cell: (n) => nameOf(n.node) }, { id: 'cpu_avg', label: L('CPU 평균', 'CPU average'), num: true, cell: (n) => meterCell(n.cpu_avg) }, { id: 'cpu_max', label: L('CPU 최고', 'CPU highest'), num: true, cell: (n) => pct(n.cpu_max, 0) }, { id: 'mem_avg', label: L('메모리 평균', 'Memory average'), num: true, cell: (n) => meterCell(n.mem_avg) }, { id: 'mem_max', label: L('메모리 최고', 'Memory highest'), num: true, cell: (n) => pct(n.mem_max, 0) },
      { id: 'up_pct', label: L('연결된 시간', 'Connected'), tip: L('이 기간에 확인한 횟수 중 서버가 응답한 비율입니다.', 'Share of the checks in this period that the server answered.'), num: true, cell: (n) => pct(n.up_pct, 1) }], d.nodes, { key: (n) => n.node, label: L('서버별', 'By server') }),
      h('p', { class: 'actions' }, button(L('엑셀용 파일 받기 (CSV)', 'Download for Excel (CSV)'), () => downloadCsv('usage-servers-' + tag + '.csv', [[t('server'), L('CPU 평균(%)', 'CPU average (%)'), L('CPU 최고(%)', 'CPU highest (%)'), L('메모리 평균(%)', 'Memory average (%)'), L('메모리 최고(%)', 'Memory highest (%)'), L('네트워크로 받은 양(GB)', 'Network received (GB)'), L('네트워크로 보낸 양(GB)', 'Network sent (GB)'), L('연결된 시간(%)', 'Connected (%)')]]
        .concat(d.nodes.map((n) => [n.node, fix(n.cpu_avg, 1), fix(n.cpu_max, 1), fix(n.mem_avg, 1), fix(n.mem_max, 1), gb(n.rx_bytes), gb(n.tx_bytes), fix(n.up_pct, 1)]))))))];
}

/* ---------- activity ---------- */
const POWER_WORDS = { on: () => L('켜기', 'switch on'), shutdown: () => L('종료', 'shut down'), reboot: () => L('재시작', 'restart'), off: () => L('강제 끄기', 'force off'), reset: () => L('강제 재시작', 'force restart') };
/* The log has one line per request and per server; people think of one action. */
function activities(entries) {
  const out = [], results = [];
  for (const e of entries) {                                  // newest first
    const text = String(e.result || ''), power = !!POWER_WORDS[e.action], time = typeof e.time === 'number' ? e.time : Date.parse(e.time) / 1000;
    const outcome = /^ok/.test(text) ? 'ok' : /^failed/.test(text) ? 'failed' : /^refused/.test(text) ? 'refused' : text === 'requested' ? 'requested' : 'other';
    const servers = String(e.target || '').split(',').filter(Boolean);
    if (power && outcome === 'requested') {
      const done = results.find((x) => !x.used && x.user === e.user && x.action === e.action && x.node === servers[0] && x.time - time >= 0 && x.time - time < 900);
      if (done) { done.used = true; continue; }
    }
    if (power && (outcome === 'ok' || outcome === 'failed')) results.push({ user: e.user, action: e.action, node: servers[0], time });
    const why = outcome === 'failed' ? srv(text.replace(/^failed: ?/, '')) : '';
    const last = out[out.length - 1];
    if (power && last && last.power && last.user === e.user && last.action === e.action && last.outcome === outcome && last.why === why && last.time - time < 120 && !servers.some((x) => last.servers.includes(x))) { last.servers.unshift(...servers); continue; }
    out.push({ time, user: e.user, ip: e.ip, action: e.action, power, outcome, why, servers, raw: text, target: e.target });
  }
  return out;
}
/* Why somebody lost the rights or was signed out, in the server's words -> ours */
function rightsWhy(text) {
  const late = /^the account could not be checked for (\d+) minutes$/.exec(text);
  if (late) return L(`계정을 ${late[1]}분 동안 확인할 수 없었음`, `the account could not be checked for ${late[1]} minutes`);
  return { 'the account does not exist any more': L('계정이 없어짐', 'the account no longer exists'), 'the account is locked or expired': L('계정이 잠겼거나 기한이 끝남', 'the account is locked or has expired'), 'another account has this name now': L('같은 이름의 다른 계정으로 바뀜', 'another account has this name now'),
    'not in allow_groups any more': L('이 화면을 쓸 수 있는 그룹에서 빠짐', 'no longer in a group that may use these pages'), 'not in admin_groups': L('관리자 그룹에서 빠짐', 'not in an administrator group') }[text] || text;
}
function activityText(a) {
  const ref = { bad_password: L('비밀번호가 틀려 실행하지 않음', 'not run, wrong password'), bad_credentials: L('비밀번호나 계정이 맞지 않음', 'wrong account or password'), locked: L('여러 번 틀려 잠김', 'locked after several failures'), confirm_required: L('메인 서버 이름을 확인하지 않아 실행하지 않음', 'not run, main server not confirmed'), forbidden: L('권한이 없어 실행하지 않음', 'not run, no permission'), read_only: L('외부 접속이라 실행하지 않음', 'not run, connected from outside'), otp_required: L('비밀번호는 맞고, 6자리 숫자를 묻는 단계', 'password right, code asked for'), otp_not_set_up: L('비밀번호는 맞지만 2단계 로그인 미등록', 'password right, two-step sign-in not set up'), unknown_event: L('이미 끝난 문제', 'already over'), unknown_node: L('없는 서버라 실행하지 않음', 'not run, unknown server') }[a.raw.replace(/^refused: ?/, '')] || L('실행하지 않음', 'not run');
  const end = { ok: L('명령 전달됨', 'command accepted'), failed: (outcomeOf(a.raw.replace(/^failed: ?/, '')) === 'untouched' ? L('전달 안 됨', 'not delivered') : L('전달됐는지 모름', 'not confirmed')) + (a.why ? ': ' + a.why : ''), refused: ref, requested: L('결과 기록 없음', 'no result recorded'), other: a.raw }[a.outcome];
  const who = a.user === '(unknown account)' ? h('b', null, L('누군가 없는 계정 이름으로 ', 'Somebody, with an account name that does not exist, ')) : h('b', null, a.user + L(' 님이 ', ' ')), on = h('b', null, a.servers.map(nameOf).join(', '));
  if (a.power) return [who, L([on, ' 서버 ', POWER_WORDS[a.action]()], [POWER_WORDS[a.action](), ': ', on]), ' · ', end];
  const kill = /^kill/.test(a.action) && /^(\S+) pid (\S+)/.exec(a.target || '');
  if (kill) return [who, L(`${nameOf(kill[1])} 서버의 프로그램(번호 ${kill[2]}) 끝내기`, `end program no. ${kill[2]} on ${nameOf(kill[1])}`), ' · ', a.outcome === 'ok' ? L('요청 보냄', 'request sent') : end];
  if (a.action === 'login') return [who, a.outcome === 'ok' ? L('로그인', 'signed in') + (a.target === 'from outside' ? L(' (외부에서)', ' (from outside)') : '') : [L('로그인 실패 · ', 'failed to sign in · '), end]];
  if (a.action === 'maintenance') return [who, on, a.outcome !== 'ok' ? [L(' 점검 표시 · ', ' maintenance · '), end] : /ended/.test(a.raw) ? L(' 점검을 끝냄', ': maintenance ended') : L(' 점검 중으로 표시', ': marked as under maintenance')];
  if (a.action === 'rights') {
    const [, what, why] = /^ok: (signed out|not an administrator any more): (.*)$/.exec(a.raw) || [];
    return [h('b', null, a.user), ' · ', what === 'signed out' ? L('저절로 로그아웃됨', 'signed out automatically') : what ? L('관리자 권한이 해제됨', 'is no longer an administrator') : a.raw, why && ' · ' + rightsWhy(why)];
  }
  if (/^terminal (open|close|sign-in)$/.test(a.action)) {
    const open = a.action === 'terminal open', why = { exit: L('접속이 끝남', 'ended'), idle: L('오래 쓰지 않아 끊김', 'not used'), max_time: L('시간 한도', 'time limit'), signed_out: L('로그아웃', 'signed out'), off: L('기능 꺼짐', 'switched off'), error: L('오류', 'error'), closed: L('탭을 닫음', 'tab closed'), lost: L('연결 끊김', 'connection lost') };
    const [, node, rest] = /^(\S*)\s*(.*)$/.exec(a.target || '') || [], as = /^\(/.test(rest || '') ? '' : (rest || '').replace(/^as /, ''), unknown = rest === '(unknown account)', reason = (/^ok: (\w+)/.exec(a.raw) || [])[1];
    if (a.action === 'terminal sign-in') return [who, h('b', null, nameOf(node || '')), as ? L(` 서버의 터미널에 ${as} 계정으로 로그인`, `: signed in to the terminal as ${as}`) : L(' 서버의 터미널에 로그인', ': signed in to the terminal')];
    if (open && a.outcome === 'refused') return [who, h('b', null, nameOf(node || '')), L(' 서버의 터미널을 열려고 함 · ', ': tried to open a terminal · '), unknown ? L('그 서버에 없는 계정 이름이라 열지 않음', 'not opened, no such account on that server') : end];
    return [open ? who : h('b', null, a.user + ' · '), h('b', null, nameOf(node || '')), open ? L(' 서버의 터미널을 엶', ': opened a terminal') : L(' 서버의 터미널이 닫힘', ': terminal closed'), as && L(` (계정 ${as})`, ` (account ${as})`), !open && why[reason] ? ' · ' + why[reason] + (/nobody signed in/.test(a.raw) ? L(', 로그인하지 않음', ', nobody signed in') : '') : ''];
  }
  if (a.action === 'password alarm') return [h('b', null, '⚠ ' + a.user), L(` 계정: 비밀번호는 맞고 6자리 숫자는 여러 번 틀림 (${a.target === 'from outside' ? '외부' : '내부'}). 다른 사람이 비밀번호를 알고 있을 수 있음`, `: right password with wrong codes, several times (${a.target === 'from outside' ? 'from outside' : 'inside'}). Somebody else may know the password`)];
  if (a.action === 'close' && a.outcome === 'ok') { const m = /^(\S+) (.+)$/.exec(a.target || ''); if (m) return [who, h('b', null, nameOf(m[1])), L(' 문제를 처리 완료로 닫음 ', ': closed as done '), h('span', { class: 'muted' }, '(' + subjectWord(m[2]) + ')' + a.raw.replace(/^ok:?/, ' ·').replace(/ ·$/, ''))]; }
  if (a.action === 'ack') { const m = /^(\S+) (.+)$/.exec(a.target || ''); return [who, m && a.outcome === 'ok' ? [h('b', null, nameOf(m[1])), L(' 문제를 확인했다고 표시 ', ': marked as being on it '), h('span', { class: 'muted' }, '(' + subjectWord(m[2]) + ')')] : [L('문제 확인 표시 · ', 'mark a problem · '), end]]; }
  if (a.action === 'notify test') return [who, L('시험 알림 보내기 · ', 'sent a test notification · '), a.outcome === 'ok' ? a.raw.replace(/^ok: /, '').replace(/\b(mail|webhook|telegram)\b/g, (x) => channelName(x)).replace(/ delivered/g, L(' 전송됨', ' delivered')).replace(/ failed/g, L(' 실패', ' failed')) : a.outcome === 'refused' ? end : L('설정된 방법이 없음', 'nothing set up')];
  if (a.action === 'logout') return [who, L('로그아웃', 'signed out')];
  if (a.action === 'status') return [who, L('전원 상태 확인: ', 'checked the power state: '), on];
  return [who, a.action, ' ', a.target, ' · ', end];
}
/* "disk:/home" as the server names it -> words */
function subjectWord(key) {
  const [, a, b] = /^([^:]*):?(.*)$/.exec(key), w = { down: L('연결 안 됨', 'not connected'), mem: t('memory'), temp: t('temp'), gpu_temp: L('GPU 온도', 'GPU temperature'), disk: L('저장 공간', 'storage'), disk_forecast: L('곧 찰 저장 공간', 'storage filling up'), raid: 'RAID', smart: L('디스크 건강', 'disk health'), cert: L('보안 인증서', 'certificate'), cpu: 'CPU' }[a];
  return w ? w + (b ? ' ' + b : '') : key;
}
function dayWord(epoch) {
  const d = new Date(epoch * 1000), start = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime(), k = Math.round((start(new Date(serverNow() * 1000)) - start(d)) / 86400000);
  return k === 0 ? L('오늘', 'Today') : k === 1 ? L('어제', 'Yesterday') : day(epoch);
}
function historyTab() {
  const r = resource('audit', '/api/audit', 30), data = list(r.data && r.data.entries);
  const rows = activities(data).filter((a) => (state.auditAll || a.power || a.action === 'password alarm') && (!state.auditDay || dayWord(a.time) === L(...{ today: ['오늘', 'Today'], yesterday: ['어제', 'Yesterday'] }[state.auditDay])));
  const days = [];
  for (const a of rows) { const w = dayWord(a.time); if (!days.length || days[days.length - 1][0] !== w) days.push([w, []]); days[days.length - 1][1].push(a); }
  return [h('div', { class: 'intro', key: 'intro' }, h('h1', null, L('누가 무엇을 했나', 'Who did what')), h('p', { class: 'muted' }, L('이 화면에서 한 일만 나옵니다(최근 기록 200줄). 서버에서 직접 끄거나 정전으로 꺼진 것은 나오지 않습니다.', 'Only what was done on these pages (the latest 200 lines of the record). Switching off at the server itself or a power cut does not appear.'))),
    h('div', { class: 'bar', key: 'bar' }, segmented(L('종류', 'Kind'), [['power', L('전원 조작만', 'Power only')], ['all', t('all')]], state.auditAll ? 'all' : 'power', (v) => { state.auditAll = v === 'all'; render(); }), segmented(L('날짜', 'Day'), [['', L('모든 날', 'Any day')], ['today', L('오늘', 'Today')], ['yesterday', L('어제', 'Yesterday')]], state.auditDay, (v) => { state.auditDay = v; render(); })),
    r.error && notice('bad', errorText(r.error)),
    !r.data ? !r.error && empty(t('loading')) : !days.length ? empty(L('해당하는 기록이 없습니다.', 'No matching records.')) : days.map(([w, some]) => card('day-' + w, w, h('ul', { class: 'activity' }, some.map((a) => h('li', { class: a.outcome }, h('span', { class: 'time' }, clock(a.time, 'hm')), h('span', null, activityText(a), state.auditAll && a.ip && h('span', { class: 'muted small' }, L(` · 접속한 곳 ${a.ip}`, ` · from ${a.ip}`))))))))];
}

/* ---------- add a server ---------- */
const ADD_COMMAND = 'sudo /usr/local/bin/srvmonctl add-node';
function knownBefore() {            // names present when this page was first opened in this browser tab
  let v = null;
  try { v = JSON.parse(sessionStorage.getItem('srvmon.add') || 'null'); } catch (e) { /* ignore */ }
  if (!v && state.snap) { v = nodes().map((n) => n.name); try { sessionStorage.setItem('srvmon.add', JSON.stringify(v)); } catch (e) { /* private mode */ } }
  return v || [];
}
function addTab() {
  if (!state.snap) return waiting();
  const old = knownBefore(), fresh = nodes().filter((n) => !old.includes(n.name)), a = state.me.main_address || '';
  const address = a && !/^(localhost|127\.|::1|0\.0\.0\.0|\[::1\])/i.test(a) ? a : '', main = state.me.main_name || (nodes().find(isMain) || {}).name || '';
  const code = (text) => h('div', { class: 'code' }, h('code', { tabindex: '0' }, text), copyButton(text, L('복사', 'Copy')));
  const step = (k, title, ...body) => h('li', { class: 'step', key: 'step' + k }, h('h2', null, title), ...body);
  const qa = [[L('서버의 주소', 'Address of the server'), L('예: 192.0.2.11 — 그 서버에서 hostname -I 를 실행하면 나옵니다', 'e.g. 192.0.2.11 — running hostname -I on that server shows it')], [L('이름', 'Name'), L('예: n01 — 이 화면에 보일 짧은 이름 (영문, 숫자)', 'e.g. n01 — the short name shown here (letters, digits)')], [L('설명', 'Description'), L('예: 301호 GPU 서버 — 없으면 Enter', 'e.g. Room 301 GPU server — or just Enter')],
    [L('무엇까지 허용할지', 'What to allow'), L('1 = 보기 + 종료·재시작, 2 = 보기만', '1 = watch, shut down and restart; 2 = only watch')], [L('꺼진 서버 켜기 설정', 'Switching it on remotely'), L('잘 모르겠으면 그냥 Enter (나중에 해도 됩니다)', 'If unsure, just Enter (can be done later)')],
    ];
  const qa2 = [[L('지금 준비할까요?', 'Prepare it now?'), L('그냥 Enter (예)', 'just Enter (yes)')], [L('그 서버에서 쓰는 본인 계정', 'Your account on that server'), L('관리자 권한(sudo)을 쓸 수 있는 계정. 대괄호 안의 이름이 맞으면 Enter', 'one that may use administrator rights (sudo). Press Enter if the name in brackets is right')], [L('비밀번호 (두 번)', 'Password (twice)'), L('둘 다 연결할 서버의 비밀번호입니다. 처음은 접속용, 두 번째([sudo])는 관리자 권한용입니다', 'both times that of the server being connected: first to log in, then ([sudo]) for administrator rights')]];
  return [h('div', { class: 'intro', key: 'intro' }, h('h1', null, L('다른 서버를 이 화면에 연결하기', 'Connect another server to this page')), h('p', { class: 'muted' }, L('명령 하나를 실행하고, 물어보는 대로 답하면 됩니다.', 'Run one command and answer its questions.'))),
    fresh.length > 0 && h('section', { class: 'card', key: 'fresh' }, fresh.map((n) => { const s = statusOf(n); return h('div', { class: 'newcomer', key: 'new-' + n.name }, h('h2', null, n.state === 'up' ? L(`새 서버가 나타났습니다 ✓ ${label(n)}`, `A new server has appeared ✓ ${label(n)}`) : L(`${label(n)} 서버가 목록에 들어왔습니다. 아직 연결되지 않았습니다.`, `${label(n)} is on the list now, but not connected yet.`)),
      n.state === 'up' ? h('p', null, statusBadge(s), ' ', L('연결되었습니다. 이제 서버 현황에서 볼 수 있습니다.', 'It is connected and shown on the Servers page.')) : h('p', null, n.error ? srv(n.error) : L('첫 응답을 기다리는 중입니다.', 'Waiting for its first answer.'), ' ', L('터미널의 명령이 끝났는지 보세요. 끝났다면 같은 명령을 다시 실행해 이어서 할 수 있습니다.', 'See whether the command in the terminal has finished. If it has, run it again to continue.')), h('p', { class: 'actions' }, button(L('이 서버 보기', 'Open this server'), () => go('add', n.name)))); }),
      h('p', { class: 'actions' }, button(L('확인했습니다. 다른 서버도 추가하기', 'Got it. Add another one'), () => { sessionStorage.removeItem('srvmon.add'); render(); }))),
    h('ol', { class: 'steps', key: 'steps' },
      step(1, L('1. 준비할 것', '1. What you need'), h('ul', { class: 'bullets' }, h('li', null, L('연결할 서버의 주소 (그 서버는 켜져 있어야 합니다)', 'The address of the server to connect (it must be on)')), h('li', null, L('그 서버에서 관리자 권한(sudo)을 쓸 수 있는 계정과 비밀번호', 'An account with administrator rights (sudo) on that server, and its password')), h('li', null, L('메인 서버에서 관리자 권한을 쓸 수 있는 계정', 'An account with administrator rights on the main server')))),
      step(2, L('2. 메인 서버에서 이 명령을 실행하세요', '2. Run this command on the main server'), h('p', null, L('이 웹 화면이 아니라, 메인 서버', 'Not on this web page, but in a terminal (the black window where you type commands) on the main server'), main && [' (', h('b', null, main), address && address !== main && ', ' + address, ')'], L('의 터미널(명령을 글자로 입력하는 검은 창)에서 실행합니다.', '.')),
        address && [h('p', null, L('다른 컴퓨터에서 메인 서버의 터미널을 열려면:', 'To open a terminal on the main server from another computer:')), code('ssh ' + state.me.user + '@' + address), h('p', { class: 'muted' }, L('"Connection refused"가 나오면 이 서버가 다른 SSH 포트를 쓰는 것일 수 있습니다. 평소 접속할 때 쓰는 번호를 -p 2222 처럼 붙이세요.', 'If it says "Connection refused", this server may use another SSH port. Add the number you normally use, such as -p 2222.'))], h('p', null, L('root가 아니라 본인 계정으로 접속한 상태에서 이 명령을 붙여 넣으세요:', 'Logged in as yourself, not as root, paste this command:')), code(ADD_COMMAND)),
      step(3, L('3. 물어보는 것에 답하세요', '3. Answer the questions'), h('p', null, L('맨 처음 나오는 [sudo] password 는 메인 서버의 본인 비밀번호입니다. 입력해도 글자가 보이지 않는 것이 정상입니다. 대괄호 [ ] 안의 값이 맞으면 Enter만 누르면 됩니다.', 'The first "[sudo] password" is your own password on the main server. Nothing appears while you type; that is normal. If the value in brackets [ ] is right, just press Enter.')), facts(qa),
        h('div', { class: 'finger' }, h('h3', null, L('지문 비교: 정말 내 서버인지 확인', 'Comparing the fingerprint: is it really your server?')),
          h('p', null, L('지문은 서버마다 다른 고유 번호입니다. 처음 한 번 비교해 두면, 다른 컴퓨터가 내 서버인 척해도 속지 않습니다.', 'Every server has its own number, called a fingerprint. Comparing it once means no other computer can pretend to be your server.')),
          h('p', null, L('연결할 서버(메인 서버가 아닙니다)에 직접 연결된 키보드와 화면, 또는 예전부터 그 서버에 접속해 둔 터미널에서 이 명령을 실행하세요:', 'On the server being connected (not the main server), at its own keyboard and screen or in a terminal where you were already logged in to it, run:')),
          code('for k in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf $k; done'),
          h('p', null, L('여러 줄이 나옵니다. 그중 한 줄의 SHA256: 으로 시작하는 부분이, 메인 서버 터미널에 나온 지문과 끝까지 똑같은지 보세요.', 'Several lines appear. See whether the part starting with SHA256: in one of them is exactly the same, to the last character, as the fingerprint shown in the main server terminal.')),
          h('ul', { class: 'bullets' }, h('li', null, h('b', null, L('똑같으면 yes', 'The same: yes'))), h('li', null, h('b', null, L('다르거나 확인할 수 없으면 no', 'Different, or you cannot check: no')), L(' — 아무것도 바뀌지 않습니다. 나중에 같은 명령을 다시 실행하면 됩니다.', ' — nothing is changed. You can run the same command again later.')))),
        facts(qa2), h('p', null, L('"연결 성공"이 나오면 끝입니다. 로그인은 그대로 유지됩니다. 혹시 풀리면 다시 로그인하세요. 이 화면으로 돌아옵니다.', 'You are done when it says CONNECTED. You stay signed in. Should you be signed out, sign in again and you return to this page.'))),
      step(4, L('4. 여기에 나타나는지 확인하세요', '4. See it appear here'), fresh.length ? h('p', null, h('b', null, L('위에 나타났습니다.', 'It is shown above.'))) : h('p', { class: 'waiting', role: 'status' }, L('새 서버를 기다리는 중… 이 화면을 열어 두면 자동으로 알려 드립니다.', 'Waiting for a new server… Keep this page open and it will tell you.')))),
    card('trouble', L('잘 안 될 때', 'If it does not work'), [[L('"명령을 찾을 수 없음"이 나옵니다', 'It says "command not found"'), L('메인 서버가 아닌 다른 컴퓨터에서 실행했을 가능성이 큽니다. 2번의 서버가 맞는지 보고, 명령 전체를 복사해 붙여 넣으세요.', 'You are probably on another computer. Check that it is the server named in step 2, and paste the whole command.')],
      [L('"응답이 없습니다"가 나옵니다', 'It says there is no answer'), L('주소가 맞는지, 서버가 켜져 있는지, 같은 네트워크인지 확인하세요. 그 서버의 방화벽이 원격 접속(SSH)을 막고 있을 수도 있습니다.', 'Check the address, that the server is on, and that it is on the same network. Its firewall may also block remote login (SSH).')],
      [L('비밀번호가 안 맞는다고 나옵니다', 'It refuses the password'), L('처음 한 번은 메인 서버, 그 뒤의 두 번은 연결할 서버의 비밀번호입니다. 여러 번 틀리면 서버가 잠시 막을 수 있으니 2~3분 뒤에 다시 하세요.', 'The first one is for the main server, the next two for the server being connected. After several wrong tries the server may block you for a while; wait 2 or 3 minutes.')],
      [L('중간에 멈췄습니다', 'It stopped halfway'), L('같은 명령을 다시 실행하면 이어서 할 수 있습니다.', 'Run the same command again to continue.')]].map(([x, y], i) => fold('t' + i, x, h('p', null, y)))),
    h('section', { class: 'card', key: 'card-contact' }, contactLine()),
    card('later', L('꺼진 서버를 화면에서 켜는 설정은 나중에 해도 됩니다', 'Switching on remotely can be set up later'), h('p', null, L('지금 하지 않아도 상태 보기, 종료, 재시작은 됩니다. 꺼진 서버를 이 화면에서 켜거나 강제로 끄려면 서버에 원격 전원 장치(IPMI)가 있거나, 랜선으로 켜는 기능(Wake-on-LAN)이 있어야 합니다. 설정 방법은 함께 설치된 설명서(ADD_SERVER.ko.md)에 있습니다.', 'Watching, shutting down and restarting work without it. To switch a server on or force it off from here, the server needs a remote power controller (IPMI) or the wake-up feature of its network card (Wake-on-LAN). The manual (ADD_SERVER.ko.md) explains the set-up.')))];
}

/* ---------- help ---------- */
function helpTab() {
  const one = single();
  const words = [[t('server'), L('계산을 맡아 하는 컴퓨터 한 대입니다.', 'One computer that does the computing.')], [t('main'), L('이 화면이 돌아가는 서버입니다.', 'The server this page runs on.') + (one ? '' : L(' 다른 서버들의 상태를 모읍니다.', ' It collects the state of the others.'))], ['CPU · ' + t('cores'), L('계산을 하는 부품입니다. 코어는 일꾼 수라고 보면 됩니다. 코어 64개면 일꾼이 64명입니다.', 'The part that computes. Think of cores as workers: 64 cores are 64 workers.')], [t('memory'), L('일할 때 쓰는 책상 넓이입니다. 다 차면 아주 느려지거나 프로그램이 멈춥니다.', 'The desk space for work. When it is full, everything slows down or programs stop.')], ['GPU', L('그림이나 인공지능 계산을 빠르게 하는 부품입니다.', 'A part that speeds up graphics and AI computing.')], [L('저장 공간', 'Storage'), L('파일을 넣어 두는 서랍입니다. 서버를 재시작해도 공간은 늘지 않습니다.', 'The drawer for your files. Restarting a server does not free space.')],
    [t('jobs'), L('작업 관리 프로그램에 맡긴 일입니다. 자리가 나면 자동으로 시작됩니다.', 'Work handed to the job scheduler. It starts by itself when there is room.')], ['RAID', L('디스크 여러 개를 묶어 하나가 고장 나도 쓸 수 있게 한 것입니다. 백업은 아닙니다.', 'Several disks combined so that one may fail. It is not a backup.')], [L('코어·시간', 'Core-hours'), L('쓴 양을 재는 단위입니다. 코어 1개를 1시간 쓰면 1입니다.', 'A unit of use: one core for one hour is 1.')], [L('원격 전원 장치', 'Remote power controller'), L('서버가 꺼져 있어도 켜고 끌 수 있게 해 주는 작은 장치입니다(IPMI).', 'A small device that can switch a server on and off even when it is down (IPMI).')]];
  const st = { ok: L('평소처럼 쓰면 됩니다.', 'Use it as usual.'), warn: L('쓸 수 있지만 곧 챙겨야 할 일이 있습니다.', 'Usable, but something needs care soon.'), bad: one ? L('새 작업을 시작하기 전에, 화면에 나온 할 일을 먼저 보세요.', 'Before starting new work, read what the page says to do.') : L('되도록 다른 서버를 쓰세요.', 'Use another server if you can.'), gone: L('꺼져 있거나 연결이 끊겼습니다.', 'It is off or cannot be reached.'), maint: L('담당자가 일부러 손보는 중입니다. 되도록 다른 서버를 쓰세요. 이 동안의 문제는 알림으로 보내지 않습니다.', 'Somebody is working on it on purpose. Use another server if you can. No notifications are sent about it meanwhile.'), setup: L('아직 한 번도 연결된 적이 없습니다.', 'It has never been connected.'), wait: L('첫 응답을 기다리고 있습니다.', 'Waiting for its first answer.') };
  return [h('div', { class: 'intro', key: 'intro' }, h('h1', null, L('이 화면 읽는 법', 'How to read these pages'))),
    card('how', L('무엇을 하고 싶으세요?', 'What would you like to do?'), h('ul', { class: 'bullets' },
      one ? h('li', null, h('a', { href: '#home' }, L('지금 써도 되는지, 누가 쓰고 있는지 보기', 'See whether it is free and who is using it'))) : h('li', null, h('a', { href: '#home' }, L('어느 서버를 쓸지 고르기', 'Choose a server to use')), L(' — 서버 현황의 "지금 쓰기 좋은 서버"를 보세요.', ' — see "Good servers to use now" on the Servers page.')), h('li', null, h('a', { href: '#problems' }, L('문제가 있는지 보기', 'See whether something is wrong')), L(' — 급한 순서와 할 일이 나옵니다.', ' — most urgent first, with what to do.')), h('li', null, h('a', { href: '#usage' }, L('내가 얼마나 썼는지 보기', 'See how much I used'))), isAdmin() && h('li', null, h('a', { href: '#power' }, L('서버 켜고 끄기', 'Switch servers on and off'))), isAdmin() && h('li', null, h('a', { href: '#add' }, L('서버 추가하기', 'Add a server'))))),
    card('status', L('상태를 나타내는 말', 'The status words'), h('dl', { class: 'words' }, Object.keys(st).filter((id) => !one || ['ok', 'warn', 'bad'].includes(id)).map((id) => h('div', null, h('dt', null, statusBadge({ id, word: STATUS[id][2]() })), h('dd', null, st[id])))), h('p', null, busyLegend() + '.'), h('p', null, L('"–" 표시는 값을 모른다는 뜻입니다. 0이 아닙니다.', '"–" means the value is not known. It does not mean 0.'))),
    card('words', L('낱말 풀이', 'Words'), h('dl', { class: 'words' }, words.map(([a, b]) => h('div', null, h('dt', null, a), h('dd', null, b))))),
    card('who', L('도움이 필요할 때', 'When you need help'), contactLine(), h('p', { class: 'muted small' }, L(`용량은 1 TB = 1,024 GB로 셉니다. 프로그램 버전 ${state.me.version || DASH}`, `Sizes count 1 TB as 1,024 GB. Program version ${state.me.version || DASH}`)))];
}
