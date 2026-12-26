"""Sender backend factory."""

from __future__ import annotations

from pathlib import Path

from ..config import AppConfig
from .assisted import AssistedSender
from .base import BaseSender, ConfirmCallback, SendResult
from .dry_run import DryRunSender
from .playwright_sender import PlaywrightSender


def build_sender(
    config: AppConfig,
    confirm_callback: ConfirmCallback | None = None,
    attachment_path: Path | str | None = None,
) -> BaseSender:
    if config.mode == "dry_run":
        return DryRunSender()
    if config.mode == "assisted":
        return AssistedSender(confirm_callback=confirm_callback)
    if config.mode == "playwright":
        return PlaywrightSender(
            profile_dir=config.resolve_path(config.profile_dir),
            screenshots_dir=config.resolve_path(config.screenshots_dir),
            headless=config.headless,
            confirm_before_send=config.confirm_before_send,
            draft_only=config.draft_only,
            confirm_callback=confirm_callback,
            attachment_path=attachment_path,
        )
    raise ValueError(f"Unsupported sending mode: {config.mode}")


__all__ = [
    "AssistedSender",
    "BaseSender",
    "ConfirmCallback",
    "DryRunSender",
    "PlaywrightSender",
    "SendResult",
    "build_sender",
]
