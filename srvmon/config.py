"""Configuration loading. INI file; one [node:NAME] section per sub node."""
import configparser
import os
import re
import socket

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
ADDR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}$")
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")


MAX_CONTACT = 200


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
        self.nodes = []

    def node(self, name):
        for n in self.nodes:
            if n.name == name:
                return n
        return None

    @property
    def main(self):
        return self.nodes[0]


_FIELDS = {
    "server": {"site": str, "contact": str, "listen": str, "port": int, "tls_cert": str, "tls_key": str,
               "data_dir": str, "helper_socket": str, "service_user": str},
    "auth": {"pam_service": str, "allow_groups": list, "admin_groups": list, "allow_root": bool,
             "session_minutes": int, "max_failures": int, "lockout_minutes": int},
    "monitor": {"interval": int, "ssh_timeout": int, "workers": int, "retention_days": int,
                "warn_cpu": int, "warn_mem": int, "warn_disk": int, "crit_disk": int, "warn_temp": int},
    "power": {"allow_main_power": bool},
}
_NODE_KEYS = {"address", "label", "group", "ssh_user", "ssh_port", "mac", "wol_broadcast",
              "bmc_address", "bmc_user", "bmc_password", "bmc_interface"}


def _convert(section, key, kind, sec):
    try:
        if kind is bool:
            return sec.getboolean(key)
        if kind is int:
            value = int(sec[key])
            if value <= 0:
                raise ValueError("must be positive")
            return value
        if kind is list:
            return sec[key].replace(",", " ").split()
        return sec[key].strip()
    except ValueError as e:
        raise ConfigError("[%s] %s: %s" % (section, key, e))


def load(path):
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    try:
        with open(path, encoding="utf-8") as f:
            cp.read_file(f)
    except (OSError, UnicodeDecodeError, configparser.Error) as e:
        raise ConfigError("cannot read %s: %s" % (path, e))
    cfg = Config()
    cfg.path = os.path.abspath(path)
    main = Node(socket.gethostname().split(".")[0] or "main", role="main", address="127.0.0.1")
    subs = []
    for section in cp.sections():
        sec = cp[section]
        if section in _FIELDS:
            for key in sec:
                if key not in _FIELDS[section]:
                    raise ConfigError("[%s] unknown key: %s" % (section, key))
                setattr(cfg, key, _convert(section, key, _FIELDS[section][key], sec))
        elif section == "main":
            for key in sec:
                if key not in ("name", "label", "group", "address"):
                    raise ConfigError("[main] unknown key: %s" % key)
            main = Node(sec.get("name", main.name).strip(), role="main",
                        address=sec.get("address", "").strip() or "127.0.0.1",
                        label=sec.get("label", "").strip(), group=sec.get("group", "").strip())
        elif section.startswith("node:"):
            for key in sec:
                if key not in _NODE_KEYS:
                    raise ConfigError("[%s] unknown key: %s" % (section, key))
            kw = {k: sec[k].strip() for k in sec}
            if "ssh_port" in kw:
                kw["ssh_port"] = _convert(section, "ssh_port", int, sec)
            subs.append(Node(section[5:].strip(), **kw))
        else:
            raise ConfigError("unknown section [%s]" % section)
    cfg.nodes = [main] + subs
    _validate(cfg)
    return cfg


def _validate(cfg):
    if not 1 <= cfg.port <= 65535:
        raise ConfigError("[server] port out of range")
    if len(cfg.contact) > MAX_CONTACT:
        raise ConfigError("[server] contact: at most %d characters" % MAX_CONTACT)
    if not all(c.isprintable() for c in cfg.contact):
        raise ConfigError("[server] contact: one line of plain text only (no line breaks or control characters)")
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
