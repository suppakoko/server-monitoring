"""Are the people who are signed in still allowed to be? Groups and accounts change while sessions are open.

Every minute, at a reload and before a terminal opens, each name with a live session is looked up again:
groups through NSS (local files, LDAP, SSSD), lock and expiry through the helper. Lost membership takes the
rights away, a locked, expired or deleted account ends the session. Rights never grow here.

An outage looks much like a removal: an LDAP group or user is just "not found". So what can be told for sure
counts at once, everything else only after GRACE seconds without a clear answer."""
import grp
import threading
import time

from . import auth, helper, remote

EVERY = 60
ANSWER = 30                 # a check that takes longer than this counts as no answer
GRACE = 900
NO_ANSWER = object()        # not the same as None = "no such account"


def in_passwd(name):
    """Is it a local account? None if that cannot be told."""
    try:
        with open("/etc/passwd", "rb") as f:
            start = name.encode("utf-8") + b":"
            return any(line.startswith(start) for line in f)
    except (OSError, UnicodeError):
        return None


def group_exists(name):
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False


def account_open(cfg, name):
    """False = locked or expired, True = open, None = no answer."""
    try:
        reply = auth.helper_request(cfg, {"op": "account", "user": name}, timeout=30)
    except auth.HelperError:
        return None
    value = reply.get("open") if reply.get("ok") is True else None
    return value if isinstance(value, bool) else None


class _Person(object):
    def __init__(self, now, local):
        self.local = local
        self.confirmed = now        # last time everything about the account was clear
        self.absent = None          # since when NSS does not find it
        self.asked = now            # last time a check was started


class Rights(object):
    """report(user, text) tells about each change."""

    def __init__(self, sessions, policy, get_cfg, report, clock=time.monotonic):
        self.sessions, self.policy, self.get_cfg, self.report, self.clock = sessions, policy, get_cfg, report, clock
        self.find, self.open, self.local, self.group_exists = helper.account, account_open, in_passwd, group_exists
        self._people = {}
        self._busy = {}             # name -> Event: set when its check is over
        self._lock = threading.Lock()
        self._workers = remote.Workers(8)
        self._wake = threading.Event()
        self._stop = False

    def signed_in(self, name):
        """PAM and the helper have just said yes."""
        person = _Person(self.clock(), self.local(name))
        with self._lock:
            self._people[name] = person

    def _person(self, name):
        with self._lock:
            return self._people.setdefault(name, _Person(self.clock(), None))

    def refresh(self, name, wait=0):
        """Look this name up again, in a thread of its own because NSS can hang. Waits so many seconds at most;
        without an answer until then, the last one counts."""
        person = self._person(name)
        with self._lock:
            done = self._busy.get(name)
            if done is None and not self._stop:
                person.asked = self.clock()
                done = self._busy[name] = threading.Event()
                self._workers.submit(self._check, name, done)
        if done and wait:
            done.wait(wait)

    def _check(self, name, done):
        try:
            try:
                found = self.find(name)
            except Exception:
                found = NO_ANSWER
            self.apply(name, found, self.open(self.get_cfg(), name))
        finally:
            with self._lock:
                self._busy.pop(name, None)
            done.set()

    def apply(self, name, found=NO_ANSWER, is_open=None):
        """found: what helper.account() returns. is_open: see account_open()."""
        person, now = self._person(name), self.clock()
        sessions = self.sessions.of(name)
        before = {g for s in sessions for g in s.groups}
        end, doubt = None, found is NO_ANSWER or is_open is None
        unclear = set()
        if found is None:
            doubt = True
            person.absent = now if person.absent is None else person.absent
            if (person.local and self.local(name) is False) or now - person.absent > GRACE:
                end = "the account does not exist any more"
        elif found is not NO_ANSWER:
            person.absent = None
            # A group that nobody knows any more is more likely an outage than a removal.
            unclear = {g for g in before - set(found["groups"]) if not self.group_exists(g)}
            doubt = doubt or bool(unclear)
        if is_open is False:
            end = "the account is locked or expired"
        if not doubt:
            person.confirmed = now
        late = now - person.confirmed > GRACE
        with self.policy:
            cfg = self.get_cfg()
            for s in sessions:
                if self.sessions.peek(s.sid, s.external) is not s:
                    continue
                why, user = end, None
                if not why:
                    if found is not None and found is not NO_ANSWER:
                        if s.uid is not None and found["uid"] != s.uid:
                            why = "another account has this name now"
                        else:
                            s.groups = found["groups"] + sorted((set(s.groups) & unclear) if not late else ())
                    user = auth.judge(cfg, name, s.uid, s.groups)
                    if not why and user is None:
                        why = "not in allow_groups any more"
                if why:
                    self.sessions.drop(s.sid)
                    self.report(name, "signed out: " + why)
                elif s.admin and (late or not user.admin):
                    s.admin = False
                    self.report(name, "not an administrator any more: " + (
                        "the account could not be checked for %d minutes" % (GRACE // 60) if late and user.admin
                        else "not in admin_groups"))

    def tick(self):
        """Start the checks that are due, and let doubts run out even if an answer never comes."""
        names, now = self.sessions.users(), self.clock()
        with self._lock:
            for name in set(self._people) - names - set(self._busy):
                del self._people[name]
        for name in names:
            person = self._person(name)
            if now - person.asked >= EVERY:
                self.refresh(name)
            if now - person.confirmed > GRACE and now - person.asked > ANSWER:
                self.apply(name)

    def recheck(self):
        """After a reload: everybody, now."""
        for name in self.sessions.users():
            self.refresh(name)

    def run(self):
        while not self._wake.wait(5):
            self.tick()

    def start(self):
        threading.Thread(target=self.run, name="srvmon-rights", daemon=True).start()

    def stop(self):
        with self._lock:
            self._stop = True
        self._wake.set()
        self._workers.close()
