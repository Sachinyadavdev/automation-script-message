"""Manage the local Playwright LinkedIn login session (profile identity, login, verify, logout)."""

from __future__ import annotations

import json
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .senders.playwright_sender import (
    AUTH_GATE_MARKERS,
    LINKEDIN_LOGIN,
    _import_sync_playwright,
    _launch_browser_context,
)

PROFILE_ME_URL = "https://www.linkedin.com/in/me/"
LOGGED_IN_MARKERS = ("/feed", "/in/", "/mynetwork", "/jobs", "/messaging", "/notifications")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_meta_path(profile_dir: Path | str) -> Path:
    return Path(profile_dir).parent / "session_profile.json"


def read_session_profile(profile_dir: Path | str) -> dict[str, Any]:
    path = session_meta_path(profile_dir)
    has_browser_dir = Path(profile_dir).exists() and any(Path(profile_dir).iterdir()) if Path(profile_dir).exists() else False
    if not path.exists():
        return {
            "logged_in": False,
            "has_saved_profile": has_browser_dir,
            "full_name": "",
            "headline": "",
            "profile_url": "",
            "checked_at": "",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["has_saved_profile"] = has_browser_dir
        return data
    except Exception:
        return {
            "logged_in": False,
            "has_saved_profile": has_browser_dir,
            "full_name": "",
            "headline": "",
            "profile_url": "",
            "checked_at": "",
        }


def save_session_profile(profile_dir: Path | str, data: dict[str, Any]) -> dict[str, Any]:
    path = session_meta_path(profile_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "logged_in": bool(data.get("logged_in", False)),
        "full_name": str(data.get("full_name") or "").strip(),
        "headline": str(data.get("headline") or "").strip(),
        "profile_url": str(data.get("profile_url") or "").strip(),
        "checked_at": _utc_now_iso(),
    }
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    record["has_saved_profile"] = Path(profile_dir).exists()
    return record


def clear_session_profile(profile_dir: Path | str) -> dict[str, Any]:
    """Remove saved LinkedIn browser session and identity metadata (never touches databases)."""
    profile_path = Path(profile_dir)
    meta_path = session_meta_path(profile_dir)

    if meta_path.exists():
        meta_path.unlink(missing_ok=True)

    if profile_path.exists():
        last_err: Exception | None = None
        for _ in range(4):
            try:
                shutil.rmtree(profile_path)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                time.sleep(0.5)
        if last_err is not None and profile_path.exists():
            raise RuntimeError(
                f"Could not remove browser session folder (make sure no LinkedIn browser window is still open): {last_err}"
            ) from last_err

    return {
        "logged_in": False,
        "has_saved_profile": False,
        "full_name": "",
        "headline": "",
        "profile_url": "",
        "checked_at": _utc_now_iso(),
    }


def _extract_me_profile(page) -> dict[str, Any]:
    url = (page.url or "").lower()
    if any(marker in url for marker in AUTH_GATE_MARKERS):
        return {"logged_in": False, "full_name": "", "headline": "", "profile_url": ""}

    # Ensure profile page URL resolved from /in/me/ to the actual /in/<slug>/
    profile_url = page.url or ""
    info = page.evaluate(
        """() => {
            const main = document.querySelector('main') || document.body;
            const h1 = main.querySelector('h1');
            const h2 = main.querySelector('h2');
            const titleRaw = (document.title || '')
                .replace(/^\\(\\d+\\)\\s*/, '')
                .replace(/\\s*\\|\\s*LinkedIn.*$/i, '')
                .trim();
            const headlineEl = main.querySelector('div.text-body-medium');
            const fullName = (h1 ? h1.innerText : (h2 ? h2.innerText : titleRaw)).trim() || titleRaw;
            const cleanName = /^(feed|linkedin|notifications|jobs|messaging|my network)$/i.test(fullName) ? '' : fullName;
            return {
                full_name: cleanName,
                headline: headlineEl ? (headlineEl.innerText || '').trim() : '',
            };
        }"""
    )
    return {
        "logged_in": True,
        "full_name": str(info.get("full_name") or "").strip(),
        "headline": str(info.get("headline") or "").strip(),
        "profile_url": profile_url if "/in/" in profile_url.lower() and "/in/me" not in profile_url.lower() else profile_url,
    }


def verify_session_live(profile_dir: Path | str, headless: bool = True) -> dict[str, Any]:
    """Check whether the saved persistent browser profile is currently signed into LinkedIn."""
    sync_playwright = _import_sync_playwright()
    profile_path = Path(profile_dir)
    if not profile_path.exists():
        return save_session_profile(profile_path, {"logged_in": False})

    pw = sync_playwright().start()
    context = None
    try:
        context = _launch_browser_context(pw, profile_path, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(15000)
        page.goto(PROFILE_ME_URL, wait_until="domcontentloaded", timeout=30000)
        try:
            page.locator("main").first.wait_for(state="visible", timeout=6000)
        except Exception:
            pass
        time.sleep(1.0)
        extracted = _extract_me_profile(page)
        return save_session_profile(profile_path, extracted)
    finally:
        try:
            if context is not None:
                context.close()
        finally:
            pw.stop()


def interactive_login_and_save(
    profile_dir: Path | str,
    stop_event: threading.Event | None = None,
    on_status: Callable[[str], None] | None = None,
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Open a visible browser window for manual LinkedIn sign-in, auto-save identity, and close automatically."""
    sync_playwright = _import_sync_playwright()
    profile_path = Path(profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)
    stop_evt = stop_event or threading.Event()

    pw = sync_playwright().start()
    context = None
    try:
        context = _launch_browser_context(pw, profile_path, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LINKEDIN_LOGIN, wait_until="domcontentloaded", timeout=45000)
        if on_status:
            on_status("Sign into LinkedIn in the browser window. This window will save & close automatically after login.")

        deadline = time.monotonic() + timeout_seconds
        signed_in = False
        while time.monotonic() < deadline and not stop_evt.is_set():
            if not context.pages:
                break
            cur_url = ""
            try:
                cur_url = (page.url or "").lower()
            except Exception:
                break

            is_auth_page = any(m in cur_url for m in AUTH_GATE_MARKERS)
            is_logged_in_page = "linkedin.com" in cur_url and any(m in cur_url for m in LOGGED_IN_MARKERS)
            if is_logged_in_page and not is_auth_page:
                signed_in = True
                break
            time.sleep(0.8)

        if not signed_in:
            return save_session_profile(profile_path, {"logged_in": False})

        if on_status:
            on_status("Login detected! Fetching your LinkedIn profile info…")
        time.sleep(1.0)
        try:
            page.goto(PROFILE_ME_URL, wait_until="domcontentloaded", timeout=30000)
            try:
                page.locator("main").first.wait_for(state="visible", timeout=6000)
            except Exception:
                pass
            time.sleep(1.0)
            extracted = _extract_me_profile(page)
        except Exception:
            extracted = {"logged_in": True, "full_name": "", "headline": "", "profile_url": page.url or ""}

        return save_session_profile(profile_path, extracted)
    finally:
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass
