"""The SDK against a scripted transport: no network. Shadow calls never raise and overflow is counted."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from vw_client import Impolite, ServiceError
from vw_client.benchmark import BenchmarkError, Task, build_models


class Scripted:
    def __init__(self, status: int = 200, body: object = None, block: threading.Event | None = None) -> None:
        self.status, self.body, self.block = status, body, block
        self.requests: list[tuple[str, str, dict[str, object] | None, str]] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
        if self.block is not None:
            self.block.wait(5)
        self.requests.append((method, url, None if body is None else json.loads(body), headers["Authorization"]))
        return self.status, json.dumps(self.body if self.body is not None else {"ok": True}).encode()


def test_answer_returns_the_body_and_raises_a_service_error() -> None:
    transport = Scripted(body={"answer": "4", "charged": 20000})
    client = Impolite("vwk_x", "https://svc.test/", transport=transport)
    assert client.answer("2+2", task_class="arith")["answer"] == "4"
    assert transport.requests[0][:3] == ("POST", "https://svc.test/v1/answers", {"prompt": "2+2", "task_class": "arith"})
    assert transport.requests[0][3] == "Bearer vwk_x"
    refused = Impolite("vwk_x", "https://svc.test", transport=Scripted(402, {"error": {"code": "credit_exhausted", "message": "m"}}))
    with pytest.raises(ServiceError) as caught:
        refused.answer("2+2")
    assert caught.value.status == 402 and caught.value.code == "credit_exhausted"


class Replies:
    """Answers each request with the next scripted (status, body)."""

    def __init__(self, *replies: tuple[int, object]) -> None:
        self.replies: list[tuple[int, object]] = list(replies)
        self.requests: list[tuple[str, str]] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
        self.requests.append((method, url))
        status, reply = self.replies.pop(0)
        return status, json.dumps(reply).encode()


PENDING = {"id": "ans_1", "status": "pending", "poll_url": "/v1/answers/ans_1", "retry_after": 2}


def test_answer_follows_a_202_by_polling_until_the_answer_is_there() -> None:
    slept: list[float] = []
    transport = Replies(
        (202, PENDING), (202, PENDING), (429, {"error": {"code": "rate_limited", "message": "m"}}),
        (504, {"message": "Endpoint request timed out"}), (200, {"answer": "4", "charged": 20000}),
    )  # fmt: skip
    client = Impolite("vwk_x", "https://svc.test", transport=transport, sleep=slept.append, poll_seconds=0.5)
    assert client.answer("2+2") == {"answer": "4", "charged": 20000}
    assert transport.requests == [("POST", "https://svc.test/v1/answers")] + [("GET", "https://svc.test/v1/answers/ans_1")] * 4
    assert slept == [2.0] * 4  # the service's Retry-After, above the SDK's own interval


def test_a_polled_job_that_failed_raises_its_own_error() -> None:
    transport = Replies((202, PENDING), (503, {"error": {"code": "job_interrupted", "message": "m"}}))
    client = Impolite("vwk_x", "https://svc.test", transport=transport, sleep=lambda _: None)
    with pytest.raises(ServiceError) as caught:
        client.answer("2+2")
    assert (caught.value.status, caught.value.code) == (503, "job_interrupted")


def test_answer_gives_up_after_its_total_timeout_and_names_the_poll_url() -> None:
    transport = Replies(*[(202, PENDING)] * 10)
    client = Impolite("vwk_x", "https://svc.test", transport=transport, sleep=lambda _: None)
    with pytest.raises(ServiceError) as caught:
        client.answer("2+2", timeout=1.0)  # less than one Retry-After
    assert caught.value.code == "answer_pending" and "/v1/answers/ans_1" in caught.value.message
    assert transport.requests == [("POST", "https://svc.test/v1/answers")]


def test_shadow_is_fire_and_forget_and_never_raises() -> None:
    transport = Scripted(500, {"error": {"code": "internal_error", "message": "x"}})
    client = Impolite("vwk_x", "https://svc.test", transport=transport)
    reference = client.shadow("task", "their", their_cost=0.004)
    assert reference.startswith("sdk_") and client.flush(5)
    assert client.stats == {"queued": 1, "sent": 0, "dropped": 0, "failed": 1}
    sent = transport.requests[0][2]
    assert sent == {"task": "task", "their_answer": "their", "id": reference, "their_cost_usd": "0.004"}

    def unreachable(*_: object) -> tuple[int, bytes]:
        raise OSError("down")

    broken = Impolite("vwk_x", "https://svc.test", transport=unreachable)
    broken.shadow("t", "a")
    assert broken.flush(5) and broken.stats["failed"] == 1
    broken.close()
    broken.shadow("t", "a")  # after close: dropped, not raised
    assert broken.stats["dropped"] == 1


def test_a_full_queue_drops_and_counts() -> None:
    gate = threading.Event()
    transport = Scripted(block=gate)
    client = Impolite("vwk_x", "https://svc.test", queue_size=2, transport=transport)
    for _ in range(6):
        client.shadow("t", "a")
    # One item may already be in the worker's hands; the queue holds two; the rest are dropped.
    assert client.stats["dropped"] >= 3 and client.stats["queued"] + client.stats["dropped"] == 6
    gate.set()
    assert client.flush(5) and client.stats["sent"] == client.stats["queued"]
    client.close()


def test_label_and_benchmark() -> None:
    transport = Scripted(body={"id": "shd_1", "status": "done", "status_url": "/v1/benchmarks/b"})
    client = Impolite("vwk_x", "https://svc.test", transport=transport)
    assert client.label("sdk_1", "4") is not None
    assert transport.requests[-1][:3] == ("POST", "https://svc.test/v1/shadow/sdk_1/label", {"label": "4"})
    assert Impolite("k", "https://svc.test", transport=Scripted(404, {"error": {"code": "not_found"}})).label("x", "y") is None
    done = client.benchmark({"instruction": "i"}, [{"input": "a", "label": "b"}], wait=True, poll_seconds=0)
    assert done["status"] == "done" and transport.requests[-1][:2] == ("GET", "https://svc.test/v1/benchmarks/b")


def test_benchmark_models_default_to_mpp_access(monkeypatch: pytest.MonkeyPatch) -> None:
    config = json.loads((Path(__file__).parents[1] / "examples/benchmark-config.mpp.example.json").read_text())
    task = Task(name="p", instruction="p", field="p", answer_format="", rule="exact")
    monkeypatch.delenv("TEMPO_PRIVATE_KEY", raising=False)
    with pytest.raises(BenchmarkError, match="TEMPO_PRIVATE_KEY"):
        build_models(config["models"], task, [], env={})
    monkeypatch.setenv("TEMPO_PRIVATE_KEY", "0x" + "11" * 32)  # a throwaway key: nothing is paid in this test
    models = build_models({name: {k: v for k, v in spec.items() if k != "kind"} for name, spec in config["models"].items()}, task, [])
    assert {type(model.access).__name__ for model in models.values()} == {"MppAccess"}
    # Without posted token prices the ceiling counts each call at its per-call limit (20000 base units).
    assert all(model.live and model.per_call_nano == 20_000_000 for model in models.values())


def test_a_lost_response_is_asked_for_again_with_the_same_key() -> None:
    keys: list[str] = []
    replies: list[object] = [OSError("reset"), (504, {}), (200, {"answer": "4"})]

    def transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
        keys.append(headers["Idempotency-Key"])
        reply = replies.pop(0)
        if isinstance(reply, OSError):
            raise reply
        assert isinstance(reply, tuple)
        return reply[0], json.dumps(reply[1]).encode()

    client = Impolite("vwk_x", "https://svc.test", transport=transport, sleep=lambda _: None)
    assert client.answer("2+2") == {"answer": "4"}
    assert len(keys) == 3 and len(set(keys)) == 1
    replies += [(200, {"answer": "4"}), (200, {"answer": "4"})]
    client.answer("2+2")  # another call is another job
    client.answer("2+2", idempotency_key="order-7")
    assert keys[3] != keys[0] and keys[4] == "order-7"
    # It gives up after a few, and never repeats a request the service answered.
    replies += [OSError("reset")] * 3
    with pytest.raises(ServiceError) as caught:
        client.answer("2+2")
    assert caught.value.code == "unreachable" and not replies
    replies.append((402, {"error": {"code": "credit_exhausted", "message": "m"}}))
    with pytest.raises(ServiceError):
        client.answer("2+2")
    assert not replies


def test_agent_never_falls_back_to_ordinary_answer() -> None:
    transport = Replies((404, {"error": {"code": "not_found", "message": "not available"}}))
    client = Impolite("key", "https://svc.test", transport=transport)
    with pytest.raises(ServiceError):
        client.agent_step("draft", run_id="r", limit_micro=9000, max_step_micro=3000, idempotency_key="s-1")
    with pytest.raises(ValueError):
        client.agent_step("draft", run_id="r", limit_micro=9000, max_step_micro=3000, idempotency_key="")
    with pytest.raises(ValueError):
        client.agent_status("../other")


def test_agent_retries_keep_the_same_budget_key_and_constraints() -> None:
    sends: list[tuple[str, bytes | None]] = []

    def send(
        method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, bytes]:
        if method == "GET":
            assert url == "https://svc.test/v1/agent-runs/r"
            return 200, b'{"remaining_micro":6000}'
        assert url == "https://svc.test/v1/agent-answers"
        sends.append((headers["Idempotency-Key"], body))
        return (504, b"{}") if len(sends) == 1 else (200, b'{"charged":3000}')

    client = Impolite("key", "https://svc.test", transport=send, sleep=lambda _: None)
    terms = {"providers": {"privacy": "no_retention"}, "checks": {"one_of": ["draft"]}}
    result = client.agent_step(
        "classify",
        run_id="r",
        limit_micro=9000,
        max_step_micro=3000,
        idempotency_key="s-1",
        providers=terms["providers"],
        checks=terms["checks"],
    )
    assert result["charged"] == 3000 and client.agent_status("r")["remaining_micro"] == 6000
    assert sends[0] == sends[1] and sends[0][0] == "s-1"
    assert json.loads(sends[0][1] or b"{}") == {
        "prompt": "classify",
        "run_id": "r",
        "limit_micro": 9000,
        "max_step_micro": 3000,
        **terms,
    }


def test_agent_resume_names_the_run_and_checks_its_id() -> None:
    seen: list[tuple[str, str, bytes | None]] = []

    def send(
        method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, bytes]:
        seen.append((method, url, body))
        return 200, b'{"paused":false}'

    client = Impolite("key", "https://svc.test", transport=send)
    assert client.agent_resume("r-1", "ans_agent_1") == {"paused": False}
    assert [s[:2] for s in seen] == [("POST", "https://svc.test/v1/agent-runs/r-1/resume")]
    assert json.loads(seen[0][2] or b"") == {"pause_id": "ans_agent_1"}
    with pytest.raises(ValueError):
        client.agent_resume("../other", "ans_agent_1")
