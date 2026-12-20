# 관리하기

srvmon은 손이 많이 가지 않게 만들었습니다. **한 달에 5분**이면 됩니다. 명령은 모두 메인 서버에서 실행합니다.

## 한 달에 한 번, 5분

```sh
sudo /usr/local/bin/srvmonctl doctor
sudo /usr/local/bin/srvmonctl backup
```

1. **doctor**는 프로그램, 설정, 인증서 기간, 저장 공간, 시계, 방화벽, 서버마다 연결, 알림, 외부 접속을 한꺼번에 살펴봅니다. 줄마다 `정상`, `참고`, `문제`로 나오고, `문제` 아래의 `->` 뒤가 할 일입니다. 맨 위 `문제`부터 해결하고 다시 실행하세요.
2. **backup**은 설정, 열쇠, 휴대폰 코드, 기록을 파일 하나로 저장합니다. 파일을 **다른 컴퓨터에도** 복사해 두세요. 이 서버가 고장 나면 여기 있는 백업도 함께 사라집니다.
3. 알림을 쓴다면 `sudo /usr/local/bin/srvmonctl notify-test`로 실제로 도착하는지 봅니다.
4. 웹 화면에 로그인해 처음 보는 알림이 있는지 훑어봅니다.

백업 파일에는 비밀번호와 열쇠가 들어 있습니다. 메일로 보내거나 공유 폴더에 두지 마세요. 백업은 만든 뒤 바로 다시 읽어 보고, 읽히지 않으면 실패로 알립니다. 직접 만든 백업은 저절로 지워지지 않으니 `/var/backups/srvmon`에서 가끔 정리하세요. 업데이트나 복원 직전에 자동으로 만든 것(`before-…`)은 최근 3개만 남습니다.

## 업데이트

```sh
sudo /usr/local/bin/srvmonctl update --pull
```

`git clone`으로 받은 폴더에서 최신 버전을 받아 설치합니다. 인터넷에 연결되지 않은 서버라면 새 소스 폴더를 복사해 온 뒤 폴더를 적습니다.

```sh
sudo /usr/local/bin/srvmonctl update /home/본인계정/srvmon-new
```

하는 일은 순서대로 이렇습니다.

1. 무엇이 바뀌는지 보여 주고 물어봅니다.
2. 백업을 만듭니다.
3. 설치하고 제대로 응답하는지 확인합니다.
4. 문제가 있으면 **이전 버전으로 스스로 되돌립니다.** 중간에 Ctrl-C를 눌러도 되돌립니다.

도중에 SSH 연결이 끊겨도 서버 안에서 끝까지 진행됩니다. 결과는 `/var/log/srvmon-update.log`에 남습니다. 정전 등으로 중단됐다면 같은 명령을 다시 실행하세요. 중단된 것을 알아보고 온전한 버전으로 먼저 맞춥니다.

설정과 기록은 그대로입니다. 몇 초 동안 화면이 끊기고 모두 다시 로그인해야 합니다. 1.1 이하에는 이 명령이 아직 없습니다. 처음 한 번은 새 소스 폴더에 들어 있는 것을 쓰세요. 마찬가지로 백업하고, 실패하면 되돌립니다.

```sh
cd srvmon && git pull
sudo ./deploy/srvmonctl update .
```

이전 버전으로 되돌릴 때는 기록도 업데이트 직전으로 돌아갑니다. 그 사이 몇 분의 기록은 빠집니다.

**하부 서버**에 설치된 작은 프로그램도 새 기능(디스크 건강 읽기 등)을 쓰려면 바꿔야 합니다. 서버마다 [종료 권한 바꾸기](ADD_SERVER.ko.md#종료-권한-바꾸기)의 두 줄을 실행하세요. 바꾸지 않아도 예전 기능은 그대로 됩니다.

## 백업에서 되돌리기

```sh
sudo /usr/local/bin/srvmonctl restore /var/backups/srvmon/srvmon-날짜-시각.tar.gz
```

> **직접 만든 백업만 복원하세요.** 백업에는 누가 로그인하고 누가 서버를 끌 수 있는지까지 들어 있습니다. 남이 만든 파일을 복원하면 그 사람에게 서버를 넘겨주는 것과 같습니다.

파일이 온전한지 먼저 검사하고, 관리자 그룹·로그인 규칙·서버 주소처럼 **보안과 관련해 달라지는 것을 모두 보여 준 뒤** 물어봅니다. 모르는 변경이 있으면 `n`을 누르세요. **지금 상태도 따로 저장한 뒤** 바꿉니다. 잘못 되돌렸다면 화면에 나온 `before-restore-…` 파일로 다시 되돌리면 됩니다.

## 다른 서버로 옮기기

1. 옛 서버에서 `backup`을 만들고 새 서버로 안전하게 복사합니다(`scp`).
2. 새 서버에 srvmon을 설치합니다(`sudo ./install.sh`).
3. 새 서버에서 `restore`를 실행합니다.
4. 옛 서버에서 srvmon을 끕니다. 둘 다 켜 두면 알림이 두 번 옵니다.

```sh
sudo systemctl disable --now srvmon srvmon-helper srvmon-smart.timer
```

5. 새 서버에서 `doctor`를 실행합니다.

알아 둘 점:
- Linux 계정은 백업에 들어 있지 않습니다. 새 서버에도 로그인할 계정이 있어야 합니다.
- 하부 서버를 준비할 때 `--from`으로 메인 서버 주소를 정해 두었다면, 새 주소로 다시 준비해야 합니다.
- 인증서에는 옛 서버의 이름과 주소가 적혀 있습니다. 자체 서명 인증서라면 새로 만드세요: `sudo rm /etc/srvmon/tls/cert.pem /etc/srvmon/tls/key.pem` 뒤 `sudo ./install.sh`.

## 자주 하는 일

| 하고 싶은 일 | 명령 |
|---|---|
| 서버 추가 / 빼기 | `sudo /usr/local/bin/srvmonctl add-node` / `remove-node 이름` |
| 웹 페이지·포트·장비 점검 추가 / 빼기 | `sudo /usr/local/bin/srvmonctl add-check` / `remove-check 이름` |
| 설정 파일을 고친 뒤 적용(로그인 유지) | `sudo /usr/local/bin/srvmonctl reload` |
| `[server]`의 포트나 주소를 고친 뒤 | `sudo /usr/local/bin/srvmonctl restart` |
| 웹 터미널 켜기 / 끄기 ([안내](TERMINAL.ko.md)) | `sudo /usr/local/bin/srvmonctl terminal on` / `terminal off` |
| 메인 서버를 화면에서 끌 수 있게 / 없게 ([먼저 읽을 것](TERMINAL.ko.md#메인-서버-전원)) | `sudo /usr/local/bin/srvmonctl main-power on` / `main-power off` |
| 휴대폰 코드 만들기 / 지우기 / 목록 | `sudo /usr/local/bin/srvmonctl totp add 계정` / `totp remove 계정` / `totp list` |
| 알림 시험 | `sudo /usr/local/bin/srvmonctl notify-test` |

## 자주 생기는 문제

| 증상 | 해결 |
|---|---|
| 화면이 안 열림 | `doctor` 실행. `프로그램 실행`이 문제면 `sudo /usr/local/bin/srvmonctl restart` |
| 설정을 고친 뒤 시작되지 않음 | `doctor`가 틀린 곳의 이름을 알려 줍니다. 설명은 값 뒤가 아니라 **따로 한 줄**에 `#`으로 써야 하고, `[notify]` 같은 제목은 한 번만 나와야 합니다 |
| 인증서 기간이 끝남 | [인증서 바꾸기](INSTALL.ko.md#인증서-바꾸기) |
| 저장 공간이 모자람 | `[monitor]`의 `retention_days`(기록 보관 날수)를 줄이고 다시 시작 |
| 알림이 안 옴 | `notify-test`에 나온 이유 확인. 성공인데 안 보이면 스팸함. 처음에는 `위험`만 보냅니다(`min_level = warn`이면 `주의`도) |
| 알림이 너무 많이 옴 | 화면에서 그 알림을 "확인함"으로 표시하거나, 작업 중인 서버를 "점검 중"으로 표시 |
| ping 점검이 "확인 안 됨" | `sudo /usr/local/bin/srvmonctl restart`(오래된 Linux에서 필요한 권한을 다시 맞춥니다) |
| 휴대폰을 잃어버림 | 관리자가 `totp remove 계정` 뒤 `totp add 계정` |
| 디스크 건강이 안 보임 | 그 서버에 `smartmontools` 설치. 하부 서버라면 준비 파일도 새로 실행. 가상 머신과 일부 RAID 카드 뒤의 디스크는 읽지 못합니다 |

더 자세한 기록 보기: `sudo journalctl -u srvmon -u srvmon-helper -n 100`
