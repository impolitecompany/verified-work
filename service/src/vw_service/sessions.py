"""Browser sessions for the web frontend: email magic-link sign-in, cookies with server-side records.

- `POST /v1/session/link` sends a sign-in link through the `Mailer` to an address that has an account. The
  answer is the same whether or not it has one.
- `POST /v1/session` exchanges the link's token (once, before it expires) for a session. Verifying a signup
  starts one too.
- The session is a random id in the cookie `vw_session` (HttpOnly, Secure, SameSite=Lax, Path=/); only its
  SHA-256 is stored, with the account, the expiry and the CSRF token. `DELETE /v1/session` ends it.
- A session authenticates account-scoped endpoints only (keys, credit and ledger, dashboard, benchmarks,
  shadow results). The job endpoints (`POST /v1/answers`, `POST /v1/shadow`) take an API key and nothing else.
- CSRF: a cookie-authenticated request that changes anything must carry `X-CSRF-Token` equal to the
  session's token (returned by `POST /v1/session` and `GET /v1/session`, readable only by allowed origins
  under CORS), and its `Origin`, when sent, must be one of the allowed frontend origins or the service's own.

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import hashlib
import hmac
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .accounts import EMAIL, VERIFY_PAGE, Accounts, address_key, contact_of, page_headers
from .errors import ApiError
from .logs import log
from .mailer import MailError, Message
from .store import DAY, KeyRow, Store

logger = logging.getLogger("vw_service")
COOKIE = "vw_session"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id_hash TEXT PRIMARY KEY,
    account_id BIGINT NOT NULL,
    csrf_token TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    ended_at BIGINT
);
CREATE TABLE IF NOT EXISTS session_links (
    token_hash TEXT PRIMARY KEY,
    account_id BIGINT NOT NULL,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    used_at BIGINT
)
"""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass(frozen=True)
class Session:
    account_id: int
    csrf_token: str
    expires_at: int


class SessionLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=200)


class LinkSentOut(BaseModel):
    status: str = Field(description="always 'link_sent' when the request was accepted, whether or not the address has an account")
    expires_in_seconds: int


class SessionOut(BaseModel):
    account_id: int
    csrf_token: str = Field(description="send as the X-CSRF-Token header on every cookie-authenticated POST or DELETE")
    expires_at: int


class LoggedOut(BaseModel):
    status: str


class Sessions:
    def __init__(self, store: Store, lifetime: int, link_seconds: int, secure: bool, allowed_origins: tuple[str, ...]) -> None:
        self.store, self.lifetime, self.link_seconds, self.secure = store, lifetime, link_seconds, secure
        self.allowed_origins = frozenset(allowed_origins)
        with store.database.begin(True) as con:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)

    def start(self, account_id: int) -> tuple[str, Session]:
        """A new session: (the cookie value, shown once; the session)."""
        raw, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        now = self.store.now()
        with self.store.database.begin(True) as con:
            con.execute("DELETE FROM sessions WHERE expires_at < ?", (now - DAY,))
            con.execute(
                "INSERT INTO sessions (id_hash, account_id, csrf_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (_hash(raw), account_id, csrf, now, now + self.lifetime),
            )
        log(logger, "session_started", account_id=account_id)
        return raw, Session(account_id, csrf, now + self.lifetime)

    def find(self, raw: str) -> Session | None:
        with self.store.database.begin(False) as con:
            row = con.execute(
                "SELECT account_id, csrf_token, expires_at, ended_at, id_hash FROM sessions WHERE id_hash = ?", (_hash(raw),)
            ).fetchone()
        if row is None or row[3] is not None or int(row[2]) <= self.store.now() or not hmac.compare_digest(str(row[4]), _hash(raw)):
            return None
        return Session(int(row[0]), str(row[1]), int(row[2]))

    def end(self, raw: str) -> None:
        with self.store.database.begin(True) as con:
            con.execute("UPDATE sessions SET ended_at = ? WHERE id_hash = ? AND ended_at IS NULL", (self.store.now(), _hash(raw)))

    def new_link(self, account_id: int) -> str:
        token = secrets.token_urlsafe(32)
        now = self.store.now()
        with self.store.database.begin(True) as con:
            con.execute("DELETE FROM session_links WHERE expires_at < ?", (now - DAY,))
            con.execute(
                "INSERT INTO session_links (token_hash, account_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (_hash(token), account_id, now, now + self.link_seconds),
            )
        return token

    def use_link(self, token: str) -> int:
        now = self.store.now()
        with self.store.database.begin(True) as con:
            row = con.execute(
                "SELECT account_id, expires_at, used_at FROM session_links WHERE token_hash = ?", (_hash(token),)
            ).fetchone()
            if row is None or row[2] is not None or int(row[1]) <= now:
                raise ApiError(410, "link_invalid_or_expired", "this sign-in link is not valid any more; ask for a new one")
            con.execute("UPDATE session_links SET used_at = ? WHERE token_hash = ?", (now, _hash(token)))
        return int(row[0])

    def browser_origin(self, request: Request) -> bool | None:
        """Where a request that would set a session cookie comes from. False: cross-site (Sec-Fetch-Site says
        so, or Origin, else Referer, names an origin that is not allowed). True: Origin, else Referer, names an
        allowed origin (the service's own or a configured frontend). None: no browser origin at all."""
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return False
        origin = request.headers.get("origin")
        if origin is None:
            referer = request.headers.get("referer")
            origin = origin_of(referer) if referer else None
        if origin is None:
            return None
        return origin in self.allowed_origins

    def set_cookie(self, response: Any, raw: str) -> None:
        response.set_cookie(
            COOKIE, raw, max_age=self.lifetime, httponly=True, secure=self.secure, samesite="lax", path="/"
        )

    def clear_cookie(self, response: Any) -> None:
        response.delete_cookie(COOKIE, path="/", httponly=True, secure=self.secure, samesite="lax")

    def principal(self, request: Request) -> KeyRow | None:
        """The account of the request's session cookie, as its wallet key, or None without a cookie. Raises
        401 for a cookie that is not a live session and 403 for a mutating request that fails the CSRF check."""
        raw = request.cookies.get(COOKIE)
        if not raw:
            return None
        session = self.find(raw)
        if session is None:
            raise ApiError(401, "session_expired", "the session has expired or was ended; sign in again")
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None and origin not in self.allowed_origins:
                raise ApiError(403, "origin_not_allowed", "this origin may not make cookie-authenticated changes")
            sent = request.headers.get(CSRF_HEADER, "")
            if not sent or not hmac.compare_digest(sent, session.csrf_token):
                raise ApiError(403, "csrf_token_missing", "send the session's CSRF token in the X-CSRF-Token header")
        with self.store.database.begin(False) as con:
            wallet = con.execute("SELECT wallet_key_id FROM accounts WHERE id = ?", (session.account_id,)).fetchone()
        key = self.store.get_key(int(wallet[0])) if wallet is not None and wallet[0] is not None else None
        if key is None:
            raise ApiError(401, "session_expired", "the session's account is gone; sign in again")
        request.state.session = session
        return key


def add_session_routes(
    app: FastAPI, *, sessions: Sessions, accounts: Accounts, store: Store, limit_ip: Callable[..., str], link_base: str,
) -> None:  # fmt: skip
    IpSubject = Annotated[str, Depends(limit_ip)]
    per_day = accounts.settings.per_ip_per_day

    @app.post("/v1/session/link", status_code=202, response_model=LinkSentOut)
    def send_link(body: SessionLinkIn, subject: IpSubject) -> dict[str, Any]:
        """Sends a sign-in link to an address that has an account. The same answer either way."""
        address = body.email.strip()
        if not EMAIL.fullmatch(address):
            raise ApiError(422, "bad_email", "that is not an email address")
        if not store.window_hit("session_link", subject, DAY, per_day * 4):
            raise ApiError(429, "sign_in_limit_reached", "too many sign-in links asked for from this address today",
                           retry_after=DAY - store.now() % DAY)  # fmt: skip
        # The account of this exact address (only the domain's case is ignored), and the link goes to the
        # address the account was verified with, never to the one in the request.
        with store.database.begin(False) as con:
            row = con.execute("SELECT id FROM accounts WHERE address_key = ?", (address_key(address),)).fetchone()
        recipient = contact_of(store, int(row[0])) if row is not None else None
        if row is not None and recipient is None:
            log(logger, "sign_in_not_sent", account_id=int(row[0]), reason="address_unreadable")
        if row is not None and recipient is not None:
            token = sessions.new_link(int(row[0]))
            link = f"{link_base}/signin?token={token}" if link_base else f"{accounts.settings.public_url}/v1/session/open?token={token}"
            text = f"Open this link to sign in:\n\n{link}\n\nIt works once, for {sessions.link_seconds // 60} minutes."
            try:
                accounts.mailer.send(Message(recipient, "Sign in", text, "sign_in", link))
            except MailError:
                raise ApiError(503, "mail_unavailable", "the sign-in email could not be sent; try again shortly") from None
        return {"status": "link_sent", "expires_in_seconds": sessions.link_seconds}

    @app.get("/v1/session/open", response_class=HTMLResponse, include_in_schema=False)
    def open_link(token: str, _: IpSubject) -> HTMLResponse:
        """Without a frontend: the page a sign-in link opens. It consumes nothing; its button does."""
        import html

        body = (
            '<h1>Sign in</h1><form method="post" action="/v1/session">'
            f'<input type="hidden" name="token" value="{html.escape(token[:200])}"><button type="submit">Sign in</button></form>'
        )
        return HTMLResponse(VERIFY_PAGE.format(body=body), headers=page_headers())

    @app.post("/v1/session", response_model=SessionOut)
    async def create_session(request: Request, _: IpSubject) -> Any:
        """Exchanges a sign-in token for a session cookie. JSON `{"token"}`, or the form of the sign-in page.
        Only from an allowed origin (Origin, else Referer): a cross-site request could otherwise log a browser
        into somebody else's account."""
        if sessions.browser_origin(request) is not True:
            raise ApiError(403, "cross_site_request", "sign in from this service or its frontend (Origin or Referer required)")
        form = request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded")
        raw = await request.body()
        try:
            if form:
                token = parse_qs(raw.decode("utf-8")).get("token", [""])[0]
            else:
                token = str(SessionIn.model_validate_json(raw or b"{}").token)
        except ValueError:
            raise ApiError(422, "invalid_request", "send the token from the sign-in link") from None
        if not token or len(token) > 200:
            raise ApiError(422, "invalid_request", "send the token from the sign-in link")
        account_id = sessions.use_link(token)
        cookie, session = sessions.start(account_id)
        content = {"account_id": account_id, "csrf_token": session.csrf_token, "expires_at": session.expires_at}
        response: Any = (
            HTMLResponse(VERIFY_PAGE.format(body="<h1>Signed in</h1><p>Open <code>/dashboard</code>.</p>"), headers=page_headers())
            if form
            else JSONResponse(content, headers={"Cache-Control": "no-store"})
        )
        sessions.set_cookie(response, cookie)
        return response

    @app.get("/v1/session", response_model=SessionOut)
    def current_session(request: Request) -> dict[str, Any]:
        """The session of the cookie, with its CSRF token (for a frontend that reloaded)."""
        raw = request.cookies.get(COOKIE)
        session = sessions.find(raw) if raw else None
        if session is None:
            raise ApiError(401, "no_session", "not signed in")
        return {"account_id": session.account_id, "csrf_token": session.csrf_token, "expires_at": session.expires_at}

    @app.delete("/v1/session", response_model=LoggedOut)
    def end_session(request: Request) -> Any:
        """Ends the session (logout). Needs the CSRF token like every cookie-authenticated change."""
        sessions.principal(request)
        raw = request.cookies.get(COOKIE)
        if raw:
            sessions.end(raw)
        response = JSONResponse({"status": "signed_out"})
        sessions.clear_cookie(response)
        return response
