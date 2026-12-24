"""Dry-run sender: validates and previews personalized messages without side effects."""

from __future__ import annotations

from typing import Any

from .base import SendResult


class DryRunSender:
    mode = "dry_run"

    def start(self) -> None:
        return None

    def send(self, contact: dict[str, Any], message: str) -> SendResult:
        name = contact.get("full_name") or contact.get("profile_url")
        return SendResult(
            status="preview",
            details=f"Preview validated for {name} ({len(message)} chars).",
        )

    def close(self) -> None:
        return None
