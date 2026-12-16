"""
Access tokens for the REST (DICOMweb) backend.

A token provider has two methods:

    get_token()     -> str   return a token to use now
    refresh(stale)  -> bool  the server rejected ``stale``; True if a new token is available

Access tokens stay in memory. The refresh token (which can get new access tokens) is saved
only in the system keyring, and only by login; nothing here writes tokens to plain files
or logs them.
"""

import base64
import contextlib
import hashlib
import json
import os
import secrets
import sys
import threading
import time

import requests

DEFAULT_ISSUER = "https://keycloak.cfmm.uwo.ca/realms/cfmm"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT = 30
SERVICE = "cfmm2tar"


class AuthError(RuntimeError):
    """Raised when no usable token can be obtained."""


_env_token = None
_logins = {}


class EnvTokenProvider:
    """Token from CFMM_TOKEN, which is then removed so child processes don't inherit it."""

    def __init__(self):
        global _env_token
        value = os.environ.pop("CFMM_TOKEN", "").strip()
        if value[:7].lower() == "bearer ":
            value = value[7:].strip()
        if value:
            _env_token = value  # remembered so later API calls in this process still work
        if not _env_token:
            raise AuthError("No token found. Set the CFMM_TOKEN environment variable.")
        self._token = _env_token

    def get_token(self):
        return self._token

    def refresh(self, stale):
        return False


def _safe_keyring():
    """The keyring module, or None if it is missing or would not store secrets safely."""
    try:
        import keyring
        import keyring.backends.chainer

        backend = keyring.get_keyring()
        chained = isinstance(backend, keyring.backends.chainer.ChainerBackend)
        for b in list(backend.backends) if chained else [backend]:
            module = type(b).__module__
            # fail/null store nothing, and keyrings.alt includes plain text files
            if b.priority < 1 or module.startswith("keyrings.alt"):
                return None
        return keyring
    except Exception:
        return None


class KeyringStore:
    """Saves one login per Keycloak realm in the system keyring."""

    def __init__(self, issuer):
        self._issuer = issuer
        self._keyring = _safe_keyring()

    @property
    def available(self):
        return self._keyring is not None

    def load(self):
        if not self.available:
            return None
        try:
            data = json.loads(self._keyring.get_password(SERVICE, self._issuer) or "null")
        except Exception as e:
            raise AuthError(f"Could not read the keyring ({type(e).__name__}).") from None
        if isinstance(data, dict) and data.get("client_id") and data.get("refresh_token"):
            return data
        return None

    def save(self, client_id, refresh_token):
        if not self.available:
            return False
        text = json.dumps({"client_id": client_id, "refresh_token": refresh_token})
        try:
            self._keyring.set_password(SERVICE, self._issuer, text)
            return self._keyring.get_password(SERVICE, self._issuer) == text
        except Exception:
            return False

    def clear(self):
        try:
            if self.load():
                self._keyring.delete_password(SERVICE, self._issuer)
        except AuthError:
            raise
        except Exception as e:
            raise AuthError(f"Could not delete from the keyring ({type(e).__name__}).") from None

    @contextlib.contextmanager
    def lock(self):
        """One process at a time: Keycloak may reject a refresh token that is used twice."""
        try:
            import fcntl
        except ImportError:  # Windows
            yield
            return
        folder = os.path.expanduser("~/.cfmm2tar")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        with open(os.path.join(folder, "login.lock"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


class LoginProvider:
    """
    Keycloak login (OAuth 2.0 device flow), renewed for as long as it is needed.

    login() prints a link and a code; the user logs in with any browser, so the password
    is never seen by cfmm2tar. Without a safe keyring the login lasts only as long as
    this process. A background thread keeps the login active during long steps.
    """

    KEEPALIVE = 60  # seconds between checks

    def __init__(self, client_id, issuer=DEFAULT_ISSUER, store=None, out=None, interactive=None):
        if not client_id:
            raise AuthError("Login needs a Keycloak client ID.")
        if not issuer.startswith("https://"):
            raise AuthError("The Keycloak issuer must be an https:// address.")
        self._base = issuer.rstrip("/") + "/protocol/openid-connect"
        self._client_id = client_id
        self._store = store or KeyringStore(issuer)
        self._out = out
        self._interactive = interactive
        self._access = None
        self._refresh = None
        self._expires = 0.0
        self._session_expires = None
        self._renewed_at = 0.0
        self._mutex = threading.RLock()
        self._thread = None

    # ---- the provider interface ----

    def get_token(self):
        with self._mutex:
            # Renew early so a token doesn't expire between here and the server
            if not (self._access and time.time() < self._expires - 15) and not self._renew():
                interactive = self._interactive
                if interactive is None:
                    interactive = sys.stdin.isatty() and sys.stderr.isatty()
                if not interactive:
                    raise AuthError("Not logged in, or the login expired. Run: cfmm2tar login")
                self.login()
            self._start_keepalive()
            return self._access

    def refresh(self, stale):
        with self._mutex:
            if self._access == stale:
                self._expires = 0.0
            try:
                return self.get_token() != stale
            except AuthError:
                return False

    # ---- login and logout ----

    def login(self, offline=False):
        """Log in. Returns True if the login was saved in the keyring."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        status, body = self._post(
            "/auth/device",
            {
                "scope": "openid offline_access" if offline else "openid",
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            },
        )
        if status != 200 or "device_code" not in body:
            raise AuthError(f"Login could not start: {body.get('error', f'HTTP {status}')}")
        link = body.get("verification_uri_complete") or body["verification_uri"]
        out = self._out or sys.stderr
        print(f"To log in, open: {link}\nCode: {body['user_code']}", file=out, flush=True)

        interval = float(body.get("interval", 5))
        deadline = time.time() + float(body.get("expires_in", 600))
        while time.time() < deadline:
            time.sleep(interval)
            status, reply = self._post(
                "/token",
                {
                    "grant_type": DEVICE_GRANT,
                    "device_code": body["device_code"],
                    "code_verifier": verifier,
                },
            )
            if status == 200 and "access_token" in reply:
                with self._mutex, self._store.lock():
                    return self._accept(reply)
            error = reply.get("error", f"HTTP {status}")
            if error == "slow_down":
                interval += 5
            elif error != "authorization_pending":
                raise AuthError(f"Login failed: {error}")
        raise AuthError("Login timed out.")

    def logout(self):
        """Forget the login here. Returns True if the server also ended it."""
        with self._mutex, self._store.lock():
            saved = self._store.load()
            token = (saved or {}).get("refresh_token") or self._refresh
            ended = False
            if token:
                with contextlib.suppress(AuthError):
                    ended = self._post("/logout", {"refresh_token": token})[0] in (200, 204)
            self._store.clear()
            self._access = self._refresh = None
            self._expires = 0.0
            return ended

    # ---- internals ----

    def _post(self, path, data):
        try:
            r = requests.post(
                self._base + path,
                data={"client_id": self._client_id, **data},
                timeout=TIMEOUT,
                allow_redirects=False,
            )
            body = r.json() if r.content else {}
        except (requests.RequestException, ValueError) as e:
            raise AuthError(f"Could not reach the login server ({type(e).__name__}).") from None
        return r.status_code, body if isinstance(body, dict) else {}

    def _accept(self, body):
        now = time.time()
        self._access = body["access_token"]
        self._refresh = body.get("refresh_token", self._refresh)
        self._expires = now + float(body.get("expires_in", 60))
        # Keycloak sends 0 for offline tokens, which have no fixed end
        life = float(body.get("refresh_expires_in") or 0)
        self._session_expires = now + life if life else None
        self._renewed_at = now
        return bool(self._refresh) and self._store.save(self._client_id, self._refresh)

    def _renew(self):
        with self._mutex, self._store.lock():
            # Another process may have renewed, so the saved token is the newest
            saved = self._store.load()
            if saved and saved["client_id"] == self._client_id:
                self._refresh = saved["refresh_token"]
            elif saved is None and self._store.available and self._refresh:
                self._refresh = None  # logged out by another process
            if not self._refresh:
                self._access = None
                return False
            status, body = self._post(
                "/token", {"grant_type": "refresh_token", "refresh_token": self._refresh}
            )
            if status == 200 and "access_token" in body:
                self._accept(body)
                return True
            if body.get("error") == "invalid_grant":  # expired or cancelled
                self._access = self._refresh = None
                self._store.clear()
                return False
            # Anything else may be temporary, so keep the login
            raise AuthError(f"Could not renew the login: {body.get('error', f'HTTP {status}')}")

    def _start_keepalive(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._keepalive, daemon=True)
            self._thread.start()

    def _keepalive(self):
        while True:
            time.sleep(self.KEEPALIVE)
            with contextlib.suppress(Exception):
                self._keepalive_once()

    def _keepalive_once(self):
        """Renew once half of the login's idle time has passed."""
        with self._mutex:
            if self._refresh and self._session_expires:
                halfway = (self._renewed_at + self._session_expires) / 2
                if time.time() >= halfway:
                    self._renew()


def _issuer():
    return os.environ.get("CFMM_ISSUER", DEFAULT_ISSUER)


def get_login(client_id=None):
    """LoginProvider for this client ID, or CFMM_CLIENT_ID, or the saved login; else None."""
    issuer = _issuer()
    client_id = client_id or os.environ.get("CFMM_CLIENT_ID")
    if not client_id:
        client_id = (KeyringStore(issuer).load() or {}).get("client_id")
    if not client_id:
        return None
    key = (client_id, issuer)
    if key not in _logins:
        _logins[key] = LoginProvider(*key)
    return _logins[key]


def get_provider():
    """CFMM_TOKEN if set (now or earlier in this process), else a Keycloak login."""
    if os.environ.get("CFMM_TOKEN") or _env_token:
        return EnvTokenProvider()
    login = get_login()
    if login is None:
        raise AuthError(
            "The REST backend needs a login (cfmm2tar login --client-id ID) or CFMM_TOKEN."
        )
    return login


def main(argv):
    """The login, logout and status commands."""
    import argparse

    parser = argparse.ArgumentParser(prog="cfmm2tar")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="Log in and save it in the system keyring")
    login.add_argument("--client-id", help="Keycloak client ID (default: CFMM_CLIENT_ID)")
    login.add_argument(
        "--offline", action="store_true", help="Ask for a longer login, if CFMM allows it"
    )
    commands.add_parser("logout", help="Log out and remove the saved login")
    commands.add_parser("status", help="Check the saved login")
    args = parser.parse_args(argv)

    try:
        if args.command == "login":
            provider = get_login(args.client_id)
            if provider is None:
                raise AuthError("Give --client-id or set CFMM_CLIENT_ID.")
            if not KeyringStore(_issuer()).available:
                raise AuthError(
                    "No safe system keyring was found, so the login can't be saved. "
                    "Set CFMM_CLIENT_ID to log in during each run instead."
                )
            if not provider.login(args.offline):
                raise AuthError("Logged in, but the keyring did not save it.")
            print("Logged in. Saved in the system keyring.")
            return 0

        provider = get_login()
        if provider is None:
            print("Not logged in.")
            return 0 if args.command == "logout" else 1
        if args.command == "logout":
            ended = provider.logout()
            print("Logged out." if ended else "Removed here; the server did not confirm.")
            return 0
        if not provider._renew():
            print("Not logged in, or the login expired.")
            return 1
        print("Logged in.")
        return 0
    except AuthError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
