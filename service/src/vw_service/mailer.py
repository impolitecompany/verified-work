"""Outgoing email: verification links and credit notices.

`Mailer` is the one interface. `LogMailer` (development only: the configuration refuses it without
VW_DEV_MODE=1) writes the message kind and the link to the log at INFO, never the address. Everywhere else a
link or token is never logged, only the message kind. `NullMailer` sends nothing: with no mailer configured,
signup and sign-in are off and credit notices are only logged. `HttpMailer` posts the message as JSON to a
transactional email API whose URL and key come from configuration; which provider sits behind that URL is
the operator's choice. Nothing here retries: a signup whose mail could not be sent is refused and can be
sent again; a credit notice that could not be sent is logged.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from .config import ConfigError, SignupSettings
from .logs import log

logger = logging.getLogger("vw_service")


class MailError(Exception):
    """The message could not be handed to the email service."""


@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    text: str
    kind: str  # verify | low_balance | credit_exhausted
    link: str | None = None


class Mailer(Protocol):
    def send(self, message: Message) -> None: ...


class NullMailer:
    """No mailer configured: nothing is sent, the kind is logged."""

    def send(self, message: Message) -> None:
        log(logger, "mail_not_sent", kind=message.kind)


class LogMailer:
    """Development only (a link is a bearer token): the link goes to the log, the address does not."""

    def __init__(self) -> None:
        self.sent: list[Message] = []  # kept for tests and local inspection, in memory only

    def send(self, message: Message) -> None:
        self.sent.append(message)
        log(logger, "mail", kind=message.kind, link=message.link)


Transport = Callable[[str, bytes, Mapping[str, str]], int]


def _urllib_transport(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:  # the scheme is checked in HttpMailer
        return int(response.status)


class HttpMailer:
    """POSTs `{"from", "to", "subject", "text"}` with `Authorization: Bearer <key>` to the configured URL.
    `transport` is an injection point for tests; by default it is a plain urllib POST."""

    def __init__(self, url: str, api_key: str, sender: str, transport: Transport | None = None) -> None:
        parts = urlsplit(url)
        loopback = parts.hostname in ("127.0.0.1", "localhost")
        if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
            raise ConfigError("VW_MAIL_API_URL must be an https URL")
        if not api_key:
            raise ConfigError("the email API key is not set")
        self._url, self._key, self._from = url, api_key, sender
        self._transport = transport or _urllib_transport

    def __repr__(self) -> str:
        return "HttpMailer(<url>, <key>)"

    def send(self, message: Message) -> None:
        body = json.dumps({"from": self._from, "to": message.to, "subject": message.subject, "text": message.text})
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        try:
            status = self._transport(self._url, body.encode(), headers)
        except Exception as error:  # noqa: BLE001 - any transport failure is a failed send
            log(logger, "mail_failed", kind=message.kind, error_type=type(error).__name__)
            raise MailError(type(error).__name__) from None
        if not 200 <= status < 300:
            log(logger, "mail_failed", kind=message.kind, status=status)
            raise MailError(f"the email service answered {status}")
        log(logger, "mail", kind=message.kind)


def mailer_from(settings: SignupSettings, env: Mapping[str, str] | None = None) -> Mailer:
    env = os.environ if env is None else env
    if settings.mailer == "http":
        return HttpMailer(settings.mail_api_url, env.get(settings.mail_api_key_env, ""), settings.mail_from)
    if settings.mailer == "log":
        if not settings.dev_mode:
            raise ConfigError("the log mailer writes links to the log and is refused outside development (VW_DEV_MODE=1)")
        return LogMailer()
    return NullMailer()
