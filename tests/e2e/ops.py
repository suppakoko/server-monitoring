"""Assertions for the 1.2 operations; runs as root in the main-node container. Usage: ops.py PHASE [VALUE...]"""
import http.client
import json
import os
import ssl
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
PHASE, ARGS = sys.argv[1], sys.argv[2:]
sys.argv = ["api.py", "none"]
import api  # noqa: E402
from api import MAIN, PW, Client, check, signed_in  # noqa: E402

CTL = "/usr/local/bin/srvmonctl"
NAME = "monitor.example.org"


def ctl(*args):
    r = subprocess.run([CTL] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, env={"PATH": "/usr/sbin:/usr/bin", "LANG": "C"})
    return r.returncode, r.stdout.decode("utf-8", "replace")


class Outside(Client):
    """A visitor who comes through nginx."""

    def __init__(self, address, host=NAME, port=443, extra=None, origin=True):
        Client.__init__(self)
        self.address, self.host, self.port, self.extra, self.origin = address, host, port, extra or {}, origin

    def call(self, method, path, body=None, csrf=True):
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        conn = http.client.HTTPSConnection(self.address, self.port, timeout=70, context=ctx)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", self.host)
        if self.cookie:
            conn.putheader("Cookie", self.cookie)
        data = json.dumps(body).encode() if body is not None else b""
        if method == "POST":
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(data)))
            if self.origin:
                conn.putheader("Origin", "https://" + self.host)
            if csrf and self.csrf:
                conn.putheader("X-CSRF-Token", self.csrf)
        for name, value in self.extra.items():
            conn.putheader(name, value)
        conn.endheaders(data)
        r = conn.getresponse()
        raw = r.read()
        self.headers = {k.lower(): v for k, v in r.getheaders()}
        conn.close()
        try:
            return r.status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return r.status, raw

    def login_with(self, user, otp=None, password=None):
        body = {"username": user, "password": password or PW[user]}
        if otp is not None:
            body["otp"] = otp
        status, data = self.call("POST", "/api/login", body)
        if status == 200:
            self.cookie, self.csrf = self.headers["set-cookie"].split(";")[0], data["csrf"]
        return status, data


def fresh_code(used=[None]):
    """A code not used before: each works once."""
    sys.path.insert(0, "/opt/srvmon")
    from srvmon import totp
    with open("/etc/srvmon/totp/alice") as f:
        secret = f.read().strip()
    marker = "/tmp/e2e-last-step"
    last = int(open(marker).read()) if os.path.exists(marker) else 0
    while int(time.time()) // 30 <= last:
        time.sleep(1)
    step = int(time.time()) // 30
    with open(marker, "w") as f:
        f.write(str(step))
    return totp.code_at(secret, step)


def wait_for(what, seconds=90):
    end = time.time() + seconds
    while True:
        value = what()
        if value or time.time() > end:
            return value
        time.sleep(1)


def phase_checks():
    c = signed_in()
    for args in (("web", "http", "http://n03.e2e:8080/ok", "--label", "Home page", "--interval", "10"),
                 ("ssh", "tcp", "n02.e2e:22", "--interval", "10"), ("alive", "ping", "n02.e2e", "--interval", "10"),
                 ("broken", "http", "http://n03.e2e:8080/broken", "--interval", "10", "--yes")):
        rc, text = ctl("add-check", *args)
        check("add-check %s" % args[0], rc == 0 and ("It works" in text) == (args[0] != "broken"), text)
        if "Services restarted" in text:
            c = signed_in()             # a new permission needs a restart; everything else must not
        else:
            check("the session survives the reload", c.call("GET", "/api/me")[0] == 200)
    rc, text = ctl("add-check", "bad", "tcp", "n02.e2e", "--yes")
    check("a wrong address is refused", rc == 1 and "host:port" in text, text)
    rc, text = ctl("add-check", "nothing", "tcp", "n02.e2e:81")
    check("a failing check is not added without asking", rc == 1 and "Nothing was changed" in text, text)

    def states():
        found = {x["name"]: x for x in c.call("GET", "/api/checks")[1]["checks"]}
        return found if all(x["state"] != "unknown" for x in found.values()) else None
    found = wait_for(states) or {x["name"]: x for x in c.call("GET", "/api/checks")[1]["checks"]}
    check("states on the page", {k: v["state"] for k, v in found.items()}
          == {"web": "up", "ssh": "up", "alive": "up", "broken": "down"}, found)
    rc, text = ctl("remove-check", "broken")
    check("remove-check", rc == 0 and wait_for(lambda: len(c.call("GET", "/api/checks")[1]["checks"]) == 3, 10), text)
    pid = subprocess.check_output(["systemctl", "show", "-p", "MainPID", "srvmon"])
    with open("/etc/srvmon/srvmon.conf") as f:
        good = f.read()
    with open("/etc/srvmon/srvmon.conf", "a") as f:
        f.write("\nnonsense\n")
    subprocess.call(["systemctl", "reload", "srvmon"])
    time.sleep(2)
    check("a broken conf is not taken over; the service goes on", c.call("GET", "/api/me")[0] == 200
          and pid == subprocess.check_output(["systemctl", "show", "-p", "MainPID", "srvmon"]))
    rc, text = ctl("doctor")
    check("doctor names the broken conf", rc == 1 and "PROBLEM" in text and "nonsense" not in text, text)
    with open("/etc/srvmon/srvmon.conf", "w") as f:
        f.write(good)
    ctl("reload")


def phase_smart():
    c = signed_in()
    for name in (MAIN, "n02"):
        n = c.wait(name, lambda n: n.get("disks"), 90)
        disks = n.get("disks") or [{}]
        check("%s: disk health on the page" % name, disks[0].get("model") == "E2E DISK" and disks[0].get("health") == "ok"
              and disks[0].get("temp") == 31, n.get("disks"))


def events_of(c, key, state="open"):
    return [e for e in c.call("GET", "/api/events?state=%s&days=1" % state)[1]["events"] if e["key"] == key]


def smart_now(mode, disk=True):
    with open("/etc/e2e-smart", "w") as f:
        f.write(mode)
    with open("/etc/e2e-disks", "w") as f:
        f.write("sdy disk\n" + "sdz disk\n" * disk)
    subprocess.check_call(["systemctl", "start", "srvmon-smart.service"])


def phase_lostdisk():
    """A dying disk that disappears has not recovered."""
    c = signed_in()
    smart_now("FAILED!")
    found = wait_for(lambda: events_of(c, "smart:sdz"), 120)
    if not check("failing disk: an event is open", found and found[0]["level"] == "crit", found):
        return
    smart_now("FAILED!", disk=False)
    gone = wait_for(lambda: not any(d["name"] == "sdz" for d in c.node(MAIN).get("disks") or []), 90)
    check("the disk is gone from the data", gone, c.node(MAIN).get("disks"))
    time.sleep(15)                  # more than the three good rounds that end other events
    still = events_of(c, "smart:sdz")
    check("the event stays open: a vanished disk is not a healthy one", still and still[0]["ended"] is None
          and still[0].get("outcome") is None, still)
    if not still:
        return
    status, data = c.call("POST", "/api/events/%d/close" % still[0]["id"], {"note": "disk replaced"})
    check("the administrator closes it", status == 200 and not events_of(c, "smart:sdz"), (status, data))
    past = events_of(c, "smart:sdz", "all")
    check("and it is never called solved", past and past[0].get("outcome") == "lost", past)
    smart_now("PASSED")


def phase_evil():
    """Backups that somebody else has prepared, with correct checksums."""
    import hashlib
    import io
    import tarfile
    with tarfile.open("/root/b.tar.gz") as tar:
        parts = {m.name: tar.extractfile(m).read() for m in tar}

    def build(path, conf=None, ssh=None):
        mine = dict(parts)
        if conf:
            mine["srvmon.conf"] = conf(parts["srvmon.conf"])
        if ssh:
            out = io.BytesIO(parts["data.tar"])
            with tarfile.open(fileobj=out, mode="a") as tar:
                info = tarfile.TarInfo(ssh[0])
                info.size = len(ssh[1])
                tar.addfile(info, io.BytesIO(ssh[1]))
            mine["data.tar"] = out.getvalue()
        about = json.loads(mine.pop("manifest.json").decode())
        about["sha256"] = {n: hashlib.sha256(c).hexdigest() for n, c in mine.items()}
        mine["manifest.json"] = json.dumps(about).encode()
        with tarfile.open(path, "w:gz") as tar:
            for name, content in mine.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))

    build("/root/e1.tar.gz", conf=lambda c: c.replace(b"\n[auth]\n", b"\n[auth]\npam_service = su\n", 1))
    build("/root/e2.tar.gz", ssh=(".ssh/config", b"Host *\n  ProxyCommand touch /var/lib/srvmon/pwned\n"))
    build("/root/e3.tar.gz", conf=lambda c: c.replace(b"admin_groups = wheel sudo", b"admin_groups = users")
          .replace(b"allow_main_power = no", b"allow_main_power = yes").replace(b"allow_root = no", b"allow_root = yes"))
    for path, what in (("/root/e1.tar.gz", "other login rules"), ("/root/e2.tar.gz", "ssh settings with a program")):
        rc, text = ctl("restore", path, "--yes")
        check("restore refuses a backup with %s" % what, rc == 1 and "not used" in text, text)
    rc, text = ctl("restore", "/root/e3.tar.gz")
    check("restore shows changed rights before asking", rc == 1 and "CHANGE" in text and "admin_groups" in text
          and "allow_root" in text and "allow_main_power" in text and "that you made yourself" in text, text)
    with open("/etc/srvmon/srvmon.conf", "rb") as f:
        check("and nothing was changed by any of them", f.read() == parts["srvmon.conf"])


def phase_outside(proxy, me, main):
    visitor = Outside(proxy)
    status, page = visitor.call("GET", "/")
    check("outside: the page opens through nginx, with HSTS", status == 200 and
          "strict-transport-security" in visitor.headers, (status, visitor.headers))
    status, data = visitor.login_with("alice")
    check("outside: password alone is not enough", status == 401 and data["error"] == "otp_required", (status, data))
    status, data = visitor.login_with("alice", "000000")
    check("outside: wrong code refused", status == 401, (status, data))
    status, data = visitor.login_with("alice", fresh_code(), "wrong")
    check("outside: right code with a wrong password refused", (status, data["error"]) == (401, "bad_credentials"), data)
    status, data = visitor.login_with("bob")
    check("outside: no code set up", status == 401 and data["error"] == "otp_not_set_up", (status, data))
    code = fresh_code()
    status, data = visitor.login_with("alice", code)
    if not check("outside: login with password and code", status == 200, (status, data)):
        return
    again = Outside(proxy).login_with("alice", code)
    check("outside: the same code does not work twice", again[0] == 401, again)
    me_data = visitor.call("GET", "/api/me")[1]
    check("outside: marked as external and read only", me_data.get("external") is True and me_data.get("read_only") is True, me_data)
    check("outside: nodes can be seen", visitor.call("GET", "/api/nodes")[0] == 200)
    for what, path, body in (("power", "/api/power", {"action": "shutdown", "nodes": ["n02"], "password": PW["alice"]}),
                             ("kill", "/api/nodes/n02/kill", {"pid": 99999, "start": 1, "signal": "TERM"}),
                             ("maintenance", "/api/maintenance", {"targets": ["n02"], "minutes": 5, "reason": ""}),
                             ("notify test", "/api/notify/test", {})):
        status, data = visitor.call("POST", path, body)
        check("outside: %s is refused, even for the admin" % what, status == 403 and data["error"] == "read_only", (status, data))
    check("outside: /metrics does not exist", visitor.call("GET", "/metrics")[0] == 404)

    inside = Client()
    check("inside: login as before, without a code", inside.login("alice")[0] == 200)
    data = inside.call("GET", "/api/me")[1]
    check("inside: not external, not read only", data["external"] is False and data["read_only"] is False, data)
    stolen = Outside(main, MAIN, 8443)
    stolen.cookie = visitor.cookie
    check("a session from outside is worth nothing inside", stolen.call("GET", "/api/me")[0] == 401)
    stolen = Outside(proxy)
    stolen.cookie = inside.cookie
    check("a session from inside is worth nothing outside", stolen.call("GET", "/api/me")[0] == 401)

    liar = Outside(proxy, extra={"X-Forwarded-For": "198.51.100.7", "X-Real-IP": "198.51.100.8",
                                 "CF-Connecting-IP": "198.51.100.9", "Forwarded": "for=198.51.100.10"})
    liar.login_with("alice", None, "wrong-liar")
    inside = signed_in()        # the cookie shown on the wrong side has ended the session
    text = json.dumps(inside.call("GET", "/api/audit")[1])
    check("outside: a made-up address is thrown away", "198.51.100." not in text and me in text, text)
    direct = Outside(main, MAIN, 8443, {"X-Forwarded-For": "198.51.100.7"})
    status, data = direct.login_with("alice")
    check("inside: proxy headers are ignored", status == 200 and direct.call("GET", "/api/me")[1]["external"] is False
          and "198.51.100." not in json.dumps(direct.call("GET", "/api/audit")[1]), (status, data))
    status, data = Outside(main, NAME, 8443).login_with("alice")
    check("inside: the public name is not accepted directly", status == 403, (status, data))
    codes = [Outside(proxy).login_with("bob", None, "x%d" % i)[0] for i in range(16)]
    check("outside: nginx slows down many tries", 429 in codes, codes)


def phase_usage(user):
    """Prints the hours of one account in the report, as the page shows them."""
    found = [u for u in signed_in().call("GET", "/api/report?range=7d")[1]["users"] if u["user"] == user]
    print("%.2f core hours" % (found[0]["core_hours"] if found else 0))


def phase_conf(section, *lines):
    """Writes lines under [section]."""
    with open("/etc/srvmon/srvmon.conf") as f:
        text = f.read()
    header = "\n[%s]\n" % section
    if header not in text:
        text += header
    with open("/etc/srvmon/srvmon.conf", "w") as f:
        f.write(text.replace(header, header + "\n".join(lines) + "\n", 1))


def phase_none():
    pass


if __name__ == "__main__":
    globals()["phase_" + PHASE](*ARGS)
    sys.exit(3 if api.failed else 0)
