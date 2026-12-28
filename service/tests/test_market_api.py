"""Market mode over HTTP: registration, both ways to pay, the ladder, receipts with proofs, public
statistics and discovery. Provider servers run on localhost from scripted answers; settlement is the
in-memory mirror of the contract; no payment and no transaction happens anywhere.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import TOKEN, Market, ProviderSpec, key, running_market
from mpp import Challenge
from vw_client.caller import CallerAccount, CallerError, verify_settlement
from vw_client.canonical import answer_hash
from vw_client.provider_protocol import Registration
from vw_client.settlement import JobAuthorization, Outcome, Reason, Settlement, from_hex, to_hex, trusted_hash
from vw_client.settlement_backend import ChainSettlement, RpcError, SettlementRejected

from vw_service import market_api
from vw_service.app import create_app
from vw_service.market_api import MarketRuntime, confirm_batch
from vw_service.relayer import STRANDED_MARGIN, endpoint_allowed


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
HOLE = "hole"  # provider b has no usable answer for it
COST = {"a": 100_000, "b": 90_000, "c": 110_000, "mid": 600_000, "top": 5_000_000}


def specs(**changes: dict[str, str]) -> list[ProviderSpec]:
    """Three low-cost providers of three families, a middle rung and a trusted provider."""
    answers = {
        "a": {AGREE: "42", SPLIT: "42", SPLIT_MID_WRONG: "40", NOBODY: "", HOLE: "42"},
        "b": {AGREE: "42", SPLIT: "41", SPLIT_MID_WRONG: "41", NOBODY: "", HOLE: ""},
        "c": {AGREE: "42", SPLIT: "42", SPLIT_MID_WRONG: "39", NOBODY: "", HOLE: "42"},
        "mid": {AGREE: "0", SPLIT: "42", SPLIT_MID_WRONG: "38", NOBODY: "", HOLE: "0"},
        "top": {AGREE: "0", SPLIT: "42", SPLIT_MID_WRONG: "42", NOBODY: "", HOLE: "0"},
    }
    for name, extra in changes.items():
        answers[name] |= extra
    families = {"a": "openai", "b": "google", "c": "mistral", "mid": "anthropic", "top": "anthropic"}
    return [
        ProviderSpec(
            name, families[name], {"mid": ("mid",), "top": ("trusted",)}.get(name, ("low_cost",)),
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
        world.market_store.set_provider(a.hex, status="approved", kind="wrapped", issued_at=registration.issued_at)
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


def test_the_market_lists_a_provider_by_the_name_and_model_it_signed_up_with(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), register=False, auto_approve=False) as world:
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        a = world.providers["a"]

        def register(name: str, model: str = "zed-7b") -> tuple[int, dict[str, Any]]:
            world.clock.advance(1)
            a.node.name, a.node.model = name, model
            response = client.post("/v1/providers", json=a.node.registration(a.endpoint).to_json())
            return response.status_code, response.json()

        def listed() -> list[tuple[str, str]]:
            return [(p["name"], p["model"]) for p in client.get("/v1/providers").json()["providers"]]

        def approve() -> None:
            world.market_store.set_provider(a.hex, status="approved", issued_at=world.market_store.providers()[0].issued_at)

        assert register(" Zed Compute ")[1]["status"] == "pending" and listed() == []
        approve()
        assert listed() == [("Zed Compute", "zed-7b")]
        assert register("Zed Compute")[1]["status"] == "approved"
        # Another name or model is not what the operator approved.
        assert register("OpenAI")[1]["status"] == "pending" and listed() == []
        approve()
        assert register("OpenAI", "gpt-6")[1]["status"] == "pending"
        for bad in ("x" * 41, "two\nlines", "right\u202eleft"):
            assert register(bad)[1]["error"]["code"] == "bad_name"
        # The operator can correct both.
        assert world.market_store.set_provider(a.hex, name="Zed", model="zed-8b")
        approve()
        assert listed() == [("Zed", "zed-8b")]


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

        def approve() -> None:
            world.market_store.set_provider(a.hex, status="approved", issued_at=world.market_store.providers()[0].issued_at)

        def offered() -> list[str]:
            return [row.address for row in world.relayer.db.providers("approved")]

        for change in (
            {"roles": ("low_cost", "trusted")},  # granting itself the trusted role
            {"task_classes": ("arith",)},
            {"family": "another-vendor"},
        ):
            approve()
            assert offered() == [a.hex]
            assert reregister(**change) == "pending", change
            assert offered() == [] and client.get("/v1/providers").json() == {"providers": []}
            stored = world.market_store.providers()[0]
            assert getattr(stored, next(iter(change))) == next(iter(change.values()))  # stored, but not in use
        # Approving again approves what is stored now; the same thing sent again stays approved.
        approve()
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
    from vw_service.market_store import MarketStore, RegistrationChanged

    store = MarketStore(open_database(str(tmp_path / "m.sqlite3")), clock=lambda: 100.0)

    def save(issued_at: int, endpoint: str = "https://one.example.com", status: str = "pending", token: str = "t1") -> bool:
        return store.save_provider(
            "0x01", endpoint, ["arith", "string"], ["low_cost"], "fam", kind="independent", status=status,
            issued_at=issued_at, signature="0x00", access_token=token,
        )  # fmt: skip

    assert save(10) and store.set_provider("0x01", status="approved", issued_at=10)
    assert save(11, token="t2") and store.providers()[0].status == "approved" and store.providers()[0].access_token == "t2"
    assert not save(11, endpoint="https://two.example.com") and not save(5)  # not newer: nothing changes
    assert store.providers()[0].endpoint == "https://one.example.com"
    assert save(12, endpoint="https://two.example.com") and store.providers("approved") == []
    assert store.providers()[0].status == "pending" and store.providers()[0].endpoint == "https://two.example.com"
    # The race: the operator reviewed registration 11 and approves it after 12 replaced it.
    with pytest.raises(RegistrationChanged, match="issued_at 12, not 11"):
        store.set_provider("0x01", status="approved", kind="wrapped", issued_at=11)
    assert (store.providers()[0].status, store.providers()[0].kind) == ("pending", "independent")
    with pytest.raises(ValueError, match="needs issued_at"):
        store.set_provider("0x01", status="approved")
    # Where the operator approves everything (auto_approve), a change is approved like a first registration.
    assert store.set_provider("0x01", status="approved", issued_at=12) and save(13, endpoint="https://three.example.com", status="approved")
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
    for _ in range(6):  # whichever pair is chosen, a pair that splits is settled by the mid provider
        body = api(world).post("/v1/answers", json={"prompt": SPLIT, "task_class": "arith"}, headers=headers).json()
        assert body["answer"] == "42"
        seen.add((body["status"], body["decided_by"]))
        if body["status"] == "resolved":
            roles = {line["role"]: line for line in body["providers"] if line["role"] != "low_cost"}
            assert set(roles) == {"mid"} and roles["mid"]["paid"] > 0 and roles["mid"]["matched_final"]
            losers = [line for line in body["providers"] if line["role"] == "low_cost" and not line["matched_final"]]
            assert len(losers) == 1 and losers[0]["paid"] == 0
            (job,) = body["settlement"]["jobs"]  # one request, one job
            event = world.backend.settled_event(from_hex(job["job_key"], 32))
            assert event is not None and event.outcome is Outcome.MID_DECIDED and event.paid_mid == roles["mid"]["paid"]
            assert event.mid_provider == world.providers["mid"].address and event.paid_trusted == 0
            assert event.charged == body["charged"]
    assert ("resolved", "mid") in seen and seen <= {("resolved", "mid"), ("agreed", "low_cost")}
    assert world.providers["top"].access.calls == 0  # the trusted provider was never asked
    assert world.backend.credit_of(TOKEN, world.providers["top"].address) == 0


def test_custodial_ladder_escalates_to_the_trusted_provider_and_the_middle_is_not_paid(world: Market) -> None:
    key_id, headers = new_key(world)
    body = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=headers).json()
    assert (body["answer"], body["status"], body["decided_by"]) == ("42", "resolved", "trusted")
    by_role = {line["role"]: line for line in body["providers"]}
    assert by_role["mid"]["answered"] and by_role["mid"]["paid"] == 0 and not by_role["mid"]["matched_final"]
    assert by_role["trusted"]["paid"] > 0 and all(line["paid"] == 0 for line in body["providers"] if line["role"] == "low_cost")
    # One job, settled once, carrying both the mid answer and the trusted answer: no job is dropped.
    (job,) = body["settlement"]["jobs"]
    assert job["settlement_status"] == "settled"
    event = world.backend.settled_event(from_hex(job["job_key"], 32))
    assert event is not None and event.outcome is Outcome.ESCALATED
    assert event.flags & 16 and not event.flags & 32 and event.paid_mid == 0  # the mid answer is carried, and unpaid
    stored = Settlement.from_json(world.market_store.job_settlement(job["job_key"]) or {})
    assert stored.mid_hash == answer_hash("38") and stored.trusted_hash == answer_hash("42")
    assert world.store.balance(key_id) == 1_000_000 - body["charged"]
    assert world.providers["top"].access.calls == world.providers["mid"].access.calls == 1
    assert sum(world.providers[name].access.calls for name in ("a", "b", "c")) == 2
    assert world.backend.posted_evidence(from_hex(job["job_key"], 32)) == (bytes(32),) * 4  # settled in time: nothing posted


def test_custodial_nonces_are_consecutive_so_jobs_share_a_nonce_bitmap_word(world: Market) -> None:
    """The contract keeps used nonces 256 to a storage word; a new word per job is what made settlement dear."""
    _, headers = new_key(world)
    nonces = []
    for prompt in (AGREE, SPLIT, SPLIT_MID_WRONG, AGREE, NOBODY, AGREE):
        body = api(world).post("/v1/answers", json={"prompt": prompt, "task_class": "arith"}, headers=headers).json()
        stored = world.market_store.job_settlement(body["settlement"]["jobs"][0]["job_key"]) or {}
        nonces.append(int(stored["auth"]["nonce"]))
    assert nonces == list(range(nonces[0], nonces[0] + 6))
    assert nonces[0] % 256 == 0 and len({n >> 8 for n in nonces}) == 1
    assert nonces[0] == int(world.clock()) << 16  # a new database starts above anything an older one used
    # Another caller has its own run, and a nonce that turns out to be used is skipped.
    other = key("other caller").address
    first = world.relayer.next_nonce(other)
    world.backend._nonces.add((other, first + 1))
    assert [world.relayer.next_nonce(other) for _ in range(2)] == [first + 2, first + 3]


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
    assert receipt["decided_by"] == "trusted"  # which rung's answer is the final one
    assert {line["role"] for line in receipt["providers"]} == {"low_cost", "mid", "trusted"}
    assert SPLIT_MID_WRONG not in str(receipt)  # no prompt text is stored
    proofs = receipt["proofs"]
    assert [job["settlement_status"] for job in proofs["jobs"]] == ["settled"]
    assert proofs["jobs"][0]["settlement_batch"] is not None and proofs["jobs"][0]["settlement_tx"] is None
    payments = proofs["upstream_payments"]
    assert {p["service"] for p in payments} == {"recorded"} and all(p["reference"].startswith("0x") for p in payments)
    assert {p["provider"] for p in payments} >= {world.providers["top"].hex, world.providers["mid"].hex}
    assert api(world).get(f"/v1/receipts/{body['receipt_id']}", headers=other).status_code == 404
    assert api(world).get(f"/v1/receipts/{body['receipt_id']}").status_code == 404
    decided = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    assert api(world).get(f"/v1/receipts/{decided['receipt_id']}", headers=headers).json()["decided_by"] == "low_cost"


# ---- non-custodial path ----------------------------------------------------------------------


def signed_request(world: Market, caller: CallerAccount, prompt: str) -> dict[str, str]:
    """A fresh proof that `caller` is asking; each one has its own time, because one is good for one proposal."""
    count = world.extra["requests"] = world.extra.get("requests", 0) + 1
    return caller.sign_request(prompt, "arith", world.relayer.now() + count % 200 - 100)


def propose(
    world: Market, caller: CallerAccount, prompt: str, budget: int = 100_000, nonce: str | None = "11", signed: bool = True
) -> dict[str, Any]:
    body: dict[str, Any] = {"prompt": prompt, "task_class": "arith", "caller": to_hex(caller.address), "budget": budget}
    if signed:
        body["request"] = signed_request(world, caller, prompt)
    response = api(world).post("/v1/jobs", json=body if nonce is None else body | {"nonce": nonce})
    assert response.status_code == 200, response.json()
    return response.json()


def sign_one(world: Market, caller: CallerAccount, proposal: dict[str, Any], prompt: str) -> dict[str, Any]:
    raw = proposal["authorization"]
    auth = JobAuthorization.from_json(raw)
    caller.check(
        auth, prompt=prompt, task_class="arith", token=TOKEN, budget=100_000, max_fee_bps=200,
        latest_expiry=int(world.clock()) + 3_600,
    )  # fmt: skip
    return {"authorization": raw, "signature": to_hex(caller.sign(auth))}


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
    assert "authorizations" not in proposal and proposal["typed_data"]["primaryType"] == "JobAuthorization"
    assert proposal["typed_data"]["domain"]["version"] == "3" and proposal["flat_fee"] == 0
    raw = proposal["authorization"]
    # One authorization names the whole ladder, and its budget covers every rung with fees.
    assert raw["mid_provider"] == world.providers["mid"].hex and raw["trusted_provider"] == world.providers["top"].hex
    prices = [int(raw[name]) for name in ("max_price_a", "max_price_b", "max_price_mid", "max_price_trusted")]
    assert all(prices) and int(raw["budget"]) == sum(price + price * 200 // 20000 for price in prices)
    assert len(proposal["quotes"]) == 4 and raw["nonce"] == "11"
    signed = sign_one(world, caller, proposal, SPLIT_MID_WRONG)
    response = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith", "authorization": signed})
    body = response.json()
    assert response.status_code == 200, body
    assert (body["answer"], body["status"], body["custody"], body["billed"]) == ("42", "resolved", "non_custodial", False)
    assert body["decided_by"] == "trusted"
    final = JobAuthorization.from_json(raw)
    event = world.backend.settled_event(final.job_key())
    assert event is not None
    verify_settlement(final, event, answer=body["answer"])
    with pytest.raises(CallerError):
        verify_settlement(final, event, answer="41")
    assert world.backend.credit_of(TOKEN, caller.address) == 300_000 - body["charged"]
    # The service's own caller account was not touched.
    assert world.backend.credit_of(TOKEN, world.caller.address) == 10**12
    # Without a nonce in the request the relayer hands out the caller's next consecutive one.
    given = [int(propose(world, caller, AGREE, nonce=None)["authorization"]["nonce"]) for _ in range(3)]
    assert given == list(range(given[0], given[0] + 3)) and given[0] % 256 == 0
    # The two-authorization request of the earlier protocol is refused outright.
    old = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorizations": [signed]})
    assert old.status_code == 422


def test_non_custodial_requests_are_checked_before_any_provider_works(world: Market) -> None:
    caller = CallerAccount(key("another caller"), world.backend.domain)
    proposal = propose(world, caller, AGREE)
    signed = sign_one(world, caller, proposal, AGREE)

    def post(authorization: dict[str, Any], prompt: str = AGREE) -> tuple[int, str]:
        response = api(world).post("/v1/answers", json={"prompt": prompt, "task_class": "arith", "authorization": authorization})
        return response.status_code, response.json()["error"]["code"]

    def resigned(**changes: str) -> dict[str, Any]:
        raw = signed["authorization"] | changes
        return {"authorization": raw, "signature": to_hex(caller.sign(JobAuthorization.from_json(raw)))}

    assert post(signed) == (402, "insufficient_credit")  # no credit at the contract yet
    world.backend.deposit(caller.address, TOKEN, 1_000_000)
    assert post(signed) == (402, "credit_not_locked")
    world.backend.lock(caller.address, TOKEN, int(world.clock()) + 86_400)
    assert post(signed, prompt=SPLIT) == (400, "bad_authorization")  # signed for another prompt
    raised = {**signed, "authorization": signed["authorization"] | {"budget": "99999999"}}
    assert post(raised) == (400, "bad_caller_signature")
    assert post(resigned(provider_a="0x" + "12" * 20)) == (400, "unknown_provider")
    # The mid rung: its provider must hold the mid role and be on the contract's mid allowlist, be a fifth
    # party, and come with a price; a trusted provider is not a mid provider.
    top, mid = world.providers["top"].hex, world.providers["mid"].hex
    assert post(resigned(mid_provider=world.providers["c"].hex)) == (400, "wrong_role")
    assert post(resigned(mid_provider=top)) == (400, "wrong_role")
    assert post(resigned(mid_provider=mid, trusted_provider=mid)) == (400, "wrong_role")
    assert post(resigned(max_price_mid="0")) == (400, "bad_authorization")
    assert post(resigned(mid_provider="0x" + "00" * 20)) == (400, "bad_authorization")  # a price for nobody
    world.backend.set_mid_provider(world.providers["mid"].address, False)
    assert post(signed) == (400, "wrong_role")
    world.backend.set_mid_provider(world.providers["mid"].address)
    assert all(provider.access.calls == 0 for provider in world.providers.values())
    # A job without a middle rung (zero mid provider, zero mid price) is a valid job.
    plain = resigned(mid_provider="0x" + "00" * 20, max_price_mid="0", nonce="12")
    assert api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorization": plain}).status_code == 200
    assert api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorization": signed}).status_code == 200
    assert post(signed) == (409, "nonce_used")


def test_a_provider_without_an_answer_is_replaced_and_the_customer_sees_none_of_it(world: Market) -> None:
    """Custodial path: one request, one job, no commitment that is never opened, nothing to wait for."""
    _, headers = new_key(world)
    silent = world.providers["b"].hex
    for _ in range(6):
        body = api(world).post("/v1/answers", json={"prompt": HOLE, "task_class": "arith"}, headers=headers).json()
        assert (body["status"], body["answer"]) == ("agreed", "42") and len(body["settlement"]["jobs"]) == 1
        assert silent not in {line["provider"] for line in body["providers"]}
        assert body["settlement"]["status"] == "settled"
    assert world.providers["b"].node.watch() == [] and world.providers["a"].node.watch() == []
    assert world.providers["b"].access.calls <= 1  # asked once whether it has an answer, then passed over


def test_every_prepare_is_recorded_with_its_request_even_for_a_provider_left_out(
    world: Market, caplog: pytest.LogCaptureFixture
) -> None:
    """Routing studies need the calls nobody used: a provider asked to prepare and then passed over has no
    job, so its row in market_prepares is the only record that it was asked and what it said."""
    world.relayer.market = replace(world.relayer.market, release="rel-test")
    _, headers = new_key(world)
    silent = world.providers["b"].hex
    with caplog.at_level("INFO"):
        body = api(world).post("/v1/answers", json={"prompt": HOLE, "task_class": "arith"}, headers=headers).json()
    assert body["status"] == "agreed"
    (job_key,) = [job["job_key"] for job in body["settlement"]["jobs"]]
    with world.relayer.db._db.begin(False) as con:
        (ref, tag) = con.execute("SELECT request_ref, release_tag FROM market_jobs WHERE job_key = ?", (job_key,)).fetchone()
        rows = con.execute(
            "SELECT provider, ready, in_job, job_key, release_tag, task_class FROM market_prepares WHERE request_ref = ?", (ref,)
        ).fetchall()
    assert ref.startswith("req_") and tag == "rel-test"
    by_provider = {row[0]: row[1:] for row in rows}
    in_pair = {line["provider"] for line in body["providers"] if line["role"] == "low_cost"}
    assert by_provider[silent][:3] == (0, 0, job_key)  # said no, named in no job, filed under the request's job
    for provider in in_pair:
        assert by_provider[provider][:3] == (1, 1, job_key)
    assert {row[3:] for row in by_provider.values()} == {("rel-test", "arith")}
    events = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    timing = next(e for e in events if e["event"] == "job_timing")
    assert timing["request_ref"] == ref and timing["task_class"] == "arith" and job_key in timing["jobs"]
    scores = [e for e in events if e["event"] == "pair_scores" and e["request_ref"] == ref]
    assert scores, "every proposal logs the pairs it could have taken"
    candidates = json.loads(scores[-1]["candidates"])
    assert sorted(json.loads(scores[-1]["chosen"])) == sorted(in_pair)
    assert candidates and all(c["full"] >= c["current"] for c in candidates)  # a split can also reach the last rung


def test_a_funded_caller_signs_once_because_the_pair_is_asked_before_the_authorization_is_written(world: Market) -> None:
    caller = CallerAccount(key("caller who signs once"), world.backend.domain)
    world.fund(caller.address, 200_000)
    silent = world.providers["b"].address
    for nonce in range(11, 17):
        proposal = propose(world, caller, HOLE, nonce=str(nonce))
        auth = JobAuthorization.from_json(proposal["authorization"])
        assert silent not in (auth.provider_a, auth.provider_b)
        signed = sign_one(world, caller, proposal, HOLE)
        body = api(world).post("/v1/answers", json={"prompt": HOLE, "task_class": "arith", "authorization": signed}).json()
        assert (body["status"], body["answer"]) == ("agreed", "42")
    # Unsigned proposals make providers work for nothing, so only so many per caller per hour are prepared.
    world.relayer.market = replace(world.relayer.market, prepare_unsigned_per_hour=2)
    world.relayer._unsigned.clear()
    assert [world.relayer.may_prepare(caller.address, "arith") for _ in range(3)] == [True, True, False]
    world.clock.advance(3601)
    assert world.relayer.may_prepare(caller.address, "arith")
    # A caller without locked credit at the contract is never prepared for: anybody can name any address.
    assert not world.relayer.may_prepare(key("nobody in particular").address, "arith")


def test_providers_are_asked_only_when_the_caller_key_signed_the_request(world: Market) -> None:
    """Anybody can name a funded caller in a proposal request. Without the caller's signature nobody is asked
    to work, and the caller's hourly allowance of prepared proposals is not touched."""
    caller = CallerAccount(key("funded caller somebody names"), world.backend.domain)
    stranger = CallerAccount(key("stranger"), world.backend.domain)
    world.fund(caller.address, 200_000)

    def calls() -> int:
        return sum(provider.access.calls for provider in world.providers.values())

    for nonce in range(11, 17):
        assert propose(world, caller, HOLE, nonce=str(nonce), signed=False)["prepared"] is False
    assert calls() == 0 and world.relayer._unsigned.get(caller.address, []) == []

    def ask(request: dict[str, str], prompt: str = HOLE) -> Any:
        body = {"prompt": prompt, "task_class": "arith", "caller": to_hex(caller.address), "budget": 100_000}
        return api(world).post("/v1/jobs", json=body | {"request": request})

    now = world.relayer.now()
    # Signed by another key, or by the caller for another prompt or task class: refused, and nobody is asked.
    for request in (
        stranger.sign_request(HOLE, "arith", now), caller.sign_request(AGREE, "arith", now), caller.sign_request(HOLE, "trace", now),
    ):  # fmt: skip
        refused = ask(request)
        assert refused.status_code == 401 and refused.json()["error"]["code"] == "bad_request_signature"
    # Too old or too far ahead.
    for issued_at in (now - 301, now + 301):
        refused = ask(caller.sign_request(HOLE, "arith", issued_at))
        assert refused.status_code == 400 and refused.json()["error"]["code"] == "stale_request"
    assert calls() == 0

    # Signed by the caller key: the pair is asked, once per signature.
    request = caller.sign_request(HOLE, "arith", now)
    first = ask(request)
    assert first.status_code == 200 and first.json()["prepared"] is True and calls() > 0
    asked = calls()
    replayed = ask(request)
    assert replayed.status_code == 409 and replayed.json()["error"]["code"] == "request_replayed"
    assert calls() == asked and len(world.relayer._unsigned[caller.address]) == 1
    # A used request is forgotten only when it is too old to be accepted again.
    world.clock.advance(301)
    assert ask(request).json()["error"]["code"] == "stale_request"
    assert world.relayer._requests_seen and ask(caller.sign_request(HOLE, "arith", world.relayer.now())).status_code == 200
    assert list(world.relayer._requests_seen.values()) == [world.relayer.now()]


def test_proposal_requests_are_limited_per_requester_address(world: Market) -> None:
    config = replace(world.settings.market, jobs_per_ip_per_minute=3)  # type: ignore[type-var]
    app = create_app(replace(world.settings, market=config), market=MarketRuntime(world.relayer, world.caller), store=world.store)
    client = TestClient(app)
    body = {"prompt": AGREE, "task_class": "arith", "caller": to_hex(key("anybody").address), "budget": 100_000}
    statuses = [client.post("/v1/jobs", json=body).status_code for _ in range(5)]
    assert statuses == [200, 200, 200, 429, 429]
    limited = client.post("/v1/jobs", json=body)
    assert limited.json()["error"]["code"] == "rate_limited" and int(limited.headers["Retry-After"]) <= 60
    assert client.get("/v1/info").status_code == 200  # the limit is on proposals only
    world.clock.advance(60)
    assert client.post("/v1/jobs", json=body).status_code == 200


def test_without_the_question_first_a_provider_declines_and_the_caller_signs_again(world: Market) -> None:
    """An unfunded caller's proposal is written without asking the providers. If it names one that has no
    answer, that provider declines to commit, the job is not run, and the next proposal passes it over."""
    caller = CallerAccount(key("caller who signs twice"), world.backend.domain)
    silent = world.providers["b"].address
    for _ in range(40):
        proposal = propose(world, caller, HOLE)
        auth = JobAuthorization.from_json(proposal["authorization"])
        if silent in (auth.provider_a, auth.provider_b):
            break
    else:
        raise AssertionError("the provider without an answer was never proposed")
    assert world.providers["b"].access.calls == 0  # nothing was asked of it yet
    world.fund(caller.address, 200_000)
    signed = sign_one(world, caller, proposal, HOLE)
    refused = api(world).post("/v1/answers", json={"prompt": HOLE, "task_class": "arith", "authorization": signed})
    error = refused.json()["error"]
    assert refused.status_code == 409 and error["code"] == "provider_declined" and error["declined"] == [to_hex(silent)]
    assert not world.backend.is_nonce_used(caller.address, auth.nonce) and world.backend.events == []
    assert world.market_store.open_budget(to_hex(caller.address)) == 0  # an abandoned job reserves nothing
    again = propose(world, caller, HOLE, nonce="12")
    second = JobAuthorization.from_json(again["authorization"])
    assert silent not in (second.provider_a, second.provider_b)
    body = api(world).post(
        "/v1/answers", json={"prompt": HOLE, "task_class": "arith", "authorization": sign_one(world, caller, again, HOLE)}
    ).json()
    assert (body["status"], body["answer"]) == ("agreed", "42")


def test_the_flat_fee_is_in_the_price_the_budget_the_authorization_and_the_receipt(world: Market) -> None:
    world.backend.set_flat_fee(2_500)
    assert api(world).get("/v1/info").json()["flat_fee"] == 2_500
    key_id, headers = new_key(world)
    quote = world.relayer.worst_case("arith")
    world.backend.set_flat_fee(0)
    assert quote == world.relayer.worst_case("arith") + 2_500  # the per-answer price includes it, once
    world.backend.set_flat_fee(2_500)
    # Custodial: the key pays the two prices, the caller's half of the percentage fee, and the flat fee.
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    paid = sum(line["paid"] for line in body["providers"])
    assert body["status"] == "agreed" and body["flat_fee"] == 2_500 and body["charged"] == paid + body["fee"]
    assert body["fee"] > 2_500 and world.store.balance(key_id) == 1_000_000 - body["charged"]
    receipt = api(world).get(f"/v1/receipts/{body['receipt_id']}", headers=headers).json()
    assert receipt["flat_fee"] == 2_500 and receipt["fee"] == body["fee"]
    stored = Settlement.from_json(world.market_store.job_settlement(body["settlement"]["jobs"][0]["job_key"]) or {})
    assert stored.auth.max_flat_fee == 2_500  # custodial: exactly the contract's flat fee
    event = world.backend.settled_event(stored.auth.job_key())
    assert event is not None and (event.flat_fee, event.charged) == (2_500, body["charged"])
    # No answer: nothing is charged, the flat fee included.
    body = api(world).post("/v1/answers", json={"prompt": NOBODY, "task_class": "arith"}, headers=headers).json()
    assert (body["status"], body["charged"], body["fee"], body["flat_fee"]) == ("no_answer", 0, 0, 0)
    # Non-custodial: the proposal names the flat fee, the budget covers it, the caller checks it before signing.
    caller = CallerAccount(key("caller who reads the flat fee"), world.backend.domain)
    world.fund(caller.address, 300_000)
    proposal = propose(world, caller, AGREE)
    raw = proposal["authorization"]
    prices = [int(raw[name]) for name in ("max_price_a", "max_price_b", "max_price_mid", "max_price_trusted")]
    assert (proposal["flat_fee"], raw["max_flat_fee"]) == (2_500, "2500")
    assert int(raw["budget"]) == sum(price + price * 200 // 20000 for price in prices) + 2_500
    auth = JobAuthorization.from_json(raw)
    asked = {"prompt": AGREE, "task_class": "arith", "token": TOKEN, "budget": 100_000, "max_fee_bps": 200,
             "latest_expiry": int(world.clock()) + 3_600}  # fmt: skip
    with pytest.raises(CallerError, match="larger flat fee"):
        caller.check(auth, max_flat_fee=2_499, **asked)
    caller.check(auth, max_flat_fee=2_500, **asked)
    signed = {"authorization": raw, "signature": to_hex(caller.sign(auth))}
    # The owner raises the flat fee after the caller signed: the job would be rejected, so it is not run.
    world.backend.set_flat_fee(2_501)
    refused = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorization": signed})
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "flat_fee_above_max"
    assert refused.json()["error"]["flat_fee"] == 2_501
    world.backend.set_flat_fee(2_500)
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorization": signed}).json()
    assert body["status"] == "agreed" and body["flat_fee"] == 2_500
    verify_settlement(auth, world.backend.settled_event(auth.job_key()), answer=body["answer"])  # type: ignore[arg-type]


def test_deposit_caps_are_published_and_a_voucher_over_them_gets_a_clear_refusal(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market_api, "INFO_STALE_SECONDS", 0)  # the contract changes within the test
    held = world.backend.total_credit(TOKEN)
    assert api(world).get("/v1/info").json()["deposit_caps"] == {
        "max_credit_per_account": None, "max_total_per_token": None, "total_credit": held, "room": None,
    }  # fmt: skip
    world.backend.set_caps(100_000, held + 150_000)
    info = api(world).get("/v1/info").json()["deposit_caps"]
    assert (info["max_credit_per_account"], info["max_total_per_token"], info["room"]) == (100_000, held + 150_000, 150_000)
    unpaid = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})
    assert unpaid.status_code == 402 and unpaid.json()["error"]["deposit_caps"]["max_credit_per_account"] == 100_000
    caller = CallerAccount(key("capped caller"), world.backend.domain)
    descriptor = world.backend.open_channel(caller.address, TOKEN, 500_000)

    def voucher(amount: int) -> dict[str, str]:
        return {
            "payer": to_hex(caller.address), "salt": to_hex(descriptor.salt), "cumulative_amount": str(amount),
            "signature": to_hex(caller.sign_voucher(descriptor, amount)),
        }  # fmt: skip

    # What a caller may still bring in is in the proposal, before it signs any voucher.
    credit = propose(world, caller, AGREE)["credit"]
    assert (credit["credit"], credit["room"], credit["max_credit_per_account"]) == (0, 100_000, 100_000)
    refused = api(world).post("/v1/vouchers", json=voucher(300_000))
    error = refused.json()["error"]
    assert refused.status_code == 409 and error["code"] == "deposit_cap_exceeded" and error["room"] == 100_000
    assert "at most 100000 more" in error["message"] and world.backend.credit_of(TOKEN, caller.address) == 0
    # A voucher sized under the cap is taken; the larger one stays valid for later.
    assert api(world).post("/v1/vouchers", json=voucher(100_000)).json()["received"] == 100_000
    assert propose(world, caller, AGREE)["credit"]["room"] == 0
    # The cap on the token's total binds the same way.
    world.backend.set_caps(0, held + 120_000)
    error = api(world).post("/v1/vouchers", json=voucher(300_000)).json()["error"]
    assert error["code"] == "deposit_cap_exceeded" and error["room"] == 20_000
    assert api(world).post("/v1/vouchers", json=voucher(120_000)).json()["received"] == 20_000
    # With the chain backend the same refusal comes from the simulated pull.
    world.relayer.backend = ChainSettlement(Node(world), world.backend.address)
    error = api(world).post("/v1/vouchers", json=voucher(300_000)).json()["error"]
    assert error["code"] == "deposit_cap_exceeded" and error["room"] == 0


def test_open_jobs_reserve_the_callers_credit(world: Market) -> None:
    """Budgets of jobs that are not settled yet count against the credit: the contract does not check that."""
    caller = CallerAccount(key("thin caller"), world.backend.domain)
    budget = int(propose(world, caller, NOBODY, budget=20_000)["authorization"]["budget"])
    world.fund(caller.address, budget + 100)
    # Proposed for a funded caller, the pair is asked first: nobody has an answer, so the job is run with
    # commitments that are never opened (there is no other pair) and ends without an answer.
    first = sign_one(world, caller, propose(world, caller, NOBODY, budget=20_000), NOBODY)
    body = api(world).post("/v1/answers", json={"prompt": NOBODY, "task_class": "arith", "authorization": first}).json()
    assert body["status"] == "no_answer" and body["settlement"]["status"] == "queued"
    assert world.market_store.open_budget(to_hex(caller.address)) == budget
    second = sign_one(world, caller, propose(world, caller, AGREE, budget=60_000, nonce="21"), AGREE)
    refused = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith", "authorization": second})
    assert refused.status_code == 402 and refused.json()["error"]["code"] == "insufficient_credit"
    assert refused.json()["error"]["required"] == budget + int(second["authorization"]["budget"])


def signed_for(world: Market, caller: CallerAccount, prompt: str, budget: int, nonce: str) -> tuple[JobAuthorization, bytes]:
    proposal = api(world).post(
        "/v1/jobs",
        json={"prompt": prompt, "task_class": "arith", "caller": to_hex(caller.address), "budget": budget, "nonce": nonce},
    ).json()
    auth = JobAuthorization.from_json(proposal["authorization"])
    return auth, caller.sign(auth)


def test_requests_arriving_together_cannot_be_admitted_against_the_same_credit(world: Market) -> None:
    """The credit check and the count of what it covers are one locked step: a request that has been
    admitted and whose jobs are not recorded yet already counts."""
    import threading

    from vw_service.errors import ApiError

    caller = CallerAccount(key("one job of credit"), world.backend.domain)
    first = signed_for(world, caller, AGREE, 20_000, "31")
    second = signed_for(world, caller, AGREE, 20_000, "41")
    world.fund(caller.address, first[0].budget)  # covers one of the two requests

    admitted, go = threading.Event(), threading.Event()
    inner = world.relayer._run

    def held(*args: Any, **kwargs: Any) -> Any:
        admitted.set()
        assert go.wait(10)
        return inner(*args, **kwargs)

    world.relayer._run = held  # type: ignore[method-assign]
    results: list[Any] = []
    thread = threading.Thread(target=lambda: results.append(world.relayer.answer_signed(AGREE, "arith", *first, channel_id=None)))
    thread.start()
    try:
        assert admitted.wait(10)
        # The first request's providers are working; nothing of it is in the database yet.
        assert world.market_store.open_budget(to_hex(caller.address)) == 0
        with pytest.raises(ApiError) as refused:
            world.relayer.answer_signed(AGREE, "arith", *second, channel_id=None)
        assert refused.value.code == "insufficient_credit"
        with pytest.raises(ApiError) as again:  # the same signed job, sent again while it runs
            world.relayer.answer_signed(AGREE, "arith", *first, channel_id=None)
        assert again.value.code == "job_known"
    finally:
        go.set()
        thread.join(20)
    world.relayer._run = inner  # type: ignore[method-assign]
    assert results and results[0].status == "agreed"
    assert world.relayer._admitted_budget == {} and world.relayer._admitted_keys == set()
    # Recorded now, and still refused when replayed: the providers are not put to work twice for one job.
    with pytest.raises(ApiError) as replayed:
        world.relayer.answer_signed(AGREE, "arith", *first, channel_id=None)
    assert replayed.value.code in ("nonce_used", "job_known")  # settled already here; queued jobs give job_known
    # A request that fails after admission gives its count back.
    world.fund(caller.address, 10**9)
    third = signed_for(world, caller, AGREE, 20_000, "51")

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("provider pool died")

    world.relayer._run = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        world.relayer.answer_signed(AGREE, "arith", *third, channel_id=None)
    world.relayer._run = inner  # type: ignore[method-assign]
    assert world.relayer._admitted_budget == {} and world.relayer._admitted_keys == set()
    assert world.relayer.answer_signed(AGREE, "arith", *third, channel_id=None).status == "agreed"


def test_two_flushes_that_read_the_same_queue_refund_a_rejected_job_once(world: Market) -> None:
    """The service's own flush and `admin flush` in another process can both read a job as queued."""
    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    assert world.store.balance(key_id) == 1_000_000 - body["charged"]
    world.backend.set_fee_bps(300)  # the contract will refuse the job
    stale = world.market_store.due()
    assert world.relayer.flush()["rejected"] == 1 and world.store.balance(key_id) == 1_000_000
    world.market_store.due = lambda limit=200: stale  # type: ignore[method-assign]
    world.relayer.flush()  # the other flush, acting on what it read before
    assert world.store.balance(key_id) == 1_000_000
    assert [ref for _, _, ref in world.store.ledger_entries(key_id) if ref.startswith("refund:")] == [f"refund:{body['receipt_id']}"]
    # The same for a job that expired in the queue.
    world.backend.set_fee_bps(200)
    del world.market_store.due  # type: ignore[attr-defined]
    late = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    world.clock.advance(30 * 86_400)
    stale = world.market_store.due()
    world.relayer.flush()
    world.market_store.due = lambda limit=200: stale  # type: ignore[method-assign]
    world.relayer.flush()
    assert world.store.balance(key_id) == 1_000_000
    assert len([ref for _, _, ref in world.store.ledger_entries(key_id) if ref == f"refund:{late['receipt_id']}"]) == 1


def test_rejecting_a_custodial_job_and_refunding_it_is_one_database_transaction(world: Market) -> None:
    """A job is never left rejected without its refund: if the refund cannot be written, neither is the mark."""
    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    job_key = body["settlement"]["jobs"][0]["job_key"]
    world.backend.set_fee_bps(300)  # the contract will refuse the job
    inner = world.store.credit_in

    def dies(con: Any, key: int, amount: int, reference: str) -> None:
        inner(con, key, amount, reference)  # the credit is written, and then the transaction fails
        raise OSError("database went away")

    world.store.credit_in = dies  # type: ignore[method-assign]
    with pytest.raises(OSError):
        world.relayer.flush()
    status = world.market_store.proofs(body["receipt_id"])["jobs"][0]["settlement_status"]
    assert status == "queued" and world.store.balance(key_id) == 1_000_000 - body["charged"]
    assert not [ref for _, _, ref in world.store.ledger_entries(key_id) if ref.startswith("refund:")]
    world.store.credit_in = inner  # type: ignore[method-assign]
    assert world.relayer.flush()["rejected"] == 1
    proof = world.market_store.proofs(body["receipt_id"])["jobs"][0]
    assert (proof["settlement_status"], proof["reason"]) == ("rejected", "FEE_ABOVE_MAX")
    assert world.store.balance(key_id) == 1_000_000
    assert [ref for _, _, ref in world.store.ledger_entries(key_id) if ref.startswith("refund:")] == [f"refund:{body['receipt_id']}"]
    # A job of a key that no longer exists is not rejected half-way either: the whole step fails, loudly.
    assert world.market_store.reject([], "X") == [] and job_key


def test_a_queued_settlement_of_the_earlier_contract_version_is_rejected_and_refunded(world: Market) -> None:
    """Jobs stored before the mid rung carry a 15-field authorization the contract no longer takes."""
    import json

    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    old = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    new = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    job_key = old["settlement"]["jobs"][0]["job_key"]
    stored = world.market_store.job_settlement(job_key) or {}
    for name in ("price_mid", "mid_hash", "mid_sig"):
        del stored[name]
    del stored["auth"]["mid_provider"], stored["auth"]["max_price_mid"]
    with world.store.database.begin(True) as con:
        con.execute("UPDATE market_jobs SET settlement = ? WHERE job_key = ?", (json.dumps(stored), job_key))
    flushed = world.relayer.flush()
    assert (flushed["settled"], flushed["rejected"]) == (1, 1)  # the unreadable job does not hold up the batch
    proof = world.market_store.proofs(old["receipt_id"])["jobs"][0]
    assert (proof["settlement_status"], proof["reason"]) == ("rejected", "OLD_FORMAT")
    assert world.store.balance(key_id) == 1_000_000 - new["charged"]


def test_trials_arriving_together_cannot_all_pass_under_the_daily_trial_budget(tmp_path: Path) -> None:
    import threading

    from vw_service.market_api import TRIAL_BUCKET

    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        settings = replace(market.settings, trial_daily_spend_cap_nano=1)  # room for one trial run
        client = TestClient(create_app(settings, market=MarketRuntime(market.relayer, market.caller), store=market.store))
        running, go = threading.Event(), threading.Event()
        inner = market.relayer.answer_custodial

        def held(*args: Any, **kwargs: Any) -> Any:
            running.set()
            assert go.wait(10)
            return inner(*args, **kwargs)

        market.relayer.answer_custodial = held  # type: ignore[method-assign]
        first: list[Any] = []
        thread = threading.Thread(target=lambda: first.append(client.post("/v1/try", json={"prompt": AGREE, "task_class": "arith"})))
        thread.start()
        try:
            assert running.wait(10) and market.store.spend_today(TRIAL_BUCKET) == 0  # nothing is spent yet
            second = client.post("/v1/try", json={"prompt": AGREE, "task_class": "arith"})
            assert second.status_code == 429 and second.json()["error"]["code"] == "trial_budget_exhausted"
        finally:
            go.set()
            thread.join(20)
        assert first[0].status_code == 200 and market.store.spend_today(TRIAL_BUCKET) > 0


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
    # Which rung decided: two by the pair agreeing, the split one by the trusted provider past the mid rung.
    assert day["third_party"]["jobs_decided_by"] == {"low_cost": 2, "mid": 0, "trusted": 1, "nobody": 0}
    assert day["trial"]["jobs_decided_by"]["low_cost"] == 1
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
    assert info["providers"] == {"approved": 5, "low_cost": 3, "mid": 1, "trusted": 1, "wrapped": 4, "independent": 1}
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
            POST_MID_ANSWER,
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
        if method == "eth_getBlockByNumber":
            return {"number": hex(1_000), "timestamp": hex(backend.now())}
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
            selector("flatFee()"): lambda: backend.flat_fee(),
            selector("maxCreditPerAccount()"): lambda: backend.max_credit_per_account(),
            selector("maxTotalPerToken()"): lambda: backend.max_total_per_token(),
            selector("totalCredit(address)"): lambda: backend.total_credit(body[12:32]),
            selector("trustedWindow()"): lambda: backend.trusted_window(),
            selector("creditOf(address,address)"): lambda: backend.credit_of(body[12:32], body[44:64]),
            selector("lockedUntil(address,address)"): lambda: backend.locked_until(body[12:32], body[44:64]),
            selector("isNonceUsed(address,uint256)"): lambda: int(backend.is_nonce_used(body[12:32], int.from_bytes(body[32:], "big"))),
            selector("isTrustedProvider(address)"): lambda: int(backend.is_trusted_provider(body[12:32])),
            selector("isMidProvider(address)"): lambda: int(backend.is_mid_provider(body[12:32])),
        }
        if head in views:
            return to_hex(word(views[head]()))
        if head == selector("postedEvidence(bytes32)"):
            return to_hex(b"".join(backend.posted_evidence(body[:32])))
        if head in (POST_TRUSTED_ANSWER, POST_MID_ANSWER):
            raw, *rest = decode(POST_TRUSTED_TYPES, body)
            snapshot = backend._snapshot()
            try:
                post = backend.post_mid_answer if head == POST_MID_ANSWER else backend.post_trusted_answer
                post(settlement_from((raw, *[0] * 17)).auth, *rest)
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
    names = ("caller", "nonce", "token", "provider_a", "provider_b", "mid_provider", "trusted_provider", "task_class",
             "spec_hash", "max_price_a", "max_price_b", "max_price_mid", "max_price_trusted", "max_fee_bps", "max_flat_fee",
             "budget", "reveal_deadline", "expiry")  # fmt: skip
    values = [bytes.fromhex(v[2:]) if isinstance(v, str) else v for v in raw[0]]
    fields = ("price_a", "answer_hash_a", "salt_a", "commitment_a", "price_b", "answer_hash_b", "salt_b",
              "commitment_b", "price_mid", "mid_hash", "price_trusted", "trusted_hash", "caller_sig", "sig_a", "sig_b",
              "mid_sig", "trusted_sig")  # fmt: skip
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
    runtime = MarketRuntime(world.relayer, world.caller, rpc=lambda method, params: "0x10" if method == "eth_blockNumber" else [])
    assert confirm_batch(runtime, batch["id"], "0x" + "cd" * 32) == {"confirmed": 0, "not_found": 1}
    # No event was found, so the batch is not recorded as sent on the operator's word.
    assert world.market_store.batches(unsent_only=True)[0]["tx_hash"] is None
    # Found on the chain and equal to what was simulated: now it counts as settled.
    confirmed = world.relayer.confirm(batch["id"], "0x" + "cd" * 32, lambda auth: world.backend.settled_event(auth.job_key()))
    assert confirmed == {"confirmed": 1, "not_found": 0}
    assert world.market_store.stats()["all"]["third_party"]["jobs_settled"] == 1
    proofs = api(world).get(f"/v1/receipts/{body['receipt_id']}", headers=headers).json()["proofs"]
    assert proofs["jobs"][0]["settlement_tx"] == "0x" + "cd" * 32
    assert world.market_store.stats()["all"]["settlement_transactions"] == 1


def test_a_job_stranded_in_a_batch_that_never_settled_is_refunded_once_it_can_no_longer_settle(world: Market) -> None:
    """The pilot blocker: a batch that is never sent (or never confirmed) must not keep a customer's money.
    After the job's expiry the contract refuses any settlement, so an unused nonce then means it never will
    settle; a used one means a transaction this service did not see through, which is left to the operator."""
    key_id, headers = new_key(world)
    world.relayer.backend = ChainSettlement(Node(world), world.backend.address)
    bodies = [
        api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json() for _ in range(2)
    ]
    assert [b["settlement"]["status"] for b in bodies] == ["simulated", "simulated"]
    charged = sum(b["charged"] for b in bodies)
    assert world.store.balance(key_id) == 1_000_000 - charged
    sent, lost = (b["settlement"]["jobs"][0]["job_key"] for b in bodies)
    stored = world.market_store.job_settlement(sent)
    assert stored is not None
    world.backend.submit([Settlement.from_json(stored)])  # settled on chain, but never confirmed here
    # Before expiry (plus the margin) nothing is decided.
    world.relayer.flush()
    assert world.store.balance(key_id) == 1_000_000 - charged
    expiry = max(job.expiry for job in world.market_store.stranded(2**62))
    world.clock.advance(expiry - world.relayer.now() + STRANDED_MARGIN + 1)
    # A relayer without the service's billing hook (the admin CLI's) never refunds: it would give back the
    # wrong amount for a job billed per job.
    world.relayer.refunds_stranded = False
    assert world.relayer.flush()["rejected"] == 0 and world.store.balance(key_id) == 1_000_000 - charged
    world.relayer.refunds_stranded = True
    # A node that answers the nonce read with nothing decides nothing: no refund on an empty answer.
    healthy = world.relayer.backend
    world.relayer.backend = ChainSettlement(lambda m, p: "0x" if m == "eth_call" else Node(world)(m, p), world.backend.address)
    assert world.relayer.flush()["rejected"] == 0 and world.store.balance(key_id) == 1_000_000 - charged
    world.relayer.backend = healthy
    assert world.relayer.flush()["rejected"] == 1
    sent_body = bodies[0]
    assert world.store.balance(key_id) == 1_000_000 - sent_body["charged"]  # the lost job's price came back
    jobs = {j["job_key"]: j for b in bodies for j in world.market_store.proofs(b["receipt_id"])["jobs"]}
    assert jobs[lost]["settlement_status"] == "rejected" and jobs[lost]["reason"].startswith("EXPIRED_UNSETTLED")
    assert jobs[sent]["settlement_status"] == "simulated" and jobs[sent]["reason"].startswith("STRANDED_NONCE_USED")
    # Once each: further passes neither refund again nor re-read the job left for the operator.
    world.relayer.flush()
    assert world.store.balance(key_id) == 1_000_000 - sent_body["charged"] and world.market_store.stranded(2**62) == []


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

    # The operator says the pull was sent. That alone does not take the voucher out of the next batch:
    # the transaction must exist, have succeeded, and carry the contract's Pulled event for this voucher.
    from vw_service.market_api import PULLED_TOPIC

    tx = "0x" + "ab" * 32

    def log(address: bytes, payer: bytes, amount: int) -> dict[str, Any]:
        topics = [to_hex(PULLED_TOPIC), to_hex(bytes(12) + payer), to_hex(bytes(12) + TOKEN)]
        return {"address": to_hex(address), "topics": topics, "data": to_hex(amount.to_bytes(32, "big") * 2)}

    contract = world.backend.address
    receipts: list[Any] = [
        None,  # no such transaction
        {"status": "0x0", "logs": [log(contract, caller.address, 200_000)]},  # it reverted
        {"status": "0x1", "logs": []},  # some other transaction
        {"status": "0x1", "logs": [log(bytes.fromhex("77" * 20), caller.address, 200_000)]},  # another contract's log
        {"status": "0x1", "logs": [log(contract, key("someone else").address, 200_000)]},  # another payer
        {"status": "0x1", "logs": [log(contract, caller.address, 100_000)]},  # an older, smaller voucher
        {"status": "0x1", "logs": [{"address": to_hex(contract), "topics": [], "data": "0x"}]},  # malformed
    ]
    for receipt in receipts:
        runtime = MarketRuntime(world.relayer, world.caller, rpc=lambda method, params, receipt=receipt: receipt)
        assert confirm_batch(runtime, pull["id"], tx) == {"confirmed": 0, "not_found": 0, "pulled": False}
        assert pull["id"] in [b["id"] for b in world.market_store.batches(unsent_only=True)]
        assert len(world.relayer._pending_vouchers()) == 1
    assert world.relayer.confirm(pull["id"], tx, lambda auth: None)["pulled"] is False  # no way to check: not recorded
    good = {"status": "0x1", "logs": [log(contract, caller.address, 200_000)]}
    runtime = MarketRuntime(world.relayer, world.caller, rpc=lambda method, params: good)
    assert confirm_batch(runtime, pull["id"], tx) == {"confirmed": 0, "not_found": 0, "pulled": True}
    assert world.relayer._pending_vouchers() == []


# ---- trusted answers are settled or put on record before their window ends ------------------


def resolved_job(world: Market, headers: dict[str, str], prompt: str = SPLIT_MID_WRONG) -> tuple[dict[str, Any], Settlement]:
    """Runs a split request until one is resolved above the pair; returns its body and settlement.
    SPLIT_MID_WRONG: the mid answer matches neither, the trusted provider decides, both answers are carried.
    SPLIT: the mid provider decides and only its answer is carried."""
    for _ in range(8):
        body = api(world).post("/v1/answers", json={"prompt": prompt, "task_class": "arith"}, headers=headers).json()
        if body["status"] == "resolved":
            stored = world.market_store.job_settlement(body["settlement"]["jobs"][-1]["job_key"])
            assert stored is not None
            return body, Settlement.from_json(stored)
    raise AssertionError("no request was resolved above the pair")


def test_unsettled_mid_and_trusted_answers_are_put_on_record_before_their_window_ends(world: Market) -> None:
    key_id, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body, settlement = resolved_job(world, headers)
    auth = settlement.auth
    job_key = auth.job_key()
    window_end = auth.reveal_deadline + world.backend.trusted_window()
    assert window_end < auth.expiry and settlement.trusted_hash != bytes(32) and settlement.mid_hash != bytes(32)
    # The settlement stays queued (say the operator's batches are not going out). Nothing is posted early.
    world.clock.advance(window_end - 301 - world.clock())
    assert world.relayer.watch() == [] and world.backend.posted_evidence(job_key) == (bytes(32),) * 4
    world.clock.advance(1)  # five minutes before the window ends
    posted = world.relayer.watch()
    assert posted == [
        {"job_key": to_hex(job_key), "deadline": window_end, "batch": None, "function": function}
        for function in ("postMidAnswer", "postTrustedAnswer")
    ]
    on_record = world.backend.posted_evidence(job_key)
    assert on_record.mid_answer != bytes(32) and on_record.trusted_answer != bytes(32)
    assert world.relayer._on_record(settlement) == {"mid": True, "trusted": True}
    assert world.relayer.watch() == []  # once
    # After the window the posted answers still settle, and nobody can settle the job around either of them.
    world.clock.advance(400)
    unresolved = replace(settlement, price_trusted=0, trusted_hash=bytes(32), trusted_sig=b"")
    assert world.backend.submit([unresolved]).rejected[0].reason is Reason.TRUSTED_ANSWER_POSTED
    without_mid = replace(settlement, price_mid=0, mid_hash=bytes(32), mid_sig=b"")
    assert world.backend.submit([without_mid]).rejected[0].reason is Reason.MID_ANSWER_POSTED
    before = world.store.balance(key_id)
    flushed = world.relayer.flush()
    assert flushed["rejected"] == 0 and flushed["settled"] >= 1
    event = world.backend.settled_event(job_key)
    assert event is not None and event.outcome is Outcome.ESCALATED and event.paid_trusted > 0
    assert world.store.balance(key_id) == before  # charged once, at the request
    assert body["status"] == "resolved"


def test_an_unsettled_mid_answer_that_decided_is_put_on_record_too(world: Market) -> None:
    _, headers = new_key(world)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body, settlement = resolved_job(world, headers, SPLIT)
    auth = settlement.auth
    assert body["decided_by"] == "mid" and settlement.trusted_hash == bytes(32)
    window_end = auth.reveal_deadline + world.backend.trusted_window()
    world.clock.advance(window_end - 300 - world.clock())
    (posted,) = world.relayer.watch()
    assert posted["function"] == "postMidAnswer" and posted["job_key"] == to_hex(auth.job_key())
    assert world.backend.posted_evidence(auth.job_key()).trusted_answer == bytes(32)
    world.clock.advance(400)
    assert world.relayer.flush()["settled"] >= 1
    event = world.backend.settled_event(auth.job_key())
    assert event is not None and event.outcome is Outcome.MID_DECIDED and event.paid_mid > 0


def test_a_mid_answer_without_a_trusted_one_is_posted_and_the_job_settles_unresolved(world: Market) -> None:
    """The mid provider matched neither answer and the trusted provider gave none: the job is unresolved,
    which the contract takes only after the window, and then only with the mid answer that is on record."""
    key_id, headers = new_key(world)
    world.providers["top"].access.fail = True
    body = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=headers).json()
    assert (body["status"], body["decided_by"], body["charged"], body["answer"]) == ("no_answer", "nobody", 0, None)
    assert body["settlement"]["status"] == "queued" and world.store.balance(key_id) == 1_000_000
    job_key = body["settlement"]["jobs"][0]["job_key"]
    settlement = Settlement.from_json(world.market_store.job_settlement(job_key) or {})
    assert settlement.mid_hash == answer_hash("38") and settlement.trusted_hash == bytes(32)
    window_end = settlement.auth.reveal_deadline + world.backend.trusted_window()
    world.clock.advance(window_end - 300 - world.clock())
    flushed = world.relayer.flush()
    assert flushed["submitted"] == 0 and [p["function"] for p in flushed["posted"]] == ["postMidAnswer"]
    world.clock.advance(300)
    assert world.relayer.flush()["settled"] == 1
    event = world.backend.settled_event(from_hex(job_key, 32))
    assert event is not None and event.outcome is Outcome.UNRESOLVED and event.charged == 0 and event.flags & 16


def test_an_answer_its_provider_posted_but_never_gave_the_relayer_is_read_from_its_event(world: Market) -> None:
    """The trusted provider gave the relayer no answer, then put one on record itself. The contract refuses
    the relayer's settlement without it (TrustedAnswerPosted); the relayer takes the answer from the event,
    checks it against the contract's record and settles with it. The key, told "no answer", pays nothing."""
    key_id, headers = new_key(world)
    top = world.providers["top"]
    top.access.fail = True
    body = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=headers).json()
    assert (body["status"], body["charged"]) == ("no_answer", 0)
    job_key = body["settlement"]["jobs"][0]["job_key"]
    before = Settlement.from_json(world.market_store.job_settlement(job_key) or {})
    auth = before.auth
    a, b = before.commitments()
    struct = trusted_hash(auth.job_key(), 4_000, a, b, answer_hash("42"))
    signature = top.signer.sign_digest(world.backend.domain.digest(struct))
    world.backend.post_trusted_answer(auth, 4_000, a, b, answer_hash("42"), signature)
    window_end = auth.reveal_deadline + world.backend.trusted_window()
    world.clock.advance(window_end - 300 - world.clock())
    assert [p["function"] for p in world.relayer.flush()["posted"]] == ["postMidAnswer"]  # its own carried answer
    world.clock.advance(300)
    first = world.relayer.flush()
    assert (first["settled"], first["rejected"], first["adopted"]) == (0, 0, 1)
    rebuilt = Settlement.from_json(world.market_store.job_settlement(job_key) or {})
    assert (rebuilt.price_trusted, rebuilt.trusted_hash, rebuilt.trusted_sig) == (4_000, answer_hash("42"), signature)
    assert rebuilt.mid_hash == before.mid_hash
    assert world.relayer.flush()["settled"] == 1
    event = world.backend.settled_event(from_hex(job_key, 32))
    assert event is not None and event.outcome is Outcome.ESCALATED and event.paid_trusted == 3_960 and event.charged == 4_040
    assert world.store.balance(key_id) == 1_000_000  # the operator bears the 4,040
    # A log that does not hash to the contract's record is not taken: the job is rejected as before.
    body = api(world).post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=headers).json()
    other_key = body["settlement"]["jobs"][0]["job_key"]
    other = Settlement.from_json(world.market_store.job_settlement(other_key) or {})
    a, b = other.commitments()
    price = other.auth.max_price_trusted
    struct = trusted_hash(other.auth.job_key(), price, a, b, answer_hash("42"))
    world.backend.post_trusted_answer(
        other.auth, price, a, b, answer_hash("42"), top.signer.sign_digest(world.backend.domain.digest(struct))
    )
    kept = world.backend._answers[other.auth.job_key()]
    kept[max(kept)] = kept[max(kept)]._replace(price=price - 1)
    window_end = other.auth.reveal_deadline + world.backend.trusted_window()
    world.clock.advance(window_end - 300 - world.clock())
    world.relayer.flush()
    world.clock.advance(300)
    spoiled = world.relayer.flush()
    assert (spoiled["adopted"], spoiled["rejected"]) == (0, 1)


def test_an_answer_nobody_settled_or_posted_in_time_is_rejected_as_late_and_refunded(world: Market) -> None:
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
    assert proofs["jobs"][-1]["settlement_status"] == "rejected" and proofs["jobs"][-1]["reason"] == "MID_ANSWER_LATE"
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


def test_with_the_chain_backend_unsent_answers_become_unsigned_posts_for_the_operator(
    world: Market, caplog: pytest.LogCaptureFixture
) -> None:
    from eth_abi import decode
    from vw_client.settlement_backend import POST_MID_ANSWER, POST_TRUSTED_ANSWER, POST_TRUSTED_TYPES

    _, headers = new_key(world)
    node = Node(world)
    world.relayer.backend = ChainSettlement(node, world.backend.address)
    body, settlement = resolved_job(world, headers)
    auth = settlement.auth
    assert body["settlement"]["status"] == "simulated"  # the batch waits for an operator who does not send it
    window_end = auth.reveal_deadline + world.backend.trusted_window()
    world.clock.advance(window_end - 300 - world.clock())
    flushed = world.relayer.flush()
    assert [p["function"] for p in flushed["posted"]] == ["postMidAnswer", "postTrustedAnswer"]
    assert all(p["job_key"] == to_hex(auth.job_key()) and p["deadline"] == window_end for p in flushed["posted"])
    unsent = {b["id"]: b for b in world.market_store.batches(unsent_only=True)}
    batches = {p["function"]: unsent[p["batch"]] for p in flushed["posted"]}
    heads = {"postMidAnswer": POST_MID_ANSWER, "postTrustedAnswer": POST_TRUSTED_ANSWER}
    for function, batch in batches.items():
        transaction = batch["transaction"]
        assert transaction["purpose"] == ("post_mid_answer" if function == "postMidAnswer" else "post_trusted_answer")
        assert transaction["chainId"] == 42431 and transaction["to"] == to_hex(world.backend.address)
        assert "from" not in transaction and "nonce" not in transaction
        assert from_hex(transaction["data"])[:4] == heads[function]
    # Nothing reached the mirror behind the node. A transaction that was only built is not a posted
    # answer: the job stays at risk, no further batch is made, and every pass says so again.
    assert world.backend.posted_evidence(auth.job_key()) == (bytes(32),) * 4
    runtime = MarketRuntime(world.relayer, world.caller, rpc=lambda method, params: "0x10" if method == "eth_blockNumber" else [])
    for _ in range(2):
        caplog.clear()
        assert world.relayer.flush()["posted"] == []
        assert any("STILL NOT ON RECORD" in record.message and record.levelname == "CRITICAL" for record in caplog.records)
    assert [job.job_key for job in world.market_store.at_risk(window_end, built=True)] == [to_hex(auth.job_key())]
    purposes = [(b["transaction"] or {}).get("purpose") for b in world.market_store.batches()]
    assert purposes.count("post_mid_answer") == purposes.count("post_trusted_answer") == 1
    # Nor is one sent because the operator says so: the chain does not show the answer.
    for batch in batches.values():
        assert confirm_batch(runtime, batch["id"], "0x" + "ee" * 32) == {"confirmed": 0, "not_found": 0, "posted": False}
        assert batch["id"] in [b["id"] for b in world.market_store.batches(unsent_only=True)]
    # Applying a stored call does what the contract would; the chain then shows that answer, and only that one.
    def apply(function: str) -> None:
        raw, *rest = decode(POST_TRUSTED_TYPES, from_hex(batches[function]["transaction"]["data"])[4:])
        post = world.backend.post_mid_answer if function == "postMidAnswer" else world.backend.post_trusted_answer
        post(settlement_from((raw, *[0] * 17)).auth, *rest)

    apply("postMidAnswer")
    confirmed = {"confirmed": 0, "not_found": 0, "posted": True}
    assert confirm_batch(runtime, batches["postMidAnswer"]["id"], "0x" + "ee" * 32) == confirmed
    assert confirm_batch(runtime, batches["postTrustedAnswer"]["id"], "0x" + "ef" * 32) == confirmed | {"posted": False}
    assert len(world.market_store.at_risk(window_end, built=True)) == 1  # the trusted answer is still not on record
    apply("postTrustedAnswer")
    assert confirm_batch(runtime, batches["postTrustedAnswer"]["id"], "0x" + "ef" * 32) == confirmed
    assert not {b["id"] for b in batches.values()} & {b["id"] for b in world.market_store.batches(unsent_only=True)}
    caplog.clear()
    assert world.relayer.flush()["posted"] == [] and not [r for r in caplog.records if r.levelname == "CRITICAL"]
    assert world.market_store.at_risk(window_end, built=True) == []


def test_a_benchmark_in_market_mode_takes_its_fee_terms_from_the_contract(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market_api, "INFO_STALE_SECONDS", 0)  # the contract changes within the test
    """Fee and flat fee are read from the settlement backend when the benchmark is queued, never from a constant."""
    from test_benchmarks import setup_for
    from vw_client.benchmark_demo import demo_set

    from vw_service.token_vault import TokenCipher

    demo = demo_set("invoices")
    world.backend.set_flat_fee(700)
    setup = setup_for(demo, TokenCipher(bytes(32)), [])
    app = create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store, benchmark=setup)
    client = TestClient(app)
    _, headers = new_key(world, credit=0)
    rows = [{k: v for k, v in row.items() if k != "kind"} for row in demo.rows[:35]]
    queued = client.post("/v1/benchmarks", json={"task": demo.task, "examples": rows}, headers=headers)
    assert queued.status_code == 202, queued.text
    report = client.get(queued.json()["status_url"], headers=headers).json()["report"]
    terms = report["contract_terms"]
    assert (terms["fee_bps"], terms["flat_fee_units"]) == (world.backend.fee_bps(), 700)
    assert terms["source"].startswith("read from the settlement contract 0x")
    checked = next(arm for arm in report["scorecard"] if arm["arm"] == "checked")
    settled = 35 - checked["decided_by"]["nobody"]
    assert float(checked["fees_usd"]) >= settled * 700 / 1e6
    info = client.get("/v1/info").json()
    assert info["benchmark"]["available"] is True and info["benchmark"]["stats"]["unpaid"]["runs"] == 1
    # The flat fee a benchmark would be charged now, read from the contract and not from the configuration.
    world.backend.set_flat_fee(900)
    live = client.get("/v1/info").json()
    assert live["flat_fee"] == 900 and live["benchmark"]["contract_terms"]["flat_fee_units"] == 900
    assert live["benchmark"]["contract_terms"]["flat_fee_usd"] == "0.000900"
    assert live["benchmark"]["contract_terms"]["source"].startswith("read from the settlement contract 0x")
    # A benchmark opens no job: nothing is reserved, nothing settles, no job count moves.
    assert world.market_store.open_budget(to_hex(world.caller.address)) == 0 and world.backend.events == []


def test_confirming_a_batch_reads_a_bounded_block_range_ending_at_its_transaction(world: Market) -> None:
    # Public nodes refuse eth_getLogs over more than 100,000 blocks; a search from genesis failed in production.
    from vw_client.caller import SETTLEMENT_LOOKBACK_BLOCKS

    _key_id, headers = new_key(world)
    world.relayer.backend = ChainSettlement(Node(world), world.backend.address)
    api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers)
    (batch,) = world.market_store.batches(unsent_only=True)
    queries: list[dict[str, Any]] = []

    def node(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return {"blockNumber": hex(54_484_000), "status": "0x1"}
        if method == "eth_getLogs":
            query = params[0]
            if int(query["toBlock"], 16) - int(query["fromBlock"], 16) > 100_000:
                raise RuntimeError("query exceeds max block range 100000")
            queries.append(query)
            return []
        raise AssertionError(method)

    runtime = MarketRuntime(world.relayer, world.caller, rpc=node)
    assert confirm_batch(runtime, batch["id"], "0x" + "cd" * 32) == {"confirmed": 0, "not_found": 1}
    assert queries and all(int(q["toBlock"], 16) == 54_484_000 for q in queries)
    assert all(int(q["fromBlock"], 16) == 54_484_000 - SETTLEMENT_LOOKBACK_BLOCKS for q in queries)


def test_a_mixed_batch_reconciles_job_by_job(world: Market) -> None:
    # One succeeded transaction, three jobs: one settled by it, one the contract refused (its nonce still unused),
    # one whose nonce is used without the event this service expects. Only the first counts as settled.
    _key_id, headers = new_key(world)
    world.relayer.backend = ChainSettlement(Node(world), world.backend.address)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    for _ in range(3):
        api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers)
    world.relayer.flush()
    (batch,) = world.market_store.batches(unsent_only=True)
    settled, refused, odd = world.market_store.batch_jobs(batch["id"])
    for job_key in (settled, odd):
        stored = world.market_store.job_settlement(job_key)
        assert stored is not None
        world.backend.submit([Settlement.from_json(stored)])
    tx = "0x" + "ab" * 32

    def find(auth: Any) -> Any:
        return world.backend.settled_event(auth.job_key()) if to_hex(auth.job_key()) == settled else None

    assert world.relayer.confirm(batch["id"], tx, find) == {"confirmed": 1, "not_found": 2}  # not known to have succeeded
    assert world.relayer.confirm(batch["id"], tx, find, succeeded=True) == {"confirmed": 0, "not_found": 1, "requeued": 1}
    with world.market_store._db.begin(False) as con:
        statuses = dict(con.execute("SELECT job_key, status FROM market_jobs").fetchall())
    assert (statuses[settled], statuses[refused], statuses[odd]) == ("settled", "queued", "simulated")
    # The requeued job is simulated again by the next flush; a second refusal leaves it for the operator.
    world.relayer.flush()
    (again,) = world.market_store.batches(unsent_only=True)
    assert world.market_store.batch_jobs(again["id"]) == [refused]
    assert world.relayer.confirm(again["id"], tx, lambda auth: None, succeeded=True) == {"confirmed": 0, "not_found": 1}


def test_a_queued_job_whose_nonce_is_already_used_is_never_refunded(world: Market) -> None:
    # The nonce was used by a settlement of this very job that the service did not see through: refunding it
    # would give the charge back for a job whose providers were paid.
    key_id, headers = new_key(world)
    world.relayer.backend = ChainSettlement(Node(world), world.backend.address)
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    body = api(world).post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers).json()
    paid = world.store.balance(key_id)
    with world.market_store._db.begin(False) as con:
        (job_key, stored) = con.execute("SELECT job_key, settlement FROM market_jobs").fetchone()
    world.backend.submit([Settlement.from_json(json.loads(stored))])  # settled on chain behind the service's back
    world.relayer.flush()
    with world.market_store._db.begin(False) as con:
        status, reason = con.execute("SELECT status, reason FROM market_jobs WHERE job_key = ?", (job_key,)).fetchone()
    assert status == "rejected" and "not refunded" in reason
    assert world.store.balance(key_id) == paid and body["charged"] > 0


def test_info_is_built_once_per_cache_window(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    # Each build reads the chain; a burst of page loads must not become a burst of RPC calls.
    built: list[int] = []
    real = world.relayer.deposit_limits

    def counted() -> Any:
        built.append(1)
        return real()

    monkeypatch.setattr(world.relayer, "deposit_limits", counted)
    client = api(world)
    first = client.get("/v1/info").json()
    for _ in range(5):
        assert client.get("/v1/info").json() == first
    assert len(built) == 1


def test_nobody_waits_for_info_to_be_built_again(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    client = api(world)
    assert client.get("/v1/info").json()["flat_fee"] == 0
    world.backend.set_flat_fee(2_500)
    assert client.get("/v1/info").json()["flat_fee"] == 0  # fresh enough: the same body
    entered, gate = threading.Event(), threading.Event()
    real = world.backend.flat_fee

    def slow() -> int:
        entered.set()
        assert gate.wait(20)
        return real()

    monkeypatch.setattr(world.backend, "flat_fee", slow)
    monkeypatch.setattr(market_api, "INFO_CACHE_SECONDS", 0)
    for _ in range(3):  # the build hangs and every visitor still gets the last body
        assert client.get("/v1/info").json()["flat_fee"] == 0
    assert entered.wait(10)
    gate.set()
    deadline = time.monotonic() + 10
    while client.get("/v1/info").json()["flat_fee"] != 2_500 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert client.get("/v1/info").json()["flat_fee"] == 2_500


def test_the_timer_builds_info_before_the_first_visitor(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    client = api(world)
    client.app.state.answer_jobs.tick()  # type: ignore[attr-defined]
    monkeypatch.setattr(world.backend, "flat_fee", lambda: pytest.fail("built while a visitor waits"))
    assert client.get("/v1/info").status_code == 200


def test_agent_route_disabled_by_default(world: Market) -> None:
    key, auth = new_key(world)
    response = api(world).post(
        "/v1/agent-answers",
        headers={**auth, "Idempotency-Key": "one"},
        json={"prompt": AGREE, "run_id": "demo", "limit_micro": 3000, "max_step_micro": 3000},
    )
    assert response.status_code == 501 and response.json()["error"]["code"] == "agent_runs_off"
    assert world.store.balance(key) == 1_000_000
    assert all(p.access.calls == 0 for p in world.providers.values())
