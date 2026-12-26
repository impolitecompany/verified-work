"""Sign-in with Google and GitHub, against scripted providers. No network."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest
from account_harness import BASE, World, build, dev_signup
from fastapi.testclient import TestClient

from vw_service.config import ConfigError, SignupSettings
from vw_service.oauth import COOKIE as ATTEMPT
from vw_service.oauth import providers_from
from vw_service.sessions import COOKIE

SITE = "https://site.test"
SECRETS = {"google": "google-secret", "github": "github-secret"}


class Vendors:
    """Google and GitHub: one user each, and a code that works once with the verifier it was asked with."""

    def __init__(self) -> None:
        self.google: dict[str, Any] = {"sub": "g-1", "email": "ada@example.com", "email_verified": True}
        self.github_id = 7
        self.emails: list[dict[str, Any]] = [
            {"email": "old@example.com", "primary": False, "verified": True},
            {"email": "ada@example.com", "primary": True, "verified": True},
        ]
        self.challenge = ""
        self.down = False
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectTimeout("slow", request=request)
        where = f"{request.url.host}{request.url.path}"
        if where in ("oauth2.googleapis.com/token", "github.com/login/oauth/access_token"):
            name = "google" if "google" in where else "github"
            form = dict(parse_qsl(request.content.decode()))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
            assert form["client_secret"] == SECRETS[name] and form["redirect_uri"] == f"{BASE}/v1/session/{name}/callback"
            if form["code"] != "good" or challenge != self.challenge:
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json={"access_token": "vendor-token"})
        assert request.headers["authorization"] == "Bearer vendor-token"
        answers: dict[str, Any] = {
            "openidconnect.googleapis.com/v1/userinfo": self.google,
            "api.github.com/user": {"id": self.github_id, "email": "public@evil.example"},
            "api.github.com/user/emails": self.emails,
        }
        return httpx.Response(200, json=answers[where])


@pytest.fixture
def vendors(monkeypatch: pytest.MonkeyPatch) -> Vendors:
    for name, secret in SECRETS.items():
        monkeypatch.setenv(f"VW_{name.upper()}_CLIENT_SECRET", secret)
    return Vendors()


def world_with(tmp_path: Path, vendors: Vendors, **changes: Any) -> World:
    signup = dev_signup(**({"per_ip_per_day": 50, "frontend_url": SITE, "google_client_id": "gid", "github_client_id": "hid"} | changes))
    return build(tmp_path, signup=signup, oauth=httpx.MockTransport(vendors))


def browser_of(world: World) -> TestClient:
    return TestClient(world.app, base_url=BASE, follow_redirects=False)


def begin(browser: TestClient, vendors: Vendors, name: str, next: str = "") -> str:
    sent = browser.get(f"/v1/session/{name}", params={"next": next})
    assert sent.status_code == 303, sent.text
    query = parse_qs(urlsplit(sent.headers["location"]).query)
    assert query["redirect_uri"] == [f"{BASE}/v1/session/{name}/callback"] and query["code_challenge_method"] == ["S256"]
    vendors.challenge = query["code_challenge"][0]
    return query["state"][0]


def sign_in(browser: TestClient, vendors: Vendors, name: str, next: str = "") -> str:
    state = begin(browser, vendors, name, next)
    back = browser.get(f"/v1/session/{name}/callback", params={"code": "good", "state": state})
    assert back.status_code == 303, back.text
    return str(back.headers["location"])


@pytest.mark.parametrize("name", ["google", "github"])
def test_a_new_user_gets_an_account_the_trial_and_a_session_but_no_unseen_key(tmp_path: Path, vendors: Vendors, name: str) -> None:
    world = world_with(tmp_path, vendors)
    browser = browser_of(world)
    assert sign_in(browser, vendors, name) == f"{SITE}/app/keys"
    session = browser.get("/v1/session").json()
    keys = browser.get("/v1/keys").json()
    assert keys["account_id"] == session["account_id"] and [k["revoked"] for k in keys["keys"]] == [True]
    made = browser.post("/v1/keys", json={"label": "laptop"}, headers={"X-CSRF-Token": session["csrf_token"]}).json()
    auth = {"Authorization": f"Bearer {made['api_key']}"}
    row = world.store.find_key(made["api_key"])
    assert row is not None and row.balance_micro == world.settings.signup.trial_credit_micro
    assert browser_of(world).get("/v1/keys", headers=auth).status_code == 200
    # Coming back is a plain sign-in to where the visitor was going.
    assert sign_in(browser_of(world), vendors, name, "/app/credit") == f"{SITE}/app/credit"


def test_every_way_in_reaches_the_one_account_of_an_address(tmp_path: Path, vendors: Vendors) -> None:
    world = world_with(tmp_path, vendors)
    owner = world.sign_up("ada@example.com")
    for name in ("google", "github"):
        browser = browser_of(world)
        assert sign_in(browser, vendors, name) == f"{SITE}/app"
        assert browser.get("/v1/session").json()["account_id"] == owner["account_id"]
        assert len(browser.get("/v1/keys").json()["keys"]) == 1
    # From now on the provider's id decides, not the address.
    vendors.google["email"] = "moved@example.com"
    browser = browser_of(world)
    sign_in(browser, vendors, "google")
    assert browser.get("/v1/session").json()["account_id"] == owner["account_id"]


def test_another_form_of_an_address_is_another_account_without_a_trial(tmp_path: Path, vendors: Vendors) -> None:
    world = world_with(tmp_path, vendors)
    owner = world.sign_up("ada@example.com")
    vendors.google["email"] = "ada+two@example.com"
    browser = browser_of(world)
    sign_in(browser, vendors, "google")
    session = browser.get("/v1/session").json()
    assert session["account_id"] != owner["account_id"]
    made = browser.post("/v1/keys", json={}, headers={"X-CSRF-Token": session["csrf_token"]}).json()
    row = world.store.find_key(made["api_key"])
    assert row is not None and row.balance_micro == 0


def refused(browser: TestClient, response: httpx.Response, problem: str) -> None:
    assert response.status_code == 303 and response.headers["location"] == f"{SITE}/signin?problem={problem}"
    assert COOKIE not in browser.cookies and browser.get("/v1/session").status_code == 401


def test_only_a_verified_address_is_accepted(tmp_path: Path, vendors: Vendors) -> None:
    world = world_with(tmp_path, vendors)
    world.sign_up("ada@example.com")
    for unverified in (False, "true", None):
        vendors.google["email_verified"] = unverified
        browser = browser_of(world)
        state = begin(browser, vendors, "google")
        refused(browser, browser.get("/v1/session/google/callback", params={"code": "good", "state": state}), "email_not_verified")
    vendors.emails[1]["verified"] = False
    browser = browser_of(world)
    state = begin(browser, vendors, "github")
    refused(browser, browser.get("/v1/session/github/callback", params={"code": "good", "state": state}), "email_not_verified")


def test_a_callback_works_only_in_the_browser_that_started_it(tmp_path: Path, vendors: Vendors) -> None:
    world = world_with(tmp_path, vendors)
    attacker, victim = browser_of(world), browser_of(world)
    state = begin(attacker, vendors, "google")
    params = {"code": "good", "state": state}
    refused(victim, victim.get("/v1/session/google/callback", params=params), "sign_in_expired")
    begin(victim, vendors, "google")
    refused(victim, victim.get("/v1/session/google/callback", params=params), "sign_in_expired")
    # Nor with no state, garbage in the cookie, or the other provider's attempt.
    refused(victim, victim.get("/v1/session/google/callback", params={"code": "good"}), "sign_in_expired")
    victim.cookies.clear()
    victim.cookies.set(ATTEMPT, "not-an-attempt")
    refused(victim, victim.get("/v1/session/google/callback", params=params), "sign_in_expired")
    crossed = browser_of(world)
    state = begin(crossed, vendors, "github")
    refused(crossed, crossed.get("/v1/session/google/callback", params={"code": "good", "state": state}), "sign_in_expired")
    assert vendors.requests == []
    # An attempt is used up by its first callback.
    browser = browser_of(world)
    state = begin(browser, vendors, "google")
    assert browser.get("/v1/session/google/callback", params={"code": "good", "state": state}).headers["location"] == f"{SITE}/app/keys"
    assert ATTEMPT not in browser.cookies


def test_failures_return_to_the_sign_in_page(tmp_path: Path, vendors: Vendors) -> None:
    world = world_with(tmp_path, vendors, per_ip_per_day=1)
    for params, problem in (({"error": "access_denied"}, "sign_in_cancelled"), ({"code": "bad"}, "sign_in_failed")):
        browser = browser_of(world)
        state = begin(browser, vendors, "github")
        refused(browser, browser.get("/v1/session/github/callback", params=params | {"state": state}), problem)
    vendors.down = True
    browser = browser_of(world)
    state = begin(browser, vendors, "google")
    refused(browser, browser.get("/v1/session/google/callback", params={"code": "good", "state": state}), "sign_in_failed")
    vendors.down = False
    # New accounts obey the signup rules; the limit does not stop somebody who has an account.
    vendors.google = {"sub": "g-2", "email": "x@mailinator.com", "email_verified": True}
    assert sign_in(browser_of(world), vendors, "google") == f"{SITE}/signin?problem=email_not_accepted"
    vendors.google = {"sub": "g-3", "email": "grace@example.com", "email_verified": True}
    assert sign_in(browser_of(world), vendors, "google") == f"{SITE}/app/keys"
    assert sign_in(browser_of(world), vendors, "github") == f"{SITE}/signin?problem=signup_limit_reached"
    assert sign_in(browser_of(world), vendors, "google") == f"{SITE}/app"


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/app/../x", "/app@evil.example", "/app\n", "/apple", "/app?x=1"])
def test_only_a_page_of_the_app_can_be_the_way_back(tmp_path: Path, vendors: Vendors, target: str) -> None:
    world = world_with(tmp_path, vendors)
    world.sign_up("ada@example.com")
    assert sign_in(browser_of(world), vendors, "google", target) == f"{SITE}/app"


def test_a_provider_needs_its_id_and_its_secret(tmp_path: Path, vendors: Vendors) -> None:
    world = world_with(tmp_path, vendors, github_client_id="")
    assert browser_of(world).get("/v1/session/github").status_code == 404
    assert browser_of(world).get("/v1/session/other").status_code == 404
    with pytest.raises(ConfigError, match="VW_GOOGLE_CLIENT_SECRET"):
        providers_from(SignupSettings(google_client_id="gid"), {})
