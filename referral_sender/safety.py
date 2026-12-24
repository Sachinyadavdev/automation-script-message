"""Safety guards: URL normalization, rate limiting, delays, and message sanitization."""

from __future__ import annotations

import random
import re
from urllib.parse import urlparse

MAX_LINKEDIN_MESSAGE_LENGTH = 8000
ALLOWED_LINKEDIN_HOSTS = {"linkedin.com", "www.linkedin.com"}
PROFILE_PATH_RE = re.compile(r"^/(in|messaging/thread)/[A-Za-z0-9._%+\-]+/?$")


def normalize_linkedin_url(raw_url: str | None) -> str:
    """Validate and normalize a LinkedIn profile or messaging thread URL.

    Raises ValueError if the input is empty or not a supported LinkedIn URL.
    """
    if not raw_url or not str(raw_url).strip():
        raise ValueError("LinkedIn URL is required.")

    candidate = str(raw_url).strip()
    if candidate.startswith("www."):
        candidate = f"https://{candidate}"
    elif candidate.startswith("linkedin.com/"):
        candidate = f"https://www.{candidate}"
    elif candidate.startswith("in/"):
        candidate = f"https://www.linkedin.com/{candidate}"
    elif "://" not in candidate and "/" not in candidate and re.match(r"^[A-Za-z0-9\-_%]+$", candidate):
        candidate = f"https://www.linkedin.com/in/{candidate}/"

    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme in '{raw_url}'.")

    host = parsed.netloc.lower().split(":")[0]
    if host.endswith(".linkedin.com"):
        host = "www.linkedin.com"
    if host not in ALLOWED_LINKEDIN_HOSTS:
        raise ValueError(f"Not a LinkedIn URL: '{raw_url}'.")

    path = re.sub(r"/{2,}", "/", parsed.path).rstrip("/")
    if not PROFILE_PATH_RE.match(path + "/"):
        raise ValueError(
            f"Expected a LinkedIn profile (/in/...) or thread (/messaging/thread/...) URL, got '{raw_url}'."
        )

    return f"https://www.linkedin.com{path}/"


def check_daily_limit(sent_today: int, daily_limit: int) -> tuple[bool, int]:
    """Return (can_send, remaining_quota). A daily_limit of 0 means unlimited."""
    if daily_limit <= 0:
        return True, -1
    remaining = max(0, daily_limit - sent_today)
    return remaining > 0, remaining


def random_delay_seconds(min_seconds: int, max_seconds: int) -> float:
    """Choose a human-like randomized delay between sends."""
    low = max(0.0, float(min_seconds))
    high = max(low, float(max_seconds))
    if high == 0.0:
        return 0.0
    return round(random.uniform(low, high), 2)


def sanitize_message_text(text: str) -> str:
    """Normalize line endings and whitespace without altering message content."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    cleaned = "\n".join(lines).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def validate_message_length(text: str, max_length: int = MAX_LINKEDIN_MESSAGE_LENGTH) -> tuple[bool, str | None]:
    """Ensure the rendered message is non-empty and within LinkedIn limits."""
    if not text.strip():
        return False, "Message is empty."
    if len(text) > max_length:
        return False, f"Message length ({len(text)}) exceeds LinkedIn limit ({max_length})."
    return True, None
