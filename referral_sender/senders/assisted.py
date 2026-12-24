"""Assisted human-in-the-loop sender: copies message to clipboard and opens LinkedIn profile."""

from __future__ import annotations

import platform
import shutil
import subprocess
import webbrowser
from typing import Any

from .base import ConfirmCallback, SendResult


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    """Copy text to the system clipboard using pyperclip or native OS utilities."""
    try:
        import pyperclip  # type: ignore[import-untyped]

        pyperclip.copy(text)
        return True, "pyperclip"
    except Exception:
        pass

    system = platform.system()
    try:
        if system == "Windows":
            # PowerShell Set-Clipboard preserves Unicode cleanly (unlike clip.exe)
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                input=text,
                text=True,
                encoding="utf-8",
                check=False,
                capture_output=True,
            )
            if proc.returncode == 0:
                return True, "powershell"
            if shutil.which("clip"):
                subprocess.run(["clip"], input=text.encode("utf-16le"), check=True)
                return True, "clip"
        elif system == "Darwin" and shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
            return True, "pbcopy"
        elif shutil.which("xclip"):
            subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"), check=True)
            return True, "xclip"
        elif shutil.which("wl-copy"):
            subprocess.run(["wl-copy"], input=text.encode("utf-8"), check=True)
            return True, "wl-copy"
    except Exception as exc:
        return False, f"clipboard error: {exc}"

    return False, "no clipboard backend available"


class AssistedSender:
    """Opens each connection's LinkedIn page with the message copied for manual send."""

    mode = "assisted"

    def __init__(self, confirm_callback: ConfirmCallback | None = None, open_browser: bool = True) -> None:
        self.confirm_callback = confirm_callback
        self.open_browser = open_browser

    def start(self) -> None:
        return None

    def send(self, contact: dict[str, Any], message: str) -> SendResult:
        copied, backend = copy_to_clipboard(message)
        if self.open_browser:
            webbrowser.open(contact["profile_url"], new=2)

        copy_note = f"Copied to clipboard ({backend})" if copied else f"Could not copy ({backend})"

        if self.confirm_callback is None:
            return SendResult(status="drafted", details=f"{copy_note}; opened profile in browser.")

        decision = self.confirm_callback(contact, message)
        if decision == "send":
            return SendResult(status="sent", details=f"Marked sent manually. {copy_note}.")
        if decision == "draft":
            return SendResult(status="drafted", details=f"Saved as drafted. {copy_note}.")
        if decision == "quit":
            return SendResult(status="quit", details="Stopped by user.")
        return SendResult(status="skipped", details=f"Skipped by user. {copy_note}.")

    def close(self) -> None:
        return None
