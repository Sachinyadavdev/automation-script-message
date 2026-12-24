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
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..config import AppConfig
from ..database import Database
from ..safety import check_daily_limit, normalize_linkedin_url, random_delay_seconds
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
DEFAULT_DISCOVERY_URL = "https://www.linkedin.com/mynetwork/grow/"

NOISE_NAME_RE = re.compile(
    r"^(connect|follow|following|message|pending|invite|view|mutual|connections?|degree|promoted|show more|linkedin|\d+.*)$",
    re.IGNORECASE,
)


def validate_discovery_url(raw_url: str) -> str:
    """Allow only HTTPS LinkedIn pages for profile discovery."""
    url = (raw_url or "").strip() or DEFAULT_DISCOVERY_URL
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if parsed.scheme not in ("http", "https") or (host != "linkedin.com" and not host.endswith(".linkedin.com")):
        raise ValueError(f"Discovery URL must be a LinkedIn URL (https://www.linkedin.com/...), got '{raw_url}'.")
    return url


def _clean_scraped_name(raw_text: str) -> str:
    """Extract a clean person name from a LinkedIn link/card text snippet."""
    for line in (raw_text or "").splitlines():
        candidate = line.strip()
        if not candidate or len(candidate) < 2 or len(candidate) > 80:
            continue
        # Strip trailing LinkedIn connection badge suffixes like "View Priya Sharma's profile"
        candidate = re.sub(r"^View\s+(.+?)['’]s\s+profile.*$", r"\1", candidate, flags=re.IGNORECASE).strip()
        # Strip bullet degree markers (e.g. "Priya Sharma • 2nd")
        candidate = re.split(r"[•·|]", candidate, maxsplit=1)[0].strip()
        if not candidate or NOISE_NAME_RE.match(candidate):
            continue
        if "connection" in candidate.lower() or "follower" in candidate.lower():
            continue
        if re.search(r"[A-Za-z]", candidate):
            return candidate
    return ""

CONNECT_BUTTON_SELECTORS = [
    # LinkedIn 2026 SDUI + Classic profile top-card Connect buttons/links (button, a, or [role='button'])
    "main a[href*='/preload/custom-invite']",
    "main button[aria-label^='Invite '][aria-label*='connect' i]",
    "main a[aria-label^='Invite '][aria-label*='connect' i]",
    "main [role='button'][aria-label^='Invite '][aria-label*='connect' i]",
    "main section.artdeco-card button[aria-label*='Connect' i]",
    "main section.artdeco-card a[aria-label*='Connect' i]",
    "main section.artdeco-card button:has-text('Connect')",
    "main section.artdeco-card a:has-text('Connect')",
    "main section:first-of-type button:has-text('Connect')",
    "main section:first-of-type a:has-text('Connect')",
    "main button[aria-label*='Connect' i]",
    "main a[aria-label*='Connect' i]",
]

PENDING_BUTTON_SELECTORS = [
    "main button[aria-label^='Pending' i]",
    "main a[aria-label^='Pending' i]",
    "main section.artdeco-card button:has-text('Pending')",
    "main section.artdeco-card a:has-text('Pending')",
    "main section:first-of-type button:has-text('Pending')",
    "main section:first-of-type a:has-text('Pending')",
]

MORE_BUTTON_SELECTORS = [
    "main section.artdeco-card button[aria-label='More actions']",
    "main section.artdeco-card button[aria-label='More']",
    "main section.artdeco-card button:has-text('More')",
    "main section:first-of-type button[aria-label='More actions']",
    "main section:first-of-type button[aria-label='More']",
    "main section:first-of-type button:has-text('More')",
    "main button[aria-label='More actions']",
    "main button[aria-label='More']",
    "main button:has-text('More')",
]

DROPDOWN_CONNECT_SELECTORS = [
    "a[href*='/preload/custom-invite']",
    "div.artdeco-dropdown__content--is-open [role='button']:has-text('Connect')",
    "div.artdeco-dropdown__content--is-open a:has-text('Connect')",
    "div.artdeco-dropdown__content--is-open li:has-text('Connect')",
    "div.artdeco-dropdown__content [role='button']:has-text('Connect')",
    "div[role='menu'] [role='menuitem']:has-text('Connect')",
    "div[role='menu'] a:has-text('Connect')",
    "div[role='menu'] button:has-text('Connect')",
    "div[role='menu'] [role='button']:has-text('Connect')",
    "div[data-radix-popper-content-wrapper] :text-is('Connect')",
    "div[popover='manual'] :text-is('Connect')",
]

DROPDOWN_REMOVE_CONN_SELECTORS = [
    "div.artdeco-dropdown__content--is-open :text('Remove connection')",
    "div[role='menu'] :text('Remove connection')",
    "div[popover='manual'] :text('Remove connection')",
]

INVITE_DIALOG_SELECTORS = [
    "div[role='dialog']:has-text('Add a note')",
    "div[role='dialog']:has-text('Send without a note')",
    "div[role='dialog']:has-text('invitation')",
    "dialog:has-text('Send without a note')",
    "dialog:has-text('Add a note')",
    "div.artdeco-modal:has-text('Send without a note')",
    "div.artdeco-modal:has-text('Add a note')",
    "div[data-test-modal]:has-text('Send without a note')",
    "div.send-invite",
]

ADD_NOTE_SELECTORS = [
    "button[aria-label='Add a note']",
    "button:has-text('Add a note')",
    "[role='button']:has-text('Add a note')",
    "a:has-text('Add a note')",
]
SEND_WITHOUT_NOTE_SELECTORS = [
    "button[aria-label='Send without a note']",
    "button:has-text('Send without a note')",
    "[role='button']:has-text('Send without a note')",
    "a:has-text('Send without a note')",
    "button[aria-label='Send now']",
    "button:has-text('Send now')",
    "button[aria-label='Send invitation']",
    "button:has-text('Send invitation')",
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
    "button:has-text('Send now')",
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
                    if loc.is_visible(timeout=80):
                        return loc
                except Exception:
                    continue
            time.sleep(0.1)
        return None

    def _is_in_aside(self, loc) -> bool:
        try:
            return bool(
                loc.evaluate(
                    """el => {
                        if (el.closest('aside')) return true;
                        let sec = el.closest('section');
                        if (sec) {
                            const h = sec.querySelector('h2, h3');
                            const ht = h ? (h.innerText || '').toLowerCase() : '';
                            if (ht.includes('more profiles') || ht.includes('people also viewed') || ht.includes('people you may know')) {
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
        except Exception:
            return False

    def _find_invite_dialog(self, timeout_ms: int = 6000):
        """Find the actual visible LinkedIn invitation modal (never grabs a hidden dialog)."""
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in INVITE_DIALOG_SELECTORS:
                group = self._page.locator(sel)
                try:
                    count = min(group.count(), 5)
                except Exception:
                    continue
                for idx in range(count - 1, -1, -1):
                    loc = group.nth(idx)
                    try:
                        if loc.is_visible(timeout=200):
                            return loc
                    except Exception:
                        continue
            # Fallback: if the buttons are visible directly (e.g. shadow/portal modal without role='dialog')
            direct_btn = self._find_visible_in(
                self._page,
                SEND_WITHOUT_NOTE_SELECTORS + ADD_NOTE_SELECTORS,
                timeout_ms=250,
            )
            if direct_btn is not None:
                return self._page
            time.sleep(0.25)
        return None

    def _is_exact_action_text(self, loc, word: str) -> bool:
        try:
            txt = (loc.inner_text(timeout=200) or "").strip().lower()
            return txt == word or txt.startswith(word + "\n")
        except Exception:
            return False

    def _find_connect_button(self, req: dict[str, Any], timeout_ms: int = 5000):
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in CONNECT_BUTTON_SELECTORS:
                group = self._page.locator(sel)
                try:
                    count = min(group.count(), 8)
                except Exception:
                    continue
                for idx in range(count):
                    loc = group.nth(idx)
                    try:
                        if not loc.is_visible(timeout=150) or self._is_in_aside(loc):
                            continue
                        aria_label = loc.get_attribute("aria-label") or ""
                        href = loc.get_attribute("href") or ""
                        if aria_label and not _invite_label_matches_contact(aria_label, req):
                            continue
                        # Avoid clicking unrelated buttons that merely contain the word "Connect"
                        if not aria_label and "/preload/custom-invite" not in href:
                            if not self._is_exact_action_text(loc, "connect"):
                                continue
                        return loc
                    except Exception:
                        continue
            time.sleep(0.25)
        return None

    def _find_more_button(self, timeout_ms: int = 2500):
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in MORE_BUTTON_SELECTORS:
                group = self._page.locator(sel)
                try:
                    count = min(group.count(), 6)
                except Exception:
                    continue
                for idx in range(count):
                    loc = group.nth(idx)
                    try:
                        if not loc.is_visible(timeout=150) or self._is_in_aside(loc):
                            continue
                        aria = (loc.get_attribute("aria-label") or "").strip().lower()
                        if aria in ("more", "more actions") or self._is_exact_action_text(loc, "more"):
                            return loc
                    except Exception:
                        continue
            time.sleep(0.2)
        return None

    def send_request(self, req: dict[str, Any], note: str = "") -> ConnectResult:
        if self._page is None:
            raise RuntimeError("PlaywrightConnector.start() must be called before send_request().")

        url = req["profile_url"]
        detected_name = str(req.get("full_name") or "").strip()

        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            # Wait only until the profile heading renders instead of a long fixed sleep
            try:
                self._page.locator("main h1").first.wait_for(state="visible", timeout=7000)
            except Exception:
                pass
            time.sleep(random.uniform(0.35, 0.7))
            self._check_auth_gate()

            page_name = self._read_profile_name()
            if page_name:
                detected_name = page_name
                if not req.get("full_name"):
                    req = {**req, "full_name": page_name, "first_name": page_name.split()[0]}

            # Fast check if invitation is already pending
            pending_btn = self._find_visible_in(self._page, PENDING_BUTTON_SELECTORS, timeout_ms=400)
            if pending_btn is not None and not self._is_in_aside(pending_btn):
                return ConnectResult(
                    status="already_pending",
                    details="Connection request is already Pending on LinkedIn.",
                    detected_name=detected_name,
                )

            # Look for primary Connect button in <main>
            connect_btn = self._find_connect_button(req, timeout_ms=1800)
            via_more = False

            if connect_btn is None:
                # Try the "More" dropdown inside the main profile card
                more_btn = self._find_more_button(timeout_ms=1400)
                if more_btn is not None:
                    more_btn.click()
                    time.sleep(0.25)
                    connect_btn = self._find_visible_in(self._page, DROPDOWN_CONNECT_SELECTORS, timeout_ms=1400)
                    if connect_btn is not None:
                        via_more = True
                    elif self._find_visible_in(self._page, DROPDOWN_REMOVE_CONN_SELECTORS, timeout_ms=300) is not None:
                        self._page.keyboard.press("Escape")
                        return ConnectResult(
                            status="already_connected",
                            details="Already a 1st-degree connection on LinkedIn.",
                            detected_name=detected_name,
                        )

            if connect_btn is None:
                shot = self._capture_debug_screenshot(f"connect_missing_{detected_name or 'profile'}")
                return ConnectResult(
                    status="skipped",
                    details=(
                        "No Connect button found (may already be connected or profile restricts invites). "
                        f"Screenshot: {shot or 'unavailable'}"
                    ),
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

            # Fast path when sending without a note: click "Send without a note" as soon as it appears
            if not (self.send_note and note):
                send_no_note = self._find_visible_in(self._page, SEND_WITHOUT_NOTE_SELECTORS, timeout_ms=4500)
                if send_no_note is not None and not send_no_note.is_disabled():
                    send_no_note.click()
                    time.sleep(random.uniform(0.4, 0.8))
                    return ConnectResult(
                        status="sent",
                        details=f"Connection request sent to {detected_name or url}.",
                        detected_name=detected_name,
                    )

            # Full modal path (for notes, email-verification prompts, or slow modals)
            dialog = self._find_invite_dialog(timeout_ms=3500)

            if dialog is None:
                if self._find_visible_in(self._page, PENDING_BUTTON_SELECTORS, timeout_ms=1000) is not None:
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

            try:
                if dialog is not self._page and dialog.locator("input#email, input[name='email']").count() > 0:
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
                add_note_btn = self._find_visible_in(dialog, ADD_NOTE_SELECTORS, timeout_ms=2000)
                if add_note_btn is not None and not add_note_btn.is_disabled():
                    add_note_btn.click()
                    textarea = self._find_visible_in(dialog, NOTE_TEXTAREA_SELECTORS, timeout_ms=2000)
                    if textarea is not None:
                        trimmed = note[:MAX_CONNECTION_NOTE_LENGTH]
                        textarea.fill(trimmed)
                        used_note = trimmed
                        time.sleep(0.2)
                        send_btn = self._find_visible_in(dialog, SEND_INVITE_SELECTORS, timeout_ms=2000)
                        if send_btn is None or send_btn.is_disabled():
                            self._page.keyboard.press("Escape")
                            return ConnectResult(
                                status="failed",
                                details="Send button remained disabled after entering connection note.",
                                detected_name=detected_name,
                            )
                        send_btn.click()
                        time.sleep(random.uniform(0.4, 0.8))
                        return ConnectResult(
                            status="sent",
                            details=f"Connection request sent with note to {detected_name or url}.",
                            detected_name=detected_name,
                        )

            send_no_note = self._find_visible_in(dialog, SEND_WITHOUT_NOTE_SELECTORS, timeout_ms=2500)
            if send_no_note is None or send_no_note.is_disabled():
                shot = self._capture_debug_screenshot(f"connect_no_send_{detected_name or 'profile'}")
                self._page.keyboard.press("Escape")
                return ConnectResult(
                    status="failed",
                    details=f"Could not find enabled 'Send without a note' button. Screenshot: {shot or 'unavailable'}",
                    detected_name=detected_name,
                )

            send_no_note.click()
            time.sleep(random.uniform(0.4, 0.8))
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

    def scrape_profiles(
        self,
        source_url: str,
        max_profiles: int = 25,
        max_scrolls: int = 10,
        stop_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, str]]:
        """Auto-scroll a LinkedIn page and extract unique /in/<slug> profiles."""
        if self._page is None:
            raise RuntimeError("PlaywrightConnector.start() must be called before scrape_profiles().")

        target_url = validate_discovery_url(source_url)
        max_profiles = max(1, min(200, int(max_profiles)))
        max_scrolls = max(1, min(50, int(max_scrolls)))

        self._page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(random.uniform(2.0, 3.2))
        self._check_auth_gate()

        discovered: dict[str, dict[str, str]] = {}
        stale_rounds = 0

        for scroll_idx in range(1, max_scrolls + 1):
            if stop_event is not None and stop_event.is_set():
                break

            before = len(discovered)
            raw_items = self._page.evaluate(
                """() => {
                    const root = document.querySelector('main') || document.body;
                    const links = root.querySelectorAll("a[href*='/in/']");
                    const out = [];
                    for (const a of links) {
                        if (a.closest('nav') || a.closest('header') || a.closest('footer')) continue;
                        const href = a.getAttribute('href') || '';
                        const card = a.closest('li, div.entity-result, div.discover-entity-type-card, section') || a.parentElement;
                        const text = (a.innerText || '').trim();
                        const aria = (a.getAttribute('aria-label') || '').trim();
                        const cardText = card ? (card.innerText || '').slice(0, 260) : '';
                        out.push({ href, text, aria, cardText });
                    }
                    return out;
                }"""
            )

            for item in raw_items or []:
                href = str(item.get("href") or "")
                if not href:
                    continue
                if href.startswith("/"):
                    href = f"https://www.linkedin.com{href}"
                try:
                    norm_url = normalize_linkedin_url(href)
                except ValueError:
                    continue
                if "/in/" not in norm_url:
                    continue
                if norm_url in discovered:
                    continue

                full_name = (
                    _clean_scraped_name(str(item.get("text") or ""))
                    or _clean_scraped_name(str(item.get("aria") or ""))
                    or _clean_scraped_name(str(item.get("cardText") or ""))
                )
                first_name = full_name.split()[0] if full_name else ""
                last_name = " ".join(full_name.split()[1:]) if full_name and len(full_name.split()) > 1 else ""

                discovered[norm_url] = {
                    "profile_url": norm_url,
                    "full_name": full_name,
                    "first_name": first_name,
                    "last_name": last_name,
                }
                if len(discovered) >= max_profiles:
                    break

            if on_progress is not None:
                on_progress(
                    {
                        "type": "scrape_progress",
                        "scroll": scroll_idx,
                        "max_scrolls": max_scrolls,
                        "found": len(discovered),
                    }
                )

            if len(discovered) >= max_profiles:
                break

            if len(discovered) == before:
                stale_rounds += 1
                if stale_rounds >= 3:
                    break
            else:
                stale_rounds = 0

            # Scroll smoothly and click "Show more results" if LinkedIn displays one
            self._page.evaluate("window.scrollBy(0, Math.round(window.innerHeight * 0.9))")
            time.sleep(random.uniform(1.4, 2.5))
            show_more = self._find_visible_in(
                self._page,
                [
                    "button:has-text('Show more results')",
                    "button:has-text('Load more')",
                    "button:has-text('See more')",
                ],
                timeout_ms=600,
            )
            if show_more is not None and not self._is_in_aside(show_more):
                try:
                    show_more.click(timeout=2000)
                    time.sleep(random.uniform(1.2, 2.0))
                except Exception:
                    pass

        return list(discovered.values())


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
                    delay = random_delay_seconds(
                        self.config.connection_min_delay_seconds,
                        self.config.connection_max_delay_seconds,
                    )
                    if delay > 0:
                        self._emit({"type": "delay", "seconds": delay})
                        if self._interruptible_sleep(delay):
                            summary.stopped_reason = "Stopped by user during delay."
                            break
        finally:
            self.connector.close()

        self._emit({"type": "done", "summary": summary.to_dict()})
        return summary


class DiscoveryRunner:
    """Auto-scrolls a LinkedIn page, stores new profiles, and optionally sends connection requests."""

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
        self.confirm_callback = confirm_callback
        self.event_callback = event_callback
        self.stop_event = stop_event or threading.Event()
        self.sleep_fn = sleep_fn

    def _emit(self, payload: dict[str, Any]) -> None:
        if self.event_callback is not None:
            self.event_callback(payload)

    def run(
        self,
        source_url: str = DEFAULT_DISCOVERY_URL,
        max_profiles: int = 25,
        max_scrolls: int = 10,
        send_after_scrape: bool = False,
    ) -> dict[str, Any]:
        target_url = validate_discovery_url(source_url)
        summary: dict[str, Any] = {
            "source_url": target_url,
            "discovered": 0,
            "inserted": 0,
            "updated": 0,
            "already_connected_local": 0,
            "already_queued": 0,
            "sent": 0,
            "already_connected": 0,
            "already_pending": 0,
            "skipped": 0,
            "failed": 0,
            "stopped_reason": "",
        }
        new_req_ids: list[int] = []

        self._emit({"type": "start", "mode": "discover", "total": max_profiles})
        try:
            self.connector.start()
        except Exception as exc:
            summary["stopped_reason"] = str(exc)
            self.db.log_event(mode="discover", status="failed", details=f"Startup failed: {exc}")
            self._emit({"type": "error", "message": str(exc)})
            self._emit({"type": "done", "summary": summary})
            return summary

        try:
            profiles = self.connector.scrape_profiles(
                target_url,
                max_profiles=max_profiles,
                max_scrolls=max_scrolls,
                stop_event=self.stop_event,
                on_progress=lambda ev: self._emit(
                    {
                        "type": "contact_result",
                        "name": f"Scroll {ev['scroll']}/{ev['max_scrolls']}",
                        "status": "discovered",
                        "details": f"Found {ev['found']} profile(s) so far…",
                    }
                ),
            )
            summary["discovered"] = len(profiles)

            for prof in profiles:
                url = prof["profile_url"]
                # Skip people who are already in your imported 1st-degree Connections.csv
                if self.db.has_contact_url(url):
                    summary["already_connected_local"] += 1
                    continue
                outcome, rid = self.db.upsert_connection_request(prof, overwrite_sent=False)
                if outcome == "inserted":
                    summary["inserted"] += 1
                    new_req_ids.append(rid)
                elif outcome == "updated":
                    summary["updated"] += 1
                    new_req_ids.append(rid)
                else:
                    summary["already_queued"] += 1

            self.db.log_event(
                mode="discover",
                status="ok",
                details=(
                    f"Scraped {summary['discovered']} profile(s) from {target_url}: "
                    f"{summary['inserted']} new, {summary['already_connected_local']} already connected, "
                    f"{summary['already_queued']} already tracked."
                ),
            )
        except Exception as exc:
            summary["stopped_reason"] = str(exc)
            self.db.log_event(mode="discover", status="failed", details=str(exc))
            self._emit({"type": "error", "message": str(exc)})
            self._emit({"type": "done", "summary": summary})
            return summary
        finally:
            self.connector.close()

        # Optionally send connection requests immediately after discovery finishes
        if send_after_scrape and new_req_ids and not self.stop_event.is_set():
            def _forward_event(ev: dict[str, Any]) -> None:
                if ev.get("type") != "done":
                    self._emit(ev)

            conn_runner = ConnectionRequestRunner(
                db=self.db,
                config=self.config,
                confirm_callback=self.confirm_callback,
                event_callback=_forward_event,
                stop_event=self.stop_event,
                sleep_fn=self.sleep_fn,
            )
            conn_summary = conn_runner.run(req_ids=new_req_ids)
            summary["sent"] = conn_summary.sent
            summary["already_connected"] = conn_summary.already_connected
            summary["already_pending"] = conn_summary.already_pending
            summary["skipped"] = conn_summary.skipped
            summary["failed"] = conn_summary.failed
            if conn_summary.stopped_reason:
                summary["stopped_reason"] = conn_summary.stopped_reason

        self._emit({"type": "done", "summary": summary})
        return summary
