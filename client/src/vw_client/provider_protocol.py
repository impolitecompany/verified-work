"""The provider protocol: what a relayer and a provider say to each other over HTTP.

Version `vw-provider/2` (version 1 had no mid role; its job authorizations are another format). JSON bodies; addresses, hashes and signatures are 0x-prefixed hex; amounts
are decimal strings in the settlement token's base units. A provider is identified by the address of
the key it signs with. The settlement messages it signs (ProviderCommit, ProviderReveal, MidAnswer,
TrustedAnswer) are the contract's and live in `settlement.py`; the two messages defined here (Quote
and ProviderRegistration) are off-chain only and use their own EIP-712 domain, so a signature on one
can never be replayed as a settlement message.

    GET  /v1/provider   who the provider is: address, roles, task classes, vendor family
    POST /v1/quote      {task_class}                                   -> a signed Quote
    POST /v1/prepare    {caller, prompt, task_class}                   -> {ready}: the provider runs its model on the
                                                                          prompt now, before any job exists, and says
                                                                          only whether it has a usable answer. The
                                                                          answer itself stays private until reveal. The
                                                                          call is unpaid and unbacked, so a provider
                                                                          limits it (error `prepare_limit`) or does not
                                                                          offer it (`prepare_not_offered`); a later
                                                                          commit for the same caller and prompt uses
                                                                          the answer already made.
    POST /v1/commit     {authorization, caller_signature, prompt, task_class, blank_ok?}
                                                                       -> price, commitment, ProviderCommit signature.
                                                                          A provider with no usable answer declines
                                                                          (error `no_answer`), so that the relayer can
                                                                          ask another one; with `blank_ok: true` it
                                                                          commits to a value it will never open
                                                                          instead, for a job that has no other pair
                                                                          (it is then "did not reveal" and not paid).
    POST /v1/reveal     {job_key, counterparty: {price, commitment, signature}}
                                                                       -> answer, answer_hash, salt, ProviderReveal signature
    POST /v1/mid        {authorization, caller_signature, prompt, commits: {a, b}}
                                                                       -> answer, answer_hash, price, MidAnswer signature
                                                                          over both low-cost commitments; only the
                                                                          job's midProvider answers here
    POST /v1/trusted    the same body                                  -> the same reply with a TrustedAnswer signature;
                                                                          only the job's trustedProvider answers here
    POST /v1/settled    {job_key}                                      -> a hint that the job was settled; the provider
                                                                          checks the settlement itself
    POST /v1/chat       {request, max_price, seconds?}                 -> one turn of a conversation, tool calls
                                                                          included (`chat.py`): the message, the
                                                                          token counts and the price. Offered only by
                                                                          a provider whose `/v1/provider` carries
                                                                          `chat`. It is not a job: nothing is signed
                                                                          and the contract settles none of it, so a
                                                                          provider offers it to a relayer it has its
                                                                          own arrangement with. A turn that would
                                                                          cost more than `max_price` is refused
                                                                          before the model is paid (`price_above_max`),
                                                                          and so is one with too little of `seconds`
                                                                          left (`too_late`). `paid_no_turn`: the model
                                                                          was paid and gave nothing

Errors are `{"error": {"code": ..., "message": ...}}` with a 4xx or 5xx status.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .canonical import keccak256, task_class_id
from .chat import ChatTerms
from .model import Address
from .settlement import Domain, JobAuthorization, from_hex, to_hex, word

PROTOCOL = "vw-provider/2"
MARKET_DOMAIN_NAME = "VerifiedWorkMarket"
ROLES = ("low_cost", "mid", "trusted")

_DOMAIN_TYPEHASH = keccak256(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
QUOTE_TYPE = "Quote(address provider,bytes32 taskClass,address token,uint256 price,uint256 validUntil)"
REGISTRATION_TYPE = (
    "ProviderRegistration(address provider,bytes32 endpointHash,bytes32 taskClassesHash,bytes32 rolesHash,"
    "bytes32 familyHash,uint256 issuedAt,bytes32 accessTokenHash)"
)
JOB_REQUEST_TYPE = "JobRequest(address caller,bytes32 promptHash,bytes32 taskClass,uint256 issuedAt)"
MARKET_DOMAIN_TYPE = "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
QUOTE_TYPEHASH = keccak256(QUOTE_TYPE.encode())
JOB_REQUEST_TYPEHASH = keccak256(JOB_REQUEST_TYPE.encode())
REGISTRATION_TYPEHASH = keccak256(REGISTRATION_TYPE.encode())


class ProtocolError(Exception):
    """The other side answered with an error, or with something that is not the protocol."""

    def __init__(self, code: str, message: str = "", status: int = 0) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.status = status


def market_digest(domain: Domain, struct_hash: bytes) -> bytes:
    """The digest of an off-chain market message: same chain and contract, a different domain name."""
    separator = keccak256(
        _DOMAIN_TYPEHASH
        + keccak256(MARKET_DOMAIN_NAME.encode())
        + keccak256(b"1")
        + word(domain.chain_id)
        + word(domain.verifying_contract)
    )
    return keccak256(b"\x19\x01" + separator + struct_hash)


def _list_hash(values: Sequence[str]) -> bytes:
    return keccak256(",".join(sorted(values)).encode())


def _upstream(data: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """The optional `upstream` object of a reply: service, intent, reference, amount, as the provider states them.
    It is not signed and proves nothing by itself; a reference can be checked on the chain it names."""
    raw = data.get("upstream")
    if not isinstance(raw, dict):
        return ()
    return tuple(sorted((str(key)[:40], str(value)[:200]) for key, value in raw.items()))[:12]


@dataclass(frozen=True)
class PrepareReport:
    """A provider's answer to `prepare`: whether it holds a usable answer, and, as it states them, whether
    this request paid for the model call (None: it did not say), what that cost and the upstream payment."""

    ready: bool
    paid_now: bool | None = None
    cost_nano: int | None = None
    upstream: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Quote:
    """A provider's standing bid for a task class, signed, valid until a time."""

    provider: Address
    task_class: bytes
    token: Address
    price: int
    valid_until: int
    signature: bytes = b""

    def digest(self, domain: Domain) -> bytes:
        struct = keccak256(
            QUOTE_TYPEHASH
            + word(self.provider)
            + word(self.task_class)
            + word(self.token)
            + word(self.price)
            + word(self.valid_until)
        )
        return market_digest(domain, struct)

    def to_json(self) -> dict[str, str]:
        return {
            "provider": to_hex(self.provider),
            "task_class": to_hex(self.task_class),
            "token": to_hex(self.token),
            "price": str(self.price),
            "valid_until": str(self.valid_until),
            "signature": to_hex(self.signature),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Quote:
        return cls(
            from_hex(data["provider"], 20), from_hex(data["task_class"], 32), from_hex(data["token"], 20),
            int(data["price"]), int(data["valid_until"]), from_hex(data["signature"]),
        )  # fmt: skip


@dataclass(frozen=True)
class JobRequest:
    """A caller asking a relayer for a job proposal, signed by the caller's key. It proves control of the
    caller address before any provider is asked to work on the prompt (`/v1/prepare`), and nothing else: it
    moves no money and is not a settlement message (the domain name differs from the contract's)."""

    caller: Address
    prompt_hash: bytes
    task_class: bytes
    issued_at: int

    @classmethod
    def of(cls, caller: Address, prompt: str, task_class: str, issued_at: int) -> JobRequest:
        return cls(caller, keccak256(prompt.encode("utf-8")), task_class_id(task_class), issued_at)

    def digest(self, domain: Domain) -> bytes:
        struct = keccak256(
            JOB_REQUEST_TYPEHASH + word(self.caller) + word(self.prompt_hash) + word(self.task_class) + word(self.issued_at)
        )
        return market_digest(domain, struct)

    def typed_data(self, domain: Domain) -> dict[str, Any]:
        """The full EIP-712 document a wallet signs (`eth_signTypedData_v4`)."""

        def fields(type_string: str) -> list[dict[str, str]]:
            inner = type_string[type_string.index("(") + 1 : -1]
            return [{"type": part.split(" ")[0], "name": part.split(" ")[1]} for part in inner.split(",")]

        return {
            "types": {"EIP712Domain": fields(MARKET_DOMAIN_TYPE), "JobRequest": fields(JOB_REQUEST_TYPE)},
            "primaryType": "JobRequest",
            "domain": {
                "name": MARKET_DOMAIN_NAME,
                "version": "1",
                "chainId": domain.chain_id,
                "verifyingContract": to_hex(domain.verifying_contract),
            },
            "message": {
                "caller": to_hex(self.caller),
                "promptHash": to_hex(self.prompt_hash),
                "taskClass": to_hex(self.task_class),
                "issuedAt": self.issued_at,
            },
        }


@dataclass(frozen=True)
class Registration:
    """A provider announcing itself to a relayer, signed by the provider's key."""

    provider: Address
    endpoint: str
    task_classes: tuple[str, ...]
    roles: tuple[str, ...]
    family: str
    issued_at: int
    signature: bytes = b""
    # The bearer token the relayer must send with every request to this provider. Its hash is signed, the
    # token itself travels only in the registration body (over https) and is never part of a repr.
    access_token: str = field(default="", repr=False)

    def digest(self, domain: Domain) -> bytes:
        struct = keccak256(
            REGISTRATION_TYPEHASH
            + word(self.provider)
            + keccak256(self.endpoint.encode())
            + _list_hash(self.task_classes)
            + _list_hash(self.roles)
            + keccak256(self.family.encode())
            + word(self.issued_at)
            + keccak256(self.access_token.encode())
        )
        return market_digest(domain, struct)

    def to_json(self) -> dict[str, Any]:
        return {
            "provider": to_hex(self.provider),
            "endpoint": self.endpoint,
            "task_classes": list(self.task_classes),
            "roles": list(self.roles),
            "family": self.family,
            "issued_at": str(self.issued_at),
            "signature": to_hex(self.signature),
            "access_token": self.access_token,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Registration:
        return cls(
            from_hex(data["provider"], 20), str(data["endpoint"]), tuple(str(c) for c in data["task_classes"]),
            tuple(str(r) for r in data["roles"]), str(data.get("family", "")), int(data["issued_at"]),
            from_hex(data["signature"]), str(data.get("access_token") or ""),
        )  # fmt: skip


@dataclass(frozen=True)
class CommitReply:
    job_key: bytes
    price: int
    commitment: bytes
    signature: bytes
    upstream: tuple[tuple[str, str], ...] = ()  # optional, unsigned: how the provider bought this answer

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_key": to_hex(self.job_key),
            "price": str(self.price),
            "commitment": to_hex(self.commitment),
            "signature": to_hex(self.signature),
        }
        if self.upstream:
            out["upstream"] = dict(self.upstream)
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> CommitReply:
        return cls(
            from_hex(data["job_key"], 32), int(data["price"]), from_hex(data["commitment"], 32),
            from_hex(data["signature"]), _upstream(data),
        )  # fmt: skip


@dataclass(frozen=True)
class RevealReply:
    job_key: bytes
    answer: str
    answer_hash: bytes
    salt: bytes
    price: int
    signature: bytes

    def to_json(self) -> dict[str, str]:
        return {
            "job_key": to_hex(self.job_key),
            "answer": self.answer,
            "answer_hash": to_hex(self.answer_hash),
            "salt": to_hex(self.salt),
            "price": str(self.price),
            "signature": to_hex(self.signature),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> RevealReply:
        return cls(
            from_hex(data["job_key"], 32), str(data["answer"]), from_hex(data["answer_hash"], 32),
            from_hex(data["salt"], 32), int(data["price"]), from_hex(data["signature"]),
        )  # fmt: skip


@dataclass(frozen=True)
class TrustedReply:
    """The reply of a mid or a trusted provider: the signature is a MidAnswer or a TrustedAnswer."""

    job_key: bytes
    answer: str
    answer_hash: bytes
    price: int
    signature: bytes
    upstream: tuple[tuple[str, str], ...] = ()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_key": to_hex(self.job_key),
            "answer": self.answer,
            "answer_hash": to_hex(self.answer_hash),
            "price": str(self.price),
            "signature": to_hex(self.signature),
        }
        if self.upstream:
            out["upstream"] = dict(self.upstream)
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> TrustedReply:
        return cls(
            from_hex(data["job_key"], 32), str(data["answer"]), from_hex(data["answer_hash"], 32),
            int(data["price"]), from_hex(data["signature"]), _upstream(data),
        )  # fmt: skip


@dataclass(frozen=True)
class ProviderInfo:
    address: Address
    roles: tuple[str, ...]
    task_classes: tuple[str, ...]
    family: str
    chain_id: int
    settlement: Address
    token: Address
    # Who runs it and which model, for people to read. The market shows them; nothing is decided on them.
    name: str = ""
    model: str = ""
    chat: ChatTerms | None = None  # set when the provider serves chat turns (`POST /v1/chat`)

    def to_json(self) -> dict[str, Any]:
        return ({"chat": self.chat.to_json()} if self.chat else {}) | {
            "protocol": PROTOCOL,
            "address": to_hex(self.address),
            "roles": list(self.roles),
            "task_classes": list(self.task_classes),
            "family": self.family,
            "chain_id": self.chain_id,
            "settlement": to_hex(self.settlement),
            "token": to_hex(self.token),
            "name": self.name,
            "model": self.model,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ProviderInfo:
        if data.get("protocol") != PROTOCOL:
            raise ProtocolError("wrong_protocol", f"expected {PROTOCOL}")
        return cls(
            from_hex(data["address"], 20), tuple(data["roles"]), tuple(data["task_classes"]), str(data["family"]),
            int(data["chain_id"]), from_hex(data["settlement"], 20), from_hex(data["token"], 20),
            str(data.get("name") or ""), str(data.get("model") or ""),
            ChatTerms.from_json(data["chat"]) if isinstance(data.get("chat"), dict) else None,
        )  # fmt: skip


@dataclass(frozen=True)
class ChatReply:
    """A provider's answer to `chat`: the turn, what it counted and what it charges for it."""

    message: dict[str, Any]
    finish_reason: str
    tokens_in: int
    tokens_out: int
    price: int  # in the token's base units
    cost_nano: int = 0  # what the provider says the turn cost it
    upstream: tuple[tuple[str, str], ...] = ()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "message": self.message,
            "finish_reason": self.finish_reason,
            "usage": {"prompt_tokens": self.tokens_in, "completion_tokens": self.tokens_out},
            "price": str(self.price),
            "cost_nano": self.cost_nano,
        }
        if self.upstream:
            out["upstream"] = dict(self.upstream)
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ChatReply:
        message, usage = data["message"], data["usage"]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ProtocolError("bad_reply", "the turn is not an assistant message")
        price, cost = int(data["price"]), data.get("cost_nano")
        if price < 0:
            raise ProtocolError("bad_reply", "a price cannot be negative")
        return cls(
            message, str(data["finish_reason"]), max(0, int(usage["prompt_tokens"])), max(0, int(usage["completion_tokens"])),
            price, cost if isinstance(cost, int) and not isinstance(cost, bool) and cost >= 0 else 0, _upstream(data),
        )  # fmt: skip


class ProviderClient:
    """What a relayer uses to talk to one provider. It parses replies and checks nothing else: every
    signature a provider returns is verified by the relayer against the contract's rules."""

    def __init__(self, endpoint: str, http: Any, timeout: float = 120.0, token: str = "") -> None:
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.endpoint = endpoint.rstrip("/")
        self._http = http  # an httpx.Client, or anything with the same get/post
        self._timeout = timeout

    def _request(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            if method == "GET":
                response = self._http.get(self.endpoint + path, timeout=self._timeout, headers=self._headers)
            else:
                url = self.endpoint + path
                response = self._http.post(url, json=body, timeout=self._timeout, headers=self._headers)
            data = response.json()
        except ProtocolError:
            raise
        except Exception as error:  # noqa: BLE001 - an unreachable or garbled provider is one failure mode
            raise ProtocolError("unreachable", type(error).__name__) from None
        if not isinstance(data, dict):
            raise ProtocolError("bad_reply", "the reply is not a JSON object", response.status_code)
        if response.status_code >= 400 or "error" in data:
            raw_error = data.get("error")
            error_body: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
            raise ProtocolError(
                str(error_body.get("code", "error")), str(error_body.get("message", "")), response.status_code
            )
        return data

    def _parse(self, parser: Any, data: dict[str, Any]) -> Any:
        try:
            return parser(data)
        except ProtocolError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ProtocolError("bad_reply", type(error).__name__) from None

    def info(self) -> ProviderInfo:
        return self._parse(ProviderInfo.from_json, self._request("GET", "/v1/provider"))  # type: ignore[no-any-return]

    def quote(self, task_class: str) -> Quote:
        return self._parse(Quote.from_json, self._request("POST", "/v1/quote", {"task_class": task_class}))  # type: ignore[no-any-return]

    def prepare(self, caller: Address, prompt: str, task_class: str) -> bool:
        """Whether the provider has a usable answer for this caller's prompt. It runs its model to find out."""
        return self.prepare_report(caller, prompt, task_class).ready

    def prepare_report(self, caller: Address, prompt: str, task_class: str) -> PrepareReport:
        """`prepare` with what the provider says the call cost it. Only `ready` is required of a provider;
        the rest is self-reported and defaults to unknown."""
        body = {"caller": to_hex(caller), "prompt": prompt, "task_class": task_class}
        reply = self._request("POST", "/v1/prepare", body)
        if not isinstance(reply.get("ready"), bool):
            raise ProtocolError("bad_reply", "prepare must answer {ready: true|false}")
        cost = reply.get("cost_nano")
        return PrepareReport(
            ready=bool(reply["ready"]),
            paid_now=reply.get("paid_now") if isinstance(reply.get("paid_now"), bool) else None,
            cost_nano=cost if isinstance(cost, int) and not isinstance(cost, bool) and cost >= 0 else None,
            upstream=dict(_upstream(reply)),
        )

    def commit(
        self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str, blank_ok: bool = False
    ) -> CommitReply:
        body = _job_body(auth, caller_signature, prompt, task_class) | ({"blank_ok": True} if blank_ok else {})
        return self._parse(CommitReply.from_json, self._request("POST", "/v1/commit", body))  # type: ignore[no-any-return]

    def reveal(self, job_key: bytes, counterparty: CommitReply) -> RevealReply:
        body = {"job_key": to_hex(job_key), "counterparty": counterparty.to_json()}
        return self._parse(RevealReply.from_json, self._request("POST", "/v1/reveal", body))  # type: ignore[no-any-return]

    def trusted(
        self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str,
        commit_a: CommitReply, commit_b: CommitReply,
    ) -> TrustedReply:  # fmt: skip
        body = _job_body(auth, caller_signature, prompt, task_class)
        body["commits"] = {"a": commit_a.to_json(), "b": commit_b.to_json()}
        return self._parse(TrustedReply.from_json, self._request("POST", "/v1/trusted", body))  # type: ignore[no-any-return]

    def mid(
        self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str,
        commit_a: CommitReply, commit_b: CommitReply,
    ) -> TrustedReply:  # fmt: skip
        """The mid provider's answer: the same exchange as `trusted`, signed as a MidAnswer."""
        body = _job_body(auth, caller_signature, prompt, task_class)
        body["commits"] = {"a": commit_a.to_json(), "b": commit_b.to_json()}
        return self._parse(TrustedReply.from_json, self._request("POST", "/v1/mid", body))  # type: ignore[no-any-return]

    def chat(self, request: Mapping[str, Any], max_price: int, seconds: float | None = None) -> ChatReply:
        """One chat turn. The provider refuses before paying for a turn over `max_price` (`price_above_max`)
        or with too little of `seconds` left (`too_late`), or while another turn has its connection (`busy`):
        nothing was paid in any of the three. `paid_no_turn`: it paid and got nothing."""
        body: dict[str, Any] = {"request": dict(request), "max_price": str(max_price)}
        if seconds is not None:
            body["seconds"] = round(seconds, 1)
        return self._parse(ChatReply.from_json, self._request("POST", "/v1/chat", body))  # type: ignore[no-any-return]

    def settled(self, job_key: bytes) -> None:
        """Best effort: a provider that cannot be told still finds out from the settlement itself."""
        try:
            self._request("POST", "/v1/settled", {"job_key": to_hex(job_key)})
        except ProtocolError:
            pass


def _job_body(auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str) -> dict[str, Any]:
    return {
        "authorization": auth.to_json(),
        "caller_signature": to_hex(caller_signature),
        "prompt": prompt,
        "task_class": task_class,
    }
