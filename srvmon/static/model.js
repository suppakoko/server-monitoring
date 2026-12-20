'use strict';
/* What the numbers mean for people. Every judgement the pages show is made here, once. */

/* ---- how busy: the highest of CPU use, memory use and the share of GPUs taken, in % ---- */
const BUSY = [[40, 'calm', () => L('한가함', 'Quiet')], [70, 'normal', () => L('보통', 'Moderate')], [90, 'busy', () => L('바쁨', 'Busy')], [Infinity, 'full', () => L('꽉 참', 'Full')]];
const busyLegend = () => L('CPU, 메모리, GPU 중 가장 많이 쓰는 것을 기준으로: 한가함 40% 미만 · 보통 70% 미만 · 바쁨 90% 미만 · 꽉 참 90% 이상',
  'Based on whichever of CPU, memory and GPUs is used most: Quiet below 40% · Moderate below 70% · Busy below 90% · Full from 90%');
function busyness(n) {
  const f = freeOf(n), v = [['cpu', n.cpu && n.cpu.pct], ['mem', n.mem && n.mem.pct]].filter((x) => known(x[1]));
  if (n.state !== 'up' || !v.length) return null;
  if (f.gpuTotal && !f.gpuUnknown) v.push(['gpu', 100 * (f.gpuTotal - f.gpus) / f.gpuTotal]);
  const top = v.reduce((a, b) => (b[1] > a[1] ? b : a)), b = BUSY.find((x) => top[1] < x[0]);
  return { id: b[1], word: b[2](), why: top[0], whyWord: { cpu: 'CPU', mem: t('memory'), gpu: 'GPU' }[top[0]] };
}

/* ---- what is free ---- */
const gpuFree = (g) => known(g.util) && g.util < 10 && known(g.mem_used) && g.mem_total > 0 && g.mem_used / g.mem_total < 0.1;
function freeOf(n) {
  const ncpu = n.system && n.system.ncpu, cpu = n.cpu && n.cpu.pct, load = list(n.load)[0], gpus = list(n.gpus);
  const used = known(ncpu) && known(cpu) ? Math.max(ncpu * cpu / 100, known(load) ? load : 0) : null;
  return { cores: known(used) ? Math.max(0, Math.floor(ncpu - used)) : null, ncpu,
    mem: n.mem && known(n.mem.total) && known(n.mem.used) ? n.mem.total - n.mem.used : null,
    gpus: gpus.filter(gpuFree).length, gpuTotal: gpus.length, gpuUnknown: gpus.some((g) => !known(g.util) || !known(g.mem_used)) };
}
function gpuWords(n) {
  const f = freeOf(n);
  if (!f.gpuTotal) return null;
  if (f.gpus) return L(`GPU ${f.gpuTotal}개 중 ${f.gpus}개 비어 있음`, `${f.gpus} of ${f.gpuTotal} GPUs free`);
  return f.gpuUnknown ? L(`GPU ${f.gpuTotal}개 · 일부 상태 모름`, `${f.gpuTotal} GPUs, some unknown`) : L(`GPU ${f.gpuTotal}개 모두 사용 중`, `All ${f.gpuTotal} GPUs in use`);
}

/* ---- connection and power ---- */
const isMain = (n) => n.role === 'main';
const firstRecords = () => resource('report:30d', '/api/report?range=30d', 600);
/* null = cannot tell yet. The service forgets last_seen when it restarts, so the records decide. */
function neverConnected(n) {
  if (n.state === 'up' || known(n.last_seen)) return false;
  const r = firstRecords();
  if (!r.data) return r.error ? false : null;
  return !list(r.data.nodes).some((x) => x.node === n.name && x.up_pct > 0);
}
function powerOf(n) {
  if (n.state === 'up') return 'on';
  const c = state.checked[n.name];
  if (c && Date.now() - c.at < 90000) return c.status;
  const s = n.power && n.power.status;
  return s === 'on' || s === 'off' ? s : 'unknown';
}
const powerWord = (n) => ({ on: L('켜져 있음', 'On'), off: L('꺼져 있음', 'Off'), unknown: L('켜졌는지 모름', 'Not known') })[powerOf(n)];
const since = (epoch) => (known(epoch) ? duration(Math.max(0, state.snap.time - epoch)) : null);

/* ---- storage: one row per real storage, however many servers use it ---- */
const NETFS = /^(nfs|cifs|smb|lustre|gpfs|beegfs|ceph|glusterfs|fuse\.(glusterfs|sshfs|ceph))/;
const FS_NAMES = [[/^\/home$/, () => L('개인 파일', 'Personal files')], [/^\/(scratch|tmp)$/, () => L('임시 파일', 'Temporary files')], [/^\/(boot(\/efi)?|usr|var|opt|root)?$/, () => L('시스템용', 'For the system')]];
const fsName = (mount) => { const x = FS_NAMES.find((f) => f[0].test(mount)); return x ? x[1]() : ''; };
const isBoot = (mount) => /^\/boot/.test(mount);
const isSystemFs = (mount) => FS_NAMES[2][0].test(mount);
/* Space people can really use: some file systems keep a reserve, and only the percentage accounts for it. */
function fsLeft(f) {
  if (!known(f.total) || !known(f.used)) return null;
  const rest = Math.max(0, f.total - f.used);
  return known(f.pct) && f.pct >= 5 ? Math.min(rest, f.used * (100 / f.pct - 1)) : rest;
}
function storageRows(of) {
  const rows = [], shared = new Map(), add = (n, f, key) => { const r = { f, nodes: [n], mounts: [f.mount], parts: [[n, f]], key }; rows.push(r); return r; };
  const net = (f) => NETFS.test(f.type || ''), host = (f) => (/^(.+?):\//.exec(f.device || '') || [])[1];
  for (const n of of) for (const f of list(n.fs)) if (!net(f)) add(n, f, n.name + f.device + f.mount);
  for (const n of of) for (const f of list(n.fs)) {
    if (!net(f)) continue;
    let row = shared.get(f.device);
    if (!row) {
      const owner = host(f) && of.find((x) => x.name === host(f) || x.address === host(f)), path = (f.device || '').slice((host(f) || '').length + 1);   // the lender may be one of ours
      row = (owner && rows.find((r) => r.nodes[0] === owner && r.f.mount === path && !net(r.f)))
        // one storage lent under several names: same lender, same size, same amount in use
        || (host(f) && rows.find((r) => net(r.f) && host(r.f) === host(f) && r.f.total === f.total && Math.abs(r.f.used - f.used) <= f.total * 0.001));
      if (!row) row = add(n, f, 'net' + f.device);
      shared.set(f.device, row);
    }
    if (!row.nodes.includes(n)) row.nodes.push(n);
    if (!row.mounts.includes(f.mount)) row.mounts.push(f.mount);
    row.parts.push([n, f]);
  }
  return rows;
}
/* Forecast of the server: days until full at the present pace. Only for storage with a steady rise. */
const FILL_SOON = 7;            // as the server: from here it is a problem with an event; before that only a note on the storage
function fillDays(row) { const v = row.parts.map((x) => x[1].full_in_days).filter(known); return v.length ? Math.min(...v) : null; }
const inDays = (d) => (d < 1 ? L('이대로면 하루 안에 찹니다', 'full within a day at this pace') : L(`이대로면 약 ${Math.round(d)}일 뒤에 찹니다`, `full in about ${Math.round(d)} ${Math.round(d) === 1 ? 'day' : 'days'} at this pace`));
const fillTip = () => L('최근 며칠 동안 늘어난 속도가 그대로 이어진다고 보고 계산한 값입니다. 파일을 지우거나 큰 파일을 저장하면 달라집니다.', 'Assumes that use keeps growing as it did in the last days. Deleting or saving large files changes it.');
const fsRowOf = (rows, n, mount) => rows.find((r) => r.parts.some((x) => x[0] === n && x[1].mount === mount));

/* ---- problems: what happened, how urgent, what to do ----
   urgency 0 now, 1 today, 2 this week. level bad|warn|gone|setup decides the status word. */
const P = {
  raid: { rank: 0, urgency: 0, level: 'bad', short: () => L('디스크 이상', 'Disk missing or failed'),
    what: (x) => L(`디스크 묶음(RAID) ${x.a}에서 디스크가 빠졌거나 고장 났습니다. 지금은 동작하지만, 디스크가 더 고장 나면 자료를 잃을 수 있습니다.`, `A disk in the disk set (RAID) ${x.a} is missing or has failed. It still works, but another failure may lose data.`) + holdsWords(x),
    todo: (a, x) => [(x.holds.length && x.holds.every((r) => isSystemFs(r.f.mount)) ? L('이 서버 안에만 있는 중요한 파일을 오늘', 'Today, copy important files that exist only on this server') : x.holds.length ? L(`${holdsNames(x)}에 있는 중요한 파일을 오늘`, `Today, copy important files from ${holdsNames(x)}`) : L('중요한 파일을 오늘', 'Today, copy important files')) + L(' 이 서버들이 아닌 다른 곳(내 컴퓨터, 외장 디스크 등)에 복사해 두세요.', ' to a place other than these servers (your own computer, an external disk).'),
      a ? L('디스크 교체를 요청하세요(제조사나 장비 업체).', 'Ask for a disk replacement (maker or supplier).') : L('담당자에게 디스크 교체가 필요하다고 알려 주세요.', 'Tell the person in charge that a disk must be replaced.'), L('재시작하지 마세요. 다시 켜지지 않을 수 있습니다.', 'Do not restart it. It may not come back.')] },
  hot: { rank: 1, urgency: 0, level: 'bad', short: () => L('온도 높음', 'Too hot'),
    what: (x) => L(`온도가 ${x.a}°C로 높습니다. 더 오르면 느려지거나 스스로 꺼질 수 있습니다.`, `It is ${x.a}°C, which is high. If it rises further it may slow down or switch itself off.`),
    todo: (a) => a ? [L('서버실 에어컨과 서버 환풍기가 도는지 확인하세요.', 'Check the room cooling and the fans of the server.'), L('새 작업을 올리지 말고, 온도가 내려가지 않으면 사용자에게 알린 뒤 일반 종료하세요.', 'Put no new work on it; if it does not cool down, warn the users and shut it down normally.')] : [L('이 서버에 새 작업을 올리지 마세요.', 'Put no new work on this server.'), L('담당자에게 알려 주세요.', 'Tell the person in charge.')] },
  gpuhot: { rank: 2, urgency: 0, level: 'bad', short: () => L('GPU 온도 높음', 'GPU too hot'),
    what: (x) => L(`GPU ${x.a}번의 온도가 ${x.b}°C로 높습니다.`, `GPU ${x.a} is at ${x.b}°C, which is high.`),
    todo: (a) => P.hot.todo(a) },
  rebuild: { rank: 3, urgency: 1, level: 'warn', short: () => L('디스크 복구 중', 'Disk being rebuilt'),
    what: (x) => L(`디스크 묶음(RAID) ${x.a}을 복구하고 있습니다. 끝날 때까지 평소보다 느릴 수 있습니다.`, `The disk set (RAID) ${x.a} is being rebuilt. It may be slower until this ends.`) + (x.holds.length ? holdsWords(x) : ''),
    todo: () => [L('끝날 때까지 기다리세요. 끄거나 재시작하지 마세요.', 'Wait until it ends. Do not switch it off or restart it.')] },
  off: { rank: 4, urgency: 1, level: 'gone', short: () => L('전원이 꺼져 있음', 'Switched off'),
    what: (x) => L('전원이 꺼져 있습니다.', 'It is switched off.') + lastSeenWords(x.n),
    todo: (a, x) => a ? [L('활동 기록에서 누가 이 화면으로 껐는지 보세요.', 'Look in the activity list whether somebody switched it off from this page.'), L('기록에 없으면 쓰던 사람들에게 물어보세요.', 'If it is not there, ask the people who use it.'),
      can(x.n, 'on') ? L('일부러 끈 것이 아니면 전원 화면에서 켜세요.', 'If nobody did it on purpose, switch it on from the Power page.') : L('일부러 끈 것이 아니면 서버 앞에서 전원 버튼을 눌러 켜세요. 이 서버는 화면에서 켤 준비가 안 되어 있습니다.', 'If nobody did it on purpose, press the power button on the server. It is not prepared for switching on from here.')]
      : [L('일부러 껐을 수도 있습니다. 필요하면 담당자에게 물어보세요.', 'It may be off on purpose. Ask the person in charge if you need it.'), L('그동안 다른 서버를 쓰세요.', 'Use another server meanwhile.')] },
  silent: { rank: 5, urgency: 1, level: 'gone', short: () => L('켜져 있지만 응답 없음', 'On, but not answering'),
    what: (x) => L('전원은 켜져 있는데 응답이 없습니다. 켜지는 중이거나, 멈췄거나, 네트워크 문제일 수 있습니다.', 'It has power but does not answer. It may be starting, stuck, or have a network problem.') + lastSeenWords(x.n),
    todo: (a, x) => hungTodo(a, x.n) },
  gone: { rank: 6, urgency: 1, level: 'gone', short: () => L('연결 안 됨', 'Not connected'),
    what: (x) => L('연결되지 않습니다. 꺼져 있는지, 네트워크 문제인지는 여기서 알 수 없습니다.', 'It cannot be reached. Whether it is off or the network is at fault cannot be told from here.') + lastSeenWords(x.n),
    todo: (a, x) => hungTodo(a, x.n) },
  full: { rank: 7, urgency: 1, level: 'bad', short: (x) => (x.sys ? L('시스템 공간 거의 없음', 'System space nearly full') : L('저장 공간 거의 없음', 'Storage nearly full')),
    what: (x) => fullWords(x) + leftWords(x) + soonWords(x) + L(' 다 차면 파일 저장과 실행 중인 프로그램이 실패할 수 있습니다.', ' When it is full, saving files and running programs may fail.'),
    todo: (a, x) => cleanTodo(a, x) },
  high: { rank: 8, urgency: 2, level: 'warn', short: (x) => (x.sys ? L('시스템 공간 부족해짐', 'System space filling up') : L('저장 공간 부족해짐', 'Storage filling up')),
    what: (x) => fullWords(x) + leftWords(x) + soonWords(x),
    todo: (a, x) => cleanTodo(a, x) },
  mem: { rank: 6.5, urgency: 1, level: 'warn', short: (x) => (x.a >= 90 ? L('메모리 거의 다 씀', 'Memory nearly used up') : L('메모리 많이 씀', 'Much memory in use')),
    what: (x) => L(`메모리를 ${x.a}% 쓰고 있습니다. 다 쓰면 아주 느려지거나 프로그램이 강제로 끝날 수 있습니다.`, `${x.a}% of the memory is in use. When it runs out, the server gets very slow or programs are stopped.`),
    todo: (a) => [single() ? L('지금은 새 작업을 시작하지 마세요.', 'Do not start new work now.') : L('새 작업은 다른 서버에서 실행하세요.', 'Start new work on another server.'), a ? L('서버를 눌러 누가 많이 쓰는지 보고 그 사용자와 이야기하세요.', 'Open the server, see who uses most, and talk to them.') : L('내 프로그램이 원인이면 줄이거나 끝내세요.', 'If your program is the cause, reduce or stop it.')] },
  stale: { rank: 6.2, urgency: 1, level: 'warn', short: () => L('새 소식이 늦음', 'Late news'),
    what: (x) => L(`${since(x.n.last_seen)} 전 값을 보여 주고 있습니다. 서버가 느리거나 연결이 불안할 수 있습니다.`, `The values are ${since(x.n.last_seen)} old. The server may be slow or the connection unstable.`), todo: () => [L('잠시 뒤 다시 보세요.', 'Look again in a moment.')] },
  smart: { rank: 0.5, urgency: 0, level: 'bad', short: () => L('디스크 고장 징후', 'Disk about to fail'),
    what: (x) => L(`디스크 ${x.a}${x.b ? ` (${x.b})` : ''}가 스스로 고장 징후를 알렸습니다. 지금은 동작해도 곧 멈출 수 있습니다.`, `Disk ${x.a}${x.b ? ` (${x.b})` : ''} reports that it is failing. It may still work, but can stop soon.`) + holdsWords(x),
    todo: (a, x) => [P.raid.todo(a, x)[0], a ? L('디스크를 교체하세요. 주문에 시간이 걸리면 지금 주문하세요.', 'Replace the disk. If delivery takes time, order it now.') : L('담당자에게 디스크 교체가 필요하다고 알려 주세요.', 'Tell the person in charge that a disk must be replaced.'), L('급하게 재시작하지 마세요. 재시작해도 낫지 않고, 다시 켜지지 않을 수 있습니다.', 'Do not restart it in a hurry. That does not help, and it may not come back.')] },
  lost: { rank: 0.6, urgency: 0, level: 'bad', short: (x) => (x.raid ? L('고장 난 디스크 묶음이 더 이상 확인되지 않음', 'Failed disk set can no longer be seen') : L('고장 징후가 있던 디스크가 더 이상 확인되지 않음', 'Failing disk can no longer be seen')),
    what: (x) => (x.raid ? L(`디스크 묶음(RAID) ${x.a}에 이상이 있었는데, 더 이상 확인되지 않습니다.`, `The disk set (RAID) ${x.a} had a fault and can no longer be seen.`) : L(`디스크 ${x.a}에 고장 징후가 있었는데, 더 이상 확인되지 않습니다.`, `Disk ${x.a} reported that it was failing and can no longer be seen.`)) + L(' 완전히 고장 났을 수 있습니다. 해결됐다는 뜻이 아닙니다.', ' It may have failed completely. This does not mean that it is solved.'),
    todo: (a) => (a ? [L('중요한 파일이 아직 열리는지 보고, 다른 곳에 복사본이 없으면 지금 복사하세요.', 'See whether important files still open, and copy them now if no other copy exists.'), L('급하게 재시작하지 말고, 서버에 그 디스크가 아직 보이는지 확인하세요. 보이지 않으면 교체하세요.', 'Do not restart in a hurry. Check whether the server still sees the disk; if not, replace it.'), L('교체했거나 일부러 뺀 것이면 "처리 완료로 닫기"를 누르세요. 그러기 전에는 이 문제가 계속 남습니다.', 'If it was replaced or removed on purpose, choose "Close as done". Until then this stays on the list.')]
      : [L('담당자에게 지금 알려 주세요.', 'Tell the person in charge now.'), L('이 서버에만 있는 중요한 파일은 다른 곳에 복사해 두세요.', 'Copy important files that exist only on this server to another place.')]) },
  /* Not a kind of its own: the milder wording of `lost` for everything but a seriously faulty disk. */
  unseen: { rank: 8.3, urgency: 2, level: 'warn', short: (x) => L(`더 이상 확인되지 않음: ${subjectWord(x.event.key)}`, `No longer seen: ${subjectWord(x.event.key)}`),
    what: (x) => L(`전에 이런 문제가 있었습니다: ${srv(plainEvent(x.event.text))}. 지금은 값이 들어오지 않아 해결됐는지 알 수 없습니다.`, `There was this problem: ${plainEvent(x.event.text)}. Its values no longer arrive, so it is not known whether it is solved.`) + (/^disk/.test(x.event.key) ? L(' 저장 공간의 연결이 풀렸거나 디스크가 고장 났을 수 있습니다.', ' The storage may have been disconnected, or its disk may have failed.') : /^smart/.test(x.event.key) ? L(' 디스크가 빠졌거나 완전히 고장 났을 수 있습니다.', ' The disk may have been removed or have failed completely.') : ''),
    todo: (a) => (a ? [L('서버에서 아직 쓸 수 있는지 직접 확인하세요.', 'Check on the server itself whether it still works.'), L('고쳤거나 일부러 없앤 것이면 "처리 완료로 닫기"를 누르세요.', 'If it was repaired or removed on purpose, choose "Close as done".')] : [L('담당자에게 알려 주세요.', 'Tell the person in charge.')]) },
  smartwarn: { rank: 8.2, urgency: 2, level: 'warn', short: () => L('디스크 상태 주의', 'Disk needs watching'),
    what: (x) => L(`디스크 ${x.a}${x.b ? ` (${x.b})` : ''}에 주의할 점이 있습니다. 아직 고장은 아닙니다.`, `Disk ${x.a}${x.b ? ` (${x.b})` : ''} needs watching. It has not failed.`),
    todo: (a, x) => [L('중요한 파일이 다른 곳에도 있는지 확인하세요.', 'Make sure important files also exist elsewhere.'), a ? L('서버를 열어 "기술 정보"에서 디스크 수명과 온도를 보고, 교체할 날을 정하세요.', 'Open the server, look at the wear and temperature of the disk under "Technical details", and plan its replacement.') : L('담당자에게 알려 주세요.', 'Tell the person in charge.')] },
  fills: { rank: 8.5, urgency: 2, level: 'warn', short: (x) => L('곧 저장 공간이 참', 'Storage will be full soon'),
    what: (x) => (x.sys ? L(`서버 자체가 쓰는 시스템 공간(${x.a})은 아직 괜찮지만, `, `The space the server itself uses (${x.a}) is still fine, but `) : L(`${x.a} 저장 공간은 아직 괜찮지만, `, `Storage ${x.a} is still fine, but `)) + inDays(x.days) + '.' + leftWords(x),
    todo: (a, x) => cleanTodo(a, x) },
  svc: { rank: 5.5, urgency: 1, level: 'bad', short: () => L('서비스가 응답하지 않음', 'Service not answering'),
    what: (x) => L('메인 서버에서 접속해 보니 응답하지 않습니다', 'It does not answer when the main server tries to reach it') + (known(x.check.since) ? L(` (${since(x.check.since)}째).`, ` (for ${since(x.check.since)}).`) : '.') + (x.check.error ? ' ' + srv(x.check.error) + '.' : ''),
    todo: (a) => (a ? [L('이 서비스가 도는 서버가 켜져 있는지 보세요.', 'See whether the server it runs on is up.'), L('서버가 정상이면 그 서버에서 서비스 프로그램을 확인하고 다시 시작하세요.', 'If the server is fine, check the service there and start it again.')] : [L('잠시 뒤 다시 접속해 보고, 계속 안 되면 담당자에게 알려 주세요.', 'Try again in a moment; if it stays like this, tell the person in charge.')]) },
  cert: { rank: 8.6, urgency: 2, level: 'warn', short: (x) => (x.check.cert_days < 0 ? L('보안 인증서 기한이 지남', 'Security certificate has expired') : L('보안 인증서가 곧 끝남', 'Security certificate runs out soon')),
    what: (x) => (x.check.cert_days < 0 ? L('웹 주소의 보안 인증서 기한이 지났습니다. 접속하면 경고가 나옵니다.', 'The security certificate of this web address has expired. Visitors see a warning.') : L(`웹 주소의 보안 인증서가 ${Math.floor(x.check.cert_days)}일 뒤에 끝납니다. 끝나면 접속할 때 경고가 나옵니다.`, `The security certificate of this web address runs out in ${Math.floor(x.check.cert_days)} days. After that, visitors see a warning.`)),
    todo: (a) => [a ? L('인증서를 새로 받거나, 자동 갱신이 왜 안 됐는지 확인하세요.', 'Renew the certificate, or find out why automatic renewal did not work.') : L('담당자에게 알려 주세요.', 'Tell the person in charge.')] },
  setup: { rank: 9, urgency: 2, level: 'setup', short: () => L('아직 연결된 적 없음', 'Never connected yet'),
    what: () => L('목록에는 있지만 아직 한 번도 연결된 기록이 없습니다.', 'It is on the list, but there is no record of it ever connecting.'),
    todo: (a) => [a ? L('서버 추가 화면의 명령을 다시 실행하면 이어서 설정할 수 있습니다.', 'Run the command on the Add a server page again to finish the set-up.') : L('담당자가 설정을 마치면 쓸 수 있습니다.', 'It can be used once the person in charge has set it up.')] },
  other: { rank: 6.8, urgency: 1, level: 'warn', short: (x) => srv(x.a), what: (x) => srv(x.a), todo: (a) => [a ? L('서버를 눌러 자세한 내용을 확인하세요.', 'Open the server for details.') : L('담당자에게 알려 주세요.', 'Tell the person in charge.')] },
};
const lastSeenWords = (n) => (known(n.last_seen) ? L(` 마지막으로 연결된 때: ${since(n.last_seen)} 전.`, ` Last connected ${since(n.last_seen)} ago.`) : '');
const leftWords = (x) => (x.row && known(fsLeft(x.row.f)) ? L(` ${bytes(fsLeft(x.row.f))} 남았습니다.`, ` ${bytes(fsLeft(x.row.f))} left.`) : '');
const soonWords = (x) => (x.row && known(fillDays(x.row)) ? ' ' + cap(inDays(fillDays(x.row))) + '.' : '');
const cap = (s) => s[0].toUpperCase() + s.slice(1);
const fullWords = (x) => (x.sys ? L(`서버 자체가 쓰는 시스템 공간(${x.a})이 ${x.b}% 찼습니다.`, `The space the server itself uses (${x.a}) is ${x.b}% full.`) : L(`${x.a} 저장 공간이 ${x.b}% 찼습니다.`, `Storage ${x.a} is ${x.b}% full.`));
function cleanTodo(a, x) {
  if (x.sys) return (a ? [L('이 서버에 프로그램을 설치한 사람에게 무엇이 공간을 쓰는지 물어보세요.', 'Ask whoever installed software on this server what is using the space.'), L('시스템 파일을 직접 지우지 마세요. 서버가 켜지지 않을 수 있습니다.', 'Do not delete system files yourself. The server may fail to start.'), L('재시작해도 공간은 늘지 않습니다.', 'Restarting does not free space.')]
    : [L('담당자에게 알려 주세요.', 'Tell the person in charge.'), x.homeApart && L('/home 은 다른 공간이라, 내 파일을 지워도 도움이 되지 않습니다.', '/home is a separate space, so deleting your own files there does not help.')]).filter(Boolean);
  return a ? [L('사용자들에게 안 쓰는 파일을 지우거나 옮겨 달라고 알리세요.', 'Ask the users to delete or move files they do not need.'), L('재시작해도 공간은 늘지 않습니다.', 'Restarting does not free space.')] : [L(`${x.a} 에서 안 쓰는 내 파일을 지우거나 다른 곳으로 옮겨 주세요.`, `Delete your own files in ${x.a} that you do not need, or move them elsewhere.`)];
}
/* A server that does not answer often cannot hear a normal restart either, so say that before anyone tries. */
const forceWords = (n) => (can(n, 'reset') ? L('응답이 끊긴 지 10분쯤 지나도 그대로면, 전원 화면의 "마지막 수단"에서 강제로 재시작하세요. 저장하지 않은 자료는 사라집니다.', 'If nothing has changed about 10 minutes after it stopped answering, force a restart under "Last resort" on the Power page. Unsaved data is lost.')
  : L('응답이 끊긴 지 10분쯤 지나도 그대로면, 서버 앞에서 전원 버튼을 쓰세요. 이 서버는 화면에서 강제로 재시작할 수 없습니다. 저장하지 않은 자료는 사라집니다.', 'If nothing has changed about 10 minutes after it stopped answering, use the power button on the machine; it cannot be forced from here. Unsaved data is lost.'));
const hungTodo = (a, n) => (a ? [L('방금 켰다면 몇 분 기다리세요. 아니면 랜선과 네트워크를 확인하세요.', 'If it was just switched on, wait a few minutes. Otherwise check the cable and the network.'), L('전원 화면에서 일반 재시작을 해 보세요. 멈춘 서버는 이 명령을 받지 못할 수 있습니다.', 'Try a normal restart from the Power page. A stuck server may not be able to receive it.'), forceWords(n)]
  : [L('몇 분 기다렸다가 다시 보세요. 그동안 다른 서버를 쓰세요.', 'Wait a few minutes and look again. Use another server meanwhile.'), L('그래도 안 되면 담당자에게 알려 주세요.', 'If nothing changes, tell the person in charge.')]);

/* Which storage sits on a failing array? Only the same server's own disks count; behind LVM it cannot be told. */
const onArray = (f, array) => !NETFS.test(f.type || '') && new RegExp('^/dev/(md/)?' + array.replace(/[^\w-]/g, '\\$&') + '(p\\d+)?$').test(f.device || '');
const holdsNames = (x) => x.holds.filter((r) => !isBoot(r.f.mount) || x.holds.length === 1).map((r) => r.f.mount + (fsName(r.f.mount) ? L(`(${fsName(r.f.mount)})`, ` (${fsName(r.f.mount)})`) : '')).join(', ');
function holdsWords(x) {
  if (!x.holds.length) return L(' 어떤 자료가 들어 있는지는 이 화면에서 알 수 없습니다.', ' Which data it holds cannot be told from here.') + (isAdmin() ? '' : L(' 담당자에게 물어보세요.', ' Ask the person in charge.'));
  const many = Math.max(...x.holds.map((r) => r.nodes.length));
  return L(` 여기에 ${holdsNames(x)} 저장 공간이 들어 있습니다.`, ` It holds the storage ${holdsNames(x)}.`) + (many > 1 ? L(` 서버 ${many}대가 함께 쓰는 공간이라, 어느 서버에서 저장했든 해당됩니다.`, ` ${many} servers share it, so files saved from any of them are affected.`) : '');
}
/* 'yes' = its disk set has lost a disk; 'maybe' = the server has such a set, but it cannot be told whether this storage is on it. */
function diskRisk(row) {
  for (const [n, f] of row.parts) {
    if (NETFS.test(f.type || '')) continue;
    for (const r of list(n.raid)) if (r.state === 'degraded') {
      if (onArray(f, r.name)) return 'yes';
      if (/^\/dev\/(mapper\/|dm-)/.test(f.device || '') && !list(n.fs).some((x) => onArray(x, r.name))) return 'maybe';
    }
  }
  return null;
}
const riskWords = (row) => ({ yes: L('이 저장 공간의 디스크에 이상이 있습니다. 중요한 파일은 이 서버들이 아닌 다른 곳에도 복사해 두세요.', 'A disk of this storage is missing or has failed. Keep copies of important files somewhere other than these servers.'),
  maybe: L('이 저장 공간이 있는 서버의 디스크에 이상이 있습니다. 이 공간도 해당되는지는 담당자에게 물어보세요.', 'A disk of the server that holds this storage is missing or has failed. Ask the person in charge whether this storage is affected.') })[diskRisk(row)];

const ALERTS = [[/^RAID (\S+) is degraded$/, 'raid'], [/^RAID (\S+) is rebuilding$/, 'rebuild'], [/^Temperature (\d+) C$/, 'hot'], [/^GPU (\d+) temperature (\d+) C$/, 'gpuhot'], [/^Memory use (\d+)%$/, 'mem'], [/^Disk (.+) (\d+)% full$/, 'disk']];
/* Which disk a storage sits on, as far as the device name tells: sda1 is on sda, nvme0n1p2 on nvme0n1. */
const onDisk = (f, disk) => !NETFS.test(f.type || '') && new RegExp('^/dev/' + disk.replace(/^\/dev\//, '').replace(/[^\w-]/g, '\\$&') + '(p?\\d+)?$').test(f.device || '');
/* The server keeps a serious disk event open when the disk vanishes from the data. No value shows it any more, only the event. */
function problemsOf(n, rows) {
  const out = currentProblems(n, rows);
  for (const e of lostEvents(n)) {
    const [, what, a] = /^([^:]*):?(.*)$/.exec(e.key), disk = what === 'raid' || what === 'smart', same = { raid: ['raid', 'rebuild'], smart: ['smart', 'smartwarn'] }[what] || [];
    if (out.some((p) => p.a === a && same.includes(p.kind))) continue;
    out.push(Object.assign({ kind: 'lost', n, a, raid: what === 'raid', event: e }, P.lost, disk && e.level === 'crit' ? null : P.unseen));
  }
  return n.state === 'up' ? out.sort((x, y) => x.rank - y.rank) : out;      // a server that is down: that comes first
}
function currentProblems(n, rows) {
  const out = [], add = (kind, more) => out.push(Object.assign({ kind, n }, P[kind], more));
  if (n.state !== 'up') {
    const never = neverConnected(n), p = powerOf(n);
    if (n.state !== 'down' && !known(n.last_seen) && never !== true) return out;      // still looking
    if (never === null) return out;
    add(never ? 'setup' : p === 'off' ? 'off' : p === 'on' ? 'silent' : 'gone');
    return out;
  }
  if (isStale(n)) add('stale');
  for (const al of list(n.alerts)) {
    if (/^(CPU use |Node is down)/.test(al.text) || /^(smart|disk_forecast):/.test(al.key || '')) continue;     // a busy CPU is work, not trouble; busyness() shows it. Disks and forecasts are judged below
    const hit = ALERTS.map(([re, kind]) => [re.exec(al.text), kind]).find((x) => x[0]);
    if (!hit) { add('other', { a: al.text, key: al.key, level: al.level === 'crit' ? 'bad' : 'warn' }); continue; }
    const [m, kind] = hit;
    if (kind === 'raid' || kind === 'rebuild') { rows = rows || storageRows(nodes()); add(kind, { a: m[1], holds: rows.filter((r) => r.parts.some((x) => x[0] === n && onArray(x[1], m[1]))) }); continue; }
    if (kind !== 'disk') { add(kind, { a: m[1], b: m[2] }); continue; }
    const row = fsRowOf(rows || storageRows(nodes()), n, m[1]);
    add(al.level === 'crit' ? 'full' : 'high', { a: m[1], b: row && known(row.f.pct) ? Math.round(row.f.pct) : m[2], row, shared: !!row && row.nodes.length > 1, sys: isSystemFs(m[1]), homeApart: list(n.fs).some((f) => f.mount === '/home') });
  }
  for (const d of list(n.disks)) if (d.health === 'failing' || d.health === 'warn') {
    rows = rows || storageRows(nodes());
    add(d.health === 'failing' ? 'smart' : 'smartwarn', { a: d.name, b: d.model, holds: rows.filter((r) => r.parts.some((x) => x[0] === n && onDisk(x[1], d.name))) });
  }
  for (const f of list(n.fs)) if (known(f.full_in_days) && f.full_in_days <= FILL_SOON && !isBoot(f.mount)) {
    const row = fsRowOf(rows || (rows = storageRows(nodes())), n, f.mount);
    if (!row || out.some((p) => p.row === row)) continue;
    add('fills', { a: row.f.mount, row, days: fillDays(row), urgency: fillDays(row) <= 3 ? 1 : 2, shared: row.nodes.length > 1, sys: isSystemFs(f.mount), homeApart: list(n.fs).some((x) => x.mount === '/home') });
  }
  return out.sort((x, y) => x.rank - y.rank);
}
/* Watched services look like a server to the pages that list problems: they have a name and something to do. */
const CERT_SOON = 21;
function checkProblems() {
  const out = [];
  for (const c of checksList()) {
    const n = { name: 'check:' + c.name, label: c.label || c.name }, add = (kind, more) => out.push(Object.assign({ kind, n, check: c }, P[kind], more));
    const expired = known(c.cert_days) && c.cert_days < 0;
    if (c.state === 'down' && !expired) add('svc');             // an expired certificate makes the check fail too: one problem, not two
    if (c.alerts ? c.alerts.some((a) => a.key === 'cert') : known(c.cert_days) && c.cert_days <= CERT_SOON) add('cert', c.cert_days <= 7 ? { urgency: 1, level: c.cert_days < 0 ? 'bad' : 'warn' } : null);
  }
  return out;
}
/* All problems, worst first; a shared storage counts once, not once per server. Those of a server under maintenance are marked. */
function allProblems() {
  const rows = storageRows(nodes()), seen = new Set(), out = [];
  for (const n of nodes()) for (const p of problemsOf(n, rows)) {
    if (p.shared) { if (seen.has(p.row.key)) continue; seen.add(p.row.key); }
    p.maint = !p.shared && !!n.maintenance;
    out.push(p);
  }
  out.push(...checkProblems());
  return out.sort((a, b) => a.urgency - b.urgency || a.rank - b.rank || byName(a.n, b.n));
}
/* What needs somebody now: without servers never set up and without announced maintenance. */
const openProblems = () => allProblems().filter((p) => p.level !== 'setup' && !p.maint);
const byName = (a, b) => label(a).localeCompare(label(b), undefined, { numeric: true });

/* ---- one status word per server: the worst that applies ---- */
const STATUS = { bad: ['bad', '✕', () => L('문제 있음', 'Problem')], gone: ['gone', '⊘', () => L('연결 안 됨', 'Not connected')], warn: ['warn', '!', () => L('주의', 'Attention')], maint: ['info', '⚙', () => L('점검 중', 'Maintenance')], setup: ['mute', '＋', () => L('설정 전', 'Not set up')], wait: ['mute', '…', () => L('확인하는 중', 'Checking')], ok: ['ok', '✓', () => L('정상', 'OK')] };
const STATUS_ORDER = Object.keys(STATUS);
function statusOf(n) {
  const own = problemsOf(n).filter((p) => !p.shared);
  if (n.maintenance) return { id: 'maint', word: STATUS.maint[2](), problems: own, maint: n.maintenance };
  const id = STATUS_ORDER.find((s) => own.some((p) => p.level === s)) || (n.state === 'up' ? 'ok' : 'wait');
  return { id, word: STATUS[id][2](), problems: own };
}
const statusBadge = (s) => badge(STATUS[s.id][0], [h('span', { 'aria-hidden': 'true' }, STATUS[s.id][1] + ' '), s.word]);
/* Announced for more than a day ahead means "until I end it"; nobody plans such an hour exactly. */
function untilWords(m) {
  const left = m.until - serverNow(), day = (x) => new Date(x * 1000).toDateString();
  return left > 86400 ? L('직접 끝낼 때까지', 'until ended by hand') : L(`${day(m.until) === day(serverNow()) ? '오늘' : '내일'} ${clock(m.until, 'hm')}까지`, `until ${clock(m.until, 'hm')} ${day(m.until) === day(serverNow()) ? 'today' : 'tomorrow'}`);
}
const maintLine = (m) => [m.reason, untilWords(m)].filter(Boolean).join(' · ');
const reasonLine = (s) => (s.maint ? maintLine(s.maint) : s.problems.length ? s.problems[0].short(s.problems[0]) + (s.problems.length > 1 ? L(` 외 ${s.problems.length - 1}건`, ` and ${s.problems.length - 1} more`) : '') : '');

/* ---- people and programs ---- */
const SYSTEM_USERS = new Set('root bin daemon adm lp sync shutdown halt mail operator games ftp nobody dbus polkitd rtkit avahi chrony ntp sshd rpc rpcuser tss libstoragemgmt colord geoclue gdm lightdm sddm setroubleshoot cockpit-ws cockpit-wsinstance unbound pulse pipewire usbmuxd saslauth postfix apache nginx www-data mysql mariadb postgres redis mongodb munge slurm pbs maui ganglia zabbix nagios prometheus grafana nscd nslcd sssd syslog messagebus systemd-network systemd-resolve systemd-timesync systemd-oom systemd-coredump uuidd tcpdump landscape pollinate lxd dnsmasq radvd qemu libvirt-qemu gluster kernoops whoopsie hplip cups-pk-helper speech-dispatcher gnats irc list backup news uucp proxy man srvmon dhcpd named ldap openldap memcached rabbitmq elasticsearch nvidia-persistenced dcgm gitea git ollama docker'.split(' '));
// A person's own service manager or login session: ending it ends everything that person has running under it.
const isKeeper = (p) => /^(systemd|\(sd-pam\)|sshd(-session)?|dbus-daemon|dbus-broker(-lau.*)?|init)$/.test(p.comm || '');
const isSystem = (p) => (known(p.system) ? p.system : SYSTEM_USERS.has(p.user) || /^(systemd-|_|\d+$)/.test(p.user));   // a bare number is an account without a name, usually inside a container
function peopleOf(processes) {
  const by = new Map();
  for (const p of processes) {
    const key = isSystem(p) ? '' : p.user;
    const u = by.get(key) || by.set(key, { user: key, cores: 0, rss: 0, count: 0 }).get(key);
    u.cores += (p.cpu || 0) / 100; u.rss += p.rss || 0; u.count++;
  }
  const system = by.get('') || null; by.delete('');
  return { people: [...by.values()].sort((a, b) => b.cores - a.cores || b.rss - a.rss), system };
}
const coresWord = (v) => (!known(v) ? DASH : v < 0.05 ? L('거의 안 씀', 'almost none') : L(`코어 ${v < 10 ? v.toFixed(1) : Math.round(v)}개`, `${v < 10 ? v.toFixed(1) : Math.round(v)} cores`));

/* ---- jobs: match the scheduler's node lists ("n[01-03],gpu1") to our servers ---- */
const jobsData = () => resource('jobs', '/api/jobs', 15);
const scheduler = () => { const d = jobsData().data; return d ? d.scheduler || null : undefined; };
function expandHosts(text) {
  const out = [];
  for (const item of String(Array.isArray(text) ? text.join(',') : known(text) ? text : '').match(/(?:[^,[]|\[[^\]]*\])+/g) || []) {
    const m = /^(.*?)\[([^\]]*)\](.*)$/.exec(item.trim());
    if (!m) { out.push(item.trim()); continue; }
    for (const part of m[2].split(',')) {
      const r = /^(\d+)-(\d+)$/.exec(part);
      if (!r) out.push(m[1] + part + m[3]);
      else for (let i = Number(r[1]); i <= Number(r[2]) && out.length < 5000; i++) out.push(m[1] + String(i).padStart(r[1].length, '0') + m[3]);
    }
  }
  return out;
}
const isHost = (n, host) => { const x = host.split('.')[0]; return x === n.name.split('.')[0] || host === n.address || (!/^[\d.]+$/.test(n.address || '') && x === (n.address || '').split('.')[0]); };
function jobState(s) {
  const u = String(s || '').toUpperCase();
  const k = /^(R|RUN|RUNNING|E)$/.test(u) ? 'run' : /^(PD|PENDING|Q|QUEUED|W|CF|CONFIGURING)$/.test(u) ? 'wait' : /^(H|HELD|S|SUSPENDED)$/.test(u) ? 'hold' : /^(CG|COMPLETING)$/.test(u) ? 'end' : /^(CD|C|COMPLETED)$/.test(u) ? 'done' : /^(F|FAILED|TO|TIMEOUT|OOM|OUT_OF_MEMORY|NF|NODE_FAIL|CA|CANCELLED)/.test(u) ? 'fail' : null;
  return [k, k ? t('js_' + k) : s || DASH];
}
const jobsOn = (n, jobs) => jobs.filter((j) => ['run', 'end', 'hold'].includes(jobState(j.state)[0]) && expandHosts(j.nodes).some((x) => isHost(n, x)));
/* Schedulers write 1-02:03:04, 02:03:04 or 03:04. */
function seconds(v) {
  const m = /^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$/.exec(String(v));
  return m ? ((+(m[1] || 0) * 24 + +(m[2] || 0)) * 60 + +m[3]) * 60 + +m[4] : v === '' ? null : v;
}

/* ---- after a power command: watch until the server itself proves the result ----
   Kept in sessionStorage, so a reload or a new sign-in does not lose it. */
const WATCH_SECONDS = 600;
const track = {
  all: {},
  load() { try { this.all = JSON.parse(sessionStorage.getItem('srvmon.track') || '{}'); } catch (e) { this.all = {}; } },
  save() { try { sessionStorage.setItem('srvmon.track', JSON.stringify(this.all)); } catch (e) { /* private mode */ } },
  get(name) { return Object.prototype.hasOwnProperty.call(this.all, name) ? this.all[name] : null; },
  waiting(name) { const x = this.get(name); return !!x && x.phase === 'wait'; },
  start(name, action, sure) {
    const n = nodes().find((x) => x.name === name);
    this.all[name] = { action, sure, at: serverNow(), real: Date.now() / 1000, phase: 'wait', boot: n ? bootTime(n) : null };
    delete state.checked[name]; this.save();
  },
  clear(name) { delete this.all[name]; this.save(); },
  /* Called with every fresh snapshot. */
  check() {
    let changed = false;
    for (const name of Object.keys(this.all)) {
      const x = this.all[name], n = nodes().find((k) => k.name === name);
      if (!n) { delete this.all[name]; changed = true; continue; }
      if (x.phase === 'done') { if (state.snap.time - x.doneAt > 1800) { delete this.all[name]; changed = true; } continue; }
      const boot = bootTime(n), fresh = n.state === 'up' && n.last_seen > x.at;
      let done = null;
      if (x.action === 'on') done = fresh ? 'on' : null;
      else if (x.action === 'reboot' || x.action === 'reset') done = fresh && known(boot) && (known(x.boot) ? boot > x.boot + 20 : boot > x.at - 30) ? 'back' : null;
      else if (n.state !== 'up') done = n.power && n.power.status === 'off' ? 'off' : n.state === 'down' ? 'lost' : null;
      const phase = done ? 'done' : state.snap.time - x.at > WATCH_SECONDS ? 'late' : 'wait';
      if (phase !== x.phase || (done && done !== x.result)) { Object.assign(x, { phase, result: done, doneAt: done ? state.snap.time : null }); changed = true; }
    }
    if (changed) this.save();
  },
};
const serverNow = () => (state.snap ? state.snap.time + Date.now() / 1000 - state.snapAt : Date.now() / 1000);
const bootTime = (n) => (n.state === 'up' && n.system && known(n.system.uptime) && known(n.last_seen) ? n.last_seen - n.system.uptime : null);
function trackWords(n) {
  const x = track.get(n.name);
  if (!x) return null;
  const min = Math.max(1, Math.ceil((serverNow() - x.at) / 60)), at = clock(x.doneAt, 'hm'), up = n.state === 'up';
  if (x.phase === 'done') return { kind: x.result === 'lost' ? 'info' : 'ok', text: { on: L(`켜졌습니다 · ${at}`, `Switched on · ${at}`), back: L(`다시 켜졌습니다 · ${at}`, `Restarted and back · ${at}`), off: L(`꺼졌습니다 · ${at}`, `Switched off · ${at}`),
    lost: L(`연결이 끊겼습니다 · ${at}. 전원까지 꺼졌는지는 여기서 확인할 수 없습니다.`, `Connection lost · ${at}. Whether the power is off cannot be confirmed from here.`) }[x.result] };
  if (x.phase === 'late') return { kind: 'warn', late: true, text: up ? L(`${min}분이 지났는데 아직 그대로 켜져 있습니다. 다음에 할 일: 명령이 전달됐는지 결과를 다시 보고, 다시 시도하세요.`, `After ${min} min it is still running as before. Next: check whether the command was accepted, then try again.`)
    : L(`${min}분이 지났는데 아직 응답이 없습니다. 다음에 할 일: 전원 상태를 확인하고, 그래도 모르겠으면 서버 앞에서 화면을 보세요.`, `No answer after ${min} min. Next: check the power state; if that does not help, look at the server's own screen.`) };
  const doing = { on: L('켜는 중', 'Switching on'), shutdown: L('종료하는 중', 'Shutting down'), reboot: L('재시작하는 중', 'Restarting'), off: L('강제로 끄는 중', 'Forcing it off'), reset: L('강제로 재시작하는 중', 'Forcing a restart') }[x.action];
  return { kind: 'info', text: L(`${doing} · ${min}분째 (다시 누르지 마세요)`, `${doing} · minute ${min} (do not press again)`) + (x.sure ? '' : L(' · 명령이 전달됐는지는 확실하지 않습니다', ' · it is not certain that the command arrived')) };
}
