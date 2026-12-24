"""Playwright persistent-session sender for LinkedIn connection requests.

Safety guarantees:
- Strictly scoped inside <main> so it never clicks Connect on sidebar profiles.
- Checks for already-connected / already-pending states before clicking Connect.
- Enforces LinkedIn's 300-character connection note limit.
- Supports review-before-send confirmation as well as full automation.
- Stops immediately on login, MFA, or checkpoint gates.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..config import AppConfig
from ..database import Database
from ..safety import check_daily_limit, random_delay_seconds
from ..templating import render_template
from .base import ConfirmCallback
from .playwright_sender import (
    AUTH_GATE_MARKERS,
    LINKEDIN_HOME,
    _AuthGateError,
    _import_sync_playwright,
    _launch_browser_context,
    _normalize_text,
)

MAX_CONNECTION_NOTE_LENGTH = 300

CONNECT_BUTTON_SELECTORS = [
    "main section.artdeco-card button[aria-label^='Invite '][aria-label*='connect']",
    "main section.artdeco-card button[aria-label*='Connect']",
    "main section.artdeco-card button:has-text('Connect')",
    "main section:first-of-type button:has-text('Connect')",
]

PENDING_BUTTON_SELECTORS = [
    "main section.artdeco-card button[aria-label^='Pending']",
    "main section.artdeco-card button:has-text('Pending')",
    "main section:first-of-type button:has-text('Pending')",
]

MORE_BUTTON_SELECTORS = [
    "main section.artdeco-card button[aria-label='More actions']",
    "main section.artdeco-card button:has-text('More')",
    "main section:first-of-type button[aria-label='More actions']",
]

DROPDOWN_CONNECT_SELECTORS = [
    "div.artdeco-dropdown__content--is-open [role='button']:has-text('Connect')",
    "div.artdeco-dropdown__content--is-open li:has-text('Connect')",
    "div[role='menu'] [role='menuitem']:has-text('Connect')",
    "div[role='menu'] button:has-text('Connect')",
]

DROPDOWN_REMOVE_CONN_SELECTORS = [
    "div.artdeco-dropdown__content--is-open :text('Remove connection')",
    "div[role='menu'] :text('Remove connection')",
]

DIALOG_SELECTOR = "div[role='dialog']"
ADD_NOTE_SELECTORS = [
    "button[aria-label='Add a note']",
    "button:has-text('Add a note')",
]
SEND_WITHOUT_NOTE_SELECTORS = [
    "button[aria-label='Send without a note']",
    "button:has-text('Send without a note')",
    "button[aria-label='Send now']",
    "button:has-text('Send now')",
    "button:has-text('Send')",
]
NOTE_TEXTAREA_SELECTORS = [
    "textarea[name='message']",
    "textarea#custom-message",
    "textarea",
]
SEND_INVITE_SELECTORS = [
    "button[aria-label='Send invitation']",
    "button[aria-label='Send now']",
    "button:has-text('Send invitation')",
    "button:has-text('Send')",
]


def _invite_label_matches_contact(aria_label: str, contact: dict[str, Any]) -> bool:
    """Verify an 'Invite X to connect' aria-label matches the target contact if we know their name."""
    label = (aria_label or "").strip()
    if not label:
        return True
    full_name = _normalize_text(str(contact.get("full_name") or ""))
    first_name = _normalize_text(str(contact.get("first_name") or ""))
    if not full_name and not first_name:
        return True
    norm_label = _normalize_text(label)
    if full_name and full_name in norm_label:
        return True
    if first_name and len(first_name) >= 2 and first_name in norm_label.split():
        return True
    return False


def format_connection_note(req: dict[str, Any], default_template: str = "") -> str:
    """Resolve and trim the optional personalized note for a connection request."""
    raw = str(req.get("note") or "").strip() or (default_template or "").strip()
    if not raw:
        return ""
    ctx = {
        "first_name": req.get("first_name", ""),
        "last_name": req.get("last_name", ""),
        "full_name": req.get("full_name", ""),
        "company": req.get("company", ""),
        "position": req.get("position", ""),
        "profile_url": req.get("profile_url", ""),
    }
    rendered = render_template(raw, ctx).text.strip()
    return rendered[:MAX_CONNECTION_NOTE_LENGTH]


@dataclass
class ConnectResult:
    status: str  # sent | already_connected | already_pending | skipped | failed | quit
    details: str = ""
    detected_name: str = ""
    fatal: bool = False


class PlaywrightConnector:
    """Sends LinkedIn connection requests using the persistent Playwright Chromium profile."""

    def __init__(
        self,
        profile_dir: Path | str,
        screenshots_dir: Path | str,
        headless: bool = False,
        confirm_before_send: bool = True,
        send_note: bool = False,
        confirm_callback: ConfirmCallback | None = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.headless = headless
        self.confirm_before_send = confirm_before_send
        self.send_note = send_note
        self.confirm_callback = confirm_callback

        self._pw = None
        self._context = None
        self._page = None

    def start(self) -> None:
        sync_playwright = _import_sync_playwright()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        self._pw = sync_playwright().start()
        try:
            self._context = _launch_browser_context(self._pw, self.profile_dir, headless=self.headless)
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._page.set_default_timeout(15000)

            self._page.goto(LINKEDIN_HOME, wait_until="domcontentloaded", timeout=45000)
            self._check_auth_gate()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        finally:
            self._context = None
            self._page = None
            if self._pw is not None:
                self._pw.stop()
                self._pw = None

    def _check_auth_gate(self) -> None:
        assert self._page is not None
        url = (self._page.url or "").lower()
        if any(marker in url for marker in AUTH_GATE_MARKERS):
            raise _AuthGateError(
                "LinkedIn requires login or manual verification. "
                "Run `python cli.py login` in a visible browser window, complete sign-in/verification yourself, and retry."
            )

    def _capture_debug_screenshot(self, label: str) -> str:
        if self._page is None:
            return ""
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_label = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in label)[:40]
        path = self.screenshots_dir / f"{ts}_{safe_label}.png"
        try:
            self._page.screenshot(path=str(path))
            return str(path)
        except Exception:
            return ""

    def _read_profile_name(self) -> str:
        assert self._page is not None
        for sel in ("main h1", "section.artdeco-card h1"):
            loc = self._page.locator(sel).first
            try:
                if loc.is_visible(timeout=500):
                    text = (loc.inner_text(timeout=500) or "").strip()
                    if text:
                        return text
            except Exception:
                continue
        return ""

    def _find_visible_in(self, root, selectors: list[str], timeout_ms: int = 3000):
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in selectors:
                loc = root.locator(sel).first
                try:
                    if loc.is_visible(timeout=200):
                        return loc
                except Exception:
                    continue
            time.sleep(0.2)
        return None

    def _is_in_aside(self, loc) -> bool:
        try:
            return bool(loc.evaluate("el => Boolean(el.closest('aside'))"))
        except Exception:
            return False

    def _find_connect_button(self, req: dict[str, Any], timeout_ms: int = 5000):
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in CONNECT_BUTTON_SELECTORS:
                group = self._page.locator(sel)
                try:
                    count = min(group.count(), 4)
                except Exception:
                    continue
                for idx in range(count):
                    loc = group.nth(idx)
                    try:
                        if not loc.is_visible(timeout=150) or self._is_in_aside(loc):
                            continue
                        aria_label = loc.get_attribute("aria-label") or ""
                        if aria_label and not _invite_label_matches_contact(aria_label, req):
                            continue
                        return loc
                    except Exception:
                        continue
            time.sleep(0.25)
        return None

    def send_request(self, req: dict[str, Any], note: str = "") -> ConnectResult:
        if self._page is None:
            raise RuntimeError("PlaywrightConnector.start() must be called before send_request().")

        url = req["profile_url"]
        detected_name = str(req.get("full_name") or "").strip()

        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            time.sleep(random.uniform(1.8, 3.0))
            self._check_auth_gate()

            page_name = self._read_profile_name()
            if page_name:
                detected_name = page_name
                if not req.get("full_name"):
                    req = {**req, "full_name": page_name, "first_name": page_name.split()[0]}

            # Check if invitation is already pending
            pending_btn = self._find_visible_in(self._page, PENDING_BUTTON_SELECTORS, timeout_ms=1200)
            if pending_btn is not None and not self._is_in_aside(pending_btn):
                return ConnectResult(
                    status="already_pending",
                    details="Connection request is already Pending on LinkedIn.",
                    detected_name=detected_name,
                )

            # Look for primary Connect button in <main>
            connect_btn = self._find_connect_button(req, timeout_ms=4000)
            via_more = False

            if connect_btn is None:
                # Try the "More" dropdown inside the main profile card
                more_btn = self._find_visible_in(self._page, MORE_BUTTON_SELECTORS, timeout_ms=2500)
                if more_btn is not None and not self._is_in_aside(more_btn):
                    more_btn.click()
                    time.sleep(0.5)
                    # Check if already a 1st-degree connection
                    if self._find_visible_in(self._page, DROPDOWN_REMOVE_CONN_SELECTORS, timeout_ms=600) is not None:
                        self._page.keyboard.press("Escape")
                        return ConnectResult(
                            status="already_connected",
                            details="Already a 1st-degree connection on LinkedIn.",
                            detected_name=detected_name,
                        )
                    connect_btn = self._find_visible_in(self._page, DROPDOWN_CONNECT_SELECTORS, timeout_ms=2000)
                    via_more = connect_btn is not None

            if connect_btn is None:
                return ConnectResult(
                    status="skipped",
                    details="No Connect button found (may already be connected or profile restricts invites).",
                    detected_name=detected_name,
                )

            if self.confirm_before_send and self.confirm_callback is not None:
                preview_note = note if (self.send_note and note) else "(No note — send standard connection request)"
                decision = self.confirm_callback(
                    {
                        **req,
                        "full_name": detected_name or req.get("full_name") or url,
                    },
                    preview_note,
                )
                if decision == "skip":
                    if via_more:
                        self._page.keyboard.press("Escape")
                    return ConnectResult(status="skipped", details="Skipped after review.", detected_name=detected_name)
                if decision == "quit":
                    if via_more:
                        self._page.keyboard.press("Escape")
                    return ConnectResult(status="quit", details="Stopped by user.", detected_name=detected_name)

            connect_btn.click()
            time.sleep(random.uniform(0.8, 1.5))

            # Handle the "Add a note to your invitation?" dialog if it appears
            dialog = self._page.locator(DIALOG_SELECTOR).first
            dialog_visible = False
            try:
                dialog_visible = dialog.is_visible(timeout=2500)
            except Exception:
                dialog_visible = False

            if not dialog_visible:
                # Some profiles send immediately or transition to Pending without a modal
                if self._find_visible_in(self._page, PENDING_BUTTON_SELECTORS, timeout_ms=2000) is not None:
                    return ConnectResult(
                        status="sent",
                        details=f"Connection request sent to {detected_name or url}.",
                        detected_name=detected_name,
                    )
                shot = self._capture_debug_screenshot(f"connect_no_dialog_{detected_name or 'profile'}")
                return ConnectResult(
                    status="failed",
                    details=f"Invite dialog did not open and Pending state not detected. Screenshot: {shot or 'unavailable'}",
                    detected_name=detected_name,
                )

            # Check if LinkedIn asks for email verification (rare anti-spam prompt)
            try:
                if dialog.locator("input#email, input[name='email']").count() > 0:
                    self._page.keyboard.press("Escape")
                    return ConnectResult(
                        status="skipped",
                        details="LinkedIn asked for this person's email address to connect.",
                        detected_name=detected_name,
                    )
            except Exception:
                pass

            used_note = ""
            if self.send_note and note:
                add_note_btn = self._find_visible_in(dialog, ADD_NOTE_SELECTORS, timeout_ms=2500)
                if add_note_btn is not None and not add_note_btn.is_disabled():
                    add_note_btn.click()
                    time.sleep(0.5)
                    textarea = self._find_visible_in(dialog, NOTE_TEXTAREA_SELECTORS, timeout_ms=2500)
                    if textarea is not None:
                        trimmed = note[:MAX_CONNECTION_NOTE_LENGTH]
                        textarea.fill(trimmed)
                        used_note = trimmed
                        time.sleep(0.4)
                        send_btn = self._find_visible_in(dialog, SEND_INVITE_SELECTORS, timeout_ms=2500)
                        if send_btn is None or send_btn.is_disabled():
                            self._page.keyboard.press("Escape")
                            return ConnectResult(
                                status="failed",
                                details="Send button remained disabled after entering connection note.",
                                detected_name=detected_name,
                            )
                        send_btn.click()
                        time.sleep(random.uniform(0.9, 1.8))
                        return ConnectResult(
                            status="sent",
                            details=f"Connection request sent with note to {detected_name or url}.",
                            detected_name=detected_name,
                        )

            # Send without note (either send_note=False, or free-tier note option unavailable)
            send_no_note = self._find_visible_in(dialog, SEND_WITHOUT_NOTE_SELECTORS, timeout_ms=3000)
            if send_no_note is None or send_no_note.is_disabled():
                shot = self._capture_debug_screenshot(f"connect_no_send_{detected_name or 'profile'}")
                self._page.keyboard.press("Escape")
                return ConnectResult(
                    status="failed",
                    details=f"Could not find enabled 'Send without a note' button. Screenshot: {shot or 'unavailable'}",
                    detected_name=detected_name,
                )

            send_no_note.click()
            time.sleep(random.uniform(0.9, 1.8))
            detail = f"Connection request sent to {detected_name or url}"
            if self.send_note and note and not used_note:
                detail += " (sent without note because Add a note was unavailable)"
            return ConnectResult(status="sent", details=detail + ".", detected_name=detected_name)

        except _AuthGateError as exc:
            return ConnectResult(status="failed", details=str(exc), detected_name=detected_name, fatal=True)
        except Exception as exc:
            shot = self._capture_debug_screenshot(f"connect_error_{detected_name or 'profile'}")
            return ConnectResult(
                status="failed",
                details=f"{type(exc).__name__}: {exc}. Screenshot: {shot or 'unavailable'}",
                detected_name=detected_name,
            )


@dataclass
class ConnectRunSummary:
    processed: int = 0
    sent: int = 0
    already_connected: int = 0
    already_pending: int = 0
    skipped: int = 0
    failed: int = 0
    stopped_reason: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "processed": self.processed,
            "sent": self.sent,
            "already_connected": self.already_connected,
            "already_pending": self.already_pending,
            "skipped": self.skipped,
            "failed": self.failed,
            "stopped_reason": self.stopped_reason,
        }


class ConnectionRequestRunner:
    """Runs batches of LinkedIn connection requests with daily limits and random delays."""

    def __init__(
        self,
        db: Database,
        config: AppConfig,
        connector: PlaywrightConnector | None = None,
        confirm_callback: ConfirmCallback | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        stop_event: threading.Event | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.db = db
        self.config = config
        self.connector = connector or PlaywrightConnector(
            profile_dir=config.resolve_path(config.profile_dir),
            screenshots_dir=config.resolve_path(config.screenshots_dir),
            headless=config.headless,
            confirm_before_send=config.confirm_before_send,
            send_note=config.connection_send_note,
            confirm_callback=confirm_callback,
        )
        self.event_callback = event_callback
        self.stop_event = stop_event or threading.Event()
        self.sleep_fn = sleep_fn

    def _emit(self, payload: dict[str, Any]) -> None:
        if self.event_callback is not None:
            self.event_callback(payload)

    def _interruptible_sleep(self, seconds: float) -> bool:
        remaining = seconds
        while remaining > 0:
            if self.stop_event.is_set():
                return True
            step = min(0.5, remaining)
            self.sleep_fn(step)
            remaining -= step
        return self.stop_event.is_set()

    def run(self, req_ids: list[int] | None = None, limit: int | None = None) -> ConnectRunSummary:
        summary = ConnectRunSummary()

        if req_ids:
            targets = [r for rid in req_ids if (r := self.db.get_connection_request(rid)) is not None]
        else:
            targets = self.db.list_connection_requests(status="pending", limit=2000)

        if limit is not None and limit > 0:
            targets = targets[:limit]

        if not targets:
            summary.stopped_reason = "No pending connection requests to process."
            self._emit({"type": "done", "summary": summary.to_dict()})
            return summary

        self._emit({"type": "start", "mode": "connect", "total": len(targets)})
        try:
            self.connector.start()
        except Exception as exc:
            summary.stopped_reason = str(exc)
            self.db.log_event(mode="connect", status="failed", details=f"Startup failed: {exc}")
            self._emit({"type": "error", "message": str(exc)})
            self._emit({"type": "done", "summary": summary.to_dict()})
            return summary

        try:
            for idx, req in enumerate(targets):
                if self.stop_event.is_set():
                    summary.stopped_reason = "Stopped by user."
                    break

                sent_today = self.db.count_connections_sent_today()
                can_send, _ = check_daily_limit(sent_today, self.config.connection_daily_limit)
                if not can_send:
                    summary.stopped_reason = (
                        f"Daily connection request limit reached ({self.config.connection_daily_limit}/day)."
                    )
                    self.db.log_event(mode="connect", status="limit", details=summary.stopped_reason)
                    self._emit({"type": "limit", "message": summary.stopped_reason})
                    break

                note = (
                    format_connection_note(req, self.config.connection_note_template)
                    if self.config.connection_send_note
                    else ""
                )
                result = self.connector.send_request(req, note=note)
                summary.processed += 1

                if result.status == "quit":
                    summary.stopped_reason = result.details or "Stopped by user."
                    break

                if result.status == "sent":
                    summary.sent += 1
                elif result.status == "already_connected":
                    summary.already_connected += 1
                elif result.status == "already_pending":
                    summary.already_pending += 1
                elif result.status == "skipped":
                    summary.skipped += 1
                else:
                    summary.failed += 1

                self.db.record_connection_outcome(
                    req["id"],
                    status=result.status,
                    note=note,
                    details=result.details,
                    detected_name=result.detected_name,
                )

                event = {
                    "type": "contact_result",
                    "contact_id": req["id"],
                    "name": result.detected_name or req["full_name"] or req["profile_url"],
                    "status": result.status,
                    "details": result.details,
                }
                summary.events.append(event)
                self._emit(event)

                if result.fatal:
                    summary.stopped_reason = result.details
                    break

                has_more = idx < len(targets) - 1
                if has_more and result.status == "sent":
                    delay = random_delay_seconds(self.config.min_delay_seconds, self.config.max_delay_seconds)
                    if delay > 0:
                        self._emit({"type": "delay", "seconds": delay})
                        if self._interruptible_sleep(delay):
                            summary.stopped_reason = "Stopped by user during delay."
                            break
        finally:
            self.connector.close()

        self._emit({"type": "done", "summary": summary.to_dict()})
        return summary
