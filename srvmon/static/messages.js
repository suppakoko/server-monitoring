'use strict';
/* The server writes its messages in English. In the Korean view, known phrases are translated here;
   anything unknown is shown exactly as it came, so no detail is ever lost. */
const PHRASES = [
  // alerts
  [/^Node is down: None$/, '연결되지 않습니다'], [/^Node is down: /, '연결되지 않습니다: '],
  [/^CPU use (\d+)%$/, 'CPU 사용률 $1%'], [/^Memory use (\d+)%$/, '메모리 사용률 $1%'],
  [/^Temperature (\d+) C$/, '온도 $1°C'], [/^GPU (\d+) temperature (\d+) C$/, 'GPU $1번 온도 $2°C'],
  [/^Disk (.+) (\d+)% full$/, '저장 공간 $1 사용률 $2%'],
  [/^RAID (\S+) is degraded$/, 'RAID $1: 디스크가 빠져 있거나 고장입니다'], [/^RAID (\S+) is rebuilding$/, 'RAID $1: 복구하는 중입니다'],
  [/^Process list cut: (\d+) of (\d+) shown$/, '프로세스가 너무 많아 $2개 중 $1개만 표시합니다'],
  // why a node cannot be reached
  [/The node answered, but its data was incomplete/i, '서버가 답했지만 자료가 중간에 끊겼습니다'],
  [/SSH host key is unknown or has changed; register the node again/, 'SSH 서버 키가 등록되지 않았거나 바뀌었습니다. 서버를 다시 등록하세요'],
  [/SSH host key has changed; check the node, then register it again/, 'SSH 서버 키가 바뀌었습니다. 서버를 확인한 뒤 다시 등록하세요'],
  [/SSH login was refused; the monitoring key is not installed on the node/, 'SSH 로그인이 거부됐습니다. 서버에 모니터링용 키가 설치되지 않았습니다'],
  [/The node's address cannot be resolved/, '서버 주소를 찾을 수 없습니다'],
  [/The node is reachable but SSH is not running on that port/, '서버는 켜져 있지만 그 포트에서 SSH가 돌고 있지 않습니다'],
  [/The node cannot be reached over the network/, '네트워크로 서버에 닿을 수 없습니다'],
  [/No answer from the node \(timeout\)/, '서버가 제때 응답하지 않았습니다'], [/The node closed the SSH connection/, '서버가 SSH 연결을 끊었습니다'],
  [/Command failed \(exit (-?\w+)\)/, '명령이 실패했습니다 (종료 코드 $1)'],
  [/the host name cannot be resolved/i, '호스트 이름으로 주소를 찾을 수 없습니다'],
  [/the SSH host key has changed \(known_hosts\)/i, 'SSH 서버 키가 예전과 다릅니다 (known_hosts 확인)'],
  [/the SSH host key is not registered yet \(known_hosts\)/i, 'SSH 서버 키가 아직 등록되지 않았습니다 (known_hosts)'],
  [/the SSH host key is unknown or has changed \(known_hosts\)/i, 'SSH 서버 키가 등록되지 않았거나 바뀌었습니다 (known_hosts)'],
  [/SSH refused the monitoring key \(is it in authorized_keys\?\)/i, 'SSH가 모니터링용 키를 거부했습니다 (authorized_keys 확인)'],
  [/SSH refused the monitoring key/i, 'SSH가 모니터링용 키를 거부했습니다'],
  [/the machine answers, but SSH is not running on that port/i, '서버는 켜져 있지만 그 포트에서 SSH가 돌고 있지 않습니다'],
  [/no route to the machine \(switched off, or a network problem\)/i, '서버까지 길이 없습니다 (꺼져 있거나 네트워크 문제)'],
  [/the network is unreachable/i, '네트워크에 연결할 수 없습니다'],
  [/no answer \(switched off, or blocked by a firewall\)/i, '응답이 없습니다 (꺼져 있거나 방화벽에 막힘)'],
  [/SSH closed the connection before sign-in/i, 'SSH가 로그인 전에 연결을 끊었습니다'],
  [/SSH did not answer in time/i, 'SSH가 제때 응답하지 않았습니다'], [/no answer in time/i, '제때 응답하지 않았습니다'],
  // power
  [/power is on \(reported by the BMC\)/, '켜져 있음 (원격 전원 장치 확인)'], [/power is off \(reported by the BMC\)/, '꺼져 있음 (원격 전원 장치 확인)'],
  [/power is on \(the node answers over SSH\)/, '켜져 있음 (SSH 응답 확인)'], [/^power is on$/, '켜져 있음'], [/power state unknown: /, '전원 상태를 알 수 없음: '],
  [/power-on accepted by the BMC; booting takes a few minutes/, '원격 전원 장치가 켜기 명령을 받았습니다. 부팅에는 몇 분 걸립니다'],
  [/Wake-on-LAN packet sent; there is no confirmation, so watch whether the node comes up/, '켜기 신호(Wake-on-LAN)를 보냈습니다. 켜졌는지는 확인할 수 없으니 잠시 뒤 서버 상태를 보세요'],
  [/Wake-on-LAN packet could not be sent: /, '켜기 신호(Wake-on-LAN)를 보내지 못했습니다: '],
  [/shutdown accepted by the node; it starts in a few seconds/, '서버가 종료 명령을 받았습니다. 몇 초 안에 시작합니다'],
  [/reboot accepted by the node; it starts in a few seconds/, '서버가 재시작 명령을 받았습니다. 몇 초 안에 시작합니다'],
  [/could not connect, nothing was sent: /, '연결하지 못해 명령을 보내지 않았습니다: '], [/could not reach the node: /, '서버에 연결하지 못했습니다: '],
  [/not confirmed \((.*)\): the command may or may not have arrived/, '확인을 받지 못했습니다 ($1). 명령이 전달됐을 수도, 아닐 수도 있으니 서버 상태를 확인하세요'],
  [/not confirmed: the node answered, but did not say that it accepted the command/, '서버가 답했지만 명령을 받았다는 확인이 없습니다. 서버 상태를 확인하세요'],
  [/the node refused: the sudo rule for srvmon-node-action is missing/, '서버가 거부했습니다: 전원 명령 권한(sudo 규칙)이 없습니다'],
  [/srvmon-node-action is not installed on the node/, '서버에 전원 명령 프로그램(srvmon-node-action)이 설치되지 않았습니다'],
  [/the node refused: /, '서버가 거부했습니다: '],
  [/nothing was sent: /, '명령을 보내지 않았습니다: '], [/^over SSH: /, 'SSH 결과: '],
  [/a soft shutdown through the BMC was requested as well and accepted/, '원격 전원 장치로도 정상 종료를 요청했고 받아들여졌습니다'],
  [/not possible for the main node: it runs this web page/, '메인 서버에는 할 수 없습니다. 이 화면이 메인 서버에서 돌고 있습니다'],
  [/not configured: power-on needs a BMC address or a MAC address for Wake-on-LAN/, '켜기에 필요한 원격 전원 장치 주소나 MAC 주소가 설정되지 않았습니다'],
  [/not configured: this action needs a BMC \(bmc_address\)/, '이 작업에 필요한 원격 전원 장치(BMC)가 설정되지 않았습니다'],
  [/a soft shutdown through the BMC was accepted instead/, '대신 원격 전원 장치로 정상 종료를 요청했고 받아들여졌습니다'], [/BMC fallback failed too: /, '원격 전원 장치로도 실패했습니다: '],
  [/hard power off accepted by the BMC/, '원격 전원 장치가 강제 끄기 명령을 받았습니다'], [/hard power reset accepted by the BMC/, '원격 전원 장치가 강제 재시작 명령을 받았습니다'],
  [/it is not known whether it carried out the command/, '명령을 실행했는지는 알 수 없습니다'], [/it is not known whether the command was carried out/, '명령이 실행됐는지는 알 수 없습니다'],
  [/the BMC did not answer in time/, '원격 전원 장치가 제때 응답하지 않았습니다'], [/the BMC refused or did not answer: /, '원격 전원 장치가 거부했거나 응답하지 않았습니다: '],
  [/ipmitool is not installed on the main node/, '메인 서버에 ipmitool(원격 전원 제어 프로그램)이 설치되지 않았습니다'], [/the ssh client is not installed on the main node/, '메인 서버에 ssh 프로그램이 설치되지 않았습니다'],
  [/power control of the main node is disabled \(allow_main_power = no\)/, '설정에서 메인 서버 전원 제어가 꺼져 있습니다 (allow_main_power = no)'],
  // processes
  [/SIG(TERM|KILL) sent to process (\d+)/, '프로세스 $2번에 종료 신호(SIG$1)를 보냈습니다'], [/process (\d+) no longer exists/, '프로세스 $1번은 이미 끝났습니다'],
  [/PID (\d+) now belongs to another process; nothing was killed/, '번호 $1번은 이제 다른 프로그램이 쓰고 있어 아무것도 끝내지 않았습니다'], [/this process is protected/, '보호된 프로세스라 끝낼 수 없습니다'],
  [/srvmon-helper did not answer in time/, '권한 담당 서비스(srvmon-helper)가 제때 응답하지 않았습니다'], [/cannot reach srvmon-helper: /, '권한 담당 서비스(srvmon-helper)에 연결할 수 없습니다: '],
];
function srv(text) {
  let s = known(text) ? String(text) : '';
  if (lang === 'ko') for (const [re, ko] of PHRASES) s = s.replace(re, ko);
  return s;
}
