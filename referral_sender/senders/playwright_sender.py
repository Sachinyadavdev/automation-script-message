"""Playwright persistent-session browser sender for LinkedIn messaging.

Important notes:
- Uses a persistent browser profile so you log into LinkedIn manually once.
- Never stores your password anywhere.
- Never attempts to bypass CAPTCHAs, MFA, or LinkedIn security checkpoints.
"""

from __future__ import annotations

import mimetypes
import random
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from .base import ConfirmCallback, SendResult

LINKEDIN_HOME = "https://www.linkedin.com/feed/"
LINKEDIN_LOGIN = "https://www.linkedin.com/login"

AUTH_GATE_MARKERS = ("/login", "/uas/login", "/checkpoint/", "/authwall")

# Strictly scoped to the profile's primary card inside <main> — never matches the
# "More profiles for you" / "People also viewed" <aside> sidebar.
MESSAGE_BUTTON_SELECTORS = [
    "main section.artdeco-card a[href*='/messaging/compose']",
    "main section a[href*='/messaging/compose']",
    "main section.artdeco-card button[aria-label^='Message ']",
    "main section.artdeco-card a[aria-label^='Message ']",
    "main section.artdeco-card button:has-text('Message')",
    "main section.artdeco-card a:has-text('Message')",
    "main section:first-of-type button:has-text('Message')",
    "main section:first-of-type a:has-text('Message')",
]

OVERLAY_BUBBLE_SELECTOR = "div.msg-overlay-conversation-bubble"
OVERLAY_HEADER_NAME_SELECTORS = [
    "header .msg-overlay-bubble-header__title",
    "header h2.msg-overlay-bubble-header__title",
    ".artdeco-pill__text",
]
OVERLAY_CLOSE_SELECTORS = [
    "button[aria-label^='Close your conversation']",
    "button[aria-label^='Close ']",
    "button.msg-overlay-bubble-header__control--close-btn",
    "header button:has(svg[data-test-icon='close-small'])",
]

THREAD_CONTAINER_SELECTOR = "div.msg-thread, div.msg-convo-wrapper, section.msg-convo-wrapper, div.scaffold-layout__detail"
THREAD_HEADER_NAME_SELECTORS = [
    ".msg-connections-typeahead__added-recipients .artdeco-pill__text",
    ".artdeco-pill__text",
    "h2#thread-detail-jump-target",
    ".msg-entity-lockup__entity-title",
    ".msg-thread__link-to-profile",
    "header .msg-overlay-bubble-header__title",
]

COMPOSER_RELATIVE_SELECTORS = [
    "div.msg-form__contenteditable[contenteditable='true']",
    "div[role='textbox'][contenteditable='true']",
]

SEND_BUTTON_RELATIVE_SELECTORS = [
    "button.msg-form__send-button",
    "button[type='submit']:has-text('Send')",
]

ATTACH_BUTTON_RELATIVE_SELECTORS = [
    "button[aria-label*='Attach a file' i]",
    "button[aria-label*='Attach file' i]",
    "button[title*='Attach a file' i]",
    "button[title*='Attach' i]",
    "button.msg-form__attach-button",
    "button[aria-label*='Attach' i]",
]

ATTACHMENT_PREVIEW_SELECTORS = [
    ".msg-form__attachments",
    ".msg-form__attachment-preview",
    "[data-test-msg-attachment]",
    ".msg-s-message-list-attachment",
]


def _extract_profile_slug(url: str) -> str:
    path = urlparse(url or "").path.strip("/").lower()
    if path.startswith("in/"):
        return path[3:].split("/")[0]
    return ""


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _recipient_matches_contact(
    header_text: str,
    header_hrefs: list[str],
    contact: dict[str, Any],
) -> bool:
    """Return True only when an open chat header confidently matches the target contact."""
    target_slug = _extract_profile_slug(str(contact.get("profile_url") or ""))
    if target_slug:
        for href in header_hrefs:
            href_slug = _extract_profile_slug(href)
            if href_slug and href_slug == target_slug:
                return True

    norm_header = _normalize_text(header_text)
    if not norm_header:
        return False

    norm_full = _normalize_text(str(contact.get("full_name") or ""))
    norm_first = _normalize_text(str(contact.get("first_name") or ""))
    norm_last = _normalize_text(str(contact.get("last_name") or ""))

    if norm_full and norm_full in norm_header:
        return True

    header_tokens = set(norm_header.split())
    first_tokens = [t for t in norm_first.split() if len(t) >= 2]
    last_tokens = [t for t in norm_last.split() if len(t) >= 2]

    if first_tokens and last_tokens:
        return all(t in header_tokens for t in first_tokens) and all(t in header_tokens for t in last_tokens)

    # Single-word name fallback: require exact match against the header (avoid "New message" or partial collision)
    if first_tokens and not last_tokens:
        return norm_header == norm_first

    return False


def _aria_label_matches_contact(aria_label: str, contact: dict[str, Any]) -> bool:
    """Ensure a 'Message <Name>' button belongs to the target contact, not a sidebar card."""
    label = (aria_label or "").strip()
    if not label:
        return True  # No aria-label (plain "Message" button inside main top card)
    norm_label = _normalize_text(label)
    if not norm_label.startswith("message"):
        return True
    target_part = norm_label[len("message") :].strip()
    if not target_part:
        return True
    return _recipient_matches_contact(target_part, [], contact)


def is_playwright_available() -> bool:
    try:
        import playwright  # type: ignore[import-not-found]  # noqa: F401

        return True
    except ImportError:
        return False


class _AuthGateError(RuntimeError):
    """Raised when LinkedIn redirects to login, MFA, or a verification checkpoint."""


def _import_sync_playwright():
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

        return sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run:\n"
            "  pip install playwright\n"
            "  playwright install chromium"
        ) from exc


def _launch_browser_context(pw, profile_path: Path, headless: bool):
    """Launch Playwright Chromium, falling back to system Chrome or Edge if needed."""
    last_error: Exception | None = None
    attempts: list[str | None] = [None, "chrome", "msedge"]

    for channel in attempts:
        kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_path),
            "headless": headless,
            "viewport": {"width": 1280, "height": 860},
        }
        if channel is not None:
            kwargs["channel"] = channel
        try:
            return pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            last_error = exc
            msg = str(exc).lower()
            is_missing_browser = (
                "executable doesn't exist" in msg
                or "browser distribution" in msg
                or "is not installed" in msg
                or "chromium distribution" in msg
            )
            if not is_missing_browser:
                raise

    raise RuntimeError(
        "No compatible Chromium browser was found for Playwright (checked bundled Chromium, Chrome, and Edge). "
        "Run `python -m playwright install chromium` and try again."
    ) from last_error


def open_login_session(profile_dir: Path | str, wait_callback=None) -> None:
    """Open a visible Chromium window so the user can sign into LinkedIn manually."""
    sync_playwright = _import_sync_playwright()
    profile_path = Path(profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        context = _launch_browser_context(pw, profile_path, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LINKEDIN_LOGIN, wait_until="domcontentloaded", timeout=45000)

        if wait_callback is not None:
            wait_callback()
        else:
            input("Sign into LinkedIn in the browser window, then press Enter here to save session... ")

        context.close()


class PlaywrightSender:
    """Automates LinkedIn messaging inside the user's persistent Chromium session."""

    mode = "playwright"

    def __init__(
        self,
        profile_dir: Path | str,
        screenshots_dir: Path | str,
        headless: bool = False,
        confirm_before_send: bool = True,
        draft_only: bool = False,
        confirm_callback: ConfirmCallback | None = None,
        attachment_path: Path | str | None = None,
        attachment_name: str | None = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.headless = headless
        self.confirm_before_send = confirm_before_send
        self.draft_only = draft_only
        self.confirm_callback = confirm_callback
        self.attachment_path = Path(attachment_path) if attachment_path else None
        self.attachment_name = (attachment_name or "").strip() or None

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

    def _find_first_visible(self, selectors: list[str], timeout_ms: int = 8000):
        assert self._page is not None
        return self._find_first_visible_in(self._page, selectors, timeout_ms=timeout_ms)

    def _find_first_visible_in(self, root, selectors: list[str], timeout_ms: int = 8000):
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for selector in selectors:
                loc = root.locator(selector).first
                try:
                    if loc.is_visible(timeout=200):
                        return loc
                except Exception:
                    continue
            time.sleep(0.25)
        return None

    def _close_open_bubbles(self) -> None:
        """Close any leftover LinkedIn chat overlay bubbles so we never type into a previous chat."""
        assert self._page is not None
        bubbles = self._page.locator(OVERLAY_BUBBLE_SELECTOR)
        try:
            count = bubbles.count()
        except Exception:
            return

        # Close in reverse order so DOM shifts don't skip bubbles
        for idx in range(count - 1, -1, -1):
            bubble = bubbles.nth(idx)
            closed = False
            for sel in OVERLAY_CLOSE_SELECTORS:
                btn = bubble.locator(sel).first
                try:
                    if btn.is_visible(timeout=150):
                        btn.click(timeout=2000)
                        time.sleep(0.2)
                        closed = True
                        break
                except Exception:
                    continue
            if not closed:
                continue

    def _find_profile_message_button(self, contact: dict[str, Any], timeout_ms: int = 9000):
        """Find the Message button strictly inside the main profile card, matching the contact."""
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for selector in MESSAGE_BUTTON_SELECTORS:
                group = self._page.locator(selector)
                try:
                    count = min(group.count(), 5)
                except Exception:
                    continue
                for idx in range(count):
                    loc = group.nth(idx)
                    try:
                        if not loc.is_visible(timeout=150):
                            continue
                        # Reject anything accidentally inside an <aside> sidebar
                        in_aside = loc.evaluate("el => Boolean(el.closest('aside'))")
                        if in_aside:
                            continue
                        aria_label = loc.get_attribute("aria-label") or ""
                        if not _aria_label_matches_contact(aria_label, contact):
                            continue
                        return loc
                    except Exception:
                        continue
            time.sleep(0.3)
        return None

    def _read_container_recipient(self, container, header_selectors: list[str]) -> tuple[str, list[str]]:
        texts: list[str] = []
        hrefs: list[str] = []
        for sel in header_selectors:
            loc = container.locator(sel)
            try:
                cnt = min(loc.count(), 3)
            except Exception:
                continue
            for idx in range(cnt):
                item = loc.nth(idx)
                try:
                    txt = (item.inner_text(timeout=200) or "").strip()
                    if txt:
                        texts.append(txt)
                    href = item.get_attribute("href") or ""
                    if href:
                        hrefs.append(href)
                except Exception:
                    continue
        # Also inspect any profile links inside the container header area
        try:
            links = container.locator("header a[href*='/in/'], a.msg-thread__link-to-profile[href*='/in/']")
            for idx in range(min(links.count(), 4)):
                href = links.nth(idx).get_attribute("href") or ""
                if href:
                    hrefs.append(href)
        except Exception:
            pass
        return " | ".join(texts), hrefs

    def _find_verified_container(self, contact: dict[str, Any], timeout_ms: int = 9000):
        """Return (container, header_selectors, matched_header_text) for the exact target contact."""
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            # 1) Check overlay chat bubbles (most common when clicking Message on a profile)
            bubbles = self._page.locator(OVERLAY_BUBBLE_SELECTOR)
            try:
                b_count = bubbles.count()
            except Exception:
                b_count = 0

            for idx in range(b_count - 1, -1, -1):
                bubble = bubbles.nth(idx)
                try:
                    if not bubble.is_visible(timeout=200):
                        continue
                except Exception:
                    continue
                header_text, header_hrefs = self._read_container_recipient(bubble, OVERLAY_HEADER_NAME_SELECTORS)
                if _recipient_matches_contact(header_text, header_hrefs, contact):
                    # Ensure bubble is expanded (not minimized) if composer isn't visible yet
                    composer = self._find_first_visible_in(bubble, COMPOSER_RELATIVE_SELECTORS, timeout_ms=400)
                    if composer is None:
                        hdr = bubble.locator("header").first
                        try:
                            if hdr.is_visible(timeout=200):
                                hdr.click()
                                time.sleep(0.4)
                        except Exception:
                            pass
                    return bubble, OVERLAY_HEADER_NAME_SELECTORS, header_text

            # 2) Check full-page /messaging/ view (handles both thread view & new-message compose pills)
            if "/messaging/" in (self._page.url or "").lower():
                threads = self._page.locator(THREAD_CONTAINER_SELECTOR)
                try:
                    t_count = min(threads.count(), 4)
                except Exception:
                    t_count = 0
                for idx in range(t_count):
                    thread = threads.nth(idx)
                    try:
                        if not thread.is_visible(timeout=200):
                            continue
                    except Exception:
                        continue
                    header_text, header_hrefs = self._read_container_recipient(thread, THREAD_HEADER_NAME_SELECTORS)
                    if _recipient_matches_contact(header_text, header_hrefs, contact):
                        return thread, THREAD_HEADER_NAME_SELECTORS, header_text

            time.sleep(0.3)
        return None, [], ""

    def _build_file_payload(self, file_path: Path) -> dict[str, Any]:
        clean_name = Path(self.attachment_name or file_path.name).name
        mime_type, _ = mimetypes.guess_type(clean_name)
        return {
            "name": clean_name,
            "mimeType": mime_type or "application/pdf",
            "buffer": file_path.read_bytes(),
        }

    def _type_multiline_message(self, composer, message: str) -> None:
        assert self._page is not None
        composer.click()
        # Clear any existing draft text cleanly
        self._page.keyboard.press("Control+A")
        self._page.keyboard.press("Backspace")
        time.sleep(random.uniform(0.2, 0.45))

        lines = message.split("\n")
        for idx, line in enumerate(lines):
            if line:
                self._page.keyboard.insert_text(line)
                time.sleep(random.uniform(0.04, 0.14))
            if idx < len(lines) - 1:
                self._page.keyboard.press("Shift+Enter")
                time.sleep(random.uniform(0.04, 0.1))

        # Trigger input/change events so LinkedIn's Ember/ProseMirror state reliably enables Send
        try:
            composer.evaluate(
                """el => {
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }"""
            )
        except Exception:
            pass

    def _wait_for_send_enabled(self, composer, send_btn, message: str, timeout_s: float = 14.0) -> bool:
        """Wait for LinkedIn to finish attachment upload / composer sync and enable the Send button."""
        assert self._page is not None
        deadline = time.monotonic() + timeout_s
        nudged = False
        retyped = False
        start = time.monotonic()
        while time.monotonic() < deadline:
            try:
                if not send_btn.is_disabled():
                    return True
            except Exception:
                pass

            elapsed = time.monotonic() - start
            # After 1.6s, nudge composer state once in case LinkedIn didn't react to insert_text
            if not nudged and elapsed >= 1.6:
                nudged = True
                try:
                    current_text = (composer.inner_text(timeout=300) or "").strip()
                    if not current_text and not retyped:
                        retyped = True
                        self._type_multiline_message(composer, message)
                    else:
                        composer.click(timeout=1500)
                        self._page.keyboard.press("End")
                        self._page.keyboard.type(" ")
                        self._page.keyboard.press("Backspace")
                        composer.evaluate(
                            """el => {
                                el.dispatchEvent(new Event('input', { bubbles: true }));
                                el.dispatchEvent(new Event('change', { bubbles: true }));
                            }"""
                        )
                except Exception:
                    pass
            time.sleep(0.4)
        try:
            return not send_btn.is_disabled()
        except Exception:
            return False

    def _find_document_file_input(self, container):
        """Return a document-capable <input type='file'> inside the chat container, skipping image-only inputs."""
        inputs = container.locator("input[type='file']")
        try:
            count = min(inputs.count(), 6)
        except Exception:
            return None
        fallback = None
        for idx in range(count):
            inp = inputs.nth(idx)
            try:
                accept = (inp.get_attribute("accept") or "").lower()
            except Exception:
                accept = ""
            if any(tok in accept for tok in (".pdf", ".doc", "application/", "document")):
                return inp
            if accept and "image" in accept and ".pdf" not in accept and ".doc" not in accept:
                continue
            if fallback is None:
                fallback = inp
        return fallback

    def _attach_resume_file(self, container, file_path: Path) -> tuple[bool, str]:
        """Attach a resume file strictly inside the verified chat container."""
        assert self._page is not None
        if not file_path.is_file():
            return False, f"Resume file not found: {file_path}"

        display_name = Path(self.attachment_name or file_path.name).name
        payload = self._build_file_payload(file_path)
        attached = False
        # Strategy 1: set directly on existing document file input (avoids OS dialog, uses clean filename)
        file_input = self._find_document_file_input(container)
        if file_input is not None:
            try:
                file_input.set_input_files(payload)
                attached = True
            except Exception:
                try:
                    file_input.set_input_files(str(file_path))
                    attached = True
                except Exception:
                    attached = False

        # Strategy 2: click the document attach button using Playwright file chooser interception
        if not attached:
            for sel in ATTACH_BUTTON_RELATIVE_SELECTORS:
                btns = container.locator(sel)
                try:
                    cnt = min(btns.count(), 5)
                except Exception:
                    continue
                for idx in range(cnt):
                    btn = btns.nth(idx)
                    try:
                        if not btn.is_visible(timeout=200):
                            continue
                        aria = (btn.get_attribute("aria-label") or "").lower()
                        title = (btn.get_attribute("title") or "").lower()
                        combined = f"{aria} {title}"
                        if any(skip_tok in combined for skip_tok in ("image", "photo", "gif", "emoji")):
                            continue
                        with self._page.expect_file_chooser(timeout=5000) as fc_info:
                            btn.click(timeout=3000)
                        try:
                            fc_info.value.set_files(payload)
                        except Exception:
                            fc_info.value.set_files(str(file_path))
                        attached = True
                        break
                    except Exception:
                        continue
                if attached:
                    break

        if not attached:
            return False, "Could not locate a file attachment input inside LinkedIn chat."

        # Wait for LinkedIn to register the attachment preview before checking Send
        stem_lower = display_name.lower()[:18]
        deadline = time.monotonic() + 7.0
        while time.monotonic() < deadline:
            try:
                container_text = (container.inner_text(timeout=300) or "").lower()
                if stem_lower in container_text or file_path.suffix.lower() in container_text:
                    time.sleep(1.0)
                    return True, f"Attached {display_name}"
                for sel in ATTACHMENT_PREVIEW_SELECTORS:
                    if container.locator(sel).count() > 0:
                        time.sleep(1.0)
                        return True, f"Attached {display_name}"
            except Exception:
                pass
            time.sleep(0.35)

        return True, f"Uploaded {display_name} (preview text unconfirmed)"

    def send(self, contact: dict[str, Any], message: str) -> SendResult:
        if self._page is None:
            raise RuntimeError("PlaywrightSender.start() must be called before send().")

        url = contact["profile_url"]
        name = contact.get("full_name") or url
        keep_bubble_open = False

        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            time.sleep(random.uniform(1.8, 3.2))
            self._check_auth_gate()

            # Close any previously opened chat overlay bubbles so we can never reuse another person's thread
            self._close_open_bubbles()
            time.sleep(0.3)

            msg_btn = self._find_profile_message_button(contact, timeout_ms=9000)
            if msg_btn is None:
                return SendResult(
                    status="skipped",
                    details="No Message button found on this profile's main card (may not be a 1st-degree connection or restricts DMs).",
                )

            try:
                msg_href = msg_btn.get_attribute("href") or ""
            except Exception:
                msg_href = ""

            try:
                msg_btn.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            msg_btn.click()
            time.sleep(random.uniform(1.0, 1.8))

            container, header_selectors, matched_header = self._find_verified_container(contact, timeout_ms=4500)
            # Retry once if LinkedIn swallowed the first Message click or rendered slowly
            if container is None:
                if "/messaging/" in msg_href.lower():
                    abs_href = urljoin("https://www.linkedin.com", msg_href)
                    try:
                        self._page.goto(abs_href, wait_until="domcontentloaded", timeout=35000)
                        time.sleep(random.uniform(1.0, 1.8))
                    except Exception:
                        pass
                else:
                    retry_btn = self._find_profile_message_button(contact, timeout_ms=3000)
                    if retry_btn is not None:
                        try:
                            retry_btn.click(timeout=4000)
                        except Exception:
                            pass
                container, header_selectors, matched_header = self._find_verified_container(contact, timeout_ms=8000)

            if container is None:
                shot = self._capture_debug_screenshot(f"unverified_recipient_{name}")
                return SendResult(
                    status="failed",
                    details=(
                        f"Could not verify the opened chat belongs to {name} (aborted before typing to prevent "
                        f"wrong-recipient send). Screenshot: {shot or 'unavailable'}"
                    ),
                )

            composer = self._find_first_visible_in(container, COMPOSER_RELATIVE_SELECTORS, timeout_ms=6000)
            if composer is None:
                shot = self._capture_debug_screenshot(f"no_composer_{name}")
                return SendResult(
                    status="failed",
                    details=f"Message composer did not open for {name}. Screenshot: {shot or 'unavailable'}",
                )

            self._type_multiline_message(composer, message)
            time.sleep(random.uniform(0.6, 1.4))

            attach_note = ""
            if self.attachment_path is not None:
                ok, attach_detail = self._attach_resume_file(container, self.attachment_path)
                if not ok:
                    # Re-locate verified container once in case LinkedIn SPA re-rendered the bubble
                    refreshed, ref_hdrs, ref_matched = self._find_verified_container(contact, timeout_ms=4000)
                    if refreshed is not None:
                        container, header_selectors, matched_header = refreshed, ref_hdrs, ref_matched
                        ok, attach_detail = self._attach_resume_file(container, self.attachment_path)
                if not ok:
                    shot = self._capture_debug_screenshot(f"attach_failed_{name}")
                    return SendResult(
                        status="failed",
                        details=f"Failed to attach resume for {name}: {attach_detail}. Screenshot: {shot or 'unavailable'}",
                    )
                attach_note = f" [{attach_detail}]"

            if self.draft_only:
                keep_bubble_open = True
                return SendResult(
                    status="drafted",
                    details=f"Typed into verified chat for {name} (draft-only mode).{attach_note}",
                )

            if self.confirm_before_send and self.confirm_callback is not None:
                decision = self.confirm_callback(contact, message)
                if decision == "draft":
                    keep_bubble_open = True
                    return SendResult(status="drafted", details=f"Kept as draft in chat for {name}.")
                if decision == "skip":
                    return SendResult(status="skipped", details="Skipped after review.")
                if decision == "quit":
                    return SendResult(status="quit", details="Stopped by user during review.")

            # Re-verify recipient right before clicking Send in case LinkedIn switched threads
            header_text_now, header_hrefs_now = self._read_container_recipient(container, header_selectors)
            if not _recipient_matches_contact(header_text_now, header_hrefs_now, contact):
                shot = self._capture_debug_screenshot(f"recipient_changed_{name}")
                return SendResult(
                    status="failed",
                    details=(
                        f"Chat recipient changed before sending (expected {name}, saw '{header_text_now}'). "
                        f"Aborted send. Screenshot: {shot or 'unavailable'}"
                    ),
                )

            send_btn = self._find_first_visible_in(container, SEND_BUTTON_RELATIVE_SELECTORS, timeout_ms=5000)
            if send_btn is None:
                shot = self._capture_debug_screenshot(f"no_send_btn_{name}")
                return SendResult(
                    status="failed",
                    details=f"Send button not found inside {name}'s chat. Screenshot: {shot or 'unavailable'}",
                )

            if not self._wait_for_send_enabled(composer, send_btn, message, timeout_s=14.0):
                shot = self._capture_debug_screenshot(f"send_disabled_{name}")
                return SendResult(
                    status="failed",
                    details=f"Send button remained disabled after inserting message for {name}. Screenshot: {shot or 'unavailable'}",
                )

            send_btn.click()
            time.sleep(random.uniform(1.0, 2.0))
            return SendResult(
                status="sent",
                details=f"Sent via Playwright to {name} (verified header: '{matched_header}').{attach_note}",
            )

        except _AuthGateError as exc:
            # Auth/checkpoint gates abort the batch cleanly so the user handles them manually
            return SendResult(status="failed", details=str(exc), fatal=True)
        except Exception as exc:
            shot = self._capture_debug_screenshot(f"error_{name}")
            return SendResult(
                status="failed",
                details=f"{type(exc).__name__}: {exc}. Screenshot: {shot or 'unavailable'}",
            )
        finally:
            if not keep_bubble_open and self._page is not None:
                try:
                    self._close_open_bubbles()
                except Exception:
                    pass
