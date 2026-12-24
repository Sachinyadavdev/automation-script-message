"""Batch outreach runner with safety caps, randomized delays, pause/stop, and logging."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import AppConfig
from .database import Database
from .safety import check_daily_limit, random_delay_seconds, validate_message_length
from .senders import BaseSender, ConfirmCallback, build_sender
from .templating import has_unresolved_placeholders, resolve_message_for_contact

EventCallback = Callable[[dict[str, Any]], None]


@dataclass
class RunSummary:
    mode: str
    processed: int = 0
    sent: int = 0
    drafted: int = 0
    previewed: int = 0
    skipped: int = 0
    failed: int = 0
    stopped_reason: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "processed": self.processed,
            "sent": self.sent,
            "drafted": self.drafted,
            "previewed": self.previewed,
            "skipped": self.skipped,
            "failed": self.failed,
            "stopped_reason": self.stopped_reason,
        }


class OutreachRunner:
    """Executes personalized referral outreach batches safely."""

    def __init__(
        self,
        db: Database,
        config: AppConfig,
        sender: BaseSender | None = None,
        confirm_callback: ConfirmCallback | None = None,
        event_callback: EventCallback | None = None,
        stop_event: threading.Event | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.db = db
        self.config = config
        self.sender = sender or build_sender(config, confirm_callback=confirm_callback)
        self.event_callback = event_callback
        self.stop_event = stop_event or threading.Event()
        self.sleep_fn = sleep_fn

    def _emit(self, payload: dict[str, Any]) -> None:
        if self.event_callback is not None:
            self.event_callback(payload)

    def _interruptible_sleep(self, seconds: float) -> bool:
        """Sleep in short chunks so stop requests take effect promptly. Returns True if stopped."""
        remaining = seconds
        while remaining > 0:
            if self.stop_event.is_set():
                return True
            step = min(0.5, remaining)
            self.sleep_fn(step)
            remaining -= step
        return self.stop_event.is_set()

    def run(
        self,
        contact_ids: list[int] | None = None,
        limit: int | None = None,
        template_override: str | None = None,
    ) -> RunSummary:
        summary = RunSummary(mode=self.config.mode)

        template_text = template_override
        if template_text is None:
            active_tpl = self.db.get_active_template()
            template_text = active_tpl["body"] if active_tpl else ""

        if contact_ids:
            contacts = [c for cid in contact_ids if (c := self.db.get_contact(cid)) is not None]
        else:
            contacts = self.db.list_contacts(status="pending", limit=5000)

        if limit is not None and limit > 0:
            contacts = contacts[:limit]

        if not contacts:
            summary.stopped_reason = "No pending contacts to process."
            self._emit({"type": "done", "summary": summary.to_dict()})
            return summary

        self._emit({"type": "start", "mode": self.config.mode, "total": len(contacts)})
        try:
            self.sender.start()
        except Exception as exc:
            summary.stopped_reason = str(exc)
            self.db.log_event(mode=self.config.mode, status="failed", details=f"Startup failed: {exc}")
            self._emit({"type": "error", "message": str(exc)})
            self._emit({"type": "done", "summary": summary.to_dict()})
            return summary

        try:
            for idx, contact in enumerate(contacts):
                if self.stop_event.is_set():
                    summary.stopped_reason = "Stopped by user."
                    break

                # Enforce daily cap before real sends (dry_run previews ignore quota)
                if self.config.mode != "dry_run" and not self.config.draft_only:
                    sent_today = self.db.count_sent_today()
                    can_send, _ = check_daily_limit(sent_today, self.config.daily_limit)
                    if not can_send:
                        summary.stopped_reason = f"Daily limit reached ({self.config.daily_limit}/day)."
                        self.db.log_event(
                            mode=self.config.mode,
                            status="limit",
                            details=summary.stopped_reason,
                        )
                        self._emit({"type": "limit", "message": summary.stopped_reason})
                        break

                if contact["status"] == "sent" and self.config.mode != "dry_run":
                    summary.skipped += 1
                    continue

                rendered = resolve_message_for_contact(
                    contact,
                    template_text,
                    prefer_custom_message=self.config.prefer_custom_message,
                )

                # Block sending if placeholders are unresolved or message is invalid
                unresolved = has_unresolved_placeholders(rendered.text)
                valid_len, len_error = validate_message_length(rendered.text)
                if rendered.missing_keys or unresolved or not valid_len:
                    reason_parts: list[str] = []
                    if rendered.missing_keys:
                        reason_parts.append(f"Missing fields: {', '.join(rendered.missing_keys)}")
                    if unresolved:
                        reason_parts.append(f"Unresolved placeholders: {', '.join(unresolved)}")
                    if len_error:
                        reason_parts.append(len_error)
                    reason = "; ".join(reason_parts)

                    summary.failed += 1
                    summary.processed += 1
                    if self.config.mode != "dry_run":
                        self.db.record_send_outcome(
                            contact["id"],
                            status="failed",
                            mode=self.config.mode,
                            rendered_message=rendered.text,
                            message_source=rendered.source,
                            details=reason,
                        )
                    else:
                        self.db.update_contact(
                            contact["id"],
                            {
                                "rendered_message": rendered.text,
                                "message_source": rendered.source,
                                "last_error": reason,
                            },
                        )
                    event = {
                        "type": "contact_result",
                        "contact_id": contact["id"],
                        "name": contact["full_name"],
                        "status": "failed",
                        "source": rendered.source,
                        "details": reason,
                        "message": rendered.text,
                    }
                    summary.events.append(event)
                    self._emit(event)
                    continue

                result = self.sender.send(contact, rendered.text)
                summary.processed += 1

                if result.status == "quit":
                    summary.stopped_reason = result.details or "Stopped by user."
                    break

                if result.status == "preview":
                    summary.previewed += 1
                    self.db.update_contact(
                        contact["id"],
                        {
                            "rendered_message": rendered.text,
                            "message_source": rendered.source,
                            "last_error": "",
                        },
                    )
                else:
                    if result.status == "sent":
                        summary.sent += 1
                    elif result.status == "drafted":
                        summary.drafted += 1
                    elif result.status == "skipped":
                        summary.skipped += 1
                    else:
                        summary.failed += 1

                    self.db.record_send_outcome(
                        contact["id"],
                        status=result.status if result.status in ("sent", "drafted", "skipped", "failed") else "failed",
                        mode=self.config.mode,
                        rendered_message=rendered.text,
                        message_source=rendered.source,
                        details=result.details,
                    )

                event = {
                    "type": "contact_result",
                    "contact_id": contact["id"],
                    "name": contact["full_name"],
                    "status": result.status,
                    "source": rendered.source,
                    "details": result.details,
                    "message": rendered.text,
                }
                summary.events.append(event)
                self._emit(event)

                if result.fatal:
                    summary.stopped_reason = result.details
                    break

                # Randomized human-like pause between real outreach attempts
                has_more = idx < len(contacts) - 1
                if has_more and self.config.mode == "playwright" and result.status in ("sent", "drafted"):
                    delay = random_delay_seconds(self.config.min_delay_seconds, self.config.max_delay_seconds)
                    if delay > 0:
                        self._emit({"type": "delay", "seconds": delay})
                        if self._interruptible_sleep(delay):
                            summary.stopped_reason = "Stopped by user during delay."
                            break
        finally:
            self.sender.close()

        self._emit({"type": "done", "summary": summary.to_dict()})
        return summary
