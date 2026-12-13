"""Dashboard login: account store, first-run setup code, lockout.

Enabled with `"web_login": true` in the config. The account (username and
password hash) and the cookie-signing key live in <config_dir>/web-auth.json,
mode 600 — never in config.json, and never readable through the dashboard.

First run: when login is enabled and no account exists, a one-time setup code
is printed to the service log. The /setup page needs that code, so only
someone with console access can create the account.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

MIN_PASSWORD_LEN = 8
MAX_FIELD_LEN = 256


def auth_path(config_dir):
    return os.path.join(config_dir, "web-auth.json")


class AuthStore:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._data = {}
        self.setup_code = None
        self.load()

    def load(self):
        with self._lock:
            try:
                with open(self.path) as f:
                    self._data = json.load(f)
            except FileNotFoundError:
                self._data = {}
            if not self._data.get("secret_key"):
                self._data["secret_key"] = secrets.token_hex(32)
                self._save()

    def _save(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self._data, f, indent=2)
        # Keep the file owned by whoever owns the existing file (or, for a new
        # file, the config dir), so running the reset command as root doesn't
        # leave a file the service user can't read.
        try:
            ref = self.path if os.path.exists(self.path) else (os.path.dirname(self.path) or ".")
            st = os.stat(ref)
            if (st.st_uid, st.st_gid) != (os.geteuid(), os.getegid()):
                os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, self.path)

    @property
    def secret_key(self):
        return self._data["secret_key"]

    @property
    def username(self):
        return self._data.get("username") or None

    def has_user(self):
        return bool(self._data.get("username") and self._data.get("password_hash"))

    def session_tag(self):
        """Changes whenever the password changes, so old sessions stop working."""
        return hashlib.sha256((self._data.get("password_hash") or "").encode()).hexdigest()[:24]

    def verify(self, username, password):
        if not self.has_user():
            return False
        user_ok = hmac.compare_digest((username or "").encode(), self._data["username"].encode())
        # Always run the hash check so timing doesn't reveal a wrong username.
        pw_ok = check_password_hash(self._data["password_hash"], password or "")
        return user_ok and pw_ok

    def set_user(self, username, password):
        with self._lock:
            self._data["username"] = username
            self._data["password_hash"] = generate_password_hash(password)
            self._save()
        self.setup_code = None

    def clear_user(self):
        """Remove the account and rotate the signing key (ends every session)."""
        with self._lock:
            self._data.pop("username", None)
            self._data.pop("password_hash", None)
            self._data["secret_key"] = secrets.token_hex(32)
            self._save()

    def new_setup_code(self):
        raw = secrets.token_hex(4).upper()
        self.setup_code = f"{raw[:4]}-{raw[4:]}"
        return self.setup_code

    def check_setup_code(self, code):
        if not self.setup_code:
            return False
        given = (code or "").strip().upper().replace(" ", "")
        return hmac.compare_digest(given.encode(), self.setup_code.encode())


def validate_new_credentials(username, password, confirm):
    """Return an error message, or None if acceptable."""
    if not username or not username.strip():
        return "Choose a username."
    if len(username) > MAX_FIELD_LEN or len(password or "") > MAX_FIELD_LEN:
        return "Username or password is too long."
    if len(password or "") < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters."
    if password != confirm:
        return "The two passwords don't match."
    return None


class Lockout:
    """Per-client failure counter: 5 misses lock for 60 s, doubling to 15 min."""

    THRESHOLD = 5
    BASE_LOCK_S = 60
    MAX_LOCK_S = 900
    FORGET_S = 3600

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._clients = {}   # key -> [failures, locked_until, last_failure]

    def locked_for(self, key):
        """Seconds the client must still wait (0 if not locked)."""
        with self._lock:
            e = self._clients.get(key)
            if not e:
                return 0
            return max(0, int(e[1] - self._clock() + 0.999))

    def failure(self, key):
        now = self._clock()
        with self._lock:
            for k in [k for k, e in self._clients.items() if now - e[2] > self.FORGET_S]:
                del self._clients[k]
            e = self._clients.setdefault(key, [0, 0.0, now])
            e[0] += 1
            e[2] = now
            if e[0] >= self.THRESHOLD:
                steps = e[0] - self.THRESHOLD
                e[1] = now + min(self.MAX_LOCK_S, self.BASE_LOCK_S * (2 ** steps))

    def success(self, key):
        with self._lock:
            self._clients.pop(key, None)
