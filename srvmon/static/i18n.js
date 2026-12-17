'use strict';
/* Preferences (theme, language) and all UI text. Loaded before first paint so the theme does not flash. */
const prefs = {
  get(key, fallback) {
    try { const v = localStorage.getItem('srvmon.' + key); return v === null ? fallback : v; } catch (e) { return fallback; }
  },
  set(key, value) { try { localStorage.setItem('srvmon.' + key, value); } catch (e) { /* private mode */ } },
};
function applyTheme(theme) {
  if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;
}
applyTheme(prefs.get('theme', 'auto'));

/* key: [Korean, English] */
const TEXT = {
  appName: ['서버 모니터링', 'Server monitor'],
  loginIntro: ['이 서버의 Linux 계정으로 로그인하세요.', 'Sign in with your Linux account on this server.'],
  userId: ['Linux 계정 ID', 'Linux account ID'],
  password: ['비밀번호', 'Password'],
  login: ['로그인', 'Sign in'], loggingIn: ['확인하는 중…', 'Checking…'], logout: ['로그아웃', 'Sign out'],
  enterBoth: ['계정 ID와 비밀번호를 모두 입력하세요.', 'Enter both account ID and password.'],
  sessionEnded: ['로그인 시간이 끝났습니다. 다시 로그인하세요.', 'Your session has ended. Please sign in again.'],
  err_bad_credentials: ['계정 ID나 비밀번호가 맞지 않거나, 접속이 허용되지 않은 계정입니다.', 'Wrong account ID or password, or this account is not allowed here.'],
  err_locked: ['비밀번호를 여러 번 틀려서 잠시 잠겼습니다. {n}분쯤 뒤에 다시 시도하세요.', 'Too many failed attempts. Locked for now; try again in about {n} min.'],
  err_bad_password: ['비밀번호가 맞지 않습니다. 아무 명령도 실행하지 않았습니다.', 'Wrong password. Nothing was executed.'],
  err_auth_unavailable: ['비밀번호를 확인하는 서비스가 응답하지 않습니다. 관리자에게 알려 주세요. 아무 명령도 실행하지 않았습니다.', 'The password check service is not answering. Tell the administrator. Nothing was executed.'],
  err_csrf: ['화면이 오래됐습니다. 새로 고친 뒤 다시 하세요.', 'This page is out of date. Reload it and try again.'],
  err_confirm_required: ['메인노드 이름을 정확히 입력해야 합니다.', 'Type the main node name exactly.'],
  err_forbidden: ['관리자만 할 수 있는 작업입니다.', 'Only administrators can do this.'],
  err_network: ['서버에 연결할 수 없습니다. 네트워크나 서버 상태를 확인하세요.', 'Cannot reach the server. Check the network or the server.'],
  err_timeout: ['서버가 제때 응답하지 않았습니다.', 'The server did not answer in time.'],
  err_unknown: ['요청을 처리하지 못했습니다.', 'The request failed.'],

  tab_monitor: ['모니터링', 'Monitor'], tab_jobs: ['작업', 'Jobs'], tab_status: ['상태', 'Health'],
  tab_report: ['보고서', 'Reports'], tab_power: ['전원 관리', 'Power'], tab_audit: ['기록', 'Audit log'],
  mainNav: ['주요 메뉴', 'Main menu'], admin: ['관리자', 'admin'],
  theme: ['화면 색', 'Theme'], theme_auto: ['화면: 자동', 'Theme: auto'], theme_light: ['화면: 밝게', 'Theme: light'], theme_dark: ['화면: 어둡게', 'Theme: dark'],
  language: ['언어', 'Language'],
  updated: ['갱신 {t}', 'Updated {t}'],
  staleBanner: ['서버가 응답하지 않습니다. 아래는 {t}에 받은 예전 값입니다. 자동으로 다시 연결하는 중입니다.', 'The server is not answering. Values below are old, received at {t}. Reconnecting automatically.'],
  loading: ['불러오는 중…', 'Loading…'], none: ['없음', 'None'], close: ['닫기', 'Close'], cancel: ['취소', 'Cancel'], refresh: ['새로 고침', 'Refresh'],

  nodes: ['노드', 'Nodes'], node: ['노드', 'Node'], state: ['상태', 'State'],
  up: ['정상', 'Up'], down: ['응답 없음', 'Down'], unknown: ['확인 안 됨', 'Unknown'], old: ['오래된 값', 'Stale'],
  main: ['메인', 'Main'],
  nodesTip: ['노드 = 이 화면에서 함께 관리하는 서버 한 대', 'Node = one server managed here'],
  avgCpu: ['평균 CPU', 'Average CPU'], avgCpuTip: ['응답한 노드들의 CPU 사용률 평균. 모르는 노드는 계산에서 뺍니다.', 'Mean CPU use of nodes that answered. Unknown nodes are left out.'],
  memory: ['메모리', 'Memory'], memSumTip: ['응답한 노드 전체의 사용량 ÷ 전체 용량', 'Total used ÷ total installed on nodes that answered'],
  gpuTip: ['GPU = 그래픽·AI 계산용 장치. 응답한 장치의 사용률 평균.', 'Average use of GPUs that answered'],
  alerts: ['알림', 'Alerts'], crit: ['위험', 'Critical'], warn: ['주의', 'Warning'],
  ofN: ['{a} / {b}대', '{a} / {b}'], gpuCount: ['{n}개 평균', 'avg of {n}'], noGpu: ['GPU 없음', 'No GPU'],
  nodesN: ['{n}대', '{n} nodes'],

  filter: ['노드 찾기', 'Find nodes'], filterPh: ['all · 1-4,7 · 이름 일부', 'all · 1-4,7 · part of a name'],
  filterTip: ['all = 전체, 1-4,7 = 이름 끝 번호가 1~4번과 7번, 글자 = 이름·그룹에 들어간 글자. 쉼표로 여러 개를 이을 수 있습니다.', 'all = everything; 1-4,7 = nodes whose name ends in 1 to 4 and 7; text = part of a name or group. Separate with commas.'],
  showing: ['{b}대 중 {a}대 표시', '{a} of {b} nodes'], noMatch: ['조건에 맞는 노드가 없습니다.', 'No node matches.'],
  columns: ['열 개수', 'Columns'], auto: ['자동', 'Auto'], view: ['보기', 'View'], tiles: ['타일', 'Tiles'], table: ['표', 'Table'],
  legend: ['색 = 사용률', 'Colour = use'], legendUnknown: ['– 모름', '– unknown'],
  all: ['전체', 'All'], group: ['그룹', 'Group'],

  load: ['부하', 'Load'], loadTip: ['CPU를 쓰거나 기다리는 작업 수(최근 1분 평균). 코어 수보다 크면 밀려 있다는 뜻입니다.', 'Tasks using or waiting for CPU, 1-minute average. Above the core count means a queue.'],
  load3: ['부하 (1·5·15분)', 'Load (1/5/15 min)'],
  swap: ['스왑', 'Swap'], swapTip: ['메모리가 모자랄 때 디스크를 대신 쓰는 공간. 많이 쓰면 느려집니다.', 'Disk space used when memory runs short. Heavy use is slow.'],
  rx: ['받기', 'In'], tx: ['보내기', 'Out'], network: ['네트워크', 'Network'], netTip: ['회선 속도 대비 사용률. 회선 속도를 모르면 전송 속도를 보여 줍니다.', 'Use relative to link speed; shows the rate if link speed is unknown.'],
  diskIo: ['디스크 읽기/쓰기', 'Disk read/write'], read: ['읽기', 'Read'], write: ['쓰기', 'Write'],
  temp: ['온도', 'Temp'], temps: ['온도', 'Temperatures'], tempTip: ['그 노드에서 가장 뜨거운 센서 값', 'Hottest sensor on the node'],
  jobs: ['작업', 'Jobs'], uptime: ['켜진 시간', 'Uptime'], users: ['접속자', 'Logged-in users'], power: ['전원', 'Power'],
  jobsTip: ['작업 관리 프로그램(Slurm, PBS 등)이 이 노드에 배정한 작업 수', 'Jobs placed on this node by the scheduler (Slurm, PBS, …)'],

  system: ['시스템', 'System'], os: ['운영체제', 'OS'], kernel: ['커널', 'Kernel'], cpuModel: ['CPU 모델', 'CPU model'], cores: ['코어 수', 'Cores'], address: ['주소', 'Address'], lastSeen: ['마지막 응답', 'Last answer'],
  perCore: ['코어별 사용률', 'Use per core'], iowait: ['디스크 대기', 'Disk wait'], iowaitTip: ['CPU가 디스크를 기다리느라 쉰 시간의 비율(iowait). 높으면 디스크가 병목일 수 있습니다.', 'Share of time the CPU sat waiting for disks (iowait). High values may mean a disk bottleneck.'],
  coreN: ['코어 {n}: {v}', 'Core {n}: {v}'],
  filesystems: ['저장 공간', 'Storage'], mount: ['위치', 'Mounted at'], device: ['장치', 'Device'], type: ['형식', 'Type'], used: ['사용', 'Used'], total: ['전체', 'Total'], usage: ['사용률', 'Use'],
  raid: ['RAID', 'RAID'], raidTip: ['디스크 여러 개를 묶어 하나가 고장 나도 견디게 하는 구성', 'Several disks combined so that one can fail without data loss'],
  raid_ok: ['정상', 'OK'], raid_degraded: ['디스크 빠짐', 'Degraded'], raid_rebuilding: ['복구 중', 'Rebuilding'],
  failed: ['실패한 서비스', 'Failed services'], failedTip: ['운영체제가 자동 실행하는 프로그램(서비스) 중 멈춘 것', 'Background services that stopped with an error'],
  iface: ['연결 장치', 'Interface'], speed: ['회선 속도', 'Link speed'], gpuMem: ['GPU 메모리', 'GPU memory'], watt: ['전력', 'Power'], name: ['이름', 'Name'], sensor: ['센서', 'Sensor'],
  history: ['지난 기록', 'History'], range: ['기간', 'Range'], r1h: ['1시간', '1 h'], r24h: ['24시간', '24 h'], r7d: ['7일', '7 d'], r30d: ['30일', '30 d'],
  chartUse: ['사용률 (%)', 'Use (%)'], chartNet: ['네트워크 (초당)', 'Network (per second)'], chartTemp: ['온도 (°C)', 'Temperature (°C)'],
  now: ['최근', 'Latest'], avg: ['평균', 'Average'], max: ['최대', 'Max'], series: ['항목', 'Series'],
  chartHelp: ['좌우 화살표 키로 시각별 값을 볼 수 있습니다.', 'Use the left and right arrow keys to read values.'],
  noHistory: ['이 기간에 저장된 기록이 없습니다.', 'Nothing recorded in this period.'],
  processes: ['실행 중인 프로그램', 'Processes'], pid: ['번호(PID)', 'PID'], user: ['사용자', 'User'], command: ['프로그램', 'Command'], cpuCoreTip: ['코어 하나 기준 %. 코어 4개를 꽉 쓰면 400%입니다.', '% of one core; four busy cores read 400%.'],
  rss: ['메모리 양', 'Memory size'], pstate: ['상태', 'State'], action: ['작업', 'Action'],
  procSearch: ['프로그램·사용자 찾기', 'Find command or user'], procShowing: ['{b}개 중 {a}개 표시', '{a} of {b} shown'],
  ps_R: ['실행', 'Running'], ps_S: ['대기', 'Sleeping'], ps_D: ['디스크 대기', 'Disk wait'], ps_Z: ['끝남(정리 전)', 'Zombie'], ps_T: ['멈춤', 'Stopped'], ps_I: ['쉼', 'Idle'],
  endProcess: ['끝내기', 'End'], endTitle: ['프로그램 끝내기', 'End process'], endAsk: ['{node}에서 아래 프로그램을 끝냅니다. 저장하지 않은 작업은 사라질 수 있습니다.', 'This ends the process below on {node}. Unsaved work may be lost.'],
  sigTerm: ['정상 종료 요청 (권장)', 'Ask it to exit (recommended)'], sigTermD: ['프로그램이 정리할 시간을 줍니다.', 'Gives the program time to clean up.'],
  sigKill: ['강제 종료', 'Force kill'], sigKillD: ['정상 종료가 안 될 때만 쓰세요. 즉시 끊깁니다.', 'Only if it ignores the normal request. Stops at once.'],
  endDone: ['종료 요청을 보냈습니다.', 'Signal sent.'],
  nodeDown: ['이 노드에서 응답이 없어 현재 값을 알 수 없습니다.', 'This node is not answering, so current values are unknown.'],
  reason: ['이유', 'Reason'],

  noScheduler: ['작업 관리 프로그램이 없습니다', 'No job scheduler found'],
  noSchedulerD: ['이 서버에는 Slurm이나 PBS 같은 작업 관리 프로그램이 설치되어 있지 않습니다. 설치하면 여기에 작업 목록이 나타납니다. 다른 기능은 그대로 쓸 수 있습니다.', 'This server has no scheduler such as Slurm or PBS. Once installed, jobs will be listed here. Everything else works without it.'],
  jobsFail: ['작업 목록을 가져오지 못했습니다.', 'Could not read the job list.'], noJobs: ['지금은 작업이 없습니다.', 'There are no jobs right now.'],
  jobId: ['작업 번호', 'Job ID'], queue: ['대기열', 'Queue'], elapsed: ['실행 시간', 'Elapsed'], jobSearch: ['작업·사용자 찾기', 'Find job or user'],
  js_run: ['실행 중', 'Running'], js_wait: ['대기', 'Waiting'], js_hold: ['보류', 'Held'], js_done: ['완료', 'Done'], js_fail: ['실패', 'Failed'], js_end: ['마무리 중', 'Finishing'],
  scheduler: ['작업 관리 프로그램', 'Scheduler'],

  noAlerts: ['알림이 없습니다.', 'No alerts.'], content: ['내용', 'Detail'], level: ['수준', 'Level'],
  sharedBy: ['노드 {n}대가 함께 사용', 'shared by {n} nodes'], noRaid: ['확인된 RAID가 없습니다.', 'No RAID reported.'], noFailed: ['실패한 서비스가 없습니다.', 'No failed services.'], noData: ['자료가 없습니다.', 'No data.'],
  notReported: ['{n}대는 응답이 없어 빠져 있습니다: {list}', '{n} not answering and left out: {list}'], service: ['서비스', 'Service'],

  perNode: ['노드별 사용량', 'Use per node'], perUser: ['사용자별 사용량', 'Use per user'], coreHours: ['코어·시간', 'Core-hours'],
  coreHoursTip: ['CPU 코어 1개를 1시간 꽉 쓰면 1. 코어 8개를 2시간 쓰면 16입니다.', 'One core fully busy for one hour is 1; eight cores for two hours is 16.'],
  cpuAvg: ['CPU 평균', 'CPU avg'], cpuMax: ['CPU 최대', 'CPU max'], memAvg: ['메모리 평균', 'Memory avg'], memMax: ['메모리 최대', 'Memory max'],
  rxTotal: ['받은 양', 'Received'], txTotal: ['보낸 양', 'Sent'], upPct: ['응답한 비율', 'Answered'], upPctTip: ['이 기간의 확인 횟수 중 노드가 응답한 비율', 'Share of checks in this period the node answered'],
  samples: ['기록 수', 'Samples'], csv: ['CSV 내려받기', 'Download CSV'],

  pwIntro: ['노드를 고른 뒤 할 일을 누르세요. 누른 뒤 한 번 더 확인합니다.', 'Select nodes, then choose an action. You will be asked to confirm.'],
  selected: ['{n}대 선택', '{n} selected'], selectedHidden: ['(화면에 안 보이는 {n}대 포함)', '({n} not shown by the filter)'], selectShown: ['보이는 노드 모두 선택', 'Select all shown'], clearSel: ['선택 해제', 'Clear selection'], selectNode: ['{n} 선택', 'Select {n}'],
  normalActions: ['일반', 'Normal'], forcedActions: ['강제 (정상 종료가 안 될 때만)', 'Forced (only if normal fails)'],
  a_on: ['켜기', 'Power on'], a_shutdown: ['종료', 'Shut down'], a_reboot: ['재시작', 'Restart'], a_off: ['강제 끄기', 'Force off'], a_reset: ['강제 재시작', 'Force restart'], a_status: ['전원 상태 확인', 'Check power state'],
  p_on: ['켜짐', 'On'], p_off: ['꺼짐', 'Off'], p_unknown: ['확인 안 됨', 'Unknown'],
  canDo: ['가능한 작업', 'Available actions'], cannot: ['할 수 없는 작업과 이유', 'Unavailable, and why'],
  why_main_never: ['메인노드는 이 화면이 돌아가는 서버라 지원하지 않습니다', 'not supported on the main node, which runs this page'],
  why_main_conf: ['설정에서 메인노드 전원 제어가 꺼져 있습니다 (allow_main_power)', 'main node power control is off in the settings (allow_main_power)'],
  why_on: ['원격 전원 장치(IPMI)나 MAC 주소가 설정되지 않았습니다', 'no remote power controller (IPMI) or MAC address configured'],
  why_ipmi: ['원격 전원 장치(IPMI)가 설정되지 않았거나 메인노드에 ipmitool이 없습니다', 'no remote power controller (IPMI) configured, or ipmitool is missing on the main node'],
  why_soft: ['이 노드에는 원격 종료가 설정되지 않았습니다', 'remote shutdown is not configured for this node'],
  canCount: ['{a}/{b}대 가능', '{a} of {b} possible'],
  c_on: ['꺼져 있는 노드의 전원을 켭니다. 부팅에는 몇 분 걸릴 수 있습니다.', 'Turns the nodes on. Booting can take a few minutes.'],
  c_shutdown: ['운영체제를 정상 종료하고 전원을 끕니다. 실행 중인 작업과 접속은 모두 끝납니다.', 'Shuts the system down cleanly and powers off. All running jobs and logins end.'],
  c_reboot: ['운영체제를 정상 종료한 뒤 다시 켭니다. 실행 중인 작업과 접속은 모두 끝납니다.', 'Restarts the system cleanly. All running jobs and logins end.'],
  c_off: ['전원 플러그를 뽑는 것과 같습니다. 저장되지 않은 자료가 사라지고 파일이 손상될 수 있습니다.', 'Same as pulling the plug. Unsaved data is lost and files may be damaged.'],
  c_reset: ['본체의 리셋 버튼을 누르는 것과 같습니다. 저장되지 않은 자료가 사라지고 파일이 손상될 수 있습니다.', 'Same as pressing the reset button. Unsaved data is lost and files may be damaged.'],
  targetN: ['대상 {n}대', '{n} target nodes'], excludedN: ['제외 {n}대 (이 작업을 할 수 없음)', '{n} left out (action not available)'], inUse: ['접속자 {u}명', '{u} logged in'], jobsN: ['작업 {n}개', '{n} jobs'],
  mainWarn: ['메인노드가 포함되어 있습니다', 'The main node is included'],
  mainWarn_shutdown: ['메인노드를 끄면 이 화면도 함께 꺼집니다. 여기서는 다시 켤 수 없어 서버 앞에 가서 직접 켜야 할 수 있습니다.', 'This page goes down with it and cannot turn it back on. Someone may have to press the power button in person.'],
  mainWarn_reboot: ['메인노드가 다시 켜질 때까지 이 화면과 다른 노드의 관리 기능이 모두 멈춥니다.', 'This page and control of all other nodes stop until it is back.'],
  typeMain: ['계속하려면 메인노드 이름 {n} 을(를) 입력하세요', 'Type the main node name {n} to continue'],
  pwAgain: ['본인 확인: {u} 계정의 비밀번호', 'Confirm it is you: password for {u}'],
  execute: ['{n}대 {a}', '{a}: {n} nodes'], executing: ['실행하는 중… 노드 수에 따라 시간이 걸립니다.', 'Working… this can take a while with many nodes.'],
  uncertain: ['결과를 확인하지 못했습니다. 명령이 이미 전달됐을 수 있으니, 다시 누르기 전에 노드 상태를 확인하세요.', 'The outcome is unknown. The command may already have been sent, so check the nodes before trying again.'],
  results: ['결과: {a}', 'Result: {a}'], resOk: ['성공', 'OK'], resFail: ['실패', 'Failed'], resSummary: ['성공 {a} · 실패 {b}', '{a} OK · {b} failed'], lastResult: ['최근 실행 결과', 'Latest result'],

  auditIntro: ['로그인, 전원 조작, 프로그램 종료 기록입니다. 최근 것부터 최대 200건을 보여 줍니다.', 'Sign-ins, power actions and ended processes; the latest 200, newest first.'],
  time: ['시각', 'Time'], ip: ['접속 주소', 'From'], target: ['대상', 'Target'], result: ['결과', 'Result'], search: ['찾기', 'Search'], noAudit: ['기록이 없습니다.', 'No entries.'],
  d: ['일', 'd'], h: ['시간', 'h'], m: ['분', 'min'], s: ['초', 's'],
};
let lang = prefs.get('lang', 'ko') === 'en' ? 'en' : 'ko';
document.documentElement.lang = lang;
function setLang(l) { lang = l; prefs.set('lang', l); document.documentElement.lang = l; }
function t(key, vars) {
  const entry = TEXT[key];
  if (!entry) return key;
  return entry[lang === 'en' ? 1 : 0].replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] !== undefined ? String(vars[k]) : m));
}
