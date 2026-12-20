"""API assertions; runs inside the main-node container. Usage: api.py PHASE. Standard library only."""
import http.client
import json
import socket
import ssl
import sys
import time

try:
    with open("/etc/srvmon/srvmon.conf") as _conf:
        PORT = int([l.split("=")[1] for l in _conf if l.startswith("port")][0])
except (OSError, IndexError):
    PORT = 8443
PW = {"alice": "Alice-pw 1", "bob": "Bob-pw 1", "carol": "Carol-pw 1", "dave": "Dave-pw 1", "erin": "Erin-pw 1",
      "root": "Root-pw 1"}
MAIN = socket.gethostname().split(".")[0]
failed = 0


def check(what, good, detail=""):
    global failed
    if good:
        print("ok - %s" % what)
    else:
        failed += 1
        print("FAIL - %s: %s" % (what, str(detail)[:600]))
    sys.stdout.flush()
    return good


class Client(object):
    def __init__(self):
        self.cookie = self.csrf = None
        self.headers = {}

    def call(self, method, path, body=None, csrf=True):
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", PORT, timeout=70, context=ctx)
        headers = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if method == "POST":
            headers["Content-Type"] = "application/json"
            if csrf and self.csrf:
                headers["X-CSRF-Token"] = self.csrf
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = conn.getresponse()
        raw = r.read()
        self.headers = {k.lower(): v for k, v in r.getheaders()}
        conn.close()
        try:
            return r.status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return r.status, raw

    def login(self, user, password=None):
        status, data = self.call("POST", "/api/login", {"username": user, "password": password or PW[user]})
        if status == 200:
            self.cookie = self.headers["set-cookie"].split(";")[0]
            self.csrf = data["csrf"]
        return status, data

    def power(self, action, nodes, password=None, **extra):
        return self.call("POST", "/api/power", dict({"action": action, "nodes": nodes, "password": password}, **extra))

    def node(self, name):
        return [n for n in self.call("GET", "/api/nodes")[1]["nodes"] if n["name"] == name][0]

    def wait(self, name, test, seconds=60):
        end = time.time() + seconds
        while True:
            n = self.node(name)
            if test(n) or time.time() > end:
                return n
            time.sleep(1)


def signed_in(user="alice"):
    c = Client()
    status, data = c.login(user)
    if status != 200:
        check("login of %s" % user, False, (status, data))
        sys.exit(1)
    return c


def result_of(reply):
    return reply[1]["results"][0] if reply[0] == 200 and reply[1].get("results") else {"ok": None, "message": reply}


def phase_login():
    c = Client()
    status, page = c.call("GET", "/")
    check("the page is served without a login", status == 200 and b"<html" in page.lower(), status)
    check("API without a login: 401", c.call("GET", "/api/nodes")[0] == 401)
    status, data = c.login("alice")
    check("admin login", status == 200 and data.get("admin") is True, (status, data))
    cookie = c.headers.get("set-cookie", "")
    check("cookie is HttpOnly, Secure, SameSite=Strict",
          all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=Strict")), cookie.split(";")[1:])
    check("/api/me", c.call("GET", "/api/me")[1].get("user") == "alice")
    check("POST without the CSRF token: 403", c.call("POST", "/api/logout", {}, csrf=False)[0] == 403)
    check("audit log for the admin", c.call("GET", "/api/audit")[0] == 200)
    status, data = c.call("POST", "/api/logout", {})
    check("logout ends the session", status == 200 and c.call("GET", "/api/me")[0] == 401, (status, data))

    status, data = Client().login("bob")
    check("normal user login, not admin", status == 200 and data.get("admin") is False, (status, data))
    answers = []
    for who, password, what in (("alice", "wrong", "wrong password"), ("nobodyhere", "x", "unknown user"),
                                ("carol", None, "locked account"), ("dave", None, "expired account"),
                                ("erin", None, "account with a nologin shell"), ("root", None, "root")):
        reply = Client().login(who, password)
        answers.append(reply)
        check("refused with 401: %s" % what, reply[0] == 401, reply)
    check("all refusals look the same", all(a == answers[0] for a in answers), answers)


def phase_nodes():
    c = signed_in()
    names = [n["name"] for n in c.call("GET", "/api/nodes")[1]["nodes"]]
    check("node list, main first", names == [MAIN, "n01", "n02"], names)
    for name in names:
        # cpu.pct needs two samples.
        n = c.wait(name, lambda n: n["state"] == "up" and n["cpu"]["pct"] is not None)
        check("%s is up with CPU, memory and load" % name,
              n["state"] == "up" and n["cpu"]["pct"] is not None and n["mem"]["total"] and n["load"], n)
        check("%s: system details" % name, n["system"]["os"] and n["system"]["kernel"] and n["system"]["ncpu"], n["system"])
        check("%s: file systems" % name, n["fs"] and all(f["total"] > 0 for f in n["fs"]), n["fs"])
    n = c.node(MAIN)
    check("/home is visible to the sandboxed service", "/home" in [f["mount"] for f in n["fs"]], n["fs"])
    users = {p["user"] for p in c.call("GET", "/api/nodes/%s/processes" % MAIN)[1]["processes"]}
    check("main node: processes of root and of other users are visible", {"root", "bob"} <= users, users)
    caps = {k: c.node("n01")["power"][k] for k in ("on", "shutdown", "off")}
    check("n01 (WOL, no BMC) offers on and shutdown, not off", caps == {"on": True, "shutdown": True, "off": False}, caps)
    caps = {k: c.node("n02")["power"][k] for k in ("on", "shutdown", "off", "reset")}
    check("n02 (BMC) offers everything", all(caps.values()), caps)
    time.sleep(3)
    status, data = c.call("GET", "/api/history?node=n01&range=1h")
    check("history has points", status == 200 and data["points"], (status, data))
    for path in ("/api/report?range=1h", "/api/jobs"):
        status, data = c.call("GET", path)
        check("GET %s" % path, status == 200 and isinstance(data, dict), (status, data))


def phase_kill():
    c = signed_in()
    bob = signed_in("bob")
    check("audit log is closed to a normal user", bob.call("GET", "/api/audit")[0] == 403)
    for name in ("n01", MAIN):
        target = None
        for _ in range(20):
            found = [p for p in c.call("GET", "/api/nodes/%s/processes" % name)[1]["processes"] if p["comm"] == "e2e-victim"]
            if found:
                target = found[0]
                break
            time.sleep(1)
        if not check("%s: test process is listed, owner bob" % name, target and target["user"] == "bob", target):
            continue
        url = "/api/nodes/%s/kill" % name
        body = {"pid": target["pid"], "start": target["start"], "signal": "TERM"}
        check("%s: normal user cannot stop a process (403)" % name, bob.call("POST", url, body)[0] == 403)
        reply = c.call("POST", url, dict(body, start=target["start"] + 1))
        check("%s: wrong start time, nothing is killed" % name, reply[1].get("ok") is False, reply)
        reply = c.call("POST", url, body)
        check("%s: admin stops the process" % name, reply[1].get("ok") is True, reply)


def phase_power():
    c = signed_in()
    bob = signed_in("bob")
    reply = bob.power("shutdown", ["n01"], PW["bob"])
    check("non-admin power: 403", reply[0] == 403 and reply[1]["error"] == "forbidden", reply)
    reply = c.power("shutdown", ["n01"], "wrong")
    check("admin with a wrong password: 401", reply[0] == 401 and reply[1]["error"] == "bad_password", reply)
    reply = c.power("shutdown", [MAIN], PW["alice"])
    check("main node without its name typed: 400", reply[0] == 400 and reply[1]["error"] == "confirm_required", reply)
    for action in ("shutdown", "reboot", "off", "on"):
        r = result_of(c.power(action, [MAIN], PW["alice"], confirm=MAIN))
        check("main node %s is refused" % action, r["ok"] is False, r)
    r = result_of(c.power("shutdown", ["n01"], PW["alice"]))
    check("n01 shutdown accepted", r["ok"] is True, r)
    r = result_of(c.power("reboot", ["n02"], PW["alice"]))
    check("n02 reboot accepted", r["ok"] is True, r)
    r = result_of(c.power("off", ["n01"], PW["alice"]))
    check("n01 hard off without a BMC is refused", r["ok"] is False, r)
    r = result_of(c.power("on", ["n01"], PW["alice"]))
    check("n01 Wake-on-LAN says sent, not powered on", r["ok"] is True and "sent" in r["message"], r)
    for action, state in (("off", "off"), ("on", "on"), ("reset", "on")):
        r = result_of(c.power(action, ["n02"], PW["alice"]))
        check("n02 %s through IPMI" % action, r["ok"] is True, r)
        r = result_of(c.power("status", ["n02"]))
        check("n02 IPMI status is then %s" % state, r["ok"] is True and "is %s" % state in r["message"], r)
    text = json.dumps(c.call("GET", "/api/audit")[1])
    check("audit log has the power actions and no password", '"shutdown"' in text and "n01" in text
          and not any(p in text for p in list(PW.values()) + ["bmc-secret"]), text)


def phase_down():
    c = signed_in()
    n = c.wait("n01", lambda n: n["state"] == "down", 90)
    check("stopped n01 becomes down with a reason", n["state"] == "down" and n["error"], n)
    check("values of a down node are unknown, not frozen", n["cpu"]["pct"] is None and n["mem"]["used"] is None, n)
    check("the others stay up", c.node("n02")["state"] == "up" and c.node(MAIN)["state"] == "up")
    r = result_of(c.power("shutdown", ["n01"], PW["alice"]))
    check("shutdown of an unreachable node is reported as failed", r["ok"] is False, r)


def phase_up():
    n = signed_in().wait("n01", lambda n: n["state"] == "up", 90)
    check("restarted n01 is up again", n["state"] == "up", n)


def phase_monitor_only():
    c = signed_in()
    n = c.wait("n01", lambda n: n["state"] == "up", 60)
    check("monitor-only node is still monitored", n["state"] == "up", n)
    r = result_of(c.power("shutdown", ["n01"], PW["alice"]))
    check("monitor-only node refuses shutdown", r["ok"] is False, r)


def phase_removed():
    names = [n["name"] for n in signed_in().call("GET", "/api/nodes")[1]["nodes"]]
    check("removed node is gone from the page", names == [MAIN, "n02"], names)


def phase_main_power():
    r = result_of(signed_in().power("shutdown", [MAIN], PW["alice"], confirm=MAIN))
    check("main node shutdown accepted when the conf allows it", r["ok"] is True, r)


def phase_main_power_off():
    r = result_of(signed_in().power("shutdown", [MAIN], PW["alice"], confirm=MAIN))
    check("and refused after main-power off", r["ok"] is not True, r)


def phase_guided():
    c = signed_in()
    for name in ("n01", "n03"):
        n = c.wait(name, lambda n: n["state"] == "up", 60)
        check("%s, added step by step, is up" % name, n["state"] == "up", n)


def phase_lockout():
    codes = [Client().login("bob", "wrong")[0] for _ in range(6)]
    check("6th wrong password in a row: 429", codes == [401] * 5 + [429], codes)
    check("then even the right password is refused", Client().login("bob")[0] == 429)


if __name__ == "__main__":
    globals()["phase_" + sys.argv[1]]()
    sys.exit(3 if failed else 0)     # 1 is a crash
