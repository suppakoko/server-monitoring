# srvmon 설치 설명서

빠른 설치는 [README](../README.md)를 보세요. 여기서는 설치가 무엇을 바꾸는지와 세부 설정을 설명합니다.

## 필요한 것

| | 메인노드 | 하부 노드 |
|---|---|---|
| 운영체제 | systemd를 쓰는 Linux | Linux |
| 프로그램 | python3 (3.6 이상), openssl, SSH 클라이언트 | SSH 서버, awk, sudo(보기만 할 때는 불필요) |
| 선택 | ipmitool(IPMI 전원), nvidia-smi(GPU), smartmontools(디스크 건강) | nvidia-smi(GPU), smartmontools(디스크 건강) |
| 네트워크 | 사용자 → 메인노드 8443 | 메인노드 → 하부 노드 22(SSH) |

메인노드가 인터넷에 연결되어 있지 않아도 됩니다. 소스 폴더를 USB 등으로 복사해 `sudo ./install.sh`를 실행하면 됩니다.

## install.sh가 하는 일

먼저 검사만 합니다. 프로그램이 모자라거나 포트가 쓰이고 있으면 이 단계에서 멈추고 아무것도 바꾸지 않습니다. 통과하면 다음을 만듭니다.

| 위치 | 내용 | 다시 설치하면 |
|---|---|---|
| `/opt/srvmon` | 프로그램 | 새것으로 바뀜 |
| `/etc/srvmon/srvmon.conf` | 설정 | 그대로 |
| `/etc/srvmon/tls/` | HTTPS 인증서와 열쇠 | 그대로 |
| `/var/lib/srvmon` | 기록, SSH 열쇠, 조작 기록 | 그대로 |
| `/etc/srvmon/totp`, `/var/lib/srvmon-helper` | 휴대폰 인증 코드의 비밀 값(root만 읽음) | 그대로 |
| `/etc/pam.d/srvmon` | 로그인 규칙 | 그대로 |
| `/etc/systemd/system/srvmon.service`, `srvmon-helper.service`, `srvmon-smart.service`, `srvmon-smart.timer` | 자동 실행 등록(마지막 둘은 6시간마다 디스크 건강 읽기) | 새것으로 바뀜 |
| `/usr/local/bin/srvmonctl` | 관리 명령 | 새것으로 바뀜 |
| 계정 `srvmon` | 로그인할 수 없는 서비스 전용 계정 | 그대로 |

| 옵션 | 뜻 |
|---|---|
| `--port N` | 처음 설치할 때 포트 지정(기본 8443) |
| `--open-firewall` | firewalld나 ufw에서 그 포트를 엶 |
| `--no-start` | 설치만 하고 실행하지 않음 |
| `--yes` | 확인 질문을 하지 않음 |

## 설정 바꾸기

`/etc/srvmon/srvmon.conf`를 고친 뒤 검사하고 다시 시작합니다.

```sh
sudo nano /etc/srvmon/srvmon.conf
sudo /usr/local/bin/srvmonctl check
sudo /usr/local/bin/srvmonctl restart
```

`restart` 대신 `reload`를 쓰면 로그인한 사람들이 그대로 남습니다. `srvmonctl reload`는 웹 프로그램과 비밀번호 확인 프로그램 둘 다 새 설정을 읽게 합니다. 직접 하려면 `sudo systemctl reload srvmon srvmon-helper`처럼 **둘 다** 적으세요(`[auth]`, `[power]`를 바꿨을 때 필요). `[server]`의 주소·포트·폴더를 바꿨다면 `restart`가 필요합니다.

설명은 줄을 따로 만들어 `#`으로 시작해야 합니다. 값 뒤에 이어 쓰면 값의 일부가 됩니다.

| 항목 | 기본값 | 뜻 |
|---|---|---|
| `[server] site` | Server Monitor | 화면에 나오는 이름 |
| `[server] port` | 8443 | 접속 포트 |
| `[auth] allow_groups` | (빈칸) | 로그인할 수 있는 그룹. 빈칸이면 모든 계정 |
| `[auth] admin_groups` | wheel sudo | 관리자 그룹 |
| `[auth] session_minutes` | 60 | 화면을 닫은 뒤 로그인이 유지되는 시간. 열어 둬도 최대 12시간 |
| `[auth] max_failures`, `lockout_minutes` | 5, 10 | 5번 틀리면 10분 막음 |
| `[monitor] interval` | 10 | 몇 초마다 확인할지 |
| `[monitor] retention_days` | 90 | 기록 보관 기간 |
| `[monitor] warn_disk`, `crit_disk` | 85, 95 | 디스크가 몇 % 차면 주의/위험으로 표시할지 |
| `[power] allow_main_power` | no | 메인노드 종료·재시작 허용. 명령 `main-power on`이 쉬움 |
| `[terminal] enabled` | no | [웹 터미널](TERMINAL.ko.md). 명령 `terminal on`이 쉬움 |
| `[terminal] idle_minutes`, `max_hours` | 15, 8 | 쓰지 않으면 15분, 길어도 8시간 뒤 닫힘 |
| `[main] ssh_port` | 22 | 메인노드 자신의 SSH 포트. 위 두 명령이 알아서 적음 |

알림은 `[notify]`, 웹·포트·장비 점검은 `[check:이름]`(명령 `add-check`로 추가하는 것이 쉬움), 외부 접속은 [`[proxy]`](REMOTE_ACCESS.ko.md), Prometheus는 `[metrics]`에 적습니다. 서버 하나만 경고 기준을 다르게 하려면 그 서버의 `[node:이름]` 아래에 `warn_disk = 95`처럼 같은 이름으로 적습니다.

전체 항목은 `/opt/srvmon/deploy/srvmon.conf.example`에 있습니다.

### 443 포트로 바꾸기

주소 뒤의 `:8443`을 없애려면 443을 씁니다. 1024보다 작은 포트는 특별한 권한이 필요한데, 설정을 고친 뒤 `srvmonctl restart`를 실행하면 그 권한 하나만 추가합니다. systemd 229 이상이 필요해 CentOS 7에서는 쓸 수 없습니다.

```sh
sudo sed -i 's/^port = .*/port = 443/' /etc/srvmon/srvmon.conf
sudo /usr/local/bin/srvmonctl restart
```

### 인증서 바꾸기

받은 인증서(중간 인증서가 있으면 뒤에 이어 붙임)와 열쇠로 덮어쓰고 권한을 맞춥니다. 열쇠에 암호가 걸려 있으면 안 됩니다.

```sh
sudo install -o root -g srvmon -m 644 내인증서.pem /etc/srvmon/tls/cert.pem
sudo install -o root -g srvmon -m 640 내열쇠.pem   /etc/srvmon/tls/key.pem
sudo /usr/local/bin/srvmonctl check
sudo /usr/local/bin/srvmonctl restart
```

자체 서명 인증서를 새로 만들려면(IP가 바뀌었을 때 등) 두 파일을 지우고 `install.sh`를 다시 실행합니다.

## 하부 노드

보통은 `sudo /usr/local/bin/srvmonctl add-node`만 실행하고 물어보는 대로 답하면 됩니다. [서버 추가 안내](ADD_SERVER.ko.md)를 보세요. 아래는 질문 없이 추가하거나 스크립트로 여러 대를 추가할 때 쓰는 방법입니다.

```sh
sudo /usr/local/bin/srvmonctl add-node 이름 주소 [옵션]
```

지문을 확인하고 등록한 뒤, 그 서버를 준비하는 명령 두 줄을 보여 줍니다.

### add-node 옵션

| 옵션 | 뜻 |
|---|---|
| `--label "계산 1호"` | 화면에 보이는 긴 이름 |
| `--group gpu` | 묶음 이름 |
| `--ssh-port 2222` | SSH 포트가 22가 아닐 때 |
| `--mac`, `--wol-broadcast` | Wake-on-LAN |
| `--bmc-address`, `--bmc-user`, `--bmc-interface` | IPMI. 비밀번호는 명령에 적지 않고 물어볼 때 입력(명령에 적으면 다른 사용자에게 보임) |
| `--yes` | 지문 확인을 건너뜀. 남이 끼어들 수 없는 망에서만 사용 |
| `--no-restart` | 바로 다시 시작하지 않음. 여러 대를 잇달아 추가할 때 편함 |
| `--lang ko` / `--lang en` | 메시지 언어. 없으면 컴퓨터의 언어 설정을 따름 |

메인노드는 SSH 설정 파일(`/etc/ssh/ssh_config`, `~/.ssh/config`)을 읽지 않습니다. 거기에 적은 경유 서버(ProxyJump)나 별명은 쓸 수 없으니, 메인노드에서 바로 닿는 주소를 적으세요.

지문 확인은 메인노드가 엉뚱한 컴퓨터를 하부 노드로 믿는 일을 막습니다. 하부 노드에서 `node-setup.sh`를 실행하면 마지막에 같은 값이 나오므로, 그것을 먼저 실행하고 비교해도 됩니다. 다음 명령은 언제든 최신 `node-setup.sh`를 만듭니다.

```sh
sudo /usr/local/bin/srvmonctl bundle
```

이 파일에는 메인노드의 **공개키**만 들어 있습니다. 공개키는 남이 봐도 괜찮습니다.

### node-setup.sh가 하부 노드에 만드는 것

| 위치 | 내용 |
|---|---|
| 계정 `srvmon` (`/var/lib/srvmon-node`) | 비밀번호 로그인 불가. 메인노드의 열쇠로만 접속. `/home`이 공유되는 클러스터에서도 되도록 `/home` 밖에 둠 |
| `/usr/local/sbin/srvmon-node-action` | 종료, 재시작, 지정한 프로그램 끝내기만 하는 스크립트 |
| `/etc/sudoers.d/srvmon` | 위 스크립트 하나만 허용하는 규칙(`visudo`로 검사한 뒤 설치) |

`sshd` 설정에 `AllowUsers`나 `AllowGroups`가 있으면 `srvmon`도 넣어야 합니다. 있으면 스크립트가 알려 줍니다.

srvmon을 업데이트하면 메인노드의 `/opt/srvmon/node-setup.sh`도 새로 만들어집니다. 이것을 하부 노드에 다시 복사해 실행하면 그쪽 스크립트도 새 버전이 됩니다.

## 다른 서버 묶음에도 설치하기

메인노드마다 위 과정을 똑같이 하면 됩니다. 열쇠와 인증서는 설치할 때마다 새로 만들어지므로 `/etc/srvmon`과 `/var/lib/srvmon`을 다른 곳에 복사해 쓰지 마세요.

## 백업

`/etc/srvmon`과 `/var/lib/srvmon`을 보관하면 됩니다. IPMI 비밀번호와 SSH 개인키가 들어 있으니 아무나 볼 수 없는 곳에 두세요.

## 자동 시험 돌리기 (개발자용)

docker 28 이상과 cgroup v2가 필요합니다. 호스트에는 아무것도 설치하지 않으며, 만든 컨테이너는 끝나면 지웁니다(시험용 이미지는 남습니다).

```sh
tests/e2e/run.sh rockylinux:9 almalinux:8 ubuntu:22.04
```
