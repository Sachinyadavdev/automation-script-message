"""Isolated LinkedIn Easy Apply job discovery & multi-step application automation."""

from __future__ import annotations

import csv
import io
import json
import mimetypes
import random
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote_plus, urlparse

from .config import AppConfig
from .database import Database, utc_now_iso
from .senders.playwright_sender import (
    AUTH_GATE_MARKERS,
    _AuthGateError,
    _import_sync_playwright,
    _launch_browser_context,
    is_playwright_available,
)

VALID_JOB_STATUSES = ("discovered", "applied", "needs_input", "skipped", "failed")
DATE_POSTED_CODES = {
    "any": "",
    "24h": "r86400",
    "week": "r604800",
    "month": "r2592000",
}

JOB_ID_PATH_RE = re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d{6,})")
CURRENT_JOB_ID_RE = re.compile(r"(?:currentJobId|jobId)=(\d{6,})")
DIGITS_ONLY_RE = re.compile(r"^\d{6,}$")

EASY_APPLY_BUTTON_SELECTORS = [
    "main button.jobs-apply-button",
    "main button[aria-label*='Easy Apply' i]",
    "main button:has-text('Easy Apply')",
]

EASY_APPLY_MODAL_SELECTORS = [
    "div.jobs-easy-apply-modal",
    "div[role='dialog'][aria-labelledby*='jobs-apply']",
    "div[role='dialog']",
]

DEFAULT_JOB_SETTINGS: dict[str, Any] = {
    "keywords": "Full Stack Developer",
    "location": "India",
    "remote_only": 0,
    "date_posted": "week",
    "custom_search_url": "",
    "max_apply_per_run": 10,
    "daily_limit": 15,
    "min_delay_seconds": 15,
    "max_delay_seconds": 35,
    "auto_submit": 0,  # 0 = review before Submit (recommended), 1 = full auto-submit
    "default_resume_id": None,
    "phone": "",
    "email": "",
    "city": "",
    "years_experience": "",
    "current_ctc": "",
    "expected_ctc": "",
    "notice_period": "",
    "work_authorized": "Yes",
    "needs_sponsorship": "No",
    "custom_answers_json": "[]",
    "blacklist_companies": "",
    "exclude_title_keywords": "intern, unpaid, sales executive",
    "required_keywords": "",
}


def extract_job_id(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if DIGITS_ONLY_RE.match(text):
        return text
    m = JOB_ID_PATH_RE.search(text)
    if m:
        return m.group(1)
    m2 = CURRENT_JOB_ID_RE.search(text)
    if m2:
        return m2.group(1)
    try:
        qs = parse_qs(urlparse(text).query)
        for key in ("currentJobId", "jobId"):
            val = (qs.get(key) or [""])[0]
            if DIGITS_ONLY_RE.match(val):
                return val
    except Exception:
        pass
    return ""


def normalize_linkedin_job_url(raw_url: str) -> tuple[str, str]:
    """Validate a LinkedIn job URL (or ID) and return (canonical_url, job_id)."""
    val = str(raw_url or "").strip()
    if not val:
        raise ValueError("Job URL is empty.")
    if DIGITS_ONLY_RE.match(val):
        return f"https://www.linkedin.com/jobs/view/{val}/", val
    if not val.startswith(("http://", "https://")):
        val = "https://" + val.lstrip("/")
    parsed = urlparse(val)
    host = (parsed.hostname or "").lower()
    if host not in ("linkedin.com", "www.linkedin.com") and not host.endswith(".linkedin.com"):
        raise ValueError(f"Not a LinkedIn URL: '{raw_url}'")
    job_id = extract_job_id(val)
    if not job_id:
        raise ValueError(f"Could not find a numeric LinkedIn job ID in '{raw_url}'")
    return f"https://www.linkedin.com/jobs/view/{job_id}/", job_id


def build_linkedin_jobs_search_url(
    keywords: str,
    location: str = "",
    remote_only: bool = False,
    date_posted: str = "any",
) -> str:
    """Build a LinkedIn Jobs search URL filtered to Easy Apply (f_AL=true)."""
    kw = (keywords or "").strip()
    if not kw:
        raise ValueError("Enter job search keywords first.")
    params = [f"keywords={quote_plus(kw)}", "f_AL=true"]
    loc = (location or "").strip()
    if loc:
        params.append(f"location={quote_plus(loc)}")
    if remote_only:
        params.append("f_WT=2")
    tpr = DATE_POSTED_CODES.get(str(date_posted or "any").lower(), "")
    if tpr:
        params.append(f"f_TPR={tpr}")
    params.append("sortBy=DD")  # Most recent first
    return "https://www.linkedin.com/jobs/search/?" + "&".join(params)


def parse_custom_answers(raw: Any) -> list[dict[str, str]]:
    """Accept JSON list, list of dicts, or newline 'keyword = answer' text."""
    rules: list[dict[str, str]] = []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                return parse_custom_answers(parsed)
            except json.JSONDecodeError:
                pass
        for line in stripped.splitlines():
            ln = line.strip()
            if not ln or ln.startswith("#"):
                continue
            sep = "=" if "=" in ln else (":" if ":" in ln else "")
            if not sep:
                continue
            k, v = ln.split(sep, 1)
            k, v = k.strip(), v.strip()
            if k and v:
                rules.append({"match": k, "answer": v})
        return rules
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                k = str(item.get("match") or item.get("keyword") or "").strip()
                v = str(item.get("answer") or item.get("value") or "").strip()
                if k and v:
                    rules.append({"match": k, "answer": v})
    return rules


def _split_csv_terms(raw: str) -> list[str]:
    return [t.strip().lower() for t in re.split(r"[,;\n]+", str(raw or "")) if t.strip()]


def should_skip_job(title: str, company: str, settings: dict[str, Any]) -> str:
    """Return a skip reason if the job violates user blacklists or keyword filters."""
    low_title = (title or "").lower()
    low_company = (company or "").lower()

    for blocked in _split_csv_terms(settings.get("blacklist_companies", "")):
        if blocked and blocked in low_company:
            return f"Blacklisted company ({blocked})"

    for ex in _split_csv_terms(settings.get("exclude_title_keywords", "")):
        if ex and ex in low_title:
            return f"Excluded title keyword ({ex})"

    required = _split_csv_terms(settings.get("required_keywords", ""))
    if required and low_title and not any(req in low_title for req in required):
        return "Title missing required keywords"

    return ""


def resolve_question_answer(label: str, settings: dict[str, Any]) -> str | None:
    """Resolve an Easy Apply screening question strictly from user rules & profile fields."""
    low = " ".join(str(label or "").lower().split())
    if not low:
        return None

    # 1) User-defined keyword rules always take top priority
    for rule in parse_custom_answers(settings.get("custom_answers_json", "[]")):
        kw = rule["match"].lower()
        if kw and kw in low:
            return rule["answer"]

    # 2) Built-in profile mappings
    def _val(key: str) -> str | None:
        v = str(settings.get(key) or "").strip()
        return v if v else None

    if any(tok in low for tok in ("phone", "mobile", "contact number", "whatsapp")):
        return _val("phone")
    if "email" in low:
        return _val("email")
    if any(tok in low for tok in ("city", "current location", "location (city)")):
        return _val("city")
    if any(tok in low for tok in ("notice period", "how soon can you join", "days notice", "availability to start")):
        return _val("notice_period")
    if any(tok in low for tok in ("current ctc", "current salary", "current compensation", "present ctc", "present salary")):
        return _val("current_ctc")
    if any(tok in low for tok in ("expected ctc", "expected salary", "desired salary", "salary expectation", "expected compensation")):
        return _val("expected_ctc")
    if any(tok in low for tok in ("sponsorship", "visa sponsor", "require sponsor", "need sponsor")):
        return _val("needs_sponsorship")
    if any(tok in low for tok in ("legally authorized", "authorized to work", "authorised to work", "eligible to work", "work authorization")):
        return _val("work_authorized")
    if any(tok in low for tok in ("how many years", "years of experience", "years of work experience", "total experience", "experience in")):
        return _val("years_experience")

    return None


class EasyApplyStore:
    """Dedicated Easy Apply tables living cleanly inside the existing SQLite DB."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.init_schema()

    def init_schema(self) -> None:
        with self.db._lock, self.db._conn:
            self.db._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS easy_apply_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    keywords TEXT NOT NULL DEFAULT 'Full Stack Developer',
                    location TEXT NOT NULL DEFAULT 'India',
                    remote_only INTEGER NOT NULL DEFAULT 0,
                    date_posted TEXT NOT NULL DEFAULT 'week',
                    custom_search_url TEXT NOT NULL DEFAULT '',
                    max_apply_per_run INTEGER NOT NULL DEFAULT 10,
                    daily_limit INTEGER NOT NULL DEFAULT 15,
                    min_delay_seconds INTEGER NOT NULL DEFAULT 15,
                    max_delay_seconds INTEGER NOT NULL DEFAULT 35,
                    auto_submit INTEGER NOT NULL DEFAULT 0,
                    default_resume_id INTEGER,
                    phone TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    city TEXT NOT NULL DEFAULT '',
                    years_experience TEXT NOT NULL DEFAULT '',
                    current_ctc TEXT NOT NULL DEFAULT '',
                    expected_ctc TEXT NOT NULL DEFAULT '',
                    notice_period TEXT NOT NULL DEFAULT '',
                    work_authorized TEXT NOT NULL DEFAULT 'Yes',
                    needs_sponsorship TEXT NOT NULL DEFAULT 'No',
                    custom_answers_json TEXT NOT NULL DEFAULT '[]',
                    blacklist_companies TEXT NOT NULL DEFAULT '',
                    exclude_title_keywords TEXT NOT NULL DEFAULT 'intern, unpaid, sales executive',
                    required_keywords TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS easy_apply_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL UNIQUE,
                    job_url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    workplace_type TEXT NOT NULL DEFAULT '',
                    posted_text TEXT NOT NULL DEFAULT '',
                    is_easy_apply INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'discovered',
                    resume_id INTEGER,
                    resume_name TEXT NOT NULL DEFAULT '',
                    answers_json TEXT NOT NULL DEFAULT '{}',
                    last_error TEXT NOT NULL DEFAULT '',
                    applied_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_ea_jobs_status ON easy_apply_jobs(status);
                """
            )
            exists = self.db._conn.execute("SELECT 1 FROM easy_apply_settings WHERE id = 1").fetchone()
            if not exists:
                cols = list(DEFAULT_JOB_SETTINGS.keys()) + ["updated_at"]
                placeholders = ", ".join(["1"] + ["?"] * len(cols))
                col_sql = ", ".join(["id"] + cols)
                vals = [DEFAULT_JOB_SETTINGS[k] for k in DEFAULT_JOB_SETTINGS] + [utc_now_iso()]
                self.db._conn.execute(f"INSERT INTO easy_apply_settings ({col_sql}) VALUES ({placeholders})", vals)

    def get_settings(self) -> dict[str, Any]:
        row = self.db._conn.execute("SELECT * FROM easy_apply_settings WHERE id = 1").fetchone()
        data = dict(row) if row else {**DEFAULT_JOB_SETTINGS}
        data["custom_answers"] = parse_custom_answers(data.get("custom_answers_json", "[]"))
        return data

    def save_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = set(DEFAULT_JOB_SETTINGS.keys())
        filtered: dict[str, Any] = {}
        for k, v in updates.items():
            if k == "custom_answers":
                filtered["custom_answers_json"] = json.dumps(parse_custom_answers(v), ensure_ascii=False)
                continue
            if k not in allowed:
                continue
            if k in ("remote_only", "auto_submit"):
                filtered[k] = 1 if v else 0
            elif k in ("max_apply_per_run", "daily_limit", "min_delay_seconds", "max_delay_seconds"):
                filtered[k] = max(0, int(v or 0))
            elif k == "default_resume_id":
                filtered[k] = int(v) if v not in (None, "", 0, "0") else None
            elif k == "custom_answers_json":
                filtered[k] = json.dumps(parse_custom_answers(v), ensure_ascii=False)
            elif k == "date_posted":
                dp = str(v or "any").lower()
                filtered[k] = dp if dp in DATE_POSTED_CODES else "any"
            else:
                filtered[k] = str(v or "").strip()

        if "max_apply_per_run" in filtered:
            filtered["max_apply_per_run"] = max(1, min(100, filtered["max_apply_per_run"]))
        if "daily_limit" in filtered:
            filtered["daily_limit"] = min(200, filtered["daily_limit"])
        min_d = filtered.get("min_delay_seconds", self.get_settings()["min_delay_seconds"])
        max_d = filtered.get("max_delay_seconds", self.get_settings()["max_delay_seconds"])
        if max_d < min_d:
            filtered["max_delay_seconds"] = min_d

        if not filtered:
            return self.get_settings()

        filtered["updated_at"] = utc_now_iso()
        set_sql = ", ".join(f"{k} = ?" for k in filtered)
        with self.db._lock, self.db._conn:
            self.db._conn.execute(f"UPDATE easy_apply_settings SET {set_sql} WHERE id = 1", list(filtered.values()))
        return self.get_settings()

    def upsert_job(self, data: dict[str, Any], overwrite_applied: bool = False) -> tuple[str, int]:
        job_url, job_id = normalize_linkedin_job_url(data.get("job_url") or data.get("job_id") or "")
        now = utc_now_iso()
        status = str(data.get("status") or "discovered").strip().lower()
        if status not in VALID_JOB_STATUSES:
            status = "discovered"

        with self.db._lock, self.db._conn:
            existing = self.db._conn.execute(
                "SELECT id, status FROM easy_apply_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()

            if existing is None:
                cur = self.db._conn.execute(
                    """
                    INSERT INTO easy_apply_jobs (
                        job_id, job_url, title, company, location, workplace_type,
                        posted_text, is_easy_apply, status, last_error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        job_url,
                        str(data.get("title") or "").strip(),
                        str(data.get("company") or "").strip(),
                        str(data.get("location") or "").strip(),
                        str(data.get("workplace_type") or "").strip(),
                        str(data.get("posted_text") or "").strip(),
                        1 if data.get("is_easy_apply", True) else 0,
                        status,
                        str(data.get("last_error") or "").strip(),
                        now,
                        now,
                    ),
                )
                return "inserted", int(cur.lastrowid)

            if existing["status"] == "applied" and not overwrite_applied:
                return "skipped_applied", int(existing["id"])

            self.db._conn.execute(
                """
                UPDATE easy_apply_jobs SET
                    title = COALESCE(NULLIF(?, ''), title),
                    company = COALESCE(NULLIF(?, ''), company),
                    location = COALESCE(NULLIF(?, ''), location),
                    workplace_type = COALESCE(NULLIF(?, ''), workplace_type),
                    posted_text = COALESCE(NULLIF(?, ''), posted_text),
                    is_easy_apply = CASE WHEN ? = 1 THEN 1 ELSE is_easy_apply END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    str(data.get("title") or "").strip(),
                    str(data.get("company") or "").strip(),
                    str(data.get("location") or "").strip(),
                    str(data.get("workplace_type") or "").strip(),
                    str(data.get("posted_text") or "").strip(),
                    1 if data.get("is_easy_apply", True) else 0,
                    now,
                    existing["id"],
                ),
            )
            return "updated", int(existing["id"])

    def get_job(self, pk: int) -> dict[str, Any] | None:
        row = self.db._conn.execute("SELECT * FROM easy_apply_jobs WHERE id = ?", (pk,)).fetchone()
        return dict(row) if row else None

    def list_jobs(
        self,
        status: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            if status == "failed_or_needs_input":
                clauses.append("status IN ('failed', 'needs_input')")
            else:
                clauses.append("status = ?")
                params.append(status)
        if search and search.strip():
            pat = f"%{search.strip()}%"
            clauses.append("(title LIKE ? OR company LIKE ? OR location LIKE ? OR job_id LIKE ? OR last_error LIKE ?)")
            params.extend([pat] * 5)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM easy_apply_jobs
            {where_sql}
            ORDER BY
                CASE status
                    WHEN 'discovered' THEN 0
                    WHEN 'needs_input' THEN 1
                    WHEN 'failed' THEN 2
                    WHEN 'applied' THEN 3
                    ELSE 4
                END,
                id DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self.db._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_jobs(self, status: str | None = None, search: str | None = None) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            if status == "failed_or_needs_input":
                clauses.append("status IN ('failed', 'needs_input')")
            else:
                clauses.append("status = ?")
                params.append(status)
        if search and search.strip():
            pat = f"%{search.strip()}%"
            clauses.append("(title LIKE ? OR company LIKE ? OR location LIKE ? OR job_id LIKE ? OR last_error LIKE ?)")
            params.extend([pat] * 5)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self.db._conn.execute(f"SELECT COUNT(*) AS cnt FROM easy_apply_jobs {where_sql}", params).fetchone()
        return int(row["cnt"]) if row else 0

    def update_job(self, pk: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_job(pk)
        if existing is None:
            return None
        allowed = {"title", "company", "location", "status", "last_error", "resume_id", "resume_name", "applied_at"}
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if "status" in filtered and filtered["status"] not in VALID_JOB_STATUSES:
            raise ValueError(f"Invalid job status '{filtered['status']}'.")
        now = utc_now_iso()
        if filtered.get("status") == "applied" and not filtered.get("applied_at"):
            filtered["applied_at"] = now
        if not filtered:
            return existing
        filtered["updated_at"] = now
        set_sql = ", ".join(f"{k} = ?" for k in filtered)
        with self.db._lock, self.db._conn:
            self.db._conn.execute(f"UPDATE easy_apply_jobs SET {set_sql} WHERE id = ?", list(filtered.values()) + [pk])
        return self.get_job(pk)

    def record_job_outcome(
        self,
        pk: int,
        status: str,
        details: str = "",
        resume_id: int | None = None,
        resume_name: str = "",
        answers: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        if status not in VALID_JOB_STATUSES:
            raise ValueError(f"Invalid job status '{status}'.")
        job = self.get_job(pk)
        if job is None:
            return None
        now = utc_now_iso()
        applied_at = now if status == "applied" else None
        last_error = details if status in ("failed", "needs_input", "skipped") else ""
        ans_json = json.dumps(answers or {}, ensure_ascii=False)
        with self.db._lock, self.db._conn:
            self.db._conn.execute(
                """
                UPDATE easy_apply_jobs SET
                    status = ?,
                    resume_id = COALESCE(?, resume_id),
                    resume_name = COALESCE(NULLIF(?, ''), resume_name),
                    answers_json = CASE WHEN ? != '{}' THEN ? ELSE answers_json END,
                    last_error = ?,
                    applied_at = COALESCE(?, applied_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (status, resume_id, resume_name, ans_json, ans_json, last_error, applied_at, now, pk),
            )
            self.db._conn.execute(
                """
                INSERT INTO send_logs (contact_id, mode, status, message_preview, details, created_at)
                VALUES (NULL, 'easy_apply', ?, ?, ?, ?)
                """,
                (
                    status,
                    f"{job.get('title') or job['job_id']} @ {job.get('company') or 'Unknown'}"[:280],
                    details,
                    now,
                ),
            )
        return self.get_job(pk)

    def reset_statuses(self, from_status: str = "all_retryable") -> int:
        now = utc_now_iso()
        with self.db._lock, self.db._conn:
            if from_status == "all_retryable":
                cur = self.db._conn.execute(
                    "UPDATE easy_apply_jobs SET status = 'discovered', last_error = '', updated_at = ? WHERE status IN ('failed', 'needs_input', 'skipped')",
                    (now,),
                )
            elif from_status in ("failed", "needs_input", "skipped"):
                cur = self.db._conn.execute(
                    "UPDATE easy_apply_jobs SET status = 'discovered', last_error = '', updated_at = ? WHERE status = ?",
                    (now, from_status),
                )
            else:
                return 0
            return cur.rowcount

    def delete_job(self, pk: int) -> bool:
        with self.db._lock, self.db._conn:
            cur = self.db._conn.execute("DELETE FROM easy_apply_jobs WHERE id = ?", (pk,))
            return cur.rowcount > 0

    def count_applied_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = self.db._conn.execute(
            "SELECT COUNT(*) AS cnt FROM easy_apply_jobs WHERE status = 'applied' AND applied_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_stats(self) -> dict[str, Any]:
        counts = {s: 0 for s in VALID_JOB_STATUSES}
        for r in self.db._conn.execute("SELECT status, COUNT(*) AS cnt FROM easy_apply_jobs GROUP BY status").fetchall():
            counts[r["status"]] = int(r["cnt"])
        settings = self.get_settings()
        return {
            "total": sum(counts.values()),
            **counts,
            "applied_today": self.count_applied_today(),
            "daily_limit": settings["daily_limit"],
        }

    def export_csv_bytes(self) -> bytes:
        rows = self.list_jobs(limit=100000)
        columns = [
            "id",
            "job_id",
            "title",
            "company",
            "location",
            "workplace_type",
            "posted_text",
            "status",
            "resume_name",
            "applied_at",
            "last_error",
            "job_url",
            "answers_json",
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue().encode("utf-8-sig")


class EasyApplyScraper:
    """Playwright-driven LinkedIn Easy Apply job scraper and multi-step form filler."""

    def __init__(self, profile_dir: Path | str, screenshots_dir: Path | str, headless: bool = False) -> None:
        self.profile_dir = Path(profile_dir)
        self.screenshots_dir = Path(screenshots_dir)
        self.headless = headless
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
        if any(m in url for m in AUTH_GATE_MARKERS):
            raise _AuthGateError(
                "LinkedIn requires login or manual verification. Click 'Login to LinkedIn' in Settings & Safety first."
            )

    def _screenshot(self, label: str) -> str:
        if self._page is None:
            return ""
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in label)[:40]
        path = self.screenshots_dir / f"{ts}_ea_{safe}.png"
        try:
            self._page.screenshot(path=str(path))
            return str(path)
        except Exception:
            return ""

    def discover_jobs(
        self,
        search_url: str,
        max_jobs: int = 25,
        max_scrolls: int = 10,
        stop_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        assert self._page is not None
        self._page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(random.uniform(2.0, 3.2))
        self._check_auth_gate()

        found: dict[str, dict[str, Any]] = {}
        stale = 0

        for _ in range(max_scrolls):
            if stop_event is not None and stop_event.is_set():
                break
            before = len(found)
            raw_cards = self._page.evaluate(
                """() => {
                    const out = [];
                    const links = Array.from(document.querySelectorAll("a[href*='/jobs/view/']"));
                    const seen = new Set();
                    for (const a of links) {
                        const href = a.getAttribute('href') || '';
                        const m = href.match(/\\/jobs\\/view\\/(?:[^/?#]*-)?(\\d{6,})/);
                        if (!m) continue;
                        const jid = m[1];
                        if (seen.has(jid)) continue;
                        seen.add(jid);
                        const card = a.closest('li, div.job-card-container, div.jobs-search-results__list-item') || a.parentElement?.parentElement;
                        const text = card ? (card.innerText || '') : (a.innerText || '');
                        const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
                        const titleEl = card?.querySelector('.job-card-list__title, .job-card-container__link, strong') || a;
                        const companyEl = card?.querySelector('.job-card-container__primary-description, .artdeco-entity-lockup__subtitle');
                        const locEl = card?.querySelector('.job-card-container__metadata-item, .artdeco-entity-lockup__caption');
                        const low = text.toLowerCase();
                        let workplace = '';
                        if (low.includes('remote')) workplace = 'Remote';
                        else if (low.includes('hybrid')) workplace = 'Hybrid';
                        else if (low.includes('on-site') || low.includes('onsite')) workplace = 'On-site';
                        const postedLine = lines.find(l => /\\b\\d+\\s*(?:second|minute|hour|day|week|month)s?\\s+ago\\b/i.test(l)) || '';
                        out.push({
                            job_id: jid,
                            job_url: 'https://www.linkedin.com/jobs/view/' + jid + '/',
                            title: (titleEl?.innerText || lines[0] || '').split('\\n')[0].trim(),
                            company: (companyEl?.innerText || lines[1] || '').split('\\n')[0].trim(),
                            location: (locEl?.innerText || lines[2] || '').split('\\n')[0].trim(),
                            workplace_type: workplace,
                            posted_text: postedLine,
                            is_easy_apply: low.includes('easy apply'),
                        });
                    }
                    return out;
                }"""
            )
            for item in raw_cards or []:
                jid = item.get("job_id")
                if not jid:
                    continue
                if jid not in found:
                    found[jid] = item
                if len(found) >= max_jobs:
                    break
            if len(found) >= max_jobs:
                break

            # Scroll LinkedIn's left job list container + window
            self._page.evaluate(
                """() => {
                    const containers = document.querySelectorAll(
                        'div.jobs-search-results-list, div.scaffold-layout__list > div, ul.scaffold-layout__list-container'
                    );
                    let scrolled = false;
                    for (const el of containers) {
                        if (el.scrollHeight > el.clientHeight + 20) {
                            el.scrollTop = el.scrollHeight;
                            scrolled = true;
                        }
                    }
                    if (!scrolled) window.scrollBy(0, 900);
                }"""
            )
            time.sleep(random.uniform(1.3, 2.2))
            if len(found) == before:
                stale += 1
                if stale >= 3:
                    break
            else:
                stale = 0

        return list(found.values())[:max_jobs]

    def _find_visible_easy_apply_modal(self, timeout_ms: int = 8000):
        assert self._page is not None
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            for sel in EASY_APPLY_MODAL_SELECTORS:
                group = self._page.locator(sel)
                try:
                    cnt = min(group.count(), 6)
                except Exception:
                    continue
                for idx in range(cnt):
                    dlg = group.nth(idx)
                    try:
                        if not dlg.is_visible(timeout=150):
                            continue
                        txt = (dlg.inner_text(timeout=300) or "").lower()
                        if any(tok in txt for tok in ("apply to", "easy apply", "submit application", "contact info", "resume")):
                            return dlg
                    except Exception:
                        continue
            time.sleep(0.25)
        return None

    def _upload_resume_in_modal(self, modal, resume_path: Path | None, resume_file_name: str | None) -> bool:
        if resume_path is None or not resume_path.is_file():
            return False
        inputs = modal.locator("input[type='file']")
        try:
            cnt = min(inputs.count(), 4)
        except Exception:
            cnt = 0
        if cnt == 0:
            return False

        clean_name = Path(resume_file_name or resume_path.name).name
        mime_type, _ = mimetypes.guess_type(clean_name)
        payload = {"name": clean_name, "mimeType": mime_type or "application/pdf", "buffer": resume_path.read_bytes()}
        for idx in range(cnt):
            inp = inputs.nth(idx)
            try:
                inp.set_input_files(payload)
                time.sleep(1.2)
                return True
            except Exception:
                try:
                    inp.set_input_files(str(resume_path))
                    time.sleep(1.2)
                    return True
                except Exception:
                    continue
        return False

    def _fill_modal_fields(self, modal, settings: dict[str, Any], filled_log: dict[str, str]) -> list[str]:
        """Auto-fill recognizable inputs/selects/radios. Returns list of unanswered required question labels."""
        unanswered: list[str] = []

        # 1) Text / number / tel / email inputs and textareas
        fields = modal.locator("input[type='text'], input[type='number'], input[type='tel'], input[type='email'], input:not([type]), textarea")
        try:
            f_count = min(fields.count(), 30)
        except Exception:
            f_count = 0

        for idx in range(f_count):
            el = fields.nth(idx)
            try:
                if not el.is_visible(timeout=100):
                    continue
                el_type = (el.get_attribute("type") or "text").lower()
                if el_type in ("hidden", "file", "radio", "checkbox", "submit", "button"):
                    continue
                current_val = (el.input_value(timeout=200) or "").strip()
                label = el.evaluate(
                    """node => {
                        const id = node.id;
                        if (id) {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl) return lbl.innerText.trim();
                        }
                        const wrap = node.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, div');
                        const lbl = wrap?.querySelector('label');
                        return (lbl?.innerText || node.getAttribute('aria-label') || node.getAttribute('placeholder') || '').trim();
                    }"""
                )
                label = " ".join(str(label or "").split())
                if current_val:
                    continue
                is_req = el.get_attribute("required") is not None or (el.get_attribute("aria-required") or "").lower() == "true"
                ans = resolve_question_answer(label, settings)
                if ans is not None:
                    el.fill(str(ans), timeout=2000)
                    filled_log[label[:80]] = str(ans)
                elif is_req:
                    unanswered.append(label or "Required input")
            except Exception:
                continue

        # 2) <select> dropdowns
        selects = modal.locator("select")
        try:
            s_count = min(selects.count(), 15)
        except Exception:
            s_count = 0

        for idx in range(s_count):
            sel = selects.nth(idx)
            try:
                if not sel.is_visible(timeout=100):
                    continue
                current = (sel.input_value(timeout=200) or "").strip()
                if current and "select" not in current.lower():
                    continue
                label = sel.evaluate(
                    """node => {
                        const id = node.id;
                        if (id) {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl) return lbl.innerText.trim();
                        }
                        const wrap = node.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, div');
                        const lbl = wrap?.querySelector('label');
                        return (lbl?.innerText || node.getAttribute('aria-label') || '').trim();
                    }"""
                )
                label = " ".join(str(label or "").split())
                ans = resolve_question_answer(label, settings)
                if ans is None:
                    is_req = sel.get_attribute("required") is not None or (sel.get_attribute("aria-required") or "").lower() == "true"
                    if is_req:
                        unanswered.append(label or "Required dropdown")
                    continue
                options = sel.evaluate(
                    "node => Array.from(node.options).map(o => ({ value: o.value, text: (o.innerText || '').trim() }))"
                )
                low_ans = ans.lower()
                matched_val = None
                for opt in options:
                    ot = opt["text"].lower()
                    if ot == low_ans or (low_ans and low_ans in ot):
                        matched_val = opt["value"]
                        break
                if matched_val is not None:
                    sel.select_option(value=matched_val)
                    filled_log[label[:80]] = ans
                else:
                    unanswered.append(label or "Dropdown mismatch")
            except Exception:
                continue

        # 3) Radio fieldsets (Yes/No screening questions)
        fieldsets = modal.locator("fieldset")
        try:
            fs_count = min(fieldsets.count(), 15)
        except Exception:
            fs_count = 0

        for idx in range(fs_count):
            fs = fieldsets.nth(idx)
            try:
                if not fs.is_visible(timeout=100):
                    continue
                already_checked = fs.locator("input[type='radio']:checked").count() > 0
                if already_checked:
                    continue
                legend = fs.evaluate(
                    "node => (node.querySelector('legend')?.innerText || node.getAttribute('aria-label') || '').trim()"
                )
                legend = " ".join(str(legend or "").split())
                ans = resolve_question_answer(legend, settings)
                if ans is None:
                    unanswered.append(legend or "Required radio choice")
                    continue
                low_ans = ans.lower()
                labels = fs.locator("label")
                clicked = False
                for l_idx in range(min(labels.count(), 8)):
                    lbl_el = labels.nth(l_idx)
                    l_txt = (lbl_el.inner_text(timeout=150) or "").strip().lower()
                    if l_txt == low_ans or (low_ans and low_ans in l_txt):
                        lbl_el.click(timeout=1500)
                        filled_log[legend[:80]] = ans
                        clicked = True
                        break
                if not clicked:
                    unanswered.append(legend or "Radio option mismatch")
            except Exception:
                continue

        return unanswered

    def _discard_modal(self, modal) -> None:
        assert self._page is not None
        try:
            close_btn = modal.locator("button[aria-label='Dismiss'], button.artdeco-modal__dismiss").first
            if close_btn.is_visible(timeout=500):
                close_btn.click(timeout=2000)
                time.sleep(0.5)
                discard_btn = self._page.locator("button[data-control-name='discard_application_confirm_btn'], button:has-text('Discard')").first
                if discard_btn.is_visible(timeout=1000):
                    discard_btn.click(timeout=2000)
                    time.sleep(0.4)
        except Exception:
            pass

    def _click_modal_action(self, modal, texts: tuple[str, ...]) -> str:
        for label in texts:
            btn = modal.locator(f"button:has-text('{label}')").last
            try:
                if btn.is_visible(timeout=250) and not btn.is_disabled():
                    btn.click(timeout=3000)
                    return label
            except Exception:
                continue
        return ""

    def _read_validation_errors(self, modal) -> list[str]:
        try:
            errs = modal.evaluate(
                """dlg => Array.from(dlg.querySelectorAll('.artdeco-inline-feedback--error, [role="alert"]'))
                    .map(e => (e.innerText || '').trim())
                    .filter(Boolean)
                    .slice(0, 5)"""
            )
            return list(errs or [])
        except Exception:
            return []

    def apply_to_job(
        self,
        job: dict[str, Any],
        settings: dict[str, Any],
        resume_path: Path | None = None,
        resume_file_name: str | None = None,
        confirm_callback: Callable[[dict[str, Any], dict[str, str]], str] | None = None,
    ) -> dict[str, Any]:
        """Run the LinkedIn Easy Apply flow for one job. Returns {status, details, answers}."""
        assert self._page is not None
        filled_log: dict[str, str] = {}
        modal = None

        try:
            self._page.goto(job["job_url"], wait_until="domcontentloaded", timeout=45000)
            time.sleep(random.uniform(1.8, 3.0))
            self._check_auth_gate()

            # Detect already applied state
            page_text = self._page.evaluate("() => (document.querySelector('main')?.innerText || '').slice(0, 2500)")
            low_page = (page_text or "").lower()
            if "application submitted" in low_page or re.search(r"\bapplied\b.*\bago\b", low_page):
                return {"status": "applied", "details": "Already applied on LinkedIn.", "answers": {}}

            # Locate Easy Apply button strictly inside <main>
            ea_btn = None
            for sel in EASY_APPLY_BUTTON_SELECTORS:
                group = self._page.locator(sel)
                try:
                    cnt = min(group.count(), 4)
                except Exception:
                    continue
                for idx in range(cnt):
                    cand = group.nth(idx)
                    try:
                        if not cand.is_visible(timeout=200):
                            continue
                        if cand.evaluate("el => Boolean(el.closest('aside'))"):
                            continue
                        if "easy apply" in (cand.inner_text(timeout=200) or "").lower():
                            ea_btn = cand
                            break
                    except Exception:
                        continue
                if ea_btn is not None:
                    break

            if ea_btn is None:
                return {"status": "skipped", "details": "No Easy Apply button found (may be external apply or closed).", "answers": {}}

            ea_btn.click()
            time.sleep(random.uniform(1.0, 1.8))

            modal = self._find_visible_easy_apply_modal(timeout_ms=8000)
            if modal is None:
                shot = self._screenshot(f"no_modal_{job['job_id']}")
                return {
                    "status": "failed",
                    "details": f"Easy Apply modal did not open. Screenshot: {shot or 'unavailable'}",
                    "answers": {},
                }

            uploaded_resume = False
            last_step_sig = ""
            stuck_count = 0

            for _ in range(12):
                if not uploaded_resume and resume_path is not None:
                    if self._upload_resume_in_modal(modal, resume_path, resume_file_name):
                        uploaded_resume = True
                        filled_log["Resume"] = resume_file_name or resume_path.name

                unanswered = self._fill_modal_fields(modal, settings, filled_log)

                # Check if Submit application button is ready on this step
                submit_btn = modal.locator("button:has-text('Submit application')").first
                is_submit_step = False
                try:
                    is_submit_step = submit_btn.is_visible(timeout=200)
                except Exception:
                    is_submit_step = False

                if is_submit_step:
                    if not settings.get("auto_submit") and confirm_callback is not None:
                        decision = confirm_callback(job, filled_log)
                        if decision == "skip":
                            self._discard_modal(modal)
                            return {"status": "skipped", "details": "Skipped during review before submit.", "answers": filled_log}
                        if decision == "quit":
                            self._discard_modal(modal)
                            return {"status": "quit", "details": "Stopped by user.", "answers": filled_log}

                    submit_btn.click(timeout=4000)
                    time.sleep(random.uniform(1.8, 2.8))
                    # Dismiss post-submit "Done" modal if shown
                    try:
                        done_btn = self._page.locator("button:has-text('Done')").first
                        if done_btn.is_visible(timeout=1500):
                            done_btn.click(timeout=2000)
                    except Exception:
                        pass
                    return {
                        "status": "applied",
                        "details": f"Applied via Easy Apply ({len(filled_log)} field(s) filled/attached).",
                        "answers": filled_log,
                    }

                # Advance using Review or Next
                step_sig = (modal.inner_text(timeout=300) or "")[:200]
                clicked = self._click_modal_action(modal, ("Review", "Next", "Continue to next step"))
                time.sleep(random.uniform(0.9, 1.6))

                errs = self._read_validation_errors(modal)
                if not clicked or errs:
                    shot = self._screenshot(f"needs_input_{job['job_id']}")
                    missing_desc = "; ".join(unanswered[:4] + errs[:3]) or "Form requires manual input."
                    self._discard_modal(modal)
                    return {
                        "status": "needs_input",
                        "details": f"Needs manual answer: {missing_desc} (Screenshot: {shot or 'unavailable'})",
                        "answers": filled_log,
                    }

                new_sig = (modal.inner_text(timeout=300) or "")[:200]
                if new_sig == step_sig or new_sig == last_step_sig:
                    stuck_count += 1
                    if stuck_count >= 2:
                        shot = self._screenshot(f"stuck_{job['job_id']}")
                        missing_desc = "; ".join(unanswered[:4]) or "Easy Apply step did not advance."
                        self._discard_modal(modal)
                        return {
                            "status": "needs_input",
                            "details": f"Paused: {missing_desc} (Screenshot: {shot or 'unavailable'})",
                            "answers": filled_log,
                        }
                else:
                    stuck_count = 0
                last_step_sig = new_sig

            self._discard_modal(modal)
            return {
                "status": "needs_input",
                "details": "Reached step limit (12) before Submit; please finish manually.",
                "answers": filled_log,
            }

        except _AuthGateError as exc:
            return {"status": "failed", "details": str(exc), "answers": filled_log, "fatal": True}
        except Exception as exc:
            if modal is not None:
                self._discard_modal(modal)
            shot = self._screenshot(f"err_{job['job_id']}")
            return {
                "status": "failed",
                "details": f"{type(exc).__name__}: {exc}. Screenshot: {shot or 'unavailable'}",
                "answers": filled_log,
            }


class EasyApplyController:
    """Thread-safe coordinator for background Easy Apply scraping & applying."""

    def __init__(
        self,
        db: Database,
        config: AppConfig,
        is_other_runner_busy: Callable[[], bool] | None = None,
    ) -> None:
        self.db = db
        self.store = EasyApplyStore(db)
        self.config = config
        self._is_other_runner_busy = is_other_runner_busy or (lambda: False)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._confirm_event = threading.Event()
        self._confirm_decision = "skip"
        self.running = False
        self.action = ""
        self.progress = 0
        self.total = 0
        self.message = ""
        self.last_error = ""
        self.last_summary: dict[str, Any] | None = None
        self.pending_confirmation: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "action": self.action,
                "progress": self.progress,
                "total": self.total,
                "message": self.message,
                "last_error": self.last_error,
                "last_summary": self.last_summary,
                "pending_confirmation": self.pending_confirmation,
            }

    def stop(self) -> None:
        self._stop_event.set()
        self._confirm_decision = "quit"
        self._confirm_event.set()

    def submit_confirmation(self, decision: str) -> bool:
        if decision not in ("submit", "skip", "quit"):
            raise ValueError("Decision must be one of: submit, skip, quit.")
        with self._lock:
            if self.pending_confirmation is None:
                return False
            self._confirm_decision = decision
            self._confirm_event.set()
            return True

    def _confirm_callback(self, job: dict[str, Any], answers: dict[str, str]) -> str:
        with self._lock:
            self._confirm_event.clear()
            self._confirm_decision = "skip"
            self.pending_confirmation = {
                "id": job["id"],
                "job_id": job["job_id"],
                "title": job.get("title") or job["job_id"],
                "company": job.get("company") or "",
                "location": job.get("location") or "",
                "job_url": job["job_url"],
                "answers": answers,
            }
        while not self._stop_event.is_set():
            if self._confirm_event.wait(timeout=0.5):
                with self._lock:
                    self.pending_confirmation = None
                    return self._confirm_decision
        with self._lock:
            self.pending_confirmation = None
        return "quit"

    def _guard_start(self, action: str, total: int, message: str) -> None:
        if not is_playwright_available():
            raise ValueError("Playwright is not installed. Run: pip install playwright && playwright install chromium")
        if self._is_other_runner_busy():
            raise RuntimeError("Another Playwright task is currently running. Stop it first.")
        with self._lock:
            if self.running:
                raise RuntimeError("An Easy Apply task is already running.")
            self._stop_event.clear()
            self.running = True
            self.action = action
            self.progress = 0
            self.total = total
            self.message = message
            self.last_error = ""
            self.last_summary = None
            self.pending_confirmation = None

    def start_discover(self, source_url: str = "", max_jobs: int = 25, max_scrolls: int = 10) -> dict[str, Any]:
        settings = self.store.get_settings()
        url = (source_url or settings.get("custom_search_url") or "").strip()
        if not url:
            url = build_linkedin_jobs_search_url(
                keywords=settings.get("keywords", ""),
                location=settings.get("location", ""),
                remote_only=bool(settings.get("remote_only")),
                date_posted=settings.get("date_posted", "any"),
            )
        parsed = urlparse(url)
        if not (parsed.hostname or "").lower().endswith("linkedin.com") or "/jobs/" not in parsed.path.lower():
            raise ValueError("Provide a valid LinkedIn /jobs/ search URL.")

        self._guard_start("discover", max_jobs, "Opening LinkedIn Easy Apply job search…")

        def _worker() -> None:
            scraper = EasyApplyScraper(
                self.config.resolve_path(self.config.profile_dir),
                self.config.resolve_path(self.config.screenshots_dir),
                headless=self.config.headless,
            )
            inserted = 0
            updated = 0
            skipped_filter = 0
            skipped_applied = 0
            try:
                scraper.start()
                cards = scraper.discover_jobs(url, max_jobs=max_jobs, max_scrolls=max_scrolls, stop_event=self._stop_event)
                with self._lock:
                    self.total = len(cards)
                for idx, card in enumerate(cards, start=1):
                    reason = should_skip_job(card.get("title", ""), card.get("company", ""), settings)
                    if reason:
                        card["status"] = "skipped"
                        card["last_error"] = reason
                        skipped_filter += 1
                    outcome, _ = self.store.upsert_job(card, overwrite_applied=False)
                    if outcome == "inserted":
                        inserted += 1
                    elif outcome == "updated":
                        updated += 1
                    elif outcome == "skipped_applied":
                        skipped_applied += 1
                    with self._lock:
                        self.progress = idx
                        self.message = f"Scraped {idx}/{len(cards)}: {card.get('title') or card['job_id']}"
                with self._lock:
                    self.last_summary = {
                        "found": len(cards),
                        "inserted": inserted,
                        "updated": updated,
                        "skipped_filter": skipped_filter,
                        "skipped_applied": skipped_applied,
                    }
                    self.message = f"Found {len(cards)} Easy Apply job(s): {inserted} new, {updated} updated, {skipped_filter} filtered out."
                self.db.log_event(mode="easy_apply", status="ok", details=self.message)
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                scraper.close()
                with self._lock:
                    self.running = False

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

    def start_apply(self, job_ids: list[int] | None = None, limit: int | None = None) -> dict[str, Any]:
        settings = self.store.get_settings()
        if job_ids:
            targets = [j for jid in job_ids if (j := self.store.get_job(jid)) is not None and j["status"] != "applied"]
        else:
            targets = self.store.list_jobs(status="discovered", limit=200)
        cap = int(limit or settings.get("max_apply_per_run") or 10)
        targets = targets[: max(1, cap)]
        if not targets:
            raise ValueError("No queued Easy Apply jobs to apply to. Click 'Scrape Easy Apply Jobs' or '+ Add Job URL(s)' first.")

        resume_row = self.db.resolve_default_resume(settings.get("default_resume_id") or self.config.default_resume_id)
        resume_path = self.db.resolve_resume_file_path(resume_row)
        resume_file_name = str(resume_row.get("file_name") or "").strip() if resume_row else ""
        resume_name = str(resume_row.get("name") or "").strip() if resume_row else ""
        resume_id = int(resume_row["id"]) if resume_row else None

        self._guard_start("apply", len(targets), f"Starting Easy Apply for {len(targets)} job(s)…")

        def _worker() -> None:
            scraper = EasyApplyScraper(
                self.config.resolve_path(self.config.profile_dir),
                self.config.resolve_path(self.config.screenshots_dir),
                headless=self.config.headless,
            )
            applied = 0
            needs_input = 0
            skipped = 0
            failed = 0
            stopped_reason = ""
            try:
                scraper.start()
                for idx, job in enumerate(targets, start=1):
                    if self._stop_event.is_set():
                        stopped_reason = "Stopped by user."
                        break
                    daily_limit = int(settings.get("daily_limit") or 0)
                    if daily_limit > 0 and self.store.count_applied_today() >= daily_limit:
                        stopped_reason = f"Daily Easy Apply limit reached ({daily_limit}/day)."
                        break
                    with self._lock:
                        self.message = f"Applying {idx}/{len(targets)}: {job.get('title') or job['job_id']} @ {job.get('company') or ''}"
                    res = scraper.apply_to_job(
                        job,
                        settings,
                        resume_path=resume_path,
                        resume_file_name=resume_file_name or None,
                        confirm_callback=self._confirm_callback if not settings.get("auto_submit") else None,
                    )
                    st = res["status"]
                    if st == "quit":
                        stopped_reason = res.get("details") or "Stopped by user."
                        break
                    self.store.record_job_outcome(
                        job["id"],
                        status=st if st in VALID_JOB_STATUSES else "failed",
                        details=res.get("details") or "",
                        resume_id=resume_id,
                        resume_name=resume_name,
                        answers=res.get("answers") or {},
                    )
                    if st == "applied":
                        applied += 1
                        if resume_id is not None and "Already applied" not in (res.get("details") or ""):
                            self.db.mark_resume_outcome(resume_id, "sent")
                    elif st == "needs_input":
                        needs_input += 1
                    elif st == "skipped":
                        skipped += 1
                    else:
                        failed += 1
                    with self._lock:
                        self.progress = idx
                    if res.get("fatal"):
                        stopped_reason = res.get("details") or ""
                        break
                    if idx < len(targets) and not self._stop_event.is_set():
                        delay = random.uniform(
                            float(settings.get("min_delay_seconds") or 10),
                            float(settings.get("max_delay_seconds") or 25),
                        )
                        end = time.monotonic() + delay
                        while time.monotonic() < end and not self._stop_event.is_set():
                            time.sleep(0.5)

                with self._lock:
                    self.last_summary = {
                        "applied": applied,
                        "needs_input": needs_input,
                        "skipped": skipped,
                        "failed": failed,
                        "stopped_reason": stopped_reason,
                    }
                    self.message = (
                        f"Easy Apply finished: {applied} applied, {needs_input} needs input, {skipped} skipped, {failed} failed."
                        + (f" — {stopped_reason}" if stopped_reason else "")
                    )
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                scraper.close()
                with self._lock:
                    self.running = False
                    self.pending_confirmation = None

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()
