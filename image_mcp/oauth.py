"""A single-user OAuth authorization server for the connector.

claude.ai connects to remote MCP servers through OAuth: it registers itself
(dynamic client registration), sends the browser to /authorize, and swaps the
returned code for tokens. There is one user here, so "signing in" means typing
the server password (IMAGE_MCP_TOKEN) on our own login page.

Registered clients and issued tokens survive restarts in a JSON file on the
volume; tokens are stored as SHA-256 hashes, never in the clear. Pending logins
and authorization codes are short-lived and stay in memory.

The SDK's handlers do the protocol work: redirect-URI and PKCE checks, client
authentication, error responses. This module only stores and issues.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    RegistrationError,
    AuthorizeError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

ACCESS_TOKEN_SECONDS = 24 * 3600
REFRESH_TOKEN_SECONDS = 90 * 24 * 3600
CODE_SECONDS = 300
LOGIN_SECONDS = 600
MAX_LOGIN_ATTEMPTS = 5
STATIC_CLIENT_ID = "static-bearer"
MAX_CLIENTS = 256
MAX_PENDING = 128
MAX_CODES = 128
MAX_TOKEN_RECORDS = 4096
MAX_CLIENT_BYTES = 16384


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_project_key_hashes(raw: str | dict[str, str], owner_password: str) -> dict[str, str]:
    """Validate PROJECT_KEY_HASHES JSON once for both Config.from_env and direct provider setup."""
    try:
        keys = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(keys, dict) or any(
            not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for name, digest in keys.items()
        ):
            raise ValueError
        if len(set(keys.values())) != len(keys) or _hash(owner_password) in keys.values():
            raise ValueError
        return dict(keys)
    except (ValueError, TypeError) as error:
        raise ValueError(
            "PROJECT_KEY_HASHES must map valid project slugs to unique SHA-256 digests, distinct from owner password"
        ) from error


@dataclass
class PendingLogin:
    client_id: str
    client_name: str
    params: AuthorizationParams
    expires_at: float
    attempts: int = 0


class SingleUserOAuthProvider:
    def __init__(
        self,
        password: str,
        state_file: Path,
        base_url: str,
        project_keys: dict[str, str] | None = None,
    ) -> None:
        raw_keys: str | dict[str, str] = os.getenv("PROJECT_KEY_HASHES", "{}") if project_keys is None else project_keys
        self.keys = parse_project_key_hashes(raw_keys, password)
        self.password = password
        self.state_file = state_file
        self.revoked = state_file.with_name("revoked-keys.json")
        self.disabled = set(json.loads(self.revoked.read_text())) if self.revoked.exists() else set()
        self.base_url = base_url
        self._lock = threading.RLock()
        self._pending: dict[str, PendingLogin] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._cache = self._read_state()

    @property
    def state(self):
        if not self.state_file.exists() and any(self._cache.values()):
            self._cache = self._read_state()
            self._codes.clear()
            self._pending.clear()
        return self._cache

    # --- persistence ------------------------------------------------------

    def _read_state(self) -> dict[str, dict[str, Any]]:
        empty: dict[str, dict[str, Any]] = {"clients": {}, "access": {}, "refresh": {}, "spent": {}}
        try:
            loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty
        state = {key: dict(loaded.get(key, {})) for key in empty}
        for table in ("access", "refresh"):
            state[table] = {key: record for key, record in state[table].items() if "family" in record}
        return state

    def _write_state(self) -> None:
        now = time.time()
        for table in ("access", "refresh", "spent"):
            self._cache[table] = {
                key: value
                for key, value in self._cache[table].items()
                if value.get("expires_at") is None or value["expires_at"] > now
            }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._cache, indent=1), encoding="utf-8")
        os.replace(temporary, self.state_file)

    # --- clients ----------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        stored = self.state["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(stored) if stored else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._lock:
            state = self.state
            self._write_state()
            active = {r["client_id"] for table in ("access", "refresh", "spent") for r in state[table].values()}
            active.update(p.client_id for p in self._pending.values() if p.expires_at > time.time())
            active.update(c.client_id for c in self._codes.values() if c.expires_at > time.time())
            state["clients"] = {k: v for k, v in state["clients"].items()
                                if k in active or (v.get("client_id_issued_at") or 0) > time.time() - 86400}
            record = client_info.model_dump(mode="json")
            record["client_id_issued_at"] = record.get("client_id_issued_at") or int(time.time())
            if len(state["clients"]) >= MAX_CLIENTS or len(json.dumps(record)) > MAX_CLIENT_BYTES:
                raise RegistrationError("invalid_client_metadata", "client registration capacity reached")
            state["clients"][client_info.client_id] = record
            self._write_state()

    # --- authorization ----------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and str(params.resource) != self.base_url + "/mcp":
            raise AuthorizeError("invalid_request", "unknown MCP resource")
        with self._lock:
            now = time.time()
            self._pending = {key: value for key, value in self._pending.items() if value.expires_at > now}
            if len(self._pending) >= MAX_PENDING:
                raise AuthorizeError("temporarily_unavailable", "sign-in capacity reached")
            request_id = secrets.token_urlsafe(32)
            self._pending[request_id] = PendingLogin(
                client_id=client.client_id,
                client_name=client.client_name or client.client_id,
                params=params,
                expires_at=now + LOGIN_SECONDS,
            )
        return f"{self.base_url}/login?request={request_id}"

    async def login_page(self, request: Request) -> Response:
        request_id = request.query_params.get("request", "")
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.expires_at < time.time():
                if pending is not None:
                    self._pending.pop(request_id, None)
                return _page("This sign-in link has expired. Start again from your client.", status=400)
            client_name = pending.client_name
        return _login_form(request_id, client_name, error=None)

    async def login_submit(self, request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request", ""))
        presented = str(form.get("password", ""))
        decision = form.get("decision")
        locked = False
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.expires_at < time.time():
                if pending is not None:
                    self._pending.pop(request_id, None)
                return _page("This sign-in link has expired. Start again from your client.", status=400)

            if decision == "deny":
                self._pending.pop(request_id, None)
                target = construct_redirect_uri(
                    str(pending.params.redirect_uri), error="access_denied", state=pending.params.state
                )
                return RedirectResponse(target, status_code=302)

            if hmac.compare_digest(presented.encode("utf-8"), self.password.encode("utf-8")):
                self._pending.pop(request_id, None)
                self._codes = {k: c for k, c in self._codes.items() if c.expires_at > time.time()}
                if len(self._codes) >= MAX_CODES:
                    return _page("Sign-in capacity reached. Try later.", status=503)
                code = secrets.token_urlsafe(32)
                params = pending.params
                self._codes[code] = AuthorizationCode(
                    code=code,
                    scopes=params.scopes or [],
                    expires_at=time.time() + CODE_SECONDS,
                    client_id=pending.client_id,
                    code_challenge=params.code_challenge,
                    redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                    resource=params.resource,
                    subject="owner",
                )
                target = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
                return RedirectResponse(target, status_code=302)

            pending.attempts += 1
            locked = pending.attempts >= MAX_LOGIN_ATTEMPTS
            if locked:
                self._pending.pop(request_id, None)
            client_name = pending.client_name

        await asyncio.sleep(1)
        if locked:
            return _page("Too many wrong passwords. Start again from your client.", status=403)
        return _login_form(request_id, client_name, error="Wrong password.", status=401)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            code = self._codes.get(authorization_code)
            if code is None or code.client_id != client.client_id or code.expires_at < time.time():
                return None
            return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:
            stored = self._codes.get(authorization_code.code)
            if stored is None or stored.client_id != client.client_id or stored.expires_at <= time.time():
                raise TokenError("invalid_grant", "authorization code no longer valid")
            response = self._issue_locked(client.client_id, stored.scopes, self.base_url + "/mcp")
            self._codes.pop(authorization_code.code, None)
            return response

    # --- tokens -----------------------------------------------------------

    def _issue_locked(self, client_id, scopes, resource, family=None, family_expires_at=None):
        state = self.state
        now = int(time.time())
        for table in ("access", "refresh", "spent"):
            state[table] = {k: v for k, v in state[table].items() if v["expires_at"] > now}
        if sum(len(state[t]) for t in ("access", "refresh", "spent")) > MAX_TOKEN_RECORDS - 2:
            raise TokenError("invalid_grant", "token capacity reached; sign out unused sessions")
        family = family or secrets.token_urlsafe(24)
        family_expires_at = family_expires_at or now + REFRESH_TOKEN_SECONDS
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        access_expires_at = min(now + ACCESS_TOKEN_SECONDS, family_expires_at)
        record = {"client_id": client_id, "scopes": scopes, "resource": resource,
                  "family": family, "family_expires_at": family_expires_at}
        state["access"][_hash(access)] = {**record, "expires_at": access_expires_at}
        state["refresh"][_hash(refresh)] = {**record, "expires_at": family_expires_at}
        self._write_state()
        return OAuthToken(access_token=access, expires_in=access_expires_at - now,
                          scope=" ".join(scopes) or None, refresh_token=refresh)

    async def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        with self._lock:
            return self._issue_locked(client_id, scopes, resource)

    def _revoke_family(self, family):
        state = self.state
        for table in ("access", "refresh"):
            state[table] = {k: v for k, v in state[table].items() if v["family"] != family}

    def _valid_refresh(self, client_id, digest):
        state = self.state
        spent = state["spent"].get(digest)
        if spent and spent["client_id"] == client_id and spent["expires_at"] > time.time():
            self._revoke_family(spent["family"])
            self._write_state()
            return None
        stored = state["refresh"].get(digest)
        if stored and stored["client_id"] == client_id and stored["expires_at"] > time.time():
            return stored
        return None

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self._lock:
            stored = self._valid_refresh(client.client_id, _hash(refresh_token))
            if stored:
                return RefreshToken(token=refresh_token, subject="owner", **stored)
        return None

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._lock:
            digest = _hash(refresh_token.token)
            stored = self._valid_refresh(client.client_id, digest)
            if stored is None:
                raise TokenError("invalid_grant", "refresh token no longer valid")
            if not set(scopes) <= set(stored["scopes"]):
                raise TokenError("invalid_scope", "scope exceeds authorization")
            state = self.state
            # A failed persistence or capacity check must leave the previous grant intact.
            previous = {k: dict(v) for k, v in state.items()}
            try:
                state["refresh"].pop(digest)
                state["spent"][digest] = {k: stored[k] for k in ("client_id", "family", "expires_at")}
                return self._issue_locked(client.client_id, scopes or stored["scopes"], stored["resource"],
                                          stored["family"], stored["family_expires_at"])
            except Exception:
                self._cache = previous
                raise

    async def load_access_token(self, token: str) -> AccessToken | None:
        # The password itself also works as a bearer token, for Claude Code and scripts.
        if hmac.compare_digest(token.encode("utf-8"), self.password.encode("utf-8")):
            return AccessToken(token=token, client_id=STATIC_CLIENT_ID, scopes=[], subject="owner", resource=self.base_url + "/mcp")
        for project, digest in self.keys.items():
            if hmac.compare_digest(_hash(token), digest) and digest not in self.disabled:
                return AccessToken(token=token, client_id="project-key", scopes=[], subject="project:" + project, resource=self.base_url + "/mcp")
        stored = self.state["access"].get(_hash(token))
        if stored is None or stored["expires_at"] < time.time():
            return None
        return AccessToken(token=token, subject="owner", **stored)

    def disable_project(self, project):
        with self._lock:
            if project not in self.keys:
                raise ValueError("no configured bearer key for project")
            self.disabled.add(self.keys[project])
            self.revoked.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.revoked.with_suffix(".tmp")
            temporary.write_text(json.dumps(sorted(self.disabled)))
            os.replace(temporary, self.revoked)
            self._write_state()

    def sign_out(self):
        with self._lock:
            for table in ("access", "refresh", "spent"):
                self.state[table].clear()
            self._pending.clear()
            self._codes.clear()
            self._write_state()

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            stored = self.state["access"].get(_hash(token.token)) or self.state["refresh"].get(_hash(token.token))
            if stored:
                self._revoke_family(stored["family"])
            self._write_state()


# --- pages ----------------------------------------------------------------

_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https:",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

_STYLE = """
body{font-family:system-ui,sans-serif;background:#f6f5f2;color:#1f1e1c;margin:0;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px}
main{background:#fff;border:1px solid #e3e1dc;border-radius:12px;padding:24px;max-width:520px;width:100%;
box-sizing:border-box;overflow-wrap:anywhere}
ul{padding-left:20px}li,label{font-size:15px;line-height:1.45;margin-bottom:8px}label{display:block}
h1{font-size:18px;margin:0 0 8px}p{color:#5f5d58;font-size:14px;line-height:1.45}
input{width:100%;box-sizing:border-box;padding:10px;font-size:16px;border:1px solid #cfccc5;border-radius:8px}
button{margin-top:12px;width:100%;padding:10px;font-size:16px;border:0;border-radius:8px;background:#1f1e1c;color:#fff}
.secondary{background:transparent;color:inherit;border:1px solid currentColor}
.error{color:#b42318}
@media (prefers-color-scheme:dark){body{background:#1b1a18;color:#eceae5}
main{background:#262522;border-color:#3a3934}p{color:#b3b0a8}
input{background:#1b1a18;color:#eceae5;border-color:#4a4943}button{background:#eceae5;color:#1b1a18}}
"""


def _page(message: str, status: int = 200) -> HTMLResponse:
    body = (
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Image connector</title><style>{_STYLE}</style>"
        f"<main><h1>Image connector</h1><p>{html.escape(message)}</p></main>"
    )
    return HTMLResponse(body, status_code=status, headers=_HEADERS)


def _login_form(request_id: str, client_name: str, error: str | None, status: int = 200) -> HTMLResponse:
    error_html = f"<p class=error>{html.escape(error)}</p>" if error else ""
    body = (
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Image connector</title><style>{_STYLE}</style>"
        f"<main><h1>Connect {html.escape(client_name)}</h1>"
        f"<p>Only continue if you trust this client. It will have <strong>owner access "
        f"to all projects</strong> for up to {REFRESH_TOKEN_SECONDS // 86400} days unless revoked.</p>"
        "<ul><li>Read history, prompts and settings. Download originals and previews.</li>"
        "<li>View providers, models, profiles, usage, the shared budget and storage space.</li>"
        "<li>Upload files, generate images, edit them and queue work. The server sends prompts "
        "and selected images to the chosen provider. These requests can incur charges.</li>"
        "<li>Inspect and cancel jobs. Requests already sent can still cost money.</li>"
        "<li>Permanently delete images and previews, revoke all OAuth sessions "
        "and disable project keys. The client can confirm these actions itself.</li></ul>"
        "<p>For access to just one project, use a project key instead.</p>"
        f"{error_html}"
        f"<form method=post action=/login>"
        f"<input type=hidden name=request value='{html.escape(request_id, quote=True)}'>"
        "<label for=password>Owner password</label>"
        "<input id=password type=password name=password autocomplete=current-password required>"
        "<button type=submit>Allow owner access</button></form>"
        "<form method=post action=/login>"
        f"<input type=hidden name=request value='{html.escape(request_id, quote=True)}'>"
        "<button class=secondary type=submit name=decision value=deny>Decline</button></form></main>"
    )
    return HTMLResponse(body, status_code=status, headers=_HEADERS)
