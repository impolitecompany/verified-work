"""Market mode over HTTP: registration, both ways to pay, the ladder, receipts with proofs, public
statistics and discovery. Provider servers run on localhost from scripted answers; settlement is the
in-memory mirror of the contract; no payment and no transaction happens anywhere.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import TOKEN, Market, ProviderSpec, key, running_market
from mpp import Challenge
from vw_client.caller import CallerAccount, CallerError, verify_settlement
from vw_client.provider_protocol import Registration
from vw_client.settlement import JobAuthorization, Outcome, Reason, Settlement, from_hex, to_hex
from vw_client.settlement_backend import ChainSettlement, RpcError, SettlementRejected

from vw_service.app import create_app
from vw_service.market_api import MarketRuntime, confirm_batch
from vw_service.relayer import endpoint_allowed


def system_or(public: Any) -> Any:
    """Literal IP addresses resolve to themselves; names go to the stand-in."""
    import ipaddress

    def resolve(host: str, port: int) -> list[str]:
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            return list(public(host, port))

    return resolve


AGREE, SPLIT, SPLIT_MID_WRONG, NOBODY = "agree", "split", "split-mid-wrong", "nobody"
COST = {"a": 100_000, "b": 120_000, "c": 110_000, "mid": 600_000, "top": 5_000_000}


def specs(**changes: dict[str, str]) -> list[ProviderSpec]:
    """Three low-cost providers of three families, a middle rung and a trusted provider."""
    answers = {
        "a": {AGREE: "42", SPLIT: "42", SPLIT_MID_WRONG: "40", NOBODY: ""},
        "b": {AGREE: "42", SPLIT: "41", SPLIT_MID_WRONG: "41", NOBODY: ""},
        "c": {AGREE: "42", SPLIT: "42", SPLIT_MID_WRONG: "39", NOBODY: ""},
        "mid": {AGREE: "0", SPLIT: "42", SPLIT_MID_WRONG: "38", NOBODY: ""},
        "top": {AGREE: "0", SPLIT: "42", SPLIT_MID_WRONG: "42", NOBODY: ""},
    }
    for name, extra in changes.items():
        answers[name] |= extra
    families = {"a": "openai", "b": "google", "c": "mistral", "mid": "anthropic", "top": "anthropic"}
    return [
        ProviderSpec(
            name, families[name], ("trusted",) if name in ("mid", "top") else ("low_cost",),
            {prompt: (text, COST[name]) for prompt, text in table.items()}, COST[name],
            kind="independent" if name == "c" else "wrapped",
        )
        for name, table in answers.items()
    ]  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace"), operator_key_ids=(2,)) as market:
        runtime = MarketRuntime(market.relayer, market.caller)
        app = create_app(market.settings, market=runtime, store=market.store)
        market.extra["client"] = TestClient(app)
        yield market


def api(world: Market) -> TestClient:
    client: TestClient = world.extra["client"]
    return client


def new_key(world: Market, credit: int = 1_000_000) -> tuple[int, dict[str, str]]:
    key_id, raw = world.store.create_key("test")
    if credit:
        world.store.credit(key_id, credit, "test")
    return key_id, {"Authorization": f"Bearer {raw}"}


def paid_by_role(body: dict[str, Any]) -> dict[str, int]:
    return {line["role"] + ":" + line["provider"][-4:]: line["paid"] for line in body["providers"]}


# ---- registration --------------------------------------------------------------------------


def test_endpoints_the_relayer_will_call_must_be_public_https() -> None:
    public = lambda host, port: ["93.184.216.34"]
    assert endpoint_allowed("https://provider.example.com/base", False, public)
    for bad in (
        "http://provider.example.com", "https://127.0.0.1:8000", "https://10.0.0.5", "https://169.254.169.254/latest",
        "https://localhost", "https://user:pw@provider.example.com", "https://[::1]:9",
        "ftp://provider.example.com", "https://provider.example.com/?x=1", "http://127.0.0.1:9000",
    ):  # fmt: skip
        assert not endpoint_allowed(bad, False, system_or(public)), bad
    assert endpoint_allowed("http://127.0.0.1:9000", True)


def test_registration_is_signed_checked_against_the_endpoint_and_waits_for_approval(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), register=False, auto_approve=False) as world:
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        a, b = world.providers["a"], world.providers["b"]
        registration = a.node.registration(a.endpoint)
        created = client.post("/v1/providers", json=registration.to_json())
        assert created.status_code == 201 and created.json() == {"address": a.hex, "status": "pending", "kind": "independent"}
        assert client.get("/v1/providers").json() == {"providers": []}  # not offered jobs until approved
        world.market_store.set_provider(a.hex, status="approved", kind="wrapped")
        assert [p["address"] for p in client.get("/v1/providers").json()["providers"]] == [a.hex]
        # The provider's access token is kept for calling it and is never shown.
        assert world.market_store.providers()[0].access_token == a.node.access_token
        assert a.node.access_token not in client.get("/v1/providers").text + repr(world.market_store.providers())

        def post(change: dict[str, Any]) -> tuple[int, str]:
            response = client.post("/v1/providers", json=registration.to_json() | change)
            return response.status_code, response.json()["error"]["code"]

        assert post({}) == (409, "registration_not_newer")  # the same signed message again
        assert post({"endpoint": b.endpoint}) == (400, "bad_registration_signature")
        assert post({"family": "other"}) == (400, "bad_registration_signature")
        # Signed by A's key, but the endpoint answers as B.
        wrong_endpoint = a.node.registration(b.endpoint)
        assert client.post("/v1/providers", json=wrong_endpoint.to_json()).json()["error"]["code"] == "endpoint_unusable"
        world.clock.advance(3_600)
        assert post({}) == (400, "stale_registration")
        newer = a.node.registration(a.endpoint)
        assert client.post("/v1/providers", json=newer.to_json()).status_code == 201
        # A re-registration that changes nothing the operator approved keeps its status; the token may rotate.
        assert world.market_store.providers("approved")[0].issued_at == newer.issued_at
        world.clock.advance(1)
        a.node.access_token = "rotated-token-0123456789abcdef"
        assert client.post("/v1/providers", json=a.node.registration(a.endpoint).to_json()).json()["status"] == "approved"
        assert world.market_store.providers("approved")[0].access_token == "rotated-token-0123456789abcdef"


def test_an_approved_provider_cannot_change_what_was_approved_and_stay_approved(tmp_path: Path) -> None:
    import dataclasses

    with running_market(tmp_path, specs(), register=False, auto_approve=False) as world:
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        a, b = world.providers["a"], world.providers["b"]
        first = a.node.registration(a.endpoint)
        assert first.roles == ("low_cost",)
        assert client.post("/v1/providers", json=first.to_json()).status_code == 201

        def reregister(**change: Any) -> str:
            world.clock.advance(1)
            unsigned = dataclasses.replace(a.node.registration(a.endpoint), **change)
            signed = dataclasses.replace(unsigned, signature=a.node.signer.sign_digest(unsigned.digest(world.relayer.domain)))
            response = client.post("/v1/providers", json=signed.to_json())
            assert response.status_code == 201, response.text
            return str(response.json()["status"])

        def offered() -> list[str]:
            return [row.address for row in world.relayer.db.providers("approved")]

        for change in (
            {"roles": ("low_cost", "trusted")},  # granting itself the trusted role
            {"task_classes": ("arith",)},
            {"family": "another-vendor"},
        ):
            world.market_store.set_provider(a.hex, status="approved")
            assert offered() == [a.hex]
            assert reregister(**change) == "pending", change
            assert offered() == [] and client.get("/v1/providers").json() == {"providers": []}
            stored = world.market_store.providers()[0]
            assert getattr(stored, next(iter(change))) == next(iter(change.values()))  # stored, but not in use
        # Approving again approves what is stored now; the same thing sent again stays approved.
        world.market_store.set_provider(a.hex, status="approved")
        assert reregister(family="another-vendor") == "approved"
        # A suspended provider stays suspended whatever it sends, and a pending one pending.
        world.market_store.set_provider(a.hex, status="suspended")
        assert reregister() == "suspended" and reregister(family="another-vendor") == "suspended"
        # An old signed registration cannot be replayed: not the stored one, not an earlier one, and
        # none from long ago or far ahead.
        assert client.post("/v1/providers", json=first.to_json()).json()["error"]["code"] == "registration_not_newer"
        for shift in (-3_600, 3_600):
            unsigned = dataclasses.replace(a.node.registration(a.endpoint), issued_at=int(world.clock()) + shift)
            old = dataclasses.replace(unsigned, signature=a.node.signer.sign_digest(unsigned.digest(world.relayer.domain)))
            assert client.post("/v1/providers", json=old.to_json()).json()["error"]["code"] == "stale_registration"
        assert b.hex not in [row.address for row in world.market_store.providers()]


def test_a_changed_endpoint_returns_an_approved_provider_to_pending(tmp_path: Path) -> None:
    from vw_service.db import open_database
    from vw_service.market_store import MarketStore

    store = MarketStore(open_database(str(tmp_path / "m.sqlite3")), clock=lambda: 100.0)

    def save(issued_at: int, endpoint: str = "https://one.example.com", status: str = "pending", token: str = "t1") -> bool:
        return store.save_provider(
            "0x01", endpoint, ["arith", "string"], ["low_cost"], "fam", kind="independent", status=status,
            issued_at=issued_at, signature="0x00", access_token=token,
        )  # fmt: skip

    assert save(10) and store.set_provider("0x01", status="approved")
    assert save(11, token="t2") and store.providers()[0].status == "approved" and store.providers()[0].access_token == "t2"
    assert not save(11, endpoint="https://two.example.com") and not save(5)  # not newer: nothing changes
    assert store.providers()[0].endpoint == "https://one.example.com"
    assert save(12, endpoint="https://two.example.com") and store.providers("approved") == []
    assert store.providers()[0].status == "pending" and store.providers()[0].endpoint == "https://two.example.com"
    # Where the operator approves everything (auto_approve), a change is approved like a first registration.
    assert store.set_provider("0x01", status="approved") and save(13, endpoint="https://three.example.com", status="approved")
    assert store.providers()[0].status == "approved"


def test_registration_refuses_endpoints_inside_the_operators_network(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), register=False, allow_loopback_http=False) as world:
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        a = world.providers["a"]
        response = client.post("/v1/providers", json=a.node.registration(a.endpoint).to_json())
        assert response.status_code == 400 and response.json()["error"]["code"] == "endpoint_unusable"
        assert a.access.calls == 0


# ---- custodial path --------------------------------------------------------------------------


def test_custodial_answer_agreement_charges_the_key_what_the_contract_charges(world: Market) -> None:
    key_id, headers = new_key(world)
    response = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers)
    body = response.json()
    assert response.status_code == 200, body
    assert (body["answer"], body["status"], body["custody"], body["billed"]) == ("42", "agreed", "custodial", True)
    low_cost = [line for line in body["providers"] if line["role"] == "low_cost"]
    assert len(low_cost) == 2 and all(line["matched_final"] and line["paid"] > 0 for line in low_cost)
    assert len(body["providers"]) == 2  # neither the middle nor the trusted provider was asked
    assert body["charged"] == sum(line["paid"] for line in low_cost) + body["fee"]
    assert world.store.balance(key_id) == 1_000_000 - body["charged"]
    assert body["settlement"]["status"] == "settled"
    (job,) = body["settlement"]["jobs"]
    event = world.backend.settled_event(from_hex(job["job_key"], 32))
    assert event is not None and event.outcome is Outcome.AGREED and event.charged == body["charged"]
    assert event.caller == world.caller.address
    assert world.providers["mid"].access.calls == world.providers["top"].access.calls == 0


def test_custodial_ladder_middle_provider_decides(world: Market) -> None:
    _, headers = new_key(world)
    seen = set()
    for _ in range(6):  # whichever pair is chosen, a pair that splits is settled by the middle provider
        body = api(world).post("/v1/answers", json={"prompt": SPLIT, "task_class": "arith"}, headers=headers).json()
        assert body["answer"] == "42"
        seen.add(body["status"])
        if body["status"] == "resolved":
            roles = {line["role"]: line for line in body["providers"] if line["role"] != "low_cost"}
            assert set(roles) == {"middle"} and roles["middle"]["paid"] > 0
            losers = [line for line in body["providers"] if line["role"] == "low_cost" and not line["matched_final"]]
            assert len(losers) == 1 and losers[0]["paid"] == 0
            assert len(body["settlement"]["jobs"]) == 1
    assert "resolved" in seen and world.providers["top"].access.calls == 0


def test_custodial_ladder_escalates_to_the_trusted_provider_and_the_middle_is_not_paid(world: Market) -> None:
    key_id, headers = new_key(world)
    body = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=headers).json()
    assert (body["answer"], body["status"]) == ("42", "resolved")
    by_role = {line["role"]: line for line in body["providers"]}
    assert by_role["middle"]["answered"] and by_role["middle"]["paid"] == 0 and not by_role["middle"]["matched_final"]
    assert by_role["trusted"]["paid"] > 0 and all(line["paid"] == 0 for line in body["providers"] if line["role"] == "low_cost")
    statuses = [job["settlement_status"] for job in body["settlement"]["jobs"]]
    assert statuses == ["superseded", "settled"]
    dropped, settled = (from_hex(job["job_key"], 32) for job in body["settlement"]["jobs"])
    assert world.backend.settled_event(dropped) is None and world.backend.settled_event(settled) is not None
    assert world.store.balance(key_id) == 1_000_000 - body["charged"]
    # Each provider bought its answer once, although it signed for two jobs.
    assert world.providers["top"].access.calls == world.providers["mid"].access.calls == 1
    assert sum(world.providers[name].access.calls for name in ("a", "b", "c")) == 2


def test_no_answer_charges_nothing(world: Market) -> None:
    key_id, headers = new_key(world)
    body = api(world).post("/v1/answers", json={"prompt": NOBODY, "task_class": "arith"}, headers=headers).json()
    assert (body["answer"], body["status"], body["charged"], body["fee"]) == (None, "no_answer", 0, 0)
    assert world.store.balance(key_id) == 1_000_000
    assert world.backend.credit_of(TOKEN, world.caller.address) == 10**12
    # The unresolved record can only be settled after the reveal deadline and the trusted window.
    assert body["settlement"]["status"] == "queued"
    world.clock.advance(120 + 300 + 1)
    assert world.relayer.flush()["settled"] == 1
    (job,) = [j for j in world.market_store.proofs(body["receipt_id"])["jobs"] if j["settlement_status"] == "settled"]
    event = world.backend.settled_event(from_hex(job["job_key"], 32))
    assert event is not None and event.outcome is Outcome.UNRESOLVED and event.charged == 0


def test_custodial_path_needs_credit_and_gives_the_hold_back(world: Market) -> None:
    key_id, headers = new_key(world, credit=100)
    response = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers)
    assert response.status_code == 402 and response.json()["error"]["code"] == "insufficient_credit"
    assert world.store.balance(key_id) == 100 and world.providers["a"].access.calls == 0
    # A budget too small for any pair: nothing runs, the hold is released.
    funded, funded_headers = new_key(world)
    response = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "max_price": 50}, headers=funded_headers)
    assert response.status_code == 503 and response.json()["error"]["code"] == "no_provider_pair"
    assert world.store.balance(funded) == 1_000_000
    assert api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "nope"}, headers=headers).status_code == 400


def test_a_provider_that_is_down_is_replaced_once(world: Market) -> None:
    _, headers = new_key(world)
    down = world.providers["a"]
    down.server.should_exit = True
    down.thread.join(5)
    for _ in range(4):
        body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
        assert body["status"] == "agreed" and down.hex not in {line["provider"] for line in body["providers"]}


def test_receipt_carries_the_proofs_and_is_private_to_its_key(world: Market) -> None:
    _, headers = new_key(world)
    _, other = new_key(world)
    body = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=headers).json()
    receipt = api(world).get(f"/v1/receipts/{body['receipt_id']}", headers=headers).json()
    assert receipt["status"] == "resolved" and receipt["mode"] == "market" and receipt["prompt_chars"] == len(SPLIT_MID_WRONG)
    assert SPLIT_MID_WRONG not in str(receipt)  # no prompt text is stored
    proofs = receipt["proofs"]
    assert [job["settlement_status"] for job in proofs["jobs"]] == ["superseded", "settled"]
    assert proofs["jobs"][1]["settlement_batch"] is not None and proofs["jobs"][1]["settlement_tx"] is None
    payments = proofs["upstream_payments"]
    assert {p["service"] for p in payments} == {"recorded"} and all(p["reference"].startswith("0x") for p in payments)
    assert {p["provider"] for p in payments} >= {world.providers["top"].hex, world.providers["mid"].hex}
    assert api(world).get(f"/v1/receipts/{body['receipt_id']}", headers=other).status_code == 404
    assert api(world).get(f"/v1/receipts/{body['receipt_id']}").status_code == 404


# ---- non-custodial path ----------------------------------------------------------------------


def propose(world: Market, caller: CallerAccount, prompt: str, budget: int = 100_000) -> dict[str, Any]:
    response = api(world).post(
        "/v1/jobs",
        json={"prompt": prompt, "task_class": "arith", "caller": to_hex(caller.address), "budget": budget, "nonces": ["11", "12"]},
    )
    assert response.status_code == 200, response.json()
    return response.json()


def sign_all(world: Market, caller: CallerAccount, proposal: dict[str, Any], prompt: str) -> list[dict[str, Any]]:
    signed = []
    for raw in proposal["authorizations"]:
        auth = JobAuthorization.from_json(raw)
        caller.check(
            auth, prompt=prompt, task_class="arith", token=TOKEN, budget=100_000, max_fee_bps=200,
            latest_expiry=int(world.clock()) + 3_600,
        )  # fmt: skip
        signed.append({"authorization": raw, "signature": to_hex(caller.sign(auth))})
    return signed


def test_non_custodial_caller_signs_its_own_jobs_and_verifies_the_settlement(world: Market) -> None:
    caller = CallerAccount(key("independent caller"), world.backend.domain)
    descriptor = world.backend.open_channel(caller.address, TOKEN, 500_000)
    voucher = {
        "payer": to_hex(caller.address), "salt": to_hex(descriptor.salt), "cumulative_amount": "300000",
        "signature": to_hex(caller.sign_voucher(descriptor, 300_000)),
    }  # fmt: skip
    pulled = api(world).post("/v1/vouchers", json=voucher).json()
    assert pulled["status"] == "pulled" and pulled["received"] == 300_000
    world.backend.lock(caller.address, TOKEN, int(world.clock()) + 86_400)  # the caller's own transaction

    proposal = propose(world, caller, SPLIT_MID_WRONG)
    assert len(proposal["authorizations"]) == 2 and proposal["typed_data"][0]["primaryType"] == "JobAuthorization"
    signed = sign_all(world, caller, proposal, SPLIT_MID_WRONG)
    response = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith", "authorizations": signed})
    body = response.json()
    assert response.status_code == 200, body
    assert (body["answer"], body["status"], body["custody"], body["billed"]) == ("42", "resolved", "non_custodial", False)
    final = JobAuthorization.from_json(signed[1]["authorization"])
    event = world.backend.settled_event(final.job_key())
    assert event is not None
    verify_settlement(final, event, answer=body["answer"])
    with pytest.raises(CallerError):
        verify_settlement(final, event, answer="41")
    assert world.backend.credit_of(TOKEN, caller.address) == 300_000 - body["charged"]
    assert world.backend.settled_event(JobAuthorization.from_json(signed[0]["authorization"]).job_key()) is None
    # The service's own caller account was not touched.
    assert world.backend.credit_of(TOKEN, world.caller.address) == 10**12


def test_non_custodial_requests_are_checked_before_any_provider_works(world: Market) -> None:
    caller = CallerAccount(key("another caller"), world.backend.domain)
    proposal = propose(world, caller, AGREE)
    signed = sign_all(world, caller, proposal, AGREE)

    def post(authorizations: list[dict[str, Any]], prompt: str = AGREE) -> tuple[int, str]:
        response = api(world).post("/v1/answers", json={"prompt": prompt, "task_class": "arith", "authorizations": authorizations})
        return response.status_code, response.json()["error"]["code"]

    assert post(signed) == (402, "insufficient_credit")  # no credit at the contract yet
    world.backend.deposit(caller.address, TOKEN, 1_000_000)
    assert post(signed) == (402, "credit_not_locked")
    world.backend.lock(caller.address, TOKEN, int(world.clock()) + 86_400)
    assert post(signed, prompt=SPLIT) == (400, "bad_authorizations")  # signed for another prompt
    raised = [{**signed[0], "authorization": signed[0]["authorization"] | {"budget": "99999999"}}, signed[1]]
    assert post(raised) == (400, "bad_caller_signature")
    stranger = signed[0]["authorization"] | {"provider_a": "0x" + "12" * 20}
    assert post([{"authorization": stranger, "signature": signed[0]["signature"]}]) == (400, "unknown_provider")
    assert post([signed[0], signed[0]]) == (400, "bad_authorizations")
    assert all(provider.access.calls == 0 for provider in world.providers.values())
    assert api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorizations": signed}).status_code == 200
    assert post(signed) == (409, "nonce_used")


def test_open_jobs_reserve_the_callers_credit(world: Market) -> None:
    """Budgets of jobs that are not settled yet count against the credit: the contract does not check that."""
    caller = CallerAccount(key("thin caller"), world.backend.domain)
    world.fund(caller.address, 60_000)
    first = sign_all(world, caller, propose(world, caller, NOBODY, budget=20_000), NOBODY)
    budgets = sum(int(item["authorization"]["budget"]) for item in first)
    body = api(world).post("/v1/answers", json={"prompt": NOBODY, "task_class": "arith", "authorizations": first}).json()
    assert body["status"] == "no_answer" and body["settlement"]["status"] == "queued"
    assert world.market_store.open_budget(to_hex(caller.address)) == budgets
    response = api(world).post(
        "/v1/jobs",
        json={"prompt": AGREE, "task_class": "arith", "caller": to_hex(caller.address), "budget": 60_000, "nonces": ["21", "22"]},
    )
    second = sign_all(world, caller, response.json(), AGREE)
    refused = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorizations": second})
    if budgets + sum(int(item["authorization"]["budget"]) for item in second) > 60_000:
        assert refused.status_code == 402 and refused.json()["error"]["code"] == "insufficient_credit"


# ---- unpaid requests, discovery, statistics ----------------------------------------------------


def test_unpaid_request_gets_a_402_challenge_naming_the_contract_as_payee(world: Market) -> None:
    response = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})
    assert response.status_code == 402 and response.json()["error"]["code"] == "payment_required"
    challenge = Challenge.from_www_authenticate(response.headers["www-authenticate"])
    assert (challenge.method, challenge.intent) == ("tempo", "session")
    assert challenge.request["recipient"] == to_hex(world.backend.address)
    assert challenge.request["currency"] == to_hex(TOKEN)
    assert challenge.request["methodDetails"]["chainId"] == world.backend.chain_id
    assert all(provider.access.calls == 0 for provider in world.providers.values())
    bad = api(world).post("/v1/answers", json={"prompt": AGREE}, headers={"Authorization": "Bearer vwk_nope"})
    assert bad.status_code == 401


def test_openapi_carries_payment_discovery(world: Market) -> None:
    schema = api(world).get("/openapi.json").json()
    assert schema["openapi"].startswith("3.1")
    assert schema["x-service-info"]["categories"] and schema["x-service-info"]["docs"]["apiReference"] == "/openapi.json"
    operation = schema["paths"]["/v1/answers"]["post"]
    assert "402" in operation["responses"]
    (offer,) = operation["x-payment-info"]["offers"]
    assert (offer["method"], offer["intent"], offer["amount"]) == ("tempo", "session", None)
    assert offer["currency"] == to_hex(TOKEN)
    assert operation["x-payment-info"]["recipient"] == to_hex(world.backend.address)
    assert "/v1/stats" in schema["paths"] and "/v1/providers" in schema["paths"]


def test_stats_are_public_cacheable_and_keep_operator_traffic_apart(world: Market) -> None:
    _, customer = new_key(world)  # key id 1
    operator_id, operator = new_key(world)  # key id 2: listed as the operator's own
    assert operator_id == 2
    client = api(world)
    for headers in (customer, customer, operator):
        assert client.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).status_code == 200
    assert client.post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=customer).status_code == 200
    trial = client.post("/v1/try", json={"prompt": AGREE, "task_class": "arith"}).json()
    assert trial["status"] == "agreed" and trial["billed"] is False and trial["trial"]["runs_left_today"] == 4

    response = client.get("/v1/stats")  # no key
    assert response.status_code == 200 and response.headers["cache-control"] == "public, max-age=0"
    stats = response.json()
    assert stats["real_settlement"] is False and set(stats["windows"]) == {"24h", "7d", "all"}
    day = stats["windows"]["24h"]
    assert (day["third_party"]["jobs_settled"], day["operator"]["jobs_settled"], day["trial"]["jobs_settled"]) == (3, 1, 1)
    assert day["third_party"]["jobs_agreed"] == 2 and day["third_party"]["share_agreed"] == pytest.approx(2 / 3)
    assert day["third_party"]["distinct_callers"] == 1
    assert day["third_party"]["value_settled"] > day["operator"]["value_settled"] > 0
    paid = day["third_party"]["distinct_providers_paid"]
    assert paid["wrapped"] + paid["independent"] >= 3 and paid["independent"] <= 1
    assert day["third_party"]["upstream_mpp_payments"]["recorded"]["payments"] >= 4
    assert day["settlement_transactions"] == 0  # nothing was sent to a chain
    assert client.get("/v1/info").json()["stats"]["windows"]["all"]["trial"]["jobs_settled"] == 1
    # Older than a day: gone from the 24 hour window, still in the others.
    world.clock.advance(2 * 86_400)
    later = client.get("/v1/stats").json()["windows"]
    assert later["24h"]["third_party"]["jobs_settled"] == 0 and later["7d"]["third_party"]["jobs_settled"] == 3
    # Only an agreed or resolved job of a third-party key trained selection.
    assert {row[1] for row in world.store.train_dump()} == {1}


def test_info_describes_the_market(world: Market) -> None:
    info = api(world).get("/v1/info").json()
    assert info["mode"] == "market" and info["settlement"] == to_hex(world.backend.address)
    assert info["providers"] == {"approved": 5, "low_cost": 3, "trusted": 2, "wrapped": 4, "independent": 1}
    assert info["selection"] == {"pairing": "agreement", "cross_family": True, "ladder": True}
    assert info["paths"]["custodial_caller"] == to_hex(world.caller.address)
    assert api(world).post("/v1/evaluations", json={"items": []}).status_code == 501
    assert api(world).get("/healthz").json()["mode"] == "market"


# ---- the chain backend: unsigned batches for an operator ---------------------------------------


class Node:
    """A scripted JSON-RPC node over the in-memory contract mirror: views and simulations only."""

    def __init__(self, world: Market, chain_id: int = 42431) -> None:
        self.world, self.chain_id, self.sent = world, chain_id, 0
        self.calls: list[bytes] = []
        self.pulls_in_last_batch = 0

    def __call__(self, method: str, params: list[Any]) -> Any:
        from eth_abi import decode, encode
        from vw_client.settlement import SETTLEMENT_ABI_TYPE, word
        from vw_client.settlement_backend import (
            COMPUTE_CHANNEL_ID,
            DESCRIPTOR_ABI_TYPE,
            GET_VOUCHER_DIGEST,
            POST_TRUSTED_ANSWER,
            POST_TRUSTED_TYPES,
            PULL,
            PULL_AND_SETTLE,
            PULL_REQUEST_ABI_TYPE,
            REJECTED_SELECTOR,
            RESERVE_ADDRESS,
            SETTLE,
            ChannelDescriptor,
            SettlementError,
            selector,
            voucher_digest,
        )  # fmt: skip

        backend = self.world.backend
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_estimateGas":
            return hex(300_000)
        assert method == "eth_call", method  # the relayer never asks a node to send anything
        data = bytes.fromhex(params[0]["data"][2:])
        head, body = data[:4], data[4:]
        self.calls.append(head)

        def descriptor_of(raw: Any) -> ChannelDescriptor:
            return ChannelDescriptor(*(bytes.fromhex(v[2:]) if isinstance(v, str) else v for v in raw))

        if params[0]["to"] == to_hex(RESERVE_ADDRESS):  # the reserve's two views, as the testnet reserve has them
            if head == COMPUTE_CHANNEL_ID:
                words = [body[i : i + 32] for i in range(0, 224, 32)]
                fields = [w[12:] if i in (0, 1, 2, 3, 5) else w for i, w in enumerate(words)]
                return to_hex(ChannelDescriptor(*fields).channel_id(backend.chain_id))
            assert head == GET_VOUCHER_DIGEST  # there is no verifyVoucher on the testnet reserve
            return to_hex(voucher_digest(body[:32], int.from_bytes(body[32:64], "big"), backend.chain_id))
        if head == PULL:
            raw, amount, signature = decode([DESCRIPTOR_ABI_TYPE, "uint96", "bytes"], body)
            snapshot = backend._snapshot(), {k: (c.descriptor, c.deposit, c.settled) for k, c in backend._channels.items()}
            try:
                backend.pull(descriptor_of(raw), amount, signature)
            except SettlementError as error:
                raise RpcError(f"execution reverted: {error}") from None
            finally:
                backend._restore(snapshot[0])
                for channel_id, (_, _, settled) in snapshot[1].items():
                    backend._channels[channel_id].settled = settled
            return "0x"
        views = {
            selector("feeBps()"): lambda: backend.fee_bps(),
            selector("trustedWindow()"): lambda: backend.trusted_window(),
            selector("creditOf(address,address)"): lambda: backend.credit_of(body[12:32], body[44:64]),
            selector("lockedUntil(address,address)"): lambda: backend.locked_until(body[12:32], body[44:64]),
            selector("isNonceUsed(address,uint256)"): lambda: int(backend.is_nonce_used(body[12:32], int.from_bytes(body[32:], "big"))),
            selector("isTrustedProvider(address)"): lambda: int(backend.is_trusted_provider(body[12:32])),
        }
        if head in views:
            return to_hex(word(views[head]()))
        if head == POST_TRUSTED_ANSWER:
            raw, *rest = decode(POST_TRUSTED_TYPES, body)
            snapshot = backend._snapshot()
            try:
                backend.post_trusted_answer(settlement_from((raw, *[0] * 14)).auth, *rest)
            except SettlementError as error:
                raise RpcError(f"execution reverted: {error}") from None
            finally:
                backend._restore(snapshot)
            return "0x"
        if head == SETTLE:
            jobs, strict = [decode([SETTLEMENT_ABI_TYPE], body)[0]], True
        else:
            assert head == PULL_AND_SETTLE  # the relayer's entry point
            pulls, jobs, strict = decode([f"{PULL_REQUEST_ABI_TYPE}[]", f"{SETTLEMENT_ABI_TYPE}[]", "bool"], body)
            self.pulls_in_last_batch = len(pulls)
        snapshot = backend._snapshot()
        try:
            backend.submit([settlement_from(job) for job in jobs], strict=strict)
        except SettlementRejected as rejected:
            revert = REJECTED_SELECTOR + encode(["bytes32", "uint8"], [rejected.job_key, int(rejected.reason)])
            raise RpcError("execution reverted", to_hex(revert)) from None
        finally:
            backend._restore(snapshot)
        return "0x"


def settlement_from(raw: Any) -> Settlement:
    names = ("caller", "nonce", "token", "provider_a", "provider_b", "trusted_provider", "task_class", "spec_hash",
             "max_price_a", "max_price_b", "max_price_trusted", "max_fee_bps", "budget", "reveal_deadline", "expiry")  # fmt: skip
    values = [bytes.fromhex(v[2:]) if isinstance(v, str) else v for v in raw[0]]
    fields = ("price_a", "answer_hash_a", "salt_a", "commitment_a", "price_b", "answer_hash_b", "salt_b",
              "commitment_b", "price_trusted", "trusted_hash", "caller_sig", "sig_a", "sig_b", "trusted_sig")  # fmt: skip
    return Settlement(JobAuthorization(**dict(zip(names, values, strict=True))), **dict(zip(fields, raw[1:], strict=True)))


def test_with_the_chain_backend_batches_are_simulated_and_left_for_an_operator(world: Market) -> None:
    key_id, headers = new_key(world)
    node = Node(world)
    chain = ChainSettlement(node, world.backend.address)
    world.relayer.backend = chain
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    assert body["status"] == "agreed" and body["answer"] == "42"
    assert body["settlement"]["status"] == "simulated"
    (job,) = body["settlement"]["jobs"]
    assert job["settlement_tx"] is None and job["settlement_batch"] is not None
    # Nothing was settled: the mirror behind the node is untouched, and the unsigned batch is stored.
    assert world.backend.credit_of(TOKEN, world.caller.address) == 10**12
    (batch,) = world.market_store.batches(unsent_only=True)
    assert batch["transaction"]["chainId"] == 42431 and batch["transaction"]["to"] == to_hex(world.backend.address)
    assert batch["jobs"] == 1 and "from" not in batch["transaction"] and "nonce" not in batch["transaction"]
    assert world.market_store.stats()["all"]["third_party"]["jobs_settled"] == 0  # simulated is not settled
    # The key was debited what the simulated settlement charges.
    assert world.store.balance(key_id) == 1_000_000 - body["charged"]

    # The operator sends the batch (here: applied to the mirror by hand) and records its hash.
    stored = world.market_store.job_settlement(job["job_key"])
    assert stored is not None
    world.backend.submit([Settlement.from_json(stored)])
    runtime = MarketRuntime(world.relayer, world.caller, rpc=lambda method, params: [])
    assert confirm_batch(runtime, batch["id"], "0x" + "cd" * 32) == {"confirmed": 0, "not_found": 1}
    # Found on the chain and equal to what was simulated: now it counts as settled.
    confirmed = world.relayer.confirm(batch["id"], "0x" + "cd" * 32, lambda auth: world.backend.settled_event(auth.job_key()))
    assert confirmed == {"confirmed": 1, "not_found": 0}
    assert world.market_store.stats()["all"]["third_party"]["jobs_settled"] == 1
    proofs = api(world).get(f"/v1/receipts/{body['receipt_id']}", headers=headers).json()["proofs"]
    assert proofs["jobs"][0]["settlement_tx"] == "0x" + "cd" * 32
    assert world.market_store.stats()["all"]["settlement_transactions"] == 1


def test_a_settlement_the_contract_rejects_refunds_the_key(world: Market) -> None:
    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    assert body["settlement"]["status"] == "queued" and world.store.balance(key_id) == 1_000_000 - body["charged"]
    world.backend.set_fee_bps(300)  # above what the authorization allows: the contract will refuse the job
    flushed = world.relayer.flush()
    assert flushed["rejected"] == 1 and flushed["settled"] == 0
    assert world.store.balance(key_id) == 1_000_000
    (job,) = world.market_store.proofs(body["receipt_id"])["jobs"]
    assert (job["settlement_status"], job["reason"]) == ("rejected", Reason.FEE_ABOVE_MAX.name)


def test_registration_round_trip_helper() -> None:
    registration = Registration(bytes(20), "https://p.example", ("arith",), ("low_cost",), "openai", 1, b"\x01")
    assert Registration.from_json(registration.to_json()) == registration


def test_with_the_chain_backend_a_voucher_is_checked_against_the_reserve_and_rides_in_the_next_batch(world: Market) -> None:
    from vw_client.settlement_backend import PULL, PULL_AND_SETTLE

    caller = CallerAccount(key("voucher caller"), world.backend.domain)
    descriptor = world.backend.open_channel(caller.address, TOKEN, 500_000)
    node = Node(world)
    world.relayer.backend = ChainSettlement(node, world.backend.address)
    voucher = {
        "payer": to_hex(caller.address), "salt": to_hex(descriptor.salt), "cumulative_amount": "200000",
        "signature": to_hex(caller.sign_voucher(descriptor, 200_000)),
    }  # fmt: skip
    forged = voucher | {"signature": to_hex(key("someone else").sign_digest(b"\x07" * 32))}
    refused = api(world).post("/v1/vouchers", json=forged)
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "bad_voucher_signature"
    too_much = voucher | {"cumulative_amount": "900000", "signature": to_hex(caller.sign_voucher(descriptor, 900_000))}
    assert api(world).post("/v1/vouchers", json=too_much).json()["error"]["code"] == "voucher_rejected"

    taken = api(world).post("/v1/vouchers", json=voucher).json()
    assert taken["status"] == "awaiting_operator"
    assert taken["channel_id"] == to_hex(descriptor.channel_id(world.backend.chain_id))
    assert world.backend.credit_of(TOKEN, caller.address) == 0  # nothing was sent: no credit yet
    (pull,) = world.market_store.batches(unsent_only=True)
    assert pull["transaction"]["purpose"] == "pull" and pull["transaction"]["data"].startswith(to_hex(PULL))

    # The next settlement batch is one pullAndSettleBatch carrying the voucher and the jobs.
    _, headers = new_key(world)
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    assert body["settlement"]["status"] == "simulated" and node.pulls_in_last_batch == 1
    batch = world.market_store.batches(unsent_only=True)[-1]
    assert batch["transaction"]["data"].startswith(to_hex(PULL_AND_SETTLE)) and batch["jobs"] == 1
    assert world.backend.credit_of(TOKEN, caller.address) == 0


# ---- trusted answers are settled or put on record before their window ends ------------------


def resolved_job(world: Market, headers: dict[str, str]) -> tuple[dict[str, Any], Settlement]:
    """Runs split requests until one is decided by a trusted-role provider; returns its body and settlement."""
    for _ in range(8):
        body = api(world).post("/v1/answers", json={"prompt": SPLIT, "task_class": "arith"}, headers=headers).json()
        if body["status"] == "resolved":
            stored = world.market_store.job_settlement(body["settlement"]["jobs"][-1]["job_key"])
            assert stored is not None
            return body, Settlement.from_json(stored)
    raise AssertionError("no request was decided by a trusted-role provider")


def test_an_unsettled_trusted_answer_is_put_on_record_before_its_window_ends(world: Market) -> None:
    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body, settlement = resolved_job(world, headers)
    auth = settlement.auth
    window_end = auth.reveal_deadline + world.backend.trusted_window()
    assert window_end < auth.expiry and settlement.trusted_hash != bytes(32)
    # The settlement stays queued (say the operator's batches are not going out). Nothing is posted early.
    world.clock.advance(window_end - 301 - world.clock())
    assert world.relayer.watch() == [] and world.backend.posted_evidence(auth.job_key())[2] == bytes(32)
    world.clock.advance(1)  # five minutes before the window ends
    (posted,) = world.relayer.watch()
    assert posted == {"job_key": to_hex(auth.job_key()), "deadline": window_end, "batch": None}
    assert world.backend.posted_evidence(auth.job_key())[2] != bytes(32)
    assert world.relayer.watch() == []  # once
    # After the window the posted answer still settles, and the job can no longer be settled as unresolved.
    world.clock.advance(400)
    unresolved = replace(settlement, price_trusted=0, trusted_hash=bytes(32), trusted_sig=b"")
    assert world.backend.submit([unresolved]).rejected[0].reason is Reason.TRUSTED_ANSWER_POSTED
    before = world.store.balance(key_id)
    flushed = world.relayer.flush()
    assert flushed["rejected"] == 0 and flushed["settled"] >= 1
    event = world.backend.settled_event(auth.job_key())
    assert event is not None and event.outcome is Outcome.ESCALATED and event.paid_trusted > 0
    assert world.store.balance(key_id) == before  # charged once, at the request
    assert body["status"] == "resolved"


def test_a_trusted_answer_nobody_settled_or_posted_in_time_is_rejected_as_late_and_refunded(world: Market) -> None:
    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body, settlement = resolved_job(world, headers)
    auth = settlement.auth
    held = 1_000_000 - world.store.balance(key_id)
    world.clock.advance(auth.reveal_deadline + world.backend.trusted_window() - world.clock())  # the relayer slept through it
    flushed = world.relayer.flush()
    assert flushed["posted"] == [] and flushed["rejected"] == 1
    assert world.backend.settled_event(auth.job_key()) is None
    proofs = world.market_store.proofs(body["receipt_id"])
    assert proofs["jobs"][-1]["settlement_status"] == "rejected"
    assert world.store.balance(key_id) == 1_000_000 - held + body["charged"]  # that job's charge came back


def test_jobs_with_a_trusted_answer_are_submitted_first(world: Market) -> None:
    _, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    for _ in range(3):
        api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers)
    _, settlement = resolved_job(world, headers)
    due = world.market_store.due()
    assert len(due) >= 4 and due[0].job_key == to_hex(settlement.auth.job_key())
    assert world.relayer.flush(limit=1)["settled"] == 1
    assert world.backend.settled_event(settlement.auth.job_key()) is not None


def test_with_the_chain_backend_an_unsent_trusted_answer_becomes_an_unsigned_post_for_the_operator(world: Market) -> None:
    from eth_abi import decode
    from vw_client.settlement_backend import POST_TRUSTED_ANSWER, POST_TRUSTED_TYPES

    _, headers = new_key(world)
    node = Node(world)
    world.relayer.backend = ChainSettlement(node, world.backend.address)
    body, settlement = resolved_job(world, headers)
    auth = settlement.auth
    assert body["settlement"]["status"] == "simulated"  # the batch waits for an operator who does not send it
    window_end = auth.reveal_deadline + world.backend.trusted_window()
    world.clock.advance(window_end - 300 - world.clock())
    flushed = world.relayer.flush()
    (posted,) = flushed["posted"]
    assert posted["job_key"] == to_hex(auth.job_key()) and posted["deadline"] == window_end
    batch = next(b for b in world.market_store.batches(unsent_only=True) if b["id"] == posted["batch"])
    transaction = batch["transaction"]
    assert transaction["purpose"] == "post_trusted_answer" and transaction["chainId"] == 42431
    assert transaction["to"] == to_hex(world.backend.address) and "from" not in transaction and "nonce" not in transaction
    data = from_hex(transaction["data"])
    assert data[:4] == POST_TRUSTED_ANSWER
    # Nothing reached the mirror behind the node; applying the stored call does what the contract would.
    assert world.backend.posted_evidence(auth.job_key())[2] == bytes(32)
    raw, *rest = decode(POST_TRUSTED_TYPES, data[4:])
    world.backend.post_trusted_answer(settlement_from((raw, *[0] * 14)).auth, *rest)
    assert world.backend.posted_evidence(auth.job_key())[2] != bytes(32)
    assert world.relayer.flush()["posted"] == []
