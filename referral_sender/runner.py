"""Batch outreach runner with safety caps, randomized delays, pause/stop, and logging."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig
from .database import Database
from .safety import check_daily_limit, random_delay_seconds, validate_message_length
from .senders import BaseSender, ConfirmCallback, build_sender
from .templating import has_unresolved_placeholders, resolve_message_for_contact

EventCallback = Callable[[dict[str, Any]], None]


def build_resume_placeholder_context(db: Database, config: AppConfig) -> dict[str, str]:
    """Always expose {resume_name} / {resume_link} when a default resume exists in the library."""
    resume = db.resolve_default_resume(config.default_resume_id)
    if resume is None:
        return {}
    ctx: dict[str, str] = {}
    name = str(resume.get("name") or "").strip()
    if name:
        ctx["resume_name"] = name
    link = str(resume.get("external_url") or "").strip()
    if link:
        ctx["resume_link"] = link
    return ctx


def resolve_outreach_resume(
    db: Database,
    config: AppConfig,
) -> tuple[dict[str, Any] | None, Path | None, str]:
    """Return (resume_row, file_path, link_url) when default resume sending is enabled."""
    if not config.send_resume_with_message:
        return None, None, ""
    resume = db.resolve_default_resume(config.default_resume_id)
    if resume is None:
        return None, None, ""
    file_path = db.resolve_resume_file_path(resume)
    link_url = str(resume.get("external_url") or "").strip()
    return resume, file_path, link_url


def append_resume_link_if_needed(message: str, link_url: str, resume_attach_mode: str) -> str:
    """Append external resume URL to message when mode is 'link' or 'both'."""
    if resume_attach_mode not in ("link", "both") or not link_url:
        return message
    if link_url in message:
        return message
    return f"{message.rstrip()}\n\nResume: {link_url}"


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

        resume_row, resume_file_path, resume_link = resolve_outreach_resume(self.db, self.config)
        attach_mode = self.config.resume_attach_mode
        attach_file_for_run: Path | None = None
        extra_context: dict[str, str] = build_resume_placeholder_context(self.db, self.config)

        if resume_row is not None:
            extra_context["resume_name"] = str(resume_row.get("name") or "")
            if resume_link:
                extra_context["resume_link"] = resume_link

            wants_file = attach_mode in ("attach", "both")
            if self.config.mode == "playwright" and wants_file:
                if resume_file_path is not None:
                    attach_file_for_run = resume_file_path
                elif attach_mode == "attach" or not resume_link:
                    err = (
                        f"Default resume '{resume_row['name']}' has no uploaded file on disk. "
                        "Upload a PDF/DOCX in Resumes & Recruiters or switch Resume Mode to 'link'."
                    )
                    summary.stopped_reason = err
                    self.db.log_event(mode=self.config.mode, status="failed", details=err)
                    self._emit({"type": "error", "message": err})
                    self._emit({"type": "done", "summary": summary.to_dict()})
                    return summary

            if hasattr(self.sender, "attachment_path"):
                self.sender.attachment_path = attach_file_for_run
            if hasattr(self.sender, "attachment_name"):
                self.sender.attachment_name = (
                    str(resume_row.get("file_name") or "").strip() if attach_file_for_run is not None else None
                )
        elif self.config.send_resume_with_message and self.config.mode == "playwright" and attach_mode in ("attach", "both"):
            err = (
                "Sending resume is enabled, but no default resume is configured. "
                "Add a resume in Resumes & Recruiters and choose it in Settings & Safety."
            )
            summary.stopped_reason = err
            self.db.log_event(mode=self.config.mode, status="failed", details=err)
            self._emit({"type": "error", "message": err})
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
                    extra_context=extra_context,
                )
                if resume_row is not None and resume_link:
                    rendered.text = append_resume_link_if_needed(rendered.text, resume_link, attach_mode)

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
                        if resume_row is not None and (
                            attach_file_for_run is not None
                            or (attach_mode in ("link", "both") and resume_link)
                        ):
                            self.db.mark_resume_outcome(int(resume_row["id"]), "sent")
                    elif result.status == "drafted":
                        summary.drafted += 1
                    elif result.status == "skipped":
                        summary.skipped += 1
                    else:
                        summary.failed += 1

                    log_details = result.details
                    if resume_row is not None and result.status in ("sent", "drafted") and resume_row["name"] not in log_details:
                        log_details = f"{log_details} (Resume: {resume_row['name']})".strip()

                    self.db.record_send_outcome(
                        contact["id"],
                        status=result.status if result.status in ("sent", "drafted", "skipped", "failed") else "failed",
                        mode=self.config.mode,
                        rendered_message=rendered.text,
                        message_source=rendered.source,
                        details=log_details,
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
