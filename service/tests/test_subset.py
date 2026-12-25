"""A buyer's limits on who may bid (subset.py)."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import Market, running_market
from test_market_api import AGREE, SPLIT, api, new_key, specs
from vw_client.settlement import budget_for

from vw_service.app import create_app
from vw_service.config import BillingSettings
from vw_service.market_api import MarketRuntime
from vw_service.market_store import RegistrationChanged

SIZE = {"a": "small", "b": "medium", "c": "medium", "mid": "large", "top": "large"}


def label(world: Market, provider: str, **labels: str) -> None:
    address = world.providers[provider].hex
    reviewed = next(p.issued_at for p in world.market_store.providers() if p.address == address)
    assert world.market_store.set_provider(address, issued_at=reviewed, **labels)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        for name, size in SIZE.items():
            label(market, name, size=size, name=f"Op {name}")
        market.extra["client"] = TestClient(
            create_app(market.settings, market=MarketRuntime(market.relayer, market.caller), store=market.store)
        )
        yield market


def ask(world: Market, limits: dict[str, Any], prompt: str = AGREE) -> tuple[int, dict[str, Any]]:
    _, headers = new_key(world)
    response = api(world).post("/v1/answers", json={"prompt": prompt, "providers": limits}, headers=headers)
    return response.status_code, response.json()


def first_two(world: Market, body: dict[str, Any]) -> set[str]:
    names = {p.hex: n for n, p in world.providers.items()}
    return {names[line["provider"]] for line in body["providers"] if line["role"] == "low_cost"}


@pytest.mark.parametrize("limits", [{"size": ["medium"]}, {"vendors": ["Google", "mistral"]}, {"operators": ["op b", "Op c"]}])
def test_only_the_providers_the_buyer_allows_are_asked(world: Market, limits: dict[str, Any]) -> None:
    for _ in range(3):
        status, body = ask(world, limits)
        assert status == 200 and first_two(world, body) == {"b", "c"}
    assert world.providers["a"].access.calls == 0


def test_the_judges_are_not_narrowed_by_size(world: Market) -> None:
    status, body = ask(world, {"size": ["medium"]}, SPLIT)
    assert status == 200 and body["answer"] == "42" and body["decided_by"] == "mid"


def test_limits_that_leave_no_pair_are_refused_before_anybody_is_asked(world: Market) -> None:
    key_id, headers = new_key(world)
    before = world.store.balance(key_id)
    for limits, code in (
        ({"size": ["small"]}, "too_few_providers"), ({"direct": True}, "too_few_providers"),
        ({"vendors": ["nobody"]}, "too_few_providers"), ({"privacy": "no_retention"}, "too_few_providers"),
    ):  # fmt: skip
        response = api(world).post("/v1/answers", json={"prompt": AGREE, "providers": limits}, headers=headers)
        assert (response.status_code, response.json()["error"]["code"]) == (422, code)
        # Without a key the refusal comes before the request for payment.
        assert api(world).post("/v1/answers", json={"prompt": AGREE, "providers": limits}).status_code == 422
    assert world.store.balance(key_id) == before and all(p.access.calls == 0 for p in world.providers.values())
    assert api(world).post("/v1/answers", json={"prompt": AGREE, "providers": {"sise": ["small"]}}).status_code == 422


def test_a_private_job_reaches_no_provider_that_is_not_private_judges_included(world: Market) -> None:
    for name in ("a", "b"):
        label(world, name, privacy="no_retention")
    status, body = ask(world, {"privacy": "no_retention"}, SPLIT)
    assert (status, body["error"]["code"]) == (422, "no_private_judge")
    label(world, "top", privacy="attested")  # more than was asked for
    status, body = ask(world, {"privacy": "no_retention"}, SPLIT)
    assert status == 200 and body["decided_by"] == "trusted" and first_two(world, body) == {"a", "b"}
    assert world.providers["c"].access.calls == 0 and world.providers["mid"].access.calls == 0
    assert ask(world, {"privacy": "attested"})[0] == 422


def test_a_caller_that_signs_its_own_job_sets_the_limits_when_it_asks_for_one(world: Market) -> None:
    client = api(world)
    body = {"prompt": AGREE, "caller": "0x" + "11" * 20, "budget": 10_000_000, "providers": {"size": ["medium"]}}
    named = client.post("/v1/jobs", json=body).json()["authorization"]
    assert {named["provider_a"], named["provider_b"]} == {world.providers["b"].hex, world.providers["c"].hex}
    late = {"prompt": AGREE, "providers": {"direct": True}, "authorization": {"authorization": named, "signature": "0x" + "00" * 65}}
    assert client.post("/v1/answers", json=late).json()["error"]["code"] == "limits_after_signing"


def test_labels_are_the_operators_and_are_lost_with_a_new_registration(world: Market) -> None:
    a = world.providers["a"]
    label(world, "a", privacy="attested")

    def row() -> Any:
        return next(p for p in world.market_store.providers() if p.address == a.hex)

    shown = {p["address"]: (p["size"], p["privacy"]) for p in api(world).get("/v1/providers").json()["providers"]}
    assert shown[a.hex] == ("small", "attested") and shown[world.providers["b"].hex] == ("medium", None)
    reviewed = row().issued_at
    world.clock.advance(1)
    unsigned = dataclasses.replace(a.node.registration(a.endpoint), family="other")
    signed = dataclasses.replace(unsigned, signature=a.node.signer.sign_digest(unsigned.digest(world.relayer.domain)))
    assert api(world).post("/v1/providers", json=signed.to_json()).status_code == 201
    assert (row().size, row().privacy) == ("", "")
    # A label is bound to the registration that was looked at.
    with pytest.raises(RegistrationChanged):
        world.market_store.set_provider(a.hex, privacy="attested", issued_at=reviewed)
    with pytest.raises(ValueError):
        world.market_store.set_provider(a.hex, privacy="attested")
    assert row().privacy == ""
    for bad in ({"size": "huge"}, {"privacy": "trust me"}):
        with pytest.raises(ValueError):
            world.market_store.set_provider(a.hex, issued_at=row().issued_at, **bad)


def test_a_steered_job_does_not_train_selection(world: Market) -> None:
    assert ask(world, {"size": ["medium"]})[0] == 200
    assert world.store.train_rows("arith", 30) == ([], [])
    assert ask(world, {})[0] == 200  # the same job without limits does
    assert world.store.train_rows("arith", 30) != ([], [])


def test_jobs_the_operator_pays_for_cannot_be_steered_to_a_dear_provider(world: Market) -> None:
    trial = api(world).post("/v1/try", json={"prompt": AGREE, "providers": {"operators": ["Op a", "Op b"]}})
    assert (trial.status_code, trial.json()["error"]["code"]) == (400, "limits_need_payment")
    bids = {p: q.price for p, (_, q) in world.relayer.quotes("arith").items()}
    pair = bids[world.providers["b"].hex] + bids[world.providers["c"].hex]
    # The price has to cover the two bids with the caller's half of the fee, the flat fee and the gas.
    backend, gas = world.relayer.backend, 700
    least = budget_for([bids[world.providers[p].hex] for p in ("b", "c")], backend.fee_bps(), backend.flat_fee()) + gas
    assert least > pair + gas
    for price, works in ((least, True), (least - 1, False)):
        settings = dataclasses.replace(world.settings, billing=BillingSettings(mode="per_job", job_price_micro=price, gas_nano_per_job=gas * 1_000))
        client = TestClient(create_app(settings, market=MarketRuntime(world.relayer, world.caller), store=world.store, benchmark=None))
        key_id, raw = world.store.create_key("customer")
        world.store.credit(key_id, 1_000_000, "test", funding="paid")
        body = {"prompt": AGREE, "providers": {"size": ["medium"]}}
        got = client.post("/v1/answers", json=body, headers={"Authorization": f"Bearer {raw}"})
        assert got.status_code == (200 if works else 503), got.text
        assert world.store.balance(key_id) == 1_000_000 - (price if works else 0)
        given, raw = world.store.create_key("newcomer")
        world.store.credit(given, 1_000_000, "test", funding="trial")
        got = client.post("/v1/answers", json=body, headers={"Authorization": f"Bearer {raw}"})
        assert (got.status_code, got.json()["error"]["code"]) == (402, "limits_need_paid_credit")
        assert world.store.balance(given) == 1_000_000


def test_one_operator_never_gives_both_answers(world: Market) -> None:
    label(world, "a", name="Router")
    label(world, "b", name=" ROUTER ")  # other vendors' models, one operator
    for _ in range(4):
        status, body = ask(world, {})
        assert status == 200 and "c" in first_two(world, body)
    status, body = ask(world, {"operators": ["router"]})
    assert status == 422 and body["error"]["code"] == "too_few_providers" and body["error"]["operators"] == ["router"]
    label(world, "c", name="Router")
    assert ask(world, {})[0] == 503


def test_a_trial_asks_two_operators_even_when_one_holds_the_lowest_bids(world: Market) -> None:
    label(world, "a", name="Router")
    label(world, "b", name="Router")
    relayer = world.relayer
    relayer.market = dataclasses.replace(relayer.market, trial_fanout=2)
    quotes = {a: entry for a, entry in relayer.quotes("arith").items() if "low_cost" in entry[0].roles}
    cheapest = min(quotes.values(), key=lambda entry: entry[1].price)[0]
    relayer.market = dataclasses.replace(relayer.market, trial_fanout=3)
    more = dict(quotes) | {"extra": (dataclasses.replace(cheapest, address="extra"), quotes[cheapest.address][1])}
    chosen = relayer._shortlist(more, set())
    assert {"router", "op c"} <= {row.operator for row, _ in chosen.values()}
