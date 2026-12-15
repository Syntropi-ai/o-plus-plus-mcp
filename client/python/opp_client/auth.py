"""Sign-in for the O++ client.

Three providers share one small contract, ``token(force_refresh=False) -> str | None``:

* ``StaticTokenAuth``: a bearer token you already hold (tests, CI, short scripts).
* ``DeviceCodeAuth``: OAuth device-code sign-in as a person. ``login()`` prints the
  verification URL and code, polls until the person approves, and keeps the refresh
  token in a 0600 file under the user's config directory.
* ``AgentCredentialAuth``: the agent's own identity through WorkOS Agent Registration:
  ``register()`` an anonymous identity, optionally have a person claim it
  (``start_claim()`` / ``complete_claim()``), then exchange its assertion for
  short-lived access tokens on demand. Access tokens are never written to disk.

The authorization server is discovered from the MCP resource's protected-resource
metadata, so the same code works against QA and Production without configuration.
Credential files are per resource host, so QA and Production never share a token.
Nothing here prints or logs a secret.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

from . import _http
from .errors import OppAuthError, OppError, OppTransportError



DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
DEFAULT_SCOPE = "openid profile email offline_access"
ACCESS_TOKEN_MARGIN = 60.0  # refresh this many seconds before expiry
ASSERTION_MARGIN = 120.0


# ---------------------------------------------------------------- discovery

_discovery_cache: Dict[str, Dict[str, Any]] = {}
_discovery_lock = threading.Lock()


def protected_resource_metadata_url(resource: str) -> str:
    parts = urllib.parse.urlsplit(resource)
    return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}"


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def require_https(url: str, label: str) -> str:
    """Refuse a plain-http URL, except for a local development server."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS):
        return url
    raise OppAuthError("insecure_url", f"{label} must use https (http is allowed only for localhost): {url}")


_ENDPOINT_FIELDS = ("token_endpoint", "registration_endpoint", "device_authorization_endpoint", "revocation_endpoint")
_AGENT_ENDPOINT_FIELDS = ("identity_endpoint", "claim_endpoint", "revocation_endpoint")


def discover(resource: str) -> Dict[str, Any]:
    """The authorization-server metadata for an MCP resource URL (cached per process).

    The resource, the issuer and every endpoint used must be https (http only for localhost),
    so no credential is ever sent in clear text.
    """
    require_https(resource, "The O++ server URL")
    with _discovery_lock:
        if resource in _discovery_cache:
            return _discovery_cache[resource]
    prm = _http.get_json(protected_resource_metadata_url(resource))
    servers = prm.get("authorization_servers") if isinstance(prm, dict) else None
    if not servers or not isinstance(servers[0], str):
        raise OppAuthError("discovery_failed", f"{resource} does not name an authorization server.")
    issuer = require_https(servers[0].rstrip("/"), "The authorization server")
    meta = _http.get_json(f"{issuer}/.well-known/oauth-authorization-server")
    if not isinstance(meta, dict) or meta.get("issuer", "").rstrip("/") != issuer:
        raise OppAuthError("discovery_failed", "Authorization-server metadata does not match its issuer.")
    agent_meta = meta.get("agent_auth")
    agent: Mapping[str, Any] = agent_meta if isinstance(agent_meta, Mapping) else {}
    for label, url in [(f, meta.get(f)) for f in _ENDPOINT_FIELDS] + [(f, agent.get(f)) for f in _AGENT_ENDPOINT_FIELDS]:
        if url is not None:
            require_https(str(url), f"The {label.replace('_', ' ')}")
    with _discovery_lock:
        _discovery_cache[resource] = meta
    return meta


# Provider codes whose own message doesn't tell the person what to do: the message opp shows instead.
_AUTH_MESSAGES = {
    "auth_method_disabled": "The O++ server's sign-in provider has this sign-in method turned off for this "
                            "environment; ask its admin.",
}


def _auth_response(resp: _http.HttpResponse, label: str) -> Dict[str, Any]:
    """Decode an OAuth or WorkOS agent-auth response, mapping its error body to an exception."""
    try:
        data = resp.json()
    except OppTransportError:
        data = None
    if 200 <= resp.status < 300 and isinstance(data, dict):
        return data
    body = data if isinstance(data, dict) else {}
    code = body.get("error") or body.get("code")
    message = (_AUTH_MESSAGES.get(str(code)) or body.get("error_description") or body.get("message")
               or f"{label} returned HTTP {resp.status}.")
    if resp.status == 429 or resp.status >= 500 or code == "rate_limit_exceeded":
        retry_after = body.get("retry_after") or resp.header("retry-after")
        try:
            retry_after = float(retry_after) if retry_after is not None else None
        except (TypeError, ValueError, OverflowError):  # one it can't read is ignored
            retry_after = None
        raise OppTransportError(str(code or "server_error"), f"{label}: {message}", status=resp.status,
                                retryable=True, retry_after=retry_after)
    raise OppAuthError(str(code or f"http_{resp.status}"), f"{label}: {message}")


# ---------------------------------------------------------------- credential files

def default_config_dir() -> Path:
    """``$OPP_CONFIG_DIR``, else the platform's per-user config directory plus ``opp``."""
    if os.environ.get("OPP_CONFIG_DIR"):
        return Path(os.environ["OPP_CONFIG_DIR"])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "opp"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opp"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# A record whose save failed after the server had rotated a token, per credential file:
# (what the file still holds, the record). This process keeps using it and retries the save.
_UNSAVED: Dict[Path, Tuple[Optional[Dict[str, Any]], Dict[str, Any]]] = {}


class CredentialStore:
    """One JSON secret file, written atomically with mode 0600 in a 0700 directory.

    ``locked()`` holds a kernel lock (``flock``) on ``.<name>.json.lock`` around every change
    (refresh, sign-in, sign-out), so concurrent Python processes rotate a token one at a time.
    The OS releases it when a process exits or dies; a paused holder only makes the others
    wait. Reads of a still-valid token take no lock. The TypeScript client keeps its own file
    (``<name>.node.json``) and never touches this one. Windows is not supported yet.

    A refresh token the server refused is recorded as its SHA-256 in ``.<name>.json.refused``,
    never as a second copy. While that matches the saved token the sign-in counts as signed out;
    a new sign-in replaces the token, so the marker no longer matches.
    """

    def __init__(self, path: Path):
        if sys.platform == "win32":
            raise OppAuthError("unsupported_platform",
                               "Saved O++ credentials are not supported on Windows yet; use StaticTokenAuth.")
        self.path = Path(path)
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")
        self.refused_path = self.path.with_name(f".{self.path.name}.refused")

    @classmethod
    def for_resource(cls, resource: str, name: str, config_dir: Optional[Path] = None) -> "CredentialStore":
        if not name or "/" in name or "\\" in name or name.startswith("."):
            raise ValueError("credential name must be a plain file name")
        host = urllib.parse.urlsplit(resource).netloc.replace(":", "_")
        return cls(Path(config_dir or default_config_dir()) / "credentials" / host / f"{name}.json")

    def _ensure_dir(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._check_dir()

    def _check_dir(self) -> None:
        """Refuse (to read or write) a credentials directory that isn't ours with mode 0700."""
        for directory in (self.path.parent, self.path.parent.parent):
            try:
                os.chmod(directory, 0o700)
            except OSError:  # checked below for the directory that holds the secrets
                pass
        st = os.stat(self.path.parent)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise OppAuthError("credentials_dir_unsafe",
                               f"{self.path.parent} must be yours with mode 0700; fix it or set OPP_CONFIG_DIR.")

    def read(self) -> Optional[Dict[str, Any]]:
        if not self.path.parent.exists():
            return None
        self._check_dir()
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            raise OppAuthError("credentials_corrupt", f"{self.path} is not valid JSON; sign in again.") from exc

    def write(self, data: Mapping[str, Any]) -> None:
        self._ensure_dir()
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.unlink(missing_ok=True)  # left by a killed writer; O_EXCL below refuses anything else
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)  # never leave a copy of a secret behind

    def save(self, record: Mapping[str, Any], replacing: Optional[Mapping[str, Any]]) -> None:
        """Write ``record`` over ``replacing`` (what ``load()`` returned).

        If the write fails, the server may already have rotated the token it replaces, so the
        record is kept for this process: ``load()`` returns it and retries the save. Raises
        ``credentials_not_saved`` naming the file, never a raw OS error.
        """
        try:
            self.write(record)
        except OSError as exc:
            earlier = _UNSAVED.get(self.path)  # keep what the file holds across repeated failures
            on_disk = earlier[0] if earlier else (dict(replacing) if replacing is not None else None)
            _UNSAVED[self.path] = (on_disk, dict(record))
            raise OppAuthError(
                "credentials_not_saved",
                f"The credentials were renewed but could not be saved to {self.path} ({exc.strerror or exc}). "
                "This process keeps using them and retries the save on each call; if it exits first, "
                "sign in or register again.") from exc
        _UNSAVED.pop(self.path, None)

    def load(self) -> Optional[Dict[str, Any]]:
        """The saved record, or this process's newer one whose save failed (saving it again)."""
        saved = self.read()
        pending = _UNSAVED.get(self.path)
        if pending is None:
            return saved
        on_disk, record = pending
        if saved != on_disk:  # signed out, or signed in again elsewhere: theirs wins
            del _UNSAVED[self.path]
            return saved
        try:
            self.write(record)
            del _UNSAVED[self.path]
        except OSError:
            pass  # keep using it from memory; the next call tries again
        return dict(record)

    def has_unsaved(self) -> bool:
        return self.path in _UNSAVED

    def discard_unsaved(self) -> None:
        _UNSAVED.pop(self.path, None)

    def mark_refused(self, refresh_token: str) -> None:
        """Best effort: without the marker the next call just asks the server once more."""
        try:
            self._ensure_dir()
            fd = os.open(self.refused_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(_token_hash(refresh_token))
        except OSError:
            pass

    def is_refused(self, record: Optional[Mapping[str, Any]]) -> bool:
        """True when ``record``'s refresh token is the one the server last refused."""
        token = (record or {}).get("refresh_token")
        if not token:
            return False
        try:
            return self.refused_path.read_text(encoding="utf-8") == _token_hash(token)
        except FileNotFoundError:
            return False

    def delete(self) -> None:
        self.discard_unsaved()
        for leftover in self.path.parent.glob(f".{self.path.name}.*.tmp"):
            leftover.unlink(missing_ok=True)
        self.refused_path.unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._ensure_dir()
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:  # a kernel lock: the OS releases it when the holder exits or dies
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the lock


# ---------------------------------------------------------------- providers

class AuthProvider:
    """A source of bearer tokens for one MCP resource."""

    def token(self, *, force_refresh: bool = False) -> Optional[str]:  # pragma: no cover - interface
        raise NotImplementedError


class StaticTokenAuth(AuthProvider):
    """A fixed bearer token. It cannot refresh, so a second 401 surfaces as ``OppAuthError``."""

    def __init__(self, access_token: str):
        if not access_token:
            raise ValueError("access_token is required")
        self._token = access_token

    def token(self, *, force_refresh: bool = False) -> Optional[str]:
        return None if force_refresh else self._token


def _jwt_exp(token: Optional[str]) -> float:
    """The unverified ``exp`` of a JWT, or 0 if absent. Used only to schedule a refresh."""
    if not token or token.count(".") != 2:
        return 0.0
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        return float(json.loads(base64.urlsafe_b64decode(segment)).get("exp", 0))
    except (ValueError, TypeError):
        return 0.0


def _print_prompt(verification_uri: str, user_code: Optional[str], complete_uri: Optional[str]) -> None:
    lines = [f"To sign in to O++, open {complete_uri or verification_uri}"]
    if user_code:
        lines.append(f"and confirm the code {user_code}" if complete_uri else f"and enter the code {user_code}")
    print("\n".join(lines), file=sys.stderr, flush=True)


def _print_claim_prompt(verification_uri: str) -> None:
    print(f"To link this agent to your O++ account, open {verification_uri}\n"
          "sign in, and type the code the page shows.", file=sys.stderr, flush=True)


class DeviceCodeAuth(AuthProvider):
    """Device-code sign-in as a person (RFC 8628), refresh token kept in a 0600 file."""

    def __init__(self, resource: str, *, name: str = "default", client_name: str = "O++ client",
                 scope: str = DEFAULT_SCOPE, config_dir: Optional[Path] = None,
                 store: Optional[CredentialStore] = None,
                 on_prompt: Callable[[str, Optional[str], Optional[str]], None] = _print_prompt,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.resource = resource
        self.client_name = client_name
        self.scope = scope
        self.store = store or CredentialStore.for_resource(resource, name, config_dir)
        self._on_prompt = on_prompt
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()

    def _client_id(self, meta: Mapping[str, Any], saved: Optional[Mapping[str, Any]]) -> str:
        if saved and saved.get("client_id") and saved.get("issuer") == meta["issuer"]:
            return saved["client_id"]
        client = _auth_response(_http.post_json(meta["registration_endpoint"], {
            "client_name": self.client_name,
            "grant_types": [DEVICE_CODE_GRANT, "refresh_token"],
            "token_endpoint_auth_method": "none",
            "redirect_uris": ["http://127.0.0.1/callback"],
            "response_types": ["code"],
        }), "Client registration")
        return client["client_id"]

    def login(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Run the device flow: show the URL and code, poll until approved. Returns non-secret status."""
        meta = discover(self.resource)
        if not meta.get("device_authorization_endpoint"):
            raise OppAuthError("device_flow_unsupported", "The authorization server has no device endpoint.")
        saved = self.store.read()
        client_id = self._client_id(meta, saved)
        device = _auth_response(_http.post_form(meta["device_authorization_endpoint"], {
            "client_id": client_id, "scope": self.scope, "resource": self.resource,
        }), "Device authorization")
        self._on_prompt(device["verification_uri"], device.get("user_code"),
                        device.get("verification_uri_complete"))
        interval = float(device.get("interval") or 5)
        expires_in = float(device.get("expires_in") or 900)
        deadline = self._clock() + (min(expires_in, timeout) if timeout is not None else expires_in)
        wait = interval
        while True:
            self._sleep(wait)
            wait = interval
            try:
                tokens = _auth_response(_http.post_form(meta["token_endpoint"], {
                    "grant_type": DEVICE_CODE_GRANT, "device_code": device["device_code"],
                    "client_id": client_id, "resource": self.resource,
                }), "Device sign-in")
            except OppTransportError as exc:  # 429, 5xx or network: the code is still valid, keep polling
                if exc.retry_after is not None:  # 429 with Retry-After: wait that long once
                    wait = max(interval, exc.retry_after)
                elif exc.status == 429 or exc.code == "rate_limit_exceeded":
                    interval = wait = interval + 5
            except OppAuthError as exc:
                if exc.code == "authorization_pending":
                    pass
                elif exc.code == "slow_down":
                    interval = wait = interval + 5  # RFC 8628 section 3.5
                else:  # expired_token, access_denied, invalid_grant...
                    raise
            else:
                with self._lock, self.store.locked():  # never interleave with a refresh's write
                    self.store.save(self._record(meta, client_id, tokens, None), self.store.read())
                return self.status()
            if self._clock() + wait > deadline:
                raise OppAuthError("expired_token", "The sign-in code expired before it was approved; sign in again.")

    def _record(self, meta: Mapping[str, Any], client_id: str, tokens: Mapping[str, Any],
                refresh_token: Optional[str]) -> Dict[str, Any]:
        return {
            "kind": "device", "resource": self.resource, "issuer": meta["issuer"],
            "token_endpoint": meta["token_endpoint"], "client_id": client_id,
            "refresh_token": tokens.get("refresh_token") or refresh_token,
            "access_token": tokens["access_token"],
            "expires_at": self._clock() + float(tokens.get("expires_in") or 300),
        }

    def status(self) -> Dict[str, Any]:
        return {"kind": "device", "resource": self.resource, "signed_in": self.has_credential(),
                "credentials_file": str(self.store.path)}

    def has_credential(self) -> bool:
        saved = self.store.read()
        return bool((saved or {}).get("refresh_token")) and not self.store.is_refused(saved)

    def logout(self) -> None:
        with self._lock, self.store.locked():  # a refresh in flight can't write the sign-in back
            self.store.delete()

    def _valid_access(self, saved: Optional[Mapping[str, Any]]) -> Optional[str]:
        if not saved or saved.get("kind") != "device":
            raise OppAuthError("not_signed_in", "Not signed in; run the device-code sign-in first.")
        if self.store.is_refused(saved):  # known dead: don't send it again
            raise OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.")
        if saved.get("access_token") and float(saved.get("expires_at", 0)) - self._clock() > ACCESS_TOKEN_MARGIN:
            return saved["access_token"]
        return None

    def token(self, *, force_refresh: bool = False) -> Optional[str]:
        if not force_refresh and not self.store.has_unsaved():  # a valid token needs no lock
            access = self._valid_access(self.store.read())
            if access:
                return access
        with self._lock, self.store.locked():
            saved = self.store.load()
            access = self._valid_access(saved)
            if access and not force_refresh:  # another process refreshed while we waited
                return access
            assert saved is not None
            for _ in range(2):
                refresh_token = saved.get("refresh_token")
                if not refresh_token:
                    raise OppAuthError("not_signed_in", "The saved sign-in has no refresh token; sign in again.")
                try:
                    tokens = _auth_response(_http.post_form(saved["token_endpoint"], {
                        "grant_type": "refresh_token", "refresh_token": refresh_token,
                        "client_id": saved["client_id"], "resource": self.resource,
                    }), "Token refresh")
                except OppTransportError:
                    access = saved.get("access_token")
                    if not force_refresh and access and float(saved.get("expires_at", 0)) > self._clock():
                        return access  # the token endpoint failed, but this token still works for now
                    raise
                except OppAuthError as exc:
                    if exc.code != "invalid_grant":
                        raise
                    self.store.discard_unsaved()
                    current = self.store.read() or {}
                    if current.get("refresh_token") and current.get("refresh_token") != refresh_token \
                            and not self.store.is_refused(current):
                        saved = current  # another sign-in or refresh rotated it meanwhile: use theirs
                        continue
                    if current.get("refresh_token") == refresh_token:
                        self.store.mark_refused(refresh_token)
                    raise OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.") from exc
                meta = {"issuer": saved["issuer"], "token_endpoint": saved["token_endpoint"]}
                record = self._record(meta, saved["client_id"], tokens, refresh_token)
                self.store.save(record, saved)  # the old refresh token is spent: kept in memory if this fails
                return record["access_token"]
            raise OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.")


def _require_login_hint(login_hint: Optional[str]) -> str:
    if not isinstance(login_hint, str) or not login_hint.strip():
        raise OppAuthError("login_hint_required", "Claiming an agent needs login_hint: the email of the person whose "
                                                  "O++ account claims it.")
    return login_hint.strip()


class AgentCredentialAuth(AuthProvider):
    """The agent's own identity via WorkOS Agent Registration.

    ``register()`` creates an anonymous registration (pre-claim it can read Community and
    propose). A person may claim it once with ``start_claim()`` and ``complete_claim()``;
    after that its tokens carry that person's grants under the agent's own actor.
    """

    def __init__(self, resource: str, *, agent_name: str = "agent", config_dir: Optional[Path] = None,
                 store: Optional[CredentialStore] = None, clock: Callable[[], float] = time.time):
        self.resource = resource
        self.agent_name = agent_name
        self.store = store or CredentialStore.for_resource(resource, f"agent-{agent_name}", config_dir)
        self._clock = clock
        self._lock = threading.Lock()
        self._access: Optional[str] = None  # in memory only, per the provider's guidance
        self._access_expires_at = 0.0

    @staticmethod
    def _agent_meta(meta: Mapping[str, Any]) -> Mapping[str, Any]:
        agent = meta.get("agent_auth")
        if not isinstance(agent, Mapping) or "anonymous" not in (agent.get("identity_types_supported") or []):
            raise OppAuthError("agent_registration_unsupported",
                               "The authorization server does not offer anonymous agent registration.")
        return agent

    def _load(self) -> Dict[str, Any]:
        saved = self.store.load()
        if not saved or saved.get("kind") != "agent":
            raise OppAuthError("not_registered", "No agent identity saved; register one first.")
        return saved

    def register(self, *, replace: bool = False) -> Dict[str, Any]:
        """Create and save an anonymous registration. Reuses an existing one unless ``replace``."""
        with self._lock, self.store.locked():
            current = self.store.load()
            if not replace and (current or {}).get("kind") == "agent":
                return self.status()
            meta = discover(self.resource)
            agent = self._agent_meta(meta)
            reg = _auth_response(_http.post_json(agent["identity_endpoint"], {"type": "anonymous"}),
                                 "Agent registration")
            if not (reg.get("identity") or {}).get("assertion"):
                raise OppAuthError("invalid_registration", "Agent registration returned no identity assertion.")
            self.store.save({"kind": "agent", "resource": self.resource, "issuer": meta["issuer"],
                              "token_endpoint": meta["token_endpoint"],
                              "identity_endpoint": agent["identity_endpoint"],
                              "claim_endpoint": agent.get("claim_endpoint"),
                              "revocation_endpoint": agent.get("revocation_endpoint") or meta.get("revocation_endpoint"),
                              "registration": reg, "claimed": False}, current)
            self._access = None
        return self.status()

    def has_credential(self) -> bool:
        """True once an identity is saved for this agent name (claimed or not)."""
        return (self.store.read() or {}).get("kind") == "agent"

    def login(self, *, claim: bool = True, login_hint: Optional[str] = None,
              read_code: Optional[Callable[[str], str]] = None,
              on_prompt: Optional[Callable[[str], None]] = None, max_code_attempts: int = 3) -> Dict[str, Any]:
        """Register this agent if needed and, unless ``claim=False``, have a person claim it.

        The person opens the printed URL, signs in, and types the code the page shows. A claimed
        identity is a linked agent: its own actor, with its owner's grants. Re-running is safe.
        ``login_hint`` is that person's email; a claim needs it, so it is checked before anything is registered.
        """
        if claim and not self.status()["claimed"]:
            _require_login_hint(login_hint)
        self.register()
        if not claim or self.status()["claimed"]:
            return self.status()
        uri = self.start_claim(login_hint=login_hint)["verification_uri"]
        (on_prompt or _print_claim_prompt)(uri)
        read = read_code or (lambda prompt: input(prompt))
        for attempt in range(1, max_code_attempts + 1):
            try:
                return self.complete_claim(read("Code shown on the claim page: "))
            except OppAuthError as exc:
                if exc.code not in ("claim_not_confirmed", "invalid_user_code") or attempt == max_code_attempts:
                    raise
                print(f"{exc.message} Try again.", file=sys.stderr, flush=True)
        raise AssertionError("unreachable")

    def start_claim(self, *, login_hint: Optional[str]) -> Dict[str, Any]:
        """Start the claim ceremony for the person whose email is ``login_hint``; returns the non-secret URL they
        open. The provider's service_auth claim requires the hint."""
        login_hint = _require_login_hint(login_hint)
        saved = self._load()
        claim_token = (saved["registration"].get("claim") or {}).get("token")
        if not claim_token or not saved.get("claim_endpoint"):
            raise OppAuthError("not_claimable", "This identity cannot be claimed (already claimed?).")
        body = {"type": "service_auth", "claim_token": claim_token, "login_hint": login_hint}
        attempt = _auth_response(_http.post_json(saved["claim_endpoint"], body), "Claim start")
        return {"verification_uri": (attempt.get("attempt") or {}).get("verification_uri")}

    def complete_claim(self, user_code: str) -> Dict[str, Any]:
        """Finish the claim with the code the person read off the claim page."""
        with self._lock, self.store.locked():
            saved = self._load()
            claim_token = (saved["registration"].get("claim") or {}).get("token")
            if not claim_token:
                raise OppAuthError("not_claimable", "This identity has no claim token.")
            verified = _auth_response(_http.post_json(f"{saved['claim_endpoint']}/complete", {
                "claim_token": claim_token, "user_code": user_code.strip(),
            }), "Claim completion")
            if not (verified.get("identity") or {}).get("assertion"):
                raise OppAuthError("invalid_claim", "Claim completion returned no identity.")
            self.store.save({**saved, "registration": verified, "claimed": True}, saved)
            self._access = None
        return self.status()

    def status(self) -> Dict[str, Any]:
        saved = self.store.read() or {}
        reg = saved.get("registration") or {}
        return {"kind": "agent", "resource": self.resource, "registered": saved.get("kind") == "agent",
                "claimed": bool(saved.get("claimed")), "registration_id": reg.get("id"),
                "credentials_file": str(self.store.path)}

    @staticmethod
    def revoke_registration(record: Any) -> None:
        """Revoke the registration a saved record holds, at the provider; no file is read, locked or changed.
        The one place the revocation request is built. Any 2xx is success. Raises only OppError (Ctrl-C aside):
        OppAuthError ``not_revocable`` when nothing was sent and nothing ever could be (no usable https
        revocation endpoint, no token, a malformed record, or a request that can't be built), OppTransportError
        (retryable) for a network error, 408, 429 or 5xx, and OppAuthError with the provider's code otherwise."""
        registration = record.get("registration") if isinstance(record, Mapping) else None
        identity = registration.get("identity") if isinstance(registration, Mapping) else None
        identity = identity if isinstance(identity, Mapping) else {}
        refresh_token = identity.get("refresh_token")
        refresh = refresh_token.get("value") if isinstance(refresh_token, Mapping) else None
        token = refresh or identity.get("assertion")
        endpoint = record.get("revocation_endpoint") if isinstance(record, Mapping) else None
        if not isinstance(endpoint, str) or not endpoint or not isinstance(token, str) or not token:
            raise OppAuthError("not_revocable", "The saved registration names no revocation endpoint or token; "
                                                "nothing was sent.")
        try:  # never send a token anywhere but an https endpoint (or a local development server) with a plain host
            require_https(endpoint, "The revocation endpoint")
            parts = urllib.parse.urlsplit(endpoint)
            if not parts.hostname or parts.username is not None or parts.password is not None:
                raise OppAuthError("insecure_url", f"The revocation endpoint names no plain host: {endpoint}")
            parts.port  # noqa: B018 - raises ValueError for a port that isn't a number
        except (OppAuthError, ValueError) as exc:
            raise OppAuthError("not_revocable", f"The revocation endpoint can't be used ({exc}); nothing was "
                                                "sent.") from exc
        try:
            resp = _http.post_form(endpoint, {"token": token,
                                              "token_type_hint": "refresh_token" if refresh else "identity_assertion"})
        except OppError:
            raise
        except Exception as exc:  # noqa: BLE001 - the request couldn't be built (e.g. a host http.client can't encode)
            raise OppAuthError("not_revocable", f"The revocation request couldn't be sent ({type(exc).__name__}); "
                                                "nothing was sent.") from exc
        if 200 <= resp.status < 300:
            return
        if resp.status == 408:  # the provider timed the request out: like 429 and 5xx, it may yet succeed
            raise OppTransportError("request_timeout", "Revocation returned HTTP 408.", status=408, retryable=True)
        _auth_response(resp, "Revocation")
        raise OppAuthError(f"http_{resp.status}", f"Revocation returned HTTP {resp.status}.")

    def _refresh_assertion(self, saved: Dict[str, Any]) -> Dict[str, Any]:
        refresh = ((saved["registration"].get("identity") or {}).get("refresh_token") or {}).get("value")
        if not refresh:
            raise OppAuthError("expired_assertion",
                               "The agent identity expired and has no refresh token; register again.")
        try:
            reg = _auth_response(_http.post_json(saved["identity_endpoint"],
                                                 {"type": "refresh", "refresh_token": refresh}),
                                 "Agent identity refresh")
        except OppAuthError as exc:
            raise OppAuthError("expired_assertion", f"The agent identity could not be refreshed ({exc.code}); "
                                                    "register or claim it again.") from exc
        renewed = {**saved, "registration": reg}
        self.store.save(renewed, saved)  # the old refresh token is spent: kept in memory if this fails
        return renewed

    def _exchange(self, saved: Mapping[str, Any]) -> Dict[str, Any]:
        return _auth_response(_http.post_form(saved["token_endpoint"], {
            "grant_type": JWT_BEARER_GRANT,
            "assertion": saved["registration"]["identity"]["assertion"],
            "resource": self.resource,
        }), "Agent token exchange")

    def token(self, *, force_refresh: bool = False) -> Optional[str]:
        with self._lock:
            if not force_refresh and not self.store.has_unsaved() and self._access \
                    and self._access_expires_at - self._clock() > ACCESS_TOKEN_MARGIN:
                return self._access
            try:
                with self.store.locked():
                    saved = self._load()
                    exp = _jwt_exp(saved["registration"]["identity"].get("assertion"))
                    # Rotate the long-lived identity only when it is about to expire or is refused;
                    # a 401 (force_refresh) first tries a fresh exchange of the current assertion.
                    if bool(exp) and exp - self._clock() < ASSERTION_MARGIN:
                        saved = self._refresh_assertion(saved)
                    try:
                        cred = self._exchange(saved)
                    except OppAuthError as exc:
                        if exc.code != "invalid_grant":
                            raise
                        cred = self._exchange(self._refresh_assertion(saved))
            except OppTransportError:
                if not force_refresh and self._access and self._access_expires_at > self._clock():
                    return self._access  # the provider failed, but this token still works for now
                raise
            self._access = cred["access_token"]
            self._access_expires_at = self._clock() + float(cred.get("expires_in") or 300)
            return self._access
