"""
Access tokens for the REST (DICOMweb) backend.

A token provider has two methods:

    get_token()     -> str   return a token to use now
    refresh(stale)  -> bool  the server rejected ``stale``; True if a new token is available

Tokens are kept in memory only: nothing here writes them to disk or logs them.
"""

import os

DEFAULT_ISSUER = "https://keycloak.cfmm.uwo.ca/realms/cfmm"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT = 30


class AuthError(RuntimeError):
    """Raised when no usable token can be obtained."""


_env_token = None
_device_logins = {}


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


def get_provider():
    """The token from CFMM_TOKEN (now or earlier in this process)."""
    if os.environ.get("CFMM_TOKEN") or _env_token:
        return EnvTokenProvider()
    raise AuthError("The REST backend needs a token: set CFMM_TOKEN.")
