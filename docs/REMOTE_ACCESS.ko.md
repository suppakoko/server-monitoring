# 밖에서 안전하게 보기

연구실이나 회사 네트워크 **밖에서** srvmon 화면을 보는 방법입니다. 집, 출장지, 휴대폰에서 볼 일이 없다면 아무것도 하지 않아도 됩니다. 지금 상태가 가장 안전합니다.

> **하지 마세요:** 공유기나 방화벽에서 srvmon 포트(8443)를 인터넷에 그대로 여는 것. 전 세계에서 비밀번호를 시험해 볼 수 있게 됩니다.

## 어떤 방법을 고를까

위에서부터 맞는 것을 고르세요. 위쪽일수록 위험이 적고 할 일도 적습니다.

| | 방법 | 이런 경우 | 인터넷에 공개되는 것 |
|---|---|---|---|
| **1** | [SSH 터널](#1-ssh-터널-가장-간단) 또는 [VPN](#2-vpn-여러-명이-자주-쓸-때) | 나 또는 몇 사람만 본다. **대부분은 이것으로 충분** | srvmon은 공개되지 않음 |
| **2** | [Cloudflare Tunnel + Access](#3-cloudflare-tunnel--access) | 휴대폰이나 남의 컴퓨터에서도 주소만 치면 열려야 하고, 본인 도메인이 있다 | 로그인 관문(Cloudflare) |
| **3** | [직접 운영하는 nginx](#4-직접-운영하는-nginx) | 외부 서비스를 쓸 수 없고, 웹 서버를 관리해 본 사람이 있다 | 우리 nginx 서버 |

2번과 3번은 중간에 **프록시**(방문자를 대신 받아 srvmon에 전달하는 프로그램)가 들어갑니다. 이때 srvmon은 이렇게 바뀝니다.

- 밖에서 들어온 사람은 비밀번호와 함께 **휴대폰 인증 코드**(30초마다 바뀌는 숫자 6자리)를 입력합니다.
- 밖에서는 기본으로 **보기만** 됩니다. 관리자도 끄기, 재시작, 프로그램 끝내기, [웹 터미널](TERMINAL.ko.md#밖에서-쓰기)을 쓸 수 없습니다.
- 내부 네트워크에서 쓰던 주소와 방법은 그대로입니다.

**보안 규정을 먼저 확인하세요.** 학교·기관에 따라 외부 공개나 외부 서비스 이용에 승인이 필요합니다.

## 1. SSH 터널 (가장 간단)

이미 밖에서 메인 서버나 그 네트워크의 다른 서버에 SSH로 접속할 수 있다면, 새로 설치하거나 설정할 것이 없습니다. SSH 연결 안으로 화면을 끌어오는 방법입니다.

**하기** — 밖에 있는 내 컴퓨터에서 실행하고 창을 열어 둡니다(Windows는 PowerShell).

```sh
ssh -L 8443:127.0.0.1:8443 본인계정@메인서버주소
```

다른 서버(관문 서버)를 거쳐야 한다면:

```sh
ssh -L 8443:메인서버내부주소:8443 본인계정@관문서버주소
```

**확인** — 내 컴퓨터의 브라우저에서 `https://localhost:8443` 을 엽니다. 인증서 경고는 내부에서 보던 것과 같은 이유로 나옵니다.

**되돌리기** — SSH 창을 닫으면 끝입니다.

**남는 위험** — SSH 자체의 안전에 달려 있습니다. 비밀번호 대신 SSH 열쇠를 쓰고 서버를 업데이트해 두세요. srvmon은 이 접속을 내부 접속으로 봅니다(보기 전용이 아님).

> 2번(Cloudflare)이나 같은 서버의 nginx도 함께 쓴다면 `127.0.0.1` 대신 메인 서버의 내부 주소를 쓰세요. 그때는 `127.0.0.1`에서 온 접속을 "외부"로 보기 때문입니다.

## 2. VPN (여러 명이 자주 쓸 때)

VPN은 밖에 있는 내 컴퓨터나 휴대폰을 내부 네트워크에 연결된 것처럼 만들어 줍니다. 연결만 하면 평소 주소(`https://192.0.2.10:8443`)를 그대로 씁니다. srvmon 설정은 바꾸지 않습니다.

1. **학교·회사에 이미 VPN이 있으면 그것을 쓰세요.** VPN을 켜도 `https://메인서버주소:8443`이 안 열리면 기관 방화벽이 막는 것이니, 전산 담당자에게 "VPN 사용자가 이 서버의 TCP 8443 포트에 접속하게 해 달라"고 요청하세요. SSH는 된다면 그동안 위의 [SSH 터널](#1-ssh-터널-가장-간단)로 볼 수 있습니다.
2. 없다면 직접 만드는 것으로는 [WireGuard](https://www.wireguard.com/quickstart/)가 널리 쓰입니다. 열쇠를 만들어 `/etc/wireguard/wg0.conf`에 적고 `sudo wg-quick up wg0`로 켭니다. 공유기에서 UDP 포트 하나를 열어야 합니다. 포트를 열 수 없으면 Tailscale처럼 중계해 주는 서비스도 있습니다.

**확인** — 휴대폰의 와이파이를 끄고(통신사 망으로) VPN을 켠 뒤 평소 주소가 열리는지, VPN을 끄면 안 열리는지 **둘 다** 봅니다.

**되돌리기** — VPN을 끄고(`sudo wg-quick down wg0`) 열었던 포트를 닫습니다.

**남는 위험** — VPN으로 들어온 사람은 srvmon에게 **내부 사용자**입니다. 관리자라면 전원 끄기와 [웹 터미널](TERMINAL.ko.md)(켜 두었다면)까지 밖에서 쓸 수 있습니다. 그래서 VPN으로 쓴다면 [휴대폰 인증 코드](#34번-공통-준비-휴대폰-인증-코드)를 만들고 `[auth]`에 `totp = always`를 적어 내부에서도 코드를 묻게 하기를 권합니다(모든 사람의 코드를 먼저 만들 것). VPN에 연결된 기기는 내부 네트워크에 들어온 셈입니다. 잃어버린 휴대폰의 VPN 열쇠는 바로 지우세요. VPN에서 srvmon 포트만 쓰게 제한하면 더 안전합니다.

## 3·4번 공통 준비: 휴대폰 인증 코드

프록시를 붙이기 **전에** 하세요. 순서를 바꾸면 잠깐이라도 비밀번호만으로 열려 있게 됩니다.

1. 밖에서 쓸 사람마다 코드를 만듭니다. 화면의 그림을 휴대폰 인증 앱으로 찍고, 앱에 나온 숫자를 입력하면 끝입니다.

```sh
sudo /usr/local/bin/srvmonctl totp add 계정이름
```

2. `/etc/srvmon/srvmon.conf`의 `[auth]` 아래에 한 줄을 넣습니다. 설정 파일에서 `[auth]` 같은 제목은 **한 번만** 나와야 합니다. 이미 있으면 그 아래에 쓰고, 없을 때만 새로 만드세요(`[proxy]`도 같습니다).

```ini
[auth]
totp = external
```

- `external`: 밖에서 들어올 때만 코드를 묻습니다. `always`: 내부에서도 묻습니다.
- 휴대폰을 잃어버렸다면 `sudo /usr/local/bin/srvmonctl totp remove 계정이름` 뒤 다시 만듭니다.
- 서버와 휴대폰의 시계가 1분 넘게 다르면 코드가 맞지 않습니다.

## 3. Cloudflare Tunnel + Access

Cloudflare가 대신 방문자를 받아, **허락한 이메일 주소의 주인인지 확인한 뒤에만** 우리 서버로 넘겨줍니다. 우리 서버가 먼저 바깥으로 연결하는 방식이라 **공유기나 방화벽에서 포트를 열지 않아도 됩니다.** Cloudflare에 등록된 본인 도메인이 필요합니다. 2026년 12월 현재 무료 요금제는 50명까지입니다([요금 안내](https://www.cloudflare.com/plans/zero-trust-services/)).

**단계**

1. 위의 [공통 준비](#34번-공통-준비-휴대폰-인증-코드)를 끝냅니다.
2. **관문부터 만듭니다.** Cloudflare 관리 화면에서 **Zero Trust → Access controls → Applications → Create new application → Self-hosted and private → Add public hostname** 으로 가서 사용할 주소(예: `monitor.example.org`)를 넣고, 허용(Allow) 규칙에 들어올 사람의 이메일을 적습니다. 로그인 방법은 **Integrations → Identity providers** 에서 **One-time PIN**(이메일로 온 번호를 입력)을 추가하면 따로 준비할 것이 없습니다. ([공식 설명](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/))
   이것을 터널보다 먼저 하지 않으면 그사이 누구나 로그인 화면을 볼 수 있습니다.
3. 메인 서버에 `cloudflared`를 설치하고([설치 방법](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/create-local-tunnel/)) 터널을 만듭니다.

```sh
sudo cloudflared tunnel login
sudo cloudflared tunnel create srvmon
```

4. 예시 설정을 복사해 고칩니다. 바꿀 곳은 터널 번호(두 곳), 주소(세 곳), `teamName`, `audTag`입니다. 뒤의 두 값은 2번에서 만든 애플리케이션 화면에 있습니다.

```sh
sudo cp /opt/srvmon/deploy/cloudflared-example.yml /root/.cloudflared/config.yml
sudo nano /root/.cloudflared/config.yml
sudo cloudflared --config /root/.cloudflared/config.yml tunnel ingress validate
```

5. `/etc/srvmon/srvmon.conf`에 프록시를 알려 줍니다.

```ini
[proxy]
trusted = 127.0.0.1
client_ip_header = CF-Connecting-IP
public_host = monitor.example.org
read_only = yes
```

```sh
sudo /usr/local/bin/srvmonctl restart
sudo /usr/local/bin/srvmonctl doctor
```

6. 주소를 연결하고 늘 켜져 있게 등록합니다.

```sh
sudo cloudflared tunnel route dns srvmon monitor.example.org
sudo cloudflared --config /root/.cloudflared/config.yml service install
sudo systemctl enable --now cloudflared
```

**확인** — [밖에서 확인하기](#밖에서-확인하기)를 따라 합니다.

**되돌리기** — `sudo systemctl disable --now cloudflared`를 실행하면 바로 끊깁니다. 그다음 Cloudflare 화면에서 애플리케이션과 DNS 항목을 지우고, srvmon 설정의 `[proxy]` 세 줄(`trusted`, `client_ip_header`, `public_host`)을 지운 뒤 다시 시작합니다.

**남는 위험**
- 암호화가 Cloudflare에서 한 번 풀렸다가 다시 걸립니다. Cloudflare는 원리상 비밀번호를 포함한 내용을 볼 수 있습니다. 이것이 허용되지 않는 기관이라면 VPN을 쓰세요.
- 허용한 이메일 계정을 빼앗기면 첫 관문이 뚫립니다. 그래도 Linux 비밀번호와 휴대폰 코드가 남습니다.
- Cloudflare 계정 자체에 2단계 인증을 켜 두세요.
- `127.0.0.1`에서 온 접속을 프록시로 믿기 때문에, 메인 서버에 로그인한 다른 사용자가 접속 주소를 꾸며 낼 수 있습니다. 로그인이나 권한은 우회하지 못합니다.

## 4. 직접 운영하는 nginx

방문자가 우리 서버로 곧장 들어오므로 **운영 책임도 우리에게** 있습니다. nginx와 운영체제의 보안 업데이트를 꾸준히 할 사람이 있을 때만 고르세요. 가능하면 srvmon과 다른 서버에 둡니다.

**단계**

1. 위의 [공통 준비](#34번-공통-준비-휴대폰-인증-코드)를 끝냅니다.
2. 도메인(`monitor.example.org`)이 nginx 서버를 가리키게 하고, 그 서버의 80번과 443번 포트만 인터넷에 엽니다.
3. 공인 인증서를 받습니다. [certbot](https://certbot.eff.org/)이 무료로 받아 주고 저절로 갱신합니다.

```sh
sudo certbot certonly --nginx -d monitor.example.org
sudo certbot renew --dry-run
```

4. srvmon의 인증서(열쇠 `key.pem`이 **아닌** `cert.pem`)를 nginx 서버에 복사합니다. nginx가 진짜 srvmon과 통신하는지 확인하는 데 씁니다.

```sh
sudo cp cert.pem /etc/nginx/srvmon-cert.pem
```

5. `deploy/nginx-srvmon.conf.example`을 `/etc/nginx/conf.d/srvmon.conf`로 복사해 도메인과 srvmon 주소를 바꿉니다.

```sh
sudo nginx -t && sudo systemctl reload nginx
```

6. srvmon 설정에 프록시를 알려 줍니다. `trusted`에는 nginx 서버의 **내부 주소 하나만** 적습니다(같은 서버라면 `127.0.0.1`이고, nginx 설정의 `proxy_pass`도 `https://127.0.0.1:8443`으로).

```ini
[proxy]
trusted = 192.0.2.5
client_ip_header = X-Forwarded-For
public_host = monitor.example.org
read_only = yes
```

```sh
sudo /usr/local/bin/srvmonctl restart
sudo /usr/local/bin/srvmonctl doctor
```

예시 설정이 해 주는 일: 공인 인증서로 암호화, 방문자가 꾸며 보낸 주소 정보 버리기, 로그인 시도를 1분에 10번으로 제한, srvmon 인증서 확인, 통계용 주소(`/metrics`) 차단. 웹 터미널은 nginx에서도 막혀 있습니다(여는 부분은 주석으로 들어 있음).

**확인** — [밖에서 확인하기](#밖에서-확인하기)를 따라 합니다.

**되돌리기** — `sudo rm /etc/nginx/conf.d/srvmon.conf && sudo systemctl reload nginx` 뒤 공유기에서 포트를 닫고, srvmon 설정의 `[proxy]` 세 줄을 지우고 다시 시작합니다. 예시에 든 HSTS(브라우저에게 "이 주소는 항상 암호화로만 열라"고 기억시키는 기능)는 하루 동안 남습니다.

**남는 위험** — 로그인 화면이 전 세계에 보입니다. 시험 삼아 들어오는 로그인 시도가 꾸준히 생깁니다(여러 번 틀리면 막고, 비밀번호가 새도 휴대폰 코드가 남습니다). nginx나 srvmon에 보안 결함이 발견되면 바로 업데이트해야 합니다.

## 밖에서 확인하기

휴대폰에서 **와이파이를 끄고** 통신사 망으로 해 보세요. 내부 네트워크에서 하면 시험이 되지 않습니다.

| 할 일 | 나와야 하는 결과 |
|---|---|
| `https://monitor.example.org` 열기 | Cloudflare: 이메일 확인 화면이 **먼저** 나옴. nginx: 경고 없이 srvmon 로그인 화면 |
| 비밀번호만 입력 | 휴대폰 코드를 달라고 함 |
| 코드까지 입력 | 화면이 열리고, 전원 조작은 안 됨 |
| `http://우리집또는회사의공인주소:8443` | **열리지 않아야 함** |
| 내부에서 평소 주소로 로그인 | 전과 같음 |

하나라도 다르면 되돌리기를 먼저 하고 원인을 찾으세요. `doctor`가 위험한 설정을 찾아 줍니다.

| 화면에 나온 말이나 증상 | 원인 |
|---|---|
| 400 또는 403 오류 | 400: 프록시가 `client_ip_header`에 적은 정보를 보내지 않음. 403: 주소창의 이름과 `public_host`가 다름. `sudo journalctl -u srvmon -n 20`에 이유가 나옴 |
| 502 오류 | 프록시가 srvmon에 연결하지 못함. srvmon이 켜져 있는지, 인증서를 새로 만들었다면 `cert.pem`을 다시 복사했는지(cloudflared는 다시 시작) |
| 코드가 계속 안 맞음 | 서버나 휴대폰의 시계. `doctor`의 "시계" 줄 확인. 한 번 쓴 코드는 다시 못 쓰니 다음 숫자를 기다림 |
| 밖인데 "외부"로 취급되지 않음 | `trusted`가 실제 프록시 주소가 아님. 바로 되돌린 뒤 주소 확인 |

## 시험한 것과 못 한 것

- **시험함(컨테이너 안에서):** 예시 nginx 설정을 앞에 두고 휴대폰 코드 요구, 보기 전용, 꾸며 낸 주소 정보 무시, 내부 접속이 그대로인지.
- **시험하지 못함:** 실제 인터넷, 실제 Cloudflare 계정과 터널(설정은 2026년 12월 공식 문서를 보고 작성), certbot 인증서, VPN 제품. 그래서 위의 확인 단계를 꼭 직접 해 보세요.
