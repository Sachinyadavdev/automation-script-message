"""Playwright persistent-session browser sender for LinkedIn messaging.

Important notes:
- Uses a persistent browser profile so you log into LinkedIn manually once.
- Never stores your password anywhere.
- Never attempts to bypass CAPTCHAs, MFA, or LinkedIn security checkpoints.
"""

from __future__ import annotations

import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import ConfirmCallback, SendResult

LINKEDIN_HOME = "https://www.linkedin.com/feed/"
LINKEDIN_LOGIN = "https://www.linkedin.com/login"

AUTH_GATE_MARKERS = ("/login", "/uas/login", "/checkpoint/", "/authwall")

MESSAGE_BUTTON_SELECTORS = [
    "main button:has-text('Message')",
    "section.artdeco-card button[aria-label^='Message']",
    "button[aria-label^='Message ']",
    "a[aria-label^='Message ']",
]

COMPOSER_SELECTORS = [
    "div.msg-overlay-conversation-bubble div.msg-form__contenteditable[contenteditable='true']",
    "div.msg-form__contenteditable[contenteditable='true']",
    "div[role='textbox'][contenteditable='true']",
]

SEND_BUTTON_SELECTORS = [
    "div.msg-overlay-conversation-bubble button.msg-form__send-button",
    "button.msg-form__send-button",
    "button[type='submit']:has-text('Send')",
]


def is_playwright_available() -> bool:
    try:
        import playwright  # noqa: F401, type: ignore[import-not-found]

        return True
    except ImportError:
        return False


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
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.headless = headless
        self.confirm_before_send = confirm_before_send
        self.draft_only = draft_only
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
            raise RuntimeError(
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
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for selector in selectors:
                loc = self._page.locator(selector).first
                try:
                    if loc.is_visible(timeout=250):
                        return loc
                except Exception:
                    continue
            time.sleep(0.3)
        return None

    def _type_multiline_message(self, composer, message: str) -> None:
        assert self._page is not None
        composer.click()
        # Clear any existing draft text cleanly
        self._page.keyboard.press("Control+A")
        self._page.keyboard.press("Backspace")
        time.sleep(random.uniform(0.2, 0.5))

        lines = message.split("\n")
        for idx, line in enumerate(lines):
            if line:
                self._page.keyboard.insert_text(line)
                time.sleep(random.uniform(0.05, 0.18))
            if idx < len(lines) - 1:
                self._page.keyboard.press("Shift+Enter")
                time.sleep(random.uniform(0.04, 0.12))

    def send(self, contact: dict[str, Any], message: str) -> SendResult:
        if self._page is None:
            raise RuntimeError("PlaywrightSender.start() must be called before send().")

        url = contact["profile_url"]
        name = contact.get("full_name") or url

        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            time.sleep(random.uniform(1.8, 3.2))
            self._check_auth_gate()

            msg_btn = self._find_first_visible(MESSAGE_BUTTON_SELECTORS, timeout_ms=9000)
            if msg_btn is None:
                return SendResult(
                    status="skipped",
                    details="No Message button found (may not be a 1st-degree connection or profile restricts DMs).",
                )

            msg_btn.click()
            time.sleep(random.uniform(1.0, 2.0))

            composer = self._find_first_visible(COMPOSER_SELECTORS, timeout_ms=9000)
            if composer is None:
                shot = self._capture_debug_screenshot(f"no_composer_{name}")
                return SendResult(
                    status="failed",
                    details=f"Message composer did not open. Screenshot: {shot or 'unavailable'}",
                )

            self._type_multiline_message(composer, message)
            time.sleep(random.uniform(0.6, 1.4))

            if self.draft_only:
                return SendResult(status="drafted", details="Typed into LinkedIn composer (draft-only mode).")

            if self.confirm_before_send and self.confirm_callback is not None:
                decision = self.confirm_callback(contact, message)
                if decision == "draft":
                    return SendResult(status="drafted", details="Kept as draft in LinkedIn composer.")
                if decision == "skip":
                    return SendResult(status="skipped", details="Skipped after review.")
                if decision == "quit":
                    return SendResult(status="quit", details="Stopped by user during review.")

            send_btn = self._find_first_visible(SEND_BUTTON_SELECTORS, timeout_ms=5000)
            if send_btn is None:
                shot = self._capture_debug_screenshot(f"no_send_btn_{name}")
                return SendResult(
                    status="failed",
                    details=f"Send button not found. Screenshot: {shot or 'unavailable'}",
                )

            if send_btn.is_disabled():
                return SendResult(
                    status="failed",
                    details="Send button remained disabled after inserting message.",
                )

            send_btn.click()
            time.sleep(random.uniform(1.0, 2.0))
            return SendResult(status="sent", details=f"Sent via Playwright to {name}.")

        except RuntimeError as exc:
            # Auth/checkpoint gates abort the batch cleanly so the user handles them manually
            return SendResult(status="failed", details=str(exc), fatal=True)
        except Exception as exc:
            shot = self._capture_debug_screenshot(f"error_{name}")
            return SendResult(
                status="failed",
                details=f"{type(exc).__name__}: {exc}. Screenshot: {shot or 'unavailable'}",
            )
