"""Shared sender protocol and result types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol

# Confirm callback returns one of: "send", "draft", "skip", "quit"
ConfirmCallback = Callable[[dict[str, Any], str], str]


@dataclass
class SendResult:
    status: str  # "sent", "drafted", "skipped", "failed", "preview", "quit"
    details: str = ""
    fatal: bool = False


class BaseSender(Protocol):
    mode: str

    def start(self) -> None: ...

    def send(self, contact: dict[str, Any], message: str) -> SendResult: ...

    def close(self) -> None: ...
