"""Local HTTP server + JSON REST API for the LinkedIn referral dashboard."""

from __future__ import annotations

import base64
import csv
import io
import json
import mimetypes
import re
import threading
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .analytics import build_dashboard_analytics
from .config import PROJECT_ROOT, AppConfig, save_config
from .database import DEFAULT_FLAGS, Database
from .easy_apply import EasyApplyController, normalize_linkedin_job_url
from .importer import import_bytes, import_file, map_row_to_contact, parse_csv_text, parse_xlsx_bytes
from .network_insights import NetworkInsightsController, NetworkInsightsDB
from .runner import (
    OutreachRunner,
    append_resume_link_if_needed,
    build_resume_placeholder_context,
    resolve_outreach_resume,
)
from .session_manager import (
    clear_session_profile,
    interactive_login_and_save,
    read_session_profile,
    verify_session_live,
)
from .sync_service import sync_databases, sync_single_profile
from .safety import normalize_linkedin_url
from .senders.assisted import copy_to_clipboard
from .senders.playwright_connector import ConnectionRequestRunner, DEFAULT_DISCOVERY_URL, DiscoveryRunner
from .senders.playwright_sender import is_playwright_available, open_login_session
from .templating import extract_placeholders, has_unresolved_placeholders, resolve_message_for_contact

STATIC_DIR = PROJECT_ROOT / "static"
SAMPLES_DIR = PROJECT_ROOT / "samples"
MAX_REQUEST_BYTES = 15 * 1024 * 1024

CONTACT_ID_RE = re.compile(r"^/api/contacts/(\d+)$")
CONTACT_ACTION_RE = re.compile(r"^/api/contacts/(\d+)/(preview|copy|open)$")
CONNECTION_ID_RE = re.compile(r"^/api/connections/(\d+)$")
CONNECTION_QUEUE_REF_RE = re.compile(r"^/api/connections/(\d+)/queue-referral$")
INSIGHTS_PERSON_ID_RE = re.compile(r"^/api/insights/people/(\d+)$")
INSIGHTS_FETCH_ONE_RE = re.compile(r"^/api/insights/people/(\d+)/fetch$")
FLAG_ID_RE = re.compile(r"^/api/flags/(\d+)$")
TEMPLATE_ID_RE = re.compile(r"^/api/templates/(\d+)$")
TEMPLATE_ACTION_RE = re.compile(r"^/api/templates/(\d+)/(mark|copy)$")
RESUME_ID_RE = re.compile(r"^/api/resumes/(\d+)$")
RESUME_ACTION_RE = re.compile(r"^/api/resumes/(\d+)/(mark|file)$")
RECRUITER_ID_RE = re.compile(r"^/api/recruiters/(\d+)$")
RECRUITER_ACTION_RE = re.compile(r"^/api/recruiters/(\d+)/(send|mark-success)$")
JOB_ID_RE = re.compile(r"^/api/jobs/(\d+)$")

ALLOWED_RESUME_EXTENSIONS = {".pdf", ".doc", ".docx", ".txt", ".rtf"}
MAX_RESUME_BYTES = 10 * 1024 * 1024


def _save_resume_upload(resumes_dir: Path, filename: str, content_b64: str) -> tuple[str, str]:
    """Validate and save a resume file safely under resumes_dir. Returns (rel_file_name, original_name)."""
    orig = Path(str(filename or "resume.pdf")).name.strip() or "resume.pdf"
    ext = Path(orig).suffix.lower()
    if ext not in ALLOWED_RESUME_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_RESUME_EXTENSIONS))
        raise ValueError(f"Unsupported resume file type '{ext or 'none'}'. Allowed: {allowed}")
    raw = base64.b64decode(content_b64)
    if len(raw) > MAX_RESUME_BYTES:
        raise ValueError("Resume file exceeds 10 MB limit.")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(orig).stem).strip("._") or "resume"
    stored_name = f"{uuid.uuid4().hex[:12]}_{safe_stem[:60]}{ext}"
    resumes_dir.mkdir(parents=True, exist_ok=True)
    target = (resumes_dir / stored_name).resolve()
    if not str(target).startswith(str(resumes_dir.resolve())):
        raise ValueError("Invalid resume file path.")
    target.write_bytes(raw)
    return stored_name, orig


def _safe_external_url(raw_url: str) -> str:
    val = str(raw_url or "").strip()
    if not val:
        return ""
    if not val.lower().startswith(("https://", "http://")):
        raise ValueError("Resume link must start with https:// or http://")
    return val


def _recruiters_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    columns = [
        "id",
        "full_name",
        "role_title",
        "company",
        "email",
        "phone",
        "linkedin_url",
        "location",
        "status",
        "template_name",
        "resume_name",
        "last_contacted_at",
        "notes",
        "created_at",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


class RunController:
    """Coordinates a single background OutreachRunner with optional user confirmation."""

    def __init__(self, db: Database, config: AppConfig) -> None:
        self.db = db
        self.config = config
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._confirm_event = threading.Event()
        self._confirm_decision: str = "skip"
        self.running = False
        self.mode = config.mode
        self.total = 0
        self.processed = 0
        self.events: list[dict[str, Any]] = []
        self.summary: dict[str, Any] | None = None
        self.pending_confirmation: dict[str, Any] | None = None
        self.last_error = ""
        self.login_window_open = False

    def _on_event(self, payload: dict[str, Any]) -> None:
        with self._lock:
            etype = payload.get("type")
            if etype == "start":
                self.total = int(payload.get("total", 0))
            elif etype == "contact_result":
                self.processed += 1
            elif etype == "error":
                self.last_error = str(payload.get("message", ""))
            elif etype == "done":
                self.summary = payload.get("summary")
                self.pending_confirmation = None
            self.events.append(payload)
            if len(self.events) > 200:
                self.events = self.events[-200:]

    def _confirm_callback(self, contact: dict[str, Any], message: str) -> str:
        resume_row, resume_file_path, resume_link = resolve_outreach_resume(self.db, self.config)
        resume_label = ""
        if resume_row is not None:
            mode = self.config.resume_attach_mode
            if mode in ("attach", "both") and resume_file_path is not None:
                resume_label = f"{resume_row['name']} (file attached: {resume_row.get('file_name') or resume_file_path.name})"
            elif mode in ("link", "both") and resume_link:
                resume_label = f"{resume_row['name']} (link included)"
        with self._lock:
            self._confirm_event.clear()
            self._confirm_decision = "skip"
            self.pending_confirmation = {
                "contact_id": contact["id"],
                "full_name": contact["full_name"],
                "company": contact["company"],
                "position": contact["position"],
                "profile_url": contact["profile_url"],
                "message": message,
                "resume_label": resume_label,
            }

        while not self._stop_event.is_set():
            if self._confirm_event.wait(timeout=0.5):
                with self._lock:
                    self.pending_confirmation = None
                    return self._confirm_decision

        with self._lock:
            self.pending_confirmation = None
        return "quit"

    def submit_confirmation(self, decision: str) -> bool:
        if decision not in ("send", "draft", "skip", "quit"):
            raise ValueError("Decision must be one of: send, draft, skip, quit.")
        with self._lock:
            if self.pending_confirmation is None:
                return False
            self._confirm_decision = decision
            self._confirm_event.set()
            return True

    def start_run(
        self,
        mode: str | None = None,
        contact_ids: list[int] | None = None,
        limit: int | None = None,
        template_override: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self.running:
                raise RuntimeError("A batch run is already in progress.")
            run_config = AppConfig(**self.config.to_dict())
            if mode:
                run_config.mode = mode
                run_config.__post_init__()
            if run_config.mode == "assisted":
                # Assisted batches are driven interactively per contact in the dashboard UI.
                raise RuntimeError("Use the Assisted Queue buttons on each contact row for interactive assisted sending.")

            self._stop_event.clear()
            self.running = True
            self.mode = run_config.mode
            self.total = 0
            self.processed = 0
            self.events = []
            self.summary = None
            self.pending_confirmation = None
            self.last_error = ""

        def _worker() -> None:
            try:
                runner = OutreachRunner(
                    db=self.db,
                    config=run_config,
                    confirm_callback=self._confirm_callback,
                    event_callback=self._on_event,
                    stop_event=self._stop_event,
                )
                runner.run(contact_ids=contact_ids, limit=limit, template_override=template_override)
            except Exception as exc:
                self._on_event({"type": "error", "message": str(exc)})
            finally:
                with self._lock:
                    self.running = False
                    self.pending_confirmation = None

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        return self.status()

    def start_connection_run(
        self,
        req_ids: list[int] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self.running:
                raise RuntimeError("A batch run is already in progress.")
            run_config = AppConfig(**self.config.to_dict())
            self._stop_event.clear()
            self.running = True
            self.mode = "connect"
            self.total = 0
            self.processed = 0
            self.events = []
            self.summary = None
            self.pending_confirmation = None
            self.last_error = ""

        def _worker() -> None:
            try:
                runner = ConnectionRequestRunner(
                    db=self.db,
                    config=run_config,
                    confirm_callback=self._confirm_callback,
                    event_callback=self._on_event,
                    stop_event=self._stop_event,
                )
                runner.run(req_ids=req_ids, limit=limit)
            except Exception as exc:
                self._on_event({"type": "error", "message": str(exc)})
            finally:
                with self._lock:
                    self.running = False
                    self.pending_confirmation = None

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        return self.status()

    def start_discovery_run(
        self,
        source_url: str | None = None,
        max_profiles: int = 25,
        max_scrolls: int = 10,
        send_after_scrape: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self.running:
                raise RuntimeError("A batch run is already in progress.")
            run_config = AppConfig(**self.config.to_dict())
            self._stop_event.clear()
            self.running = True
            self.mode = "discover"
            self.total = int(max_profiles)
            self.processed = 0
            self.events = []
            self.summary = None
            self.pending_confirmation = None
            self.last_error = ""

        def _worker() -> None:
            try:
                runner = DiscoveryRunner(
                    db=self.db,
                    config=run_config,
                    confirm_callback=self._confirm_callback,
                    event_callback=self._on_event,
                    stop_event=self._stop_event,
                )
                runner.run(
                    source_url=source_url or DEFAULT_DISCOVERY_URL,
                    max_profiles=int(max_profiles),
                    max_scrolls=int(max_scrolls),
                    send_after_scrape=bool(send_after_scrape),
                )
            except Exception as exc:
                self._on_event({"type": "error", "message": str(exc)})
            finally:
                with self._lock:
                    self.running = False
                    self.pending_confirmation = None

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        return self.status()

    def stop_run(self) -> None:
        self._stop_event.set()
        self._confirm_event.set()

    def launch_login_window(self) -> bool:
        with self._lock:
            if self.login_window_open:
                return False
            self.login_window_open = True

        def _login_worker() -> None:
            try:
                close_evt = threading.Event()
                open_login_session(
                    self.config.resolve_path(self.config.profile_dir),
                    wait_callback=lambda: close_evt.wait(timeout=300),
                )
            except Exception as exc:
                self.db.log_event(mode="playwright", status="failed", details=f"Login window error: {exc}")
            finally:
                with self._lock:
                    self.login_window_open = False

        threading.Thread(target=_login_worker, daemon=True).start()
        return True

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "mode": self.mode,
                "total": self.total,
                "processed": self.processed,
                "events": self.events[-50:],
                "summary": self.summary,
                "pending_confirmation": self.pending_confirmation,
                "last_error": self.last_error,
                "login_window_open": self.login_window_open,
            }


class SessionController:
    """Coordinates LinkedIn login, live session check, and logout safely."""

    def __init__(
        self,
        config: AppConfig,
        insights_db: NetworkInsightsDB | None = None,
        is_busy_fn=None,
    ) -> None:
        self.config = config
        self.insights_db = insights_db
        self._is_busy_fn = is_busy_fn or (lambda: False)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.busy = False
        self.busy_action = ""
        self.busy_message = ""
        self.last_error = ""

    def _current_profile(self) -> dict[str, Any]:
        profile_dir = self.config.resolve_path(self.config.profile_dir)
        data = read_session_profile(profile_dir)
        # Seed display info from existing Network Insights snapshot if session metadata hasn't been written yet
        if not data.get("full_name") and not data.get("profile_url") and self.insights_db is not None:
            if data.get("has_saved_profile"):
                snap = self.insights_db.get_snapshot()
                if snap and (snap.get("full_name") or snap.get("profile_url")):
                    data["logged_in"] = True
                    data["full_name"] = snap.get("full_name") or ""
                    data["headline"] = snap.get("headline") or ""
                    data["profile_url"] = snap.get("profile_url") or ""
                    data["checked_at"] = snap.get("synced_at") or ""
        return data

    def status(self) -> dict[str, Any]:
        with self._lock:
            base = self._current_profile()
            base.update(
                {
                    "busy": self.busy,
                    "busy_action": self.busy_action,
                    "busy_message": self.busy_message,
                    "last_error": self.last_error,
                }
            )
            return base

    def start_login(self) -> dict[str, Any]:
        if not is_playwright_available():
            raise ValueError("Playwright is not installed. Run: pip install playwright && playwright install chromium")
        if self._is_busy_fn():
            raise RuntimeError("Stop the running Playwright batch before starting a new login.")
        with self._lock:
            if self.busy:
                return self.status()
            self._stop_event.clear()
            self.busy = True
            self.busy_action = "login"
            self.busy_message = "Opening LinkedIn login window…"
            self.last_error = ""

        def _worker() -> None:
            profile_dir = self.config.resolve_path(self.config.profile_dir)
            try:
                def _on_status(msg: str) -> None:
                    with self._lock:
                        self.busy_message = msg

                result = interactive_login_and_save(profile_dir, stop_event=self._stop_event, on_status=_on_status)
                if result.get("logged_in") and self.insights_db is not None:
                    self.insights_db.save_snapshot(
                        {
                            "full_name": result.get("full_name", ""),
                            "headline": result.get("headline", ""),
                            "profile_url": result.get("profile_url", ""),
                        }
                    )
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                with self._lock:
                    self.busy = False
                    self.busy_action = ""
                    self.busy_message = ""

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

    def start_check(self) -> dict[str, Any]:
        if not is_playwright_available():
            raise ValueError("Playwright is not installed. Run: pip install playwright && playwright install chromium")
        if self._is_busy_fn():
            raise RuntimeError("Stop the running Playwright batch before checking the session.")
        with self._lock:
            if self.busy:
                return self.status()
            self.busy = True
            self.busy_action = "check"
            self.busy_message = "Verifying active LinkedIn session…"
            self.last_error = ""

        def _worker() -> None:
            profile_dir = self.config.resolve_path(self.config.profile_dir)
            try:
                result = verify_session_live(profile_dir, headless=True)
                if result.get("logged_in") and self.insights_db is not None:
                    self.insights_db.save_snapshot(
                        {
                            "full_name": result.get("full_name", ""),
                            "headline": result.get("headline", ""),
                            "profile_url": result.get("profile_url", ""),
                        }
                    )
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                with self._lock:
                    self.busy = False
                    self.busy_action = ""
                    self.busy_message = ""

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

    def logout(self) -> dict[str, Any]:
        if self._is_busy_fn():
            raise RuntimeError("Stop any running Playwright batch before logging out.")
        self._stop_event.set()
        with self._lock:
            self.busy = False
            self.busy_action = ""
            self.busy_message = ""
            self.last_error = ""
        profile_dir = self.config.resolve_path(self.config.profile_dir)
        clear_session_profile(profile_dir)
        return self.status()


class AppContext:
    def __init__(self, db: Database, config: AppConfig, config_path: Path | None = None) -> None:
        self.db = db
        self.config = config
        self.config_path = config_path
        self.runner = RunController(db, config)
        insights_path = config.resolve_path(config.db_path).parent / "network_insights.db"
        self.insights_db = NetworkInsightsDB(insights_path)
        self.insights = NetworkInsightsController(
            self.insights_db,
            config,
            is_other_runner_busy=lambda: self.runner.running or self.easy_apply.running,
            on_profile_updated=lambda url: sync_single_profile(self.db, self.insights_db, url),
            on_follow_updated=lambda url, st: self.db.set_follow_by_url(url, st),
        )
        self.easy_apply = EasyApplyController(
            db,
            config,
            is_other_runner_busy=lambda: self.runner.running or self.insights.running,
        )
        self.session = SessionController(
            config,
            insights_db=self.insights_db,
            is_busy_fn=lambda: self.runner.running or self.insights.running or self.easy_apply.running,
        )
        self._ensure_default_template()

    def _ensure_default_template(self) -> None:
        if self.db.get_active_template() is None:
            sample_tpl = SAMPLES_DIR / "referral_message.txt"
            body = (
                sample_tpl.read_text(encoding="utf-8")
                if sample_tpl.exists()
                else "Hi {first_name},\n\nI'd love to connect about the {target_role|Software Engineer} role at {company}."
            )
            self.db.save_template("Default Referral Draft", body, make_active=True)


def _contacts_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    columns = [
        "id",
        "full_name",
        "first_name",
        "last_name",
        "company",
        "position",
        "target_role",
        "job_link",
        "profile_url",
        "email",
        "status",
        "is_flagged",
        "flag_reason",
        "follow_status",
        "message_source",
        "attempts",
        "sent_at",
        "last_error",
        "rendered_message",
    ]
    with io.StringIO() as buf:
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue().encode("utf-8-sig")


def _connection_requests_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    columns = [
        "id",
        "full_name",
        "first_name",
        "last_name",
        "company",
        "position",
        "profile_url",
        "note",
        "status",
        "is_flagged",
        "flag_reason",
        "follow_status",
        "accepted_at",
        "referral_status",
        "referral_sent_at",
        "attempts",
        "sent_at",
        "last_error",
        "created_at",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _make_handler(ctx: AppContext):
    class ReferralRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep terminal output quiet

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, message: str, status: int = HTTPStatus.BAD_REQUEST) -> None:
            self._send_json({"error": message}, status=status)

        def _read_json(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
            if length > MAX_REQUEST_BYTES:
                raise ValueError("Request body exceeds maximum size limit (15 MB).")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _serve_static(self, rel_path: str) -> None:
            safe_rel = rel_path.lstrip("/") or "index.html"
            if safe_rel == "":
                safe_rel = "index.html"
            target = (STATIC_DIR / safe_rel).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_error_json("Not found", status=HTTPStatus.NOT_FOUND)
                return
            content = target.read_bytes()
            mime_type, _ = mimetypes.guess_type(str(target))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime_type or 'application/octet-stream'}")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            try:
                if path == "/api/dashboard":
                    days = min(60, max(7, int(query.get("days", ["14"])[0])))
                    self._send_json(build_dashboard_analytics(ctx.db, ctx.insights_db, ctx.config, days=days))
                    return

                if path == "/api/state":
                    tpl = ctx.db.get_active_template()
                    tpl_body = tpl["body"] if tpl else ""
                    self._send_json(
                        {
                            "stats": ctx.db.get_stats(),
                            "connection_stats": ctx.db.get_connection_stats(),
                            "config": ctx.config.to_dict(),
                            "template": tpl,
                            "placeholders": extract_placeholders(tpl_body),
                            "playwright_available": is_playwright_available(),
                            "run": ctx.runner.status(),
                        }
                    )
                    return

                if path == "/api/contacts":
                    status_filter = query.get("status", ["all"])[0]
                    search = query.get("search", [""])[0]
                    flagged_only = query.get("flagged_only", ["0"])[0] == "1"
                    page = max(1, int(query.get("page", ["1"])[0]))
                    page_size = min(500, max(1, int(query.get("page_size", ["50"])[0])))
                    offset = (page - 1) * page_size

                    total_matching = ctx.db.count_contacts(
                        status=status_filter, search=search, flagged_only=flagged_only
                    )
                    total_pages = max(1, (total_matching + page_size - 1) // page_size)
                    if page > total_pages:
                        page = total_pages
                        offset = (page - 1) * page_size

                    contacts = ctx.db.list_contacts(
                        status=status_filter,
                        search=search,
                        limit=page_size,
                        offset=offset,
                        flagged_only=flagged_only,
                    )
                    tpl = ctx.db.get_active_template()
                    tpl_body = tpl["body"] if tpl else ""
                    resume_row, _, resume_link = resolve_outreach_resume(ctx.db, ctx.config)
                    extra_ctx: dict[str, str] = build_resume_placeholder_context(ctx.db, ctx.config)
                    for contact in contacts:
                        rendered = resolve_message_for_contact(
                            contact,
                            tpl_body,
                            prefer_custom_message=ctx.config.prefer_custom_message,
                            extra_context=extra_ctx,
                        )
                        if resume_row is not None and resume_link:
                            rendered.text = append_resume_link_if_needed(
                                rendered.text, resume_link, ctx.config.resume_attach_mode
                            )
                        unresolved = has_unresolved_placeholders(rendered.text)
                        contact["preview_message"] = rendered.text
                        contact["preview_source"] = rendered.source
                        contact["preview_missing"] = rendered.missing_keys
                        contact["preview_valid"] = rendered.is_valid and not unresolved
                    self._send_json(
                        {
                            "contacts": contacts,
                            "total": total_matching,
                            "page": page,
                            "page_size": page_size,
                            "total_pages": total_pages,
                        }
                    )
                    return

                if path == "/api/template":
                    self._send_json({"template": ctx.db.get_active_template(), "templates": ctx.db.list_templates()})
                    return

                if path == "/api/run/status":
                    self._send_json(ctx.runner.status())
                    return

                if path == "/api/logs":
                    limit = min(500, max(10, int(query.get("limit", ["100"])[0])))
                    self._send_json({"logs": ctx.db.list_logs(limit=limit)})
                    return

                if path == "/api/connections":
                    status_filter = query.get("status", ["all"])[0]
                    search = query.get("search", [""])[0]
                    flagged_only = query.get("flagged_only", ["0"])[0] == "1"
                    page = max(1, int(query.get("page", ["1"])[0]))
                    page_size = min(500, max(1, int(query.get("page_size", ["50"])[0])))
                    offset = (page - 1) * page_size

                    total_matching = ctx.db.count_connection_requests(
                        status=status_filter, search=search, flagged_only=flagged_only
                    )
                    total_pages = max(1, (total_matching + page_size - 1) // page_size)
                    if page > total_pages:
                        page = total_pages
                        offset = (page - 1) * page_size

                    analytics = ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit)
                    items = ctx.db.list_connection_requests(
                        status=status_filter,
                        search=search,
                        limit=page_size,
                        offset=offset,
                        flagged_only=flagged_only,
                    )
                    self._send_json(
                        {
                            "requests": items,
                            "stats": analytics,
                            "analytics": analytics,
                            "total": total_matching,
                            "page": page,
                            "page_size": page_size,
                            "total_pages": total_pages,
                        }
                    )
                    return

                if path == "/api/connections/analytics":
                    analytics = ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit)
                    self._send_json({"analytics": analytics})
                    return

                if path == "/api/connections/export":
                    rows = ctx.db.list_connection_requests(limit=100000)
                    data = _connection_requests_to_csv_bytes(rows)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="connection_requests_log.csv"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/api/session":
                    self._send_json({"session": ctx.session.status()})
                    return

                if path == "/api/insights/state":
                    self._send_json(
                        {
                            "stats": ctx.insights_db.get_stats(),
                            "job": ctx.insights.status(),
                        }
                    )
                    return

                if path == "/api/insights/people":
                    relation = query.get("relation", ["all"])[0]
                    search = query.get("search", [""])[0]
                    has_email = query.get("has_email", ["0"])[0] == "1"
                    has_phone = query.get("has_phone", ["0"])[0] == "1"
                    flagged_only = query.get("flagged_only", ["0"])[0] == "1"
                    page = max(1, int(query.get("page", ["1"])[0]))
                    page_size = min(500, max(1, int(query.get("page_size", ["50"])[0])))
                    offset = (page - 1) * page_size
                    total = ctx.insights_db.count_people(relation, search, has_email, has_phone, flagged_only)
                    total_pages = max(1, (total + page_size - 1) // page_size)
                    if page > total_pages:
                        page = total_pages
                        offset = (page - 1) * page_size
                    people = ctx.insights_db.list_people(
                        relation, search, has_email, has_phone, page_size, offset, flagged_only
                    )
                    self._send_json(
                        {
                            "people": people,
                            "stats": ctx.insights_db.get_stats(),
                            "total": total,
                            "page": page,
                            "page_size": page_size,
                            "total_pages": total_pages,
                        }
                    )
                    return

                if path == "/api/insights/export":
                    relation = query.get("relation", ["all"])[0]
                    data = ctx.insights_db.export_csv_bytes(relation=relation)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="network_{relation}_contacts.csv"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/api/flags":
                    self._send_json(
                        {
                            "defaults": list(DEFAULT_FLAGS),
                            "flags": ctx.db.list_custom_flags(),
                        }
                    )
                    return

                if path == "/api/templates":
                    category = query.get("category", ["all"])[0]
                    self._send_json(
                        {
                            "templates": ctx.db.list_templates(category=category),
                            "active": ctx.db.get_active_template(),
                        }
                    )
                    return

                if path == "/api/resumes":
                    self._send_json({"resumes": ctx.db.list_resumes()})
                    return

                res_act_match = RESUME_ACTION_RE.match(path)
                if res_act_match and res_act_match.group(2) == "file":
                    rid = int(res_act_match.group(1))
                    resume = ctx.db.get_resume(rid)
                    if not resume or not resume.get("file_path"):
                        self._send_error_json("No uploaded file for this resume.", status=HTTPStatus.NOT_FOUND)
                        return
                    resumes_dir = (ctx.db.db_path.parent / "resumes").resolve()
                    target = (resumes_dir / Path(resume["file_path"]).name).resolve()
                    if not str(target).startswith(str(resumes_dir)) or not target.is_file():
                        self._send_error_json("Resume file not found on disk.", status=HTTPStatus.NOT_FOUND)
                        return
                    content = target.read_bytes()
                    mime_type, _ = mimetypes.guess_type(str(target))
                    dl_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", resume.get("file_name") or target.name)
                    disposition = "inline" if target.suffix.lower() in (".pdf", ".txt") else "attachment"
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime_type or "application/octet-stream")
                    self.send_header("Content-Disposition", f'{disposition}; filename="{dl_name}"')
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return

                if path == "/api/recruiters":
                    status_filter = query.get("status", ["all"])[0]
                    search = query.get("search", [""])[0]
                    self._send_json(
                        {
                            "recruiters": ctx.db.list_recruiters(status=status_filter, search=search),
                            "stats": ctx.db.get_recruiter_stats(),
                        }
                    )
                    return

                if path == "/api/recruiters/export":
                    rows = ctx.db.list_recruiters()
                    data = _recruiters_to_csv_bytes(rows)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="hr_recruiters.csv"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/api/jobs/state":
                    self._send_json(
                        {
                            "stats": ctx.easy_apply.store.get_stats(),
                            "settings": ctx.easy_apply.store.get_settings(),
                            "job_run": ctx.easy_apply.status(),
                            "resumes": ctx.db.list_resumes(),
                            "playwright_available": is_playwright_available(),
                        }
                    )
                    return

                if path == "/api/jobs":
                    status_filter = query.get("status", ["all"])[0]
                    search = query.get("search", [""])[0]
                    page = max(1, int(query.get("page", ["1"])[0]))
                    page_size = min(200, max(1, int(query.get("page_size", ["50"])[0])))
                    offset = (page - 1) * page_size
                    total = ctx.easy_apply.store.count_jobs(status=status_filter, search=search)
                    total_pages = max(1, (total + page_size - 1) // page_size)
                    if page > total_pages:
                        page = total_pages
                        offset = (page - 1) * page_size
                    jobs = ctx.easy_apply.store.list_jobs(
                        status=status_filter,
                        search=search,
                        limit=page_size,
                        offset=offset,
                    )
                    self._send_json(
                        {
                            "jobs": jobs,
                            "stats": ctx.easy_apply.store.get_stats(),
                            "total": total,
                            "page": page,
                            "page_size": page_size,
                            "total_pages": total_pages,
                        }
                    )
                    return

                if path == "/api/jobs/export":
                    data = ctx.easy_apply.store.export_csv_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="easy_apply_jobs.csv"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/api/export":
                    rows = ctx.db.list_contacts(limit=100000)
                    data = _contacts_to_csv_bytes(rows)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="referral_outreach_report.csv"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path.startswith("/api/"):
                    self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)
                    return

                self._serve_static(path)
            except Exception as exc:
                self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                if path == "/api/contacts":
                    body = self._read_json()
                    url = normalize_linkedin_url(body.get("profile_url"))
                    payload = {
                        "profile_url": url,
                        "first_name": body.get("first_name", ""),
                        "last_name": body.get("last_name", ""),
                        "full_name": body.get("full_name", ""),
                        "company": body.get("company", ""),
                        "position": body.get("position", ""),
                        "target_role": body.get("target_role", ""),
                        "job_link": body.get("job_link", ""),
                        "email": body.get("email", ""),
                        "custom_note": body.get("custom_note", ""),
                        "custom_message": body.get("custom_message", ""),
                    }
                    outcome, cid = ctx.db.upsert_contact(payload, overwrite_sent=False)
                    self._send_json(
                        {"outcome": outcome, "contact": ctx.db.get_contact(cid)},
                        status=HTTPStatus.CREATED,
                    )
                    return

                if path == "/api/contacts/reset":
                    body = self._read_json()
                    from_status = body.get("from_status", "failed")
                    count = ctx.db.reset_statuses(from_status=from_status)
                    self._send_json({"reset": count})
                    return

                action_match = CONTACT_ACTION_RE.match(path)
                if action_match:
                    cid = int(action_match.group(1))
                    action = action_match.group(2)
                    contact = ctx.db.get_contact(cid)
                    if not contact:
                        self._send_error_json("Contact not found", status=HTTPStatus.NOT_FOUND)
                        return
                    body = self._read_json()
                    tpl_body = body.get("template")
                    if tpl_body is None:
                        active = ctx.db.get_active_template()
                        tpl_body = active["body"] if active else ""
                    resume_row, _, resume_link = resolve_outreach_resume(ctx.db, ctx.config)
                    extra_ctx: dict[str, str] = build_resume_placeholder_context(ctx.db, ctx.config)
                    rendered = resolve_message_for_contact(
                        contact,
                        tpl_body,
                        prefer_custom_message=ctx.config.prefer_custom_message,
                        extra_context=extra_ctx,
                    )
                    if resume_row is not None and resume_link:
                        rendered.text = append_resume_link_if_needed(
                            rendered.text, resume_link, ctx.config.resume_attach_mode
                        )
                    resume_file_url = (
                        f"/api/resumes/{resume_row['id']}/file"
                        if resume_row is not None and resume_row.get("file_path")
                        else ""
                    )
                    if action == "preview":
                        self._send_json(
                            {
                                "message": rendered.text,
                                "source": rendered.source,
                                "missing_keys": rendered.missing_keys,
                                "valid": rendered.is_valid and not has_unresolved_placeholders(rendered.text),
                                "resume_name": resume_row["name"] if resume_row else "",
                                "resume_file_url": resume_file_url,
                                "resume_attach_mode": ctx.config.resume_attach_mode if resume_row else "",
                            }
                        )
                        return
                    copied, backend = copy_to_clipboard(rendered.text)
                    opened = False
                    if action == "open":
                        opened = bool(webbrowser.open(contact["profile_url"], new=2))
                        ctx.db.update_contact(
                            cid,
                            {"rendered_message": rendered.text, "message_source": rendered.source},
                        )
                    self._send_json(
                        {
                            "copied": copied,
                            "clipboard_backend": backend,
                            "opened": opened,
                            "message": rendered.text,
                            "source": rendered.source,
                            "missing_keys": rendered.missing_keys,
                            "resume_name": resume_row["name"] if resume_row else "",
                            "resume_file_url": resume_file_url,
                            "resume_attach_mode": ctx.config.resume_attach_mode if resume_row else "",
                        }
                    )
                    return

                if path == "/api/import":
                    body = self._read_json()
                    filename = str(body.get("filename") or "contacts.csv")
                    overwrite_sent = bool(body.get("overwrite_sent", False))
                    if body.get("content_b64"):
                        raw = base64.b64decode(body["content_b64"])
                    elif body.get("content_text") is not None:
                        raw = str(body["content_text"]).encode("utf-8")
                    else:
                        raise ValueError("Provide either 'content_b64' or 'content_text'.")
                    summary = import_bytes(ctx.db, filename, raw, overwrite_sent=overwrite_sent)
                    self._send_json({"summary": summary.to_dict(), "stats": ctx.db.get_stats()})
                    return

                if path == "/api/import-sample":
                    sample_csv = SAMPLES_DIR / "connections_sample.csv"
                    summary = import_file(ctx.db, sample_csv, overwrite_sent=False)
                    self._send_json({"summary": summary.to_dict(), "stats": ctx.db.get_stats()})
                    return

                if path == "/api/template/preview":
                    body = self._read_json()
                    cid = int(body.get("contact_id", 0))
                    tpl_body = str(body.get("body") or "")
                    contact = ctx.db.get_contact(cid)
                    if not contact:
                        contacts = ctx.db.list_contacts(limit=1)
                        contact = contacts[0] if contacts else None
                    if not contact:
                        self._send_json({"message": tpl_body, "source": "template", "missing_keys": [], "valid": True})
                        return
                    resume_row, _, resume_link = resolve_outreach_resume(ctx.db, ctx.config)
                    extra_ctx: dict[str, str] = build_resume_placeholder_context(ctx.db, ctx.config)
                    rendered = resolve_message_for_contact(
                        contact,
                        tpl_body,
                        prefer_custom_message=bool(body.get("prefer_custom_message", ctx.config.prefer_custom_message)),
                        extra_context=extra_ctx,
                    )
                    if resume_row is not None and resume_link:
                        rendered.text = append_resume_link_if_needed(
                            rendered.text, resume_link, ctx.config.resume_attach_mode
                        )
                    self._send_json(
                        {
                            "contact_name": contact["full_name"],
                            "message": rendered.text,
                            "source": rendered.source,
                            "missing_keys": rendered.missing_keys,
                            "placeholders": extract_placeholders(tpl_body),
                            "valid": rendered.is_valid and not has_unresolved_placeholders(rendered.text),
                        }
                    )
                    return

                if path == "/api/connections":
                    body = self._read_json()
                    raw_bulk = str(body.get("urls_text") or "").strip()
                    inserted = 0
                    updated = 0
                    skipped_sent = 0
                    errors: list[str] = []

                    if raw_bulk:
                        lines = [ln.strip() for ln in raw_bulk.splitlines() if ln.strip()]
                        for idx, line in enumerate(lines, start=1):
                            try:
                                url = normalize_linkedin_url(line)
                                outcome, _ = ctx.db.upsert_connection_request(
                                    {
                                        "profile_url": url,
                                        "note": body.get("note", ""),
                                    },
                                    overwrite_sent=False,
                                )
                                if outcome == "inserted":
                                    inserted += 1
                                elif outcome == "updated":
                                    updated += 1
                                else:
                                    skipped_sent += 1
                            except ValueError as exc:
                                errors.append(f"Line {idx}: {exc}")
                        self._send_json(
                            {
                                "summary": {
                                    "inserted": inserted,
                                    "updated": updated,
                                    "skipped_sent": skipped_sent,
                                    "skipped_invalid": len(errors),
                                    "errors": errors[:20],
                                },
                                "stats": ctx.db.get_connection_stats(),
                            },
                            status=HTTPStatus.CREATED,
                        )
                        return

                    url = normalize_linkedin_url(body.get("profile_url"))
                    payload = {
                        "profile_url": url,
                        "first_name": body.get("first_name", ""),
                        "last_name": body.get("last_name", ""),
                        "full_name": body.get("full_name", ""),
                        "company": body.get("company", ""),
                        "position": body.get("position", ""),
                        "note": body.get("note", ""),
                    }
                    outcome, rid = ctx.db.upsert_connection_request(payload, overwrite_sent=False)
                    self._send_json(
                        {
                            "outcome": outcome,
                            "request": ctx.db.get_connection_request(rid),
                            "stats": ctx.db.get_connection_stats(),
                        },
                        status=HTTPStatus.CREATED,
                    )
                    return

                if path == "/api/connections/import":
                    body = self._read_json()
                    filename = str(body.get("filename") or "targets.csv")
                    if body.get("content_b64"):
                        raw = base64.b64decode(body["content_b64"])
                    elif body.get("content_text") is not None:
                        raw = str(body["content_text"]).encode("utf-8")
                    else:
                        raise ValueError("Provide either 'content_b64' or 'content_text'.")
                    suffix = Path(filename).suffix.lower()
                    if suffix in (".xlsx", ".xlsm"):
                        _, rows = parse_xlsx_bytes(raw)
                    else:
                        _, rows = parse_csv_text(raw.decode("utf-8-sig", errors="replace"))
                    inserted = 0
                    updated = 0
                    skipped_sent = 0
                    skipped_invalid = 0
                    errors = []
                    for line_no, row in enumerate(rows, start=2):
                        try:
                            mapped = map_row_to_contact(row)
                            outcome, _ = ctx.db.upsert_connection_request(
                                {
                                    "profile_url": mapped["profile_url"],
                                    "first_name": mapped["first_name"],
                                    "last_name": mapped["last_name"],
                                    "full_name": mapped["full_name"],
                                    "company": mapped["company"],
                                    "position": mapped["position"],
                                    "note": mapped["custom_note"] or mapped["custom_message"],
                                },
                                overwrite_sent=False,
                            )
                            if outcome == "inserted":
                                inserted += 1
                            elif outcome == "updated":
                                updated += 1
                            else:
                                skipped_sent += 1
                        except ValueError as exc:
                            skipped_invalid += 1
                            errors.append(f"Row {line_no}: {exc}")
                    ctx.db.log_event(
                        mode="connect",
                        status="ok",
                        details=f"Imported {inserted} target profiles, updated {updated}, skipped {skipped_sent} existing, {skipped_invalid} invalid.",
                    )
                    self._send_json(
                        {
                            "summary": {
                                "inserted": inserted,
                                "updated": updated,
                                "skipped_sent": skipped_sent,
                                "skipped_invalid": skipped_invalid,
                                "errors": errors[:20],
                            },
                            "stats": ctx.db.get_connection_stats(),
                        }
                    )
                    return

                if path == "/api/connections/reset":
                    body = self._read_json()
                    from_status = body.get("from_status", "failed")
                    count = ctx.db.reset_connection_statuses(from_status=from_status)
                    self._send_json({"reset": count, "stats": ctx.db.get_connection_stats()})
                    return

                if path == "/api/connections/run/start":
                    body = self._read_json()
                    status = ctx.runner.start_connection_run(
                        req_ids=body.get("req_ids"),
                        limit=body.get("limit"),
                    )
                    self._send_json(status)
                    return

                if path == "/api/connections/queue-accepted":
                    queued = ctx.db.queue_accepted_for_referral()
                    analytics = ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit)
                    self._send_json({"queued": queued, "analytics": analytics, "stats": analytics})
                    return

                if path == "/api/connections/sync":
                    synced = ctx.db.sync_connection_analytics(detect_accepted_from_contacts=True)
                    analytics = ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit)
                    self._send_json({"synced": synced, "analytics": analytics, "stats": analytics})
                    return

                queue_ref_match = CONNECTION_QUEUE_REF_RE.match(path)
                if queue_ref_match:
                    rid = int(queue_ref_match.group(1))
                    result = ctx.db.queue_connection_for_referral(rid)
                    analytics = ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit)
                    self._send_json({**result, "analytics": analytics, "stats": analytics})
                    return

                if path == "/api/connections/discover":
                    body = self._read_json()
                    status = ctx.runner.start_discovery_run(
                        source_url=body.get("source_url"),
                        max_profiles=int(body.get("max_profiles", 25)),
                        max_scrolls=int(body.get("max_scrolls", 10)),
                        send_after_scrape=bool(body.get("send_after_scrape", False)),
                    )
                    self._send_json(status)
                    return

                if path == "/api/insights/sync-stats":
                    self._send_json(ctx.insights.start_sync_stats())
                    return

                if path == "/api/insights/load-connections":
                    body = self._read_json()
                    status = ctx.insights.start_load_list(
                        "connection",
                        max_items=int(body.get("max_items", 500)),
                        max_scrolls=int(body.get("max_scrolls", 40)),
                    )
                    self._send_json(status)
                    return

                if path == "/api/insights/load-followers":
                    body = self._read_json()
                    status = ctx.insights.start_load_list(
                        "follower",
                        max_items=int(body.get("max_items", 500)),
                        max_scrolls=int(body.get("max_scrolls", 40)),
                    )
                    self._send_json(status)
                    return

                fetch_one_match = INSIGHTS_FETCH_ONE_RE.match(path)
                if fetch_one_match:
                    pid = int(fetch_one_match.group(1))
                    person = ctx.insights.fetch_single_person(pid)
                    self._send_json({"person": person, "stats": ctx.insights_db.get_stats()})
                    return

                if path == "/api/insights/enrich-contacts":
                    body = self._read_json()
                    status = ctx.insights.start_enrich_contacts(
                        relation=str(body.get("relation", "connection")),
                        limit=int(body.get("limit", 25)),
                    )
                    self._send_json(status)
                    return

                if path == "/api/insights/import":
                    body = self._read_json()
                    filename = str(body.get("filename") or "connections.csv")
                    relation_type = str(body.get("relation_type") or "connection")
                    if body.get("content_b64"):
                        raw = base64.b64decode(body["content_b64"])
                    elif body.get("content_text") is not None:
                        raw = str(body["content_text"]).encode("utf-8")
                    else:
                        raise ValueError("Provide either 'content_b64' or 'content_text'.")
                    summary = ctx.insights_db.import_bytes(filename, raw, relation_type=relation_type)
                    self._send_json({"summary": summary, "stats": ctx.insights_db.get_stats()})
                    return

                if path == "/api/flags":
                    body = self._read_json()
                    outcome, flag = ctx.db.add_custom_flag(str(body.get("name") or ""))
                    self._send_json(
                        {
                            "status": outcome,
                            "flag": flag,
                            "defaults": list(DEFAULT_FLAGS),
                            "flags": ctx.db.list_custom_flags(),
                        }
                    )
                    return

                if path == "/api/templates":
                    body = self._read_json()
                    tpl = ctx.db.save_template(
                        name=str(body.get("name") or "").strip(),
                        body=str(body.get("body") or ""),
                        make_active=bool(body.get("make_active", False)),
                        category=str(body.get("category") or "recruiter"),
                        subject=str(body.get("subject") or ""),
                        notes=str(body.get("notes") or ""),
                    )
                    self._send_json({"template": tpl, "templates": ctx.db.list_templates()})
                    return

                tpl_act_match = TEMPLATE_ACTION_RE.match(path)
                if tpl_act_match:
                    tid = int(tpl_act_match.group(1))
                    action = tpl_act_match.group(2)
                    if action == "copy":
                        tpl = ctx.db.get_template(tid)
                        if not tpl:
                            self._send_error_json("Template not found", status=HTTPStatus.NOT_FOUND)
                            return
                        copied, backend = copy_to_clipboard(tpl["body"])
                        self._send_json({"copied": copied, "clipboard_backend": backend, "template": tpl})
                        return
                    body = self._read_json()
                    tpl = ctx.db.mark_template_outcome(tid, str(body.get("outcome") or ""))
                    if not tpl:
                        self._send_error_json("Template not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"template": tpl, "templates": ctx.db.list_templates()})
                    return

                if path == "/api/resumes":
                    body = self._read_json()
                    file_path = ""
                    file_name = ""
                    if body.get("content_b64"):
                        resumes_dir = ctx.db.db_path.parent / "resumes"
                        file_path, file_name = _save_resume_upload(
                            resumes_dir,
                            str(body.get("file_name") or "resume.pdf"),
                            str(body["content_b64"]),
                        )
                    resume = ctx.db.create_resume(
                        {
                            "name": body.get("name"),
                            "role_type": body.get("role_type") or "General",
                            "version": body.get("version") or "",
                            "file_path": file_path,
                            "file_name": file_name,
                            "external_url": _safe_external_url(body.get("external_url") or ""),
                            "notes": body.get("notes") or "",
                            "sent_count": body.get("sent_count") or 0,
                            "success_count": body.get("success_count") or 0,
                            "is_default": bool(body.get("is_default", False)),
                        }
                    )
                    self._send_json({"resume": resume, "resumes": ctx.db.list_resumes()})
                    return

                res_act_match = RESUME_ACTION_RE.match(path)
                if res_act_match and res_act_match.group(2) == "mark":
                    rid = int(res_act_match.group(1))
                    body = self._read_json()
                    resume = ctx.db.mark_resume_outcome(rid, str(body.get("outcome") or ""))
                    if not resume:
                        self._send_error_json("Resume not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"resume": resume, "resumes": ctx.db.list_resumes()})
                    return

                if path == "/api/recruiters":
                    body = self._read_json()
                    li_url = str(body.get("linkedin_url") or "").strip()
                    if li_url:
                        li_url = normalize_linkedin_url(li_url)
                    rec = ctx.db.create_recruiter(
                        {
                            **body,
                            "linkedin_url": li_url,
                        }
                    )
                    self._send_json({"recruiter": rec, "stats": ctx.db.get_recruiter_stats()})
                    return

                rec_act_match = RECRUITER_ACTION_RE.match(path)
                if rec_act_match:
                    rid = int(rec_act_match.group(1))
                    action = rec_act_match.group(2)
                    body = self._read_json()
                    if action == "send":
                        rendered_msg = str(body.get("rendered_message") or "")
                        copied = False
                        backend = ""
                        if body.get("copy", True) and rendered_msg:
                            copied, backend = copy_to_clipboard(rendered_msg)
                        tpl_id = int(body["template_id"]) if body.get("template_id") not in (None, "", 0, "0") else None
                        res_id = int(body["resume_id"]) if body.get("resume_id") not in (None, "", 0, "0") else None
                        rec = ctx.db.record_recruiter_send(
                            rid,
                            template_id=tpl_id,
                            resume_id=res_id,
                            rendered_message=rendered_msg,
                            channel=str(body.get("channel") or "clipboard"),
                        )
                        if not rec:
                            self._send_error_json("Recruiter not found", status=HTTPStatus.NOT_FOUND)
                            return
                        self._send_json(
                            {
                                "recruiter": rec,
                                "copied": copied,
                                "clipboard_backend": backend,
                                "stats": ctx.db.get_recruiter_stats(),
                                "templates": ctx.db.list_templates(),
                                "resumes": ctx.db.list_resumes(),
                            }
                        )
                        return
                    rec = ctx.db.record_recruiter_success(rid, str(body.get("status") or "replied"))
                    if not rec:
                        self._send_error_json("Recruiter not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json(
                        {
                            "recruiter": rec,
                            "stats": ctx.db.get_recruiter_stats(),
                            "templates": ctx.db.list_templates(),
                            "resumes": ctx.db.list_resumes(),
                        }
                    )
                    return

                if path == "/api/jobs/discover":
                    body = self._read_json()
                    self._send_json(
                        ctx.easy_apply.start_discover(
                            source_url=str(body.get("source_url") or ""),
                            max_jobs=max(1, min(100, int(body.get("max_jobs", 25)))),
                            max_scrolls=max(1, min(30, int(body.get("max_scrolls", 10)))),
                        )
                    )
                    return

                if path == "/api/jobs/apply":
                    body = self._read_json()
                    raw_ids = body.get("job_ids")
                    job_ids = [int(x) for x in raw_ids] if isinstance(raw_ids, list) and raw_ids else None
                    limit = int(body["limit"]) if body.get("limit") else None
                    self._send_json(ctx.easy_apply.start_apply(job_ids=job_ids, limit=limit))
                    return

                if path == "/api/jobs/add":
                    body = self._read_json()
                    raw_text = str(body.get("urls_text") or "")
                    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
                    if not lines:
                        raise ValueError("Paste at least one LinkedIn job URL or job ID.")
                    inserted = 0
                    updated = 0
                    skipped_applied = 0
                    errors: list[str] = []
                    for idx, line in enumerate(lines, start=1):
                        try:
                            url, jid = normalize_linkedin_job_url(line)
                            outcome, _ = ctx.easy_apply.store.upsert_job(
                                {
                                    "job_url": url,
                                    "job_id": jid,
                                    "title": str(body.get("title") or "").strip(),
                                    "company": str(body.get("company") or "").strip(),
                                    "is_easy_apply": True,
                                }
                            )
                            if outcome == "inserted":
                                inserted += 1
                            elif outcome == "updated":
                                updated += 1
                            else:
                                skipped_applied += 1
                        except ValueError as exc:
                            errors.append(f"Line {idx}: {exc}")
                    self._send_json(
                        {
                            "summary": {
                                "inserted": inserted,
                                "updated": updated,
                                "skipped_applied": skipped_applied,
                                "skipped_invalid": len(errors),
                                "errors": errors,
                            },
                            "stats": ctx.easy_apply.store.get_stats(),
                        }
                    )
                    return

                if path == "/api/jobs/reset":
                    body = self._read_json()
                    count = ctx.easy_apply.store.reset_statuses(str(body.get("from_status") or "all_retryable"))
                    self._send_json({"reset": count, "stats": ctx.easy_apply.store.get_stats()})
                    return

                if path == "/api/jobs/confirm":
                    body = self._read_json()
                    accepted = ctx.easy_apply.submit_confirmation(str(body.get("decision") or "skip"))
                    self._send_json({"accepted": accepted})
                    return

                if path == "/api/jobs/stop":
                    ctx.easy_apply.stop()
                    self._send_json({"stopping": True})
                    return

                if path == "/api/profile/flag":
                    body = self._read_json()
                    url = normalize_linkedin_url(body.get("profile_url"))
                    is_flagged = bool(body.get("is_flagged", False))
                    flag_reason = str(body.get("flag_reason") or "").strip()
                    n_ref = ctx.db.set_flag_by_url(url, is_flagged, flag_reason)
                    n_net = ctx.insights_db.set_flag_by_url(url, is_flagged, flag_reason)
                    self._send_json(
                        {
                            "profile_url": url,
                            "is_flagged": 1 if is_flagged else 0,
                            "flag_reason": flag_reason if is_flagged else "",
                            "updated_records": n_ref + n_net,
                            "stats": ctx.db.get_stats(),
                            "insights_stats": ctx.insights_db.get_stats(),
                        }
                    )
                    return

                if path == "/api/profile/follow":
                    body = self._read_json()
                    if not is_playwright_available():
                        self._send_error_json(
                            "Playwright is not installed. Run: pip install playwright && playwright install chromium",
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    url = normalize_linkedin_url(body.get("profile_url"))
                    full_name = str(body.get("full_name") or "").strip()
                    result = ctx.insights.follow_single_profile(url, full_name=full_name)
                    self._send_json(
                        {
                            "result": result,
                            "stats": ctx.db.get_stats(),
                            "insights_stats": ctx.insights_db.get_stats(),
                        }
                    )
                    return

                if path == "/api/insights/follow-batch":
                    body = self._read_json()
                    relation = str(body.get("relation", "all"))
                    limit = max(1, min(100, int(body.get("limit", 15))))
                    flagged_only = bool(body.get("flagged_only", False))
                    candidates = ctx.insights_db.list_people(
                        relation=relation,
                        limit=2000,
                        offset=0,
                        flagged_only=flagged_only,
                    )
                    targets = [
                        {"profile_url": p["profile_url"], "full_name": p.get("full_name", "")}
                        for p in candidates
                        if p.get("follow_status") not in ("followed", "already_following")
                    ][:limit]
                    self._send_json(ctx.insights.start_batch_follow(targets))
                    return

                if path == "/api/sync":
                    body = self._read_json()
                    summary = sync_databases(
                        ctx.db,
                        ctx.insights_db,
                        include_new_to_outreach=bool(body.get("include_new_to_outreach", False)),
                        include_outreach_to_network=bool(body.get("include_outreach_to_network", True)),
                    )
                    ctx.db.log_event(
                        mode="sync",
                        status="ok",
                        details=(
                            f"Synced DBs: outreach updated={summary['outreach_updated']} added={summary['outreach_added']}, "
                            f"network updated={summary['network_updated']} added={summary['network_added']}, "
                            f"requests updated={summary['requests_updated']}, accepted={summary['accepted_detected']}, "
                            f"flags={summary['flags_mirrored']}, follows={summary['follows_mirrored']}."
                        ),
                    )
                    self._send_json(
                        {
                            "summary": summary,
                            "stats": ctx.db.get_stats(),
                            "analytics": ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit),
                            "insights_stats": ctx.insights_db.get_stats(),
                        }
                    )
                    return

                if path == "/api/insights/stop":
                    ctx.insights.stop()
                    self._send_json({"stopping": True})
                    return

                if path == "/api/insights/clear":
                    body = self._read_json()
                    deleted = ctx.insights_db.clear_all(relation=str(body.get("relation", "all")))
                    self._send_json({"deleted": deleted, "stats": ctx.insights_db.get_stats()})
                    return

                if path == "/api/run/start":
                    body = self._read_json()
                    status = ctx.runner.start_run(
                        mode=body.get("mode"),
                        contact_ids=body.get("contact_ids"),
                        limit=body.get("limit"),
                        template_override=body.get("template_override"),
                    )
                    self._send_json(status)
                    return

                if path == "/api/run/confirm":
                    body = self._read_json()
                    accepted = ctx.runner.submit_confirmation(str(body.get("decision", "skip")))
                    self._send_json({"accepted": accepted})
                    return

                if path == "/api/run/stop":
                    ctx.runner.stop_run()
                    self._send_json({"stopping": True})
                    return

                if path == "/api/session/login":
                    self._send_json({"session": ctx.session.start_login()})
                    return

                if path == "/api/session/check":
                    self._send_json({"session": ctx.session.start_check()})
                    return

                if path == "/api/session/logout":
                    self._send_json({"session": ctx.session.logout()})
                    return

                if path == "/api/playwright/login":
                    self._send_json({"session": ctx.session.start_login(), "started": True})
                    return

                self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            except RuntimeError as exc:
                self._send_error_json(str(exc), status=HTTPStatus.CONFLICT)
            except Exception as exc:
                self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                if path == "/api/template":
                    body = self._read_json()
                    tpl = ctx.db.save_template(
                        name=str(body.get("name") or "Default Referral Draft"),
                        body=str(body.get("body") or ""),
                        make_active=bool(body.get("make_active", True)),
                        category=str(body.get("category") or "referral"),
                        subject=str(body.get("subject") or ""),
                        notes=str(body.get("notes") or ""),
                    )
                    self._send_json(
                        {
                            "template": tpl,
                            "templates": ctx.db.list_templates(),
                            "placeholders": extract_placeholders(tpl["body"]),
                        }
                    )
                    return

                if path == "/api/jobs/settings":
                    body = self._read_json()
                    saved = ctx.easy_apply.store.save_settings(body)
                    self._send_json({"settings": saved, "stats": ctx.easy_apply.store.get_stats()})
                    return

                if path == "/api/config":
                    body = self._read_json()
                    merged = ctx.config.to_dict()
                    merged.update({k: v for k, v in body.items() if k in merged})
                    updated = AppConfig(**merged)
                    ctx.config = updated
                    ctx.runner.config = updated
                    ctx.insights.config = updated
                    ctx.easy_apply.config = updated
                    ctx.session.config = updated
                    save_config(updated, ctx.config_path)
                    self._send_json({"config": updated.to_dict()})
                    return

                self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            tpl_match = TEMPLATE_ID_RE.match(parsed.path)
            if tpl_match:
                tid = int(tpl_match.group(1))
                try:
                    body = self._read_json()
                    updated = ctx.db.update_template(tid, body)
                    if updated is None:
                        self._send_error_json("Template not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"template": updated, "templates": ctx.db.list_templates()})
                except ValueError as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            res_match = RESUME_ID_RE.match(parsed.path)
            if res_match:
                rid = int(res_match.group(1))
                try:
                    body = self._read_json()
                    if "external_url" in body:
                        body["external_url"] = _safe_external_url(body.get("external_url") or "")
                    if body.get("content_b64"):
                        resumes_dir = ctx.db.db_path.parent / "resumes"
                        fp, fn = _save_resume_upload(
                            resumes_dir,
                            str(body.get("file_name") or "resume.pdf"),
                            str(body["content_b64"]),
                        )
                        body["file_path"] = fp
                        body["file_name"] = fn
                    updated = ctx.db.update_resume(rid, body)
                    if updated is None:
                        self._send_error_json("Resume not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"resume": updated, "resumes": ctx.db.list_resumes()})
                except ValueError as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            job_match = JOB_ID_RE.match(parsed.path)
            if job_match:
                jid = int(job_match.group(1))
                try:
                    body = self._read_json()
                    updated = ctx.easy_apply.store.update_job(jid, body)
                    if updated is None:
                        self._send_error_json("Job not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"job": updated, "stats": ctx.easy_apply.store.get_stats()})
                except ValueError as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            rec_match = RECRUITER_ID_RE.match(parsed.path)
            if rec_match:
                rid = int(rec_match.group(1))
                try:
                    body = self._read_json()
                    if "linkedin_url" in body:
                        li = str(body.get("linkedin_url") or "").strip()
                        body["linkedin_url"] = normalize_linkedin_url(li) if li else ""
                    updated = ctx.db.update_recruiter(rid, body)
                    if updated is None:
                        self._send_error_json("Recruiter not found", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"recruiter": updated, "stats": ctx.db.get_recruiter_stats()})
                except ValueError as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            conn_match = CONNECTION_ID_RE.match(parsed.path)
            if conn_match:
                rid = int(conn_match.group(1))
                try:
                    body = self._read_json()
                    if "profile_url" in body:
                        body["profile_url"] = normalize_linkedin_url(body["profile_url"])
                    if body.get("status") in ("sent", "accepted", "already_connected", "already_pending", "skipped"):
                        updated = ctx.db.record_connection_outcome(
                            rid,
                            status=body["status"],
                            note=str(body.get("note") or ""),
                            details=f"Marked {body['status']} from dashboard.",
                        )
                    else:
                        updated = ctx.db.update_connection_request(rid, body)
                    if updated is None:
                        self._send_error_json("Connection request not found", status=HTTPStatus.NOT_FOUND)
                        return
                    analytics = ctx.db.get_connection_analytics(daily_limit=ctx.config.connection_daily_limit)
                    self._send_json({"request": updated, "stats": analytics, "analytics": analytics})
                except ValueError as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            ins_match = INSIGHTS_PERSON_ID_RE.match(parsed.path)
            if ins_match:
                pid = int(ins_match.group(1))
                deleted = ctx.insights_db.delete_person(pid)
                if not deleted:
                    self._send_error_json("Record not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"deleted": True, "stats": ctx.insights_db.get_stats()})
                return

            match = CONTACT_ID_RE.match(parsed.path)
            if not match:
                self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)
                return
            cid = int(match.group(1))
            try:
                body = self._read_json()
                if "profile_url" in body:
                    body["profile_url"] = normalize_linkedin_url(body["profile_url"])
                if body.get("status") == "sent":
                    updated = ctx.db.record_send_outcome(
                        cid,
                        status="sent",
                        mode=ctx.config.mode,
                        rendered_message=str(body.get("rendered_message") or ""),
                        details="Marked sent from dashboard.",
                    )
                else:
                    updated = ctx.db.update_contact(cid, body)
                if updated is None:
                    self._send_error_json("Contact not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"contact": updated, "stats": ctx.db.get_stats()})
            except ValueError as exc:
                self._send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            tpl_match = TEMPLATE_ID_RE.match(parsed.path)
            if tpl_match:
                tid = int(tpl_match.group(1))
                deleted = ctx.db.delete_template(tid)
                if not deleted:
                    self._send_error_json("Template not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"deleted": True, "templates": ctx.db.list_templates(), "active": ctx.db.get_active_template()})
                return

            res_match = RESUME_ID_RE.match(parsed.path)
            if res_match:
                rid = int(res_match.group(1))
                removed = ctx.db.delete_resume(rid)
                if removed is None:
                    self._send_error_json("Resume not found", status=HTTPStatus.NOT_FOUND)
                    return
                if removed.get("file_path"):
                    resumes_dir = (ctx.db.db_path.parent / "resumes").resolve()
                    target = (resumes_dir / Path(removed["file_path"]).name).resolve()
                    if str(target).startswith(str(resumes_dir)) and target.is_file():
                        target.unlink(missing_ok=True)
                if ctx.config.default_resume_id == rid:
                    ctx.config.default_resume_id = None
                    ctx.runner.config = ctx.config
                    save_config(ctx.config, ctx.config_path)
                if ctx.easy_apply.store.get_settings().get("default_resume_id") == rid:
                    ctx.easy_apply.store.save_settings({"default_resume_id": None})
                self._send_json({"deleted": True, "resumes": ctx.db.list_resumes()})
                return

            job_match = JOB_ID_RE.match(parsed.path)
            if job_match:
                jid = int(job_match.group(1))
                deleted = ctx.easy_apply.store.delete_job(jid)
                if not deleted:
                    self._send_error_json("Job not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"deleted": True, "stats": ctx.easy_apply.store.get_stats()})
                return

            rec_match = RECRUITER_ID_RE.match(parsed.path)
            if rec_match:
                rid = int(rec_match.group(1))
                deleted = ctx.db.delete_recruiter(rid)
                if not deleted:
                    self._send_error_json("Recruiter not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"deleted": True, "stats": ctx.db.get_recruiter_stats()})
                return

            flag_match = FLAG_ID_RE.match(parsed.path)
            if flag_match:
                fid = int(flag_match.group(1))
                deleted = ctx.db.delete_custom_flag(fid)
                if not deleted:
                    self._send_error_json("Custom flag not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json(
                    {
                        "deleted": True,
                        "defaults": list(DEFAULT_FLAGS),
                        "flags": ctx.db.list_custom_flags(),
                    }
                )
                return

            conn_match = CONNECTION_ID_RE.match(parsed.path)
            if conn_match:
                rid = int(conn_match.group(1))
                deleted = ctx.db.delete_connection_request(rid)
                if not deleted:
                    self._send_error_json("Connection request not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"deleted": True, "stats": ctx.db.get_connection_stats()})
                return

            ins_match = INSIGHTS_PERSON_ID_RE.match(parsed.path)
            if ins_match:
                pid = int(ins_match.group(1))
                deleted = ctx.insights_db.delete_person(pid)
                if not deleted:
                    self._send_error_json("Record not found", status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"deleted": True, "stats": ctx.insights_db.get_stats()})
                return

            match = CONTACT_ID_RE.match(parsed.path)
            if not match:
                self._send_error_json("Endpoint not found", status=HTTPStatus.NOT_FOUND)
                return
            cid = int(match.group(1))
            deleted = ctx.db.delete_contact(cid)
            if not deleted:
                self._send_error_json("Contact not found", status=HTTPStatus.NOT_FOUND)
                return
            self._send_json({"deleted": True, "stats": ctx.db.get_stats()})

    return ReferralRequestHandler


def create_server(config: AppConfig, config_path: Path | None = None) -> tuple[ThreadingHTTPServer, AppContext]:
    db = Database(config.resolve_path(config.db_path))
    ctx = AppContext(db=db, config=config, config_path=config_path)
    server = ThreadingHTTPServer((config.host, config.port), _make_handler(ctx))
    return server, ctx


def run_web_app(
    config: AppConfig,
    open_browser: bool = True,
    config_path: Path | None = None,
) -> None:
    server, ctx = create_server(config, config_path=config_path)
    url = f"http://{config.host}:{config.port}/"
    print(f"LinkedIn Referral Outreach Dashboard running at {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        ctx.runner.stop_run()
        ctx.insights.stop()
        ctx.easy_apply.stop()
        server.server_close()
        ctx.db.close()
        ctx.insights_db.close()
