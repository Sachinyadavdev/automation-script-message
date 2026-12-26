"""Application configuration management."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"

VALID_MODES = ("dry_run", "assisted", "playwright")
VALID_RESUME_ATTACH_MODES = ("attach", "link", "both")


@dataclass
class AppConfig:
    """Runtime settings for the referral messaging tool."""

    mode: str = "dry_run"
    daily_limit: int = 15
    connection_daily_limit: int = 15
    connection_min_delay_seconds: int = 10
    connection_max_delay_seconds: int = 22
    connection_send_note: bool = False
    connection_note_template: str = ""
    min_delay_seconds: int = 35
    max_delay_seconds: int = 85
    headless: bool = False
    confirm_before_send: bool = True
    draft_only: bool = False
    prefer_custom_message: bool = True
    send_resume_with_message: bool = False
    default_resume_id: int | None = None
    resume_attach_mode: str = "attach"
    db_path: str = "data/referrals.db"
    profile_dir: str = "data/browser_profile"
    screenshots_dir: str = "data/debug_screenshots"
    host: str = "127.0.0.1"
    port: int = 8765

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"Invalid mode '{self.mode}'. Expected one of {VALID_MODES}.")
        if self.resume_attach_mode not in VALID_RESUME_ATTACH_MODES:
            raise ValueError(
                f"Invalid resume_attach_mode '{self.resume_attach_mode}'. Expected one of {VALID_RESUME_ATTACH_MODES}."
            )
        if self.default_resume_id in ("", 0, "0"):
            self.default_resume_id = None
        elif self.default_resume_id is not None:
            self.default_resume_id = int(self.default_resume_id)
        self.daily_limit = max(0, int(self.daily_limit))
        self.connection_daily_limit = max(0, int(self.connection_daily_limit))
        self.connection_min_delay_seconds = max(0, int(self.connection_min_delay_seconds))
        self.connection_max_delay_seconds = max(
            self.connection_min_delay_seconds, int(self.connection_max_delay_seconds)
        )
        self.min_delay_seconds = max(0, int(self.min_delay_seconds))
        self.max_delay_seconds = max(self.min_delay_seconds, int(self.max_delay_seconds))
        self.port = int(self.port)

    def resolve_path(self, raw_path: str, base_dir: Path | None = None) -> Path:
        path = Path(raw_path)
        if path.is_absolute():
            return path
        return (base_dir or PROJECT_ROOT) / path

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_config(config_path: Path | str | None = None) -> AppConfig:
    """Load configuration from JSON file, falling back to safe defaults."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        return AppConfig()

    raw = json.loads(path.read_text(encoding="utf-8"))
    allowed = {f.name for f in fields(AppConfig)}
    filtered = {k: v for k, v in raw.items() if k in allowed}
    return AppConfig(**filtered)


def save_config(config: AppConfig, config_path: Path | str | None = None) -> Path:
    """Persist configuration to disk."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config.to_dict(), indent=2) + "\n", encoding="utf-8")
    return path
