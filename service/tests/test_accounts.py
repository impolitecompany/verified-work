"""Self-service signup, trial credit, account keys, browser sessions, CSRF, CORS and the mailers. Offline: the
development mailer keeps the links in memory and the HTTP mailer gets a scripted transport."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from account_harness import BASE, DATA_KEY, SAME_SITE, build, dev_signup
from fastapi.testclient import TestClient

from vw_service.accounts import email_key, normalise
from vw_service.app import create_app
from vw_service.config import ConfigError, Settings, SignupSettings
from vw_service.mailer import HttpMailer, MailError, Message, NullMailer, SesMailer, mailer_from
from vw_service.sessions import COOKIE
from vw_service.store import DAY

# ---- the mailer is configured, or signup is off --------------------------------------------------


def test_the_service_refuses_to_start_with_the_log_mailer_outside_development(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The log mailer writes links (bearer tokens) to the log: only with VW_DEV_MODE=1.
    monkeypatch.setenv("VW_DB_PATH", str(tmp_path / "dev.sqlite3"))
    monkeypatch.setenv("VW_MAILER", "log")
    monkeypatch.delenv("VW_DEV_MODE", raising=False)
    with pytest.raises(ConfigError, match="VW_DEV_MODE"):
        create_app()
    with pytest.raises(ConfigError, match="VW_DEV_MODE"):
        SignupSettings(mailer="log")
    monkeypatch.setenv("VW_DEV_MODE", "1")
    assert Settings.from_env({"VW_MAILER": "log", "VW_DEV_MODE": "1"}).signup.enabled


def test_signup_and_sign_in_are_off_until_a_mailer_is_configured(tmp_path: Path) -> None:
    settings = Settings.from_env({"VW_DB_PATH": str(tmp_path / "off.sqlite3")})
    assert settings.signup.mailer == "none" and not settings.signup.enabled
    assert isinstance(mailer_from(settings.signup), NullMailer)
    client = TestClient(create_app(settings, providers=None, data_cipher=DATA_KEY, benchmark=None), base_url=BASE)
    refused = client.post("/v1/signup", json={"email": "ada@example.com"})
    assert refused.status_code == 404 and refused.json()["error"]["code"] == "signup_off"
    assert client.post("/v1/session/link", json={"email": "ada@example.com"}).status_code in (404, 405)


def test_the_http_mailer_posts_json_with_its_key_and_fails_loudly() -> None:
    sent: list[tuple[str, dict[str, object], dict[str, str]]] = []

    def transport(url: str, body: bytes, headers: object) -> int:
        sent.append((url, json.loads(body), dict(headers)))  # type: ignore[call-overload]
        return 202

    mailer = HttpMailer("https://mail.example/send", "mk_secret", "noreply@example.com", transport=transport)
    mailer.send(Message("ada@example.com", "Verify", "text", "verify", "https://svc.test/x"))
    url, body, headers = sent[0]
    assert url == "https://mail.example/send" and headers["Authorization"] == "Bearer mk_secret"
    assert body == {"from": "noreply@example.com", "to": "ada@example.com", "subject": "Verify", "text": "text"}
    assert "mk_secret" not in repr(mailer)
    with pytest.raises(MailError):
        HttpMailer("https://mail.example/send", "k", "f", transport=lambda *_: 500).send(Message("a@b.co", "s", "t", "verify"))
    with pytest.raises(ConfigError):
        HttpMailer("http://mail.example/send", "k", "f")
    with pytest.raises(ConfigError):
        HttpMailer("https://mail.example/send", "", "f")


# ---- signup and the trial ------------------------------------------------------------------------


def test_signup_verifies_into_an_account_with_a_key_trial_credit_and_a_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = build(tmp_path)
    with caplog.at_level(logging.INFO, logger="vw_service"):
        logging.getLogger("vw_service").propagate = True
        assert world.client.post("/v1/signup", json={"email": "Ada.Lovelace+work@Example.com"}).status_code == 202
    assert "lovelace" not in caplog.text.lower()  # the address is never logged
    token = world.link_token()
    # The page the link opens consumes nothing.
    page = world.client.get("/v1/signup/verify", params={"token": token})
    assert page.status_code == 200 and "<script" not in page.text and token in page.text
    verified = world.client.post("/v1/signup/verify", json={"token": token}, headers=SAME_SITE)
    assert verified.status_code == 201, verified.text
    body = verified.json()
    assert body["new_account"] is True and body["trial"] == "granted" and body["trial_credit"] == 10_000_000
    assert body["balance"] == 10_000_000 and body["api_key"].startswith("vwk_") and body["csrf_token"]
    assert world.client.cookies.get(COOKIE)
    again = world.client.post("/v1/signup/verify", json={"token": token}, headers=SAME_SITE)
    assert again.status_code == 410 and again.json()["error"]["code"] == "link_invalid_or_expired"

    auth = {"Authorization": f"Bearer {body['api_key']}"}
    account = world.client.get("/v1/account", headers=auth).json()
    assert account["account_id"] == body["account_id"]
    assert account["credit"] == {"trial": 10_000_000, "paid": 0, "granted": {"trial": 10_000_000, "paid": 0}}
    ledger = world.client.get("/v1/ledger", headers=auth).json()
    assert [(e["kind"], e["amount"], e["funding"]) for e in ledger["entries"]] == [("credit", 10_000_000, "trial")]
    # The address is sealed at rest with the data key.
    with world.store.database.begin(False) as con:
        contact = con.execute("SELECT contact FROM accounts").fetchone()[0]
    assert contact.startswith("enc1:") and "lovelace" not in contact.lower()


def test_one_trial_per_address_however_it_is_written(tmp_path: Path) -> None:
    assert normalise("ADA.Lovelace+anything@Example.COM") == "ada.lovelace@example.com"
    assert email_key("Ada.Lovelace+x@example.com") == email_key("ada.lovelace@EXAMPLE.com")
    world = build(tmp_path)
    first = world.sign_up("ada.lovelace@example.com")
    # The exact address again (only the domain's case differs): the same account, one more key, no second
    # trial. This is how a lost key is replaced.
    again = world.sign_up("ada.lovelace@EXAMPLE.com")
    assert again["account_id"] == first["account_id"] and again["new_account"] is False
    assert again["trial"] == "already_used" and again["balance"] == 10_000_000
    keys = world.client.get("/v1/keys", headers=again["auth"]).json()["keys"]
    assert len(keys) == 2 and sum(k["this_key"] for k in keys) == 1
    other = world.sign_up("grace@example.com")
    assert other["account_id"] != first["account_id"] and other["trial"] == "granted"


def test_another_form_of_an_address_never_reaches_the_existing_account(tmp_path: Path) -> None:
    world = build(tmp_path)
    owner = world.sign_up("ada.lovelace@example.com")
    for variant in ("ada.lovelace+x@example.com", "Ada.Lovelace@example.com"):
        separate = world.sign_up(variant)
        # A separate account, no key added to the owner's, no trial, and the reason said.
        assert separate["account_id"] != owner["account_id"] and separate["new_account"] is True
        assert separate["trial"] == "not_eligible" and separate["balance"] == 0 and "+tag" in separate["trial_reason"]
        assert world.client.get("/v1/account", headers=separate["auth"]).json()["account_id"] == separate["account_id"]
    assert len(world.client.get("/v1/keys", headers=owner["auth"]).json()["keys"]) == 1
    assert world.client.get("/v1/account", headers=owner["auth"]).json()["balance"] == 10_000_000


def test_signup_refuses_bad_and_disposable_addresses_and_limits_each_ip(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(per_ip_per_day=2))
    bad = world.client.post("/v1/signup", json={"email": "not-an-address"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "bad_email"
    disposable = world.client.post("/v1/signup", json={"email": "someone@mailinator.com"})
    assert disposable.status_code == 422 and disposable.json()["error"]["code"] == "email_not_accepted"
    assert world.client.post("/v1/signup", json={"email": "a@example.com"}).status_code == 202
    assert world.client.post("/v1/signup", json={"email": "b@example.com"}).status_code == 202
    limited = world.client.post("/v1/signup", json={"email": "c@example.com"})
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "signup_limit_reached"
    world.advance(DAY)
    assert world.client.post("/v1/signup", json={"email": "c@example.com"}).status_code == 202


def test_a_denylist_file_replaces_the_built_in_one(tmp_path: Path) -> None:
    listed = tmp_path / "deny.txt"
    listed.write_text("# comment\nthrowaway.example\n")
    world = build(tmp_path, signup=dev_signup(denylist_path=str(listed)))
    assert world.client.post("/v1/signup", json={"email": "x@throwaway.example"}).json()["error"]["code"] == "email_not_accepted"
    assert world.client.post("/v1/signup", json={"email": "x@sub.throwaway.example"}).status_code == 422


def test_verification_links_expire(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(link_seconds=600))
    world.client.post("/v1/signup", json={"email": "ada@example.com"})
    world.advance(601)
    late = world.client.post("/v1/signup/verify", json={"token": world.link_token()}, headers=SAME_SITE)
    assert late.status_code == 410 and late.json()["error"]["code"] == "link_invalid_or_expired"


def test_the_daily_trial_grant_cap_pauses_trials_but_not_accounts(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(daily_trial_grant_micro=15_000_000))
    assert world.sign_up("one@example.com")["trial"] == "granted"
    paused = world.sign_up("two@example.com")
    assert paused["trial"] == "paused_today" and paused["balance"] == 0 and paused["new_account"] is True
    world.advance(DAY)
    # The paused address may verify again the next day and gets its trial then.
    later = world.sign_up("two@example.com")
    assert later["account_id"] == paused["account_id"] and later["trial"] == "granted" and later["balance"] == 10_000_000


# ---- keys ----------------------------------------------------------------------------------


def test_account_keys_are_created_listed_and_revoked(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(keys_per_account=3))
    owner = world.sign_up("ada@example.com")
    made = world.client.post("/v1/keys", json={"label": "ci"}, headers=owner["auth"])
    assert made.status_code == 201
    new_auth = {"Authorization": f"Bearer {made.json()['api_key']}"}
    # The new key shares the account's balance.
    assert world.client.get("/v1/account", headers=new_auth).json()["balance"] == 10_000_000
    assert world.client.post("/v1/keys", json={"label": "x"}, headers=owner["auth"]).status_code == 201
    full = world.client.post("/v1/keys", json={"label": "y"}, headers=owner["auth"])
    assert full.status_code == 409 and full.json()["error"]["code"] == "too_many_keys"

    revoked = world.client.delete(f"/v1/keys/{owner['key_id']}", headers=new_auth)
    assert revoked.status_code == 200 and revoked.json() == {"key_id": owner["key_id"], "revoked": True}
    assert world.client.get("/v1/account", headers=owner["auth"]).status_code == 401
    listed = world.client.get("/v1/keys", headers=new_auth).json()["keys"]
    assert [k["revoked"] for k in listed] == [True, False, False]
    third = listed[2]["key_id"]
    assert world.client.delete(f"/v1/keys/{third}", headers=new_auth).status_code == 200
    last = world.client.delete(f"/v1/keys/{made.json()['key_id']}", headers=new_auth)
    assert last.status_code == 409 and last.json()["error"]["code"] == "last_key"

    stranger = world.sign_up("grace@example.com")
    assert world.client.delete(f"/v1/keys/{made.json()['key_id']}", headers=stranger["auth"]).status_code == 404
    _, operator = world.operator_key()
    assert world.client.get("/v1/keys", headers=operator).json()["error"]["code"] == "no_account"


# ---- sessions, CSRF and CORS ---------------------------------------------------------------


def session_for(world: object, email: str) -> tuple[TestClient, dict[str, str], dict[str, object]]:
    """A fresh browser (no key) signed in by magic link: (client, CSRF header, session body)."""
    w = world  # type: ignore[assignment]
    browser = TestClient(w.app, base_url=BASE)  # type: ignore[attr-defined]
    sent = len(w.mailer.sent)  # type: ignore[attr-defined]
    assert browser.post("/v1/session/link", json={"email": email}).status_code == 202
    assert len(w.mailer.sent) == sent + 1  # type: ignore[attr-defined]
    signed = browser.post("/v1/session", json={"token": w.link_token("sign_in")}, headers=SAME_SITE)  # type: ignore[attr-defined]
    assert signed.status_code == 200, signed.text
    body = signed.json() | {"set_cookie": signed.headers["set-cookie"]}
    return browser, {"X-CSRF-Token": body["csrf_token"]}, body


def test_magic_link_sign_in_gives_a_session_for_account_endpoints_only(tmp_path: Path) -> None:
    world = build(tmp_path)
    owner = world.sign_up("ada@example.com")
    # An unknown address gets the same answer and no email.
    before = len(world.mailer.sent)
    assert world.client.post("/v1/session/link", json={"email": "nobody@example.com"}).json()["status"] == "link_sent"
    assert len(world.mailer.sent) == before
    browser, csrf, body = session_for(world, "ada@EXAMPLE.com")
    assert body["account_id"] == owner["account_id"]
    flags = str(body["set_cookie"]).lower()
    assert flags.startswith(f"{COOKIE}=") and "httponly" in flags and "secure" in flags and "samesite=lax" in flags
    assert "path=/" in flags
    reused = browser.post("/v1/session", json={"token": world.link_token("sign_in")}, headers=SAME_SITE)
    assert reused.status_code == 410

    assert browser.get("/v1/keys").status_code == 200
    assert browser.get("/v1/dashboard").status_code == 200
    assert browser.get("/v1/ledger").status_code == 200
    assert browser.get("/v1/benchmarks").status_code == 200
    assert browser.get("/v1/shadow").status_code == 200
    assert browser.get("/v1/session").json()["csrf_token"] == csrf["X-CSRF-Token"]
    # The job endpoints take an API key and nothing else.
    for path, payload in (("/v1/answers", {"prompt": "2+2"}), ("/v1/shadow", {"task": "2+2", "their_answer": "4"})):
        refused = browser.post(path, json=payload, headers=csrf)
        assert refused.status_code == 401 and refused.json()["error"]["code"] == "missing_api_key", path


def test_cookie_changes_need_the_csrf_token_and_an_allowed_origin(tmp_path: Path) -> None:
    world = build(tmp_path, cors_origins=("https://app.example",))
    world.sign_up("ada@example.com")
    browser, csrf, _ = session_for(world, "ada@example.com")
    missing = browser.post("/v1/keys", json={"label": "web"})
    assert missing.status_code == 403 and missing.json()["error"]["code"] == "csrf_token_missing"
    wrong = browser.post("/v1/keys", json={"label": "web"}, headers={"X-CSRF-Token": "guess"})
    assert wrong.status_code == 403
    foreign = browser.post("/v1/keys", json={"label": "web"}, headers=csrf | {"Origin": "https://evil.example"})
    assert foreign.status_code == 403 and foreign.json()["error"]["code"] == "origin_not_allowed"
    assert browser.post("/v1/keys", json={"label": "web"}, headers=csrf | {"Origin": "https://app.example"}).status_code == 201
    assert browser.post("/v1/keys", json={"label": "web2"}, headers=csrf).status_code == 201


def test_sessions_expire_and_end_at_logout(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(session_seconds=3_600))
    world.sign_up("ada@example.com")
    browser, csrf, _ = session_for(world, "ada@example.com")
    world.advance(3_601)
    expired = browser.get("/v1/keys")
    assert expired.status_code == 401 and expired.json()["error"]["code"] == "session_expired"

    browser, csrf, _ = session_for(world, "ada@example.com")
    raw = browser.cookies.get(COOKIE)
    assert browser.delete("/v1/session").status_code == 403  # logout is a change: it needs the CSRF token too
    assert browser.delete("/v1/session", headers=csrf).json() == {"status": "signed_out"}
    assert browser.get("/v1/keys").status_code == 401
    replayed = TestClient(world.app, base_url=BASE, cookies={COOKIE: raw or ""})
    assert replayed.get("/v1/keys").json()["error"]["code"] == "session_expired"


def test_signup_verification_starts_a_session(tmp_path: Path) -> None:
    world = build(tmp_path)
    world.client.post("/v1/signup", json={"email": "ada@example.com"})
    browser = TestClient(world.app, base_url=BASE)
    verified = browser.post("/v1/signup/verify", json={"token": world.link_token()}, headers=SAME_SITE).json()
    listed = browser.get("/v1/keys")
    assert listed.status_code == 200 and listed.json()["account_id"] == verified["account_id"]
    assert browser.post("/v1/keys", json={"label": "x"}, headers={"X-CSRF-Token": verified["csrf_token"]}).status_code == 201


def test_cors_allows_credentials_only_for_listed_origins(tmp_path: Path) -> None:
    world = build(tmp_path, cors_origins=("https://app.example",))
    preflight = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,x-csrf-token"}
    allowed = world.client.options("/v1/keys", headers=preflight | {"Origin": "https://app.example"})
    assert allowed.headers["access-control-allow-origin"] == "https://app.example"
    assert allowed.headers["access-control-allow-credentials"] == "true"
    refused = world.client.options("/v1/keys", headers=preflight | {"Origin": "https://evil.example"})
    assert refused.status_code == 400 and "access-control-allow-origin" not in refused.headers
    simple = world.client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in simple.headers


def test_the_openapi_schema_describes_every_new_endpoint(tmp_path: Path) -> None:
    schema = build(tmp_path).client.get("/openapi.json").json()
    expected = {
        ("/v1/signup", "post"), ("/v1/signup/verify", "post"), ("/v1/session/link", "post"), ("/v1/session", "post"),
        ("/v1/session", "get"), ("/v1/session", "delete"), ("/v1/keys", "get"), ("/v1/keys", "post"),
        ("/v1/keys/{key_id}", "delete"), ("/v1/ledger", "get"), ("/v1/dashboard", "get"), ("/v1/benchmarks", "get"),
        ("/v1/shadow", "post"), ("/v1/shadow", "get"), ("/v1/shadow/{shadow_id}", "get"),
        ("/v1/shadow/{shadow_id}/label", "post"), ("/v1/shadow/{shadow_id}", "delete"),
    }  # fmt: skip
    for path, method in sorted(expected):
        operation = schema["paths"][path][method]
        ok = next(code for code in operation["responses"] if code.startswith("2"))
        content = operation["responses"][ok]["content"]["application/json"]["schema"]
        assert "$ref" in content, (path, method)
        if method == "post" and path not in ("/v1/session",):
            assert "requestBody" in operation, (path, method)


def test_sign_in_finds_the_exact_address_and_mails_the_stored_one(tmp_path: Path) -> None:
    world = build(tmp_path)
    world.sign_up("ada@example.com")
    before = len(world.mailer.sent)
    # Another form of the address finds no account and nothing is sent anywhere.
    for variant in ("ada+x@example.com", "ADA@example.com", "ada+evil@example.com"):
        assert world.client.post("/v1/session/link", json={"email": variant}).status_code == 202
    assert len(world.mailer.sent) == before
    # The exact address (domain case ignored): the link goes to the address the account was verified with.
    assert world.client.post("/v1/session/link", json={"email": "ada@Example.COM"}).status_code == 202
    sent = world.mailer.sent[-1]
    assert sent.kind == "sign_in" and sent.to == "ada@example.com"


def test_login_csrf_cross_site_requests_never_get_a_session(tmp_path: Path) -> None:
    world = build(tmp_path, cors_origins=("https://app.example",))
    world.client.post("/v1/signup", json={"email": "ada@example.com"})
    token = world.link_token()
    browser = TestClient(world.app, base_url=BASE)
    for headers in (
        {"Origin": "https://evil.example"},
        {"Referer": "https://evil.example/page"},
        {"Origin": BASE, "Sec-Fetch-Site": "cross-site"},
    ):
        refused = browser.post("/v1/signup/verify", data={"token": token}, headers=headers)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "cross_site_request", headers
        assert COOKIE not in browser.cookies
    # Refused before the link was consumed: the owner's own page still works, and sets the cookie.
    page = browser.post("/v1/signup/verify", data={"token": token}, headers={"Referer": f"{BASE}/v1/signup/verify?token=x"})
    assert page.status_code == 201 and browser.cookies.get(COOKIE)
    # A script (no browser origin at all) gets its key, never a cookie.
    world.client.post("/v1/signup", json={"email": "grace@example.com"})
    script = TestClient(world.app, base_url=BASE)
    scripted = script.post("/v1/signup/verify", json={"token": world.link_token()})
    assert scripted.status_code == 201 and scripted.json()["api_key"] and scripted.json().get("csrf_token") is None
    assert "set-cookie" not in scripted.headers

    # Sign-in links: only from an allowed origin.
    world.client.post("/v1/session/link", json={"email": "ada@example.com"})
    sign_in = world.link_token("sign_in")
    for headers in ({"Origin": "https://evil.example"}, {}):
        refused = script.post("/v1/session", json={"token": sign_in}, headers=headers)
        assert refused.status_code == 403 and "set-cookie" not in refused.headers
    assert script.post("/v1/session", json={"token": sign_in}, headers={"Origin": "https://app.example"}).status_code == 200


def test_the_dashboard_form_login_uses_a_session_and_never_puts_the_key_in_a_page(tmp_path: Path) -> None:
    world = build(tmp_path)
    owner = world.sign_up("ada@example.com")
    browser = TestClient(world.app, base_url=BASE, follow_redirects=False)
    login = browser.get("/dashboard")
    assert login.status_code == 200 and '<form method="post" action="/dashboard"' in login.text
    cross = browser.post("/dashboard", data={"key": owner["api_key"], "days": "7"}, headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403 and COOKIE not in browser.cookies
    signed = browser.post("/dashboard", data={"key": owner["api_key"], "days": "7"}, headers=SAME_SITE)
    assert signed.status_code == 303 and signed.headers["location"] == "/dashboard?days=7" and browser.cookies.get(COOKIE)
    page = browser.get("/dashboard?days=7")
    assert page.status_code == 200 and "last 7 days" in page.text
    assert owner["api_key"] not in page.text and 'name="key"' not in page.text
    assert '<a href="/dashboard?days=30">' in page.text
    headed = world.client.get("/dashboard", headers=owner["auth"])
    assert headed.status_code == 200 and owner["api_key"] not in headed.text
    _, operator = world.operator_key()
    raw = operator["Authorization"].removeprefix("Bearer ")
    refused = browser.post("/dashboard", data={"key": raw}, headers=SAME_SITE)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "no_account"


class _FakeSes:
    def __init__(self, fail: bool = False) -> None:
        self.requests: list[dict[str, object]] = []
        self.fail = fail

    def send_email(self, **request: object) -> dict[str, str]:
        if self.fail:
            raise RuntimeError("throttled")
        self.requests.append(request)
        return {"MessageId": "m-1"}


def test_ses_mailer_sends_plain_text_with_reply_to_and_never_logs_the_link(caplog: pytest.LogCaptureFixture) -> None:
    ses = _FakeSes()
    mailer = SesMailer("Impolite <noreply@impolite.io>", reply_to="hello@impolitecompany.io", client=ses)
    with caplog.at_level("INFO"):
        mailer.send(Message("a@b.co", "Sign in", "Open https://x/?t=secret-token", "sign_in", "https://x/?t=secret-token"))
    (request,) = ses.requests
    assert request["FromEmailAddress"] == "Impolite <noreply@impolite.io>"
    assert request["Destination"] == {"ToAddresses": ["a@b.co"]}
    assert request["ReplyToAddresses"] == ["hello@impolitecompany.io"]
    assert "secret-token" not in caplog.text and "a@b.co" not in caplog.text
    assert "secret" not in repr(mailer)


def test_ses_mailer_turns_any_failure_into_mail_error() -> None:
    with pytest.raises(MailError):
        SesMailer("noreply@impolite.io", client=_FakeSes(fail=True)).send(Message("a@b.co", "s", "t", "verify"))
    request_without_reply_to = _FakeSes()
    SesMailer("noreply@impolite.io", client=request_without_reply_to).send(Message("a@b.co", "s", "t", "verify"))
    assert "ReplyToAddresses" not in request_without_reply_to.requests[0]


def test_ses_mailer_needs_a_sender() -> None:
    with pytest.raises(ConfigError):
        SignupSettings(mailer="ses", public_url="https://api.example")


def test_info_publishes_the_per_job_price_and_trial_credit_only_with_per_job_billing() -> None:
    from vw_service.config import BillingSettings, public_pricing

    per_job = Settings(
        billing=BillingSettings(mode="per_job", job_price_micro=3_000, class_prices=(("trace", 5_000),)),
        signup=SignupSettings(mailer="ses", mail_from="noreply@impolite.io", public_url="https://api.example"),
    )
    assert public_pricing(per_job) == {
        "job_price_usd": "0.003000",
        "class_prices_usd": {"trace": "0.005000"},
        "shadow_price_usd": "0.003000",
        "trial_credit_usd": "10.000000",
    }
    assert public_pricing(Settings(billing=BillingSettings(mode="contract"))) is None
