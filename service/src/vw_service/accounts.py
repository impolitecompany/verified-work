"""Self-service accounts: signup by email, a verification link, an API key shown once, the trial credit.

- `POST /v1/signup` takes an address and sends a verification link through the `Mailer`. The answer is the
  same whether or not the address already has an account.
- The link opens a page with one button (`GET /v1/signup/verify`); pressing it (`POST /v1/signup/verify`)
  creates the account and an API key, shown once, and grants the trial credit. A GET never consumes a link,
  so a mail scanner that fetches it does no harm.
- An account is identified by its exact address, with only the domain lower-cased (`address_key`). Verifying
  the exact address of an existing account adds a new key to that account (this is also how a lost key is
  replaced). Sign-in links are looked up the same way and always sent to the account's stored address.
- One trial per person: a second check uses the address lower-cased and without its `+tag` (`email_key`),
  for the trial only. Verifying a different exact address that normalises to an existing account's (another
  `+tag`, other letter case) never touches that account: it creates a separate account, which gets no trial
  credit (`trial: "not_eligible"`, with the reason in `trial_reason`). The account keeps the address as it was
  given, sealed at rest when a data key is configured.
- Limits: signups per requesting address per UTC day, links that expire, a daily total of trial credit
  granted (past it an account is still created, without its trial, which a later verification of the same
  address may still receive) and a daily total of trial credit spent (enforced at each debit), and a
  denylist of disposable email domains.
- An account holds several keys and one balance. Keys are created and revoked with the account's own key.

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import hashlib
import html
import logging
import re
import secrets
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .config import ConfigError, SignupSettings, micro_to_usd_str
from .db import add_missing_columns
from .errors import ApiError
from .logs import log
from .mailer import Mailer, MailError, Message
from .store import DAY, KeyRow, Store
from .token_vault import TokenCipher, is_sealed

logger = logging.getLogger("vw_service")

SCHEMA = """
CREATE TABLE IF NOT EXISTS signups (
    token_hash TEXT PRIMARY KEY,
    email_key TEXT NOT NULL,
    address_key TEXT,
    contact TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    used_at BIGINT
);
CREATE TABLE IF NOT EXISTS trial_grants (
    email_key TEXT PRIMARY KEY,
    account_id BIGINT NOT NULL,
    amount_micro BIGINT NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS identities (
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    account_id BIGINT NOT NULL,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (provider, subject)
);
CREATE UNIQUE INDEX IF NOT EXISTS accounts_address ON accounts(address_key);
CREATE INDEX IF NOT EXISTS accounts_email ON accounts(email_key)
"""
MIGRATIONS = (("signups", "address_key", "TEXT"),)
EMAIL = re.compile(r"^[^@\s]{1,64}@([A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}$")
_CIPHERS: dict[int, TokenCipher | None] = {}  # database identity -> the cipher contacts are sealed with


def normalise(address: str) -> str:
    """For the one-trial-per-address check only: lower case, and the local part without its `+tag`."""
    local, _, domain = address.strip().lower().partition("@")
    return f"{local.split('+', 1)[0]}@{domain}"


def email_key(address: str) -> str:
    """The normalised address, hashed: for the one-trial-per-person check only, never to find an account."""
    return hashlib.sha256(("email:" + normalise(address)).encode()).hexdigest()


def exact(address: str) -> str:
    """The address as given, with only the domain lower-cased."""
    local, _, domain = address.strip().rpartition("@")
    return f"{local}@{domain.lower()}"


def address_key(address: str) -> str:
    """The exact address, hashed: what accounts are found by, for verification and sign-in."""
    return hashlib.sha256(("address:" + exact(address)).encode()).hexdigest()


NOT_ELIGIBLE = (
    "another account already exists for a different form of this address (another +tag or other letter case); "
    "this is a separate account and gets no trial credit"
)


def load_denylist(path: str) -> frozenset[str]:
    """Blocked domains, one per line (`#` starts a comment). Empty `path`: the list shipped with the package."""
    try:
        text = Path(path).read_text(encoding="utf-8") if path else (
            resources.files("vw_service").joinpath("data/disposable_domains.txt").read_text(encoding="utf-8")
        )  # fmt: skip
    except OSError as error:
        raise ConfigError(f"VW_SIGNUP_DENYLIST_FILE: {error}") from None
    return frozenset(line.split("#", 1)[0].strip().lower() for line in text.splitlines() if line.split("#", 1)[0].strip())


def blocked(address: str, denylist: frozenset[str]) -> bool:
    domain = address.rsplit("@", 1)[-1].lower()
    parts = domain.split(".")
    return any(".".join(parts[i:]) in denylist for i in range(len(parts) - 1))


def contact_of(store: Store, account_id: int) -> str | None:
    """The address of an account, unsealed; None when it is sealed and no data key is configured."""
    with store.database.begin(False) as con:
        row = con.execute("SELECT contact FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        return None
    text = str(row[0])
    if not is_sealed(text):
        return text
    cipher = _CIPHERS.get(id(store.database))
    return None if cipher is None else cipher.open(text, f"account:{account_id}")


class SignupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)


class KeyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(default="", max_length=80)


class Accounts:
    def __init__(self, settings: SignupSettings, store: Store, mailer: Mailer, cipher: TokenCipher | None) -> None:
        self.settings, self.store, self.mailer, self.cipher = settings, store, mailer, cipher
        self.denylist = load_denylist(settings.denylist_path)
        _CIPHERS[id(store.database)] = cipher
        with store.database.begin(True) as con:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)
        add_missing_columns(store.database, MIGRATIONS)

    def _seal(self, address: str, context: str) -> str:
        return self.cipher.seal(address, context) if self.cipher is not None else address

    def start(self, address: str) -> str:
        """Stores a pending signup and returns its token (sent by mail, never stored: only its hash is)."""
        token = secrets.token_urlsafe(32)
        now = self.store.now()
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.store.database.begin(True) as con:
            con.execute("DELETE FROM signups WHERE expires_at < ?", (now - DAY,))
            con.execute(
                "INSERT INTO signups (token_hash, email_key, address_key, contact, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    token_hash, email_key(address), address_key(address), self._seal(address, f"signup:{token_hash}"),
                    now, now + self.settings.link_seconds,
                ),
            )
        return token

    def verify(self, token: str) -> dict[str, Any]:
        """Consumes a link: the account (created if new), a new key, and the trial credit if it is due.
        One transaction, so a link is used once and a trial granted once, however many requests race."""
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        now = self.store.now()
        with self.store.database.begin(True) as con:
            row = con.execute(
                "SELECT email_key, contact, expires_at, used_at, address_key FROM signups WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if row is None or row[3] is not None or int(row[2]) <= now:
                raise ApiError(410, "link_invalid_or_expired", "this verification link is not valid any more; sign up again")
            con.execute("UPDATE signups SET used_at = ? WHERE token_hash = ?", (now, token_hash))
            key_of_email, contact = str(row[0]), str(row[1])
            if is_sealed(contact):
                if self.cipher is None:
                    raise ApiError(503, "signup_storage_off", "the service cannot read this signup: its data key is not configured")
                contact = self.cipher.open(contact, f"signup:{token_hash}")
            key_of_address = str(row[4]) if row[4] is not None else address_key(contact)
            account = con.execute("SELECT id FROM accounts WHERE address_key = ?", (key_of_address,)).fetchone()
            created = account is None
            variant = False
            if created:
                account_id, variant = self._create_in(con, key_of_email, key_of_address, contact)
            else:
                account_id = int(account[0])
                active = con.execute(
                    "SELECT COUNT(*) FROM keys WHERE account_id = ? AND revoked_at IS NULL", (account_id,)
                ).fetchone()
                if int(active[0]) >= self.settings.keys_per_account:
                    raise ApiError(409, "too_many_keys", "this account holds the most keys it may; revoke one first")
            key_id, raw_key = self.store.create_key_in(con, "signup", account_id)
            if created:
                con.execute("UPDATE accounts SET wallet_key_id = ? WHERE id = ?", (key_id, account_id))
            trial = "not_eligible" if variant else self._grant_trial(con, key_of_email, account_id, key_id)
        log(logger, "account_verified", account_id=account_id, key_id=key_id, new_account=created, trial=trial)
        current = self.store.get_key(key_id)
        assert current is not None
        return {
            "account_id": account_id,
            "key_id": key_id,
            "api_key": raw_key,
            "new_account": created,
            "trial": trial,
            "trial_credit": self.settings.trial_credit_micro if trial == "granted" else 0,
            "trial_reason": NOT_ELIGIBLE if trial == "not_eligible" else None,
            "balance": current.balance_micro,
            "balance_usd": micro_to_usd_str(current.balance_micro),
            "notice": "Store the key now: only its hash is kept and it cannot be shown again.",
        }

    def _create_in(self, con: Any, key_of_email: str, key_of_address: str, contact: str) -> tuple[int, bool]:
        """A new account: (its id, whether another account has another form of the same address: this one stays
        separate, without a trial)."""
        variant = con.execute(
            "SELECT 1 FROM accounts WHERE email_key = ? AND address_key != ?", (key_of_email, key_of_address)
        ).fetchone() is not None  # fmt: skip
        account_id = int(con.execute(
            "INSERT INTO accounts (email_key, address_key, contact, created_at) VALUES (?, ?, '', ?) RETURNING id",
            (key_of_email, key_of_address, self.store.now()),
        ).fetchone()[0])  # fmt: skip
        con.execute("UPDATE accounts SET contact = ? WHERE id = ?", (self._seal(contact, f"account:{account_id}"), account_id))
        return account_id, variant

    def _find_identity_in(self, con: Any, provider: str, subject: str, address: str) -> int | None:
        row = con.execute("SELECT account_id FROM identities WHERE provider = ? AND subject = ?", (provider, subject)).fetchone()
        if row is not None:
            return int(row[0])
        row = con.execute("SELECT id FROM accounts WHERE address_key = ?", (address_key(address),)).fetchone()
        if row is None:
            return None
        self._link_in(con, provider, subject, int(row[0]))
        return int(row[0])

    def _link_in(self, con: Any, provider: str, subject: str, account_id: int) -> None:
        con.execute(
            "INSERT INTO identities (provider, subject, account_id, created_at) VALUES (?, ?, ?, ?)",
            (provider, subject, account_id, self.store.now()),
        )

    def find_identity(self, provider: str, subject: str, address: str) -> int | None:
        """The account a provider's user signs in to: the one linked to their id, else the one of their verified
        address, which is linked now. None when there is neither."""
        with self.store.database.begin(True) as con:
            return self._find_identity_in(con, provider, subject, address)

    def open_with_identity(self, provider: str, subject: str, address: str) -> tuple[int, bool]:
        """`find_identity`, creating the account (with its trial credit, if due) when there is none. Returns
        (account id, whether it is new). Nobody sees the new account's first key, so it is revoked at once: it
        only holds the balance, and the owner makes keys from the dashboard."""
        with self.store.database.begin(True) as con:
            found = self._find_identity_in(con, provider, subject, address)
            if found is not None:
                return found, False
            key_of_email = email_key(address)
            account_id, variant = self._create_in(con, key_of_email, address_key(address), exact(address))
            key_id, _ = self.store.create_key_in(con, f"{provider} sign-up", account_id)
            con.execute("UPDATE keys SET revoked_at = ? WHERE id = ?", (self.store.now(), key_id))
            con.execute("UPDATE accounts SET wallet_key_id = ? WHERE id = ?", (key_id, account_id))
            self._link_in(con, provider, subject, account_id)
            trial = "not_eligible" if variant else self._grant_trial(con, key_of_email, account_id, key_id)
        log(logger, "account_verified", account_id=account_id, key_id=key_id, new_account=True, trial=trial)
        return account_id, True

    def _grant_trial(self, con: Any, key_of_email: str, account_id: int, key_id: int) -> str:
        amount = self.settings.trial_credit_micro
        if amount <= 0:
            return "off"
        if con.execute("SELECT 1 FROM trial_grants WHERE email_key = ?", (key_of_email,)).fetchone() is not None:
            return "already_used"
        now = self.store.now()
        today = con.execute(
            "SELECT COALESCE(SUM(amount_micro), 0) FROM trial_grants WHERE created_at >= ?", (now - now % DAY,)
        ).fetchone()
        if int(today[0]) + amount > self.settings.daily_trial_grant_micro:
            return "paused_today"
        con.execute(
            "INSERT INTO trial_grants (email_key, account_id, amount_micro, created_at) VALUES (?, ?, ?, ?)",
            (key_of_email, account_id, amount, now),
        )
        self.store.credit_in(con, key_id, amount, f"trial:{account_id}", funding="trial")
        return "granted"


VERIFY_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Verify your address</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem;color:#111}}
button{{font:inherit;padding:.5rem 1rem}}code{{background:#f2f2f2;padding:.1rem .3rem;word-break:break-all}}</style>
</head><body>{body}</body></html>"""


class SignupSentOut(BaseModel):
    status: str = Field(description="'verification_sent'")
    expires_in_seconds: int


class VerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=200)


class VerifiedOut(BaseModel):
    account_id: int
    key_id: int
    api_key: str = Field(description="shown once; only its hash is kept")
    new_account: bool
    trial: str = Field(
        description="granted, already_used (one trial per address), not_eligible (a separate account for another form "
        "of an address that already has one), paused_today (the daily total is reached) or off"
    )
    trial_credit: int = Field(description="micro-dollars granted now")
    trial_reason: str | None = Field(default=None, description="why no trial credit was granted, when not obvious")
    balance: int
    balance_usd: str
    notice: str
    csrf_token: str | None = Field(
        default=None,
        description="the session started by the verification (only for a browser request from an allowed origin): "
        "send as X-CSRF-Token on cookie-authenticated changes",
    )
    session_expires_at: int | None = None


class KeyOut(BaseModel):
    key_id: int
    label: str
    created_at: int
    revoked: bool
    this_key: bool = Field(description="the key that authenticated this request")


class KeysOut(BaseModel):
    account_id: int
    keys: list[KeyOut]


class KeyCreatedOut(BaseModel):
    key_id: int
    api_key: str = Field(description="shown once")
    notice: str


class KeyRevokedOut(BaseModel):
    key_id: int
    revoked: bool


def add_account_routes(
    app: FastAPI,
    *,
    accounts: Accounts,
    store: Store,
    limit_ip: Callable[..., str],
    require_account: Callable[..., KeyRow],
    start_session: Callable[[int], tuple[Callable[[Any], None], dict[str, Any]]],
    browser_origin: Callable[[Request], bool | None],
) -> None:
    """`require_account`: an API key or a session. `start_session(account_id)` starts a session and returns
    the function that sets its cookie on a response, and `csrf_token` and `session_expires_at`.
    `browser_origin(request)`: True for a same-site request from an allowed origin, False for a cross-site
    one, None when the request carries no browser origin at all (a script)."""
    settings = accounts.settings
    IpSubject = Annotated[str, Depends(limit_ip)]
    Account = Annotated[KeyRow, Depends(require_account)]

    def enabled() -> None:
        if not settings.enabled:
            raise ApiError(404, "signup_off", "self-service signup is not offered here; ask the operator for a key")

    @app.post("/v1/signup", status_code=202, response_model=SignupSentOut)
    def signup(body: SignupIn, subject: IpSubject) -> dict[str, Any]:
        """Sends a verification link. The same answer whether or not the address already has an account."""
        enabled()
        address = body.email.strip()
        if not EMAIL.fullmatch(address):
            raise ApiError(422, "bad_email", "that is not an email address")
        if blocked(address, accounts.denylist):
            raise ApiError(422, "email_not_accepted", "addresses at this domain are not accepted; use a permanent address")
        if not store.window_hit("signup", subject, DAY, settings.per_ip_per_day):
            raise ApiError(
                429, "signup_limit_reached", f"at most {settings.per_ip_per_day} signups per address per day",
                retry_after=DAY - store.now() % DAY,
            )  # fmt: skip
        token = accounts.start(address)
        link = (
            f"{settings.frontend_url}/verify?token={token}" if settings.frontend_url
            else f"{settings.public_url}/v1/signup/verify?token={token}"
        )  # fmt: skip
        minutes = settings.link_seconds // 60
        text = (
            f"Open this link to create your API key and receive your trial credit:\n\n{link}\n\n"
            f"It works once, for {minutes} minutes. If you did not ask for it, ignore this message."
        )
        try:
            accounts.mailer.send(Message(address, "Verify your address", text, "verify", link))
        except MailError:
            raise ApiError(503, "mail_unavailable", "the verification email could not be sent; try again shortly") from None
        log(logger, "signup_started")
        return {"status": "verification_sent", "expires_in_seconds": settings.link_seconds}

    @app.get("/v1/signup/verify", response_class=HTMLResponse, include_in_schema=False)
    def verify_page(token: Annotated[str, Query(max_length=200)], _: IpSubject) -> HTMLResponse:
        """The page the link opens without a frontend. It consumes nothing; its button does."""
        enabled()
        body = (
            "<h1>Verify your address</h1><p>Press the button to create your API key. The key is shown once.</p>"
            f'<form method="post" action="/v1/signup/verify"><input type="hidden" name="token" value="{html.escape(token)}">'
            "<button type=\"submit\">Create my API key</button></form>"
        )
        return HTMLResponse(VERIFY_PAGE.format(body=body), headers=page_headers())

    @app.post(
        "/v1/signup/verify", status_code=201, response_model=VerifiedOut,
        openapi_extra={"requestBody": {"content": {"application/json": {"schema": VerifyIn.model_json_schema()}}, "required": True}},
    )  # fmt: skip
    async def verify(request: Request, _: IpSubject) -> Any:
        """Consumes the link: the account, a new API key (shown once), the trial credit if due, and a session
        cookie. JSON `{"token"}`, or the form of the verification page (which gets a page back)."""
        enabled()
        # Login CSRF: a cross-site request could log the victim's browser into somebody else's account. It is
        # refused before the link is consumed; a request with no browser origin (a script) gets its key but no
        # session cookie.
        origin = browser_origin(request)
        if origin is False:
            raise ApiError(403, "cross_site_request", "verification must be submitted from this service or its frontend")
        form = request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded")
        raw = await request.body()
        try:
            token = parse_qs(raw.decode("utf-8")).get("token", [""])[0] if form else VerifyIn.model_validate_json(raw or b"{}").token
        except ValueError:
            raise ApiError(422, "invalid_request", "send the token from the verification link") from None
        if not token or len(token) > 200:
            raise ApiError(422, "invalid_request", "send the token from the verification link")
        result = accounts.verify(token)
        set_cookie: Callable[[Any], None] | None = None
        session: dict[str, Any] = {}
        if origin is True:
            set_cookie, session = start_session(int(result["account_id"]))
        response: Any
        if not form:
            response = JSONResponse(result | session, status_code=201, headers={"Cache-Control": "no-store"})
        else:
            reason = result["trial_reason"] or "this address has had its trial, or today's trial allowance is used up"
            trial = (
                f"<p>Trial credit: {micro_to_usd_str(result['trial_credit'])} USD.</p>" if result["trial"] == "granted"
                else f"<p>No trial credit was added: {html.escape(reason)}.</p>"
            )  # fmt: skip
            body = (
                "<h1>Your API key</h1><p>Store it now. It is shown this once and cannot be shown again.</p>"
                f"<p><code>{html.escape(result['api_key'])}</code></p>{trial}"
                "<p>Send it as <code>Authorization: Bearer &lt;key&gt;</code>. Your dashboard is at <code>/dashboard</code>.</p>"
            )
            response = HTMLResponse(VERIFY_PAGE.format(body=body), status_code=201, headers=page_headers())
        if set_cookie is not None:
            set_cookie(response)
        return response

    def account_of(key: KeyRow) -> int:
        if key.account_id is None:
            raise ApiError(409, "no_account", "this key was made by the operator and belongs to no account")
        return key.account_id

    def this_key(request: Request) -> int | None:
        return None if getattr(request.state, "session", None) is not None else getattr(request.state, "key_id", None)

    @app.get("/v1/keys", response_model=KeysOut)
    def list_keys(request: Request, key: Account) -> dict[str, Any]:
        """The account's keys (API key or session)."""
        account_id = account_of(key)
        current = this_key(request)
        return {
            "account_id": account_id,
            "keys": [
                {"key_id": row.id, "label": row.label, "created_at": row.created_at, "revoked": revoked, "this_key": row.id == current}
                for row, revoked in store.list_keys(account_id)
            ],
        }

    @app.post("/v1/keys", status_code=201, response_model=KeyCreatedOut)
    def create_key(body: KeyIn, key: Account) -> dict[str, Any]:
        """A new key on the account, shown once (API key or session with its CSRF token)."""
        account_id = account_of(key)
        active = sum(1 for _, revoked in store.list_keys(account_id) if not revoked)
        if active >= settings.keys_per_account:
            raise ApiError(409, "too_many_keys", "this account holds the most keys it may; revoke one first")
        key_id, raw_key = store.create_key(body.label or "api", account_id)
        log(logger, "key_created", account_id=account_id, key_id=key_id)
        return {"key_id": key_id, "api_key": raw_key, "notice": "Store the key now: it cannot be shown again."}

    @app.delete("/v1/keys/{key_id}", response_model=KeyRevokedOut)
    def revoke_key(key_id: int, key: Account) -> dict[str, Any]:
        """Revokes one of the account's keys; the last active key cannot be revoked."""
        account_id = account_of(key)
        keys = {row.id: revoked for row, revoked in store.list_keys(account_id)}
        if key_id not in keys:
            raise ApiError(404, "not_found", "no such key in this account")
        if not keys[key_id] and sum(1 for revoked in keys.values() if not revoked) == 1:
            raise ApiError(409, "last_key", "this is the account's last active key; create another before revoking it")
        store.revoke_key(key_id)
        log(logger, "key_revoked", account_id=account_id, key_id=key_id)
        return {"key_id": key_id, "revoked": True}


def page_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
