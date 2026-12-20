"""Configuration loading. INI file; one [node:NAME] section per sub node."""
import configparser
import ipaddress
import os
import re
import socket
from urllib.parse import urlsplit

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
ADDR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}$")
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")
MAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9.-]{1,253}$")
MAX_CONTACT = 200
LIMITS = ("warn_cpu", "warn_mem", "warn_disk", "crit_disk", "warn_temp")
CLIENT_IP_HEADERS = ("X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP")
SMTP_PORTS = {"starttls": 587, "tls": 465, "none": 25}


class ConfigError(Exception):
    pass


class Node(object):
    """role: main|sub. `local` nodes are read without SSH."""

    def __init__(self, name, role="sub", address="", label="", group="", ssh_user="srvmon",
                 ssh_port=22, mac="", wol_broadcast="255.255.255.255",
                 bmc_address="", bmc_user="", bmc_password="", bmc_interface="lanplus"):
        self.name = name
        self.role = role
        self.local = role == "main"
        self.address = address or name
        self.label = label or name
        self.group = group
        self.ssh_user = ssh_user
        self.ssh_port = ssh_port
        self.mac = mac
        self.wol_broadcast = wol_broadcast
        self.bmc_address = bmc_address
        self.bmc_user = bmc_user
        self.bmc_password = bmc_password
        self.bmc_interface = bmc_interface
        for key in LIMITS:                # None = as in [monitor]; read them with Config.limit()
            setattr(self, key, None)


class Check(object):
    """[check:NAME], a service watched from the main node.
    http: `target` is the URL. tcp: `host`, `port`. ping: `host`."""

    def __init__(self, name, kind, target, label="", interval=60, timeout=10, expect_status="200-399",
                 verify_tls=True, cert_warn_days=21):
        self.name = name
        self.kind = kind
        self.target = target
        self.label = label or name
        self.interval = interval
        self.timeout = timeout
        self.expect_status = expect_status      # e.g. "200-399,401": checked, no spaces
        self.verify_tls = verify_tls
        self.cert_warn_days = cert_warn_days
        self.host, self.port = None, None


class Config(object):
    def __init__(self):
        self.path = None
        # [server]
        self.site = "Server Monitor"
        self.contact = ""                 # shown after login: who to call when a server has trouble
        self.listen = "0.0.0.0"
        self.port = 8443
        self.tls_cert = "/etc/srvmon/tls/cert.pem"
        self.tls_key = "/etc/srvmon/tls/key.pem"
        self.data_dir = "/var/lib/srvmon"
        self.helper_socket = "/run/srvmon/helper.sock"
        self.service_user = "srvmon"
        # [auth]
        self.pam_service = "srvmon"
        self.allow_groups = []            # empty = every Linux account that PAM accepts
        self.admin_groups = ["wheel", "sudo"]
        self.allow_root = False
        self.session_minutes = 60
        self.max_failures = 5
        self.lockout_minutes = 10
        self.totp = "off"                 # off | external | always
        self.totp_dir = "/etc/srvmon/totp"              # root only; USER -> secret
        self.helper_state = "/var/lib/srvmon-helper"    # root only; codes already used
        # [monitor]
        self.interval = 10
        self.ssh_timeout = 8
        self.workers = 32
        self.retention_days = 90
        self.warn_cpu = 95
        self.warn_mem = 95
        self.warn_disk = 85
        self.crit_disk = 95
        self.warn_temp = 85
        # [power]
        self.allow_main_power = False
        # [notify]. A channel is on when smtp_host, webhook_url or telegram_token is set.
        self.notify_min_level = "crit"
        self.notify_repeat_hours = 24     # 0 = never remind
        self.notify_language = "ko"
        self.notify_link = ""
        self.notify_smtp_host = ""
        self.notify_smtp_port = 0         # load() fills in the usual port for smtp_security
        self.notify_smtp_security = "starttls"
        self.notify_smtp_user = ""
        self.notify_smtp_password = ""
        self.notify_mail_from = ""
        self.notify_mail_to = []
        self.notify_webhook_kind = "generic"
        self.notify_webhook_url = ""
        self.notify_telegram_token = ""
        self.notify_telegram_chat = ""
        # [proxy]
        self.proxy_trusted = []           # ipaddress networks; empty = no proxy
        self.proxy_client_ip_header = "X-Forwarded-For"
        self.proxy_public_host = []       # lower case, as in the browser's address bar, port only if not 443
        self.proxy_read_only = True
        # [metrics]
        self.metrics_token = ""           # empty = /metrics does not exist
        # [terminal]
        self.terminal_enabled = False
        self.terminal_idle_minutes = 15   # without a key press
        self.terminal_max_hours = 8
        self.terminal_external = False    # also through the reverse proxy; needs read_only = no and a one-time code
        self.nodes = []
        self.checks = []                  # Check objects in the order of the file

    def node(self, name):
        for n in self.nodes:
            if n.name == name:
                return n
        return None

    @property
    def main(self):
        return self.nodes[0]

    def limit(self, node, key):
        """Warning limit for this node: its own, else the one in [monitor]. key: one of LIMITS."""
        value = getattr(node, key, None)
        return getattr(self, key) if value is None else value

    @property
    def secrets(self):
        """Every secret in the conf, so that any text can be cleaned of them before it is logged."""
        return [v for v in [self.notify_smtp_password, self.notify_webhook_url, self.notify_telegram_token,
                            self.metrics_token] + [n.bmc_password for n in self.nodes] if v]


_FIELDS = {
    "server": {"site": str, "contact": str, "listen": str, "port": int, "tls_cert": str, "tls_key": str,
               "data_dir": str, "helper_socket": str, "service_user": str},
    "auth": {"pam_service": str, "allow_groups": list, "admin_groups": list, "allow_root": bool,
             "session_minutes": int, "max_failures": int, "lockout_minutes": int,
             "totp": ("off", "external", "always"), "totp_dir": str, "helper_state": str},
    "monitor": {"interval": int, "ssh_timeout": int, "workers": int, "retention_days": int,
                "warn_cpu": int, "warn_mem": int, "warn_disk": int, "crit_disk": int, "warn_temp": int},
    "power": {"allow_main_power": bool},
    "notify": {"min_level": ("warn", "crit"), "repeat_hours": "count", "language": ("ko", "en"), "link": str,
               "smtp_host": str, "smtp_port": int, "smtp_security": ("starttls", "tls", "none"), "smtp_user": str,
               "smtp_password": str, "mail_from": str, "mail_to": list,
               "webhook_kind": ("slack", "teams", "discord", "generic"), "webhook_url": str,
               "telegram_token": str, "telegram_chat": str},
    "proxy": {"trusted": list, "client_ip_header": CLIENT_IP_HEADERS, "public_host": list, "read_only": bool},
    "metrics": {"token": str},
    "terminal": {"enabled": bool, "idle_minutes": int, "max_hours": int, "external": bool},
}
_PREFIXED = ("notify", "proxy", "metrics", "terminal")      # [notify] link -> cfg.notify_link
_CHECK_KEYS = {"kind": ("http", "tcp", "ping"), "target": str, "label": str, "interval": int, "timeout": int,
               "expect_status": str, "verify_tls": bool, "cert_warn_days": "count"}
_NODE_KEYS = {"address", "label", "group", "ssh_user", "ssh_port", "mac", "wol_broadcast",
              "bmc_address", "bmc_user", "bmc_password", "bmc_interface"} | set(LIMITS)


def _convert(section, key, kind, sec):
    """Errors name the key, never the value: it may be a password that slipped into the wrong line."""
    value = sec[key].strip()
    if kind is str:
        return value
    if kind is list:
        return value.replace(",", " ").split()
    if isinstance(kind, tuple):
        for choice in kind:
            if value.lower() == choice.lower():
                return choice
        raise ConfigError("[%s] %s: must be one of %s" % (section, key, ", ".join(kind)))
    if kind is bool:
        try:
            return sec.getboolean(key)
        except ValueError:
            raise ConfigError("[%s] %s: must be yes or no" % (section, key))
    lowest = 0 if kind == "count" else 1
    if not re.match(r"[0-9]{1,9}\Z", value) or int(value) < lowest:
        raise ConfigError("[%s] %s: must be a whole number, %d or more" % (section, key, lowest))
    return int(value)


def _read(path):
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    try:
        with open(path, encoding="utf-8") as f:
            cp.read_file(f)
    except configparser.MissingSectionHeaderError as e:
        raise ConfigError("cannot read %s: line %d comes before any [section]" % (path, e.lineno))
    except configparser.ParsingError as e:          # its own text quotes the line, perhaps a password
        raise ConfigError("cannot read %s: line %s is not \"name = value\""
                          % (path, ", ".join(str(number) for number, _ in e.errors)))
    except (OSError, UnicodeDecodeError, configparser.Error) as e:
        raise ConfigError("cannot read %s: %s" % (path, " ".join(str(e).split())))
    return cp


def _known_keys(section, sec, allowed):
    for key in sec:
        if key not in allowed:
            raise ConfigError("[%s] unknown key: %s" % (section, key))


def _set_limits(node, section, sec):
    for key in LIMITS:
        if key in sec:
            setattr(node, key, _convert(section, key, int, sec))


def load(path):
    cp = _read(path)
    cfg = Config()
    cfg.path = os.path.abspath(path)
    main = Node(socket.gethostname().split(".")[0] or "main", role="main", address="127.0.0.1")
    subs = []
    for section in cp.sections():
        sec = cp[section]
        if section in _FIELDS:
            _known_keys(section, sec, _FIELDS[section])
            for key in sec:
                name = "%s_%s" % (section, key) if section in _PREFIXED else key
                setattr(cfg, name, _convert(section, key, _FIELDS[section][key], sec))
        elif section == "main":
            _known_keys(section, sec, ("name", "label", "group", "address", "ssh_port") + LIMITS)
            main = Node(sec.get("name", main.name).strip(), role="main",
                        address=sec.get("address", "").strip() or "127.0.0.1",
                        label=sec.get("label", "").strip(), group=sec.get("group", "").strip())
            if "ssh_port" in sec:
                main.ssh_port = _convert(section, "ssh_port", int, sec)
            _set_limits(main, section, sec)
        elif section.startswith("node:"):
            _known_keys(section, sec, _NODE_KEYS)
            kw = {k: sec[k].strip() for k in sec if k not in LIMITS}
            if "ssh_port" in kw:
                kw["ssh_port"] = _convert(section, "ssh_port", int, sec)
            subs.append(Node(section[5:].strip(), **kw))
            _set_limits(subs[-1], section, sec)
        elif section.startswith("check:"):
            _known_keys(section, sec, _CHECK_KEYS)
            cfg.checks.append(_check(section, {k: _convert(section, k, _CHECK_KEYS[k], sec) for k in sec}))
        else:
            raise ConfigError("unknown section [%s]" % section)
    cfg.nodes = [main] + subs
    _validate(cfg)
    _validate_notify(cfg)
    _validate_proxy(cfg)
    if cfg.metrics_token and not re.match(r"[!-~]{24,200}\Z", cfg.metrics_token):
        raise ConfigError("[metrics] token: 24 to 200 letters, digits or signs, no spaces")
    return cfg


def _url(text, schemes):
    """The split URL if it is an absolute one without user info and odd characters, else None."""
    if not re.match(r"[!-~]{1,2000}\Z", text):
        return None
    try:
        url = urlsplit(text)
        url.port                            # raises ValueError if it is not a number
    except ValueError:
        return None
    if url.scheme not in schemes or not url.hostname or "@" in url.netloc \
            or not (ADDR_RE.match(url.hostname) or _address(url.hostname)):
        return None
    return url


def _address(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _check(section, kw):
    def bad(text):
        raise ConfigError("[%s] %s" % (section, text))

    name = section[6:].strip()
    if not NAME_RE.match(name):
        bad("invalid name")
    for key in ("kind", "target"):
        if not kw.get(key):
            bad("%s is missing" % key)
    if "expect_status" in kw:
        ranges = []
        for part in kw["expect_status"].replace(",", " ").split():
            found = re.match(r"([1-5][0-9][0-9])(?:-([1-5][0-9][0-9]))?\Z", part)
            if not found or int(found.group(2) or 999) < int(found.group(1)):
                bad("expect_status: use numbers like 200-399 or 200,401")
            ranges.append(part)
        if not ranges:
            bad("expect_status is empty")
        kw["expect_status"] = ",".join(ranges)
    if not all(c.isprintable() for c in kw.get("label", "")) or len(kw.get("label", "")) > 100:
        bad("label: one line of plain text, at most 100 characters")
    check = Check(name, **kw)
    if check.interval < 10 or check.interval > 86400:
        bad("interval: 10 to 86400 seconds")
    if check.timeout > 60:
        bad("timeout: at most 60 seconds")
    if check.kind == "http":
        url = _url(check.target, ("http", "https"))
        if url is None:
            bad("target: must be a web address like https://www.example.org/ (no user name or password in it)")
        check.host, check.port = url.hostname, url.port or (443 if url.scheme == "https" else 80)
    elif check.kind == "tcp":
        found = re.match(r"(?:\[([0-9A-Fa-f:.]+)\]|([^:\[\]]+)):([0-9]{1,5})\Z", check.target)
        if found:
            check.host, check.port = found.group(1) or found.group(2), int(found.group(3))
        if not found or not 1 <= check.port <= 65535:
            bad("target: must be host:port")
    else:
        check.host = check.target
    # The host reaches ping's argv: a leading "-" must be impossible.
    if not (ADDR_RE.match(check.host) or _address(check.host)):
        bad("target: invalid host")
    return check


def _validate_notify(cfg):
    def bad(text):
        raise ConfigError("[notify] " + text)

    if cfg.notify_link and (len(cfg.notify_link) > 300 or _url(cfg.notify_link, ("http", "https")) is None):
        bad("link: must be a web address like https://monitor.example.org/")
    if cfg.notify_smtp_host:
        if not ADDR_RE.match(cfg.notify_smtp_host):
            bad("smtp_host: invalid host")
        if not cfg.notify_mail_from or not cfg.notify_mail_to:
            bad("mail needs both mail_from and mail_to")
        if bool(cfg.notify_smtp_user) != bool(cfg.notify_smtp_password):
            bad("smtp_user and smtp_password belong together")
        if cfg.notify_smtp_user and cfg.notify_smtp_security == "none":
            bad("smtp_security = none would send the password unencrypted; use starttls or tls")
        if not cfg.notify_smtp_port:
            cfg.notify_smtp_port = SMTP_PORTS[cfg.notify_smtp_security]
        if cfg.notify_smtp_port > 65535:
            bad("smtp_port out of range")
    elif cfg.notify_mail_to:
        bad("mail_to is set but smtp_host is missing")
    for address in [cfg.notify_mail_from] * bool(cfg.notify_mail_from) + cfg.notify_mail_to:
        if not MAIL_RE.match(address):
            bad("mail_from and mail_to: plain addresses like admin@example.org")
    if len(cfg.notify_mail_to) > 50:
        bad("mail_to: at most 50 addresses")
    if cfg.notify_webhook_url:
        # The address is itself the secret of these services. Plain http only for one's own receiver.
        schemes = ("http", "https") if cfg.notify_webhook_kind == "generic" else ("https",)
        if _url(cfg.notify_webhook_url, schemes) is None:
            bad("webhook_url: must be the complete https:// address")
    if bool(cfg.notify_telegram_token) != bool(cfg.notify_telegram_chat):
        bad("telegram_token and telegram_chat belong together")
    if cfg.notify_telegram_token and not re.match(r"[0-9]{3,20}:[A-Za-z0-9_-]{20,100}\Z", cfg.notify_telegram_token):
        bad("telegram_token: must look like 123456:ABC...")
    if cfg.notify_telegram_chat and not re.match(r"(-?[0-9]{1,20}|@[A-Za-z0-9_]{4,64})\Z", cfg.notify_telegram_chat):
        bad("telegram_chat: must be a chat number or @channelname")


def _validate_proxy(cfg):
    networks = []
    for text in cfg.proxy_trusted:
        try:
            net = ipaddress.ip_network(text)
        except ValueError:
            raise ConfigError("[proxy] trusted: %s is not an IP address or a network like 192.0.2.0/24" % text)
        if net.version == 6 and net.network_address.ipv4_mapped and net.prefixlen >= 96:
            net = ipaddress.ip_network("%s/%d" % (net.network_address.ipv4_mapped, net.prefixlen - 96))
        if net.prefixlen < (8 if net.version == 4 else 16):
            raise ConfigError("[proxy] trusted: %s is far too wide; name only the proxy itself" % text)
        networks.append(net)
    cfg.proxy_trusted = networks
    hosts = []
    for text in cfg.proxy_public_host:
        host = re.sub(r":443\Z", "", text.lower())
        if not re.match(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?\Z", host):
            raise ConfigError("[proxy] public_host: only the name, like monitor.example.org")
        hosts.append(host)
    cfg.proxy_public_host = hosts
    if bool(networks) != bool(hosts):
        raise ConfigError("[proxy] trusted and public_host belong together")


def _validate(cfg):
    # Services such as su or runuser accept root's requests without any password, and the helper is root.
    if not re.match(r"srvmon[A-Za-z0-9_-]{0,40}\Z", cfg.pam_service):
        raise ConfigError("[auth] pam_service: must be srvmon or start with srvmon. For other login rules edit "
                          "/etc/pam.d/srvmon, or copy it to /etc/pam.d/srvmon-NAME and name that here")
    if not 1 <= cfg.port <= 65535:
        raise ConfigError("[server] port out of range")
    if len(cfg.contact) > MAX_CONTACT:
        raise ConfigError("[server] contact: at most %d characters" % MAX_CONTACT)
    if not all(c.isprintable() for c in cfg.contact):
        raise ConfigError("[server] contact: one line of plain text only (no line breaks or control characters)")
    if cfg.terminal_idle_minutes > 1440:
        raise ConfigError("[terminal] idle_minutes: at most 1440")
    if cfg.terminal_max_hours > 24:
        raise ConfigError("[terminal] max_hours: at most 24")
    if len(set(c.name for c in cfg.checks)) != len(cfg.checks):
        raise ConfigError("two checks have the same name")
    seen = set()
    for n in cfg.nodes:
        where = "node %r" % n.name
        if not NAME_RE.match(n.name):
            raise ConfigError("%s: invalid name" % where)
        if n.name in seen:
            raise ConfigError("%s: duplicate name" % where)
        seen.add(n.name)
        # Addresses and users reach ssh/ipmitool argv: a leading "-" must be impossible.
        if not ADDR_RE.match(n.address):
            raise ConfigError("%s: invalid address" % where)
        if n.bmc_address and not ADDR_RE.match(n.bmc_address):
            raise ConfigError("%s: invalid bmc_address" % where)
        if not USER_RE.match(n.ssh_user):
            raise ConfigError("%s: invalid ssh_user" % where)
        if n.bmc_user and n.bmc_user.startswith("-"):
            raise ConfigError("%s: invalid bmc_user" % where)
        if n.bmc_interface not in ("lanplus", "lan"):
            raise ConfigError("%s: bmc_interface must be lanplus or lan" % where)
        if n.mac and not MAC_RE.match(n.mac):
            raise ConfigError("%s: mac must look like 00:11:22:33:44:55" % where)
        if not 1 <= n.ssh_port <= 65535:
            raise ConfigError("%s: ssh_port out of range" % where)
