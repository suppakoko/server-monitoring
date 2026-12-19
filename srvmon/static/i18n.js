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
  appName: ['서버 현황', 'Our servers'],
  loginIntro: ['평소 이 서버에 접속할 때 쓰는 계정으로 로그인하세요.', 'Sign in with the account you normally use on this server.'],
  userId: ['계정 ID', 'Account ID'], password: ['비밀번호', 'Password'],
  login: ['로그인', 'Sign in'], loggingIn: ['확인하는 중…', 'Checking…'], logout: ['로그아웃', 'Sign out'],
  enterBoth: ['계정 ID와 비밀번호를 모두 입력하세요.', 'Enter both account ID and password.'],
  sessionEnded: ['로그인 시간이 끝났습니다. 다시 로그인하세요.', 'Your session has ended. Please sign in again.'],
  err_bad_credentials: ['계정 ID나 비밀번호가 맞지 않거나, 접속이 허용되지 않은 계정입니다.', 'Wrong account ID or password, or this account is not allowed here.'],
  err_locked: ['비밀번호를 여러 번 틀려서 잠시 잠겼습니다. {n}분쯤 뒤에 다시 시도하세요. 아무 명령도 실행하지 않았습니다.', 'Too many wrong passwords. Locked for now; try again in about {n} min. No command was run.'],
  err_bad_password: ['비밀번호가 맞지 않습니다. 아무 명령도 실행하지 않았습니다.', 'Wrong password. No command was run.'],
  err_auth_unavailable: ['비밀번호를 확인하는 프로그램이 응답하지 않습니다. 담당자에게 알려 주세요. 아무 명령도 실행하지 않았습니다.', 'The password check is not answering. Tell the person in charge. No command was run.'],
  err_read_only: ['외부에서 접속 중이라 보기만 할 수 있습니다. 아무 명령도 실행하지 않았습니다. 내부 네트워크에서 접속해 다시 하세요.', 'You are connected from outside and can only look. No command was run. Connect from the internal network to do this.'],
  err_otp_required: ['인증 앱의 6자리 숫자도 필요합니다. 아무 명령도 실행하지 않았습니다.', 'The 6-digit code of your authenticator app is needed too. No command was run.'],
  err_otp_not_set_up: ['비밀번호는 맞지만, 이 계정은 2단계 로그인이 아직 준비되지 않아 여기서는 들어갈 수 없습니다. 담당자에게 "2단계 로그인을 등록해 달라"고 요청하세요.', 'The password is right, but two-step sign-in has not been set up for this account, so you cannot get in from here. Ask the person in charge to set it up for you.'],
  err_busy: ['지금 요청이 몰려 있습니다. 10초쯤 뒤에 다시 하세요.', 'Busy right now. Try again in about 10 seconds.'],
  err_bad_host: ['이 주소로는 접속할 수 없게 되어 있습니다. 담당자가 알려 준 주소를 쓰세요.', 'This address is not set up for access. Use the address you were given.'],
  err_note_required: ['무엇을 했는지 적어 주세요.', 'Please write what was done.'],
  err_unknown_event: ['이미 끝난 문제입니다. 화면을 새로 고치면 사라집니다.', 'This problem is already over. It disappears when the page refreshes.'],
  err_csrf: ['화면이 오래됐습니다. 새로 고친 뒤 다시 하세요.', 'This page is out of date. Reload it and try again.'],
  err_confirm_required: ['메인 서버 이름을 정확히 입력해야 합니다. 아무 명령도 실행하지 않았습니다.', 'Type the main server name exactly. No command was run.'],
  err_forbidden: ['관리자만 할 수 있는 일입니다.', 'Only administrators can do this.'],
  err_network: ['서버에 연결할 수 없습니다. 인터넷(네트워크) 연결을 확인하세요.', 'Cannot reach the server. Check your network connection.'],
  err_timeout: ['서버가 제때 응답하지 않았습니다.', 'The server did not answer in time.'],
  err_internal: ['서버 프로그램에 오류가 났습니다. 잠시 뒤 다시 하고, 계속되면 담당자에게 알려 주세요.', 'The server program had an error. Try again shortly; if it continues, tell the person in charge.'],
  err_unknown: ['요청을 처리하지 못했습니다.', 'The request failed.'],

  tab_home: ['서버 현황', 'Servers'], tab_jobs: ['작업', 'Jobs'], tab_problems: ['문제·저장 공간', 'Problems & storage'], tab_usage: ['사용량', 'Usage'],
  tab_power: ['전원', 'Power'], tab_history: ['활동 기록', 'Activity'], tab_add: ['서버 추가', 'Add a server'], tab_help: ['도움말', 'Help'], tab_settings: ['설정', 'Settings'],
  mainNav: ['주요 메뉴', 'Main menu'], menu: ['메뉴', 'Menu'], admin: ['관리자', 'administrator'],
  theme: ['화면 색', 'Colours'], theme_auto: ['자동', 'Auto'], theme_light: ['밝게', 'Light'], theme_dark: ['어둡게', 'Dark'], language: ['언어', 'Language'],
  updated: ['{t} 기준', 'as of {t}'],
  staleBanner: ['이 화면이 서버와 연결되지 않아 {t}에 받은 예전 내용을 보여 주고 있습니다. 자동으로 다시 연결하는 중입니다.', 'This page has lost its connection and shows what it received at {t}. Reconnecting automatically.'],
  loading: ['불러오는 중…', 'Loading…'], none: ['없음', 'None'], close: ['닫기', 'Close'], cancel: ['취소', 'Cancel'], refresh: ['새로 고침', 'Refresh'],
  all: ['전체', 'All'], main: ['메인 서버', 'Main server'], server: ['서버', 'Server'], user: ['사용자', 'User'], name: ['이름', 'Name'], group: ['묶음', 'Group'], state: ['상태', 'State'],
  memory: ['메모리', 'Memory'], jobs: ['작업', 'Jobs'], used: ['사용 중', 'Used'], total: ['전체', 'Total'], usage: ['사용률', 'In use'], cores: ['코어', 'Cores'],
  load: ['부하', 'Load'], loadTip: ['CPU를 쓰거나 기다리는 일의 수(최근 1분 평균). 코어 수보다 크면 줄이 밀려 있다는 뜻입니다.', 'Tasks using or waiting for CPU, 1-minute average. Above the core count means a queue.'],
  rx: ['받기', 'In'], tx: ['보내기', 'Out'], read: ['읽기', 'Read'], write: ['쓰기', 'Write'], temp: ['온도', 'Temperature'], uptime: ['켜진 뒤', 'Up for'],
  network: ['네트워크', 'Network'],
  r1h: ['1시간', '1 hour'], r24h: ['하루', '1 day'], r7d: ['7일', '7 days'], r30d: ['30일', '30 days'], range: ['기간', 'Period'],
  chartUse: ['얼마나 썼나 (%)', 'How busy (%)'], chartNet: ['네트워크로 주고받은 양 (1초당)', 'Network traffic (per second)'], chartTemp: ['온도 (°C)', 'Temperature (°C)'],
  now: ['지금', 'Now'], avg: ['이 기간 평균', 'Average of period'], max: ['이 기간 최고', 'Highest of period'], series: ['항목', 'Item'],
  chartHelp: ['좌우 화살표 키로 시각별 값을 볼 수 있습니다.', 'Use the left and right arrow keys to read values.'],
  noHistory: ['아직 저장된 기록이 없습니다.', 'Nothing recorded yet.'],
  js_run: ['실행 중', 'Running'], js_wait: ['아직 시작 전', 'Not started yet'], js_hold: ['멈춰 둠', 'On hold'], js_done: ['끝남', 'Finished'], js_fail: ['실패', 'Failed'], js_end: ['마무리 중', 'Finishing'],
  a_on: ['켜기', 'Switch on'], a_shutdown: ['종료', 'Shut down'], a_reboot: ['재시작', 'Restart'], a_off: ['강제 끄기', 'Force off'], a_reset: ['강제 재시작', 'Force restart'], a_status: ['전원 상태 확인', 'Check power state'],
  d: ['일', 'd'], h: ['시간', 'h'], m: ['분', 'min'], s: ['초', 's'],
};
let lang = prefs.get('lang', 'ko') === 'en' ? 'en' : 'ko';
document.documentElement.lang = lang;
function setLang(l) { lang = l; prefs.set('lang', l); document.documentElement.lang = l; }
/* Two ways to write text: t(key) for short labels used in several places, L(ko, en) for sentences next to their code. */
function L(ko, en) { return lang === 'en' ? en : ko; }
function t(key, vars) {
  const entry = TEXT[key];
  if (!entry) return key;
  return entry[lang === 'en' ? 1 : 0].replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] !== undefined ? String(vars[k]) : m));
}
