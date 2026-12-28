"""A small SDK for the hosted service: answers, shadow jobs, labels and benchmarks over HTTP.

    from vw_client import Impolite
    client = Impolite(api_key, "https://service.example")
    client.answer("What is 2 + 2? ...")                       # a verified answer; raises ServiceError on failure
    ref = client.shadow(task, their_answer, their_cost=0.004)  # never raises; queued and sent in the background
    client.label(ref, "4")                                    # the reviewed correct answer, by your own reference
    client.benchmark(task_spec, examples, wait=True)          # a benchmark run, and its report when done

`answer` waits for the answer however long the job takes, up to `answer_timeout` seconds: when the service
answers 202 (a job still running at its deadline, which it keeps under a gateway's request limit) the SDK
polls the job's `poll_url` until the answer is there. Every call sends one `Idempotency-Key`; when a response does
not arrive the SDK sends the same request with the same key again, and the service runs and charges it once.

`shadow` is fire and forget: it puts the item on a bounded queue that one background thread sends, and
returns at once with the reference it gave the item. When the queue is full the item is dropped and counted
(`stats["dropped"]`); a send that fails is counted (`stats["failed"]`) and not retried. Nothing it does can
raise into the caller's code path. Only the standard library is used; no prompt, answer or key is logged.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

SENDS = 3  # of one answer request whose response did not arrive

Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]


class ServiceError(Exception):
    """The service refused a request or could not be reached. `code` is its error code when it sent one."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


def _urllib(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # the base URL is the caller's choice
            return int(response.status), response.read()
    except urllib.error.HTTPError as error:
        return int(error.code), error.read()


class Impolite:
    def __init__(
        self, api_key: str, base_url: str, *, queue_size: int = 1000, timeout: float = 30.0,
        transport: Transport | None = None, answer_timeout: float = 600.0, poll_seconds: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:  # fmt: skip
        """`timeout` is per HTTP request; `answer_timeout` is the most `answer` waits in all, polls included.
        `transport(method, url, headers, body, timeout) -> (status, body)` and `sleep` are injection points for
        tests."""
        self._key = api_key
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._answer_timeout = answer_timeout
        self._poll_seconds = poll_seconds
        self._sleep = sleep
        self._transport = transport or _urllib
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self.stats = {"queued": 0, "sent": 0, "dropped": 0, "failed": 0}
        self._worker: threading.Thread | None = None
        self._closed = False

    def __repr__(self) -> str:
        return f"Impolite({self._base!r})"

    # ---- plain calls ---------------------------------------------------------------------

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        return self._request(method, path, body)[1]

    def _request(self, method: str, path: str, body: Any = None, extra: Mapping[str, str] | None = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json", **(extra or {})}
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            status, raw = self._transport(method, self._base + path, headers, data, self._timeout)
        except Exception as error:  # noqa: BLE001 - any transport failure is one kind of error to the caller
            raise ServiceError(0, "unreachable", type(error).__name__) from None
        try:
            parsed = json.loads(raw or b"null")
        except ValueError:
            parsed = None
        if not 200 <= status < 300:
            problem = (parsed or {}).get("error", {}) if isinstance(parsed, dict) else {}
            raise ServiceError(status, str(problem.get("code", "http_error")), str(problem.get("message", "")))
        return status, parsed

    def answer(
        self, prompt: str, task_class: str | None = None, *, timeout: float | None = None, idempotency_key: str | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        """One verified answer (`POST /v1/answers`). A job the service is still running when it answers (202)
        is polled until it is done, for at most `timeout` seconds in all (default: `answer_timeout`). Raises
        `ServiceError`: 402 `credit_exhausted` when the credit is used up; `answer_pending` (status 202, with the
        URL to poll in the message) when the answer is not there in time; the job's own error otherwise. After `unreachable`, a 502
        or a 504 the job may still have run: call again with the same `idempotency_key` to get that job."""
        body: dict[str, Any] = {"prompt": prompt}
        if task_class is not None:
            body["task_class"] = task_class
        return self._answer("/v1/answers", body, timeout, idempotency_key)

    def agent_step(
        self,
        prompt: str,
        *,
        run_id: str,
        limit_micro: int,
        max_step_micro: int,
        idempotency_key: str,
        task_class: str | None = None,
        timeout: float | None = None,
        providers: Mapping[str, Any] | None = None,
        checks: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One prepaid step. Reuse the same key and exact payload on transport retries.

        Run IDs are opaque, wallet-scoped and fixed to the first admitted limit. Prices are micro-USD.
        An older server must refuse this route. There is no fallback to an unbounded answer.
        """
        if not idempotency_key:
            raise ValueError("an agent step needs a stable idempotency key")
        body: dict[str, Any] = {
            "prompt": prompt,
            "run_id": run_id,
            "limit_micro": limit_micro,
            "max_step_micro": max_step_micro,
        }
        if task_class is not None:
            body["task_class"] = task_class
        if providers is not None:
            body["providers"] = dict(providers)
        if checks is not None:
            body["checks"] = dict(checks)
        return self._answer("/v1/agent-answers", body, timeout, idempotency_key)

    def agent_status(self, run_id: str) -> dict[str, Any]:
        """Inspect the current prepaid run limit, held balance, spend, remaining room and pause."""
        result: dict[str, Any] = self._call("GET", self._run_path(run_id))
        return result

    def agent_resume(self, run_id: str, pause_id: str) -> dict[str, Any]:
        """Lift the pause an interrupted step left, after checking the run. `pause_id` comes from `agent_status`:
        a late request cannot lift a newer pause. The limit and spend do not change.
        The interrupted step's key stays closed: send that step again with a new one."""
        result: dict[str, Any] = self._call("POST", self._run_path(run_id) + "/resume", {"pause_id": pause_id})
        return result

    @staticmethod
    def _run_path(run_id: str) -> str:
        if not 1 <= len(run_id) <= 96 or not run_id.isascii() or not all(c.isalnum() or c in "-_" for c in run_id):
            raise ValueError("invalid run id")
        return f"/v1/agent-runs/{run_id}"

    def _answer(
        self,
        path: str,
        body: dict[str, Any],
        timeout: float | None,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + (self._answer_timeout if timeout is None else timeout)
        key = {"Idempotency-Key": idempotency_key or uuid.uuid4().hex}
        for sent in range(1, SENDS + 1):
            try:
                status, result = self._request("POST", path, body, key)
                break
            except ServiceError as error:
                lost = error.status in (0, 502, 504) or error.code == "request_in_progress"
                if not lost or sent == SENDS or time.monotonic() + self._poll_seconds > deadline:
                    raise
                self._sleep(self._poll_seconds)
        while status == 202 and isinstance(result, dict) and result.get("poll_url"):
            url = str(result["poll_url"])
            wait = self._poll_wait(result)
            if time.monotonic() + wait > deadline:
                raise ServiceError(202, "answer_pending", f"the answer is not ready yet; poll {url}")
            self._sleep(wait)
            try:
                status, polled = self._request("GET", url)
            except ServiceError as error:
                # The poll itself did not get through (rate limit, a gateway): try again within the time left.
                if error.status not in (0, 429, 502, 504):
                    raise
                continue
            result = polled if status != 202 else result | (polled if isinstance(polled, dict) else {})
        answer: dict[str, Any] = result
        return answer

    def _poll_wait(self, pending: Mapping[str, Any]) -> float:
        try:
            return max(self._poll_seconds, float(pending.get("retry_after") or 0))
        except (TypeError, ValueError):
            return self._poll_seconds

    def label(self, reference: str, correct_answer: str) -> dict[str, Any] | None:
        """Attaches the reviewed correct answer to a shadow job, by the reference `shadow` returned (or the
        service's id). Returns None, without raising, when the service refuses or cannot be reached."""
        try:
            result: dict[str, Any] = self._call("POST", f"/v1/shadow/{reference}/label", {"label": correct_answer})
            return result
        except ServiceError:
            return None

    def shadow_result(self, reference: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", f"/v1/shadow/{reference}")
        return result

    def benchmark(
        self, task: Mapping[str, Any], examples: Sequence[Mapping[str, Any]], *, current_cost_usd_per_call: str | None = None,
        budget_usd: str | None = None, wait: bool = False, poll_seconds: float = 2.0, max_wait_seconds: float = 900.0,
    ) -> dict[str, Any]:  # fmt: skip
        """Queues a benchmark (`POST /v1/benchmarks`); with `wait`, polls until it is done and returns its status
        with the report. Raises `ServiceError`."""
        body: dict[str, Any] = {"task": dict(task), "examples": [dict(example) for example in examples]}
        if current_cost_usd_per_call is not None:
            body["current_cost_usd_per_call"] = current_cost_usd_per_call
        if budget_usd is not None:
            body["budget_usd"] = budget_usd
        queued: dict[str, Any] = self._call("POST", "/v1/benchmarks", body)
        if not wait:
            return queued
        deadline = time.monotonic() + max_wait_seconds
        while True:
            status: dict[str, Any] = self._call("GET", str(queued["status_url"]))
            if status.get("status") not in ("queued", "running") or time.monotonic() > deadline:
                return status
            time.sleep(poll_seconds)

    # ---- shadow: fire and forget -------------------------------------------------------------

    def shadow(self, task: str, their_answer: str, their_cost: float | str | None = None, task_class: str | None = None) -> str:
        """Queues a shadow job and returns its reference at once. Never raises; when the queue is full the
        item is dropped and counted."""
        reference = "sdk_" + uuid.uuid4().hex
        try:
            item: dict[str, Any] = {"task": task, "their_answer": their_answer, "id": reference}
            if their_cost is not None:
                item["their_cost_usd"] = f"{float(their_cost):.12f}".rstrip("0").rstrip(".") if not isinstance(their_cost, str) else their_cost
            if task_class is not None:
                item["task_class"] = task_class
            self._ensure_worker()
            self._queue.put_nowait(item)
            with self._lock:
                self.stats["queued"] += 1
        except Exception:  # noqa: BLE001 - never into the caller's path: a full queue or anything else is a drop
            with self._lock:
                self.stats["dropped"] += 1
        return reference

    def _ensure_worker(self) -> None:
        if self._closed:
            raise RuntimeError("closed")
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._drain, daemon=True, name="impolite-shadow")
                self._worker.start()

    def _drain(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                try:
                    self._call("POST", "/v1/shadow", item)
                    outcome = "sent"
                except Exception:  # noqa: BLE001 - counted, never raised
                    outcome = "failed"
                with self._lock:
                    self.stats[outcome] += 1
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 30.0) -> bool:
        """Waits until every queued shadow item was sent or failed. False on timeout."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.01)
        return True

    def close(self, timeout: float = 30.0) -> None:
        """Sends what is queued (up to `timeout`), then stops the background thread."""
        self.flush(timeout)
        self._closed = True
        worker = self._worker
        if worker is not None and worker.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                return
            worker.join(timeout)
