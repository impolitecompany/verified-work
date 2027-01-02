"""Chat turns: `POST /v1/chat/completions` and `GET /v1/models`, in the shape agent programs already speak.

A turn is one reply of one model to a conversation, tool calls included. The providers that offer chat
(`vw_client.chat`) are ranked by their standing bid and the cheapest one that can take the turn gets it; when
it fails, the next is asked. The account's credit pays the provider's price for the turn and the service's fee.

What this is not: a job. One provider answers, nothing is compared, and the settlement contract, which pays
for agreement, settles none of it. A turn is paid from account credit in this service's own ledger. So only
providers the operator runs (`wrapped`) are offered chat: there is no way yet to pay anybody else for a turn.

The flow of a turn:

1. `open`: the most the turn can be charged is debited as a hold (`hold:chat:<id>`), trial credit first, and
   a row is written in `chat_turns` in the same transaction.
2. `run`: the providers are asked in order of price. A provider refuses a turn that would cost more than the
   hold allows before it pays for the model.
3. The hold comes back and the charge is debited, in one transaction. A turn that produced nothing gets its
   hold back in full. A hold whose process died is given back by `sweep`.

No message, tool definition or reply is stored or logged: the table and the log hold ids, counts and amounts.

No `from __future__ import annotations` here, for the same reason as in `app.py`.
"""

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from vw_client.chat import ChatRefused, ChatTerms, checked_messages, checked_options, output_tokens, wants_tools
from vw_client.provider_protocol import ChatReply, ProtocolError

from .config import ChatSettings, Settings, SignupSettings, micro_to_usd_str
from .errors import ApiError
from .logs import log
from .market_store import ProviderRow
from .relayer import Relayer
from .store import KeyRow, Store

logger = logging.getLogger("vw_service")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_turns (
    id TEXT PRIMARY KEY,
    created_at BIGINT NOT NULL,
    key_id BIGINT NOT NULL,
    wallet_id BIGINT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    hold_reference TEXT NOT NULL,
    hold_micro BIGINT NOT NULL,
    tools BIGINT NOT NULL DEFAULT 0,
    provider TEXT NOT NULL DEFAULT '',
    price_micro BIGINT NOT NULL DEFAULT 0,
    fee_micro BIGINT NOT NULL DEFAULT 0,
    charged_micro BIGINT NOT NULL DEFAULT 0,
    cost_nano BIGINT NOT NULL DEFAULT 0,
    tokens_in BIGINT NOT NULL DEFAULT 0,
    tokens_out BIGINT NOT NULL DEFAULT 0,
    attempts BIGINT NOT NULL DEFAULT 0,
    finished_at BIGINT
);
CREATE INDEX IF NOT EXISTS chat_turns_status ON chat_turns(status, created_at)
"""
# open: the hold is out and the turn may be running. done: charged. failed: no turn, hold given back.
# released: the hold of a turn whose process died, given back by the sweep. held: the charge could not be
# debited after the turn, so the hold was kept as the charge. unpaid: a turn finished after the sweep gave
# its hold back, on an account that could no longer pay it. An alert says so for both.
SIZES = ("small", "medium", "large")
AUTO = "auto"
SETTLEMENT = "account credit; chat turns are not settled at the contract"
MIN_HOLD = 200  # micro-dollars: under this no turn is started
FAILED_SCOPE, HOUR = "chat_failed", 3600
# A turn that may have cost its provider money with nothing to charge the account for: the provider says it paid
# and got nothing, or it was still working (it may have paid) when the time ran out. `too_late` and `busy` are
# not among them: the provider says it paid nothing.
COSTLY = ("paid_no_turn", "timeout")


def model_id(name: str) -> str:
    """The id a model is asked for by: its name in lower case, anything but letters, digits and dots as a dash."""
    return re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-")


@dataclass(frozen=True)
class Offer:
    row: ProviderRow
    terms: ChatTerms
    bid: int | None  # the provider's standing bid for a job of the first task class; None: it has none now

    @property
    def model(self) -> str:
        return model_id(self.row.model)


@dataclass
class Turn:
    id: str
    key_id: int
    wallet: int
    asked: str  # the model the request named
    request: dict[str, Any]
    offers: list[Offer]
    hold_reference: str
    hold: int
    max_price: int
    created: int


class ChatMarket:
    def __init__(
        self, settings: Settings, store: Store, relayer: Relayer, *, after_debit: Callable[[int], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:  # fmt: skip
        self.chat: ChatSettings = settings.chat
        self.signup: SignupSettings = settings.signup
        self.task_class = settings.task_classes[0]
        self.store, self.relayer = store, relayer
        self._after_debit = after_debit
        self._monotonic = monotonic
        self._terms: dict[str, tuple[float, int, ChatTerms | None]] = {}  # address -> asked at, issued_at, terms
        self._terms_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="chat-info")
        self._running: dict[int, int] = {}  # wallet -> its turns running in this process
        self._running_lock = threading.Lock()
        with store.database.begin(True) as con:
            for statement in SCHEMA.split(";"):
                con.execute(statement)

    # ---- who offers chat ------------------------------------------------------------------

    def _terms_of(self, row: ProviderRow) -> ChatTerms | None:
        try:
            return self.relayer.provider_client(row, self.chat.info_seconds).info().chat
        except ProtocolError:
            return None  # unreachable, or it says it cannot buy a model call now

    def offers(self) -> list[Offer]:
        """The approved providers the operator runs that serve chat now, cheapest standing bid first."""
        rows = [row for row in self.relayer.db.providers("approved") if row.kind == "wrapped"]
        now = self._monotonic()
        with self._terms_lock:
            stale = [
                row for row in rows
                if (held := self._terms.get(row.address)) is None or held[1] != row.issued_at or now - held[0] >= self.chat.terms_cache_seconds
            ]  # fmt: skip
        if stale:
            asked = {row.address: (row, self._pool.submit(self._terms_of, row)) for row in stale}
            wait([future for _, future in asked.values()], timeout=self.chat.info_seconds + 1)
            with self._terms_lock:
                for address, (row, future) in asked.items():
                    self._terms[address] = (now, row.issued_at, future.result() if future.done() else None)
        with self._terms_lock:
            terms = {row.address: self._terms[row.address][2] for row in rows if row.address in self._terms}
        if not any(terms.values()):
            return []
        try:
            quotes = self.relayer.quotes(self.task_class)
        except ApiError:
            quotes = {}
        found = [
            Offer(row, given, quotes[row.address][1].price if row.address in quotes else None)
            for row in rows
            if (given := terms.get(row.address)) is not None and row.model
        ]
        return sorted(found, key=lambda o: (o.bid is None, o.bid or 0, o.row.address))

    def models(self) -> list[dict[str, Any]]:
        offers = self.offers()
        out: list[dict[str, Any]] = []
        if offers:
            out.append({
                "id": AUTO, "object": "model", "created": 0, "owned_by": "impolite",
                "impolite": {"what": "the cheapest provider that can take the turn", "providers": len(offers),
                             "tools": any(o.terms.tools for o in offers), "max_output_tokens": max(o.terms.max_tokens for o in offers)},
            })  # fmt: skip
        for name in dict.fromkeys(o.model for o in offers):
            same = [o for o in offers if o.model == name]
            out.append({
                "id": name, "object": "model", "created": 0, "owned_by": model_id(same[0].row.family) or "impolite",
                "impolite": {"name": same[0].row.model, "providers": len(same), "operators": sorted({o.row.name for o in same if o.row.name}),
                             "size": same[0].row.size or None, "tools": any(o.terms.tools for o in same),
                             "max_output_tokens": max(o.terms.max_tokens for o in same)},
            })  # fmt: skip
        return out

    def candidates(self, asked: str, tools: bool) -> list[Offer]:
        """The offers that can take a turn for the model `asked`, cheapest first. `auto` (or nothing) is any
        model, a size is any model of that size, anything else is one model's id."""
        name = asked.strip().lower()
        name = name.split("/", 1)[1] if name.startswith("impolite/") else name
        offers = self.offers()
        if not offers:
            raise ApiError(503, "chat_unavailable", "no provider is serving chat turns now; try again shortly", retry_after=30)
        if name in ("", AUTO):
            named = offers
        elif name in SIZES:
            named = [o for o in offers if o.row.size == name]
        else:
            named = [o for o in offers if o.model == name]
        if not named:
            ids = [AUTO, *dict.fromkeys(o.model for o in offers)]
            raise ApiError(404, "model_not_found", f"no model {asked!r} here; GET /v1/models lists them", models=ids)
        fit = [o for o in named if o.terms.tools or not tools]
        if not fit:
            raise ApiError(400, "tools_not_offered", f"no provider of {asked!r} takes tools; ask for 'auto' or another model")
        return fit

    # ---- one turn -------------------------------------------------------------------------

    def fee(self, price: int) -> int:
        return -(-price * self.chat.fee_bps // 10_000)

    def open(self, key: KeyRow, body: Mapping[str, Any]) -> Turn:
        """Checks the request, finds who can take it and holds the most the turn can be charged. Everything
        that can refuse a turn before any provider is asked raises here."""
        try:
            checked_messages(body)
            checked_options(body)
            limit = output_tokens(body, 65_536)
        except ChatRefused as error:
            raise ApiError(400, "bad_request", str(error)) from None
        if body.get("n") not in (None, 1):
            raise ApiError(400, "bad_request", "one choice per turn: n must be 1")
        asked = body.get("model")
        if asked is not None and not isinstance(asked, str):
            raise ApiError(400, "bad_request", "model must be a string")
        asked = asked or AUTO
        offers = self.candidates(asked, wants_tools(body))
        if self.store.window_count(FAILED_SCOPE, str(key.wallet_id), HOUR) >= self.chat.failed_per_key_per_hour:
            raise ApiError(
                429, "too_many_failed_turns",
                "too many of this account's turns in the last hour timed out or came back empty after the model "
                "was paid; they were not charged, and no more are started until the hour is over",
                retry_after=HOUR - self.store.now() % HOUR,
            )  # fmt: skip
        if not self.store.window_hit("chat_key", str(key.wallet_id), 60, self.chat.per_key_per_minute):
            raise ApiError(
                429, "rate_limited", "too many chat turns for this account in the last minute",
                retry_after=60 - self.store.now() % 60,
            )  # fmt: skip
        with self._running_lock:
            if self._running.get(key.wallet_id, 0) >= self.chat.concurrent_per_key:
                raise ApiError(
                    429, "rate_limited", f"this account has {self.chat.concurrent_per_key} turns running; wait for one to end",
                    retry_after=5,
                )  # fmt: skip
            self._running[key.wallet_id] = self._running.get(key.wallet_id, 0) + 1
        try:
            return self._hold(key, body, asked, offers, limit)
        except BaseException:
            self._ended(key.wallet_id)
            raise

    def _ended(self, wallet: int) -> None:
        with self._running_lock:
            left = self._running.get(wallet, 0) - 1
            if left > 0:
                self._running[wallet] = left
            else:
                self._running.pop(wallet, None)

    def _hold(self, key: KeyRow, body: Mapping[str, Any], asked: str, offers: list[Offer], limit: int) -> Turn:
        request = {name: value for name, value in body.items() if name not in ("model", "stream", "stream_options", "n", "user")}
        request["max_tokens"] = limit
        request.pop("max_completion_tokens", None)
        turn_id = "chatcmpl-" + secrets.token_urlsafe(18)
        reference = f"hold:chat:{turn_id}"
        full = self.chat.max_turn_micro + self.fee(self.chat.max_turn_micro)
        with self.store.database.begin(True) as con:
            wallet = self.store.wallet_in(con, key.id)
            balance = int(con.execute("SELECT balance_micro FROM keys WHERE id = ?", (wallet,)).fetchone()[0])
            hold = min(full, balance)
            taken = None
            if hold >= MIN_HOLD:
                taken = self.store.debit_in(
                    con, key.id, hold, reference, trial_daily_cap_micro=self.signup.daily_trial_spend_micro,
                    trial_total_cap_micro=self.signup.total_trial_spend_micro,
                )  # fmt: skip
            if taken is not None:
                con.execute(
                    "INSERT INTO chat_turns (id, created_at, key_id, wallet_id, model, status, hold_reference, hold_micro, tools)"
                    " VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?)",
                    (turn_id, self.store.now(), key.id, wallet, asked[:80], reference, hold, int(wants_tools(body))),
                )
        if taken is None:
            if hold >= MIN_HOLD:
                raise ApiError(
                    429, "trial_credit_paused",
                    "trial credit cannot be spent now (the service's trial allowance is used up) and the paid credit "
                    "does not cover a turn",
                    retry_after=86_400 - self.store.now() % 86_400, balance=balance,
                )  # fmt: skip
            raise ApiError(
                402, "credit_exhausted",
                f"credit exhausted: the balance is {micro_to_usd_str(balance)} USD; add credit to go on",
                balance=balance,
            )  # fmt: skip
        max_price = hold * 10_000 // (10_000 + self.chat.fee_bps)
        while max_price > 0 and max_price + self.fee(max_price) > hold:
            max_price -= 1
        return Turn(turn_id, key.id, key.wallet_id, asked, request, offers, reference, hold, max_price, self.store.now())

    def run(self, turn: Turn) -> dict[str, Any]:
        """Asks the providers in order and settles the turn. Returns the chat completion, or raises after the
        hold was given back."""
        try:
            return self._run(turn)
        finally:
            self._ended(turn.wallet)

    def _run(self, turn: Turn) -> dict[str, Any]:
        began = self._monotonic()
        deadline = began + self.chat.turn_seconds
        errors: list[str] = []
        for offer in turn.offers[: self.chat.attempts]:
            left = deadline - self._monotonic()
            if left < 1:
                errors.append("timeout")
                break
            try:
                # The provider is told how long this side still waits, a little less than it does wait: past
                # that the provider pays for nothing.
                reply = self.relayer.provider_client(offer.row, left).chat(turn.request, turn.max_price, left - 0.5)
            except ProtocolError as error:
                slow = error.code == "unreachable" and deadline - self._monotonic() < 1
                errors.append("timeout" if slow else error.code)
                if errors[-1] in COSTLY:
                    # The model was paid, or may have been. Whatever went wrong may be this request's doing,
                    # and the next provider would pay for it again.
                    break
                continue
            return self._settle(turn, offer, reply, len(errors) + 1, round((self._monotonic() - began) * 1000))
        self._fail(turn, len(errors))
        if any(code in COSTLY for code in errors):
            self.store.window_hit(FAILED_SCOPE, str(turn.wallet), HOUR, 10**9)
        log(logger, "chat_turn_failed", turn=turn.id, key_id=turn.key_id, model=turn.asked[:80], errors=",".join(errors))
        if errors and all(code == "price_above_max" for code in errors):
            raise ApiError(
                402, "turn_over_limit",
                f"this turn would cost more than {micro_to_usd_str(turn.max_price)} USD, the most one turn may cost "
                "here with this balance; shorten the conversation or lower max_tokens",
                max_turn_usd=micro_to_usd_str(turn.max_price),
            )  # fmt: skip
        if "timeout" in errors or "too_late" in errors:
            raise ApiError(
                504, "turn_timeout",
                f"no provider finished the turn within {self.chat.turn_seconds:g} seconds; nothing was charged. "
                "Ask for fewer output tokens (max_tokens) or a faster model",
            )  # fmt: skip
        raise ApiError(502, "no_turn", "no provider produced this turn; nothing was charged", retry_after=5)

    def _settle(self, turn: Turn, offer: Offer, reply: ChatReply, attempts: int, ms: int) -> dict[str, Any]:
        price = min(reply.price, turn.max_price)
        fee = self.fee(price)
        charged = price + fee
        now = self.store.now()
        done = (offer.row.address, price, fee, reply.cost_nano, reply.tokens_in, reply.tokens_out, attempts, now, turn.id)
        record = (
            "UPDATE chat_turns SET status = ?, provider = ?, price_micro = ?, fee_micro = ?, charged_micro = ?, cost_nano = ?,"
            " tokens_in = ?, tokens_out = ?, attempts = ?, finished_at = ? WHERE id = ?"
        )
        caps = {"trial_daily_cap_micro": self.signup.daily_trial_spend_micro, "trial_total_cap_micro": self.signup.total_trial_spend_micro}
        kept, held = False, True
        try:
            with self.store.database.begin(True) as con:
                mine = con.execute("UPDATE chat_turns SET status = 'settling' WHERE id = ? AND status = 'open'", (turn.id,))
                held = mine.rowcount == 1  # False: the sweep took this turn for dead and gave the hold back already
                if held:
                    self.store.credit_in(con, turn.key_id, turn.hold, f"release:{turn.hold_reference}", source=turn.hold_reference)
                if self.store.debit_in(con, turn.key_id, charged, f"chat:{turn.id}", **caps) is None:
                    raise _Uncovered
                con.execute(record, ("done", done[0], price, fee, charged, *done[3:]))
        except _Uncovered:
            # Cannot happen while the hold is still out: it covers the charge. Should it, the hold stays debited
            # as the charge. A turn whose hold the sweep gave back, on an account that spent it since, is not paid.
            kept = True
            charged = turn.hold if held else 0
            with self.store.database.begin(True) as con:
                con.execute(record, ("held" if held else "unpaid", done[0], price, fee, charged, *done[3:]))
            log(logger, "alert", source="chat", message=f"turn {turn.id}: the charge could not be debited; charged {charged}")
        log(
            logger, "chat_turn", turn=turn.id, key_id=turn.key_id, provider=offer.row.address, model=offer.model,
            price=price, fee=fee, charged=charged, cost_nano=reply.cost_nano, kept=kept,
            tokens_in=reply.tokens_in, tokens_out=reply.tokens_out, attempts=attempts, ms=ms,
            tools=bool(reply.message.get("tool_calls")),
        )  # fmt: skip
        if self._after_debit is not None:
            try:
                self._after_debit(turn.key_id)
            except Exception:  # a credit notice must never fail a turn that was paid for
                logger.exception("credit notice after a chat turn failed")
        return {
            "id": turn.id,
            "object": "chat.completion",
            "created": turn.created,
            "model": offer.model,
            "choices": [{"index": 0, "message": reply.message, "finish_reason": reply.finish_reason, "logprobs": None}],
            "usage": {
                "prompt_tokens": reply.tokens_in, "completion_tokens": reply.tokens_out,
                "total_tokens": reply.tokens_in + reply.tokens_out,
            },
            "impolite": {
                "provider": offer.row.address, "operator": offer.row.name or None, "model": offer.row.model,
                "price_usd": micro_to_usd_str(price), "fee_usd": micro_to_usd_str(fee),
                "charged_usd": micro_to_usd_str(charged), "attempts": attempts,
                "settlement": SETTLEMENT,
            },
        }  # fmt: skip

    def _fail(self, turn: Turn, attempts: int) -> None:
        with self.store.database.begin(True) as con:
            mine = con.execute(
                "UPDATE chat_turns SET status = 'failed', attempts = ?, finished_at = ? WHERE id = ? AND status = 'open'",
                (attempts, self.store.now(), turn.id),
            )
            if mine.rowcount == 1:
                self.store.credit_in(con, turn.key_id, turn.hold, f"release:{turn.hold_reference}", source=turn.hold_reference)

    def sweep(self) -> int:
        """Gives back the holds of turns left open by a process that died. A turn cannot run longer than
        `turn_seconds`, so one open well past that has nobody working on it."""
        cutoff = self.store.now() - int(self.chat.turn_seconds) - 300
        with self.store.database.begin(False) as con:
            rows = con.execute(
                "SELECT id, key_id, hold_reference, hold_micro FROM chat_turns WHERE status = 'open' AND created_at < ?", (cutoff,)
            ).fetchall()
        freed = 0
        for turn_id, key_id, reference, hold in rows:
            with self.store.database.begin(True) as con:
                mine = con.execute(
                    "UPDATE chat_turns SET status = 'released', finished_at = ? WHERE id = ? AND status = 'open'",
                    (self.store.now(), turn_id),
                )
                if mine.rowcount == 1:
                    self.store.credit_in(con, int(key_id), int(hold), f"release:{reference}", source=str(reference))
                    freed += 1
        if freed:
            log(logger, "chat_holds_released", turns=freed)
        return freed

    def describe(self) -> dict[str, Any]:
        """For `/v1/info`: how chat turns are priced and paid. No provider is asked anything here."""
        return {
            "endpoint": "POST /v1/chat/completions",
            "models": "GET /v1/models",
            "shape": "OpenAI chat completions: messages, tools, tool_choice, max_tokens, stream",
            "selection": "the cheapest provider that serves the model asked for, by its standing bid; 'auto' is any model",
            "price": "the provider's price for the turn (its cost of the model call and its margin) plus the fee",
            "fee_bps": self.chat.fee_bps,
            "max_turn_usd": micro_to_usd_str(self.chat.max_turn_micro),
            "max_turn_seconds": self.chat.turn_seconds,
            "max_body_bytes": self.chat.max_body_bytes,
            "charged": "once per turn that produced a reply; a turn that fails or times out is not charged",
            "content": "text only: a message is a string or parts of type 'text'",
            "failed_turns": f"after {self.chat.failed_per_key_per_hour} turns in an hour that timed out or came back empty "
            "after the model was paid, an account waits for the hour to end",
            "settlement": SETTLEMENT,
            "providers": "run by the service; an independent provider is not offered chat turns yet",
            "stored": "ids, token counts and amounts; no message, tool or reply",
        }


class _Uncovered(Exception):
    pass


# ---- HTTP ---------------------------------------------------------------------------------


def _event(data: Mapping[str, Any]) -> bytes:
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


def stream_of(completion: Mapping[str, Any], usage: bool) -> Iterator[bytes]:
    """A finished turn as the server-sent events of a streamed one: the role, the text, each tool call whole,
    the finish reason, then `[DONE]`."""
    head = {key: completion[key] for key in ("id", "created", "model")} | {"object": "chat.completion.chunk"}
    choice = completion["choices"][0]
    message = choice["message"]

    def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
        return _event(head | {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    yield chunk({"role": "assistant", "content": ""})
    if message.get("content"):
        yield chunk({"content": message["content"]})
    for index, call in enumerate(message.get("tool_calls") or []):
        yield chunk({"tool_calls": [{"index": index, **call}]})
    yield chunk({}, choice["finish_reason"])
    if usage:
        yield _event(head | {"choices": [], "usage": completion["usage"], "impolite": completion["impolite"]})
    yield b"data: [DONE]\n\n"


def add_chat_routes(app: FastAPI, market: ChatMarket, require_key: Callable[..., KeyRow], limit_ip: Callable[..., str]) -> None:
    Key = Annotated[KeyRow, Depends(require_key)]
    IpSubject = Annotated[str, Depends(limit_ip)]

    @app.get("/v1/models", summary="Models that take chat turns")
    def models(_: IpSubject) -> dict[str, Any]:
        return {"object": "list", "data": market.models()}

    @app.post(
        "/v1/chat/completions", summary="One chat turn, tool calls included, from the cheapest provider",
        response_model=None, responses={402: {"description": "Credit exhausted, or the turn is over the limit"}},
    )  # fmt: skip
    def completions(body: Annotated[dict[str, Any], Body()], key: Key) -> Response:
        turn = market.open(key, body)
        if body.get("stream") is not True:
            return JSONResponse(market.run(turn))
        options = body.get("stream_options")
        usage = isinstance(options, dict) and options.get("include_usage") is True
        # The turn runs beside the response, which sends a comment now and then so that nothing between here
        # and the caller takes the silence for a dead connection. It is started here and not when the response
        # is first read: a caller that leaves before then would otherwise keep its hold, and its place among
        # the account's running turns, until the sweep.
        box: dict[str, Any] = {}
        finished = threading.Event()

        def work() -> None:
            try:
                box["completion"] = market.run(turn)
            except ApiError as error:
                box["error"] = error.body()
            except Exception:  # the caller is told something, and the log has the rest
                logger.exception("chat turn failed")
                box["error"] = {"error": {"code": "internal_error", "message": "the turn failed"}}
            finally:
                finished.set()

        threading.Thread(target=work, name="chat-turn", daemon=True).start()

        def events() -> Iterator[bytes]:
            while not finished.wait(market.chat.keepalive_seconds):
                yield b": waiting\n\n"
            if "completion" in box:
                yield from stream_of(box["completion"], usage)
            else:
                yield _event(box["error"])
                yield b"data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
