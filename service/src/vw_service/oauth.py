"""Sign-in with Google and GitHub, next to the emailed links (sessions.py).

- `GET /v1/session/{provider}` sends the browser to the provider. `GET /v1/session/{provider}/callback` takes
  the code it brings back, asks the provider who this is, starts a session and returns to the frontend.
- The attempt (state, PKCE verifier, where to go afterwards) is kept in a short-lived cookie, so a callback
  only works in the browser that started it, and any copy of the service can answer it.
- Only an address the provider says is verified is accepted. The first sign-in links the provider's own user id
  to the account of that address, creating the account if there is none; later ones go by the id alone, so an
  address changed at the provider does not move anybody to another account.
- The provider's access token is used for that one lookup and is never stored or logged.
- A provider is offered when both its client id and its client secret are configured.

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse

from .accounts import EMAIL, Accounts, blocked
from .config import ConfigError, SignupSettings
from .errors import ApiError
from .logs import log
from .sessions import Sessions
from .store import DAY, Store

logger = logging.getLogger("vw_service")
COOKIE = "__Host-vw_oauth"
ATTEMPT_SECONDS = 600
NEXT = re.compile(r"/app(/[A-Za-z0-9_\-/]*)?")


@dataclass(frozen=True)
class Provider:
    name: str
    authorize_url: str
    token_url: str
    scope: str
    client_id: str
    client_secret: str


@dataclass(frozen=True)
class Identity:
    subject: str  # the provider's permanent id for this user
    address: str  # an address the provider has verified


class OAuthFailed(Exception):
    """The sign-in stops here; `problem` is the code the frontend's sign-in page explains."""

    def __init__(self, problem: str, reason: str) -> None:
        super().__init__(reason)
        self.problem = problem


ENDPOINTS = {
    "google": ("https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "openid email"),
    "github": ("https://github.com/login/oauth/authorize", "https://github.com/login/oauth/access_token", "user:email"),
}


def providers_from(settings: SignupSettings, env: Mapping[str, str] = os.environ) -> dict[str, Provider]:
    found = {}
    for name, client_id in (("google", settings.google_client_id), ("github", settings.github_client_id)):
        if not client_id:
            continue
        variable = f"VW_{name.upper()}_CLIENT_SECRET"
        secret = env.get(variable, "").strip()
        if not secret:
            raise ConfigError(f"VW_{name.upper()}_CLIENT_ID needs {variable}")
        found[name] = Provider(name, *ENDPOINTS[name], client_id, secret)
    return found


def _json(response: httpx.Response) -> Any:
    if response.status_code != 200:
        raise OAuthFailed("sign_in_failed", f"{response.request.url.host} answered {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise OAuthFailed("sign_in_failed", f"{response.request.url.host} did not answer in JSON") from None


def _google(client: httpx.Client, headers: dict[str, str]) -> Identity:
    user = _json(client.get("https://openidconnect.googleapis.com/v1/userinfo", headers=headers))
    if not isinstance(user, dict) or not user.get("sub"):
        raise OAuthFailed("sign_in_failed", "no user id")
    if user.get("email_verified") is not True or not user.get("email"):
        raise OAuthFailed("email_not_verified", "no verified address")
    return Identity(str(user["sub"]), str(user["email"]))


def _github(client: httpx.Client, headers: dict[str, str]) -> Identity:
    user = _json(client.get("https://api.github.com/user", headers=headers))
    emails = _json(client.get("https://api.github.com/user/emails", headers=headers))
    if not isinstance(user, dict) or type(user.get("id")) is not int or not isinstance(emails, list):
        raise OAuthFailed("sign_in_failed", "no user id")
    for entry in emails:
        if isinstance(entry, dict) and entry.get("primary") is True and entry.get("verified") is True and entry.get("email"):
            return Identity(str(user["id"]), str(entry["email"]))
    raise OAuthFailed("email_not_verified", "no verified primary address")


def identify(provider: Provider, code: str, verifier: str, redirect_uri: str, transport: httpx.BaseTransport | None) -> Identity:
    """Exchanges the code and asks the provider who the user is."""
    form = {
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "code_verifier": verifier,
        "client_id": provider.client_id, "client_secret": provider.client_secret,
    }  # fmt: skip
    try:
        with httpx.Client(timeout=8.0, transport=transport, headers={"User-Agent": "impolite-api"}) as client:
            granted = _json(client.post(provider.token_url, data=form, headers={"Accept": "application/json"}))
            # GitHub answers a refused code with 200 and an `error` field.
            token = granted.get("access_token") if isinstance(granted, dict) else None
            if not isinstance(token, str) or not token:
                raise OAuthFailed("sign_in_failed", "the code was refused")
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            return (_google if provider.name == "google" else _github)(client, headers)
    except httpx.HTTPError as error:
        raise OAuthFailed("sign_in_failed", type(error).__name__) from None


def _pack(attempt: dict[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(attempt).encode()).decode().rstrip("=")


def _unpack(raw: str) -> dict[str, str]:
    try:
        attempt = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in attempt.items()} if isinstance(attempt, dict) else {}


def add_oauth_routes(
    app: FastAPI, *, providers: dict[str, Provider], sessions: Sessions, accounts: Accounts, store: Store,
    limit_ip: Callable[..., str], transport: httpx.BaseTransport | None = None,
) -> None:  # fmt: skip
    IpSubject = Annotated[str, Depends(limit_ip)]
    settings = accounts.settings

    def provider_of(name: str) -> Provider:
        if name not in providers:
            raise ApiError(404, "not_found", "this service does not offer that way to sign in")
        return providers[name]

    def redirect_uri(name: str) -> str:
        return f"{settings.public_url}/v1/session/{name}/callback"

    def go(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.get("/v1/session/{name}", include_in_schema=False)
    def start(name: str, _: IpSubject, next: str = "") -> RedirectResponse:
        provider = provider_of(name)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = {
            "client_id": provider.client_id, "redirect_uri": redirect_uri(name), "response_type": "code",
            "scope": provider.scope, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "prompt": "select_account",
        }  # fmt: skip
        response = go(f"{provider.authorize_url}?{urlencode(query)}")
        attempt = {"provider": name, "state": state, "verifier": verifier, "next": next if NEXT.fullmatch(next) else ""}
        response.set_cookie(
            COOKIE, _pack(attempt), max_age=ATTEMPT_SECONDS, httponly=True, secure=True, samesite="lax", path="/"
        )
        return response

    @app.get("/v1/session/{name}/callback", include_in_schema=False)
    def callback(request: Request, name: str, subject: IpSubject, code: str = "", state: str = "", error: str = "") -> RedirectResponse:
        provider = provider_of(name)
        attempt = _unpack(request.cookies.get(COOKIE, ""))
        cookie: str | None = None
        try:
            # Before anything else: this browser started this very attempt.
            same = hmac.compare_digest(attempt.get("state", "").encode(), state.encode())
            if not state or not same or attempt.get("provider") != name:
                raise OAuthFailed("sign_in_expired", "the attempt is not this browser's")
            if error or not code:
                raise OAuthFailed("sign_in_cancelled" if error == "access_denied" else "sign_in_failed", "no code")
            who = identify(provider, code, attempt.get("verifier", ""), redirect_uri(name), transport)
            if len(who.address) > 254 or not EMAIL.fullmatch(who.address):
                raise OAuthFailed("email_not_verified", "unusable address")
            account_id, created = accounts.find_identity(name, who.subject, who.address), False
            if account_id is None:
                if blocked(who.address, accounts.denylist):
                    raise OAuthFailed("email_not_accepted", "blocked domain")
                if not store.window_hit("signup", subject, DAY, settings.per_ip_per_day):
                    raise OAuthFailed("signup_limit_reached", "signups from this address")
                account_id, created = accounts.open_with_identity(name, who.subject, who.address)
            cookie, _ = sessions.start(account_id)
            # A new account has no usable key yet: the keys page makes one and shows it.
            response = go(settings.frontend_url + ("/app/keys" if created else attempt.get("next") or "/app"))
            log(logger, "oauth_signed_in", provider=name, account_id=account_id, new_account=created)
        except OAuthFailed as failed:
            log(logger, "oauth_refused", provider=name, problem=failed.problem, reason=str(failed))
            response = go(f"{settings.frontend_url}/signin?problem={failed.problem}")
        response.delete_cookie(COOKIE, path="/", httponly=True, secure=True, samesite="lax")
        if cookie is not None:
            sessions.set_cookie(response, cookie)
        return response
