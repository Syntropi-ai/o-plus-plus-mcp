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
import json
import os
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Optional

from . import _http
from .errors import OppAuthError, OppTransportError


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
    agent = meta.get("agent_auth") if isinstance(meta.get("agent_auth"), Mapping) else {}
    for label, url in [(f, meta.get(f)) for f in _ENDPOINT_FIELDS] + [(f, agent.get(f)) for f in _AGENT_ENDPOINT_FIELDS]:
        if url is not None:
            require_https(str(url), f"The {label.replace('_', ' ')}")
    with _discovery_lock:
        _discovery_cache[resource] = meta
    return meta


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
    message = body.get("error_description") or body.get("message") or f"{label} returned HTTP {resp.status}."
    if resp.status == 429 or resp.status >= 500 or code == "rate_limit_exceeded":
        retry_after = body.get("retry_after") or resp.header("retry-after")
        try:
            retry_after = float(retry_after) if retry_after is not None else None
        except ValueError:
            retry_after = None
        raise OppTransportError(str(code or "server_error"), f"{label}: {message}", status=resp.status,
                                retryable=True, retry_after=retry_after)
    raise OppAuthError(str(code or f"http_{resp.status}"), f"{label}: {message}")


# ---------------------------------------------------------------- credential files

def default_config_dir() -> Path:
    """``$OPP_CONFIG_DIR``, else the platform's per-user config directory plus ``opp``."""
    if os.environ.get("OPP_CONFIG_DIR"):
        return Path(os.environ["OPP_CONFIG_DIR"])
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "opp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "opp"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opp"


class CredentialStore:
    """One JSON secret file, written atomically with mode 0600 in a 0700 directory.

    ``locked()`` is the cross-process lock around a token refresh. The protocol is the same in the
    Python and TypeScript clients (``auth.ts`` ``CredentialStore.locked``), so a Python CLI and a
    Node client sharing a credential file exclude each other:

    * the lock is the file ``.<name>.json.lock`` holding the owner's random nonce, created with
      O_CREAT|O_EXCL;
    * the owner renews its mtime every ``renew`` seconds while it holds the lock, so a slow
      refresh never looks stale;
    * a lock whose mtime is older than ``stale`` seconds belongs to a dead process. A contender
      takes it over atomically: it renames the file to a unique name, then checks that the
      renamed file still holds the nonce it judged stale. If a live owner's file was moved
      instead, it is linked back without clobbering, and the contender keeps waiting.
    * release removes the lock only if it still holds the owner's nonce.
    """

    def __init__(self, path: Path, *, stale: float = 30.0, renew: float = 5.0, wait: float = 300.0):
        self.path = Path(path)
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")
        self._stale, self._renew, self._wait = stale, renew, wait

    @classmethod
    def for_resource(cls, resource: str, name: str, config_dir: Optional[Path] = None) -> "CredentialStore":
        if not name or "/" in name or "\\" in name or name.startswith("."):
            raise ValueError("credential name must be a plain file name")
        host = urllib.parse.urlsplit(resource).netloc.replace(":", "_")
        return cls(Path(config_dir or default_config_dir()) / "credentials" / host / f"{name}.json")

    def _ensure_dir(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for directory in (self.path.parent, self.path.parent.parent):
            try:
                os.chmod(directory, 0o700)
            except OSError:  # pragma: no cover - not ours to fix
                pass

    def read(self) -> Optional[Dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            raise OppAuthError("credentials_corrupt", f"{self.path} is not valid JSON; sign in again.") from exc

    def write(self, data: Mapping[str, Any]) -> None:
        self._ensure_dir()
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.chmod(tmp, 0o600)  # in case an existing tmp file had wider bits
        os.replace(tmp, self.path)

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)

    @staticmethod
    def _read_text(path: Path) -> Optional[str]:
        try:
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return None

    def _take_over_if_stale(self, nonce: str) -> None:
        owner = self._read_text(self.lock_path)
        try:
            mtime = self.lock_path.stat().st_mtime
        except FileNotFoundError:
            return
        if owner is None or time.time() - mtime <= self._stale:
            return
        aside = self.lock_path.with_name(f"{self.lock_path.name}.stale.{nonce}")
        try:
            os.rename(self.lock_path, aside)
        except FileNotFoundError:
            return  # another contender took it first
        if self._read_text(aside) != owner:  # we moved a live owner's fresh lock: put it back
            try:
                os.link(aside, self.lock_path)
            except FileExistsError:  # pragma: no cover - a third process created one meanwhile
                pass
        aside.unlink(missing_ok=True)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._ensure_dir()
        nonce = uuid.uuid4().hex
        deadline = time.monotonic() + self._wait
        while True:
            try:
                fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                self._take_over_if_stale(nonce)
                if time.monotonic() > deadline:
                    raise OppAuthError("credentials_locked", f"{self.lock_path} is held by another process.")
                time.sleep(0.025)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(nonce)
            break
        stop = threading.Event()

        def renew() -> None:
            while not stop.wait(self._renew):
                if self._read_text(self.lock_path) == nonce:  # never renew someone else's lock
                    try:
                        os.utime(self.lock_path)
                    except FileNotFoundError:  # pragma: no cover
                        pass
        renewer = threading.Thread(target=renew, daemon=True)
        renewer.start()
        try:
            yield
        finally:
            stop.set()
            renewer.join()
            if self._read_text(self.lock_path) == nonce:
                self.lock_path.unlink(missing_ok=True)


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
                self._save(meta, client_id, tokens, refresh_token=None)
                return self.status()
            if self._clock() + wait > deadline:
                raise OppAuthError("expired_token", "The sign-in code expired before it was approved; sign in again.")

    def _save(self, meta: Mapping[str, Any], client_id: str, tokens: Mapping[str, Any],
              refresh_token: Optional[str]) -> Dict[str, Any]:
        record = {
            "kind": "device", "resource": self.resource, "issuer": meta["issuer"],
            "token_endpoint": meta["token_endpoint"], "client_id": client_id,
            "refresh_token": tokens.get("refresh_token") or refresh_token,
            "access_token": tokens["access_token"],
            "expires_at": self._clock() + float(tokens.get("expires_in") or 300),
        }
        self.store.write(record)
        return record

    def status(self) -> Dict[str, Any]:
        saved = self.store.read() or {}
        return {"kind": "device", "resource": self.resource, "signed_in": bool(saved.get("refresh_token")),
                "credentials_file": str(self.store.path)}

    def has_credential(self) -> bool:
        return bool((self.store.read() or {}).get("refresh_token"))

    def logout(self) -> None:
        self.store.delete()

    def token(self, *, force_refresh: bool = False) -> Optional[str]:
        with self._lock, self.store.locked():
            saved = self.store.read()
            if not saved or saved.get("kind") != "device":
                raise OppAuthError("not_signed_in", "Not signed in; run the device-code sign-in first.")
            if not force_refresh and saved.get("access_token") and \
                    float(saved.get("expires_at", 0)) - self._clock() > ACCESS_TOKEN_MARGIN:
                return saved["access_token"]
            for _ in range(2):
                refresh_token = saved.get("refresh_token")
                if not refresh_token:
                    raise OppAuthError("not_signed_in", "The saved sign-in has no refresh token; sign in again.")
                try:
                    tokens = _auth_response(_http.post_form(saved["token_endpoint"], {
                        "grant_type": "refresh_token", "refresh_token": refresh_token,
                        "client_id": saved["client_id"], "resource": self.resource,
                    }), "Token refresh")
                except OppAuthError as exc:
                    if exc.code != "invalid_grant":
                        raise
                    current = self.store.read() or {}
                    if current.get("refresh_token") and current.get("refresh_token") != refresh_token:
                        saved = current  # another sign-in or refresh rotated it meanwhile: use theirs
                        continue
                    if current.get("refresh_token") == refresh_token:  # only forget the token that was refused
                        self.store.write({**current, "refresh_token": None, "access_token": None})
                    raise OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.") from exc
                meta = {"issuer": saved["issuer"], "token_endpoint": saved["token_endpoint"]}
                return self._save(meta, saved["client_id"], tokens, refresh_token)["access_token"]
            raise OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.")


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
        saved = self.store.read()
        if not saved or saved.get("kind") != "agent":
            raise OppAuthError("not_registered", "No agent identity saved; register one first.")
        return saved

    def register(self, *, replace: bool = False) -> Dict[str, Any]:
        """Create and save an anonymous registration. Reuses an existing one unless ``replace``."""
        with self._lock, self.store.locked():
            if not replace and (self.store.read() or {}).get("kind") == "agent":
                return self.status()
            meta = discover(self.resource)
            agent = self._agent_meta(meta)
            reg = _auth_response(_http.post_json(agent["identity_endpoint"], {"type": "anonymous"}),
                                 "Agent registration")
            if not (reg.get("identity") or {}).get("assertion"):
                raise OppAuthError("invalid_registration", "Agent registration returned no identity assertion.")
            self.store.write({"kind": "agent", "resource": self.resource, "issuer": meta["issuer"],
                              "token_endpoint": meta["token_endpoint"],
                              "identity_endpoint": agent["identity_endpoint"],
                              "claim_endpoint": agent.get("claim_endpoint"),
                              "revocation_endpoint": agent.get("revocation_endpoint") or meta.get("revocation_endpoint"),
                              "registration": reg, "claimed": False})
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
        """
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

    def start_claim(self, *, login_hint: Optional[str] = None) -> Dict[str, Any]:
        """Start the claim ceremony; returns the non-secret URL the person opens."""
        saved = self._load()
        claim_token = (saved["registration"].get("claim") or {}).get("token")
        if not claim_token or not saved.get("claim_endpoint"):
            raise OppAuthError("not_claimable", "This identity cannot be claimed (already claimed?).")
        body = {"type": "service_auth", "claim_token": claim_token}
        if login_hint:
            body["login_hint"] = login_hint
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
            self.store.write({**saved, "registration": verified, "claimed": True})
            self._access = None
        return self.status()

    def status(self) -> Dict[str, Any]:
        saved = self.store.read() or {}
        reg = saved.get("registration") or {}
        return {"kind": "agent", "resource": self.resource, "registered": saved.get("kind") == "agent",
                "claimed": bool(saved.get("claimed")), "registration_id": reg.get("id"),
                "credentials_file": str(self.store.path)}

    def revoke(self) -> None:
        """Revoke the whole registration at the provider, then forget it locally."""
        with self._lock, self.store.locked():
            saved = self._load()
            identity = saved["registration"].get("identity") or {}
            refresh = (identity.get("refresh_token") or {}).get("value")
            form = ({"token": refresh, "token_type_hint": "refresh_token"} if refresh else
                    {"token": identity["assertion"], "token_type_hint": "identity_assertion"})
            resp = _http.post_form(saved["revocation_endpoint"], form)
            if resp.status != 200:
                _auth_response(resp, "Revocation")
                raise OppAuthError(f"http_{resp.status}", f"Revocation returned HTTP {resp.status}.")
            self.store.delete()
            self._access = None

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
        saved = {**saved, "registration": reg}
        self.store.write(saved)  # the refresh token rotates: persist before using the new assertion
        return saved

    def _exchange(self, saved: Mapping[str, Any]) -> Dict[str, Any]:
        return _auth_response(_http.post_form(saved["token_endpoint"], {
            "grant_type": JWT_BEARER_GRANT,
            "assertion": saved["registration"]["identity"]["assertion"],
            "resource": self.resource,
        }), "Agent token exchange")

    def token(self, *, force_refresh: bool = False) -> Optional[str]:
        with self._lock:
            if not force_refresh and self._access and self._access_expires_at - self._clock() > ACCESS_TOKEN_MARGIN:
                return self._access
            with self.store.locked():
                saved = self._load()
                identity = saved["registration"]["identity"]
                exp = _jwt_exp(identity.get("assertion"))
                expiring = bool(exp) and exp - self._clock() < ASSERTION_MARGIN
                can_refresh = bool((identity.get("refresh_token") or {}).get("value"))
                if expiring or (force_refresh and can_refresh):
                    saved = self._refresh_assertion(saved)
                try:
                    cred = self._exchange(saved)
                except OppAuthError as exc:
                    if exc.code != "invalid_grant":
                        raise
                    cred = self._exchange(self._refresh_assertion(saved))
            self._access = cred["access_token"]
            self._access_expires_at = self._clock() + float(cred.get("expires_in") or 300)
            return self._access
