"""A service with signup, per-job billing and shadow jobs on scripted models, a clock the test moves, and the
development mailer so the links can be read back. No test using it makes a network call."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from conftest import FakeProviders, database_url_for_test
from fastapi.testclient import TestClient

from vw_service.app import create_app
from vw_service.checked import Runner
from vw_service.config import BillingSettings, Settings, ShadowSettings, SignupSettings
from vw_service.mailer import LogMailer
from vw_service.store import Store
from vw_service.token_vault import TokenCipher

DATA_KEY = TokenCipher(bytes(range(32)))
BASE = "https://svc.test"
START = 1_800_000_000.0  # 2027-01-15 08:00 UTC
SAME_SITE = {"Origin": BASE}  # what a browser sends from the service's own pages
PRICE = 20_000  # micro-dollars per job (0.02 USD)


def dev_signup(**changes: Any) -> SignupSettings:
    return replace(SignupSettings(mailer="log", dev_mode=True, public_url=BASE), **changes)


@dataclass
class World:
    client: TestClient
    store: Store
    settings: Settings
    providers: FakeProviders
    clock: list[float]
    app: Any

    @property
    def mailer(self) -> LogMailer:
        mailer: LogMailer = self.app.state.mailer
        return mailer

    def advance(self, seconds: float) -> None:
        self.clock[0] += seconds

    # ---- accounts --------------------------------------------------------------------------

    def link_token(self, kind: str = "verify") -> str:
        message = [m for m in self.mailer.sent if m.kind == kind][-1]
        assert message.link is not None
        return parse_qs(urlsplit(message.link).query)["token"][0]

    def sign_up(self, email: str) -> dict[str, Any]:
        """Signup and verification; returns the verification answer with `auth` headers for the new key."""
        started = self.client.post("/v1/signup", json={"email": email})
        assert started.status_code == 202, started.text
        verified = self.client.post("/v1/signup/verify", json={"token": self.link_token()}, headers=SAME_SITE)
        assert verified.status_code == 201, verified.text
        body: dict[str, Any] = verified.json()
        return body | {"auth": {"Authorization": f"Bearer {body['api_key']}"}}

    def operator_key(self, paid: int = 0) -> tuple[int, dict[str, str]]:
        key_id, raw = self.store.create_key("operator-made")
        if paid:
            self.store.credit(key_id, paid, "test", funding="paid")
        return key_id, {"Authorization": f"Bearer {raw}"}

    # ---- shadow jobs -----------------------------------------------------------------------

    def wait_shadow(self, shadow_id: str, auth: dict[str, str], timeout: float = 20.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            body: dict[str, Any] = self.client.get(f"/v1/shadow/{shadow_id}", headers=auth).json()
            if body.get("status") not in ("queued", "running") or time.monotonic() > deadline:
                return body
            time.sleep(0.01)


def build(
    tmp_path: Path,
    *,
    signup: SignupSettings | None = None,
    billing: BillingSettings | None = None,
    shadow: ShadowSettings | None = None,
    cipher: TokenCipher | None = DATA_KEY,
    runner: Runner | None = None,
    providers: FakeProviders | None = None,
    oauth: Any = None,
    stripe: Any = None,
    **overrides: Any,
) -> World:
    clock = [START]
    settings = replace(
        Settings(db_path=str(tmp_path / "accounts.sqlite3"), database_url=database_url_for_test()),
        signup=signup or dev_signup(per_ip_per_day=50),
        billing=billing or BillingSettings(mode="per_job", job_price_micro=PRICE),
        shadow=shadow or ShadowSettings(),
        **overrides,
    )
    store = Store(settings.database, clock=lambda: clock[0])
    providers = providers or FakeProviders()
    app = create_app(
        settings, providers=providers, store=store, rng=random.Random(0), data_cipher=cipher, runner=runner, benchmark=None,
        oauth_transport=oauth, stripe_transport=stripe,
    )
    return World(TestClient(app, base_url=BASE), store, settings, providers, clock, app)
