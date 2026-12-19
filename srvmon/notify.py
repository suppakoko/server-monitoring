"""Messages about events: mail, one webhook (Slack, Teams, Discord, plain JSON) and Telegram.

send() only queues, so nothing here can delay polling or the web pages. One worker thread collects
what happens within GROUP_SECONDS into one message per channel, retries with growing pauses, and keeps to a rate
limit by waiting and merging, never by dropping silently. What is not delivered yet is also in a file and
goes out after a restart: events.py reports every change only once. (A crash may repeat a message.)

Texts of events come from the watched machines. They are data: no header, markup, mention or link of
theirs may work. Addresses and tokens are secrets and appear in no log, result or exception text.
"""
import email.policy
import email.utils
import http.client
import json
import os
import re
import smtplib
import socket
import ssl
import sys
import threading
import time
from collections import Counter, OrderedDict
from email.headerregistry import Address
from email.message import EmailMessage
from urllib.parse import urlsplit

from .auth import replace_file

GROUP_SECONDS = 30
BURST, REFILL_SECONDS = 10, 300     # messages at once, then one per so many seconds, per channel
MAX_QUEUE = 1000                    # events per channel; beyond that the oldest are only counted
KEEP_SECONDS = 86400                # how long an undeliverable message is tried
FIRST_PAUSE, LONGEST_PAUSE = 60, 1800
TIMEOUT, DEADLINE = 15, 45          # one network step, one whole delivery
MAX_BLOCKS = 20
PER_TARGET = 3                      # problems of one machine in full; the rest is counted, so it cannot hide others
CHAT_LIMIT = 1800                   # Discord takes 2000 characters, the others more
TELEGRAM_HOST = "api.telegram.org"


def _log(text):
    sys.stderr.write("notify: %s\n" % text)
    sys.stderr.flush()


class DeliveryError(Exception):
    """Plain words without secrets. wait: seconds the service asked us to stay away."""

    def __init__(self, text, wait=0):
        super(DeliveryError, self).__init__(text)
        self.wait = wait


# ---------------------------------------------------------------- words

def plain(text, limit=200):
    """One line of visible characters, and no address that a mail or chat program would turn into a link."""
    text = "".join(c if c.isprintable() else " " for c in str("" if text is None else text))
    text = re.sub(r"(?i)\bwww\.", "www . ", text.replace("://", ": //"))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


_HUNG = ("켜져 있는지, 랜선과 네트워크가 괜찮은지 확인하세요. 그래도 안 되면 화면의 전원 메뉴에서 재시작해 보세요.",
         "Check that it is on and that its cable and network are fine. If that does not help, try a restart from the Power page.")
_CLEAN = ("안 쓰는 파일을 지우거나 옮기고, 사용자들에게도 부탁하세요. 시스템 파일은 직접 지우지 마세요.",
          "Delete or move files nobody needs and ask the users to do the same. Do not delete system files.")
_COOL = ("서버실 에어컨과 서버 환풍기가 도는지 확인하세요. 온도가 내려가지 않으면 사용자에게 알린 뒤 정상 종료하세요.",
         "Check the room cooling and the fans. If it does not cool down, warn the users and shut it down normally.")
_DISK = ("중요한 파일을 오늘 다른 곳에 복사하고 디스크 교체를 요청하세요. 급하게 재시작하지 마세요.",
         "Copy important files elsewhere today and ask for a new disk. Do not restart it in a hurry.")

# (kind, key before ":", level or None) -> urgency (0 now, 1 today, 2 this week), what happened, what to do.
# {i} = the part of the key after ":", {v} = the number in the event's text, {t} = the text itself.
_WORDS = {
    ("node", "down", None): (1, ("연결되지 않습니다. 꺼졌거나 멈췄거나 네트워크 문제일 수 있습니다", "cannot be reached: it may be off, stuck, or have a network problem"), _HUNG),
    ("node", "cpu", None): (2, ("CPU를 계속 {v} 쓰고 있습니다", "has been using {v} of its CPU"),
                            ("계산 작업 중이면 괜찮습니다. 아니면 화면에서 누가 쓰는지 보세요.", "Fine if it is computing. Otherwise see on the page who is using it.")),
    ("node", "mem", None): (1, ("메모리를 {v} 쓰고 있습니다. 다 쓰면 아주 느려지거나 프로그램이 강제로 끝날 수 있습니다", "is using {v} of its memory; when it runs out, it gets very slow or programs are stopped"),
                            ("새 작업은 다른 서버에서 실행하고, 화면에서 누가 많이 쓰는지 보고 그 사용자와 이야기하세요.", "Start new work elsewhere, see on the page who uses most, and talk to them.")),
    ("node", "temp", None): (0, ("온도가 {v}로 높습니다", "is at {v}, which is too hot"), _COOL),
    ("node", "gpu_temp", None): (0, ("GPU {i}번 온도가 {v}로 높습니다", "GPU {i} is at {v}, which is too hot"), _COOL),
    ("node", "disk", "crit"): (1, ("저장 공간 {i} 이(가) {v} 찼습니다. 다 차면 저장과 실행 중인 프로그램이 실패합니다", "storage {i} is {v} full; when it is full, saving files and running programs fail"), _CLEAN),
    ("node", "disk", "warn"): (2, ("저장 공간 {i} 이(가) {v} 찼습니다", "storage {i} is {v} full"), _CLEAN),
    ("node", "disk_forecast", None): (2, ("저장 공간 {i} 이(가) 지금 속도라면 곧 가득 찹니다", "storage {i} will soon be full at the present rate"), _CLEAN),
    ("node", "raid", "crit"): (0, ("디스크 묶음(RAID) {i} 에서 디스크가 빠졌거나 고장 났습니다. 하나 더 고장 나면 자료를 잃을 수 있습니다", "a disk in the disk set (RAID) {i} is missing or has failed; another failure may lose data"), _DISK),
    ("node", "raid", "warn"): (1, ("디스크 묶음(RAID) {i} 을(를) 복구하고 있습니다", "the disk set (RAID) {i} is being rebuilt"),
                               ("끝날 때까지 기다리세요. 끄거나 재시작하지 마세요.", "Wait until it ends. Do not switch it off or restart it.")),
    ("node", "smart", "crit"): (0, ("디스크 {i} 이(가) 고장 징후를 알렸습니다. 곧 멈출 수 있습니다", "disk {i} reports that it is failing and can stop soon"), _DISK),
    ("node", "smart", "warn"): (2, ("디스크 {i} 에 주의할 점이 있습니다. 아직 고장은 아닙니다", "disk {i} needs watching; it has not failed"),
                                ("중요한 파일이 다른 곳에도 있는지 확인하고 교체할 날을 정하세요.", "Make sure important files also exist elsewhere and plan its replacement.")),
    ("check", "down", None): (1, ("응답하지 않습니다", "does not answer"),
                              ("이 서비스가 도는 서버가 켜져 있는지 보고, 켜져 있으면 서비스 프로그램을 확인하고 다시 시작하세요.", "See whether the server it runs on is up; if so, check the service there and start it again.")),
    ("check", "cert", None): (2, ("보안 인증서가 곧 끝나거나 이미 끝났습니다. 끝나면 접속할 때 경고가 나옵니다", "its security certificate runs out soon or has expired; visitors then see a warning"),
                              ("인증서를 새로 받거나 자동 갱신이 왜 안 됐는지 확인하세요.", "Renew it, or find out why automatic renewal did not work.")),
}
_WORDS[("account", "password", None)] = (
    0, ("누군가 이 계정의 올바른 비밀번호와 함께 틀린 인증 숫자를 여러 번 넣었습니다. 비밀번호가 새어 나갔을 수 있습니다",
        "somebody has entered the right password of this account with wrong one-time codes several times; the password may be stolen"),
    ("본인에게 물어보세요. 본인이 아니면 지금 바로 비밀번호를 바꾸세요(passwd). 인증 숫자 없이는 로그인되지 않았습니다.",
     "Ask the owner. If it was not them, change the password now (passwd). Without the code nobody got in."))
_LOST_TODO = ("고장이 완전히 나서 안 보이는 것일 수 있습니다. 서버에서 직접 확인하세요. 일부러 뺀 것이면 그대로 두어도 되고, 화면의 문제 목록에 남아 있으면 거기서 닫으세요.",
              "It may have failed completely and vanished for that reason. Look at the machine itself. If it was removed on purpose, nothing is needed; if it is still listed on the page, close it there.")
_OTHER = (1, ("{t}", "{t}"), ("화면에서 자세한 내용을 확인하세요.", "See the page for details."))
_URGENCY = (("지금 확인하세요", "needs somebody now"), ("오늘 안에 확인하세요", "needs somebody today"),
            ("이번 주 안에 확인하세요", "needs somebody this week"))
_HEAD = {"opened": ("새 문제", "New problem"), "worse": ("더 나빠짐", "Got worse"), "reminder": ("아직 해결 안 됨", "Still not solved"),
         "lost": ("더 이상 보이지 않음, 해결된 것이 아닙니다", "No longer reported, NOT known to be solved"),
         "closed": ("관리자가 직접 닫음", "Closed by hand"), "resolved": ("해결됨", "Solved"), "brief": ("잠깐 있었고 이미 해결됨", "Was short, already solved")}
_ICONS = {"opened": "\U0001f534", "worse": "\U0001f534", "reminder": "\U0001f7e0", "lost": "\U0001f534", "closed": "\u2611", "resolved": "\u2705", "brief": "\u2705"}


def _duration(seconds, ko):
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return "%d분" % minutes if ko else "%d min" % minutes
    if minutes < 48 * 60:
        return "%d시간 %d분" % divmod(minutes, 60) if ko else "%d h %d min" % divmod(minutes, 60)
    return "%d일" % (minutes // 1440) if ko else "%d days" % (minutes // 1440)


def _about(event):
    """(urgency, what, todo) with what and todo as (ko, en), still with placeholders."""
    family = str(event.get("key") or "").partition(":")[0]
    if event.get("kind") == "check" and family != "down":
        family = "cert"
    for level in (event.get("level"), None):
        if (event.get("kind"), family, level) in _WORDS:
            return _WORDS[(event.get("kind"), family, level)]
    return _OTHER


def _name(cfg, event):
    things = cfg.checks if event.get("kind") == "check" else cfg.nodes
    target = plain(event.get("target"), 80)
    label = next((plain(t.label, 80) for t in things if t.name == event.get("target")), "")
    return "%s (%s)" % (label, target) if label and label != target else target


class Message(object):
    """subject, blocks (one per problem, several lines each), link, events (for generic JSON)."""

    def __init__(self, cfg, subject, blocks, events=(), kind="events"):
        self.subject, self.blocks, self.events, self.kind = subject, blocks, list(events), kind
        self.link = cfg.notify_link
        self.footer = plain(cfg.site, 80)


def _fair_order(groups):
    """What is open before what is solved; then the first problem of every machine, then the second ...,
    each time the most urgent ones first."""
    seen, ranked = Counter(), []
    for place, group in enumerate(groups):
        targets = [(g[0].get("kind") == "check", g[0].get("target")) for g in group]
        ranked.append((group[0][1] in ("resolved", "brief", "closed"), min(seen[t] for t in targets), place, group))
        seen.update(targets)
    return [r[3] for r in sorted(ranked, key=lambda r: r[:3])]


def compose(cfg, items, dropped=None, now=None):
    """One message from [(event, kind)], most urgent first. The same trouble on many machines is one block.
    Every machine concerned is named. dropped: {target: number of events that did not fit the queue}."""
    dropped = dropped or {}
    now = time.time() if now is None else now
    ko = cfg.notify_language == "ko"
    pick = 0 if ko else 1
    merged = OrderedDict()
    for event, kind in items:
        first = merged.pop(event["id"], None)
        if first and first[1] == "lost" and kind == "resolved":
            pass                            # it came back healthy
        elif first and kind == "resolved" and first[1] in ("opened", "brief"):
            kind = "brief"
        elif first and first[1] == "opened" and kind in ("worse", "reminder"):
            kind = "opened"
        merged[event["id"]] = (event, kind)
    groups = OrderedDict()
    for event, kind in merged.values():
        urgency, what, todo = _about(event)
        ack = event.get("ack") or {}
        if kind == "lost" and event.get("ended") and ack.get("time") == event["ended"]:
            kind = "closed"                 # Events.close_event: somebody has already looked at it
            todo = ("{c}", "{c}")
        if kind == "lost":
            urgency, todo = min(urgency, 1), _LOST_TODO
        number = re.search(r"-?\d+(?:\.\d+)?\s?(?:%|C\b)", str(event.get("text") or ""))
        words = {"i": plain(str(event.get("key") or "").partition(":")[2], 80), "t": plain(event.get("text"), 200),
                 "c": plain(ack.get("user"), 40) + (": " + plain(ack["note"], 200) if ack.get("note") else ""),
                 "v": (number.group(0).replace(" C", "\u00b0C") if number else ("많이" if ko else "most"))}
        key = (kind, event.get("kind"), event.get("key"), event.get("level"))
        groups.setdefault(key, []).append((event, kind, urgency, what[pick].format(**words), todo[pick].format(**words)))
    order = {"worse": 0, "opened": 0, "lost": 0, "reminder": 1, "closed": 2, "brief": 2, "resolved": 2}
    ready = sorted(groups.values(), key=lambda g: (order[g[0][1]], g[0][2]))
    top = ready[0][0]
    shown, total, blocks = Counter(), Counter(), []
    for group in ready:
        total.update(g[0].get("target") for g in group)
    total.update(dropped)
    for group in _fair_order(ready):
        if len(blocks) >= MAX_BLOCKS or all(shown[g[0].get("target")] >= PER_TARGET for g in group):
            continue
        shown.update(g[0].get("target") for g in group)
        event, kind, urgency, what, todo = group[0]
        names = [_name(cfg, g[0]) for g in group]
        who = ", ".join(names[:10])
        if len(names) > 10:
            who += " 외 %d곳" % (len(names) - 10) if ko else " and %d more" % (len(names) - 10)
        lines = ["%s %s: %s" % (_ICONS[kind], _HEAD[kind][pick], who), what[:1].upper() + what[1:] + "."]
        started = min(g[0].get("started") or now for g in group)
        if kind in ("resolved", "brief", "lost", "closed"):
            ended = max(g[0].get("ended") or now for g in group)
            lines[1] = ("있었던 일: " if ko else "What it was: ") + lines[1]
            if kind == "lost":
                lines.append(("얼마나 급한가: " if ko else "How urgent: ") + _URGENCY[urgency][pick])
                lines.append(("할 일: " if ko else "What to do: ") + todo)
            elif kind == "closed":
                lines.append(("닫은 사람: " if ko else "Closed by: ") + todo)
            else:
                lines.append(("걸린 시간: " if ko else "It lasted: ") + _duration(ended - started, ko))
        else:
            lines.append(("얼마나 급한가: " if ko else "How urgent: ") + _URGENCY[urgency][pick])
            lines.append(("할 일: " if ko else "What to do: ") + todo)
            lines.append(("시작: " if ko else "Since: ") + time.strftime("%Y-%m-%d %H:%M", time.localtime(started)))
            if event.get("kind") == "node" and event.get("key") == "down" or event.get("kind") in ("check", "account"):
                lines.append(("원인 정보: " if ko else "Details: ") + plain(event.get("text"), 200))
        blocks.append("\n".join(lines))
    left = [(target, count - shown[target]) for target, count in total.most_common() if count > shown[target]]
    if left:
        blocks.append("\n".join(("%s: 외 %d건" if ko else "%s: %d more") % (plain(t, 80), n) for t, n in left))
    if len(total) > 1:
        # First, because chat programs take short messages only and the end may have to go.
        blocks.insert(0, ("문제가 있거나 끝난 곳: " if ko else "Concerned: ") + ", ".join(
            "%s (%d)" % (plain(t, 40), n) if n > 1 else plain(t, 40) for t, n in total.most_common()))
    head = _HEAD[top[1]][pick] if top[1] not in ("opened", "worse") else _URGENCY[top[2]][pick]
    who = "%s: %s" % (_name(cfg, top[0]), re.split(r"[.;:] ", top[3])[0])
    count = sum(total.values())
    if count > 1:
        who += " 외 %d건" % (count - 1) if ko else " and %d more" % (count - 1)
    subject = plain("[%s] %s" % (head[:1].upper() + head[1:], who), 150)
    return Message(cfg, subject, blocks, [dict(e, change=k) for e, k in merged.values()][:200])


def test_message(cfg):
    if cfg.notify_language == "ko":
        return Message(cfg, "[시험] srvmon 알림 시험",
                       ["이 메시지가 보이면 알림이 잘 설정된 것입니다. 실제 문제는 아니니 할 일은 없습니다."], kind="test")
    return Message(cfg, "[Test] srvmon notification",
                   ["If you can read this, notifications work. Nothing is wrong and there is nothing to do."], kind="test")


# ---------------------------------------------------------------- channels

def channels(cfg):
    """Names of the configured channels."""
    return [name for name, on in (("mail", cfg.notify_smtp_host), ("webhook", cfg.notify_webhook_url),
                                  ("telegram", cfg.notify_telegram_token)) if on]


def _chat_text(message, escape, limit=CHAT_LIMIT):
    """Subject, as many whole blocks as fit, footer. Escaping happens before measuring."""
    text, skipped = escape(message.subject), 0
    footer = "\n\n" + escape("\u2014 " + message.footer)
    for i, block in enumerate(message.blocks):
        if i == 0 and len(escape(block)) > limit // 2:      # the names of hundreds of machines
            names = block.split(", ")
            while len(escape(", ".join(names))) > limit // 2 and len(names) > 1:
                names.pop()
            block = "%s (+%d)" % (", ".join(names), block.count(", ") + 1 - len(names))
        block = "\n\n" + "\n".join(escape(line) for line in block.split("\n"))
        if skipped or len(text) + len(block) + len(footer) + 10 > limit:
            skipped += 1
        else:
            text += block
    return text + ("\n\n(+%d)" % skipped if skipped else "") + footer


def _slack_escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _discord_escape(text):
    return re.sub(r"([\\*_~`|>#\[\]()<@:-])", r"\\\1", text)


def webhook_body(kind, message):
    """The JSON each service documents (checked 2026-12)."""
    if kind == "slack":
        # plain_text: no markup, mention or link in it can work. `text` is what the phone banner shows.
        blocks = [{"type": "section", "text": {"type": "plain_text", "emoji": False,
                                               "text": _chat_text(message, lambda t: t)}}]
        if message.link:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "<%s>" % _slack_escape(message.link)}})
        return {"text": _slack_escape(message.subject), "blocks": blocks}
    if kind == "discord":
        text = _chat_text(message, _discord_escape, CHAT_LIMIT - len(message.link) % CHAT_LIMIT)
        if message.link:
            text += "\n<%s>" % message.link
        return {"content": text, "allowed_mentions": {"parse": []}, "flags": 4}     # 4 = no link previews
    if kind == "teams":
        # A Workflows webhook takes an Adaptive Card. TextRun, unlike TextBlock, knows no markdown.
        body = [{"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": message.subject, "weight": "Bolder"}]}]
        text = _chat_text(message, lambda t: t, 8000).split("\n\n")[1:]
        for block in text:
            for i, line in enumerate(block.split("\n")):
                body.append({"type": "RichTextBlock", "spacing": "None" if i else "Medium",
                             "inlines": [{"type": "TextRun", "text": line}]})
        card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                "version": "1.2", "body": body}
        if message.link:
            card["actions"] = [{"type": "Action.OpenUrl", "title": "srvmon", "url": message.link}]
        return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                    "contentUrl": None, "content": card}]}
    return {"source": "srvmon", "site": message.footer, "type": message.kind, "subject": message.subject,
            "text": "\n\n".join(message.blocks), "link": message.link, "events": message.events}


def _tls():
    return ssl.create_default_context()


class _Deadline(object):
    """Ends a delivery that trickles on forever: the socket is shut down after `seconds`."""

    def __init__(self, seconds):
        self._holder = None
        self._timer = threading.Timer(seconds, self._cut)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, holder):
        """holder.sock is looked up when the time is over; it changes with STARTTLS."""
        self._holder = holder

    def _cut(self):
        try:
            socket.socket.shutdown(self._holder.sock, socket.SHUT_RDWR)
        except (AttributeError, TypeError, OSError):
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._timer.cancel()


def _post(url, body, timeout):
    """POST JSON -> (status, headers, first 64 KB). No redirects, no proxy from the environment: the
    address is a secret and goes to nobody but the host in it."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=_tls())
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    with _Deadline(DEADLINE) as deadline:
        try:
            deadline.watch(conn)
            path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            conn.request("POST", path, json.dumps(body, ensure_ascii=False).encode("utf-8", "replace"),
                         {"Content-Type": "application/json; charset=utf-8", "User-Agent": "srvmon"})
            reply = conn.getresponse()
            return reply.status, reply.headers, reply.read(65536)
        finally:
            conn.close()


def _http_result(service, status, headers, data):
    if 200 <= status < 300:
        return
    wait = headers.get("Retry-After") or ""
    wait = float(wait) if re.match(r"[0-9]{1,6}(\.[0-9]{1,6})?\Z", wait) else 0
    if status == 429:
        raise DeliveryError("%s asks us to send less often" % service, wait or 60)
    if 300 <= status < 400:
        raise DeliveryError("%s answered with a redirect; enter the final address" % service)
    if status in (401, 403, 404, 410):
        raise DeliveryError("%s refused (HTTP %d): the address or token is wrong or was withdrawn" % (service, status))
    raise DeliveryError("%s answered HTTP %d" % (service, status), wait)


def _send_webhook(cfg, message, timeout):
    kind, url = cfg.notify_webhook_kind, cfg.notify_webhook_url
    if kind == "discord" and "wait=" not in urlsplit(url).query:
        url += ("&" if urlsplit(url).query else "?") + "wait=true"      # else errors are not reported
    _http_result("the webhook", *_post(url, webhook_body(kind, message), timeout))


def _send_telegram(cfg, message, timeout):
    text = _chat_text(message, lambda t: t, 3500 - len(message.link) % 3500)
    if message.link:
        text += "\n" + message.link
    # No parse_mode: Telegram then shows the text as it is.
    status, headers, data = _post("https://%s/bot%s/sendMessage" % (TELEGRAM_HOST, cfg.notify_telegram_token),
                                  {"chat_id": cfg.notify_telegram_chat, "text": text,
                                   "link_preview_options": {"is_disabled": True}}, timeout)
    try:
        reply = json.loads(data.decode("utf-8"))
    except ValueError:
        reply = {}
    reply = reply if isinstance(reply, dict) else {}
    if status == 429:
        wait = (reply.get("parameters") or {}).get("retry_after")
        raise DeliveryError("Telegram asks us to send less often", wait if isinstance(wait, int) else 60)
    if status == 400:
        raise DeliveryError("Telegram refused: is telegram_chat right, and has the bot been started or added there?")
    _http_result("Telegram", status, headers, data)
    if reply.get("ok") is not True:
        raise DeliveryError("Telegram did not confirm the message")


def mail(cfg, message):
    msg = EmailMessage(policy=email.policy.SMTP)
    user, _, domain = cfg.notify_mail_from.partition("@")
    # Letters only: Python 3.6 folds a long name with "<", "," or "@" in it into a different address.
    msg["From"] = Address(" ".join(re.sub(r"[^\w .-]", " ", message.footer).split())[:60], user, domain)
    msg["To"] = ", ".join(cfg.notify_mail_to)
    msg["Subject"] = message.subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=domain)
    msg["Auto-Submitted"] = "auto-generated"                # no holiday replies, please
    msg.set_content("\n\n".join(message.blocks + ([message.link] if message.link else []) + ["-- \n" + message.footer])
                    + "\n", charset="utf-8", cte="base64")
    return msg


def _send_mail(cfg, message, timeout):
    msg = mail(cfg, message)
    host, port, security = cfg.notify_smtp_host, cfg.notify_smtp_port, cfg.notify_smtp_security
    name = socket.gethostname() or "localhost"
    with _Deadline(DEADLINE) as deadline:
        if security == "tls":
            server = smtplib.SMTP_SSL(local_hostname=name, timeout=timeout, context=_tls())
        else:
            server = smtplib.SMTP(local_hostname=name, timeout=timeout)
        server._host = host         # the constructor sets this only if it connects; TLS checks the name against it
        deadline.watch(server)
        try:
            server.connect(host, port)
            if security == "starttls":
                server.starttls(context=_tls())             # raises if not offered; never goes on without
            if cfg.notify_smtp_user:
                server.login(cfg.notify_smtp_user, cfg.notify_smtp_password)
            refused = server.send_message(msg, cfg.notify_mail_from, cfg.notify_mail_to)
            try:
                server.quit()
            except (smtplib.SMTPException, OSError):
                pass
        finally:
            server.close()
    if refused:
        raise DeliveryError("the mail server refused %d of %d addresses in mail_to"
                            % (len(refused), len(cfg.notify_mail_to)))


_SENDERS = {"mail": _send_mail, "webhook": _send_webhook, "telegram": _send_telegram}


def _explain(error):
    """Our own words only. The text of an exception may quote addresses, tokens or server replies."""
    if isinstance(error, DeliveryError):
        return str(error)
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return "the mail server refused smtp_user or smtp_password"
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return "the mail server does not offer what smtp_security or smtp_user needs"
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return "the mail server refused every address in mail_to"
    if isinstance(error, smtplib.SMTPSenderRefused):
        return "the mail server refused mail_from"
    if isinstance(error, smtplib.SMTPResponseException):
        return "the mail server answered with error %d" % error.smtp_code
    if isinstance(error, (smtplib.SMTPException, http.client.HTTPException)):
        return "the server closed the connection or gave an answer that makes no sense"
    if isinstance(error, (ssl.CertificateError, getattr(ssl, "SSLCertVerificationError", ssl.CertificateError))) \
            or "CERTIFICATE_VERIFY_FAILED" in str(getattr(error, "reason", "")):
        return "the certificate of the server cannot be trusted (wrong name, expired, or from an unknown issuer)"
    if isinstance(error, ssl.SSLError):
        return "no encrypted connection possible (wrong port or smtp_security?)"
    if isinstance(error, socket.gaierror):
        return "the host name cannot be resolved"
    if isinstance(error, socket.timeout):
        return "no answer in time"
    if isinstance(error, ConnectionRefusedError):
        return "the server refused the connection (wrong port?)"
    if isinstance(error, OSError):
        return "the connection failed (network problem)"
    return "internal error (%s)" % type(error).__name__


def deliver(cfg, channel, message, timeout=TIMEOUT):
    """(ok, text, seconds to stay away). Never raises."""
    try:
        _SENDERS[channel](cfg, message, timeout)
        return True, "delivered", 0
    except Exception as e:
        return False, _explain(e), getattr(e, "wait", 0)


# ---------------------------------------------------------------- queue and worker

class _Channel(object):
    def __init__(self):
        self.items = []             # [(sequence number, time, event, kind)]
        self.due = None             # monotonic; None = nothing to do
        self.fails = 0
        self.dropped = Counter()    # target -> events that did not fit
        self.last = None            # {"time", "ok", "message"}
        self.tokens, self.refilled = float(BURST), time.monotonic()


class Notifier(object):
    """path: file for what is not delivered yet; None = memory only (as for a mere test message)."""

    def __init__(self, cfg, path=None):
        self.cfg = cfg
        self.path = path
        self._cond = threading.Condition()
        self._testing = threading.Lock()
        self._channels = {name: _Channel() for name in channels(cfg)}
        self._told = OrderedDict()          # ids of events that were passed on, for their "resolved"
        self._sequence = 0
        self._stopping = False
        self._thread = self._saver = None
        self._changed = 0                   # counts changes of the queue; _saved = the last one in the file
        self._saved = 0
        self._file = threading.Lock()
        self._unsaved = False               # the last write failed
        if path is not None:
            self._load()

    def start(self):
        self._thread = threading.Thread(target=self._work, name="srvmon-notify", daemon=True)
        self._thread.start()
        if self.path is not None:
            self._saver = threading.Thread(target=self._save_changes, name="srvmon-notify-file", daemon=True)
            self._saver.start()

    def stop(self, timeout=6):
        """Keep the queue, then give what is waiting one short try. send() still works afterwards: what
        comes in while the other parts stop is written to the file at once."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        self._save()
        if self._thread is not None:
            self._thread.join(timeout)
        if self._saver is not None:
            self._saver.join(2)
        self._save()

    # -- the file

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            events = {int(n): (float(t), e, k) for n, t, e, k in data["events"]
                      if isinstance(e, dict) and "id" in e and "target" in e and k in _HEAD}
            told = [i for i in data["told"] if isinstance(i, (int, str))]
            queues = {name: ([int(n) for n in q["items"]], {str(t): int(n) for t, n in q["dropped"].items()})
                      for name, q in data["channels"].items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            _log("%s cannot be used (%s); starting with an empty queue" % (self.path, type(e).__name__))
            return
        self._told.update((i, True) for i in told[-5000:])
        self._sequence = max(list(events) + [0])
        for name, (numbers, dropped) in queues.items():
            ch = self._channels.get(name)
            if ch is not None:              # else the channel was taken out of the conf meanwhile
                ch.items = [(n,) + events[n] for n in numbers if n in events][-MAX_QUEUE:]
                ch.dropped = Counter(dropped)
                ch.due = time.monotonic() + min(5, GROUP_SECONDS) if ch.items else None

    def _save(self):
        if self.path is None:
            return
        with self._file:
            with self._cond:
                if self._saved == self._changed:
                    return
                change, events = self._changed, {}
                for ch in self._channels.values():
                    events.update((i[0], list(i)) for i in ch.items)
                data = {"events": [events[n] for n in sorted(events)], "told": list(self._told),
                        "channels": {name: {"items": [i[0] for i in ch.items], "dropped": dict(ch.dropped)}
                                     for name, ch in self._channels.items()}}
            try:
                replace_file(self.path, json.dumps(data).encode("ascii"))
                self._unsaved = False
            except (OSError, ValueError, TypeError) as e:
                if not self._unsaved:
                    _log("undelivered messages cannot be kept in a file: %s" % type(e).__name__)
                self._unsaved = True
                return
            self._saved = change

    def _save_changes(self):
        """Own thread: neither polling nor a slow mail server waits for the disk, nor the file for them."""
        while True:
            with self._cond:
                while self._saved == self._changed and not self._stopping:
                    self._cond.wait(60)
                if self._stopping:
                    return                  # from here on stop() and send() write themselves
            self._save()
            time.sleep(5 if self._unsaved else 0.2)     # many changes at once are one write

    def _touch(self):
        self._changed += 1
        self._cond.notify_all()

    def reload(self, cfg):
        with self._cond:
            self.cfg = cfg
            self._channels = {name: self._channels.get(name) or _Channel() for name in channels(cfg)}
            self._touch()
            for ch in self._channels.values():
                ch.fails = 0                # the mistake may just have been corrected
                if ch.items:
                    ch.due = time.monotonic()
            self._cond.notify_all()

    def send(self, event, kind):
        """Queue one change: opened, worse, reminder, lost or resolved. Returns at once."""
        if kind not in ("opened", "worse", "reminder", "lost", "resolved"):
            return
        with self._cond:
            known = event["id"] in self._told
            if event.get("level") != "crit" and self.cfg.notify_min_level == "crit" \
                    and not (kind in ("resolved", "lost") and known):
                return
            if kind == "resolved":
                self._told.pop(event["id"], None)
            else:
                self._told[event["id"]] = True
                while len(self._told) > 5000:
                    self._told.popitem(last=False)
            self._sequence += 1
            for ch in self._channels.values():
                ch.items.append((self._sequence, time.time(), dict(event), kind))
                if len(ch.items) > MAX_QUEUE:
                    self._make_room(ch)
                if ch.due is None:
                    ch.due = time.monotonic() + GROUP_SECONDS
            self._touch()
            stopping = self._stopping
        if stopping:
            self._save()

    @staticmethod
    def _make_room(ch):
        """The machine with the most entries gives up its oldest ones, and they are still counted."""
        target = Counter(i[2].get("target") for i in ch.items).most_common(1)[0][0]
        gone = [i[0] for i in ch.items if i[2].get("target") == target][:MAX_QUEUE // 50 or 1]
        ch.items = [i for i in ch.items if i[0] not in gone]
        ch.dropped[str(target)] += len(gone)

    def test(self):
        """Send a test message now, outside the queue. [{"channel", "ok", "message"}]"""
        with self._cond:
            cfg, names = self.cfg, list(self._channels)
        results = {}

        def one(name):
            ok, text, _ = deliver(cfg, name, test_message(cfg))
            results[name] = {"channel": name, "ok": ok, "message": text}
            self._note(name, ok, text)
        with self._testing:
            threads = [threading.Thread(target=one, args=(n,), daemon=True) for n in names]
            for t in threads:
                t.start()
            for t in threads:
                t.join(DEADLINE + 10)
        return [results.get(n, {"channel": n, "ok": False, "message": "no answer in time"}) for n in names]

    def status(self):
        """[{"channel", "kind", "last": {"time","ok","message"}|None, "waiting": events not delivered yet}]"""
        with self._cond:
            return [{"channel": name, "kind": self.cfg.notify_webhook_kind if name == "webhook" else name,
                     "last": dict(ch.last) if ch.last else None, "waiting": len(ch.items)}
                    for name, ch in self._channels.items()]

    def _note(self, name, ok, text):
        with self._cond:
            ch = self._channels.get(name)
            if ch is None:
                return
            if not ok and (ch.last is None or ch.last["ok"] or ch.last["message"] != text):
                _log("%s: %s" % (name, text))
            ch.last = {"time": time.time(), "ok": ok, "message": text}

    def _work(self):
        while True:
            with self._cond:
                now = time.monotonic()
                waiting = [(ch.due, name, ch) for name, ch in self._channels.items() if ch.items and ch.due is not None]
                if self._stopping:
                    break
                if not waiting or min(w[0] for w in waiting) > now:
                    self._cond.wait(min([w[0] - now for w in waiting] + [60]))
                    continue
                _, name, ch = min(waiting, key=lambda w: w[0])
                ch.tokens = min(float(BURST), ch.tokens + (now - ch.refilled) / REFILL_SECONDS)
                ch.refilled = now
                if ch.tokens < 1:           # wait, and let the messages merge meanwhile
                    ch.due = now + (1 - ch.tokens) * REFILL_SECONDS
                    continue
                ch.tokens -= 1
            self._attempt(name, ch, TIMEOUT)
        with self._cond:
            left = [(name, ch) for name, ch in self._channels.items() if ch.items and not ch.fails]
        for name, ch in left:
            self._attempt(name, ch, 2)

    def _attempt(self, name, ch, timeout):
        with self._cond:
            cfg, items, dropped = self.cfg, list(ch.items), Counter(ch.dropped)
        try:
            ok, text, wait = deliver(cfg, name, compose(cfg, [(e, k) for _, _, e, k in items], dropped), timeout)
        except Exception as e:              # an event we cannot put into words must not block the queue
            _log("message dropped: internal error (%s)" % type(e).__name__)
            ok, text, wait = None, "internal error (%s)" % type(e).__name__, 0
        self._note(name, bool(ok), text)
        with self._cond:
            now = time.monotonic()
            if ok is not False:
                ch.items = [i for i in ch.items if i[0] > items[-1][0]]
                ch.dropped, ch.fails = ch.dropped - dropped, 0
                ch.due = now + GROUP_SECONDS if ch.items else None
                self._touch()
                return
            ch.fails += 1
            keep = [i for i in ch.items if time.time() - i[1] < KEEP_SECONDS]
            if len(keep) < len(ch.items):
                ch.dropped.update(str(i[2].get("target")) for i in ch.items if i not in keep)
                ch.items = keep
                self._touch()
            pause = min(LONGEST_PAUSE, FIRST_PAUSE * 2 ** min(10, ch.fails - 1))
            ch.due = now + max(pause, min(3600, wait)) if keep else None
