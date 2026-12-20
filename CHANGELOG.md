# 바뀐 점

## 1.3.0

**새 기능** (둘 다 처음에는 꺼져 있고 관리자만 씁니다. [안내](docs/TERMINAL.ko.md))
- **웹 터미널**: 브라우저에서 메인 서버와 하부 서버의 명령 창을 엽니다. 그 서버의 본인 계정과 비밀번호로 로그인하며, srvmon이 권한을 더 주지 않습니다. 켜기: `sudo /usr/local/bin/srvmonctl terminal on`
- **메인 서버 전원을 명령으로 허용**: `sudo /usr/local/bin/srvmonctl main-power on`. 끄면 화면에서 다시 켤 수 없다는 점을 먼저 알려 줍니다.
- 로그인한 사람을 관리자 그룹에서 빼거나 계정을 잠그면 1분쯤 안에 적용됩니다. 전에는 다시 로그인할 때까지 그대로였습니다.
- `doctor`가 두 기능의 상태와, 터미널이 실제로 연결될 수 있는지 봅니다.

**고친 것**
- 백업과 업데이트가 드물게 `No such file or directory`로 시작 전에 멈추던 문제. 1.2에서 올릴 때 이 말이 나오면 같은 명령을 한 번 더 실행하세요. 바뀐 것은 없습니다.
- 오래된 SSH(OpenSSH 8.4 이하)가 확인하지 않은 주소를 신뢰 목록(`known_hosts`)에 스스로 더하던 것을 막았습니다.

**올리기 전에 확인하세요**
- 터미널과 메인 서버 전원은 직접 켜기 전에는 꺼져 있습니다. `sudo /usr/local/bin/srvmonctl update --pull`로 올립니다.
- 외부 접속을 쓴다면 예시 파일의 터미널 부분을 보세요. Cloudflare를 쓰면 `^/api/terminal`을 막는 규칙을 기존 설정에도 넣기를 권합니다.
- VPN으로 들어온 사람은 내부 사용자로 봅니다. 터미널을 켠다면 `[auth] totp = always`를 권합니다([설명](docs/TERMINAL.ko.md#vpn으로-접속하는-경우)).

**English summary**: a terminal in the browser for administrators (`srvmonctl terminal on|off`, off by default; people sign in to the server with their own account, srvmon adds no rights, what is typed is not recorded) and `srvmonctl main-power on|off` for shutdown and restart of the main node (a shutdown cannot be undone from the page). Removing somebody from the administrators or locking the account now takes effect within about a minute. The terminal and main node power stay off unless you switch them on.

## 1.2.0

**새 기능**
- **알림**: 서버가 멈추거나 문제가 생기면 메일, Slack, Teams, Discord, 텔레그램, 웹훅으로 알립니다. 해결되면 다시 알립니다. "확인함"과 "점검 중" 표시로 알림을 멈출 수 있습니다.
- **서비스 점검**: 웹 페이지(인증서 기간 포함), 포트, ping.
- **디스크**: 고장 징후(SMART) 읽기, 저장 공간이 언제 찰지 예측.
- **GPU**: 어떤 프로그램이 쓰는지, 사람별 GPU 사용 시간.
- **밖에서 보기**: 프록시 뒤에서 비밀번호와 휴대폰 인증 코드로 로그인. 기본은 보기 전용. ([안내](docs/REMOTE_ACCESS.ko.md))
- **관리 명령**: `doctor`(한꺼번에 점검), `backup`, `restore`, `update`(실패하면 스스로 되돌림), `reload`, `notify-test`, `totp`, `add-check`. ([안내](docs/MAINTENANCE.ko.md))
- 서버마다 다른 경고 기준, Prometheus용 `/metrics`, 상태 확인용 `/healthz`.
- 서버를 추가하거나 빼도 로그인이 풀리지 않습니다.

**올리기 전에 확인하세요**
- 1.1에서 올릴 때는 새 소스 폴더에서 `sudo ./deploy/srvmonctl update .`를 쓰면 백업하고, 실패하면 1.1로 되돌립니다.
- 설정의 `pam_service`는 이제 `srvmon`이거나 `srvmon`으로 시작해야 합니다. 다른 값(예: `sshd`)이면 **아무것도 바꾸지 않고 멈춥니다.** 그 줄을 지우고, 로그인 규칙을 바꿔야 한다면 `/etc/pam.d/srvmon`을 고치세요.
- 하부 서버에 접속할 때 `/etc/ssh/ssh_config`와 `~/.ssh/config`를 더는 읽지 않습니다. 거기에 적어 둔 경유 서버(ProxyJump)로만 닿는 서버는 연결되지 않습니다. 메인 서버에서 바로 닿는 주소를 쓰세요.
- 디스크 건강과 GPU 사용 프로그램을 하부 서버에서도 보려면 새 `node-setup.sh`를 그 서버에서 한 번 더 실행하세요. 하지 않아도 예전 기능은 그대로 됩니다.
- 기록 데이터베이스의 형식이 바뀝니다. `update`로 되돌릴 때는 업데이트 직전 기록으로 함께 돌아갑니다.

**English summary**: notifications (mail, Slack, Teams, Discord, Telegram, webhook) with acknowledgement and maintenance; web, port and ping checks; SMART and disk-full forecast; GPU use per person; access through a reverse proxy with phone codes, read-only by default; `doctor`, `backup`, `restore`, `update` with automatic roll-back, `reload`, `notify-test`, `totp`, `add-check`; `/metrics` and `/healthz`. Before upgrading: `pam_service` must be `srvmon` or start with it (otherwise the upgrade stops before changing anything); ssh configuration files, and so jump hosts in them, are no longer read; run `node-setup.sh` again on sub nodes for SMART. From 1.1 use `sudo ./deploy/srvmonctl update .` in the new source folder.

## 1.1.0

- 질문에 답하며 서버를 추가하는 `add-node`, 한국어 메시지, 처음 쓰는 사람을 위한 화면과 [서버 추가 안내](docs/ADD_SERVER.ko.md).

## 1.0.0

- 첫 공개: Linux 계정 로그인, 상태 보기, 기록, 전원 관리.
